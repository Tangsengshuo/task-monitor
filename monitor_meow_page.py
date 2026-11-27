"""Per-chat controls and completion receipts in the monitor's existing detail notebook."""

import sqlite3
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from tkinter import font as tkfont
from tkinter import ttk

from monitor_meow import LABELS
from monitor_widgets import _mix, _readable, fit_text

REVIEW_STATES = {
    "needs_review",
    "notice_unconfirmed",
    "uncertain",
    "expired",
    "aborted",
    "unauthorized",
    "forbidden",
    "auth_failed",
    "rate_limited",
    "error",
    "closed",
}
ERROR_STATES = {
    "aborted",
    "unauthorized",
    "forbidden",
    "auth_failed",
    "error",
}
ACTIVE_STATES = {
    "received",
    "queued",
    "running",
    "sending",
    "submitting",
}
MUTED_STATES = {
    "ordinary",
    "disabled",
}
FILTERS = ("全部通知", "待手机回复", "需核查")
PAGE_SIZE = 20
DETAIL_FIELDS = (
    ("完成事件", "task"),
    ("原始轮次", "origin"),
    ("手机消息", "message_id"),
    ("续办轮次", "turn"),
)


def _row_get(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _state_visual(state):
    """Map receiver/outbox state to (semantic role, leading glyph)."""
    if state in ERROR_STATES:
        return "bad", "!"
    if state in REVIEW_STATES:
        return "warn", "!"
    if state == "waiting":
        return "waiting", "○"
    if state in ACTIVE_STATES:
        return "active", "●"
    if state == "ready":
        return "dispatched", "·"
    if state == "completed":
        return "good", "✓"
    if state in MUTED_STATES:
        return "muted", "–"
    return "muted", "?"


def _format_time(value, now=None):
    """Format an epoch timestamp with clear calendar distinction."""
    if value is None:
        return "—"
    try:
        stamp = datetime.fromtimestamp(float(value), timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError, TypeError):
        return "—"
    if not (1970 <= stamp.year <= 2100):
        return "—"
    current = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).astimezone()
    days = (current.date() - stamp.date()).days
    clock = stamp.strftime("%H:%M:%S")
    if days == 0:
        return f"今天 {clock}"
    if days == 1:
        return f"昨天 {clock}"
    if stamp.year == current.year:
        return stamp.strftime("%m-%d %H:%M:%S")
    return stamp.strftime("%Y-%m-%d %H:%M:%S")


def _compact_ids(names):
    """Build concise, collision-free ID suffixes so same-named chats stay distinguishable."""
    sids = list(names)
    short = {sid: (sid if len(sid) <= 12 else sid[:8]) for sid in sids}
    counts = {}
    for value in short.values():
        counts[value] = counts.get(value, 0) + 1
    if any(n > 1 for n in counts.values()):
        for sid in sids:
            if counts[short[sid]] > 1 and len(sid) > 12:
                short[sid] = f"{sid[:8]}…{sid[-4:]}"
        counts2 = {}
        for value in short.values():
            counts2[value] = counts2.get(value, 0) + 1
        for sid in sids:
            if counts2[short[sid]] > 1:
                short[sid] = sid
    return short


def _clean_multiline(value):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    return text if text.strip() else ""


class ReplyPage:
    def __init__(self, app, text, store):
        self.app, self.text, self.store = app, text, store
        self.frame = text.master
        self.thread = ""
        self.names = {}
        self._short_ids = {}
        self.source = None
        self.last_text = None
        self._last_view = None
        self._page = 0
        self._page_context = None
        self._display_inputs = None
        self.error = ""
        self.pending = None
        self._width = 0
        self._layout_width = 0
        self._narrow = getattr(app, "_layout", "narrow") != "wide"
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="monitor-meow")

        family = app._ui_font[0]
        self._small_bold_font = (family, 9, "bold")
        self._small_measure = tkfont.Font(root=app.root, font=app._small_font)
        self._badge_measure = tkfont.Font(root=app.root, font=self._small_bold_font)
        self._strong_measure = tkfont.Font(root=app.root, font=app._strong_font)

        self.controls = ttk.Frame(self.frame, style="PhoneBar.TFrame")
        self.controls.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.controls.columnconfigure(0, weight=1)

        self.top_rule = tk.Frame(self.controls, height=1)
        self.top_rule.grid(row=0, column=0, sticky="ew")

        self._bar = ttk.Frame(self.controls, style="PhoneBar.TFrame")
        self._bar.grid(row=1, column=0, sticky="ew")
        self._bar.columnconfigure(0, weight=1)

        self.picker = ttk.Combobox(
            self._bar,
            state="readonly",
            width=10,
            style="Phone.TCombobox",
            font=app._small_font,
            postcommand=self.choices,
        )
        self.picker.grid(row=0, column=0, sticky="ew", padx=(0, app._px(8)))
        self.picker.bind("<<ComboboxSelected>>", self.choose)

        self.on = tk.BooleanVar(value=False)
        self.toggle = ttk.Checkbutton(
            self._bar,
            text="MeoW 手机续办",
            variable=self.on,
            command=self.switch,
            style="PhoneToggle.TCheckbutton",
        )
        self.toggle.grid(row=0, column=1, sticky="e")
        self.toggle.state(["disabled"])

        self.filter_by = tk.StringVar(self.frame, FILTERS[0])
        self.details = tk.BooleanVar(self.frame, False)

        self._tools = ttk.Frame(self._bar, style="PhoneBar.TFrame")
        self._tools.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(app._px(5), 0))
        self._filter_label = ttk.Label(self._tools, text="筛选", style="PhoneBar.TLabel")
        self._filter_label.pack(side="left", padx=(0, app._px(5)))
        self.filters = ttk.Combobox(
            self._tools,
            width=11,
            state="readonly",
            textvariable=self.filter_by,
            values=FILTERS,
            style="Phone.TCombobox",
            font=app._small_font,
        )
        self.filters.pack(side="left")
        self.filters.bind("<<ComboboxSelected>>", lambda _: self.display())

        self.details_check = ttk.Checkbutton(
            self._tools,
            text="回执详情",
            variable=self.details,
            command=self.display,
            style="Phone.TCheckbutton",
        )
        self.details_check.pack(side="right")

        self.bottom_rule = tk.Frame(self.controls, height=1)
        self.bottom_rule.grid(row=2, column=0, sticky="ew")

        self.pager = ttk.Frame(self.frame, style="PhoneBar.TFrame")
        self.pager.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.older = ttk.Button(self.pager, text="较早通知", command=lambda: self._change_page(1))
        self.older.pack(side="right")
        self.newer = ttk.Button(self.pager, text="较新通知", command=lambda: self._change_page(-1))
        self.newer.pack(side="left")
        self.position = ttk.Label(self.pager, style="PhoneBar.TLabel", anchor="center")
        self.position.pack(expand=True)
        self.pager.grid_remove()

        self.text.bind("<Configure>", self._on_resize, add="+")
        self.sync_theme()
        self._apply_responsive_layout()

    def _resolve_color(self, style, name, option, fallback):
        value = style.lookup(name, option) or fallback
        try:
            return "#" + "".join(f"{v // 257:02x}" for v in self.app.root.winfo_rgb(value))
        except tk.TclError:
            return fallback

    def _style_popdown(self, combo, card, fg, select_bg, border):
        try:
            popdown = self.app.root.tk.eval(f"ttk::combobox::PopdownWindow {combo}")
            self.app.root.tk.call(popdown, "configure", "-background", border)
            self.app.root.tk.call(
                f"{popdown}.f.l",
                "configure",
                "-background",
                card,
                "-foreground",
                fg,
                "-selectbackground",
                select_bg,
                "-selectforeground",
                fg,
                "-highlightthickness",
                0,
                "-relief",
                "flat",
                "-font",
                self.app._small_font,
            )
        except tk.TclError:
            pass

    def _is_narrow(self):
        if self._width > 1:
            return self._width < self.app._px(440)
        return getattr(self.app, "_layout", "narrow") != "wide"

    def _available_text_width(self):
        px = self.app._px
        pad = px(8) if self._narrow else px(12)
        if self._width > 1:
            return max(px(180), self._width - 2 * pad - px(4))
        return px(340) if self._narrow else px(540)

    def _on_resize(self, event):
        width = getattr(event, "width", 0)
        if width <= 1:
            return
        self._width = width
        narrow = self._is_narrow()
        changed_mode = narrow != self._narrow
        if changed_mode or abs(width - self._layout_width) >= self.app._px(14):
            self._narrow = narrow
            self._layout_width = width
            self._apply_responsive_layout()
            if self.names and changed_mode:
                self._refresh_picker_values()
            if self.app._notebook.select() == str(self.frame):
                self.display()

    def _apply_responsive_layout(self):
        px = self.app._px
        narrow = self._narrow
        pad_x = px(8) if narrow else px(12)
        pad_y = px(6) if narrow else px(8)
        self._bar.configure(
            padding=(pad_x, px(6) if narrow else px(7), pad_x, px(5) if narrow else px(6))
        )

        # Keep toggle comfortably visible even if the pane becomes extremely narrow.
        ultra_narrow = self._width > 1 and self._width < px(270)
        if ultra_narrow:
            self.picker.grid_configure(row=0, column=0, columnspan=2, sticky="ew", padx=0)
            self.toggle.grid_configure(row=1, column=0, columnspan=2, sticky="w", pady=(px(4), 0))
            self._tools.grid_configure(row=2, column=0, columnspan=2, sticky="ew", pady=(px(4), 0))
        else:
            self.picker.grid_configure(row=0, column=0, columnspan=1, sticky="ew", padx=(0, px(8)))
            self.toggle.grid_configure(row=0, column=1, columnspan=1, sticky="e", pady=0)
            self._tools.grid_configure(row=1, column=0, columnspan=2, sticky="ew", pady=(px(5), 0))

        self.text.configure(padx=pad_x, pady=pad_y)

        avail = self._available_text_width()
        inner_indent = px(6) if narrow else px(8)
        right_margin = px(4) if narrow else px(8)
        head_tab = max(px(160), avail - right_margin)
        kv_key_width = max(px(58), self._small_measure.measure("完成事件") + px(12))
        kv_tab = inner_indent + kv_key_width

        self.text.tag_configure(
            "phone_head_row",
            lmargin1=inner_indent,
            lmargin2=inner_indent,
            rmargin=right_margin,
            tabs=(head_tab, "right"),
        )
        self.text.tag_configure(
            "phone_time_row",
            lmargin1=inner_indent,
            lmargin2=inner_indent,
            rmargin=right_margin,
        )
        self.text.tag_configure(
            "phone_body",
            font=self.app._ui_font if narrow else self.app._detail_font,
            lmargin1=inner_indent,
            lmargin2=inner_indent,
            rmargin=right_margin,
        )
        for alert_tag in ("phone_alert_warn", "phone_alert_bad"):
            self.text.tag_configure(
                alert_tag,
                lmargin1=inner_indent,
                lmargin2=inner_indent,
                rmargin=right_margin,
            )
        self.text.tag_configure(
            "phone_well",
            lmargin1=inner_indent,
            lmargin2=inner_indent if narrow else kv_tab,
            rmargin=right_margin,
            tabs=(kv_tab,),
        )
        self.text.tag_configure(
            "phone_error_box",
            lmargin1=inner_indent,
            lmargin2=inner_indent,
            rmargin=right_margin,
        )

    def sync_theme(self):
        px = self.app._px
        tree = self.app._tree
        style = ttk.Style(self.app.root)
        card = tree.palette["good"].surface
        outer_bg = self._resolve_color(style, "TFrame", "background", card)
        fg = tree.foreground
        subtle = tree.subtle
        muted = tree.muted
        meta = tree.meta_ink
        border = tree.border
        rule = tree.rule

        # Updating ttk styles can enqueue another ThemeChanged event. Only apply real changes.
        theme_key = (style.theme_use(), outer_bg, fg, subtle, muted, meta, border, rule, tree.palette)
        if theme_key == getattr(self, "_theme_key", None):
            return
        self._theme_key = theme_key

        active_ink = tree.palette["active"].ink
        waiting_ink = tree.palette["waiting"].ink
        dispatched_ink = tree.palette["dispatched"].ink
        unread_paint = tree.palette["unread"]
        warn_ink = tree.palette["timeout"].ink
        bad_ink = tree.palette["bad"].ink
        good_ink = tree.palette["good"].ink
        muted_ink = tree.palette["muted"].ink

        bar_bg = _mix(card, outer_bg, 0.35)
        field_bg = _mix(card, outer_bg, 0.55)
        hover_bg = _mix(card, border, 0.45)
        select_bg = _mix(card, active_ink, 0.22)
        well_bg = _mix(card, outer_bg, 0.42)
        head_bg = _mix(card, border, 0.22)
        current_bg = unread_paint.surface
        warn_bg = _mix(card, warn_ink, 0.13)
        bad_bg = _mix(card, bad_ink, 0.14)

        style.configure("PhoneBar.TFrame", background=bar_bg)
        style.configure(
            "PhoneBar.TLabel", background=bar_bg, foreground=muted, font=self.app._small_font
        )
        style.configure(
            "Phone.TCombobox",
            fieldbackground=field_bg,
            background=field_bg,
            foreground=fg,
            arrowcolor=subtle,
            bordercolor=border,
            lightcolor=field_bg,
            darkcolor=field_bg,
            selectbackground=field_bg,
            selectforeground=fg,
            padding=(px(5), px(2)),
            font=self.app._small_font,
        )
        style.map(
            "Phone.TCombobox",
            fieldbackground=[("disabled", bar_bg), ("readonly", field_bg)],
            foreground=[("disabled", muted), ("readonly", fg)],
            background=[("disabled", bar_bg), ("pressed", select_bg), ("active", hover_bg)],
            arrowcolor=[("disabled", muted), ("active", active_ink)],
            bordercolor=[("focus", active_ink), ("hover", subtle)],
            selectbackground=[("readonly", field_bg)],
            selectforeground=[("readonly", fg)],
        )
        style.configure(
            "Phone.TCheckbutton",
            background=bar_bg,
            foreground=subtle,
            font=self.app._small_font,
            indicatorbackground=field_bg,
            indicatorforeground=active_ink,
            padding=(px(3), px(1)),
        )
        style.map(
            "Phone.TCheckbutton",
            background=[("active", bar_bg), ("disabled", bar_bg)],
            foreground=[("disabled", muted), ("selected", fg), ("active", active_ink)],
            indicatorbackground=[("disabled", bar_bg), ("selected", select_bg)],
            indicatorforeground=[("disabled", muted), ("selected", active_ink)],
        )
        style.configure(
            "PhoneToggle.TCheckbutton",
            background=bar_bg,
            foreground=subtle,
            font=self.app._small_font,
            indicatorbackground=field_bg,
            indicatorforeground=active_ink,
            padding=(px(3), px(1)),
        )
        style.map(
            "PhoneToggle.TCheckbutton",
            background=[("active", bar_bg), ("disabled", bar_bg)],
            foreground=[("disabled", muted), ("selected", active_ink), ("active", fg)],
            indicatorbackground=[("disabled", bar_bg), ("selected", select_bg)],
            indicatorforeground=[("disabled", muted), ("selected", active_ink)],
        )

        self._style_popdown(self.picker, card, fg, select_bg, border)
        self._style_popdown(self.filters, card, fg, select_bg, border)

        self.frame.configure(background=card)
        self.top_rule.configure(background=rule)
        self.bottom_rule.configure(background=rule)
        self.text.configure(
            background=card,
            foreground=fg,
            selectbackground=select_bg,
            selectforeground=fg,
            inactiveselectbackground=select_bg,
        )

        # Overview header tags
        self.text.tag_configure(
            "phone_title",
            font=self.app._title_font,
            foreground=fg,
            spacing1=px(1),
            spacing2=px(2),
            spacing3=px(3),
            wrap="char",
        )
        self.text.tag_configure(
            "phone_overview",
            font=self.app._small_font,
            foreground=meta,
            spacing1=px(1),
            spacing2=px(2),
            spacing3=px(4),
            wrap="word",
        )
        pill_on_bg = _mix(card, active_ink, 0.16)
        pill_off_bg = _mix(card, border, 0.28)
        self.text.tag_configure(
            "phone_pill_on",
            font=self._small_bold_font,
            foreground=_readable(active_ink, pill_on_bg, fg),
            background=pill_on_bg,
        )
        self.text.tag_configure(
            "phone_pill_off",
            font=self._small_bold_font,
            foreground=_readable(muted_ink, pill_off_bg, fg),
            background=pill_off_bg,
        )
        self.text.tag_configure("phone_meta", font=self.app._small_font, foreground=meta)
        self.text.tag_configure("phone_sep", font=self.app._small_font, foreground=muted)
        self.text.tag_configure("phone_stat", font=self.app._small_font, foreground=subtle)
        self.text.tag_configure(
            "phone_stat_waiting", font=self._small_bold_font, foreground=waiting_ink
        )
        self.text.tag_configure("phone_stat_bad", font=self._small_bold_font, foreground=warn_ink)
        self.text.tag_configure(
            "phone_filter_hint",
            font=self.app._small_font,
            foreground=muted,
            spacing1=px(1),
            spacing3=px(4),
        )
        self.text.tag_configure(
            "phone_empty",
            font=self.app._ui_font,
            foreground=meta,
            spacing1=px(10),
            spacing2=px(3),
            spacing3=px(4),
            wrap="char",
        )

        # Notification item header & status distinction
        self.text.tag_configure(
            "phone_head_row",
            background=head_bg,
            spacing1=px(10),
            spacing2=px(2),
            spacing3=px(3),
            wrap="word",
        )
        self.text.tag_configure(
            "phone_head_current",
            background=current_bg,
        )
        self.text.tag_configure(
            "phone_time_row",
            background=head_bg,
            spacing1=0,
            spacing2=px(1),
            spacing3=px(3),
            wrap="word",
        )
        self.text.tag_configure(
            "phone_time_row_current",
            background=current_bg,
        )
        self.text.tag_configure(
            "phone_time",
            font=self.app._small_font,
            foreground=_readable(meta, head_bg, fg),
        )
        self.text.tag_configure(
            "phone_time_current",
            font=self.app._small_font,
            foreground=_readable(meta, current_bg, fg),
        )
        current_chip_bg = _mix(current_bg, unread_paint.ink, 0.20)
        self.text.tag_configure(
            "phone_current_badge",
            font=self._small_bold_font,
            foreground=_readable(unread_paint.ink, current_chip_bg, fg),
            background=current_chip_bg,
        )

        role_specs = {
            "waiting": (waiting_ink, 0.14),
            "active": (active_ink, 0.17),
            "dispatched": (dispatched_ink, 0.10),
            "good": (good_ink, 0.0),
            "muted": (muted_ink, 0.0),
            "warn": (warn_ink, 0.17),
            "bad": (bad_ink, 0.18),
        }
        for role, (ink, tint) in role_specs.items():
            chip_bg = _mix(head_bg, ink, tint) if tint else ""
            chip_fg = _readable(ink, chip_bg or head_bg, fg)
            self.text.tag_configure(
                "phone_" + role,
                font=self.app._strong_font,
                foreground=chip_fg,
                background=chip_bg,
            )

        # Summary body
        self.text.tag_configure(
            "phone_body",
            foreground=_mix(card, fg, 0.94),
            spacing1=px(4),
            spacing2=px(3),
            spacing3=px(4),
            wrap="char",
        )

        # Review status explanation callouts
        warn_text_fg = _readable(_mix(fg, warn_ink, 0.25), warn_bg, fg)
        bad_text_fg = _readable(_mix(fg, bad_ink, 0.25), bad_bg, fg)
        self.text.tag_configure(
            "phone_alert_warn",
            background=warn_bg,
            foreground=warn_text_fg,
            font=self.app._small_font,
            spacing1=px(3),
            spacing2=px(2),
            spacing3=px(4),
            wrap="char",
        )
        self.text.tag_configure(
            "phone_alert_bad",
            background=bad_bg,
            foreground=bad_text_fg,
            font=self.app._small_font,
            spacing1=px(3),
            spacing2=px(2),
            spacing3=px(4),
            wrap="char",
        )
        self.text.tag_configure(
            "phone_alert_label_warn",
            font=self._small_bold_font,
            foreground=_readable(warn_ink, warn_bg, fg),
        )
        self.text.tag_configure(
            "phone_alert_label_bad",
            font=self._small_bold_font,
            foreground=_readable(bad_ink, bad_bg, fg),
        )

        # Collapsible receipt detail well
        self.text.tag_configure(
            "phone_well",
            background=well_bg,
            foreground=_readable(subtle, well_bg, fg),
            font=self.app._small_font,
            spacing1=px(2),
            spacing2=px(2),
            spacing3=px(2),
            wrap="char",
        )
        self.text.tag_configure(
            "phone_key",
            font=self.app._small_font,
            foreground=_readable(muted, well_bg, fg),
        )
        self.text.tag_configure(
            "phone_val",
            font=self.app._small_font,
            foreground=_readable(subtle, well_bg, fg),
        )

        # Error callout
        self.text.tag_configure(
            "phone_error_box",
            background=bad_bg,
            foreground=_readable(bad_ink, bad_bg, fg),
            font=self.app._strong_font,
            spacing1=px(8),
            spacing2=px(2),
            spacing3=px(4),
            wrap="char",
        )

        # Ensure inline badges paint cleanly on top of row backgrounds.
        for name in ("phone_head_current", "phone_time_row_current"):
            self.text.tag_raise(name)
        for name in (
            "phone_waiting",
            "phone_active",
            "phone_dispatched",
            "phone_good",
            "phone_muted",
            "phone_warn",
            "phone_bad",
            "phone_current_badge",
            "phone_time",
            "phone_time_current",
            "phone_alert_label_warn",
            "phone_alert_label_bad",
            "phone_key",
            "phone_val",
        ):
            self.text.tag_raise(name)

    def _picker_label(self, sid, title):
        suffix = self._short_ids.get(sid, sid if len(sid) <= 12 else sid[:8])
        clean_title = " ".join((title or "Codex 聊天").split()) or "Codex 聊天"
        max_title_px = self.app._px(130 if self._narrow else 280)
        fitted = fit_text(self._small_measure, clean_title, max_title_px)
        return f"{fitted}  ·  {suffix}"

    def _refresh_picker_values(self):
        self._short_ids = _compact_ids(self.names)
        self.picker["values"] = [self._picker_label(sid, title) for sid, title in self.names.items()]
        if self.thread and self.thread in self.names:
            self.picker.set(self._picker_label(self.thread, self.names[self.thread]))

    def choices(self):
        if self.store is None:
            return
        try:
            self.names = dict(self.store.chats())
            self._refresh_picker_values()
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.error = str(exc)
            self.display()

    def choose(self, _event=None):
        index = self.picker.current()
        if 0 <= index < len(self.names):
            self.thread = list(self.names)[index]
            self.display()

    def switch(self):
        try:
            self.store.switch(self.thread, self.on.get())
            self.error = ""
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.error = str(exc)
        self.display()

    def show(self):
        if self.app._notebook.select() != str(self.frame):
            return
        task = self.app._selected_task()
        source = (task.id, task.codex_chat) if task else ("", "")
        if source != self.source:
            self.source = source
            self.thread = source[1] or ""
            self.choices()
        self.display()

    def _change_page(self, delta):
        self._page += delta
        self.display()

    def _page_rows(self, rows, origin):
        context = (self.thread, self.filter_by.get(), origin)
        if context != self._page_context:
            self._page_context = context
            self._page = 0
        last = max(0, (len(rows) - 1) // PAGE_SIZE)
        self._page = max(0, min(last, self._page))
        if last:
            self.pager.grid()
            self.position.configure(text=f"{self._page + 1} / {last + 1}")
            self.newer.state(["!disabled" if self._page else "disabled"])
            self.older.state(["!disabled" if self._page < last else "disabled"])
        else:
            self.pager.grid_remove()
        start = self._page * PAGE_SIZE
        ordered = sorted(rows, key=lambda row: row["origin"] != origin) if origin else rows
        return ordered[start : start + PAGE_SIZE]

    def _build_render_plan(self):
        setup_hint = self.store.setup_hint() if self.store else ""
        paragraphs = [(("phone_empty",), [(setup_hint, ())])] if setup_hint else []
        narrow = self._narrow
        avail = self._available_text_width()
        px = self.app._px

        if not self.store or not self.thread:
            self._display_inputs = None
            self.pager.grid_remove()
        if not self.store:
            self.picker.set("")
            self.picker["values"] = ()
            self.picker.state(["disabled"])
            self.toggle.state(["disabled"])
            self.on.set(False)
            paragraphs.append((("phone_empty",), [("演示模式不发送手机通知。", ())]))
        elif not self.thread:
            self.picker.state(["!disabled", "readonly"])
            self.picker.set("")
            self.toggle.state(["disabled"])
            self.on.set(False)
            paragraphs.append((("phone_empty",), [("请选择要接收手机续办的 Codex 聊天。", ())]))
        else:
            self.picker.state(["!disabled", "readonly"])
            title = self.names.get(self.thread, "Codex 聊天")
            self.picker.set(self._picker_label(self.thread, title))
            try:
                enabled = bool(self.store.enabled(self.thread))
                self.toggle.state(["disabled" if setup_hint and not enabled else "!disabled"])
                self.on.set(enabled)
                events = list(self.store.events(self.thread))
                task = self.app._selected_task()
                origin = (
                    getattr(task, "turn_id", None) if task and task.codex_chat == self.thread else None
                )
                selected = self.filter_by.get()
                # Polling unchanged receipts should preserve selection without remeasuring text in Tk.
                inputs = (
                    self.thread,
                    title,
                    enabled,
                    selected,
                    self.details.get(),
                    self._page,
                    origin,
                    narrow,
                    avail,
                    time.localtime()[:3],
                    self.error,
                    setup_hint,
                    events,
                )
                if inputs == self._display_inputs:
                    return None
                self._display_inputs = inputs

                # Level 1: Chat title & status overview
                paragraphs.append((("phone_title",), [(title, ())]))

                waiting = sum(_row_get(row, "state") == "waiting" for row in events)
                review = sum(_row_get(row, "state") in REVIEW_STATES for row in events)
                pill_text = " ● 续办已开启 " if enabled else " ○ 续办已关闭 "
                pill_tag = ("phone_pill_on",) if enabled else ("phone_pill_off",)

                stat_spans = [
                    (f"{len(events)} 条通知", ("phone_stat",)),
                    ("  ·  ", ("phone_sep",)),
                    (
                        f"{waiting} 条待手机回复",
                        ("phone_stat_waiting",) if waiting else ("phone_meta",),
                    ),
                ]
                if review:
                    stat_spans.extend(
                        [
                            ("  ·  ", ("phone_sep",)),
                            (f"{review} 条需核查", ("phone_stat_bad",)),
                        ]
                    )

                if narrow:
                    paragraphs.append((("phone_overview",), [(pill_text, pill_tag)]))
                    paragraphs.append((("phone_overview",), stat_spans))
                else:
                    paragraphs.append(
                        (
                            ("phone_overview",),
                            [(pill_text, pill_tag), ("  ·  ", ("phone_sep",)), *stat_spans],
                        )
                    )

                show_details = bool(self.details.get())
                if show_details:
                    sep = "  " if narrow else "\t"
                    paragraphs.append(
                        (
                            ("phone_well",),
                            [("聊天 UUID", ("phone_key",)), (sep + self.thread, ("phone_val",))],
                        )
                    )

                visible = [
                    row
                    for row in events
                    if selected == FILTERS[0]
                    or (selected == FILTERS[1] and _row_get(row, "state") == "waiting")
                    or (selected == FILTERS[2] and _row_get(row, "state") in REVIEW_STATES)
                ]

                if events and selected != FILTERS[0]:
                    paragraphs.append(
                        (
                            ("phone_filter_hint",),
                            [(f"{selected}  ·  显示 {len(visible)} / {len(events)} 条", ())],
                        )
                    )

                if not events:
                    paragraphs.append(
                        (
                            ("phone_empty",),
                            [
                                (
                                    "下一轮给出最终答复时将通知手机。"
                                    if enabled
                                    else "开启续办后，新完成的轮次会通知手机。",
                                    (),
                                )
                            ],
                        )
                    )
                elif not visible:
                    paragraphs.append((("phone_empty",), [("当前筛选下没有通知。", ())]))

                now = time.time()
                for row in self._page_rows(visible, origin):
                    state = _row_get(row, "state", "")
                    role, symbol = _state_visual(state)
                    label = LABELS.get(state, state)
                    badge_text = f" {symbol} {label} " if symbol else f" {label} "
                    is_current = origin is not None and _row_get(row, "origin") == origin
                    stamp = _format_time(_row_get(row, "ended"), now=now)

                    head_tags = (
                        ("phone_head_row", "phone_head_current") if is_current else ("phone_head_row",)
                    )
                    time_row_tags = (
                        ("phone_time_row", "phone_time_row_current")
                        if is_current
                        else ("phone_time_row",)
                    )
                    time_tag = ("phone_time_current",) if is_current else ("phone_time",)

                    left_width = self._strong_measure.measure(badge_text)
                    if is_current:
                        left_width += self._badge_measure.measure("  当前任务 ")
                    time_width = self._small_measure.measure(stamp)
                    inline_time = not narrow and (left_width + px(18) + time_width) <= avail

                    head_spans = [(badge_text, ("phone_" + role,))]
                    if is_current:
                        head_spans.extend([("  ", ()), (" 当前任务 ", ("phone_current_badge",))])
                    if inline_time:
                        head_spans.extend([("\t", ()), (stamp, time_tag)])
                    paragraphs.append((head_tags, head_spans))

                    if not inline_time:
                        paragraphs.append((time_row_tags, [(stamp, time_tag)]))

                    # Level 3: Primary summary body
                    summary = _clean_multiline(_row_get(row, "summary", ""))
                    if summary:
                        paragraphs.append((("phone_body",), [(summary, ())]))

                    # Level 4: Review callout when state requires review
                    detail = _clean_multiline(_row_get(row, "detail", ""))
                    if detail and state in REVIEW_STATES:
                        alert_role = "bad" if state in ERROR_STATES else "warn"
                        paragraphs.append(
                            (
                                ("phone_alert_" + alert_role,),
                                [
                                    ("状态说明", ("phone_alert_label_" + alert_role,)),
                                    ("  " + detail, ()),
                                ],
                            )
                        )

                    # Level 5: Collapsible receipt details well
                    if show_details:
                        kv_sep = "  " if narrow else "\t"
                        kv_rows = []
                        for field_label, key in DETAIL_FIELDS:
                            val = _row_get(row, key)
                            if val:
                                kv_rows.append((field_label, str(val)))
                        if detail and state not in REVIEW_STATES:
                            kv_rows.append(("状态说明", detail))
                        for field_label, val in kv_rows:
                            paragraphs.append(
                                (
                                    ("phone_well",),
                                    [(field_label, ("phone_key",)), (kv_sep + val, ("phone_val",))],
                                )
                            )
            except (OSError, sqlite3.Error) as exc:
                self._display_inputs = None
                self.pager.grid_remove()
                paragraphs.append((("phone_error_box",), [(str(exc), ())]))

        if self.error:
            paragraphs.append((("phone_error_box",), [(self.error, ())]))
        return paragraphs

    def _paint_plan(self, paragraphs, reset_scroll=False):
        t = self.text
        top = "1.0" if reset_scroll else t.index("@0,0")
        t.delete("1.0", "end")
        for idx, (para_tags, spans) in enumerate(paragraphs):
            if idx:
                t.insert("end", "\n", ())
            start = t.index("end-1c")
            for seg_text, seg_tags in spans:
                t.insert("end", seg_text, seg_tags)
            end = t.index("end-1c")
            for tag in para_tags:
                t.tag_add(tag, start, f"{end} lineend +1c")
        t.yview(top)

    def display(self):
        paragraphs = self._build_render_plan()
        if paragraphs is None:
            return
        view_key = (self.thread, self.filter_by.get(), self._page)
        render_key = (paragraphs, self._narrow, self._available_text_width())
        if render_key == self.last_text:
            return
        reset_scroll = self._last_view is not None and view_key != self._last_view
        self._paint_plan(paragraphs, reset_scroll=reset_scroll)
        self.last_text = render_key
        self._last_view = view_key

    def refresh(self):
        if self.store and (self.pending is None or self.pending.done()):
            if self.pending:
                try:
                    self.pending.result()
                    self.error = ""
                except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                    self.error = "续办记录暂不可用 · " + type(exc).__name__
            self.pending = self.executor.submit(self.store.tick)
        self.show()

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)
