import argparse
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extras" / "meow-agent-reply" / "scripts"))
import shared_receiver as receiver


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        setting = patch.object(receiver, "ROOT", root)
        setting.start()
        self.addCleanup(setting.stop)
        self.db = receiver.connect()
        self.addCleanup(self.db.close)
        self.log = root / "rollout.jsonl"
        self.log.touch()
        self.args = argparse.Namespace(
            thread_id=str(uuid.uuid4()), task_id=str(uuid.uuid4()), title="test", message="test"
        )
        for name, value in (
            ("launch", None),
            ("load_account", ("demo", "mock")),
            ("original_chat", (str(self.log), str(root))),
        ):
            setting = patch.object(receiver, name, return_value=value)
            setting.start()
            self.addCleanup(setting.stop)

    def route(self):
        return self.db.execute("select * from routes where task=?", (self.args.task_id,)).fetchone()

    def register(self):
        with patch.object(receiver, "request", return_value={"result": "reply_enabled"}) as send:
            receiver.notify(self.db, self.args)
            receiver.notify(self.db, self.args)
            send.assert_called_once()

    def test_same_id_never_moves_between_chats(self):
        self.register()
        original = self.args.thread_id
        self.args.thread_id = str(uuid.uuid4())
        with self.assertRaises(ValueError), patch.object(receiver, "request") as send:
            receiver.notify(self.db, self.args)
        send.assert_not_called()
        self.assertEqual(self.route()["thread"], original)

    def test_only_matching_input_and_turn_can_complete(self):
        self.register()
        reply = {"result": "message", "messageId": "abc", "text": "test input"}
        with patch.object(receiver, "request", return_value=reply):
            receiver.receive(self.db, self.route(), "mock")
        receiver.update(self.db, self.args.task_id, "queued", submitted=int(receiver.time.time()))
        item = {"type": "UserMessage", "content": [{"text": "[MeoW abc]\ntest input"}]}

        def append(payload):
            with self.log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "event_msg", "payload": payload}) + "\n")

        event = {"type": "item_completed", "turn_id": "wanted", "item": item}
        append(dict(event, thread_id="wrong"))
        receiver.inspect_turn(self.db, self.route())
        self.assertEqual(self.route()["state"], "queued")
        append(dict(event, thread_id=self.args.thread_id))
        append({"type": "task_complete", "turn_id": "another"})
        receiver.inspect_turn(self.db, self.route())
        self.assertEqual(self.route()["state"], "running")
        append({"type": "task_complete", "turn_id": "wanted"})
        receiver.inspect_turn(self.db, self.route())
        self.assertEqual(self.route()["state"], "completed")
        self.assertIsNone(self.route()["body"])

    def test_transport_uses_configured_nickname_for_send_and_reply(self):
        account = ("Example User", "mock")
        with patch.object(
            receiver.api, "post", return_value=(200, {"X-MeoW-Reply-Enabled": "true"}, {"data": True})
        ) as post:
            self.assertEqual(
                receiver.request("notify", account, self.args.task_id)["result"], "reply_enabled"
            )
            url, auth, body = post.call_args.args
            self.assertTrue(url.endswith("/Example%20User"))
            self.assertEqual(auth, "mock")
            self.assertEqual(body["taskId"], self.args.task_id)
            post.return_value = (204, {}, {})
            self.assertEqual(receiver.request("pull", account, self.args.task_id)["result"], "empty")
            self.assertEqual(post.call_args.args[2]["nickname"], account[0])

    def test_empty_worker_exits_and_releases_singleton(self):
        self.assertEqual(receiver.serve(self.db), 0)
        self.assertEqual(receiver.serve(self.db), 0)


if __name__ == "__main__":
    unittest.main()
