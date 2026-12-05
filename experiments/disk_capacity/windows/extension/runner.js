'use strict';

const { performance } = require('perf_hooks');

const sleep = ms => new Promise(resolve => setTimeout(resolve, Math.max(0, ms)));

// Every planned slot yields one outcome. A timed-out operation is not repeated
// while its original invocation is still in flight.
async function runProbes({ count, periodMs, deadlineMs, leadMs = 1000, action,
                            onRecord, now = () => performance.now(), wait = sleep }) {
  const origin = now() + leadMs;
  let pending = null;
  const rows = [];
  for (let seq = 1; seq <= count; seq++) {
    const planned = origin + (seq - 1) * periodMs;
    await wait(Math.max(0, planned - now()));
    const started = now();
    const base = { seq, planned_offset_ms: (seq - 1) * periodMs,
                   start_delay_ms: Math.max(0, started - planned),
                   observed_at_utc: new Date().toISOString() };
    let row;
    if (started >= planned + deadlineMs) {
      row = { ...base, status: 'missed_deadline', available: false,
              latency_ms: null, operation_ms: null };
    } else if (pending) {
      row = { ...base, status: 'previous_operation_pending', available: false,
              latency_ms: null, operation_ms: null };
    } else {
      const token = {};
      pending = token;
      const attempt = Promise.resolve().then(() => action(seq, {deadlineAt: planned + deadlineMs, now})).then(
        value => ({ kind: 'finished', at: now(), value }),
        error => ({ kind: 'error', at: now(), error: String(error.message || error) })
      ).then(result => { if (pending === token) pending = null; return result; });
      let timeout;
      const expired = new Promise(resolve => {
        timeout = setTimeout(() => resolve({ kind: 'timeout' }),
                             Math.max(0, planned + deadlineMs - now()));
      });
      const outcome = await Promise.race([attempt, expired]);
      clearTimeout(timeout);
      if (outcome.kind === 'timeout') {
        row = { ...base, status: 'timeout', available: false,
                latency_ms: null, operation_ms: null };
      } else {
        const latency = outcome.at - planned;
        const status = outcome.kind === 'error' ? 'operation_error' :
                       latency <= deadlineMs ? 'ok' : 'late_completion';
        row = { ...base, status, available: status === 'ok',
                latency_ms: latency, operation_ms: outcome.at - started,
                stages_ms: outcome.value || null, error: outcome.error || null };
      }
    }
    rows.push(row);
    onRecord(row);
  }
  await wait(Math.max(0, origin + count * periodMs - now()));
  return { rows, outstanding_operation: pending !== null,
           planned_duration_ms: count * periodMs, deadline_ms: deadlineMs };
}

module.exports = { runProbes };
