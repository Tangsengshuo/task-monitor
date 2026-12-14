import json
import sqlite3
import tempfile
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from monitor_meow import ReplyStore, invoke


class PhoneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "meow.db"
        self.a, self.b = [str(uuid.uuid4()) for _ in range(2)]
        self.routes = {}
        self.sent = []
        with closing(sqlite3.connect(self.root / "state_5.sqlite")) as db, db:
            db.execute("create table threads(id,title,archived,updated_at,cwd)")
            db.executemany(
                "insert into threads values(?,'同名聊天',0,0,'example')", [(self.a,), (self.b,)]
            )
        self.history = self.root / "thread_history_1.sqlite"
        with closing(sqlite3.connect(self.history)) as db:
            db.executescript("""create table thread_turns(thread_id,turn_id,rollout_ordinal,status,completed_at,final_agent_item_id,started_at);
                create table thread_items(thread_id,turn_id,item_id,item_type,item_json);""")
        self.store = ReplyStore(self.path, self.root, self.call)

    def turn(self, thread, n, answer):
        turn = str(uuid.uuid4())
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute(
                "insert into thread_turns values(?,?,?,'completed',?,'final',?)",
                (thread, turn, n, int(time.time()), int(time.time())),
            )
            db.execute(
                "insert into thread_items values(?,?,'final','agentMessage',?)",
                (thread, turn, json.dumps({"phase": "final_answer", "text": answer})),
            )
        return turn

    def call(self, action, row, home):
        if action == "status":
            return [self.routes[row["task"]]] if row["task"] in self.routes else []
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute(
                    "select task from notices where thread=? and origin=?",
                    (row["thread"], row["origin"]),
                ).fetchone()[0],
                row["task"],
            )
        self.sent.append((row["thread"], row["task"], row["summary"]))
        self.routes[row["task"]] = {"task": row["task"], "thread": row["thread"], "state": "waiting"}
        return {"task_id": row["task"], "thread_id": row["thread"], "state": "waiting"}

    def due(self):
        with closing(self.store.connect()) as db, db:
            db.execute("update notices set due=0")

    def test_broken_turn_does_not_block_delivery_of_a_later_turn(self):
        self.store.switch(self.a, True)
        broken = self.turn(self.a, 1, "incomplete")
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("UPDATE thread_items SET item_json='{' WHERE turn_id=?", (broken,))
        self.turn(self.a, 2, "good")
        self.store.tick()
        self.assertEqual([s[2] for s in self.sent], ["good"])
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("UPDATE thread_items SET item_json=? WHERE turn_id=?",
                       (json.dumps({"text":"fixed", "phase":"final_answer"}), broken))
        self.store.tick()
        self.assertEqual([s[2] for s in self.sent], ["good", "fixed"])

    def test_same_named_threads_dedup_restart_and_next_completion(self):
        self.turn(self.a, 1, "before enable")
        for thread in (self.a, self.b):
            self.store.switch(thread, True)
            self.turn(thread, 2, "answer " + thread)
        self.store.tick()
        self.store = ReplyStore(self.path, self.root, self.call)
        self.store.tick()
        self.store.tick()
        self.assertEqual(
            {(thread, answer) for thread, _, answer in self.sent},
            {(thread, "answer " + thread) for thread in (self.a, self.b)},
        )
        self.assertEqual(len({task for _, task, _ in self.sent}), 2)
        self.turn(self.a, 3, "phone followup answer")
        self.store.tick()
        self.assertEqual(len(self.store.events(self.a)), 2)
        self.assertEqual(len(self.sent), 3)
        self.store.switch(self.a, False)
        self.turn(self.a, 4, "disabled")
        self.store.switch(self.a, True)
        self.store.tick()
        self.assertEqual(len(self.sent), 3)

    def test_detail_card_only_when_no_bridge_card_for_original_turn(self):
        self.store.switch(self.a, True)
        turn = self.turn(self.a, 1, "真正的最终答复")
        self.store.tick()
        (card,) = self.store.add_missing_cards([])
        self.assertEqual(
            (card["caller_session"], card["turn_id"], card["result"]), (self.a, turn, "真正的最终答复")
        )
        bridge = {"direction": "Codex → Gemini", "caller_session": self.a, "turn_id": turn}
        self.assertEqual(self.store.add_missing_cards([bridge]), [bridge])

    def test_ordinary_or_unconfirmed_never_creates_another_notification(self):
        self.store.switch(self.a, True)
        self.turn(self.a, 1, "one")
        self.store.tick()
        task = self.sent[0][1]
        for state in ("notice_unconfirmed", "submitting", "uncertain", "ordinary"):
            self.routes[task]["state"] = state
            self.due()
            self.store.tick()
            self.assertEqual(self.store.events(self.a)[0]["state"], state)
        self.assertEqual(len(self.sent), 1)

    def test_unknown_send_is_reconciled_from_original_event(self):
        self.store.switch(self.a, True)
        self.turn(self.a, 1, "answer")

        def lost(action, row, home):
            self.call(action, row, home)
            raise TimeoutError()

        self.store.call = lost
        self.store.tick()
        thread, task, _ = self.sent[0]
        self.assertEqual(self.store.events(thread)[0]["state"], "sending")
        self.store = ReplyStore(self.path, self.root, self.call)
        self.routes[task].update(state="completed", turn="reply-turn", message_id="phone-message")
        self.due()
        self.store.tick()
        row = self.store.events(thread)[0]
        self.assertEqual(
            (row["state"], row["turn"], row["message_id"]), ("completed", "reply-turn", "phone-message")
        )
        self.assertEqual(len(self.sent), 1)

    def test_explicit_uuid_and_separate_arguments(self):
        script = self.root / "skills/meow-agent-reply/scripts/shared_receiver.py"
        script.parent.mkdir(parents=True)
        script.touch()
        event = {
            "task": str(uuid.uuid4()),
            "thread": self.a,
            "title": "标题 A B",
            "summary": "- 开头\n第二行",
        }
        with (patch.dict("os.environ", {"CODEX_THREAD_ID": self.b}), patch("subprocess.run") as run,
              patch("monitor_meow.cli_runtime.latest", return_value=SimpleNamespace(path=self.root/"codex.exe"))):
            run.return_value = SimpleNamespace(stdout='{"state":"ordinary"}', returncode=1)
            self.assertEqual(invoke("notify", event, self.root)["state"], "ordinary")
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("--thread-id") + 1], self.a)
            self.assertIn("--message=" + event["summary"], argv)
            self.assertNotIn("CODEX_THREAD_ID", run.call_args.kwargs["env"])
            self.assertTrue(run.call_args.kwargs["env"]["PATH"].startswith(str(self.root)))

    def test_late_projection_does_not_notify_for_a_turn_before_enable(self):
        self.store.switch(self.a, True)
        self.turn(self.a, 1, "旧结果")
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("update thread_turns set completed_at=1")
        self.store.tick()
        self.assertFalse(self.store.events(self.a))

    def test_receipt_for_other_thread_is_flagged(self):
        self.store.switch(self.a, True)
        self.turn(self.a, 1, "answer")
        self.store.tick()
        self.routes[self.sent[0][1]]["thread"] = self.b
        self.due()
        self.store.tick()
        self.assertEqual(self.store.events(self.a)[0]["state"], "needs_review")
