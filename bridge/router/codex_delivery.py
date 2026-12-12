"""Durable Gemini-to-Codex calls. One reservation launches one independent CLI worker."""
import asyncio
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import uuid
import os

import executor
import routes


def start_worker(ticket, env):
    # The MCP transport puts its process tree in a Windows job that ends on disconnect.
    # Launch this user-owned background job through the local Windows process provider.
    import win32com.client
    service = win32com.client.GetObject(r"winmgmts:root\cimv2")
    startup = service.Get("Win32_ProcessStartup").SpawnInstance_()
    startup.ShowWindow = 0
    startup.EnvironmentVariables = [f"{key}={value}" for key, value in env.items()]
    process = service.Get("Win32_Process")
    params = process.Methods_("Create").InParameters.SpawnInstance_()
    params.CommandLine = subprocess.list2cmdline([sys.executable, str(Path(__file__).resolve()), ticket])
    params.CurrentDirectory = str(Path(__file__).resolve().parent)
    params.ProcessStartupInformation = startup
    response = process.ExecMethod_("Create",params)
    if response.ReturnValue != 0:
        raise OSError(f"Windows could not start the Codex worker (code {response.ReturnValue}).")


def lookup(ticket, sid):
    path = routes.root() / "peers.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT s.*,j.warning,j.options FROM sends s LEFT JOIN codex_jobs j ON s.id=j.id "
                         "WHERE s.id=? AND s.source='Gemini' AND s.sid=? AND s.dest='Codex'", (ticket,sid)).fetchone()
        return dict(row) if row else None


def saved_turn(row):
    """Recover a completed turn only from the reserved peer, project, start and exact user input."""
    if not row["peer"]:
        return None
    try:
        cwd, path = routes.codex_thread(row["peer"])
        if os.path.normcase(routes.directory(cwd)) != os.path.normcase(routes.directory(row["cwd"])):
            return None
        turn = None
        matches = set()
        answers = {}
        models = {}
        latest_start = row["started"] + 90
        if row.get("ended"):
            latest_start = min(latest_start, row["ended"])
        with open(path, "rb") as file:
            for line in file:
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    # A later turn may still be appending, even mid-character.
                    if not line.endswith(b"\n"):
                        break
                    raise
                item = event.get("payload",{})
                kind = event.get("type")
                if kind == "session_meta" and item.get("id") != row["peer"]:
                    return None
                if kind == "event_msg" and item.get("type") == "task_started":
                    at = datetime.fromisoformat(event["timestamp"]).timestamp()
                    if at > latest_start:
                        break
                    turn = item.get("turn_id") if row["started"]-1 <= at else None
                elif turn and kind == "turn_context" and item.get("turn_id", turn) == turn:
                    if isinstance(item.get("model"), str):
                        models[turn] = item["model"]
                elif turn and kind == "response_item" and item.get("role") == "user":
                    content = [c.get("text","") for c in item.get("content",[]) if c.get("type")=="input_text"]
                    if "\n".join(content).strip() == row["prompt"].strip():
                        matches.add(turn)
                elif turn and kind == "event_msg" and item.get("type") in ("task_complete","turn_aborted"):
                    if item.get("type") == "task_complete" and item.get("turn_id") == turn:
                        answers[turn] = item.get("last_agent_message")
                    turn = None
        if len(matches) == 1:
            original = matches.pop()
            answer = answers.get(original)
            if isinstance(answer, str) and answer.strip():
                return answer, models.get(original, "")
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return None


def result(ticket, sid, collect=False):
    row = lookup(ticket, sid)
    if not row:
        raise ValueError("No such Codex delivery for this Gemini conversation.")
    if (row["state"] == "pending" or (row["state"] == "unconfirmed" and row["peer"])) and time.time() - row["started"] > 30:
        try:
            lock = routes.delivery_lock(ticket)
        except ValueError:
            pass  # The worker still owns this delivery.
        else:
            with lock:
                row = lookup(ticket,sid)
                if row["state"] in ("pending","unconfirmed"):
                    recovered = saved_turn(row)
                    if recovered:
                        answer, model = recovered
                        with routes.transaction() as db:
                            db.execute("INSERT OR IGNORE INTO codex_jobs(id,options,warning) VALUES(?,'',?)",
                                       (ticket,"Recovered from the completed original Codex turn.",))
                            db.execute("UPDATE sends SET state='complete',answer=?,ended=coalesce(ended,?) "
                                       "WHERE id=? AND state IN ('unconfirmed','pending')",(answer,time.time(),ticket))
                            if model:
                                db.execute("UPDATE send_models SET reported=? WHERE id=?",(model,ticket))
                    elif row["state"] == "pending":
                        routes.finish(ticket,None,"Worker stopped before a verified receipt. Inspect the original Codex turn.","unconfirmed")
            row = lookup(ticket, sid)
    state = row["state"]
    data = dict(bridge_delivery_id=ticket, status="running" if state=="pending" else state,
                working_dir=row["cwd"])
    if row["peer"]:
        data["conversation_id"] = row["peer"]
    if state == "pending":
        data["next"] = "Poll codex_result with this delivery_id and the same source_session_id. Do not resubmit."
    else:
        data["answer"] = row["answer"]
    if row["warning"]:
        data["binding_warning"] = row["warning"]
    if collect and state == "complete" and row["options"] is not None:
        with routes.transaction() as db:
            db.execute("UPDATE codex_jobs SET collected=1 WHERE id=? AND collected=0",(ticket,))
    return data


async def submit(sid, args, request, env):
    task = args["task"].strip()
    cwd = routes.workspace("Gemini", sid, args.get("working_dir"))
    if not task:
        raise ValueError("Empty task.")
    wait = min(15, executor.cli_timeout(args.get("timeout_seconds", 0)))
    opts = {k:args[k] for k in ("mode","model","tier","effort","reasoning_effort","add_dirs") if k in args}
    opts["timeout_seconds"] = executor.cli_timeout(args.get("execution_timeout_seconds", 0), 1800)
    opts["working_dir"] = cwd
    opts["task"] = task
    executor.invocation("Codex", opts, None, env, preflight=True)
    request = request or str(uuid.uuid4())
    ticket = str(uuid.uuid5(uuid.NAMESPACE_URL, "/".join(("Gemini",sid,"Codex",request))))
    with routes.transaction() as db:
        pending = db.execute("SELECT id FROM sends WHERE source='Gemini' AND sid=? AND dest='Codex' AND state='pending'",(sid,)).fetchone()
    stored_opts = {k:v for k,v in opts.items() if k != "task"}
    existing = lookup(ticket,sid)
    def validate_request(row):
        if row["prompt"] != task or row["cwd"] != cwd or (row["options"] and json.loads(row["options"]) != stored_opts):
            raise ValueError("This request_id already belongs to a different Codex dispatch.")
    if existing:
        validate_request(existing)
        if existing["state"] != "rejected":
            return result(ticket,sid,collect=True)
    if pending and pending["id"] != ticket and result(pending["id"],sid)["status"] == "running":
        raise ValueError(f"Codex is still processing the original delivery. Read codex_result with delivery_id={pending['id']}.")
    try:
        ticket, peer, _, lock = routes.reserve("Gemini",sid,"Codex",cwd,request,task,args.get("model") or args.get("tier",""))
    except ValueError:
        existing = lookup(ticket,sid)
        if existing:
            validate_request(existing)
            return result(ticket,sid,collect=True)
        raise
    with lock:
        try:
            if peer:
                routes.ensure_codex_idle(peer,cwd)
            with routes.transaction() as db:
                db.execute("INSERT OR REPLACE INTO codex_jobs(id,options) VALUES(?,?)",(ticket,json.dumps(stored_opts)))
            routes.trace_delivery(ticket,"Gemini",sid,"Codex",task)
            env = dict(env, AGENT_BRIDGE_PARENT_DELIVERY=ticket)
            if opts.get("mode","reason") != "act":
                env["AGENT_NO_DELEGATE"] = "1"
            start_worker(ticket,env)
        except Exception as exc:
            routes.finish(ticket,None,str(exc),"rejected")
            raise
    deadline = time.monotonic() + wait
    while True:
        data = result(ticket,sid,collect=True)
        if data["status"] != "running":
            return data
        if time.monotonic() >= deadline:
            return dict(data,status="accepted")
        await asyncio.sleep(.25)


async def work(ticket):
    for attempt in range(100):
        try:
            lock = routes.delivery_lock(ticket)
            break
        except ValueError:
            if attempt == 99:
                raise
            await asyncio.sleep(.1)
    with lock:
        with routes.transaction() as db:
            job = db.execute("SELECT s.*,j.options FROM sends s JOIN codex_jobs j ON j.id=s.id "
                             "WHERE s.id=? AND s.state='pending'",(ticket,)).fetchone()
        if not job:
            return
        try:
            opts = dict(json.loads(job["options"]),task=job["prompt"])
            peer, answer = await executor.dispatch("Codex", opts, job["peer"], dict(os.environ))
            model = routes.observed_model("Codex",peer)
            try:
                routes.finish(ticket,peer,answer,model=model)
            except (sqlite3.IntegrityError, ValueError):
                # The verified reply is still valid if another route owns this conversation.
                if job["peer"] and job["peer"] != peer:
                    raise
                with routes.transaction() as db:
                    db.execute("UPDATE codex_jobs SET warning=? WHERE id=?",
                               ("Existing conversation binding retained; this reply belongs to the recorded Codex conversation.",ticket))
                routes.finish(ticket,peer,answer,model=model,publish_binding=False)
        except Exception as exc:
            routes.finish(ticket,None,str(exc),"rejected" if isinstance(exc,executor.BeforeSend) else "unconfirmed")


if __name__ == "__main__":
    asyncio.run(work(routes.identity(sys.argv[1])))
