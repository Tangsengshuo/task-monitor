"""Read-only phone receipt presentation through the real monitor detail notebook."""

import runpy
import tkinter as tk
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


class PhoneLayoutTests(unittest.TestCase):
    def test_filters_ids_and_status_in_both_layouts(self):
        ui = runpy.run_path(str(Path(__file__).with_name("monitor_window.pyw")))
        root = tk.Tk()
        rows = [
            {
                "task": "notice-one",
                "origin": "first",
                "state": "waiting",
                "summary": "等待结果",
                "message_id": None,
                "turn": None,
                "detail": "empty",
                "ended": 100,
            },
            {
                "task": "notice-two",
                "origin": "second",
                "state": "needs_review",
                "summary": "核查结果",
                "message_id": "message-two",
                "turn": "turn-two",
                "detail": "签收需核查",
                "ended": 120,
            },
        ]
        store = Mock()
        store.setup_hint.return_value = ""
        store.chats.return_value = [("chat-a", "同名项目"), ("chat-b", "同名项目")]
        store.events.side_effect = lambda thread: rows if thread == "chat-a" else []
        store.enabled.side_effect = lambda thread: thread == "chat-a"
        with TemporaryDirectory() as tmp:
            win = ui["MonitorWindow"](
                root,
                ui["EmptyMockMonitor"],
                {
                    "mock": True,
                    "no_tray": True,
                    "placement_file": Path(tmp) / "layout.json",
                    "reply_store": store,
                },
            )
            root.after_cancel(win._poll_after)
            try:
                for layout, size in (("wide", "1120x720"), ("narrow", "420x820")):
                    win._set_layout(layout)
                    root.geometry(size + "+22000+22000")
                    root.update()
                    win._handle_ui_action("phone")
                    page = win._phone
                    page.choices()
                    page.picker.current(0)
                    page.choose()

                    def contents(page=page):
                        page.display()
                        return page.text.get("1.0", "end")

                    page.details.set(False)
                    page.filter_by.set("全部通知")
                    self.assertIn("等待结果", contents())
                    self.assertNotIn("notice-one", contents())
                    self.assertIn("签收需核查", contents())
                    page.filter_by.set("需核查")
                    self.assertNotIn("等待结果", contents())
                    page.details.set(True)
                    self.assertIn("notice-two", contents())
                    self.assertIn("turn-two", contents())
                    page.filter_by.set("待手机回复")
                    self.assertIn("notice-one", contents())
                    self.assertNotIn("notice-two", contents())
                    page.picker.current(1)
                    page.choose()
                    self.assertFalse(page.on.get())
                    self.assertNotIn("等待结果", contents())
                    root.update_idletasks()
                    for widget in (page.picker, page.toggle, page.text):
                        self.assertTrue(widget.winfo_ismapped())
                        left = widget.winfo_rootx() - page.frame.winfo_rootx()
                        self.assertGreaterEqual(left, 0)
                        self.assertLessEqual(left + widget.winfo_width(), page.frame.winfo_width())
                page.picker.current(0)
                page.choose()
                page.filter_by.set("全部通知")
                rows[:] = [dict(rows[0], summary=f"result-{i:02d}") for i in range(31)]
                page.display()
                root.update_idletasks()
                self.assertTrue(page.pager.winfo_ismapped())
                self.assertIn("result-19", contents())
                self.assertNotIn("result-20", contents())
                page.older.invoke()
                self.assertIn("result-30", contents())
                self.assertNotIn("result-00", contents())
                page.newer.invoke()
                self.assertIn("result-00", contents())
                page.filter_by.set("需核查")
                page.display()
                root.update_idletasks()
                self.assertFalse(page.pager.winfo_ismapped())
                with patch("monitor_meow_page.ttk.Style.configure") as configure:
                    page.sync_theme()
                    page.sync_theme()
                    configure.assert_not_called()
                store.setup_hint.return_value = "手机续办为可选组件"
                page.picker.current(1)
                page.choose()
                self.assertIn("可选组件", contents())
                self.assertTrue(page.toggle.instate(["disabled"]))
                store.switch.assert_not_called()
            finally:
                win._shutdown()
