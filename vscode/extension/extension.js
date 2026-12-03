'use strict';

const fs = require('fs');
const path = require('path');
const { performance } = require('perf_hooks');
const { runProbes } = require('./runner');

function writeJson(file, value) {
  const temporary = file + '.tmp';
  fs.writeFileSync(temporary, JSON.stringify(value, null, 2));
  fs.renameSync(temporary, file);
}

async function runSession(vscode, workspace) {
  const config = JSON.parse(fs.readFileSync(path.join(workspace, 'control-run.json'), 'utf8'));
  if (config.protocol !== 'vscode-open-edit-save-v1' || config.condition !== 'baseline') {
    throw new Error('Unsupported measurement configuration');
  }
  if (!Number.isInteger(config.probes) || config.probes < 1 || config.probes > 200 ||
      config.period_ms < 1000 || config.deadline_ms < 100 || config.deadline_ms >= config.period_ms) {
    throw new Error('Invalid probe timing');
  }
  const results = path.join(workspace, 'evidence');
  fs.mkdirSync(results, { recursive: true });
  const eventsPath = path.join(results, 'events.jsonl');
  if (fs.existsSync(eventsPath)) throw new Error('This run already contains outcomes; create a new run');
  const control = path.join(workspace, 'control.txt');
  const suffix = '\n' + 'Fixed coursework control document.\n'.repeat(1024);
  fs.writeFileSync(control, 'Initial marker' + suffix, 'utf8');
  const output = vscode.window.createOutputChannel('Course Availability Probe');
  const action = async seq => {
    const stages = {};
    let last = performance.now();
    const mark = name => { const at = performance.now(); stages[name] = at - last; last = at; };
    const document = await vscode.workspace.openTextDocument(vscode.Uri.file(control));
    mark('open');
    const editor = await vscode.window.showTextDocument(document, { preview: false, preserveFocus: false });
    mark('show');
    const active = vscode.window.activeTextEditor;
    const normalize = value => process.platform === 'win32' ? path.normalize(value).toLowerCase() : path.normalize(value);
    if (!active || normalize(active.document.uri.fsPath) !== normalize(control)) {
      throw new Error('Control document is not the active editor');
    }
    const marker = `Probe ${config.run_id} sequence ${seq}`;
    const edited = await editor.edit(builder => builder.replace(document.lineAt(0).range, marker));
    mark('edit');
    if (!edited) throw new Error('VS Code rejected the edit');
    if (!await document.save()) throw new Error('VS Code did not confirm the save');
    mark('save');
    const saved = await fs.promises.readFile(control, 'utf8');
    if (saved !== marker + suffix || document.isDirty) throw new Error('Saved document does not match the probe');
    mark('verify');
    return stages;
  };
  await action('warmup-1');
  await action('warmup-2');
  const leadMs = 1000;
  writeJson(path.join(results, 'ready.json'), {
    protocol: config.protocol, run_id: config.run_id, condition: config.condition,
    editor_version: vscode.version, extension_host_arch: process.arch,
    node_version: process.versions.node, ready_at_utc: new Date().toISOString(),
    measurement_start_utc: new Date(Date.now() + leadMs).toISOString(),
    probes: config.probes, period_ms: config.period_ms, deadline_ms: config.deadline_ms,
    measurement_window_ms: config.probes * config.period_ms,
    warmup_operations: 2, profile: 'isolated clean development profile'
  });
  output.appendLine('Measuring open / show / edit / save. Leave this test window idle.');
  const result = await runProbes({ count: config.probes, periodMs: config.period_ms,
    deadlineMs: config.deadline_ms, leadMs, action,
    onRecord: row => {
      fs.appendFileSync(eventsPath, JSON.stringify(row) + '\n', 'utf8');
      output.appendLine(`${row.seq}/${config.probes}: ${row.status}`);
    }
  });
  writeJson(path.join(results, 'done.json'), {
    run_id: config.run_id, finished_at_utc: new Date().toISOString(),
    recorded_probes: result.rows.length, outstanding_operation: result.outstanding_operation
  });
  output.appendLine('Finished. Results are collected by the PowerShell window.');
  return result;
}

function activate(context) {
  const vscode = require('vscode');
  const workspace = vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders[0];
  if (!workspace || !fs.existsSync(path.join(workspace.uri.fsPath, 'control-run.json'))) return;
  runSession(vscode, workspace.uri.fsPath).catch(error => {
    const evidence = path.join(workspace.uri.fsPath, 'evidence');
    fs.mkdirSync(evidence, { recursive: true });
    writeJson(path.join(evidence, 'fatal.json'), { at_utc: new Date().toISOString(), error: String(error.stack || error) });
    vscode.window.showErrorMessage('Availability probe stopped. See the PowerShell window.');
  });
}

module.exports = { activate, runSession };
