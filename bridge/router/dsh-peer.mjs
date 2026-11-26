// Native DSH tool context supplies the actual desktop session; messages travel via agent-bridge MCP.
import fs from 'node:fs';
import path from 'node:path';
import {createRequire} from 'node:module';
export function installPeers(ctx,defineTool,registration,runtime,ownedTask){
  const require=createRequire(path.join(runtime,'node_modules/@deepseek-ai/dsh-mcp-client/package.json'));
  const {Client}=require('@modelcontextprotocol/sdk/client/index.js');
  const {StdioClientTransport}=require('@modelcontextprotocol/sdk/client/stdio.js');
  for(const [tool,provider] of [['codex_agent','Codex'],['antigravity_agent','Gemini']]){
    ctx.tools.register(defineTool({
      name:'agent_bridge_'+tool,
      description:'Send the current user-requested task to '+provider+' in this same workspace. Return the bound chat reply. Do not recursively delegate a bridge-owned assignment.',
      timeoutMs:1850000,
      parameters:{task:{type:'string',required:true},model:{type:'string'},mode:{type:'string'},tier:{type:'string'}},
      output:{schema:{type:'string'},render:(_a,v)=>[{type:'text',text:v}]},
      execute:async(args,exec)=>{
        const id=exec.agent?.session?.id??exec.agent?.id;
        const session=ctx.sessions.list().find(s=>s.id===id);
        if(!session?.header?.cwd)throw Error('Current DSH session/workspace is unavailable');
        const owned=ownedTask(id);
        if(owned?.execution_lane==='read_only_collection')throw Error('Delegation is unavailable in a read-only collection session');
        const cfg=JSON.parse(fs.readFileSync(registration,'utf8'));
        const upstream=new Client({name:'dsh-agent-bridge',version:'1'},{capabilities:{}});
        try{
          await upstream.connect(new StdioClientTransport({command:cfg.command,args:cfg.args,env:{...process.env,...cfg.env,BRIDGE_CLIENT:'DSH'},stderr:'ignore'}));
          const r=await upstream.callTool({name:tool,arguments:{...args,source_session_id:id,working_dir:session.header.cwd}},undefined,{timeout:1850000});
          const body=r.content.map(c=>c.text??'').join('\n');
          if(r.isError)throw Error(body);
          return body;
        }finally{await upstream.close();}
      }
    }));
  }
}
