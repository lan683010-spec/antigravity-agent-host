/**
 * Antigravity Agent Host sidecar backend (Codex-Host style multi-agent visual monitor).
 *
 * Uses Antigravity's built-in `sidecar_sdk` to serve the live Aux Pane UI and
 * read/control `.agent-runs/` across all registered workspaces.
 */
import { execFile, spawn } from 'node:child_process';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SidecarApp, Response } from 'sidecar_sdk';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = resolve(__dirname, '..', '..');
const ROOTS_INDEX = join(PLUGIN_ROOT, 'runs_roots.json');
const DEFAULT_WS_RUNS = 'G:\\antigravity workspace\\.agent-runs';

function getKnownRunsRoots() {
  const seen = new Set();
  const out = [];
  const add = (p) => {
    if (!p || typeof p !== 'string') return;
    const norm = p.trim();
    const key = norm.toLowerCase();
    if (!seen.has(key) && existsSync(norm)) {
      seen.add(key);
      out.push(norm);
    }
  };
  add(DEFAULT_WS_RUNS);
  add(process.env.AGENTCTL_RUNS_DIR);
  add(join(PLUGIN_ROOT, '.agent-runs'));
  if (existsSync(ROOTS_INDEX)) {
    try {
      const arr = JSON.parse(readFileSync(ROOTS_INDEX, 'utf-8'));
      if (Array.isArray(arr)) arr.forEach(add);
    } catch {}
  }
  return out;
}

function listAllTasks(limit = 40) {
  const roots = getKnownRunsRoots();
  const seenIds = new Set();
  const tasks = [];
  for (const r of roots) {
    let entries = [];
    try {
      entries = readdirSync(r, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const ent of entries) {
      if (!ent.isDirectory()) continue;
      const metaPath = join(r, ent.name, 'meta.json');
      if (!existsSync(metaPath)) continue;
      try {
        const meta = JSON.parse(readFileSync(metaPath, 'utf-8'));
        if (meta && meta.task_id && !seenIds.has(meta.task_id)) {
          seenIds.add(meta.task_id);
          meta._root = r;
          tasks.push(meta);
        }
      } catch {}
    }
  }
  tasks.sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')));
  return tasks.slice(0, limit);
}

function findTaskDir(taskId) {
  if (!taskId || /[/\\]/.test(taskId)) return null;
  for (const r of getKnownRunsRoots()) {
    const dir = join(r, taskId);
    if (existsSync(join(dir, 'meta.json'))) return dir;
  }
  return null;
}

function readTaskDetail(taskId) {
  const dir = findTaskDir(taskId);
  if (!dir) return null;
  let meta = null;
  try {
    meta = JSON.parse(readFileSync(join(dir, 'meta.json'), 'utf-8'));
  } catch {
    return null;
  }
  const eventsPath = join(dir, 'events.jsonl');
  const events = [];
  if (existsSync(eventsPath)) {
    try {
      const lines = readFileSync(eventsPath, 'utf-8').split('\n');
      for (const line of lines.slice(-300)) {
        if (!line.trim()) continue;
        try {
          events.push(JSON.parse(line));
        } catch {}
      }
    } catch {}
  }
  const diffPath = join(dir, 'diff.patch');
  let diff = '';
  if (existsSync(diffPath)) {
    try {
      diff = readFileSync(diffPath, 'utf-8');
    } catch {}
  }
  const stderrPath = join(dir, 'stderr.log');
  let stderr = '';
  if (existsSync(stderrPath)) {
    try {
      stderr = readFileSync(stderrPath, 'utf-8').slice(-4000);
    } catch {}
  }
  return { meta, events, diff, stderr };
}

let cachedHealth = { at: 0, data: [] };
function getHealthStatus(force = false) {
  const now = Date.now();
  if (!force && cachedHealth.data.length && now - cachedHealth.at < 30000) {
    return Promise.resolve(cachedHealth.data);
  }
  return new Promise((resolvePromise) => {
    execFile(
      'python',
      ['-m', 'agentctl', 'doctor', '--include-mock', '--json'],
      { cwd: PLUGIN_ROOT, encoding: 'utf-8', timeout: 12000, windowsHide: true },
      (err, stdout) => {
        try {
          const parsed = JSON.parse(stdout || '[]');
          if (Array.isArray(parsed)) {
            cachedHealth = { at: Date.now(), data: parsed };
            return resolvePromise(parsed);
          }
        } catch {}
        resolvePromise(cachedHealth.data);
      }
    );
  });
}

let cachedLiveQuotas = { at: 0, data: null };
function getLiveQuotas(force = false) {
  const now = Date.now();
  if (!force && cachedLiveQuotas.data && now - cachedLiveQuotas.at < 8000) {
    return Promise.resolve(cachedLiveQuotas.data);
  }
  return new Promise((resolvePromise) => {
    execFile(
      'python',
      ['-m', 'agentctl', 'quota', 'live', '--json'],
      { cwd: PLUGIN_ROOT, encoding: 'utf-8', timeout: 10000, windowsHide: true },
      (err, stdout) => {
        try {
          const parsed = JSON.parse(stdout || '{}');
          if (parsed && typeof parsed === 'object' && parsed.codex) {
            cachedLiveQuotas = { at: Date.now(), data: parsed };
            return resolvePromise(parsed);
          }
        } catch {}
        resolvePromise(cachedLiveQuotas.data || {});
      }
    );
  });
}

function runAgentctl(args) {
  return new Promise((resolvePromise, rejectPromise) => {
    execFile(
      'python',
      ['-m', 'agentctl', ...args],
      { cwd: PLUGIN_ROOT, encoding: 'utf-8', timeout: 25000, windowsHide: true },
      (err, stdout, stderr) => {
        if (err) return rejectPromise(new Error(stderr || err.message));
        try {
          const parsed = JSON.parse(stdout || '{}');
          return resolvePromise(parsed);
        } catch {
          if (err) return rejectPromise(new Error(stderr || err.message));
          resolvePromise({ output: stdout });
        }
      }
    );
  });
}

function listAllWorkflows(limit = 20) {
  const roots = getKnownRunsRoots();
  const seenIds = new Set();
  const workflows = [];
  for (const r of roots) {
    const wfRoot = join(r, '_workflows');
    if (!existsSync(wfRoot)) continue;
    let entries = [];
    try {
      entries = readdirSync(wfRoot, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const ent of entries) {
      if (!ent.isDirectory()) continue;
      const wfPath = join(wfRoot, ent.name, 'workflow.json');
      if (!existsSync(wfPath)) continue;
      try {
        const wf = JSON.parse(readFileSync(wfPath, 'utf-8'));
        if (wf && wf.workflow_id === ent.name && !seenIds.has(wf.workflow_id)) {
          seenIds.add(wf.workflow_id);
          workflows.push(wf);
        }
      } catch {}
    }
  }
  workflows.sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')));
  return workflows.slice(0, limit);
}

function readRoleRouting() {
  const defaults = {
    planner: 'codex',
    deep_research: 'codex',
    coding_hard: 'codex',
    coding: 'auto',
    testing: 'auto',
    review: 'auto',
    web_search: 'gemini',
    research: 'gemini',
    text: 'gemini',
  };
  const cfgPath = join(PLUGIN_ROOT, 'routing.json');
  if (existsSync(cfgPath)) {
    try {
      const data = JSON.parse(readFileSync(cfgPath, 'utf-8'));
      if (data && typeof data === 'object') return { ...defaults, ...data };
    } catch {}
  }
  return defaults;
}

function readHostSettings() {
  const defaults = {
    autopilot_enabled: true,
    quota_policy: 'ask',
    probe_interval_sec: 300,
    compact_sidebar: true,
    approval_mode: 'complex',
  };
  const cfgPath = join(PLUGIN_ROOT, 'host_settings.json');
  if (existsSync(cfgPath)) {
    try {
      const data = JSON.parse(readFileSync(cfgPath, 'utf-8'));
      if (data && typeof data === 'object') {
        return {
          autopilot_enabled:
            typeof data.autopilot_enabled === 'boolean' ? data.autopilot_enabled : true,
          quota_policy: ['ask', 'wait', 'switch'].includes(data.quota_policy)
            ? data.quota_policy
            : 'ask',
          probe_interval_sec: Math.max(30, Number(data.probe_interval_sec || 300)),
          compact_sidebar:
            typeof data.compact_sidebar === 'boolean' ? data.compact_sidebar : true,
          approval_mode: ['complex', 'always', 'never'].includes(data.approval_mode)
            ? data.approval_mode
            : 'complex',
        };
      }
    } catch {}
  }
  return defaults;
}

function readQuotaStates() {
  const cfgPath = join(PLUGIN_ROOT, 'quota_state.json');
  if (!existsSync(cfgPath)) return {};
  try {
    const raw = JSON.parse(readFileSync(cfgPath, 'utf-8'));
    if (!raw || typeof raw !== 'object') return {};
    const nowSec = Date.now() / 1000;
    const out = {};
    for (const [agent, entry] of Object.entries(raw)) {
      if (!entry || typeof entry !== 'object') continue;
      const item = { ...entry };
      if (typeof item.resume_at_epoch === 'number') {
        const rem = Math.max(0, Math.floor(item.resume_at_epoch - nowSec));
        item.remaining_sec = rem;
        item.expired = rem === 0;
      } else {
        item.remaining_sec = null;
        item.expired = false;
      }
      out[agent] = item;
    }
    return out;
  } catch {
    return {};
  }
}

function findGeminiDesktopExe() {
  const localAppData = process.env.LOCALAPPDATA || '';
  const candidates = [
    join(localAppData, 'Google', 'Gemini', 'Gemini.exe'),
    join(homedir(), 'AppData', 'Local', 'Google', 'Gemini', 'Gemini.exe'),
  ];
  return candidates.find((p) => p && existsSync(p)) || null;
}

const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

app.api('/api/state', async (data) => {
  const tasks = listAllTasks(40);
  const workflows = listAllWorkflows(20);
  const selectedId = data.taskId || (tasks[0]?.task_id ?? null);
  const selectedWorkflowId = data.workflowId || (workflows[0]?.workflow_id ?? null);
  const detail = selectedId ? readTaskDetail(selectedId) : null;
  const [health, liveQuotas] = await Promise.all([
    getHealthStatus(data.refreshHealth === '1'),
    getLiveQuotas(data.refreshQuotas === '1' || data.refreshHealth === '1'),
  ]);
  return {
    selectedTaskId: selectedId,
    selectedTask: detail?.meta || null,
    selectedWorkflowId,
    selectedWorkflow: workflows.find((w) => w.workflow_id === selectedWorkflowId) || workflows[0] || null,
    events: detail?.events || [],
    diff: detail?.diff || '',
    stderr: detail?.stderr || '',
    tasks,
    workflows,
    routing: readRoleRouting(),
    hostSettings: readHostSettings(),
    quotaStates: readQuotaStates(),
    liveQuotas,
    geminiDesktopAvailable: Boolean(findGeminiDesktopExe()),
    health,
  };
}, 'GET');

app.api('/api/settings', async (data) => {
  const args = ['settings', 'set', '--json'];
  if (typeof data.autopilot_enabled === 'boolean') {
    args.push('--autopilot', data.autopilot_enabled ? 'on' : 'off');
  }
  if (typeof data.compact_sidebar === 'boolean') {
    args.push('--compact', data.compact_sidebar ? 'on' : 'off');
  }
  if (data.approval_mode && ['complex', 'always', 'never'].includes(String(data.approval_mode))) {
    args.push('--approval-mode', String(data.approval_mode));
  }
  if (data.quota_policy && ['ask', 'wait', 'switch'].includes(String(data.quota_policy))) {
    args.push('--quota-policy', String(data.quota_policy));
  }
  if (data.probe_interval_sec) {
    args.push('--probe-interval', String(Number(data.probe_interval_sec)));
  }
  const hostSettings = await runAgentctl(args);
  return { hostSettings, quotaStates: readQuotaStates() };
}, 'POST');

app.api('/api/quota-clear', async (data) => {
  const args = ['quota', 'clear', '--json'];
  if (data.agent && typeof data.agent === 'string') {
    args.push('--agent', data.agent.trim());
  }
  const quotaStates = await runAgentctl(args);
  const liveQuotas = await getLiveQuotas(true);
  return { quotaStates, liveQuotas };
}, 'POST');

app.api('/api/autopilot', async (data) => {
  const goal = String(data.goal || '').trim();
  const cwd = String(data.cwd || 'G:\\antigravity workspace');
  const title = String(data.title || '').trim();
  const sandbox = String(data.sandbox || 'workspace-write');
  const planOnly = data.autoExecute === false;
  const maxParallel = Number(data.maxParallel || 2);
  if (!goal) throw new Error('请输入任务目标 (goal)');
  const args = [
    '--runs-dir',
    join(cwd, '.agent-runs'),
    'autopilot',
    '--goal',
    goal,
    '--cwd',
    cwd,
    '--sandbox',
    sandbox,
    '--max-parallel',
    String(maxParallel),
    '--wait',
    '1.5',
    '--json',
  ];
  if (title) args.push('--title', title);
  if (planOnly) args.push('--plan-only');
  if (data.codingHardAgent) args.push('--coding-hard-agent', String(data.codingHardAgent));
  if (data.deepResearchAgent) args.push('--deep-research-agent', String(data.deepResearchAgent));
  if (data.codingAgent) args.push('--coding-agent', String(data.codingAgent));
  if (data.researchAgent) args.push('--research-agent', String(data.researchAgent));
  if (data.quotaPolicy) args.push('--quota-policy', String(data.quotaPolicy));
  if (data.plannedSteps != null) args.push('--plan-json', JSON.stringify(data.plannedSteps));
  if (data.planSummaryZh) args.push('--plan-summary', String(data.planSummaryZh));
  if (data.approvalMode) args.push('--approval-mode', String(data.approvalMode));
  return await runAgentctl(args);
}, 'POST');

app.api('/api/workflow-action', async (data) => {
  const rawAction = String(data.action || '').trim();
  const actionMap = {
    approve: 'approve',
    update_plan: 'update-plan',
    'update-plan': 'update-plan',
    retry: 'retry',
    stop: 'stop',
    delete: 'delete',
    wait_quota: 'wait-quota',
    'wait-quota': 'wait-quota',
    switch_agent: 'switch-agent',
    'switch-agent': 'switch-agent',
    complete_handoff: 'complete-handoff',
    'complete-handoff': 'complete-handoff',
    fallback_handoff: 'fallback-handoff',
    'fallback-handoff': 'fallback-handoff',
  };
  const action = Object.hasOwn(actionMap, rawAction) && actionMap[rawAction];
  const workflowId = String(data.workflowId || '').trim();
  if (!action || !workflowId) {
    throw new Error('无效的工作流操作或 workflowId');
  }
  const args = ['workflow', action, workflowId, '--wait', '1.0', '--json'];
  if ((action === 'switch-agent' || action === 'fallback-handoff') && data.targetAgent) {
    args.push('--agent', String(data.targetAgent).trim());
  }
  if (action === 'complete-handoff') {
    args.push('--result', String(data.resultText || ''));
  }
  if (action === 'update-plan') {
    if (data.expectedRevision != null) args.push('--expected-revision', String(data.expectedRevision));
    if (Array.isArray(data.steps)) args.push('--steps-json', JSON.stringify(data.steps));
    if (Array.isArray(data.stepUpdates)) args.push('--updates-json', JSON.stringify(data.stepUpdates));
    if (data.planSummaryZh) args.push('--summary', String(data.planSummaryZh));
    if (data.approveAfterUpdate === true) args.push('--approve');
  }
  if (existsSync(DEFAULT_WS_RUNS)) args.unshift('--runs-dir', DEFAULT_WS_RUNS);
  const result = await runAgentctl(args);
  return {
    result,
    workflows: listAllWorkflows(20),
    hostSettings: readHostSettings(),
    quotaStates: readQuotaStates(),
    liveQuotas: await getLiveQuotas(true),
  };
}, 'POST');

app.api('/api/open-gemini-desktop', async () => {
  const exe = findGeminiDesktopExe();
  if (!exe) {
    return { ok: false, message: '未检测到本机 Gemini 桌面版（Gemini.exe），请改用内置 Gemini CLI。' };
  }
  const child = spawn(exe, [], { detached: true, stdio: 'ignore' });
  child.unref();
  return { ok: true, message: '已启动本机 Gemini 桌面版应用！', executable: exe };
}, 'POST');

app.api('/api/dispatch', async (data) => {
  const agent = String(data.agent || 'codex');
  const prompt = String(data.prompt || '').trim();
  const cwd = String(data.cwd || 'G:\\antigravity workspace');
  const sandbox = String(data.sandbox || 'workspace-write');
  const title = String(data.title || '').trim();
  if (!prompt) throw new Error('Prompt is required');
  const args = [
    '--runs-dir',
    join(cwd, '.agent-runs'),
    'run',
    '--agent',
    agent,
    '--cwd',
    cwd,
    '--sandbox',
    sandbox,
    '--prompt',
    prompt,
    '--dispatcher',
    'Agent Host UI Console',
    '--async',
    '--wait',
    '1.0',
    '--json',
  ];
  if (title) args.push('--title', title);
  if (data.worktree) args.push('--worktree');
  return await runAgentctl(args);
}, 'POST');

app.api('/api/resume', async (data) => {
  const taskId = String(data.taskId || '').trim();
  const prompt = String(data.prompt || '').trim();
  if (!taskId || !prompt) throw new Error('taskId and prompt are required');
  return await runAgentctl([
    'resume',
    taskId,
    '--prompt',
    prompt,
    '--async',
    '--wait',
    '1.0',
    '--json',
  ]);
}, 'POST');

app.api('/api/stop', async (data) => {
  const taskId = String(data.taskId || '').trim();
  if (!taskId) throw new Error('taskId is required');
  return await runAgentctl(['stop', taskId, '--json']);
}, 'POST');

app.api('/api/delete', async (data) => {
  const clean = data.cleanFinished === true;
  const taskId = typeof data.taskId === 'string' ? data.taskId.trim() : '';
  if (clean === Boolean(taskId)) throw new Error('Specify either taskId or cleanFinished');
  const args = clean ? ['clean', '--json'] : ['delete', '--json', '--', taskId];
  if (clean && data.agent && data.agent !== 'all') {
    if (typeof data.agent !== 'string') throw new Error('Invalid agent');
    args.push(`--agent=${data.agent}`);
  }
  // Include the legacy default workspace even before it has been indexed.
  if (existsSync(DEFAULT_WS_RUNS)) args.unshift('--runs-dir', DEFAULT_WS_RUNS);
  const result = await runAgentctl(args);
  return { deleted: result.deleted || [], tasks: listAllTasks(40) };
}, 'POST');

app.run();
