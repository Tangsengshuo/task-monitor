import json
from pathlib import Path
import runpy
import tempfile
import time
import unittest
from unittest.mock import patch

import zstandard
from dispatch_setup import add_guidance, patch_core, patch_plugin
from monitor_archive import History
from monitor_dispatch import decorate, usage_for, tokens, fields
from monitor_dsh import rows
from update_dispatch import backup, commit, restore, resolve_installation


class DispatchTests(unittest.TestCase):
    def test_budget_never_counts_cache_twice(self):
        m={}
        usage_for(m,{"usage":{"totalTokens":110,"inputTokens":15,"cacheReadTokens":90,"outputTokens":5},
                     "message":{"source":{"model":"auto","replayState":{"response":{"kind":"dsh-quality","model":"actual"}}}}})
        self.assertEqual(m["model"],"actual")
        self.assertEqual(tokens(m),"110")
        usage_for(m,{})
        self.assertIn("部分",tokens(m))
        self.assertEqual(tokens({}),"未报告")

    def test_review_cannot_be_transferred_to_another_round(self):
        t={"dispatch":{"rpc":"new","review":{"decision":"accepted","end_seq":22}}}
        part={"rpc_id":"new","end_seq":22,"status":"执行端已回复"}
        self.assertEqual(decorate(part,t)["review"],"验收通过")
        self.assertEqual(decorate({**part,"end_seq":15},t)["review"],"待验收")
        self.assertEqual(decorate({**part,"rpc_id":"old"},t)["review"],"无验收记录")
        self.assertEqual(decorate({**part,"rpc_id":"old","result":"[CODEX_HANDOFF] missing file"},t)["review"],"需接管")
        self.assertEqual(decorate({**part,"rpc_id":"old","result":"[CODEX_HANDOFF] 不适用"},t)["review"],"无验收记录")

    def test_journal_direct_and_followup_keep_separate_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            home=Path(td)
            tasks=home/"codex-bridge/tasks";tasks.mkdir(parents=True)
            folder=home/"sessions/demo/run";folder.mkdir(parents=True)
            t={"session_id":"run","task_id":"test","created_at":"2026-01-01T00:00:00Z","title":"UI","workspace":td,
               "prompt_request_id":"one","dispatch":{"rpc":"two","profile":"coding","visible":14,"done":2,"total":3},
               "rounds":{"one":{"rpc":"one","review":{"decision":"rework","end_seq":4}}}}
            (tasks/"test.json").write_text(json.dumps(t),encoding="utf-8")
            events=[]
            def add(typ,**data):
                events.append(dict(time=1000*(len(events)+1),seq=len(events)+1,type=typ,data=data))
            for i,rpc in enumerate(("one","two")):
                add("user/message",source={"kind":"user","rpcId":rpc},content=[])
                add("request/header",header={"config":{"reasoningEffort":"high"},"tools":[{}]*14})
                add("assistant/message",message={"content":[{"type":"text","text":"reply"}],"source":{"model":"example"}},
                    usage={"inputTokens":5,"outputTokens":2,"totalTokens":10+i,"cacheReadTokens":3+i})
                add("turn/end",reason={"kind":"completed"})
            (folder/"session.v3.jsonl.zstd").write_bytes(zstandard.ZstdCompressor().compress(
                    "".join(json.dumps(e)+"\n" for e in events).encode()))
            with patch("monitor_dsh.dsh_home",return_value=home):
                result=rows(0,received={("test",8):10})
            self.assertEqual([r["dispatch"]["tokens"] for r in result],[10,11])
            self.assertEqual([r["status"] for r in result],["需返工","待验收"])
            self.assertIn("2/3",result[1]["activity"])
            self.assertIn("14",fields(result[1]["dispatch"])[1][1])
            archive=home/"history.sqlite3"
            History(archive).merge(result)
            saved=History(archive).merge([])
            self.assertEqual({r["id"]:r["dispatch"] for r in saved},
                             {r["id"]:r["dispatch"] for r in result})

    def test_backup_restore_and_conflicts(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve()
            a,b=root/"a",root/"b"
            a.write_bytes(b"keep")
            changes=[(a,b"keep",b"update"),(b,None,b"new")]
            saved=backup(changes,root)
            commit(changes)
            a.write_bytes(b"someone else")
            with self.assertRaises(ValueError):restore(saved,root,{a,b})
            self.assertEqual(b.read_bytes(),b"new")
            a.write_bytes(b"update");restore(saved,root,{a,b})
            self.assertFalse(b.exists());self.assertEqual(a.read_bytes(),b"keep")
            b.write_bytes(b"other")
            with self.assertRaises(ValueError):commit(changes)
            self.assertEqual(a.read_bytes(),b"keep")
            self.assertEqual(b.read_bytes(),b"other")

    def test_discover_scoped_installation_and_refuse_disabled_plugin(self):
        with tempfile.TemporaryDirectory() as td:
            home=Path(td).resolve()
            root=home/"另一台电脑 DSH";scripts=root/"scripts";scripts.mkdir(parents=True)
            for f in ["codex-bridge-launch.py","codex-bridge-core.mjs"]:(scripts/f).touch()
            mf=home/"plugins/cache/personal/dsh-collaborator/copy/.mcp.json"
            mf.parent.mkdir(parents=True)
            mf.write_text(json.dumps({"mcpServers":{"deepseek-harness":{"args":[str(scripts/"codex-bridge-launch.py")]}}}))
            cfg=home/"config.toml"
            cfg.write_text('[plugins."dsh-collaborator@personal"]\nenabled=true\n')
            self.assertEqual(resolve_installation(home),(root,mf))
            with self.assertRaises(ValueError):resolve_installation(home,home/"other")
            cfg.write_text('[plugins."dsh-collaborator@personal"]\nenabled=false\n')
            with self.assertRaises(ValueError):resolve_installation(home)

    def test_patch_rejects_unknown_implementation_and_preserves_text(self):
        for fn in (patch_core,patch_plugin):
            with self.assertRaises(ValueError):fn("unrecognized host")
        updated=add_guidance("keep user settings\n")
        self.assertTrue(updated.startswith("keep user settings"))
        self.assertEqual(add_guidance(updated),updated)

    def test_dsh_history_keeps_header_clear_and_dashboard_available_by_menu(self):
        import tkinter as tk
        import tkinter.ttk as ttk
        ui=runpy.run_path(str(Path(__file__).with_name("monitor_window.pyw")))
        root=tk.Tk();root.geometry("1000x760+22000+22000")
        win=ui["MonitorWindow"](root,ui["EmptyMockMonitor"],{"no_tray":True,"mock":True})
        root.after_cancel(win._poll_after)
        try:
            item=dict(id="DSH/sample/1",direction="Codex → DSH",title="Isolated test",status="待验收",started=time.time()-5,
                      updated=time.time(),target="dsh_agent",events=[],activity="已交付",reported_model="test",
                      dispatch=dict(version="2.0.0",tokens=1200,cached=314,measured=1,steps=1,review="待验收",visible=14))
            win._apply_tasks(ui["normalize_snapshot"]([item]));root.update()
            self.assertFalse(win._header_actions.winfo_ismapped())
            self.assertEqual(int(win._list_count.grid_info()["columnspan"]),2)
            self.assertIn("1,200",win._summary.get("1.0","end"))
            dialog=root.nametowidget(str(win._get_tree_menu().invoke("DSH 派单分析…")))
            dialog.geometry("760x430+22000+22000");root.update()
            def walk(w):
                yield w
                for c in w.winfo_children():yield from walk(c)
            grid=next(w for w in walk(dialog) if isinstance(w,ttk.Treeview))
            self.assertEqual(len(grid.get_children()),1)
            self.assertIn("待验收",grid.item(grid.get_children()[0],"values"))
            dialog.destroy()
        finally:win._shutdown()
