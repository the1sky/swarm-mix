"""Regression tests for Swarm Board sidecar worker, multi-run parsing, and frontend guards."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
MODELS_DIR = REPO_ROOT / "platforms" / "codex" / "models"
MAIN_MJS = REPO_ROOT / "sidecars" / "swarm_board" / "main.mjs"
BOARD_APP_JS = REPO_ROOT / "sidecars" / "swarm_board" / "app.js"
MODELS_APP_JS = REPO_ROOT / "platforms" / "codex" / "models" / "app.js"

sys.path.insert(0, str(MODELS_DIR))
import sidecar_read  # noqa: E402


class SidecarReadWorkerLoopTest(unittest.TestCase):
    def test_worker_loop_isolates_stray_stdout_prints(self):
        def fake_read(endpoint, query):
            print("NOISY DEBUG PRINT WITHOUT NEWLINE", end="")
            print("SECOND LINE")
            if endpoint == "fail":
                raise ValueError("bad query")
            return {"endpoint": endpoint, "host": query.get("host")}

        reqs = "\n".join([
            json.dumps({"id": 1, "endpoint": "models", "query": {"host": "agy"}}),
            json.dumps({"id": 2, "endpoint": "fail", "query": {}}),
            json.dumps({"id": 3, "endpoint": "models", "query": {"host": "codex"}}),
        ]) + "\n"
        fake_in = io.StringIO(reqs)
        fake_out = io.StringIO()
        fake_err = io.StringIO()

        with patch.object(sidecar_read, "read", side_effect=fake_read), \
             patch.object(sys, "stdin", fake_in), \
             patch.object(sys, "stdout", fake_out), \
             patch.object(sys, "stderr", fake_err):
            sidecar_read._worker_loop()

        lines = [line for line in fake_out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        r1, r2, r3 = [json.loads(line) for line in lines]
        self.assertEqual(r1["id"], 1)
        self.assertTrue(r1["ok"])
        self.assertEqual(json.loads(r1["body"]), {"endpoint": "models", "host": "agy"})
        self.assertEqual(r2, {"id": 2, "ok": False, "error": "bad query"})
        self.assertEqual(r3["id"], 3)
        self.assertTrue(r3["ok"])
        self.assertIn("NOISY DEBUG PRINT", fake_err.getvalue())


@unittest.skipUnless(shutil.which("node"), "node is required for sidecar JS tests")
class SwarmBoardNodeTests(unittest.TestCase):
    def _run_node(self, script, env_extra=None):
        env = {**os.environ, "SWARM_BOARD_NO_AUTORUN": "1"}
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            self.fail(f"node test failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return proc.stdout

    def test_sidecar_read_worker_timeout_does_not_reject_next_call_and_handles_spawn_error(self):
        fake_worker_code = """
import sys, json, time
for raw in sys.stdin:
    req = json.loads(raw)
    if req["endpoint"] == "hang":
        time.sleep(5)
    out = {"id": req["id"], "ok": True, "body": json.dumps({"echo": req["query"]})}
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
"""
        with tempfile.TemporaryDirectory() as td:
            worker_py = Path(td) / "fake_worker.py"
            worker_py.write_text(fake_worker_code, encoding="utf-8")
            script = f"""
import assert from 'node:assert/strict';
import {{ SidecarReadWorker }} from {json.dumps(MAIN_MJS.as_uri())};

// 1. Timeout on first call must not let old child exit reject the second call
const w = new SidecarReadWorker('test-timeout', {{
  command: 'python3',
  args: ['-u', {json.dumps(str(worker_py))}],
}});
try {{
  const p1 = w.call('hang', {{ n: 1 }}, 120);
  const p2 = w.call('ok', {{ n: 2 }}, 5000);
  const p3 = w.call('ok', {{ n: 3 }}, 5000);
  await assert.rejects(p1, /worker_timeout/);
  const r2 = JSON.parse(await p2);
  const r3 = JSON.parse(await p3);
  assert.deepEqual(r2, {{ echo: {{ n: 2 }} }});
  assert.deepEqual(r3, {{ echo: {{ n: 3 }} }});
}} finally {{
  w.dispose();
}}

// 2. Missing executable must reject cleanly instead of crashing Node
const bad = new SidecarReadWorker('test-enoent', {{
  command: '/nonexistent/binary/does-not-exist-xyz',
  args: [],
}});
await assert.rejects(bad.call('ok', {{}}, 2000), /ENOENT|worker_/);
bad.dispose();
"""
            self._run_node(script)

    def test_multi_run_closes_previous_endstep_and_attributes_reused_workers(self):
        with tempfile.TemporaryDirectory() as td:
            app_data = Path(td)
            cid = "conv-multi-run-001"
            swarm_dir = app_data / "brain" / cid / ".system_generated" / "swarm"
            logs_dir = app_data / "brain" / cid / ".system_generated" / "logs"
            swarm_dir.mkdir(parents=True)
            logs_dir.mkdir(parents=True)

            # Back-to-back Swarm runs with NO USER_INPUT in between and reused worker name "verifier"
            transcript_lines = [
                {"step_index": 1, "type": "USER_INPUT", "created_at": "2026-12-13T10:00:00Z"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-13T10:00:01Z",
                    "input_tokens": 1000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                    "tool_calls": [
                        {"name": "swarm", "args": {"action": "title", "title": "Run One"}},
                        {"name": "swarm", "args": {"action": "add", "name": "verifier"}},
                    ],
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-13T10:00:20Z",
                    "input_tokens": 500,
                    "cache_read_tokens": 0,
                    "output_tokens": 50,
                    "tool_calls": [
                        {"name": "swarm", "args": {"action": "kill", "name": "verifier"}},
                    ],
                },
                # Immediately start Run Two (no USER_INPUT in between!) and reuse "verifier"
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-13T10:05:00Z",
                    "input_tokens": 9000,
                    "cache_read_tokens": 0,
                    "output_tokens": 900,
                    "tool_calls": [
                        {"name": "swarm", "args": {"action": "title", "title": "Run Two"}},
                        {"name": "swarm", "args": {"action": "add", "name": "verifier"}},
                    ],
                },
            ]
            (logs_dir / "transcript.jsonl").write_text(
                "\n".join(json.dumps(x) for x in transcript_lines) + "\n",
                encoding="utf-8",
            )

            members = {
                "title": "Run Two",
                "members": {
                    "coordinator": {"role": "coordinator", "model": "claude-opus-5-5-high", "conversation_id": cid},
                    "verifier": {"role": "worker", "model": "gemini-4-carbon-medium", "conversation_id": "worker-cid-2"},
                },
            }
            (swarm_dir / "members.json").write_text(json.dumps(members), encoding="utf-8")

            board_lines = [
                {"seq": 1, "agent": "coordinator", "time": "2026-12-13T10:00:02Z", "text": "@verifier check run 1"},
                {"seq": 2, "agent": "verifier", "time": "2026-12-13T10:00:10Z", "text": "run 1 clean"},
                {"seq": 3, "agent": "coordinator", "time": "2026-12-13T10:05:02Z", "text": "@verifier check run 2"},
                {"seq": 4, "agent": "verifier", "time": "2026-12-13T10:05:10Z", "text": "run 2 clean"},
            ]
            (swarm_dir / "board.jsonl").write_text(
                "\n".join(json.dumps(x) for x in board_lines) + "\n",
                encoding="utf-8",
            )

            script = f"""
import assert from 'node:assert/strict';
import {{ buildAgySwarmSnapshot }} from {json.dumps(MAIN_MJS.as_uri())};

const snapAll = buildAgySwarmSnapshot({json.dumps(str(app_data))}, {json.dumps(cid)}, 'coordinator', false, 'all');
assert.equal(snapAll.runs.length, 2);
assert.equal(snapAll.runs[0].title, 'Run One');
assert.equal(snapAll.runs[1].title, 'Run Two');

const snapRun1 = buildAgySwarmSnapshot({json.dumps(str(app_data))}, {json.dumps(cid)}, 'coordinator', false, 'run-1');
const snapRun2 = buildAgySwarmSnapshot({json.dumps(str(app_data))}, {json.dumps(cid)}, 'coordinator', false, 'run-2');

// Run 1 must only include Run 1 coordinator tokens (1000 + 500 = 1500), NOT Run 2's 9000!
const coord1 = snapRun1.agents.find((a) => a.name === 'coordinator');
const coord2 = snapRun2.agents.find((a) => a.name === 'coordinator');
assert.equal(coord1.input_tokens, 1500);
assert.equal(coord2.input_tokens, 9000);

// Reused "verifier" board messages must stay in their respective runs
assert.deepEqual(snapRun1.messages.map((m) => m.seq), [1, 2]);
assert.deepEqual(snapRun2.messages.map((m) => m.seq), [3, 4]);
"""
            self._run_node(script)

    def test_frontend_poll_race_guard_and_sender_reset(self):
        script = f"""
import assert from 'node:assert/strict';
import {{ readFileSync }} from 'node:fs';
import vm from 'node:vm';

const appSrc = readFileSync({json.dumps(str(BOARD_APP_JS))}, 'utf-8');
const elements = new Map();
function makeEl(id) {{
  const listeners = new Map();
  const el = {{
    id,
    value: '',
    checked: true,
    hidden: false,
    disabled: false,
    textContent: '',
    innerHTML: '',
    dataset: {{}},
    classList: {{ add(){{}}, remove(){{}} }},
    attributes: new Map(),
    setAttribute(k, v) {{ this.attributes.set(k, String(v)); }},
    getAttribute(k) {{ return this.attributes.get(k) ?? null; }},
    removeAttribute(k) {{ this.attributes.delete(k); }},
    addEventListener(type, fn) {{
      const list = listeners.get(type) || [];
      list.push(fn);
      listeners.set(type, list);
    }},
    dispatch(type, ev = {{}}) {{
      for (const fn of listeners.get(type) || []) fn({{ target: el, ...ev }});
    }},
    querySelector() {{ return makeEl(id + ':child'); }},
    scrollIntoView() {{}},
  }};
  elements.set(id, el);
  return el;
}}

const requiredIds = [
  'session-select', 'run-bar', 'run-select', 'run-prev', 'run-next', 'scope-btn',
  'bar-mode-in', 'bar-mode-out', 'sort-burn', 'sort-status', 'show-killed',
  'board-search', 'board-author', 'board-follow', 'board-view-stream', 'board-view-latest',
  'board-expand-all', 'empty-state', 'swarm-title', 'live-pill', 'live-label', 'meta-line',
  'badge-tokens', 'badge-members', 'badge-board', 'badge-models', 'fallback-banner',
  'anomalies-box', 'kpi-input', 'kpi-input-sub', 'kpi-cache', 'kpi-cache-pct',
  'kpi-output', 'kpi-turns', 'kpi-agents-sub', 'tier-stack-bar', 'tier-legend',
  'tier-tbody', 'show-killed-text', 'members-list', 'board-feed', 'panel-tokens',
  'panel-members', 'panel-board', 'panel-models', 'full-models', 'cap-refresh-btn',
];
for (const id of requiredIds) makeEl(id);
const panelsGrid = makeEl('panels-grid');

const storage = new Map();
const pendingState = [];
let scheduledTimers = 0;

const sandbox = {{
  URLSearchParams,
  console,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Map,
  Set,
  JSON,
  Promise,
  encodeURIComponent,
  setTimeout(fn) {{ scheduledTimers += 1; return scheduledTimers; }},
  clearTimeout() {{}},
  requestAnimationFrame(fn) {{ fn(); }},
  location: {{ search: '', reload() {{}} }},
  sessionStorage: {{
    getItem(k) {{ return storage.has(k) ? storage.get(k) : null; }},
    setItem(k, v) {{ storage.set(k, String(v)); }},
  }},
  MutationObserver: class {{ observe() {{}} }},
  getComputedStyle() {{ return {{ backgroundColor: 'rgb(0, 0, 0)', getPropertyValue: () => '' }}; }},
  document: {{
    documentElement: {{ dataset: {{}}, style: {{}} }},
    body: {{}},
    getElementById(id) {{ return elements.get(id) || makeEl(id); }},
    querySelector(sel) {{ return sel === '.panels-grid' ? panelsGrid : null; }},
    querySelectorAll() {{ return []; }},
    createElement() {{ return {{ width: 0, height: 0, getContext: () => null }}; }},
    addEventListener() {{}},
  }},
  window: {{
    addEventListener() {{}},
    matchMedia: () => ({{ matches: true, addEventListener() {{}} }}),
    sidecar: {{ conversationId: 'conv-1' }},
  }},
  fetch(url) {{
    if (url.startsWith('/api/state')) {{
      return new Promise((resolve) => {{
        pendingState.push({{ url, resolve }});
      }});
    }}
    return Promise.resolve({{ ok: true, json: async () => ({{ sessions: [], ok: false }}) }});
  }},
}};
sandbox.globalThis = sandbox;
vm.runInNewContext(appSrc, sandbox);

// First poll is in-flight for target=auto
assert.equal(pendingState.length, 1);
assert.match(pendingState[0].url, /target=auto/);

// User selects a sender filter in session A, then switches session-select to agy:sess-B
elements.get('board-author').value = 'old-worker';
elements.get('board-author').dispatch('change');
elements.get('session-select').value = 'agy:sess-B';
elements.get('session-select').dispatch('change');

assert.equal(pendingState.length, 2);
assert.match(pendingState[1].url, /target=agy%3Asess-B/);

// Resolve the NEWER request first (sess-B)
pendingState[1].resolve({{
  ok: true,
  json: async () => ({{
    found: true, etag: 'etag-B', host: 'agy', session_id: 'sess-B', title: 'Session B',
    active_run: 'all', runs: [], updated_at_ms: Date.now(), totals: {{ agents: 1 }},
    by_model: [], anomalies: [],
    agents: [{{ name: 'worker-b', role: 'worker', model: 'gpt-6', state: 'done', turns: 1, input_tokens: 10, cache_read_tokens: 0, output_tokens: 5, cache_hit_pct: 0 }}],
    messages: [{{ seq: 1, agent: 'worker-b', text: 'hello from B', time: '10:00:00', mentions: [] }}],
  }}),
}});
await new Promise((r) => setTimeout(r, 10));

assert.equal(elements.get('swarm-title').textContent, 'Session B');
assert.match(elements.get('board-feed').innerHTML, /hello from B/);

// Now resolve the STALE first request (target=auto / Session A) out of order!
const timersBeforeStale = scheduledTimers;
pendingState[0].resolve({{
  ok: true,
  json: async () => ({{
    found: true, etag: 'etag-A', host: 'agy', session_id: 'sess-A', title: 'STALE Session A',
    active_run: 'all', runs: [], updated_at_ms: Date.now(), totals: {{ agents: 1 }},
    by_model: [], anomalies: [], agents: [], messages: [],
  }}),
}});
await new Promise((r) => setTimeout(r, 10));

// Title, cache for sess-B, and timer count must NOT be clobbered by stale response
assert.equal(elements.get('swarm-title').textContent, 'Session B');
const cachedB = JSON.parse(storage.get('sm:snap:conv-1:agy:sess-B:all:0'));
assert.equal(cachedB.data.title, 'Session B');
assert.equal(scheduledTimers, timersBeforeStale);
"""
        self._run_node(script)


if __name__ == "__main__":
    unittest.main()
