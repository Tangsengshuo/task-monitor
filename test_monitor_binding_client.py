"""The monitor must only reach the state explicitly shared by its own enabled bridge."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import monitor_binding_client as client


class BindingClientTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.home / "bridge"
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home), APPDATA=str(self.home),
                                     AGENT_BRIDGE_BINDINGS_DIR=str(self.state)))
        self.runner = self.enterContext(patch.object(client.subprocess, "run"))

    def register(self, *, enabled=True, router=client.ROUTER, state=None):
        config = "[mcp_servers.agent-bridge]\n"
        config += "enabled = " + str(enabled).lower() + "\n"
        config += "args = [" + json.dumps(str(router)) + "]\n"
        config += "[mcp_servers.agent-bridge.env]\nAGENT_BRIDGE_BINDINGS_DIR = " + json.dumps(str(state or self.state))
        (self.home / "config.toml").write_text(config, encoding="utf-8")

    def test_disabled_foreign_registration_and_state_mismatch_never_spawn(self):
        for options in ({"enabled": False}, {"router": self.home / "router.py"}, {"state": self.home / "other"}):
            with self.subTest(options=options):
                self.register(**options)
                with self.assertRaises(ValueError):
                    client.bridge_call({"action":"inspect"})
                self.runner.assert_not_called()

    def test_unrecognized_protocol_rejected(self):
        self.register()
        self.runner.return_value.stdout = json.dumps({"protocol":"other", "state_dir":str(self.state)}).encode()
        with self.assertRaisesRegex(ValueError, "版本"):
            client.bridge_call({"action":"inspect"})
