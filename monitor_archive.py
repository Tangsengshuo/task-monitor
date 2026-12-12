"""Local display history. Polling and filtering never remove a durable task."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def valid_record(record):
    if not isinstance(record, dict):
        return False
    for field in ("id", "status"):
        if not isinstance(record.get(field), str) or not record[field].strip():
            return False
    for field in ("started", "updated", "end"):
        value = record.get(field, 0)
        # Only Unix seconds within the representable calendar range.
        if type(value) not in (int, float) or not -62135596800 <= value < 253402300800:
            return False
    return all(isinstance(record.get(field, ""), str)
               for field in ("direction", "prompt", "source_id", "agy_turn_id"))


class History:
    def __init__(self, path, legacy_path=None):
        self.path = Path(path)
        self.legacy_path = legacy_path
        self.records = {}
        self.encoded = {}
        self.loaded = False
        self.broken = set()
        self.warnings = []
        self.legacy_warning = ""

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(self.path, timeout=1)

    def _load(self):
        with closing(self._connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS task_history (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            if self.legacy_path is not None and self.legacy_path.is_file():
                try:
                    uri = self.legacy_path.resolve().as_uri() + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as old:
                        rows = old.execute("SELECT id,payload FROM task_history WHERE id IS NOT NULL")
                        db.executemany("INSERT OR IGNORE INTO task_history(id,payload) VALUES(?,?)", rows)
                except (sqlite3.Error, OSError):
                    self.legacy_warning = "旧版显示历史暂不可读"
            for key, payload in db.execute("SELECT id,payload FROM task_history"):
                try:
                    record = json.loads(payload)
                except (TypeError, ValueError, RecursionError):
                    record = None
                if not valid_record(record) or record["id"] != key:
                    self.broken.add(key)
                    continue
                self.records[key] = record
                self.encoded[key] = payload
        self.loaded = True

    def merge(self, tasks):
        if not self.loaded:
            self._load()
        changed = {}
        present = set()
        result = []
        skipped = 0
        for row in tasks:
            if not valid_record(row):
                skipped += 1
                continue
            if row.get("provisional"):
                result.append(row)
                continue
            key = row.get("source_id") or row["id"]
            # A process alias is useful only while that instance is running.
            saved = dict(row, id=key)
            saved.pop("live_process", None)
            # Preserve an exact match even after the CLI journal rotates.
            previous_turn = self.records.get(key, {}).get("agy_turn_id")
            if previous_turn and not row.get("agy_turn_id") and row.get("target") == "antigravity_agent":
                peer = row.get("verified_peer")
                if not peer or previous_turn.startswith(f"agy/{peer}/"):
                    saved["agy_turn_id"] = previous_turn
                    row["agy_turn_id"] = previous_turn
            try:
                payload = json.dumps(saved, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            except (ValueError, TypeError, RecursionError):
                skipped += 1
                continue
            result.append(row)
            present.add(key)
            if self.encoded.get(key) != payload:
                changed[key] = payload
        if changed:
            with closing(self._connect()) as db, db:
                db.executemany("INSERT INTO task_history(id,payload) VALUES(?,?) "
                               "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload", changed.items())
            self.encoded.update(changed)
            self.records.update((key,json.loads(payload)) for key,payload in changed.items())
            self.broken.difference_update(changed)
        self.warnings = [self.legacy_warning] if self.legacy_warning else []
        if self.broken or skipped:
            self.warnings.append(f"显示历史已跳过 {len(self.broken)+skipped} 条异常记录")
        for key, record in self.records.items():
            if key in present:
                continue
            if record['status'] in ('已派出','执行中','运行中','等待回传','等待回执'):
                record = dict(record, status='状态待确认', activity='已存档，等待执行端更新')
            result.append(record)
        return result
