"""Exercise quota-window transitions with a synthetic clock."""

__author__ = 'Task Monitor contributors'

from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from agy_quota_trigger import BEIJING, WINDOW, confirmed, open_db, run
from monitor_quota import Bucket


class MorningQuotaTest(unittest.TestCase):
    slot = datetime(2035, 4, 12, 8, tzinfo=BEIJING).timestamp()
    sent = slot + 8.25
    ok = slot + 22.75
    old_reset = slot + WINDOW + 8
    new_reset = old_reset + 11

    def replay(self, reset, delayed=False):
        # The quota query finishes later than the model call.
        times = iter([self.slot, self.sent, self.sent, self.ok])
        now = lambda: next(times, self.ok + 60)
        before = Bucket('Gemini', '5 小时', '未报告', self.old_reset)
        after = Bucket('Gemini', '5 小时', '未报告', reset)
        observations = [before, after, after, after] if delayed else [after] * 4
        read = Mock(side_effect=[before, *observations])
        send = Mock()
        with TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db:
            code = run(db, now=now, sleep=lambda _: None, read=read, send=send)
            record = db.execute('SELECT slot,sent,ok,old_reset,new_reset,status FROM runs').fetchone()
        self.assertEqual(record[:5], (self.slot, self.sent, self.ok, self.old_reset, reset))
        send.assert_called_once_with()
        return code, record[5]

    def test_morning_window_recorded_as_confirmed(self):
        self.assertEqual(self.replay(self.new_reset), (0, '刷新已核实'))

    def test_late_observation_of_window_opened_before_reply(self):
        self.assertEqual(self.replay(self.new_reset, delayed=True), (0, '刷新已核实'))

    def test_window_opened_after_reply_is_not_attributed_to_request(self):
        self.assertEqual(self.replay(int(self.ok) + 1 + WINDOW), (2, '调用成功，刷新未核实'))

    def test_reset_moved_backwards(self):
        self.assertEqual(self.replay(self.old_reset - 1), (2, '调用成功，刷新未核实'))

    def test_older_window_drifting_by_eleven_seconds(self):
        before = Bucket('Gemini', '5 小时', '未报告', self.old_reset - 300)
        after = Bucket('Gemini', '5 小时', '未报告', before.reset + 11)
        self.assertFalse(confirmed(after, before, self.slot, self.sent, self.ok))

    def test_expired_window_rolling_forward_five_hours(self):
        before = Bucket('Gemini', '5 小时', '未报告', self.slot - 5)
        after = Bucket('Gemini', '5 小时', '未报告', before.reset + WINDOW)
        self.assertTrue(confirmed(after, before, self.slot, self.sent, self.ok))
