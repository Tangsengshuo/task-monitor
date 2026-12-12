"""Read local CLI and desktop deliveries produced by the local three-way agent-bridge."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3


def native_dsh_dispatch(call, owner, started):
    """Identify one accepted native submit/followup from its Codex tool receipt."""
    if str(call.get("status") or "").lower() not in ("completed", "done", "success") or call.get("error"):
        return None
    result = call.get("result") or {}
    if not isinstance(result, dict) or result.get("isError"):
        return None
    receipt = result.get("structuredContent")
    if not isinstance(receipt, dict) or not receipt:
        try:
            receipt = json.loads(next(c["text"] for c in result.get("content") or ()
                                      if isinstance(c, dict) and c.get("type") == "text"))
        except (StopIteration, KeyError, ValueError, TypeError):
            return None
    args = call.get("arguments") or {}
    if not isinstance(receipt, dict) or receipt.get("status") != "accepted" or not isinstance(args, dict):
        return None
    task = receipt.get("task_id")
    if not isinstance(task, str) or not task or args.get("task_id") not in (None, task):
        return None
    peer = receipt.get("session_id")
    if call.get("tool") == "dsh_submit" and isinstance(peer, str) and peer:
        key = (task, "initial", peer)
    elif call.get("tool") == "dsh_followup" and isinstance(args.get("request_id"), str) and args["request_id"]:
        key = (task, "request", args["request_id"])
    else:
        return None
    return key, ("Codex", owner, peer, started)


def attach_dsh_dispatches(tasks, dispatches):
    """Join native rounds to per-delivery evidence, including archived rounds."""
    for index, record in enumerate(tasks):
        task = record.get("dsh_task_id")
        peer = record.get("child_id")
        request = record.get("rpc_id")
        if not task or not peer or not request:
            continue
        ticket = record.get("delivery_id")
        keys = [(task, "ticket", ticket), (task, "request", request)]
        # Older archived native first rounds store their task_id in delivery_id.
        if record.get("dsh_initial", ticket == task and ticket != request):
            keys.append((task, "initial", peer))
        evidence = [row for key in keys for row in dispatches.get(key, ())]
        if not evidence or any(row[2] and row[2] != peer for row in evidence):
            continue
        owners = {(source, owner) for source, owner, _, _ in evidence}
        if len(owners) == 1:
            (source, owner), = owners
            tasks[index] = dict(record, direction=source + " → DSH", caller_session=owner,
                                dispatched_at=min(row[3] for row in evidence))


def outgoing(cutoff):
    root = Path(os.environ.get("AGENT_BRIDGE_BINDINGS_DIR") or Path(os.environ["APPDATA"]) / "TaskMonitorBridge")
    path = root / "peers.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
        db.row_factory=sqlite3.Row
        records = db.execute("SELECT * FROM sends WHERE dest IN ('Codex','Gemini') AND "
                             "(started>=? OR ended>=?) ORDER BY started DESC", (cutoff,cutoff)).fetchall()
        legacy = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='imported_deliveries'").fetchone():
            legacy = {r[0] for r in db.execute("SELECT id FROM imported_deliveries")}
        models = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='send_models'").fetchone():
            models = {i:(req,rep) for i,req,rep in db.execute(
                "SELECT m.id,m.requested,m.reported FROM send_models m JOIN sends s ON m.id=s.id "
                "WHERE s.started>=? OR s.ended>=?", (cutoff,cutoff))}
        jobs = dict(db.execute("SELECT j.id,j.collected FROM codex_jobs j JOIN sends s ON s.id=j.id WHERE s.started>=? OR s.ended>=?",
                               (cutoff,cutoff))) if db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_jobs'").fetchone() else {}
    tasks=[]
    for r in records:
        dest=r["dest"]
        if r["id"] in legacy and r["source"] != "DSH":
            # Legacy desktop dispatches are displayed from native client history.
            if not (r["source"] == "Gemini" and dest == "Codex" and
                    (Path.home()/".gemini/antigravity-cli/conversations"/(r["sid"]+".db")).is_file()):
                continue
        status={"complete":"已返回发起端","rejected":"失败","pending":"等待回执","unconfirmed":"回执待核对"}.get(r["state"],"状态待确认")
        if jobs.get(r["id"]) == 0 and r["state"] == "complete":
            status = "执行端已回复"
        events=[dict(time=r["started"],text=r["source"]+" 发起派单")]
        if r["ended"]:events.append(dict(time=r["ended"],text=status))
        tasks.append(dict(id="peer/"+r["id"],source_id="peer/"+r["id"],direction=r["source"]+" → "+dest,
            delivery_id=r["id"], background_codex=r["id"] in jobs, caller_session=r["sid"], prompt=r["prompt"],title=" ".join(r["prompt"].split())[:90],requested_model=models.get(r["id"],("",""))[0] or "",reported_model=models.get(r["id"],("",""))[1] or "",
            started=r["started"],updated=r["ended"] or r["started"],end=r["ended"] or 0,status=status,activity=status,
            events=events,result=r["answer"] or "",target="codex_agent" if dest=="Codex" else "antigravity_agent",
            cwd=r["cwd"],index=0,parallel=False,timeout=300,child_id=r["peer"] or ""))
    return tasks

def dsh_context(dispatches=None):
    root = Path(os.environ.get("AGENT_BRIDGE_BINDINGS_DIR") or Path(os.environ["APPDATA"]) / "TaskMonitorBridge")
    path = root / "peers.sqlite3"
    if not path.is_file():
        return {}, {}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
        origins=dict(db.execute("SELECT task_id,source FROM sends WHERE dest='DSH' AND task_id<>''"))
        if dispatches is not None:
            for task,ticket,source,owner,peer,at in db.execute(
                    "SELECT task_id,id,source,sid,peer,started FROM sends WHERE dest='DSH' AND state='complete'"):
                dispatches.setdefault((task,"ticket",ticket),[]).append((source,owner,peer,at))
        has_reads=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='read_turns'").fetchone()
        received={(task,seq):at for task,seq,at in db.execute("SELECT task_id,seq,observed FROM read_turns")} if has_reads else {}
        return origins,received
