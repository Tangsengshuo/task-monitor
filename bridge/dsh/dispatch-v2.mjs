// Task Monitor dispatch protocol. The host owns authentication, session identity and authorization.
import fs from 'node:fs';
import path from 'node:path';
import {createHash} from 'node:crypto';
import {setTimeout as delay} from 'node:timers/promises';

export const version = '2.0.0';
const profile = {type:'string',enum:['auto','coding','inspect','research','office','general','full']};
const text = maxLength => ({type:'string', minLength:1, maxLength});
const index = {type:'integer',minimum:-1};
const toolOptions = {
  tool_profile:{...profile,description:'Per-session tools. Prefer coding, inspect, research or office. full restores existing host visibility.'},
  extra_tools:{...text(1024),description:'Optional comma-separated registered tools within the authorized scope.'},
};
// Session IDs remain stable. Never cache task bodies: following rounds replace them atomically.
export function sessionIndex(directory) {
  const sessions=new Map();
  let stamp;
  const read=file=>JSON.parse(fs.readFileSync(path.join(directory,file),'utf8'));
  return sid=>{
    if(!sid)return null;
    const cached=sessions.get(sid);
    if(cached){
      const task=read(cached);
      if(task.session_id===sid)return task;
      sessions.delete(sid);
      stamp=undefined;
    }
    const now=fs.statSync(directory,{bigint:true}).mtimeNs;
    if(stamp!==now) {
      const next=new Map();
      for(const file of fs.readdirSync(directory))if(file.endsWith('.json')){
        const task=read(file);
        if(task.session_id)next.set(task.session_id,file);
      }
      sessions.clear();
      for(const [id,name] of next)sessions.set(id,name);
      stamp=now;
    }
    return sessions.has(sid)?read(sessions.get(sid)):null;
  };
}
export function extendTools(definitions, tool) {
  const by = name => definitions.find(d=>d.name===name);
  for(const name of ['dsh_submit','dsh_followup']) {
    const d=by(name);
    Object.assign(d.inputSchema.properties,toolOptions);
  }
  Object.assign(by('dsh_read').inputSchema.properties,{
    view:{type:'string',enum:['full','brief','changes','receipt']},
    after_seq:index, wait_ms:{type:'integer',minimum:0,maximum:12000},
  });
  by('dsh_read').description='Prefer view=brief for progress, changes with after_seq and optional wait_ms (≤12000) for deltas, receipt for delivery. Omit view for full evidence. For older pages pin through_seq and use next_before_seq. Review independently.';
  by('dsh_status').description='Check availability, slots and protocol. If offline continue locally. No model calls.';
  by('dsh_submit').description='One complete bounded deliverable, including self-checks. Use actual absolute workspace, relevant evidence_files, shared project constraints and acceptance. Codex owns key reasoning and final review. Reuse task_id on uncertain delivery. Do not delegate trivial or high-risk tasks, disclose secrets or expand authorization.';
  definitions.push(tool('dsh_review','Record the caller’s independent verification for this exact stopped turn. Read first. Never infer approval from a reply.',{
    task_id:by('dsh_read').inputSchema.properties.task_id, through_seq:index,
    decision:{type:'string',enum:['accepted','rework','takeover']},evidence:text(1600),
    revision:{...text(64),description:'For accepted use the revision returned by a fresh receipt after independent verification.'}
  },['task_id','through_seq','decision','evidence']));
}

const basic='read glob grep read_image memory_read todo_write job_list job_output ask_user_question'.split(' ');
const code=[...basic,'edit','write','pwsh','bash','job_kill'];
const web=['web_fetch','web_search','read_page'];
const presets={coding:code,inspect:basic,research:[...basic,...web,'write','edit'],office:code,general:[...code,...web]};
const excluded=/subagent|spawn_agent|delegate|^agent_bridge_/i;
export function preferences(args, previous={}) {
  let selected=args.tool_profile??previous.profile??'auto';
  if(selected==='auto'){
    const s=args.title+' '+args.prompt;
    selected=/论文|文献|检索|DOI\b|literature/i.test(s)?'research':
      /表格|文档排版|演示文稿|电子表格|\b(docx|xlsx|pptx)\b/i.test(s)?'office':
      /代码|编译|单元测试|重构|\b(unit tests?|compile|refactor)\b/i.test(s)?'coding':'general';
  }
  const extras=args.extra_tools===undefined?(previous.extras??[]):[...new Set(args.extra_tools.split(/[\s,]+/).filter(Boolean))];
  if(extras.some(n=>!/^[a-zA-Z0-9_.-]{1,140}$/.test(n)||excluded.test(n)))throw Error('Invalid or delegated extra tool');
  if(selected==='inspect' && extras.length)throw Error('Use an explicit execution profile for extra tools');
  return {profile:selected,extras};
}
export function selectTools(pref,names) {
  if(pref.profile==='full')return null;
  const wanted=new Set([...(presets[pref.profile]??presets.general),...pref.extras]);
  return [...names].filter(n=>!excluded.test(n)&&(wanted.has(n)||
    (pref.profile==='research'&&/^(zotero_|pdf_|scholar_)/i.test(n))||
    (pref.profile==='office'&&/^(univer_|office_|spreadsheet_|docx_|pptx_)/i.test(n))));
}
export function newRound(t,args) {
  const old=t.dispatch;
  if(!old&&!args.title&&!args.tool_profile&&!args.extra_tools)return; // legacy sessions keep their existing tools
  const pref=preferences(args,old);
  if(old){
    t.rounds??={};
    t.rounds[old.rpc]=old;
  }
  t.dispatch={version,...pref,rpc:args.request_id??t.prompt_request_id,phase:'准备',calls:0,errors:0,files:[],notes:[]};
  delete t.progress_handoff;
}
export function hint(t){
  const d=t.dispatch;
  if(!d)return '';
  const tools=d.mode==='limited'?d.profile+' · '+d.visible+' tools':d.mode??d.profile;
  return '\n执行约定（'+tools+'）：先定位再分段读，已有可靠结论复用，批量操作优先本地脚本。长输出留在本机，仅提取必要上下文，错误保留可核对的证据。多阶段可用 todo_write 记录进度。缺少必要工具时报告 [CODEX_HANDOFF] 和工具名。禁止绕过限制。完成原范围全部要求并逐项报告验证与遗留项。';
}
// Restrictions are attached only to the resolved agent, never to a preset or global registry.
export function scopedProfiles(resolveAgent) {
  const disposers=new WeakMap();
  return async t=>{
    const d=t.dispatch;
    if(!d||t.execution_lane==='read_only_collection')return;
    const found=await resolveAgent(t.session_id);
    if(found?.error)throw found.error;
    const agent=found?.agent, ctx=agent?.ctx;
    if(!ctx?.tools?.restrict||(!ctx.tools.view&&!ctx.tools.schemas)) {
      if(d.profile==='inspect')throw Error('No scoped tool filtering on this host');
      d.reason=!ctx?'agent-context':!ctx.tools?.restrict?'restrict-unavailable':'view-unavailable';
      d.mode='unavailable';return;
    }
    const prior=disposers.get(agent);
    if(prior){await prior();disposers.delete(agent);}
    // The host creates its scope with the agent as key. A second copy of
    // dsh-scope would have a different module-local Symbol, especially in Electron.
    const view=()=>{
      if(ctx.tools.view)return ctx.tools.view(agent);
      const visible=new Map(ctx.tools.schemas(agent).map(x=>[x.name,x]));
      return {visible,restrictableNames:new Set(visible.keys())};
    };
    const before=view();
    d.available=before.visible.size;
    const allow=selectTools(d,before.restrictableNames);
    if(allow===null){d.mode='full';d.visible=d.available;return;}
    if(!allow.includes('read')||before.visible.has('run_code')){
      if(d.profile==='inspect')throw Error('Requires native scoped tools');
      d.reason=before.visible.has('run_code')?'non-native':'no-readable-tool';
      d.mode='unavailable';return;
    }
    const release=ctx.tools.restrict({allow});
    disposers.set(agent,release);
    const active=view().visible;
    d.visible=active.size;
    d.missing=d.extras.filter(n=>!active.has(n));
    d.mode='limited';
    if(d.profile==='inspect'&&[...active.keys()].some(n=>!basic.includes(n)))throw Error('Inspect tool set unavailable');
  };
}

function argsOf(exec){
  const a=exec.arguments??exec.args??exec.input;
  try{return (typeof a==='string'?JSON.parse(a):a)??{};}catch{return {};}
}
function relativeFile(root,value){
  if(typeof value!=='string'||!value.trim())return null;
  const rel=path.relative(root,path.resolve(root,value));
  return rel&&!rel.startsWith('..')&&!path.isAbsolute(rel)?rel.replaceAll('\\','/'):null;
}
export function checkpoint(task,exec,result) {
  const d=task?.dispatch;
  if(!d||d.review)return;
  const name=exec.name??'tool', a=argsOf(exec);
  d.calls++;d.last_tool=name;d.updated=new Date().toISOString();
  if(result?.isError){d.errors++;d.phase='检查异常';return;}
  if(name==='todo_write'&&Array.isArray(a.todos)){
    d.items=a.todos.slice(0,80).map(v=>({status:v?.status,text:String(v?.content??v?.text??v?.title??'').slice(0,150)}));
    d.total=a.todos.length;d.done=a.todos.filter(i=>i?.status==='completed').length;
    d.phase=d.items.find(i=>i.status==='in_progress')?.text||'核对清单';
  }else if(['write','edit','str_replace_editor'].includes(name)){
    const file=relativeFile(task.workspace,a.file_path??a.path);
    if(file&&!d.files.includes(file))d.files.push(file);
    d.phase='修改文件';
  }else if(/^(pwsh|bash|job_output)$/.test(name)){
    d.shell_calls=(d.shell_calls??0)+1;
    d.phase=/\b(test|pytest|unittest|build|check|verify|lint)\b/i.test(a.command??a.script??'')?'运行检查':'执行命令';
  }else if(/^(read|grep|glob|web_|memory_read)/.test(name))d.phase='读取资料';
  else d.phase='执行中';
}

export function describe(records,task) {
  const events=records.map(r=>r.event).filter(e=>e.seq>(task.dispatch_cursor??-1));
  const last=events.findLast(e=>e.type==='assistant/message')?.data;
  const header=events.findLast(e=>e.type==='request/header')?.data?.header;
  const source=last?.message?.source;
  const actual=source?.replayState?.response?.kind==='dsh-quality'?source.replayState.response:source;
  return {model:actual?.model??null,provider:actual?.provider??null,effort:header?.config?.reasoningEffort??null,
    last_usage:last?.usage??null, end_seq:events.findLast(e=>e.type==='turn/end')?.seq??null};
}
export function briefDispatch(d) {
  if(!d)return null;
  const {version,profile,phase,available,visible,mode,missing,calls,errors,total,done,last_tool,updated,review,shell_calls}=d;
  return {version,profile,phase,available,visible,mode,missing,calls,errors,total,done,last_tool,updated,
    writes:d.files.length,shell_calls,decision:review?.decision};
}
// Re-hash declared and observed files only on delivery/review, never on a progress poll.
export function revision(t) {
  const digest=createHash('sha256');
  const d=t.dispatch;
  digest.update(JSON.stringify([t.task_id,d?.rpc,t.dispatch_cursor,t.workspace,t.acceptance,process.platform,process.arch,process.version]));
  const files=new Map((t.evidence??[]).map(e=>[e.file,e]));
  for(const f of d?.files??[])if(!files.has(f))files.set(f,{});
  const changed=[],missing=[],unreadable=[];
  const base=fs.realpathSync(t.workspace);
  for(const [f,old] of files){
    const p=path.resolve(base,f);
    let sha;
    try{
      if(!relativeFile(base,p)||!relativeFile(base,fs.realpathSync(p)))throw Error('outside');
      const stat=fs.statSync(p);
      if(!stat.isFile()||stat.size>32*1024*1024)throw Error('not a small regular file');
      sha=createHash('sha256').update(fs.readFileSync(p)).digest('hex');
    }catch(error){
      if(error.code==='ENOENT'){missing.push(f);sha='missing';}
      else{unreadable.push(f);sha='unavailable';}
    }
    if((old.sha256??old.status)!==sha)changed.push(f);
    digest.update(JSON.stringify([f,sha]));
  }
  return {revision:digest.digest('hex'),changed,missing,unreadable};
}
export async function readView(bridge,id,args){
  const view=args.view??'full';
  if(args.wait_ms&&args.after_seq===undefined)throw Error('wait_ms requires after_seq');
  if(view==='full'&&args.after_seq!==undefined)throw Error('Use view=changes or brief for after_seq');
  if(view!=='full'&&(args.through_seq!==undefined||args.before_seq!==undefined))throw Error('Use full view for pinned history');
  const until=Date.now()+(args.wait_ms??0);
  let row;
  for(;;){
    row=await bridge.read(id,view==='full'?args:{max_messages:args.max_messages??(view==='brief'?20:40)});
    if(args.after_seq===undefined||row.cursor!==args.after_seq||!['queued','running'].includes(row.status)||row.handoff_required||Date.now()>=until)break;
    await delay(Math.min(750,Math.max(1,until-Date.now())));
  }
  if(view==='full'||!row.events)return row;
  const {events,routing,handoff_file,scope_enforcement,workspace,title,display_title,project_name,...state}=row;
  const d=bridge.load(id).dispatch;
  const unchanged=row.cursor===args.after_seq;
  const out={...state,unchanged,dispatch:briefDispatch(d)};
  if(view==='changes'){
    const since=args.after_seq??-1;
    out.events=events.filter(e=>e.seq>since).map(e=>({seq:e.seq,type:e.type,
      tools:e.tools?.map(t=>t.name),isError:e.isError,
      excerpt:e.isError||e.type==='assistant/message'?e.text?.slice(0,320):undefined}));
    out.gap=!!(row.has_more&&row.next_before_seq>since+1);
    out.reset=since>row.cursor;
  }
  if(view==='receipt'||(view==='changes'&&!['queued','running','cancelling'].includes(row.status))){
    const t=bridge.load(id);
    const cursor=t.dispatch_cursor??-1;
    if(t.dispatch&&view==='receipt'&&!row.running&&!row.queued_messages&&!row.background_jobs?.length){
      try{Object.assign(out,revision(t));}catch{out.revision_unavailable=true;}
      if(d?.review?.revision){
        out.review_stale=out.revision!==d.review.revision||row.cursor!==d.review.cursor;
        if(!out.review_stale&&d.review.decision==='accepted')out.review_required=false;
      }
    }
    out.answer=events.findLast(e=>e.seq>cursor&&e.type==='assistant/message'&&e.text)?.text??'';
    out.checkpoint=d;
    out.scope_enforcement=scope_enforcement;
  }
  return out;
}
// Verify that the most recent real user input is the dispatch under review.
// Filter locally; no past messages are returned to the caller.
async function checkRound(bridge,t,current){
  const snapshot=await bridge.snapshot(t,40);
  if(snapshot.cursor!==current.cursor)throw Error('Turn changed before verification');
  let page=snapshot,last=Infinity;
  for(;;){
    for(let i=page.records.length-1;i>=0;i--){
      const e=page.records[i].event;
      if(e.seq<=t.dispatch_cursor)throw Error('No matching dispatch message');
      if(e.type==='user/message'&&e.data?.source?.kind==='user'){
        if(e.data.source.rpcId!==t.dispatch.rpc)throw Error('A different request is now active in this session');
        return;
      }
    }
    const before=page.records[0]?.event.seq;
    if(!page.hasMore||!Number.isInteger(before)||before>=last)throw Error('Unable to verify original dispatch');
    last=before;
    page=await bridge.call('session','page',{address:{kind:'session',sessionId:t.session_id},throughSeq:snapshot.cursor,beforeSeq:before,maxMessages:40});
  }
}
export async function review(bridge,t,args) {
  if(!t.created||!t.dispatch)throw Error('Review requires a v2 task');
  const current=await bridge.read(t.task_id,{max_messages:40});
  const activeJobs=Array.isArray(current.background_jobs)?current.background_jobs.length:current.background_jobs;
  if(current.cursor!==args.through_seq||current.running||activeJobs||current.queued_messages||
    !['awaiting_review','failed','needs_attention','cancelled'].includes(current.status))throw Error('Turn changed, still busy or unavailable. Read again.');
  if(args.decision==='accepted'&&(current.status!=='awaiting_review'||current.handoff_required||
    !Number.isInteger(current.observed?.end_seq)||t.progress_handoff))throw Error('Unresolved turn cannot be accepted');
  if(args.decision==='accepted')await checkRound(bridge,t,current);
  if(args.decision==='accepted'&&(!args.revision||args.revision!==revision(t).revision))
    throw Error('Evidence changed or missing revision. Recheck artifacts and read a new receipt.');
  const old=t.dispatch.review;
  if(old){
    if(old.cursor===current.cursor&&old.decision===args.decision&&old.evidence===args.evidence.trim()&&old.revision===args.revision)return old;
    throw Error('Review already recorded. Use a new round for changes.');
  }
  if(!args.evidence.trim())throw Error('Verification required');
  const verified={decision:args.decision,cursor:current.cursor,end_seq:current.observed?.end_seq,
    evidence:args.evidence.trim(),revision:args.revision,at:new Date().toISOString()};
  t.dispatch.review=verified;
  bridge.save(t);
  return verified;
}
