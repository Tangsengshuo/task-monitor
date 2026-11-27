"""Per-chat controls and completion receipts in the monitor's existing detail notebook."""

import sqlite3
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import ttk

from monitor_meow import LABELS


class ReplyPage:
    def __init__(self, app, text, store):
        self.app, self.text, self.store = app, text, store
        self.frame = text.master
        self.thread = ""
        self.names = {}
        self.source = None
        self.last_text = None
        self.error = ""
        self.pending = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="monitor-meow")
        controls = ttk.Frame(self.frame)
        controls.grid(row=0, column=0, columnspan=2, sticky="ew")
        controls.columnconfigure(0, weight=1)
        self.picker = ttk.Combobox(controls, state="readonly", width=18, postcommand=self.choices)
        self.picker.grid(row=0, column=0, sticky="ew")
        self.picker.bind("<<ComboboxSelected>>", self.choose)
        self.on = tk.BooleanVar(value=False)
        self.toggle = ttk.Checkbutton(
            controls, text="MeoW 手机续办", variable=self.on, command=self.switch
        )
        self.toggle.grid(row=0, column=1)
        self.toggle.state(["disabled"])

    def choices(self):
        if self.store is None:
            return
        try:
            self.names = dict(self.store.chats())
            self.picker["values"] = [f"{title}  ·  {sid}" for sid, title in self.names.items()]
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

    def display(self):
        if not self.store:
            text = "演示模式不发送手机通知。"
        elif not self.thread:
            self.picker.set("")
            self.toggle.state(["disabled"])
            self.on.set(False)
            text = "请选择要接收手机续办的 Codex 聊天。"
        else:
            title = self.names.get(self.thread, "Codex 聊天")
            self.picker.set(f"{title}  ·  {self.thread}")
            self.toggle.state(["!disabled"])
            try:
                self.on.set(self.store.enabled(self.thread))
                lines = [title, self.thread]
                events = self.store.events(self.thread)
                if not events:
                    lines.append("\n开启后，原聊天下一次给出最终答复时通知手机。")
                task = self.app._selected_task()
                origin = (
                    getattr(task, "turn_id", None) if task and task.codex_chat == self.thread else None
                )
                for row in sorted(events, key=lambda r: r["origin"] != origin):
                    stamp = time.strftime("%m-%d %H:%M:%S", time.localtime(row["ended"]))
                    prefix = "当前任务 · " if row["origin"] == origin else ""
                    lines.extend(
                        [
                            "",
                            prefix + stamp + "  " + LABELS.get(row["state"], row["state"]),
                            row["summary"],
                            "完成事件  " + row["task"],
                            "原始轮次  " + row["origin"],
                        ]
                    )
                    for label, key in [
                        ("手机消息", "message_id"),
                        ("续办轮次", "turn"),
                        ("状态说明", "detail"),
                    ]:
                        if row[key]:
                            lines.append(label + "  " + row[key])
                text = "\n".join(lines)
            except (OSError, sqlite3.Error) as exc:
                text = str(exc)
        if self.error:
            text += "\n" + self.error
        if text != self.last_text:
            self.app._set_text(self.text, text)
            self.last_text = text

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
