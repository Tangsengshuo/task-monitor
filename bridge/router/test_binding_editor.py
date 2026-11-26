import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from unittest.mock import patch

import binding_editor as editor
import desktop
import routes


def uid():
    return str(uuid.uuid4())


class EditorTests(unittest.TestCase):
    def setUp(self):
        self.home=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path,"home",return_value=self.home))
        self.enterContext(patch.dict(os.environ,AGENT_BRIDGE_BINDINGS_DIR=str(self.home/"registry"),CODEX_HOME=str(self.home/".codex")))
        self.cwd=self.home/"项目%20";self.cwd.mkdir()
        self.other=self.home/"邻居";self.other.mkdir()
        self.owner,self.cli,self.new,self.desk,self.otherdesk,self.foreign=(uid() for _ in range(6))
        c=self.home/".codex";c.mkdir()
        with closing(sqlite3.connect(c/"state_5.sqlite")) as db,db:
            db.execute("CREATE TABLE threads(id,cwd,rollout_path,archived,title)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?)",(self.owner,str(self.cwd),"",0,"Temporary Codex"))
        for kind,peers in (("cli",[self.cli,self.new,self.foreign]),("desktop",[self.desk,self.otherdesk])):
            root=editor.gemini_home(kind)
            (root/"conversations").mkdir(parents=True)
            with closing(sqlite3.connect(root/"conversation_summaries.db")) as db,db:
                db.execute("CREATE TABLE conversation_summaries(conversation_id,title,last_modified_time,workspace_uris,status)")
                for p in peers:
                    uri=(self.other if p==self.foreign else self.cwd).as_uri()
                    db.execute("INSERT INTO conversation_summaries VALUES(?,?,?,?,?)",(p,"同名","2026-11-01",json.dumps([uri]),"CASCADE_RUN_STATUS_IDLE"))
                    (root/"conversations"/(p+".db")).write_bytes(b"fixture")
                    log=root/"brain"/p/".system_generated/logs/transcript_full.jsonl"
                    log.parent.mkdir(parents=True);log.touch()
        self.inspect=dict(action="inspect",source="Codex",dest="Gemini",caller=self.owner,receipt_peer=self.cli)

    def change(self,kind,target,**kwargs):
        expected=kwargs.get("expected") or editor.run(self.inspect)["expected"]
        return editor.run(dict(action="change",kind=kind,target=target,owner=self.owner,expected=expected))

    def test_handoff_survives_cli_change_and_history_is_immutable(self):
        self.change("cli",self.cli)
        self.change("desktop",self.desk)
        before=editor.run(self.inspect)
        self.change("cli",self.new)
        after=editor.run(self.inspect)
        self.assertEqual(before["history"],after["history"])
        self.assertEqual(after["expected"]["cli"],self.new)
        self.assertEqual(after["expected"]["desktop"],self.desk)
        self.assertEqual(routes.manage("Gemini",self.new,"Codex","status","")["peer"],self.owner)
        ticket,peer,_,lock=routes.reserve("Codex",self.owner,"Gemini",str(self.cwd),uid(),"fixture")
        self.assertEqual(peer,self.new)
        try:
            with self.assertRaisesRegex(ValueError,ticket):self.change("desktop",self.otherdesk)
            routes.finish(ticket,peer,"verified reply")
        finally:lock.close()
        self.change("desktop",self.otherdesk)
        changed=editor.run(self.inspect)["expected"]
        self.assertEqual(changed["cli"],self.new)
        self.assertNotEqual(changed["epoch"],after["expected"]["epoch"])

    def test_project_scope_stale_selection_collision_and_presence(self):
        self.change("cli",self.cli)
        snapshot=editor.run(self.inspect)["expected"]
        candidates=editor.run(dict(action="candidates",kind="cli",owner=self.owner))["items"]
        self.assertEqual({r["id"] for r in candidates},{self.cli,self.new})
        with self.assertRaisesRegex(ValueError,"项目"):self.change("cli",self.foreign)
        self.change("desktop",self.desk)
        with self.assertRaisesRegex(ValueError,"改变"):self.change("cli",self.new,expected=snapshot)
        lock=editor.gemini_home("cli")/"presence"/(self.new+".lock")
        lock.parent.mkdir()
        lock.touch()
        with editor.cli_presence(self.new),self.assertRaisesRegex(ValueError,"使用"):self.change("cli",self.new)
        routes.manage("Codex",uid(),"Gemini","bind",str(self.cwd),self.new)
        with self.assertRaisesRegex(ValueError,"另一条"):self.change("cli",self.new)
        self.assertEqual(editor.run(self.inspect)["expected"]["cli"],self.cli)

    def test_direct_desktop_stays_direct_and_missing_history_stays_missing(self):
        routes.manage("Codex",self.owner,"Gemini","bind",str(self.cwd),self.desk,desktop.DESKTOP)
        self.change("desktop",self.otherdesk)
        view=editor.run({**self.inspect,"receipt_peer":""})
        self.assertIn("未记录",view["history"])
        self.assertEqual(view["expected"]["direct"],self.otherdesk)
        self.assertFalse(view["expected"]["desktop"])
        with self.assertRaisesRegex(ValueError,"直接派单"):self.change("cli",self.new)

    def test_desktop_to_dsh_round_shows_its_handoff_even_without_codex_receipt(self):
        self.change("cli",self.cli)
        self.change("desktop",self.desk)
        view=editor.run(dict(action="inspect",source="Gemini",caller=self.desk,dest="DSH"))
        self.assertIn("未记录",view["history"])
        self.assertTrue(any(self.cli[-8:] in row for row in view["relations"]))
        self.assertTrue(any(self.owner[-8:] in row for row in view["relations"]))
        self.assertNotIn("owner",view)

    def test_missing_db_read_does_not_create_and_read_works_during_writer(self):
        self.assertFalse(routes.root().exists())
        self.assertEqual(editor.run(self.inspect)["expected"]["cli"], "")
        self.assertFalse(routes.root().exists())
        self.change("cli", self.cli)
        with routes.transaction():
            self.assertEqual(editor.run(self.inspect)["expected"]["cli"], self.cli)

    def test_legacy_directory_is_read_only(self):
        root = routes.root()
        root.mkdir()
        (root / "bindings.json").write_text("{}")
        self.assertNotIn("owner", editor.run(self.inspect))
        with self.assertRaisesRegex(ValueError, "旧桥接"):
            editor.change(dict(owner=self.owner, kind="cli", target=self.new))
        self.assertFalse((root / "peers.sqlite3").exists())

    def test_missing_optional_columns_and_unknown_idle(self):
        path = editor.gemini_home("cli") / "conversation_summaries.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE conversation_summaries DROP COLUMN title")
            db.execute("ALTER TABLE conversation_summaries DROP COLUMN status")
        self.assertEqual(editor.catalog("cli", str(self.cwd), self.new)[0]["title"], "")
        with self.assertRaisesRegex(ValueError, "空闲"):
            self.change("cli", self.new)


    def test_mismatched_request_rejected_before_opening_routes(self):
        import io
        from types import SimpleNamespace
        for version, root in (("obsolete", str(routes.root().resolve())), (editor.PROTOCOL, str(self.other))):
            packet = dict(protocol=version, state_dir=root, request={"action": "change"})
            output = io.BytesIO()
            with (
                patch.object(editor.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(packet).encode()))),
                patch.object(editor.sys, "stdout", SimpleNamespace(buffer=output)),
                patch.object(editor, "run") as run,
            ):
                editor.main()
            self.assertIn("error", json.loads(output.getvalue()))
            run.assert_not_called()
            self.assertFalse(routes.root().exists())

    def test_title_lookup_releases_read_transaction_before_external_io(self):
        self.change("cli", self.cli)
        def resolve(provider, peer):
            # A reader retaining its snapshot would block this writer's commit.
            with closing(sqlite3.connect(routes.root() / "peers.sqlite3", timeout=0)) as db, db:
                db.execute("UPDATE edges SET cwd=cwd")
            return peer
        with patch.object(editor, "describe", side_effect=resolve):
            self.assertEqual(editor.run(self.inspect)["expected"]["cli"], self.cli)
