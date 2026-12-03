'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const os=require('node:os');
const path=require('node:path');
const {runSession}=require('../extension/extension');

test('open/edit/save probe validates real saved content and produces complete evidence',async()=>{
  const folder=fs.mkdtempSync(path.join(os.tmpdir(),'vscode-probe-check-'));
  fs.writeFileSync(path.join(folder,'control-run.json'),JSON.stringify({protocol:'vscode-open-edit-save-v1',
    condition:'baseline',run_id:'test-local-not-user-measurement',probes:2,period_ms:1000,deadline_ms:800}));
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

