import json
import os
import tempfile
from pathlib import Path
import unittest
import uuid
from unittest.mock import AsyncMock, patch

import codex_delivery
import routes


class CodexDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cwd = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, AGENT_BRIDGE_BINDINGS_DIR=self.cwd))
        self.source,self.peer,self.other = (str(uuid.uuid4()) for _ in range(3))
        self.ticket,_,_,lock = routes.reserve("Gemini",self.source,"Codex",self.cwd,"request","task")
        lock.close()
        with routes.transaction() as db:
            db.execute("INSERT INTO codex_jobs(id,options) VALUES(?,?)",(self.ticket,json.dumps({"working_dir":self.cwd})))

    async def test_binding_race_preserves_verified_answer_and_existing_route(self):
        routes.manage("Codex",self.peer,"Gemini","bind",self.cwd,self.other)
        with patch.object(codex_delivery.executor,"dispatch",AsyncMock(return_value=(self.peer,"answer"))) as dispatch:
            await codex_delivery.work(self.ticket)
            await codex_delivery.work(self.ticket)
            dispatch.assert_awaited_once()
        reply = codex_delivery.result(self.ticket,self.source,collect=True)
        self.assertEqual((reply["status"],reply["answer"],reply["conversation_id"]),("complete","answer",self.peer))
        self.assertIn("binding_warning",reply)
        self.assertEqual(routes.manage("Codex",self.peer,"Gemini","status",self.cwd)["peer"],self.other)

    async def test_nested_reverse_before_first_binding_does_not_open_another_gemini_chat(self):
        with patch.dict(os.environ,AGENT_BRIDGE_PARENT_DELIVERY=self.ticket):
            with self.assertRaisesRegex(ValueError,"original Gemini delivery"):
                routes.reserve("Codex",self.peer,"Gemini",self.cwd,"nested","nested")
            _,_,_,lock = routes.reserve("Codex",self.peer,"DSH",self.cwd,"delegate","subtask")
            lock.close()

    async def test_interrupted_legacy_delivery_becomes_unconfirmed_only_if_worker_gone(self):
        with routes.transaction() as db:
            db.execute("DELETE FROM codex_jobs")
            db.execute("UPDATE sends SET started=0")
        with routes.delivery_lock(self.ticket):
            self.assertEqual(codex_delivery.result(self.ticket,self.source)["status"],"running")
        self.assertEqual(codex_delivery.result(self.ticket,self.source)["status"],"unconfirmed")
        with routes.transaction() as db:
            db.execute("UPDATE sends SET peer=? WHERE id=?",(self.peer,self.ticket))
        with patch.object(codex_delivery,"saved_turn",return_value=("verified original","gpt-6.3-astra")):
            self.assertEqual(codex_delivery.result(self.ticket,self.source)["answer"],"verified original")
        self.assertEqual(codex_delivery.result(self.ticket,self.source)["status"],"complete")
        with routes.transaction() as db:
            self.assertEqual(db.execute("SELECT reported FROM send_models WHERE id=?",(self.ticket,)).fetchone()[0], "gpt-6.3-astra")

    def test_recover_exact_completed_turn_in_bound_workspace(self):
        path = Path(self.cwd)/"rollout.jsonl"
        row = dict(peer=self.peer,cwd=self.cwd,prompt="original",started=60)
        def turn(key,prompt,answer):
            return [dict(type="event_msg",timestamp="1970-01-01T00:01:00Z",payload=dict(type="task_started",turn_id=key)),
                    dict(type="response_item",payload=dict(role="user",content=[dict(type="input_text",text=prompt)])),
                    dict(type="event_msg",payload=dict(type="task_complete",turn_id=key,last_agent_message=answer))]
        records = [dict(type="session_meta",payload=dict(id=self.peer)),*turn("1","original","right"),*turn("2","other","wrong")]
        with patch.object(routes,"codex_thread",return_value=(self.cwd,path)):
            path.write_text("\n".join(map(json.dumps,records)),encoding="utf8")
            self.assertEqual(codex_delivery.saved_turn(row),("right",""))
            alias = dict(row, cwd=os.path.join(self.cwd, "."))
            self.assertEqual(codex_delivery.saved_turn(alias),("right",""))
            other = dict(row, cwd=str(Path(self.cwd).parent))
            self.assertIsNone(codex_delivery.saved_turn(other))
            path.write_text("\n".join(map(json.dumps,[*records,*turn("3","original","duplicate")])),encoding="utf8")
            self.assertIsNone(codex_delivery.saved_turn(row))
            later = turn("3","original","response to later dispatch")
            later[0]["timestamp"] = "1970-01-01T00:01:30Z"
            path.write_text("\n".join(map(json.dumps,[records[0], *later])),encoding="utf8")
            self.assertIsNone(codex_delivery.saved_turn(dict(row, ended=70)))
            original = turn("1","original","right")
            original.insert(1,dict(type="turn_context", payload={"turn_id":"1","model":"gpt-6.2-astra"}))
            path.write_text("\n".join(map(json.dumps,[records[0], *original, *later])),encoding="utf8")
            self.assertEqual(codex_delivery.saved_turn(dict(row, ended=70)),("right","gpt-6.2-astra"))
            complete = "\n".join(map(json.dumps, [records[0], *original])).encode() + b"\n"
            for tail in (b'{"payload":{}', b'{"text":"\xe4\xb8'):
                path.write_bytes(complete + tail)
                self.assertEqual(codex_delivery.saved_turn(row), ("right", "gpt-6.2-astra"))
                path.write_bytes(complete + tail + b"\n")
                self.assertIsNone(codex_delivery.saved_turn(row))
