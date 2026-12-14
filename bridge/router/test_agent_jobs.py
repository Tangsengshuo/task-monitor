import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import AsyncMock, patch

import agent_jobs
import executor
import router
from mcp import types


class JobsTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_compatibility_for_cli_batch_and_serve_probe(self):
        for supplied, expected in [(-1, 300), (0, 300), (12.8, 12), (1800, 1800), (1801, 1800)]:
            self.assertEqual(executor.cli_timeout(supplied), expected)
        jobs = [{**self.jobs[0], "timeout_seconds":n} for n in (0, 1801)]
        dispatch = AsyncMock(return_value=types.CallToolResult(content=[]))
        await agent_jobs.parallel({"jobs":jobs}, "Codex", None, dispatch)
        self.assertEqual([call.args[1]["timeout_seconds"] for call in dispatch.await_args_list], [300, 1800])
        with patch.object(executor, "installation", return_value=executor.cli_runtime.Installed(Path("fixture.exe"), "1.2.3", "Store")):
            for value, expected in [(0,120), (1801,1800)]:
                dispatch.reset_mock()
                await agent_jobs.discover({"probe":"serve", "timeout_seconds":value}, dispatch, lambda:None)
                self.assertEqual([call.args[1]["timeout_seconds"] for call in dispatch.await_args_list],
                                 [expected] * 3)

    def setUp(self):
        self.cwd = self.enterContext(tempfile.TemporaryDirectory())
        self.jobs = [dict(agent="codex_agent", task=str(i), working_dir=self.cwd) for i in range(3)]

    async def test_batch_order_concurrency_partial_failure_and_monitor_format(self):
        active = peak = 0
        async def dispatch(name, args):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            try:
                await asyncio.sleep(.03 if args["task"] == "0" else .001)
                if args["task"] == "1":
                    raise ValueError("fixture failure")
                return types.CallToolResult(content=[types.TextContent(type="text", text="[codex_agent | ok]\nreply")])
            finally:
                active -= 1
        result = await agent_jobs.parallel({"jobs":self.jobs, "max_concurrency":2}, "Codex", None, dispatch)
        text = result.content[0].text
        self.assertEqual(peak, 2)
        self.assertEqual(text.splitlines()[0],
                         "parallel_agents: 3 job(s), max_concurrency=2, 1 reported error(s) in job(s) [1].")
        self.assertLess(text.index("job 0:"), text.index("job 1:"))
        self.assertLess(text.index("job 1:"), text.index("job 2:"))

    async def test_invalid_last_job_starts_nothing(self):
        call = AsyncMock()
        self.jobs[-1]["add_dirs"] = ["relative"]
        with self.assertRaisesRegex(ValueError, "add_dirs"):
            await agent_jobs.parallel({"jobs":self.jobs}, "Codex", None, call)
        call.assert_not_awaited()

    async def test_legacy_numeric_concurrency_limits(self):
        for value, expected in ((0, 3), (-1, 3), (0.8, 3), (1.8, 1), (99, 3)):
            with self.subTest(value=value):
                active = peak = 0

                async def dispatch(*_):
                    nonlocal active, peak
                    active += 1
                    peak = max(peak, active)
                    await asyncio.sleep(0)
                    active -= 1
                    return types.CallToolResult(content=[])

                await agent_jobs.parallel({"jobs": self.jobs, "max_concurrency": value},
                                          "Codex", None, dispatch)
                self.assertEqual(peak, expected)

    async def test_oversized_batch_starts_nothing(self):
        call = AsyncMock()
        with self.assertRaisesRegex(ValueError, "32"):
            await agent_jobs.parallel({"jobs": [self.jobs[0]] * 33}, "Codex", None, call)
        call.assert_not_awaited()

    async def test_discovery_installed_does_not_spawn(self):
        call = AsyncMock()
        with patch.object(executor, "installation", return_value=executor.cli_runtime.Installed(Path("fixture.exe"), "1.2.3", "Store")):
            result = await agent_jobs.discover({}, call, lambda: self.fail("unexpected probe"))
        self.assertEqual({r["tool"] for r in json.loads(result.content[0].text)}, set(agent_jobs.PROVIDERS))
        self.assertTrue(all(r["version"] == "1.2.3" and r["source"] == "Store" for r in json.loads(result.content[0].text)))
        call.assert_not_awaited()

    async def test_new_tools_registered(self):
        tools = {tool.name:tool for tool in await router.list_tools()}
        self.assertTrue({"claude_agent","parallel_agents","list_agents"} <= tools.keys())
        self.assertIn("effort", tools["codex_agent"].inputSchema["properties"])

    def test_configured_provider_and_claude_permissions(self):
        options = dict(task="hello", add_dirs=[self.cwd], tier="deep", model="fixture")
        with patch.object(executor, "executable", return_value="fixture.exe"):
            argv, _ = executor.invocation("Gemini", options, None, {"TASK_MONITOR_AGY_PROVIDER":"configured"})
            self.assertNotIn("--settings", argv)
            self.assertIn("--add-dir", argv)
            self.assertIn("fixture", argv)
            self.assertNotIn("--effort", argv)
            argv, data = executor.invocation("Claude", options, None, {})
            self.assertIn("--tools", argv)
            self.assertEqual(data, b"hello")
            packet = {"session_id":str(uuid.uuid4()), "type":"result", "subtype":"success","is_error":False,"result":"ok"}
            self.assertEqual(executor.receipt("Claude", json.dumps(packet), None)[1], "ok")
            with self.assertRaises(ValueError):
                executor.receipt("Claude", json.dumps({**packet, "is_error":True}), None)

    def test_live_observation_visible_only_while_process_active(self):
        import live_jobs
        with patch.dict(os.environ, AGENT_BRIDGE_BINDINGS_DIR=self.cwd):
            with live_jobs.observe(os.getpid(), "synthetic task", "fixture", True):
                self.assertEqual(live_jobs.agy_jobs()[0][2:], ("synthetic task", "fixture"))
            self.assertEqual(live_jobs.agy_jobs(), [])

    async def test_cli_catalog_tier_matches_exact_effort_and_family(self):
        import time
        listing = "a\tGemini Pro (XHigh)\nb\tGemini Pro (High)\nc\tGemini Flash (Medium)\n"
        with patch.object(executor, "executable", return_value="agy"), patch.dict(executor._agy_catalog,
                {("agy", "configured"): (time.monotonic()+30, listing)}, clear=True):
            for tier, expected in (("deep","b"), ("fast","c")):
                self.assertEqual(await executor.agy_tier(tier, {"TASK_MONITOR_AGY_PROVIDER":"configured"}, self.cwd), expected)
