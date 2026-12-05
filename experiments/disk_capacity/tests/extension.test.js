'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const os=require('node:os');
const path=require('node:path');
const {operation,expected,writeCompletion,retryFileLock}=require('../windows/extension/extension');
const {runProbes}=require('../windows/extension/runner');

function editor(options={}) {
  const vscode={EndOfLine:{LF:1},Range:class {},Uri:{file:p=>({fsPath:p})},window:{activeTextEditor:null},workspace:{}};
  vscode.workspace.openTextDocument=async uri=>{
    const doc={uri,text:fs.readFileSync(uri.fsPath,'utf8'),isDirty:false,positionAt:n=>n,
      getText(){return this.text;},async save(){
        if(options.onSave) options.onSave();
        if(options.full){const e=new Error('fixture: disk full');e.code='ENOSPC';throw e;}
        fs.writeFileSync(uri.fsPath,options.corrupt?'wrong bytes':this.text);
        this.isDirty=false;return true;
      }};
    return doc;
  };
  vscode.window.showTextDocument=async doc=>{
    const item={document:doc,edit:async callback=>{
      let lf=false;
      callback({setEndOfLine:value=>{assert.equal(value,1);lf=true;},replace:(_,value)=>{doc.text=value;doc.isDirty=true;}});
      assert.equal(lf,true);return true;
    }};
    vscode.window.activeTextEditor=options.foreign?{document:{uri:{fsPath:'unrelated'}}}:item;
    return item;
  };
  return vscode;
}

test('the real write/read path verifies 256 KiB and a unique content hash',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-operation-fixture-'));
  try{
    fs.writeFileSync(path.join(dir,'probe1.txt'),'');
    const result=await operation(editor(),{project:dir,phase_id:'fixture_12345'},1);
    assert.equal(result.verified,true);assert.equal(result.bytes,256*1024);assert.match(result.sha256,/^[a-f0-9]{64}$/);
    assert.equal(fs.readFileSync(path.join(dir,'probe1.txt'),'utf8'),expected('fixture_12345',1));
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('a short verifier EBUSY is retried once inside the original scheduled two seconds',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-ebusy-fixture-'));let clock=0,opens=0,saves=0;
  try{
    fs.writeFileSync(path.join(dir,'probe1.txt'),'');
    const io=Object.create(fs);
    io.openSync=(...args)=>{if(++opens===1){const e=new Error('EBUSY: resource busy or locked, open');e.code='EBUSY';throw e;}return fs.openSync(...args);};
    const wait=async ms=>{clock+=ms;};
    const result=await runProbes({count:1,periodMs:5000,deadlineMs:2000,leadMs:0,now:()=>clock,wait,
      action:(seq,timing)=>operation(editor({onSave:()=>saves++}),{project:dir,phase_id:'fixture_ebusy'},seq,{...timing,wait},io),onRecord:()=>{}});
    assert.equal(result.rows[0].available,true);assert.equal(result.rows[0].latency_ms,25);
    assert.equal(result.rows[0].stages_ms.lock_retries,1);assert.equal(opens,2);assert.equal(saves,1);
    assert.equal(fs.readFileSync(path.join(dir,'probe1.txt'),'utf8'),expected('fixture_ebusy',1));
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('a persistent EBUSY remains a failed operation with bounded retries and one save',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-busy-failure-fixture-'));let clock=0,opens=0,saves=0;
  try{
    fs.writeFileSync(path.join(dir,'probe1.txt'),'');
    const io=Object.create(fs);
    io.openSync=()=>{opens++;const e=new Error('EBUSY: fixture persistent lock');e.code='EBUSY';throw e;};
    const wait=async ms=>{clock+=ms;};
    const result=await runProbes({count:1,periodMs:5000,deadlineMs:2000,leadMs:0,now:()=>clock,wait,
      action:(seq,timing)=>operation(editor({onSave:()=>saves++}),{project:dir,phase_id:'fixture_locked',evidence:dir},seq,{...timing,wait},io),onRecord:()=>{}});
    assert.equal(result.rows[0].available,false);assert.equal(result.rows[0].status,'operation_error');
    assert.equal(result.rows[0].latency_ms,400);assert.equal(opens,17);assert.equal(saves,1);
    const trace=JSON.parse(fs.readFileSync(path.join(dir,'operations.jsonl'),'utf8'));
    assert.equal(trace.stage,'flush_readback');assert.equal(trace.code,'EBUSY');assert.equal(trace.lock_retries,16);
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('lock retries stop at the scheduled deadline and never extend it after a slow save',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-deadline-fixture-'));let clock=0,opens=0;
  try{
    fs.writeFileSync(path.join(dir,'probe1.txt'),'');
    const io=Object.create(fs);
    io.openSync=()=>{opens++;const e=new Error('fixture lock');e.code='EBUSY';throw e;};
    const wait=async ms=>{clock+=ms;};
    const result=await runProbes({count:1,periodMs:5000,deadlineMs:2000,leadMs:0,now:()=>clock,wait,
      action:(seq,timing)=>operation(editor({onSave:()=>{clock=1950;}}),{project:dir,phase_id:'fixture_deadline'},seq,{...timing,wait},io),onRecord:()=>{}});
    assert.equal(result.rows[0].available,false);assert.equal(result.rows[0].latency_ms,2000);assert.equal(opens,3);
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('disk-full and permission errors are not retried or converted into successes',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-io-error-fixture-'));
  try{
    for(const code of ['ENOSPC','EACCES','EPERM','EIO']){
      fs.writeFileSync(path.join(dir,'probe1.txt'),'');let attempts=0,waits=0;
      const io=Object.create(fs);
      io.openSync=()=>{attempts++;const e=new Error('fixture '+code);e.code=code;throw e;};
      await assert.rejects(operation(editor(),{project:dir,phase_id:'fixture_ioerror'},1,
        {now:()=>0,deadlineAt:2000,wait:async()=>waits++},io),error=>error.code===code);
      assert.equal(attempts,1);assert.equal(waits,0);
    }
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('every opened verifier handle is closed when flush or readback hits a transient lock',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-handle-fixture-'));let clock=0,flushes=0,reads=0;
  const handles=new Set();
  try{
    fs.writeFileSync(path.join(dir,'probe1.txt'),'');const io=Object.create(fs);
    io.openSync=(...args)=>{const fd=fs.openSync(...args);handles.add(fd);return fd;};
    io.closeSync=fd=>{fs.closeSync(fd);handles.delete(fd);};
    io.fsyncSync=fd=>{if(++flushes===1){const e=new Error('fixture flush lock');e.code='EBUSY';throw e;}return fs.fsyncSync(fd);};
    io.readFileSync=fd=>{if(++reads===1){const e=new Error('fixture read lock');e.code='EBUSY';throw e;}return fs.readFileSync(fd);};
    const result=await operation(editor(),{project:dir,phase_id:'fixture_handles'},1,{now:()=>clock,deadlineAt:2000,wait:async ms=>{clock+=ms;}},io);
    assert.equal(result.verified,true);assert.equal(result.lock_retries,2);assert.equal(handles.size,0);
    assert.equal(flushes,3);assert.equal(reads,2);
  }finally{for(const fd of handles)fs.closeSync(fd);fs.rmSync(dir,{recursive:true,force:true});}
});

test('a retry at document open is bounded by the same budget as verification',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-document-lock-fixture-'));let clock=0,opens=0;
  try{
    fs.writeFileSync(path.join(dir,'probe1.txt'),'');const vscode=editor();
    const original=vscode.workspace.openTextDocument;
    vscode.workspace.openTextDocument=async(...args)=>{if(++opens===1){const e=new Error('fixture document lock');e.code='EBUSY';throw e;}return original(...args);};
    const result=await operation(vscode,{project:dir,phase_id:'fixture_document'},1,{now:()=>clock,deadlineAt:2000,wait:async ms=>{clock+=ms;}});
    assert.equal(result.verified,true);assert.equal(result.lock_retry_events[0].stage,'open_document');assert.equal(result.operation_ms,25);
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('save failure, content corruption and a foreign editor cannot produce a success',async()=>{
  for(const options of[{full:true},{corrupt:true},{foreign:true}]){
    const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-failure-fixture-'));
    try{
      fs.writeFileSync(path.join(dir,'probe1.txt'),'');
      await assert.rejects(operation(editor(options),{project:dir,phase_id:'fixture_12345'},1));
    }finally{fs.rmSync(dir,{recursive:true,force:true});}
  }
});

test('the actual scheduler result survives JSON serialization with its boolean pending flag',async()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-completion-fixture-'));let clock=0;
  try{
    const result=await runProbes({count:12,periodMs:5000,deadlineMs:2000,now:()=>clock,
      wait:async ms=>{clock+=ms;},action:async()=>({verified:true}),onRecord:()=>{}});
    writeCompletion({protocol:'cw-disk-capacity-v1',phase_id:'fixture_completion',evidence:dir},result);
    const saved=JSON.parse(fs.readFileSync(path.join(dir,'done.json'),'utf8'));
    assert.equal(saved.outstanding_operation,false);
    assert.equal(saved.outcomes.length,12);
    assert.deepEqual(saved.outcomes,result.rows);
    assert.equal(fs.existsSync(path.join(dir,'done.json.tmp')),false);
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});

test('missing pending flag, a string flag or an incomplete scheduler result is rejected',()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'disk-invalid-completion-fixture-'));
  const good={rows:Array.from({length:12},(_,i)=>({seq:i+1,available:false})),outstanding_operation:true,planned_duration_ms:60000,deadline_ms:2000};
  try{
    for(const result of [{...good,outstanding_operation:undefined,outstanding:false},
        {...good,outstanding_operation:'false'},{...good,rows:good.rows.slice(1)},
        {...good,planned_duration_ms:15}]){
      assert.throws(()=>writeCompletion({protocol:'cw-disk-capacity-v1',phase_id:'fixture_completion',evidence:dir},result),/incomplete measurement/);
      assert.equal(fs.existsSync(path.join(dir,'done.json')),false);
    }
  }finally{fs.rmSync(dir,{recursive:true,force:true});}
});
