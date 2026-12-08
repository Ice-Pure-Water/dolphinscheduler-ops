import { readFile } from 'node:fs/promises';
import { setTimeout as sleep } from 'node:timers/promises';

export function requireId(value, option) {
  if (typeof value !== 'string' || !/^[1-9]\d{0,18}$/.test(value)) {
    throw new Error(option + ' requires a positive numeric identifier');
  }
  return value;
}

export function boundedInt(value, option, min, max, fallback) {
  if (value === undefined) return fallback;
  if (!/^\d+$/.test(value) || Number(value) < min || Number(value) > max) {
    throw new Error(option + ' must be an integer between ' + min + ' and ' + max);
  }
  return Number(value);
}

async function resultCheck(file) {
  if (!file) return null;
  const spec = JSON.parse(await readFile(file, 'utf8'));
  if (!spec || Object.keys(spec).some(key => !['taskCode', 'output', 'equals'].includes(key)) ||
      typeof spec.output !== 'string' || !/^[a-zA-Z_][a-zA-Z0-9_]{0,127}$/.test(spec.output) ||
      typeof spec.equals !== 'string') {
    throw new Error('Expected a result check with taskCode, output and string equals');
  }
  requireId(spec.taskCode, 'result check taskCode');
  return spec;
}

async function checkResult(id, spec, api) {
  const tasks = await api.readInstanceTasks(id);
  const matches = tasks.filter(task => String(task.taskCode) === spec.taskCode && task.state === 'SUCCESS');
  if (matches.length !== 1) return {status: 'failed', reason: 'Expected exactly one successful task'};
  let pool = matches[0].varPool;
  if (typeof pool === 'string') {
    try { pool = JSON.parse(pool); } catch { pool = null; }
  }
  const values = Array.isArray(pool) ? pool.filter(row => row?.prop === spec.output) : [];
  return values.length === 1 && String(values[0].value) === spec.equals
    ? {status: 'passed', evidence: 'DS task output', taskCode: spec.taskCode, output: spec.output}
    : {status: 'failed', reason: 'Task output absent, ambiguous or mismatched'};
}

export async function waitRun(opts, api) {
  const expected = opts.id ? 1 : boundedInt(opts['expected-count'], '--expected-count', 1, 100, null);
  const timeout = boundedInt(opts['wait-seconds'], '--wait-seconds', 0, 1800, 60);
  const interval = boundedInt(opts['poll-seconds'], '--poll-seconds', 1, 60, 3);
  if (Boolean(opts.id) === Boolean(opts.trigger)) throw new Error('Specify exactly one of --id and --trigger');
  if (expected === null) throw new Error('--trigger requires --expected-count');
  const check = await resultCheck(opts['result-check']);
  const deadline = Date.now() + timeout * 1000;
  let runs = [];
  for (;;) {
    const rows = opts.id ? [await api.readInstance(opts.id)] : await api.readTrigger(opts.trigger);
    if (rows.length > expected) throw new Error('Trigger returned more instances than expected');
    runs = rows.map(row => ({id: row.id, state: row.state, scheduleTime: row.scheduleTime}));
    if (rows.length === expected && rows.every(api.isFinished)) {
      const success = rows.every(row => row.state === 'SUCCESS');
      const businessChecks = check && success
        ? await Promise.all(rows.map(row => checkResult(String(row.id), check, api)))
        : [];
      const failedCheck = businessChecks.some(row => row.status !== 'passed');
      console.log(JSON.stringify({status: success && !failedCheck ? 'success' : 'failed',
        runs, business: check && success ? (failedCheck ? 'failed' : 'passed') : 'not-verified',
        businessChecks}, null, 2));
      process.exitCode = success && !failedCheck ? 0 : 1;
      return;
    }
    const remaining = deadline - Date.now();
    if (remaining <= 0) {
      console.log(JSON.stringify({status: 'pending', runs, expected, business: 'not-verified'}, null, 2));
      process.exitCode = 2;
      return;
    }
    await sleep(Math.min(interval * 1000, remaining));
  }
}
