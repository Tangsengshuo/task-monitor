"""No external executables or model calls required."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cli_runtime as cli
import codex_runtime
import executor


@unittest.skipUnless(os.name == "nt", "Windows installations")
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA":str(self.root), "APPDATA":str(self.root)}, clear=True))
        self.enterContext(patch.object(sys, "prefix", str(self.root)))
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.store = self.enterContext(patch.object(cli, "_store", return_value=[]))
        self.paths = self.enterContext(patch.object(cli, "_search_dirs", return_value=[]))
        self.probe = self.enterContext(patch.object(cli.subprocess, "run", side_effect=self.run_version))
        cli._version.cache_clear()
        self.addCleanup(cli._version.cache_clear)

    @staticmethod
    def run_version(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, Path(args[0]).read_bytes(), b"")

    def install(self, relative, output):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(output.encode())
        return path

    def test_cached_npm_and_managed_hosts_follow_store_upgrade_then_rollback(self):
        old = self.install("Programs/agent-bridge/codex-cli/node_modules/@openai/codex-win32-x64/"
                           "vendor/x86_64-pc-windows-msvc/bin/codex.exe", "codex-cli 0.171.0")
        managed = self.install(codex_runtime.package_dir(self.root) / codex_runtime.EXE_PATH, "codex-cli 0.177.3")
        os.environ["CODEX_BIN"] = str(old)
        self.assertEqual(executor.executable("Codex"), str(managed))
        new = self.install("app/resources/codex.exe", "codex-cli 0.177.10")
        self.store.return_value = [new]
        for configured in (old, managed):
            os.environ["CODEX_BIN"] = str(configured)
            self.assertEqual(executor.executable("Codex"), str(new))
        new.unlink()
        self.assertEqual(executor.executable("Codex"), str(managed))

    def test_winget_updates_in_place_and_cache_expires(self):
        env = self.install("custom/agy.exe", "1.5.9")
        os.environ["AGY_BIN"] = str(env)
        other = self.install("Microsoft/WinGet/Packages/Google.AntigravityCLI_example/agy.exe", "1.5.8")
        self.assertEqual(cli.latest("agy").path, env)
        self.assertEqual(cli.latest("agy").version, "1.5.9")
        self.assertEqual(self.probe.call_count, 2)
        other.write_bytes(b"1.5.30")
        self.assertEqual(cli.latest("agy"), cli.Installed(other, "1.5.30", "WinGet"))
        self.assertEqual(self.probe.call_count, 3)
        args, opts = self.probe.call_args
        self.assertEqual(args[0], [str(other), "--version"])
        self.assertEqual(opts["creationflags"], subprocess.CREATE_NO_WINDOW)
        self.assertEqual(opts["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")

    def test_configured_wins_tie_and_newer_stable_beats_prerelease(self):
        explicit = self.install("custom/codex.exe", "codex-cli 0.178.1")
        os.environ["CODEX_BIN"] = str(explicit)
        self.store.return_value = [self.install("desktop/codex.exe", "codex-cli 0.178.1"),
                                   self.install("preview/codex.exe", "codex-cli 0.180.1-alpha.2")]
        self.assertEqual(cli.latest("codex").source, "env")
        explicit.unlink()
        self.assertEqual(cli.latest("codex").source, "Store")

    def test_broken_wrong_or_relative_candidates_do_not_dispatch(self):
        os.environ["AGY_BIN"] = str(self.install("custom/codex.exe", "1.9.1"))
        broken = self.install("bad/agy.exe", "codex-cli 0.177.4")
        self.paths.return_value = [".", "relative", str(Path.cwd()), str(broken.parent)]
        with self.assertRaises(executor.BeforeSend):
            executor.executable("Gemini")
        self.probe.assert_called_once()
        self.probe.side_effect = subprocess.TimeoutExpired("agy", 5)
        with self.assertRaises(executor.BeforeSend):
            executor.executable("Gemini")
        self.probe.side_effect = self.run_version
        broken.write_bytes(b"1.6.2")
        self.assertEqual(executor.executable("Gemini"), str(broken))
