"""Window placement and pointer gestures for the borderless desktop widget."""
import ctypes
from ctypes import wintypes
import json
import os
import time
from pathlib import Path
import tkinter as tk
from monitor_glass import DEFAULT_TRANSPARENCY, transparency_percent


# 布局模式：wide=左卡片/右详情，narrow=上卡片/下详情。旧配置文件按 narrow 处理。
LAYOUTS = ('wide', 'narrow')
DEFAULT_LAYOUT = 'narrow'


def normalize_layout(value):
    """把配置里的布局值收敛到 LAYOUTS；未知或缺失一律回落到默认窄屏。"""
    text = value.strip().lower() if isinstance(value, str) else ''
    return text if text in LAYOUTS else DEFAULT_LAYOUT


def work_area(bounds, fallback):
    if os.name != 'nt':
        return fallback
    user = ctypes.windll.user32
    rect = wintypes.RECT(bounds[0], bounds[1], bounds[0] + bounds[2], bounds[1] + bounds[3])
    class MonitorInfo(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('monitor', wintypes.RECT),
                    ('work', wintypes.RECT), ('flags', wintypes.DWORD)]
    info = MonitorInfo()
    info.size = ctypes.sizeof(info)
    nearest = user.MonitorFromRect
    nearest.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
    nearest.restype = wintypes.HANDLE
    handle = nearest(ctypes.byref(rect), 2)
    if handle and user.GetMonitorInfoW(wintypes.HANDLE(handle), ctypes.byref(info)):
        r = info.work
        return r.left, r.top, r.right, r.bottom
    return fallback


class DesktopPlacement:
    def __init__(self, root, path, minimum, *, legacy_path=None):
        self.root, self.path, self.minimum = root, path, minimum
        self.locked = False
        self.topmost = False
        self.statusbar = False
        self.layout = DEFAULT_LAYOUT
        self.wide_flipped = False
        self.glass = False
        self.glass_transparency = DEFAULT_TRANSPARENCY
        self.receipts_since = time.time()
        self.read_receipts = {}
        self.card_prefs = {}
        self.activity_days = 7
        self.minimum_projects = 5
        self.bounds = None
        self.layout_bounds = {}
        self.split_ratios = {}
        self.drag = None
        self.timer = None
        self.targets = []
        data = None
        if path:
            try:
                source = Path(path)
                if not source.exists() and legacy_path is not None:
                    source = Path(legacy_path)
                data = json.loads(source.read_bytes())
            except (OSError, ValueError, TypeError):
                data = None
        if isinstance(data, dict):
            # 各设置项独立解析：旧文件缺 layout/glass 时保持默认，坏 bounds 不影响其它项。
            self.layout = normalize_layout(data.get('layout'))
            self.wide_flipped = data.get('wide_flipped') is True
            self.glass = data.get('glass') is True
            self.glass_transparency = transparency_percent(data.get('glass_transparency'))
            days = data.get('activity_days')
            floor = data.get('minimum_projects')
            if type(days) in (int, float) and 0 < days <= 3650:
                self.activity_days = days
            if type(floor) is int and 0 <= floor <= 1000:
                self.minimum_projects = floor
            since = data.get('receipts_since')
            if type(since) in (int, float) and 0 < since <= self.receipts_since:
                self.receipts_since = since
            prefs = data.get('card_prefs')
            if isinstance(prefs, dict):
                for key, value in prefs.items():
                    if not isinstance(key, str) or not isinstance(value, dict):
                        continue
                    clean = {k: True for k in ('pinned', 'hidden') if value.get(k) is True}
                    if isinstance(value.get('name'), str) and value['name'].strip():
                        clean['name'] = value['name'].strip()[:120]
                    if clean:
                        self.card_prefs[key] = clean
            read = data.get('read_receipts')
            if isinstance(read, dict):
                self.read_receipts = {k: stamp for k, stamp in read.items()
                                      if type(stamp) in (int, float) and stamp > 0}
            bounds = data.get('bounds')
            if (isinstance(bounds, list) and len(bounds) == 4 and
                    all(type(v) is int and abs(v) < 1_000_000 for v in bounds) and min(bounds[2:]) > 0):
                self.bounds = tuple(bounds)
                self.locked = data.get('locked') is True
                self.topmost = data.get('topmost') is True
                self.statusbar = data.get('statusbar') is True
                self.layout_bounds[self.layout] = self.bounds
            layouts = data.get('layouts')
            if isinstance(layouts, dict):
                for mode in LAYOUTS:
                    profile = layouts.get(mode)
                    if not isinstance(profile, dict):
                        continue
                    rect = profile.get('bounds')
                    if (isinstance(rect, list) and len(rect) == 4 and
                            all(type(n) is int and abs(n) < 1_000_000 for n in rect) and min(rect[2:]) > 0):
                        self.layout_bounds[mode] = tuple(rect)
                    ratio = profile.get('ratio')
                    if type(ratio) in (int, float) and 0 < ratio < 1:
                        self.split_ratios[mode] = ratio
            self.bounds = self.layout_bounds.get(self.layout)

    def fit(self, bounds):
        x, y, w, h = bounds
        l, t, r, b = work_area(bounds, (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()))
        w = min(max(w, self.minimum[0]), r-l)
        h = min(max(h, self.minimum[1]), b-t)
        return max(l, min(x, r-w)), max(t, min(y, b-h)), w, h

    def place(self, bounds):
        x, y, w, h = bounds
        self.root.geometry(f'{w}x{h}+{x}+{y}')

    def current(self):
        r = self.root
        return r.winfo_rootx(), r.winfo_rooty(), r.winfo_width(), r.winfo_height()

    def changed(self, event):
        if event.widget is self.root and self.root.winfo_ismapped():
            self.schedule_save()

    def schedule_save(self):
        if self.path:
            if self.timer:
                self.root.after_cancel(self.timer)
            self.timer = self.root.after(400, self.save)

    def save(self):
        if self.timer:
            self.root.after_cancel(self.timer)
            self.timer = None
        if not self.root.winfo_ismapped():
            return
        self.layout_bounds[self.layout] = self.current()
        if not self.path:
            return
        path = Path(self.path)
        data = dict(bounds=self.current(), locked=self.locked, topmost=self.topmost,
                    statusbar=self.statusbar, layout=normalize_layout(self.layout), wide_flipped=self.wide_flipped,
                    glass=bool(self.glass), glass_transparency=self.glass_transparency,
                    receipts_since=self.receipts_since, read_receipts=self.read_receipts,
                    card_prefs=self.card_prefs, activity_days=self.activity_days,
                    minimum_projects=self.minimum_projects,
                    layouts={mode: dict(bounds=rect, ratio=self.split_ratios.get(mode))
                             for mode, rect in self.layout_bounds.items()})
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix('.tmp')
            temp.write_text(json.dumps(data), encoding='utf-8')
            os.replace(temp, path)
        except OSError:
            pass

    def attach(self, widget, edge='', cursor='fleur'):
        self.targets.append((widget, cursor))
        widget.configure(cursor='arrow' if self.locked else cursor)
        widget.bind('<ButtonPress-1>', lambda e: self._begin(e, edge), add='+')
        widget.bind('<B1-Motion>', self._motion, add='+')
        widget.bind('<ButtonRelease-1>', self._release, add='+')

    def set_locked(self, locked):
        self.locked = locked
        self.drag = None
        for widget, cursor in self.targets:
            widget.configure(cursor='arrow' if locked else cursor)
        self.save()

    def _begin(self, event, edge):
        if not self.locked:
            self.drag = (edge, event.x_root, event.y_root, self.current())

    def _motion(self, event):
        if self.locked or self.drag is None:
            return
        edge, start_x, start_y, (x, y, w, h) = self.drag
        dx, dy = event.x_root - start_x, event.y_root - start_y
        if not edge:
            self.place((x + dx, y + dy, w, h))
            return
        if 'w' in edge:
            dx = min(dx, w - self.minimum[0])
            x, w = x + dx, w - dx
        if 'n' in edge:
            dy = min(dy, h - self.minimum[1])
            y, h = y + dy, h - dy
        if 'e' in edge:
            w = max(self.minimum[0], w + dx)
        if 's' in edge:
            h = max(self.minimum[1], h + dy)
        self.place((x, y, w, h))

    def _release(self, _event):
        if self.drag is not None:
            self.drag = None
            self.root.update_idletasks()
            bounds = self.current()
            fitted = self.fit(bounds)
            if fitted != bounds:
                self.place(fitted)

    def add_edges(self, color, px):
        thin, corner = px(4), px(9)
        for edge, cursor, opts in (
            ('n','size_ns',dict(relwidth=1, height=thin)), ('s','size_ns',dict(rely=1, anchor='sw', relwidth=1, height=thin)),
            ('w','size_we',dict(relheight=1, width=thin)), ('e','size_we',dict(relx=1, anchor='ne', relheight=1, width=thin)),
            ('nw','size_nw_se',dict(anchor='nw')), ('ne','size_ne_sw',dict(relx=1, anchor='ne')),
            ('sw','size_ne_sw',dict(rely=1, anchor='sw')), ('se','size_nw_se',dict(relx=1, rely=1, anchor='se'))):
            grip = tk.Frame(self.root, bg=color, width=corner, height=corner)
            grip.place(**opts)
            self.attach(grip, edge, cursor)
