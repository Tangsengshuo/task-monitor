"""Run the Gemini 5-hour quota check for the current Beijing time slot."""

__author__ = 'Task Monitor contributors'

import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import tomllib
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from monitor_quota import (AGY_RETRY_DELAYS, AgyAccessError, AgyLoginRequired, AgyTransientError,
                           executable, load_agy, run_agy_query)


BEIJING = timezone(timedelta(hours=8))
WINDOW = 5 * 3600
MARGIN = 5
CLI_TIMEOUT = 300  # Allow the configured provider to fall back after a network timeout.
MODEL_RETRY_DELAYS = AGY_RETRY_DELAYS
UNSENT = ('窗口已开启', '服务拒绝，未投递', '模型未就绪，未投递', '临时错误，未投递', '等待登录，未投递')
DATA = Path(os.environ['LOCALAPPDATA']) / 'AntigravityQuotaTrigger'


def stamp(seconds):
    return datetime.fromtimestamp(seconds, BEIJING).isoformat(timespec='seconds')


def slot_bounds(now):
    day = datetime.fromtimestamp(now, BEIJING).replace(minute=0, second=0, microsecond=0)
    slots = [(day + timedelta(days=offset)).replace(hour=hour).timestamp()
             for offset in (-1, 0, 1) for hour in (8, 13, 18, 23)]
    return max(t for t in slots if t <= now), min(t for t in slots if t > now)


def quota():
    rows = load_agy('usage')
    return next(row for row in rows if row.group == 'Gemini' and row.window == '5 小时')


def snapshot():
    try:
        return quota()
    except AgyAccessError:
        raise
    except Exception as exc:
        print('额度读取失败', type(exc).__name__, flush=True)
        return None


def bridge_config():
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    cfg = tomllib.loads((home / 'config.toml').read_text(encoding='utf-8-sig'))
    server = cfg['mcp_servers']['agent-bridge']
    if not server.get('enabled', True):
        raise RuntimeError('agent-bridge 已停用')
    expected = Path(__file__).resolve().parent / "bridge/router/router.py"
    if server.get("args") != [str(expected)]:
        raise RuntimeError("额度任务需要当前安装的公开版桥接。")
    if server.get("env", {}).get("AGENT_MONITOR_AGY_QUOTA", os.environ.get("AGENT_MONITOR_AGY_QUOTA", "1")) != "1":
        raise RuntimeError("订阅额度功能已关闭。")
    if server.get("env", {}).get("TASK_MONITOR_AGY_PROVIDER", os.environ.get("TASK_MONITOR_AGY_PROVIDER", "configured")) != "configured":
        raise RuntimeError("订阅额度任务需要 configured 配置，API 请求不会启动订阅额度窗口。")
    return server


class QuotaModelError(RuntimeError):
    pass


def read_models():
    catalog = run_agy_query(['models'])
    catalog.check_returncode()
    models = []
    for line in catalog.stdout.decode('utf-8-sig', errors='replace').splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].lower().startswith('gemini-'):
            models.append((parts[0], parts[1].strip().lower()))
    if not models:
        raise QuotaModelError('列表中没有 Gemini 模型')
    return models


def model_priority(item):
    _, label = item
    family = 2
    if 'lite' in label or 'nano' in label:
        family = 0
    elif 'flash' in label:
        family = 1
    efforts = ('minimal', 'low', 'medium', 'high', 'xhigh')
    effort = next((i for i, name in enumerate(efforts) if label.endswith(f'({name})')), len(efforts))
    return family, effort


def quota_model(*, end=None, now=time.time, sleep=time.sleep):
    for attempt in range(len(MODEL_RETRY_DELAYS) + 1):
        try:
            models = read_models()
            break
        except (OSError, subprocess.SubprocessError, QuotaModelError) as exc:
            if attempt == len(MODEL_RETRY_DELAYS):
                raise QuotaModelError(f'读取反重力模型列表失败：{exc}') from exc
            delay = MODEL_RETRY_DELAYS[attempt]
            if end is not None and now() + delay >= end:
                raise QuotaModelError('当前时段剩余时间不足以重试模型列表') from exc
            print(f'模型列表读取失败，{delay} 秒后重试：{exc}', flush=True)
            sleep(delay)
            if end is not None and now() >= end:
                raise QuotaModelError('重试模型列表前时段已结束') from exc
    requested = os.environ.get('TASK_MONITOR_QUOTA_MODEL', '').strip()
    if requested:
        if any(model == requested for model, _ in models):
            return requested
        raise QuotaModelError(f'指定的 Gemini 模型未列出：{requested}')
    # Keep the CLI order for ties. Orchestrators have separate display names.
    candidates = [(model, label) for model, label in models if label.startswith('gemini ')]
    if not candidates:
        raise QuotaModelError('当前账号的模型列表中没有可用的 Gemini 模型')
    return min(candidates, key=model_priority)[0]


async def bridge(model, check=False):
    server = bridge_config()
    # A CLI upgrade may have moved agy since bridge registration. Use the same
    # resolver as the quota and model queries in this scheduler process.
    env = {**os.environ, **server.get('env', {}), 'TASK_MONITOR_QUOTA_BACKGROUND':'1',
           'AGY_BIN':str(Path(executable('agy')).resolve(strict=True))}
    params = StdioServerParameters(command=server['command'], args=server.get('args', []),
                                   env=env, cwd=server.get('cwd'))
    async with asyncio.timeout(CLI_TIMEOUT + 60), stdio_client(params, errlog=sys.stderr) as streams, ClientSession(*streams) as client:
        await client.initialize()
        if check:
            names = {tool.name for tool in (await client.list_tools()).tools}
            if 'antigravity_agent' not in names:
                raise RuntimeError('缺少 antigravity_agent')
            return
        # CLI background processes on Windows can retain the working directory after a reply.
        work = DATA / 'workspace'
        work.mkdir(parents=True, exist_ok=True)
        result = await client.call_tool('antigravity_agent', {
            'task': '只回复 OK', 'model': model, 'mode': 'reason', 'working_dir': str(work),
            'unbound': True, 'request_id': str(uuid.uuid4()), 'timeout_seconds': CLI_TIMEOUT,
        }, read_timeout_seconds=timedelta(seconds=CLI_TIMEOUT + 30))
    if result.isError:
        detail = ' '.join(part.text for part in result.content if part.type == 'text')
        raise RuntimeError('agent-bridge: ' + (detail.strip()[:1000] or '投递或执行错误'))
    receipt = result.structuredContent or {}
    answer = receipt.get("answer")
    if not (receipt.get("conversation_id") and isinstance(answer, str) and answer.strip() == "OK"):
        raise RuntimeError('未取得可确认的 OK 回执')


def error_detail(exc):
    if isinstance(exc, BaseExceptionGroup):
        return ' / '.join(error_detail(child) for child in exc.exceptions)[:1500]
    return str(exc) or type(exc).__name__


def due_at(slot, row, last_ok):
    reset = row and row.reset
    if reset:
        # Another request may already have opened this slot's window.
        if reset - WINDOW >= slot:
            return slot
        return reset + MARGIN
    return last_ok + WINDOW + MARGIN if last_ok else slot


def confirmed(row, before, slot, sent, received):
    if not row or not row.reset:
        return False
    opened = row.reset - WINDOW
    if before and before.reset:
        if row.reset <= before.reset or opened > received:
            return False
        # An initial estimate can advance during the request, even when the
        # old estimate is still in the future. Reset timestamps are in seconds.
        return int(sent) <= opened or before.reset <= received < row.reset
    # No baseline timestamp. Only credit a window whose start matches this turn.
    return sent - 1 <= opened <= received


def open_db(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / 'history.sqlite', timeout=15, isolation_level=None)
    db.execute('''CREATE TABLE IF NOT EXISTS runs (
        slot REAL PRIMARY KEY, status TEXT, sent REAL, ok REAL, old_reset REAL,
        new_reset REAL, detail TEXT)''')
    return db


def run(db, now=time.time, sleep=time.sleep, read=snapshot, send=None):
    slot, end = slot_bounds(now())
    existing = db.execute('SELECT status, sent FROM runs WHERE slot=?', (slot,)).fetchone()
    # Earlier versions recorded an open window without sending the scheduled request.
    if existing and (existing[1] is not None or existing[0] not in UNSENT):
        print(stamp(slot), existing[0])
        return 0 if existing[0] in ('刷新已核实', '窗口已开启，调用成功') else 2

    def preflight(query=read):
        # Only retry read-only checks. Once claimed, even an ambiguous delivery
        # must never enter this loop again.
        retries = iter(AGY_RETRY_DELAYS)
        last_status = None
        while True:
            try:
                return query()
            except (AgyAccessError, QuotaModelError) as exc:
                delay = None
                if isinstance(exc, AgyTransientError):
                    status = '临时错误，未投递'
                    # A longer outage should not lose the entire slot.
                    delay = next(retries, 300)
                elif isinstance(exc, AgyLoginRequired):
                    status = '等待登录，未投递'
                    delay = 60  # ready() only checks local evidence until sign-in.
                else:
                    status = '模型未就绪，未投递' if isinstance(exc, QuotaModelError) else '服务拒绝，未投递'
                if status != last_status:
                    db.execute('''INSERT INTO runs(slot,status,detail) VALUES(?,?,?)
                                  ON CONFLICT(slot) DO UPDATE SET status=excluded.status, detail=excluded.detail
                                  WHERE runs.sent IS NULL''', (slot, status, str(exc)))
                    last_status = status
                if delay is None or now() + delay >= end:
                    raise
                sleep(delay)
                if now() >= end or db.execute(
                        'SELECT 1 FROM runs WHERE slot=? AND sent IS NOT NULL', (slot,)).fetchone():
                    raise

    before = preflight()
    if before and before.remaining == '停用':
        raise RuntimeError('Gemini 5 小时额度已停用')
    last_ok = db.execute('SELECT max(ok) FROM runs WHERE slot < ?', (slot,)).fetchone()[0]
    due = due_at(slot, before, last_ok)
    if due >= end:
        print('下个时段接管', stamp(due))
        return 0
    if due > now():
        print('预计触发', stamp(due), flush=True)
        sleep(max(0, due - now()))
        if now() >= end:
            print('本时段已结束')
            return 0
        # Another launcher may have claimed the slot while this one slept.
        if db.execute('SELECT 1 FROM runs WHERE slot=? AND sent IS NOT NULL', (slot,)).fetchone():
            return 0
        latest = preflight()
        if latest is not None:
            before = latest
    if before and before.remaining == '停用':
        raise RuntimeError('Gemini 5 小时额度已停用')
    if send is None:
        model = preflight(lambda: quota_model(end=end, now=now, sleep=sleep))
    sent = now()
    if sent >= end:
        print('本时段已结束')
        return 0
    already_open = before and before.reset and slot <= before.reset - WINDOW <= sent < before.reset
    # Commit before dispatch. A second launcher or a crash with an unknown
    # delivery outcome must never cause a second model call for the same slot.
    placeholders = ','.join('?' for _ in UNSENT)
    claim = db.execute(f'''INSERT INTO runs(slot,status,sent,old_reset) VALUES(?,?,?,?)
                       ON CONFLICT(slot) DO UPDATE SET status=excluded.status, sent=excluded.sent,
                           old_reset=excluded.old_reset, detail=NULL
                       WHERE runs.status IN ({placeholders}) AND runs.sent IS NULL''',
                       (slot, '已开始投递', sent, before.reset if before else None, *UNSENT))
    if not claim.rowcount:
        return 0
    try:
        if send is None:
            print('调用模型', model, flush=True)
            asyncio.run(bridge(model))
        else:
            send()
    except Exception as exc:
        ended = now()
        detail = error_detail(exc)
        db.execute('UPDATE runs SET status=?, detail=? WHERE slot=?',
                   ('调用未确认', detail, slot))
        # A missing reply and a newly active quota window can coexist. Only
        # record a new window here if usage and its start time corroborate it.
        for delay in (0, 15):
            sleep(delay)
            try:
                row = read()
            except AgyTransientError:
                continue
            except AgyAccessError as access:
                print(str(access), flush=True)
                break
            if row and row.reset:
                db.execute('UPDATE runs SET new_reset=? WHERE slot=?', (row.reset, slot))
                if (row.remaining_percent is not None and row.remaining_percent < 100
                        and int(sent) <= row.reset - WINDOW <= ended
                        and confirmed(row, before, slot, sent, ended)):
                    db.execute('UPDATE runs SET status=? WHERE slot=?', ('已观测到新额度窗口，调用未确认', slot))
                    print('已观测到新额度窗口，调用未确认', stamp(row.reset), detail, flush=True)
                    return 2
        raise
    received = now()
    db.execute('UPDATE runs SET status=?,ok=? WHERE slot=?', ('调用成功，刷新未核实', received, slot))
    last_reset = None
    for delay in (0, 5, 15, 30):
        sleep(delay)
        try:
            row = read()
        except AgyTransientError:
            continue
        except AgyAccessError as exc:
            db.execute('UPDATE runs SET detail=? WHERE slot=?', (str(exc), slot))
            print(str(exc), flush=True)
            break
        if row and row.reset:
            last_reset = row.reset
            db.execute('UPDATE runs SET new_reset=? WHERE slot=?', (row.reset, slot))
        if confirmed(row, before, slot, sent, received):
            db.execute('UPDATE runs SET status=? WHERE slot=?', ('刷新已核实', slot))
            print('刷新已核实，下次刷新', stamp(row.reset))
            return 0
    if already_open and last_reset == before.reset:
        db.execute('UPDATE runs SET status=? WHERE slot=?', ('窗口已开启，调用成功', slot))
        print('窗口已开启，调用成功，下次刷新', stamp(last_reset))
        return 0
    print('调用成功，刷新未核实')
    return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'check', 'history', 'schedule-enabled'))
    args = parser.parse_args()
    if args.action == 'schedule-enabled':
        try:
            bridge_config()
        except RuntimeError:
            print('0')
        else:
            print('1')
        return 0
    if args.action != 'history':
        for key, value in bridge_config().get('env', {}).items():
            if key.upper() in ('ALL_PROXY', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'AGY_BIN', 'TASK_MONITOR_QUOTA_MODEL'):
                os.environ.setdefault(key, value)
        print(stamp(time.time()), args.action, flush=True)
    if args.action == 'check':
        model = quota_model()
        asyncio.run(bridge(model, check=True))
        row = quota()
        print('桥接已就绪', model, row.remaining, stamp(row.reset) if row.reset else '无刷新时间')
        return 0
    with closing(open_db(DATA)) as db:
        if args.action == 'run':
            return run(db)
        for slot, status, sent, old, new, detail in db.execute(
                'SELECT slot,status,sent,old_reset,new_reset,detail FROM runs ORDER BY slot DESC LIMIT 20'):
            print(stamp(slot), status, '投递', stamp(sent) if sent else '-', '原刷新', stamp(old) if old else '-',
                  '下次刷新', stamp(new) if new else '-', detail or '')
    return 0


if __name__ == '__main__':
    if sys.stdout is None or sys.stderr is None:
        DATA.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = (DATA / 'trigger.log').open('a', encoding='utf-8', buffering=1)
    try:
        sys.exit(main())
    except (AgyAccessError, QuotaModelError) as exc:
        print(str(exc), file=sys.stderr, flush=True)
        sys.exit(3)
