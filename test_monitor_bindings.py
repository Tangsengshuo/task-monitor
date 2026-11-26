import tkinter as tk
from tkinter import ttk
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from monitor_bindings import BindingPage


class BindingPageTests(unittest.TestCase):
    def test_confirm_changes_only_selected_role_and_reads_it_back(self):
        root=tk.Tk()
        self.addCleanup(root.destroy)
        root.geometry("440x240+22000+22000")
        nb=ttk.Notebook(root)
        nb.pack(fill="both",expand=True)
        frame=ttk.Frame(nb)
        nb.add(frame,text="绑定")
        text=tk.Text(frame)
        text.grid(row=1,column=0)
        task=SimpleNamespace(id="round",direction="Codex → Gemini",caller_session="source",receipt_peer="old",delivery_id="")
        app=SimpleNamespace(root=root,_by_id={"round":task},_selected_id="round",_options={},_px=int,
                            _ui_font="TkDefaultFont",_strong_font="TkHeadingFont",
                            _plain=lambda t,s:(t.delete("1.0","end"),t.insert("end",s)))
        page=BindingPage(app,nb,text)
        state=dict(cli="old",desktop="desk",direct="",cwd="project",epoch="generation")
        calls=[]
        def submit(args,done):
            calls.append(args["action"])
            if args["action"]=="inspect":
                result=dict(owner="source",owner_name="临时聊天",expected=dict(state),history="Codex → old",
                            pending="",relations=[state["cli"],state["desktop"]])
            elif args["action"]=="candidates":
                result={"items":[dict(id="new",title="新会话",at="")]}
            else:
                self.assertEqual(args["expected"],state)
                state[args["kind"]]=args["target"]
                result={"saved":True}
            done(result,"")
        page._submit=submit
        root.update()
        page.show()
        for confirm in (False,True):
            if not page.dialog:page.choose("cli")
            controls=page.dialog.winfo_children()[0].winfo_children()
            next(w for w in controls if isinstance(w,ttk.Combobox)).current(0)
            with patch("monitor_bindings.messagebox.askokcancel",return_value=confirm):
                next(w for w in controls if isinstance(w,ttk.Button)).invoke()
            self.assertEqual(state["cli"],"new" if confirm else "old")
        self.assertEqual(state["desktop"],"desk")
        self.assertEqual(calls.count("change"),1)
        self.assertEqual(calls[-2:],["inspect","inspect"])
        self.assertIn("Codex → old",text.get("1.0","end"))
