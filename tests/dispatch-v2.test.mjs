import test from 'node:test';
import assert from 'node:assert/strict';
import os from 'node:os';
import fs from 'node:fs';
import path from 'node:path';
import * as d from '../bridge/dsh/dispatch-v2.mjs';

const names=['read','edit','write','grep','pwsh','univer_calc','pdf_open','web_search','secret_setup','agent_bridge_codex_agent'];
test('presets only remove tools and never expose another agent',()=>{
  assert.deepEqual(d.selectTools(d.preferences({tool_profile:'inspect'}),names),['read','grep']);
  assert.deepEqual(d.selectTools(d.preferences({title:'文献'}),names),['read','edit','write','grep','pdf_open','web_search']);
  assert(d.selectTools(d.preferences({title:'表格'}),names).includes('univer_calc'));
  assert(d.selectTools(d.preferences({title:'编译',extra_tools:'pdf_open'}),names).includes('pdf_open'));
  assert.throws(()=>d.preferences({extra_tools:'agent_bridge_codex_agent'}));
  assert.throws(()=>d.preferences({tool_profile:'inspect',extra_tools:'write'}));
});
test('native scope, fallback and followup restore prior tool visibility',async()=>{
  let visible=new Set(names),release=0;
  const tools={view:()=>({visible,restrictableNames:new Set(names)}),restrict:({allow})=>{
    visible=new Set(allow);return ()=>{visible=new Set(names);release++;};
  }};
  const agent={ctx:{tools}}, apply=d.scopedProfiles(async()=>({agent}),()=>({}));
  const t={dispatch:{profile:'coding',extras:['pdf_open']}};
  await apply(t);assert.equal(t.dispatch.mode,'limited');assert.equal(visible.has('secret_setup'),false);
  assert.equal(visible.has('pdf_open'),true);
  t.dispatch.profile='full';await apply(t);assert.equal(release,1);assert.equal(visible.size,names.length);
  t.dispatch.profile='inspect';await assert.rejects(d.scopedProfiles(async()=>({agent}),()=>null)(t));
});
test('checkpoints retain completed parts without storing command lines or external paths',()=>{
  const t={workspace:os.tmpdir(),prompt_request_id:'r1'};
  d.newRound(t,{title:'code'});
  d.checkpoint(t,{name:'todo_write',arguments:{todos:[{content:'A',status:'completed'},{content:'B',status:'in_progress'}]}},{});
  d.checkpoint(t,{name:'write',arguments:{file_path:'inside.md'}},{});
  d.checkpoint(t,{name:'write',arguments:{file_path:'../outside.md'}},{});
  d.checkpoint(t,{name:'pwsh',arguments:{command:'fake private command'}},{isError:true});
  assert.deepEqual(t.dispatch.files,['inside.md']);assert.equal(t.dispatch.done,1);assert.equal(t.dispatch.errors,1);
  assert(!JSON.stringify(t).includes('private'));
  d.newRound(t,{request_id:'r2'});
  assert.equal(t.rounds.r1.calls,4);assert.equal(t.dispatch.calls,0);assert.equal(t.dispatch.rpc,'r2');
});
test('progress is compact, delta signals gaps, receipt identifies latest answer',async()=>{
  const t={workspace:os.tmpdir(),dispatch_cursor:5,dispatch:{files:[],rpc:'one'}};
  const bridge={load:()=>t,read:async()=>({cursor:15,has_more:true,next_before_seq:12,status:'awaiting_review',events:[
    {seq:3,type:'assistant/message',text:'old'},{seq:12,type:'tool/result',text:'x'.repeat(5000)},
    {seq:14,type:'assistant/message',text:'ok'}]})};
  const brief=await d.readView(bridge,'id',{view:'brief',after_seq:15});
  assert.equal(brief.events,undefined);assert(brief.unchanged);
  const delta=await d.readView(bridge,'id',{view:'changes',after_seq:5});
  assert(delta.gap);assert.equal(delta.events.length,2);assert.equal(delta.answer,'ok');assert(!JSON.stringify(delta).includes('x'.repeat(500)));
  await assert.rejects(d.readView(bridge,'id',{view:'brief',wait_ms:2}));
  const receipt=await d.readView(bridge,'id',{view:'receipt'});assert.equal(receipt.revision.length,64);
});
test('acceptance requires the same stopped turn, evidence and unchanged files',async t=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'dispatch-'));
  t.after(()=>fs.rmSync(dir,{force:true,recursive:true}));
  const task={workspace:dir,created:true,task_id:'testtask',dispatch:{files:['x'],rpc:'r1'}};
  const row={status:'awaiting_review',cursor:27,observed:{end_seq:25}};
  const host={read:async()=>row,save:()=>{},snapshot:async()=>({cursor:27,records:[
    {event:{seq:2,type:'user/message',data:{source:{kind:'user',rpcId:'r1'}}}}]})};
  const req={through_seq:27,decision:'accepted',evidence:'checked',revision:d.revision(task).revision};
  fs.writeFileSync(path.join(dir,'x'),'changed');
  await assert.rejects(d.review(host,task,req),/revision/);
  req.revision=d.revision(task).revision;
  await assert.rejects(d.review(host,task,{...req,through_seq:26}));
  for(const state of ['running','cancelled','failed','needs_attention']){
    row.status=state;await assert.rejects(d.review(host,task,req));
  }
  row.status='awaiting_review';row.background_jobs=[{}];await assert.rejects(d.review(host,task,req));
  row.background_jobs=[];const answer=await d.review(host,task,req);
  assert.equal(answer.decision,'accepted');assert.equal(await d.review(host,task,req),answer);
  await assert.rejects(d.review(host,task,{...req,decision:'rework'}));
});
test('bounded wait exits on a new cursor and old turn usage is not reported',async()=>{
  let calls=0;
  const bridge={read:async()=>({cursor:++calls,events:[],status:'running'}),load:()=>({})};
  const r=await d.readView(bridge,'id',{view:'brief',after_seq:1,wait_ms:40});
  assert.equal(r.cursor,2);assert.equal(r.unchanged,false);
  const observed=d.describe([{event:{seq:1,type:'assistant/message',data:{message:{source:{model:'old'}}}}}],{dispatch_cursor:2});
  assert.equal(observed.model,null);
});
