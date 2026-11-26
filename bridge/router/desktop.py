"""Route to an existing Antigravity desktop conversation through its native editor."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import uuid
from urllib.parse import urlsplit
from urllib.request import url2pathname

import desktop_receipt
import routes

DESKTOP = "desktop-ui"
CHAT_ONLY = "desktop-ui:chat-only"
COMPOSER_LOCK = str(uuid.uuid5(uuid.NAMESPACE_URL, "agent-bridge/Antigravity/desktop-composer"))


class Unconfirmed(ValueError):
    """The UI may already have submitted the message."""

def find_by_title(title):
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Specify the desktop conversation's exact title.")
    index = Path.home() / ".gemini/antigravity/conversation_summaries.db"
    with contextlib.closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT conversation_id FROM conversation_summaries WHERE title=? LIMIT 2",
                          (title,)).fetchall()
    if len(rows) != 1:
        raise ValueError("The desktop title has zero or multiple matches. Specify the exact conversation_id.")
    return routes.identity(rows[0][0])


class Busy(ValueError):
    """The desktop's native status is currently not idle."""


def workspace_folders(raw):
    try:
        uris = json.loads(raw)
    except ValueError:
        uris = raw.splitlines()
    if isinstance(uris, str):
        uris = [uris]
    folders = set()
    if not isinstance(uris, list):
        return folders
    for item in uris:
        if not isinstance(item, str):
            continue
        uri = urlsplit(item)
        if uri.scheme == "file" and not uri.netloc:
            path = re.sub(r"^/([a-zA-Z])%3[Aa](?=/|$)", r"/\1:", uri.path)
            folders.add(os.path.normcase(routes.canonical_path(url2pathname(path))))
    return folders


def target(peer, cwd, chat_only, require_idle=False):
    peer = routes.identity(peer)
    home = Path.home() / ".gemini/antigravity"
    with contextlib.closing(sqlite3.connect(
        (home / "conversation_summaries.db").as_uri() + "?mode=ro", uri=True
    )) as db:
        row = db.execute("SELECT workspace_uris,status FROM conversation_summaries "
                         "WHERE conversation_id=?", (peer,)).fetchone()
    if row is None or not (home / "conversations" / (peer + ".db")).is_file():
        raise ValueError("The specified desktop conversation does not exist.")
    if require_idle and row[1] != "CASCADE_RUN_STATUS_IDLE":
        raise Busy("The target desktop conversation is busy or its state is unknown.")
    if row[0]:
        if os.path.normcase(routes.canonical_path(cwd)) not in workspace_folders(row[0]):
            raise ValueError("The desktop chat's project folder differs from the Codex workspace.")
    elif not chat_only:
        raise ValueError("The desktop chat has no registered folder. For conversation-only use, bind with chat_only:true.")
    return home / "brain" / peer / ".system_generated/logs/transcript_full.jsonl"


async def deliver(peer, cwd, marker, task, args, ticket):
    if os.environ.get("TASK_MONITOR_DESKTOP_DELIVERY", "1") != "1":
        raise ValueError("Desktop delivery is disabled. Use the CLI route or explicitly configure an authorized desktop integration.")
    unsupported = set(args) - {"task", "working_dir", "codex_thread_id", "request_id",
                               "source_session_id", "unbound", "timeout_seconds", "desktop_delivery"}
    if unsupported:
        raise ValueError("Desktop delivery uses the existing window's model and permissions. "
                         "Unsupported overrides: " + ", ".join(sorted(unsupported)))
    default_timeout = 900 if args.get("desktop_delivery") == "remote_browser" else 300
    timeout = min(1800, max(1, int(args.get("timeout_seconds") or default_timeout)))
    if args.get("desktop_delivery") == "remote_browser":
        log = target(peer, cwd, marker == CHAT_ONLY, require_idle=True)
        baseline = desktop_receipt.cursor(log)
        with routes.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS browser_waits (ticket TEXT PRIMARY KEY)")
            db.execute("INSERT INTO browser_waits VALUES (?)", (ticket,))
        try:
            return await wait_for_answer(log, baseline, task, peer, cwd, marker, timeout, ticket)
        except Unconfirmed as exc:
            with routes.transaction() as db:
                unclaimed = db.execute("DELETE FROM browser_waits WHERE ticket=?", (ticket,)).rowcount
            if unclaimed:
                raise ValueError("The browser did not claim this delivery. No message was submitted by the bridge.") from exc
            raise
        finally:
            with routes.transaction() as db:
                db.execute("DELETE FROM browser_waits WHERE ticket=?", (ticket,))
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in task):
        raise ValueError("Desktop delivery currently accepts one line without control characters.")
    with routes.delivery_lock(COMPOSER_LOCK):
        log = target(peer, cwd, marker == CHAT_ONLY, require_idle=True)
        baseline = desktop_receipt.cursor(log)
        script = Path(__file__).with_name("desktop_send.ps1")
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        proc = await asyncio.create_subprocess_exec(str(shell), "-NoProfile", "-NonInteractive",
            "-STA", "-File", str(script), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            out, err = await asyncio.wait_for(proc.communicate(
                json.dumps({"peer": peer, "task": task}).encode("utf-8")), 40)
            receipt = json.loads(out.decode("utf-8-sig"))
        except (ValueError, TimeoutError, asyncio.CancelledError) as exc:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise Unconfirmed(f"Desktop submission unconfirmed. Inspect delivery {ticket} before retrying.") from exc
        if not receipt.get("submitted"):
            message = receipt.get("error") or "Desktop submission failed."
            if receipt.get("uncertain"):
                raise Unconfirmed(f"{message} Inspect delivery {ticket} before retrying.")
            raise ValueError(message)
    return await wait_for_answer(log, baseline, task, peer, cwd, marker, timeout, ticket)


async def wait_for_answer(log, baseline, task, peer, cwd, marker, timeout, ticket):
    deadline = asyncio.get_running_loop().time() + timeout
    try:
        while True:
            reply = desktop_receipt.poll(log, baseline, task)
            if reply is not None:
                try:
                    target(peer, cwd, marker == CHAT_ONLY, require_idle=True)
                except Busy:
                    pass
                else:
                    return reply
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.8)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise Unconfirmed(f"Receipt could not be correlated for {ticket}: {exc}") from exc
    raise Unconfirmed(f"No verified result yet for chat {peer}, delivery {ticket}. Inspect the original turn before retrying.")
