"""Replay background quota probes without accessing an account or launching agy."""
from datetime import datetime
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

import monitor_agy_login as login
import monitor_quota as quota


def failure(reason):
    stamp = datetime.now().strftime('%m%d %H:%M:%S.%f')
    return (f'I{stamp} 1 printmode.go:430] Print mode: not authenticated, trying silent auth\n'
            f'W{stamp} 2 browser.go:404] token refresh failed: oauth2: "{reason}"\n'
            f'I{stamp} 2 keyring.go:73] keyringAuth: saved token invalid: oauth2: "{reason}"\n'
            f'I{stamp} 1 printmode.go:436] Print mode: silent auth failed\n').encode()


@unittest.skipUnless(os.name == 'nt', 'Windows background login')
class BackgroundLoginTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(home)))
        self.enterContext(patch.object(Path, 'home', return_value=home))
        self.credential = self.enterContext(patch.object(login, 'credential_time', return_value=100))
        self.enterContext(patch.object(quota, 'executable', return_value='agy'))
        self.launch = self.enterContext(patch.object(subprocess, 'run'))
        self.log = home / 'TaskMonitor/quota-cli/.gemini/antigravity-cli/cli.log'
        self.log.parent.mkdir(parents=True)
        self.denied = subprocess.CompletedProcess([], 1, b'', b'Error: authentication required')
        self.success = subprocess.CompletedProcess([], 0, b'{"status":"SUCCESS","command":{"name":"usage"}}')

    def test_refresh_failure_does_not_block_next_probe(self):
        def fail(*args, **kwargs):
            self.log.write_bytes(failure('internal_failure'))
            return self.denied
        self.launch.side_effect = fail
        with self.assertRaisesRegex(quota.AgyAccessError, '重试'):
            quota.load_agy('usage')
        self.assertTrue(login.ready())
        self.launch.side_effect = None
        self.launch.return_value = self.success
        quota.load_agy('usage')
        self.assertEqual(self.launch.call_count, 2)

    def test_stale_error_cannot_override_logout_and_new_login(self):
        self.log.write_bytes(failure('internal_failure'))
        self.launch.return_value = self.denied
        for command in ('usage', 'credits'):
            with self.assertRaisesRegex(quota.AgyAccessError, '等待反重力 CLI 登录'):
                quota.load_agy(command)
        self.assertEqual(self.launch.call_count, 1)
        self.credential.return_value = time.time() + 1
        self.launch.return_value = self.success
        quota.load_agy('usage')
        self.assertEqual(self.launch.call_count, 2)

    def test_missing_credential_overrides_cached_success(self):
        self.assertTrue(login.ready())
        self.credential.return_value = 0
        for _ in range(2):
            with self.assertRaises(quota.AgyLoginRequired):
                quota.load_agy('usage')
        self.launch.assert_not_called()

    def test_revoked_refresh_is_definitive_even_with_network_noise(self):
        def revoke(*args, **kwargs):
            with self.log.open('ab') as stream:
                stream.write(failure('invalid_grant') + b'plugin.go:12] unrelated timeout\n')
            return self.denied
        self.log.write_bytes(failure('internal_failure'))
        self.launch.side_effect = revoke
        with self.assertRaises(quota.AgyLoginRequired):
            quota.load_agy('usage')
        self.assertFalse(login.ready())

    def test_legacy_denial_only_released_for_corresponding_refresh_failure(self):
        state = login.state_path()
        self.log.write_bytes(failure('internal_failure'))
        state.write_text(str(-time.time() - 60))
        self.assertFalse(login.ready())
        state.write_text(str(-time.time()))
        self.assertTrue(login.ready())
        self.assertTrue(login.ready())

    def test_default_log_only_blocks_on_real_denial(self):
        log = Path.home() / login.CLI_LOG
        log.parent.mkdir(parents=True)
        log.write_bytes(failure('temporarily_unavailable'))
        self.assertTrue(login.ready())
        log.write_bytes(failure('invalid_grant'))
        self.assertFalse(login.ready())

    def test_rotated_and_appended_logs_only_use_current_diagnostics(self):
        old = failure('invalid_grant')
        self.log.write_bytes(old)
        mark = login.log_mark(self.log)
        with self.log.open('ab') as stream:
            stream.write(b'plugin.go:20] unrelated deadline exceeded\n')
        lines, _ = login.log_tail(self.log, mark)
        self.assertEqual(len(lines), 1)
        self.assertIsNone(login.refresh_problem(lines))
        mark = login.log_mark(self.log)
        other = self.log.with_suffix('.other')
        other.write_bytes(failure('server_error') + b'\n' * 512)
        other.replace(self.log)
        lines, _ = login.log_tail(self.log, mark)
        self.assertEqual(login.refresh_problem(lines), 'retry')

    def test_network_errors_are_retryable_but_success_wins_over_stderr(self):
        self.success.stderr = b'not authenticated, trying silent auth'
        self.launch.side_effect = [
            subprocess.TimeoutExpired('agy', 25),
            subprocess.CompletedProcess([], 1, b'', b'authentication required: dial tcp: i/o timeout'),
            subprocess.CompletedProcess([], 0, b'{"status":"ERROR","error":"HTTP 503"}'),
            self.success]
        for _ in range(3):
            with self.assertRaises(quota.AgyTransientError):
                quota.load_agy('usage')
        quota.load_agy('usage')
        self.assertTrue(login.ready())

    def test_busy_profile_does_not_launch_a_second_probe(self):
        import msvcrt
        with (login.state_path().parent / 'agy-quota.lock').open('a+b') as lock:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            with self.assertRaises(quota.AgyTransientError):
                quota.load_agy('usage')
        self.launch.assert_not_called()

    def test_model_list_auth_error_does_not_launch_following_probe(self):
        self.launch.return_value = subprocess.CompletedProcess([], 0, b'Not authenticated')
        with self.assertRaises(quota.AgyLoginRequired):
            quota.run_agy_query(['models'])
        with self.assertRaises(quota.AgyLoginRequired):
            quota.load_agy('usage')
        self.assertEqual(self.launch.call_count, 1)


class BackgroundRetryTest(unittest.TestCase):
    def test_feed_keeps_samples_backs_off_and_resumes_normal_schedule(self):
        source = '反重力积分'
        read = Mock(side_effect=[quota.AgyTransientError()] * 5 + [['new']])
        feed = quota.QuotaFeed({source: (300, read)})
        feed.samples[source] = ['old'], 100, ''
        with (patch('monitor_quota.time.monotonic') as now,
              patch('monitor_quota.threading.Thread') as thread):
            now.return_value = 0
            feed.tick()
            for attempt, due in enumerate((5, 20, 50, 110, 170), start=1):
                feed._read(source, read)
                self.assertTrue(feed.tick())
                self.assertEqual(feed.samples[source][:2], (['old'], 100))
                self.assertIn('重试', feed.samples[source][2])
                now.return_value = due - 0.1
                feed.tick()
                self.assertEqual(thread.call_count, attempt)
                now.return_value = due
                feed.tick()
                self.assertEqual(thread.call_count, attempt + 1)
            feed._read(source, read)
            feed.tick()
            self.assertEqual(feed.samples[source][0], ['new'])
            self.assertEqual(feed.samples[source][2], '')
            now.return_value += 60
            feed.tick()
            self.assertEqual(thread.call_count, 6)
