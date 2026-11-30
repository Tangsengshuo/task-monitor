"""Task gallery and account meters for the native monitor."""
import tkinter as tk
from tkinter import font as tkfont
from typing import NamedTuple
import math
import time
from bisect import bisect_right
from monitor_placement import work_area


UI_BG = '#0b111b'
UI_CARD = '#111a27'
UI_STRIPE = '#182436'
UI_LINE = '#28394d'
UI_SELECT = '#1e3a4b'
UI_TEAL = '#70e3da'
UI_VIOLET = '#c8b7ff'
UI_SUBTLE = '#9fb4c7'
UI_RULE = '#1d2d40'        # hairline between title and meta rows
UI_MUTED = '#6d8296'       # missing / not reported / low-priority path
UI_TEAL_DIM = '#3e7c78'    # stale 5-hour fill
UI_VIOLET_DIM = '#776c9c'  # stale weekly fill
COLOR_NORMAL = '#edf4f9'
COLOR_WARN = '#ebb975'
COLOR_BAD = '#f2958b'


def _channels(color):
    return tuple(int(color[i:i+2], 16) for i in (1, 3, 5))


def _mix(base, accent, amount):
    return '#%02x%02x%02x' % tuple(round(a + (b-a)*amount)
                                   for a, b in zip(_channels(base), _channels(accent)))


def _luminance(color):
    rgb = (v / 255 for v in _channels(color))
    linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055)**2.4 for v in rgb]
    return sum(v * weight for v, weight in zip(linear, (.2126, .7152, .0722)))


def _readable(ink, surface, foreground):
    base = _luminance(surface) + .05
    for weight in (0, .15, .30, .45, .60, .75, .90, 1):
        color = _mix(ink, foreground, weight)
        light = _luminance(color) + .05
        if max(base, light) / min(base, light) >= 4.5:
            return color
    return '#000000' if base > .229 else '#ffffff'


class TaskPaint(NamedTuple):
    surface: str
    stripe: str
    ink: str
    symbol: str


def task_palette(card, foreground, subtle, border, primary, secondary, warning, error):
    def accent(color, strength, symbol, tint=0):
        surface = _mix(card, color, tint)
        ink = _readable(_mix(card, color, strength), surface, foreground)
        return TaskPaint(surface, _mix(card, ink, .78), ink, symbol)

    neutral = _readable(subtle, card, foreground)
    quiet_stripe = _mix(card, border, .85)
    return {
        'good': TaskPaint(card, quiet_stripe, neutral, ''),
        'unread': accent(secondary, 1, '', .11),
        'active': accent(primary, .93, '●'),
        'dispatched': accent(primary, .62, '·'),
        'waiting': accent(primary, .78, '○'),
        'timeout': accent(warning, .84, '!'),
        'bad': accent(error, .86, '!'),
        'muted': TaskPaint(card, quiet_stripe, neutral, '–'),
        'unknown': TaskPaint(card, quiet_stripe, neutral, '?'),
    }


def task_status_text(status, paint, unread):
    if unread:
        return '已回传 · 未读'
    return (paint.symbol + ' ' if paint.symbol else '') + status


def fit_text(font, text, width):
    if font.measure(text) <= width:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(text[:mid] + '…') <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + '…'


def fit_middle(font, text, width):
    """Truncate long identifiers/project names in the middle to preserve head & tail."""
    if not text or font.measure(text) <= width:
        return text
    if font.measure('…') >= width:
        return '…'
    lo, hi = 1, len(text) - 1
    best = '…'
    while lo <= hi:
        mid = (lo + hi) // 2
        head_len = max(1, (mid * 3) // 5)
        tail_len = max(1, mid - head_len)
        if head_len + tail_len >= len(text):
            hi = mid - 1
            continue
        candidate = text[:head_len].rstrip(' -_./\\') + '…' + text[-tail_len:].lstrip(' -_./\\')
        if font.measure(candidate) <= width:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


_BREAK_AFTER = frozenset(' \t/\\·：，。、；！？)）」】]—–-')


def _is_ascii_word(ch):
    return ch.isascii() and (ch.isalnum() or ch in '_.')


def wrap_two_lines(font, text, first_width, second_width=None):
    """Wrap text onto at most two lines without splitting ASCII words mid-token."""
    if second_width is None:
        second_width = first_width
    if not text or font.measure(text) <= first_width:
        return text, '', False
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(text[:mid]) <= first_width:
            lo = mid
        else:
            hi = mid - 1
    cut = max(1, lo)
    if cut < len(text) and _is_ascii_word(text[cut - 1]) and _is_ascii_word(text[cut]):
        floor = max(1, int(cut * 0.55))
        for k in range(cut, floor - 1, -1):
            prev_ch = text[k - 1]
            next_ch = text[k]
            if prev_ch in _BREAK_AFTER or (not prev_ch.isascii() and _is_ascii_word(next_ch)):
                cut = k
                break
    line1 = text[:cut].rstrip()
    rest = text[cut:].lstrip()
    if not rest:
        return line1, '', False
    if font.measure(rest) <= second_width:
        return line1, rest, False
    return line1, fit_text(font, rest, second_width), True


class TaskCards(tk.Canvas):
    def __init__(self, master, px, normal, strong):
        super().__init__(master, bg=UI_BG, highlightthickness=0, takefocus=True,
                         height=px(184), width=1, yscrollincrement=px(18))
        self.px = px
        self.normal = tkfont.Font(self, font=normal)
        self.strong = tkfont.Font(self, font=strong)
        self.status_strong = tkfont.Font(self, font=(normal[0], normal[1], 'bold'))
        self.pitch = self.normal.metrics('linespace') * 2 + self.strong.metrics('linespace') * 2 + px(31)
        self.header_pitch = self.strong.metrics('linespace') + 2 * self.normal.metrics('linespace') + px(24)
        self._row_edges = [0]
        self.gap = px(7)
        self.pad_x = px(5)
        self.records = {}
        self.keys = []
        self.groups = {}          # 稳定会话键 -> 成员任务键（从早到晚）
        self._group_of = {}       # 任务键 -> 组键
        self._heads = {}          # 合成的组头键 -> 组键
        self._blocks = {}         # 组键 -> (起始可见项, 块高)
        self._rounds = {}         # 成员任务键 -> 第几轮（从 1 起）
        self._round_numbers = {}
        self._expanded = set()    # 用户展开过的组（跨刷新保留）
        self._collapsed = set()   # 用户收起过的组（跨刷新保留）
        self.group_titles = {}    # 组键 -> 聊天名（调用端提供，优先作为组头标题）
        self._cells = []          # 可见项 -> (列, 行)
        self._cell_index = {}     # (列, 行) -> 可见项
        self.searching = False
        self.set_theme(UI_CARD, COLOR_NORMAL, UI_SUBTLE, UI_LINE, UI_TEAL, UI_VIOLET,
                       COLOR_WARN, COLOR_BAD)
        self.selected = None
        self.unread = set()
        self.columns = 1
        self.max_columns = None      # None = 按宽度自适应；1 = 宽屏布局强制单列
        self._focused = False
        self._paint_pending = None
        self.configure(yscrollcommand=lambda *_: self._schedule())
        self.bind('<Destroy>', self._cancel_paint)
        self.bind('<Configure>', self._layout)
        self.bind('<Button-1>', self._click)
        self.bind('<MouseWheel>', self._wheel)
        for key in ('Left', 'Right', 'Up', 'Down', 'Home', 'End', 'Prior', 'Next'):
            self.bind('<' + key + '>', self._navigate)
        self.bind('<FocusIn>', lambda e: self._set_focus(True))
        self.bind('<FocusOut>', lambda e: self._set_focus(False))

    def _set_focus(self, focused):
        self._focused = focused
        self._schedule()

    def set_theme(self, card, foreground, subtle, border, primary, secondary, warning, error):
        self.palette = task_palette(card, foreground, subtle, border, primary, secondary, warning, error)
        self.foreground = foreground
        self.subtle = self.palette['good'].ink
        self.muted = _mix(card, self.subtle, .72)
        self.meta_ink = _mix(self.muted, self.subtle, .58)
        self.model_ink = _mix(self.subtle, foreground, .42)
        self.border = border
        self.selection_outline = _mix(primary, foreground, .38)
        self.rule = _mix(card, border, .52)
        # 展开组：连续淡底、外缘和细树线都用当前主题色微调，卡片本身的语义色不动。
        self.group_fill = _mix(card, primary, .12)
        self.group_edge = _mix(border, primary, .64)
        self.group_header = _mix(card, primary, .22)
        self.tree_ink = _mix(border, primary, .55)
        if self.keys:
            self._schedule()

    def attach_scrollbar(self, scrollbar):
        def scrolled(first, last):
            scrollbar.set(first, last)
            self._schedule()
        self.configure(yscrollcommand=scrolled)

    def set_records(self, records, groups=None, searching=False, group_titles=None, round_numbers=None):
        """更新首页卡片。

        records 的顺序决定组头在首页的位置。groups 保存当前可见成员，按派出时间
        从早到晚排列。展开时倒序绘制，round_numbers 保留完整历史中的轮号。
        搜索会自动展开匹配组，清空搜索后恢复手动状态。
        """
        normalized = self._normalize_groups(records, groups)
        titles = {gid: str(name).strip() for gid, name in (group_titles or {}).items()
                  if isinstance(name, str) and name.strip()}
        searching = bool(searching)
        changed = (records != self.records or tuple(records) != tuple(self.records)
                   or normalized != self.groups or titles != self.group_titles or (round_numbers or {}) != self._round_numbers
                   or searching != self.searching)
        self.records = records
        self.groups = normalized
        self.group_titles = titles
        self._round_numbers = round_numbers or {}
        self._group_of = {member: gid for gid, members in normalized.items()
                          for member in members}
        self.searching = searching
        if self.selected not in records:
            self.selected = None
        self._rebuild_keys()
        if changed:
            self._layout()

    @staticmethod
    def _normalize_groups(records, groups):
        """保留有可见成员的组，每项任务只归入一组。"""
        if not groups:
            return {}
        result, claimed = {}, set()
        for gid, members in groups.items():
            if not isinstance(members, (list, tuple)):
                continue
            keys = tuple(dict.fromkeys(members))
            keys = tuple(key for key in keys if key in records and key not in claimed)
            if not keys:
                continue
            result[gid] = keys
            claimed.update(keys)
        return result

    def _rebuild_keys(self):
        """按 records 顺序生成可见导航项：组头 + （展开时的）组内各轮。"""
        keys, heads, placed, blocks, rounds = [], {}, set(), {}, {}
        for key in self.records:
            gid = self._group_of.get(key)
            if gid is None:
                keys.append(key)
                continue
            if gid in placed:
                continue
            placed.add(gid)
            head = '@group:' + str(gid)
            while head in self.records or head in heads:
                head += '~'
            heads[head] = gid
            start = len(keys)
            keys.append(head)
            if self._expanded_now(gid):
                members = [member for member in self.groups[gid] if member in self.records]
                keys.extend(reversed(members))
                rounds.update({member: self._round_numbers.get(member,number) for number, member in enumerate(members, 1)})
            blocks[gid] = (start, len(keys) - start)
        self.keys, self._heads = keys, heads
        self._blocks, self._rounds = blocks, rounds

    def _expanded_now(self, gid):
        """搜索时强制展开，保证匹配项可见；其余情况听用户的展开/收起。"""
        if self.searching:
            return True
        return gid in self._expanded and gid not in self._collapsed

    def _resolve(self, key):
        """把合成的组头键换成最新一轮的真实任务 ID；无效返回 None。"""
        gid = self._heads.get(key)
        if gid is not None:
            members = self.groups.get(gid) or ()
            latest = members[-1] if members else None
            return latest if latest in self.records else None
        return key if key in self.records else None

    def _slot(self, index, lane=None):
        """第 index 个可见项的卡片矩形（画布坐标）；展开组内的轮次左缩进。"""
        if not self._cells or index >= len(self._cells):
            return 0, 0, 0, 0, 0
        px, gap = self.px, self.gap
        columns = max(1, self.columns)
        if lane is None:
            lane = self.winfo_width() / columns
        col, row = self._cells[index]
        y = self._row_edges[row] + gap / 2
        x = int(col * lane) + (self.pad_x if col == 0 else gap / 2)
        right = int((col + 1) * lane) - (self.pad_x if col == columns - 1 else gap / 2)
        gid = self._heads.get(self.keys[index], self._group_of.get(self.keys[index]))
        if columns > 1 and gid is not None and self._expanded_now(gid):
            right = self.winfo_width() - self.pad_x
        if self.keys[index] in self._rounds:
            x += px(13)
            right -= px(4)
        height = self.header_pitch if self.keys[index] in self._heads else self.pitch
        return x, y, right, y + height - gap, col

    def _row_at(self, y):
        return max(0, bisect_right(self._row_edges, y) - 1)

    def _cell_at(self, col, row):
        return self._cell_index.get((col, row))

    def _index_at(self, x, y):
        """屏幕坐标命中的可见项序号；落在卡片间隙时返回 None。"""
        columns = max(1, self.columns)
        lane = self.winfo_width() / columns
        if lane <= 0 or x < 0 or x >= self.winfo_width():
            return None
        canvas_y = self.canvasy(y)
        if canvas_y < 0:
            return None
        row = self._row_at(canvas_y)
        col = int(x // lane)
        index = self._cell_at(col, row)
        if index is None and col:
            # A group occupies the full row; the slot bounds below still reject gaps.
            index = self._cell_at(0, row)
        if index is None or index >= len(self.keys):
            return None
        x0, y0, right, bottom, _ = self._slot(index)
        if not (x0 <= x < right and y0 <= canvas_y < bottom):
            return None
        return index

    def _arrow_center(self, index, lane=None):
        x, y, right, bottom, _col = self._slot(index, lane)
        return right - self.px(15), (y + bottom) / 2

    def _toggle_box(self, index):
        """展开箭头（组头右上角）的点击框，画布坐标。"""
        cx, cy = self._arrow_center(index)
        half = max(8, self.px(10))
        return cx - half, cy - half, cx + half, cy + half

    def _toggle_hit(self, index, x, y):
        x0, y0, x1, y1 = self._toggle_box(index)
        canvas_y = self.canvasy(y)
        return x0 <= x <= x1 and y0 <= canvas_y <= y1

    def _toggle_group(self, gid):
        if gid not in self.groups or self.searching:
            return
        if self._expanded_now(gid):
            self._expanded.discard(gid)
            self._collapsed.add(gid)
        else:
            self._collapsed.discard(gid)
            self._expanded.add(gid)
        self._rebuild_keys()
        self._layout()

    def _paint_stack(self, x, y, right, bottom, cut, paint, col, lane):
        """收起时在面卡背后画两层错位的卡边，表示这里叠着多轮。"""
        room = max(0, int((col + 1) * lane) - right)
        dx = min(self.px(4), max(0, room - 1))
        back = _mix(paint.surface, UI_BG, .45)
        for shift, dy in ((dx, self.gap + self.px(2)),
                          (max(0, dx // 2), max(2, self.gap // 2))):
            self.create_polygon(
                x + shift, y + dy, right - cut + shift, y + dy,
                right + shift, y + dy + cut, right + shift, bottom + dy,
                x + shift, bottom + dy,
                fill=back, outline=self.border, width=1, tags='art',
            )

    def _layout(self, event=None):
        columns = 2 if self.winfo_width() >= self.px(530) else 1
        if self.max_columns and columns > self.max_columns:
            columns = self.max_columns
        self.columns = columns
        self._cells, self._cell_index = self._pack(columns)
        rows = max((row for _col, row in self._cells), default=-1) + 1
        heights = [0] * rows
        for key, (_, row) in zip(self.keys, self._cells):
            height = self.header_pitch if key in self._heads else self.pitch
            heights[row] = max(heights[row], height)
        for start, count in self._blocks.values():
            if count > 1:
                heights[self._cells[start + count - 1][1]] += self.px(10)
        self._row_edges = [0]
        for height in heights:
            self._row_edges.append(self._row_edges[-1] + height)
        self.configure(scrollregion=(0, 0, self.winfo_width(), self._row_edges[-1]))
        self._schedule()

    def _pack(self, columns):
        """按阅读顺序排卡片：默认行优先；展开组作为整块放在单独一段，避免与其他任务交错。"""
        total = len(self.keys)
        cells = [(0, 0)] * total
        row = col = 0
        index = 0
        while index < total:
            gid = self._heads.get(self.keys[index])
            height = 1
            if gid is not None and self._expanded_now(gid):
                while (index + height < total
                       and self._group_of.get(self.keys[index + height]) == gid):
                    height += 1
            if height > 1:
                if col:                      # 展开组另起一行，占满列表宽度
                    row += 1
                    col = 0
                for offset in range(height):
                    cells[index + offset] = (0, row + offset)
                index += height
                row += height
                continue
            cells[index] = (col, row)
            index += 1
            col += 1
            if col >= columns:
                col = 0
                row += 1
        cell_index = {cell: i for i, cell in enumerate(cells)}
        return cells, cell_index

    def set_max_columns(self, value):
        """限制列数（宽屏布局要单列）；传入 None 恢复按宽度自适应。"""
        value = 1 if value == 1 else None
        if value != self.max_columns:
            self.max_columns = value
            self._layout()

    def _schedule(self, event=None):
        if not self._paint_pending:
            self._paint_pending = self.after_idle(self._paint)

    def _cancel_paint(self, _event):
        if self._paint_pending:
            self.after_cancel(self._paint_pending)
            self._paint_pending = None

    def _paint_group(self, gid, start, height):
        """展开组的连续主题淡底与细树线；树线在末轮收尾，不越过最后一张子卡。"""
        head_x, head_y, head_right, head_bottom, _ = self._slot(start)
        _, last_y, _, last_bottom, _ = self._slot(start + height - 1)
        pad = self.px(3)
        self.create_polygon(
            head_x - pad, head_y - pad, head_right + pad, head_y - pad,
            head_right + pad, last_bottom + pad, head_x - pad, last_bottom + pad,
            fill=self.group_fill, outline=self.group_edge, width=max(1,self.px(2)), tags=('art','group-frame'))
        self.create_line(head_x-pad+1, head_y-pad, head_x-pad+1, last_bottom+pad,
                         fill=self.group_edge, width=max(2,self.px(4)), tags='art')
        stem_x = head_x + self.px(7)
        stroke = max(1, self.px(1))
        self.create_line(stem_x, head_bottom + pad, stem_x, (last_y + last_bottom) / 2,
                         fill=self.tree_ink, width=stroke, tags='art')
        head_row = self._cells[start][1]
        first = max(1, self._row_at(self.canvasy(0)) - head_row)
        end = min(height, self._row_at(self.canvasy(self.winfo_height())) - head_row + 2)
        for offset in range(first, end):
            child_x, y, _, bottom, _ = self._slot(start + offset)
            center_y = (y + bottom) / 2
            self.create_line(stem_x, center_y, child_x, center_y,
                             fill=self.tree_ink, width=stroke, tags='art')

    def _paint(self):
        self._paint_pending = None
        self.delete('art')
        px, gap = self.px, self.gap
        lane = self.winfo_width() / max(1, self.columns)
        first = self._row_at(self.canvasy(0))
        last = self._row_at(self.canvasy(self.winfo_height())) + 1
        # Keyboard focus target: the visible item holding the selection, else the first.
        focus_key = None
        if self._focused:
            if self.selected in self.keys:
                focus_key = self.selected
            else:
                gid = self._group_of.get(self.selected)
                focus_key = next((head for head, group in self._heads.items()
                                  if group == gid), None) if gid is not None else None
                if focus_key is None and self.keys:
                    focus_key = self.keys[0]
        line = self.normal.metrics('linespace')
        strong_line = self.strong.metrics('linespace')

        def label(pos, baseline, value, font, ink, anchor='nw'):
            self.create_text(pos, baseline, text=value, font=font, fill=ink, anchor=anchor, tags='art')

        # 展开组先画连续的淡底与细树线，卡片随后盖在上面。
        for gid, (start, height) in self._blocks.items():
            if height < 2 or start + height > len(self._cells):
                continue
            top_row = self._cells[start][1]
            bottom_row = self._cells[start + height - 1][1]
            if bottom_row < first or top_row > last:
                continue
            self._paint_group(gid, start, height)

        visible = (self._cell_at(col, row) for row in range(first, last + 1)
                   for col in range(self.columns))
        for i in visible:
            if i is None:
                continue
            col, row = self._cells[i]
            key = self.keys[i]
            x, y, right, bottom, _col = self._slot(i, lane)
            cut = px(7)
            gid = self._heads.get(key)
            parent_gid = self._group_of.get(key)
            round_no = self._rounds.get(key) if parent_gid is not None else None
            if gid is not None:
                self._paint_header(i, gid, focus_key == key)
                continue
            status, direction, title, model, style, project = self.records[key]
            unread = key in self.unread
            effective_style = 'unread' if unread else style
            paint = self.palette[effective_style]
            selected = key == self.selected
            self.create_polygon(
                x, y, right - cut, y, right, y + cut, right, bottom, x, bottom,
                fill=paint.surface,
                outline=self.selection_outline if selected else self.border,
                width=max(1, px(1.5)) if selected else 1,
                tags=('art', 'plate'),
            )
            stripe_inset = 2 if selected else 1
            stripe_w = max(2, px(3.5 if selected else 3))
            stripe_fill = (self.selection_outline if selected and effective_style in ('good', 'muted', 'unknown')
                           else paint.ink if selected else paint.stripe)
            self.create_rectangle(
                x + stripe_inset, y + stripe_inset, x + stripe_inset + stripe_w, bottom - stripe_inset,
                fill=stripe_fill, width=0, tags='art',
            )
            if selected:
                self.create_line(
                    right - cut, y + 1, right - 1, y + cut,
                    fill=self.selection_outline, width=max(1, px(1.5)), tags='art',
                )
            if key == focus_key:
                self._brackets(x - px(2), y - px(2), right + px(2), bottom + px(2), cut + px(1))
            left, inner = x + px(13), right - px(11)
            width = max(1, inner - left)
            # Tier 1: Title (up to two lines, smart word-aware wrap).
            top = y + px(7)
            title_width = width
            if unread:
                radius = max(3, px(3.5))
                halo = radius + max(2, px(2))
                dot_cx, dot_cy = inner - px(2) - radius, top + strong_line // 2
                self.create_oval(
                    dot_cx - halo, dot_cy - halo, dot_cx + halo, dot_cy + halo,
                    fill=_mix(paint.surface, paint.ink, .22), outline='', tags='art',
                )
                self.create_oval(
                    dot_cx - radius, dot_cy - radius, dot_cx + radius, dot_cy + radius,
                    fill=paint.ink, outline='', tags=('art', 'unread'),
                )
                title_width = max(1, title_width - 2 * radius - px(11))
            model_y = bottom - px(6)
            meta_y = model_y - line - px(2)
            emph_status = effective_style in ('unread', 'active', 'waiting', 'timeout', 'bad')
            st_font = self.status_strong if emph_status else self.normal
            status_cap = max(width // 2, min(int(width * .62), width - px(84)))
            status_text = fit_text(st_font, task_status_text(status, paint, unread), status_cap)
            status_w = st_font.measure(status_text)
            if round_no is not None:
                clock, separator, route = direction.partition('  ·  ')
                number = f'第 {round_no} 轮 · {route if separator else clock}'
                status_cap = max(1, title_width - self.status_strong.measure(number) - px(12))
                status_text = fit_text(st_font, status_text, status_cap)
                status_w = st_font.measure(status_text)
                room = max(1, title_width - status_w - px(12))
                if separator and self.status_strong.measure(number + '  ·  ' + clock) <= room:
                    number += '  ·  ' + clock
                label(left, top, fit_text(self.status_strong, number, room),
                      self.status_strong, self.meta_ink)
                label(left + title_width, top, status_text, st_font, paint.ink, 'ne')
                top += line + px(3)
                title_width = width
                rule_y = model_y - line - px(4)
            else:
                label(inner, meta_y, status_text, st_font, paint.ink, 'se')
                label(left, meta_y, fit_text(self.normal, direction, max(1, width - status_w - px(10))),
                      self.normal, self.meta_ink, 'sw')
                rule_y = meta_y - line - px(4)
            line1, line2, _ = wrap_two_lines(self.strong, title, title_width, width)
            label(left, top, line1, self.strong, self.foreground)
            if line2:
                label(left, top + strong_line + px(1), line2, self.strong, self.foreground)
            self.create_line(left, rule_y, inner, rule_y, fill=self.rule, tags='art')
            # Tier 3: Model (left, clear hierarchy) and Project (right, middle-truncated muted).
            model_natural = self.normal.measure(model)
            proj_cap = max(int(width * 0.44), width - min(model_natural, int(width * 0.56)) - px(10))
            proj_cap = max(px(28), min(proj_cap, width - px(48)))
            project_text = fit_middle(self.normal, project, proj_cap) if project else ''
            model_width = max(1, width - self.normal.measure(project_text) - px(10)) if project_text else width
            model_color = self.muted if model == '模型未报告' else self.model_ink
            label(left, model_y, fit_text(self.normal, model, model_width), self.normal, model_color, 'sw')
            if project_text:
                label(inner, model_y, project_text, self.normal, self.muted, 'se')

    def _paint_header(self, index, gid, focused):
        px = self.px
        x, y, right, bottom, col = self._slot(index)
        members = self.groups[gid]
        _, direction, _, model, _, project = self.records[members[-1]]
        title = self.group_titles.get(gid) or f'{project or "Codex"} · 聊天 {str(gid)[-6:]}'
        expanded = self._expanded_now(gid)
        if not expanded:
            self._paint_stack(x, y, right, bottom, px(5), self.palette['good'], col,
                              self.winfo_width() / self.columns)
        self.create_rectangle(x, y, right, bottom, fill=self.group_header,
                              outline=self.group_edge, tags=('art', 'group-header'))
        cx, cy = self._arrow_center(index)
        if expanded:
            points = (cx-px(5), cy-px(2), cx, cy+px(3), cx+px(5), cy-px(2))
        else:
            points = (cx-px(2), cy-px(5), cx+px(3), cy, cx-px(2), cy+px(5))
        self.create_line(points, width=max(2, px(2)), fill=self.foreground, tags='art')
        count = f'{len({self._round_numbers.get(key, key) for key in members})} 轮'
        count_right = cx - px(15)
        self.create_text(count_right, cy, text=count, font=self.status_strong, anchor='e',
                         fill=self.foreground, tags='art')
        left = x + px(11)
        if self.unread.intersection(members):
            self.create_oval(left, cy-px(3), left+px(6), cy+px(3),
                             fill=self.palette['unread'].ink, outline='', tags=('art', 'unread'))
            left += px(12)
        title_width = max(1, count_right - self.status_strong.measure(count) - px(10) - left)
        top = y + px(4)
        self.create_text(left, top, text=fit_text(self.strong, title, title_width),
                         font=self.strong, anchor='nw', fill=self.foreground, tags='art')
        top += self.strong.metrics('linespace') + px(1)
        route = direction.partition('  ·  ')[2] or direction
        self.create_text(left, top, text=fit_text(self.normal, route, title_width),
                         font=self.normal, anchor='nw', fill=self.meta_ink, tags='art')
        top += self.normal.metrics('linespace')
        self.create_text(left, top, text=fit_text(self.normal, model, right - left - px(9)),
                         font=self.normal, anchor='nw', fill=self.model_ink, tags='art')
        if focused:
            self._brackets(x, y, right, bottom, px(4))

    def _brackets(self, x0, y0, x1, y1, cut):
        """Chamfer-aware HUD corner ticks marking keyboard focus."""
        arm, w = self.px(9), max(2, self.px(1.5))
        for cx, cy, dx, dy in ((x0, y0, 1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
            self.create_line(cx + dx * arm, cy, cx, cy, cx, cy + dy * arm,
                             fill=self.selection_outline, width=w, capstyle='projecting', tags='art')
        # Top-right follows the 45-degree chamfer cleanly instead of poking past it.
        tail = self.px(4)
        self.create_line(
            x1 - cut - tail, y0, x1 - cut, y0, x1, y0 + cut, x1, y0 + cut + tail,
            fill=self.selection_outline, width=w, capstyle='projecting', tags='art',
        )

    def key_at(self, x, y):
        """命中的真实任务 ID；点在组头上返回该组最新一轮。"""
        index = self._index_at(x, y)
        if index is None:
            return None
        return self._resolve(self.keys[index])

    def set_unread(self, keys):
        """接受所有项目的未读任务 ID（含收在组内、当前不可见的轮次）。"""
        keys = set(keys or ())
        if keys != self.unread:
            self.unread = keys
            self._schedule()

    def selection_set(self, key):
        """选中真实任务；传入组头键时落到最新一轮。返回解析后的真实 ID。"""
        real = self._resolve(key)
        if real is None:
            return None
        if real != self.selected:
            self.selected = real
            self._schedule()
        return real

    def reveal(self, key):
        """定位真实任务：组内轮次先展开所属组，再滚动到该轮（含最新一轮）。"""
        real = self._resolve(key)
        if real is None:
            return
        gid = self._group_of.get(real)
        if gid is not None and not self._expanded_now(gid):
            self._expanded.add(gid)
            self._collapsed.discard(gid)
            self._rebuild_keys()
            self._layout()
        if real not in self.keys or not self._cells:
            return
        self._scroll_to(self.keys.index(real))

    def _scroll_to(self, index):
        _, top, _, bottom, _ = self._slot(index)
        view = self.canvasy(0)
        if top < view or bottom > view + self.winfo_height():
            self.yview_moveto(self._row_edges[self._cells[index][1]] / self._row_edges[-1])

    def _activate(self, key):
        real = self._resolve(key)
        if real is None:
            return None
        self.selection_set(real)
        self.event_generate('<<CardSelect>>')
        return real

    def _click(self, event):
        self.focus_set()
        index = self._index_at(event.x, event.y)
        if index is None:
            return
        key = self.keys[index]
        gid = self._heads.get(key)
        if gid is not None and self._toggle_hit(index, event.x, event.y):
            self._toggle_group(gid)
            return
        self._activate(key)

    def _wheel(self, event):
        if event.delta:
            self.yview_scroll(-max(1, abs(event.delta) // 120) * (1 if event.delta > 0 else -1) * 3, 'units')
        return 'break'

    def _navigate(self, event):
        if not self.keys or not self._cells:
            return 'break'
        if self.selected in self.keys:
            i = self.keys.index(self.selected)
        else:
            gid = self._group_of.get(self.selected)
            head = next((head for head, group in self._heads.items()
                         if group == gid), None) if gid is not None else None
            i = self.keys.index(head) if head in self.keys else 0
        keysym = event.keysym
        last = len(self.keys) - 1
        if keysym == 'Home':
            i = 0
        elif keysym == 'End':
            i = last
        elif keysym in ('Prior', 'Next'):
            page = max(1, self.winfo_height() // self.pitch)
            i = max(0, min(last, i + (-page if keysym == 'Prior' else page)))
        elif keysym in ('Up', 'Down'):
            col, row = self._cells[i]
            target = self._cell_at(col, row + (-1 if keysym == 'Up' else 1))
            i = target if target is not None else max(0, min(last, i + (-1 if keysym == 'Up' else 1)))
        elif keysym in ('Left', 'Right'):
            col, row = self._cells[i]
            target = self._cell_at(col + (-1 if keysym == 'Left' else 1), row)
            i = target if target is not None else max(0, min(last, i + (-1 if keysym == 'Left' else 1)))
        self._activate(self.keys[i])
        self._scroll_to(i)
        return 'break'


class QuotaStrip(tk.Frame):
    groups = ('Codex', 'Gemini', 'Claude/GPT', 'DSH')
    periods = ('5 小时', '每周')

    def __init__(self, master, px, normal, strong, toggle):
        super().__init__(master, bg=UI_CARD, highlightthickness=1, highlightbackground=UI_LINE)
        self.px = px
        self._normal_family = normal[0]
        self._strong_family = strong[0]
        self.side = px(100)
        self._sync_fonts()
        self.headers = {}
        self.dials = {}
        self._dividers = [tk.Frame(self, bg=UI_RULE, bd=0, highlightthickness=0)
                          for _ in range(len(self.groups) - 1)]
        self._tips = {}
        self._hover = None
        self._tip_timer = None
        self._tip_window = None
        self._tip_font = normal
        self._last_samples = None
        self._vertical = None
        self.bind('<Configure>', self._fit_dials)
        self.bind('<Unmap>', lambda _e: self._hide_tip())
        self.bind('<Destroy>', lambda _e: self._hide_tip())
        for col, group in enumerate(self.groups):
            self.columnconfigure(col, weight=1, uniform='dial')
            header = tk.Label(self, text=group, fg=COLOR_NORMAL, bg=UI_CARD, font=strong, cursor='hand2')
            header.grid(row=0, column=col, pady=(px(4), 0))
            dial = tk.Canvas(self, width=self.side, height=self.side, bg=UI_CARD,
                             bd=0, highlightthickness=0, cursor='hand2')
            dial.grid(row=1, column=col, pady=(0, px(3)))
            for widget in (header, dial):
                widget.bind('<Motion>', lambda e, g=group: self._hover_quota(g, e))
                widget.bind('<Enter>', lambda e, g=group: self._hover_quota(g, e))
                widget.bind('<Leave>', lambda _e: self._hide_tip())
                widget.bind('<Button-1>', lambda _e: (self._hide_tip(), toggle()))
            self.headers[group], self.dials[group] = header, dial

    def _sync_fonts(self):
        """Scale dial numerals strictly in pixels from current dial diameter."""
        single_px = max(12, min(self.px(21), round(self.side * 0.22)))
        double_px = max(10, min(self.px(14), round(self.side * 0.148)))
        self._single_px = single_px
        self._double_px = double_px
        self.font_single = (self._strong_family, -single_px, 'bold')
        self.font_double = (self._normal_family, -double_px, 'bold')

    def arrange(self, vertical):
        px = self.px
        self._vertical = vertical
        side = self._dial_size()
        resized = side != self.side
        self.side = side
        self._sync_fonts()
        total_cols = 2 * len(self.groups) - 1
        total_rows = 3 * len(self.groups) - 1
        for col in range(total_cols):
            if vertical:
                self.columnconfigure(col, weight=int(col == 0), uniform='')
            else:
                is_group = (col % 2 == 0)
                self.columnconfigure(col, weight=int(is_group), uniform='dial' if is_group else '')
        for row in range(total_rows):
            if vertical:
                is_sep = (row % 3 == 2)
                self.rowconfigure(row, weight=0 if is_sep else 1)
            else:
                self.rowconfigure(row, weight=0)
        for div in self._dividers:
            div.grid_forget()
        for index, group in enumerate(self.groups):
            header = self.headers[group]
            dial = self.dials[group]
            if resized:
                dial.configure(width=self.side, height=self.side)
            header.configure(wraplength=px(116) if vertical else px(124))
            if vertical:
                base_row = index * 3
                header.grid(row=base_row, column=0, sticky='s', padx=px(2), pady=(px(4), px(2)))
                dial.grid(row=base_row + 1, column=0, sticky='n', pady=(0, px(4)))
                if index < len(self._dividers):
                    div = self._dividers[index]
                    div.configure(height=1, width=1)
                    div.grid(row=base_row + 2, column=0, sticky='ew', padx=px(12), pady=px(1))
            else:
                col = index * 2
                header.grid(row=0, column=col, sticky='s', padx=px(2), pady=(px(4), px(1)))
                dial.grid(row=1, column=col, sticky='n', pady=(0, px(4)))
                if index < len(self._dividers):
                    div = self._dividers[index]
                    div.configure(width=1, height=1)
                    div.grid(row=0, column=col + 1, rowspan=2, sticky='ns', pady=px(10))
        if resized and self._last_samples is not None:
            self.update_samples(*self._last_samples)

    def _dial_size(self):
        px = self.px
        if self._vertical:
            height = self.winfo_height()
            if height <= 1:
                return px(94)
            headings = sum(min(w.winfo_reqheight(), px(36)) for w in self.headers.values())
            return max(px(60), min(px(94), (height - headings - px(39)) // len(self.groups)))
        width = self.winfo_width()
        return px(82) if width <= 1 else max(px(54), min(px(82), (width - 2) // len(self.groups) - px(2)))

    def _fit_dials(self, _event):
        if self._vertical is None:
            return
        size = self._dial_size()
        if size == self.side:
            return
        self.side = size
        self._sync_fonts()
        for dial in self.dials.values():
            dial.configure(width=size, height=size)
        if self._last_samples is not None:
            self.update_samples(*self._last_samples)

    def _ring_geometry(self):
        center = self.side / 2
        outer_r = center - self.px(6)
        ring_gap = self.px(10) if self.side >= self.px(92) else max(self.px(7), round(self.side * 0.098))
        inner_r = outer_r - ring_gap
        return center, outer_r, inner_r, ring_gap

    def _ring_width(self):
        if self.side >= self.px(92):
            return max(2, self.px(4.5))
        if self.side >= self.px(72):
            return max(2, self.px(3.5))
        return max(2, self.px(3))

    def _dial_backdrop(self, dial, outer_r):
        center = self.side / 2
        face_r = max(4, outer_r + max(1, self.px(1)))
        dial.create_oval(
            center - face_r, center - face_r, center + face_r, center + face_r,
            fill=_mix(UI_CARD, UI_BG, .52), outline=UI_RULE, width=1, tags=('face',),
        )
        # Restrained cardinal micro-ticks for precision-instrument feel.
        tick_out = outer_r + self.px(4)
        tick_in = outer_r + self.px(2)
        for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
            dial.create_line(
                center + dx * tick_in, center + dy * tick_in,
                center + dx * tick_out, center + dy * tick_out,
                fill=UI_RULE, width=1, tags=('ticks',),
            )

    def _ring(self, dial, period, radius, number, stale):
        center = self.side / 2
        bounds = (center - radius, center - radius, center + radius, center + radius)
        width = self._ring_width()
        short = period in (self.periods[0], '滚动')
        color = COLOR_WARN if period == '每月' else UI_TEAL if short else UI_VIOLET
        ink = _mix(color, UI_CARD, .35) if stale else color
        track_color = _mix(UI_CARD, UI_LINE, .58)
        dial.create_oval(*bounds, width=width, outline=track_color, tags=('track', period))
        if number == 100:
            dial.create_oval(*bounds, width=width, outline=ink, tags=('fill', period))
        elif 0 < number < 100:
            dial.create_arc(*bounds, start=90, extent=-3.6 * number, style='arc',
                            width=width, outline=ink, tags=('fill', period))
            cap_r = width / 2
            for angle_deg in (90.0, 90.0 - 3.6 * number):
                rad = math.radians(angle_deg)
                cx = center + radius * math.cos(rad)
                cy = center - radius * math.sin(rad)
                dial.create_oval(
                    cx - cap_r, cy - cap_r, cx + cap_r, cy + cap_r,
                    fill=ink, outline='', tags=('cap', period),
                )
        return _mix(color, UI_MUTED, .42) if stale else color

    def _hover_quota(self, group, event):
        tips = self._tips.get(group, {})
        periods = tuple(tips)
        if len(periods) >= 2 and event.widget is self.dials[group]:
            center, outer_r, inner_r, ring_gap = self._ring_geometry()
            distance = ((event.x - center) ** 2 + (event.y - center) ** 2) ** 0.5
            inner_cut = outer_r - (len(periods)-1)*ring_gap - max(self.px(5), ring_gap // 2)
            if distance >= inner_cut:
                band = max(0, min(len(periods)-1, round((outer_r-distance)/ring_gap)))
                periods = (periods[band],)
            else:
                for item in event.widget.find_overlapping(event.x, event.y, event.x, event.y):
                    tags = event.widget.gettags(item)
                    if 'value' in tags:
                        periods = (tags[1],)
                        break
        target = (group, periods)
        if target != self._hover:
            self._hide_tip()
            if periods:
                self._hover = target
                self._tip_timer = self.after(350, self._show_tip)

    def _hide_tip(self):
        self._hover = None
        if self._tip_timer is not None:
            self.after_cancel(self._tip_timer)
            self._tip_timer = None
        if self._tip_window is not None:
            self._tip_window.destroy()
            self._tip_window = None

    def _show_tip(self):
        self._tip_timer = None
        if self._hover is None:
            return
        group, periods = self._hover
        tips = self._tips.get(group, {})
        text = '\n'.join(tips[p] for p in periods if p in tips)
        if not text:
            return
        tip = self._tip_window = tk.Toplevel(self)
        tip.withdraw()
        tip.overrideredirect(True)
        tip.attributes('-topmost', True)
        tk.Label(tip, text=text, font=self._tip_font, justify='left', fg=COLOR_NORMAL,
                 bg=UI_BG, padx=self.px(9), pady=self.px(6), highlightthickness=1,
                 highlightbackground=UI_LINE).pack()
        tip.update_idletasks()
        x, y = self.winfo_pointerxy()
        left, top, right, bottom = work_area((x, y, 1, 1), (0, 0, self.winfo_screenwidth(), self.winfo_screenheight()))
        w, h = tip.winfo_reqwidth(), tip.winfo_reqheight()
        above = y - h - self.px(9)
        y = above if above >= top else min(bottom - h, y + self.px(18))
        tip.geometry(f'+{max(left, min(x + self.px(8), right - w))}+{y}')
        tip.deiconify()

    def update_samples(self, samples, waiting):
        self._last_samples = (samples, waiting)
        now = time.time()
        center, outer_r, inner_r, _ = self._ring_geometry()
        for group in self.groups:
            source = group if group in ('Codex', 'DSH') else '反重力'
            rows, _, error = samples.get(source, ([], None, ''))
            rows = [r for r in rows if r.group == group or (group == 'Codex' and r.group_id == 'codex')]
            periods = self.periods
            buckets = {r.window: r for r in rows if r.window in periods}
            dial = self.dials[group]
            dial.delete('all')
            self._dial_backdrop(dial, outer_r)
            shown = [p for p in periods if p in buckets]
            double = len(shown) >= 2
            tips = {}
            state = ''
            drawn_values = 0
            for i, period in enumerate(shown):
                row = buckets.get(period)
                if row is None:
                    continue
                stale = bool(error or (row.reset is not None and row.reset <= now))
                if row.reset is None:
                    reset = '重置时间未报告'
                else:
                    local = time.localtime(row.reset)
                    reset = time.strftime('%m月%d日 ', local) + '周' + '一二三四五六日'[local.tm_wday] + time.strftime(' %H:%M 重置', local)
                tips[period] = f'{period}剩余 {row.remaining} · {reset}' + ('（上次记录）' if stale else '')
                radius = inner_r if i else outer_r
                number = row.remaining_percent
                if number is None and row.remaining.endswith('%'):
                    number = float(row.remaining[:-1].lstrip('<>'))
                if stale:
                    state = '上次'
                if number is None and not row.remaining.isdecimal():
                    # Missing / non-numeric quota must never be drawn as a 0% track.
                    bounds = (center - radius, center - radius, center + radius, center + radius)
                    dial.create_oval(*bounds, width=max(1, self.px(2)), outline=UI_RULE,
                                     dash=(2, 4), tags=('missing', period))
                    state = state or row.remaining
                    continue
                color = self._ring(dial, period, radius, number if number is not None else 0, stale)
                if double:
                    clear_r = max(8, inner_r - self._ring_width() / 2)
                    offset = min(round(clear_r * 0.44), max(round(self.side * 0.125), round(self._double_px * 0.72)))
                    optical = max(1, round(self._double_px * 0.08))
                    y = center + ((2 * i - 1) * offset) + optical
                    font = self.font_double
                else:
                    y = center + max(1, round(self._single_px * 0.07))
                    font = self.font_single
                dial.create_text(center, y, text=row.remaining, fill=color,
                                 font=font,
                                 tags=('value', period))
                drawn_values += 1
            if len(shown) == 2 and drawn_values == 2:
                half_bar = max(self.px(6), round(inner_r * 0.42))
                dial.create_line(center - half_bar, center, center + half_bar, center,
                                 fill=_mix(UI_RULE, UI_LINE, .55), tags=('divider',))
            if not buckets:
                bounds = (center - outer_r, center - outer_r, center + outer_r, center + outer_r)
                dial.create_oval(*bounds, width=max(1, self.px(2)), outline=UI_RULE,
                                 dash=(2, 4), tags=('missing',))
                dial.create_text(center, center, text='—', fill=UI_MUTED,
                                 font=self.font_double, tags=('missing',))
                state = error or ('未报告' if source in samples else waiting)
            elif drawn_values == 0:
                dial.create_text(center, center, text='—', fill=UI_MUTED,
                                 font=self.font_double, tags=('missing',))
            if any(r.window == '常规使用' and r.remaining == '受限' for r in rows):
                state = '受限'
            self.headers[group].configure(text=f'{group} · {state}' if state else group,
                                          fg=COLOR_WARN if state else COLOR_NORMAL)
            if self._hover and self._hover[0] == group and self._tips.get(group) != tips:
                self._hide_tip()
            self._tips[group] = tips
        self._fit_dials(None)


class SplitFrame(tk.Frame):
    """两栏容器：窄屏上下、宽屏左右，附带可拖动分隔条。

    切换方向只重排已有子控件（``grid``/``grid_forget``），不销毁、不重建，
    因此选中项、滚动位置和各文本区内容都会原样保留。
    ``sashpos`` 的用法与 ``ttk.PanedWindow`` 一致：``sashpos(0)`` 取第一栏尺寸，
    ``sashpos(0, 值)`` 设置第一栏尺寸（按最小尺寸夹紧）。
    """

    def __init__(self, master, thickness=6, background=UI_BG):
        super().__init__(master, background=background, highlightthickness=0, bd=0)
        self._background = background
        self._hover_bg = _mix(background, UI_TEAL, .26)
        self._gap = thickness
        self._horizontal = False
        self._flipped = False
        self._size = 0
        self._minimum = (1, 1)
        self._first = None
        self._second = None
        self._drag = None
        self.on_drag = None          # 用户拖动分隔条时回调（外部据此关闭自动定位）
        self.on_release = None
        self._sash = tk.Frame(self, background=background, bd=0, highlightthickness=0)
        self._sash.bind('<ButtonPress-1>', self._begin, add='+')
        self._sash.bind('<B1-Motion>', self._motion, add='+')
        self._sash.bind('<ButtonRelease-1>', self._release, add='+')
        self._sash.bind('<Enter>', lambda _e: self._sash.configure(background=self._hover_bg), add='+')
        self._sash.bind('<Leave>', lambda _e: self._sash.configure(background=self._background), add='+')

    @property
    def horizontal(self):
        return self._horizontal

    def set_panes(self, first, second):
        self._first, self._second = first, second
        self._arrange()

    def set_orientation(self, horizontal, minimum=(1, 1), size=None, *, flipped=False):
        """切换分栏方向；``minimum`` 为 (第一栏最小, 第二栏最小) 像素。"""
        self._horizontal = bool(horizontal)
        self._flipped = self._horizontal and flipped
        self._minimum = (max(1, int(minimum[0])), max(1, int(minimum[1])))
        if size:
            self._size = max(self._minimum[0], int(size))
        self._size = max(self._size, self._minimum[0])
        self._arrange()

    def _arrange(self):
        if self._first is None or self._second is None:
            return
        for index in range(3):
            self.grid_rowconfigure(index, weight=0, minsize=0)
            self.grid_columnconfigure(index, weight=0, minsize=0)
        for widget in (self._first, self._sash, self._second):
            widget.grid_forget()
        self._first.grid_propagate(False)
        gap = self._gap
        if self._horizontal:
            # The saved size always belongs to the task list, on either side of the sash.
            list_col, detail_col = (2, 0) if self._flipped else (0, 2)
            self._first.configure(width=self._size, height=1)
            self._first.grid(row=0, column=list_col, sticky='ns')
            self._sash.configure(width=gap, height=gap, cursor='sb_h_double_arrow')
            self._sash.grid(row=0, column=1, sticky='ns')
            self._second.grid(row=0, column=detail_col, sticky='nsew')
            self.grid_rowconfigure(0, weight=1)
            self.grid_columnconfigure(detail_col, weight=1)
        else:
            self._first.configure(width=1, height=self._size)
            self._first.grid(row=0, column=0, sticky='ew')
            self._sash.configure(width=gap, height=gap, cursor='sb_v_double_arrow')
            self._sash.grid(row=1, column=0, sticky='ew')
            self._second.grid(row=2, column=0, sticky='nsew')
            self.grid_columnconfigure(0, weight=1)
            self.grid_rowconfigure(2, weight=1)

    def sashpos(self, index=0, pos=None):
        if pos is None:
            return self._size
        span = self.winfo_width() if self._horizontal else self.winfo_height()
        low = self._minimum[0]
        high = max(low, span - self._gap - self._minimum[1])
        self._size = max(low, min(int(pos), high))
        self._apply_size()
        return self._size

    def _apply_size(self):
        if self._horizontal:
            self._first.configure(width=self._size)
        else:
            self._first.configure(height=self._size)

    def _begin(self, event):
        if self._first is None:
            return
        self._drag = (event.x_root, event.y_root, self._size)
        if self.on_drag is not None:
            self.on_drag()

    def _motion(self, event):
        if self._drag is None:
            return
        x0, y0, size = self._drag
        delta = event.x_root - x0 if self._horizontal else event.y_root - y0
        self.sashpos(0, size - delta if self._flipped else size + delta)

    def _release(self, _event=None):
        self._drag = None
        if self.on_release is not None:
            self.on_release()
