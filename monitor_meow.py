"""Durable outbox for opted-in Codex turns. The user-side receiver owns phone delivery."""

import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path

from bridge.router import cli_runtime

LABELS = {
    "ready": "等待发送",
    "sending": "正在核对发送",
    "waiting": "通知已发 · 等待手机回复",
    "received": "手机已回 · 回复已保存",
    "queued": "Codex 已接受 · 等待原聊天执行",
    "running": "原聊天正在执行手机安排",
    "completed": "原聊天执行轮次已结束",
    "ordinary": "已发普通通知 · 本条不能回复",
    "notice_unconfirmed": "通知送达待核对",
    "submitting": "正在向原聊天提交",
    "uncertain": "原聊天投递待核对",
    "needs_review": "需要人工核查",
    "expired": "任务已过期",
    "aborted": "原聊天执行中止",
    "unauthorized": "鉴权失败",
    "forbidden": "授权失败",
    "auth_failed": "鉴权失败",
    "closed": "回复入口已关闭",
    "disabled": "已关闭续办",
    "rate_limited": "服务限流",
    "error": "接收程序报告错误",
}
PENDING = {
    "ready",
    "sending",
    "waiting",
    "received",
    "queued",
    "running",
    "submitting",
    "uncertain",
    "notice_unconfirmed",
}


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def invoke(action, event, home):
    script = home / "skills/meow-agent-reply/scripts/shared_receiver.py"
    if not script.is_file():
        raise ValueError("尚未安装手机续办组件。请在仓库目录运行 python install_meow.py --configure。")
    if os.name == "nt":
        import ctypes

        session = ctypes.c_ulong()
        if (
            not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
            or not session.value
        ):
            raise ValueError("请从登录用户的桌面启动监视器")
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        exe = exe.with_name("python.exe")
    args = [str(exe), str(script), action, "--task-id", event["task"]]
    if action == "notify":
        args += [
            "--thread-id",
            event["thread"],
            "--title=" + event["title"],
            "--message=" + event["summary"],
        ]
    env = dict(os.environ, PYTHONUTF8="1", CODEX_HOME=str(home))
    env.pop("CODEX_THREAD_ID", None)
    # The optional receiver resolves codex.exe via PATH. Scope this to its process.
    try:
        directory = cli_runtime.latest("codex").path.parent
    except FileNotFoundError:
        pass  # Status and ordinary notifications still work without a local CLI.
    else:
        env["PATH"] = os.pathsep.join((str(directory), env.get("PATH", "")))
    run = subprocess.run(
        args,
        cwd=script.parent,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        encoding="utf8",
        errors="replace",
        timeout=40,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        return json.loads(run.stdout)
    except ValueError:
        # Never log the command, credentials or raw subprocess output.
        if "credential" in run.stderr.lower() or "dpapi" in run.stderr.lower():
            raise ValueError("当前用户的 MeoW 凭据不可用") from None
        if "unarchived Codex thread" in run.stderr:
            raise ValueError("原聊天不存在或已经归档") from None
        raise RuntimeError(f"接收程序未返回 JSON，退出码 {run.returncode}") from None


class ReplyStore:
    def __init__(self, path, home, call=invoke):
        self.path, self.home, self.call = Path(path), Path(home), call
        self.recover_receiver = True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions(thread TEXT PRIMARY KEY, since INTEGER NOT NULL, enabled_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS notices(
                    task TEXT PRIMARY KEY, thread TEXT NOT NULL, origin TEXT NOT NULL,
                    title TEXT NOT NULL, summary TEXT NOT NULL, ended INTEGER NOT NULL,
                    started INTEGER NOT NULL, cwd TEXT NOT NULL,
                    state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', message_id TEXT, turn TEXT,
                    due REAL NOT NULL DEFAULT 0, UNIQUE(thread,origin));
                CREATE INDEX IF NOT EXISTS notices_due ON notices(due);
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def chats(self):
        with closing(readonly(self.home / "state_5.sqlite")) as db:
            fields = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            title = "coalesce(nullif(name,''),title)" if "name" in fields else "title"
            return [
                (r[0], " ".join((r[1] or "未命名聊天").split())[:90])
                for r in db.execute(
                    f"SELECT id,{title} FROM threads WHERE archived=0 ORDER BY updated_at DESC"
                )
            ]

    def enabled(self, thread):
        with closing(self.connect()) as db:
            return bool(db.execute("SELECT 1 FROM subscriptions WHERE thread=?", (thread,)).fetchone())

    def setup_hint(self):
        scripts = self.home / "skills/meow-agent-reply/scripts"
        if not all((scripts / name).is_file() for name in ("shared_receiver.py", "meow_agent.py")):
            return "手机续办为可选组件。需要时，请在仓库目录运行 python install_meow.py --configure。"
        if (scripts / "meow_account.py").is_file() and not (Path(os.environ["LOCALAPPDATA"]) / "MeoW/reply-account.json").is_file():
            return "接收程序已安装。请在本机终端运行 python install_meow.py --configure，配置自己的 MeoW 账号。"
        return ""

    def switch(self, thread, enabled):
        thread = str(uuid.UUID(thread))
        if enabled and self.call is invoke:
            hint = self.setup_hint()
            if hint:
                raise ValueError(hint)
        if enabled and thread not in dict(self.chats()):
            raise ValueError("请选择存在且未归档的 Codex 聊天")
        with closing(self.connect()) as db, db:
            if enabled:
                # Codex stores whole seconds. Snapshot the most recent completed ordinal as well
                # so an already completed turn within this second cannot trigger a notification.
                with closing(readonly(self.home / "thread_history_1.sqlite")) as history:
                    ordinal = history.execute(
                        "SELECT coalesce(max(rollout_ordinal),-1) FROM thread_turns WHERE thread_id=? AND status='completed'",
                        (thread,),
                    ).fetchone()[0]
                db.execute(
                    "INSERT OR IGNORE INTO subscriptions VALUES(?,?,?)",
                    (thread, ordinal, int(time.time())),
                )
            else:
                db.execute("DELETE FROM subscriptions WHERE thread=?", (thread,))
                db.execute(
                    "UPDATE notices SET state='disabled',detail='已关闭续办',due=0 WHERE thread=? AND state='ready'",
                    (thread,),
                )

    def events(self, thread):
        with closing(self.connect()) as db:
            return list(
                db.execute(
                    "SELECT * FROM notices WHERE thread=? ORDER BY ended DESC,origin DESC", (thread,)
                )
            )

    def add_missing_cards(self, tasks):
        """Native Codex-only turns also need a selectable task detail."""
        with closing(self.connect()) as db:
            events = list(db.execute("SELECT * FROM notices ORDER BY ended DESC"))
        if not events:
            return tasks
        linked = {
            (r.get("caller_session"), r.get("turn_id"))
            for r in tasks
            if r.get("direction", "").startswith("Codex →")
        }
        result = list(tasks)
        for row in events:
            if (row["thread"], row["origin"]) in linked:
                continue
            result.append(
                {
                    "id": "codex-turn/" + row["thread"] + "/" + row["origin"],
                    "direction": "Codex",
                    "target": "codex_turn",
                    "caller_session": row["thread"],
                    "turn_id": row["origin"],
                    "title": (row["summary"] or row["title"] or "Codex").splitlines()[0][:120],
                    "status": "已完成",
                    "updated": row["ended"],
                    "started": row["started"],
                    "end": row["ended"],
                    "activity": "Codex 原聊天轮次已结束",
                    "cwd": row["cwd"],
                    "result": row["summary"],
                    "events": [{"time": row["ended"], "text": "原聊天给出最终答复"}],
                }
            )
        return sorted(result, key=lambda r: r.get("started") or r.get("end") or 0, reverse=True)

    def discover(self):
        with closing(self.connect()) as db, db:
            channels = list(db.execute("SELECT thread,since,enabled_at FROM subscriptions"))
            if not channels:
                return
            with (
                closing(readonly(self.home / "thread_history_1.sqlite")) as hist,
                closing(readonly(self.home / "state_5.sqlite")) as state,
            ):
                fields = {r[1] for r in state.execute("PRAGMA table_info(threads)")}
                title_column = "coalesce(nullif(name,''),title)" if "name" in fields else "title"
                for thread, since, enabled_at in channels:
                    chat = state.execute(
                        f"SELECT {title_column},cwd FROM threads WHERE id=? AND archived=0", (thread,)
                    ).fetchone()
                    if not chat:
                        continue
                    rows = hist.execute(
                        """SELECT t.turn_id,t.started_at,t.completed_at,i.item_json
                        FROM thread_turns t JOIN thread_items i ON i.thread_id=t.thread_id
                        AND i.turn_id=t.turn_id AND i.item_id=t.final_agent_item_id
                        WHERE t.thread_id=? AND t.rollout_ordinal>? AND t.status='completed'
                        AND t.completed_at>=? AND i.item_type='agentMessage'""",
                        (thread, since, enabled_at),
                    )
                    existing = {
                        r[0] for r in db.execute("SELECT origin FROM notices WHERE thread=?", (thread,))
                    }
                    for turn, started, ended, raw in rows:
                        if turn in existing:
                            continue
                        try:
                            msg = json.loads(raw)
                        except (ValueError, TypeError):
                            continue
                        if not isinstance(msg, dict) or not isinstance(msg.get("text"), str):
                            continue
                        answer = msg["text"].strip()
                        if not answer or msg.get("phase") not in ("final_answer", None):
                            continue
                        summary = answer if len(answer) <= 1400 else answer[:1399].rstrip() + "…"
                        title = " ".join((chat[0] or answer.splitlines()[0]).split())[:90]
                        db.execute(
                            """INSERT OR IGNORE INTO notices(task,thread,origin,title,summary,ended,started,cwd,state)
                            SELECT ?,?,?,?,?,?,?,?,'ready' FROM subscriptions WHERE thread=? AND since=? AND enabled_at=?""",
                            (
                                str(uuid.uuid4()),
                                thread,
                                turn,
                                title,
                                summary,
                                ended,
                                started or ended,
                                chat[1] or "",
                                thread,
                                since,
                                enabled_at,
                            ),
                        )

    def tick(self):
        try:
            self.discover()
        finally:
            self.reconcile()

    def reconcile(self):
        now = time.time()
        with closing(self.connect()) as db:
            # Claim one operation at a time across monitor instances; never hold a DB lock during I/O.
            db.execute("BEGIN IMMEDIATE")
            states = ",".join("?" for _ in PENDING)
            row = db.execute(
                f"SELECT * FROM notices WHERE due<=? AND state IN ({states}) ORDER BY due,ended LIMIT 1",
                (now, *PENDING),
            ).fetchone()
            if not row:
                return
            task, thread = row["task"], row["thread"]
            new = row["state"] == "ready"
            state = "sending" if new else row["state"]
            lease = now + 95
            db.execute("UPDATE notices SET due=?,state=? WHERE task=?", (lease, state, task))
            db.commit()
            detail, message, turn = row["detail"], row["message_id"], row["turn"]
            try:
                if new:
                    data = self.call("notify", row, self.home)
                else:
                    result = self.call("status", row, self.home)
                    if result == [] and state == "sending" and self.enabled(thread):
                        # Receiver inserts its own unique task ID before contacting MeoW.
                        data = self.call("notify", row, self.home)
                    elif isinstance(result, list) and len(result) == 1:
                        data = result[0]
                    else:
                        raise ValueError("接收程序没有该事件记录，请核查")
                if (
                    data.get("thread_id", data.get("thread")) != thread
                    or data.get("task_id", data.get("task")) != task
                    or not isinstance(data.get("state"), str)
                ):
                    raise ValueError("接收程序返回的事件或聊天标识不匹配")
                if self.recover_receiver and data["state"] in PENDING and data.get("task") == task:
                    # status confirmed a durable route. The receiver's notify on this exact UUID
                    # only wakes its singleton after a Windows restart; it cannot send a second push.
                    self.call("notify", row, self.home)
                    self.recover_receiver = False
                elif new:
                    self.recover_receiver = False
                state = data["state"]
                detail = str(data.get("detail") or "")
                message = data.get("message_id") or message
                turn = data.get("turn") or turn
            except ValueError as exc:
                state, detail = "needs_review", str(exc)
            except (
                OSError,
                subprocess.SubprocessError,
                RuntimeError,
                TypeError,
                AttributeError,
            ) as exc:
                detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            with db:
                db.execute(
                    "UPDATE notices SET state=?,detail=?,message_id=?,turn=?,due=? WHERE task=? AND due=?",
                    (
                        state,
                        detail,
                        message,
                        turn,
                        time.time() + (12 if state in PENDING else 0),
                        task,
                        lease,
                    ),
                )
