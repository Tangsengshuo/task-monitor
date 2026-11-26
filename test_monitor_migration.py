from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

import migrate_bindings as migration
import binding_editor
import routes


def uid():
    return str(uuid.uuid4())


class MigrationTests(unittest.TestCase):
    def test_import_keeps_original_trace_peer_and_delivery_provenance(self):
        from monitor_peer_history import outgoing
        with patch.dict(os.environ, AGENT_BRIDGE_BINDINGS_DIR=str(self.source)):
            ticket, _, _, lock = routes.reserve("Codex", self.owner, "Gemini", str(self.home), uid(), "sample")
            with lock:
                routes.finish(ticket, self.peer, "answer")
            routes.trace_delivery(ticket, "Codex", self.owner, "Gemini", "sample")
        migration.migrate(self.source)
        self.assertEqual(outgoing(0), [])
        with routes.transaction() as db:
            self.assertEqual(db.execute("SELECT peer FROM imported_trace_peers WHERE id=?", (ticket,)).fetchone()[0],
                             self.peer)
            self.assertIsNotNone(db.execute("SELECT 1 FROM sends WHERE id=?", (ticket,)).fetchone())
        fresh, _, _, lock = routes.reserve("Codex", self.owner, "Gemini", str(self.home), uid(), "new")
        with lock:
            routes.finish(fresh, self.peer, "new answer")
        self.assertEqual([row["delivery_id"] for row in outgoing(0)], [fresh])

    def test_archive_bootstrap_preserves_newer_candidate_content(self):
        from monitor_archive import History
        old = self.home / "legacy-history.sqlite3"
        new = self.home / "new-history.sqlite3"
        records = [dict(id=key, status="done", result="old") for key in ("a", "b")]
        History(old).merge(records)
        History(new).merge([{**records[0], "result":"newer"}])
        imported = History(new, old).merge([])
        self.assertEqual({r["id"]:r["result"] for r in imported}, {"a":"newer", "b":"old"})
        self.assertTrue(all(r["result"]=="old" for r in History(old).merge([])))

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.home / "old"
        self.source.mkdir()
        self.target = self.home / "new"
        self.owner, self.peer, self.desktop = uid(), uid(), uid()
        self.registry = self.source / "bindings.json"
        self.registry.write_text(json.dumps({self.owner: {"conversation_id":self.peer}}))
        self.enterContext(patch.dict(os.environ, AGENT_BRIDGE_BINDINGS_DIR=str(self.target), CODEX_HOME=str(self.home)))
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id, cwd, rollout_path, archived, title)")
            db.execute("INSERT INTO threads VALUES(?, ?, '', 0, 'Demo')", (self.owner, str(self.home)))

    def test_json_to_sqlite_preview_receipt_and_gui_change(self):
        raw = self.registry.read_bytes()
        self.assertEqual(migration.migrate(self.source, dry_run=True), {"edges":2})
        self.assertFalse(self.target.exists())
        self.assertEqual(migration.migrate(self.source), {"edges":2})
        self.assertFalse((self.target/"bindings.json").exists())
        view = binding_editor.inspect(dict(source="Codex", dest="Gemini", caller=self.owner))
        self.assertEqual(view["expected"]["cli"], self.peer)
        self.assertEqual(routes.manage("Gemini", self.peer, "Codex", "status", "")["peer"], self.owner)
        ticket, peer, _, lock = routes.reserve("Codex", self.owner, "Gemini", str(self.home), uid(), "demo")
        try:
            self.assertEqual(peer, self.peer)
            routes.finish(ticket, peer, "demo receipt")
        finally:
            lock.close()
        new = uid()
        with patch.object(binding_editor, "catalog", return_value=[{"status":binding_editor.IDLE}]):
            binding_editor.change(dict(kind="cli", owner=self.owner, target=new, expected=view["expected"]))
        self.assertEqual(migration.migrate(self.source), {})
        self.assertEqual(routes.manage("Codex", self.owner, "Gemini", "status", "")["peer"], new)
        self.assertEqual(self.registry.read_bytes(), raw)

    def test_history_handoff_cursor_and_dsh(self):
        with patch.dict(os.environ, AGENT_BRIDGE_BINDINGS_DIR=str(self.source)):
            ticket, _, _, lock = routes.reserve("Codex", self.owner, "DSH", str(self.home), uid(), "job")
            with lock:
                routes.finish(ticket, uid(), "done")
            epoch = uid()
            with routes.transaction() as db:
                db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?)", (self.owner, self.desktop, str(self.home), epoch, "cursor"))
                db.execute("INSERT INTO handoff_rounds VALUES(?,?,?)", (ticket, epoch, "review"))
        migration.migrate(self.source)
        with routes.transaction() as db:
            self.assertEqual(db.execute("SELECT answer FROM sends WHERE id=?", (ticket,)).fetchone()[0], "done")
            self.assertEqual(db.execute("SELECT mark FROM handoffs").fetchone()[0], "cursor")
            self.assertEqual(db.execute("SELECT summary FROM handoff_rounds").fetchone()[0], "review")
            self.assertTrue(routes.edge(db, "Codex", self.owner, "DSH"))

    def test_conflict_rolls_back_and_pending_blocks(self):
        other = uid()
        routes.manage("Codex", other, "Gemini", "bind", str(self.home), self.peer)
        with self.assertRaises(sqlite3.IntegrityError):
            migration.migrate(self.source)
        with routes.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 2)
        self.registry.write_text(json.dumps({self.owner:{"conversation_id":self.peer, "delivery_pending":True}}))
        with self.assertRaisesRegex(ValueError, "派单"):
            migration.migrate(self.source)

    def test_open_writer_is_rejected_and_same_directory_is_rejected(self):
        with self.registry.open("r+b"), self.assertRaisesRegex(ValueError, "占用"):
            migration.migrate(self.source)
        with self.assertRaisesRegex(ValueError, "独立"):
            migration.migrate(self.source, self.source)

    def test_committed_wal_and_blob_files_untouched(self):
        # Simulate an offline copy taken before SQLite had checkpointed the WAL.
        import shutil
        stage = self.home / "running-old"
        stage.mkdir()
        with closing(sqlite3.connect(stage / "peers.sqlite3")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(routes.SCHEMA)
            db.execute("INSERT INTO reads VALUES(?,?,?)", ("accepted", 7, 123))
            db.commit()
            for name in ("peers.sqlite3", "peers.sqlite3-wal"):
                shutil.copyfile(stage / name, self.source / name)
        inputs = {p.name:p.read_bytes() for p in self.source.iterdir()}
        migration.migrate(self.source)
        self.assertEqual(inputs, {p.name:p.read_bytes() for p in self.source.iterdir()})
        with routes.transaction() as db:
            self.assertEqual(db.execute("SELECT cursor FROM reads").fetchone()[0], 7)

    def test_recorded_project_imports_without_original_client_profile(self):
        self.registry.write_text(json.dumps({self.owner:{"conversation_id":self.peer, "working_dir":str(self.home)}}))
        with patch.dict(os.environ, CODEX_HOME=str(self.home/"unavailable")):
            self.assertEqual(migration.migrate(self.source), {"edges":2})
