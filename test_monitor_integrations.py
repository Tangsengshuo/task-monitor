from argparse import Namespace
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import agy_quota_trigger as trigger
import configure_bridge


class OptionalIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.root), APPDATA=str(self.root)))
        self.config = self.root / "config.toml"
        self.opts = Namespace(agy_provider="configured", desktop_delivery="1", subscription_quota="1",
                              codex_config=self.config, agy_bin=None, codex_bin=None, claude_bin=None,
                              dsh_manifest=None, dsh_root=None, replace_existing=False)

    def test_upgrade_requires_explicit_replacement_and_preserves_other_services(self):
        raw = b'[mcp_servers.agent-bridge]\ncommand="old"\nargs=["old"]\nenabled=false\n[mcp_servers.other]\ncommand="keep"\n'
        self.config.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "replace-existing"):
            configure_bridge.plan(self.config, "Codex", self.opts)
        self.opts.replace_existing = True
        old, new, entry = configure_bridge.plan(self.config, "Codex", self.opts)
        self.assertEqual(old, raw)
        self.assertFalse(entry["enabled"])
        self.assertEqual(entry["env"]["TASK_MONITOR_AGY_PROVIDER"], "configured")
        self.assertIn(b'command="keep"', new)
        self.assertEqual(self.config.read_bytes(), raw)

    def test_replacement_preserves_cli_provider_paths_and_proxy_but_not_legacy_state(self):
        self.config.write_text('[mcp_servers.agent-bridge]\ncommand="old"\nargs=["old"]\n'
                               '[mcp_servers.agent-bridge.env]\nhttps_proxy="proxy"\nBRIDGE_DSH_MCP="manifest"\n'
                               'AGENT_BRIDGE_BINDINGS_DIR="old-state"\n', encoding="utf-8")
        self.opts.replace_existing = True
        _, _, entry = configure_bridge.plan(self.config, "Codex", self.opts)
        self.assertEqual(entry["env"]["HTTPS_PROXY"], "proxy")
        self.assertEqual(entry["env"]["BRIDGE_DSH_MCP"], "manifest")
        self.assertNotEqual(entry["env"]["AGENT_BRIDGE_BINDINGS_DIR"], "old-state")

    def test_quota_scheduler_rejects_api_profile_and_foreign_registration(self):
        self.opts.agy_provider = "api"
        _, data, _ = configure_bridge.plan(self.config, "Codex", self.opts)
        self.config.write_bytes(data)
        with self.assertRaisesRegex(RuntimeError, "configured"):
            trigger.bridge_config()
        self.config.write_text('[mcp_servers.agent-bridge]\nargs=["other"]', encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "公开版"):
            trigger.bridge_config()

    def test_fresh_registration_defaults_and_saved_opt_out(self):
        self.opts.agy_provider = self.opts.desktop_delivery = self.opts.subscription_quota = None
        _, _, entry = configure_bridge.plan(self.config, "Codex", self.opts)
        env = entry["env"]
        self.assertEqual(env["TASK_MONITOR_AGY_PROVIDER"], "configured")
        self.assertEqual(env["TASK_MONITOR_DESKTOP_DELIVERY"], "1")
        self.assertEqual(env["AGENT_MONITOR_AGY_QUOTA"], "1")
        self.opts.desktop_delivery = self.opts.subscription_quota = "0"
        _, data, _ = configure_bridge.plan(self.config, "Codex", self.opts)
        self.config.write_bytes(data)
        self.opts.desktop_delivery = self.opts.subscription_quota = None
        _, new, _ = configure_bridge.plan(self.config, "Codex", self.opts)
        self.assertEqual(new, data)
        with self.assertRaisesRegex(RuntimeError, "已关闭"):
            trigger.bridge_config()

    def test_active_window_sends_once_without_claiming_a_refresh(self):
        now = 2000000000
        slot, _ = trigger.slot_bounds(now)
        row = SimpleNamespace(remaining="87%", reset=slot+trigger.WINDOW)
        db = trigger.open_db(self.root)
        self.addCleanup(db.close)
        calls = []
        for _ in range(2):
            self.assertEqual(trigger.run(db, now=lambda:now, read=lambda:row, sleep=lambda _:None,
                                         send=lambda:calls.append(1)), 0)
        self.assertEqual(calls, [1])
        self.assertEqual(db.execute("SELECT status,sent,ok FROM runs").fetchone(),
                         ("窗口已开启，调用成功", now, now))
        self.assertFalse(trigger.confirmed(row, row, slot, now, now))

    def test_unsent_slot_from_previous_version_can_be_claimed_only_once(self):
        now = 2000000000
        slot, _ = trigger.slot_bounds(now)
        db = trigger.open_db(self.root)
        self.addCleanup(db.close)
        db.execute("INSERT INTO runs(slot,status) VALUES(?,?)", (slot, "窗口已开启"))
        row = SimpleNamespace(remaining="100%", reset=slot + trigger.WINDOW)
        calls = []
        for _ in range(2):
            self.assertEqual(trigger.run(db, now=lambda:now, read=lambda:row, sleep=lambda _:None,
                                         send=lambda:calls.append(1)), 0)
        self.assertEqual(calls, [1])

    def test_new_window_after_call_is_verified(self):
        sent = 2000000000
        slot, _ = trigger.slot_bounds(sent)
        before = SimpleNamespace(remaining="0%", reset=sent-trigger.MARGIN)
        after = SimpleNamespace(remaining="99%", reset=sent-trigger.MARGIN+trigger.WINDOW)
        db = trigger.open_db(self.root)
        self.addCleanup(db.close)
        rows = iter([before, after])
        calls = []
        self.assertEqual(trigger.run(db, now=lambda:sent, read=lambda:next(rows),
                                     sleep=lambda _:None, send=lambda:calls.append(1)), 0)
        self.assertEqual(calls, [1])
        self.assertEqual(db.execute("SELECT status FROM runs").fetchone()[0], "刷新已核实")

    def test_window_advances_while_waiting_for_due_time(self):
        now = 2000000000
        slot, _ = trigger.slot_bounds(now)
        reset = now + 100
        next_window = SimpleNamespace(remaining="100%", reset=reset + trigger.WINDOW)
        rows = iter([SimpleNamespace(remaining="55%", reset=reset)] + [next_window] * 5)
        db = trigger.open_db(self.root)
        self.addCleanup(db.close)
        calls = []

        def advance(seconds):
            nonlocal now
            now += seconds

        self.assertEqual(trigger.run(db, now=lambda:now, sleep=advance, read=lambda:next(rows),
                                     send=lambda:calls.append(now)), 0)
        self.assertEqual(calls, [reset + trigger.MARGIN])
        row = db.execute("SELECT status,sent,new_reset FROM runs WHERE slot=?", (slot,)).fetchone()
        self.assertEqual(row, ("窗口已开启，调用成功", calls[0], reset + trigger.WINDOW))

    def test_unknown_quota_delivery_cannot_repeat_same_time_slot(self):
        db = trigger.open_db(self.root)
        self.addCleanup(db.close)
        def fail():
            raise RuntimeError("unknown delivery")
        with self.assertRaisesRegex(RuntimeError, "unknown delivery"):
            trigger.run(db, now=lambda:2000000000, read=lambda:None, sleep=lambda _:None, send=fail)
        result = trigger.run(db, now=lambda:2000000000, read=lambda:None, send=lambda:self.fail("duplicate"))
        self.assertEqual(result, 2)
