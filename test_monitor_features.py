"""Regression tests for delivery links, persistent card preferences and result provenance."""
import hashlib
import json
import runpy
import sqlite3
import tempfile
import time
import tkinter as tk
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from monitor_chains import attach_codex_turns, link_records, reconcile_cards
from monitor_peer_history import attach_dsh_dispatches, native_dsh_dispatch
from monitor_quota import Bucket, QuotaFeed, recent_codex_quota
from monitor_result_view import parse_acceptance


def record(key, direction, prompt, **fields):
    return dict(id=key, direction=direction, prompt=prompt, title=prompt, started=20,
                updated=30, end=30, status='已返回发起端', result='完成', **fields)


class DshDispatchTests(unittest.TestCase):
    def test_snapshot_resolves_archived_round_when_native_followup_completes(self):
        from monitor_backend import Monitor
        with tempfile.TemporaryDirectory() as tmp:
            monitor = Monitor(home=Path(tmp))
            monitor.history.merge([dict(id='DSH/session/2', status='执行端已回复',
                                        started=9, dsh_task_id='task', child_id='session',
                                        rpc_id='req', delivery_id='req')])
            monitor.codex_home.mkdir()
            call = dict(server='deepseek-harness', tool='dsh_followup', status='running',
                        arguments=dict(task_id='task', request_id='req'))
            with closing(sqlite3.connect(monitor.history_file)) as db:
                db.execute("CREATE TABLE thread_items(thread_id,item_id,item_type,item_json,"
                           "created_at_ms,started_at_ms,completed_at_ms)")
                db.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?,NULL)",
                           ('caller', 'item', 'mcpToolCall', json.dumps(call), 9000, 9000))
                db.commit()
                self.assertNotIn('caller_session', monitor.snapshot()[0])
                call.update(status='completed', result=dict(structuredContent=dict(
                    status='accepted', task_id='task', session_id='session')))
                db.execute("UPDATE thread_items SET item_json=?,completed_at_ms=10000", (json.dumps(call),))
                db.commit()
            for reader in (monitor, Monitor(home=Path(tmp))):
                row, = reader.snapshot()
                self.assertEqual((row['caller_session'], row['dispatched_at']), ('caller', 9))

    def test_native_submit_and_followup_have_independent_callers(self):
        dispatches = {}
        for tool, owner, args, receipt in [
            ('dsh_submit', 'chat-a', {}, {'task_id': 't', 'session_id': 's'}),
            ('dsh_followup', 'chat-b', {'task_id': 't', 'request_id': 'second'}, {'task_id': 't'}),
        ]:
            result = {'content': [{'type': 'text', 'text': json.dumps(dict(receipt, status='accepted'))}]}
            call = dict(tool=tool, arguments=args, status='completed', result=result)
            dispatch_key, origin = native_dsh_dispatch(call, owner, 22)
            dispatches[dispatch_key] = [origin]
        rounds = [dict(dsh_task_id='t', child_id='s', rpc_id=rpc, delivery_id=ticket)
                  for rpc, ticket in [('first', 't'), ('second', 'second'), ('third', 'third')]]
        attach_dsh_dispatches(rounds, dispatches)
        self.assertEqual([row.get('caller_session') for row in rounds], ['chat-a', 'chat-b', None])
        self.assertEqual(rounds[0]['dispatched_at'], 22)

    def test_conflicting_callers_or_target_session_leave_round_unassigned(self):
        row = dict(dsh_task_id='t', child_id='s', rpc_id='r', delivery_id='ticket')
        bridge = {('t', 'ticket', 'ticket'): [('Codex', 'a', 's', 11)]}
        for other in [('Codex', 'b', 's', 12), ('Codex', 'a', 'different-session', 12)]:
            rounds = [row]
            attach_dsh_dispatches(rounds, {**bridge, ('t', 'request', 'r'): [other]})
            self.assertNotIn('caller_session', rounds[0])
        rounds = [row]
        attach_dsh_dispatches(rounds, bridge)
        self.assertEqual(rounds[0]['caller_session'], 'a')


class ChainTests(unittest.TestCase):
    def test_merge_ledger_only_with_a_unique_host_call(self):
        host = record('Gemini/g/1', 'Gemini → Codex', 'same', caller_session='g', reported_model='model')
        ledger = dict(host, id='peer/d', started=21, delivery_id='d', reported_model='')
        child = record('DSH/s/9', 'Codex → DSH', 'work', parent_id='peer/d')
        merged, step = reconcile_cards([ledger, host, child])
        self.assertEqual((merged['id'], merged['delivery_id'], merged['reported_model']), ('Gemini/g/1','d','model'))
        self.assertEqual(step['parent_id'], host['id'])
        for additional in (dict(host, id='Gemini/g/2'), dict(ledger, id='peer/d2', delivery_id='d2')):
            self.assertEqual(len(reconcile_cards([host, ledger, additional])), 3)
        for separate in (dict(ledger, caller_session='other'), dict(ledger, started=90)):
            self.assertEqual(len(reconcile_cards([host, separate])), 2)

    def test_native_dsh_receipts_link_only_dispatched_rounds(self):
        parent = record('Gemini/g/1', 'Gemini → Codex','original', child_id='chat')
        base = dict(child_id='s', dsh_task_id='task')
        initial = record('DSH/s/9','Codex → DSH','run',rpc_id='r1', dsh_initial=True, **base)
        follow = record('DSH/s/18','Codex → DSH','continue',rpc_id='r2', **base)
        other = dict(follow, id='DSH/s/27', rpc_id='r3')
        placeholder = record('DSH/s/0','Codex → DSH','run',seq=0, **base)
        cards = reconcile_cards([parent, placeholder, initial, follow, other])
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE thread_items(thread_id, turn_id, item_type, created_at_ms, item_json)')
            rows = [('turn','userMessage', dict(content=[dict(type='text',text='original')]))]
            for turn, tool, request in [('turn','dsh_submit',''), ('turn','dsh_followup','r2'), ('other','dsh_followup','r3')]:
                rows.append((turn, 'mcpToolCall', dict(tool=tool, server='deepseek-harness', status='completed',
                    arguments=dict(task_id='task',request_id=request),
                    result=dict(structuredContent=dict(status='accepted',task_id='task',session_id='s')))))
            for turn, kind, item in rows:
                db.execute("INSERT INTO thread_items VALUES('chat',?,?,22000,?)", (turn,kind,json.dumps(item)))
            attach_codex_turns(cards, db)
        link_records(cards, [])
        self.assertEqual(len(cards), 4)
        self.assertEqual((initial['parent_id'],follow['parent_id']), (parent['id'],parent['id']))
        self.assertNotIn('parent_id',other)

    def test_same_chat_separate_turns_and_duplicate_calls(self):
        parent = record('p1', 'Codex → Gemini', 'first', delivery_id='root1')
        other = record('p2', 'Codex → Gemini', 'next', delivery_id='root2')
        child = record('peer/b', 'Gemini → DSH', 'compute', delivery_id='b')
        ambiguous = [record('Codex/chat/'+i, 'Codex → Gemini', 'same') for i in ('1','2')]
        nested = record('peer/n', 'Gemini → DSH', 'nested', delivery_id='n')
        h = hashlib.sha256(b'same').hexdigest()
        traces = [('b','Gemini','s','DSH',22,'','delivery/root2'),
                  ('untagged','Codex','chat','Gemini',22,h,''),
                  ('n','Gemini','s','DSH',25,'','delivery/untagged')]
        link_records([parent, other, child, nested, *ambiguous], traces)
        self.assertEqual(child['parent_id'], 'p2')
        self.assertNotIn('parent_id', nested)

    def test_codex_forwarding_uses_the_exact_native_turn(self):
        import sqlite3
        parent = record('peer/source', 'DSH → Codex', 'first', child_id='chat')
        first = record('Codex/chat/call1/0', 'Codex → Gemini','side task', turn_id='turn1')
        other = record('Codex/chat/call2/0', 'Codex → Gemini','side task', turn_id='turn2')
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE thread_items(thread_id, turn_id, item_type, created_at_ms, item_json)')
            for i,prompt in enumerate(('first','another'),start=1):
                db.execute("INSERT INTO thread_items VALUES('chat',?,'userMessage',22000,?)",
                           ('turn'+str(i),json.dumps(dict(content=[dict(type='text',text=prompt)]))))
            attach_codex_turns([parent,first,other],db)
        link_records([parent,first,other],[])
        self.assertEqual(first['parent_id'],parent['id'])
        self.assertNotIn('parent_id',other)

    def test_resumed_external_call_keeps_exact_turn_and_no_duplicate(self):
        from monitor_chains import recover_external_calls
        with tempfile.TemporaryDirectory() as temp:
            brain = Path(temp)
            peer = '00000000-0000-4000-8000-000000000045'
            log = brain / peer / '.system_generated/logs/transcript_full.jsonl'
            log.parent.mkdir(parents=True)
            rows = []
            for at, prompt, reply in ((10, 'old', 'first'), (22, 'again', 'second')):
                rows.extend([dict(type='USER_INPUT', created_at=datetime.fromtimestamp(at,timezone.utc).isoformat(),
                                  content='<USER_REQUEST>\n'+prompt+'\n</USER_REQUEST>'),
                             dict(type='PLANNER_RESPONSE', status='DONE', created_at=datetime.fromtimestamp(at+1,timezone.utc).isoformat(),
                                  content=reply)])
            log.write_text('\n'.join(map(json.dumps,rows)), encoding='utf8')
            trace = ('ticket','Codex','source','Gemini',21,hashlib.sha256(b'again').hexdigest(),'')
            binding = {'source':{'conversation_id':peer}}
            tasks = []
            recover_external_calls(tasks,[trace],binding,brain)
            self.assertEqual([(r['result'],r['status']) for r in tasks],[('second','执行端已回复')])
            native = [record('native','Codex → Gemini','again')]
            recover_external_calls(native,[trace],binding,brain)
            self.assertEqual(len(native),1)
            tasks = []
            recover_external_calls(tasks,[trace,('another',*trace[1:])],binding,brain)
            self.assertFalse(tasks)

    def test_gitless_old_native_receipt_and_cycle(self):
        parent = record('DSH/s/9','Codex → DSH','root',child_id='s',peer_calls=[
            dict(dest='Gemini',prompt='work',started=18,end=31,peer='g')])
        child = record('peer/b','DSH → Gemini','work',caller_session='s',child_id='g',delivery_id='b')
        link_records([parent,child], [])
        self.assertEqual(child['parent_id'],parent['id'])
        other = record('other','Gemini → DSH','again',delivery_id='other')
        cyc = [('other','','','',0,'','delivery/b'),('b','','','',0,'','delivery/other')]
        for r in (child,other):r.pop('parent_id', None)
        link_records([child,other],cyc)
        self.assertNotIn('parent_id',child)
        self.assertNotIn('parent_id',other)


class ProvenanceTests(unittest.TestCase):
    def test_history_uses_event_time_and_excludes_before_login(self):
        with tempfile.TemporaryDirectory() as d:
            import os
            home=Path(d); now=time.time()
            auth=home/'auth.json';auth.touch()
            os.utime(auth,(now-600,now-600))
            loc=home/'sessions'/datetime.fromtimestamp(now).strftime('%Y/%m/%d')
            loc.mkdir(parents=True)
            def sample(stamp):
                return json.dumps(dict(type='event_msg',timestamp=datetime.fromtimestamp(stamp).astimezone().isoformat(),
                                       payload=dict(type='token_count',rate_limits=dict(secondary=dict(window_minutes=10080,used_percent=31)))))
            (loc/'rollout-a.jsonl').write_text(sample(now-500)+'\n'+sample(now-55)+'\n{"broken"',encoding='utf8')
            rows,stamp=recent_codex_quota(home,now)
            self.assertEqual([(x.window,x.remaining) for x in rows],[('每周','69%')])
            self.assertAlmostEqual(stamp,now-55,places=4)
            os.utime(auth,(now,now))
            self.assertEqual(recent_codex_quota(home,now),([],None))

    def test_failed_refresh_does_not_change_timestamp_or_replace_newer_data(self):
        feed=QuotaFeed({})
        good=[Bucket('Codex','每周','70%')]
        feed.inbox.put(('Codex',good,'',100,'实时查询'));feed.tick()
        feed.inbox.put(('Codex',[],'读取失败',None,'本地会话记录'));feed.tick()
        self.assertEqual(feed.samples['Codex'],(good,100,'读取失败'))
        self.assertEqual(feed.origins['Codex'],'实时查询')

    def test_acceptance_preserves_truth_and_plain_text(self):
        self.assertIsNone(parse_acceptance('SYNTHETIC-OK'))
        with tempfile.TemporaryDirectory() as d:
            (Path(d)/'论文 初稿.docx').touch()
            card=parse_acceptance(json.dumps(dict(summary='改了结果页',
                files_modified=['论文 初稿.docx','missing.pdf','https://example.org/file.pdf',r'\\server\share\q.pdf'],
                commands_run=['python -m unittest'],verification_passed=False,risks_or_followups=['需人工复核'])),d)
            self.assertEqual([x['state'] for x in card['artifacts']],['存在','未找到','',''])
            self.assertTrue(all(not x['verified'] for x in card['tests']))
            self.assertIn('报告未通过',[x['text'] for x in card['tests']])
            self.assertEqual(card['issues'][0]['text'],'需人工复核')
        self.assertIsNone(parse_acceptance('示例\n'+chr(96)*3+'text\n摘要：示例输入\n验证：假设通过\n'+chr(96)*3))
        self.assertEqual(parse_acceptance('摘要：改了标题\n验证：尚未跑测试')['tests'][0]['text'],'尚未跑测试')


class DesktopCardTests(unittest.TestCase):
    def test_header_actions_wrap_at_real_card_column_width(self):
        ui = runpy.run_path(str(Path(__file__).with_name('monitor_window.pyw')))
        root = tk.Tk()
        w = ui['MonitorWindow'](root, ui['EmptyMockMonitor'], {'no_tray': True})
        root.after_cancel(w._poll_after)
        try:
            w._set_layout('wide')
            root.geometry('1072x468+22000+22000')
            root.update()
            stamp = time.time()+1
            rows = [dict(record(str(i),'Codex → Gemini','验收任务',cwd=f'D:/project/{i%42}'),
                         updated=stamp, end=stamp) for i in range(130)]
            w._placement.card_prefs['0'] = {'hidden': True}
            w._apply_tasks(ui['normalize_snapshot'](rows))
            w._update_meta()
            root.update()
            for width in (351, 485, 351):
                w._paned.sashpos(0, w._paned.sashpos(0) + width - w._list_header.winfo_width())
                root.update()
                label, button = w._list_count, w._unread_jump
                self.assertGreaterEqual(label.winfo_width(), label.winfo_reqwidth())
                self.assertTrue(all(b.winfo_ismapped() for b in (button,w._hidden_switch)))
                self.assertEqual(button.winfo_rooty() >= label.winfo_rooty()+label.winfo_height(), width==351)
        finally:
            w._shutdown()

    def test_old_native_dispatch_reactivates_when_delayed_receipt_arrives(self):
        import sqlite3
        from monitor_backend import Monitor
        with tempfile.TemporaryDirectory() as folder:
            monitor = Monitor(Path(folder))
            monitor.history_file.parent.mkdir()
            old_ms = int((time.time()-45*86400)*1000)
            call = dict(server='agent-bridge', tool='antigravity_agent', status='running',
                        arguments={'task':'重新计算','working_dir':'D:/science'})
            with closing(sqlite3.connect(monitor.history_file)) as db:
                db.execute('CREATE TABLE thread_items(thread_id,item_id,created_at_ms,started_at_ms,completed_at_ms,item_json,item_type)')
                db.execute('INSERT INTO thread_items VALUES(?,?,?,?,?,?,?)',
                           ('chat','original',old_ms,old_ms,None,json.dumps(call),'mcpToolCall'))
                db.commit()
                original = monitor.snapshot()[0]
                monitor.snapshot()
                call.update(status='completed',result={'content':[{'type':'text','text':'[antigravity_agent | ok]\n新回执'}]})
                db.execute('UPDATE thread_items SET completed_at_ms=?,item_json=?',
                           (int(time.time()*1000),json.dumps(call)))
                db.commit()
                rows = monitor.snapshot()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['id'], original['id'])
                self.assertEqual(rows[0]['status'], '已返回发起端')
                self.assertGreater(rows[0]['updated'], time.time()-60)

    def test_history_retains_old_receipt_and_updates_same_task_after_restart(self):
        from monitor_archive import History
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'history.sqlite3'
            old = record('original','Codex → Gemini','继续仿真',cwd='D:/project')
            History(path).merge([old,dict(old, id='process', provisional=True)])
            history = History(path)
            self.assertEqual(history.merge([]), [old])
            new = dict(old, updated=time.time(), result='新回执')
            self.assertEqual(history.merge([new]), [new])
            self.assertEqual(History(path).merge([]), [new])

    def test_project_floor_history_and_reactivation(self):
        ui = runpy.run_path(str(Path(__file__).with_name('monitor_window.pyw')))
        now = time.time()
        rows = [record(str(i), 'Codex → Gemini', f'轮次 {i}', cwd=f'D:/project/{i}') for i in range(7)]
        for i,row in enumerate(rows):
            row.update(started=now-i*86400, updated=now-i*86400, end=now-i*86400)
        earlier = dict(rows[4], id='prior', cwd='d:\\project\\4', updated=now-10*86400,
                       started=now-10*86400, end=now-10*86400, result='较早回执')
        rows.append(earlier)
        root = tk.Tk()
        w = ui['MonitorWindow'](root, ui['EmptyMockMonitor'], {'no_tray':True})
        root.after_cancel(w._poll_after)
        try:
            root.update()
            w._apply_tasks(ui['normalize_snapshot'](rows))
            w._handle_ui_action('days_hour')
            self.assertEqual(set(w._tree.records), set('01234'))
            self.assertIn('5 个项目 · 5 项任务 · 0 项进行中', w._list_count.cget('text'))
            w._tree._activate('4')
            w._history_button.invoke()
            w._tree._activate('prior')
            self.assertEqual(w._results.raw_text, '较早回执')
            w._history_button.invoke()
            self.assertNotIn('prior', w._tree.records)
            rows[-1]['updated'] = now
            rows[6].update(status='执行中')
            w._apply_tasks(ui['normalize_snapshot'](rows))
            self.assertIn('prior', w._tree.records)
            self.assertIn('6', w._tree.records)
            w._handle_ui_action('all_history')
            self.assertEqual(len(w._tree.records), 8)
        finally:
            w._shutdown()

    def test_dsh_new_user_turn_closes_only_unfinished_previous_round(self):
        import zstandard
        from monitor_dsh import turns
        def message(seq):
            return dict(type='user/message', time=seq*1000, seq=seq, data={'source':{'kind':'user'},'content':[]})
        items = [message(1), {'type':'turn/end','time':2000,'seq':2,'data':{}},message(3),message(4)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'session.zstd'
            path.write_bytes(zstandard.ZstdCompressor().compress(
                '\n'.join(json.dumps(e) for e in items).encode()))
            parts = turns(path, path.stat().st_mtime_ns, path.stat().st_size)
            self.assertEqual([p['status'] for p in parts], ['已结束','已由后续轮次接续','执行中'])
            self.assertEqual(parts[1]['end'], parts[2]['started'])

    def test_group_by_confirmed_codex_owner(self):
        ui = runpy.run_path(str(Path(__file__).with_name('monitor_window.pyw')))
        codex = '00000000-0000-4000-8000-000000000001'
        gemini = '00000000-0000-4000-8000-000000000002'
        other = '00000000-0000-4000-8000-000000000003'
        def pair(direction, caller, peer):
            return ui['_codex_chat'](dict(direction=direction, cwd='same', title='same',
                                         caller_session=caller, verified_peer=peer))
        self.assertEqual(pair('Codex → Gemini', codex, gemini), codex)
        self.assertEqual(pair('Gemini → Codex', gemini, codex), codex)
        self.assertEqual(pair('Codex → DSH', codex, None), codex)
        self.assertNotEqual(pair('Codex → Gemini', other, gemini), codex)
        self.assertEqual(pair('Codex → Gemini', codex, None), codex)
        self.assertIsNone(pair('Codex → DSH', None, other))
        self.assertIsNone(pair('Gemini → DSH', gemini, other))
        self.assertIsNone(pair('Codex → Gemini', '', gemini))

    def test_cancelled_round_result_and_late_text(self):
        ui = runpy.run_path(str(Path(__file__).with_name('monitor_window.pyw')))
        with tempfile.TemporaryDirectory() as folder:
            root = tk.Tk()
            w = ui['MonitorWindow'](root, ui['EmptyMockMonitor'],
                                    dict(no_tray=True, placement_file=Path(folder)/'layout.json'))
            root.after_cancel(w._poll_after)
            try:
                row = record('a', 'Codex → DSH', '检查')
                row['updated'] = time.time()
                root.update()
                for status, result, expected in [
                        ('执行中', '', '（暂无结果）'),
                        ('已取消', '', '已取消 · 执行端未生成最终答复'),
                        ('已取消', '已有答复', '已有答复')]:
                    row.update(status=status, result=result)
                    w._apply_tasks(ui['normalize_snapshot']([row]))
                    self.assertEqual(w._result_text.get('1.0','end').strip(), expected)
                    self.assertEqual(w._results.raw_text, result)
            finally:
                w._shutdown()

    def test_menu_actions_chain_and_reopen(self):
        ui=runpy.run_path(str(Path(__file__).with_name('monitor_window.pyw')))
        raw=[record('new','Gemini → DSH','第二次'),record('old','Codex → Gemini','原任务')]
        for row in raw:
            row['updated'] = time.time()
        raw[0]['parent_id']='old'
        raw[0]['result']=json.dumps(dict(summary='求解完毕',commands_run=['验证 1'],verification_passed=True),ensure_ascii=False)
        with tempfile.TemporaryDirectory() as d:
            opts={'no_tray':True,'placement_file':Path(d)/'layout.json'}
            for first in (True,False):
                root=tk.Tk();w=ui['MonitorWindow'](root,ui['EmptyMockMonitor'],opts)
                root.after_cancel(w._poll_after)
                try:
                    root.geometry('900x630+22000+22000');root.update()
                    w._apply_tasks(ui['normalize_snapshot'](raw))
                    if first:
                        w._tree.selection_set('old');w._on_tree_select()
                        w._set_card_pref('pinned')
                        with patch.object(ui['simpledialog'],'askstring',return_value='长期仿真'):
                            w._set_card_pref('name')
                        self.assertEqual([w._tree._resolve(k) for k in w._tree.keys],['old'])
                        self.assertIn('Codex → Gemini → DSH',w._tree.records['old'][1])
                        self.assertEqual(w._tree._round_numbers, {'old':1, 'new':1})
                        w._update_meta()
                        self.assertIn('1 项任务',w._list_count.cget('text'))
                        self.assertIn('长期仿真',w._summary.get('1.0','end'))
                        w._tree.selection_set('new');w._on_tree_select()
                        self.assertIn('验收摘要',w._result_text.get('1.0','end'))
                        self.assertEqual(w._results.raw_text,raw[0]['result'])
                        w._results.toggle_receipt(True)
                        self.assertIn(raw[0]['result'], w._result_text.get('1.0','end'))
                        w._results.toggle_receipt(False)
                        w._set_card_pref('hidden')
                    self.assertEqual([w._tree._resolve(k) for k in w._tree.keys],['old'])
                    self.assertIn('长期仿真',w._tree.records['old'][2])
                    self.assertIn('Gemini → DSH',w._chain_text.get('1.0','end'))
                    self.assertEqual(w._notebook.tab(w._chain_page,'state'),'normal')
                    if not first:
                        w._toggle_hidden()
                        self.assertEqual([w._tree._resolve(k) for k in w._tree.keys],['new'])
                        w._set_card_pref('hidden')
                        w._toggle_hidden()
                        w._tree.reveal('new')
                        self.assertEqual(w._tree.keys[1:],['old','new'])
                finally:
                    w._shutdown()
