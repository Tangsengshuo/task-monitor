"""Link monitor cards using exact delivery identifiers or a matched native tool receipt."""
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
from datetime import datetime
import hashlib
import json
import re
import os
from pathlib import Path
import sqlite3
import time


def reconcile_cards(tasks):
    """Prefer the host's card when the bridge ledger describes the same call."""
    native = defaultdict(list)
    tickets = defaultdict(list)
    initials = defaultdict(list)
    for row in tasks:
        key = row.get('source_id') or row['id']
        source = row.get('direction', '').partition(' → ')[0]
        if row.get('delivery_id') and not key.startswith('peer/'):
            tickets[row['delivery_id']].append(row)
        if source in ('Codex', 'Gemini') and key.startswith((source+'/', 'bridge/')) and row.get('caller_session') and row.get('prompt'):
            native[row['direction'], row['caller_session'], row['prompt'].strip()].append(row)
        if row.get('dsh_initial') and row.get('rpc_id'):
            initials[row.get('dsh_task_id'), row.get('child_id')].append(row)

    proposals = defaultdict(list)
    aliases = {}
    for row in tasks:
        if row.get('seq') == 0 and not row.get('rpc_id') and row.get('dsh_task_id'):
            match = initials[row['dsh_task_id'], row.get('child_id')]
            if len(match) == 1:
                aliases[row['id']] = match[0]['id']
        if not row['id'].startswith('peer/') or not row.get('delivery_id'):
            continue
        matched = tickets.get(row['delivery_id'])
        if not matched:
            candidates = native[row.get('direction'), row.get('caller_session'), row.get('prompt','').strip()]
            matched = [t for t in candidates if not t.get('delivery_id') and
                       t['started']-1 <= row['started'] <= (t.get('end') or
                       t['started'] + max(1800, t.get('timeout') or 0) + 60)+1]
        if len(matched) == 1:
            proposals[matched[0]['id']].append(row)

    result = []
    for t in tasks:
        peers = proposals.get(t['id'], ())
        if len(peers) == 1:
            peer = peers[0]
            aliases[peer['id']] = t['id']
            t = dict(t, delivery_id=peer['delivery_id'])
            for field in ('child_id','reported_model','requested_model','cwd','parent_id'):
                if not t.get(field) and peer.get(field):
                    t[field] = peer[field]
            if peer.get('status'):
                events = [e for e in t.get('events', ()) if e.get('source') != 'bridge-ledger']
                events.append(dict(time=peer.get('updated') or peer['started'],
                                   text='桥接投递记录 · ' + peer['status'], source='bridge-ledger'))
                t['events'] = sorted(events, key=lambda e: e['time'])
            if peer.get('end') and (peer.get('background_codex') or t.get('background_codex') or (
                    peer.get('status') == '已返回发起端' and t.get('status') not in ('已返回发起端', '失败', '超时', '已取消'))):
                if t.get('status') in ('失败','回执超时','已超时') and t.get('result'):
                    t['receipt_error'] = t.get('receipt_error') or t['result']
                t.update({field: peer[field] for field in ('result','status','activity','end','updated')})
        result.append(t)
    return [dict(t, parent_id=aliases[t['parent_id']]) if t.get('parent_id') in aliases else t
            for t in result if t['id'] not in aliases]


def attach_chains(tasks, cutoff):
    root = Path(os.environ.get('AGENT_BRIDGE_BINDINGS_DIR') or Path(os.environ['APPDATA'])/'TaskMonitorBridge')
    path = root/'peers.sqlite3'
    traces = []
    bindings = {}
    imported_peers = {}
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=.15)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_trace'").fetchone():
                traces = db.execute("SELECT id,source,sid,dest,started,prompt_hash,parent_key "
                                    "FROM delivery_trace WHERE started>=?", (cutoff,)).fetchall()
            if traces and db.execute("SELECT 1 FROM sqlite_master WHERE name='edges'").fetchone():
                bindings = {sid: {"conversation_id": peer} for sid, peer in db.execute(
                    "SELECT sid,peer FROM edges WHERE source='Codex' AND dest='Gemini' "
                    "AND coalesce(task_id,'') NOT IN ('desktop-ui','desktop-ui:chat-only')")}
            if traces and db.execute("SELECT 1 FROM sqlite_master WHERE name='imported_trace_peers'").fetchone():
                imported_peers = dict(db.execute("SELECT id,peer FROM imported_trace_peers"))
    if traces:
        try:
            legacy = json.loads((root/'bindings.json').read_text(encoding='utf-8-sig'))
            if isinstance(legacy, dict):
                bindings = {**legacy, **bindings}
        except (OSError, ValueError):
            pass
        recover_external_calls(tasks, traces, bindings, Path.home()/'.gemini/antigravity-cli/brain', imported_peers)
    # A resumed Gemini chat contains several independent user turns. Inspect only the exact
    # acknowledged conversation, and use the tool receipt within the matching user turn.
    for t in tasks:
        if not t['direction'].endswith(' → Gemini'):
            continue
        peer = t.get('verified_peer') or (t.get('child_id') if t.get('caller_session') else None)
        if not peer or not re.fullmatch(r'[0-9a-fA-F-]{36}', peer):
            continue
        log = Path.home()/'.gemini/antigravity-cli/brain'/peer/'.system_generated/logs/transcript_full.jsonl'
        try:
            info = log.stat()
            turns = gemini_receipts(log, info.st_mtime_ns, info.st_size)
        except (OSError, ValueError):
            continue
        matches = [calls for digest, at, calls in turns if digest == prompt_hash(t['prompt'])
                   and t['started']-1 <= at <= (t.get('end') or float('inf'))+1]
        if len(matches) == 1:
            t['nested_dsh'] = matches[0]
    codex_home = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    # Dispatches may inherit the caller's workspace without passing working_dir.
    missing = defaultdict(list)
    for task in tasks:
        if not task.get('cwd') and task.get('caller_session') and task['direction'].startswith('Codex → '):
            missing[task['caller_session']].append(task)
    state = codex_home/'state_5.sqlite'
    if missing and state.is_file():
        ids = list(missing)
        try:
            with closing(sqlite3.connect(state.as_uri()+'?mode=ro', uri=True, timeout=.15)) as db:
                for index in range(0, len(ids), 500):
                    batch = ids[index:index+500]
                    slots = ','.join('?' for _ in batch)
                    for sid, cwd in db.execute(f'SELECT id,cwd FROM threads WHERE id IN ({slots})', batch):
                        if cwd:
                            for task in missing[sid]:
                                task['cwd'] = cwd
        except sqlite3.Error:
            pass
    history = codex_home/'thread_history_1.sqlite'
    if history.is_file():
        try:
            with closing(sqlite3.connect(history.as_uri()+'?mode=ro', uri=True, timeout=.15)) as db:
                attach_codex_turns(tasks, db)
        except sqlite3.Error:
            pass  # Alternative client versions can omit the local thread_items schema.
    link_records(tasks, traces)


def attach_codex_turns(tasks, db):
    for parent in tasks:
        if not parent['direction'].endswith(' → Codex'):
            continue
        sid = parent.get('verified_peer') or parent.get('child_id')
        if not sid:
            continue
        starts = db.execute("SELECT turn_id,item_json FROM thread_items WHERE thread_id=? "
                            "AND item_type='userMessage' AND created_at_ms BETWEEN ? AND ?",
                            (sid, int((parent['started']-1)*1000),
                             int(((parent.get('end') or time.time())+1)*1000)))
        matches = set()
        for turn, raw in starts:
            try:
                content = json.loads(raw)['content']
                prompt = '\n'.join(c['text'] for c in content if c.get('type') == 'text')
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if turn and prompt.strip() == parent['prompt'].strip():
                matches.add(turn)
        if len(matches) != 1:
            continue
        turn = matches.pop()
        parent['codex_turn'] = sid, turn
        reads = db.execute("SELECT item_json FROM thread_items WHERE thread_id=? AND turn_id=? "
                           "AND item_type='mcpToolCall' AND json_valid(item_json) "
                           "AND ((json_extract(item_json,'$.server')='agent-bridge' "
                           "AND json_extract(item_json,'$.tool')='dsh_agent') OR "
                           "(json_extract(item_json,'$.server')='deepseek-harness' AND "
                           "json_extract(item_json,'$.tool') IN ('dsh_submit','dsh_followup')))", (sid,turn))
        for (raw,) in reads:
            try:
                call = json.loads(raw)
                if call.get('server') == 'deepseek-harness':
                    from monitor_peer_history import native_dsh_dispatch
                    dispatch = native_dsh_dispatch(call, sid, parent['started'])
                    if dispatch:
                        parent.setdefault('native_dsh', []).append(dispatch[0])
                    continue
                receipt = (call.get('result') or {}).get('structuredContent') or {}
                if receipt.get('status') == 'accepted':
                    parent.setdefault('nested_dsh', []).append((receipt.get('bridge_delivery_id'),
                        receipt.get('task_id'), receipt.get('session_id'), prompt_hash(call['arguments']['task'])))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue


@lru_cache(maxsize=64)
def traced_turns(path, mtime, size, digests):
    from monitor_backend import gemini_children
    return gemini_children(path, (), digests)


def recover_external_calls(tasks, traces, bindings, brain, imported_peers=None):
    """Recover SDK calls missing from desktop history using a bound peer's exact turn."""
    from monitor_backend import GEMINI, new_tasks
    groups = defaultdict(list)
    native = defaultdict(list)
    for task in tasks:
        if task['direction'] == 'Codex → Gemini':
            native[prompt_hash(task['prompt'])].append(task)
    for ticket, source, sid, dest, at, digest, _ in traces:
        if source != 'Codex' or dest != 'Gemini' or not sid:
            continue
        binding = bindings.get(sid)
        peer = binding.get('conversation_id') if isinstance(binding, dict) else None
        if imported_peers is not None:
            peer = imported_peers.get(ticket, peer)
        if isinstance(peer, str) and re.fullmatch(r'[0-9a-fA-F-]{36}', peer):
            groups[peer].append((ticket, sid, at, digest))
    for peer, calls in groups.items():
        path = brain / peer / '.system_generated/logs/transcript_full.jsonl'
        digests = frozenset(c[3] for c in calls)
        try:
            stat = path.stat()
            turns = traced_turns(path, stat.st_mtime_ns, stat.st_size, digests)
        except OSError:
            continue
        found = defaultdict(list)
        for turn in turns:
            digest = prompt_hash(turn['prompt'])
            matches = [c for c in calls if c[3] == digest and c[2]-1 <= turn['start'] <= c[2]+60]
            if len(matches) == 1:
                found[matches[0]].append(turn)
        for (ticket, sid, at, digest), matches in found.items():
            if len(matches) != 1:
                continue
            turn = matches[0]
            if any(t.get('delivery_id') == ticket or t['started']-1 <= at <= (t.get('end') or time.time())+1
                   or at-1 <= t['started'] <= turn['start']+1 for t in native[digest]):
                continue
            row = new_tasks('Codex', ticket, GEMINI, {'task':turn['prompt']}, at, sid)[0]
            final = turn['reply_time']
            row.update(id='bridge/'+ticket, delivery_id=ticket, verified_peer=peer, child_id=peer,
                       caller_session=sid, reported_model=turn['model'], events=list(turn['events']),
                       status='执行端已回复' if final else '执行中', result=turn['reply_text'],
                       activity='执行端会话记录' if final else '已在执行端找到本轮任务',
                       updated=max([at, final]+[e['time'] for e in turn['events']]), end=final)
            tasks.append(row)


def prompt_hash(prompt):
    return hashlib.sha256(prompt.strip().encode()).hexdigest()


@lru_cache(maxsize=128)
def gemini_receipts(log, mtime, size):
    turns = []
    current = None
    pending = []
    with log.open('rb') as stream:
        for line in stream:
            try:
                event = json.loads(line)
                kind = event['type']
                if kind == 'USER_INPUT':
                    current, pending = None, []
                    content = event.get('content', '')
                    before, sep, rest = content.partition('<USER_REQUEST>\n')
                    prompt, end, _ = rest.partition('\n</USER_REQUEST>')
                    if sep and end and not before.strip():
                        current = []
                        at = datetime.fromisoformat(event['created_at']).timestamp()
                        turns.append((prompt_hash(prompt), at, current))
                elif kind == 'PLANNER_RESPONSE':
                    pending = []
                    for call in event.get('tool_calls') or ():
                        a = call.get('args', {})
                        pending.append(a if call.get('name') == 'call_mcp_tool' and
                                       a.get('ServerName') == 'agent-bridge' and a.get('ToolName') == 'dsh_agent' else None)
                elif kind == 'GENERIC' and pending:
                    a = pending.pop(0)
                    if not a or current is None or event.get('status') != 'DONE':
                        continue
                    args = a.get('Arguments')
                    if isinstance(args, str):
                        args = json.loads(args)
                    content = re.sub(r'^(?:(?:Created At|Completed At): [^\n]*\n)+', '', event.get('content', ''))
                    receipt = json.loads(content)
                    if receipt.get('status') == 'accepted' and isinstance(args, dict):
                        current.append((receipt.get('bridge_delivery_id'), receipt.get('task_id'),
                                        receipt.get('session_id'), prompt_hash(args.get('task', ''))))
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
    return turns


def link_records(tasks, traces):
    by_id = {t['id']: t for t in tasks}
    by_ticket = defaultdict(set)
    by_call = defaultdict(list)
    dsh_children = defaultdict(list)
    claims = defaultdict(set)
    candidates = defaultdict(set)
    native_turns = defaultdict(list)
    dsh_rounds = defaultdict(list)
    for t in tasks:
        if t.get('rpc_id') and t.get('dsh_task_id'):
            dsh_rounds[t['dsh_task_id'], 'request', t['rpc_id']].append(t['id'])
            if t.get('dsh_initial'):
                dsh_rounds[t['dsh_task_id'], 'initial', t.get('child_id')].append(t['id'])
        if t.get('delivery_id'):
            by_ticket[t['delivery_id']].add(t['id'])
        source, sep, dest = t['direction'].partition(' → ')
        key = t.get('source_id') or t['id']
        if sep and source == 'DSH':
            dsh_children[t.get('caller_session'), dest, t['prompt'].strip()].append(t)
        if sep and key.startswith(source+'/') and source in ('Codex','Gemini'):
            sid = key.split('/')[1]
            if source == 'Codex' and t.get('turn_id'):
                native_turns[sid, t['turn_id']].append(t['id'])
            digest = prompt_hash(t['prompt'])
            by_call[source, sid, dest, digest].append(t)

    # Hosts that omit structuredContent still retain the exact tool request and its run interval.
    # Reject non-unique matches on either side, including overlapping identical calls.
    possible = defaultdict(set)
    reverse = defaultdict(set)
    for ticket, source, sid, dest, at, digest, parent in traces:
        if ticket in by_ticket:
            continue
        for card in by_call[source, sid, dest, digest]:
            if card.get('delivery_id'):
                continue
            if card['started']-1 <= at <= (card.get('end') or float('inf'))+1:
                possible[ticket].add(card['id'])
                reverse[card['id']].add(ticket)
    for ticket, matches in possible.items():
        if len(matches) == 1 and len(reverse[next(iter(matches))]) == 1:
            by_ticket[ticket] = matches

    def unique(ticket):
        matches = by_ticket.get(ticket, ())
        return next(iter(matches)) if len(matches) == 1 else None

    for ticket, _, _, _, _, _, parent in traces:
        child = unique(ticket)
        parent_id = unique(parent[9:]) if parent and parent.startswith('delivery/') else parent
        if child and parent_id in by_id and child != parent_id:
            claims[child].add(parent_id)

    for parent in tasks:
        for call in parent.get('peer_calls', ()):
            if call.get('ticket'):
                child = unique(call['ticket'])
                if child:
                    claims[child].add(parent['id'])
                continue
            if not call.get('peer') or not call.get('end'):
                continue
            # Older DSH versions persisted target session, exact task and tool-call/result pair.
            matches = [c['id'] for c in dsh_children[parent.get('child_id'),call['dest'],call['prompt'].strip()]
                       if c.get('child_id') == call['peer'] and
                       call['started']-1 <= c['started'] <= call['end']+1]
            if len(matches) == 1:
                candidates[matches[0]].add(parent['id'])
    old_dsh = defaultdict(list)
    for card in tasks:
        if card.get('dsh_task_id'):
            old_dsh[card['dsh_task_id'], card.get('child_id'), prompt_hash(card['prompt'])].append(card)
    for parent in tasks:
        for key in parent.get('native_dsh', ()):
            matched = dsh_rounds[tuple(key)]
            if len(matched) == 1:
                claims[matched[0]].add(parent['id'])
        for child in native_turns.get(tuple(parent.get('codex_turn') or ()), ()):
            if child != parent['id']:
                claims[child].add(parent['id'])
        for ticket, task_id, sid, digest in parent.get('nested_dsh', ()):
            child = unique(ticket) if ticket else None
            if not ticket:
                # A legacy receipt can identify a specific native turn only when the payload
                # matches uniquely in this session. Repeated followups remain ungrouped.
                matched = old_dsh[task_id, sid, digest]
                if len(matched) == 1:
                    child = matched[0]['id']
            if child and child != parent['id']:
                claims[child].add(parent['id'])
    for child, parents in candidates.items():
        claims[child].update(parents)
    links = {k:next(iter(v)) for k,v in claims.items() if len(v)==1}
    for child, parent in links.items():
        seen = {child}
        cursor = parent
        while cursor in links and cursor not in seen:
            seen.add(cursor)
            cursor = links[cursor]
        if cursor not in seen:
            by_id[child]['parent_id'] = parent
