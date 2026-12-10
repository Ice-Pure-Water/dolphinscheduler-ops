// DolphinScheduler 3.2.0 execution commands. Mutations require --apply true.
import { requireId } from './ds_tracking.mjs';
export function shouldApply(opts, plan) {
  if (!['true', 'false', undefined].includes(opts.apply)) throw new Error('--apply must be true or false');
  if (opts.apply === 'true') return true;
  console.log(JSON.stringify({dryRun: true, ...plan}, null, 2));
  return false;
}

function timestamp(value) {
  if (!/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value ?? '')) {
    throw new Error('Dates require yyyy-MM-dd HH:mm:ss');
  }
  const text = value.replace(' ', 'T');
  const date = new Date(text + 'Z');
  if (!Number.isFinite(+date) || date.toISOString().slice(0, 19) !== text) {
    throw new Error('Invalid calendar date');
  }
  return +date;
}

const actions = {
  pause: ['PAUSE', ['RUNNING_EXECUTION']],
  stop: ['STOP', ['RUNNING_EXECUTION', 'READY_PAUSE']],
  resume: ['RECOVER_SUSPENDED_PROCESS', ['PAUSE', 'STOP']],
  rerun: ['REPEAT_RUNNING', ['SUCCESS', 'FAILURE', 'STOP', 'PAUSE', 'BLOCK']],
  'retry-failed': ['START_FAILURE_TASK_PROCESS', ['FAILURE']],
};

export async function runLifecycle(command, opts, api) {
  const {project, code, readWorkflow, readInstances, readInstance, readTrigger, isFinished, request, assertOp} = api;
  const prefix = '/projects/' + project + '/executors/';
  if (command === 'instance-action') {
    const action = Object.hasOwn(actions, opts.action) ? actions[opts.action] : null;
    if (!action) throw new Error('Select pause, stop, resume, rerun, or retry-failed');
    assertOp('/projects/{projectCode}/executors/execute', 'post', 'execute_1');
    const before = await readInstance(opts.id);
    const [executeType, states] = action;
    if (!states.includes(before.state)) throw new Error('Action is incompatible with instance state: ' + before.state);
    const plan = {project, workflow: code, id: opts.id, action: opts.action, before: before.state};
    if (!shouldApply(opts, plan)) return;
    await request('POST', prefix + 'execute', {processInstanceId: opts.id, executeType}, true);
    try {
      const after = await readInstance(opts.id);
      console.log(JSON.stringify({accepted: true, after: after.state, ...plan}));
    } catch {
      throw new Error('DS accepted the action, but instance readback failed; inspect before retrying');
    }
    return;
  }

  assertOp('/projects/{projectCode}/executors/start-process-instance', 'post', 'startProcessInstance');
  assertOp('/projects/{projectCode}/process-instances/trigger', 'get', 'queryProcessInstancesByTriggerCode');
  const backfill = command === 'backfill';
  let scheduleTime = '';
  if (backfill) {
    const from = timestamp(opts.from);
    const to = timestamp(opts.to);
    if (to < from || to - from > 30 * 86400_000) throw new Error('Backfill window must be ordered and at most 30 days');
    scheduleTime = JSON.stringify({complementStartDate: opts.from, complementEndDate: opts.to});
  } else if (opts.from || opts.to) {
    throw new Error('Use backfill for an explicit date window');
  }
  const {definition: workflow} = await readWorkflow();
  if (workflow.releaseState !== 'ONLINE') throw new Error('Workflow must be ONLINE');
  const baseline = await readInstances();
  if (baseline.totalList.some(row => !isFinished(row))) throw new Error('Active instances exist; refusing start');
  const workerGroup = opts['worker-group'] ?? 'default';
  const tenantCode = opts.tenant ?? 'default';
  if (!workerGroup.trim() || !tenantCode.trim()) throw new Error('Worker group and tenant must be non-empty');
  const plan = {
    command, project, workflow: code, version: workflow.version, from: opts.from, to: opts.to,
    workerGroup, tenantCode, failureStrategy: 'END', warningType: 'NONE',
  };
  let startParams;
  if (opts['global-param']) {
    startParams = {};
    for (const assignment of Array.isArray(opts['global-param']) ? opts['global-param'] : [opts['global-param']]) {
      const separator = assignment.indexOf('=');
      if (separator < 1) throw new Error('--global-param must be name=value');
      startParams[assignment.slice(0, separator)] = assignment.slice(separator + 1);
    }
    plan.startParams = startParams;
  }
  if (!shouldApply(opts, plan)) return;
  const trigger = await request('POST', prefix + 'start-process-instance', {
    processDefinitionCode: code,
    scheduleTime,
    failureStrategy: 'END',
    warningType: 'NONE',
    processInstancePriority: 'MEDIUM',
    workerGroup,
    tenantCode,
    execType: backfill ? 'COMPLEMENT_DATA' : 'START_PROCESS',
    runMode: backfill ? 'RUN_MODE_SERIAL' : undefined,
    version: workflow.version,
    startParams: startParams ? JSON.stringify(startParams) : undefined,
  }, true, false, {}, true);
  let triggerCode;
  try {
    triggerCode = requireId(trigger, 'triggerCode returned by DS');
  } catch {
    throw new Error('DS accepted the request but did not return a usable trigger code; inspect before retrying');
  }
  try {
    const observed = await readTrigger(triggerCode);
    if (!backfill && observed.length > 1) throw new Error('Single start returned multiple instances');
    const instances = observed.map(({id, state, scheduleTime}) => ({id, state, scheduleTime}));
    console.log(JSON.stringify({accepted: true, triggerCode,
      instanceCorrelation: instances.length ? 'matched-by-trigger' : 'pending', instances, ...plan}));
  } catch {
    console.log(JSON.stringify({accepted: true, triggerCode, instanceCorrelation: 'readback-failed', ...plan}));
    process.exitCode = 2;
  }
}
