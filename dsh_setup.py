"""Plan local DSH workspace and peer registrations for supported Windows hosts."""
import json
from pathlib import Path
import tempfile


def text_edit(path,fn):
    raw=path.read_bytes()
    source=raw.decode("utf-8").replace("\r\n","\n")
    updated=fn(source)
    if updated!=source:
        newline="\r\n" if raw.count(b"\r\n")>raw.count(b"\n")//2 else "\n"
        path.write_bytes(updated.replace("\n",newline).encode("utf-8"))

def install_workspaces(dsh):
    core=dsh/"scripts/codex-bridge-core.mjs"
    def once(s,needle,new):
        if new in s:return s
        if s.count(needle)!=1:raise ValueError("DSH interface changed: "+needle[:60])
        return s.replace(needle,new)
    def update(s):
        s=once(s,"export const toolDefinitions=[","export const toolDefinitions=[\n  tool('dsh_workspace','Explicitly adopt an existing DSH conversation in its verified native project, without sending a message.',{session_id:str,workspace:str}),")
        old="const r=await this.call('session','create',{sessionId:t.session_id,cwd:t.workspace});"
        s=once(s,old,"const project=await this.options.prepareWorkspace?.(t);\n        const r=await this.call('session','create',{sessionId:t.session_id,...(project?{workspaceId:project}:{cwd:t.workspace})});")
        anchor="  async mutate(name,args){"
        if "if(name==='dsh_workspace')" not in s:
            s=once(s,anchor,anchor+"""
    if(name==='dsh_workspace'){
      if(!/^(?:session-)?[0-9a-f-]{36}$/i.test(args.session_id)||!path.isAbsolute(args.workspace))throw Error('Invalid DSH conversation or workspace');
      const workspace=fs.realpathSync(args.workspace);
      const live=await this.live(),row=live.items.find(s=>s.sessionId===args.session_id);
      if(!row||!row.cwd||fs.realpathSync(row.cwd).toLowerCase()!==workspace.toLowerCase())throw Error('DSH conversation missing or workspace mismatch');
      if(row.running||live.queues[row.sessionId]?.length)throw Error('DSH conversation busy');
      const existing=this.tasks().find(t=>t.session_id===row.sessionId);
      const t=existing??{schema_version:2,registry_dir:path.resolve(this.dir),task_id:'adopt-'+row.sessionId,session_id:row.sessionId,workspace,
        title:path.basename(workspace),project_name:path.basename(workspace),created_at:new Date().toISOString(),created:true,status:'adopted',requests:{},execution_lane:'exclusive',generation:this.generation};
      if(!this.options.prepareWorkspace)throw Error('DSH workspace registry unavailable');
      const workspace_id=await this.options.prepareWorkspace(t);
      if(!existing){if(fs.existsSync(this.file(t.task_id)))throw Error('Task identifier already in use');t.dispatch_cursor=(await this.snapshot(t,1)).cursor;this.save(t);}
      return {session_id:t.session_id,task_id:t.task_id,workspace,workspace_id};
    }""")
        s=once(s,"await this.options.prepareCollection?.(t);await this.assertSlot(t.task_id","await this.options.prepareWorkspace?.(t);await this.options.prepareCollection?.(t);await this.assertSlot(t.task_id")
        s=s.replace("const live=await this.live(),row=live.items.find(s=>s.sessionId===args.session_id);", "const live=await this.live(),active=live.items.find(s=>s.sessionId===args.session_id);\n      const row=active??{sessionId:args.session_id,cwd:(await this.options.storedHeader(args.session_id)).cwd};")
        s=once(s,"taskId,workspace:str,project_name:", "taskId,workspace:str,source_client:{type:'string',enum:['Codex','Gemini']},project_name:")
        s=once(s,"workspace,...lane,project_name:args.", "workspace,...lane,source_client:args.source_client??'Codex',project_name:args.")
        s=s.replace("??(t.project_name?`[Codex][", "??(t.project_name?`[${t.source_client??'Codex'}][")
        return s
    text_edit(core,update)
    def plugin(s):
        s=once(s,"'sessions','agents','tools'];","'sessions','agents','tools','workspaceRegistry'];")
        s=once(s,"    routing:routingForSession,","    routing:routingForSession,\n    prepareWorkspace:async t=>{const w=await ctx.workspaceRegistry.create(t.workspace);if(t.created)await w.attachSession(t.session_id);return w.id;},")
        return once(s,"    prepareCollection,","    storedHeader:id=>ctx.workspaceRegistry.readSessionHeader(id),\n    prepareCollection,")
    text_edit(dsh/"scripts/codex-bridge-plugin.mjs",plugin)

def plan_dsh(dsh, target, settings):
    """Register the optional native DSH tools after validating the installed router."""
    dsh, target = Path(dsh), Path(target)
    if not (target/"dsh-peer.mjs").is_file() or Path(settings["args"][0]).resolve() != (target/"router.py").resolve():
        raise ValueError("DSH registration must reference the installed router and native adapter")
    reg=dsh/".local/codex-bridge/peer-client.json"
    js=dsh/"scripts/codex-bridge-plugin.mjs"
    anchor="  installCollectionTools(ctx,"
    line="  // Local project-aware outgoing agent-bridge tools.\n"
    insert=line+"  if (fs.existsSync(path.join(dir,'peer-client.json'))) {\n    const p=JSON.parse(fs.readFileSync(path.join(dir,'peer-client.json'),'utf8'));\n    const {pathToFileURL}=await import('node:url');\n    const {installPeers}=await import(pathToFileURL(path.join(path.dirname(p.args[0]),'dsh-peer.mjs')).href);\n    const {app}=await import('./profile.mjs');\n    installPeers(ctx,defineTool,path.join(dir,'peer-client.json'),app,ownedTask);\n  }\n"
    def patch(s):
        if line in s:return s
        if s.count(anchor)!=1:raise ValueError("Unsupported DSH plugin: cannot locate tool registration")
        return s.replace(anchor,insert+anchor)
    # Validate both native patches before modifying either live module.
    native=[js, dsh/"scripts/codex-bridge-core.mjs"]
    originals={p:p.read_bytes() for p in native}
    with tempfile.TemporaryDirectory() as folder:
        stage=Path(folder)
        (stage/"scripts").mkdir()
        for p,raw in originals.items():(stage/"scripts"/p.name).write_bytes(raw)
        text_edit(stage/"scripts"/js.name,patch)
        install_workspaces(stage)
        desired={p:(stage/"scripts"/p.name).read_bytes() for p in native}
    payload=(json.dumps(settings,indent=2)+"\n").encode("utf8")
    originals[reg]=reg.read_bytes() if reg.exists() else None
    desired[reg]=payload
    return [(p, originals[p], value) for p, value in desired.items()]
