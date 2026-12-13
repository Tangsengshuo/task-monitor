"""Local MCP routing for Codex, Antigravity and optional DSH clients."""
import asyncio
import json
import os
import sys
import tomllib
import sqlite3
import uuid
from contextvars import ContextVar
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.stdio import stdio_server

import routes
import executor
import agent_jobs
import codex_delivery
import desktop
import handoff

active_delivery = ContextVar("active_delivery", default=None)

HERE=Path(__file__).resolve().parent
SOURCE=os.environ.get("BRIDGE_CLIENT","Codex")
server=Server("agent-bridge",version="1.1.0")
def output(data):
    return types.CallToolResult(content=[types.TextContent(type="text",text=json.dumps(data,ensure_ascii=False))],structuredContent=data)
def error(msg):
    return types.CallToolResult(isError=True,content=[types.TextContent(type="text",text=str(msg))])
def plain(r):
    return "\n".join(p.text for p in r.content if p.type=="text")
@asynccontextmanager
async def client(command,args=(),env=None):
    params=StdioServerParameters(command=str(command),args=list(args),env=env if env is not None else dict(os.environ))
    async with stdio_client(params) as io,ClientSession(*io) as s:
        await s.initialize()
        yield s

def child_environment():
    env = dict(os.environ)
    for key in ("CODEX_APP_TOOLS_PIPE_PATH", "CODEX_WINDOWS_REGISTERED_CORE", "CODEX_APP_RUNTIME_CLI_PATH",
                "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
                "CODEX_SESSION_ID", "CODEX_THREAD_ID", "CODEX_TOOL_CALL_ID"):
        env.pop(key, None)
    if active_delivery.get():
        env["AGENT_BRIDGE_PARENT_DELIVERY"] = active_delivery.get()
    env["AGENT_HOP_DEPTH"] = str(int(env.get("AGENT_HOP_DEPTH", 0)) + 1)
    return env


async def run_cli(name, args, peer=None):
    provider = agent_jobs.PROVIDERS[name]
    delegation_allowed()
    env = child_environment()
    if args.get("mode", "reason") != "act":
        env["AGENT_NO_DELEGATE"] = "1"
    session, answer = await executor.dispatch(provider, args, peer, env)
    text = f"[{name} | {args.get('mode', 'reason')}]\nconversation_id={session}\n\n{answer}"
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                structuredContent={"conversation_id": session, "answer": answer})


def dsh_config():
    config_dir=Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")
    cfg=tomllib.loads((config_dir/"config.toml").read_text(encoding="utf-8-sig"))
    if cfg.get("plugins",{}).get("dsh-collaborator@personal",{}).get("enabled") is not True:
        raise ValueError("DSH collaborator plugin disabled; no task sent.")
    manifest=os.environ.get("BRIDGE_DSH_MCP")
    if not manifest or not Path(manifest).is_file():
        raise ValueError("DSH adapter is not configured. Install the optional DSH integration.")
    path=Path(manifest)
    return json.loads(path.read_text(encoding="utf-8-sig"))["mcpServers"]["deepseek-harness"]

async def dsh(name,args):
    cfg=dsh_config()
    async with client(cfg["command"],cfg["args"],{**os.environ,**cfg.get("env",{})}) as s:
        r=await s.call_tool(name,args,read_timeout_seconds=timedelta(seconds=40))
    if r.isError:raise ValueError(plain(r))
    return json.loads(plain(r))

STRING={"type":"string"}
def spec(name,description,properties,required=()):
    return types.Tool(name=name,description=description,inputSchema={"type":"object","properties":properties,"required":list(required),"additionalProperties":False})
caller={"source_session_id":{**STRING,"description":"Current Gemini or DSH conversation UUID. Codex normally supplies threadId automatically."},
        "request_id":{**STRING,"description":"Unique UUID for this delivery; Gemini may use it to identify this exact MCP call."},
        "codex_thread_id":STRING,"working_dir":{**STRING,"description":"Current source chat's absolute project folder."}}
@server.list_tools()
async def list_tools():
    dispatch_options = {**caller, "task": STRING, "model": STRING,
                        "tier":STRING, "effort":STRING, "add_dirs":{"type":"array","items":STRING},
                        "reasoning_effort": {"enum": ["minimal","low","medium","high","xhigh","max"]},
                        "mode": {"enum": ["reason","read","act"]},
                        "timeout_seconds": {"type":"number","description":"CLI timeout in seconds; nonpositive values use the default, values above 1800 are capped."}}
    job_options = {k:v for k,v in dispatch_options.items() if k not in caller or k == "working_dir"}
    job_options.update(agent={"enum":list(agent_jobs.PROVIDERS)}, sandbox={"type":"boolean"})
    codex_effort = {"enum": [*dispatch_options["reasoning_effort"]["enum"], "ultra"],
                    "description": "ultra is available for supported Codex models only."}
    batch_options = {**job_options, "reasoning_effort": codex_effort}
    items = [
        spec("parallel_agents", "Run independent CLI jobs concurrently in input order. Each result identifies its job. Desktop routes use single dispatch.",
             {"jobs":{"type":"array","minItems":1,"maxItems":agent_jobs.MAX_PARALLEL_JOBS,"items":{"type":"object","properties":batch_options,
                "required":["agent","task"],"additionalProperties":False}},
              "max_concurrency":{"type":"number","description":"Concurrent jobs in this batch. Values below 1 use the batch size. Fractional limits are rounded down."}, "codex_thread_id":STRING, "source_session_id":STRING}, ["jobs"]),
        spec("claude_agent", "Run the installed Claude Code CLI in a project.", {k:v for k,v in job_options.items()
             if k not in ("agent","sandbox")}, ["task"]),
        spec("list_agents", "Discover installed CLIs, check local authentication, or explicitly probe serve with one model request per installed CLI.",
             {"probe":{"enum":["installed","auth","serve"]},"timeout_seconds":{"type":"number","description":"Nonpositive values use the probe default. Maximum effective timeout is 1800 seconds."}}),
        spec("codex_agent", "Dispatch one task to the official Codex CLI in the calling project.",
             {**dispatch_options, "reasoning_effort": codex_effort}, ["task"]),
        spec("antigravity_agent", "Dispatch one task to the official Antigravity CLI using the configured provider profile.",
             dict(dispatch_options), ["task"]),
        spec("antigravity_binding", "Inspect or manage the peer associated with a Codex chat.",
             {**caller, "action":{"enum":["status","bind","rebind","unbind"]}, "conversation_id":STRING})]
    for t in items:
        if t.name == "antigravity_agent":
            t.description += (" CLI is the standard route. Automatic browser or local-window submission "
                              "requires an explicitly enabled, authorized desktop integration. "
                              "For that transport, claim a ready request once and verify the exact target and empty draft.")
            t.inputSchema["properties"]["sandbox"] = {"type":"boolean","description":"Antigravity only. Default false; enable to add the CLI's --sandbox terminal restrictions. It does not confine file edits."}
            t.inputSchema["properties"]["desktop_delivery"] = {"type":"string","enum":["remote_browser","local_window"],
                "description":"Only for desktop bindings. Defaults to remote_browser. Use local_window only when explicitly requested; requires an unlocked desktop and a single-line task."}
            t.description += " For a CLI chat linked to desktop history, use antigravity_handoff changes to review new visible history. Never publish a desktop bubble unless explicitly requested."
            t.inputSchema["properties"].update(handoff_revision=STRING, handoff_summary=STRING,
                handoff_bubble={"type":"boolean","description":"Explicit user request only. Send task as a bubble to the linked desktop chat via official browser; CLI binding stays active. Use a fresh request_id and the normal browser claim procedure."})
        if t.name == "antigravity_binding":
            t.description += " For a native desktop chat use transport=desktop and its exact conversation_id. The existing desktop model and permission preset apply."
            t.inputSchema["properties"].update(transport={"type":"string","enum":["cli","desktop"]},
                desktop_title={**STRING,"description":"Exact desktop title, only when unique; alternative to conversation_id for desktop bind/rebind."},
                chat_only={"type":"boolean","description":"Explicitly allow a desktop chat with no project folder."})
        if t.name in ("codex_agent","antigravity_agent"):
            t.inputSchema["properties"].update(source_session_id=caller["source_session_id"],unbound={"type":"boolean"},request_id=STRING)
        if t.name == "codex_agent" and SOURCE == "Gemini":
            t.description += " Bound tasks continue in the background. An accepted receipt is not a final answer. Read codex_result with the delivery_id and the same source_session_id until complete; never resend the task to poll."
            t.inputSchema["properties"]["timeout_seconds"]["description"] = "For bound tasks, maximum initial reply wait (up to 15s)."
            t.inputSchema["properties"]["execution_timeout_seconds"] = {"type":"number","description":"Bound Codex execution budget in seconds, default and maximum 1800."}
    if SOURCE == "Gemini":
        items.append(spec("codex_result","Read an existing Codex delivery from this Gemini chat. Poll until complete; do not dispatch another task.",
                          {**caller,"delivery_id":STRING},["delivery_id"]))
    return items+[
      spec("antigravity_handoff","Persistent, local desktop/CLI handoff. Codex: link one named same-project desktop chat, changes pages its visible history, receipts reads verified CLI turns, unlink stops syncing. Summarize reviewed history for the CLI, separating decisions from proposals. Gemini desktop: receipts with your own conversation ID or fresh request_id returns CLI progress for this chat. None of these actions sends a message.",
           {**caller,"action":{"enum":["link","changes","receipts","unlink","status"]},"desktop_id":STRING,"desktop_title":STRING,"receipt_id":STRING,
            "offset":{"type":"integer","minimum":0},"revision":STRING,"history_offset":{"type":"integer","minimum":0},
            "acknowledge_pending":{"type":"string","description":"For explicit unlink after manual reconciliation only: exact abandoned delivery UUID."}},["action"]),
      spec("antigravity_browser_claim","Claim exactly once for this Codex chat using the original request_id, or delivery_id from browser_ready if no request_id was supplied. Only claim with the signed-in official browser ready.",{"request_id":STRING,"delivery_id":STRING,"codex_thread_id":STRING}),
      spec("dsh_agent","Send one bounded deliverable. Followups reuse the same task and original scope. Prefer evidence_files (newline-separated project paths) and a focused tool_profile. Use only one dispatch entry per task.",
           {**caller,"task":STRING,"title":STRING,"codex_plan":STRING,"authorized_scope":STRING,"acceptance":STRING,
            "tool_profile":{"type":"string","enum":["auto","coding","inspect","research","office","general","full"]},
            "extra_tools":STRING,"evidence_files":STRING},["task"]),
      spec("dsh_result","Read the bound task. Prefer brief for progress, changes with after_seq, receipt for delivery. Use full to read detailed evidence.",
           {**caller,"view":{"type":"string","enum":["brief","changes","receipt","full"]},
            "after_seq":{"type":"integer","minimum":-1},"wait_ms":{"type":"integer","minimum":0,"maximum":12000},
            "through_seq":{"type":"integer","minimum":-1},"before_seq":{"type":"integer","minimum":0}}),
      spec("dsh_review","Record independent verification of this bound DSH turn using its latest cursor. Do not approve a self-report.",
           {**caller,"task_id":STRING,"through_seq":{"type":"integer","minimum":0},
            "decision":{"type":"string","enum":["accepted","rework","takeover"]},"evidence":STRING,
            "revision":{"type":"string","description":"Use revision from receipt when accepting."}},
           ["task_id","through_seq","decision","evidence"]),
      spec("peer_binding","Inspect, bind, explicitly replace or remove a peer binding for the current chat. Use antigravity_binding for Codex to Gemini.",{**caller,"target":{"enum":["Codex","Gemini","DSH"],"type":"string"},"action":{"type":"string","enum":["status","bind","rebind","unbind"]},"conversation_id":STRING,"task_id":STRING},["target"])]

def source_id(args,meta):
    explicit=args.get("codex_thread_id") if SOURCE=="Codex" else args.get("source_session_id")
    seen=meta.get("threadId") if SOURCE=="Codex" else None
    if seen and explicit and seen.lower()!=explicit.lower():raise ValueError("Caller identity mismatch.")
    return routes.session_id(SOURCE,seen or explicit) if seen or explicit else None

def decode_peer(name, result, expected):
    receipt = result.structuredContent or {}
    peer = routes.identity(receipt.get("conversation_id"))
    if expected and expected != peer:
        raise ValueError("The returned conversation differs from the bound peer.")
    answer = receipt.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("Missing CLI answer.")
    return peer, answer, f"[{name} | ok]"


def delegation_allowed():
    if os.environ.get("AGENT_NO_DELEGATE")=="1":raise ValueError("This delegated session cannot dispatch another agent.")
    if int(os.environ.get("AGENT_HOP_DEPTH","0"))>=int(os.environ.get("AGENT_HOP_MAX","2")):raise ValueError("Delegation depth limit reached.")

def gemini_exists(sid):
    return (Path.home()/".gemini/antigravity-cli/conversations"/(sid+".db")).is_file()

def start_trace(ticket, sid, dest, task):
    try:
        routes.trace_delivery(ticket, SOURCE, sid, dest, task)
    except (OSError, sqlite3.Error, ValueError):
        pass
    return active_delivery.set(ticket)


async def independent(name, options, sid):
    delegation_allowed()
    ticket = str(uuid.uuid4())
    token = start_trace(ticket, sid, agent_jobs.PROVIDERS[name], options.get("task", ""))
    try:
        result = await run_cli(name, options)
        if not result.isError:
            result.structuredContent = {**(result.structuredContent or {}), "bridge_delivery_id": ticket}
        return result
    finally:
        active_delivery.reset(token)


async def agency(name,args,meta,sid,expected_desktop=None,handoff_epoch=None):
    dest={"codex_agent":"Codex","antigravity_agent":"Gemini","dsh_agent":"DSH"}[name]
    delegation_allowed()
    task=args["task"] if args.get("desktop_delivery")=="remote_browser" else args["task"].strip()
    if not task.strip():raise ValueError("Empty task.")
    cwd=routes.workspace(SOURCE,sid,args.get("working_dir"))
    ticket,peer,task_id,lock=routes.reserve(SOURCE,sid,dest,cwd,args.get("request_id") or meta.get("callId"),task,args.get("model") or args.get("tier",""))
    token = start_trace(ticket, sid, dest, task)
    known_rejection=True
    try:
        update = None
        if handoff_epoch:
            with routes.transaction() as db:
                pair = handoff.lookup(db, sid)
                if pair.get("epoch") != handoff_epoch or task_id in (desktop.DESKTOP, desktop.CHAT_ONLY):
                    raise ValueError("Handoff changed before dispatch. Inspect the current link.")
                handoff.check_workspace(pair, cwd)
                if args.get("handoff_bubble"):
                    if db.execute("SELECT 1 FROM sends WHERE dest='Gemini' AND peer=? AND state='pending' AND id<>?",
                                  (pair["desktop"],ticket)).fetchone():
                        raise ValueError("Desktop chat busy; no message sent.")
                    db.execute("UPDATE sends SET peer=?,task_id=? WHERE id=?",(pair["desktop"],desktop.DESKTOP,ticket))
            if args.get("handoff_bubble"):
                options = {"desktop_delivery":"remote_browser","timeout_seconds":args.get("timeout_seconds")}
                try:
                    result = await desktop.deliver(pair["desktop"],cwd,desktop.DESKTOP,task,options,ticket)
                except desktop.Unconfirmed:
                    known_rejection=False
                    raise
                known_rejection=False
                routes.finish(ticket,pair["desktop"],result["answer"],model=result["model"],publish_binding=False)
                return output({**result,"conversation_id":pair["desktop"],"bridge_delivery_id":ticket,"transport":"desktop"})
            task,mark,summary = handoff.prepare(pair,args,task)
            update = (pair["epoch"],mark,summary)
        if expected_desktop is not None and (peer,task_id)!=expected_desktop:
            raise ValueError("The desktop binding changed during dispatch. Inspect the current binding.")
        if dest == "Gemini" and SOURCE == "Codex" and task_id in (desktop.DESKTOP, desktop.CHAT_ONLY):
            try:
                result = await desktop.deliver(peer, cwd, task_id, task, args, ticket)
            except desktop.Unconfirmed:
                known_rejection = False
                raise
            known_rejection = False
            routes.finish(ticket, peer, result["answer"], model=result["model"])
            return output({**result, "conversation_id":peer, "working_dir":cwd,
                           "bridge_delivery_id":ticket, "transport":"desktop"})
        if dest=="DSH":
            status=await dsh("dsh_status",{})
            if not status.get("ready"):raise ValueError("DSH desktop unavailable.")
            command="dsh_followup" if peer else "dsh_submit"
            payload={"task_id":task_id,"request_id":ticket,"prompt":task} if peer else {
              "task_id":task_id,"workspace":cwd,"source_client":SOURCE,"project_name":Path(cwd).name,"title":args.get("title") or task[:65],
              "difficulty":"medium","codex_plan":args.get("codex_plan") or "Complete the caller's requested task in the shared project.",
              "authorized_scope":args.get("authorized_scope") or task,"acceptance":args.get("acceptance") or "Return the requested result and relevant checks.",
              "prompt":task}
            options={k:args[k] for k in ("tool_profile","extra_tools","evidence_files") if k in args}
            if options and "brief" not in status.get("views",[]):
                raise ValueError("DSH dispatch v2 is not active. Reload the updated desktop before using tool profiles.")
            if peer and "evidence_files" in options:
                raise ValueError("Initial evidence belongs to the original task. Follow up only within that scope.")
            payload.update(options)
            known_rejection=False
            try:r=await dsh(command,payload)
            except ValueError as exc:
                if any(x in str(exc) for x in ("slot busy","Wait for the task to stop","non-bridge DSH session is running","already belongs","not authorized")):known_rejection=True
                raise
            # Native followup receipts identify the previously bound task without repeating its session ID.
            actual=r.get("session_id") or (peer if command=="dsh_followup" else None)
            if not actual or r.get("task_id") != task_id or r.get("status") != "accepted":
                raise ValueError("DSH receipt does not match the dispatch. Inspect the original task before retrying.")
            routes.finish(ticket,actual,"DSH accepted")
            return output({**r,"bridge_delivery_id":ticket,"session_id":actual,"task_id":task_id,"working_dir":cwd,"next":"dsh_result"})
        if peer and dest=="Codex":routes.ensure_codex_idle(peer,cwd)
        if peer and dest=="Gemini" and not (Path.home()/".gemini/antigravity-cli/conversations"/(peer+".db")).is_file():
            raise ValueError("Gemini conversation is unavailable to the CLI (desktop-only or missing); no delivery.")
        forward={k:v for k,v in args.items() if k not in ("source_session_id","unbound","codex_thread_id","request_id","handoff_revision","handoff_summary","handoff_bubble")}
        if handoff_epoch:
            forward["task"]=task
        forward["working_dir"]=cwd
        if dest=="Gemini":forward["unbound"]=True
        known_rejection=False
        r=await run_cli(name,forward,peer=peer)
        if r.isError:
            msg=plain(r)
            known_rejection="no message sent" in msg
            # Codex rejects a resume at thread initialization when its desktop holds the writer.
            conflict = f"thread-store conflict: thread {peer} already has an active writer"
            if dest == "Codex" and peer and msg.startswith("codex_agent failed (") and any(
                    line.startswith("Error: thread/resume: thread/resume failed: " + conflict)
                    for line in msg.partition("stdout:")[0].splitlines()):
                known_rejection = True
                raise ValueError("Codex chat busy (active desktop writer). No message sent.")
            raise ValueError(msg)
        actual,answer,header=decode_peer(name,r,peer)
        routes.finish(ticket,actual,answer,model=routes.observed_model(dest,actual),handoff_update=update)
        return types.CallToolResult(content=[types.TextContent(type="text",text=header+"\nconversation_id="+actual+"\nbridge_delivery_id="+ticket+"\n\n"+answer)],structuredContent={"conversation_id":actual,"working_dir":cwd,"bridge_delivery_id":ticket})
    except executor.BeforeSend as exc:
        routes.finish(ticket,None,str(exc),"rejected")
        raise
    except Exception as exc:
        if known_rejection:routes.finish(ticket,None,str(exc),"rejected")
        raise
    finally:
        active_delivery.reset(token)
        lock.close()

async def report_progress(session, token, interval, tool):
    count = 0
    while True:
        await asyncio.sleep(interval)
        count += 1
        await session.send_progress_notification(token, count, message=f"{tool} is running")


@server.call_tool()
async def call_tool(name,arguments):
    reporter = None
    try:
        args=dict(arguments)
        context=server.request_context
        meta=context.meta
        meta=meta.model_dump(by_alias=True,exclude_none=True) if meta else {}
        if meta.get("progressToken") is not None and (name in agent_jobs.PROVIDERS or name == "parallel_agents"):
            try:
                interval = int(os.environ.get("AGENT_BRIDGE_PROGRESS_INTERVAL_MS", "15000"))
            except ValueError:
                interval = 15000
            if interval > 0:
                reporter = asyncio.create_task(report_progress(context.session, meta["progressToken"], interval / 1000, name))
        sid=source_id(args,meta)
        if name=="antigravity_handoff":
            action=args["action"]
            if SOURCE=="Gemini" and not sid and args.get("request_id"):
                sid=routes.gemini_caller(args["request_id"],name)
            if not sid or SOURCE not in ("Codex","Gemini") or (SOURCE=="Gemini" and action not in ("receipts","status")):
                raise ValueError("Use the current Codex chat, or read receipts from the linked Gemini desktop chat.")
            if action=="link":
                return output(handoff.link(sid,routes.workspace("Codex",sid,args.get("working_dir")),args))
            with routes.transaction() as db:
                pair=handoff.lookup(db,sid,SOURCE=="Gemini")
                if not pair:
                    if action in ("receipts","status"):return output({"linked":False})
                    raise ValueError("No desktop handoff linked for this chat.")
                cwd=routes.workspace("Codex",pair["sid"],args.get("working_dir"))
                handoff.check_workspace(pair,cwd)
                if action=="receipts":return output(handoff.receipt(db,pair,args))
                state=routes.manage_in_transaction(db,"Codex",pair["sid"],"Gemini","status",cwd)
                if action=="status":
                    return output({"linked":True,"desktop_id":pair["desktop"],"cli_id":state.get("peer") or routes.legacy("Codex",pair["sid"],"Gemini",strict=False),"pending":state.get("pending")})
                if action=="unlink":
                    if pending:=state.get("pending"):
                        if args.get("acknowledge_pending")!=pending["id"]:
                            raise ValueError("Inspect the pending delivery before unlinking. After manual reconciliation pass its ID as acknowledge_pending.")
                        with routes.delivery_lock(pending["id"]):
                            db.execute("UPDATE sends SET state='unconfirmed',ended=strftime('%s','now') WHERE id=? AND state='pending'",(pending["id"],))
                    db.execute("DELETE FROM handoffs WHERE sid=?",(sid,))
                    return output({"linked":False})
            if action=="changes":return output(handoff.read_changes(pair,args))
            raise ValueError("Unknown handoff action.")
        if name=="antigravity_browser_claim":
            if SOURCE!="Codex" or not sid:
                raise ValueError("The original Codex chat is required.")
            request, delivery = args.get("request_id"), args.get("delivery_id")
            if bool(request) == bool(delivery):
                raise ValueError("Supply the original request_id or the exact browser_ready delivery_id.")
            ticket=(routes.identity(delivery) if delivery else
                    str(uuid.uuid5(uuid.NAMESPACE_URL,"/".join(("Codex",sid,"Gemini",request)))))
            with routes.transaction() as db:
                exists=db.execute("SELECT 1 FROM sqlite_master WHERE name='browser_waits'").fetchone()
                row=db.execute("SELECT peer,prompt FROM sends WHERE id=? AND sid=? AND state='pending'",(ticket,sid)).fetchone()
                if not (row and exists and db.execute("DELETE FROM browser_waits WHERE ticket=?", (ticket,)).rowcount):
                    raise ValueError("Browser submission is not ready or has already been claimed. Do not submit.")
                try:
                    released=routes.delivery_lock(ticket)
                except ValueError:
                    return output({"conversation_id":row["peer"],"task":row["prompt"],"bridge_delivery_id":ticket})
                else:
                    released.close()
                    raise ValueError("The original receiver stopped. Do not submit.")
        if name=="list_agents":
            return await agent_jobs.discover(args, run_cli, delegation_allowed)
        if name == "parallel_agents":
            delegation_allowed()
            return await agent_jobs.parallel(args, SOURCE, sid, lambda tool, job: independent(tool, job, sid))
        if name == "claude_agent":
            args["working_dir"] = routes.workspace(SOURCE, sid, args.get("working_dir") if sid else args.get("working_dir") or str(Path.cwd()))
            return await independent(name, args, sid)
        if SOURCE=="Gemini" and not sid and args.get("request_id") and not args.get("unbound"):
            sid=routes.gemini_caller(args["request_id"],name)
        if SOURCE == "Gemini" and name == "codex_result":
            if not sid:
                raise ValueError("Read the result from the originating Gemini conversation (source_session_id or fresh request_id).")
            with routes.transaction():
                pass  # Initialize the receipt schema for databases from earlier installations.
            return output(codex_delivery.result(routes.identity(args["delivery_id"]),sid,collect=True))
        if name in {"peer_binding","dsh_result","dsh_agent","dsh_review"} and not sid:raise ValueError("Current source chat UUID required; use source_session_id (Codex: codex_thread_id).")
        if name=="antigravity_binding" and not (SOURCE=="Codex" and sid):
            raise ValueError("Binding management requires the calling Codex chat UUID.")
        if name=="antigravity_binding" and (args.get("transport")=="desktop" or "desktop_title" in args) and not (SOURCE=="Codex" and sid):
            raise ValueError("Desktop bindings require the calling Codex chat UUID.")
        if name=="antigravity_binding" and SOURCE=="Codex" and sid:
            action=args.get("action","status")
            transport=args.pop("transport",None)
            chat_only=args.pop("chat_only",False)
            title=args.pop("desktop_title",None)
            if title is not None:
                if transport!="desktop" or action not in ("bind","rebind") or args.get("conversation_id"):
                    raise ValueError("Use desktop_title for desktop bind/rebind instead of conversation_id.")
                args["conversation_id"]=desktop.find_by_title(title)
            old=routes.manage("Codex",sid,"Gemini","status","")
            with routes.transaction() as db:
                handoff_pair=handoff.lookup(db,sid)
                if action!="status" and handoff_pair:
                    raise ValueError("Explicitly unlink the desktop handoff before changing the CLI binding.")
            is_desktop=old.get("task_id") in (desktop.DESKTOP,desktop.CHAT_ONLY)
            if (is_desktop or handoff_pair) and action=="status":
                pending=(old.get("pending") or {}).get("id")
                ready=None
                if pending:
                    with routes.transaction() as db:
                        if db.execute("SELECT 1 FROM sqlite_master WHERE name='browser_waits'").fetchone():
                            row=db.execute("SELECT ticket FROM browser_waits WHERE ticket=?", (pending,)).fetchone()
                            if row:
                                try:
                                    released=routes.delivery_lock(pending)
                                except ValueError:
                                    ready=pending
                                else:
                                    released.close()
                if handoff_pair:
                    return output({**old,"conversation_id":old.get("peer") or routes.legacy("Codex",sid,"Gemini",strict=False),
                                   "transport":"cli","handoff_desktop_id":handoff_pair["desktop"],"browser_ready":ready})
                return output({**old,"conversation_id":old["peer"],"transport":"desktop",
                               "default_desktop_delivery":"remote_browser","browser_ready":ready,
                               "chat_only":old["task_id"]==desktop.CHAT_ONLY})
            if (transport=="desktop" or (is_desktop and transport is None)) and action!="status":
                peer=args.get("conversation_id")
                cwd=routes.workspace("Codex",sid,None)
                if action!="unbind":
                    if routes.legacy("Codex",sid,"Gemini") or routes.legacy("Gemini",routes.identity(peer),"Codex"):
                        raise ValueError("An existing CLI binding must be explicitly unbound by its owner first.")
                    desktop.target(peer,cwd,chat_only)
                if action=="bind" and is_desktop and old.get("task_id")!=(desktop.CHAT_ONLY if chat_only else desktop.DESKTOP):
                    raise ValueError("Use rebind to change desktop binding options.")
                e=routes.manage("Codex",sid,"Gemini",action,cwd,peer,desktop.CHAT_ONLY if chat_only else desktop.DESKTOP)
                return output({**e,"conversation_id":e.get("peer"),"transport":"desktop" if e else None})
            if is_desktop and transport=="cli" and action=="bind":
                raise ValueError("Use explicit rebind to switch transports.")
            if action=="status":
                return output({**old, "conversation_id":old.get("peer"), "transport":"cli",
                               "delivery_pending":bool(old.get("pending"))})
            cwd=routes.workspace(SOURCE,sid,args.get("working_dir"))
            target=args.get("conversation_id")
            if action in ("bind","rebind") and not gemini_exists(routes.identity(target)):
                raise ValueError("The specified Gemini CLI conversation is unavailable.")
            state=routes.manage(SOURCE,sid,"Gemini",action,cwd,target)
            return output({**state,"conversation_id":state.get("peer")})
        if name=="peer_binding":
            dest=args["target"];action=args.get("action","status")
            if dest==SOURCE:raise ValueError("Select another endpoint.")
            if {SOURCE,dest}=={"Codex","Gemini"} and SOURCE=="Codex":
                return await call_tool("antigravity_binding",{k:v for k,v in {"action":action,"codex_thread_id":sid,"conversation_id":args.get("conversation_id")}.items() if v})
            if SOURCE=="Gemini" and dest=="Codex" and (old:=routes.legacy(SOURCE,sid,dest)):
                if action=="status":return output({"source":SOURCE,"source_id":sid,"target":dest,"peer":old,"cwd":routes.workspace(SOURCE,sid,None)})
                raise ValueError("This Codex/Gemini binding is owned by the paired Codex chat. Manage it there using antigravity_binding.")
            cwd=routes.workspace(SOURCE,sid,args.get("working_dir")) if action!="status" else ""
            peer=args.get("conversation_id");task_id=args.get("task_id","")
            if action in ("bind","rebind"):
                routes.session_id(dest,peer)
                if dest=="DSH":
                    r=await dsh("dsh_workspace",{"session_id":peer,"workspace":cwd})
                    if task_id and r["task_id"]!=task_id:raise ValueError("Supplied task_id does not belong to that DSH session.")
                    task_id=r["task_id"]
                    if r["session_id"]!=peer or os.path.normcase(routes.directory(r["workspace"]))!=os.path.normcase(cwd):raise ValueError("DSH task/session/workspace mismatch.")
                elif dest=="Codex":routes.ensure_codex_idle(peer,cwd)
                elif not gemini_exists(peer):raise ValueError("Gemini target is missing or is a desktop-only conversation.")
            return output(routes.manage(SOURCE,sid,dest,action,cwd,peer,task_id))
        if name in ("dsh_result","dsh_review"):
            e=routes.manage(SOURCE,sid,"DSH","status","")
            t=e.get("task_id") or (e.get("pending") or {}).get("task_id")
            if not t:raise ValueError("No DSH chat bound.")
            if name=="dsh_review":
                if not e.get("peer") or t!=args["task_id"] or e.get("pending"):
                    raise ValueError("Only the confirmed bound task can be reviewed.")
                return output(await dsh("dsh_review",{k:args[k] for k in ("task_id","through_seq","decision","evidence","revision") if k in args}))
            options={k:args[k] for k in ("view","after_seq","wait_ms","through_seq","before_seq") if k in args}
            if not options:
                options={"max_messages":12}
            r=await dsh("dsh_read",{"task_id":t,**options})
            if r.get("task_id") != t or (e.get("peer") and r.get("session_id") and e["peer"]!=r["session_id"]):
                raise ValueError("DSH read receipt does not match this binding.")
            if args.get("view") in ("changes","brief","receipt"):
                end=(r.get("observed") or {}).get("end_seq")
                if r.get("answer") and r.get("status")=="awaiting_review" and isinstance(end,int):
                    routes.received(t,end)
                return output(r)
            if "through_seq" in options or "before_seq" in options:
                return output(r)
            starts=[v["seq"] for v in r.get("events",[]) if v.get("type")=="turn/start"]
            boundary=max(starts,default=-1)
            answers=[v["text"] for v in r.get("events",[]) if v.get("type")=="assistant/message" and v["seq"]>boundary and v.get("text")]
            if answers and r.get("status") in ("awaiting_review","completed"):
                r["answer"]=answers[-1]
                ends=[v["seq"] for v in r.get("events",[]) if v.get("type")=="turn/end"]
                if ends:routes.received(t,max(ends))
            return output(r)
        if name in ("antigravity_agent","codex_agent","dsh_agent"):
            handoff_options=any(k in args for k in ("handoff_summary","handoff_revision","handoff_bubble"))
            if handoff_options and (name!="antigravity_agent" or SOURCE!="Codex" or not sid or args.get("unbound")):
                raise ValueError("Handoff options require a bound Codex to CLI dispatch.")
            if "desktop_delivery" in args:
                if (args["desktop_delivery"] not in ("local_window","remote_browser") or
                    name!="antigravity_agent" or SOURCE!="Codex" or not sid or args.get("unbound")):
                    raise ValueError("Choose remote_browser or local_window for an existing Codex desktop binding.")
            if SOURCE=="Codex" and sid:
                args["working_dir"]=routes.workspace(SOURCE,sid,args.get("working_dir"))
            if name=="antigravity_agent" and SOURCE=="Codex" and sid and not args.get("unbound"):
                with routes.transaction() as db:
                    pair=handoff.lookup(db,sid)
                if pair:
                    if "desktop_delivery" in args:
                        raise ValueError("Use handoff_bubble only for an explicitly requested desktop message.")
                    if args.get("handoff_bubble"):
                        if set(args)-{"task","handoff_bubble","working_dir","codex_thread_id","request_id","timeout_seconds"}:
                            raise ValueError("Desktop bubble uses the current desktop model and permissions.")
                        routes.identity(args.get("request_id"))
                    return await agency(name,args,meta,sid,handoff_epoch=pair["epoch"])
                if handoff_options:raise ValueError("No desktop handoff linked for this chat.")
                e=routes.manage("Codex",sid,"Gemini","status","")
                if e.get("task_id") in (desktop.DESKTOP,desktop.CHAT_ONLY):
                    if routes.legacy("Codex",sid,"Gemini"):
                        raise ValueError("Desktop and CLI bindings conflict. Inspect the current binding.")
                    args.setdefault("desktop_delivery","remote_browser")
                    return await agency(name,args,meta,sid,(e["peer"],e["task_id"]))
                if "desktop_delivery" in args:
                    raise ValueError("Desktop delivery requires an existing Codex desktop binding.")
                return await agency(name,args,meta,sid)
            elif not args.get("unbound") and ((SOURCE!="Codex" and name in ("codex_agent","antigravity_agent")) or name=="dsh_agent"):
                if SOURCE=="Gemini" and name=="codex_agent" and sid:
                    delegation_allowed()
                    data = await codex_delivery.submit(sid,args,args.get("request_id") or meta.get("callId"),child_environment())
                    state = data["status"]
                    header = "[codex_agent | " + ("ok" if state == "complete" else state) + "]"
                    lines = [header,"bridge_delivery_id="+data["bridge_delivery_id"]]
                    if data.get("conversation_id"):
                        lines.append("conversation_id="+data["conversation_id"])
                    if data.get("binding_warning"):
                        lines.append(data["binding_warning"])
                    lines.extend(["",data.get("answer") or data.get("next","")])
                    return types.CallToolResult(isError=state in ("rejected","unconfirmed"),
                        content=[types.TextContent(type="text",text="\n".join(lines))],structuredContent=data)
                if sid:return await agency(name,args,meta,sid)
                if SOURCE=="Gemini" and name=="codex_agent" and not args.get("unbound"):
                    raise ValueError("For a bound dispatch provide source_session_id or a fresh UUID request_id. For a one-off use unbound:true.")
                if not args.get("working_dir"):raise ValueError("Supply the calling workspace and source_session_id for bound peer calls.")
            args.pop("source_session_id",None)
            if name=="codex_agent":
                args.pop("unbound",None);args.pop("request_id",None)
        if name in ("codex_agent","antigravity_agent"):
            args.setdefault("working_dir", str(Path.cwd()))
            return await independent(name, args, sid)
        raise ValueError("Unknown or unavailable bridge tool: "+name)
    except Exception as exc:
        return error(str(exc))
    finally:
        if reporter is not None:
            reporter.cancel()
            # A client that stops receiving progress can still receive the final result.
            with suppress(asyncio.CancelledError, Exception):
                await reporter

async def main():
    async with stdio_server() as streams:await server.run(*streams,server.create_initialization_options())
if __name__ == "__main__":
    if sys.argv[1:] == ["--monitor-bindings"]:
        import binding_editor
        binding_editor.main()
    else:
        asyncio.run(main())
