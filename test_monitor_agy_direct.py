"""Snapshot regressions for turns the Antigravity CLI records on its own.

Each case builds an isolated home with synthetic CLI transcripts, an optional
conversation summary database and, where a bridge dispatch has to be recognised,
a Codex host tool-call table. No real user transcript is read, no bridge
process is started and no model is called.
"""
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from monitor_backend import RETURNED, Monitor


SESSION_A = "11111111-1111-4111-8111-111111111111"
SESSION_B = "22222222-2222-4222-8222-222222222222"
LOG = ".system_generated/logs/transcript_full.jsonl"


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def user_input(prompt, step, when):
    return dict(type="USER_INPUT", step_index=step, created_at=when,
                content="<USER_REQUEST>\n" + prompt + "\n</USER_REQUEST>")


def planner(text, when, step=1, status="DONE", calls=None):
    row = dict(type="PLANNER_RESPONSE", step_index=step, created_at=when, status=status,
               model="agy-model", content=text)
    if calls:
        row["tool_calls"] = calls
    return row


class AgyDirectCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)

    def transcript(self, session, rows, tail=b""):
        path = self.home / ".gemini/antigravity-cli/brain" / session / LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                        encoding="utf-8")
        if tail:
            with path.open("ab") as stream:
                stream.write(tail)
        return path

    def summaries(self, rows):
        path = self.home / ".gemini/antigravity-cli/conversation_summaries.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE conversation_summaries"
                       "(conversation_id TEXT, workspace_uris TEXT, status TEXT)")
            db.executemany("INSERT INTO conversation_summaries VALUES(?,?,?)", rows)
            db.commit()

    def host_call(self, prompt, started, ended, receipt, peer=None):
        """Record the Codex-side tool call that dispatched `prompt` to the CLI."""
        path = self.home / ".codex/thread_history_1.sqlite"
        path.parent.mkdir(parents=True, exist_ok=True)
        result = {"content": [{"type": "text",
                               "text": "[antigravity_agent | ok]\n" + receipt}]}
        if peer:
            result["structuredContent"] = dict(
                conversation_id=peer,
                bridge_delivery_id="33333333-3333-4333-8333-333333333333")
        call = dict(server="agent-bridge", tool="antigravity_agent",
                    arguments={"task": prompt}, status="completed", result=result)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,created_at_ms,"
                       "started_at_ms,completed_at_ms,item_json,item_type,updated_at_ordinal)")
            db.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?,?,?,?)",
                       ("host", "turn-1", "call", int(started * 1000), int(started * 1000),
                        int(ended * 1000), json.dumps(call, ensure_ascii=False), "mcpToolCall", 1))
            db.commit()

    def direct(self, rows):
        return [row for row in rows if row["direction"] == "agy CLI"]


class DirectTurnTests(AgyDirectCase):
    def test_source_chat_and_requested_model_before_reply(self):
        now = time.time()
        prompt = "Explain the supplied chart in three sentences."
        first = user_input(prompt, 0, iso(now))
        first["content"] += ("\n<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` "
                             "from None to Gemini 4 Neon (High).\n</USER_SETTINGS_CHANGE>")
        self.transcript(SESSION_A, [first])
        path = self.home / ".codex/thread_history_1.sqlite"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,created_at_ms,"
                       "started_at_ms,completed_at_ms,item_json,item_type,updated_at_ordinal)")
            def dispatch(owner):
                command = dict(command=f"agy --print '{prompt}'", status="completed")
                db.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?,?,?,?)",
                           (owner, "turn", owner, int((now-2)*1000), int((now-2)*1000),
                            int((now+2)*1000), json.dumps(command), "commandExecution", 1))
                db.commit()
            dispatch(SESSION_A)
            monitor = Monitor(self.home)
            task, = monitor.snapshot()
            self.assertEqual((task["direction"], task["caller_session"]), ("Codex → Gemini", SESSION_A))
            self.assertEqual((task["reported_model"], task["requested_model"]), ("", "Gemini 4 Neon (High)"))
            dispatch(SESSION_B)
            ambiguous, = monitor.snapshot()
            self.assertNotIn("caller_session", ambiguous)

    def test_identical_prompts_in_parallel_sessions_stay_separate(self):
        prompt = "整理这周的实验数据"
        base = time.time()
        self.transcript(SESSION_A, [user_input(prompt, 1, iso(base - 300)),
                                    planner("S1 完成", iso(base - 290))])
        self.transcript(SESSION_B, [user_input(prompt, 1, iso(base - 120)),
                                    planner("S2 完成", iso(base - 110))])
        rows = self.direct(Monitor(self.home).snapshot())
        self.assertEqual(sorted(row["id"] for row in rows),
                         sorted([f"agy/{SESSION_A}/1", f"agy/{SESSION_B}/1"]))
        self.assertEqual({row["prompt"] for row in rows}, {prompt})
        self.assertEqual({row["id"]: row["result"] for row in rows},
                         {f"agy/{SESSION_A}/1": "S1 完成", f"agy/{SESSION_B}/1": "S2 完成"})
        self.assertEqual(sorted(row["id"] for row in self.direct(Monitor(self.home).snapshot())),
                         sorted(row["id"] for row in rows))

    def test_multi_turn_session_keeps_stable_ids(self):
        base = time.time()
        rows = [user_input("第一轮", 1, iso(base - 600)), planner("第一轮完成", iso(base - 590)),
                user_input("第二轮", 2, iso(base - 400)), planner("第二轮完成", iso(base - 390)),
                user_input("第三轮", 3, iso(base - 200)), planner("第三轮完成", iso(base - 190))]
        self.transcript(SESSION_A, rows)
        monitor = Monitor(self.home)
        first = {row["id"]: row for row in self.direct(monitor.snapshot())}
        self.assertEqual(list(first), [f"agy/{SESSION_A}/{step}" for step in (3, 2, 1)])
        self.assertEqual([first[f"agy/{SESSION_A}/{step}"]["prompt"] for step in (3, 2, 1)],
                         ["第三轮", "第二轮", "第一轮"])
        rows += [user_input("第四轮", 4, iso(base - 60)), planner("第四轮完成", iso(base - 50))]
        self.transcript(SESSION_A, rows)
        second = {row["id"]: row for row in self.direct(monitor.snapshot())}
        self.assertEqual(list(second), [f"agy/{SESSION_A}/{step}" for step in (4, 3, 2, 1)])
        for step, prompt in ((1, "第一轮"), (2, "第二轮"), (3, "第三轮")):
            key = f"agy/{SESSION_A}/{step}"
            self.assertEqual(second[key]["result"], prompt + "完成")
            self.assertEqual(second[key]["started"], first[key]["started"])
            self.assertEqual(second[key]["events"], first[key]["events"])

    def test_partial_tail_line_is_completed_without_a_second_card(self):
        base = time.time()
        answer = planner("最终答复：已核对", iso(base - 280))
        raw = json.dumps(answer, ensure_ascii=False)
        progress = planner("进展：已写入", iso(base - 290), calls=[dict(name="run_command", args={})])
        path = self.transcript(SESSION_A,
                               [user_input("先做一半", 1, iso(base - 300)), progress],
                               tail=raw[:11].encode())
        monitor = Monitor(self.home)
        partial = self.direct(monitor.snapshot())
        self.assertEqual([row["id"] for row in partial], [f"agy/{SESSION_A}/1"])
        self.assertEqual(partial[0]["result"], "")
        self.assertFalse(partial[0]["end"])
        self.assertNotIn("最终答复", str(partial[0]["events"]))
        with path.open("ab") as stream:
            stream.write((raw[11:] + "\n").encode())
        complete = self.direct(monitor.snapshot())
        self.assertEqual([row["id"] for row in complete], [f"agy/{SESSION_A}/1"])
        self.assertEqual((complete[0]["status"], complete[0]["result"]),
                         ("执行端已回复", "最终答复：已核对"))
        self.assertGreater(complete[0]["end"], 0)

    def test_restart_archives_each_turn_once(self):
        base = time.time()
        path = self.transcript(SESSION_A, [
            user_input("要保留的一轮", 1, iso(base - 300)),
            planner("已完成", iso(base - 290)),
            user_input("仍在执行的一轮", 2, iso(base - 120)),
            planner("执行中的进展", iso(base - 110), calls=[dict(name="run_command", args={})])])
        self.summaries([(SESSION_A, "[]", "CASCADE_RUN_STATUS_RUNNING")])
        first = self.direct(Monitor(self.home).snapshot())
        self.assertEqual([row["id"] for row in first],
                         [f"agy/{SESSION_A}/2", f"agy/{SESSION_A}/1"])
        self.assertEqual(first[0]["status"], "执行中")
        for monitor in (Monitor(self.home), Monitor(self.home)):
            rows = self.direct(monitor.snapshot())
            self.assertEqual([row["id"] for row in rows], [row["id"] for row in first])
            self.assertEqual(rows[1]["result"], "已完成")
        # An archived card outlives its transcript, still once per turn.
        path.unlink()
        archived = self.direct(Monitor(self.home).snapshot())
        self.assertEqual([row["id"] for row in archived], [row["id"] for row in first])
        self.assertEqual(archived[1]["result"], "已完成")


class BridgeMergeTests(AgyDirectCase):
    def setUp(self):
        super().setUp()
        start = time.time() - 600
        self.transcript(SESSION_A, [
            user_input("桥接派发的任务", 1, iso(start)),
            planner("桥接轮答案", iso(start + 9)),
            user_input("手动输入的任务", 2, iso(start + 60)),
            planner("手动轮答案", iso(start + 69))])
        self.start = start

    def test_bridge_card_hides_only_its_own_turn(self):
        self.host_call("桥接派发的任务", self.start, self.start + 10, "桥接轮回执", peer=SESSION_A)
        rows = Monitor(self.home).snapshot()
        bridge = [row for row in rows if row["target"] == "antigravity_agent"]
        self.assertEqual(len(bridge), 1)
        self.assertEqual((bridge[0]["direction"], bridge[0]["status"]), ("Codex → Gemini", RETURNED))
        direct = self.direct(rows)
        self.assertEqual([row["id"] for row in direct], [f"agy/{SESSION_A}/2"])
        self.assertEqual((direct[0]["prompt"], direct[0]["result"]),
                         ("手动输入的任务", "手动轮答案"))
        self.assertIn("桥接轮答案", str(bridge[0]["events"]))
        self.assertNotIn("手动轮答案", str(bridge[0]["events"]))
        self.assertEqual(len(rows), 2)

    def test_late_bridge_receipt_hides_the_direct_card_after_restart(self):
        monitor = Monitor(self.home)
        before = self.direct(monitor.snapshot())
        self.assertEqual(sorted(row["id"] for row in before),
                         [f"agy/{SESSION_A}/1", f"agy/{SESSION_A}/2"])
        # The host's tool receipt is written only after the CLI recorded the turn.
        self.host_call("桥接派发的任务", self.start, self.start + 10, "桥接轮回执")
        after = monitor.snapshot()
        self.assertEqual([row["id"] for row in self.direct(after)], [f"agy/{SESSION_A}/2"])
        self.assertEqual(len(after), 2)
        # A restart replays the archive; the hidden card must not come back.
        restarted = Monitor(self.home).snapshot()
        self.assertEqual([row["id"] for row in self.direct(restarted)], [f"agy/{SESSION_A}/2"])
        self.assertEqual(len(restarted), 2)
        self.assertEqual([row["id"] for row in self.direct(Monitor(self.home).snapshot())],
                         [f"agy/{SESSION_A}/2"])


class BridgeIdentityTests(AgyDirectCase):
    def test_archived_exact_match_never_hides_a_later_identical_prompt(self):
        from monitor_agy import visible_tasks
        host = dict(id="host", target="antigravity_agent", verified_peer="session", prompt="repeat",
                    started=100, end=108, agy_turn_id="agy/session/1")
        direct = dict(id="agy/session/2", target="agy_cli", child_id="session", prompt="repeat", started=107)
        self.assertEqual(visible_tasks([host,direct]), [host,direct])
        host.pop("agy_turn_id")
        other = dict(host,id="other")
        self.assertEqual(visible_tasks([host,other,direct]), [host,other,direct])
        self.assertEqual(visible_tasks([host,direct]), [host])

    def test_identical_prompts_keep_the_unbridged_session_card(self):
        # Both turns fall inside the bridge window, so only the reported session can
        # tell which card the dispatch owns.
        prompt = "重启并核对日志"
        start = time.time() - 300
        self.transcript(SESSION_A, [user_input(prompt, 1, iso(start)),
                                    planner("S1 完成", iso(start + 9))])
        self.transcript(SESSION_B, [user_input(prompt, 1, iso(start + 3)),
                                    planner("S2 完成", iso(start + 12))])
        self.host_call(prompt, start, start + 10, "S1 回执", peer=SESSION_A)
        rows = Monitor(self.home).snapshot()
        self.assertEqual(len([row for row in rows if row["target"] == "antigravity_agent"]), 1)
        direct = self.direct(rows)
        self.assertEqual([row["id"] for row in direct], [f"agy/{SESSION_B}/1"])
        self.assertEqual((direct[0]["prompt"], direct[0]["result"]), (prompt, "S2 完成"))
        self.assertEqual(len(rows), 2)


if __name__ == "__main__":
    unittest.main()
