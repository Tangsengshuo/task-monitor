import json
import os
import tempfile
import unittest
import uuid
from unittest.mock import patch
from pathlib import Path
import routes

class PeerRoutes(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir=tmp.name
        env=patch.dict(os.environ,AGENT_BRIDGE_BINDINGS_DIR=self.dir)
        env.start()
        self.addCleanup(env.stop)
        self.a,self.b,self.p,self.q=[str(uuid.uuid4()) for _ in range(4)]
    def test_two_chats_same_dir_reverse_and_persistence(self):
        for sid,peer in ((self.a,self.p),(self.b,self.q)):
            key,previous,task,lock=routes.reserve("Codex",sid,"DSH",self.dir,"req","read")
            with lock:
                self.assertIsNone(previous)
                routes.finish(key,peer,"accepted")
            self.assertEqual(routes.manage("DSH",peer,"Codex","status","")["peer"],sid)
        key,previous,task,lock=routes.reserve("Codex",self.a,"DSH",self.dir,"more","read again")
        with lock:self.assertEqual(previous,self.p)
    def test_busy_duplicate_and_recovery(self):
        key,_,_,lock=routes.reserve("Gemini",self.a,"DSH",self.dir,"r","one")
        with lock:
            with self.assertRaises(ValueError):routes.manage("Gemini",self.a,"DSH","unbind",self.dir)
            with self.assertRaises(ValueError):routes.reserve("Gemini",self.a,"DSH",self.dir,"s","two")
        routes.manage("Gemini",self.a,"DSH","unbind",self.dir)
        with self.assertRaises(ValueError):routes.reserve("Gemini",self.a,"DSH",self.dir,"r","one")
    def test_conflicting_binding_does_not_steal(self):
        routes.manage("Codex",self.a,"DSH","bind",self.dir,self.p,"task")
        with self.assertRaises((ValueError,routes.sqlite3.IntegrityError)):
            routes.manage("Codex",self.b,"DSH","bind",self.dir,self.p,"other")
        self.assertEqual(routes.manage("DSH",self.p,"Codex","status","")["peer"],self.a)
    def test_legacy_workspace_and_fail_closed(self):
        (Path(self.dir)/"bindings.json").write_text(json.dumps({self.a:{"conversation_id":self.p,"delivery_pending":True}}))
        with self.assertRaises(ValueError):routes.legacy("Gemini",self.p,"Codex")
        with patch.object(routes,"codex_thread",return_value=(self.dir,None)):
            self.assertEqual(routes.workspace("Gemini",self.p,None),routes.directory(self.dir))
