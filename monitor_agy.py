"""Task cards for turns recorded locally by the Antigravity CLI."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import urlsplit
from urllib.request import url2pathname


def requested_model(first):
    # Read CLI-generated settings only, never a model name in the user's prompt.
    _, end, metadata = (first.get("content") or "").rpartition("\n</USER_REQUEST>")
    if end:
        change = re.search(r"<USER_SETTINGS_CHANGE>\s*The user changed setting `Model Selection` from "
                           r"[^\n]+? to ([^\r\n<>]{1,100}?)\.(?:\s|</)", metadata)
        if change:
            return change[1]
    return ""


class CodexCommands:
    """Correlate CLI inputs with an overlapping Codex command containing the request."""

    def __init__(self):
        self.commands = {}
        self.pending = set()

    def update(self, db, low, high):
        columns = "rowid,thread_id,turn_id,created_at_ms,started_at_ms,completed_at_ms,item_json"
        query = f"SELECT {columns} FROM thread_items WHERE item_type='commandExecution' AND "
        rows = db.execute(query + "rowid>? AND rowid<=? AND json_valid(item_json) "
                          "AND json_extract(item_json,'$.command') LIKE '%agy%'",
                          (low, high)).fetchall()
        for key in tuple(self.pending):
            row = db.execute(query + "rowid=? AND json_valid(item_json)", (key,)).fetchone()
            if row:
                rows.append(row)
        for key, thread, turn, created, started, ended, raw in rows:
            item = json.loads(raw)
            if not isinstance(item, dict) or not isinstance(item.get("command"), str):
                continue
            cmd = item["command"]
            if not (re.search(r"(?i)\bagy(?:\.exe|\.cmd)?\b", cmd) and
                    re.search(r"(?i)(?:--print\b|--prompt\b|(?<!\w)-p\b|--input-format\b)", cmd)):
                continue
            if not isinstance(started or created, (int, float)):
                continue
            start = (started or created)/1000
            running = item.get("status") in ("inProgress", "running")
            end = ended/1000 if ended else None
            if end is None and not running:
                duration = item.get("durationMs")
                end = start + (duration/1000 if isinstance(duration, (int, float)) else 0)
            self.commands[key] = (thread, turn, start, end, " ".join(cmd.split()))
            if end is not None:
                self.pending.discard(key)
            else:
                self.pending.add(key)

    def attach(self, cards, now):
        for row in cards:
            prompt = " ".join(row["prompt"].removeprefix("/plan ").split())
            if not prompt:
                continue
            # Dynamic commands often append a file or other inputs to a literal brief.
            literal = prompt[:120]
            matches = set()
            for thread, turn, start, end, cmd in self.commands.values():
                if not start-1 <= row["started"] <= (end if end is not None else now)+1:
                    continue
                if literal not in cmd:
                    continue
                if len(literal) < 16 and not re.search(
                        r"(?:--print|--prompt|-p)(?:\s+|=)[\"']*" + re.escape(literal) + r"(?=[\"'\s]|$)", cmd):
                    continue
                matches.add((thread, turn))
            owners = {thread for thread, _ in matches}
            if len(owners) == 1:
                row.update(caller_session=owners.pop(), direction="Codex → Gemini")
                if len(matches) == 1:
                    row["turn_id"] = next(iter(matches))[1]


def session_metadata(root):
    path = root / "conversation_summaries.db"
    if not path.is_file():
        return {}
    query = "SELECT conversation_id, workspace_uris, status FROM conversation_summaries"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
        return {sid: (workspace(uris), status) for sid, uris, status in db.execute(query)}


def workspace(raw):
    try:
        uris = json.loads(raw)
        if not isinstance(uris, list) or not uris or not isinstance(uris[0], str):
            return ""
        uri = urlsplit(uris[0])
        if uri.scheme == "file":
            prefix = "//" + uri.netloc if uri.netloc and uri.netloc != "localhost" else ""
            # Older Windows url2pathname versions parse the drive before unquoting it.
            path = re.sub(r"^/([a-zA-Z])%3[aA](?=/|$)", r"/\1:", uri.path) if not prefix else uri.path
            return str(Path(url2pathname(prefix + path)))
    except (ValueError, TypeError, OSError):
        pass
    return ""


def quota_probe(prompt, cwd):
    """Recognize the scheduler's brief only in its dedicated current or legacy workspace."""
    if (prompt or "").strip().removeprefix("/plan ") != "只回复 OK" or not cwd:
        return False
    # History from older builds may contain a stray slash before a Windows drive.
    path = os.path.normpath(cwd).removeprefix("\\\\?\\")
    folder = Path(re.sub(r"^[\\/]([a-zA-Z]:[\\/])", r"\1", path))
    local = os.environ.get("LOCALAPPDATA")
    return bool(local and folder == Path(local) / "AntigravityQuotaTrigger/workspace") or (
        folder.name.startswith("agy-quota-") and folder.parent == Path(tempfile.gettempdir())
    )


def task_card(turn, cwd, session_state, last_turn, now):
    started, updated = turn["start"], turn["updated"]
    prompt = turn["prompt"]
    if quota_probe(prompt, cwd):
        return None
    end = turn["reply_time"]
    activity = "agy 已记录请求，等待执行结果"
    if end:
        status = activity = "执行端已回复"
    elif last_turn and session_state == "CASCADE_RUN_STATUS_RUNNING":
        status, activity = "执行中", "agy 会话正在运行"
    elif turn["last_error"]:
        status, activity = "执行错误", "agy 记录了错误，尚无最终回复"
    elif not last_turn:
        status = activity = "已由后续轮次接续"
    elif session_state == "CASCADE_RUN_STATUS_IDLE" or now - updated > 90:
        status, activity = "状态待确认", "agy 尚无最终回复"
    else:
        status = "已派出"
    events = [dict(time=started, text="agy 收到任务"), *turn["events"]]
    return dict(id=turn["agy_turn_id"], direction="agy CLI", target="agy_cli",
                child_id=turn["session"], prompt=prompt, title=" ".join(prompt.split())[:90],
                cwd=cwd, reported_model=turn["model"], requested_model=turn.get("requested_model", ""), result=turn["reply_text"],
                started=started, updated=updated, end=end, status=status, activity=activity, events=events)


def visible_tasks(tasks):
    """A later bridge receipt can identify a CLI card already present in the archive."""
    direct = {}
    for task in tasks:
        if task.get("target") == "agy_cli":
            direct.setdefault((task["child_id"], task["prompt"].strip()), []).append(task)
    claimed = {t["agy_turn_id"] for t in tasks if t.get("agy_turn_id") and t.get("target") == "antigravity_agent"}
    candidates = {}
    for task in tasks:
        if task.get("target") != "antigravity_agent" or task.get("agy_turn_id"):
            continue
        peer = task.get("verified_peer") or task.get("child_id")
        deadline = task.get("end") or task["started"] + max(1800, task.get("timeout") or 0) + 60
        matches = [t for t in direct.get((peer, task["prompt"].strip()), ())
                   if task["started"] - 1 <= t["started"] <= deadline + 1]
        if len(matches) == 1:
            key = matches[0]["id"]
            candidates[key] = candidates.get(key, 0) + 1
    claimed.update(key for key, count in candidates.items() if count == 1)
    return [task for task in tasks if task["id"] not in claimed
            and not (task.get("target") in ("agy_cli", "antigravity_agent")
                     and quota_probe(task.get("prompt"), task.get("cwd")))]
