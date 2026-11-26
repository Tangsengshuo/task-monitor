"""Read public SQLite routes and explicitly change future deliveries from the monitor."""
from contextlib import ExitStack, closing, contextmanager
import json
import msvcrt
import os
from pathlib import Path
import sqlite3
import sys
import uuid

import desktop
import handoff
import routes

PROTOCOL = "task-monitor.bindings/1"
IDLE = "CASCADE_RUN_STATUS_IDLE"


def gemini_home(kind):
    return Path.home() / ".gemini" / ("antigravity-cli" if kind == "cli" else "antigravity")


def catalog(kind, cwd=None, peer=None):
    home = gemini_home(kind)
    index = home / "conversation_summaries.db"
    if not index.is_file():
        return []
    workspace = os.path.normcase(routes.canonical_path(cwd)) if cwd else None
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        columns = {r[1] for r in db.execute("PRAGMA table_info(conversation_summaries)")}
        if "conversation_id" not in columns or (cwd and "workspace_uris" not in columns):
            return []
        fields = [name if name in columns else "NULL"
                  for name in ("title", "last_modified_time", "workspace_uris", "status")]
        if "not_fully_idle" in columns:
            fields[-1] = f"CASE WHEN not_fully_idle THEN 'busy' ELSE {fields[-1]} END"
        query = "SELECT conversation_id, " + ", ".join(fields) + " FROM conversation_summaries"
        rows = (db.execute(query + " WHERE conversation_id=?", (peer,)) if peer
                else db.execute(query + " ORDER BY 3 DESC, 1"))
        items = []
        for key, title, at, uris, status in rows:
            try:
                key = routes.identity(key)
            except (ValueError, TypeError):
                continue
            if workspace and workspace not in desktop.workspace_folders(uris or ""):
                continue
            if (home / "conversations" / (key + ".db")).is_file():
                items.append(dict(id=key, title=title or "", at=at or "", status=status or ""))
        return items


def related_pending(db, owner, peers):
    sessions = [("Codex", owner)] + [("Gemini", peer) for peer in peers if peer]
    for provider, session in sessions:
        row = db.execute(
            "SELECT id FROM sends WHERE state='pending' "
            "AND ((source=? AND sid=?) OR (dest=? AND peer=?)) LIMIT 1",
            (provider, session, provider, session),
        ).fetchone()
        if row:
            return row[0]
    return ""


def describe(provider, key):
    if not key:
        return "未记录"
    try:
        if provider == "Gemini":
            for kind, label in (("cli", "CLI"), ("desktop", "桌面")):
                rows = catalog(kind, peer=key)
                if rows:
                    return f"{label} · {rows[0]['title'] or '未命名'}  ·  {key[-8:]}"
        if provider == "Codex":
            home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            with closing(sqlite3.connect((home / "state_5.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT title FROM threads WHERE id=?", (key,)).fetchone()
            if row and row[0]:
                return f"{' '.join(row[0].split())[:120]}  ·  {key[-8:]}"
    except (sqlite3.Error, OSError):
        pass
    return key


def binding_state(edge, pair, cwd):
    for record in (edge, pair):
        if record and os.path.normcase(routes.canonical_path(record["cwd"])) != os.path.normcase(cwd):
            raise ValueError("绑定记录与该 Codex 聊天的项目目录不一致。")
    direct = edge.get("task_id") in (desktop.DESKTOP, desktop.CHAT_ONLY)
    return dict(cli="" if direct else edge.get("peer", ""), direct=edge.get("peer", "") if direct else "",
                desktop=pair.get("desktop", ""), epoch=pair.get("epoch", ""), cwd=cwd)


@contextmanager
def snapshot():
    path = routes.root() / "peers.sqlite3"
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db


def inspect(args):
    source, dest = args["source"], args["dest"]
    caller, peer = args.get("caller", ""), args.get("receipt_peer", "")
    edge, pair, relations, pending = {}, {}, [], ""
    with snapshot() as db:
        if db and args.get("delivery_id"):
            row = db.execute("SELECT sid, peer, state FROM sends WHERE id=? AND source=? AND dest=?",
                             (args["delivery_id"], source, dest)).fetchone()
            if row and (not caller or caller == row["sid"]):
                caller = row["sid"]
                if row["state"] == "complete":
                    peer = row["peer"]
        owner = caller if source == "Codex" else peer if dest == "Codex" else ""
        if db and owner:
            edge = routes.edge(db, "Codex", owner, "Gemini")
            pair = handoff.lookup(db, owner)
            pending = related_pending(db, owner, [edge.get("peer"), pair.get("desktop")])
            if pending:
                row = db.execute("SELECT prompt FROM sends WHERE id=?", (pending,)).fetchone()
                pending = f"{' '.join((row[0] or '').split())[:64]}  ·  {pending}"
            dsh = routes.edge(db, "Codex", owner, "DSH")
            if dsh:
                relations.append(("DSH 对话", "DSH", dsh["peer"]))
        elif db and caller:
            for endpoint, target in db.execute("SELECT dest,peer FROM edges WHERE source=? AND sid=?", (source, caller)):
                relations.append((f"{source} → {endpoint}", endpoint, target))
            linked = handoff.lookup(db, caller, True) if source == "Gemini" else {}
            if linked:
                relations.append(("桌面交接给 Codex", "Codex", linked["sid"]))
                cli = routes.edge(db, "Codex", linked["sid"], "Gemini")
                if cli:
                    relations.append(("执行 CLI", "Gemini", cli["peer"]))

    # Resolve UI labels and project directories only after releasing the bridge snapshot.
    out = dict(history=f"{source} · {describe(source, caller)}\n→ {dest} · {describe(dest, peer)}")
    if owner:
        try:
            cwd = routes.workspace("Codex", routes.identity(owner), None)
            state = binding_state(edge, pair, cwd)
            for key, label in (("cli", "执行 CLI"), ("direct", "直接派单到桌面"), ("desktop", "桌面交接来源")):
                if state[key]:
                    relations.append((label, "Gemini", state[key]))
            if (routes.root() / "bindings.json").exists():
                raise ValueError("此目录含旧桥接记录。请选择独立的公开版状态目录后再编辑。")
            out.update(owner=owner, expected=state, owner_name=describe("Codex", owner), pending=pending)
        except (ValueError, OSError, sqlite3.Error) as exc:
            out["note"] = str(exc)
    out["relations"] = [label + "   " + describe(provider, key) for label, provider, key in relations]
    return out


@contextmanager
def cli_presence(peer):
    path = gemini_home("cli") / "presence" / (peer + ".lock")
    try:
        stream = path.open("r+b")
    except FileNotFoundError:
        yield
        return
    with stream:
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise ValueError("CLI 对话正在使用，请稍后刷新。") from exc
        yield


def change(args):
    owner = routes.identity(args["owner"])
    target = routes.identity(args["target"])
    kind = args["kind"]
    if kind not in ("cli", "desktop"):
        raise ValueError("未知绑定类型。")
    if (routes.root() / "bindings.json").exists():
        raise ValueError("此目录含旧桥接记录。请使用独立的公开版状态目录。")
    cwd = routes.workspace("Codex", owner, None)
    with ExitStack() as locks, routes.transaction() as db:
        edge = routes.edge(db, "Codex", owner, "Gemini")
        pair = handoff.lookup(db, owner)
        state = binding_state(edge, pair, cwd)
        if state != args.get("expected"):
            raise ValueError("绑定已改变，请刷新后重新选择。")
        if kind == "cli" and state["direct"]:
            raise ValueError("此聊天直接派单到桌面，请在原聊天中切换派单方式。")
        old = state["cli"] if kind == "cli" else state["direct"] or state["desktop"]
        if old == target:
            return {"saved": False}
        pending = related_pending(db, owner, [target, state["cli"], state["direct"], state["desktop"]])
        if pending:
            raise ValueError("正在执行或回执待核对：" + pending)
        if kind == "cli":
            for peer in sorted({old, target} - {""}):
                locks.enter_context(cli_presence(peer))
        rows = catalog(kind, cwd, target)
        if not rows:
            raise ValueError("目标不存在或不属于当前项目。")
        if rows[0]["status"] != IDLE:
            raise ValueError("目标正在执行或空闲状态未知。")
        if old:
            before = catalog(kind, peer=old)
            if before and before[0]["status"] != IDLE:
                raise ValueError("原目标正在执行或空闲状态未知。")
        reverse = routes.edge(db, "Gemini", target, "Codex")
        other = handoff.lookup(db, target, True)
        if reverse.get("peer", owner) != owner or other.get("sid", owner) != owner:
            raise ValueError("目标已与另一条 Codex 对话关联。")
        if kind == "desktop":
            log = desktop.target(target, cwd, False, require_idle=True)
            if not state["direct"] and not log.is_file():
                raise ValueError("目标桌面对话缺少可读取的历史。")
        if kind == "desktop" and not state["direct"]:
            db.execute("DELETE FROM handoffs WHERE sid=?", (owner,))
            db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?)", (owner, target, cwd, str(uuid.uuid4()), ""))
        else:
            db.execute("DELETE FROM edges WHERE source='Codex' AND sid=? AND dest='Gemini'", (owner,))
            db.execute("DELETE FROM edges WHERE source='Gemini' AND sid=? AND dest='Codex' AND peer=?", (old, owner))
            marker = edge["task_id"] if kind == "desktop" else ""
            routes.publish(db, "Codex", owner, "Gemini", target, cwd, marker)
            if kind == "cli":
                db.execute("UPDATE handoffs SET mark='' WHERE sid=?", (owner,))
    return {"saved": True}


def run(args):
    action = args["action"]
    if action == "inspect":
        return inspect(args)
    if action == "change":
        return change(args)
    if action == "candidates" and args["kind"] in ("cli", "desktop"):
        cwd = routes.workspace("Codex", routes.identity(args["owner"]), None)
        return {"items": catalog(args["kind"], cwd)}
    raise ValueError("未知操作。")


def main():
    root = str(routes.root().resolve())
    reply = {"protocol": PROTOCOL, "state_dir": root}
    try:
        packet = json.load(sys.stdin.buffer)
        if packet["protocol"] != PROTOCOL or packet["state_dir"] != root:
            raise ValueError("桥接接口版本或状态目录不匹配。")
        reply["result"] = run(packet["request"])
    except (ValueError, OSError, TypeError, KeyError, sqlite3.Error) as exc:
        reply["error"] = str(exc)
    sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8"))
