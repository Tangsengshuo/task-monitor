import json
import queue
import runpy
import sqlite3
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from monitor_backend import (CODEX, GEMINI, PARALLEL, RETURNED, Monitor, associate,
                             codex_child, gemini_child, gemini_parent, new_tasks, receipt)


def task(key="1", prompt="相同任务", model=""):
    return new_tasks("Codex", key, GEMINI, {"task":prompt, "model":model}, 1000)[0]


def child(prompt="相同任务"):
    return dict(target=GEMINI, prompt=prompt, start=1002, model="reported", cwd="", events=[])


class CorrelationTests(unittest.TestCase):
    def test_quota_workspace_hidden_in_live_snapshot_and_persisted_history(self):
        import monitor_agy
        from monitor_archive import History
        from unittest.mock import patch
        from urllib.parse import quote

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", LOCALAPPDATA=folder):
            base = Path(folder)
            work = base / "AntigravityQuotaTrigger" / "workspace"
            uri = work.as_uri()
            if work.drive:
                uri = uri.replace(work.drive, quote(work.drive, safe=""))
            self.assertEqual(Path(monitor_agy.workspace(json.dumps([uri]))), work)
            def row(key, target, cwd, prompt="只回复 OK"):
                return dict(task(key, prompt), id=key, target=target, cwd=str(cwd), child_id=key)
            probes = [row("bridge", GEMINI, work), row("journal", "agy_cli", work),
                      row("legacy", GEMINI, Path(tempfile.gettempdir()) / "agy-quota-example")]
            if work.drive:
                probes.append(row("old-uri", "agy_cli", chr(92) + str(work)))
            normal = [row("manual", GEMINI, base / "project"), row("other", GEMINI, work, "检查日志"),
                      row("unknown", GEMINI, ""), row("reverse", CODEX, work)]
            archive = base / "history.sqlite3"
            History(archive).merge(probes + normal)
            for snapshot in (probes + normal, History(archive).merge([])):
                self.assertEqual({t["id"] for t in monitor_agy.visible_tasks(snapshot)}, {t["id"] for t in normal})
            self.assertEqual(len(History(archive).merge([])), len(probes + normal))

    def test_requested_and_reported_are_independent(self):
        t = task(model="requested")
        associate([t],[child()],1004)
        self.assertEqual((t["requested_model"],t["reported_model"]),("requested","reported"))

    @unittest.skipUnless(Path.cwd().drive, "Windows long path prefixes")
    def test_extended_workspace_paths_match_only_the_same_project(self):
        for folder, extended in [(r"C:\Projects\One", r"\\?\C:\projects\one"),
                                 (r"\\server\share\One", r"\\?\UNC\server\share\One")]:
            a = dict(task("A"), cwd=folder)
            b = dict(task("B"), cwd=folder+"2")
            associate([a, b], [dict(child(), cwd=extended)], 1004)
            self.assertEqual((a["reported_model"], b["reported_model"]), ("reported", ""))

    def test_simultaneous_identical_tasks_do_not_exchange_models(self):
        a,b = task("A"),task("B")
        associate([a,b],[child(),child()],1004)
        self.assertNotEqual(a["id"],b["id"])
        self.assertFalse(a["reported_model"] or b["reported_model"])

    def test_unrelated_similar_text_is_ignored(self):
        t = task()
        associate([t],[child("类似任务")],1004)
        self.assertFalse(t["reported_model"])

    def test_late_duplicate_does_not_change_prior_result(self):
        t = task()
        receipt([t],"[antigravity_agent | test]\nfirst",1010)
        c = dict(child(),start=1020)
        associate([t],[c],1050)
        self.assertEqual(t["status"],RETURNED)
        self.assertFalse(t["reported_model"])

    def test_backend_reply_does_not_claim_host_delivery(self):
        t = task()
        associate([t],[dict(child(),reply_time=1003)],1004)
        self.assertEqual(t["status"],"等待回传")

    def test_missing_receipt_is_not_a_timeout(self):
        t = task()
        associate([t],[],9999)
        self.assertEqual(t["status"],"状态待确认")

    def test_failure_timeout_cancel_and_answer_mentioning_error(self):
        for output,status,expected in [
            ("antigravity_agent timed out after 10s", "failed","已超时"),
            ("tool call error: tool call failed for `agent-bridge/antigravity_agent`\n\nCaused by:\n    timed out awaiting tools/call after 300s", "failed", "回执超时"),
            ("antigravity_agent failed (read): exit 2","completed","失败"),
            ("", "cancelled","已取消"),
            ("[antigravity_agent | ok]\nThe prior run timed out.", "completed",RETURNED),
        ]:
            with self.subTest(status=status,output=output):
                t = task()
                receipt([t],output,1010,status)
                self.assertEqual(t["status"],expected)

    def test_track_original_child_after_receipt_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            m = Monitor(d, live_reader=lambda:[("pid",1001,"相同任务","")])
            t = task()
            receipt([t],"tool call error: bridge\n timed out awaiting tools/call after 300s",1300,"failed")
            def snapshot(c, now):
                row = dict(t, events=list(t["events"]))
                m._live([row], now)
                associate([row],[c],now)
                return row
            c = child()
            live = snapshot(c,1301)
            self.assertEqual(live["status"],"执行中")
            m.live_reader = lambda:[]
            c["events"] = [dict(time=1350,text="调用 read_file")]
            unknown = snapshot(c,1400)
            self.assertEqual(unknown["status"],"状态待确认")
            self.assertIn("最近进展",unknown["activity"])
            c["reply_time"] = 1450
            done = snapshot(c,1451)
            self.assertEqual(done["status"],"执行端已回复")
            self.assertEqual(live["id"],done["id"])

    def test_display_suppresses_only_superseded_host_timeout(self):
        from monitor_backend import finish_timeline
        failure = "tool call error: bridge\n timed out awaiting tools/call after 300s"
        def display(output, *, live=False, child_record=None):
            row = task()
            receipt([row], output, 1300, "failed")
            row["live_process"] = live
            associate([row], [child_record] if child_record else [], 1310)
            finish_timeline(row)
            return row
        marker = "回执超时 · 发起端工具回执"
        for row in (display(failure, live=True),
                    display(failure, child_record=dict(child(), events=[dict(time=1305,text="调用 read_file")]))):
            self.assertNotIn(marker, [e["text"] for e in row["events"]])
            self.assertNotIn("超时", row["activity"])
            self.assertEqual(row["result"], "")
        self.assertEqual(display(failure, live=True)["status"], "执行中")
        unresolved = display(failure)
        self.assertIn(marker, [e["text"] for e in unresolved["events"]])
        for output,state in [("antigravity_agent timed out after 300s","已超时"),("antigravity_agent failed (exit 1)","失败")]:
            row = display(output, live=True)
            self.assertEqual(row["status"], state)
            self.assertEqual(row["result"], output)
            self.assertIn(state+" · 发起端工具回执", [e["text"] for e in row["events"]])

    def test_cli_print_timeout_is_execution_timeout(self):
        t = task()
        receipt([t], 'antigravity_agent failed (exit 3)\nAGY_ERROR: {"reason":"print_timeout"}',1300,"failed")
        self.assertEqual(t["status"],"已超时")

    def test_mixed_parallel_results_keep_original_job_indices(self):
        args = {"jobs":[{"agent":GEMINI,"task":"A"},{"agent":"claude_agent","task":"B"},
                        {"agent":GEMINI,"task":"C"}]}
        batch = new_tasks("Codex","call",PARALLEL,args,1000)
        receipt(batch,"parallel_agents: 3 job(s)\n===== job 0: antigravity_agent =====\n[antigravity_agent | ok]\nA\n===== job 1: claude_agent =====\nB\n===== job 2: antigravity_agent =====\nantigravity_agent failed (read)",1010)
        self.assertEqual([t["status"] for t in batch],[RETURNED,"失败"])
        self.assertEqual(batch[0]["result"].splitlines()[-1],"A")

    def test_provisional_id_survives_receipt(self):
        with tempfile.TemporaryDirectory() as d:
            m = Monitor(d,live_reader=lambda:[("pid",1001,"相同任务","")])
            live = []
            m._live(live,1002)
            m.live_reader = lambda:[]
            t = task()
            receipt([t],"[antigravity_agent | ok]\n完成",1005)
            verified = [t]
            m._live(verified,1006)
            self.assertEqual(verified[0]["id"],live[0]["id"])
            self.assertEqual(len(verified),1)


class SourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.when = datetime.now(timezone.utc).isoformat()

    def log(self, file, entries):
        path = self.home/file
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text("".join(json.dumps(x,ensure_ascii=False)+"\n" for x in entries),encoding="utf-8")
        return path

    def test_receipt_timeout_recovers_confirmed_edits_and_final_reply(self):
        path = str(self.home / "demo.py")
        args = dict(name="edit_file", args={"Path":path})
        writes = [{"type":"USER_INPUT","content":"<USER_REQUEST>\nT\n</USER_REQUEST>","created_at":self.when},
                  dict(type="PLANNER_RESPONSE", tool_calls=[args,args,args], created_at=self.when),
                  dict(type="GENERIC", status="ERROR", content=f"Made 1 replacement in {path}.", created_at=self.when),
                  dict(type="GENERIC", status="DONE", content="0 edits", created_at=self.when)]
        def snapshot(rows, live=False):
            c = gemini_child(self.log("run",rows), {"T"})
            t = new_tasks("Codex","call",GEMINI,{"task":"T"},c["start"])[0]
            receipt([t],"tool call error: bridge\n timed out awaiting tools/call after 300s",c["start"]+300,"failed")
            t["live_process"] = live
            associate([t],[c],t["end"]+1)
            return t
        self.assertEqual(snapshot(writes)["status"], "状态待确认")
        writes.append(dict(type="GENERIC", status="DONE",content=f"Made 1 replacement in {path} starting at line 2.", created_at=self.when))
        partial = snapshot(writes)
        self.assertEqual(partial["status"], "已修改文件 · 未回传")
        self.assertIn("demo.py", partial["result"])
        self.assertIn("timed out", partial["receipt_error"])
        self.assertEqual(snapshot(writes, live=True)["status"], "执行中")
        writes.append(dict(type="PLANNER_RESPONSE", status="DONE", content="本地最终答复", created_at=self.when))
        finished = snapshot(writes)
        self.assertEqual((finished["status"], finished["result"]), ("执行端已回复", "本地最终答复"))
        self.assertIn("timed out", finished["receipt_error"])

    def test_gemini_child_excludes_private_thinking_and_next_turn(self):
        p = self.log("child",[
            dict(type="USER_INPUT",created_at=self.when,content="<USER_REQUEST>\nT\n</USER_REQUEST>"),
            dict(type="PLANNER_RESPONSE",created_at=self.when,model="m",thinking="PRIVATE",content="public"),
            dict(type="USER_INPUT",content="unrelated"),
            dict(type="PLANNER_RESPONSE",content="next",model="m2")])
        c = gemini_child(p,{"T"})
        self.assertEqual(c["model"],"m")
        self.assertEqual([e["text"] for e in c["events"]],["public"])

    def test_codex_exec_requires_prompt_and_excludes_non_child_session(self):
        first = dict(type="session_meta",timestamp=self.when,payload={"source":"cli"})
        p = self.log("rollout",[first])
        self.assertIsNone(codex_child(p,{"T"}))

    def test_cross_day_resume_uses_the_matching_turn_model_and_events(self):
        sid = str(uuid.uuid4())
        earlier = "2025-01-02T08:00:00Z"
        path = self.log(".codex/sessions/2025/01/02/rollout-old.jsonl", [
            dict(type="session_meta",timestamp=earlier,payload=dict(source="exec",id=sid)),
            dict(type="event_msg",timestamp=earlier,payload=dict(type="task_started")),
            dict(type="turn_context",payload=dict(model="old-model")),
            dict(type="response_item",payload=dict(type="message",role="user",content=[dict(text="repeat")])),
            dict(type="event_msg",timestamp=earlier,payload=dict(type="task_complete",last_agent_message="first")),
            dict(type="event_msg",timestamp=self.when,payload=dict(type="task_started")),
            dict(type="turn_context",payload=dict(model="gpt-6.3-astra")),
            dict(type="response_item",payload=dict(type="message",role="user",content=[dict(text="repeat")])),
            dict(type="response_item",timestamp=self.when,payload=dict(type="function_call",name="lookup")),
            dict(type="event_msg",timestamp=self.when,payload=dict(type="task_complete",last_agent_message="second")),
            dict(type="event_msg",timestamp=self.when,payload=dict(type="task_started")),
            dict(type="turn_context",payload=dict(model="next-model")),
        ])
        with closing(sqlite3.connect(self.home/".codex/state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,rollout_path)")
            db.execute("INSERT INTO threads VALUES(?,?)", (sid,str(path)))
        call = dict(name="call_mcp_tool", args=dict(ServerName="agent-bridge", ToolName=CODEX,
                    Arguments=json.dumps(dict(task="repeat"))))
        self.log(".gemini/antigravity/brain/chat/.system_generated/logs/transcript_full.jsonl", [
            dict(type="PLANNER_RESPONSE",step_index=1,created_at=self.when,tool_calls=[None,call]),
            dict(type="GENERIC",status="DONE",content="unrelated"),
            dict(type="GENERIC",status="DONE",created_at=self.when,
                 content=f"[codex_agent | ok]\r\nconversation_id={sid}\r\n\r\nsecond")])
        monitor = Monitor(self.home)
        for _ in range(2):
            row, = monitor.snapshot()
            self.assertEqual(row["reported_model"], "gpt-6.3-astra")
            self.assertEqual(row["child_id"],sid)
            self.assertEqual([e["text"] for e in row["events"]].count("调用 lookup"),1)
            self.assertNotIn("first",row["result"])

    def test_invalid_item_cannot_block_later_calls_and_plain_text_receipts(self):
        monitor = Monitor(self.home)
        monitor.history_file.parent.mkdir()
        now = int(time.time()*1000)
        with closing(sqlite3.connect(monitor.history_file)) as db, db:
            db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,created_at_ms,started_at_ms,completed_at_ms,item_json,item_type)")
            for i,kind in enumerate(("commandExecution","agentMessage","mcpToolCall")):
                db.execute("INSERT INTO thread_items VALUES('host','t',?,?,?,?,?,?)", (i,now,now,now,"{",kind))
            call = dict(server="agent-bridge", tool=GEMINI, arguments=dict(task="again"),
                        status="completed", result="answer")
            db.execute("INSERT INTO thread_items VALUES('host','t','ok',?,?,?,?, 'mcpToolCall')",
                       (now,now,now,json.dumps(call)))
        row, = monitor.snapshot()
        self.assertEqual((row["status"],row["result"]), (RETURNED,"answer"))

    def test_background_timeout_uses_execution_budget_and_unconfirmed_is_not_success(self):
        ticket = str(uuid.uuid4())
        call = dict(name="call_mcp_tool", args=dict(ServerName="agent-bridge", ToolName=CODEX,
                    Arguments=dict(task="work", timeout_seconds=1, execution_timeout_seconds=900)))
        for state in ("accepted", "unconfirmed"):
            path = self.log("brain/a/.system_generated/logs/transcript_full.jsonl", [
                dict(type="PLANNER_RESPONSE",created_at=self.when,step_index=1,tool_calls=[call]),
                dict(type="GENERIC",created_at=self.when,status="DONE",
                     content=f"[codex_agent | {state}]\nbridge_delivery_id={ticket}\n\ncheck")])
            row, = gemini_parent(path)
            associate([row], [], row["started"]+400)
            self.assertEqual(row["delivery_id"], ticket)
            self.assertEqual(row["status"], "执行中" if state=="accepted" else "回执待核对")

    def test_gemini_ordinary_chats_and_mentions_are_not_dispatches(self):
        p = self.log("brain/one/.system_generated/logs/transcript_full.jsonl",[
            dict(type="USER_INPUT",content="请用 agent-bridge"),
            dict(type="PLANNER_RESPONSE",tool_calls=[{"name":"read_file","args":{"Path":"codex_agent.json"}}]),
            dict(type="GENERIC",status="DONE",content="codex_agent"),
        ])
        self.assertEqual(gemini_parent(p),[])

    def test_gemini_desktop_receipt_reads_peer_only_from_bridge_header(self):
        peer = "00000000-0000-4000-8000-000000000001"
        ticket = "00000000-0000-4000-8000-000000000002"
        call = dict(name="call_mcp_tool", args=dict(ServerName="agent-bridge", ToolName=CODEX, Arguments={"task":"ping"}))
        for fields, expected_ticket in [(f"conversation_id={peer}",None),
                                        (f"conversation_id={peer}\nbridge_delivery_id={ticket}",ticket)]:
            header = "[codex_agent | ok]\n" + fields
            path = self.log("brain/one/.system_generated/logs/transcript_full.jsonl", [
                dict(type="PLANNER_RESPONSE",step_index=1,created_at=self.when,tool_calls=[call]),
                dict(type="GENERIC",status="DONE",created_at=self.when,
                     content=header+"\n\nanswer\nconversation_id="+ticket+"\nbridge_delivery_id="+peer)])
            task = gemini_parent(path)[0]
            self.assertEqual(task["status"], RETURNED)
            self.assertEqual(task.get("verified_peer"), peer)
            self.assertEqual(task.get("delivery_id"), expected_ticket)

    def test_gemini_background_receipt_is_not_a_final_reply(self):
        from monitor_chains import reconcile_cards
        ticket = "00000000-0000-4000-8000-000000000002"
        call = dict(name="call_mcp_tool",args=dict(ServerName="agent-bridge",ToolName=CODEX,Arguments={"task":"ping"}))
        path = self.log("brain/one/.system_generated/logs/transcript_full.jsonl", [
            dict(type="PLANNER_RESPONSE",step_index=1,created_at=self.when,tool_calls=[call]),
            dict(type="GENERIC",status="DONE",created_at=self.when,
                 content=f"[codex_agent | accepted]\nbridge_delivery_id={ticket}\n\nPoll codex_result.")])
        row, = gemini_parent(path)
        self.assertEqual((row["status"],row["end"],row["result"],row["delivery_id"]),("执行中",0,"",ticket))
        for state in ("执行端已回复","回执待核对","失败","已返回发起端"):
            peer = dict(row,id="peer/"+ticket,status=state,activity=state,result="receipt",end=row["started"]+1)
            merged, = reconcile_cards([row,peer])
            self.assertEqual((merged["status"],merged["result"]),(state,"receipt"))

    def test_gemini_partial_tail_recovers_and_uses_host_completion_time(self):
        call = dict(name="call_mcp_tool",args=dict(ServerName="agent-bridge", ToolName=CODEX,Arguments={"task":"ping"}))
        p = self.log("brain/one/.system_generated/logs/transcript_full.jsonl",[
            dict(type="PLANNER_RESPONSE",step_index=4,created_at=self.when,tool_calls=[call])])
        tail = json.dumps(dict(type="GENERIC",status="DONE",created_at=self.when,
            content="Completed At: 2026-11-23T15:01:07Z\n[codex_agent | ok]\npong")).encode()
        with p.open("ab") as f: f.write(tail[:9])
        self.assertEqual(gemini_parent(p)[0]["status"],"已派出")
        with p.open("ab") as f: f.write(tail[9:])
        t = gemini_parent(p)[0]
        self.assertEqual((t["status"],t["result"]),(RETURNED,"[codex_agent | ok]\npong"))
        self.assertEqual(t["end"],datetime(2026,11,23,15,1,7,tzinfo=timezone.utc).timestamp())

    def test_database_missing_is_not_created(self):
        m = Monitor(self.home)
        self.assertEqual(m.snapshot(),[])
        self.assertTrue(m.warnings)
        self.assertFalse(m.history_file.exists())

    def test_host_chat_completion_after_timeout_and_multiple_dispatches(self):
        m = Monitor(self.home)
        m.history_file.parent.mkdir()
        now = int(time.time()*1000) - 10000
        with closing(sqlite3.connect(m.history_file)) as db:
            db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,created_at_ms,started_at_ms,completed_at_ms,item_json,item_type,updated_at_ordinal)")
            def add(turn, key, offset, item, typ, complete=True):
                at = now+offset
                db.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?,?,?,?)",
                           ("host",turn,key,at,at,at if complete else None,json.dumps(item),typ,offset))
                db.commit()
            def message(turn,key,offset,phase,text,complete=True):
                add(turn,key,offset,dict(phase=phase,text=text),"agentMessage",complete)
            failure = "tool call error: bridge\n timed out awaiting tools/call after 300s"
            call = dict(server="agent-bridge",tool=GEMINI,arguments={"task":"sample"},
                        status="failed",error={"message":failure})
            add("one","call",10,call,"mcpToolCall")
            message("one","progress",20,"commentary","正在核对")
            message("other","unrelated",30,"final_answer","别轮答复")
            message("one","final",40,"final_answer","同轮答复",False)
            pending = m.snapshot()[0]
            self.assertEqual(pending["status"], "状态待确认")
            self.assertNotIn("超时", pending["activity"])
            self.assertEqual(pending["result"], "")
            self.assertNotIn("回执超时 · 发起端工具回执", [e["text"] for e in pending["events"]])
            db.execute("UPDATE thread_items SET completed_at_ms=?,updated_at_ordinal=41 WHERE item_id='final'",(now+41,))
            db.commit()
            t = m.snapshot()[0]
            self.assertEqual((t["status"],t["result"],t["receipt_error"]),("发起端已答复","同轮答复",failure))
            self.assertEqual(t["events"][-1],dict(time=(now+41)/1000,text="发起端本轮最终答复\n同轮答复"))
            self.assertEqual(t["events"],m.snapshot()[0]["events"])
            self.assertNotIn("别轮答复",str(t["events"]))
            add("one","second",15,call,"mcpToolCall")
            for t in m.snapshot():
                self.assertEqual(t["status"],"状态待确认")
                self.assertEqual(t["events"][-1]["text"],"发起端本轮最终答复\n同轮答复")
                self.assertEqual(t["result"],failure)

    def test_existing_row_can_finish_without_a_new_row_id(self):
        m = Monitor(self.home)
        m.history_file.parent.mkdir()
        with closing(sqlite3.connect(m.history_file)) as db:
            db.execute("create table thread_items(thread_id,item_id,created_at_ms,started_at_ms,completed_at_ms,item_json,item_type)")
            call = dict(server="agent-bridge",tool=GEMINI,arguments=None,status="inProgress")
            now = int(time.time()*1000)
            db.execute("insert into thread_items values(?,?,?,?,?,?,?)",("host","call",now,now,None,json.dumps(call),"mcpToolCall"))
            db.commit()
            self.assertEqual(m.snapshot(), [])
            call["arguments"] = {"task":"abc"}
            db.execute("update thread_items set item_json=?", (json.dumps(call),))
            db.commit()
            self.assertEqual(m.snapshot()[0]["status"],"已派出")
            call.update(status="completed",result={"content":[{"type":"text","text":"[antigravity_agent | ok]\nabc"}]})
            db.execute("update thread_items set completed_at_ms=?,item_json=?",(now+4000,json.dumps(call)))
            db.commit()
            self.assertEqual(m.snapshot()[0]["status"],RETURNED)
            self.assertEqual(len(m.snapshot()),1)


class DshHistoryTests(unittest.TestCase):
    def test_followup_keeps_all_paragraphs_and_a_bad_record_is_isolated(self):
        import json
        import tempfile
        import zstandard
        from unittest.mock import patch
        from monitor_dsh import rows
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp)
            tasks=home/'codex-bridge/tasks'
            tasks.mkdir(parents=True)
            for sid in ('good','corrupt'):
                (tasks/(sid+'.json')).write_text(json.dumps(dict(task_id=sid,session_id=sid,
                    source_client='Gemini',workspace=tmp,title=sid,created_at='2025-01-01T00:00:00Z')))
                folder=home/'sessions'/'project'/sid
                folder.mkdir(parents=True)
                (folder/'session.v3.jsonl.zstd').write_bytes(b'invalid frame')
            def prompt(text,seq):
                return dict(seq=seq,time=1000*seq,type='user/message',
                            data={'source':{'kind':'user'},'content':[{'type':'text','text':text}]})
            messages=[prompt('first',1),prompt('继续原授权范围、Codex 方案与验收条件。[CODEX_HANDOFF]。\n\nfirst paragraph\n\nsecond paragraph',2)]
            data='\n'.join(json.dumps(m) for m in messages)+'\n{"unfinished"'
            (home/'sessions/project/good/session.v3.jsonl.zstd').write_bytes(zstandard.ZstdCompressor().compress(data.encode()))
            with patch('monitor_dsh.dsh_home',return_value=home):
                observed=rows(0)
            self.assertEqual([r['prompt'] for r in observed],['first','first paragraph\n\nsecond paragraph'])
            self.assertTrue(all(r['direction']=='Gemini → DSH' for r in observed))


class QuotaTests(unittest.TestCase):
    def test_agy_epoch_is_an_unspecified_reset(self):
        from monitor_quota import agy_rows
        data = {'name':'Claude and GPT models', 'buckets':[
            {'window':'5h', 'remaining_fraction':1, 'reset_time':'1970-01-01T00:00:00Z'},
            {'window':'weekly', 'remaining_fraction':.14, 'reset_time':'2030-01-01T00:00:00Z'}]}
        hourly, weekly = agy_rows({'groups':[data]})
        self.assertEqual((hourly.remaining, hourly.reset), ('100%', None))
        self.assertGreater(weekly.reset, 0)

    def test_small_balance_is_distinct_from_zero_and_full(self):
        from monitor_quota import agy_rows
        values = (0, .002, .999, 1)
        rows = agy_rows({'groups': [{'buckets': [{'remaining_fraction': v} for v in values]}]})
        self.assertEqual([r.remaining for r in rows], ['0%', '<1%', '>99%', '100%'])
        self.assertEqual([r.remaining_percent for r in rows], [100 * v for v in values])

    def test_codex_uses_reported_window_and_preserves_zero(self):
        from monitor_quota import codex_rows
        rows = codex_rows({'rateLimits': {'primary': {'usedPercent': 100, 'windowDurationMins': 10080},
                                          'secondary': None, 'credits': {'balance': '0'}}})
        self.assertEqual([(row.window, row.remaining) for row in rows], [('每周', '0%'), ('积分', '0')])

    def test_grouped_quotas_and_missing_data(self):
        from monitor_quota import agy_rows
        rows = agy_rows({'groups': [{'name': 'Claude and GPT models', 'buckets': [
            {'window': '5h', 'remaining_fraction': 0, 'reset_time': '2026-11-24T00:00:00Z'},
            {'window': 'weekly'}, {'window': 'other', 'disabled': True}]}]})
        self.assertEqual([(r.group, r.remaining) for r in rows],
                         [('Claude/GPT', '0%'), ('Claude/GPT', '未报告'), ('Claude/GPT', '停用')])
        self.assertIsNotNone(rows[0].reset)

    def test_failed_refresh_marks_prior_value_and_later_success_replaces_it(self):
        from monitor_quota import QuotaFeed, Bucket
        feed = QuotaFeed({})
        rows = [Bucket('Codex', '每周', '79%')]
        feed.inbox.put(('Codex', rows, '', 10))
        feed.tick()
        feed.inbox.put(('Codex', [], '查询超时', 20))
        feed.tick()
        self.assertEqual(feed.samples['Codex'], (rows, 10, '查询超时'))
        feed.inbox.put(('Codex', [], '', 30))
        feed.tick()
        self.assertEqual(feed.samples['Codex'], ([], 30, ''))


class WindowTests(unittest.TestCase):
    def tearDown(self):
        # Tk interpreters from closed test windows must be finalized on their GUI thread.
        import gc
        gc.collect()

    def test_task_colors_follow_theme_and_return_to_normal_after_reading(self):
        import tkinter as tk
        from tkinter import ttk
        from monitor_widgets import _luminance
        root = tk.Tk()
        win = self.ui['MonitorWindow'](root, self.ui['EmptyMockMonitor'], {'no_tray': True})
        root.after_cancel(win._poll_after)
        try:
            root.geometry('720x750+22000+22000')
            root.update()
            a = task('a')
            a.update(status=RETURNED, end=time.time()+1, result='回传结果')
            win._apply_tasks(self.ui['normalize_snapshot']([a]))
            root.update()
            tree, summary = win._tree, win._summary
            tree.reveal(a['id'])
            root.update()
            def verify(read):
                role = 'good' if read else 'unread'
                paint = tree.palette[role]
                plate, = tree.find_withtag('plate')
                self.assertEqual(tree.itemcget(plate, 'fill'), paint.surface)
                self.assertEqual(tree.itemcget(plate, 'outline'), tree.selection_outline)
                self.assertEqual(bool(tree.find_withtag('unread')), not read)
                self.assertTrue(summary.tag_ranges(role))
                self.assertEqual(summary.tag_cget(role, 'foreground'), paint.ink)
                for style in tree.palette.values():
                    light, dark = sorted((_luminance(style.ink), _luminance(style.surface)), reverse=True)
                    self.assertGreaterEqual((light + .05)/(dark + .05), 4.5)
            verify(False)
            original = tree.palette.copy()
            style = ttk.Style(root)
            style.theme_create('monitor-test-light', parent=style.theme_use(), settings={
                '.': {'configure': {'foreground': '#24232b', 'focuscolor': '#86476f'}},
                'Card.TFrame': {'configure': {'background': '#f5f0e9'}},
                'Tool.TButton': {'configure': {'foreground': '#615866'},
                                 'map': {'foreground': [('active', '#37608f')]}},
            })
            style.theme_use('monitor-test-light')
            root.update()
            verify(False)
            self.assertEqual(tree.palette['good'].surface, '#f5f0e9')
            self.assertNotEqual(tree.palette['unread'].surface, tree.palette['good'].surface)
            for key in tree.palette:
                self.assertNotEqual(original[key], tree.palette[key], key)
            win._on_tree_select()
            root.update()
            verify(True)
            self.assertEqual(win._notebook.index('current'), 1)
        finally:
            win._shutdown()

    def test_font_faces_and_summary_reflow_at_sidebar_width(self):
        import tkinter as tk
        from tkinter import font, ttk
        root = tk.Tk()
        root.geometry('420x1100+22000+22000')
        win = self.ui['MonitorWindow'](root, self.ui['EmptyMockMonitor'], {'no_tray': True})
        root.after_cancel(win._poll_after)
        try:
            root.geometry('420x1100+22000+22000')
            root.update()
            entry = dict(task('font-layout'), updated=time.time())
            model = 'example-model-extended'
            entry.update(title='示例任务 Windows Codex ↔ Gemini 检查长标题在不同窗口宽度下自动换行',
                         reported_model=model, requested_model=model, activity='已收到本次任务回执')
            win._apply_tasks(self.ui['normalize_snapshot']([entry]))
            root.update()
            summary = win._summary
            def pos(text):
                index = summary.search(text, '1.0', 'end')
                self.assertTrue(index)
                box = summary.bbox(index)
                self.assertIsNotNone(box, text)
                return box[:2]
            self.assertGreater(pos('指定型号')[1], pos('实际模型')[1])
            self.assertEqual(pos('指定型号')[0], pos('实际模型')[0])
            self.assertIsNotNone(summary.bbox('end-2c'))
            root.geometry('880x650+22000+22000')
            root.update()
            self.assertEqual(pos('指定型号')[1], pos('实际模型')[1])
            self.assertIsNotNone(summary.bbox('end-2c'))
            win._prompt_text._build_menu()
            win._get_tree_menu()
            specs = {str(n) for n in font.names(root) if n.startswith('Tk') and n.endswith('Font')}
            styles = ttk.Style(root)
            def inspect(widget):
                if 'font' in tk.Misc.keys(widget):
                    specs.add(str(widget.cget('font')))
                if isinstance(widget, ttk.Widget):
                    specs.add(str(styles.lookup(widget.cget('style') or widget.winfo_class(), 'font')))
                if isinstance(widget, tk.Text):
                    specs.update(str(widget.tag_cget(tag, 'font')) for tag in widget.tag_names())
                if isinstance(widget, tk.Canvas):
                    specs.update(str(widget.itemcget(i, 'font')) for i in widget.find_all() if widget.type(i) == 'text')
                for child in widget.winfo_children():
                    inspect(child)
            inspect(root)
            for spec in specs - {''}:
                for ch, expected in [('A', {'Times New Roman'}), ('8', {'Times New Roman'}), ('额', {'宋体', 'SimSun'})]:
                    self.assertIn(root.tk.call('font', 'actual', spec, '-family', '--', ch), expected, (spec, ch))
        finally:
            win._shutdown()

    @classmethod
    def setUpClass(cls):
        cls.ui = runpy.run_path(str(Path(__file__).with_name("monitor_window.pyw")))

    def test_home_quota_windows_and_responsive_cards(self):
        import tkinter as tk
        from monitor_quota import Bucket
        root = tk.Tk()
        root.geometry('+22000+22000')
        win = self.ui['MonitorWindow'](root, self.ui['EmptyMockMonitor'], {'no_tray': True})
        root.after_cancel(win._poll_after)
        try:
            root.geometry('600x590+22000+22000')
            root.update()
            strip = win._quota_strip
            source = {'Codex': ([Bucket('默认组', '每周', '79%', group_id='codex')], 1, ''),
                      '反重力': ([Bucket('Gemini', '每周', '0%'), Bucket('Gemini', '5 小时', '83%'),
                                 Bucket('Claude/GPT', '5 小时', '39%', 1)], 1, '')}
            strip.update_samples(source, '读取中')
            codex, gemini, claude = (strip.dials[g] for g in ('Codex','Gemini','Claude/GPT'))
            dsh = strip.dials['DSH']
            source['DSH'] = ([Bucket('DSH',p,v) for p,v in zip(('5 小时','每周','每月'),('82%','70%','64%'))], 2, '')
            strip.update_samples(source, '读取中')
            self.assertEqual([dsh.itemcget(k,'text') for k in dsh.find_withtag('value')], ['82%', '70%'])
            self.assertEqual(len(dsh.find_withtag('track')), 2)
            from types import SimpleNamespace
            win._quota = SimpleNamespace(samples=source)
            win._draw_quota()
            self.assertTrue(any(tuple(win._quota_tree.item(k, 'values'))[:3] == ('DSH','每月','64%')
                                for k in win._quota_tree.get_children()))
            win._quota = None
            def values(dial):
                return [dial.itemcget(i, 'text') for i in dial.find_withtag('value')]
            self.assertEqual(values(codex), ['79%'])
            self.assertEqual(len(codex.find_withtag('track')), 1)
            self.assertEqual(codex.itemcget(codex.find_withtag('fill')[0], 'outline'), self.ui['UI_VIOLET'])
            self.assertEqual(values(gemini), ['83%', '0%'])
            outer, inner = gemini.find_withtag('track')
            self.assertLess(gemini.coords(outer)[0], gemini.coords(inner)[0])
            arc, = gemini.find_withtag('fill')
            self.assertAlmostEqual(float(gemini.itemcget(arc, 'extent')), -83 * 3.6, places=3)
            self.assertEqual(values(claude), ['39%'])
            self.assertIn('上次', strip.headers['Claude/GPT'].cget('text'))
            source['Codex'] = ([Bucket('Codex','5 小时','100%'), Bucket('Codex','每周','0%')], 2, '')
            strip.update_samples(source, '读取中')
            self.assertEqual(values(codex), ['100%', '0%'])
            self.assertEqual(len(codex.find_withtag('track')), 2)
            self.assertEqual(codex.type(codex.find_withtag('fill')[0]), 'oval')
            strip.update_samples({}, '读取中')
            self.assertFalse(codex.find_withtag('track'))
            win._apply_tasks(self.ui['normalize_snapshot']([dict(task(str(i)), updated=time.time()) for i in range(18)]))
            cards = win._tree
            self.assertEqual(cards.columns, 2)
            cards._click(Mock(x=cards.winfo_width() * 3 // 4, y=20))
            root.update()
            self.assertEqual(win._selected_id, cards._resolve(cards.keys[1]))
            cards._navigate(Mock(keysym='End'))
            root.update()
            self.assertGreater(cards.yview()[0], 0)
            self.assertEqual(win._selected_id, cards._resolve(cards.keys[-1]))
            root.geometry('420x400+22000+22000')
            root.update()
            self.assertEqual(cards.columns, 1)
            self.assertEqual(win._selected_id, cards._resolve(cards.keys[-1]))
        finally:
            win._shutdown()

    def test_icon_supplies_native_small_and_large_sizes(self):
        from PIL import Image
        with Image.open(self.ui["APP_ICON"]) as asset:
            for side in (16, 20, 24, 32, 40, 48, 64, 128, 256):
                self.assertIn((side, side), asset.ico.sizes())
                icon = asset.ico.getimage((side, side)).convert("RGBA")
                self.assertEqual(icon.getchannel("A").getextrema(), (0, 255))

    def test_worker_exits_and_delivers_warnings(self):
        class Source:
            warnings = ["来源暂不可读"]
            def snapshot(self):
                return [task()]
        q = queue.Queue()
        w = self.ui["BackendWorker"](Source,1,q)
        w.start()
        try:
            w.request_poll()
            r = q.get(timeout=5)
            self.assertTrue(r.ok)
            self.assertEqual(r.error,Source.warnings[0])
            self.assertEqual(r.tasks[0].prompt,"相同任务")
        finally:
            w.stop()
            w.join(3)
        self.assertFalse(w.is_alive())

    def test_second_instance_signals_existing_process(self):
        key = "AgentMonitor.Test."+uuid.uuid4().hex
        a,b = self.ui["SingleInstance"](key),self.ui["SingleInstance"](key)
        try:
            self.assertTrue(a.acquired)
            self.assertFalse(b.acquired)
            self.assertTrue(b.signal_show())
            self.assertTrue(a.poll_show())
        finally:
            b.release()
            a.release()

    def test_reconnect_still_works_after_repeated_successes(self):
        win = Mock()
        win._closed = False
        win._generation = 14
        win._rebuilds = 12
        win._retiring_workers = [Mock()]
        win._retiring_workers[0].is_alive.return_value = False
        win._worker.is_alive.return_value = True
        self.ui['MonitorWindow']._on_reconnect(win)
        win._worker.stop.assert_called_once()
        win._start_worker.assert_called_once()
        self.assertEqual(win._generation, 15)

    def test_read_only_details_allow_window_shortcuts(self):
        key_handler = self.ui["ReadOnlyText"]._on_key
        for symbol,state in (("q",4),("F5",0),("Escape",0)):
            self.assertIsNone(key_handler(None,Mock(keysym=symbol,state=state)))
        self.assertEqual(key_handler(None,Mock(keysym="v",state=4)),"break")

    def test_close_quits_without_hiding(self):
        win = Mock()
        self.ui['MonitorWindow']._on_close_request(win)
        win._shutdown.assert_called_once()
        win.root.withdraw.assert_not_called()

    def test_widget_geometry_and_settings_restore(self):
        import tkinter as tk
        import ctypes
        with tempfile.TemporaryDirectory() as folder:
            options = {'no_tray': True, 'placement_file': Path(folder) / 'layout.json'}
            for attempt in range(2):
                root = tk.Tk()
                win = self.ui['MonitorWindow'](root, self.ui['EmptyMockMonitor'], options)
                try:
                    root.update()
                    layout = win._placement
                    if not attempt:
                        layout.place(layout.fit((84, 96, 470, 540)))
                        root.update()
                        def drag(edge, dx, dy):
                            layout._begin(Mock(x_root=200, y_root=200), edge)
                            layout._motion(Mock(x_root=200+dx, y_root=200+dy))
                            root.update()
                            layout._release(None)
                            root.update()
                        x, y, w, h = layout.current()
                        drag('', 17, 19)
                        drag('se', 8, 11)
                        expected = (x+17, y+19, w+8, h+11)
                        self.assertEqual(layout.current(), expected)
                        self.assertFalse(win._statusbar.winfo_ismapped())
                        win._handle_ui_action('lock')
                        win._handle_ui_action('statusbar')
                        win._handle_ui_action('toggle_top')
                        drag('', 35, 8)
                        drag('nw', 7, 2)
                    self.assertEqual(layout.current(), expected)
                    self.assertTrue(layout.locked)
                    self.assertTrue(layout.topmost)
                    self.assertTrue(win._statusbar.winfo_ismapped())
                    hwnd = ctypes.c_void_p(int(root.wm_frame(), 0))
                    flags = ctypes.windll.user32.GetWindowLongW
                    self.assertFalse(flags(hwnd, -16) & 0x00c00000)  # WS_CAPTION
                    self.assertTrue(flags(hwnd, -20) & 0x80)  # WS_EX_TOOLWINDOW
                    self.assertFalse(flags(hwnd, -20) & 0x40000)  # WS_EX_APPWINDOW
                finally:
                    win._shutdown()

    def test_wide_flip_keeps_content_widths_and_remembers_both_layouts(self):
        import tkinter as tk
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'layout.json'
            path.write_text(json.dumps({'layout': 'wide', 'bounds': [30, 40, 1120, 650]}))
            options = {'mock': True, 'no_tray': True, 'placement_file': path}
            for attempt in range(2):
                root = tk.Tk()
                win = self.ui['MonitorWindow'](root, self.ui['EmptyMockMonitor'], options)
                root.after_cancel(win._poll_after)
                try:
                    root.update()
                    split, quota = win._paned, win._quota_strip
                    cards, details = split._first, split._second
                    def widths():
                        return tuple(w.winfo_width() for w in (quota, cards, details))

                    if not attempt:
                        self.assertTrue(win._menu_state('wide_standard'))
                        win._apply_tasks(self.ui['normalize_snapshot']([dict(task(k), updated=time.time()) for k in ('a','b')]))
                        win._tree.selection_set(win._tree.keys[1])
                        win._on_tree_select()
                        selected = win._selected_id
                        win._notebook.select(2)
                        root.update()
                        standard = widths()
                        self.assertLess(quota.winfo_rootx(), cards.winfo_rootx())
                        self.assertLess(cards.winfo_rootx(), details.winfo_rootx())
                        bounds = win._placement.current()
                        win._toggle_quota()
                        win._handle_ui_action('wide_flipped')
                        root.update()
                        self.assertEqual(win._quota_panel.winfo_rootx(), split.winfo_rootx())
                        win._toggle_quota()
                        root.update()
                        self.assertEqual(widths(), standard)
                        self.assertEqual(win._placement.current(), bounds)
                        self.assertEqual(win._selected_id, selected)
                        self.assertEqual(win._notebook.index('current'), 2)
                        self.assertLess(details.winfo_rootx(), cards.winfo_rootx())
                        self.assertLess(cards.winfo_rootx(), quota.winfo_rootx())
                        split._begin(SimpleNamespace(x_root=150, y_root=100))
                        split._motion(SimpleNamespace(x_root=120, y_root=100))
                        split._release()
                        root.update()
                        flipped_widths = widths()
                        self.assertEqual(flipped_widths[1], standard[1] + 30)
                        win._handle_ui_action('wide_standard')
                        root.update()
                        self.assertEqual(widths(), flipped_widths)
                        win._handle_ui_action('wide_flipped')
                        root.update()
                        win._handle_ui_action('layout_narrow')
                        root.update()
                        self.assertLess(cards.winfo_rooty(), details.winfo_rooty())
                        span = split.winfo_height()
                        split.sashpos(0, int(span * .37))
                        win._remember_split()
                        root.update()
                        narrow_size = cards.winfo_height()
                    else:
                        self.assertTrue(win._menu_state('layout_narrow'))
                        self.assertTrue(win._menu_state('wide_flipped'))
                        self.assertEqual(cards.winfo_height(), narrow_size)
                        win._handle_ui_action('layout_wide')
                        root.update()
                        self.assertEqual(win._placement.current(), bounds)
                        self.assertLess(details.winfo_rootx(), cards.winfo_rootx())
                        self.assertLess(cards.winfo_rootx(), quota.winfo_rootx())
                        self.assertEqual(widths(), flipped_widths)
                finally:
                    win._shutdown()

    def test_switch_layout_with_open_quota_and_restore_preferences(self):
        import tkinter as tk
        from unittest.mock import patch
        cls = self.ui['MonitorWindow']
        # Exercise settings independently of the desktop compositor on test runners.
        with tempfile.TemporaryDirectory() as folder, patch.dict(
                cls._apply_glass.__globals__, apply_glass=Mock(return_value=True)):
            path = Path(folder) / 'layout.json'
            path.write_text(json.dumps({'bounds': [90, 80, 430, 640]}))
            options = {'no_tray': True, 'placement_file': path}
            for attempt in range(3):
                root = tk.Tk()
                win = cls(root, self.ui['EmptyMockMonitor'], options)
                try:
                    # The fixture below owns the snapshot during layout changes.
                    root.after_cancel(win._poll_after)
                    root.update()
                    self.assertEqual(win._menu_state('layout_wide'), attempt == 1)
                    self.assertEqual(win._menu_state('glass'), attempt == 1)
                    win._apply_tasks(self.ui['normalize_snapshot']([dict(task(k), updated=time.time()) for k in ('a','b')]))
                    win._tree.selection_set(win._tree.keys[1])
                    win._on_tree_select()
                    win._notebook.select(2)
                    selected = win._selected_id
                    win._toggle_quota()
                    wide = attempt != 1
                    win._handle_ui_action('layout_wide' if wide else 'layout_narrow')
                    root.update()
                    self.assertTrue(win._quota_panel.winfo_ismapped())
                    self.assertEqual(win._quota_panel.winfo_rootx(), win._paned.winfo_rootx())
                    win._toggle_quota()
                    root.update()
                    self.assertEqual(win._notebook.index('current'), 2)
                    self.assertEqual(win._selected_id, selected)
                    dials = list(win._quota_strip.dials.values())
                    self.assertTrue(all(d.winfo_ismapped() for d in dials))
                    if wide:
                        self.assertLess(dials[-1].winfo_rootx(), win._tree.winfo_rootx())
                        self.assertLess(win._tree.winfo_rootx(), win._summary.winfo_rootx())
                        self.assertEqual(win._tree.columns, 1)
                        self.assertEqual(len({d.winfo_rootx() for d in dials}), 1)
                        self.assertLess(dials[0].winfo_rooty(), dials[-1].winfo_rooty())
                    else:
                        self.assertLess(dials[0].winfo_rootx(), dials[-1].winfo_rootx())
                        self.assertLess(win._tree.winfo_rooty(), win._summary.winfo_rooty())
                    win._handle_ui_action('glass')
                finally:
                    win._shutdown()

    def test_project_search_unread_order_and_profiles_after_restart(self):
        import tkinter as tk
        with tempfile.TemporaryDirectory() as folder:
            options = {'no_tray': True, 'placement_file': Path(folder)/'layout.json'}
            bounds = {'narrow': (50, 60, 450, 760), 'wide': (170, 90, 1030, 520)}
            ratios = {}
            for attempt in range(2):
                root = tk.Tk()
                win = self.ui['MonitorWindow'](root, self.ui['EmptyMockMonitor'], options)
                root.after_cancel(win._poll_after)
                try:
                    root.update()
                    for mode in ('narrow','wide'):
                        win._set_layout(mode)
                        root.update()
                        p = win._paned
                        if not attempt:
                            win._placement.place(bounds[mode])
                            root.update()
                            span = p.winfo_width() if mode == 'wide' else p.winfo_height()
                            win._sash_taken_over()
                            p.sashpos(0, int(span * (.44 if mode == 'wide' else .35)))
                            win._remember_split()
                            ratios[mode] = p.sashpos(0)/span
                        span = p.winfo_width() if mode == 'wide' else p.winfo_height()
                        self.assertEqual(win._placement.current(), bounds[mode])
                        self.assertAlmostEqual(p.sashpos(0)/span, ratios[mode], delta=.01)
                    if attempt:
                        break
                    a,b = task('a'),task('b')
                    base=win._placement.receipts_since+1
                    for i,t in enumerate((a,b)):
                        t.update(status=RETURNED, end=base-i*.5, result='结果'+str(i))
                    a.update(cwd=r'C:\Projects\示例项目',requested_model='Model-X')
                    win._apply_tasks(self.ui['normalize_snapshot']([a,b]))
                    win._open_search()
                    for query in ['示例项目','model-x','结果0']:
                        win._query.set(query)
                        self.assertEqual(list(win._tree.records),[a['id']])
                        self.assertIn(a['id'],win._tree.keys)
                    win._query.set('无匹配')
                    self.assertFalse(win._tree.keys)
                    win._unread_jump.invoke()
                    self.assertEqual(win._selected_id,b['id'])
                    self.assertEqual(win._notebook.index('current'),1)
                    win._unread_jump.invoke()
                    self.assertEqual(win._selected_id,a['id'])
                    self.assertFalse(win._tree.unread)
                finally:
                    win._shutdown()

    def test_result_format_links_and_timeline_expansion(self):
        import tkinter as tk
        from monitor_result_view import ResultView
        from monitor_timeline import TimelineView
        root = tk.Tk()
        root.withdraw()
        try:
            text = tk.Text(root)
            receipt = ResultView(text, int, lambda path: None)
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / '图谱 (A).txt'
                path.write_text('test', encoding='utf-8')
                header = '[antigravity_agent | tool-use: ENABLED | model=example | 20s]'
                body = ('## 分析结果\n- **光强** λ=810 nm, a**2 + b**2\n'
                        '`I_0`\n```python\ny = x**2\n```\n[查看数据](图谱 (A).txt)')
                raw = header + '\r\n' + body
                receipt.render('rec', raw, folder)
                for tag in ('rv_h2', 'rv_list', 'rv_bold', 'rv_code', 'rv_block', 'rv_link'):
                    self.assertTrue(text.tag_ranges(tag), tag)
                self.assertIn('a**2 + b**2', text.get('1.0', 'end'))
                self.assertEqual(receipt.target_at(text.tag_ranges('rv_link')[0]), path.resolve())
                receipt.toggle_receipt(True)
                self.assertIn(header, text.get(*text.tag_ranges('rv_receipt_raw')))
                self.assertFalse(receipt.render('rec', raw, folder))
                self.assertTrue(receipt.expanded)
                self.assertEqual(receipt.raw_text, raw)
                receipt.toggle_receipt(False)
                self.assertFalse(text.tag_ranges('rv_receipt_raw'))
            row = task('late')
            row.update(status='回执超时', result='等待发起端回执超时',
                       events=[(1, '执行端会话已启动'), (2, '回执超时 · 发起端工具回执')])
            event_text = tk.Text(root)
            timeline = TimelineView(event_text, int, str)
            record = self.ui['normalize_snapshot']([row])[0]
            timeline.render(record)
            timeline.show_latest()
            self.assertEqual(event_text.get(*event_text.tag_ranges('detail')).strip(), row['result'])
            record.events.append((3, '后续事件'))
            timeline.render(record)
            self.assertEqual(len(timeline.expanded), 1)
        finally:
            root.destroy()

    def test_glass_slider_preview_save_and_reopen(self):
        import tkinter as tk
        from unittest.mock import patch
        from monitor_glass import DEFAULT_TRANSPARENCY, transparency_percent
        self.assertEqual([transparency_percent(v) for v in (None, True, -8, 112)],
                         [DEFAULT_TRANSPARENCY, DEFAULT_TRANSPARENCY, 0, 100])
        cls = self.ui['MonitorWindow']
        native = Mock(return_value=True)
        with tempfile.TemporaryDirectory() as folder, patch.dict(
                cls._apply_glass.__globals__, apply_glass=native):
            path = Path(folder) / 'layout.json'
            path.write_text(json.dumps({'glass': True}))
            for attempt in range(2):
                root = tk.Tk()
                win = cls(root, self.ui['EmptyMockMonitor'], {'no_tray': True, 'placement_file': path})
                try:
                    root.update()
                    win._handle_ui_action('transparency')
                    root.update()
                    dialog = win._transparency_dialog
                    self.assertTrue(dialog.winfo_ismapped())
                    self.assertEqual(win._transparency_scale.get(), 67 if attempt else DEFAULT_TRANSPARENCY)
                    win._handle_ui_action('transparency')
                    self.assertIs(dialog, win._transparency_dialog)
                    if not attempt:
                        win._transparency_scale.set(67)
                        root.update()
                        native.assert_called_with(root, True, 67)
                        win._handle_ui_action('glass')
                        self.assertIsNone(win._transparency_dialog)
                        self.assertEqual(json.loads(path.read_bytes())['glass_transparency'], 67)
                        win._handle_ui_action('glass')
                finally:
                    win._shutdown()

    def test_receipt_reading_navigation_and_two_line_title(self):
        import tkinter as tk
        with tempfile.TemporaryDirectory() as folder:
            options = {'no_tray': True, 'placement_file': Path(folder) / 'layout.json'}
            for attempt in range(2):
                root = tk.Tk()
                win = self.ui['MonitorWindow'](root, self.ui['EmptyMockMonitor'], options)
                root.after_cancel(win._poll_after)
                root.geometry('1072x468+22000+22000')
                try:
                    root.update()
                    win._handle_ui_action('layout_wide')
                    root.update()
                    stamp = win._placement.receipts_since + 1
                    a, b, old = [task(i) for i in ('A', 'B', 'old')]
                    a.update(title='确认当前任务请求并核对原始信息' * 8, status='执行中',
                             events=[(stamp+i, '正在处理 %d' % i) for i in range(80)])
                    b.update(status='回执超时', events=a['events'])
                    old.update(status=RETURNED, end=stamp-10, result='旧结果')
                    def refresh():
                        win._apply_tasks(self.ui['normalize_snapshot']([a,b,old]))
                        root.update()
                    refresh()
                    self.assertFalse(win._tree.unread)
                    click = lambda n: win._tree._click(Mock(x=20, y=win._tree._slot(n)[1]+8))
                    click(1)
                    root.update()
                    self.assertEqual(win._notebook.index('current'), 2)
                    self.assertIsNotNone(win._events_text.bbox('end-2c'))
                    click(0)
                    root.update()
                    self.assertEqual(win._notebook.index('current'), 2)
                    self.assertIsNotNone(win._events_text.bbox('end-2c'))
                    summary = win._summary
                    a1, a2 = summary.tag_ranges('title')
                    self.assertTrue(summary.get(a1,a2).endswith('…'))
                    self.assertLessEqual(int(summary.tk.call(summary, 'count', '-displaylines', a1,a2)),1)
                    xx, yy, *_ = summary.bbox('1.0')
                    summary.event_generate('<Motion>', x=xx+1,y=yy+1)
                    summary.event_generate('<Button-1>', x=xx+1,y=yy+1)
                    summary.event_generate('<ButtonRelease-1>', x=xx+1,y=yy+1)
                    self.assertIn(a['title'], summary.get('1.0','end'))
                    win._events_text.yview_moveto(.25)
                    top = win._events_text.index('@0,0')
                    a.update(status=RETURNED, end=stamp, result='新回执')
                    refresh()
                    self.assertEqual(win._notebook.index('current'), 2)
                    self.assertEqual(win._events_text.index('@0,0'), top)
                    self.assertEqual(win._tree.unread, set() if attempt else {a['id']})
                    if not attempt:
                        self.assertTrue(win._tree.find_withtag('unread'))
                    click(0)
                    root.update()
                    self.assertEqual(win._notebook.index('current'), 1)
                    self.assertFalse(win._tree.unread)
                    self.assertEqual(win._result_text.get('1.0','end-1c'), '新回执')
                finally:
                    win._shutdown()

    def test_hover_each_quota_ring_and_dismiss(self):
        import tkinter as tk
        from monitor_quota import Bucket
        from monitor_widgets import QuotaStrip
        root = tk.Tk()
        root.geometry('+22000+22000')
        try:
            strip = QuotaStrip(root, int, ('Times New Roman', 9), ('Times New Roman', 10), lambda: None)
            strip.pack()
            now = time.time()
            strip.update_samples({'反重力': ([Bucket('Gemini', '5 小时', '68%', now+7200),
                                              Bucket('Gemini', '每周', '29%')], now, '')}, '')
            root.update()
            dial = strip.dials['Gemini']
            for x, snippet in ((94, '5 小时剩余 68%'), (84, '每周剩余 29% · 重置时间未报告')):
                dial.event_generate('<Motion>', x=x, y=50)
                root.after(380, root.quit)
                root.mainloop()
                tip = strip._tip_window
                self.assertTrue(tip.winfo_ismapped())
                self.assertIn(snippet, tip.winfo_children()[0].cget('text'))
                dial.event_generate('<Leave>')
                self.assertIsNone(strip._tip_window)
        finally:
            root.destroy()

    def test_first_mapping_shows_the_task_list_after_a_delayed_start(self):
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        win = self.ui["MonitorWindow"](root,self.ui["EmptyMockMonitor"],{"no_tray":True})
        try:
            time.sleep(.10)
            root.update()
            root.geometry("+22000+22000")
            root.deiconify()
            root.update()
            self.assertGreaterEqual(win._paned.sashpos(0), 4 * win._row_height)
            # Subsequent resizes must respect a user-adjusted split.
            win._paned.sashpos(0, 100)
            root.update()
            self.assertEqual(win._paned.sashpos(0), 100)
        finally:
            win._shutdown()

    def test_card_time_health_header_and_keyboard_reading(self):
        import tkinter as tk
        root = tk.Tk()
        win = self.ui['MonitorWindow'](root, self.ui['EmptyMockMonitor'], {'no_tray': True})
        root.after_cancel(win._poll_after)
        normalize, PollResult = self.ui['normalize_snapshot'], self.ui['PollResult']
        try:
            root.geometry('600x720+22000+22000')
            root.update()
            now = time.time()
            run, done = task('run'), task('done')
            run.update(status='执行中', started=now-125,
                       events=[dict(time=now-90+i, text='正在处理 %d' % i) for i in range(3)])
            done.update(status=RETURNED, end=now-60, result='回执')
            batch = normalize([run, done])
            win._apply_tasks(batch)
            root.update()
            cards = win._tree
            for item in batch:
                cards.reveal(item.id)
            root.update()
            texts = [cards.itemcget(i, 'text') for i in cards.find_all() if cards.type(i) == 'text']
            self.assertTrue(any('已 2 分' in t for t in texts), texts)
            stamp = time.strftime('%H:%M', time.localtime(now-60))
            self.assertTrue(any(stamp in t and 'Gemini' in t for t in texts), texts)
            late = normalize([dict(done, updated=now, end=now-600)])[0]
            self.assertEqual(self.ui['_card_time'](late, now), time.strftime('%H:%M', time.localtime(now)))
            # Status bar is hidden by default; the list header must carry backend health.
            self.assertFalse(win._statusbar.winfo_ismapped())
            win._handle_result(PollResult(win._generation, False, error='boom', at=now))
            self.assertIn('后端异常', win._list_count.cget('text'))
            self.assertEqual(win._list_count.cget('fg'), self.ui['COLOR_BAD'])
            win._handle_result(PollResult(win._generation, True, tasks=batch, at=time.time()))
            self.assertIn('项任务', win._list_count.cget('text'))
            win._last_ok_at = time.time() - 60
            win._update_meta()
            self.assertIn('数据停在', win._list_count.cget('text'))
            self.assertEqual(win._list_count.cget('fg'), self.ui['COLOR_WARN'])
            # Ctrl+3 opens the timeline with a row cursor; arrows move it, Enter expands it.
            cards.selection_set(batch[0].id)
            win._on_tree_select()
            win._show_tab(0)
            self.assertEqual(win._notebook.index('current'), 0)
            win._show_tab(2)
            timeline, events = win._timeline, win._events_text
            self.assertEqual(win._notebook.index('current'), 2)
            self.assertEqual(timeline.cursor, timeline.rows[-1][0])
            timeline._step(-1)
            self.assertEqual(timeline.cursor, timeline.rows[-2][0])
            timeline._set_focus(True)
            self.assertTrue(events.tag_ranges('cursor'))
            self.assertTrue(events.tag_cget('cursor', 'background'))
            self.assertEqual(timeline._key_toggle(), 'break')
            self.assertIn(timeline.rows[-2][0], timeline.expanded)
            self.assertEqual(timeline.cursor, timeline.rows[-2][0])
            timeline._set_focus(False)
            self.assertFalse(events.tag_cget('cursor', 'background'))
            # Esc closes the quota panel first, then returns from the reader to the cards.
            win._toggle_quota()
            self.assertEqual(win._close_search(Mock()), 'break')
            self.assertFalse(win._quota_open)
            win.root.focus_get = lambda: events
            self.assertEqual(win._close_search(Mock()), 'break')
            win.root.focus_get = lambda: cards
            self.assertIsNone(win._close_search(Mock()))
        finally:
            win._shutdown()

    def test_withdrawn_window_renders_real_widgets_and_updates_selection(self):
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        win = self.ui["MonitorWindow"](root,lambda:None,{"no_tray":True})
        try:
            batch = [dict(task(k), updated=time.time()) for k in ('A','B')]
            batch[1].update(reported_model="test-model",result="second")
            win._apply_tasks(self.ui["normalize_snapshot"](batch))
            win._tree.selection_set(batch[1]["id"])
            win._on_tree_select()
            win._toggle_quota()
            self.assertTrue(win._quota_open)
            win._toggle_quota()
            self.assertFalse(win._quota_open)
            self.assertEqual(win._tree.selected, batch[1]['id'])
            self.assertIn("second",win._result_text.get("1.0","end"))
            self.assertIn("test-model",win._summary.get("1.0","end"))
            win._apply_tasks([])
            self.assertEqual(win._tree.keys,[])
            self.assertEqual(root.state(),"withdrawn")
        finally:
            win._shutdown()


if __name__ == "__main__":
    unittest.main()
