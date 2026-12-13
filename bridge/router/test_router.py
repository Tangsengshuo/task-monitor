import asyncio
import os
import json
import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

import router
import routes


class ReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_ultra_is_available_in_single_and_batch_schemas(self):
        tools = {t.name: t.inputSchema["properties"] for t in await router.list_tools()}
        batch = tools["parallel_agents"]["jobs"]["items"]["properties"]
        for props in (tools["codex_agent"], batch):
            self.assertIn("ultra", props["reasoning_effort"]["enum"])
        for name in ("antigravity_agent", "claude_agent"):
            self.assertNotIn("ultra", tools[name]["reasoning_effort"]["enum"])

    async def test_act_reports_progress_until_the_original_call_finishes(self):
        notified = asyncio.Event()
        async def dispatch(*args):
            await asyncio.wait_for(notified.wait(), 2)
            return router.output({"answer": "done"})

        notify = AsyncMock(side_effect=lambda *args, **kwargs: notified.set())
        context = SimpleNamespace(meta=router.types.RequestParams.Meta(progressToken=0),
                                  session=SimpleNamespace(send_progress_notification=notify))
        with patch.object(type(router.server), "request_context", new_callable=PropertyMock, return_value=context), \
             patch.dict(os.environ, AGENT_BRIDGE_PROGRESS_INTERVAL_MS="5"), \
             patch.object(router, "independent", side_effect=dispatch) as run:
            result = await router.call_tool("antigravity_agent", {"task":"test", "mode":"act", "unbound":True})
        run.assert_awaited_once()
        self.assertEqual(result.structuredContent["answer"], "done")
        self.assertEqual(notify.await_args_list[0].args, (0, 1))
        count = notify.await_count
        await asyncio.sleep(0.02)
        self.assertEqual(notify.await_count, count)

    async def test_browser_claim_once_and_exact_multiline_receipt(self):
        await self.check_browser_claim({})

    async def test_browser_claim_with_explicit_request_id(self):
        await self.check_browser_claim({"request_id":str(uuid.uuid4()), "desktop_delivery":"remote_browser"})

    async def check_browser_claim(self, options):
        entered = asyncio.Event()
        completed = asyncio.Event()
        async def wait(*args):
            entered.set()
            await completed.wait()
            return {"answer": "first\nsecond", "model": "desktop"}
        args = {"codex_thread_id": self.owner}
        task = "  first line\n  second line\n"
        with patch.object(router.desktop, "target", return_value=Path(self.folder)/"missing"), \
             patch.object(router.desktop, "wait_for_answer", side_effect=wait):
            await router.call_tool("antigravity_binding", {"action":"bind", "transport":"desktop",
                                   "codex_thread_id":self.owner, "conversation_id":self.peer})
            receiver = asyncio.create_task(router.call_tool("antigravity_agent",
                {**args, **options, "task":task}))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                status = (await router.call_tool("antigravity_binding", args)).structuredContent
                self.assertEqual(status["default_desktop_delivery"], "remote_browser")
                claim_args = ({**args, "request_id":options["request_id"]} if "request_id" in options
                              else {**args, "delivery_id":status["browser_ready"]})
                wrong = await router.call_tool("antigravity_browser_claim", {**claim_args,"codex_thread_id":str(uuid.uuid4())})
                self.assertTrue(wrong.isError)
                claim = await router.call_tool("antigravity_browser_claim", claim_args)
                self.assertEqual(claim.structuredContent["task"], task)
                self.assertEqual(claim.structuredContent["conversation_id"], self.peer)
                self.assertTrue((await router.call_tool("antigravity_browser_claim", claim_args)).isError)
            finally:
                completed.set()
                result = await receiver
            self.assertEqual(result.structuredContent["answer"], "first\nsecond")

    async def test_unclaimed_browser_timeout_releases_binding(self):
        with patch.object(router.desktop, "target", return_value=Path(self.folder)/"missing"), \
             patch.object(router.desktop, "wait_for_answer", side_effect=router.desktop.Unconfirmed("timed out")):
            await router.call_tool("antigravity_binding", {"action":"bind", "transport":"desktop",
                                   "codex_thread_id":self.owner, "conversation_id":self.peer})
            args = {"codex_thread_id":self.owner, "request_id":str(uuid.uuid4()),
                    "desktop_delivery":"remote_browser", "task":"two\nlines"}
            result = await router.call_tool("antigravity_agent", args)
            self.assertTrue(result.isError)
            self.assertIsNone(routes.manage("Codex",self.owner,"Gemini","status","")["pending"])

    async def test_explicit_local_window_and_unbound_routing(self):
        args = {"codex_thread_id":self.owner, "task":"continue"}
        with patch.object(router, "run_cli", AsyncMock(return_value=router.output({"answer":"ok"}))) as native, \
             patch.object(router.desktop, "target"), \
             patch.object(router.desktop, "deliver", AsyncMock(return_value={"answer":"ok","model":"desktop"})) as deliver:
            invalid = await router.call_tool("antigravity_agent", {**args,"desktop_delivery":"local_window"})
            self.assertTrue(invalid.isError)
            native.assert_not_awaited()
            await router.call_tool("antigravity_binding", {"action":"bind","transport":"desktop",
                "codex_thread_id":self.owner,"conversation_id":self.peer})
            reply = await router.call_tool("antigravity_agent", {**args,"desktop_delivery":"local_window"})
            self.assertEqual(reply.structuredContent["conversation_id"], self.peer)
            self.assertEqual(deliver.await_args.args[4]["desktop_delivery"], "local_window")
            await router.call_tool("antigravity_agent", {**args,"unbound":True})
            self.assertNotIn("desktop_delivery",native.await_args.args[1])
            deliver.assert_awaited_once()

    def test_desktop_project_folder_and_duplicate_titles(self):
        home = Path(self.folder)
        data = home / ".gemini/antigravity"
        conversations = data / "conversations"
        conversations.mkdir(parents=True)
        (conversations / (self.peer + ".db")).touch()
        with closing(sqlite3.connect(data / "conversation_summaries.db")) as db, db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id,title,workspace_uris,status)")
            db.executemany("INSERT INTO conversation_summaries VALUES(?,?,?,?)", [
                (peer, "sample", json.dumps([home.as_uri()]), "CASCADE_RUN_STATUS_IDLE")
                for peer in (self.peer,self.owner)])
        with patch.object(Path, "home", return_value=home):
            with self.assertRaisesRegex(ValueError, "multiple"):
                router.desktop.find_by_title("sample")
            self.assertIn(self.peer, str(router.desktop.target(self.peer, home, False, True)))
            with self.assertRaisesRegex(ValueError, "differs"):
                router.desktop.target(self.peer, data, True)

    def test_desktop_encoded_drive_and_literal_percent(self):
        home = Path(self.folder)
        data = home / ".gemini/antigravity"
        (data / "conversations").mkdir(parents=True)
        (data / "conversations" / (self.peer + ".db")).touch()
        project = home / "TXL" / "Antigravity" / "紫外课题调研" / "结果%20与%3A"
        project.mkdir(parents=True)
        neighbor = project.with_name("结果 与%3A")
        neighbor.mkdir()
        ordinary_uri = project.as_uri()
        drive = project.drive[0]
        with closing(sqlite3.connect(data / "conversation_summaries.db")) as db, patch.object(Path, "home", return_value=home):
            db.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris,status)")
            for separator in (":", "%3A", "%3a"):
                uri = ordinary_uri.replace("file:///" + project.drive, "file:///" + drive.lower() + separator, 1)
                self.assertIn("%2520", uri)
                db.execute("DELETE FROM conversation_summaries")
                db.execute("INSERT INTO conversation_summaries VALUES(?,?,?)",
                           (self.peer, json.dumps([uri]), "CASCADE_RUN_STATUS_IDLE"))
                db.commit()
                for cwd in (str(project), "\\\\?\\" + str(project)):
                    with self.subTest(separator=separator, extended=cwd.startswith("\\\\?")):
                        self.assertIn(self.peer, str(router.desktop.target(self.peer, cwd, False)))
                with self.assertRaisesRegex(ValueError, "differs"):
                    router.desktop.target(self.peer, neighbor, False)

    async def test_desktop_pair_resumes_and_never_falls_back_to_cli(self):
        with patch.object(router.desktop, "target"), patch.object(router, "run_cli", AsyncMock()) as cli:
            bound = await router.call_tool("antigravity_binding", {"action":"bind", "transport":"desktop",
                "codex_thread_id":self.owner, "conversation_id":self.peer})
            self.assertEqual(bound.structuredContent["conversation_id"], self.peer)
            with patch.object(router.desktop, "deliver", AsyncMock(return_value={"answer":"ok", "model":"desktop-model"})):
                reply = await router.call_tool("antigravity_agent", {"codex_thread_id":self.owner, "task":"follow up"})
            self.assertEqual(reply.structuredContent["conversation_id"], self.peer)
            self.assertEqual(reply.structuredContent["answer"], "ok")
            with patch.object(router.desktop, "deliver", AsyncMock(side_effect=router.desktop.Unconfirmed("inspect"))):
                pending = await router.call_tool("antigravity_agent", {"codex_thread_id":self.owner, "task":"next"})
            self.assertTrue(pending.isError)
            status = await router.call_tool("antigravity_binding", {"codex_thread_id":self.owner})
            self.assertTrue(status.structuredContent["pending"])
            cli.assert_not_awaited()

    def setUp(self):
        self.enterContext(patch.dict(os.environ, TASK_MONITOR_DESKTOP_DELIVERY="1"))
        self.folder=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, AGENT_BRIDGE_BINDINGS_DIR=self.folder))
        self.enterContext(patch.object(router,"SOURCE","Codex"))
        self.enterContext(patch.object(routes,"codex_thread",return_value=(self.folder,None)))
        self.enterContext(patch.object(type(router.server),"request_context",new_callable=PropertyMock,
                                      return_value=SimpleNamespace(meta=None)))
        self.owner,self.peer=[str(uuid.uuid4()) for _ in range(2)]

    async def test_failed_native_change_preserves_reverse_binding(self):
        routes.manage("Codex",self.owner,"Gemini","bind",self.folder,self.peer)
        ticket,_,_,lock=routes.reserve("Codex",self.owner,"Gemini",self.folder,str(uuid.uuid4()),"busy")
        try:
            result=await router.call_tool("antigravity_binding",{"action":"unbind","codex_thread_id":self.owner})
        finally:
            lock.close()
        self.assertTrue(result.isError)
        self.assertEqual(routes.manage("Gemini",self.peer,"Codex","status","")["peer"],self.owner)

    async def test_desktop_writer_conflict_preserves_binding_and_releases_delivery(self):
        routes.manage("Gemini",self.owner,"Codex","bind",self.folder,self.peer)
        diagnostic = (f"codex_agent failed (exit 1)\nstderr:\nError: thread/resume: thread/resume failed: "
                      f"thread-store conflict: thread {self.peer} already has an active writer (code -32600)")
        with patch.object(router,"SOURCE","Gemini"), patch.object(routes,"ensure_codex_idle"), \
             patch.object(router,"run_cli",AsyncMock(return_value=router.error(diagnostic))):
            with self.assertRaisesRegex(ValueError,"busy"):
                await router.agency("codex_agent",{"task":"temporary test","working_dir":self.folder},{},self.owner)
        status = routes.manage("Gemini",self.owner,"Codex","status","")
        self.assertIsNone(status["pending"])
        self.assertEqual(status["peer"],self.peer)

    async def test_dispatch_v2_bound_changes_and_review(self):
        routes.manage("Codex",self.owner,"DSH","bind",self.folder,self.peer,"task-a")
        opts={"codex_thread_id":self.owner}
        client=AsyncMock(return_value={"task_id":"task-a","session_id":self.peer,"cursor":9,"status":"running"})
        with patch.object(router,"dsh",client):
            r=await router.call_tool("dsh_result",{**opts,"view":"changes","after_seq":6,"wait_ms":80})
            self.assertFalse(r.isError,r)
            client.assert_awaited_once_with("dsh_read",{"task_id":"task-a","view":"changes","after_seq":6,"wait_ms":80})
            client.reset_mock()
            req={"task_id":"wrong","through_seq":9,"decision":"accepted","evidence":"passed","revision":"a"*64}
            self.assertTrue((await router.call_tool("dsh_review",{**opts,**req})).isError)
            client.assert_not_awaited()
            req["task_id"]="task-a"
            reply=await router.call_tool("dsh_review",{**opts,**req})
            self.assertFalse(reply.isError,reply)
            client.assert_awaited_once_with("dsh_review",req)

    async def test_dispatch_v2_followup_preserves_selected_profile(self):
        routes.manage("Codex",self.owner,"DSH","bind",self.folder,self.peer,"task-a")
        dsh=AsyncMock(side_effect=[{"ready":True,"views":["brief"]},{"task_id":"task-a","status":"accepted"}])
        with patch.object(router,"dsh",dsh):
            await router.agency("dsh_agent",{"task":"next","tool_profile":"coding","extra_tools":"read_page"},{},self.owner)
        self.assertEqual(dsh.await_args.args[1]["tool_profile"],"coding")
        self.assertEqual(dsh.await_args.args[1]["extra_tools"],"read_page")

    async def test_followup_receipt_can_omit_previously_known_session(self):
        routes.manage("Codex",self.owner,"DSH","bind",self.folder,self.peer,"task-a")
        dsh=AsyncMock(side_effect=[{"ready":True},{"task_id":"task-a","status":"accepted"}])
        with patch.object(router,"dsh",dsh):
            result=await router.agency("dsh_agent",{"task":"next turn"},{},self.owner)
        self.assertEqual(result.structuredContent["session_id"],self.peer)
        self.assertEqual(dsh.await_args.args[0],"dsh_followup")

    async def test_mismatched_receipt_keeps_delivery_pending(self):
        dsh=AsyncMock(side_effect=[{"ready":True},{"session_id":self.peer,"task_id":"other","status":"accepted"}])
        with patch.object(router,"dsh",dsh),self.assertRaisesRegex(ValueError,"receipt"):
            await router.agency("dsh_agent",{"task":"one turn"},{},self.owner)
        self.assertTrue(routes.manage("Codex",self.owner,"DSH","status","")["pending"])
