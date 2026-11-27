"""New-machine setup is local, optional and safe to repeat."""

import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from install_meow import FILES, install
from monitor_meow import ReplyStore


@unittest.skipUnless(os.name == "nt", "Windows user DPAPI")
class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "Codex home"
        local = self.root / "Local"
        change = patch.dict(os.environ, CODEX_HOME=str(self.home), LOCALAPPDATA=str(local))
        change.start()
        self.addCleanup(change.stop)
        self.local = local
        self.store = ReplyStore(local / "TaskMonitor/meow.sqlite3", self.home)
        self.thread = str(uuid.uuid4())

    def test_optional_then_configure_same_login_offline(self):
        self.assertFalse(self.home.exists())
        with self.assertRaisesRegex(ValueError, "可选组件"):
            self.store.switch(self.thread, True)
        self.assertFalse(self.store.enabled(self.thread))
        script, bundled = install(self.home)
        self.assertTrue(bundled)
        self.assertIn("已安装", self.store.setup_hint())
        config = self.local / "MeoW/reply-account.json"
        self.assertFalse(config.exists())
        # Drive the same interactive setup entry with a disposable synthetic credential.
        setup = """
import runpy, sys
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0,str(Path(sys.argv[1]).parent))
sys.argv=sys.argv[1:]+['configure']
with patch('sys.stdin.isatty',return_value=True), patch('builtins.input',return_value='example'), patch('getpass.getpass',return_value=sys.stdin.readline().strip()):
    runpy.run_path(sys.argv[0],run_name='__main__')
"""
        key = "mw_" + secrets.token_hex(11)
        subprocess.run(
            [sys.executable, "-c", setup, str(script)],
            input=key,
            text=True,
            check=True,
            capture_output=True,
        )
        original = config.read_bytes()
        self.assertNotIn(key.encode(), original)
        subprocess.run([sys.executable, str(script), "check"], check=True, capture_output=True)
        subprocess.run([sys.executable, str(script), "configure"], check=True, capture_output=True)
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse((config.parent / "receiver.sqlite3").exists())
        self.assertEqual(self.store.setup_hint(), "")
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("create table threads(id,title,archived,updated_at,cwd)")
            db.execute("insert into threads values(?,'example',0,0,'example')", (self.thread,))
        with closing(sqlite3.connect(self.home / "thread_history_1.sqlite")) as db:
            db.execute("create table thread_turns(thread_id,status,rollout_ordinal)")
        self.store.switch(self.thread, True)
        self.assertTrue(self.store.enabled(self.thread))

    def test_preserves_legacy_and_repairs_matching_partial_install(self):
        script, _ = install(self.home)
        destination = script.parent.parent
        (destination / FILES[0]).unlink()
        install(self.home)
        self.assertTrue((destination / FILES[0]).is_file())
        script.write_text("# locally maintained", encoding="utf8")
        self.assertEqual(install(self.home), (script, False))
        self.assertEqual(script.read_text(), "# locally maintained")
