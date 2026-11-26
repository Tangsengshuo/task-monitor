"""Binding details for the selected round and explicit, project-scoped route edits."""
from contextlib import closing
from datetime import datetime
from functools import lru_cache
import os
from pathlib import Path
import queue
import sqlite3
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox

from monitor_binding_client import bridge_call


def group_titles(groups):
    owners=tuple(sorted(groups))
    if not owners:return {}
    tick=int(time.monotonic()//60)
    home=Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")
    return _titles(home/"state_5.sqlite",owners,tick)


@lru_cache(maxsize=8)
def _titles(path,owners,minute):
    names={}
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.05)) as db:
            for i in range(0,len(owners),400):
                batch=owners[i:i+400]
                marks=",".join("?" for _ in batch)
                for sid,title in db.execute(f"SELECT id,title FROM threads WHERE id IN ({marks})",batch):
                    if title:names[sid]=" ".join(title.split())[:120]
    except (OSError,sqlite3.Error):pass
    return names


def request_for(task):
    source,sep,dest=task.direction.replace(" ","").partition("→")
    return dict(action="inspect",source=source,dest=dest,caller=task.caller_session,
                receipt_peer=task.receipt_peer,delivery_id=task.delivery_id) if sep else None


def local_date(stamp):
    try:return datetime.fromisoformat(stamp).astimezone().strftime("%m-%d %H:%M")
    except (ValueError,TypeError):return ""


class BindingPage:
    def __init__(self, app, notebook, text):
        self.app,self.notebook,self.text=app,notebook,text
        self.frame=text.master
        self.actions=ttk.Frame(self.frame)
        self.actions.grid(row=2,column=0,columnspan=2,sticky="ew")
        self.buttons={}
        for kind,title in (("cli","更换执行 CLI"),("desktop","更换桌面对话")):
            b=ttk.Button(self.actions,text=title,style="Copy.TButton",command=lambda k=kind:self.choose(k))
            b.pack(side="left")
            self.buttons[kind]=b
        ttk.Button(self.actions,text="刷新",style="Copy.TButton",command=lambda:self.show(True)).pack(side="right")
        self.key=self.data=self.dialog=None
        self.version=0
        self.pending=queue.Queue()
        self.editing=False
        self.last=0
        self._enable()

    def _enable(self):
        can=bool(self.data and self.data.get("owner") and not self.data["pending"] and not self.editing)
        for k,b in self.buttons.items():
            allowed=can and (k!="cli" or not self.data["expected"]["direct"])
            if self.data and "expected" in self.data:
                state=self.data["expected"]
                exists=state["cli"] if k=="cli" else state["desktop"] or state["direct"]
                b.configure(text=("更换" if exists else "绑定")+("执行 CLI" if k=="cli" else "桌面对话"))
            b.state(["!disabled" if allowed else "disabled"])

    def _submit(self, args, done):
        version=self.version
        def run():
            try:result=bridge_call(args);err=""
            except Exception as exc:result=None;err=str(exc)
            self.pending.put((version,done,result,err))
        threading.Thread(target=run,daemon=True).start()

    def drain(self):
        while not self.pending.empty():
            version,callback,result,error=self.pending.get_nowait()
            if version==self.version:callback(result,error)

    def show(self,force=False):
        if self.notebook.select()!=str(self.frame):return
        task=self.app._by_id.get(self.app._selected_id)
        req=request_for(task) if task else None
        key=(task.id,tuple(req.items())) if req else None
        if self.editing:return
        if not force and key==self.key and time.monotonic()-self.last<12:return
        self.last=time.monotonic()
        self.version+=1
        if key!=self.key or force:
            self.data=None
            self.app._plain(self.text,"正在读取绑定…" if key else "请选择一轮任务。")
            self._enable()
        self.key=key
        if not req:return
        if self.app._options.get("mock"):
            self.app._plain(self.text,"模拟任务没有真实会话绑定。")
            return
        self._submit(req,self._render)

    def _render(self,data,error):
        self.data=data
        self._enable()
        if error:
            self.app._plain(self.text,"读取失败\n"+error)
            return
        t=self.text
        position=t.yview()[0]
        t.delete("1.0","end")
        t.tag_configure("binding_head",font=self.app._strong_font,spacing1=self.app._px(4))
        t.insert("end","本轮实际投递\n","binding_head")
        t.insert("end",data["history"]+"\n\n")
        t.insert("end","当前绑定\n","binding_head")
        if data.get("owner_name"):
            t.insert("end","Codex   "+data["owner_name"]+"\n")
        for line in data["relations"]:t.insert("end",line+"\n")
        if not data["relations"]:t.insert("end","暂无已记录的关联\n")
        if data.get("pending"):t.insert("end","占用或待核对   "+data["pending"]+"\n")
        if data.get("note"):t.insert("end",data["note"]+"\n")
        t.yview_moveto(position)

    def choose(self,kind):
        if self.editing or not self.data or not self.data.get("owner"):return
        data=self.data
        self.editing=True
        self.version+=1
        self._enable()
        self._submit(dict(action="candidates",kind=kind,owner=data["owner"]),
                     lambda r,e:self._choices(kind,data,r,e))

    def _finish(self):
        if self.dialog:
            self.dialog.destroy()
            self.dialog=None
        self.editing=False
        self.key=None
        self.data=None
        self._enable()
        self.show(True)

    def _choices(self,kind,data,result,error):
        parent=self.app.root
        if not self.key or self.key[0]!=self.app._selected_id or self.notebook.select()!=str(self.frame):
            self._finish()
            return
        if error or not result["items"]:
            messagebox.showinfo("绑定",error or "此项目没有已登记的候选对话。",parent=parent)
            self._finish()
            return
        win=tk.Toplevel(parent)
        self.dialog=win
        label="执行 CLI" if kind=="cli" else "桌面对话"
        win.title("更换"+label)
        win.transient(parent)
        box=ttk.Frame(win,padding=10)
        box.pack(fill="both",expand=True)
        ttk.Label(box,text="Codex   "+data["owner_name"],wraplength=440).pack(anchor="w")
        ttk.Label(box,text=data["expected"]["cwd"],wraplength=440).pack(anchor="w",pady=(1,8))
        items=result["items"]
        labels=[f"{i['title'] or '未命名'}   ·   {local_date(i['at'])}   ·   {i['id'][-8:]}" for i in items]
        combo=ttk.Combobox(box,values=labels,state="readonly",width=53,font=self.app._ui_font)
        combo.pack(fill="x",pady=4)
        old=data["expected"]["cli" if kind=="cli" else "direct"] or (data["expected"]["desktop"] if kind=="desktop" else "")
        current=next((i for i,r in enumerate(items) if r["id"]==old),None)
        if current is not None:combo.current(current)
        previous=labels[current] if current is not None else old or "尚未绑定"
        def apply():
            index=combo.current()
            if index<0 or items[index]["id"]==old:return
            target=items[index]
            verb="后续任务将派往" if kind=="cli" or data["expected"]["direct"] else "后续项目进展将交接给"
            prompt=f"Codex · {data['owner_name']}\n当前{label} · {previous}\n{verb}{label} · {labels[index]}\n\n保存这项更改？"
            if not messagebox.askokcancel("确认绑定",prompt,parent=win):return
            win.destroy()
            self.dialog=None
            self._submit(dict(action="change",kind=kind,owner=data["owner"],target=target["id"],expected=data["expected"]),
                         lambda result,error:self._saved(data,kind,target["id"],error))
        ttk.Button(box,text="保存更改",command=apply).pack(anchor="e",pady=(6,0))
        win.protocol("WM_DELETE_WINDOW",self._finish)
        win.bind("<Escape>",lambda _:self._finish())
        win.grab_set()
        combo.focus_set()

    def _saved(self,data,kind,target,error):
        if error:
            messagebox.showerror("绑定未确认，请刷新核对",error,parent=self.app.root)
            self._finish()
            return
        field="direct" if kind=="desktop" and data["expected"]["direct"] else kind
        def verify(current,err):
            if err or current.get("expected",{}).get(field)!=target:
                messagebox.showerror("绑定核对",err or "保存后的目标已改变，请查看当前绑定。",parent=self.app.root)
            self._finish()
        self._submit(dict(action="inspect",source="Codex",dest="Gemini",caller=data["owner"]),verify)
