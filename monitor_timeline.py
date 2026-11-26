"""Inline event details for the task monitor's read-only timeline."""
from collections import Counter
from monitor_widgets import (
    UI_BG, UI_CARD, UI_MUTED, UI_RULE, UI_SUBTLE, UI_TEAL, UI_VIOLET,
    COLOR_NORMAL, COLOR_WARN, _mix, fit_text,
)
from tkinter import font as tkfont


class TimelineView:
    def __init__(self, text, px, clock):
        self.text, self.px, self.clock = text, px, clock
        self.task = None
        self.rows = []
        self.expanded = set()
        self.signature = None
        self.raw = ''
        self.press = None
        self.width = 0
        self.font = tkfont.Font(root=text, font=('Times New Roman', 11))
        self._stamp_font = tkfont.Font(root=text, font=('Times New Roman', 9))
        self._tab_stamp = max(px(14), self._stamp_font.measure('▾') + px(6))
        self._tab_rail = self._tab_stamp + max(px(50), self._stamp_font.measure('00:00:00') + px(8))
        self._tab_event = self._tab_rail + max(px(12), self._stamp_font.measure('│') + px(8))
        text.configure(tabs=(self._tab_stamp, self._tab_rail, self._tab_event))

        well = _mix(UI_BG, UI_CARD, 0.36)
        detail_fg = _mix(COLOR_NORMAL, UI_SUBTLE, 0.34)
        detail_err_fg = _mix(COLOR_WARN, COLOR_NORMAL, 0.38)
        event_fg = _mix(COLOR_NORMAL, UI_SUBTLE, 0.14)

        text.tag_configure('step', spacing1=px(2), spacing3=px(3))
        text.tag_configure('chevron', foreground=UI_MUTED, font=('Times New Roman', 9))
        text.tag_configure('chevron_open', foreground=UI_TEAL, font=('Times New Roman', 9))
        text.tag_configure('stamp', foreground=UI_MUTED, font=('Times New Roman', 9))
        text.tag_configure('rail', foreground=UI_RULE, font=('Times New Roman', 9))
        text.tag_configure('actor', foreground=UI_TEAL, font=('Times New Roman', 11))
        text.tag_configure('reply', foreground=UI_VIOLET, font=('Times New Roman', 11))
        text.tag_configure('error', foreground=COLOR_WARN, font=('Times New Roman', 11, 'bold'))
        text.tag_configure('event', foreground=event_fg, font=('Times New Roman', 11))
        text.tag_configure('event_actor', foreground=UI_SUBTLE, font=('Times New Roman', 11))
        text.tag_configure('empty', foreground=UI_MUTED, font=('Times New Roman', 10), spacing1=px(4))
        text.tag_configure(
            'detail',
            foreground=detail_fg,
            background=well,
            font=('Times New Roman', 10),
            lmargin1=self._tab_event,
            lmargin2=self._tab_event,
            rmargin=px(10),
            spacing1=px(4),
            spacing2=px(2),
            spacing3=px(6),
        )
        text.tag_configure('detail_error', foreground=detail_err_fg)
        # Keyboard row cursor: only painted while the timeline has focus.
        self.cursor = None
        self._focused = False
        self._cursor_bg = _mix(UI_CARD, UI_TEAL, 0.14)
        text.tag_configure('cursor', background='')
        text.tag_bind('step', '<ButtonPress-1>', self._press)
        text.tag_bind('step', '<ButtonRelease-1>', self._toggle)
        text.tag_bind('step', '<Enter>', lambda _: text.configure(cursor='hand2'))
        text.tag_bind('step', '<Leave>', lambda _: text.configure(cursor='xterm'))
        text.bind('<Configure>', self._resize, add='+')
        text.bind('<Return>', self._key_toggle, add='+')
        text.bind('<space>', self._key_toggle, add='+')
        text.bind('<Up>', lambda _e: self._step(-1))
        text.bind('<Down>', lambda _e: self._step(1))
        text.bind('<FocusIn>', lambda _e: self._set_focus(True), add='+')
        text.bind('<FocusOut>', lambda _e: self._set_focus(False), add='+')

    def _set_focus(self, focused):
        self._focused = focused
        self.text.tag_configure('cursor', background=self._cursor_bg if focused else '')

    def _cursor_row(self):
        return next((i for i, row in enumerate(self.rows) if row[0] == self.cursor), None)

    def _paint_cursor(self):
        t = self.text
        t.tag_remove('cursor', '1.0', 'end')
        row = self._cursor_row()
        ranges = t.tag_ranges(f'row{row}') if row is not None else ()
        if ranges:
            t.tag_add('cursor', ranges[0], f'{ranges[0]} lineend +1c')
            t.tag_raise('cursor')

    def ensure_cursor(self):
        """Give keyboard users a starting row (the latest event) without expanding it."""
        if self.rows and self._cursor_row() is None:
            self.cursor = self.rows[-1][0]
            self._paint_cursor()

    def _step(self, delta):
        if not self.rows:
            return 'break'
        row = self._cursor_row()
        row = len(self.rows) - 1 if row is None else max(0, min(len(self.rows) - 1, row + delta))
        self.cursor = self.rows[row][0]
        self._paint_cursor()
        start = self.text.tag_ranges(f'row{row}')[0]
        self.text.mark_set('insert', start)
        self.text.see(start)
        return 'break'

    def _resize(self, event):
        if self.width != event.width:
            self.width = event.width
            if self.task is not None:
                self._draw()

    def render(self, task):
        signature = (task.id, task.direction, task.status, tuple(task.events or ()), task.result, task.receipt_error, task.reported_model, task.host_messages)
        if signature == self.signature:
            return
        changed = not self.task or self.task.id != task.id
        if changed:
            self.expanded.clear()
            self.cursor = None
        self.task, self.signature = task, signature
        origin, _, target = (task.direction or '').replace('->', '→').partition('→')
        origin, target = origin.strip() or '发起端', target.strip() or '执行端'
        if target == 'Gemini' and (task.reported_model or '').lower().startswith('claude-'):
            target = 'Claude'
        rows, counts, lines = [], Counter(), []
        host_notes = {(at, ('发起端本轮最终答复' if final else '发起端本轮进展')+'\n'+text)
                      for at, final, text in task.host_messages or ()}
        for when, raw in task.events or ():
            key = (when, raw, counts[when, raw])
            counts[when, raw] += 1
            detail = raw
            prefix = ''
            if (when, raw) in host_notes:
                kind, _, detail = raw.partition('\n')
                label = origin + (' 本轮最终答复' if kind.endswith('最终答复') else ' 本轮进展')
                tag = 'reply' if kind.endswith('最终答复') else 'actor'
            elif raw == '发起端记录了派单':
                label, tag = f'{origin} 发出任务', 'actor'
            elif raw == '执行端会话已启动':
                label, tag = f'{target} 开始执行', 'actor'
            elif raw == '执行端已输出回复':
                label, tag = f'{target} 已输出回复', 'reply'
            elif raw.endswith(' · 发起端工具回执'):
                state = raw.partition(' · ')[0]
                label = f'{origin} 已收到回执' if state == '已返回发起端' else f'{origin} · {state}'
                tag = 'reply' if state == '已返回发起端' else 'error'
                if state == '回执超时':
                    label = f'{origin} 等待回执超时'
                if tag == 'error':
                    detail = task.receipt_error or task.result or raw
            elif raw.startswith('已写入修改 · '):
                label, tag = raw, 'reply'
            elif raw.startswith('调用 '):
                prefix = f'{target} '
                label, tag = raw, 'event'
            else:
                label = ' '.join(raw[:240].split()) or '（空事件）'
                if len(raw) > 240:
                    label += '…'
                tag = 'event'
            rows.append((key, self.clock(when), prefix, label, detail, tag))
            lines.append(f'{self.clock(when)}  │ {raw}')
        self.rows = rows
        self.raw = '\n'.join(lines)
        self._draw(reset=changed)

    def _draw(self, reset=False):
        t = self.text
        top = '1.0' if reset else t.index('@0,0')
        t.delete('1.0', 'end')
        if not self.rows:
            t.insert('end', '（该任务没有事件记录）', ('empty',))
        available = max(self.px(60), self.width - 2 * int(t['padx']) - self._tab_event - self.px(10))
        for i, (key, stamp, prefix, label, detail, tag) in enumerate(self.rows):
            if i:
                t.insert('end', '\n')
            marker = f'row{i}'
            opened = key in self.expanded
            chev_tag = 'chevron_open' if opened else 'chevron'
            t.insert('end', ('▾' if opened else '▸') + '\t', (chev_tag, 'step', marker))
            t.insert('end', stamp + '\t', ('stamp', 'step', marker))
            t.insert('end', '│\t', ('rail', 'step', marker))
            full_label = prefix + label
            fitted = fit_text(self.font, full_label, available)
            if prefix and fitted.startswith(prefix):
                t.insert('end', prefix, ('event_actor', 'step', marker))
                t.insert('end', fitted[len(prefix):], (tag, 'step', marker))
            else:
                t.insert('end', fitted, (tag, 'step', marker))
            if opened:
                t.insert('end', '\n')
                detail_tags = ('detail', 'detail_error') if tag == 'error' else ('detail',)
                t.insert('end', detail, detail_tags)
        self._paint_cursor()
        t.yview(top)

    def show_latest(self):
        if not self.rows:
            return
        last = len(self.rows) - 1
        if self.task and self.task.status in ('回执超时', '已超时', '失败', '已取消'):
            last = next((i for i in range(last, -1, -1) if self.rows[i][-1] == 'error'), last)
            self.expanded.add(self.rows[last][0])
            self._draw()
        self.cursor = self.rows[last][0]
        self._paint_cursor()
        t = self.text
        t.update_idletasks()
        t.count('1.0', 'end', 'update', 'ypixels')
        start = t.tag_ranges(f'row{last}')
        if start:
            t.yview(start[0])

    def _press(self, event):
        self.press = event.x, event.y

    def _toggle_row_at(self, index):
        for tag in self.text.tag_names(index):
            if tag.startswith('row') and tag[3:].isdigit():
                return self._toggle_row(int(tag[3:]))
        return False

    def _toggle_row(self, row):
        key = self.rows[row][0]
        tag = f'row{row}'
        self.cursor = key
        self.expanded.symmetric_difference_update((key,))
        self._draw()
        # Wrapped details change the scroll range. Keep the clicked event in view.
        self.text.count('1.0', 'end', 'update', 'ypixels')
        header = self.text.tag_ranges(tag)[0]
        following = self.text.tag_ranges(f'row{row + 1}')
        end = self.text.index(f'{following[0]} - 2 chars' if following else 'end-2c')
        if key in self.expanded and self.text.bbox(end) is None:
            self.text.yview(header)
        else:
            self.text.see(header)
        return True

    def _toggle(self, event):
        start, self.press = self.press, None
        if start is None or max(abs(event.x - start[0]), abs(event.y - start[1])) > self.px(3):
            return
        self._toggle_row_at(f'@{event.x},{event.y}')

    def _key_toggle(self, _event=None):
        # Always consume Enter/Space: the read-only Text must never insert them.
        row = self._cursor_row()
        if row is not None:
            self._toggle_row(row)
        else:
            self._toggle_row_at('insert')
        return 'break'

    def clear(self):
        self.task = self.signature = self.cursor = None
        self.rows.clear()
        self.expanded.clear()
        self.raw = ''
