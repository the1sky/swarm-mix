"""Local fake inference workers and one-use continuation tickets."""

import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platforms/codex/models"))
import planner
import mixed

FAKE = """
import json,sys,time
mode=sys.argv[1]
if mode=='timeout':
    time.sleep(30)
print(json.dumps({'event':'init','conversation_id':'session','init':{'model':mode}}),flush=True)
for n,line in enumerate(sys.stdin,1):
    if mode=='exit':
        break
    if mode=='malformed':
        print('bad',flush=True)
        continue
    packet=json.loads(line)
    text=packet['message']['content'][0]['text']
    print(json.dumps({'event':'step_update'}))
    print(json.dumps({'event':'result','result':{'status':'SUCCESS',
          'conversation_id':'session' if mode!='foreign' else 'another',
          'usage':{'total_tokens':n,'input_tokens':n-1,'output_tokens':1},
          'response':str(n)+':'+text}}),flush=True)
"""


class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.script = Path(self.tmp.name) / "fake.py"
        self.script.write_text(FAKE)
        self.cmd = patch.object(
            planner,
            "command",
            side_effect=lambda binary, mid: [sys.executable, str(self.script), binary],
        )
        self.cmd.start()
        self.addCleanup(self.cmd.stop)
        self.sessions = planner.Sessions()
        self.addCleanup(self.sessions.close)

    def step(self, session="s", mid="demo", task="goal", cwd="repo", ticket=None, history=None):
        items = [{"type": "message", "role": "user"}]
        if ticket:
            items.extend(
                [
                    {"type": "function_call_output", "call_id": ticket},
                    {"type": "additional_tools", "role": "developer"},
                ]
            )
        state = (cwd, history or [])
        usage = {}

        def choose(answer, state):
            if ticket:
                return answer
            return {"call_id": "a", "raw": answer}

        result = self.sessions.step(
            mid, mid, session, task, {"input": items}, ("whole prompt", state), None, usage, choose
        )
        return result, usage

    def test_single_process_only_new_output_and_cleanup(self):
        first, usage = self.step()
        self.assertEqual(first["raw"], "1:whole prompt")
        self.assertEqual(usage["tokens"], 1)
        worker = self.sessions.parked["a"][2]
        result, usage = self.step(ticket="a", history=[{"output": "observed"}])
        self.assertTrue(result.startswith("2:"))
        self.assertIn("observed", result)
        self.assertNotIn("whole prompt", result)
        self.assertEqual(usage["tokens"], 2)
        self.assertIsNotNone(worker.process.poll())
        self.assertFalse(Path(worker.folder.name).exists())
        self.assertEqual(self.sessions.parked, {})
        self.assertEqual(self.step(ticket="a", history=[{}])[0], "1:whole prompt")

    def test_no_cross_task_access(self):
        self.step()
        for change in (
            {"session": "other"},
            {"mid": "different"},
            {"task": "changed"},
            {"cwd": "elsewhere"},
            {"history": [{"old": "changed"}, {}]},
        ):
            with self.subTest(change=change):
                params = {"ticket": "a", "history": [{}], **change}
                self.assertEqual(self.step(**params)[0], "1:whole prompt")
        self.assertEqual(len(self.sessions.parked), 1)
        self.assertTrue(self.step(ticket="a", history=[{}])[0].startswith("2:"))

    def test_expiry_closed_and_exited_workers(self):
        self.step()
        worker = self.sessions.parked["a"][2]
        self.sessions.expire("a")
        self.assertIsNotNone(worker.process.poll())
        self.assertEqual(self.step(ticket="a", history=[{}])[0], "1:whole prompt")
        self.step()
        worker = self.sessions.parked["a"][2]
        worker.process.terminate()
        worker.process.wait(timeout=3)
        self.assertEqual(self.step(ticket="a", history=[{}])[0], "1:whole prompt")
        self.assertFalse(self.sessions.parked)

    def test_cancel_timeout_malformed_and_mismatch(self):
        for mode, mid, error in (
            ("demo", "wrong", ValueError),
            ("foreign", "foreign", ValueError),
            ("exit", "exit", EOFError),
            ("malformed", "malformed", ValueError),
            ("timeout", "timeout", TimeoutError),
            ("disconnected", "disconnected", ConnectionAbortedError),
        ):
            with self.subTest(mode=mode):
                worker = planner.Worker("timeout" if mode == "disconnected" else mode, mid)
                left, right = socket.socketpair()
                try:
                    if mode == "disconnected":
                        right.close()
                    with self.assertRaises(error):
                        worker.request("hello", left, 0.25 if mode == "timeout" else 3)
                finally:
                    worker.close()
                    left.close()
                    right.close()

    def test_idle_capacity(self):
        self.sessions.capacity = 0
        self.step()
        self.assertFalse(self.sessions.parked)

    def test_shutdown_cannot_repark_a_worker(self):
        worker = planner.Worker("demo", "demo")
        with self.sessions.lock:
            self.sessions.active.add(worker)
        try:
            self.sessions.close()
            self.assertFalse(self.sessions.park("late", 1, 2, worker))
            worker.process.wait(timeout=3)
            self.assertFalse(self.sessions.parked)
        finally:
            worker.close()

    def test_bad_init_is_transport_failure(self):
        with self.assertRaisesRegex(RuntimeError, "mismatched"):
            self.step(mid="foreign")
        self.assertFalse(self.sessions.active)
        self.assertFalse(self.sessions.parked)

    def test_pipe_setup_failure_closes_process(self):
        original = planner.Worker.close
        closed = []

        def cleanup(w):
            original(w)
            closed.append(w.process.poll())

        with (
            patch.object(planner.Worker, "close", cleanup),
            patch.object(os, "set_blocking", side_effect=OSError),
        ):
            with self.assertRaises(OSError):
                planner.Worker("demo", "demo")
        self.assertEqual(len(closed), 1)
        self.assertIsNotNone(closed[0])

    def test_safe_command(self):
        self.cmd.stop()
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(os, "access", return_value=True),
            patch.dict(os.environ, {"SWARM_MIX_LOAD_AGY_MCP": "0"}),
        ):
            cmd = planner.command("agy", "test")
            self.assertEqual(cmd[0], "/usr/bin/sandbox-exec")
            self.assertIn("deny file-read-data", cmd[2])
            self.assertIn("mcp_config", cmd[2])
            self.assertIn("--sandbox", cmd)
            os.environ["SWARM_MIX_LOAD_AGY_MCP"] = "1"
            self.assertEqual(planner.command("agy", "test")[0], "agy")

    def test_context_room_for_real_reported_baseline(self):
        base = {"models": [{"slug": "gpt-test", "context_window": 128000}]}
        new = mixed.build_catalog(base, {"swarm/claude-test": {"medium": "claude-test-medium"}})
        self.assertGreater(new["models"][1]["auto_compact_token_limit"], 35000)
        self.assertEqual(new["models"][0], base["models"][0])
