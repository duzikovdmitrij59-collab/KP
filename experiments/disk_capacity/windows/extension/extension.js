'use strict';
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const {runProbes} = require('./runner');
const {performance} = require('perf_hooks');

function write(file, value) {
  fs.writeFileSync(file+'.tmp', JSON.stringify(value, null, 2));
  fs.renameSync(file+'.tmp',file);
}
function expected(phase, seq) {
  const head = `disk-capacity ${phase} ${seq}\n`;
  return head + '0123456789abcdef'.repeat(Math.ceil((256*1024-head.length)/16)).slice(0,256*1024-head.length);
}
function samePath(a,b) {return path.resolve(a).toLowerCase()===path.resolve(b).toLowerCase();}

function writeCompletion(config,result) {
  if(typeof result.outstanding_operation!=='boolean' || !Array.isArray(result.rows) || result.rows.length!==12 ||
      !result.rows.every((row,index)=>row.seq===index+1 && typeof row.available==='boolean') ||
      result.planned_duration_ms!==60000 || result.deadline_ms!==2000) {
    throw new Error('The scheduler returned an incomplete measurement record');
  }
  const done={protocol:config.protocol,phase_id:config.phase_id,outcomes:result.rows,
    outstanding_operation:result.outstanding_operation,at_utc:new Date().toISOString()};
  write(path.join(config.evidence,'done.json'),done);
  return done;
}

async function retryFileLock(action,context,stage) {
  for(;;) {
    try {return await action();}
    catch(error) {
      const code=error && error.code;
      if(code!=='EBUSY' && code!=='EAGAIN') throw error;
      if(context.firstLockAt===null) context.firstLockAt=context.now();
      const until=Math.min(context.deadlineAt,context.firstLockAt+400);
      const remaining=until-context.now();
      if(remaining<=0 || context.events.length>=16) throw error;
      const delay=Math.min(25,remaining);
      context.events.push({stage,code,at_ms:context.now()-context.begin,delay_ms:delay});
      await context.wait(delay);
    }
  }
}

async function operation(vscode, config, seq, timing={},io=fs) {
  const now=timing.now || (()=>performance.now());
  const begin=now();
  const context={begin,now,deadlineAt:timing.deadlineAt===undefined ? begin+2000 : timing.deadlineAt,
    firstLockAt:null,events:[],wait:timing.wait || (ms=>new Promise(resolve=>setTimeout(resolve,ms)))};
  let stage='open_document';
  const file=path.join(config.project, (typeof seq==='number' ? 'probe'+seq : seq)+'.txt');
  const value=expected(config.phase_id,seq);
  try {
  const document=await retryFileLock(()=>vscode.workspace.openTextDocument(vscode.Uri.file(file)),context,stage);
  stage='show_document';
  const editor=await vscode.window.showTextDocument(document,{preview:false,preserveFocus:false});
  if (!vscode.window.activeTextEditor || !samePath(editor.document.uri.fsPath,file) || !samePath(vscode.window.activeTextEditor.document.uri.fsPath,file)) {
    throw new Error('The active editor does not own this test document');
  }
  stage='edit_document';
  const edited=await editor.edit(builder=>{
    builder.setEndOfLine(vscode.EndOfLine.LF);
    builder.replace(new vscode.Range(document.positionAt(0),document.positionAt(document.getText().length)),value);
  });
  if (!edited) throw new Error('VS Code rejected the edit');
  stage='save_document';
  const saved=await document.save();
  if (!saved) throw new Error('VS Code could not save the test file');
  stage='flush_readback';
  const actual=await retryFileLock(()=>{
    const descriptor=io.openSync(file,'r+');
    try {io.fsyncSync(descriptor);return io.readFileSync(descriptor);}
    finally {io.closeSync(descriptor);}
  },context,stage);
  stage='verify_content';
  const hash=crypto.createHash('sha256').update(value,'utf8').digest('hex');
  if (actual.length!==256*1024 || crypto.createHash('sha256').update(actual).digest('hex')!==hash || document.isDirty) {
    throw new Error('Saved bytes differ from the expected document');
  }
  const result={verified:true,bytes:actual.length,sha256:hash,operation_ms:now()-begin,
    lock_retries:context.events.length,lock_retry_events:context.events};
  if(config.evidence) {
    try {fs.appendFileSync(path.join(config.evidence,'operations.jsonl'),JSON.stringify({seq,stage:'verified',...result})+'\n');}
    catch(error) {result.diagnostic_error={code:error.code||null,message:String(error.message||error)};}
  }
  return result;
  } catch(error) {
    const detail={seq,stage,error:String(error.message||error),code:error.code||null,
      stack:String(error.stack||error),operation_ms:now()-begin,lock_retries:context.events.length,lock_retry_events:context.events};
    if(config.evidence) {
      try {fs.appendFileSync(path.join(config.evidence,'operations.jsonl'),JSON.stringify(detail)+'\n');} catch(_){}
    }
    const reported=new Error(stage+': '+detail.error);
    reported.code=detail.code;
    throw reported;
  }
}

async function session(vscode,configFile) {
  const config=JSON.parse(fs.readFileSync(configFile,'utf8'));
  if(config.protocol!=='cw-disk-capacity-v1' || !/^[a-z0-9_]{8,100}$/.test(config.phase_id) || !/^[R-Z]:\\/.test(config.project)) {
    throw new Error('Unexpected disk probe configuration');
  }
  await operation(vscode,config,'warmup1');
  await operation(vscode,config,'warmup2');
  write(path.join(config.evidence,'prepared.json'),{phase_id:config.phase_id,warmups:2,payload_bytes:256*1024,
    editor_version:vscode.version,at_utc:new Date().toISOString(),project:config.project});
  const limit=performance.now()+600000;
  while(!fs.existsSync(path.join(config.evidence,'go.json'))) {
    if(performance.now()>limit) throw new Error('Timed out before disk load was prepared');
    await new Promise(resolve=>setTimeout(resolve,200));
  }
  const go=JSON.parse(fs.readFileSync(path.join(config.evidence,'go.json'),'utf8'));
  if(go.phase_id!==config.phase_id) throw new Error('Wrong measurement release');
  const result=await runProbes({count:12,periodMs:5000,deadlineMs:2000,leadMs:1000,
    action:(seq,timing)=>operation(vscode,config,seq,timing), onRecord:r=>{
      fs.appendFileSync(path.join(config.evidence,'events.jsonl'),JSON.stringify(r)+'\n');
    }});
  writeCompletion(config,result);
}

function activate(context) {
  const file=process.env.CW_DISK_CONFIG;
  if(!file || !fs.existsSync(file)) return;
  const vscode=require('vscode');
  session(vscode,file).catch(error=>{
    try {const c=JSON.parse(fs.readFileSync(file,'utf8'));write(path.join(c.evidence,'fatal.json'),{error:String(error.stack||error)});} catch(_){}
  });
}
module.exports={activate,deactivate(){},operation,expected,samePath,writeCompletion,retryFileLock};
