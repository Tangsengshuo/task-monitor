"""One Windows receiver for reply-enabled MeoW notifications from local Codex chats."""

import argparse
import json
import msvcrt
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote

import meow_agent as api
from meow_account import configure_account, load_account

ROOT = Path(os.environ["LOCALAPPDATA"]) / "MeoW"
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
WEEK = 7 * 86400
ACTIVE = ("waiting", "received", "submitting", "queued", "running", "uncertain")
POLLABLE = (*ACTIVE, "sending", "notice_unconfirmed")
NO_WINDOW = subprocess.CREATE_NO_WINDOW


def connect():
    ROOT.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(ROOT / "receiver.sqlite3", timeout=20, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("pragma journal_mode=wal")
    db.execute("""create table if not exists routes(
        task text primary key, thread text not null, rollout text not null, cwd text not null,
        title text not null, created integer not null, state text not null, due integer default 0,
        message_id text unique, body text, pos integer default 0, turn text,
        detail text default '', wake integer default 0, submitted integer default 0)""")
    return db


def original_chat(thread):
    for path in sorted(
        CODEX_HOME.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True
    ):
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as source:
            try:
                row = source.execute(
                    "select rollout_path,cwd,archived from threads where id=?", (thread,)
                ).fetchone()
            except sqlite3.OperationalError:
                continue
        if row and not row[2] and Path(row[0]).is_file() and Path(row[1]).is_dir():
            return row[:2]
    raise ValueError("Local unarchived Codex thread not found")


def request(action, account, task, **fields):
    nickname, key = account
    target = (
        api.PUSH + "/" + quote(nickname, safe="")
        if action == "notify"
        else api.MANAGE + "/agent/replies/pull"
    )
    body = dict(taskId=task, **fields)
    if action == "pull":
        body["nickname"] = nickname
    try:
        status, headers, data = api.post(target, key, body)
    except (OSError, HTTPException):
        return {"result": "unconfirmed"}
    if action == "notify" and data.get("status", 200) != 200 and data.get("data") is True:
        return {"result": "unconfirmed"}
    return api.result_for(action, status, headers, data)[0]


def launch():
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    subprocess.Popen(
        [str(pythonw), str(Path(__file__).resolve()), "serve"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )


def notify(db, args):
    thread = str(uuid.UUID(args.thread_id or os.environ.get("CODEX_THREAD_ID", "")))
    task = str(uuid.UUID(args.task_id)) if args.task_id else str(uuid.uuid4())
    if not args.title.strip() or not args.message.strip():
        raise ValueError("A title and message are required")
    rollout, cwd = original_chat(thread)
    key = load_account(ROOT)
    now = int(time.time())
    inserted = db.execute(
        """insert or ignore into routes(task,thread,rollout,cwd,title,created,state,due)
                             values(?,?,?,?,?,?,'sending',?)""",
        (task, thread, rollout, cwd, args.title, now, now + 90),
    ).rowcount
    if inserted:
        launch()
        result = request("notify", key, task, title=args.title, msg=args.message, category="Agent通知")
        state = {"reply_enabled": "waiting", "unconfirmed": "notice_unconfirmed"}.get(
            result["result"], result["result"]
        )
        update(db, task, state, result["result"])
    row = db.execute("select thread,state from routes where task=?", (task,)).fetchone()
    if row["thread"] != thread:
        raise ValueError("Notification ID belongs to another chat")
    if not inserted and row["state"] in POLLABLE:
        launch()
    print(json.dumps({"task_id": task, "thread_id": thread, "state": row["state"]}))
    return 0 if row["state"] in ACTIVE or row["state"] == "completed" else 1


def update(db, task, state, detail="", delay=0, **fields):
    values = dict(state=state, detail=detail, due=int(time.time()) + delay, **fields)
    db.execute(
        "update routes set " + ",".join(k + "=?" for k in values) + " where task=?",
        (*values.values(), task),
    )


def marker(row):
    return "[MeoW " + row["message_id"] + "]"


def receive(db, row, key):
    if time.time() - row["created"] >= WEEK:
        update(db, row["task"], "expired")
        return
    reply = request("pull", key, row["task"])
    result = reply["result"]
    if result == "message":
        # Pull consumes the remote message. Commit the original text before attempting delivery.
        update(db, row["task"], "received", message_id=reply["messageId"], body=reply["text"])
    elif result in ("empty", "unconfirmed", "error", "rate_limited"):
        delay = max(60, int(reply.get("retryAfter", 0)))
        state = "waiting" if row["state"] == "waiting" else "notice_unconfirmed"
        update(db, row["task"], state, result, delay)
        if result == "rate_limited":
            db.execute(
                "update routes set due=max(due,?) where state in ('waiting','notice_unconfirmed')",
                (int(time.time()) + delay,),
            )
    else:
        update(db, row["task"], result)


def codex_binary():
    binary = shutil.which("codex.exe")
    if binary:
        return binary
    # Windows Store updates can replace a versioned executable path.
    cmd = "(Get-AppxPackage OpenAI.Codex).InstallLocation"
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", cmd],
        check=False,
        capture_output=True,
        text=True,
        creationflags=NO_WINDOW,
        timeout=20,
    )
    exe = Path(r.stdout.strip()) / "app/resources/codex.exe"
    if not exe.is_file():
        raise FileNotFoundError("Codex CLI not found")
    return str(exe)


def submit(db, row):
    path, cwd = original_chat(row["thread"])
    executable = codex_binary()
    message = marker(row) + "\n" + row["body"]
    pos = Path(path).stat().st_size
    update(db, row["task"], "submitting", pos=pos, submitted=int(time.time()), rollout=path)
    # After this boundary, even a timeout is ambiguous. Never automatically enqueue a second copy.
    try:
        result = subprocess.run(
            [executable, "queue", "--thread", row["thread"], "--resume", "--message=" + message],
            cwd=cwd,
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            creationflags=NO_WINDOW,
            timeout=90,
        )
        output = result.stdout + result.stderr
        accepted = re.search(
            r"Queued message [0-9a-f-]+ for thread " + re.escape(row["thread"]), output, re.IGNORECASE
        )
        detail = "queue_ack" if accepted else "queue_receipt_unconfirmed"
        update(db, row["task"], "queued" if accepted else "uncertain", detail, delay=2)
    except (OSError, ValueError, subprocess.SubprocessError):
        update(db, row["task"], "uncertain", "queue_call_unconfirmed", delay=5)


def inspect_turn(db, row):
    pos, turn = row["pos"], row["turn"]
    state = "running" if turn else row["state"]
    with Path(row["rollout"]).open("rb") as log:
        log.seek(pos)
        for line in log:
            if not line.endswith(b"\n"):
                break
            pos += len(line)
            try:
                event = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                continue
            payload = event.get("payload", {})
            if event.get("type") != "event_msg":
                continue
            item = payload.get("item", {})
            if (
                payload.get("type") == "item_completed"
                and item.get("type") == "UserMessage"
                and payload.get("thread_id") == row["thread"]
                and any(
                    c.get("text", "").startswith(marker(row) + "\n") for c in item.get("content", [])
                )
            ):
                turn, state = payload["turn_id"], "running"
            if (
                turn
                and payload.get("turn_id") == turn
                and payload.get("type") in ("task_complete", "turn_aborted")
            ):
                state = "completed" if payload["type"] == "task_complete" else "aborted"
                update(db, row["task"], state, "original_chat_turn", pos=pos, turn=turn, body=None)
                return
    wake = row["wake"]
    elapsed = time.time() - row["submitted"]
    if not turn and not wake and row["state"] == "queued" and elapsed > 45:
        # Reopen the exact chat only if the original queue receipt has not led to a visible turn.
        # This is a public desktop deep link. No keystrokes, private IPC or additional messages.
        wake = 1
        try:
            os.startfile("codex://threads/" + row["thread"])
        except OSError:
            wake = 2
    if not turn and elapsed > 86400:
        state = "needs_review"
    update(
        db,
        row["task"],
        state,
        row["detail"],
        delay=5 if elapsed < 180 else 30,
        pos=pos,
        turn=turn,
        wake=wake,
    )


def serve(db):
    with (ROOT / "receiver.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return 0
        key = None
        while True:
            match = ",".join("?" for _ in POLLABLE)
            row = db.execute(
                f"select * from routes where state in ({match}) and due<=? order by due,created limit 1",
                (*POLLABLE, int(time.time())),
            ).fetchone()
            if row is None:
                # Serialize shutdown with new registrations: release the singleton before allowing a new insert.
                db.execute("begin immediate")
                remaining = db.execute(
                    f"select 1 from routes where state in ({match}) limit 1", POLLABLE
                ).fetchone()
                if not remaining:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                db.commit()
                if not remaining:
                    return 0
                time.sleep(3)
                continue
            try:
                if row["state"] in ("waiting", "sending", "notice_unconfirmed"):
                    key = key or load_account(ROOT)
                    receive(db, row, key)
                elif row["state"] == "received":
                    submit(db, row)
                else:
                    inspect_turn(db, row)
            except Exception as error:  # noqa: BLE001 - isolate failed routes in the shared worker
                # Keep unrelated chats running. Do not include credentials, reply text or command arguments in diagnostics.
                db.execute(
                    "update routes set detail=?,due=? where task=?",
                    (type(error).__name__, int(time.time()) + 60, row["task"]),
                )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    send = commands.add_parser("notify")
    send.add_argument("--thread-id")
    send.add_argument(
        "--task-id", help="Stable UUID for one notification; reusing it will not send twice"
    )
    send.add_argument("--title", required=True)
    send.add_argument("--message", required=True)
    commands.add_parser("serve")
    status = commands.add_parser("status")
    status.add_argument("--task-id")
    commands.add_parser("configure", help="Configure the signed-in Windows user's MeoW account locally")
    commands.add_parser("check", help="Check the local account configuration without contacting MeoW")
    args = parser.parse_args()
    if args.action in ("configure", "check"):
        try:
            if args.action == "configure":
                configure_account(ROOT)
            load_account(ROOT)
        except (ValueError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print("MeoW local configuration is ready.")
        return 0
    db = connect()
    if args.action == "notify":
        return notify(db, args)
    if args.action == "serve":
        return serve(db)
    query = "select task,thread,title,state,detail,message_id,turn,wake,created from routes"
    rows = (
        db.execute(query + " where task=?", (args.task_id,))
        if args.task_id
        else db.execute(query + " order by created desc limit 100")
    )
    print(json.dumps([dict(row) for row in rows], ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
