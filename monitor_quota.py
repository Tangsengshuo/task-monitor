"""Read account quotas through the installed clients' read-only commands."""
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import monitor_agy_login
from bridge.router import cli_runtime
from bridge.router.quota_profile import isolated_cli


@dataclass(frozen=True)
class Bucket:
    group: str
    window: str
    remaining: str
    reset: float | None = None
    group_id: str = ''
    remaining_percent: float | None = None


def percent(value, maximum=100):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= maximum:
        return '未报告'
    result = 100 * value / maximum
    if 0 < result < 1:
        return '<1%'
    if 99 < result < 100:
        return '>99%'
    return f'{result:.0f}%'


def reset_time(value):
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value).timestamp()
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            return None
        time.localtime(value)  # Validate the timestamp against this Windows runtime.
        return value
    except (OSError, OverflowError, ValueError):
        return None


def codex_rows(data):
    groups = data.get('rateLimitsByLimitId') or {'codex': data.get('rateLimits') or {}}
    rows = []
    for key, group in groups.items():
        label = group.get('limitName') or ('Codex' if key == 'codex' else key)
        for field, fallback in [('primary', '主额度'), ('secondary', '次额度')]:
            bucket = group.get(field)
            if not bucket:
                continue
            minutes = bucket.get('windowDurationMins')
            window = {300: '5 小时', 1440: '每日', 10080: '每周'}.get(minutes)
            used = bucket.get('usedPercent')
            remaining = percent(100 - used) if type(used) in (int, float) else '未报告'
            rows.append(Bucket(label, window or (f'{minutes} 分钟' if minutes else fallback),
                               remaining, reset_time(bucket.get('resetsAt')), key,
                               100 - used if remaining.endswith('%') else None))
        personal = group.get('individualLimit')
        if personal:
            rows.append(Bucket(label, '个人限额', percent(personal.get('remainingPercent')),
                               reset_time(personal.get('resetsAt'))))
        credits = group.get('credits') or {}
        if credits.get('unlimited') or credits.get('balance') is not None:
            rows.append(Bucket(label, '积分', '不限' if credits.get('unlimited') else str(credits['balance'])))
    resets = data.get('rateLimitResetCredits') or {}
    if resets.get('availableCount') is not None:
        rows.append(Bucket('Codex', '重置次数', str(resets['availableCount'])))
    if data.get('ordinaryUsageAllowed') is False:
        rows.insert(0, Bucket('Codex', '常规使用', '受限'))
    return rows


def agy_rows(data):
    rows = []
    for group in data.get('groups', []):
        name = group.get('name') or '反重力'
        name = {'Gemini Models': 'Gemini', 'Claude and GPT models': 'Claude/GPT'}.get(name, name)
        for bucket in group.get('buckets', []):
            window = bucket.get('window')
            window = {'weekly': '每周', '5h': '5 小时'}.get(window, window or bucket.get('name') or '额度')
            amount = bucket.get('remaining_amount')
            remaining = percent(bucket.get('remaining_fraction'), 1)
            if bucket.get('disabled'):
                remaining = '停用'
            elif remaining == '未报告' and type(amount) in (float, int):
                remaining = str(amount)
            reset = reset_time(bucket.get('reset_time'))
            fraction = bucket.get('remaining_fraction')
            raw = 100 * fraction if remaining.endswith('%') else None
            rows.append(Bucket(name, window, remaining, reset, remaining_percent=raw))
    return rows


def executable(name):
    return str(cli_runtime.latest(name).path)


HIDDEN = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def load_codex():
    # Keep stdin open until the reply; closing it after sending cancels in-flight RPCs.
    with subprocess.Popen([executable('codex'), 'app-server'], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=HIDDEN) as proc:
        replies = queue.Queue()

        def read():
            try:
                for line in proc.stdout:
                    try:
                        response = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(response, dict) and response.get('id') in (1, 2):
                        replies.put(response)
            finally:
                replies.put(None)

        def send(method, **fields):
            packet = dict(jsonrpc='2.0', method=method, **fields)
            proc.stdin.write(json.dumps(packet).encode() + b'\n')
            proc.stdin.flush()

        def receive(request_id):
            reply = replies.get(timeout=15)
            if not reply or reply.get('id') != request_id or 'result' not in reply:
                raise ValueError('额度接口未返回数据')
            return reply['result']

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            send('initialize', id=1, params={'clientInfo': {'name': 'quota_monitor', 'version': '1'}})
            receive(1)
            send('initialized')
            send('account/rateLimits/read', id=2, params={})
            return codex_rows(receive(2))
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=1)


class AgyAccessError(RuntimeError):
    """A failed account check must prevent a scheduled send."""


class AgyLoginRequired(AgyAccessError):
    def __init__(self):
        super().__init__('等待反重力 CLI 登录')


class AgyTransientError(AgyAccessError):
    def __init__(self):
        super().__init__('反重力查询暂时失败，后台将重试')


AGY_RETRY_DELAYS = (5, 15, 30, 60)
_agy_query_lock = threading.Lock()


def run_agy_query(args):
    # Usage and credits share a profile. A denial on one query must be visible to
    # the other before it checks login and starts a second CLI.
    with _agy_query_lock:
        if os.name != 'nt':
            return _run_agy_query(args)
        # The scheduler and the UI also share cli.log across processes. A busy
        # profile is retryable, never evidence of a missing login.
        import msvcrt
        try:
            cwd, env = isolated_cli(os.environ)
            with (cwd.parent / 'agy-quota.lock').open('a+b') as lock:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                return _run_agy_query(args, cwd, env)
        except FileNotFoundError:
            raise
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AgyTransientError() from exc


def _run_agy_query(args, cwd=None, env=None):
    if not monitor_agy_login.ready():
        raise AgyLoginRequired()
    log = cwd / monitor_agy_login.CLI_LOG if cwd else None
    before = monitor_agy_login.log_mark(log) if log else None
    # CREATE_NO_WINDOW still gives a Windows console app a usable CONIN$. With
    # no controlling console, agy can silently authenticate but cannot prompt.
    result = subprocess.run([executable('agy'), *args],
                            input=b'', capture_output=True, timeout=25,
                            creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0), env=env, cwd=cwd)
    if not result.returncode and result.stdout:
        if args == ['models'] and any(line.lower().startswith(b'gemini-') for line in result.stdout.splitlines()):
            return result
        try:
            packet = json.loads(result.stdout)
        except ValueError:
            packet = None
        if isinstance(packet, dict) and packet.get('status') == 'SUCCESS':
            return result
    output = (result.stdout + b'\n' + (result.stderr or b'')).lower()
    if b'eligibility check failed' in output and b'not eligible' in output:
        return result  # load_agy reports the specific account or region restriction.
    denied = any(message in output for message in (
        b'authentication required', b'not authenticated', b'please log in to antigravity',
        b'not logged into antigravity'))
    problem = monitor_agy_login.auth_problem(output)
    if log and problem != 'login' and (denied or result.returncode):
        lines, _ = monitor_agy_login.log_tail(log, before)
        problem = monitor_agy_login.refresh_problem(lines) or problem
    if problem == 'retry':
        raise AgyTransientError()
    if denied or problem == 'login':
        try:
            monitor_agy_login.remember_denial()
        except OSError:
            pass  # The CLI log also records this denial.
        raise AgyLoginRequired()
    return result


def load_agy(command):
    result = run_agy_query(['-p', '/' + command, '--output-format', 'json'])
    try:
        packet = json.loads(result.stdout)
    except (ValueError, UnicodeError):
        result.check_returncode()
        raise
    if not isinstance(packet, dict):
        raise ValueError('客户端返回的额度格式无效')
    detail = str(packet.get('error') or '').casefold()
    if 'eligibility check failed' in detail and 'not eligible' in detail:
        reason = '当前地区不受支持' if 'not currently available in your location' in detail else '当前账号不具备使用资格'
        raise AgyAccessError('Antigravity 拒绝访问：' + reason)
    result.check_returncode()
    reply = packet.get('command') or {}
    if packet.get('status') != 'SUCCESS' or reply.get('name') != command:
        raise ValueError('客户端未返回额度')
    data = reply.get('data') or {}
    if command == 'usage':
        return agy_rows(data)
    balance = data.get('remaining_credits')
    return [] if balance is None else [Bucket('反重力', 'AI 积分', str(balance))]


def load_dsh():
    from opencode_subscription import fetch_usage
    windows = fetch_usage()
    rows = []
    for key, label in (('rolling', '5 小时'), ('weekly', '每周'), ('monthly', '每月')):
        window = windows.get(key) or {}
        used = window.get('percent')
        if type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        reset = window.get('resetsAt')
        remaining = 100 - used
        rows.append(Bucket('DSH', label, percent(remaining),
                           reset_time(reset),
                           remaining_percent=remaining))
    if not rows:
        raise ValueError('Go 账户未报告额度')
    return rows

def recent_codex_quota(home=None, now=None):
    """Return a dated local sample after a failed live query, without scanning whole logs."""
    home = Path(home or os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    now = time.time() if now is None else now
    floor = now - 48 * 3600
    try:
        # The rollout does not identify the account. Discard records predating the login file.
        floor = max(floor, (home/'auth.json').stat().st_mtime)
    except OSError:
        return [], None
    today = datetime.fromtimestamp(now)
    paths = []
    for days in range(3):
        folder = home/'sessions'/(today-timedelta(days=days)).strftime('%Y/%m/%d')
        for path in folder.glob('rollout-*.jsonl'):
            try:
                paths.append((path.stat().st_mtime, path))
            except OSError:
                continue
    best, latest = [], None
    for mtime, path in sorted(paths, reverse=True)[:10]:
        if mtime < floor:
            continue
        try:
            with path.open('rb') as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size-131072))
                lines = stream.read().splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if b'"rate_limits"' not in line:
                continue
            try:
                event = json.loads(line)
                if event.get('type') != 'event_msg':
                    continue
                payload = event['payload']
                if payload.get('type') != 'token_count':
                    continue
                group = payload['rate_limits']
                if not isinstance(group, dict) or group.get('limit_id') not in (None, 'codex'):
                    continue
                stamp = reset_time(event['timestamp'])
                if not stamp or not floor <= stamp <= now or (latest and stamp <= latest):
                    continue
                windows = {}
                for field in ('primary', 'secondary'):
                    bucket = group.get(field)
                    if not isinstance(bucket, dict):
                        continue
                    minutes, used = bucket.get('window_minutes'), bucket.get('used_percent')
                    if type(minutes) is int and minutes > 0 and type(used) in (float, int) and 0 <= used <= 100:
                        windows[field] = dict(windowDurationMins=minutes, usedPercent=used, resetsAt=bucket.get('resets_at'))
                rows = codex_rows({'rateLimits': windows})
                if rows:
                    best, latest = rows, stamp
            except (TypeError, KeyError, ValueError, AttributeError):
                continue
    return best, latest


def default_readers():
    from opencode_subscription import dsh_home

    readers = {'Codex': (60, load_codex)}
    if dsh_home() is not None:
        readers['DSH'] = (60, load_dsh)
    if os.environ.get('AGENT_MONITOR_AGY_QUOTA', '1') == '1':
        readers['反重力'] = (60, lambda: load_agy('usage'))
        readers['反重力积分'] = (300, lambda: load_agy('credits'))
    return readers


class QuotaFeed:
    """Each source has one in-flight request; UI calls tick and reads the last samples."""
    def __init__(self, readers=None):
        self.readers = default_readers() if readers is None else readers
        self.inbox = queue.Queue()
        self.pending = set()
        self.started = {}
        self.samples = {}
        self.origins = {}
        self.retries = {}

    def _read(self, source, read):
        retry = False
        try:
            rows, error = read(), ''
        except FileNotFoundError:
            rows, error = [], '未找到客户端'
        except (queue.Empty, subprocess.TimeoutExpired):
            rows, error = [], '查询超时'
        except AgyAccessError as exc:
            rows, error = [], str(exc)
            retry = isinstance(exc, AgyTransientError)
        except Exception:
            rows, error = [], '读取失败'
        stamp = time.time()
        origin = '实时查询'
        if error and source == 'Codex' and read is load_codex:
            try:
                rows, stamp = recent_codex_quota()
            except (ValueError, OSError):
                rows, stamp = [], None
            origin = '本地会话记录'
        self.inbox.put((source, rows, error, stamp, origin, retry))

    def tick(self, force=False):
        changed = False
        while True:
            try:
                source, rows, error, stamp, *meta = self.inbox.get_nowait()
                origin = meta[0] if meta else '实时查询'
            except queue.Empty:
                break
            self.pending.discard(source)
            if len(meta) > 1 and meta[1]:
                attempt = self.retries.get(source, (0, 0))[0]
                delay = AGY_RETRY_DELAYS[min(attempt, len(AGY_RETRY_DELAYS) - 1)]
                self.retries[source] = attempt + 1, time.monotonic() + delay
            else:
                self.retries.pop(source, None)
            if error:
                old_rows, old_stamp, _ = self.samples.get(source, ([], None, ''))
                if not rows or (old_stamp is not None and (stamp is None or old_stamp >= stamp)):
                    rows, stamp = old_rows, old_stamp
                    origin = self.origins.get(source, '')
            self.origins[source] = origin
            self.samples[source] = rows, stamp, error
            changed = True
        now = time.monotonic()
        for source, (interval, read) in self.readers.items():
            cooldown = 10 if force else interval
            due = self.started.get(source, -math.inf) + cooldown
            if source in self.retries:
                retry_at = self.retries[source][1]
                due = min(due, retry_at) if force else retry_at
            if source not in self.pending and now >= due:
                self.started[source] = now
                self.pending.add(source)
                threading.Thread(target=self._read, args=(source, read), daemon=True).start()
        return changed
