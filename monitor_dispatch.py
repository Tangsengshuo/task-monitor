"""Per-turn DSH metrics. No network, pricing inference or access to model credentials."""
from collections import Counter
from datetime import datetime
import re

LABELS={"accepted":"验收通过","rework":"需返工","takeover":"已接管"}
PROFILES={"coding":"编程","research":"研究","office":"办公","general":"通用","inspect":"审查","full":"完整"}
HANDOFF=re.compile(r"(?m)^\s*\[CODEX_HANDOFF\](?=\s|$|[:：])(?!\s*[:：]?\s*(?:未触发|不适用|not applicable)(?=$|[\s,，。；;:：—.]))",re.I)


def count(num):
    return num if type(num) is int and num>=0 else None


def usage_for(metrics, data):
    message=data.get("message") or {}
    src=message.get("source") or {}
    replay=(src.get("replayState") or {}).get("response")
    if isinstance(replay,dict) and replay.get("kind")=="dsh-quality":
        src=replay
    for key in ("provider","model"):
        if isinstance(src.get(key),str):
            metrics[key]=src[key]
    metrics["steps"]=metrics.get("steps",0)+1
    u=data.get("usage") or {}
    total=count(u.get("totalTokens"))
    if total is None:
        return
    metrics["measured"]=metrics.get("measured",0)+1
    for field,key in (("totalTokens","tokens"),("cacheReadTokens","cached"),("outputTokens","output"),("inputTokens","input")):
        n=count(u.get(field))
        if n is not None:
            metrics[key]=metrics.get(key,0)+n


def decorate(part,task):
    m=dict(part.get("metrics",{}))
    rpc=part.get("rpc_id")
    d=task.get("dispatch") or {}
    if not rpc or rpc!=d.get("rpc"):
        d=(task.get("rounds") or {}).get(rpc,{}) if rpc else {}
    if d.get("rpc")!=rpc:
        d={}
    for k in ("version","profile","mode","visible","available","done","total","errors","shell_calls","phase","last_tool"):
        if k in d:
            m[k]=d[k]
    if d:
        m["writes"]=len(d.get("files") or [])
        m["calls"]=max(d.get("calls",0),m.get("calls",0))
    review=d.get("review") or {}
    if review.get("end_seq") is not None and review.get("end_seq")==part.get("end_seq"):
        m["review"]=LABELS.get(review.get("decision"),"")
        try:
            m["review_time"]=datetime.fromisoformat(review["at"]).timestamp()
        except (TypeError,KeyError,ValueError,OverflowError,OSError):
            pass
    if not m.get("review"):
        if HANDOFF.search(part.get("result") or "") or (rpc and d and rpc==(task.get("dispatch") or {}).get("rpc") and task.get("progress_handoff")):
            m["review"]="需接管"
        elif part["status"] in ("已取消","失败"):
            m["review"]="中断待核"
        elif part.get("end_seq") is not None and part["status"]=="执行端已回复":
            m["review"]="待验收" if d else "无验收记录"
        elif not part.get("end"):
            m["review"]="执行中" if part["status"]=="执行中" else "待确认"
    if part.get("end"):
        m["phase"]=m.get("review") or part["status"]
    return m


def tokens(m):
    if "tokens" not in m:return "未报告"
    return f"{m['tokens']:,}"+("（部分）" if m.get("steps")!=m.get("measured") else "")


def progress(m):
    parts=[m.get("phase") or m.get("review") or "待确认"]
    if m.get("total"):
        parts.append(f"{m.get('done',0)}/{m['total']}")
    if "calls" in m:
        parts.append(f"{m['calls']} 次工具")
    return " · ".join(parts)


def fields(m):
    actual=" / ".join(v for v in (m.get("provider"),m.get("effort")) if v) or "未报告"
    shown=m.get("visible",m.get("tool_count"))
    profile=PROFILES.get(m.get("profile"),"默认")
    if m.get("mode")=="unavailable":profile="宿主原工具"
    if shown is not None:profile+=f" · {shown} 项"
    return [("执行环境",actual),("工具集",profile),("总 Token",tokens(m)),
            ("缓存读取",f"{m['cached']:,}" if "cached" in m else "未报告")]


def totals(tasks):
    rows=[t for t in tasks if t.dispatch]
    mc=Counter(t.dispatch.get('review','待确认') for t in rows)
    return len(rows),mc,sum(t.dispatch.get("tokens",0) for t in rows),sum('tokens' in t.dispatch for t in rows)


def show_dispatch(parent,tasks,selected,open_task):
    """Local snapshot of the loaded history; selecting a row jumps back to its evidence."""
    import tkinter as tk
    from tkinter import ttk
    root=tk.Toplevel(parent)
    root.title("DSH 派单分析 · Task Monitor")
    root.transient(parent)
    root.geometry(f"{min(1040,root.winfo_screenwidth()-48)}x{min(570,root.winfo_screenheight()-90)}")
    root.minsize(580,330)
    body=ttk.Frame(root,padding=16);body.pack(fill="both",expand=True)
    n,counts,tokens_total,known=totals(tasks)
    title=ttk.Label(body,text=f"DSH 派单分析    ·    已载入 {n} 轮",font=("Times New Roman",14,"bold"))
    title.pack(anchor="w")
    summary=ttk.Frame(body);summary.pack(fill="x",pady=12)
    for i,(k,v) in enumerate([("验收通过",counts["验收通过"]),("待验收",counts["待验收"]),
            ("待处理",sum(counts[k] for k in ("中断待核","需接管","需返工"))),
            ("已报告 Token",f"{tokens_total:,}" if known else "未报告")]):
        summary.columnconfigure(i,weight=1)
        box=ttk.Frame(summary,padding=(0,2));box.grid(row=0,column=i,sticky="w")
        ttk.Label(box,text=k).pack(anchor="w")
        ttk.Label(box,text=str(v),font=("Times New Roman",13,"bold")).pack(anchor="w")
    grid=ttk.Frame(body);grid.pack(fill="both",expand=True)
    cols=[("任务",240),("阶段 / 验收",122),("实际模型",140),("推理",64),("工具调用",70),("总 Token",128),("缓存读取",108),("用时",72)]
    tree=ttk.Treeview(grid,columns=[c for c,_ in cols],show="headings",selectmode="browse")
    for c,w in cols:
        tree.heading(c,text=c,anchor="w");tree.column(c,width=w,minwidth=w//2,stretch=c=="任务")
    for i,(axis,side) in enumerate((("y","right"),("x","bottom"))):
        bar=ttk.Scrollbar(grid,orient="vertical" if not i else "horizontal",command=getattr(tree,axis+"view"))
        tree.configure(**{axis+"scrollcommand":bar.set});bar.pack(side=side,fill=axis)
    tree.pack(fill="both",expand=True)
    info=tk.StringVar()
    label=ttk.Label(body,textvariable=info,anchor="w",wraplength=930)
    label.pack(fill="x",pady=(10,4))
    label.bind("<Configure>",lambda e:label.configure(wraplength=max(300,e.width-5)))
    ttk.Label(body,text=f"{known}/{n} 轮有用量记录，含中断和返工。缓存不重复相加。Token 不等同于订阅扣量。双击查看原任务。",wraplength=830).pack(anchor="w")
    ids={}
    for t in tasks:
        m=t.dispatch
        if not m:continue
        seconds=int(max(0,t.updated-t.started)) if t.updated and t.started else None
        key=tree.insert("","end",values=(t.title,m.get("phase") or m.get("review","—"),t.reported_model or "—",
            m.get("effort","—"),m.get("calls","—"),tokens(m),f"{m['cached']:,}" if "cached" in m else "—",
            f"{seconds//60}:{seconds%60:02}" if seconds is not None else "—"))
        ids[key]=t
    def selection(event=None):
        if tree.selection():
            t=ids[tree.selection()[0]];m=t.dispatch
            info.set(f"{t.direction}    {progress(m)}    "+ "    ".join(f"{k} {v}" for k,v in fields(m))+
                     f"    写入文件 {m.get('writes','—')}    工具错误 {m.get('errors','—')}    协议 {m.get('version','历史')}")
    def jump(event):
        if tree.identify_row(event.y) and tree.selection():
            open_task(ids[tree.selection()[0]].id)
            root.destroy()
    tree.bind("<<TreeviewSelect>>",selection)
    tree.bind("<Double-1>",jump)
    if ids:
        key=next((k for k,t in ids.items() if t.id==selected),next(iter(ids)))
        tree.selection_set(key);tree.see(key);selection()
    else:
        info.set("当前历史中没有 DSH 派单。")
    root.bind("<Escape>",lambda e:root.destroy())
    return root
