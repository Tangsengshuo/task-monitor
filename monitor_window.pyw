#!/usr/bin/env pythonw
# -*- coding: utf-8 -*-
"""
monitor_window.pyw
==================

Agent 控制 · 双向任务监视器与会话绑定管理。

启动方式（Windows，无控制台）::

    pythonw monitor_window.pyw            # 真实后端（monitor_backend.Monitor）
    pythonw monitor_window.pyw --mock     # 内存模拟数据，仅用于界面自测
    python monitor_window.pyw --debug     # 有控制台时可看到诊断输出

设计约束
----------------------------------------------------------------------
* 后端接口：``monitor_backend.Monitor()``，``snapshot()`` 返回 ``list[dict]``，
  新到旧排序；字段 ``id, direction, title, prompt, requested_model,
  reported_model, status, activity, result`` 均为字符串，
  ``started, updated`` 为 Unix seconds 浮点数，``events`` 为
  ``list[{time: Unix seconds, text: str}]``。
* ``Monitor()`` 构造与 ``snapshot()`` 调用都可能耗时，因此全部放在
  **单一后台线程**里串行执行；界面线程只读结果队列，绝不直接调用后端。
* 状态文案由后端给出（已派出 / 执行中 / 已返回发起端 / 失败 / 已取消 /
  已超时 / 状态待确认 …），本窗只负责显示，不推断、不改写状态语义。
* 派单历史只读。绑定页经用户确认后调用已注册的桥接服务调整后续路由。

托盘使用 pystray 和 Pillow；安装依赖及其版本见 requirements.txt。
"""

from __future__ import annotations

import math
import os
import queue
import subprocess
import sys
import sqlite3
import threading
import time
import traceback
import uuid
from collections import Counter
from functools import lru_cache
from pathlib import Path, PureWindowsPath

import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk, simpledialog
from monitor_quota import QuotaFeed
from monitor_bindings import BindingPage, group_titles
from monitor_meow import ReplyStore
from monitor_meow_page import ReplyPage
from monitor_result_view import ResultView
from monitor_timeline import TimelineView
from monitor_glass import apply_glass
from monitor_placement import DesktopPlacement, normalize_layout, work_area
from monitor_widgets import (TaskCards, QuotaStrip, SplitFrame, fit_text, wrap_two_lines, _mix,
                             UI_BG, UI_CARD, UI_STRIPE, UI_LINE, UI_RULE, UI_MUTED, UI_SELECT,
                             UI_TEAL, UI_VIOLET, UI_SUBTLE, COLOR_NORMAL, COLOR_WARN, COLOR_BAD,
                             task_status_text)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

APP_TITLE = 'Codex ↔ Gemini 任务监视器'
APP_ID = 'TaskMonitor.IndependentBridge'
APP_ICON = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'monitor.ico')
BACKEND_MODULE = 'monitor_backend'
BACKEND_CLASS = 'Monitor'

DEFAULT_WIDTH = 600
DEFAULT_HEIGHT = 640
MIN_WIDTH = 420
MIN_HEIGHT = 300
EDGE_MARGIN = 20
TOP_MARGIN = 72
DEFAULT_INTERVAL_S = 2.0
DEFAULT_SASH = 150            # 96 DPI 下的列表高度；实际按行高/缩放重新计算
VISIBLE_ROWS = 4              # 默认布局至少同时露出的任务行数

# 布局：窄屏=上卡片/下详情（默认，兼容旧配置）；宽屏=左卡片/右详情
WIDE_LIST_WIDTH = 340         # 宽屏卡片栏宽度（单列）
WIDE_LIST_MIN = 260           # 宽屏卡片栏可拖到的最小宽度
WIDE_DETAIL_MIN = 300         # 宽屏详情栏最小宽度
WIDE_MIN_WIDTH = 760          # 从很窄的窗口切到宽屏时至少扩到的宽度
GLASS_LABEL = '深色磨砂'

STUCK_SECONDS = 12.0          # 单次请求超过该时长即提示“无响应”（界面仍可用）
MAX_REBUILDS = 5              # 允许的重连次数上限，防止线程无限增长
MAX_TEXT_CHARS = 200_000      # 单个文本区最多渲染字符数，避免超大内容卡死界面

# 状态 -> 显示样式（仅用于配色；不改变、不推断状态语义）
STATUS_STYLES = (
    ('验收通过', 'good'), ('需接管', 'bad'), ('需返工', 'bad'),
    ('待验收', 'waiting'), ('已接管', 'muted'),
    ('失败', 'bad'),
    ('超时', 'timeout'),
    ('错误', 'bad'),
    ('已修改文件', 'muted'),
    ('发起端已答复', 'good'),
    ('执行端已回复', 'good'),
    ('已返回', 'good'),
    ('已完成', 'good'),
    ('成功', 'good'),
    ('执行中', 'active'),
    ('运行中', 'active'),
    ('已派出', 'dispatched'),
    ('已排队', 'dispatched'),
    ('等待回传', 'waiting'),
    ('等待回执', 'waiting'),
    ('回执待核对', 'unknown'),
    ('待确认', 'unknown'),
    ('未知', 'unknown'),
    ('已取消', 'muted'),
    ('已由后续轮次接续', 'muted'),
    ('已撤回', 'muted'),
    ('已中止', 'muted'),
)

COLOR_GOOD = UI_VIOLET
COLOR_MUTED = '#93a6b9'
COLOR_HINT = COLOR_MUTED

_DEBUG = False


def _log(msg: str) -> None:
    """pythonw 下 stdout/stderr 可能为 None，输出必须容错。"""
    if not _DEBUG:
        return
    try:
        stream = sys.stderr or sys.stdout
        if stream is not None:
            stream.write('[monitor] %s\n' % msg)
            stream.flush()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 数据规范化（只按契约解释，不臆测、不补造）
# ---------------------------------------------------------------------------

class TaskRecord:
    """一条任务记录；字段全部按后端契约规范化。"""

    __slots__ = (
        'id', 'direction', 'title', 'prompt', 'requested_model',
        'reported_model', 'status', 'activity', 'result', 'receipt_error',
        'started', 'updated', 'events', 'source_id', 'receipt_time', 'cwd', 'host_messages', 'parent_id', 'codex_chat', 'dispatched_at',
        'caller_session', 'receipt_peer', 'delivery_id', 'turn_id', 'direct_agy', 'dispatch',
    )

    def __init__(self, **kw):
        for name in self.__slots__:
            setattr(self, name, kw.get(name))

    # 展示用的稳定签名：内容不变则不重绘，避免阅读时被打断
    def signature(self):
        return (
            self.id, self.direction, self.title, self.prompt,
            self.requested_model, self.reported_model, self.status,
            self.activity, self.result, self.receipt_error, self.started, self.updated,
            tuple(self.events or ()), self.source_id, self.cwd, self.host_messages, self.parent_id,
            tuple(sorted((self.dispatch or {}).items())),
        )

    def __repr__(self):  # pragma: no cover - 仅调试用
        return '<TaskRecord %r %r>' % (self.id, self.status)


def _as_str(value) -> str:
    """把任意值收敛成字符串；不改变语义，只做类型兜底。"""
    if value is None:
        return ''
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        return ''


def _as_time(value):
    """按契约解析 Unix seconds；无法解析时返回 None（显示为“—”，不猜测）。"""
    if isinstance(value, bool):
        return None
    num = None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return None
    if num is None or not math.isfinite(num):
        return None
    return num


def _normalize_event(raw):
    """单条事件 -> (time|None, text)。结构不符则返回 None（丢弃而非编造）。"""
    if isinstance(raw, dict):
        return _as_time(raw.get('time')), _as_str(raw.get('text'))
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        return _as_time(raw[0]), _as_str(raw[1])
    if isinstance(raw, str) and raw.strip():
        return None, raw
    return None


@lru_cache(maxsize=2048)
def _project_key(folder):
    if not folder:
        return ''
    path = os.path.realpath(folder) if '~' in folder else folder
    path = os.path.normcase(os.path.normpath(path))
    if path.startswith('\\\\?\\unc\\'):
        return '\\\\' + path[8:]
    return path.removeprefix('\\\\?\\')


def _home_tasks(records, pinned, now, days, minimum):
    """Select recent tasks and one representative per supplementary project."""
    cutoff = now - days * 86400
    visible = set(pinned)
    latest = {}
    projects = set()
    for key, task in records.items():
        project = _project_key(task.cwd)
        activity = max(task.updated or 0, task.started or 0, task.receipt_time or 0,
                       max((stamp or 0 for stamp, _ in task.events or ()), default=0))
        if activity >= cutoff or task.status in ('执行中', '运行中'):
            visible.add(key)
            if project:
                projects.add(project)
        if project and (project not in latest or latest[project] < (activity, key)):
            latest[project] = activity, key
    for project in sorted(latest, key=latest.get, reverse=True):
        if len(projects) >= minimum:
            break
        if project not in projects:
            visible.add(latest[project][1])
            projects.add(project)
    return visible


def _codex_chat(raw):
    source, _, target = str(raw.get('direction', '')).partition(' → ')
    if raw.get('target')=='codex_turn' or (source=='Codex' and target in ('Gemini','DSH')):
        owner=raw.get('caller_session')
    elif source=='Gemini' and target=='Codex' and raw.get('caller_session'):
        owner=raw.get('verified_peer') or raw.get('child_id')
    else:
        return None
    try:
        return str(uuid.UUID(owner))
    except (ValueError, TypeError, AttributeError):
        return None


def _chain_roots(records):
    roots = {}
    for key in records:
        trail = set()
        cursor = key
        while cursor not in roots and cursor not in trail and records[cursor].parent_id in records:
            trail.add(cursor)
            cursor = records[cursor].parent_id
        if cursor in trail:
            roots.update((member, member) for member in trail)
        else:
            root = roots.get(cursor, cursor)
            roots[cursor] = root
            roots.update((member, root) for member in trail)
    return roots


def _normalize_task(raw, index: int):
    """单条任务 -> TaskRecord；结构完全不符时返回 None。"""
    if not isinstance(raw, dict):
        return None

    events = []
    raw_events = raw.get('events')
    if isinstance(raw_events, (list, tuple)):
        for item in raw_events:
            ev = _normalize_event(item)
            if ev is not None:
                events.append(ev)

    # 事件顺序：全部时间有效则按时间升序（稳定排序）；否则保留后端原顺序
    if events and all(t is not None for t, _ in events):
        events = sorted(events, key=lambda e: e[0])

    task_id = _as_str(raw.get('id')).strip()
    return TaskRecord(
        id=task_id,
        source_id=_as_str(raw.get('source_id') or task_id),
        direct_agy=raw.get('target') == 'agy_cli',
        direction='Gemini' if raw.get('direction') == 'agy CLI' else _as_str(raw.get('direction')),
        title=_as_str(raw.get('title')),
        prompt=_as_str(raw.get('prompt')),
        requested_model=_as_str(raw.get('requested_model')),
        reported_model=_as_str(raw.get('reported_model')),
        dispatch=raw.get('dispatch') if isinstance(raw.get('dispatch'),dict) else None,
        status=_as_str(raw.get('status')),
        activity=_as_str(raw.get('activity')),
        result=_as_str(raw.get('result')),
        receipt_error=_as_str(raw.get('receipt_error')),
        started=_as_time(raw.get('started')),
        updated=_as_time(raw.get('updated')),
        host_messages=tuple(raw.get('host_messages') or ()),
        parent_id=_as_str(raw.get('parent_id')),
        codex_chat=_codex_chat(raw),
        dispatched_at=_as_time(raw.get('dispatched_at')) or _as_time(raw.get('started')),
        turn_id=_as_str(raw.get('turn_id')),
        caller_session=_as_str(raw.get('caller_session')),
        receipt_peer=_as_str(raw.get('verified_peer') or (raw.get('child_id') if raw.get('target') in ('dsh_agent', 'agy_cli') else '')),
        delivery_id=_as_str(raw.get('delivery_id')),
        receipt_time=_as_time(raw.get('host_answer_at')) or _as_time(raw.get('end')) or _as_time(raw.get('updated')),
        cwd=_as_str(raw.get('cwd')),
        events=events,
    )


def normalize_snapshot(raw) -> list:
    """把 snapshot() 的返回值规范化成 TaskRecord 列表（保持“新到旧”顺序）。"""
    if raw is None:
        raise ValueError('后端 snapshot() 返回了 None')
    if not isinstance(raw, (list, tuple)):
        raise ValueError('后端 snapshot() 返回了 %s，应返回 list[dict]'
                         % type(raw).__name__)
    out = []
    for index, item in enumerate(raw):
        task = _normalize_task(item, index)
        if task is not None:
            out.append(task)
    return out


# ---------------------------------------------------------------------------
# 时间 / 文本格式化
# ---------------------------------------------------------------------------

def _clock(value, with_date: bool = False, with_seconds: bool = True) -> str:
    if value is None:
        return '—'
    try:
        local = time.localtime(value)
    except (OverflowError, OSError, ValueError):
        return '（时间值异常）'
    if not (1970 <= local.tm_year <= 2100):
        return '（时间值异常：%g）' % value
    if with_date:
        fmt = '%Y-%m-%d %H:%M:%S' if with_seconds else '%Y-%m-%d %H:%M'
    else:
        fmt = '%H:%M:%S' if with_seconds else '%H:%M'
    return time.strftime(fmt, local)


def _duration(seconds) -> str:
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return '—'
    if total < 0:
        return '—'
    if total < 60:
        return '%d 秒' % total
    if total < 3600:
        return '%d 分 %02d 秒' % (total // 60, total % 60)
    return '%d 时 %02d 分' % (total // 3600, (total % 3600) // 60)


def _status_style(status: str) -> str:
    text = (status or '').strip()
    if not text:
        return 'unknown'
    for key, style in STATUS_STYLES:
        if key in text:
            return style
    return 'unknown'


def _direction_cell(direction: str) -> str:
    """方向列只做空白收敛（“Codex → Gemini”），不改写来源与目标。"""
    text = ' '.join((direction or '').split())
    return text or '—'


def _card_time(task, now: float) -> str:
    """卡片上的时间提示：进行中显示已用时长（分钟粒度），其余显示回执/更新时间。"""
    if _status_style(task.status) in ('active', 'dispatched', 'waiting') and task.started is not None:
        minutes = int(max(0.0, now - task.started) // 60)
        if minutes < 1:
            return '刚开始'
        if minutes < 60:
            return '已 %d 分' % minutes
        return '已 %d 时 %02d 分' % (minutes // 60, minutes % 60)
    stamp = max((value for value in (task.receipt_time, task.updated, task.started)
                 if value is not None), default=None)
    if stamp is None:
        return '—'
    try:
        local, today = time.localtime(stamp), time.localtime(now)
    except (OverflowError, OSError, ValueError):
        return '—'
    clock = time.strftime('%H:%M', local)
    if local[:3] == today[:3]:
        return clock
    if local[:3] == time.localtime(now - 86400)[:3]:
        return '昨天 ' + clock
    return time.strftime('%m-%d ', local) + clock


def _clip(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    head = MAX_TEXT_CHARS - 40
    return text[:head] + '\n\n（内容过长，已截断显示；完整长度 %d 字符）' % len(text)


# ---------------------------------------------------------------------------
# 单实例：命名互斥量 + 命名事件（纯 ctypes，不联网、不落盘）
# ---------------------------------------------------------------------------

class SingleInstance:
    """保证只有一个窗口进程；重复启动时通过命名事件唤起已有窗口。"""

    ERROR_ALREADY_EXISTS = 183
    WAIT_OBJECT_0 = 0

    def __init__(self, name: str):
        self.available = False
        self.acquired = True
        self._k32 = None
        self._mutex = None
        self._event = None
        if os.name != 'nt':
            return
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL,
                                         wintypes.LPCWSTR)
            k32.CreateEventW.restype = wintypes.HANDLE
            k32.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL,
                                         wintypes.BOOL, wintypes.LPCWSTR)
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k32.ResetEvent.argtypes = (wintypes.HANDLE,)
            k32.SetEvent.argtypes = (wintypes.HANDLE,)
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)

            self._k32 = k32
            mutex_name = 'Local\\' + name
            event_name = mutex_name + '.ShowWindow'

            mutex = k32.CreateMutexW(None, False, mutex_name)
            last_error = ctypes.get_last_error()
            event = k32.CreateEventW(None, False, False, event_name)

            self._mutex = mutex
            self._event = event
            self.available = bool(mutex)
            self.acquired = (last_error != self.ERROR_ALREADY_EXISTS)
            if self.acquired and event:
                k32.ResetEvent(event)
        except Exception as exc:  # pragma: no cover - 取决于系统环境
            _log('单实例机制不可用：%r' % (exc,))
            self.available = False
            self.acquired = True
            self._k32 = None

    def signal_show(self) -> bool:
        """第二个实例：通知已有窗口显示自己。"""
        if not (self.available and self._k32 and self._event):
            return False
        try:
            self._k32.SetEvent(self._event)
            return True
        except Exception:
            return False

    def poll_show(self) -> bool:
        """主实例：检查是否有“请显示窗口”的请求（非阻塞）。"""
        if not (self.available and self._k32 and self._event):
            return False
        try:
            rc = self._k32.WaitForSingleObject(self._event, 0)
            if rc == self.WAIT_OBJECT_0:
                self._k32.ResetEvent(self._event)
                return True
        except Exception:
            pass
        return False

    def release(self) -> None:
        k32 = self._k32
        try:
            if k32 is not None:
                if self._event:
                    k32.CloseHandle(self._event)
                if self._mutex:
                    k32.CloseHandle(self._mutex)
        except Exception:
            pass
        self._event = None
        self._mutex = None


# ---------------------------------------------------------------------------
# 后端后台线程
# ---------------------------------------------------------------------------

class PollResult:
    __slots__ = ('generation', 'ok', 'tasks', 'error', 'at', 'elapsed')

    def __init__(self, generation, ok, tasks=None, error='', at=0.0, elapsed=0.0):
        self.generation = generation
        self.ok = ok
        self.tasks = tasks or []
        self.error = error
        self.at = at
        self.elapsed = elapsed


class BackendWorker(threading.Thread):
    """单个后台线程：串行完成 Monitor() 构造与 snapshot() 调用。

    线程本身不碰任何 Tk 对象；结果只通过线程安全队列回传主线程。
    """

    def __init__(self, factory, generation: int, out_queue: 'queue.Queue',
                 name: str = 'monitor-backend', reply_store=None):
        super().__init__(name='%s-%d' % (name, generation), daemon=True)
        self._factory = factory
        self.generation = generation
        self._reply_store = reply_store
        self._out = out_queue
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._pending = False
        self._monitor = None
        self._construct_error = None
        self._next_construct_at = 0.0
        self._lock = threading.Lock()

    # ---- 供界面线程调用 ----
    def request_poll(self) -> None:
        with self._lock:
            self._pending = True
        self._wake.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake.set()

    # ---- 线程主体 ----
    def run(self):  # pragma: no cover - 行为由主线程驱动
        _log('后台线程启动 generation=%d' % self.generation)
        while not self._stop_event.is_set():
            with self._lock:
                pending = self._pending
                self._pending = False
            if not pending:
                self._wake.wait(0.2)
                self._wake.clear()
                continue
            if self._stop_event.is_set():
                break

            started = time.time()
            try:
                monitor = self._ensure_monitor()
                raw = monitor.snapshot()
                phone_warning = ''
                if self._reply_store:
                    try:
                        raw = self._reply_store.add_missing_cards(raw)
                    except (OSError, sqlite3.Error):
                        phone_warning = '手机续办记录暂不可读'
                tasks = normalize_snapshot(raw)
            except BaseException as exc:  # noqa: BLE001 - 后端任何异常都要可见
                detail = self._describe_error(exc)
                _log('snapshot 失败：%s' % detail)
                self._out.put(PollResult(
                    self.generation, False, error=detail,
                    at=time.time(), elapsed=time.time() - started))
            else:
                self._out.put(PollResult(
                    self.generation, True, tasks=tasks, error='；'.join(filter(None, (*getattr(monitor, 'warnings', ()), phone_warning))),
                    at=time.time(), elapsed=time.time() - started))
        _log('后台线程退出 generation=%d' % self.generation)

    def _ensure_monitor(self):
        if self._monitor is not None:
            return self._monitor
        now = time.monotonic()
        if self._construct_error is not None and now < self._next_construct_at:
            raise self._construct_error
        try:
            monitor = self._factory()
        except BaseException as exc:  # noqa: BLE001
            self._construct_error = exc
            self._next_construct_at = time.monotonic() + 5.0
            raise
        self._monitor = monitor
        self._construct_error = None
        return self._monitor

    @staticmethod
    def _describe_error(exc: BaseException) -> str:
        if isinstance(exc, ModuleNotFoundError):
            return '未找到后端模块：%s' % (exc,)
        if isinstance(exc, ImportError):
            return '后端模块导入失败：%s' % (exc,)
        text = '%s: %s' % (type(exc).__name__, exc)
        tb = traceback.format_exc(limit=6)
        if tb and tb.strip() and tb.strip() != 'NoneType: None':
            lines = [ln for ln in tb.strip().splitlines() if ln.strip()]
            if lines:
                text += '\n' + '\n'.join(lines[-4:])
        return text


# ---------------------------------------------------------------------------
# 真实后端工厂
# ---------------------------------------------------------------------------

def make_backend_factory(base_dir: str):
    """返回一个在后台线程里构造 monitor_backend.Monitor() 的工厂函数。"""

    def factory():
        if base_dir and base_dir not in sys.path:
            sys.path.insert(0, base_dir)
        try:
            module = importlib_import(BACKEND_MODULE)
        except ModuleNotFoundError as exc:
            expected = os.path.join(base_dir, BACKEND_MODULE + '.py')
            raise RuntimeError(
                '未找到后端模块 %s.py\n期望位置：%s\n（界面仍可用；放入后端文件后点“重连”即可）'
                % (BACKEND_MODULE, expected)) from exc
        monitor_cls = getattr(module, BACKEND_CLASS, None)
        if monitor_cls is None:
            raise RuntimeError(
                '模块 %s.py 中没有 %s 类' % (BACKEND_MODULE, BACKEND_CLASS))
        return monitor_cls()

    return factory


def importlib_import(name: str):
    import importlib
    return importlib.import_module(name)


# ---------------------------------------------------------------------------
# 模拟后端（仅 --mock 自测用；不读写文件、不联网）
# ---------------------------------------------------------------------------

class MockMonitor:
    """内存模拟快照，用来验证界面；不代表任何真实任务。"""

    def __init__(self):
        self._t0 = time.time()

    def snapshot(self):
        now = time.time()
        elapsed = now - self._t0
        t0 = self._t0

        def status_of(early, mid, late=None, late_at=45.0):
            if late is not None and elapsed >= late_at:
                return late
            if elapsed >= 6.0:
                return mid
            return early

        tasks = []

        events_1 = [(t0, '界面任务已派出')]
        if elapsed >= 5.0:
            events_1.append((t0 + 5.0, '后端已开始执行'))
        if elapsed >= 12.0:
            events_1.append((t0 + 12.0, '读取 snapshot() 成功'))
        if elapsed >= 45.0:
            events_1.append((t0 + 45.0, '已返回发起端'))
        tasks.append({
            'id': 'mock-1',
            'direction': 'Codex→Gemini',
            'title': '桥监视窗界面开发（模拟）',
            'prompt': '示例任务：在模拟窗口中检查任务选择和分栏布局。预览大小约 '
                      '520x360，选择一张卡片并读取模拟结果。',
            'requested_model': 'gpt-5-codex',
            'reported_model': 'demo-model',
            'status': status_of('已派出', '执行中', '已返回发起端'),
            'activity': '等待下一次快照' if elapsed < 5.0 else '轮询中',
            'result': '' if elapsed < 45.0 else '界面已完成并通过自检（模拟结果）。',
            'started': t0 - 3.0,
            'updated': now,
            'events': events_1,
        })

        events_2 = [(t0 - 9.0, '任务已派出'), (t0 - 4.0, '收集证据时中断')]
        tasks.append({
            'id': 'mock-2',
            'direction': 'Gemini→Codex',
            'title': '证据汇总（模拟失败）',
            'prompt': '汇总上一轮检索到的来源链接，并标注可追溯路径。',
            'requested_model': 'demo-model',
            'reported_model': 'demo-model',
            'status': '失败',
            'activity': '等待人工处理',
            'result': '后端返回错误：来源数量不足（模拟）。',
            'started': t0 - 12.0,
            'updated': t0 - 4.0,
            'events': events_2,
        })

        events_3 = [(t0 - 2.0, '已派出到 Gemini'), (t0 - 1.0, '尚无回执')]
        tasks.append({
            'id': 'mock-3',
            'direction': 'Codex→Gemini',
            'title': '状态待确认（模拟）',
            'prompt': '确认子任务是否仍在运行。',
            'requested_model': 'gpt-5-codex',
            'reported_model': '',
            'status': '状态待确认',
            'activity': '等待回执',
            'result': '',
            'started': t0 - 1.0,
            'updated': t0,
            'events': events_3,
        })

        events_4 = [(t0 - 700.0, '已派出'), (t0 - 650.0, '超过等待上限')]
        tasks.append({
            'id': 'mock-4',
            'direction': 'Codex→Gemini',
            'title': '长任务（模拟超时）',
            'prompt': '一个耗时很长的任务，用于检查超时状态的显示。',
            'requested_model': 'gpt-5-codex',
            'reported_model': 'gpt-5-codex',
            'status': '已超时',
            'activity': '无响应',
            'result': '',
            'started': t0 - 700.0,
            'updated': t0 - 650.0,
            'events': events_4,
        })

        return tasks


class EmptyMockMonitor:
    """始终返回空列表，用于验证“无任务”提示。"""

    def snapshot(self):
        return []


# ---------------------------------------------------------------------------
# 只读文本控件
# ---------------------------------------------------------------------------

_NAV_KEYS = {
    'Left', 'Right', 'Up', 'Down', 'Home', 'End', 'Prior', 'Next',
    'Shift_L', 'Shift_R', 'Control_L', 'Control_R', 'Alt_L', 'Alt_R',
    'Escape', 'Tab', 'ISO_Left_Tab',
}


LATIN_FAMILY = 'Times New Roman'


def configure_app_fonts(root):
    """Set application defaults before constructing any widgets or popup menus."""
    for name in tkfont.names(root):
        if name.startswith('Tk') and name.endswith('Font'):
            tkfont.nametofont(name, root=root).configure(family=LATIN_FAMILY)
    root.option_add('*Text.Font', 'TkTextFont')
    root.option_add('*Menu.Font', 'TkMenuFont')


class ReadOnlyText(tk.Text):
    """可选中、可复制的只读文本区（保留滚动与 Ctrl+C / Ctrl+A）。"""

    def __init__(self, master, **kwargs):
        kwargs.setdefault('wrap', 'word')
        kwargs.setdefault('font', 'TkTextFont')
        kwargs.setdefault('height', 4)
        kwargs.setdefault('width', 1)
        kwargs.setdefault('undo', False)
        kwargs.setdefault('borderwidth', 0)
        kwargs.setdefault('highlightthickness', 0)
        kwargs.setdefault('padx', 6)
        kwargs.setdefault('pady', 4)
        super().__init__(master, **kwargs)
        self.bind('<Key>', self._on_key)
        for seq in ('<<Paste>>', '<<Cut>>', '<<Clear>>'):
            self.bind(seq, lambda _e: 'break')
        self.bind('<Button-2>', lambda _e: 'break')
        self.bind('<Button-3>', self._on_context_menu)
        self.bind('<Control-a>', self._select_all)
        self.bind('<Control-A>', self._select_all)
        self._menu = None
        self._on_copy_all = None
        self.raw_text = None

    # ---- 编辑拦截 ----
    def _on_key(self, event):
        if event.keysym in ('F5', 'Escape'):
            return None
        if event.state & 0x4:
            if event.keysym.lower() in ('c', 'a', 'insert', 'q'):
                return None
            return 'break'
        if event.keysym in _NAV_KEYS:
            return None
        return 'break'

    def _select_all(self, _event=None):
        self.tag_add('sel', '1.0', 'end-1c')
        self.mark_set('insert', '1.0')
        self.see('insert')
        return 'break'

    # ---- 复制 ----
    def copy_selection(self):
        try:
            text = self.get('sel.first', 'sel.last')
        except tk.TclError:
            return False
        if not text:
            return False
        return self._to_clipboard(text)

    def copy_all(self):
        text = self.raw_text() if self.raw_text else self.get('1.0', 'end-1c')
        if not text:
            return False
        return self._to_clipboard(text)

    def _to_clipboard(self, text: str) -> bool:
        for _ in range(2):
            try:
                self.clipboard_clear()
                self.clipboard_append(text)
                self.update_idletasks()
                return True
            except tk.TclError:
                time.sleep(0.05)
        return False

    def set_corpus_hook(self, func):
        """外部提供“复制全部内容”的来源（用于整段任务详情）。"""
        self._on_copy_all = func

    def _on_context_menu(self, event):
        menu = self._build_menu()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass
        return 'break'

    def _build_menu(self):
        if self._menu is not None:
            return self._menu
        menu = tk.Menu(self, tearoff=0, font='TkMenuFont')
        menu.add_command(label='复制所选', command=self.copy_selection)
        menu.add_command(label='全选', command=self._select_all)
        menu.add_separator()
        menu.add_command(label='复制本区全部', command=self.copy_all)
        if self._on_copy_all is not None:
            menu.add_command(label='复制整条任务详情',
                             command=self._on_copy_all)
        self._menu = menu
        return menu


# ---------------------------------------------------------------------------
# 托盘
# ---------------------------------------------------------------------------

def _load_tray_modules():
    try:
        import pystray
        from PIL import Image
        return pystray, Image
    except Exception as exc:  # pragma: no cover - 取决于本机安装
        _log('托盘不可用：%r' % (exc,))
        return None


def build_tray_menu(pystray, post, menu_state):
    """构建托盘菜单：定位/设置（含布局、外观）/退出。

    所有条目都只投递动作名，真正的界面操作在主线程的 ``_handle_ui_action`` 里执行。
    """
    def item(label, action, checked=False, default=False, radio=False):
        return pystray.MenuItem(label, lambda *_: post(action), default=default, radio=radio,
                                checked=(lambda _: menu_state(action)) if checked else None)

    layout = pystray.Menu(item('宽屏', 'layout_wide', True, radio=True),
                          item('窄屏', 'layout_narrow', True, radio=True))
    wide_order = pystray.Menu(item('标准（额度在左）', 'wide_standard', True, radio=True),
                              item('翻转（额度在右）', 'wide_flipped', True, radio=True))
    appearance = pystray.Menu(item(GLASS_LABEL, 'glass', True),
                              pystray.MenuItem('磨砂透明度…', lambda *_: post('transparency'),
                                               enabled=lambda _: menu_state('glass')))
    days = pystray.Menu(*(item(label, 'days_'+value, True, radio=True) for label,value in
                        [('1 小时','hour'), ('1 天','1'), ('3 天','3'), ('7 天','7'), ('30 天','30')]),
                        item('自定义天数…', 'days_custom'))
    minimum = pystray.Menu(*(item(str(n)+' 个', 'minimum_'+str(n), True, radio=True)
                             for n in (0, 3, 5, 10)), item('自定义数量…', 'minimum_custom'))
    settings = pystray.Menu(item('锁定位置和大小', 'lock', True),
                            item('窗口置顶', 'toggle_top', True),
                            item('显示底部状态栏', 'statusbar', True),
                            pystray.Menu.SEPARATOR,
                            pystray.MenuItem('布局', layout),
                            pystray.MenuItem('宽屏布局', wide_order),
                            pystray.MenuItem('外观', appearance),
                            pystray.MenuItem('最近活跃时间', days),
                            pystray.MenuItem('至少显示项目数', minimum),
                            item('查看全部历史任务', 'all_history', True),
                            pystray.Menu.SEPARATOR,
                            item('MeoW 手机续办', 'phone'), item('额度明细', 'quota', True), item('刷新', 'refresh'), item('重连', 'reconnect'))
    return pystray.Menu(item('定位监视器', 'show', default=True), pystray.MenuItem('设置', settings),
                        pystray.Menu.SEPARATOR, item('退出监视器', 'quit'))


class TrayIcon:
    """pystray 托盘；所有回调都只把动作投递给界面线程。"""

    def __init__(self, post, menu_state, title=APP_TITLE):
        self._post = post                # 投递到界面线程的回调
        self._menu_state = menu_state
        self._title = title
        self._icon = None
        self._thread = None
        self.available = False
        self._error = ''

    def start(self) -> bool:
        mods = _load_tray_modules()
        if mods is None:
            self._error = '未安装 pystray/Pillow'
            return False
        pystray, Image = mods
        try:
            with Image.open(APP_ICON) as asset:
                image = asset.ico.getimage((64, 64)).convert("RGBA")
            menu = build_tray_menu(pystray, self._post, self._menu_state)
            icon_type = pystray.Icon
            if sys.platform == 'win32':
                # Rebuild the native menu on its own thread, after earlier Tk actions have settled.
                from pystray._util.win32 import WM_RBUTTONUP
                class MonitorTrayIcon(pystray.Icon):
                    def _on_notify(self, wparam, lparam):
                        if lparam == WM_RBUTTONUP:
                            self.update_menu()
                        return super()._on_notify(wparam, lparam)
                icon_type = MonitorTrayIcon
            self._icon = icon_type(APP_ID, image, self._title, menu)
        except Exception as exc:  # pragma: no cover
            self._error = '托盘初始化失败：%s' % exc
            return False

        self._thread = threading.Thread(target=self._run, name='monitor-tray',
                                        daemon=True)
        self.available = True
        self._thread.start()
        return True

    def _run(self):  # pragma: no cover - 需要桌面会话
        try:
            self._icon.run()
        except Exception as exc:
            _log('托盘线程异常：%r' % (exc,))
            self.available = False

    def stop(self) -> None:
        icon = self._icon
        self._icon = None
        if icon is not None:
            try:
                icon.visible = False
            except Exception:
                pass
            try:
                icon.stop()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------

class MonitorWindow:
    """任务监视窗。所有 Tk 调用都发生在主线程。"""

    def __init__(self, root: tk.Tk, factory, options):
        self.root = root
        self._factory = factory
        self._options = options
        self._interval_ms = int(max(0.5, float(options.get('interval',
                                                            DEFAULT_INTERVAL_S))) * 1000)
        self._mode_label = options.get('mode_label', '真实后端')
        self._closed = False

        self._out_queue: 'queue.Queue[PollResult]' = queue.Queue()
        self._ui_queue: 'queue.Queue[str]' = queue.Queue()

        self._generation = 0
        self._worker = None
        self._rebuilds = 0
        self._retiring_workers = []
        self._pending_since = None
        self._pending_generation = None
        self._last_ok_at = None
        self._last_error = ''
        self._consecutive_failures = 0

        self._tasks = []
        self._query = tk.StringVar(root)
        self._by_id = {}
        self._selected_id = None
        self._show_hidden = False
        self._all_history = False
        self._open_projects = set()
        self._older_counts = {}
        self._rendered_signature = None

        self._poll_after = None
        self._drain_after = None
        self._watch_after = None
        self._placement = DesktopPlacement(root, options.get('placement_file'), (MIN_WIDTH, MIN_HEIGHT),
                                           legacy_path=options.get('legacy_placement_file'))
        self._placement.topmost = bool(options.get('topmost') or self._placement.topmost)
        self._topmost = tk.BooleanVar(master=root, value=self._placement.topmost)
        self._topmost_value = bool(self._topmost.get())

        # 布局与材质：来自 layout.json；旧文件缺这两项时按窄屏 / 不磨砂处理
        self._layout = normalize_layout(self._placement.layout)
        self._glass_shown = False
        self._transparency_dialog = None

        self._tray = None
        self._tray_available = False

        self._quota = QuotaFeed() if options.get('live_quota') else None
        self._quota_open = False
        self._init_fonts()
        self._build_ui()
        self._setup_tray()
        self._bind_shortcuts()

        self._generation += 1
        self._start_worker()
        self._schedule_drain()
        self._schedule_poll(immediate=True)
        self._schedule_instance_watch()

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------
    def _init_fonts(self):
        # Tk on Chinese Windows selects SimSun for CJK glyphs in Times New Roman.
        configure_app_fonts(self.root)
        family = LATIN_FAMILY
        self._ui_font = (family, 10)
        self._small_font = (family, 9)
        self._strong_font = (family, 10, 'bold')
        self._title_font = (family, 12, 'bold')
        self._detail_title_font = (family, 13, 'bold')
        self._detail_font = (family, 11)
        self._detail_emphasis = (family, 11, 'bold')
        try:
            self._scale = max(1.0, float(self.root.winfo_fpixels('1i')) / 96.0)
        except tk.TclError:
            self._scale = 1.0
        try:
            line = tkfont.Font(root=self.root, font=self._ui_font).metrics('linespace')
        except tk.TclError:
            line = int(16 * self._scale)
        self._row_height = int(line * 1.85)
        self._init_styles()

    def _px(self, value: float) -> int:
        return int(round(value * getattr(self, '_scale', 1.0)))

    def _init_styles(self):
        root = self.root
        root.configure(background=UI_BG)
        style = ttk.Style(root)
        try:
            style.theme_use('clam')   # clam 可完全着色，原生观感之上更统一
        except tk.TclError:
            pass
        style.configure('.', background=UI_BG, foreground=COLOR_NORMAL,
                        font=self._ui_font, bordercolor=UI_LINE,
                        lightcolor=UI_BG, darkcolor=UI_BG, focuscolor=UI_VIOLET,
                        warningcolor=COLOR_WARN, errorcolor=COLOR_BAD)
        style.configure('TFrame', background=UI_BG)
        style.configure('Card.TFrame', background=UI_CARD)
        style.configure('TLabel', background=UI_BG)
        style.configure('Title.TLabel', background=UI_BG, font=self._title_font,
                        foreground=COLOR_NORMAL)

        # 工具按钮：扁平、无粗边，悬停才显出底色
        style.configure('Tool.TButton', background=UI_BG, foreground=UI_SUBTLE,
                        bordercolor=UI_BG, lightcolor=UI_BG, darkcolor=UI_BG,
                        relief='flat', padding=(self._px(7), self._px(2)),
                        font=self._ui_font)
        style.map('Tool.TButton',
                  background=[('disabled', UI_BG), ('pressed', UI_SELECT),
                              ('active', UI_STRIPE)],
                  foreground=[('disabled', COLOR_MUTED), ('active', UI_TEAL)],
                  bordercolor=[('focus', UI_LINE)])
        style.configure('Copy.TButton', background=UI_CARD, foreground=UI_SUBTLE,
                        bordercolor=UI_CARD, lightcolor=UI_CARD, darkcolor=UI_CARD,
                        relief='flat', padding=(self._px(7), self._px(1)), font=self._small_font)
        style.map('Copy.TButton',
                  background=[('pressed', UI_SELECT), ('active', UI_STRIPE)],
                  foreground=[('active', UI_TEAL)])
        style.configure('Unread.TButton', background=UI_CARD, foreground=UI_VIOLET,
                        bordercolor=UI_CARD, lightcolor=UI_CARD, darkcolor=UI_CARD,
                        relief='flat', padding=(self._px(7), self._px(1)), font=self._small_font)
        style.map('Unread.TButton',
                  background=[('pressed', UI_SELECT), ('active', UI_STRIPE)],
                  foreground=[('active', COLOR_NORMAL)])
        style.configure('TEntry', fieldbackground=UI_BG, foreground=COLOR_NORMAL,
                        insertcolor=UI_TEAL, bordercolor=UI_LINE, lightcolor=UI_LINE,
                        darkcolor=UI_LINE, padding=(self._px(6), self._px(3)),
                        font=self._ui_font)
        style.map('TEntry',
                  bordercolor=[('focus', UI_TEAL)],
                  lightcolor=[('focus', UI_TEAL)])
        style.configure('Pin.TCheckbutton', background=UI_BG, foreground=UI_SUBTLE,
                        font=self._ui_font, indicatorbackground=UI_CARD,
                        indicatorforeground=UI_VIOLET, padding=(self._px(4), 0))
        style.map('Pin.TCheckbutton',
                  background=[('active', UI_BG)],
                  foreground=[('selected', UI_VIOLET), ('active', UI_VIOLET)],
                  indicatorbackground=[('selected', UI_SELECT)])

        style.configure('Monitor.Treeview', background=UI_CARD,
                        fieldbackground=UI_CARD, foreground=COLOR_NORMAL,
                        bordercolor=UI_LINE, lightcolor=UI_CARD, darkcolor=UI_CARD,
                        rowheight=self._row_height, font=self._ui_font)
        style.map('Monitor.Treeview',
                  background=[('selected', UI_SELECT)],
                  foreground=[('selected', COLOR_NORMAL)])
        style.layout('Monitor.Treeview',
                     [('Treeview.treearea', {'sticky': 'nswe'})])
        style.layout('Monitor.Treeview.Item', [('Treeitem.image', {'side': 'left'})])
        style.configure('Monitor.Treeview.Heading', background=UI_CARD,
                        foreground=UI_SUBTLE, font=self._small_font, relief='flat',
                        bordercolor=UI_LINE, lightcolor=UI_CARD, darkcolor=UI_LINE,
                        padding=(self._px(6), self._px(4)))
        style.map('Monitor.Treeview.Heading', background=[('active', UI_CARD)])

        tab_selected = _mix(UI_CARD, UI_TEAL, .14)
        style.configure('TNotebook', background=UI_CARD, borderwidth=0,
                        tabmargins=(self._px(8), self._px(4), self._px(8), 0))
        style.configure('TNotebook.Tab', background=UI_CARD, foreground=UI_SUBTLE,
                        bordercolor=UI_CARD, lightcolor=UI_CARD, darkcolor=UI_CARD,
                        padding=(self._px(12), self._px(4)), font=self._ui_font)
        style.map('TNotebook.Tab',
                  background=[('selected', tab_selected), ('active', UI_STRIPE)],
                  foreground=[('selected', COLOR_NORMAL), ('active', COLOR_NORMAL)],
                  lightcolor=[('selected', UI_TEAL)],
                  bordercolor=[('selected', UI_CARD)],
                  font=[('selected', self._strong_font)])
        style.layout('Vertical.TScrollbar', [
            ('Vertical.Scrollbar.trough', {
                'sticky': 'ns',
                'children': [
                    ('Vertical.Scrollbar.thumb', {'expand': '1', 'sticky': 'nswe'}),
                ],
            }),
        ])
        style.configure('Vertical.TScrollbar', background=UI_LINE,
                        troughcolor=UI_CARD, bordercolor=UI_CARD,
                        lightcolor=UI_LINE, darkcolor=UI_LINE,
                        gripcount=0, width=self._px(7))
        style.map('Vertical.TScrollbar',
                  background=[('pressed', UI_SUBTLE), ('active', UI_MUTED)])
        style.configure('TPanedwindow', background=UI_BG)
        style.configure('Sash', sashthickness=self._px(6), gripcount=0,
                        background=UI_BG, lightcolor=UI_BG, bordercolor=UI_BG)

    def _build_ui(self):
        root = self.root
        root.title('%s（%s）' % (APP_TITLE, self._mode_label)
                   if self._mode_label != '真实后端' else APP_TITLE)
        if sys.platform == 'win32':
            root.attributes('-toolwindow', True)
        root.overrideredirect(True)
        root.iconbitmap(default=APP_ICON)
        root.minsize(MIN_WIDTH, MIN_HEIGHT)
        root.grid_rowconfigure(1, weight=1)
        root.grid_columnconfigure(0, weight=1)
        try:
            root.attributes('-topmost', bool(self._topmost.get()))
        except tk.TclError:
            pass
        root.protocol('WM_DELETE_WINDOW', self._on_close_request)
        root.report_callback_exception = self._on_tk_error
        root.bind('<Configure>', self._placement.changed, add='+')

        root.grid_rowconfigure(3, weight=1)
        root.grid_rowconfigure(1, weight=0)

        # ---- 顶部工具条 ----
        bar = ttk.Frame(root, padding=(self._px(8), self._px(4), self._px(6), self._px(3)))
        bar.grid(row=1, column=0, sticky='ew')
        bar.grid_columnconfigure(1, weight=1)
        self._bar = bar

        head = ttk.Frame(bar)
        head.grid(row=0, column=0, sticky='w')
        # 两条相向的线路，与桌面图标和双向派单语义一致。
        mark = tk.Canvas(head, width=self._px(25), height=self._px(22),
                         background=UI_BG, highlightthickness=0)
        mark.grid(row=0, column=0, rowspan=1, padx=(0, self._px(8)))
        def trace(points, color, width):
            mark.create_line(*(self._px(p * 0.72) for p in points), fill=color,
                             width=self._px(width), joinstyle='round', capstyle='round')
        trace((2, 13, 7, 8, 29, 8, 24, 3), UI_TEAL, 2)
        trace((29, 8, 24, 13), UI_TEAL, 2)
        trace((32, 19, 27, 24, 5, 24, 10, 29), UI_VIOLET, 2)
        trace((5, 24, 10, 19), UI_VIOLET, 2)
        ttk.Label(head, text='任务监视', style='Title.TLabel').grid(row=0, column=1, sticky='w')
        for surface in (bar, head, *head.winfo_children()):
            self._placement.attach(surface)

        # ---- 中部分栏（同一套控件在宽屏/窄屏之间重排，不销毁重建）----
        paned = SplitFrame(root, thickness=self._px(6))
        paned.grid(row=3, column=0, sticky='nsew', padx=self._px(8), pady=(0, self._px(2)))
        self._paned = paned
        self._build_quota_view()

        list_frame = tk.Frame(paned, background=UI_CARD, highlightthickness=1,
                              highlightbackground=UI_LINE, highlightcolor=UI_LINE)
        list_frame.grid_rowconfigure(0, weight=0)
        list_frame.grid_rowconfigure(1, weight=1)
        list_frame.grid_columnconfigure(0, weight=1)

        # 窄屏标题只占一行，计数挪到卡片列表上方的表头，就近可读；宽度不足时操作按钮自动换到下一行。
        list_header = tk.Frame(list_frame, background=UI_CARD)
        list_header.grid(row=0, column=0, columnspan=2, sticky='ew')
        self._list_header = list_header
        self._list_header_width = 0
        self._list_header_layout = None
        self._unread_visible = False
        self._hidden_visible = False
        self._list_count_font = tkfont.Font(root=root, font=self._small_font)
        self._list_count = tk.Label(list_header, text='', anchor='w', justify='left',
                                    fg=UI_SUBTLE, bg=UI_CARD, font=self._small_font)
        list_header.columnconfigure(0, weight=1)
        list_header.columnconfigure(1, weight=0)
        self._list_count.grid(row=0, column=0, sticky='w', padx=(self._px(10), self._px(6)),
                              pady=(self._px(5), self._px(4)))
        self._header_actions = tk.Frame(list_header, background=UI_CARD)
        self._dispatch_btn = ttk.Button(self._header_actions, text='DSH 分析', command=self._dispatch_summary,
                                        style='Copy.TButton', takefocus=True)
        self._unread_jump = ttk.Button(self._header_actions, command=self._jump_unread,
                                       style='Unread.TButton', takefocus=True)
        self._hidden_switch = ttk.Button(self._header_actions, command=self._toggle_hidden,
                                         style='Copy.TButton', takefocus=True)
        self._search = ttk.Entry(list_header, textvariable=self._query, font=self._ui_font)
        self._search.bind('<Escape>', self._close_search)
        self._query.trace_add('write', self._filter_changed)
        self._list_rule = tk.Frame(list_header, height=1, background=UI_RULE)
        self._list_rule.grid(row=3, column=0, columnspan=2, sticky='ew')
        list_header.bind('<Configure>', self._on_list_header_configure, add='+')

        tree = TaskCards(list_frame, self._px, self._small_font, self._strong_font)
        tree.grid(row=1, column=0, sticky='nsew')
        tree.bind('<<CardSelect>>', self._on_tree_select)
        tree.bind('<Button-3>', self._on_tree_menu)
        tree.bind('<Control-c>', self._on_tree_copy)
        tree.bind('<Control-C>', self._on_tree_copy)
        tree.bind('<Return>', lambda _e: self._focus_detail())
        self._tree = tree
        self._tree_menu = None

        list_vsb = ttk.Scrollbar(list_frame, orient='vertical', command=tree.yview)
        list_vsb.grid(row=1, column=1, sticky='ns')
        tree.attach_scrollbar(list_vsb)
        self._history_button = ttk.Button(list_frame, style='Copy.TButton',
                                          command=self._toggle_project_history)

        self._empty_hint = tk.Label(
            list_frame, text='当前范围内暂无可见任务',
            fg=COLOR_HINT, bg=UI_CARD, justify='center',
            font=getattr(self, '_ui_font', None))
        self._empty_hint.place(relx=0.5, rely=0.55, anchor='center')
        self._empty_hint.bind('<Button-3>', self._on_tree_menu)

        detail = tk.Frame(paned, background=UI_CARD, highlightthickness=1,
                          highlightbackground=UI_LINE, highlightcolor=UI_LINE)
        detail.grid_rowconfigure(2, weight=1)
        detail.grid_columnconfigure(0, weight=1)
        paned.set_panes(list_frame, detail)
        self._list_frame, self._detail_frame = list_frame, detail

        # 选中项摘要：标题最多两行 + 两列字段网格（tab 定位对齐）
        self._summary = ReadOnlyText(detail, height=4, cursor='arrow',
                                     wrap='char', padx=self._px(12),
                                     pady=self._px(6), background=UI_CARD,
                                     foreground=COLOR_NORMAL,
                                     font=self._ui_font,
                                     selectbackground=UI_SELECT,
                                     selectforeground=COLOR_NORMAL,
                                     inactiveselectbackground=UI_SELECT)
        self._summary.grid(row=0, column=0, sticky='ew')
        self._summary_width = 0
        self._summary_task = None
        self._title_expanded = False
        self._title_press = None
        self._title_measure = tkfont.Font(root=root, font=self._detail_title_font)
        self._summary.tag_bind('fold', '<ButtonPress-1>', self._press_title)
        self._summary.tag_bind('fold', '<ButtonRelease-1>', self._toggle_title)
        self._summary.tag_bind('fold', '<Enter>', lambda _e: self._summary.configure(cursor='hand2'))
        self._summary.tag_bind('fold', '<Leave>', lambda _e: self._summary.configure(cursor='arrow'))
        self._summary.tag_configure('title', font=self._detail_title_font,
                                    foreground=COLOR_NORMAL, spacing2=self._px(2),
                                    spacing3=self._px(4))
        self._summary.tag_configure('key', foreground=UI_MUTED, font=self._small_font)
        self._summary.tag_configure('val', foreground=COLOR_NORMAL, font=self._ui_font)
        self._summary.tag_configure('model', foreground=UI_VIOLET, font=self._detail_emphasis)
        self._summary.tag_configure('requested', foreground=COLOR_NORMAL, font=self._detail_font)
        self._summary.tag_configure('dir', foreground=UI_TEAL, font=self._ui_font)
        self._summary.tag_configure('note', foreground=UI_MUTED, font=self._ui_font)
        self._tree.bind('<<ThemeChanged>>', self._sync_task_theme, add='+')
        self._sync_task_theme()
        self._summary.tag_configure('value', foreground=COLOR_NORMAL,
                                    font=self._strong_font)
        self._summary.bind('<Configure>', self._resize_summary, add='+')
        tk.Frame(detail, height=1, background=UI_RULE).grid(
            row=1, column=0, sticky='ew', padx=self._px(10))

        notebook = ttk.Notebook(detail)
        notebook.grid(row=2, column=0, sticky='nsew')
        self._notebook = notebook
        self._prompt_text = self._add_tab(notebook, '请求')
        self._result_text = self._add_tab(notebook, '结果')
        self._events_text = self._add_tab(notebook, '时间线')
        self._binding_text = self._add_tab(notebook, '绑定')
        self._bindings = BindingPage(self, notebook, self._binding_text)
        self._chain_text = self._add_tab(notebook, '派单链')
        self._chain_page = self._chain_text.master
        self._chain_targets = {}
        self._chain_press = None
        self._chain_text.bind('<ButtonPress-1>', self._chain_press_at, add='+')
        self._chain_text.bind('<ButtonRelease-1>', self._chain_click, add='+')
        self._chain_text.bind('<Motion>', self._chain_motion, add='+')
        self._chain_text.bind('<Leave>', lambda _e: self._chain_text.configure(cursor='xterm'), add='+')
        self._sync_chain_theme()
        notebook.hide(self._chain_page)
        self._phone_text = self._add_tab(notebook, '手机')
        self._phone = ReplyPage(self, self._phone_text, self._options.get('reply_store'))
        self._results = ResultView(self._result_text, self._px, self._open_result_file)
        self._timeline = TimelineView(self._events_text, self._px, _clock)
        self._result_text.raw_text = lambda: self._by_id[self._selected_id].result if self._selected_id in self._by_id else ''
        self._events_text.raw_text = lambda: self._timeline.raw
        notebook.bind('<<NotebookTabChanged>>', self._read_visible_result)
        notebook.bind('<<NotebookTabChanged>>', lambda _:self._bindings.show(), add='+')
        notebook.bind('<<NotebookTabChanged>>', lambda _:self._phone.show(), add='+')
        for sequence in ('<Button-1>', '<FocusIn>', '<MouseWheel>'):
            self._result_text.bind(sequence, self._read_visible_result, add='+')
        copy = ttk.Button(notebook, text='复制', width=4, style='Copy.TButton',
                          command=lambda: self._copy_tab(notebook.tab(notebook.select(), 'text')))
        copy.place(relx=1.0, x=-self._px(10), y=self._px(5), anchor='ne')
        self._texts = [self._summary, self._prompt_text,
                       self._result_text, self._events_text, self._binding_text, self._chain_text]
        for widget in self._texts:
            widget.set_corpus_hook(self._copy_whole_task)
        self._prompt_text.set_corpus_hook(self._copy_whole_task)
        self._result_text.set_corpus_hook(self._copy_whole_task)
        self._events_text.set_corpus_hook(self._copy_whole_task)

        # ---- 底部状态栏：圆点 + 一句状态，右侧是真实刷新信息 ----
        status = ttk.Frame(root, padding=(self._px(10), self._px(1), self._px(10), self._px(5)))
        self._statusbar = status
        status.grid(row=4, column=0, sticky='ew')
        if not self._placement.statusbar:
            status.grid_remove()
        status.grid_columnconfigure(1, weight=1)
        self._status_dot = tk.Label(status, text='●', fg=COLOR_HINT, bg=UI_BG,
                                    font=self._small_font)
        self._status_dot.grid(row=0, column=0, sticky='w', padx=(0, self._px(4)))
        self._status_label = tk.Label(status, text='正在连接后端…', anchor='w',
                                      fg=UI_SUBTLE, bg=UI_BG,
                                      font=self._small_font)
        self._status_label.grid(row=0, column=1, sticky='ew')
        self._meta_label = tk.Label(status, text='—', anchor='e', fg=COLOR_HINT,
                                    bg=UI_BG, font=self._small_font)
        self._meta_label.grid(row=0, column=2, sticky='e', padx=(self._px(8), 0))

        self._placement.add_edges(UI_BG, self._px)
        self._sash_auto = True        # 分隔条自动定位；用户拖动后固定到他的选择
        self._initial_focus_done = False
        paned.on_drag = self._sash_taken_over
        paned.on_release = self._remember_split
        paned.bind('<Map>', self._schedule_initial_split, add='+')
        paned.bind('<Configure>', self._schedule_initial_split, add='+')
        root.bind('<Map>', self._schedule_glass, add='+')

        # 启动即按持久化的布局摆放（窗口尚未可见，分栏位置等首次 Map/Configure 再定）
        self._apply_layout(initial=True)

    def _sync_task_theme(self, _event=None):
        style = ttk.Style(self.root)

        def color(name, option, fallback, state=()):
            value = style.lookup(name, option, state) or fallback
            return '#%02x%02x%02x' % tuple(v // 257 for v in self.root.winfo_rgb(value))

        card = color('Card.TFrame', 'background', UI_CARD)
        foreground = color('TLabel', 'foreground', COLOR_NORMAL)
        subtle = color('Tool.TButton', 'foreground', UI_SUBTLE)
        primary = color('Tool.TButton', 'foreground', UI_TEAL, ('active',))
        secondary = color('.', 'focuscolor', UI_VIOLET)
        self._tree.configure(background=color('TFrame', 'background', UI_BG))
        self._tree.set_theme(card, foreground, subtle, color('.', 'bordercolor', UI_LINE),
                             primary, secondary, color('.', 'warningcolor', COLOR_WARN),
                             color('.', 'errorcolor', COLOR_BAD))
        self._summary.configure(background=card, foreground=foreground)
        self._summary.tag_configure('title', foreground=foreground)
        self._summary.tag_configure('value', foreground=foreground)
        self._summary.tag_configure('val', foreground=_mix(card, foreground, .84))
        self._summary.tag_configure('requested', foreground=_mix(card, foreground, .78))
        self._summary.tag_configure('key', foreground=self._tree.muted)
        self._summary.tag_configure('note', foreground=self._tree.muted)
        self._summary.tag_configure('model', foreground=self._tree.palette['unread'].ink,
                                    font=self._detail_emphasis)
        self._summary.tag_configure('dir', foreground=self._tree.palette['active'].ink)
        for key, paint in self._tree.palette.items():
            self._summary.tag_configure(key, foreground=paint.ink, font=self._detail_emphasis)
        if hasattr(self, '_chain_text'):
            self._sync_chain_theme()
        if hasattr(self, '_phone'):
            self._phone.sync_theme()

    def _sync_chain_theme(self):
        text = self._chain_text
        card = self._tree.palette['good'].surface
        accent = self._tree.palette['active'].ink
        text.tag_configure('chain_meta', foreground=self._tree.meta_ink, font=self._small_font)
        text.tag_configure('chain_branch', foreground=self._tree.muted, font=self._small_font)
        text.tag_configure('chain_link', foreground=accent, font=self._ui_font, underline=True)
        text.tag_configure('chain_current', foreground=self._tree.foreground, font=self._strong_font)
        text.tag_configure('chain_current_bg', background=_mix(card, accent, .12))
        text.tag_configure('chain_first', spacing1=self._px(2), spacing3=self._px(1))
        text.tag_configure('chain_node', spacing1=self._px(7), spacing3=self._px(1))
        text.tag_configure('chain_title', spacing1=0, spacing2=self._px(2), spacing3=self._px(4))
        for key, paint in self._tree.palette.items():
            text.tag_configure(f'chain_st_{key}', foreground=paint.ink, font=self._small_font)
        for depth in range(9):
            indent = self._px(4 + depth * 14)
            hang = indent + (self._px(14) if depth else 0)
            text.tag_configure(f'chain_d{depth}', lmargin1=indent, lmargin2=hang, rmargin=self._px(8))
            text.tag_configure(f'chain_td{depth}', lmargin1=hang, lmargin2=hang, rmargin=self._px(8))

    def _build_quota_view(self):
        self._quota_strip = QuotaStrip(self.root, self._px, self._small_font, self._strong_font,
                                     self._toggle_quota)
        self._quota_strip.grid(row=2, column=0, sticky='ew', padx=self._px(8), pady=(0, self._px(6)))

        panel = ttk.Frame(self.root, style='Card.TFrame', padding=self._px(8))
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        self._quota_panel = panel
        self._quota_meta = tk.Label(panel, text='', anchor='w', fg=UI_SUBTLE, bg=UI_CARD,
                                    font=self._small_font)
        self._quota_meta.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, self._px(6)))
        tree = ttk.Treeview(panel, columns=('group', 'window', 'left', 'reset'), show='headings',
                            height=5, style='Monitor.Treeview')
        for key, heading, width in [('group', '额度组', 120), ('window', '周期 / 类型', 96),
                                    ('left', '剩余', 58), ('reset', '重置时间（本地）', 130)]:
            tree.heading(key, text=heading, anchor='w')
            tree.column(key, width=self._px(width), minwidth=self._px(44), anchor='w')
        tree.grid(row=1, column=0, sticky='nsew')
        scrollbar = ttk.Scrollbar(panel, orient='vertical', command=tree.yview)
        scrollbar.grid(row=1, column=1, sticky='ns')
        tree.configure(yscrollcommand=scrollbar.set)
        tree.tag_configure('old', foreground=COLOR_WARN)
        tree.tag_configure('stripe', background=UI_STRIPE)
        self._quota_tree = tree
        self._draw_quota()

    def _toggle_quota(self):
        self._quota_open = not self._quota_open
        if self._quota_open:
            info = self._paned.grid_info()
            self._quota_panel.grid(**{k: info[k] for k in ('row', 'column', 'rowspan', 'sticky', 'padx', 'pady')})
            self._quota_panel.tkraise()
        else:
            self._quota_panel.grid_remove()

    def _draw_quota(self):
        samples = self._quota.samples if self._quota else {}
        waiting = '读取中' if self._quota else '演示模式'
        table = []
        timing = []
        for source in ('Codex', '反重力', '反重力积分', 'DSH'):
            rows, stamp, error = samples.get(source, ([], None, ''))
            if source in samples:
                origin = getattr(self._quota, 'origins', {}).get(source) or '实时查询'
                if stamp:
                    label = '上次实时查询' if error and origin == '实时查询' else origin
                    sampled = time.strftime('%m-%d %H:%M:%S', time.localtime(stamp))
                    channels = {'Codex':'app-server', '反重力':'/usage', '反重力积分':'/credits', 'DSH':'OpenCode Go'}
                    channel = '' if origin == '本地会话记录' else ' ' + channels[source]
                    timing.append(f'{source}{channel} · {label} · {sampled}' + (f'（{error}）' if error else ''))
                else:
                    timing.append(f'{source} · {error or "尚未取得样本"}')
            for row in rows:
                reset = time.strftime('%m-%d %H:%M', time.localtime(row.reset)) if row.reset else '—'
                expired = row.reset is not None and row.reset <= time.time()
                left = row.remaining + ('（上次）' if error or expired else '')
                table.append(((row.group, row.window, left, reset), bool(error or expired)))
            if not rows:
                reason = error or ('未报告' if source in samples else waiting)
                table.append(((source, '—', reason, '—'), True))
        self._quota_strip.update_samples(samples, waiting)
        self._quota_meta.configure(text='\n'.join(timing) if timing else waiting, justify='left')
        tree = self._quota_tree
        offset = tree.yview()[0]
        tree.delete(*tree.get_children())
        for index, (values, stale) in enumerate(table):
            tree.insert('', 'end', values=values, tags=('old' if stale else 'current', 'stripe' if index % 2 else ''))
        tree.yview_moveto(offset)

    def _schedule_initial_split(self, _event):
        if self._sash_auto:
            self._paned.after_idle(self._apply_initial_layout)
        elif self._paned.winfo_ismapped():
            self._paned.sashpos(0, self._paned.sashpos(0))

    def _sash_taken_over(self):
        """用户拖动过分隔条后不再自动定位，保留他选的比例直到下次切换布局。"""
        self._sash_auto = False

    def _remember_split(self):
        span = self._paned.winfo_width() if self._layout == 'wide' else self._paned.winfo_height()
        if span > 1:
            ratio = self._paned.sashpos(0) / span
            if 0 < ratio < 1:
                self._placement.split_ratios[self._layout] = ratio
                self._placement.schedule_save()
        self._sash_auto = True

    def _layout_sash_size(self, span):
        """当前布局下第一栏的目标尺寸（窄屏=卡片区高度，宽屏=卡片栏宽度）。"""
        if self._layout == 'wide':
            return max(self._px(WIDE_LIST_MIN),
                       min(self._px(WIDE_LIST_WIDTH),
                           span - self._px(WIDE_DETAIL_MIN) - self._px(6)))
        want = 2 * self._tree.pitch + self._list_header.winfo_reqheight() + self._px(2)
        if span > 1:
            budget = max(self._row_height * 4, int(span * 0.43))
            want = min(want, budget, max(self._px(DEFAULT_SASH) // 2, span - self._px(140)))
        return max(want, self._row_height * 2)

    def _layout_minimum(self):
        """第一栏/第二栏的最小尺寸，避免拖动或自动布局把任一栏压没。"""
        if self._layout == 'wide':
            return self._px(WIDE_LIST_MIN), self._px(WIDE_DETAIL_MIN)
        return self._row_height * 2, self._px(120)

    def _place_window(self):
        root = self.root
        try:
            screen_w = root.winfo_screenwidth()
            screen_h = root.winfo_screenheight()
        except tk.TclError:
            screen_w, screen_h = 1280, 800
        width = min(DEFAULT_WIDTH, max(MIN_WIDTH, screen_w - 2 * EDGE_MARGIN))
        height = min(DEFAULT_HEIGHT, max(MIN_HEIGHT, screen_h - TOP_MARGIN - EDGE_MARGIN))
        x = max(0, screen_w - width - EDGE_MARGIN)
        y = TOP_MARGIN
        self._placement.place(self._placement.fit(self._placement.bounds or (x, y, width, height)))

    def _apply_initial_layout(self):
        """在自动模式下按当前尺寸确定分隔条位置；只移动分隔条，不重建控件。"""
        if self._closed or not self._sash_auto:
            return
        paned = self._paned
        try:
            if not paned.winfo_ismapped():
                return
            wide = self._layout == 'wide'
            span = paned.winfo_width() if wide else paned.winfo_height()
            if span <= 1:
                return
            ratio = self._placement.split_ratios.get(self._layout)
            paned.sashpos(0, round(span * ratio) if ratio is not None else self._layout_sash_size(span))
        except tk.TclError:
            return
        if not self._initial_focus_done:
            self._initial_focus_done = True
            self._focus_detail()

    def _apply_layout(self, initial=False, *, restore_bounds=True):
        wide = self._layout == 'wide'
        px = self._px
        root = self.root
        # The same list, notebook and quota canvases are moved in the grid.
        flipped = wide and self._placement.wide_flipped
        rail_col, body_col = (1, 0) if flipped else (0, 1)
        root.columnconfigure(rail_col, weight=int(not wide), minsize=px(126) if wide else 0)
        root.columnconfigure(body_col, weight=int(wide), minsize=0)
        root.rowconfigure(2, weight=0)
        self._bar.grid(row=1, column=rail_col, sticky='ew')
        self._quota_strip.arrange(wide)
        if wide:
            self._quota_strip.grid(row=2, column=rail_col, rowspan=2, sticky='nsew',
                                  padx=(px(3), px(6)) if flipped else (px(6), px(3)), pady=(0, px(6)))
            body = dict(row=1, column=body_col, rowspan=3, sticky='nsew',
                        padx=(px(6), px(3)) if flipped else (px(3), px(6)), pady=(px(6), px(6)))
        else:
            self._quota_strip.grid(row=2, column=0, rowspan=1, sticky='ew',
                                  padx=px(6), pady=(0, px(5)))
            body = dict(row=3, column=0, rowspan=1, sticky='nsew',
                        padx=px(6), pady=(0, px(5)))
        self._paned.grid(**body)
        if self._quota_open:
            self._quota_panel.grid(**body)
            self._quota_panel.tkraise()
        self._statusbar.grid_configure(columnspan=2 if wide else 1)
        if not self._placement.statusbar:
            self._statusbar.grid_remove()

        self._tree.set_max_columns(1 if wide else None)
        self._paned.set_orientation(wide, minimum=self._layout_minimum(), flipped=flipped)
        minimum = (px(WIDE_MIN_WIDTH), px(460)) if wide else (MIN_WIDTH, MIN_HEIGHT)
        self._placement.minimum = minimum
        root.minsize(*minimum)
        if initial:
            self._place_window()
        elif restore_bounds and root.winfo_ismapped():
            current = self._placement.current()
            rect = self._placement.layout_bounds.get(self._layout)
            if rect is None:
                x, y, w, h = current
                rect = (x, y, max(px(1040), w) if wide else min(px(460), w), h)
            self._placement.place(self._placement.fit(rect))
        self._sash_auto = True
        self._paned.after_idle(self._apply_initial_layout)

    def _set_layout(self, layout):
        """切换布局（托盘「设置 → 布局」调用）：重排后立即持久化。"""
        if self._closed:
            return
        layout = normalize_layout(layout)
        if self._layout == layout:
            return
        self._remember_split()
        self._placement.save()
        self._layout = layout
        self._placement.layout = layout
        self._apply_layout()
        self._placement.schedule_save()
        self._set_status('宽屏布局' if layout == 'wide' else '窄屏布局', COLOR_HINT)

    def _schedule_glass(self, _event=None):
        """窗口材质只能在可见后应用，因此把首次调用延到 Map。"""
        if self._glass_shown or self._closed:
            return
        try:
            if not self.root.winfo_ismapped():
                return
        except tk.TclError:
            return
        self._glass_shown = True
        self._apply_glass()

    def _apply_glass(self):
        if not self.root.winfo_ismapped():
            return
        enabled = self._placement.glass
        if not apply_glass(self.root, enabled, self._placement.glass_transparency) and enabled:
            apply_glass(self.root, False)
            self._placement.glass = False
            self._placement.save()
            self._set_status('Windows 未启用磨砂，已使用深色背景。', COLOR_HINT)

    def _show_transparency(self):
        if not self._placement.glass:
            return
        self._bring_forward()
        if self._transparency_dialog is not None:
            self._transparency_dialog.lift()
            self._transparency_scale.focus_force()
            return

        dialog = tk.Toplevel(self.root)
        self._transparency_dialog = dialog
        dialog.withdraw()
        dialog.title('磨砂透明度')
        dialog.transient(self.root)
        if sys.platform == 'win32':
            dialog.attributes('-toolwindow', True)
        dialog.resizable(False, False)
        panel = ttk.Frame(dialog, padding=self._px(10))
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text='磨砂透明度').grid(row=0, column=0, sticky='w')
        value = self._placement.glass_transparency
        self._transparency_label = ttk.Label(panel, text=f'{value}%')
        self._transparency_label.grid(row=0, column=1, sticky='e')
        scale = tk.Scale(panel, from_=0, to=100, resolution=1, orient='horizontal',
                         length=self._px(230), showvalue=False, takefocus=True,
                         bg=UI_BG, fg=COLOR_NORMAL, activebackground=UI_TEAL,
                         troughcolor=UI_LINE, highlightthickness=1, highlightbackground=UI_BG,
                         highlightcolor=UI_TEAL, bd=0, sliderrelief='flat', sliderlength=self._px(16))
        scale.set(value)
        scale.configure(command=self._preview_transparency)
        scale.grid(row=1, column=0, columnspan=2, sticky='ew', pady=self._px(4))
        self._transparency_scale = scale
        ttk.Label(panel, text='更深').grid(row=2, column=0, sticky='w')
        ttk.Label(panel, text='更透').grid(row=2, column=1, sticky='e')
        dialog.protocol('WM_DELETE_WINDOW', self._close_transparency)
        dialog.bind('<Escape>', lambda _e: self._close_transparency())
        dialog.update_idletasks()

        bounds = self._placement.current()
        x, y, width, height = bounds
        left, top, right, bottom = work_area(bounds, (0, 0, dialog.winfo_screenwidth(),
                                                      dialog.winfo_screenheight()))
        pw, ph = dialog.winfo_reqwidth(), dialog.winfo_reqheight() + self._px(32)
        gap = self._px(8)
        x = max(left, min(x + width - pw - gap, right - pw - gap))
        below = y + height + gap
        y = below if below + ph <= bottom else max(top, y - ph - gap)
        dialog.geometry(f'+{x}+{y}')
        dialog.deiconify()
        scale.focus_force()

    def _preview_transparency(self, raw):
        value = int(raw)
        if not self._placement.glass or self._placement.glass_transparency == value:
            return
        self._placement.glass_transparency = value
        self._transparency_label.configure(text=f'{value}%')
        self._apply_glass()
        self._placement.schedule_save()

    def _close_transparency(self):
        if self._transparency_dialog is not None:
            self._preview_transparency(self._transparency_scale.get())
            self._transparency_dialog.destroy()
            self._transparency_dialog = None
            self._placement.save()

    def _resize_summary(self, event):
        if event.width != self._summary_width:
            self._summary_width = event.width
            if self._summary_task is not None:
                self._render_summary(self._summary_task)

    def _size_summary(self):
        summary = self._summary
        if not summary.winfo_ismapped():
            return
        pixels = int(summary.tk.call(summary, 'count', '-update', '-ypixels', '1.0', 'end'))
        line = int(summary.tk.call('font', 'metrics', self._ui_font, '-linespace'))
        height = max(1, min(12, math.ceil(pixels / line)))
        if int(summary['height']) != height:
            summary.configure(height=height)

    def _add_tab(self, notebook, name: str):
        frame = tk.Frame(notebook, background=UI_CARD)
        frame.grid_rowconfigure(0, weight=0)
        frame.grid_rowconfigure(1, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        tk.Frame(frame, height=1, background=UI_RULE).grid(row=0, column=0, columnspan=2, sticky='ew')
        text = ReadOnlyText(frame, background=UI_CARD, foreground=COLOR_NORMAL,
                            font=self._detail_font,
                            padx=self._px(12), pady=self._px(8),
                            spacing1=self._px(1), spacing2=self._px(3), spacing3=self._px(3),
                            selectbackground=UI_SELECT, selectforeground=COLOR_NORMAL,
                            inactiveselectbackground=UI_SELECT,
                            insertwidth=0)
        text.grid(row=1, column=0, sticky='nsew')
        vsb = ttk.Scrollbar(frame, orient='vertical', command=text.yview)
        vsb.grid(row=1, column=1, sticky='ns', pady=self._px(2))
        text.configure(yscrollcommand=vsb.set)
        notebook.add(frame, text=name)
        text._tab_name = name  # 便于查找
        return text

    def _setup_tray(self):
        if self._options.get('no_tray'):
            self._tray_available = False
            return
        tray = TrayIcon(self._post_ui, self._menu_state)
        if tray.start():
            self._tray = tray
            self._tray_available = True
        else:
            self._tray_available = False
            _log('托盘未启用：%s' % (tray._error or '未知原因'))

    def _bind_shortcuts(self):
        for widget in (self.root, *self._texts):
            widget.bind('<Control-f>', self._open_search)
            widget.bind('<Control-F>', self._open_search)
            # Ctrl+1/2/3 直达 请求/结果/时间线，并把键盘焦点交给该页。
            for index in range(3):
                widget.bind('<Control-Key-%d>' % (index + 1),
                            lambda _e, i=index: self._show_tab(i))
        self.root.bind('<Escape>', self._close_search)
        self.root.bind('<F5>', lambda _e: self._on_refresh())
        self.root.bind('<Control-q>', lambda _e: self._shutdown())
        self.root.bind('<Alt-F4>', lambda _e: self._shutdown())

    # ------------------------------------------------------------------
    # 后台线程与轮询
    # ------------------------------------------------------------------
    def _start_worker(self):
        worker = BackendWorker(self._factory, self._generation, self._out_queue,
                               reply_store=self._options.get('reply_store'))
        self._worker = worker
        self._pending_generation = None
        self._pending_since = None
        worker.start()

    def _schedule_poll(self, immediate: bool = False):
        if self._closed:
            return
        delay = 10 if immediate else self._interval_ms
        self._poll_after = self.root.after(delay, self._on_poll_tick)

    def _on_poll_tick(self):
        self._poll_after = None
        if self._closed:
            return
        try:
            self._maybe_request_poll()
        finally:
            self._schedule_poll()

    def _maybe_request_poll(self):
        now = time.monotonic()
        if self._pending_since is None:
            worker = self._worker
            if worker is not None and worker.is_alive():
                self._pending_since = now
                self._pending_generation = worker.generation
                worker.request_poll()
        else:
            stuck_for = now - self._pending_since
            if stuck_for >= STUCK_SECONDS:
                self._show_stuck(stuck_for)

    def _show_stuck(self, stuck_for: float):
        self._set_status('后端无响应已 %d 秒，界面仍可操作；可点“重连”重建连接。'
                         % int(stuck_for), COLOR_WARN)
        self._update_meta()

    def _schedule_drain(self):
        if self._closed:
            return
        self._drain_after = self.root.after(120, self._drain_queues)

    def _drain_queues(self):
        self._drain_after = None
        if self._closed:
            return
        try:
            self._bindings.drain()
            if self._quota and self._quota.tick():
                self._draw_quota()
            while True:
                try:
                    result = self._out_queue.get_nowait()
                except queue.Empty:
                    break
                self._handle_result(result)
            while True:
                try:
                    action = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                self._handle_ui_action(action)
        except Exception:
            self._on_tk_error(*sys.exc_info())
        finally:
            self._schedule_drain()

    def _post_ui(self, action: str):
        """任何非界面线程都只能通过该入口请求界面动作。"""
        try:
            self._ui_queue.put(action)
        except Exception:
            pass

    def _menu_state(self, action):
        if action.startswith('days_') and action != 'days_custom':
            return self._placement.activity_days == (1/24 if action == 'days_hour' else int(action[5:]))
        if action.startswith('minimum_') and action != 'minimum_custom':
            return self._placement.minimum_projects == int(action[8:])
        return {'lock': self._placement.locked, 'toggle_top': self._topmost_value,
                'all_history': self._all_history,
                'statusbar': self._placement.statusbar, 'quota': self._quota_open,
                'wide_standard': not self._placement.wide_flipped, 'wide_flipped': self._placement.wide_flipped,
                'layout_wide': self._layout == 'wide', 'layout_narrow': self._layout != 'wide',
                'glass': bool(self._placement.glass)}.get(action, False)

    def _handle_ui_action(self, action: str):
        if self._closed:
            return
        if action == 'show':
            self._bring_forward()
        elif action == 'all_history':
            self._all_history = not self._all_history
            self._open_projects.clear()
            self._filter_changed()
        elif action.startswith(('days_', 'minimum_')):
            kind, value = action.split('_', 1)
            days = kind == 'days'
            field = 'activity_days' if days else 'minimum_projects'
            if value == 'custom':
                ask = simpledialog.askfloat if days else simpledialog.askinteger
                value = ask('首页显示范围', '最近活跃天数' if days else '至少显示项目数',
                            initialvalue=getattr(self._placement, field), minvalue=1/24 if days else 0,
                            maxvalue=3650 if days else 1000, parent=self.root)
                if value is None:
                    return
            else:
                value = 1/24 if value == 'hour' else int(value)
            setattr(self._placement, field, value)
            self._all_history = False
            self._open_projects.clear()
            self._placement.save()
            self._filter_changed()
        elif action == 'lock':
            self._placement.set_locked(not self._placement.locked)
        elif action == 'statusbar':
            self._placement.statusbar = not self._placement.statusbar
            if self._placement.statusbar:
                self._statusbar.grid()
            else:
                self._statusbar.grid_remove()
            self._placement.save()
        elif action == 'phone':
            self._notebook.select(self._phone.frame)
            self._phone.show()
        elif action == 'quota':
            self._toggle_quota()
        elif action in ('wide_standard', 'wide_flipped'):
            flipped = action == 'wide_flipped'
            if flipped != self._placement.wide_flipped:
                self._placement.wide_flipped = flipped
                if self._layout == 'wide':
                    self._remember_split()
                    self._apply_layout(restore_bounds=False)
                self._placement.save()
        elif action in ('layout_wide', 'layout_narrow'):
            self._set_layout(action.split('_', 1)[1])
        elif action == 'transparency':
            self._show_transparency()
        elif action == 'glass':
            self._close_transparency()
            self._placement.glass = not self._placement.glass
            self._placement.save()
            self._apply_glass()
            self._set_status('%s：%s' % (GLASS_LABEL, '开' if self._placement.glass else '关'),
                             COLOR_HINT)
        elif action == 'refresh':
            self._on_refresh()
        elif action == 'reconnect':
            self._on_reconnect()
        elif action == 'toggle_top':
            self._topmost.set(not bool(self._topmost.get()))
            self._on_toggle_topmost()
        elif action == 'quit':
            self._shutdown()

    def _handle_result(self, result: PollResult):
        if result.generation != self._generation:
            _log('忽略旧连接结果 generation=%d（当前 %d）'
                 % (result.generation, self._generation))
            return
        self._pending_since = None
        self._pending_generation = None

        if result.ok:
            self._consecutive_failures = 0
            self._last_ok_at = result.at
            self._last_error = ''
            self._apply_tasks(result.tasks)
            self._set_status(result.error or '每 %.0f 秒刷新' % (self._interval_ms / 1000.0),
                             COLOR_WARN if result.error else COLOR_GOOD)
        else:
            self._consecutive_failures += 1
            self._last_error = result.error
            self._set_status('后端异常：%s' % self._first_line(result.error),
                             COLOR_BAD)
            if not self._tasks:
                self._render_empty_error(result.error)
        self._phone.refresh()
        self._update_meta(result)

    @staticmethod
    def _first_line(text: str) -> str:
        for line in (text or '').splitlines():
            if line.strip():
                return line.strip()
        return '未知错误'

    # ------------------------------------------------------------------
    # 数据渲染
    # ------------------------------------------------------------------
    def _open_search(self, _event=None):
        self._search.grid(row=2, column=0, columnspan=2, sticky='ew', padx=self._px(5), pady=self._px(3))
        if self._quota_open:
            self._toggle_quota()
        self._search.focus_set()
        self._search.selection_range(0, 'end')
        return 'break'

    def _close_search(self, _event=None):
        if self._search.winfo_manager():
            self._search.grid_remove()
            self._query.set('')
            self._tree.focus_set()
            return 'break'
        if _event is None:
            return None
        # Esc 逐层返回：先收起额度明细，再从详情回到任务卡片。
        if self._quota_open:
            self._toggle_quota()
            self._tree.focus_set()
            return 'break'
        try:
            focused = self.root.focus_get()
        except (KeyError, tk.TclError):
            focused = None
        if focused in self._texts:
            self._tree.focus_set()
            return 'break'
        return None

    def _show_tab(self, index):
        if self._quota_open:
            self._toggle_quota()
        self._notebook.select(index)
        if index == 2:
            self._timeline.ensure_cursor()
        self._focus_detail()
        return 'break'

    def _filter_changed(self, *_):
        self._apply_tasks(self._tasks)
        self._update_meta()

    def _on_list_header_configure(self, event):
        if event.width > 1 and event.width != self._list_header_width:
            self._list_header_width = event.width
            self._layout_list_header()

    def _layout_list_header(self):
        px = self._px
        avail = self._list_header_width
        if avail <= 1:
            try:
                avail = self._list_header.winfo_width()
            except tk.TclError:
                avail = 0
        unread_vis = self._unread_visible
        hidden_vis = self._hidden_visible
        dispatch_vis = any(t.dispatch for t in self._tasks)
        has_actions = unread_vis or hidden_vis or dispatch_vis
        text = self._list_count.cget('text') or ''
        count_w = (self._list_count_font.measure(text) + px(6)) if text else 0
        gap_btns = px(4) if (unread_vis and hidden_vis) else 0
        actions_w = ((self._unread_jump.winfo_reqwidth() if unread_vis else 0)
                     + gap_btns
                     + (self._hidden_switch.winfo_reqwidth() if hidden_vis else 0))
        dispatch_w = self._dispatch_btn.winfo_reqwidth() + px(4) if dispatch_vis else 0
        separate = dispatch_vis and avail > 1 and actions_w + dispatch_w + px(12) > avail
        actions_w += dispatch_w
        single_need = px(10) + count_w + px(6) + actions_w + px(6)
        stacked = bool(has_actions and avail > 1 and single_need > avail)
        full_budget = max(1, avail - px(20)) if avail > 1 else 0
        wrap_w = full_budget if (avail > 1 and (stacked or not has_actions) and count_w > full_budget) else 0
        state = (stacked, unread_vis, hidden_vis, wrap_w, dispatch_vis, separate)
        if state == self._list_header_layout:
            return
        self._list_header_layout = state

        if unread_vis:
            self._unread_jump.grid(row=0, column=0, sticky='w',
                                   padx=(0, px(4) if hidden_vis else 0))
        else:
            self._unread_jump.grid_remove()
        if hidden_vis:
            self._hidden_switch.grid(row=0, column=1, sticky='w')
        else:
            self._hidden_switch.grid_remove()

        if dispatch_vis:
            self._dispatch_btn.grid(row=int(separate), column=0 if separate else 2,
                                    columnspan=3 if separate else 1, sticky='w', padx=(px(4), 0))
        else:
            self._dispatch_btn.grid_remove()
        self._list_count.configure(wraplength=wrap_w)
        if not has_actions:
            self._header_actions.grid_remove()
            self._list_count.grid(row=0, column=0, columnspan=2, sticky='ew',
                                  padx=(px(10), px(10)), pady=(px(5), px(4)))
        elif stacked:
            self._list_count.grid(row=0, column=0, columnspan=2, sticky='ew',
                                  padx=(px(10), px(10)), pady=(px(5), px(1)))
            self._header_actions.grid(row=1, column=0, columnspan=2, sticky='w',
                                      padx=(px(6), px(6)), pady=(0, px(4)))
        else:
            self._list_count.grid(row=0, column=0, columnspan=1, sticky='w',
                                  padx=(px(10), px(6)), pady=(px(5), px(4)))
            self._header_actions.grid(row=0, column=1, columnspan=1, sticky='e',
                                      padx=(0, px(6)), pady=(px(3), px(3)))

    def _update_unread_jump(self):
        count = len(self._tree.unread)
        self._unread_visible = bool(count)
        if count:
            self._unread_jump.configure(text=f'{count} 条未读 ›')
        self._layout_list_header()

    def _jump_unread(self):
        if not self._tree.unread:
            return
        key = min(self._tree.unread, key=lambda k: (self._by_id[k].receipt_time, k))
        if key not in self._tree.records:
            self._open_projects.add(_project_key(self._by_id[key].cwd))
            self._close_search()
        if self._quota_open:
            self._toggle_quota()
        self._tree.reveal(key)
        self._tree._activate(key)
        if self._notebook.select()==str(self._binding_text.master) and self._selected_id==key:
            self._notebook.select(self._result_text.master)
            self._result_text.yview_moveto(0)
            self._read_visible_result()

    def _apply_tasks(self, tasks):
        self._tasks = list(tasks)
        self._by_id = {}
        eligible = {}
        cards = {}
        pinned = set()
        hidden_count = 0
        unread = set()
        used = set()
        query = self._query.get().strip().casefold()
        now = time.time()
        for index, task in enumerate(self._tasks):
            key = task.id or ('row-%d' % index)
            while key in used:
                key = '%s#%d' % (key, index)
            used.add(key)
            self._by_id[key] = task
            prefs = self._placement.card_prefs
            if task.source_id and key != task.source_id and key in prefs:
                # Carry an edit made on an in-flight process card to its durable host ID.
                prefs[task.source_id] = {**prefs.pop(key), **prefs.get(task.source_id, {})}
                self._placement.schedule_save()
            pref = prefs.get(task.source_id or key, {})
            hidden = pref.get('hidden', False)
            hidden_count += int(hidden)
            if hidden != self._show_hidden:
                continue
            if pref.get('pinned'):
                pinned.add(key)
            eligible[key] = task
        home_keys = _home_tasks(eligible, pinned, now, self._placement.activity_days,
                                self._placement.minimum_projects)
        self._older_counts = Counter(_project_key(t.cwd) for k,t in eligible.items() if k not in home_keys)
        for key, task in eligible.items():
            project_key = _project_key(task.cwd)
            if not (key in home_keys or project_key in self._open_projects or
                    self._all_history or self._show_hidden or query):
                continue
            pref = self._placement.card_prefs.get(task.source_id or key, {})
            style = _status_style(task.status)
            completed = (task.status in ('已返回发起端', '发起端已答复') or
                         (task.direct_agy and task.status == '执行端已回复'))
            if (completed and task.result and task.receipt_time is not None
                    and task.receipt_time >= self._placement.receipts_since
                    and (task.source_id or key) not in self._placement.read_receipts):
                unread.add(key)
            title = pref.get('name') or ' '.join((task.title or '').split()) or '（无标题）'
            project = PureWindowsPath(task.cwd).name if task.cwd else ''
            if query and not any(query in (field or '').casefold() for field in
                                 (task.direction, project, task.cwd, title, task.title, task.requested_model, task.reported_model,
                                  task.prompt, task.result, 'agy CLI' if task.direct_agy else '')):
                continue
            # 时间放在方向前：窄卡片截断时先省略方向尾部，时间始终可见。
            meta = '%s  ·  %s' % (_card_time(task, now), _direction_cell(task.direction))
            cards[key] = (task.status or '—', meta, ('★ ' if key in pinned else '') + title,
                          task.reported_model or ('指定 · ' + task.requested_model if task.requested_model else '模型未报告'),
                          style, project)
        self._hidden_visible = bool(hidden_count or self._show_hidden)
        if self._hidden_visible:
            self._hidden_switch.configure(text='返回列表' if self._show_hidden else f'已收起 {hidden_count}')
        cards = dict(sorted(cards.items(), key=lambda item: item[0] not in pinned))
        self._children = {}
        for record in self._tasks:
            if record.parent_id in self._by_id:
                self._children.setdefault(record.parent_id, []).append(record)
        self._chain_roots = _chain_roots(self._by_id)
        grouped, steps = {}, {}
        for key, root in self._chain_roots.items():
            if key == root:
                owner = self._by_id[root].codex_chat or 'task:' + root
                grouped.setdefault(owner, []).append(root)
            else:
                steps.setdefault(root, []).append(key)
        groups,round_numbers = {},{}
        def dispatch_order(key):
            task = self._by_id[key]
            return task.dispatched_at or 0, task.source_id or key
        for owner, roots in grouped.items():
            visible = []
            for number, root in enumerate(sorted(roots, key=dispatch_order), 1):
                # Expanded members are drawn in reverse order: show the root before its steps.
                for k in [*sorted(steps.get(root, ()), key=dispatch_order, reverse=True), root]:
                    if k in cards:
                        visible.append(k)
                        round_numbers[k] = number
            if visible:
                groups[owner] = tuple(visible)
        titles = dict(group_titles([g for g in groups if not g.startswith('task:')])) if not self._options.get('mock') else {}
        for gid in groups:
            if gid.startswith('task:'):
                root = gid[5:]
                titles[gid] = self._display_title(self._by_id[root])
        for key in cards:
            if self._chain_roots[key] != key:
                status, meta, title, *rest = cards[key]
                cards[key] = (status, meta, '↳ ' + title, *rest)
            elif key in steps:
                status, meta, *rest = cards[key]
                cursor = key
                visited = {key}
                while self._children.get(cursor):
                    children = self._children[cursor]
                    if len(children) != 1:
                        meta += f' · {len(steps[key])} 个子步骤'
                        break
                    child = children[0]
                    source, separator, target = child.direction.partition(' → ')
                    if child.id in visited or not separator or not meta.endswith(' → ' + source):
                        break
                    meta += ' → ' + target
                    cursor = child.id
                    visited.add(cursor)
                cards[key] = (status, meta, *rest)
        self._tree.set_records(cards, groups, searching=bool(query), round_numbers=round_numbers,
                               group_titles=titles)
        self._tree.set_unread(unread)
        self._update_unread_jump()

        has_tasks = bool(cards)
        if has_tasks:
            self._empty_hint.place_forget()
        else:
            self._empty_hint.configure(text='没有匹配的任务' if query else '当前范围内暂无可见任务')
            self._empty_hint.place(relx=0.5, rely=0.5, anchor='center')

        if not has_tasks:
            self._selected_id = None
            self._history_button.grid_remove()
            self._render_empty_state('没有匹配的任务。' if query else '当前范围内暂无可见任务。')
            return

        selected = self._tree.selected or next(iter(cards))
        if self._selected_id != selected:
            self._title_expanded = False
        self._tree.selection_set(selected)
        self._selected_id = selected
        task = self._by_id[selected]
        self._render_detail(task, force=False)
        if selected in unread and self.root.focus_displayof() is self._result_text:
            self._read_visible_result()

    def _toggle_project_history(self):
        task = self._selected_task()
        if task is None:
            return
        project = _project_key(task.cwd)
        closing = project in self._open_projects
        before = set(self._tree.records)
        if closing:
            self._open_projects.remove(project)
        else:
            self._open_projects.add(project)
        self._filter_changed()
        candidates = [k for k in self._tree.records if _project_key(self._by_id[k].cwd) == project
                      and (closing or k not in before)]
        if candidates:
            key = max(candidates, key=lambda k: self._by_id[k].started or 0)
            self._tree.reveal(key)
            self._tree._activate(key)

    def _render_empty_state(self, message='当前范围内暂无可见任务。'):
        self._bindings.show()
        self._rendered_signature = None
        self._render_chain(None, [])
        self._summary_set_plain(message)
        self._plain(self._prompt_text, '（无任务可选）')
        self._plain(self._result_text, '（无任务可选）')
        self._plain(self._events_text, '（无任务可选）')

    def _render_empty_error(self, error: str):
        self._rendered_signature = None
        self._render_chain(None, [])
        self._summary_set_plain('后端不可用，暂时没有任务数据。')
        message = '后端异常：\n%s\n\n（界面仍可使用；后端恢复后点“重连”。）' % error
        self._plain(self._prompt_text, message)
        self._plain(self._result_text, message)
        self._plain(self._events_text, message)

    def _summary_set_plain(self, text: str):
        self._results.render('', '', '')
        self._timeline.clear()
        summary = self._summary
        summary.delete('1.0', 'end')
        self._summary_task = None
        summary.insert('1.0', text, ('val',))
        summary.configure(height=2)

    def _plain(self, widget, text: str):
        widget.delete('1.0', 'end')
        widget.insert('1.0', text, ('plain',))

    def _render_detail(self, task: TaskRecord, force: bool = False):
        self._bindings.show()
        project = _project_key(task.cwd)
        older = self._older_counts.get(project, 0)
        if older and not (self._show_hidden or self._all_history or self._query.get().strip()):
            self._history_button.configure(text='收起较早任务' if project in self._open_projects
                                           else f'查看较早的 {older} 项任务')
            self._history_button.grid(row=2, column=0, columnspan=2, sticky='ew')
        else:
            self._history_button.grid_remove()
        chain = self._chain_rows(task)
        signature = (task.signature(), self._display_title(task), self._selected_id in self._tree.unread,
                     tuple((depth, row.id, row.status, row.id in self._tree.unread, self._display_title(row))
                           for depth, row in chain))
        if not force and signature == self._rendered_signature:
            return
        self._rendered_signature = signature

        self._render_summary(task)
        self._render_texts(task)
        self._render_chain(task, chain)

    def _chain_rows(self, task):
        node = task
        seen = set()
        while node.parent_id in self._by_id and node.parent_id not in seen:
            seen.add(node.id)
            node = self._by_id[node.parent_id]
        if node is task and not self._children.get(node.id):
            return []
        stack, rows, seen = [(0, node)], [], set()
        while stack:
            depth, row = stack.pop()
            if row.id in seen:
                continue
            seen.add(row.id)
            rows.append((depth, row))
            children = sorted(self._children.get(row.id, ()), key=lambda t: t.started or 0, reverse=True)
            stack.extend((depth+1, child) for child in children)
        return rows

    def _render_chain(self, task, rows):
        text = self._chain_text
        text.delete('1.0', 'end')
        self._chain_targets = {}
        if not rows:
            self._notebook.hide(self._chain_page)
            return
        self._notebook.add(self._chain_page, text='派单链')
        for index, (depth, row) in enumerate(rows):
            start = int(text.index('end-1c').split('.')[0])
            level = min(depth, 8)
            is_current = row.id == task.id
            unread = row.id in self._tree.unread
            style = 'unread' if unread else _status_style(row.status)
            paint = self._tree.palette[style]
            status_text = task_status_text(row.status or '—', paint, unread)
            bg = ('chain_current_bg',) if is_current else ()
            head_tags = (f'chain_d{level}', 'chain_first' if index == 0 else 'chain_node') + bg
            title_tags = (f'chain_td{level}', 'chain_title') + bg
            if depth:
                text.insert('end', '↳ ', head_tags + ('chain_branch',))
            text.insert('end', _direction_cell(row.direction) + ' · ', head_tags + ('chain_meta',))
            text.insert('end', status_text + '\n', head_tags + (f'chain_st_{style}',))
            text.insert('end', self._display_title(row) + '\n',
                        title_tags + (('chain_current',) if is_current else ('chain_link',)))
            for line in range(start, int(text.index('end-1c').split('.')[0])):
                self._chain_targets[line] = row.id
        text.tag_raise('sel')

    def _chain_press_at(self, event):
        try:
            had_sel = bool(self._chain_text.tag_ranges('sel'))
        except tk.TclError:
            had_sel = False
        self._chain_press = (event.x, event.y, had_sel)

    def _chain_motion(self, event):
        try:
            line = int(self._chain_text.index(f'@{event.x},{event.y}').split('.')[0])
        except (tk.TclError, ValueError):
            line = -1
        key = self._chain_targets.get(line)
        want = 'hand2' if key and key != self._selected_id and key in self._by_id else 'xterm'
        if self._chain_text.cget('cursor') != want:
            self._chain_text.configure(cursor=want)

    def _chain_click(self, event):
        press, self._chain_press = self._chain_press, None
        if press is not None:
            if press[2] or max(abs(event.x - press[0]), abs(event.y - press[1])) > self._px(3):
                return
            try:
                if self._chain_text.tag_ranges('sel'):
                    return
            except tk.TclError:
                pass
        line = int(self._chain_text.index(f'@{event.x},{event.y}').split('.')[0])
        self._open_task(self._chain_targets.get(line), history=False)

    def _dispatch_summary(self):
        from monitor_dispatch import show_dispatch
        return show_dispatch(self.root,self._tasks,self._selected_id,self._open_task)

    def _open_task(self, key, history=True):
        if not key or key == self._selected_id or key not in self._by_id:
            return
        task = self._by_id[key]
        if key not in self._tree.records:
            self._show_hidden = bool(self._placement.card_prefs.get(task.source_id or key, {}).get('hidden'))
            self._open_projects.add(_project_key(task.cwd))
            if history:
                self._all_history = True
            self._query.set('')
            self._filter_changed()
        self._tree.reveal(key)
        self._tree._activate(key)

    def _render_summary(self, task: TaskRecord):
        summary = self._summary
        summary.delete('1.0', 'end')
        self._summary_task = task
        # Tabs are absolute pixel positions. Reserve a gutter only if both values fit.
        actual_w = self._summary_width if self._summary_width > 1 else summary.winfo_width()
        width = max(1, actual_w - 2 * int(summary['padx']) - self._px(4))
        key_width = max(self._px(58), int(summary.tk.call('font', 'measure', self._small_font, '指定型号')) + self._px(8))
        half = width // 2
        summary.configure(tabs=(key_width, max(key_width + 1, half), max(key_width + 2, half + key_width)))
        summary.tag_configure('field', lmargin2=key_width, spacing1=self._px(1))

        def add(text, tag):
            summary.insert('end', text, (tag, 'field'))

        def pair(left, right, min_pair_width=0):
            def fits(cell, available):
                _, value, tag = cell
                font = summary.tag_cget(tag, 'font') or self._ui_font
                return int(summary.tk.call('font', 'measure', font, value)) + key_width + self._px(10) <= available

            together = width >= min_pair_width and fits(left, half) and fits(right, width - half)
            for i, (label, value, tag) in enumerate((left, right)):
                summary.insert('end', '\t' if i and together else '\n')
                add(label, 'key')
                add('\t', 'val')
                add(value, tag)

        title = self._display_title(task)
        line1, line2, foldable = wrap_two_lines(self._title_measure, title, width, width)
        if foldable and not self._title_expanded:
            shown = line1 + '\n' + line2
        else:
            shown = title
        summary.insert('end', shown, ('title', 'fold') if foldable else ('title',))
        unread = self._selected_id in self._tree.unread
        style = 'unread' if unread else _status_style(task.status)
        pair(('状态', task_status_text(task.status or '—', self._tree.palette[style], unread), style),
             ('方向', _direction_cell(task.direction), 'dir'))
        pair(('实际模型', task.reported_model or '未报告', 'model' if task.reported_model else 'note'),
             ('指定型号', task.requested_model or '未指定（默认）', 'requested' if task.requested_model else 'note'),
             min_pair_width=self._px(480))
        started = _clock(task.started)
        if task.started is not None and task.updated is not None:
            started += '  ·  ' + _duration(task.updated - task.started)
        tail = _clock(task.updated) + '  ·  %d 条事件' % len(task.events or ())
        if task.activity and task.activity != task.status:
            tail += '  ·  ' + task.activity
        pair(('开始', started, 'val'), ('更新', tail, 'val'))
        if task.dispatch:
            from monitor_dispatch import fields
            data = fields(task.dispatch)
            for i in (0,2):
                pair((*data[i], 'val'), (*data[i+1], 'val'))
        self._size_summary()
        summary.see('1.0')

    def _press_title(self, event):
        self._title_press = (event.x, event.y)

    def _toggle_title(self, event):
        start, self._title_press = self._title_press, None
        if (self._summary_task is not None and start is not None and
                max(abs(event.x - start[0]), abs(event.y - start[1])) <= self._px(3)):
            self._title_expanded = not self._title_expanded
            self._render_summary(self._summary_task)

    def _render_texts(self, task: TaskRecord):
        prompt = task.prompt if task.prompt else '（后端未提供请求内容）'
        self._set_text(self._prompt_text, prompt)

        source = '回执'
        if task.direct_agy:
            source = 'agy 执行端回复'
        elif task.status == '发起端已答复':
            source = '发起端答复'
        elif task.receipt_error and task.result != task.receipt_error:
            source = '执行端回复' if task.status == '执行端已回复' else '执行记录'
        observed = tuple(dict.fromkeys(note for _, note in task.events if note.startswith('已写入修改 · ')))
        notice = '已取消 · 执行端未生成最终答复' if task.status == '已取消' and not task.result.strip() else ''
        self._results.render(task.id, task.result, task.cwd, source, observed=observed, empty_notice=notice)
        self._timeline.render(task)

    def _open_result_file(self, path):
        path = Path(path)
        if not path.is_absolute() or str(path).startswith('\\\\') or not path.is_file():
            self._set_status('本地文件不存在或无法打开。', COLOR_WARN)
            self.root.bell()
            return
        try:
            ext = path.suffix.lower()
            if ext in {'.doc', '.docx', '.xlsx', '.ppt', '.pptx', '.pdf', '.png', '.jpg', '.jpeg',
                       '.gif', '.tif', '.tiff', '.bmp'}:
                os.startfile(str(path))
            elif ext in {'.py','.pyw','.txt','.md','.json','.csv','.ps1','.yaml','.yml',
                         '.js','.ts','.cpp','.c','.h','.m','.tex','.log','.xml','.html','.css'}:
                subprocess.Popen([os.path.join(os.environ['SystemRoot'], 'System32', 'notepad.exe'), str(path)])
            else:
                subprocess.Popen([os.path.join(os.environ['SystemRoot'], 'explorer.exe'), '/select,', str(path)])
        except OSError as error:
            self._set_status(f'打开文件失败：{error}', COLOR_WARN)
            self.root.bell()

    def _set_text(self, widget: ReadOnlyText, text: str):
        """相同文本保留选区；有更新时维持原来可见的文本位置。"""
        text = _clip(text)
        if widget.get('1.0', 'end-1c') == text:
            return
        top = widget.index('@0,0')
        widget.delete('1.0', 'end')
        widget.insert('1.0', text)
        widget.yview(top)

    def _update_meta(self, result=None):
        parts = []
        if result is not None and result.ok:
            parts.append('更新 %s' % _clock(result.at))
            if result.elapsed:
                parts.append('耗时 %.2f 秒' % result.elapsed)
        if self._last_ok_at is not None:
            age = time.time() - self._last_ok_at
            if age > STUCK_SECONDS:
                parts.append('已 %s 无新数据' % _duration(age))
        roots = getattr(self, '_chain_roots', {})
        visible = {roots.get(key, key) for key in self._tree.records}
        projects = {_project_key(self._by_id[k].cwd) for k in visible if self._by_id[k].cwd}
        active = len(visible.intersection(roots.get(k, k) for k,t in self._by_id.items()
                                         if t.status in ('执行中', '运行中')))
        if self._mode_label != '真实后端':
            parts.append(self._mode_label)
        self._meta_label.configure(text=' · '.join(parts))
        count = f'{len(projects)} 个项目 · {len(visible)} 项任务 · {active} 项进行中'
        if self._all_history:
            count = '全部 · ' + count
        # 底部状态栏默认隐藏；后端异常或停更时在列表表头直接提示，避免把旧卡片当成实时状态。
        health, color = self._health_text()
        self._list_count.configure(text=health or count, fg=color or UI_SUBTLE)
        self._layout_list_header()

    def _health_text(self):
        stamp = _clock(self._last_ok_at, with_seconds=False) if self._last_ok_at is not None else ''
        tail = f'数据停在 {stamp}' if stamp else '暂无数据'
        if self._consecutive_failures:
            return f'后端异常 · {tail}', COLOR_BAD
        stalled = (self._pending_since is not None
                   and time.monotonic() - self._pending_since >= STUCK_SECONDS)
        aged = self._last_ok_at is not None and time.time() - self._last_ok_at > STUCK_SECONDS
        if stalled or aged:
            return f'后端无响应 · {tail}', COLOR_WARN
        return '', None

    def _set_status(self, text: str, color=COLOR_NORMAL):
        # 文本保持中性灰，以圆点颜色传达好/坏，长警告也不刺眼
        self._status_dot.configure(fg=color)
        self._status_label.configure(
            text=text, fg=color if color in (COLOR_BAD, COLOR_WARN) else UI_SUBTLE)

    # ------------------------------------------------------------------
    # 事件回调
    # ------------------------------------------------------------------
    def _on_tree_select(self, _event=None):
        key = self._tree.selected
        if not key:
            return
        task = self._by_id.get(key)
        if task is None:
            return
        if key != self._selected_id:
            self._title_expanded = False
        self._selected_id = key
        self._render_detail(task)
        if self._notebook.select()==str(self._phone.frame):
            self._phone.show()
            return
        if self._notebook.select()==str(self._binding_text.master):
            return
        style = _status_style(task.status)
        if style == 'good' or task.receipt_error and task.status.startswith('已修改文件'):
            self._notebook.select(1)
            self._result_text.yview_moveto(0)
            self._read_visible_result()
        elif style in ('bad', 'timeout', 'active', 'dispatched', 'waiting') or task.status in ('已取消', '已由后续轮次接续'):
            self._notebook.select(2)
            self._timeline.show_latest()
        else:
            self._notebook.select(0)
            self._prompt_text.yview_moveto(0)

    def _read_visible_result(self, _event=None):
        key = self._selected_id
        if (key not in self._tree.unread or self._quota_open or not self.root.winfo_ismapped()
                or self._notebook.select() != str(self._result_text.master)):
            return
        task = self._by_id[key]
        self._placement.read_receipts[task.source_id or key] = time.time()
        self._tree.set_unread(self._tree.unread - {key})
        self._render_detail(task)
        self._update_unread_jump()
        self._placement.schedule_save()

    def _on_tree_menu(self, event):
        row = self._tree.key_at(event.x, event.y) if event.widget is self._tree else None
        if row:
            self._tree.selection_set(row)
            if row != self._selected_id:
                self._on_tree_select()
        menu = self._get_tree_menu()
        task = self._by_id.get(row)
        pref = self._placement.card_prefs.get(task.source_id or row, {}) if task else {}
        for index in (0, 1, 2):
            menu.entryconfigure(index, state='normal' if task else 'disabled')
        menu.entryconfigure(0, label='取消置顶' if pref.get('pinned') else '置顶任务')
        menu.entryconfigure(2, label='移回任务列表' if self._show_hidden else '收起任务')
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass
        return 'break'

    def _display_title(self, task):
        pref = self._placement.card_prefs.get(task.source_id or task.id, {})
        return pref.get('name') or ' '.join((task.title or '').split()) or '（无标题）'

    def _toggle_hidden(self):
        self._show_hidden = not self._show_hidden
        self._filter_changed()

    def _set_card_pref(self, field):
        task = self._selected_task()
        if not task:
            return
        key = task.source_id or task.id
        pref = dict(self._placement.card_prefs.get(key, {}))
        if field == 'name':
            value = simpledialog.askstring('修改显示名', '任务显示名（留空恢复原标题）',
                                           initialvalue=self._display_title(task), parent=self.root)
            if value is None:
                return
            value = ' '.join(value.split())[:120]
        else:
            value = not pref.get(field)
        if value:
            pref[field] = value
        else:
            pref.pop(field, None)
        if pref:
            self._placement.card_prefs[key] = pref
        else:
            self._placement.card_prefs.pop(key, None)
        self._placement.save()
        self._filter_changed()

    def _get_tree_menu(self):
        if self._tree_menu is not None:
            return self._tree_menu
        menu = tk.Menu(self._tree, tearoff=0, font='TkMenuFont')
        menu.add_command(label='置顶任务', command=lambda: self._set_card_pref('pinned'))
        menu.add_command(label='修改显示名…', command=lambda: self._set_card_pref('name'))
        menu.add_command(label='收起任务', command=lambda: self._set_card_pref('hidden'))
        menu.add_separator()
        menu.add_command(label='DSH 派单分析…', command=self._dispatch_summary)
        menu.add_separator()
        menu.add_command(label='复制标题', command=self._copy_selected_title)
        menu.add_command(label='复制整条任务详情',
                         command=self._copy_whole_task)
        menu.add_separator()
        menu.add_command(label='复制任务列表（制表符分隔）',
                         command=self._copy_all_tasks)
        self._tree_menu = menu
        return menu

    def _on_tree_copy(self, _event=None):
        self._copy_selected_title()
        return 'break'

    def _selected_task(self):
        key = self._tree.selected or self._selected_id
        if not key:
            return None
        return self._by_id.get(key)

    def _copy_selected_title(self):
        task = self._selected_task()
        if task is None:
            self._set_status('没有选中的任务可复制。', COLOR_WARN)
            return
        text = '\t'.join([
            task.title or '（无标题）', task.status or '—',
            task.direction or '—', task.requested_model or '—',
            task.reported_model or '—', _clock(task.started, with_date=True)])
        if self._clipboard(text):
            self._set_status('已复制所选任务标题。', COLOR_GOOD)

    def _copy_whole_task(self):
        task = self._selected_task()
        if task is None:
            self._set_status('没有选中的任务可复制。', COLOR_WARN)
            return
        lines = [
            '标题：%s' % (task.title or '—'),
            '状态：%s' % (task.status or '—'),
            '方向：%s' % (task.direction or '—'),
            '请求模型：%s' % (task.requested_model or '—'),
            '实际模型：%s' % (task.reported_model or '—'),
            '开始：%s' % _clock(task.started, with_date=True),
            '更新：%s' % _clock(task.updated, with_date=True),
            '活动：%s' % (task.activity or '—'),
            '任务 ID：%s' % (task.id or '—'),
            '',
            '—— 请求 ——',
            task.prompt or '（空）',
            '',
            '—— 结果 ——',
            task.result or '（空）',
            '',
            '—— 时间线 ——',
        ]
        for when, text in (task.events or ()):
            lines.append('%s  %s' % (_clock(when, with_date=True) if when is not None
                                     else '—', text or ''))
        if not (task.events or ()):
            lines.append('（无事件）')
        if self._clipboard('\n'.join(lines)):
            self._set_status('已复制整条任务详情。', COLOR_GOOD)

    def _copy_all_tasks(self):
        if not self._tasks:
            self._set_status('没有任务可复制。', COLOR_WARN)
            return
        rows = ['状态\t方向\t标题\t请求模型\t实际模型\t开始\t更新\tID']
        for task in self._tasks:
            rows.append('\t'.join([
                (task.status or '—').replace('\t', ' '),
                (task.direction or '—').replace('\t', ' '),
                (task.title or '').replace('\t', ' ').replace('\n', ' '),
                task.requested_model or '—',
                task.reported_model or '—',
                _clock(task.started, with_date=True),
                _clock(task.updated, with_date=True),
                task.id or '—',
            ]))
        if self._clipboard('\n'.join(rows)):
            self._set_status('已复制 %d 行任务列表。' % len(self._tasks), COLOR_GOOD)

    def _copy_tab(self, name: str):
        widget = {'请求': self._prompt_text, '结果': self._result_text,
                  '时间线': self._events_text, '绑定': self._binding_text, '派单链': self._chain_text, '手机': self._phone_text}.get(name)
        if widget is None:
            return
        selected = False
        try:
            selected = bool(widget.get('sel.first', 'sel.last'))
        except tk.TclError:
            selected = False
        ok = widget.copy_selection() if selected else widget.copy_all()
        if ok:
            self._set_status('已复制「%s」%s。' % (name, '所选内容' if selected else '全部内容'),
                             COLOR_GOOD)
        else:
            self._set_status('复制失败：剪贴板不可用。', COLOR_WARN)

    def _clipboard(self, text: str) -> bool:
        for _ in range(2):
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text)
                self.root.update_idletasks()
                return True
            except tk.TclError:
                time.sleep(0.05)
        return False

    def _focus_detail(self):
        try:
            widget = self._notebook.nametowidget(self._notebook.select())
        except (tk.TclError, KeyError):
            return
        for child in widget.winfo_children():
            if isinstance(child, ReadOnlyText):
                try:
                    child.focus_set()
                except tk.TclError:
                    pass
                break

    def _on_refresh(self):
        if self._closed:
            return
        self._set_status('正在刷新…', COLOR_HINT)
        if self._quota and self._quota.tick(force=True):
            self._draw_quota()
        self._maybe_request_poll()

    def _on_reconnect(self):
        if self._closed:
            return
        self._retiring_workers = [w for w in self._retiring_workers if w.is_alive()]
        if len(self._retiring_workers) >= MAX_REBUILDS:
            self._set_status('旧连接仍在退出，请稍候重试。', COLOR_WARN)
            return
        old = self._worker
        if old is not None and old.is_alive():
            old.stop()   # 旧线程仍卡在调用里时会被标记忽略，不会影响新连接
            self._retiring_workers.append(old)
        self._generation += 1
        self._rebuilds += 1
        self._consecutive_failures = 0
        self._start_worker()
        self._set_status('已重建后端连接（第 %d 次）。' % self._rebuilds, COLOR_HINT)
        self._maybe_request_poll()

    def _on_toggle_topmost(self):
        value = bool(self._topmost.get())
        self._topmost_value = value
        self._placement.topmost = value
        self._placement.save()
        try:
            self.root.attributes('-topmost', value)
            if value:
                self.root.lift()
        except tk.TclError:
            pass
        self._set_status('窗口置顶：%s' % ('开' if value else '关'), COLOR_HINT)

    # ------------------------------------------------------------------
    # 托盘 / 定位 / 关闭
    # ------------------------------------------------------------------
    def _bring_forward(self):
        if self._closed:
            return
        try:
            self.root.deiconify()
            try:
                self.root.state('normal')
            except tk.TclError:
                pass
            self.root.lift()
            try:
                self.root.attributes('-topmost', bool(self._topmost.get()))
            except tk.TclError:
                pass
            self.root.focus_force()
        except tk.TclError:
            pass
        self._set_status('已定位监视器。', COLOR_HINT)

    def _schedule_instance_watch(self):
        if self._closed:
            return
        single = self._options.get('single')
        if single is not None and single.available:
            if single.poll_show():
                self._bring_forward()
                self._set_status('已有窗口，重复启动已唤回本窗口。', COLOR_HINT)
        self._watch_after = self.root.after(400, self._schedule_instance_watch)

    def _on_close_request(self):
        self._shutdown()

    def _on_tk_error(self, exc_type=None, exc_value=None, exc_tb=None):
        if exc_type is None:
            exc_type, exc_value, exc_tb = sys.exc_info()
        text = ''.join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _log('界面回调异常：\n%s' % text)
        try:
            self._set_status('界面异常：%s: %s（窗口仍可用）'
                             % (getattr(exc_type, '__name__', 'Error'), exc_value),
                             COLOR_BAD)
        except Exception:
            pass

    def _shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._close_transparency()
        self._phone.close()
        self._placement.save()
        _log('开始退出')

        for attr in ('_poll_after', '_drain_after', '_watch_after'):
            after_id = getattr(self, attr, None)
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except tk.TclError:
                    pass
                setattr(self, attr, None)

        worker = self._worker
        if worker is not None:
            worker.stop()
            if worker.is_alive():
                worker.join(timeout=2.0)

        tray = self._tray
        self._tray = None
        if tray is not None:
            tray.stop()

        single = self._options.get('single')
        if single is not None:
            try:
                single.release()
            except Exception:
                pass

        try:
            self.root.quit()
        except tk.TclError:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        _log('退出完成')


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def parse_args(argv):
    options = {
        'mock': False,
        'mock_empty': False,
        'interval': DEFAULT_INTERVAL_S,
        'no_tray': False,
        'debug': False,
        'topmost': False,
        'help': False,
    }
    for raw in argv:
        arg = raw.strip()
        low = arg.lower()
        if low in ('--mock', '-m'):
            options['mock'] = True
        elif low in ('--mock-empty', '--mock_empty'):
            options['mock'] = True
            options['mock_empty'] = True
        elif low in ('--no-tray', '--no_tray'):
            options['no_tray'] = True
        elif low in ('--topmost',):
            options['topmost'] = True
        elif low in ('--debug', '-d'):
            options['debug'] = True
        elif low in ('--help', '-h', '/?'):
            options['help'] = True
        elif low.startswith('--interval='):
            try:
                options['interval'] = max(0.5, float(arg.split('=', 1)[1]))
            except ValueError:
                pass
        else:
            _log('忽略未知参数：%r' % arg)
    return options


_USAGE = ('用法：pythonw monitor_window.pyw [选项]\n\n'
          '  --mock            使用内存模拟数据自测界面（不读取真实后端）\n'
          '  --mock-empty      模拟“无任务”状态\n'
          '  --interval=秒     轮询间隔，默认 2.0\n'
          '  --no-tray         禁用托盘（验证降级行为）\n'
          '  --topmost         启动时窗口置顶\n'
          '  --debug           输出诊断信息到 stderr\n')


def _enable_dpi_awareness():
    if os.name != 'nt':
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # system DPI aware
            return
        except Exception:
            pass
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    except Exception:
        pass


def _show_fatal(title: str, detail: str):
    _log('致命错误：%s\n%s' % (title, detail))
    try:
        root = tk.Tk()
        configure_app_fonts(root)
        root.title(title)
        root.configure(bg=UI_BG)
        text = ReadOnlyText(root, height=min(18, max(5, len(detail.splitlines()) + 1)),
                            width=66, padx=14, pady=12, background=UI_CARD,
                            foreground=COLOR_NORMAL, font='TkTextFont')
        text.insert('1.0', detail[:1800])
        text.pack(fill='both', expand=True)
        ok = tk.Button(root, text='确定', command=root.quit, font='TkDefaultFont')
        ok.pack(pady=8)
        ok.focus_set()
        root.protocol('WM_DELETE_WINDOW', root.quit)
        root.bind('<Return>', lambda _e: root.quit())
        root.bind('<Escape>', lambda _e: root.quit())
        root.mainloop()
        root.destroy()
    except Exception:
        pass


def main(argv=None) -> int:
    global _DEBUG
    if argv is None:
        argv = sys.argv[1:]
    options = parse_args(argv)
    _DEBUG = bool(options.get('debug'))

    if options.get('help'):
        _show_fatal(APP_TITLE + ' · 用法', _USAGE)
        return 0

    _enable_dpi_awareness()

    base_dir = os.path.dirname(os.path.abspath(__file__))
    if options['mock']:
        factory = (EmptyMockMonitor if options['mock_empty'] else MockMonitor)
        mode_label = '模拟数据'
    else:
        from monitor_binding_client import apply_monitor_profile
        apply_monitor_profile()
        factory = make_backend_factory(base_dir)
        mode_label = '真实后端'

    instance_name = '%s.%s' % (APP_ID, 'mock' if options['mock'] else 'real')
    single = SingleInstance(instance_name)
    if not single.acquired:
        # 已有窗口：请它显示出来，然后安静退出
        single.signal_show()
        _log('检测到已有实例，已发送唤起请求。')
        single.release()
        return 0

    root = None
    try:
        root = tk.Tk()
        options.update({'mode_label': mode_label, 'single': single, 'live_quota': not options['mock']})
        if not options['mock']:
            options['placement_file'] = os.path.join(os.environ['LOCALAPPDATA'], 'TaskMonitor', 'layout.json')
            options['reply_store'] = ReplyStore(Path(options['placement_file']).with_name('meow.sqlite3'),
                                                Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex'))
            options['legacy_placement_file'] = os.path.join(os.environ['LOCALAPPDATA'], 'AgentMonitor', 'layout.json')
        window = MonitorWindow(root, factory, options)
        root.mainloop()
        del window
        return 0
    except Exception:
        detail = traceback.format_exc()
        _show_fatal(APP_TITLE + ' 启动失败', detail)
        return 1
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
        single.release()


if __name__ == '__main__':
    sys.exit(main())
