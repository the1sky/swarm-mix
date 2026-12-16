"""Synthetic native session formats; no real credentials, workspaces or vendor calls."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "swarm-mix" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import native_evidence as native
import swarm_dispatch as dispatch
import model_router as router
import journal


class HostTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(
            os.environ,
            {
                "SWARM_MIX_STATE_DIR": tmp.name,
                "CLAUDE_CONFIG_DIR": str(self.home / "claude"),
                "ANTIGRAVITY_DATA_DIR": str(self.home / "agy"),
                "CODEX_HOME": str(self.home / "codex"),
                "SWARM_MIX_AGY_BIN": "none",
                "SWARM_MIX_CODEX_BIN": "none",
                "SWARM_MIX_CLAUDE_BIN": "none",
                "SWARM_MIX_EXTERNAL_PROVIDERS": "0",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def plan(self, host="agy", **kwargs):
        return router.compute_routing_plan(host, **kwargs)

    def test_only_matching_host_history_changes_weights(self):
        for i in range(5):
            router.record_run(
                "r" + str(i), "frontend_ui", "gemini-4-carbon-medium", "medium", "native:agy", "success"
            )
            router.confirm_run("r" + str(i), "patch" + str(i), "reworked")
        for host in ("agy", "claude", "codex"):
            score = self.plan(host)["rankings"]["frontend_ui"][0]
            self.assertEqual(score["policy"]["observations"]["quality"], 5 if host == "agy" else 0)
        self.assertEqual(router.channel_host("claude:agy-cli"), "claude")
        self.assertEqual(router.channel_host("native:agy:subagent"), "agy")
        self.assertEqual(router.channel_host("native:swarm_mix"), "codex")

    def test_approved_cli_only_and_auth_disabled(self):
        plan = self.plan("claude", live_agy=["gemini-4-carbon-medium"], cli_execution=True)
        chosen, snap = dispatch.preflight(
            plan, "cross_verify", channel="auto", execute=True, blocked=["claude-cli"]
        )
        self.assertEqual(chosen["channel"], "agy-cli")
        self.assertEqual(chosen["evidence"]["execution_channel"], "claude:agy-cli")
        self.assertEqual(snap["host"], "claude")
        missing, _ = dispatch.preflight(plan, "frontend_ui", channel="claude-cli", blocked=["claude-cli"])
        self.assertEqual(missing["basis"], "unavailable")
        self.assertEqual(journal.history(), [])

    def test_dynamic_eligibility_and_trial(self):
        plan = self.plan(live_agy=["gemini-4-carbon-medium", "claude-sonnet-5-5-medium"])
        plan["exploration"]["interval"] = 1
        eligible, _ = dispatch.preflight(
            plan, "frontend_ui", context={"risk": "low"}, dispatch="one", session="root"
        )
        self.assertTrue(eligible["exploration"]["trial"])
        replay, _ = dispatch.preflight(
            plan, "frontend_ui", context={"risk": "low"}, dispatch="one", session="root"
        )
        self.assertEqual(eligible["model"], replay["model"])
        pinned, _ = dispatch.preflight(
            plan,
            "frontend_ui",
            model="claude-sonnet-5-5-medium",
            context={"risk": "low"},
            dispatch="two",
            session="root",
        )
        self.assertEqual(pinned["basis"], "pinned")
        self.assertFalse(pinned["exploration"].get("trial"))
        self.assertEqual(len(journal.history()), 2)
        self.assertEqual(journal.history()[0]["host"], "agy")

    def test_claude_real_identity_dedup_and_unrelated_task(self):
        plan = self.plan("claude", live_claude=[("sonnet", "medium")])
        dispatch.preflight(plan, "frontend_ui", session="TESTsession", dispatch="cc-a")
        p = self.home / "claude/projects/x/TESTsession/subagents/agent-worker.jsonl"
        p.parent.mkdir(parents=True)

        def row(kind, body):
            return {
                "type": kind,
                "sessionId": "TESTsession",
                "agentId": "worker",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "effort": "medium",
                "message": body,
            }

        task = row("user", {"content": "[swarm-task=frontend_ui planned=sonnet dispatch=cc-a] secret-body"})
        msg = row(
            "assistant",
            {
                "id": "msgid",
                "model": "claude-sonnet-5-5",
                "usage": {"input_tokens": 210, "output_tokens": 9},
                "stop_reason": "end_turn",
            },
        )
        p.write_text(json.dumps(row("user", {"content": "unrelated"})) + "\n" + json.dumps(msg))
        with self.assertRaises(ValueError):
            native.sync("cc-a", "worker")
        p.write_text("\n".join(json.dumps(r) for r in [task, msg, msg]))
        self.assertEqual(native.sync_pending("claude"), 1)
        self.assertEqual(native.sync_pending("claude"), 0)
        self.assertFalse(native.sync("cc-a", "worker")["recorded"])
        history = journal.history()
        self.assertEqual(history[0]["attempts"][0]["tokens"], 219)
        self.assertNotIn("secret-body", json.dumps(history))
        self.assertEqual(
            self.plan("claude")["rankings"]["frontend_ui"][0]["policy"]["observations"]["reliability"], 1
        )

    def test_agy_board_parent_and_actual_model(self):
        plan = self.plan(live_agy=["gemini-4-carbon-medium"])
        selected, _ = dispatch.preflight(plan, "frontend_ui", session="TESTsession", dispatch="ag-a")
        name = selected["task_name"]
        root = self.home / "agy/brain"
        folder = root / "TESTsession/.system_generated/swarm"
        folder.mkdir(parents=True)
        (folder / "members.json").write_text(
            json.dumps(
                {
                    "members": {
                        name: {
                            "conversation_id": "child",
                            "applied_model": "gemini-4-hydrogen-low",
                            "killed": True,
                        }
                    }
                }
            )
        )
        board = folder / "board.jsonl"
        board.write_text(json.dumps({"agent": "other", "text": "bug! LGTM!"}))
        with self.assertRaises(ValueError):
            native.sync("ag-a")
        board.write_text(
            json.dumps(
                {
                    "agent": "coordinator",
                    "kind": "brief",
                    "text": "[swarm-task=frontend_ui dispatch=ag-a] details",
                }
            )
            + "\n"
            + json.dumps({"agent": name, "text": "[swarm-complete=ag-a]\ndone"})
        )
        log = root / "child/.system_generated/logs/transcript.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "status": "DONE",
                    "input_tokens": 9,
                    "output_tokens": 3,
                }
            )
        )
        result = native.sync("ag-a")
        self.assertFalse(result["model_match"])
        self.assertEqual(result["actual"], "gemini-4-hydrogen-low")
        self.assertEqual(result["effort"], "low")
        self.assertIsNone(journal.history()[0]["attempts"][0]["verdict"])

    def test_live_alias_and_failed_execution_do_not_fake_success(self):
        plan = self.plan("claude", live_agy=["gemini-4-carbon-medium"], cli_execution=True)
        selected, _ = dispatch.preflight(
            plan, "cross_verify", channel="agy-cli", execute=True, dispatch="ag-failure"
        )
        with (
            patch.object(dispatch.agy_bridge, "run_text", side_effect=TimeoutError),
            patch("sys.stderr", io.StringIO()),
            self.assertRaises(TimeoutError),
        ):
            dispatch.execute(selected, "do not persist this input")
        result = journal.history()[0]["attempts"][0]
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["actual"], "unknown")
        self.assertEqual(result["channel"], "claude:agy-cli")
        self.assertIsNone(result["verdict"])
        self.assertNotIn("do not persist", json.dumps(result))

    def test_automatic_cli_cannot_execute_native_or_replay(self):
        native_plan = self.plan(live_agy=["gemini-4-carbon-medium"])
        result, _ = dispatch.preflight(native_plan, "frontend_ui", execute=True, channel="auto")
        self.assertEqual(result["basis"], "unavailable")
        plan = self.plan(live_agy=["gemini-4-carbon-medium"], cli_execution=True)
        result, _ = dispatch.preflight(plan, "frontend_ui", execute=True, channel="auto", dispatch="first")
        with self.assertRaises(ValueError):
            dispatch.preflight(plan, "frontend_ui", execute=True, channel="auto", dispatch="first")

        def wrong(binary, model, text, usage):
            usage["observed_model"] = "gemini-4-hydrogen-medium"
            return "wrong"

        with (
            patch.object(dispatch.agy_bridge, "run_text", side_effect=wrong),
            patch("sys.stderr", io.StringIO()),
            self.assertRaises(ValueError),
        ):
            dispatch.execute(result, "test")
        attempt = journal.history()[0]["attempts"][0]
        self.assertEqual(attempt["actual"], "gemini-4-hydrogen-medium")
        self.assertEqual(attempt["status"], "error")
