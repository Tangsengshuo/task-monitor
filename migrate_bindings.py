"""Import an offline Windows bridge registry and SQLite history into the public bridge."""
import argparse
from contextlib import ExitStack, closing, contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent / "bridge/router"))
import routes


@contextmanager
def deny_writers(path):
    """Open an existing file for read, denying concurrent writers without changing it."""
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    create = api.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80000000, 1, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ValueError(f"请先退出占用旧状态的桥接进程，再重试迁移（{path.name}）。")
    try:
        yield
    finally:
        close = api.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close(handle)


def files_in(root):
    files = [root / name for name in ("bindings.json", "peers.sqlite3", "peers.sqlite3-wal", "peers.sqlite3-journal")]
    return {p for p in [*files, *root.glob("*.lock"), *(root / "peer-locks").glob("*.lock")] if p.is_file()}


def columns(db, table):
    return list(db.execute(f'PRAGMA table_info("{table}")'))


def tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def source_data(folder, scratch, schema):
    old_db = folder / "peers.sqlite3"
    registry = folder / "bindings.json"
    paths = files_in(folder)
    if registry not in paths and old_db not in paths:
        raise ValueError("目录里没有旧桥接的 bindings.json 或 peers.sqlite3。")
    with ExitStack() as stack:
        for p in sorted(paths):
            stack.enter_context(deny_writers(p))
        if files_in(folder) != paths:
            raise ValueError("旧桥接状态正在改变。")
        if (folder / "peers.sqlite3-journal").exists():
            raise ValueError("旧 SQLite 仍有回滚日志，请用原桥接正常关闭后再试。")
        for p in (old_db, folder / "peers.sqlite3-wal"):
            if p in paths:
                shutil.copyfile(p, scratch / p.name)
        registry_rows = json.loads(registry.read_text(encoding="utf-8-sig")) if registry in paths else {}
    if not isinstance(registry_rows, dict):
        raise ValueError("旧绑定登记表格式无效。")
    result = {}
    if old_db in paths:
        with closing(sqlite3.connect(scratch / old_db.name)) as db:
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("旧 SQLite 完整性检查失败。")
            for name in tables(db):
                if name == "browser_waits":
                    if db.execute("SELECT 1 FROM browser_waits LIMIT 1").fetchone():
                        raise ValueError("旧桥接有待确认的桌面投递。")
                    continue
                if name not in schema or [r[1] for r in columns(db, name)] != schema[name][0]:
                    raise ValueError("无法识别旧表结构：" + name)
                result[name] = db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
    return registry_rows, result


def legacy_workspace(owner, metadata, records):
    candidates = set()
    for key in ("cwd", "working_dir"):
        if metadata.get(key):
            candidates.add(metadata[key])
    for _, src, sid, dst, peer, cwd, *_ in records.get("sends", []):
        if (src == "Codex" and sid == owner) or (dst == "Codex" and peer == owner):
            if cwd:
                candidates.add(cwd)
    home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    state = home / "state_5.sqlite"
    if state.is_file():
        with closing(sqlite3.connect(state.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT cwd FROM threads WHERE id=?", (owner,)).fetchone()
            if row and row[0]:
                candidates.add(row[0])
    if not candidates or any(not Path(cwd).is_absolute() for cwd in candidates):
        raise ValueError("无法确定旧绑定的项目目录，请核对 CODEX_HOME 和原聊天：" + owner)
    canonical = {os.path.normcase(routes.canonical_path(cwd)): routes.canonical_path(cwd) for cwd in candidates}
    if len(canonical) != 1:
        raise ValueError("旧会话的项目目录记录冲突：" + owner)
    return next(iter(canonical.values()))


def normalize(registry, records):
    edges = {}
    def add(row):
        source, sid, dest, peer, cwd, marker = row
        if source not in routes.PROVIDERS or dest not in routes.PROVIDERS or source == dest or not Path(cwd).is_absolute():
            raise ValueError("旧路由的端点或工作目录无效。")
        row = source, routes.session_id(source, sid), dest, routes.session_id(dest, peer), cwd, marker
        key = row[:3]
        if key in edges and edges[key] != row:
            raise ValueError("旧桥接存在冲突的绑定：" + sid)
        edges[key] = row
    for row in records.get("edges", []):
        add(row)
    for sid, row in registry.items():
        sid = routes.identity(sid)
        if not isinstance(row, dict) or row.get("delivery_pending"):
            raise ValueError("旧 CLI 派单尚未确认或记录损坏：" + sid)
        peer = routes.identity(row["conversation_id"])
        old = edges.get(("Codex", sid, "Gemini"))
        if old:
            if old[3] != peer or old[5] in ("desktop-ui", "desktop-ui:chat-only"):
                raise ValueError("旧 JSON 和 SQLite 指向不同目标：" + sid)
            cwd, marker = old[4:]
        else:
            # Legacy JSON often only stores a session ID. Resolve its real project,
            # never assign it to the current terminal's working directory.
            cwd = legacy_workspace(sid, row, records)
            marker = ""
        add(("Codex", sid, "Gemini", peer, cwd, marker))
        add(("Gemini", peer, "Codex", sid, cwd, marker))
    for source, sid, dest, peer, cwd, marker in edges.values():
        reverse = edges.get((dest, peer, source))
        if not reverse or reverse[3] != sid or os.path.normcase(reverse[4]) != os.path.normcase(cwd):
            raise ValueError("旧路由缺少一致的反向记录：" + sid)
    records["edges"] = list(edges.values())
    if any(row[7] == "pending" for row in records.get("sends", [])):
        raise ValueError("旧桥接有等待回执的派单。")


def merge(db, records, schema, fingerprint, registry):
    db.executescript("BEGIN IMMEDIATE;\n" + routes.SCHEMA)
    db.execute("CREATE TABLE IF NOT EXISTS public_imports(fingerprint TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS imported_deliveries(id TEXT PRIMARY KEY)")
    db.executemany("INSERT OR IGNORE INTO imported_deliveries VALUES(?)",
                   ((row[0],) for row in records.get("sends", [])))
    db.execute("CREATE TABLE IF NOT EXISTS imported_trace_peers(id TEXT PRIMARY KEY, peer TEXT)")
    db.executemany("INSERT OR IGNORE INTO imported_trace_peers VALUES(?,?)",
                   ((ticket, registry.get(owner, {}).get("conversation_id"))
                    for ticket, source, owner, dest, *_ in records.get("delivery_trace", [])
                    if source == "Codex" and dest == "Gemini"))
    counts = {}
    if db.execute("SELECT 1 FROM public_imports WHERE fingerprint=?", (fingerprint,)).fetchone():
        return counts
    if db.execute("SELECT 1 FROM sends WHERE state='pending' LIMIT 1").fetchone():
        raise ValueError("目标桥接有等待回执的派单。")
    for name, rows in records.items():
        names, keys = schema[name]
        if [r[1] for r in columns(db, name)] != names:
            raise ValueError("目标表结构不兼容：" + name)
        where = " AND ".join(f'"{names[i]}"=?' for i in keys)
        placeholders = ",".join("?" for _ in names)
        for row in rows:
            old = db.execute(f'SELECT * FROM "{name}" WHERE {where}', [row[i] for i in keys]).fetchone()
            if old is not None:
                if old != tuple(row):
                    raise ValueError(f"目标 {name} 与旧记录冲突，已取消迁移。")
                continue
            db.execute(f'INSERT INTO "{name}" VALUES({placeholders})', row)
            counts[name] = counts.get(name, 0) + 1
    collision = db.execute("""SELECT 1 FROM handoffs h JOIN edges e
        ON e.source='Gemini' AND e.dest='Codex' AND e.sid=h.desktop
        WHERE e.peer<>h.sid OR e.task_id IN ('desktop-ui','desktop-ui:chat-only') LIMIT 1""").fetchone()
    direct_and_linked = db.execute("""SELECT 1 FROM handoffs h JOIN edges e
        ON e.source='Codex' AND e.dest='Gemini' AND e.sid=h.sid
        WHERE e.task_id IN ('desktop-ui','desktop-ui:chat-only') LIMIT 1""").fetchone()
    if collision or direct_and_linked:
        raise ValueError("目标桌面对话的交接与派单绑定冲突。")
    db.execute("INSERT INTO public_imports VALUES(?)", (fingerprint,))
    return counts


def migrate(source, target=None, dry_run=False):
    source = Path(source).resolve()
    target = Path(target or routes.root()).resolve()
    if source == target or target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError("请为旧状态和公开版选择相互独立的目录。")
    if (target / "bindings.json").exists():
        raise ValueError("目标目录含旧版 bindings.json，请选择独立的公开版目录。")
    dest = target / "peers.sqlite3"
    with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as template:
        template.executescript(routes.SCHEMA)
        schema = {}
        for name in tables(template):
            info = columns(template, name)
            schema[name] = [r[1] for r in info], [i for i,r in enumerate(info) if r[5]]
        registry, records = source_data(source, Path(tmp), schema)
        normalize(registry, records)
        data = json.dumps({k: sorted(json.dumps(row, ensure_ascii=False) for row in rows)
                           for k, rows in records.items()}, sort_keys=True)
        fingerprint = hashlib.sha256(data.encode()).hexdigest()
        if dry_run:
            with closing(sqlite3.connect(":memory:")) as db:
                if dest.exists():
                    with closing(sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)) as old:
                        old.backup(db)
                return merge(db, records, schema, fingerprint, registry)
        target.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            with closing(sqlite3.connect(dest, timeout=5)) as db, db:
                return merge(db, records, schema, fingerprint, registry)
        # Windows rename never replaces an existing destination. Two first imports
        # can race without overwriting a database created by the monitor.
        with tempfile.TemporaryDirectory(dir=target) as stage:
            fresh = Path(stage) / dest.name
            with closing(sqlite3.connect(fresh)) as db, db:
                counts = merge(db, records, schema, fingerprint, registry)
            fresh.rename(dest)
            return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        counts = migrate(args.source, args.target, args.dry_run)
        print(("预检" if args.dry_run else "导入") + "：" + json.dumps(counts))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"迁移停止：{exc}\n")
