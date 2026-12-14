import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

import codex_runtime
import executor


class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.peer = str(uuid.uuid4())
        self.project = self.enterContext(tempfile.TemporaryDirectory())
        self.options = {"task":"first line\n第二行", "working_dir":self.project, "timeout_seconds":5}

    async def test_cli_failure_exposes_a_safe_reason_without_retry(self):
        failure = {"type":"turn.failed", "error":{"message":
            "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account. PRIVATE"}}
        program = "import sys; print(sys.argv[1]); print('PRIVATE',file=sys.stderr); sys.exit(1)"
        args = [sys.executable, "-c", program, json.dumps(failure)]
        with patch.object(executor, "invocation", return_value=(args,b"")) as invoke:
            with self.assertRaisesRegex(ValueError, "不支持模型 gpt-6.3-astra") as exc:
                await executor.dispatch("Codex", self.options, None, dict(os.environ))
            self.assertNotIsInstance(exc.exception, executor.BeforeSend)
            self.assertNotIn("PRIVATE", str(exc.exception))
            invoke.assert_called_once()

    def test_only_the_previous_bundled_cli_follows_an_installed_upgrade(self):
        root = Path(self.project)
        old = codex_runtime.package_dir(root, "0.171.0-win32-x64") / codex_runtime.EXE_PATH
        current = codex_runtime.package_dir(root) / codex_runtime.EXE_PATH
        custom = root / "custom" / "codex.exe"
        for path in (old, custom):
            path.parent.mkdir(parents=True)
            path.touch()
        with patch.object(sys, "prefix", str(root)), patch.dict(os.environ, CODEX_BIN=str(old)):
            self.assertEqual(executor.executable("Codex"), str(old))
            current.parent.mkdir(parents=True)
            current.touch()
            self.assertEqual(executor.executable("Codex"), str(current))
            os.environ["CODEX_BIN"] = str(custom)
            self.assertEqual(executor.executable("Codex"), str(custom))

    def test_cached_gemini_npm_path_only_follows_same_updated_registration(self):
        root = Path(self.project)
        old = (root / "Programs/agent-bridge/codex-cli/node_modules/@openai/codex-win32-x64"
               / codex_runtime.EXE_PATH.relative_to("package"))
        current = codex_runtime.package_dir(root) / codex_runtime.EXE_PATH
        current.parent.mkdir(parents=True)
        current.touch()
        config = root / ".gemini/config/mcp_config.json"
        config.parent.mkdir(parents=True)
        router = Path(codex_runtime.__file__).resolve().with_name("router.py")
        with patch.object(Path, "home", return_value=root), patch.dict(
                os.environ, LOCALAPPDATA=str(root), BRIDGE_CLIENT="Gemini"):
            self.assertEqual(codex_runtime.resolve_cli(root, old), old)
            for path, target, expected in ((router, current, current), (router, old, old),
                                           (root / "other.py", current, old)):
                entry = {"args": [str(path)], "env": {"CODEX_BIN": str(target)}}
                config.write_text(json.dumps({"mcpServers": {"agent-bridge": entry}}), encoding="utf8")
                self.assertEqual(codex_runtime.resolve_cli(root, old), expected)
            config.write_text("{", encoding="utf8")
            self.assertEqual(codex_runtime.resolve_cli(root, old), old)

    def test_codex_astra_ultra_new_and_resumed_calls(self):
        options = dict(self.options, model="gpt-6.3-astra", reasoning_effort="ultra")
        for peer in (None, self.peer):
            args, _ = executor.invocation("Codex", options, peer, {}, preflight=True)
            self.assertEqual(args[args.index("--model") + 1], options["model"])
            self.assertIn('model_reasoning_effort="ultra"', args)
            self.assertEqual("resume" in args, bool(peer))
        for provider in ("Gemini", "Claude"):
            with self.assertRaisesRegex(executor.BeforeSend, "reasoning effort"):
                executor.invocation(provider, options, None, {}, preflight=True)

    def test_cli_arguments_keep_the_task_on_stdin(self):
        with patch.object(executor, "executable", side_effect=lambda name: name):
            args, data = executor.invocation("Gemini", self.options, self.peer, {"GEMINI_API_KEY":"fixture","TASK_MONITOR_AGY_PROVIDER":"api"})
            self.assertEqual(json.loads(data)["message"]["content"], self.options["task"])
            self.assertEqual(args[args.index("--conversation")+1], self.peer)
            self.assertIn('{"modelProvider":"gemini"}', args)
            args, data = executor.invocation("Codex", {**self.options,"model":"example","mode":"act"}, self.peer, {})
            self.assertIn("--dangerously-bypass-approvals-and-sandbox",args)
            self.assertNotIn("--sandbox",args)
            self.assertEqual(args[-3:],["resume",self.peer,"-"])
            self.assertEqual(data.decode(),self.options["task"])
            args, _ = executor.invocation("Codex", {**self.options,"mode":"reason"}, None, {})
            self.assertEqual(args[args.index("--sandbox")+1],"read-only")
            args, _ = executor.invocation("Claude", {**self.options,"mode":"act"}, None, {})
            self.assertIn("--dangerously-skip-permissions",args)
            self.assertNotIn("--permission-mode",args)
            args, _ = executor.invocation("Claude", {**self.options,"mode":"read"}, None, {})
            self.assertEqual(args[args.index("--permission-mode")+1],"plan")
            args, _ = executor.invocation("Claude", {**self.options,"mode":"reason"}, None, {})
            self.assertEqual(args[args.index("--tools")+1],"")
            with self.assertRaises(executor.BeforeSend):
                executor.invocation("Gemini", self.options, None, {"TASK_MONITOR_AGY_PROVIDER":"api"})
            args, _ = executor.invocation("Gemini", self.options, None, {})
            self.assertNotIn("--settings", args)
            options = {**self.options, "mode": "act"}
            args, _ = executor.invocation("Gemini", options, None, {})
            self.assertIn("--dangerously-skip-permissions", args)
            self.assertNotIn("--sandbox", args)
            self.assertNotIn("--mode", args)
            args, _ = executor.invocation("Gemini", {**options, "sandbox": True}, None, {})
            self.assertIn("--sandbox", args)
            args, _ = executor.invocation("Gemini", {**self.options, "mode": "reason"}, None, {})
            self.assertNotIn("--dangerously-skip-permissions", args)
            self.assertNotIn("--mode", args)
        self.assertNotIn(self.options["task"],args)

    def test_gemini_rejects_inconsistent_or_missing_final_reply(self):
        start = {"event":"init", "conversation_id":self.peer}
        for final in ({"status":"ERROR","conversation_id":self.peer,"response":"partial"},
                      {"status":"SUCCESS","conversation_id":str(uuid.uuid4()),"response":"wrong"},
                      {"status":"SUCCESS","conversation_id":self.peer,"response":""}):
            payload = "\n".join(map(json.dumps,[start,{"event":"result","result":final}]))
            with self.assertRaises(ValueError):
                executor.receipt("Gemini",payload,self.peer)

    @unittest.skipUnless(os.name == "nt", "Windows quota profile")
    async def test_quota_isolation_reaches_cli_and_never_changes_normal_dispatch(self):
        overrides = {"ANTIGRAVITY_GEMINI_DIR": "private", "Antigravity_Config_Rel_Dir": "private",
                     "ANTIGRAVITY_APP_DATA_DIR": "private"}
        for flag in ("1", "0"):
            env = dict(os.environ, LOCALAPPDATA=self.project, TASK_MONITOR_QUOTA_BACKGROUND=flag,
                       HOME="personal", USERPROFILE="personal", **overrides)
            original = env.copy()
            with patch.object(executor.asyncio, "create_subprocess_exec", side_effect=OSError) as launch:
                with self.assertRaises(executor.BeforeSend):
                    await executor.dispatch("Gemini", self.options, None, env)
            opts = launch.call_args.kwargs
            self.assertEqual(env, original)
            if flag == "0":
                self.assertEqual(opts["env"], original)
                self.assertEqual(opts["cwd"], Path(self.project))
                continue
            root = Path(self.project) / "TaskMonitor" / "quota-trigger-cli"
            child = opts["env"]
            self.assertTrue(root.is_dir())
            self.assertEqual(opts["cwd"], root)
            self.assertEqual(child["HOME"], str(root))
            self.assertEqual(child["USERPROFILE"], str(root))
            self.assertEqual(child["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
            self.assertFalse(set(overrides) & child.keys())
            self.assertEqual(opts["creationflags"], executor.subprocess.DETACHED_PROCESS)

    async def test_quota_probe_still_returns_receipt_without_live_card(self):
        events = [{"event":"init", "conversation_id":self.peer},
                  {"event":"result", "result":{"status":"SUCCESS","conversation_id":self.peer,"response":"OK"}}]
        program = "import sys; sys.stdin.buffer.read(); print(sys.argv[1])"
        argv = [sys.executable, "-c", program, "\n".join(map(json.dumps, events))]
        with patch.object(executor, "invocation", return_value=(argv,b"OK")), patch.object(executor.live_jobs, "observe") as observe:
            for flag, visible in (("1",False), ("0",True)):
                env = dict(os.environ, LOCALAPPDATA=self.project, BRIDGE_CLIENT="Codex", TASK_MONITOR_QUOTA_BACKGROUND=flag)
                self.assertEqual(await executor.dispatch("Gemini", self.options, None, env), (self.peer,"OK"))
                self.assertEqual(observe.call_args.args[-1], visible)

    async def test_child_cwd_unicode_stdin_and_verified_codex_receipt(self):
        program = ("import sys,os,json; text=sys.stdin.buffer.read().decode();"
                   "events=[dict(type='thread.started',thread_id=sys.argv[1]),"
                   "dict(type='item.completed',item=dict(type='agent_message',text=os.getcwd()+'|'+text)),"
                   "dict(type='turn.completed')]; print('\\n'.join(map(json.dumps,events)))")
        def invoke(provider, opts, peer, env):
            return [sys.executable,"-c",program,self.peer], opts["task"].encode()
        with patch.object(executor,"invocation",side_effect=invoke):
            sid,answer = await executor.dispatch("Codex",self.options,self.peer,dict(os.environ))
            self.assertEqual(sid,self.peer)
            folder,task = answer.split("|",1)
            self.assertEqual(Path(folder),Path(self.project))
            self.assertEqual(task,self.options["task"])

    async def test_timeout_terminates_child_without_retry(self):
        args = [sys.executable,"-c","import time;time.sleep(30)"]
        with patch.object(executor,"invocation",return_value=(args,b"")) as call:
            with self.assertRaises(TimeoutError):
                await executor.dispatch("Codex",{**self.options,"timeout_seconds":1},None,dict(os.environ))
            self.assertEqual(call.call_count,1)
