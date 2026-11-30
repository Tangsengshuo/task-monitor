"""Persistent pairwise chat routes and verified per-call working directories."""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import msvcrt
import time
import uuid
from pathlib import Path

PROVIDERS = {"Codex", "Gemini", "DSH"}

def identity(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value.lower():
        raise ValueError("A canonical conversation UUID is required.")
    return value.lower()

def session_id(provider,value):
    if provider=="DSH" and isinstance(value,str) and value.startswith("session-"):
        return "session-"+identity(value[8:])
    return identity(value)

def canonical_path(value):
    canonical=os.path.realpath(value)
    if canonical[:8].upper() == "\\\\?\\UNC\\":
        return "\\\\"+canonical[8:]
    return canonical.removeprefix("\\\\?\\")

def directory(value):
    if not value or not Path(value).is_absolute() or not Path(value).is_dir():
        raise ValueError("Pass the current chat's existing absolute project directory.")
    return canonical_path(value)

def root():
    return Path(os.environ.get("AGENT_BRIDGE_BINDINGS_DIR") or Path(os.environ["APPDATA"]) / "TaskMonitorBridge")

def codex_thread(sid):
    p = Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")/"state_5.sqlite"
    with contextlib.closing(sqlite3.connect(p.as_uri()+"?mode=ro", uri=True, timeout=3)) as db:
        row = db.execute("select cwd,rollout_path from threads where id=? and archived=0", (identity(sid),)).fetchone()
    if not row:
        raise ValueError("Codex chat is missing or archived.")
    return row

def workspace(source,sid,supplied):
    if source=="Codex" and sid:
        actual=directory(codex_thread(sid)[0])
        if supplied and os.path.normcase(directory(supplied))!=os.path.normcase(actual):
            raise ValueError("working_dir differs from the current Codex chat workspace: "+actual)
        return actual
    if sid:
        with transaction() as db:
            saved={r[0] for r in db.execute("SELECT DISTINCT cwd FROM edges WHERE source=? AND sid=?",(source,sid))}
        if source=="Gemini" and not saved:
            peer=legacy(source,sid,"Codex",strict=False)
            if peer:saved.add(codex_thread(peer)[0])
        paths={os.path.normcase(directory(p)):directory(p) for p in saved}
        if len(paths)>1:raise ValueError("Source chat has conflicting project directories; check its bindings.")
        if paths:
            actual=next(iter(paths.values()))
            if supplied and os.path.normcase(directory(supplied)) not in paths:raise ValueError("Caller workspace differs from its binding: "+actual)
            return actual
    return directory(supplied)

def gemini_caller(request,tool):
    """Identify the exact MCP call in a live desktop/CLI transcript, never by recency alone."""
    identity(request)
    matches=set()
    for product in ("antigravity-cli","antigravity"):
        brain=Path.home()/".gemini"/product/"brain"
        for log in brain.glob("*/.system_generated/logs/transcript_full.jsonl"):
            try:
                if time.time()-log.stat().st_mtime>180:continue
                with log.open("rb") as f:
                    f.seek(max(0,log.stat().st_size-384000))
                    tail=f.read()
                for line in tail.splitlines():
                    if request.encode() not in line:continue
                    try:row=json.loads(line)
                    except ValueError:continue
                    for call in row.get("tool_calls",[]):
                        a=call.get("args",{})
                        payload=a.get("Arguments",{})
                        if isinstance(payload,str):
                            try:payload=json.loads(payload)
                            except ValueError:continue
                        if call.get("name")=="call_mcp_tool" and a.get("ServerName")=="agent-bridge" and a.get("ToolName")==tool and isinstance(payload,dict) and payload.get("request_id")==request:
                            matches.add(identity(log.parents[2].name))
            except FileNotFoundError:continue
    if len(matches)==1:return matches.pop()
    raise ValueError("Current Gemini chat could not be identified uniquely. Supply the current conversation UUID as source_session_id.")

def ensure_codex_idle(sid,cwd):
    actual,rollout=codex_thread(sid)
    if os.path.normcase(directory(actual))!=os.path.normcase(cwd):
        raise ValueError("Bound Codex chat belongs to another workspace.")
    active=None
    with open(rollout,encoding="utf-8") as f:
        for line in f:
            try:r=json.loads(line)
            except ValueError:continue
            if r.get("type")!="event_msg":continue
            kind=r["payload"].get("type")
            if kind=="task_started":active=True
            elif kind in {"task_complete","turn_aborted"}:active=False
    if active is not False:
        raise ValueError("Codex chat busy or idle state unavailable. No message sent.")

def legacy(source,sid,dest,strict=True):
    if {source,dest}!={"Codex","Gemini"}:return None
    path=root()/"bindings.json"
    if not path.exists():return None
    values=json.loads(path.read_text(encoding="utf-8"))
    for owner,entry in values.items():
        target=entry.get("conversation_id")
        if (source=="Codex" and sid==owner) or (source=="Gemini" and sid==target):
            if strict and entry.get("delivery_pending"):raise ValueError("Codex/Gemini delivery busy or unresolved.")
            return target if source=="Codex" else owner
    return None

SCHEMA = """
            CREATE TABLE IF NOT EXISTS edges(source TEXT,sid TEXT,dest TEXT,peer TEXT,cwd TEXT,task_id TEXT,
                PRIMARY KEY(source,sid,dest), UNIQUE(dest,peer,source));
            CREATE TABLE IF NOT EXISTS sends(id TEXT PRIMARY KEY,source TEXT,sid TEXT,dest TEXT,peer TEXT,
                cwd TEXT,task_id TEXT,state TEXT,prompt TEXT,answer TEXT,started REAL,ended REAL);
            CREATE UNIQUE INDEX IF NOT EXISTS inflight ON sends(source,sid,dest) WHERE state='pending';
            CREATE TABLE IF NOT EXISTS reads(task_id TEXT PRIMARY KEY,cursor INTEGER, observed REAL);
            CREATE TABLE IF NOT EXISTS read_turns(task_id TEXT,seq INTEGER, observed REAL,PRIMARY KEY(task_id,seq));
            CREATE TABLE IF NOT EXISTS delivery_trace(id TEXT PRIMARY KEY,source TEXT,sid TEXT,dest TEXT,
                started REAL,prompt_hash TEXT,parent_key TEXT);
            CREATE INDEX IF NOT EXISTS trace_started ON delivery_trace(started);
            CREATE TABLE IF NOT EXISTS send_models(id TEXT PRIMARY KEY,requested TEXT,reported TEXT);
            CREATE TABLE IF NOT EXISTS codex_jobs(id TEXT PRIMARY KEY,options TEXT NOT NULL,warning TEXT NOT NULL DEFAULT '',collected INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS handoffs(sid TEXT PRIMARY KEY,desktop TEXT UNIQUE NOT NULL,
                cwd TEXT NOT NULL,epoch TEXT UNIQUE NOT NULL,mark TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS handoff_rounds(ticket TEXT PRIMARY KEY,epoch TEXT NOT NULL,summary TEXT NOT NULL);
        """

@contextlib.contextmanager
def transaction():
    root().mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(root()/"peers.sqlite3",timeout=5)
    db.row_factory=sqlite3.Row
    try:
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        yield db
        db.commit()
    finally:db.close()

def dsh_parent_card(sid, dest, task):
    """Identify the calling native turn from an actual, outstanding peer tool call."""
    import zstandard
    session_id("DSH", sid)
    home = os.environ.get("DSH_HOME")
    if not home:
        manifest = Path(os.environ["BRIDGE_DSH_MCP"])
        args = json.loads(manifest.read_bytes())["mcpServers"]["deepseek-harness"]["args"]
        script = next((Path(arg) for arg in args if Path(arg).is_absolute() and
                       Path(arg).name == "codex-bridge-launch.py"), None)
        if not script:
            return ""
        home = script.parents[1]/".local/home"
    paths = list((Path(home)/"sessions").glob("*/"+sid+"/session.v3.jsonl.zstd"))
    if len(paths) != 1:
        return ""
    expected = "agent_bridge_" + {"Codex":"codex_agent", "Gemini":"antigravity_agent"}[dest]
    seq, pending = None, set()
    with paths[0].open("rb") as f, zstandard.ZstdDecompressor().stream_reader(f,read_across_frames=True) as stream:
        for line in io.TextIOWrapper(stream, encoding="utf8"):
            event = json.loads(line)
            kind, data = event["type"], event.get("data", {})
            if kind in ("turn/start", "turn/end"):
                seq, pending = None, set()
            elif kind == "user/message" and data.get("source", {}).get("kind") == "user":
                seq, pending = event["seq"], set()
            elif seq is not None and kind in ("assistant/message", "tool/result"):
                for block in data.get("message", {}).get("content", []):
                    if block.get("type") == "tool-call" and block.get("name") == expected:
                        args = block.get("arguments")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except ValueError:
                                continue
                        if isinstance(args, dict) and str(args.get("task", "")).strip() == task.strip() and block.get("id"):
                            pending.add(block["id"])
                    elif block.get("type") == "tool-result":
                        pending.discard(block.get("toolCallId"))
    return f"DSH/{sid}/{seq}" if pending and seq is not None else ""


def trace_delivery(ticket, source, sid, dest, task):
    """Optional monitor metadata; never change routing or repeat a dispatch on failure."""
    try:
        parent = dsh_parent_card(sid, dest, task) if source == "DSH" and sid else ""
    except Exception:
        parent = ""  # A partially flushed desktop journal cannot prove the parent.
    with transaction() as db:
        inherited = os.environ.get("AGENT_BRIDGE_PARENT_DELIVERY")
        if not parent and inherited and db.execute(
                "SELECT 1 FROM delivery_trace WHERE id=? AND dest=?", (inherited, source)).fetchone():
            parent = "delivery/"+inherited
        digest = hashlib.sha256(task.strip().encode()).hexdigest()
        db.execute("INSERT OR IGNORE INTO delivery_trace VALUES(?,?,?,?,?,?,?)",
                   (ticket, source, sid or "", dest, time.time(), digest, parent))


def received(task_id,cursor):
    with transaction() as db:
        db.execute("INSERT OR IGNORE INTO read_turns VALUES(?,?,?)",(task_id,cursor,time.time()))

def edge(db,source,sid,dest):
    row=db.execute("SELECT peer,cwd,task_id FROM edges WHERE source=? AND sid=? AND dest=?",(source,sid,dest)).fetchone()
    return dict(row) if row else {}

def publish(db,source,sid,dest,peer,cwd,task_id):
    cwd=directory(cwd)
    for a,i,b,j in ((source,sid,dest,peer),(dest,peer,source,sid)):
        prev=edge(db,a,i,b)
        if prev and prev["peer"]!=j:raise ValueError("Conversation already bound to a different peer.")
        db.execute("INSERT INTO edges VALUES(?,?,?,?,?,?) ON CONFLICT(source,sid,dest) DO UPDATE SET cwd=excluded.cwd,task_id=excluded.task_id",(a,i,b,j,cwd,task_id))

def delivery_lock(ticket):
    folder=root()/"peer-locks"
    folder.mkdir(parents=True,exist_ok=True)
    f=(folder/(identity(ticket)+".lock")).open("a+b")
    try:
        f.seek(0)
        msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        return f
    except OSError:
        f.close()
        raise ValueError("Delivery is still active.")

def reserve(source,sid,dest,cwd,request,task,model=""):
    session_id(source,sid)
    with transaction() as db:
        e=edge(db,source,sid,dest)
        parent = os.environ.get("AGENT_BRIDGE_PARENT_DELIVERY")
        if source == "Codex" and dest == "Gemini" and parent and db.execute(
                "SELECT 1 FROM sends WHERE id=? AND source='Gemini' AND dest='Codex' "
                "AND state='pending' AND (peer IS NULL OR peer=?)", (parent,sid)).fetchone():
            raise ValueError("This Codex turn is answering Gemini. Return the answer in this turn; the original Gemini delivery is still active.")
        peer=legacy(source,sid,dest) or e.get("peer")
        if e and os.path.normcase(directory(e["cwd"]))!=os.path.normcase(directory(cwd)):raise ValueError("Binding belongs to "+e["cwd"])
        if peer and db.execute("SELECT 1 FROM sends WHERE state='pending' AND ((dest=? AND peer=?) OR (source=? AND sid=? AND dest=?))",(dest,peer,dest,peer,source)).fetchone():
            raise ValueError("Peer busy; no new delivery.")
        ticket=str(uuid.uuid5(uuid.NAMESPACE_URL,"/".join((source,sid,dest,request)))) if request else str(uuid.uuid4())
        task_id=e.get("task_id") or ("bridge-"+ticket if dest=="DSH" else "")
        db.execute("DELETE FROM sends WHERE id=? AND state='rejected' AND prompt=? AND cwd=?",(ticket,task,cwd))
        try:db.execute("INSERT INTO sends VALUES(?,?,?,?,?,?,?,'pending',?,'',?,NULL)",(ticket,source,sid,dest,peer,cwd,task_id,task,time.time()))
        except sqlite3.IntegrityError as err:raise ValueError("Duplicate or pending delivery; inspect the existing call.") from err
        db.execute("INSERT OR REPLACE INTO send_models VALUES(?,?,NULL)",(ticket,model))
        return ticket,peer,task_id,delivery_lock(ticket)

def finish(ticket,peer,answer,state="complete",model="",handoff_update=None,publish_binding=True):
    with transaction() as db:
        r=db.execute("SELECT * FROM sends WHERE id=? AND state='pending'",(ticket,)).fetchone()
        if not r:raise ValueError("Delivery reservation unavailable.")
        if state=="complete":
            session_id(r["dest"],peer)
            if r["peer"] and r["peer"]!=peer:raise ValueError("Returned conversation differs from requested peer.")
            if publish_binding:
                publish(db,r["source"],r["sid"],r["dest"],peer,r["cwd"],r["task_id"])
            if handoff_update:
                epoch,mark,summary=handoff_update
                if not db.execute("UPDATE handoffs SET mark=? WHERE sid=? AND epoch=?",
                                  (mark,r["sid"],epoch)).rowcount:
                    raise ValueError("Handoff changed while awaiting receipt. Inspect original delivery.")
                db.execute("INSERT INTO handoff_rounds VALUES(?,?,?)",(ticket,epoch,summary))
        db.execute("UPDATE sends SET state=?,peer=coalesce(?,peer),answer=?,ended=? WHERE id=?",(state,peer,answer,time.time(),ticket))
        if model:db.execute("UPDATE send_models SET reported=? WHERE id=?",(model,ticket))

def observed_model(dest,peer):
    try:
        if dest=="Codex":
            path=Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")/"state_5.sqlite"
            with contextlib.closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
                row=db.execute("SELECT model FROM threads WHERE id=?",(peer,)).fetchone()
                return (row[0] or "") if row else ""
        path=Path.home()/".gemini/antigravity-cli/brain"/peer/".system_generated/logs/transcript_full.jsonl"
        with path.open("rb") as f:
            f.seek(max(0,path.stat().st_size-131072))
            for line in reversed(f.readlines()):
                if b'"model"' in line:
                    row=json.loads(line)
                    if row.get("type")=="PLANNER_RESPONSE" and row.get("model"):return row["model"]
    except (ValueError,OSError,sqlite3.Error):pass
    return ""

def manage(source,sid,dest,action,cwd,peer=None,task_id=""):
    with transaction() as db:
        return manage_in_transaction(db,source,sid,dest,action,cwd,peer,task_id)

def manage_in_transaction(db,source,sid,dest,action,cwd,peer=None,task_id=""):
    e=edge(db,source,sid,dest)
    pending=db.execute("SELECT id,task_id FROM sends WHERE source=? AND sid=? AND dest=? AND state='pending'",(source,sid,dest)).fetchone()
    if action=="status":return {**e,"pending":dict(pending) if pending else None,"source":source,"source_id":sid,"target":dest}
    if action not in {"bind","rebind","unbind"}:raise ValueError("Unknown action.")
    if {source,dest}=={"Codex","Gemini"}:
        owner = sid if source=="Codex" else (e.get("peer") or peer)
        if db.execute("SELECT 1 FROM handoffs WHERE sid=?",(owner,)).fetchone():
            raise ValueError("Explicitly unlink the desktop handoff before changing the CLI binding.")
    if pending:
        if action=="bind":raise ValueError("Inspect the previous delivery before explicit rebind or unbind.")
        with delivery_lock(pending["id"]):
            db.execute("UPDATE sends SET state='unconfirmed',ended=? WHERE id=?",(time.time(),pending["id"]))
    if action=="bind" and e and e["peer"]!=peer:raise ValueError("Use explicit rebind.")
    if e and db.execute("SELECT 1 FROM sends WHERE state='pending' AND source=? AND sid=? AND dest=?",(dest,e["peer"],source)).fetchone():raise ValueError("Peer busy.")
    if action=="rebind" and peer:
        # A desktop peer keeps one owner per source chat. Free it from the previous
        # owner first, or the insert trips UNIQUE(dest,peer,source).
        db.execute("DELETE FROM edges WHERE source=? AND dest=? AND peer=? AND sid<>?",(source,dest,peer,sid))
        db.execute("DELETE FROM edges WHERE source=? AND sid=? AND dest=?",(dest,peer,source))
    if e:
        db.execute("DELETE FROM edges WHERE (source=? AND sid=? AND dest=?) OR (source=? AND sid=? AND dest=?)",(source,sid,dest,dest,e["peer"],source))
    if action!="unbind":publish(db,source,sid,dest,session_id(dest,peer),cwd,task_id)
    return edge(db,source,sid,dest)
