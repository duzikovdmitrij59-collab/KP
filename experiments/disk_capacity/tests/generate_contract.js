'use strict';
const fs=require('node:fs');
const path=require('node:path');
const {runProbes}=require('../windows/extension/runner');
const {writeCompletion}=require('../windows/extension/extension');

async function main(root) {
  for(const mode of ['success','error','pending']) {
    const folder=path.join(root,mode);fs.mkdirSync(folder,{recursive:true});
    const events=[];let clock=0;
    const result=await runProbes({count:12,periodMs:5000,deadlineMs:2000,leadMs:1000,
      now:()=>clock,wait:async ms=>{clock+=ms;},onRecord:row=>events.push(row),
      action:async()=>{
        if(mode==='error') {const e=new Error('fixture: disk full');e.code='ENOSPC';throw e;}
        if(mode==='pending') return new Promise(()=>{});
        return {verified:true,bytes:256*1024};
      }});
    const done=writeCompletion({protocol:'cw-disk-capacity-v1',phase_id:'contract_'+mode,evidence:folder},result);
    if(done.outcomes.length!==events.length || done.outstanding_operation!==(mode==='pending')) throw new Error('Contract fixture lost scheduler evidence');
  }
}
main(process.argv[2]).catch(error=>{console.error(error);process.exitCode=1;});
