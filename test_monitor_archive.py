"""Exercise archive recovery with synthetic local databases."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from monitor_archive import History


class ArchiveRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite3"
        self.good = dict(id="good", status="done", started=1, result="kept")
        History(self.path).merge([self.good])

    def test_damage_is_isolated_until_authoritative_replacement(self):
        invalid = ["{private", "[]", "null", '{"id":"3"}', '{"id":"4","status":"ok","started":"bad"}']
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("INSERT INTO task_history VALUES(?,?)", enumerate(invalid))
        history = History(self.path)
        self.assertEqual(history.merge([]), [self.good])
        self.assertIn("5 条", history.warnings[0])
        self.assertNotIn("private", str(history.warnings))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT payload FROM task_history WHERE id='0'").fetchone()[0], invalid[0])
        history.merge(dict(self.good, id=str(i)) for i in range(len(invalid)))
        self.assertEqual(history.warnings, [])
        self.assertEqual(len(History(self.path).merge([])), len(invalid)+1)

    def test_corrupt_legacy_archive_does_not_block_updates(self):
        legacy = self.folder / "old.sqlite"
        legacy.write_bytes(b"invalid database" * 30)
        history = History(self.path, legacy)
        self.assertEqual(history.merge([]), [self.good])
        self.assertIn("旧版", history.warnings[0])
        history.merge([dict(self.good, result="new")])
        self.assertEqual(History(self.path).merge([])[0]["result"], "new")

    def test_bad_update_cannot_replace_good_history_or_keep_a_stale_job_running(self):
        history = History(self.path)
        bad = dict(self.good, started=None)
        self.assertEqual(history.merge([bad, None, dict(self.good, started=10**400),
                                        dict(self.good, source_id=["bad"])]), [self.good])
        self.assertTrue(history.warnings)
        history.merge([dict(self.good, status="等待回执")])
        self.assertEqual(history.merge([])[0]["status"], "状态待确认")
        self.assertEqual(history.warnings, [])
