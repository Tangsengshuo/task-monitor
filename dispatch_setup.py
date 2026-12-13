"""Plan reversible Task Monitor dispatch updates for an existing DSH installation."""
from pathlib import Path
import json
import re

ASSETS = Path(__file__).resolve().parent / "bridge/dsh"
VERSION = "2.0.0"
MARK = "// Task Monitor dispatch 2"
BEGIN, END = "<!-- BEGIN TM-DISPATCH-2 -->", "<!-- END TM-DISPATCH-2 -->"


def splice(source, old, new):
    if source.count(old) != 1:
        raise ValueError("Unsupported DSH bridge layout at " + old[:46])
    return source.replace(old, new)


def patch_core(s):
    if MARK in s:
        if not all(x in s for x in ("dispatch.extendTools(", "dispatch.readView(", "dispatch.review(", "prepareProfile", "dispatch.newRound(", "dispatch.describe(")):
            raise ValueError("Incomplete dispatch adapter")
        return s
    s = splice(s, "export const VERSION='1.3.0';", MARK + "\nimport * as dispatch from './dispatch-v2.mjs';\nexport const VERSION=dispatch.version;")
    s = splice(s, "function id(v){", "dispatch.extendTools(toolDefinitions,tool);\nfunction id(v){")
    s = splice(s, "if(name==='dsh_read')return this.read(args.task_id,args);",
               "if(name==='dsh_read')return dispatch.readView(this,args.task_id,args);")
    s = splice(s, "const t=this.load(args.task_id);\n    if(name==='dsh_cancel')",
               "const t=this.load(args.task_id);\n    if(name==='dsh_review')return dispatch.review(this,t,args);\n    if(name==='dsh_cancel')")
    s = splice(s, "t.routing_hint=needsDeepReasoning", "t.prompt_request_id=randomUUID();dispatch.newRound(t,args);\n        t.routing_hint=needsDeepReasoning")
    s = splice(s, ".cursor;t.prompt_request_id=randomUUID();t.status='sending'", ".cursor;t.status='sending'")
    s = splice(s, "await this.options.prepareCollection?.(t);this.save(t);",
               "await this.options.prepareCollection?.(t);await this.options.prepareProfile?.(t);this.save(t);")
    s = splice(s, "+prompt}],clientTimeZone:", "+prompt+dispatch.hint(t)}],clientTimeZone:")
    s = splice(s, "const delta=incrementalContext(t);", "const delta=incrementalContext(t)+dispatch.hint(t);")
    s = splice(s, "t.requests[args.request_id]={hash,status:'sending'}",
               "dispatch.newRound(t,args);await this.options.prepareProfile?.(t);t.requests[args.request_id]={hash,status:'sending'}")
    s = splice(s, "...state,routing:this.options.routing", "...state,observed:dispatch.describe(snapshot.records,task),dispatch:dispatch.briefDispatch(task.dispatch),routing:this.options.routing")
    s = splice(s, ",policy,running_sessions:", ",views:['brief','changes','receipt','full'],review:true,running_sessions:")
    s = splice(s, "dispatch_status:t.status,created_at:t.created_at", "dispatch_status:t.status,dispatch:dispatch.briefDispatch(t.dispatch),created_at:t.created_at")
    return s


def patch_plugin(s):
    if MARK in s:
        if "prepareProfile," not in s or "dispatch.checkpoint(" not in s:
            raise ValueError("Incomplete dispatch hooks")
        return s
    anchor = "const prepared=new Set();"
    s = MARK + "\nimport * as dispatch from './dispatch-v2.mjs';\n" + s
    s = splice(s, anchor, anchor + """
  const {app:runtime}=await import('./profile.mjs');
  const scopeImport=await import(pathToFileURL(path.join(runtime,'node_modules/@deepseek-ai/dsh-scope/lib/index.js')).href).catch(()=>({}));
  const prepareProfile=dispatch.scopedProfiles(id=>ctx.sessionController.agents.resolveAgent(id),scopeImport.scopeOf);""")
    s = splice(s, "    prepareCollection,", "    prepareCollection,\n    prepareProfile,")
    old=next((line for line in s.splitlines() if line.lstrip().startswith("const ownedTask=sessionId=>sessionId&&fs.readdirSync(tasks)")),None)
    if old:
        s=splice(s,old,"  const ownedTask=dispatch.sessionIndex(tasks);")
    s = splice(s, "const prior=progress.get(sessionId);", """if(task.dispatch&&!task.dispatch.review){
      dispatch.checkpoint(task,exec,result);
      bridge.save(task);
    }
    const prior=progress.get(sessionId);""")
    return s.replace("subagent|spawn_agent|delegate/i", "subagent|spawn_agent|delegate|^agent_bridge_(codex|antigravity)_agent$/i")


def add_guidance(s):
    block = BEGIN + "\n" + (ASSETS/"guidance.md").read_text(encoding="utf-8").strip() + "\n" + END
    if BEGIN in s or END in s:
        if s.count(BEGIN) != 1 or s.count(END) != 1 or s.index(END)<s.index(BEGIN):
            raise ValueError("Ambiguous DSH guidance markers")
        return s[:s.index(BEGIN)] + block + s[s.index(END)+len(END):]
    return s.rstrip() + "\n\n" + block + "\n"


def update_rule(s):
    # Only touch this installer's managed block. Never replace other user preferences.
    start,end="<!-- BEGIN DSH-COLLABORATOR -->","<!-- END DSH-COLLABORATOR -->"
    if start not in s or end not in s:
        return s
    a,body=s.split(start,1)
    body,b=body.split(end,1)
    return a+start+rule_text(body)+end+b


def rule_text(body):
    old="遵循现有Flash主力与手动优先策略。"
    new="遵循用户最新模型选择。派单 2.0 优先按需工具、证据清单、增量回读和独立验收，详见 dsh-collaborator。"
    return body.replace(old,new)


def update_probe(s):
    expected="['dsh_status','dsh_submit','dsh_list','dsh_read','dsh_followup','dsh_cancel']"
    required="['dsh_status','dsh_submit','dsh_list','dsh_read','dsh_followup','dsh_cancel','dsh_review']"
    # Both seven-tool hosts and their legacy six-tool probes are supported.
    return (s.replace("  assert.deepEqual(result.tools.map(t=>t.name),"+expected+");",
                      "  assert.deepEqual(result.tools.map(t=>t.name).filter(name=>name!=='dsh_workspace'),"+required+");")
             .replace("assert.equal(list.tools.length,6);",
                      "assert.deepEqual(list.tools.map(t=>t.name).filter(name=>name!=='dsh_workspace'),"+required+");")
             .replace("names.filter(name=>name!=='dsh_workspace'),"+expected,
                      "names.filter(name=>name!=='dsh_workspace'),"+required)
             .replace("mcpTools:6","mcpTools:list.tools.length"))


def encode_edit(old, func):
    s = old.decode("utf-8").replace("\r\n", "\n")
    new = func(s)
    if s == new:
        return old
    newline = "\r\n" if old.count(b"\r\n")>old.count(b"\n")//2 else "\n"
    return new.replace("\n",newline).encode("utf-8")


def plan_dispatch(root, initial=(), *, manifest=None, codex_home=None):
    """Compose all edits in memory against the original bytes; never touch a session or credential."""
    root=Path(root).resolve()
    plan={p:(old, new) for p,old,new in initial}

    def edit(p, func, optional=False):
        if p.is_symlink() or p.resolve()!=p:
            raise ValueError(f"Unexpected linked file {p.name}")
        if p not in plan and not p.is_file() and optional:
            return
        original,current=plan[p] if p in plan else (p.read_bytes(),)*2
        plan[p]=(original,encode_edit(current,func))

    edit(root/"scripts/codex-bridge-core.mjs",patch_core)
    edit(root/"scripts/codex-bridge-plugin.mjs",patch_plugin)
    runtime=root/"scripts/dispatch-v2.mjs"
    if runtime.resolve()!=runtime:
        raise ValueError("Linked dispatch extension")
    old=runtime.read_bytes() if runtime.exists() else None
    new=(ASSETS/"dispatch-v2.mjs").read_bytes().replace(b"\r\n",b"\n")
    if old and old.replace(b"\r\n",b"\n")!=new:
        match=re.search(rb"export const version = '(\d+\.\d+\.\d+)';",old)
        if not match or tuple(map(int,match[1].split(b"."))) >= tuple(map(int,VERSION.split("."))):
            raise ValueError("Newer or locally changed dispatch extension. Preserve it and review the difference.")
    plan[runtime]=(old,old if old and old.replace(b"\r\n",b"\n")==new else new)
    for rel in ("scripts/codex-plugin-probe.mjs","tests/codex-bridge-live.mjs"):
        edit(root/rel,update_probe,True)
    edit(root/"config/codex-plugin/global-rule.md",rule_text,True)
    def bridge_version(s):
        return re.sub(r'("codexBridge"\s*:\s*\{[^{}]*?"version"\s*:\s*")1\.3\.0(")',r'\g<1>'+VERSION+r'\2',s,count=1)
    def support_protocol(s):
        prior="['1.0.0','1.1.0','1.2.0','1.3.0']"
        supported=prior[:-1]+",'2.0.0']"
        return s if supported in s else splice(s,prior,supported)
    if (root/"config/capabilities.json").is_file():
        for rel in ("scripts/runtime.mjs","scripts/validate-portable.mjs"):
            edit(root/rel,support_protocol)
        edit(root/"config/capabilities.json",bridge_version)
    for rel in ("config/codex-plugin/skill.md",):
        edit(root/rel,add_guidance,True)
    if manifest and codex_home:
        home=Path(codex_home).resolve()
        cache=Path(manifest).resolve().parent
        if not cache.is_relative_to(home/"plugins/cache/personal/dsh-collaborator"):
            raise ValueError("Use the selected Codex profile's installed DSH manifest")
        plugin=json.loads((cache/".mcp.json").read_text(encoding="utf-8-sig"))["mcpServers"]["deepseek-harness"]
        if not any(Path(p).resolve()==root/"scripts/codex-bridge-launch.py" for p in plugin.get("args",[]) if Path(p).is_absolute()):
            raise ValueError("Plugin manifest points at another DSH installation")
        managed=home/"AGENTS.override.md"
        if not managed.is_file() or not managed.read_text(encoding="utf-8-sig").strip():
            managed=home/"AGENTS.md"
        edit(managed,update_rule,True)
        skill=Path("skills/dsh-collaborator/SKILL.md")
        edit(cache/skill,add_guidance)
        source=home.parent/"plugins/dsh-collaborator"
        if home==Path.home().resolve()/".codex" and (source/".dsh-managed").exists():
            edit(source/skill,add_guidance,True)
    return [(p,old,new) for p,(old,new) in plan.items()]
