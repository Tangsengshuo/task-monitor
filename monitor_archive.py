"""Local display history. Polling and filtering never remove a durable task."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3


class History:
    def __init__(self, path, legacy_path=None):
        self.path = Path(path)
        self.legacy_path = legacy_path
        self.records = {}
        self.encoded = {}
        self.loaded = False

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(self.path, timeout=1)

    def merge(self, tasks):
        if not self.loaded:
            with closing(self._connect()) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS task_history (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                if self.legacy_path is not None and self.legacy_path.is_file():
                    uri = self.legacy_path.resolve().as_uri() + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as old:
                        rows = old.execute("SELECT id,payload FROM task_history")
                        db.executemany("INSERT OR IGNORE INTO task_history(id,payload) VALUES(?,?)", rows)
                for key, payload in db.execute("SELECT id,payload FROM task_history"):
                    self.records[key] = json.loads(payload)
                    self.encoded[key] = payload
            self.loaded = True

        changed = {}
        present = set()
        result = list(tasks)
        for row in tasks:
            if row.get('provisional'):
                continue
            key = row.get('source_id') or row['id']
            present.add(key)
            # A process alias is useful only while that instance is running.
            saved = dict(row, id=key)
            saved.pop('live_process', None)
            # The CLI journal can rotate before the host receipt disappears.
            previous_turn = self.records.get(key, {}).get("agy_turn_id")
            if previous_turn and not row.get("agy_turn_id") and row.get("target") == "antigravity_agent":
                peer = row.get("verified_peer")
                if not peer or previous_turn.startswith(f"agy/{peer}/"):
                    saved["agy_turn_id"] = previous_turn
                    row["agy_turn_id"] = previous_turn
            payload = json.dumps(saved, ensure_ascii=False, separators=(',', ':'))
            if self.encoded.get(key) != payload:
                changed[key] = payload
        if changed:
            with closing(self._connect()) as db, db:
                db.executemany("INSERT INTO task_history(id,payload) VALUES(?,?) "
                               "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload", changed.items())
            self.encoded.update(changed)
            self.records.update((key,json.loads(payload)) for key,payload in changed.items())
        for key, record in self.records.items():
            if key in present:
                continue
            if record['status'] in ('已派出','执行中','运行中','等待回传'):
                record = dict(record, status='状态待确认', activity='已存档，等待执行端更新')
            result.append(record)
        return result
