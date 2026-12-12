"""Read-only view of agent-bridge calls recorded by the two desktop clients."""
import os
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import monitor_archive
import monitor_agy
from monitor_chains import reconcile_cards
from monitor_peer_history import native_dsh_dispatch, attach_dsh_dispatches


GEMINI = "antigravity_agent"
CODEX = "codex_agent"
PARALLEL = "parallel_agents"
RETURNED = "已返回发起端"
PENDING = "已派出"
RUNNING = "执行中"
FINAL = {RETURNED, "已超时", "回执超时", "已取消", "失败"}
HISTORY_DAYS = 7


def stamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0.0


def text_content(result):
    if isinstance(result, str):
        return result
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        return ""
    return "\n".join(c["text"] for c in result["content"]
                     if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str))


def records(path):
    with path.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue  # readers may see the final line before its write finishes
            if isinstance(row, dict):
                yield row


def new_tasks(origin, identity, tool, args, start, thread=""):
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return []
    if not isinstance(args, dict):
        return []
    jobs = args.get("jobs", []) if tool == PARALLEL else [args]
    if not isinstance(jobs, list):
        return []
    tasks = []
    for index, job in enumerate(jobs):
        if not isinstance(job, dict):
            continue
        target = job.get("agent") if tool == PARALLEL else tool
        if (origin, target) not in (("Codex", GEMINI), ("Gemini", CODEX)):
            continue
        prompt = job.get("task")
        if not isinstance(prompt, str):
            continue
        request = str(job.get("model") or (f"档位 {job['tier']}" if job.get("tier") else ""))
        background = origin == "Gemini" and tool == CODEX and not job.get("unbound")
        timeout = job.get("execution_timeout_seconds" if background else "timeout_seconds")
        default_timeout = 1800 if background else 300
        timeout = min(1800, timeout) if isinstance(timeout, (int,float)) and timeout > 0 else default_timeout
        event = "发起端记录了派单"
        tasks.append(dict(id=f"{origin}/{thread}/{identity}/{index}", direction=origin+" → "+("Gemini" if target == GEMINI else "Codex"),
                          caller_session=thread, prompt=prompt, title=" ".join(prompt.split())[:90], requested_model=request,
                          reported_model="", started=start, updated=start, events=[dict(time=start,text=event)],
                          status=PENDING, activity=event, result="", target=target, index=index,
                          cwd=str(job.get("working_dir") or ""), end=0.0, parallel=tool == PARALLEL,
                          timeout=timeout))
    return tasks


def receipt(tasks, output, when, status="completed", error=False):
    chunks = {}
    lines = re.split(r"(?m)^===== job (\d+): (\w+) =====\r?\n", output)
    for i in range(1, len(lines), 3):
        chunks[int(lines[i]), lines[i+1]] = lines[i+2].rstrip()
    for task in tasks:
        body = chunks.get((task["index"], task["target"]), "") if task["parallel"] and chunks else output
        first = body.strip().split("\n", 1)[0]
        if re.match(r"^(?:(?:codex_agent|antigravity_agent) timed out after |(?:Codex|Gemini) did not finish within \d+s\.)", first):
            state = "已超时"
        elif first == "[codex_agent | unconfirmed]":
            state = "回执待核对"
        elif first == "[codex_agent | rejected]":
            state = "失败"
        elif first.startswith("antigravity_agent failed (") and re.search(r'(?m)^AGY_ERROR:.*"reason"\s*:\s*"print_timeout"', body):
            state = "已超时"
        elif first.startswith("tool call error:") and re.search(r"(?m)^\s*timed out awaiting tools/call\b", body):
            state = "回执超时"
        elif status.lower() in {"canceled", "cancelled", "interrupted", "aborted"}:
            state = "已取消"
        elif error or status.lower() in {"failed","error"} or re.match(r"^(?:codex_agent|antigravity_agent) failed \(", first):
            state = "失败"
        elif task["parallel"] and not first.startswith("["+task["target"]+" |"):
            state = "失败"
        elif status.lower() not in {"completed", "done", "success"}:
            continue
        else:
            state = RETURNED
        task["host_receipt_timeout"] = state == "回执超时"
        task.update(result=body, end=when, updated=max(task["started"],when), status=state, activity=state)
        task["events"].append(dict(time=when,text=state+" · 发起端工具回执"))


def attach_host_messages(batch, messages):
    for task in batch:
        task["host_messages"] = tuple(m for m in messages if m[0] >= task["started"])
        task["single_in_turn"] = len(batch) == 1 and not task["parallel"]


def finish_timeline(task):
    messages = task.get("host_messages") or ()
    for when, final, text in messages:
        label = "发起端本轮最终答复" if final else "发起端本轮进展"
        task["events"].append(dict(time=when, text=label+"\n"+text))
    if messages:
        task["events"].sort(key=lambda event: event["time"])
    if not task.get("host_receipt_timeout"):
        return
    if (messages and messages[-1][1] and messages[-1][0] >= task["end"]
            and task.get("single_in_turn") and not task.get("live_process")):
        when, _, text = messages[-1]
        task["receipt_error"] = task.get("receipt_error") or task["result"]
        task["result"] = text
        task["status"] = "发起端已答复"
        task["activity"] = "同一轮聊天的最终答复已记录"
        task["host_answer_at"] = when
        task["updated"] = max(task["updated"], when)

    # This is a display snapshot. Keep the original host receipt in the source data.
    host_progress = (task.get("single_in_turn") and messages and messages[-1][0] > task["end"])
    if host_progress and task["status"] == "状态待确认":
        task["activity"] = "发起端已更新进展，执行端状态待确认"
    if (host_progress or task.get("live_process") or task["updated"] > task["end"]
            or task["status"] in ("执行端已回复", "发起端已答复")):
        task["events"] = [e for e in task["events"] if not (
            e["time"] == task["end"] and e["text"] == "回执超时 · 发起端工具回执")]
        if not task.get("receipt_error"):
            task["receipt_error"] = task["result"]
            task["result"] = ""


def gemini_parent(path):
    tasks, pending = [], []
    turn_tasks, messages = [], []
    for r in records(path):
        typ = r.get("type")
        when = stamp(r.get("created_at"))
        if typ == "PLANNER_RESPONSE":
            if messages and messages[-1][1]:
                at, _, previous = messages[-1]
                messages[-1] = (at, False, previous)
            content = r.get("content")
            if turn_tasks and r.get("status") == "DONE" and isinstance(content, str) and content.strip() and when:
                messages.append((when, not r.get("tool_calls"), content))
            pending = []
            for n, call in enumerate(r.get("tool_calls") or []):
                a = call.get("args") if isinstance(call, dict) else None
                batch = []
                if isinstance(a, dict) and call.get("name") == "call_mcp_tool" and a.get("ServerName") == "agent-bridge":
                    batch = new_tasks("Gemini", f'{r.get("step_index")}.{n}', a.get("ToolName"), a.get("Arguments"), when, path.parents[2].name)
                pending.append(batch)
                tasks.extend(batch)
                turn_tasks.extend(batch)
        elif typ == "GENERIC" and pending:
            batch = pending.pop(0)
            if not batch:
                continue
            content = r.get("content") or ""
            if not isinstance(content, str):
                continue
            content = content.replace("\r\n", "\n")
            header, _, body = content.partition("\n")
            end = when
            while header.startswith(("Created At: ", "Completed At: ")):
                if header.startswith("Completed At: "):
                    end = stamp(header[14:].strip()) or end
                header, _, body = body.partition("\n")
            body = (header+"\n"+body).strip()
            # Generic activities are also used for unrelated tools. Never turn
            # an unmatched successful output into a receipt for another call.
            failed = r.get("status") == "ERROR"
            prefix = "parallel_agents:" if batch[0]["parallel"] else "["+CODEX+" |"
            if failed or body.startswith((prefix, CODEX+" failed (", CODEX+" timed out after ")):
                receipt(batch, body or str(r.get("error") or ""), end, r.get("status") or "", failed)
                if not batch[0]["parallel"] and body.startswith(prefix):
                    # Read identity only from the bridge header, never from the model answer.
                    header, separator, _ = body.partition("\n\n")
                    if separator:
                        for field, key in (("conversation_id", "verified_peer"), ("bridge_delivery_id", "delivery_id")):
                            ids = re.findall(rf"(?m)^{field}=([0-9a-fA-F]{{8}}(?:-[0-9a-fA-F]{{4}}){{3}}-[0-9a-fA-F]{{12}})$", header)
                            if len(ids) == 1:
                                batch[0][key] = ids[0].lower()
                    if not failed and header.splitlines()[0] in ("[codex_agent | accepted]", "[codex_agent | running]") and batch[0].get("delivery_id"):
                        batch[0].update(status="执行中",activity="Codex 后台执行中",result="",end=0,background_codex=True)
                        batch[0]["events"][-1]["text"] = "Codex 后台已接单"
        elif typ == "USER_INPUT":
            attach_host_messages(turn_tasks, messages)
            pending, turn_tasks, messages = [], [], []
    attach_host_messages(turn_tasks, messages)
    return tasks


def gemini_prompt(row):
    content = row.get("content")
    if not isinstance(content, str):
        return ""
    begin, sep, rest = content.partition("<USER_REQUEST>\n")
    return rest.rpartition("\n</USER_REQUEST>")[0].strip() if sep and not begin.strip() else ""


def gemini_children(path, prompts=None, digests=frozenset()):
    """Read matching turns independently, retaining only one matching turn at a time."""
    children = []
    first = None
    events = []
    for row in records(path):
        if row.get("type") == "USER_INPUT":
            if first is not None:
                children.append(gemini_turn(first, events))
            prompt = gemini_prompt(row)
            match = (prompts is None or prompt in prompts or
                     (digests and hashlib.sha256(prompt.encode()).hexdigest() in digests))
            first = row if match and prompt else None
            events = []
        elif first is not None:
            events.append(row)
    if first is not None:
        children.append(gemini_turn(first, events))
    session = path.parents[2].name
    selected = ""
    for turn in children:
        selected = turn["requested_model"] or selected
        turn["requested_model"] = selected
        turn["session"] = session
        turn["agy_turn_id"] = f"agy/{session}/{turn['step']}"
    return children


def gemini_child(path, prompts):
    return next(iter(gemini_children(path, prompts)), None)


def gemini_turn(first, rows):
    prompt = gemini_prompt(first)
    events, model = [], ""
    last_reply = 0
    reply_text = ""
    edits = {}
    pending = []
    for r in rows:
        if r.get("type") == "GENERIC" and pending:
            call, event = pending.pop(0)
            content = r.get("content") or ""
            if not isinstance(content, str):
                continue
            first_line = content[:100].partition("\n")[0]
            if first_line.startswith("Created At: "):
                event["time"] = stamp(first_line[12:].strip()) or event["time"]
            if call.get("name") == "edit_file" and r.get("status") == "DONE":
                path_written = (call.get("args") or {}).get("Path")
                lines = content.splitlines()
                finished = stamp(r.get("created_at"))
                while lines and lines[0].startswith(("Created At: ", "Completed At: ")):
                    header = lines.pop(0)
                    if header.startswith("Completed At: "):
                        finished = stamp(header[14:].strip()) or finished
                if path_written and lines and re.match(
                        r"^Made [1-9]\d* replacements? in " + re.escape(path_written) + r"(?: starting at line |\.$|$)",
                        lines[0]):
                    edits[path_written] = None
                    events.append(dict(time=finished, text="已写入修改 · " + Path(path_written).name))
            continue
        if r.get("type") != "PLANNER_RESPONSE":
            continue
        when = stamp(r.get("created_at"))
        model = r.get("model") or model
        last_reply = when if r.get("content") and not r.get("tool_calls") and r.get("status") == "DONE" else 0
        reply_text = r.get("content") if last_reply else ""
        pending = []
        for call in r.get("tool_calls") or []:
            if not isinstance(call, dict):
                pending.append(({}, {}))
                continue
            name = str(call.get("name") or "")
            if name == "call_mcp_tool":
                a = call.get("args") if isinstance(call.get("args"), dict) else {}
                name = f'{a.get("ServerName","MCP")}/{a.get("ToolName","工具")}'
            event = dict(time=when, text="调用 "+name)
            events.append(event)
            pending.append((call, event))
        if r.get("content"):
            events.append(dict(time=when,text=r["content"]))
    start = stamp(first.get("created_at"))
    last = rows[-1] if rows else first
    updated = max(start, stamp(last.get("created_at")), max((e["time"] for e in events), default=0))
    last_error = last.get("status") == "ERROR"
    if last_error:
        events.append(dict(time=updated, text="agy 记录了执行错误"))
    return dict(prompt=prompt, start=start, requested_model=monitor_agy.requested_model(first),
                step=first.get("step_index", first.get("created_at")),
                updated=updated, last_error=last_error, model=model, cwd="", events=events, target=GEMINI,
                reply_time=last_reply, reply_text=reply_text, written_files=list(edits))


def codex_children(path, prompts):
    """Resumed CLI deliveries append distinct turns to the original session file."""
    rows = records(path)
    try:
        first = next(rows, {})
        meta = first.get("payload")
        if first.get("type") != "session_meta" or not isinstance(meta, dict) or meta.get("source") != "exec":
            return []
        matches = []
        current = None
        started = stamp(first.get("timestamp"))
        model = ""
        for r in rows:
            b = r.get("payload")
            if not isinstance(b, dict):
                continue
            typ = b.get("type")
            kind = r.get("type")
            if kind == "event_msg" and typ == "task_started":
                started = stamp(r.get("timestamp"))
                current = None
                model = ""
            elif kind == "turn_context":
                model = b.get("model") or model
                if current and model:
                    current["model"] = model
            elif kind == "response_item" and typ == "message" and b.get("role") == "user":
                msg = "\n".join(x["text"] for x in b.get("content") or ()
                                if isinstance(x, dict) and isinstance(x.get("text"), str)).strip()
                current = None
                if msg in prompts:
                    current = dict(prompt=msg, start=started or stamp(r.get("timestamp")),
                                   model=model, cwd=meta.get("cwd", ""), session=meta.get("id"),
                                   events=[], target=CODEX, reply_time=0, reply_text="")
                    matches.append(current)
                if msg and not msg.startswith(("# AGENTS.md instructions", "<environment_context>")):
                    started = 0
            elif current and kind == "response_item":
                when = stamp(r.get("timestamp"))
                if typ in {"function_call", "custom_tool_call"}:
                    current["events"].append(dict(time=when,text="调用 "+str(b.get("name","工具"))))
                elif typ == "message" and b.get("role") == "assistant":
                    for x in b.get("content") or ():
                        if isinstance(x, dict) and x.get("type") == "output_text" and isinstance(x.get("text"), str):
                            current["events"].append(dict(time=when,text=x["text"]))
            elif kind == "event_msg" and typ in ("task_complete", "turn_aborted"):
                if current and typ == "task_complete" and b.get("last_agent_message"):
                    current.update(reply_time=stamp(r.get("timestamp")), reply_text=b["last_agent_message"])
                current = None
                started = 0
                model = ""
        return matches
    finally:
        rows.close()


def codex_child(path, prompts):
    return next(iter(codex_children(path, prompts)), None)


def workspace_key(folder):
    """CLI logs may use Windows extended paths for the same desktop workspace."""
    path = os.path.normcase(os.path.normpath(folder))
    if os.name == "nt":
        if path.startswith("\\\\?\\unc\\"):
            return "\\\\" + path[8:]
        return path.removeprefix("\\\\?\\")
    return path


def associate(tasks, children, now):
    possibilities = {}
    owners = {}
    by_prompt = {}
    for i, child in enumerate(children):
        by_prompt.setdefault((child["target"], child["prompt"].strip()), []).append(i)
    for t in tasks:
        matches = []
        for i in by_prompt.get((t["target"], t["prompt"].strip()), []):
            c = children[i]
            if t.get("verified_peer") and c.get("session") and t["verified_peer"] != c["session"]:
                continue
            deadline = t["end"] or t["started"] + max(1800, float(t["timeout"])) + 60
            if not t["started"]-1 <= c["start"] <= deadline+1:
                continue
            if c["cwd"] and t["cwd"] and (not isinstance(c["cwd"], (str, os.PathLike))
                                        or workspace_key(c["cwd"]) != workspace_key(t["cwd"])):
                continue
            matches.append(i)
            owners[i] = owners.get(i,0) + 1
        possibilities[t["id"]] = matches
    for t in tasks:
        matches = possibilities[t["id"]]
        if len(matches) == 1 and owners[matches[0]] == 1:
            c = children[matches[0]]
            if c.get("session") and c["target"] == CODEX:
                t["child_id"] = c["session"]
            if c.get("agy_turn_id"):
                t["agy_turn_id"] = c["agy_turn_id"]
            t["reported_model"] = c["model"]
            t["events"] += [dict(time=c["start"],text="执行端会话已启动")] + c["events"]
            if c.get("reply_time"):
                t["events"].append(dict(time=c["reply_time"],text="执行端已输出回复"))
            if t["status"] == "回执超时":
                if c.get("reply_time"):
                    if c.get("reply_text"):
                        t["receipt_error"] = t["result"]
                        t["result"] = c["reply_text"]
                    t["status"] = "执行端已回复"
                    t["activity"] = "执行端记录了最终回复，发起端未收到正文"
                elif c.get("written_files"):
                    files = c["written_files"]
                    t["receipt_error"] = t["result"]
                    t["result"] = ("执行记录确认已修改以下文件：\n\n"
                                   + "\n".join("- " + Path(p).name for p in files)
                                   + "\n\n尚未收到最终回复。")
                    t["activity"] = f"已确认写入 {len(files)} 个文件，尚无最终回复"
                    if not t.get("live_process"):
                        t["status"] = "已修改文件 · 未回传"
                    t["updated"] = max(t["updated"], max(e["time"] for e in c["events"]))
                else:
                    progress = max((e["time"] for e in c["events"]), default=c["start"])
                    t["updated"] = max(t["updated"], progress)
                    if progress > t["end"]:
                        t["activity"] = "执行端最近进展 " + datetime.fromtimestamp(progress).strftime("%H:%M:%S")
                t["updated"] = max(t["updated"], c.get("reply_time") or 0)
            if not t["end"]:
                if c.get("reply_time"):
                    t["status"] = "等待回传"
                    t["activity"] = "执行端已输出回复，等待发起端工具回执"
                elif t["status"] != "状态待确认":
                    t["status"] = RUNNING
                    t["activity"] = t["events"][-1]["text"][:120]
                t["updated"] = max(e["time"] for e in t["events"])
        elif matches:
            t["events"].append(dict(time=t["started"],text="有多个可能的执行会话，未归属模型与中间消息"))
        if t["status"] == "回执超时":
            if t.get("live_process"):
                t["status"] = RUNNING
                t["activity"] = "执行进程仍在运行"
            else:
                t["status"] = "状态待确认"
                if t["activity"] == "回执超时":
                    t["activity"] = "回执等待已超时，暂无可确认的执行状态，继续核对原会话"
        if not t["end"] and not t.get("live_process") and now-t["updated"] > max(90,float(t["timeout"])+60):
            t["status"] = "状态待确认"
            t["activity"] = "尚无发起端最终回执"
        t["events"].sort(key=lambda e:e["time"])


class Monitor:
    def __init__(self, home=None, live_reader=None, history=None):
        self.home = Path(home or Path.home())
        self.codex_home = Path(os.environ.get("CODEX_HOME") or self.home/".codex") if home is None else self.home/".codex"
        self.anchor = 0
        self.turn_cache = {}
        self.calls = {}
        self.dsh_dispatches = {}
        self.agy_commands = monitor_agy.CodexCommands()
        self.active = {}
        self.files = {}
        self.warnings = []
        self.history_file = self.codex_home/"thread_history_1.sqlite"
        from bridge.router.live_jobs import agy_jobs
        self.live_reader = live_reader or (agy_jobs if home is None else lambda: [])
        self.observed = {}
        self.aliases = {}
        archive_root = self.home/'.task-monitor' if self.codex_home == self.home/'.codex' else self.codex_home/'.task-monitor'
        legacy_history = self.home/'.agent-monitor/history.sqlite3' if self.codex_home == self.home/'.codex' else None
        self.history = history or monitor_archive.History(archive_root/'history.sqlite3', legacy_history)
        self._backfill = True

    def _live(self, tasks, now):
        try:
            found = self.live_reader()
        except OSError as error:
            self.warnings.append("进程状态暂不可读："+str(error))
            found = []
        running = set()
        for key, start, prompt, model in found:
            running.add(key)
            if key not in self.observed:
                self.observed[key] = new_tasks("Codex",key,GEMINI,{"task":prompt,"model":model},start)[0]
        available = [t for t in tasks if t["target"] == GEMINI]
        matched = {}
        for key,t in self.observed.items():
            # The process must have started during the host's actual call.
            choices = [p for p in available if p["prompt"] == t["prompt"] and
                       p["started"]-1 <= t["started"] <= (p["end"] or now)+1]
            matched[key] = choices
        counts = {}
        for choices in matched.values():
            for p in choices:
                counts[p["id"]] = counts.get(p["id"],0)+1
        for key,t in list(self.observed.items()):
            choices = matched[key]
            if len(choices)==1 and counts[choices[0]["id"]]==1:
                self.aliases[choices[0]["id"]] = t["id"]
                if key in running:
                    choices[0]["live_process"] = True
                    if not choices[0]["end"]:
                        choices[0]["status"] = RUNNING
                        choices[0]["activity"] = "已观察到原执行进程"
            if not choices:
                row = dict(t,events=list(t["events"]),provisional=True)
                row["status"] = RUNNING if key in running else "状态待确认"
                row["activity"] = "桥已启动 Gemini 进程" if key in running else "执行进程已结束，等待发起端回执"
                row["events"] = [dict(time=t["started"],text="观察到 Codex 的桥启动 Gemini")]
                tasks.append(row)
            if key not in running and (choices or now-t["started"]>HISTORY_DAYS*86400):
                del self.observed[key]
        for t in tasks:
            if t["id"] in self.aliases:
                t["id"] = self.aliases[t["id"]]

    def _codex_parents(self, cutoff):
        columns = "rowid,thread_id,item_id,created_at_ms,started_at_ms,completed_at_ms,item_json"
        with closing(sqlite3.connect(self.history_file.as_uri()+"?mode=ro", uri=True, timeout=.25)) as db:
            db.execute("PRAGMA query_only=ON")
            # The initial scan reads the whole client journal. This limit applies only
            # to this short-lived, read-only connection, not the client's database.
            if self.anchor == 0:
                db.execute("PRAGMA mmap_size=536870912")
            db.execute("BEGIN")
            fields = {r[1] for r in db.execute("PRAGMA table_info(thread_items)")}
            columns += ",turn_id" if "turn_id" in fields else ",NULL"
            high = db.execute("SELECT coalesce(max(rowid),0) FROM thread_items").fetchone()[0]
            if high < self.anchor:
                self.anchor, self.active, self.calls = 0, {}, {}
                self.agy_commands = monitor_agy.CodexCommands()
                self.turn_cache.clear()
                self.dsh_dispatches.clear()
            if "turn_id" in fields:
                self.agy_commands.update(db, self.anchor, high)
            rows = db.execute(f"SELECT {columns} FROM thread_items WHERE rowid>? AND rowid<=? "
                              "AND item_type='mcpToolCall' AND json_valid(item_json) "
                              "AND (json_extract(item_json,'$.server')='agent-bridge' OR "
                              "(json_extract(item_json,'$.server')='deepseek-harness' AND "
                              "json_extract(item_json,'$.tool') IN ('dsh_submit','dsh_followup')))",
                              (self.anchor,high)).fetchall()
            inserted = {(row[1], row[2]) for row in rows}
            for thread, item in tuple(self.active):
                if (thread, item) in inserted:
                    continue
                row = db.execute(f"SELECT {columns} FROM thread_items WHERE thread_id=? AND item_id=?",
                                 (thread,item)).fetchone()
                if row:
                    rows.append(row)
                else:
                    self.active.pop((thread,item), None)
            for _,thread,item,created,start,end,raw,turn in rows:
                try:
                    b = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(b, dict) or not isinstance(start or created, (int, float)):
                    continue
                status = str(b.get("status") or "")
                key = thread,item
                running = status.lower() in {"inprogress","running","pending","started","in_progress"}
                # Some client versions publish the tool name before its arguments.
                if running:
                    self.active[key] = (start or created)/1000
                else:
                    self.active.pop(key, None)
                if b.get("server")=="deepseek-harness":
                    if not running:
                        entry=native_dsh_dispatch(b,thread,(start or created)/1000)
                        if entry:self.dsh_dispatches[key]=entry
                    continue
                tasks = new_tasks("Codex",item,b.get("tool"),b.get("arguments"),(start or created)/1000,thread)
                if not tasks:
                    continue
                if not running:
                    err = b.get("error")
                    raw_result = b.get("result")
                    result = raw_result if isinstance(raw_result, dict) else {}
                    message = text_content(raw_result) or (str(err.get("message",err)) if isinstance(err,dict) else str(err or ""))
                    duration = b.get("durationMs")
                    elapsed = duration if isinstance(duration, (int, float)) else 0
                    when = end/1000 if end else ((start or created) + elapsed)/1000
                    receipt(tasks,message,when,status,bool(err or result.get("isError")))
                    structured = result.get("structuredContent")
                    if len(tasks) == 1 and isinstance(structured, dict):
                        for name, key_name in (("bridge_delivery_id","delivery_id"), ("conversation_id","verified_peer")):
                            if isinstance(structured.get(name), str):
                                tasks[0][key_name] = structured[name]
                    if any(t["status"] == "回执超时" for t in tasks):
                        self.active[key] = (start or created)/1000
                for task in tasks:
                    task["turn_id"] = turn
                self.calls[key] = tasks
            turns = {}
            for (thread, item), batch in self.calls.items():
                if batch[0].get("turn_id") and (max(t["updated"] for t in batch) >= cutoff or
                                                (thread, item) in self.active or (thread, item) in inserted):
                    turns.setdefault((thread, batch[0]["turn_id"]), []).extend(batch)
            for key, batch in turns.items():
                revision = None
                if "updated_at_ordinal" in fields:
                    revision = db.execute("SELECT max(updated_at_ordinal) FROM thread_items "
                                          "WHERE thread_id=? AND turn_id=?", key).fetchone()[0]
                cached = self.turn_cache.get(key)
                if revision is None or cached is None or revision != cached[0]:
                    messages = []
                    for at, raw in db.execute("SELECT completed_at_ms,item_json FROM thread_items "
                            "WHERE thread_id=? AND turn_id=? AND item_type='agentMessage' "
                            "AND completed_at_ms IS NOT NULL AND json_valid(item_json) ORDER BY completed_at_ms,rowid", key):
                        msg = json.loads(raw)
                        if isinstance(msg, dict) and msg.get("phase") in ("commentary", "final_answer") and isinstance(msg.get("text"), str) and msg["text"].strip():
                            messages.append((at/1000, msg["phase"] == "final_answer", msg["text"]))
                    self.turn_cache[key] = revision, messages
                attach_host_messages(batch, self.turn_cache[key][1])
            self.turn_cache = {key:self.turn_cache[key] for key in turns}
            self.anchor = high
        return [t for key, batch in self.calls.items() for t in batch
                if max(t["started"], t["updated"])>=cutoff or key in self.active or key in inserted]

    def _cached(self, path, parse, stat, args=(), signature=None):
        key = (stat.st_mtime_ns,stat.st_size,signature)
        if path not in self.files or self.files[path][0] != key:
            self.files[path] = key, parse(path,*args)
        return self.files[path][1]

    def _codex_session_files(self, tasks):
        # A continued chat can live in a directory months older than its new dispatch.
        sessions = self.codex_home / "sessions"
        paths = set()
        known = {t["verified_peer"] for t in tasks if t.get("verified_peer")}
        state = self.codex_home / "state_5.sqlite"
        resolved = set()
        if known and state.is_file():
            try:
                root = sessions.resolve()
                with closing(sqlite3.connect(state.as_uri()+"?mode=ro", uri=True, timeout=.25)) as db:
                    for sid in known:
                        row = db.execute("SELECT rollout_path FROM threads WHERE id=?", (sid,)).fetchone()
                        if row and row[0]:
                            path = Path(row[0]).resolve()
                            if path.suffix == ".jsonl" and path.is_relative_to(root) and path.is_file():
                                paths.add(path)
                                resolved.add(sid)
            except (sqlite3.Error, OSError) as error:
                self.warnings.append("Codex 会话索引暂不可读：" + str(error))
        days = set()
        for task in tasks:
            if task.get("verified_peer") in resolved:
                continue
            day = datetime.fromtimestamp(task["started"])
            for offset in (-1,0,1):
                days.add((day+timedelta(days=offset)).strftime("%Y/%m/%d"))
        for day in days:
            paths.update((sessions/day).glob("*.jsonl"))
        return paths

    def snapshot(self):
        now = time.time()
        cutoff = 0 if self._backfill else now - HISTORY_DAYS*86400
        self.warnings = []
        try:
            parents = self._codex_parents(cutoff)
        except (sqlite3.Error,OSError) as error:
            self.warnings.append("Codex 记录暂不可读："+str(error))
            parents = [t for batch in self.calls.values() for t in batch]
        paths = self.home/".gemini/antigravity/brain"
        if not paths.is_dir():
            self.warnings.append("未找到反重力桌面会话记录目录")
        for path in paths.glob("*/.system_generated/logs/transcript_full.jsonl"):
            try:
                stat = path.stat()
                if stat.st_mtime >= cutoff:
                    parents.extend(t for t in self._cached(path,gemini_parent,stat) if max(t["started"],t["updated"])>=cutoff)
            except OSError as error:
                self.warnings.append("反重力记录暂不可读："+str(error))
        tasks = [dict(t,events=list(t["events"])) for t in parents]
        for t in tasks:
            # Keep the native host receipt ID even if the UI had already
            # selected a provisional process row before that receipt appeared.
            t["source_id"] = t["id"]
        self._live(tasks,now)
        cli = self.home/".gemini/antigravity-cli"
        try:
            metadata = monitor_agy.session_metadata(cli)
        except (sqlite3.Error, OSError) as error:
            metadata = {}
            self.warnings.append("agy 会话索引暂不可读："+str(error))
        children, direct = [], []
        for path in (cli/"brain").glob("*/.system_generated/logs/transcript_full.jsonl"):
            try:
                stat = path.stat()
                if stat.st_mtime < cutoff-86400:
                    continue
                turns = self._cached(path, gemini_children, stat)
                cwd, state = metadata.get(path.parents[2].name, ("", ""))
                for turn in turns:
                    if monitor_agy.quota_probe(turn["prompt"], cwd):
                        continue
                    children.append(dict(turn, cwd=cwd))
                    if turn["updated"] >= cutoff:
                        card = monitor_agy.task_card(turn, cwd, state, turn is turns[-1], now)
                        if card:
                            direct.append(card)
            except OSError as error:
                self.warnings.append("agy 执行记录暂不可读："+str(error))
        peers = {}
        if self.home == Path.home():
            from monitor_peer_history import outgoing
            try:
                peers = {t["delivery_id"]: t for t in outgoing(cutoff)}
            except (OSError, ValueError, sqlite3.Error) as error:
                self.warnings.append("桥接回执暂不可读："+str(error))
        subset = [t for t in tasks if t["target"] == CODEX]
        if subset:
            for task in subset:
                peer = peers.get(task.get("delivery_id"))
                if peer and peer.get("child_id") and not task.get("verified_peer"):
                    task["verified_peer"] = peer["child_id"]
            prompts = frozenset(t["prompt"].strip() for t in subset)
            for path in self._codex_session_files(subset):
                try:
                    stat = path.stat()
                    if stat.st_mtime >= cutoff-86400:
                        children.extend(self._cached(path,codex_children,stat,(prompts,),prompts))
                except OSError as error:
                    self.warnings.append("执行记录暂不可读："+str(error))
        # The archive owns old turns after backfill. Do not retain their full
        # event lists in the file cache for the lifetime of the desktop app.
        self.files = {path:entry for path,entry in self.files.items()
                      if entry[0][0] >= (cutoff-86400)*1_000_000_000}
        associate(tasks,children,now)
        for task in tasks:
            finish_timeline(task)
        dispatches = {}
        for key,row in self.dsh_dispatches.values():
            dispatches.setdefault(key,[]).append(row)
        if self.home == Path.home():
            from monitor_peer_history import dsh_context
            tasks.extend(peers.values())
            try:
                from monitor_dsh import rows as dsh_rows
                tasks.extend(dsh_rows(cutoff, *dsh_context(dispatches)))
            except (OSError, ValueError, ImportError, sqlite3.Error) as error:
                self.warnings.append("DSH 记录暂不可读："+str(error))
            tasks = reconcile_cards(tasks)
            try:
                from monitor_chains import attach_chains
                attach_chains(tasks, cutoff)
            except (OSError, ValueError, ImportError, sqlite3.Error) as error:
                self.warnings.append("任务关联暂不可读："+str(error))
        self.agy_commands.attach(direct, now)
        tasks = monitor_agy.visible_tasks([*tasks, *direct])
        try:
            tasks = self.history.merge(tasks)
            self._backfill = False
            # A delivery row is archived the first time it is seen, but its receipt arrives later.
            # Refresh the archived copy so a finished delivery stops showing as awaiting a receipt,
            # and write the correction back so it survives a restart.
            corrected = False
            for task in tasks:
                fresh = peers.get(task.get("delivery_id") or "")
                if fresh and task.get("id") == "peer/" + fresh["delivery_id"]:
                    updates = {key: fresh[key] for key in ("status", "activity", "result", "updated", "end")}
                    if any(task.get(key) != value for key, value in updates.items()):
                        task.update(updates)
                        corrected = True
            if corrected:
                tasks = self.history.merge(tasks)
            self.warnings.extend(getattr(self.history, "warnings", ()))
        except (sqlite3.Error, OSError, ValueError) as error:
            self.warnings.append("本地显示历史暂不可用："+str(error))
        attach_dsh_dispatches(tasks,dispatches)
        return sorted(reconcile_cards(monitor_agy.visible_tasks(tasks)),key=lambda t:t.get("started", 0),reverse=True)
