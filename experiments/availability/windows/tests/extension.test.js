'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const os=require('node:os');
const path=require('node:path');
const {runSession}=require('../extension/extension');

const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));

async function waitForFile(file) {
  const until=Date.now()+3000;
  while(!fs.existsSync(file)) {if(Date.now()>until)throw new Error('test fixture timed out');await delay(10);}
}

function fakeEditor() {
  let doc;
  const vscode={version:'fake-api-test-only',Uri:{file:p=>({fsPath:p})},
    workspace:{openTextDocument:async uri=>{
      if(!doc)doc={uri,isDirty:false,text:fs.readFileSync(uri.fsPath,'utf8'),lineAt:()=>({range:{}}),
        save:async()=>{fs.writeFileSync(doc.uri.fsPath,doc.text);doc.isDirty=false;return true;}};
      return doc;
    }},window:{activeTextEditor:null,createOutputChannel:()=>({appendLine:()=>{}}),
      showTextDocument:async document=>{
        const editor={document,edit:async callback=>{callback({replace:(_,marker)=>{
          doc.text=marker+doc.text.slice(doc.text.indexOf('\n'));doc.isDirty=true;
        }});return true;}};
        vscode.window.activeTextEditor=editor;return editor;
      }}};
  return vscode;
}

test('preparation verifies two warmups but no measured operation runs before load release',async()=>{
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),'vscode-gated-check-'));
  const id='fixture-gated-not-user-data';
  fs.writeFileSync(path.join(folder,'control-run.json'),JSON.stringify({protocol:'vscode-open-edit-save-v2',
    condition:'without_pattern',run_id:id,probes:1,period_ms:1000,deadline_ms:800,wait_for_go:true}));
  try{
    const pending=runSession(fakeEditor(),folder);
    await waitForFile(path.join(folder,'evidence/prepared.json'));
    await delay(50);
    assert.equal(JSON.parse(fs.readFileSync(path.join(folder,'evidence/prepared.json'))).warmup_operations,2);
    assert.equal(fs.existsSync(path.join(folder,'evidence/events.jsonl')),false);
    fs.writeFileSync(path.join(folder,'go.json'),JSON.stringify({run_id:id,condition:'without_pattern',go_at_utc:new Date().toISOString()}));
    const result=await pending;
    assert.equal(result.rows.length,1);
    assert.equal(result.rows[0].available,true);
  }finally{fs.rmSync(folder,{recursive:true,force:true});}
});

test('an unrelated load-release file cannot start the scheduled probes',async()=>{
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),'vscode-wrong-go-'));
  fs.writeFileSync(path.join(folder,'control-run.json'),JSON.stringify({protocol:'vscode-open-edit-save-v2',
    condition:'protected',run_id:'fixture-wrong-go',probes:1,period_ms:1000,deadline_ms:800,wait_for_go:true}));
  fs.writeFileSync(path.join(folder,'go.json'),JSON.stringify({run_id:'another-session',condition:'protected'}));
  try{
    await assert.rejects(runSession(fakeEditor(),folder),/identity mismatch/);
    assert.equal(fs.existsSync(path.join(folder,'evidence/events.jsonl')),false);
  }finally{fs.rmSync(folder,{recursive:true,force:true});}
});

test('a late reaction to the external start retains expired slots as missed deadlines',async()=>{
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),'vscode-late-go-'));
  const id='fixture-late-go';
  fs.writeFileSync(path.join(folder,'control-run.json'),JSON.stringify({protocol:'vscode-open-edit-save-v2',
    condition:'protected',run_id:id,probes:2,period_ms:1000,deadline_ms:800,wait_for_go:true}));
  fs.writeFileSync(path.join(folder,'go.json'),JSON.stringify({run_id:id,condition:'protected',
    go_at_utc:new Date(Date.now()-4000).toISOString()}));
  try{
    const result=await runSession(fakeEditor(),folder);
    assert.equal(result.rows.length,2);
    assert.ok(result.rows.every(row=>row.status==='missed_deadline' && !row.available));
  }finally{fs.rmSync(folder,{recursive:true,force:true});}
});

test('open/edit/save probe validates real saved content and produces complete evidence',async()=>{
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),'vscode-probe-check-'));
  fs.writeFileSync(path.join(folder,'control-run.json'),JSON.stringify({protocol:'vscode-open-edit-save-v2',
    condition:'without_pattern',run_id:'test-local-not-user-measurement',probes:2,period_ms:1000,deadline_ms:800}));
  let doc;let calls=0;
  const vscode={version:'fake-api-test-only',Uri:{file:p=>({fsPath:p})},
    workspace:{openTextDocument:async uri=>{
      if(!doc)doc={uri,isDirty:false,text:fs.readFileSync(uri.fsPath,'utf8'),lineAt:()=>({range:{}}),
        save:async()=>{fs.writeFileSync(doc.uri.fsPath,doc.text);doc.isDirty=false;return true;}};
      return doc;
    }},window:{activeTextEditor:null,createOutputChannel:()=>({appendLine:()=>{}}),
      showTextDocument:async document=>{
        const editor={document,edit:async callback=>{calls++;callback({replace:(_,marker)=>{
          doc.text=marker+doc.text.slice(doc.text.indexOf('\n'));doc.isDirty=true;
        }});return true;}};
        vscode.window.activeTextEditor=editor;return editor;
      }}};
  try{
    const result=await runSession(vscode,folder);
    assert.equal(calls,4); // two warmups and two scheduled probes
    assert.ok(result.rows.every(row=>row.available));
    const events=fs.readFileSync(path.join(folder,'evidence/events.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
    assert.equal(events.length,2);
    assert.ok(fs.readFileSync(path.join(folder,'control.txt'),'utf8').startsWith('Probe test-local-not-user-measurement sequence 2\n'));
    assert.equal(JSON.parse(fs.readFileSync(path.join(folder,'evidence/done.json'))).recorded_probes,2);
  }finally{fs.rmSync(folder,{recursive:true,force:true});}
});

