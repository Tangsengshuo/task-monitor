"""Task cards for turns recorded locally by the Antigravity CLI."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import urlsplit
from urllib.request import url2pathname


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
            return str(Path(url2pathname(prefix + uri.path)))
    except (ValueError, TypeError, OSError):
        pass
    return ""


def task_card(turn, cwd, session_state, last_turn, now):
    started, updated = turn["start"], turn["updated"]
    prompt = turn["prompt"]
    # The monitor's own scheduled quota probe also writes a CLI transcript.
    folder = Path(cwd)
    if (prompt == "只回复 OK" and folder.name.startswith("agy-quota-")
            and folder.parent == Path(tempfile.gettempdir())):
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
                cwd=cwd, reported_model=turn["model"], requested_model="", result=turn["reply_text"],
                started=started, updated=updated, end=end, status=status, activity=activity, events=events)


def visible_tasks(tasks):
    """A later bridge receipt can identify a CLI card already present in the archive."""
    direct = {}
    for task in tasks:
        if task.get("target") == "agy_cli":
            direct.setdefault((task["child_id"], task["prompt"].strip()), []).append(task)
    claimed = {t["agy_turn_id"] for t in tasks if t.get("agy_turn_id")}
    for task in tasks:
        if task.get("target") != "antigravity_agent":
            continue
        peer = task.get("verified_peer") or task.get("child_id")
        deadline = task.get("end") or task["started"] + max(1800, task.get("timeout") or 0) + 60
        matches = [t for t in direct.get((peer, task["prompt"].strip()), ())
                   if task["started"] - 1 <= t["started"] <= deadline + 1]
        if len(matches) == 1:
            claimed.add(matches[0]["id"])
    return [task for task in tasks if task["id"] not in claimed]
