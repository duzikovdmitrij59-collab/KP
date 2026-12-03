'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { runProbes } = require('../extension/runner');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

test('all scheduled successful probes are retained', async () => {
  const recorded=[];
  const result=await runProbes({count:4,periodMs:80,deadlineMs:60,leadMs:10,
    action:async () => ({save:1}),onRecord:r=>recorded.push(r)});
  assert.equal(recorded.length,4);
  assert.deepEqual(recorded.map(r=>r.seq),[1,2,3,4]);
  assert.ok(recorded.every(r=>r.available));
  assert.equal(result.outstanding_operation,false);
});

test('a permanently hung action does not remove subsequent slots or create overlaps', async () => {
  const rows=[];let calls=0;
  const result=await runProbes({count:4,periodMs:80,deadlineMs:40,leadMs:10,
    action:()=>{calls++;return new Promise(()=>{});},onRecord:r=>rows.push(r)});
  assert.equal(calls,1);
  assert.equal(rows.length,4);
  assert.equal(rows[0].status,'timeout');
  assert.ok(rows.slice(1).every(r=>r.status==='previous_operation_pending'));
  assert.ok(rows.every(r=>!r.available));
  assert.equal(result.outstanding_operation,true);
});

test('a late completion is not reclassified as a success and later probes may resume', async () => {
  const rows=[];let calls=0;let active=0;let maxActive=0;
  await runProbes({count:5,periodMs:80,deadlineMs:40,leadMs:10,
    action:async()=>{calls++;active++;maxActive=Math.max(maxActive,active);
      if(calls===1)await delay(180);active--;return {};},onRecord:r=>rows.push(r)});
  assert.equal(rows[0].status,'timeout');
  assert.equal(rows[1].status,'previous_operation_pending');
  assert.equal(rows[2].status,'previous_operation_pending');
  assert.ok(rows[3].available && rows[4].available);
  assert.equal(maxActive,1);
});

test('operation errors remain in the denominator', async () => {
  const rows=[];
  await runProbes({count:3,periodMs:80,deadlineMs:40,leadMs:10,
    action:async()=>{throw new Error('save failed');},onRecord:r=>rows.push(r)});
  assert.equal(rows.length,3);
  assert.ok(rows.every(r=>r.status==='operation_error' && !r.available));
});

test('scheduler delay includes skipped deadlines in the planned probe count', async () => {
  let clock=0;let first=true;let calls=0;const rows=[];
  await runProbes({count:4,periodMs:100,deadlineMs:40,leadMs:0,
    now:()=>clock,wait:async ms=>{clock+=ms;if(first){clock+=250;first=false;}},
    action:async()=>{calls++;return {};},onRecord:r=>rows.push(r)});
  assert.deepEqual(rows.slice(0,3).map(r=>r.status),['missed_deadline','missed_deadline','missed_deadline']);
  assert.equal(rows.length,4);assert.equal(calls,1);assert.equal(rows[3].available,true);
});
