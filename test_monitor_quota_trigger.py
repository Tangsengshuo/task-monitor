"""Exercise quota-window transitions with a synthetic clock."""

__author__ = 'Task Monitor contributors'

from contextlib import closing
from datetime import datetime
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from agy_quota_trigger import BEIJING, WINDOW, QuotaModelError, bridge, confirmed, due_at, open_db, quota_model, run
from monitor_quota import AgyAccessError, AgyLoginRequired, AgyTransientError, Bucket, load_agy


class MorningQuotaTest(unittest.TestCase):
    slot = datetime(2035, 4, 12, 8, tzinfo=BEIJING).timestamp()
    sent = slot + 8.25
    ok = slot + 22.75
    old_reset = slot + WINDOW + 8
    new_reset = old_reset + 11

    def test_full_balance_still_obeys_window_time(self):
        full = Bucket('Gemini', '5 小时', '100%', self.slot + 60, remaining_percent=100)
        self.assertEqual(due_at(self.slot, full, None), self.slot + 65)
        no_reset = Bucket('Gemini', '5 小时', '100%', remaining_percent=100)
        self.assertEqual(due_at(self.slot, no_reset, self.slot - WINDOW + 7), self.slot + 12)

    def test_catalog_retries_only_before_one_dispatch(self):
        row = Bucket('Gemini', '5 小时', '100%', self.slot + WINDOW, remaining_percent=100)
        listing = (b'gemini-test-low\tGemini Test (Low)\n'
                   b'gemini-flash-lite-high\tGemini Flash Lite (High)\n'
                   b'gemini-flash-lite-low\tGemini Flash Lite (Low)\n')
        responses = [subprocess.CompletedProcess([], 1, b''), subprocess.TimeoutExpired('models', 25),
                     subprocess.CompletedProcess([], 0, b''), subprocess.CompletedProcess([], 0, listing)]
        waits = []
        with (TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db,
              patch.dict(os.environ, TASK_MONITOR_QUOTA_MODEL=''),
              patch('agy_quota_trigger.run_agy_query', side_effect=responses) as query,
              patch('agy_quota_trigger.bridge', new_callable=AsyncMock) as dispatch):
            for _ in range(2):
                self.assertEqual(run(db, now=lambda: self.sent, sleep=waits.append, read=lambda: row), 0)
            self.assertEqual(waits[:3], [5, 15, 30])
            self.assertEqual(query.call_count, 4)
            dispatch.assert_awaited_once_with('gemini-flash-lite-low')

    def test_catalog_retries_are_bounded_and_stop_at_slot_end(self):
        with patch('agy_quota_trigger.run_agy_query', side_effect=OSError('offline')) as query:
            waits = []
            with self.assertRaises(QuotaModelError):
                quota_model(sleep=waits.append)
            self.assertEqual(waits, [5, 15, 30, 60])
            self.assertEqual(query.call_count, 5)
            query.reset_mock()
            with self.assertRaises(QuotaModelError):
                quota_model(end=self.sent + 3, now=lambda: self.sent, sleep=waits.append)
            query.assert_called_once()

    def test_login_denial_is_not_a_transient_catalog_error(self):
        with patch('agy_quota_trigger.run_agy_query', side_effect=AgyAccessError('登录失效')) as query:
            with self.assertRaises(AgyAccessError):
                quota_model(sleep=self.fail)
            query.assert_called_once()

    def test_live_catalog_selects_gemini_low_after_flash_retires(self):
        listing = (b'claude-test-low\tClaude Test (Low)\n'
                   b'gemini-orchestrator\tOrchestrator (Test)\n'
                   b'gemini-test-high\tGemini Test (High)\n'
                   b'gemini-test-low\tGemini Test (Low)\n')
        result = subprocess.CompletedProcess([], 0, listing)
        with patch('agy_quota_trigger.run_agy_query', return_value=result) as query, patch.dict(os.environ, TASK_MONITOR_QUOTA_MODEL=''):
            self.assertEqual(quota_model(), 'gemini-test-low')
            query.assert_called_once_with(['models'])
            result.stdout += b'gemini-flash-low\tGemini Flash (Low)\n'
            self.assertEqual(quota_model(), 'gemini-flash-low')
            os.environ['TASK_MONITOR_QUOTA_MODEL'] = 'gemini-test-high'
            self.assertEqual(quota_model(), 'gemini-test-high')
            os.environ['TASK_MONITOR_QUOTA_MODEL'] = 'gemini-retired'
            with self.assertRaisesRegex(QuotaModelError, 'gemini-retired'):
                quota_model()

    def test_catalog_failure_before_dispatch_leaves_slot_retryable(self):
        row = Bucket('Gemini', '5 小时', '90%', self.slot + WINDOW)
        with (TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db,
              patch('agy_quota_trigger.quota_model', side_effect=[QuotaModelError('catalog unavailable'), 'gemini-test-low']),
              patch('agy_quota_trigger.bridge', new_callable=AsyncMock) as dispatch):
            for expected in (None, 0, 0):
                if expected is None:
                    with self.assertRaises(QuotaModelError):
                        run(db, now=lambda:self.sent, sleep=lambda _: None, read=lambda:row)
                    self.assertEqual(db.execute('SELECT sent,status FROM runs').fetchone(), (None, '模型未就绪，未投递'))
                    dispatch.assert_not_called()
                else:
                    self.assertEqual(run(db, now=lambda:self.sent, sleep=lambda _: None, read=lambda:row), expected)
            dispatch.assert_awaited_once_with('gemini-test-low')

    def test_background_reads_do_not_offer_interactive_login(self):
        denied = subprocess.CompletedProcess([], 1, b'', b"Error: authentication required. Run 'agy' to log in.")
        with patch('monitor_agy_login.ready',return_value=True), patch('monitor_agy_login.remember_denial'), patch('monitor_quota.executable', return_value='agy'), patch('monitor_quota.subprocess.run', return_value=denied) as call:
            for command in ('usage','credits'):
                with self.assertRaisesRegex(AgyAccessError, '等待反重力 CLI 登录'):
                    load_agy(command)
                self.assertEqual(call.call_args.kwargs['creationflags'], getattr(subprocess,'DETACHED_PROCESS',0))
                self.assertEqual(call.call_args.kwargs['input'], b'')

    def test_logged_out_json_stops_following_credit_probe_even_on_zero_exit(self):
        denied = subprocess.CompletedProcess([], 0, b'{"status":"ERROR","error":"Not authenticated"}')
        with (TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp),
              patch('monitor_agy_login.ready', side_effect=[True, False]),
              patch('monitor_agy_login.remember_denial') as remember,
              patch('monitor_quota.executable', return_value='agy'),
              patch('monitor_quota.subprocess.run', return_value=denied) as launch):
            for command in ('usage', 'credits'):
                with self.assertRaisesRegex(AgyAccessError, '等待反重力 CLI 登录'):
                    load_agy(command)
            remember.assert_called_once()
            launch.assert_called_once()

    def test_expired_slot_waking_from_sleep_does_not_launch_more_commands(self):
        times = iter([self.slot, self.slot, self.slot, self.slot + WINDOW + 60])
        read = Mock(return_value=Bucket('Gemini', '5 小时', '90%', self.slot+60))
        with (TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db,
              patch('agy_quota_trigger.quota_model') as catalog):
            self.assertEqual(run(db, now=lambda: next(times), sleep=lambda _: None, read=read), 0)
            read.assert_called_once()
            catalog.assert_not_called()
            self.assertIsNone(db.execute('SELECT slot FROM runs').fetchone())

    @unittest.skipUnless(os.name == 'nt', 'Windows quota profile')
    def test_quota_reads_use_a_private_home_and_workspace(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp,
                ANTIGRAVITY_GEMINI_DIR='shared', ANTIGRAVITY_CONFIG_REL_DIR='shared',
                ANTIGRAVITY_APP_DATA_DIR='shared'), patch('monitor_agy_login.ready', return_value=True), \
                patch('monitor_quota.executable', return_value='agy'), \
                patch('monitor_quota.subprocess.run') as launch:
            for command in ('usage', 'credits'):
                reply = ('{"status":"SUCCESS","command":{"name":"%s","data":{}}}' % command).encode()
                launch.return_value = subprocess.CompletedProcess([], 0, reply, b'')
                load_agy(command)
                options = launch.call_args.kwargs
                profile = Path(tmp) / 'TaskMonitor' / 'quota-cli'
                self.assertTrue(profile.is_dir())
                self.assertEqual(options['cwd'], profile)
                env = options['env']
                self.assertEqual((env['HOME'], env['USERPROFILE']), (str(profile), str(profile)))
                self.assertEqual(env['AGY_CLI_DISABLE_AUTO_UPDATE'], 'true')
                for key in ('ANTIGRAVITY_GEMINI_DIR', 'ANTIGRAVITY_CONFIG_REL_DIR', 'ANTIGRAVITY_APP_DATA_DIR'):
                    self.assertNotIn(key, env)
                    self.assertEqual(os.environ[key], 'shared')

    def test_explicit_region_denial_is_preserved_from_nonzero_cli_exit(self):
        result = subprocess.CompletedProcess([], 1, stdout=b'{"status":"ERROR","error":"Eligibility check failed: '
            b'Your current account is not eligible for Antigravity, because it is not currently available in your location."}')
        with patch('monitor_agy_login.ready',return_value=True), patch('monitor_quota.executable', return_value='agy'), patch('monitor_quota.subprocess.run', return_value=result):
            with self.assertRaisesRegex(AgyAccessError, '当前地区不受支持'):
                load_agy('usage')

    def test_unsent_denial_can_recover_without_repeating_a_sent_request(self):
        now = lambda: self.sent
        before = Bucket('Gemini', '5 小时', '90%', self.slot + WINDOW, remaining_percent=90)
        unavailable = Mock(side_effect=AgyAccessError('地区不可用'))
        send = Mock()
        with TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db:
            with self.assertRaises(AgyAccessError):
                run(db, now=now, read=unavailable, send=send)
            send.assert_not_called()
            self.assertEqual(db.execute('SELECT status,sent,detail FROM runs').fetchone(),
                             ('服务拒绝，未投递', None, '地区不可用'))
            for _ in range(2):
                self.assertEqual(run(db, now=now, sleep=lambda _: None, read=lambda: before, send=send), 0)
            send.assert_called_once()
            self.assertIsNone(db.execute('SELECT detail FROM runs').fetchone()[0])

    def test_background_retry_and_login_wait_never_repeat_dispatch(self):
        row = Bucket('Gemini', '5 小时', '90%', self.slot + WINDOW, remaining_percent=90)
        after = Bucket('Gemini', '5 小时', '89%', int(self.sent + 80) + WINDOW, remaining_percent=89)
        read = Mock(side_effect=[AgyTransientError(), AgyTransientError(), AgyLoginRequired(),
                                 row, AgyTransientError(), after])
        send = Mock()
        waits = []
        with TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db:
            for _ in range(2):
                self.assertEqual(run(db, now=lambda: self.sent + sum(waits), sleep=waits.append,
                                     read=read, send=send), 0)
            self.assertEqual(waits, [5, 15, 60, 0, 5])
            self.assertEqual(db.execute('SELECT status,detail FROM runs').fetchone(),
                             ('刷新已核实', None))
        send.assert_called_once()

    def test_transient_auth_never_falls_through_to_unchecked_send(self):
        waits = []
        send = Mock()
        with (TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db,
              patch('agy_quota_trigger.quota', side_effect=AgyTransientError()) as check):
            with self.assertRaises(AgyTransientError):
                run(db, now=lambda: self.slot + WINDOW - 420 + sum(waits), sleep=waits.append, send=send)
            self.assertEqual(waits, [5, 15, 30, 60, 300])
            self.assertEqual(check.call_count, 6)
            self.assertEqual(db.execute('SELECT status,sent FROM runs').fetchone(), ('临时错误，未投递', None))
        send.assert_not_called()

    def test_no_probe_after_retry_crosses_slot_or_another_worker_sends(self):
        for expired in (True, False):
            with self.subTest(expired=expired), TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db:
                read = Mock(side_effect=AgyTransientError())
                send = Mock()
                times = iter([self.sent, self.sent, self.slot + WINDOW if expired else self.sent + 5])
                def wake(delay):
                    if not expired:
                        db.execute('UPDATE runs SET status=?,sent=?', ('已开始投递', self.sent))
                with self.assertRaises(AgyTransientError):
                    run(db, now=lambda: next(times), sleep=wake, read=read, send=send)
                read.assert_called_once()
                send.assert_not_called()

    def test_model_lookup_recovers_after_long_outage_without_replaying_send(self):
        waits = []
        row = Bucket('Gemini', '5 小时', '90%', self.slot + WINDOW, remaining_percent=90)
        listing = subprocess.CompletedProcess([], 0, b'gemini-test-low\tGemini Test (Low)\n')
        responses = [AgyTransientError()] * 6 + [listing]
        with (TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db,
              patch.dict(os.environ, TASK_MONITOR_QUOTA_MODEL=''),
              patch('agy_quota_trigger.run_agy_query', side_effect=responses) as query,
              patch('agy_quota_trigger.bridge', new_callable=AsyncMock) as dispatch):
            for _ in range(2):
                self.assertEqual(run(db, now=lambda: self.sent + sum(waits), sleep=waits.append,
                                     read=lambda: row), 0)
            self.assertEqual(waits[:6], [5, 15, 30, 60, 300, 300])
            self.assertEqual(query.call_count, 7)
            dispatch.assert_awaited_once_with('gemini-test-low')

    @unittest.skipUnless(os.name == 'nt','Windows quota background checks')
    def test_no_cli_until_a_new_login_is_observed(self):
        import monitor_agy_login
        with TemporaryDirectory() as tmp, patch('monitor_agy_login.state_path',return_value=Path(tmp)/'state'), \
                patch('monitor_agy_login.credential_time',return_value=0) as credential, \
                patch('monitor_agy_login.log_event',return_value=-100) as event, \
                patch('monitor_quota.subprocess.run') as launch:
            for command in ('usage','credits'):
                with self.assertRaises(AgyAccessError):
                    load_agy(command)
            event.return_value=0  # New CLI log, but login still in progress.
            self.assertFalse(monitor_agy_login.ready())
            credential.return_value=80  # Unchanged stale credential.
            self.assertFalse(monitor_agy_login.ready())
            launch.assert_not_called()
            credential.return_value=110
            self.assertTrue(monitor_agy_login.ready())
            event.return_value=-120
            self.assertFalse(monitor_agy_login.ready())
            event.return_value=130
            self.assertTrue(monitor_agy_login.ready())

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

    def test_missing_reply_checks_quota_and_keeps_delivery_error(self):
        before = Bucket('Gemini', '5 小时', '100%', self.old_reset, remaining_percent=100)
        for fraction, reset, expected in (
                (98, self.new_reset, '已观测到新额度窗口，调用未确认'),
                (100, self.new_reset, '调用未确认'),
                (98, self.old_reset, '调用未确认'),
                (98, int(self.ok) + WINDOW + 1, '调用未确认')):
            with self.subTest(fraction=fraction, reset=reset), TemporaryDirectory() as tmp, closing(open_db(Path(tmp))) as db:
                after = Bucket('Gemini', '5 小时', str(fraction) + '%', reset, remaining_percent=fraction)
                read = Mock(side_effect=[before, None, after])
                send = Mock(side_effect=ExceptionGroup('transport', [TimeoutError('CLI deadline')]))
                times = iter([self.slot, self.sent, self.sent, self.ok])
                clock = lambda: next(times, self.ok + 60)
                if expected == '调用未确认':
                    with self.assertRaises(ExceptionGroup):
                        run(db, now=clock, sleep=lambda _: None, read=read, send=send)
                else:
                    self.assertEqual(run(db, now=clock, sleep=lambda _: None, read=read, send=send), 2)
                record = db.execute('SELECT status,ok,new_reset,detail FROM runs').fetchone()
                self.assertEqual(record, (expected, None, reset, 'CLI deadline'))
                self.assertEqual(run(db, now=clock, read=read, send=send), 2)
                send.assert_called_once_with()


class BridgeDeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_provider_can_return_one_receipt(self):
        session = AsyncMock()
        async def delayed_receipt(name, args, read_timeout_seconds):
            self.assertEqual(name, 'antigravity_agent')
            self.assertGreater(args['timeout_seconds'], 105)
            self.assertGreater(read_timeout_seconds.total_seconds(), args['timeout_seconds'])
            return SimpleNamespace(isError=False, structuredContent={'conversation_id':'test', 'answer':'OK'})
        session.call_tool.side_effect = delayed_receipt
        streams = MagicMock()
        streams.__aenter__.return_value = (None, None)
        context = MagicMock()
        context.__aenter__.return_value = session
        with (TemporaryDirectory() as tmp, patch('agy_quota_trigger.DATA', Path(tmp)),
              patch.dict(os.environ, AGY_BIN=str(Path(tmp)/'obsolete'/'agy.exe'), PATH=tmp),
              patch('monitor_quota.cli_runtime.candidates', side_effect=lambda name: [
                  (Path(tmp)/'obsolete'/'agy.exe', 'env'), (Path(tmp)/'agy.exe', 'PATH')]),
              patch('monitor_quota.cli_runtime.version', return_value='1.5.30'),
              patch('agy_quota_trigger.bridge_config', return_value={'command':'fixture','env':{'AGY_BIN':os.environ['AGY_BIN']}}),
              patch('agy_quota_trigger.stdio_client', return_value=streams) as connect,
              patch('agy_quota_trigger.ClientSession', return_value=context)):
            current = Path(tmp) / ('agy.exe' if os.name == 'nt' else 'agy')
            current.touch()
            current.chmod(0o755)
            await bridge('gemini-test-low')
            self.assertEqual(Path(connect.call_args.args[0].env['AGY_BIN']), current.resolve())
            self.assertEqual(session.call_tool.await_args.args[1]['working_dir'], str(Path(tmp) / 'workspace'))
            self.assertTrue((Path(tmp) / 'workspace').is_dir())
        session.call_tool.assert_awaited_once()
