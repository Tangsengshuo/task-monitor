import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

import handoff
import router
import routes


def uid():
    return str(uuid.uuid4())


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, TASK_MONITOR_DESKTOP_DELIVERY="1"))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.owner,self.other,self.peer,self.cli = (uid() for _ in range(4))
        self.enterContext(patch.dict(os.environ, AGENT_BRIDGE_BINDINGS_DIR=str(self.home/"bridge")))
        self.enterContext(patch.object(Path,"home",return_value=self.home))
        self.enterContext(patch.object(router,"SOURCE","Codex"))
        self.enterContext(patch.object(routes,"codex_thread",return_value=(str(self.home),None)))
        self.enterContext(patch.object(type(router.server),"request_context",new_callable=PropertyMock,
                                       return_value=SimpleNamespace(meta=None)))
        root=self.home/".gemini/antigravity"
        (root/"conversations").mkdir(parents=True)
        (root/"conversations"/(self.peer+".db")).touch()
        with closing(sqlite3.connect(root/"conversation_summaries.db")) as db,db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id,title,workspace_uris,status)")
            db.execute("INSERT INTO conversation_summaries VALUES(?,?,?,?)",
                       (self.peer,"Temporary",json.dumps([self.home.as_uri()]),"CASCADE_RUN_STATUS_IDLE"))
        self.log=root/"brain"/self.peer/".system_generated/logs/transcript_full.jsonl"
        self.log.parent.mkdir(parents=True)
        self.turn("选方案 A","已记录 A")
        cli_dir=self.home/".gemini/antigravity-cli/conversations"
        cli_dir.mkdir(parents=True)
        (cli_dir/(self.cli+".db")).touch()
        def native(name,args,**kw):
            return router.output({"conversation_id":self.cli,"answer":"result "+args["task"].splitlines()[-1]})
        self.worker=self.enterContext(patch.object(router,"run_cli",AsyncMock(side_effect=native)))

    def turn(self,task,answer):
        with self.log.open("a",encoding="utf8") as f:
            for row in [
                dict(type="USER_INPUT",source="USER_EXPLICIT",status="DONE",content="<USER_REQUEST>\n"+task+"\n</USER_REQUEST>\n<ADDITIONAL_METADATA>private-meta"),
                dict(type="PLANNER_RESPONSE",source="MODEL",status="DONE",tool_calls=["hidden"],content="private-tool"),
                dict(type="PLANNER_RESPONSE",source="MODEL",status="DONE",thinking="private-thinking",content=answer)]:
                f.write(json.dumps(row)+"\n")

    async def api(self,action,**opts):
        return await router.call_tool("antigravity_handoff",{"action":action,"codex_thread_id":self.owner,**opts})

    async def send(self,task,**opts):
        return await router.call_tool("antigravity_agent",{"codex_thread_id":self.owner,"task":task,**opts})

    async def first(self):
        self.assertFalse((await self.api("link",desktop_title="Temporary")).isError)
        review=(await self.api("changes")).structuredContent
        self.assertIn("选方案 A",review["text"])
        self.assertNotIn("private",review["text"])
        result=await self.send("first",handoff_revision=review["review_token"],handoff_summary="方案 A 已确定")
        self.assertFalse(result.isError,result.content)
        return result.structuredContent["bridge_delivery_id"]

    async def test_first_delta_isolation_receipts_and_unlink(self):
        first=await self.first()
        self.assertIsNone(self.worker.await_args.kwargs["peer"])
        self.assertIn("方案 A 已确定",self.worker.await_args.args[1]["task"])
        self.assertTrue((await self.api("link",desktop_id=self.peer,codex_thread_id=self.other)).isError)
        self.assertFalse((await self.api("receipts",codex_thread_id=self.other)).structuredContent["linked"])
        self.assertFalse((await self.send("second")).isError)
        self.assertEqual(self.worker.await_args.kwargs["peer"],self.cli)
        self.assertEqual(self.worker.await_args.args[1]["task"],"second")
        self.turn("改用 B","更新了方案")
        self.assertTrue((await self.send("third")).isError)
        self.assertEqual(self.worker.await_count,2)
        delta=(await self.api("changes")).structuredContent
        self.assertNotIn("方案 A",delta["text"])
        self.assertIn("改用 B",delta["text"])
        with patch.object(router,"SOURCE","Gemini"):
            result=await router.call_tool("antigravity_handoff",{"action":"receipts","source_session_id":self.peer,"receipt_id":first})
            self.assertIn("result first",result.structuredContent["text"])
            other=await router.call_tool("antigravity_handoff",{"action":"receipts","source_session_id":self.other,"receipt_id":first})
            self.assertFalse(other.structuredContent["linked"])
        self.assertFalse((await self.api("unlink")).isError)
        self.assertEqual(routes.manage("Codex",self.owner,"Gemini","status","")["peer"],self.cli)

    async def test_only_explicit_bubble_claims_and_preserves_cli_route(self):
        await self.first()
        request=uid()
        task="结果已确认\n见附件"
        delivery=asyncio.create_task(self.send(task,handoff_bubble=True,request_id=request,timeout_seconds=4))
        try:
            for _ in range(40):
                await asyncio.sleep(0.03)
                state=await router.call_tool("antigravity_binding",{"codex_thread_id":self.owner})
                if state.structuredContent.get("browser_ready"):break
            claim={"codex_thread_id":self.owner,"request_id":request}
            r=await router.call_tool("antigravity_browser_claim",claim)
            self.assertEqual(r.structuredContent,{"task":task,"conversation_id":self.peer,"bridge_delivery_id":state.structuredContent["browser_ready"]})
            self.assertTrue((await router.call_tool("antigravity_browser_claim",claim)).isError)
            self.turn(task,"收到")
            self.assertEqual((await delivery).structuredContent["answer"],"收到")
        finally:
            if not delivery.done():
                delivery.cancel()
                await asyncio.gather(delivery,return_exceptions=True)
        self.assertEqual((await self.api("status")).structuredContent["cli_id"],self.cli)
        self.assertEqual(len((await self.api("receipts")).structuredContent["recent"]),1)

    async def test_stale_review_and_replaced_history_preserve_checkpoint(self):
        await self.api("link",desktop_id=self.peer)
        with patch.object(handoff,"PAGE",4):
            page=(await self.api("changes")).structuredContent
            self.assertIsNone(page["review_token"])
            self.turn("new","done")
            self.assertTrue((await self.api("changes",offset=4,revision=page["revision"])).isError)
        self.assertTrue((await self.send("work",handoff_revision=page["revision"],handoff_summary="old")).isError)
        fresh=(await self.api("changes")).structuredContent
        with patch.object(router,"run_cli",AsyncMock(return_value=router.error("no message sent"))):
            self.assertTrue((await self.send("work",handoff_revision=fresh["review_token"],handoff_summary="new")).isError)
        self.assertEqual((await self.api("changes")).structuredContent["review_token"],fresh["review_token"])
        self.assertFalse((await self.send("work",handoff_revision=fresh["review_token"],handoff_summary="new")).isError)
        self.log.write_text("{}\n",encoding="utf8")
        self.assertTrue((await self.send("next")).isError)
