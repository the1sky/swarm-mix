/**
 * Swarm Mix Sidecar Backend (MIT License)
 *
 * Read-only telemetry & live board server for Antigravity native Swarms,
 * plus cross-host multi-agent ledger inspection (Antigravity / Claude Code / Codex).
 */
import { execFile, spawn } from 'node:child_process';
import { existsSync, readFileSync, readdirSync, statSync, watchFile } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = join(__dirname, '..', '..');
const SWARM_TOKENS_PY = join(PLUGIN_ROOT, 'skills', 'swarm-mix', 'scripts', 'swarm_tokens.py');
const MODEL_ROUTER_PY = join(PLUGIN_ROOT, 'skills', 'swarm-mix', 'scripts', 'model_router.py');
const ID_RE = /^[0-9a-zA-Z_-]{4,64}$/;

let SidecarApp;
let Response;
try {
  if (!process.env.ANTIGRAVITY_SIDECAR_WEB_PORT) throw new Error('standalone');
  ({ SidecarApp, Response } = await import('sidecar_sdk'));
} catch {
  // Standalone local fallback for CLI smoke testing outside Antigravity LS
  Response = class StandaloneResponse {
    constructor(body, opts = {}) {
      this.body = body;
      this.status = opts.status || 200;
      this.contentType = opts.contentType || 'text/plain; charset=utf-8';
      this.headers = opts.headers || {};
    }
  };
  SidecarApp = class StandaloneSidecarApp {
    constructor() {
      this.config = { conversationId: process.env.ANTIGRAVITY_CONVERSATION_ID || '' };
      this._pages = new Map();
      this._apis = new Map();
    }
    page(route, handler) {
      this._pages.set(route, handler);
    }
    api(route, handler) {
      this._apis.set(route, handler);
    }
    run() {
      const port = Number(process.env.PORT || process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || 0);
      const srv = createServer(async (req, res) => {
        const u = new URL(req.url || '/', 'http://127.0.0.1');
        if (u.pathname === '/preload.js') {
          res.writeHead(200, { 'Content-Type': 'application/javascript' });
          res.end('');
          return;
        }
        if (this._pages.has(u.pathname)) {
          const pageOut = await this._pages.get(u.pathname)(Object.fromEntries(u.searchParams));
          if (pageOut instanceof Response) {
            res.writeHead(pageOut.status, { 'Content-Type': pageOut.contentType, ...pageOut.headers });
            res.end(pageOut.body);
          } else {
            res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
            res.end(pageOut);
          }
          return;
        }
        if (this._apis.has(u.pathname)) {
          const out = await this._apis.get(u.pathname)(Object.fromEntries(u.searchParams));
          if (out instanceof Response) {
            res.writeHead(out.status, { 'Content-Type': out.contentType, ...out.headers });
            res.end(out.body);
          } else {
            res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
            res.end(JSON.stringify(out));
          }
          return;
        }
        res.writeHead(404);
        res.end('Not found');
      });
      srv.listen(port, '127.0.0.1', () => {
        const addr = srv.address();
        console.log(`[swarm_mix_board] standalone listening on 127.0.0.1:${addr?.port}`);
      });
    }
  };
}

let SqliteDatabaseSync = null;
try {
  ({ DatabaseSync: SqliteDatabaseSync } = await import('node:sqlite'));
} catch {
  SqliteDatabaseSync = null;
}

// ---------------------------------------------------------------------------
// App Data & File Caching
// ---------------------------------------------------------------------------

function findAppDataDir() {
  const execDir = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR;
  if (execDir) {
    for (let d = execDir; d !== dirname(d); d = dirname(d)) {
      if (basename(d) === 'sidecar_data') {
        const root = dirname(d);
        if (existsSync(join(root, 'brain'))) return root;
      }
    }
  }
  const envDir = process.env.ANTIGRAVITY_DATA_DIR;
  if (envDir && existsSync(join(envDir, 'brain'))) return envDir;
  const fallback = join(homedir(), '.gemini', 'antigravity');
  return fallback;
}

const fileCache = new Map(); // path -> { mtimeMs, size, parsed }
function readCached(filePath, parser) {
  let st;
  try {
    st = statSync(filePath);
  } catch {
    fileCache.delete(filePath);
    return null;
  }
  const prev = fileCache.get(filePath);
  if (prev && prev.mtimeMs === st.mtimeMs && prev.size === st.size) {
    return prev.parsed;
  }
  let text = '';
  try {
    text = readFileSync(filePath, 'utf-8');
  } catch {
    return null;
  }
  const parsed = parser(text, st);
  fileCache.set(filePath, { mtimeMs: st.mtimeMs, size: st.size, parsed });
  return parsed;
}

function safeInt(v) {
  if (v === null || v === undefined || typeof v === 'boolean') return 0;
  if (typeof v === 'number') return Number.isFinite(v) ? Math.trunc(v) : 0;
  const n = Number.parseInt(String(v), 10);
  return Number.isFinite(n) && String(n) === String(v).trim() ? n : 0;
}

function stripQuotes(v) {
  if (v === null || v === undefined) return '';
  const s = String(v).trim();
  if (s.length >= 2 && s.startsWith('"') && s.endsWith('"')) {
    try {
      return String(JSON.parse(s));
    } catch {
      return s.slice(1, -1);
    }
  }
  return s;
}

function classifyTier(model, role, name) {
  const m = String(model || '').toLowerCase().replace(/\*$/, '');
  const r = String(role || '').toLowerCase();
  const n = String(name || '').toLowerCase();
  if (/(verifier|audit|review)/.test(n) || /(verifier|audit|review)/.test(r)) return 'verify';
  if (/(?:^|[-_\s])(hydrogen|flash|mini|nano|haiku|lite|luna)(?:$|[-_\s\d(])/.test(m) || /sonnet[-_]5[-_]5[-_]low/.test(m)) {
    return 'l3';
  }
  if (/(?:^|[-_\s])(argon|sonnet|sol)(?:$|[-_\s\d(])/.test(m)) return 'l2';
  if (/(?:^|[-_\s])(carbon|opus|pro|astra|o3)(?:$|[-_\s\d(])/.test(m) || /^gpt-[56](?!.*(?:mini|nano|luna|sol))/.test(m)) return 'l1';
  return 'l2';
}

let codexDefaultsCache = { at: 0, primary: 'gpt-6-astra', lightweight: 'gpt-6-luna' };
function getCodexDefaults() {
  const now = Date.now();
  if (now - codexDefaultsCache.at < 30_000) return codexDefaultsCache;
  const codexHome = process.env.CODEX_HOME?.trim() || join(homedir(), '.codex');
  let primary = 'gpt-6-astra';
  let lightweight = 'gpt-6-luna';
  try {
    const cfg = readFileSync(join(codexHome, 'config.toml'), 'utf-8');
    for (const raw of cfg.split('\n')) {
      const s = raw.trim();
      if (s.startsWith('[')) break;
      const m = s.match(/^model\s*=\s*"([^"]+)"/);
      if (m?.[1]) {
        primary = m[1].trim();
        break;
      }
    }
  } catch {
    // ignore missing config.toml
  }
  try {
    const cat = JSON.parse(readFileSync(join(codexHome, 'native-router-models.json'), 'utf-8'));
    for (const it of cat?.models || []) {
      const slug = String(it?.slug || '').trim();
      if (!slug || slug.includes('/') || it?.visibility === 'hide') continue;
      if (/(luna|mini|nano|flash)/i.test(slug)) {
        lightweight = slug;
        break;
      }
    }
  } catch {
    // ignore missing catalog
  }
  codexDefaultsCache = { at: now, primary, lightweight };
  return codexDefaultsCache;
}

function inferBridgeModelFromText(text) {
  if (!text || !text.includes('codex_bridge.py') || text.includes('--probe')) return '';
  const mFlag = text.match(/(?:--model|-m)\s+["']?([a-zA-Z0-9._/-]+)["']?/);
  const eFlag = text.match(/--effort\s+["']?(low|medium|high|xhigh)["']?/);
  const rFlag = text.match(/--role\s+["']?(auto|review|author|scout|monitor)["']?/);
  const explicitModel = mFlag?.[1] && !mFlag[1].startsWith('<') ? mFlag[1] : '';
  const effort = eFlag?.[1] || 'medium';
  const role = rFlag?.[1] || 'auto';
  const defs = getCodexDefaults();
  if ((role === 'scout' || role === 'monitor') && !explicitModel) {
    return `${defs.lightweight} (low)`;
  }
  return `${explicitModel || defs.primary} (${effort})`;
}

const TASK_LOG_RE = /(task-\d+\.log)\b/g;
function parseCodexUsageLines(text) {
  const out = [];
  if (!text || !text.includes('[CODEX_BRIDGE_USAGE]')) return out;
  for (const rawLine of text.split('\n')) {
    const s = rawLine.trim();
    if (s.startsWith('[CODEX_BRIDGE_USAGE] {') && s.endsWith('}')) {
      try {
        const cb = JSON.parse(s.slice('[CODEX_BRIDGE_USAGE] '.length));
        if (cb && typeof cb === 'object' && typeof cb.model === 'string' && cb.model.trim()) {
          const t = safeInt(cb.turns);
          const i = safeInt(cb.input_tokens);
          const c = safeInt(cb.cache_read_tokens);
          const o = safeInt(cb.output_tokens);
          if (t > 0 || i > 0 || o > 0) {
            out.push({ model: cb.model.trim(), turns: t, inTok: i, cacheTok: c, outTok: o });
          }
        }
      } catch {
        // ignore malformed telemetry
      }
    }
  }
  return out;
}

// ---------------------------------------------------------------------------
// Transcript & Swarm Parsing
// ---------------------------------------------------------------------------

function expandSwarmAddNames(args) {
  const base = stripQuotes(args?.name);
  if (!base) return [];
  let count = 0;
  const rawN = stripQuotes(args?.n);
  if (rawN && /^\d+$/.test(rawN) && Number(rawN) > 1) {
    count = Number(rawN);
  }
  if (!count && args?.tasks !== undefined) {
    if (Array.isArray(args.tasks)) {
      count = args.tasks.length;
    } else if (typeof args.tasks === 'string') {
      try {
        const parsed = JSON.parse(args.tasks);
        if (Array.isArray(parsed)) count = parsed.length;
      } catch {}
    }
  }
  if (count > 0) {
    return Array.from({ length: count }, (_, idx) => `${base}-${idx + 1}`);
  }
  return [base];
}

function parseTranscriptFile(filePath) {
  return readCached(filePath, (text, st) => {
    const plannerSteps = [];
    let firstSwarmStep = null;
    let lastSwarmToolStep = null;
    let firstUserAfterSwarm = null;
    let lastUserStep = null;
    let lastStepType = '';
    let lastWaitDone = false;
    let latestActivity = '';
    const subagentModels = [];
    const subagents = [];
    const codexBridges = [];
    const parsedTaskLogs = new Set();
    let inFlightBridgeModel = '';
    const tasksDir = join(dirname(dirname(filePath)), 'tasks');

    const rawRuns = [];
    let currentRun = null;
    const startRun = (titleStr, stepIdx, tsStr, tsMs) => {
      const prevRun = rawRuns[rawRuns.length - 1];
      const startStep =
        lastUserStep !== null && (!prevRun || lastUserStep > prevRun.lastToolStep)
          ? lastUserStep
          : stepIdx;
      if (prevRun && prevRun.endStep === null) {
        if (startStep !== null && (prevRun.startStep === null || startStep > prevRun.startStep)) {
          prevRun.endStep = startStep - 1;
        } else if (prevRun.lastToolStep !== null) {
          prevRun.endStep = prevRun.lastToolStep;
        }
      }
      const run = {
        index: rawRuns.length + 1,
        id: `run-${rawRuns.length + 1}`,
        title: titleStr || '',
        startStep,
        endStep: null,
        lastToolStep: stepIdx ?? 0,
        startTs: tsStr || '',
        endTs: tsStr || '',
        startMs: tsMs || 0,
        endMs: tsMs || 0,
        directWorkers: new Set(),
        liveWorkers: new Set(),
      };
      rawRuns.push(run);
      currentRun = run;
      return run;
    };

    const lines = text.split('\n');
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line) continue;
      let d;
      try {
        d = JSON.parse(line);
      } catch {
        continue;
      }
      if (!d || typeof d !== 'object' || Array.isArray(d)) continue;

      const stepIdx = typeof d.step_index === 'number' ? d.step_index : null;
      const dtype = String(d.type || '');
      const createdAt = typeof d.created_at === 'string' ? d.created_at : '';
      const createdAtMs = createdAt ? Date.parse(createdAt) || 0 : 0;
      lastStepType = dtype;

      if (dtype === 'USER_INPUT' && stepIdx !== null) {
        lastUserStep = stepIdx;
        if (lastSwarmToolStep !== null && firstUserAfterSwarm === null && stepIdx > lastSwarmToolStep) {
          firstUserAfterSwarm = stepIdx;
        }
        if (currentRun && currentRun.liveWorkers.size === 0 && currentRun.directWorkers.size > 0 && currentRun.endStep === null) {
          currentRun.endStep = stepIdx - 1;
        }
      }

      const tcalls = Array.isArray(d.tool_calls) ? d.tool_calls : [];
      if (dtype === 'PLANNER_RESPONSE') {
        plannerSteps.push({
          stepIdx,
          inTok: safeInt(d.input_tokens),
          cacheTok: safeInt(d.cache_read_tokens),
          outTok: safeInt(d.output_tokens),
        });
        lastWaitDone = false;

        // Current turn activity label
        if (tcalls.length > 0) {
          const lastTc = tcalls[tcalls.length - 1];
          const args = lastTc?.args && typeof lastTc.args === 'object' ? lastTc.args : {};
          const summary = stripQuotes(args.toolSummary) || lastTc?.name || '';
          if (summary) latestActivity = summary;
        } else if (typeof d.thinking === 'string' && d.thinking.trim()) {
          const firstLine = d.thinking.trim().split('\n')[0].replace(/^#+\s*/, '').slice(0, 64);
          if (firstLine) latestActivity = firstLine;
        } else if (typeof d.content === 'string' && d.content.trim()) {
          latestActivity = '';
        }
      }

      for (const tc of tcalls) {
        if (!tc || typeof tc !== 'object') continue;
        const tname = String(tc.name || '');
        const args = tc.args && typeof tc.args === 'object' ? tc.args : {};
        if (tname === 'swarm') {
          const action = stripQuotes(args.action);
          if ((action === 'add' || action === 'title') && stepIdx !== null && firstSwarmStep === null) {
            firstSwarmStep = lastUserStep !== null ? lastUserStep : stepIdx;
          }
          if (firstSwarmStep !== null && stepIdx !== null) {
            lastSwarmToolStep = stepIdx;
            firstUserAfterSwarm = null;
          }
          if (action === 'title') {
            const tStr = stripQuotes(args.title);
            if (!currentRun || currentRun.endStep !== null || (currentRun.liveWorkers.size === 0 && currentRun.directWorkers.size > 0)) {
              startRun(tStr, stepIdx, createdAt, createdAtMs);
            } else {
              if (tStr) currentRun.title = tStr;
              if (stepIdx !== null) currentRun.lastToolStep = stepIdx;
              if (createdAt) {
                currentRun.endTs = createdAt;
                currentRun.endMs = createdAtMs;
              }
            }
          } else if (action === 'add') {
            const added = expandSwarmAddNames(args);
            const gapMs = currentRun && createdAtMs && currentRun.endMs ? createdAtMs - currentRun.endMs : 0;
            if (
              !currentRun ||
              currentRun.endStep !== null ||
              (currentRun.liveWorkers.size === 0 && currentRun.directWorkers.size > 0 && gapMs > 30 * 60 * 1000)
            ) {
              startRun('', stepIdx, createdAt, createdAtMs);
            }
            for (const w of added) {
              currentRun.directWorkers.add(w);
              currentRun.liveWorkers.add(w);
            }
            if (stepIdx !== null) currentRun.lastToolStep = stepIdx;
            if (createdAt) {
              if (!currentRun.startTs) {
                currentRun.startTs = createdAt;
                currentRun.startMs = createdAtMs;
              }
              currentRun.endTs = createdAt;
              currentRun.endMs = createdAtMs;
            }
          } else if (action === 'kill') {
            const kName = stripQuotes(args.name);
            if (currentRun) {
              if (kName) currentRun.liveWorkers.delete(kName);
              if (stepIdx !== null) currentRun.lastToolStep = stepIdx;
              if (createdAt) {
                currentRun.endTs = createdAt;
                currentRun.endMs = createdAtMs;
              }
            }
          }
        } else if (tname === 'read_board' || tname === 'post_message' || tname === 'swarm_wait') {
          if (firstSwarmStep !== null && stepIdx !== null) {
            lastSwarmToolStep = stepIdx;
            firstUserAfterSwarm = null;
          }
          if (currentRun && currentRun.endStep === null) {
            if (stepIdx !== null) currentRun.lastToolStep = stepIdx;
            if (createdAt) {
              currentRun.endTs = createdAt;
              currentRun.endMs = createdAtMs;
            }
          }
        } else if (tname === 'invoke_subagent') {
          const stype = stripQuotes(args.TypeName) || 'subagent';
          const smodel = stripQuotes(args.Model) || 'inherit';
          subagentModels.push({ stype, smodel });
        } else if (tname === 'run_command') {
          const cmdLine = stripQuotes(args.CommandLine);
          const inferred = inferBridgeModelFromText(cmdLine);
          if (inferred) inFlightBridgeModel = inferred;
        }
      }

      if (dtype === 'GENERIC' && typeof d.content === 'string') {
        if (d.content.includes('swarm_wait') || (tcalls.length === 0 && d.status === 'DONE' && d.content.includes('"since"'))) {
          lastWaitDone = true;
        }
        const isBoardPayload = d.content.includes('"messages":[') || (d.content.includes('"head":') && d.content.includes('"seq":'));
        if (!isBoardPayload && d.content.includes('[CODEX_BRIDGE_USAGE]')) {
          for (const item of parseCodexUsageLines(d.content)) {
            codexBridges.push({ stepIdx, ...item });
          }
        }
        if (d.content.includes('"conversationId"') && subagentModels.length > 0) {
          for (const rawLine of d.content.split('\n')) {
            const idx = rawLine.indexOf('{');
            if (idx !== -1 && rawLine.includes('"conversationId"')) {
              try {
                const obj = JSON.parse(rawLine.slice(idx));
                if (obj && typeof obj === 'object' && obj.conversationId && subagentModels.length > 0) {
                  const meta = subagentModels.shift();
                  subagents.push({
                    cid: String(obj.conversationId),
                    stype: meta.stype,
                    smodel: meta.smodel,
                  });
                }
              } catch {
                // ignore
              }
            }
          }
        }
      } else if (dtype === 'SYSTEM_MESSAGE' && typeof d.content === 'string') {
        const refLogs = [...d.content.matchAll(TASK_LOG_RE)].map((m) => m[1]);
        const freshRefs = refLogs.filter((lg) => !parsedTaskLogs.has(lg));
        if (!refLogs.length || freshRefs.length > 0) {
          const directItems = parseCodexUsageLines(d.content);
          if (directItems.length > 0) {
            for (const item of directItems) codexBridges.push({ stepIdx, ...item });
            for (const lg of refLogs) parsedTaskLogs.add(lg);
          } else {
            for (const lg of freshRefs) {
              parsedTaskLogs.add(lg);
              const taskItems = readCached(join(tasksDir, lg), (tTxt) => parseCodexUsageLines(tTxt));
              if (taskItems?.length) {
                for (const item of taskItems) codexBridges.push({ stepIdx, ...item });
              }
            }
          }
        }
      }
    }

    // Determine whether the agent's latest turn has parked
    let inferredRunning = false;
    if (plannerSteps.length > 0) {
      inferredRunning = lastStepType !== 'PLANNER_RESPONSE' ? !lastWaitDone : false;
    }

    const swarmRuns = rawRuns
      .filter((r) => r.directWorkers.size > 0 || rawRuns.length === 1)
      .map((r, idx) => ({
        index: idx + 1,
        id: `run-${idx + 1}`,
        title: r.title,
        startStep: r.startStep,
        endStep: r.endStep,
        lastToolStep: r.lastToolStep,
        startTs: r.startTs,
        endTs: r.endTs,
        startMs: r.startMs,
        endMs: r.endMs,
        directWorkers: [...r.directWorkers],
        liveWorkers: [...r.liveWorkers],
      }));

    return {
      mtimeMs: st.mtimeMs,
      plannerSteps,
      firstSwarmStep,
      endSwarmStep: firstUserAfterSwarm !== null ? firstUserAfterSwarm - 1 : null,
      swarmRuns,
      latestActivity,
      inferredRunning,
      subagents,
      codexBridges,
      parsedTaskLogs,
      inFlightBridgeModel,
    };
  });
}

function sumCodexBridges(parsedTp, tasksDir = '', minStep = null, maxStep = null) {
  const byModel = new Map();
  let extraMtimeMs = 0;
  const addItem = (cb) => {
    const prev = byModel.get(cb.model) || { turns: 0, input_tokens: 0, cache_read_tokens: 0, output_tokens: 0 };
    prev.turns += cb.turns;
    prev.input_tokens += cb.inTok;
    prev.cache_read_tokens += cb.cacheTok;
    prev.output_tokens += cb.outTok;
    byModel.set(cb.model, prev);
  };

  if (parsedTp?.codexBridges?.length) {
    for (const cb of parsedTp.codexBridges) {
      if (cb.stepIdx !== null) {
        if (minStep !== null && cb.stepIdx < minStep) continue;
        if (maxStep !== null && cb.stepIdx > maxStep) continue;
      }
      addItem(cb);
    }
  }

  if (minStep === null && maxStep === null && tasksDir && existsSync(tasksDir)) {
    try {
      const seen = parsedTp?.parsedTaskLogs || new Set();
      for (const fname of readdirSync(tasksDir)) {
        if (!/^task-\d+\.log$/.test(fname) || seen.has(fname)) continue;
        const fullTaskPath = join(tasksDir, fname);
        const entry = readCached(fullTaskPath, (tTxt, tSt) => ({ mtimeMs: tSt.mtimeMs, items: parseCodexUsageLines(tTxt) }));
        if (entry?.items?.length) {
          extraMtimeMs = Math.max(extraMtimeMs, entry.mtimeMs || 0);
          for (const item of entry.items) addItem(item);
        }
      }
    } catch {
      // ignore transient task log race
    }
  }
  byModel._extraMtimeMs = extraMtimeMs;
  return byModel;
}

function sumSteps(parsedTp, minStep = null, maxStep = null) {
  if (!parsedTp) return { turns: 0, input_tokens: 0, cache_read_tokens: 0, output_tokens: 0 };
  let turns = 0;
  let inTok = 0;
  let cacheTok = 0;
  let outTok = 0;
  for (const s of parsedTp.plannerSteps) {
    if (s.stepIdx !== null) {
      if (minStep !== null && s.stepIdx < minStep) continue;
      if (maxStep !== null && s.stepIdx > maxStep) continue;
    }
    turns += 1;
    inTok += s.inTok;
    cacheTok += s.cacheTok;
    outTok += s.outTok;
  }
  return { turns, input_tokens: inTok, cache_read_tokens: cacheTok, output_tokens: outTok };
}

const MENTION_RE = /(?:^|[^a-zA-Z0-9_-])@([a-zA-Z0-9][a-zA-Z0-9_-]*)/g;
function parseBoardFile(filePath) {
  return readCached(filePath, (text, st) => {
    const messages = [];
    let head = 0;
    for (const raw of text.split('\n')) {
      const line = raw.trim();
      if (!line) continue;
      try {
        const m = JSON.parse(line);
        if (!m || typeof m !== 'object') continue;
        const seq = Number(m.seq) || messages.length + 1;
        if (seq > head) head = seq;
        const body = String(m.text ?? '');
        const mentions = [];
        let isAll = false;
        for (const hit of body.matchAll(MENTION_RE)) {
          const target = hit[1];
          if (target.toLowerCase() === 'all') {
            isAll = true;
          } else if (!mentions.includes(target)) {
            mentions.push(target);
          }
        }
        messages.push({
          seq,
          agent: String(m.agent || 'unknown'),
          text: body,
          time: String(m.time || ''),
          channel: String(m.channel || 'main'),
          mentions,
          all: isAll,
        });
      } catch {
        // skip malformed line
      }
    }
    return { mtimeMs: st.mtimeMs, head, messages };
  });
}

// ---------------------------------------------------------------------------
// Resolving Conversation -> Swarm
// ---------------------------------------------------------------------------

let rosterScanCache = { at: 0, byWorker: new Map(), swarms: [] };
function scanLocalSwarms(appData) {
  const now = Date.now();
  if (now - rosterScanCache.at < 2500) return rosterScanCache;
  const brainDir = join(appData, 'brain');
  const byWorker = new Map();
  const swarms = [];
  let entries = [];
  try {
    entries = readdirSync(brainDir);
  } catch {
    entries = [];
  }
  for (const cid of entries) {
    if (!ID_RE.test(cid)) continue;
    const mPath = join(brainDir, cid, '.system_generated', 'swarm', 'members.json');
    const roster = readCached(mPath, (txt, st) => {
      try {
        const obj = JSON.parse(txt);
        return obj && typeof obj === 'object' ? { ...obj, _mtimeMs: st.mtimeMs } : null;
      } catch {
        return null;
      }
    });
    if (!roster || !roster.members || typeof roster.members !== 'object') continue;
    swarms.push({ cid, title: roster.title || cid.slice(0, 8), mtimeMs: roster._mtimeMs || 0 });
    for (const [mName, mInfo] of Object.entries(roster.members)) {
      if (mInfo && typeof mInfo.conversation_id === 'string') {
        byWorker.set(mInfo.conversation_id, { swarmCid: cid, memberName: mName });
      }
    }
  }
  swarms.sort((a, b) => b.mtimeMs - a.mtimeMs);
  rosterScanCache = { at: now, byWorker, swarms };
  return rosterScanCache;
}

function querySubagentsFromDb(appData, rootCid) {
  if (!SqliteDatabaseSync) return null;
  const dbPath = join(appData, 'conversation_summaries.db');
  if (!existsSync(dbPath)) return null;
  let db;
  try {
    const uri = `${pathToFileURL(dbPath).href}?mode=ro`;
    db = new SqliteDatabaseSync(uri, { open: true });
    const stmt = db.prepare(`
      SELECT conversation_id, agent_name, status, killed
      FROM conversation_summaries
      WHERE parent_conversation_id = ?
    `);
    return stmt.all(rootCid);
  } catch {
    return null;
  } finally {
    try {
      db?.close();
    } catch {
      // ignore
    }
  }
}

function parseBoardTimeMs(raw) {
  const s = String(raw || '').trim();
  if (!s) return 0;
  // Local format "YYYY-MM-DD HH:MM:SS" or ISO
  const iso = s.includes('T') ? s : s.replace(' ', 'T');
  const t = Date.parse(iso);
  return Number.isFinite(t) ? t : 0;
}

function resolveSwarmRuns(roster, board, parentTp) {
  const members = roster?.members || {};
  const memberEntries = Object.entries(members);
  const workerNames = memberEntries
    .filter(([k, v]) => v && typeof v === 'object' && (v.role || k) !== 'coordinator')
    .map(([k]) => k);

  const tpRuns = parentTp?.swarmRuns || [];
  const runs = tpRuns.map((r) => ({
    ...r,
    workerSet: new Set(r.directWorkers || []),
    messages: [],
  }));

  if (!runs.length) {
    if (!workerNames.length && !(board.messages || []).length) return [];
    const firstMsg = board.messages?.[0];
    const lastMsg = board.messages?.[board.messages.length - 1];
    runs.push({
      index: 1,
      id: 'run-1',
      title: String(roster.title || ''),
      startStep: parentTp?.firstSwarmStep ?? null,
      endStep: parentTp?.endSwarmStep ?? null,
      lastToolStep: 0,
      startTs: firstMsg?.time || '',
      endTs: lastMsg?.time || '',
      startMs: parseBoardTimeMs(firstMsg?.time),
      endMs: parseBoardTimeMs(lastMsg?.time),
      directWorkers: workerNames,
      liveWorkers: [],
      workerSet: new Set(workerNames),
      messages: [...(board.messages || [])],
    });
  } else {
    // Map direct workers -> all run indices they appeared in (handles reused worker names across runs)
    const workerToRuns = new Map();
    const addWorkerRun = (w, idx) => {
      const list = workerToRuns.get(w);
      if (!list) workerToRuns.set(w, [idx]);
      else if (!list.includes(idx)) list.push(idx);
    };
    for (let i = 0; i < runs.length; i++) {
      for (const w of runs[i].workerSet) {
        addWorkerRun(w, i);
      }
    }

    // Track first board mention/post timestamp per worker for helper/unmatched disambiguation
    const firstPostMsByWorker = new Map();
    for (const m of board.messages || []) {
      const ms = parseBoardTimeMs(m.time);
      if (!ms) continue;
      if (m.agent !== 'coordinator' && !firstPostMsByWorker.has(m.agent)) {
        firstPostMsByWorker.set(m.agent, ms);
      }
      for (const target of m.mentions || []) {
        if (!firstPostMsByWorker.has(target)) firstPostMsByWorker.set(target, ms);
      }
    }

    const pickFromCandidates = (candidates, ms) => {
      if (!candidates || !candidates.length) return -1;
      if (candidates.length === 1) return candidates[0];
      if (!ms) return candidates[candidates.length - 1];
      let chosen = candidates[0];
      for (let k = 1; k < candidates.length; k++) {
        const idx = candidates[k];
        const nextStart = runs[idx].startMs;
        if (!nextStart) continue;
        const prevEnd = runs[chosen].endMs || 0;
        let tol = 2000;
        if (prevEnd > 0) {
          tol = prevEnd < nextStart ? Math.min(2000, Math.floor((nextStart - prevEnd) / 2)) : 0;
        }
        if (ms >= nextStart - tol) chosen = idx;
      }
      return chosen;
    };
    const allRunIndices = runs.map((_, i) => i);
    const pickRunByTime = (ms) => pickFromCandidates(allRunIndices, ms);

    // Resolve nested helper workers transitively via members[w].added_by
    const resolveOwnerRuns = (name, depth = 0) => {
      if (workerToRuns.has(name)) return workerToRuns.get(name);
      if (depth > 8) return null;
      const parentName = members[name]?.added_by;
      if (!parentName || parentName === 'coordinator' || parentName === name) return null;
      const parentRuns = resolveOwnerRuns(parentName, depth + 1);
      if (parentRuns && parentRuns.length) {
        const chosen = pickFromCandidates(parentRuns, firstPostMsByWorker.get(name) || 0);
        if (chosen >= 0) {
          addWorkerRun(name, chosen);
          runs[chosen].workerSet.add(name);
          return workerToRuns.get(name);
        }
      }
      return null;
    };
    for (const w of workerNames) {
      resolveOwnerRuns(w);
    }

    // Assign any remaining unmatched workers by first board mention/post timestamp
    for (const w of workerNames) {
      if (!workerToRuns.has(w)) {
        const idx = pickRunByTime(firstPostMsByWorker.get(w) || 0);
        addWorkerRun(w, idx);
        runs[idx].workerSet.add(w);
      }
    }

    // Partition board messages into their respective run
    for (const m of board.messages || []) {
      const ms = parseBoardTimeMs(m.time);
      let idx = -1;
      if (m.agent !== 'coordinator' && workerToRuns.has(m.agent)) {
        idx = pickFromCandidates(workerToRuns.get(m.agent), ms);
      } else {
        for (const t of m.mentions || []) {
          if (workerToRuns.has(t)) {
            idx = pickFromCandidates(workerToRuns.get(t), ms);
            break;
          }
        }
      }
      if (idx < 0) idx = pickRunByTime(ms);
      runs[idx].messages.push(m);
    }
  }

  return runs.map((r, i) => {
    const isLatest = i === runs.length - 1;
    const workers = [...r.workerSet];
    const activeWorkers = workers.filter((w) => {
      const info = members[w];
      return info && !info.killed && info.phase !== 'KILLED';
    }).length;
    const status = activeWorkers > 0 ? 'active' : 'done';
    const firstMsg = r.messages[0];
    const lastMsg = r.messages[r.messages.length - 1];
    const fallbackTitle = isLatest && roster.title ? String(roster.title) : `Swarm #${r.index}`;
    return {
      ...r,
      title: r.title || fallbackTitle,
      summary: {
        id: r.id,
        index: r.index,
        title: r.title || fallbackTitle,
        started_at: r.startTs || firstMsg?.time || '',
        ended_at: r.endTs || lastMsg?.time || '',
        worker_count: workers.length,
        active_workers: activeWorkers,
        post_count: r.messages.length,
        seq_start: firstMsg?.seq || 0,
        seq_end: lastMsg?.seq || 0,
        status,
      },
    };
  });
}

function buildAgySwarmSnapshot(appData, swarmCid, meName, fullSession, reqRunId = '') {
  const swarmFolder = join(appData, 'brain', swarmCid, '.system_generated', 'swarm');
  const membersPath = join(swarmFolder, 'members.json');
  const boardPath = join(swarmFolder, 'board.jsonl');

  const roster = readCached(membersPath, (txt, st) => {
    try {
      const o = JSON.parse(txt);
      return o && typeof o === 'object' ? { ...o, _mtimeMs: st.mtimeMs } : null;
    } catch {
      return null;
    }
  });
  if (!roster || !roster.members) return null;

  const board = parseBoardFile(boardPath) || { mtimeMs: 0, head: 0, messages: [] };
  const parentTpPath = join(appData, 'brain', swarmCid, '.system_generated', 'logs', 'transcript.jsonl');
  const parentTp = parseTranscriptFile(parentTpPath);

  const resolvedRuns = resolveSwarmRuns(roster, board, parentTp);
  const activeRun =
    reqRunId && reqRunId !== 'all'
      ? resolvedRuns.find((r) => r.id === reqRunId) || null
      : null;

  const scopedMessages = activeRun ? activeRun.messages : board.messages;
  const scopedHead = activeRun
    ? (scopedMessages.length ? scopedMessages[scopedMessages.length - 1].seq : 0)
    : board.head;

  const postCounts = new Map();
  const lastPostByAgent = new Map();
  for (const msg of scopedMessages) {
    postCounts.set(msg.agent, (postCounts.get(msg.agent) || 0) + 1);
    lastPostByAgent.set(msg.agent, { seq: msg.seq, time: msg.time });
  }

  const allMemberEntries = Object.entries(roster.members);
  const memberEntries = activeRun
    ? allMemberEntries.filter(([k, v]) => (v?.role || k) === 'coordinator' || activeRun.workerSet.has(k))
    : allMemberEntries;
  const workerEntries = memberEntries.filter(([k, v]) => (v?.role || k) !== 'coordinator');
  const allWorkersKilled = workerEntries.length > 0 && workerEntries.every(([, v]) => Boolean(v?.killed));

  let minCoordStep = null;
  let maxCoordStep = null;
  if (activeRun) {
    minCoordStep = activeRun.startStep ?? null;
    maxCoordStep = activeRun.endStep ?? null;
  } else {
    minCoordStep = fullSession ? null : (parentTp?.firstSwarmStep ?? null);
    maxCoordStep = !fullSession && allWorkersKilled ? (parentTp?.endSwarmStep ?? null) : null;
  }

  let latestMtime = Math.max(roster._mtimeMs || 0, board.mtimeMs || 0, parentTp?.mtimeMs || 0);
  const seenCids = new Set();
  const agents = [];

  // Detect worker briefs on board that assign codex_bridge.py from second zero
  const briefBridgeByAgent = new Map();
  for (const m of scopedMessages) {
    if (m.agent !== 'coordinator' || !m.text?.includes('codex_bridge.py')) continue;
    const lead = m.text.trimStart().match(/^@([a-zA-Z0-9][a-zA-Z0-9_-]*)\b/);
    if (lead?.[1] && !/^(monitor|narrator)(?:-\d+)?$/.test(lead[1])) {
      const bm = inferBridgeModelFromText(m.text);
      if (bm && !briefBridgeByAgent.has(lead[1])) briefBridgeByAgent.set(lead[1], bm);
    }
  }

  let coordModel = '-';
  for (const [mName, mInfo] of memberEntries) {
    if (!mInfo || typeof mInfo !== 'object') continue;
    const cid = String(mInfo.conversation_id || (mName === 'coordinator' ? swarmCid : ''));
    if (cid) seenCids.add(cid);
    const isCoord = mInfo.role === 'coordinator' || mName === 'coordinator';
    const model = String(mInfo.applied_model || mInfo.model || mInfo.desired_model || '-');
    if (isCoord && model !== '-') coordModel = model;

    const tpPath = cid ? join(appData, 'brain', cid, '.system_generated', 'logs', 'transcript.jsonl') : '';
    const tasksDir = cid ? join(appData, 'brain', cid, '.system_generated', 'tasks') : '';
    const tp = isCoord ? parentTp : (tpPath ? parseTranscriptFile(tpPath) : null);
    if (tp?.mtimeMs) latestMtime = Math.max(latestMtime, tp.mtimeMs);

    const sums = isCoord ? sumSteps(tp, minCoordStep, maxCoordStep) : sumSteps(tp);
    const bridged = isCoord ? sumCodexBridges(tp, '', minCoordStep, maxCoordStep) : sumCodexBridges(tp, tasksDir);
    if (bridged._extraMtimeMs) latestMtime = Math.max(latestMtime, bridged._extraMtimeMs);

    let state = 'waiting';
    if (mInfo.killed || mInfo.phase === 'KILLED') {
      state = 'killed';
    } else if (mInfo.wake_mode === 'working' && tp?.inferredRunning) {
      state = 'working';
    } else if (isCoord) {
      const recentlyActive = tp?.mtimeMs && Date.now() - tp.mtimeMs < 12000;
      if (tp?.inferredRunning || (mInfo.wake_mode === 'working' && recentlyActive)) {
        state = 'working';
      } else {
        state = allWorkersKilled ? 'done' : 'waiting';
      }
    }

    const lastRead = Number(mInfo.last_read_seq) || 0;
    const unread = Math.max(0, board.head - lastRead);
    const lp = lastPostByAgent.get(mName);
    const role = isCoord ? 'coordinator' : (/^(narrator|monitor)(?:-\d+)?$/.test(mName) ? mName.split('-')[0] : String(mInfo.role || 'worker'));

    let cbTurns = 0;
    let cbIn = 0;
    let cbCache = 0;
    let cbOut = 0;
    let primaryCbModel = '';
    let primaryCbWeight = -1;
    const modelSlices = [];
    if (sums.turns > 0 || sums.input_tokens > 0 || sums.output_tokens > 0) {
      modelSlices.push({
        model,
        tier: classifyTier(model, isCoord ? role : 'shell', isCoord ? mName : 'shell'),
        turns: sums.turns,
        input_tokens: sums.input_tokens,
        cache_read_tokens: sums.cache_read_tokens,
        output_tokens: sums.output_tokens,
      });
    }
    for (const [cbModel, cbSums] of bridged.entries()) {
      cbTurns += cbSums.turns;
      cbIn += cbSums.input_tokens;
      cbCache += cbSums.cache_read_tokens;
      cbOut += cbSums.output_tokens;
      const w = cbSums.input_tokens + cbSums.output_tokens;
      if (w > primaryCbWeight) {
        primaryCbWeight = w;
        primaryCbModel = cbModel;
      }
      modelSlices.push({
        model: cbModel,
        tier: classifyTier(cbModel, role, mName),
        turns: cbSums.turns,
        input_tokens: cbSums.input_tokens,
        cache_read_tokens: cbSums.cache_read_tokens,
        output_tokens: cbSums.output_tokens,
      });
    }

    const fallbackBridgeModel =
      !isCoord && !primaryCbModel && role !== 'monitor' && role !== 'narrator'
        ? (tp?.inFlightBridgeModel || briefBridgeByAgent.get(mName) || '')
        : '';
    const effectiveBridgeModel = primaryCbModel || fallbackBridgeModel;
    const promoteToCodex = !isCoord && Boolean(effectiveBridgeModel);

    const cardModel = promoteToCodex ? effectiveBridgeModel : model;
    const shellModel = promoteToCodex ? model : '';
    const combTurns = sums.turns + cbTurns;
    const combIn = sums.input_tokens + cbIn;
    const combCache = sums.cache_read_tokens + cbCache;
    const combOut = sums.output_tokens + cbOut;
    const combCtx = combIn + combCache;
    const combPct = combCtx > 0 ? (combCache * 100) / combCtx : 0;

    agents.push({
      name: mName,
      role,
      model: cardModel,
      shell_model: shellModel,
      tier: classifyTier(cardModel, role, mName),
      state,
      turns: combTurns,
      input_tokens: combIn,
      cache_read_tokens: combCache,
      output_tokens: combOut,
      cache_hit_pct: Math.round(combPct * 10) / 10,
      conversation_id: cid,
      posts: postCounts.get(mName) || 0,
      unread,
      last_post_seq: lp?.seq || 0,
      last_post_time: lp?.time || '',
      activity: state === 'working' ? (tp?.latestActivity || (promoteToCodex ? 'Running Codex…' : 'Thinking…')) : '',
      inherited: false,
      bridge_detail:
        promoteToCodex || cbTurns > 0
          ? {
              codex_turns: cbTurns,
              codex_input: cbIn,
              codex_output: cbOut,
              shell_turns: sums.turns,
              shell_input: sums.input_tokens,
            }
          : null,
      model_slices: modelSlices.length > 0 ? modelSlices : null,
    });
  }

  // Include direct non-Swarm subagents only in session-wide view (not inside a single Swarm run)
  if (!activeRun) {
    const subModelByCid = new Map();
    for (const s of parentTp?.subagents || []) {
      subModelByCid.set(s.cid, s);
    }
    const dbRows = querySubagentsFromDb(appData, swarmCid);
    const extraSubs = dbRows
      ? dbRows.filter((r) => r.conversation_id && !seenCids.has(r.conversation_id))
      : (parentTp?.subagents || [])
          .filter((s) => !seenCids.has(s.cid))
          .map((s) => ({ conversation_id: s.cid, agent_name: s.stype, status: 'done', killed: 1 }));

    for (const row of extraSubs) {
      const cid = String(row.conversation_id);
      seenCids.add(cid);
      const tpPath = join(appData, 'brain', cid, '.system_generated', 'logs', 'transcript.jsonl');
      const tp = parseTranscriptFile(tpPath);
      if (tp?.mtimeMs) latestMtime = Math.max(latestMtime, tp.mtimeMs);
      const sums = sumSteps(tp);
      const totCtx = sums.input_tokens + sums.cache_read_tokens;
      const cachePct = totCtx > 0 ? (sums.cache_read_tokens * 100) / totCtx : 0;

      const meta = subModelByCid.get(cid);
      const rawModel = meta?.smodel || 'inherit';
      const inherited = rawModel === 'inherit';
      const model = inherited && coordModel !== '-' ? `${coordModel}*` : (rawModel === 'flash' ? 'gemini-flash' : rawModel);
      const aname = String(row.agent_name || meta?.stype || 'subagent');
      const displayName = `${aname}-${cid.slice(0, 4)}`;
      const state = row.killed ? 'killed' : String(row.status || 'done').replace(/^cascade_(?:run_)?status_/i, '').toLowerCase();

      agents.push({
        name: displayName,
        role: 'subagent',
        model,
        tier: classifyTier(model, 'subagent', displayName),
        state,
        turns: sums.turns,
        input_tokens: sums.input_tokens,
        cache_read_tokens: sums.cache_read_tokens,
        output_tokens: sums.output_tokens,
        cache_hit_pct: Math.round(cachePct * 10) / 10,
        conversation_id: cid,
        posts: 0,
        unread: 0,
        last_post_seq: 0,
        last_post_time: '',
        activity: '',
        inherited,
      });
    }
  }

  return formatUnifiedPayload({
    host: 'agy',
    sessionId: swarmCid,
    title: String(activeRun?.title || roster.title || swarmCid.slice(0, 8)),
    me: meName || '',
    updatedAtMs: latestMtime,
    fullSession,
    agents,
    messages: scopedMessages,
    head: scopedHead,
    runs: resolvedRuns.map((r) => r.summary),
    activeRun: activeRun ? activeRun.id : 'all',
  });
}

function formatUnifiedPayload({
  host,
  sessionId,
  title,
  me,
  updatedAtMs,
  fullSession,
  agents,
  messages,
  head,
  runs = [],
  activeRun = 'all',
}) {
  let totalTurns = 0;
  let totalInput = 0;
  let totalCache = 0;
  let totalOutput = 0;

  for (const a of agents) {
    totalTurns += a.turns;
    totalInput += a.input_tokens;
    totalCache += a.cache_read_tokens;
    totalOutput += a.output_tokens;
  }
  const totalCtx = totalInput + totalCache;
  const cacheHitPct = totalCtx > 0 ? Math.round((totalCache * 1000) / totalCtx) / 10 : 0;

  // Rollup by clean model name (respecting split model_slices on bridged workers)
  const modelMap = new Map();
  const safeTotIn = Math.max(1, totalInput);
  const safeTotOut = Math.max(1, totalOutput);
  for (const a of agents) {
    const slices = Array.isArray(a.model_slices) && a.model_slices.length > 0 ? a.model_slices : [a];
    for (const sl of slices) {
      if (sl.turns === 0 && sl.input_tokens === 0 && sl.output_tokens === 0) continue;
      const cleanModel = String(sl.model || '-').replace(/\*$/, '');
      let b = modelMap.get(cleanModel);
      if (!b) {
        b = {
          model: cleanModel,
          tier: sl.tier === 'verify' ? 'verify' : classifyTier(cleanModel, '', ''),
          _allVerify: sl.tier === 'verify',
          agents: 0,
          turns: 0,
          input_tokens: 0,
          cache_read_tokens: 0,
          output_tokens: 0,
        };
        modelMap.set(cleanModel, b);
      } else if (sl.tier !== 'verify' && b._allVerify) {
        b._allVerify = false;
        b.tier = classifyTier(cleanModel, '', '');
      }
      b.agents += 1;
      b.turns += sl.turns;
      b.input_tokens += sl.input_tokens;
      b.cache_read_tokens += sl.cache_read_tokens;
      b.output_tokens += sl.output_tokens;
    }
  }

  const byModel = [...modelMap.values()]
    .sort((a, b) => b.input_tokens + b.output_tokens - (a.input_tokens + a.output_tokens))
    .map((r) => {
      const ctx = r.input_tokens + r.cache_read_tokens;
      return {
        ...r,
        cache_hit_pct: ctx > 0 ? Math.round((r.cache_read_tokens * 1000) / ctx) / 10 : 0,
        input_share_pct: Math.round((r.input_tokens * 1000) / safeTotIn) / 10,
        output_share_pct: Math.round((r.output_tokens * 1000) / safeTotOut) / 10,
      };
    });

  // Anomaly & optimization insights
  const anomalies = [];
  if (totalInput > 0) {
    for (const a of agents) {
      const base = a.name.split('-')[0].toLowerCase();
      if (base === 'monitor' || base === 'narrator') {
        const share = (a.input_tokens * 100) / totalInput;
        if (share >= 25 || a.turns >= 80) {
          anomalies.push({
            kind: 'daemon',
            text: `Daemon "${a.name}" ran ${a.turns} turns (${fmtCompact(a.input_tokens)} input, ${share.toFixed(1)}%). Kill idle swarms when finished.`,
          });
        }
      }
    }
    const leakedSubs = agents.filter((a) => a.role === 'subagent' && String(a.model).endsWith('*') && a.tier === 'l1');
    const leakedIn = leakedSubs.reduce((acc, a) => acc + a.input_tokens, 0);
    if (leakedSubs.length > 0 && leakedIn >= 100_000) {
      anomalies.push({
        kind: 'subagent',
        text: `${leakedSubs.length} direct subagent(s) inherited L1 "${leakedSubs[0].model}" (${fmtCompact(leakedIn)} input). Pass Model="flash" for browser/research tasks.`,
      });
    }
  }

  const etag = `${host}|${sessionId}|${activeRun}|${fullSession ? 1 : 0}|${updatedAtMs}|${totalTurns}|${totalInput}|${totalOutput}|${head}|${runs.length}`;
  return {
    etag,
    host,
    session_id: sessionId,
    title,
    me,
    full_session: Boolean(fullSession),
    active_run: activeRun,
    runs,
    updated_at_ms: updatedAtMs,
    head,
    totals: {
      agents: agents.length,
      active_agents: agents.filter((a) => a.state === 'working').length,
      waiting_agents: agents.filter((a) => a.state === 'waiting').length,
      killed_agents: agents.filter((a) => a.state === 'killed').length,
      turns: totalTurns,
      input_tokens: totalInput,
      cache_read_tokens: totalCache,
      output_tokens: totalOutput,
      cache_hit_pct: cacheHitPct,
    },
    by_model: byModel,
    anomalies,
    agents,
    messages,
  };
}

function fmtCompact(n) {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

function execFileAsync(cmd, args, opts = {}) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, opts, (err, stdout) => {
      if (err) reject(err);
      else resolve(stdout);
    });
  });
}

// ---------------------------------------------------------------------------
// Cross-Host CLI Bridge (`claude` / `codex` / Session List)
// ---------------------------------------------------------------------------

let cliSessionsCache = { at: 0, list: [] };
let cliSessionsInflight = null;

function refreshCliSessionsInBackground(appData) {
  if (cliSessionsInflight || !existsSync(SWARM_TOKENS_PY)) return;
  cliSessionsInflight = execFileAsync('python3', [SWARM_TOKENS_PY, '--list', '-n', '15', '--json'], {
    encoding: 'utf-8',
    timeout: 12000,
    maxBuffer: 2 * 1024 * 1024,
    env: { ...process.env, ANTIGRAVITY_DATA_DIR: appData },
  })
    .then((raw) => {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        cliSessionsCache = { at: Date.now(), list: parsed };
      }
    })
    .catch(() => {
      // keep previous cache on transient failure; back off retries slightly
      cliSessionsCache = { at: Date.now(), list: cliSessionsCache.list };
    })
    .finally(() => {
      cliSessionsInflight = null;
    });
}

function listRecentSessions(appData) {
  const now = Date.now();
  if (now - cliSessionsCache.at >= 30000) {
    refreshCliSessionsInBackground(appData);
  }

  const outList = [];
  const seen = new Set();

  for (const item of cliSessionsCache.list) {
    const key = `${item.host}:${item.session_id}`;
    if (!seen.has(key)) {
      seen.add(key);
      outList.push(item);
    }
  }

  // Ensure any local Swarm directories are always discoverable immediately (<5ms)
  const scan = scanLocalSwarms(appData);
  for (const s of scan.swarms) {
    const key = `agy:${s.cid}`;
    if (!seen.has(key)) {
      seen.add(key);
      outList.push({
        host: 'agy',
        session_id: s.cid,
        title: s.title,
        updated_at: new Date(s.mtimeMs).toISOString().slice(0, 16).replace('T', ' '),
      });
    }
  }

  return outList;
}

const cliInspectCache = new Map();
const cliInspectInflight = new Map();
async function inspectViaPython(appData, host, targetId, fullSession) {
  const cacheKey = `${host}|${targetId}|${fullSession ? 1 : 0}`;
  const now = Date.now();
  const hit = cliInspectCache.get(cacheKey);
  if (hit && now - hit.at < 2500) return hit.data;
  if (cliInspectInflight.has(cacheKey)) return cliInspectInflight.get(cacheKey);

  if (!existsSync(SWARM_TOKENS_PY)) return null;
  const run = (async () => {
    try {
      const args = [SWARM_TOKENS_PY, '--host', host, '--id', targetId, '--json'];
      if (fullSession) args.push('--full-session');
      const raw = await execFileAsync('python3', args, {
        encoding: 'utf-8',
        timeout: 8000,
        maxBuffer: 4 * 1024 * 1024,
        env: { ...process.env, ANTIGRAVITY_DATA_DIR: appData },
      });
    const d = JSON.parse(raw);
    const rawAgents = Array.isArray(d.agents) ? d.agents : [];
    const bridgeByBase = new Map();
    const isBridgeEntry = (a) => {
      if (!a || typeof a.name !== 'string') return false;
      const role = String(a.role || '');
      if (role === 'coordinator' || role === 'worker' || role === 'subagent' || role.startsWith('helper(')) return false;
      return /\[[^\]]+\]$/.test(a.name);
    };
    const stripBridgeTag = (name) => name.replace(/\[[^\]]+\]$/, '');
    for (const a of rawAgents) {
      if (isBridgeEntry(a)) {
        const base = stripBridgeTag(a.name);
        const arr = bridgeByBase.get(base) || [];
        arr.push(a);
        bridgeByBase.set(base, arr);
      }
    }
    const agents = [];
    for (const a of rawAgents) {
      if (isBridgeEntry(a)) continue;
      const cbs = bridgeByBase.get(a.name) || [];
      const shTurns = a.turns || 0;
      const shIn = a.input_tokens || 0;
      const shCache = a.cache_read_tokens || 0;
      const shOut = a.output_tokens || 0;
      let cbTurns = 0, cbIn = 0, cbCache = 0, cbOut = 0, topModel = '', topW = -1;
      const slices = [];
      if (shTurns > 0 || shIn > 0 || shOut > 0) {
        slices.push({
          model: a.model,
          tier: classifyTier(a.model, a.role === 'coordinator' ? a.role : 'shell', a.role === 'coordinator' ? a.name : 'shell'),
          turns: shTurns,
          input_tokens: shIn,
          cache_read_tokens: shCache,
          output_tokens: shOut,
        });
      }
      for (const cb of cbs) {
        cbTurns += cb.turns || 0;
        cbIn += cb.input_tokens || 0;
        cbCache += cb.cache_read_tokens || 0;
        cbOut += cb.output_tokens || 0;
        const w = (cb.input_tokens || 0) + (cb.output_tokens || 0);
        if (w > topW) { topW = w; topModel = cb.model; }
        slices.push({
          model: cb.model,
          tier: classifyTier(cb.model, a.role, a.name),
          turns: cb.turns || 0,
          input_tokens: cb.input_tokens || 0,
          cache_read_tokens: cb.cache_read_tokens || 0,
          output_tokens: cb.output_tokens || 0,
        });
      }
      const promote = a.role !== 'coordinator' && Boolean(topModel);
      const cardModel = promote ? topModel : a.model;
      const combIn = shIn + cbIn;
      const combCache = shCache + cbCache;
      const totCtx = combIn + combCache;
      agents.push({
        name: a.name,
        role: a.role,
        model: cardModel,
        shell_model: promote ? a.model : '',
        tier: classifyTier(cardModel, a.role, a.name),
        state: a.state,
        turns: shTurns + cbTurns,
        input_tokens: combIn,
        cache_read_tokens: combCache,
        output_tokens: shOut + cbOut,
        cache_hit_pct: totCtx > 0 ? Math.round((combCache * 1000) / totCtx) / 10 : 0,
        conversation_id: '',
        posts: 0,
        unread: 0,
        last_post_seq: 0,
        last_post_time: '',
        activity: '',
        inherited: !promote && String(a.model || '').endsWith('*'),
        bridge_detail: cbs.length > 0 ? { codex_turns: cbTurns, codex_input: cbIn, codex_output: cbOut, shell_turns: shTurns, shell_input: shIn } : null,
        model_slices: slices.length > 0 ? slices : null,
      });
    }
    const payload = formatUnifiedPayload({
      host: d.host || host,
      sessionId: d.session_id || targetId,
      title: d.title || targetId.slice(0, 8),
      me: '',
      updatedAtMs: now,
      fullSession,
      agents,
      messages: [],
      head: 0,
    });
    cliInspectCache.set(cacheKey, { at: Date.now(), data: payload });
    return payload;
    } catch {
      return hit ? hit.data : null;
    } finally {
      cliInspectInflight.delete(cacheKey);
    }
  })();
  cliInspectInflight.set(cacheKey, run);
  return run;
}

// ---------------------------------------------------------------------------
// HTTP Routes
// ---------------------------------------------------------------------------

const app = new SidecarApp();
const modelsRoot = join(PLUGIN_ROOT, 'platforms', 'codex', 'models');

const STATIC_FILES = {
  '/styles.css': ['styles.css', 'text/css; charset=utf-8'],
  '/app.js': ['app.js', 'application/javascript; charset=utf-8'],
};

const NO_CACHE_HEADERS = {
  'Cache-Control': 'no-store, no-cache, must-revalidate',
  Pragma: 'no-cache',
};

function currentAssetVersion() {
  try {
    const c = Math.trunc(statSync(join(__dirname, 'styles.css')).mtimeMs);
    const j = Math.trunc(statSync(join(__dirname, 'app.js')).mtimeMs);
    const h = Math.trunc(statSync(join(__dirname, 'index.html')).mtimeMs);
    return `${h}-${c}-${j}`;
  } catch {
    return '1';
  }
}

// Reusable warm Python workers for /models/api/* (keeps imports & simulation._PROBES hot
// and separates fast reads from slow live-probe simulations).
class SidecarReadWorker {
  constructor(name, opts = {}) {
    this.name = name;
    this.command = opts.command || 'python3';
    this.args = opts.args || ['-B', join(modelsRoot, 'sidecar_read.py'), '--worker'];
    this.proc = null;
    this.buf = '';
    this.nextId = 1;
    this.queue = [];
    this.active = null;
  }

  _failActive(child, err) {
    if (this.proc !== child) return;
    this.proc = null;
    this.buf = '';
    if (this.active) {
      const cur = this.active;
      this.active = null;
      clearTimeout(cur.timer);
      cur.reject(err);
    }
    this._pump();
  }

  _ensureProc() {
    if (this.proc && !this.proc.killed && this.proc.exitCode === null) return this.proc;
    const child = spawn(this.command, this.args, {
      stdio: ['pipe', 'pipe', 'ignore'],
    });
    this.proc = child;
    this.buf = '';
    child.stdout.setEncoding('utf-8');
    child.stdout.on('data', (chunk) => {
      if (this.proc === child) this._onData(chunk);
    });
    child.stdin.on('error', () => {});
    child.on('error', (err) => {
      this._failActive(child, err instanceof Error ? err : new Error('worker_spawn_error'));
    });
    child.on('exit', () => {
      this._failActive(child, new Error('worker_exit'));
    });
    return child;
  }

  _onData(chunk) {
    this.buf += chunk;
    let idx;
    while ((idx = this.buf.indexOf('\n')) >= 0) {
      const line = this.buf.slice(0, idx).trim();
      this.buf = this.buf.slice(idx + 1);
      if (!line || !this.active) continue;
      let msg;
      try {
        msg = JSON.parse(line);
      } catch {
        continue;
      }
      if (msg.id !== this.active.id) continue;
      const cur = this.active;
      this.active = null;
      clearTimeout(cur.timer);
      if (msg.ok && typeof msg.body === 'string') cur.resolve(msg.body);
      else cur.reject(new Error(msg.error || 'worker_error'));
      this._pump();
    }
  }

  _pump() {
    if (this.active || !this.queue.length) return;
    const item = this.queue.shift();
    const child = this._ensureProc();
    this.active = item;
    item.timer = setTimeout(() => {
      if (this.active === item) {
        this.active = null;
        if (this.proc === child) {
          this.proc = null;
          this.buf = '';
        }
        try { child.kill('SIGKILL'); } catch {}
        item.reject(new Error('worker_timeout'));
        this._pump();
      }
    }, item.timeoutMs);
    try {
      child.stdin.write(JSON.stringify({ id: item.id, endpoint: item.endpoint, query: item.query }) + '\n');
    } catch (err) {
      clearTimeout(item.timer);
      this.active = null;
      if (this.proc === child) {
        this.proc = null;
        this.buf = '';
      }
      item.reject(err);
      this._pump();
    }
  }

  call(endpoint, query, timeoutMs = 30000) {
    return new Promise((resolve, reject) => {
      const id = this.nextId++;
      this.queue.push({ id, endpoint, query, timeoutMs, resolve, reject, timer: null });
      this._pump();
    });
  }

  dispose() {
    const child = this.proc;
    this.proc = null;
    this.buf = '';
    if (this.active) {
      const cur = this.active;
      this.active = null;
      clearTimeout(cur.timer);
      cur.reject(new Error('worker_disposed'));
    }
    while (this.queue.length) {
      const queued = this.queue.shift();
      queued.reject(new Error('worker_disposed'));
    }
    if (child && !child.killed) {
      try { child.kill('SIGTERM'); } catch {}
    }
  }
}

const fastModelsWorker = new SidecarReadWorker('models-fast');
const simModelsWorker = new SidecarReadWorker('models-sim');
process.once('exit', () => {
  fastModelsWorker.dispose();
  simModelsWorker.dispose();
});

const MODELS_API_TTL_MS = {
  models: 45000,
  trends: 60000,
  simulate: 60000,
  decision: 300000,
};
const modelsApiCache = new Map();
const modelsApiInflight = new Map();

function sanitizeModelsQuery(data = {}) {
  const clean = {};
  for (const key of Object.keys(data).sort()) {
    if (key === 'refresh' || key === '_refresh') continue;
    clean[key] = data[key];
  }
  return clean;
}

function modelsCacheKey(endpoint, cleanQuery) {
  return `${endpoint}:${JSON.stringify(cleanQuery)}`;
}

function fetchModelsEndpoint(endpoint, cleanQuery) {
  const key = modelsCacheKey(endpoint, cleanQuery);
  if (modelsApiInflight.has(key)) return modelsApiInflight.get(key);
  const worker = endpoint === 'simulate' ? simModelsWorker : fastModelsWorker;
  const run = worker
    .call(endpoint, cleanQuery, 30000)
    .then((body) => {
      const entry = { at: Date.now(), fp: getCatalogFingerprint(), body };
      modelsApiCache.set(key, entry);
      // Bound cache size cleanly
      if (modelsApiCache.size > 80) {
        const oldestKey = modelsApiCache.keys().next().value;
        if (oldestKey) modelsApiCache.delete(oldestKey);
      }
      return entry;
    })
    .finally(() => {
      modelsApiInflight.delete(key);
    });
  modelsApiInflight.set(key, run);
  return run;
}

function prewarmModelsSnapshot(host) {
  if (!['agy', 'claude', 'codex'].includes(host)) return;
  const cleanQuery = { host };
  const key = modelsCacheKey('models', cleanQuery);
  const cached = modelsApiCache.get(key);
  const fp = getCatalogFingerprint();
  if (cached && cached.fp === fp && Date.now() - cached.at < MODELS_API_TTL_MS.models) return;
  fetchModelsEndpoint('models', cleanQuery).catch(() => {});
}

// Keep the native board on its existing origin. The model view never
// accepts commands, paths or execution flags from the web page.
app.page('/models', (data = {}) => {
  const host = ['agy', 'claude', 'codex'].includes(String(data.host || '')) ? String(data.host) : 'agy';
  // Start warming /models/api/models while the browser parses HTML/CSS/JS
  prewarmModelsSnapshot(host);
  const html = readFileSync(join(modelsRoot, 'index.html'), 'utf-8')
    .replace('<html lang="zh-CN">', '<html lang="zh-CN" data-sidecar>')
    .replace(/(href|src)="(styles.css|history.js|insights.js|app.js)"/g, '$1="/models/$2"')
    .replace('<head>', '<head><script src="/preload.js"></script>')
    .replace('<header class="top">', `<a href="/?tab=models&host=${encodeURIComponent(host)}" class="inline-link">返回 Swarm Mix</a><header class="top">`);
  return new Response(html, {contentType:'text/html; charset=utf-8', headers:NO_CACHE_HEADERS});
});
for (const file of ['styles.css', 'history.js', 'insights.js', 'app.js']) {
  app.api('/models/' + file, () => new Response(readFileSync(join(modelsRoot, file), 'utf-8'), {
    contentType: file.endsWith('.css') ? 'text/css; charset=utf-8' : 'application/javascript; charset=utf-8',
    headers: NO_CACHE_HEADERS
  }), 'GET');
}
for (const endpoint of ['models', 'simulate', 'trends', 'decision']) {
  app.api('/models/api/' + endpoint, async (data = {}) => {
    const force = data.refresh === '1' || data._refresh === '1';
    const cleanQuery = sanitizeModelsQuery(data);
    const key = modelsCacheKey(endpoint, cleanQuery);
    const ttl = MODELS_API_TTL_MS[endpoint] || 45000;
    const fp = getCatalogFingerprint();
    const cached = modelsApiCache.get(key);
    if (!force && cached) {
      const fresh = cached.fp === fp && Date.now() - cached.at < ttl;
      if (!fresh) {
        fetchModelsEndpoint(endpoint, cleanQuery).catch(() => {});
      }
      return new Response(cached.body, {
        status: 200,
        contentType: 'application/json; charset=utf-8',
        headers: fresh ? NO_CACHE_HEADERS : { ...NO_CACHE_HEADERS, 'X-Swarm-Stale': '1' },
      });
    }
    try {
      const entry = await fetchModelsEndpoint(endpoint, cleanQuery);
      return new Response(entry.body, {
        status: 200,
        contentType: 'application/json; charset=utf-8',
        headers: NO_CACHE_HEADERS,
      });
    } catch {
      if (cached) {
        return new Response(cached.body, {
          status: 200,
          contentType: 'application/json; charset=utf-8',
          headers: NO_CACHE_HEADERS,
        });
      }
      return new Response('{}', {
        status: 503,
        contentType: 'application/json; charset=utf-8',
        headers: NO_CACHE_HEADERS,
      });
    }
  }, 'GET');
}

app.page('/', () => {
  const ver = encodeURIComponent(currentAssetVersion());
  const html = readFileSync(join(__dirname, 'index.html'), 'utf-8')
    .replace('href="/styles.css"', `href="/styles.css?v=${ver}"`)
    .replace('src="/app.js"', `src="/app.js?v=${ver}"`);
  return new Response(html, { contentType: 'text/html; charset=utf-8', headers: NO_CACHE_HEADERS });
});

for (const [route, [fname, ctype]] of Object.entries(STATIC_FILES)) {
  app.api(
    route,
    () => new Response(readFileSync(join(__dirname, fname), 'utf-8'), { contentType: ctype, headers: NO_CACHE_HEADERS }),
    'GET'
  );
}

const capabilitiesCacheByHost = new Map();
const capabilitiesInflight = new Map();

function getCatalogFingerprint() {
  const home = homedir();
  const codexHome = process.env.CODEX_HOME?.trim() || join(home, '.codex');
  const claudeHome = process.env.CLAUDE_CONFIG_DIR?.trim() || join(home, '.claude');
  const xdg = process.env.XDG_CACHE_HOME?.trim() || join(home, '.cache');
  const stateDir = process.env.SWARM_MIX_STATE_DIR?.trim() || join(xdg, 'swarm-mix');
  const watched = [
    join(codexHome, 'models_cache.json'),
    join(codexHome, 'native-router-models.json'),
    join(codexHome, 'config.toml'),
    join(claudeHome, 'settings.json'),
    join(stateDir, 'agy_catalog_cache.json'),
    join(stateDir, 'execution-v2.sqlite'),
    join(PLUGIN_ROOT, 'skills', 'swarm-mix', 'data', 'model_priors.json'),
  ];
  return watched
    .map((p) => {
      try {
        const st = statSync(p);
        return `${Math.trunc(st.mtimeMs)}:${st.size}`;
      } catch {
        return '0';
      }
    })
    .join('|');
}

function fetchCapabilitiesAsync(reqHost, force) {
  const inflightKey = `${reqHost}:${force ? '1' : '0'}`;
  if (capabilitiesInflight.has(inflightKey)) {
    return capabilitiesInflight.get(inflightKey);
  }
  const run = (async () => {
    try {
      const args = [MODEL_ROUTER_PY, '--host', reqHost];
      if (force) args.push('--refresh-agy');
      const raw = await execFileAsync('python3', args, {
        encoding: 'utf-8',
        timeout: 18000,
        maxBuffer: 2 * 1024 * 1024,
      });
      const parsed = JSON.parse(raw);
      const payload = { ok: true, ...parsed };
      capabilitiesCacheByHost.set(reqHost, {
        at: Date.now(),
        fp: getCatalogFingerprint(),
        payload,
      });
      // Quietly prewarm /models/api/models so opening the detail view is instant
      setTimeout(() => prewarmModelsSnapshot(reqHost), 200);
      return payload;
    } catch {
      const prev = capabilitiesCacheByHost.get(reqHost);
      return prev ? prev.payload : { ok: false, host: reqHost, pools: {}, recommendations: {}, models: [] };
    } finally {
      capabilitiesInflight.delete(inflightKey);
    }
  })();
  capabilitiesInflight.set(inflightKey, run);
  return run;
}

app.api('/api/capabilities', async (data = {}) => {
  const reqHost = ['agy', 'claude', 'codex'].includes(String(data.host || '')) ? String(data.host) : 'agy';
  const force = data.refresh === '1';
  const now = Date.now();
  const fp = getCatalogFingerprint();
  const cached = capabilitiesCacheByHost.get(reqHost);
  if (!force && cached?.payload) {
    const fresh = cached.fp === fp && now - cached.at < 60000;
    if (!fresh) {
      // Stale-while-revalidate: serve immediately and refresh in background
      fetchCapabilitiesAsync(reqHost, false);
    }
    return cached.payload;
  }
  if (!existsSync(MODEL_ROUTER_PY)) {
    return { ok: false, host: reqHost, pools: {}, recommendations: {}, models: [] };
  }
  return fetchCapabilitiesAsync(reqHost, force);
}, 'GET');

app.api('/api/sessions', () => {
  const appData = findAppDataDir();
  return { sessions: listRecentSessions(appData) };
}, 'GET');

app.api('/api/state', async (data = {}) => {
  const appData = findAppDataDir();
  const fullSession = data.fullSession === '1' || data.fullSession === 'true';
  const reqTarget = typeof data.target === 'string' ? data.target.trim() : '';
  const reqRun = typeof data.run === 'string' ? data.run.trim() : 'all';
  const paneConv = typeof data.conversationId === 'string' && data.conversationId
    ? data.conversationId
    : (app.config?.conversationId || '');

  let snap = null;

  if (reqTarget && reqTarget !== 'auto') {
    const [tHost, tId] = reqTarget.includes(':') ? reqTarget.split(':', 2) : ['agy', reqTarget];
    if (ID_RE.test(tId)) {
      if (tHost === 'agy') {
        snap = buildAgySwarmSnapshot(appData, tId, paneConv === tId ? 'coordinator' : '', fullSession, reqRun);
      }
      if (!snap && (tHost === 'agy' || tHost === 'claude' || tHost === 'codex')) {
        snap = await inspectViaPython(appData, tHost, tId, fullSession);
      }
    }
  } else {
    // Auto mode: resolve current conversation's Swarm first; if none, fall back to latest Swarm
    if (paneConv && ID_RE.test(paneConv)) {
      const directMembers = join(appData, 'brain', paneConv, '.system_generated', 'swarm', 'members.json');
      if (existsSync(directMembers)) {
        snap = buildAgySwarmSnapshot(appData, paneConv, 'coordinator', fullSession, reqRun);
      } else {
        const scan = scanLocalSwarms(appData);
        const owner = scan.byWorker.get(paneConv);
        if (owner) {
          snap = buildAgySwarmSnapshot(appData, owner.swarmCid, owner.memberName, fullSession, reqRun);
        }
      }
    }
    // If current conversation has no Swarm yet, show most recent local Swarm with a fallback flag
    if (!snap) {
      const scan = scanLocalSwarms(appData);
      if (scan.swarms.length > 0) {
        snap = buildAgySwarmSnapshot(appData, scan.swarms[0].cid, '', fullSession, reqRun);
        if (snap) snap = { ...snap, is_fallback_latest: true };
      }
    }
  }

  const assetVer = currentAssetVersion();
  if (!snap) {
    return { conversationId: paneConv || null, found: false, asset_version: assetVer };
  }
  if (data.etag && data.etag === snap.etag) {
    return { conversationId: paneConv || null, found: true, unchanged: true, etag: snap.etag, asset_version: assetVer };
  }
  return { conversationId: paneConv || null, found: true, asset_version: assetVer, ...snap };
}, 'GET');

export {
  SidecarReadWorker,
  parseTranscriptFile,
  parseBoardFile,
  resolveSwarmRuns,
  buildAgySwarmSnapshot,
};

if (!process.env.SWARM_BOARD_NO_AUTORUN) {
  const SELF_PATH = fileURLToPath(import.meta.url);
  watchFile(SELF_PATH, { interval: 2000 }, (curr, prev) => {
    if (curr.mtimeMs !== prev.mtimeMs) process.exit(0);
  });

  app.run();
}
