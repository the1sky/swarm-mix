import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platforms/codex/models"))
import mixed
import dispatch
import model_router as router


class TestMixedCodex(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        env = patch.dict(os.environ, {"SWARM_MIX_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_no_parent_or_system_text(self):
        request = {"input": [{"role": "developer", "content": [{"type": "input_text", "text": "private"}]},
                             {"role": "user", "content": [{"type": "input_text", "text": "old"}]},
                             {"type": "agent_message", "content": [
                                 {"type": "input_text", "text": "Message Type: NEW_TASK\nPayload:\n"},
                                 {"type": "encrypted_content", "encrypted_content": "only this task"}]}]}
        self.assertEqual(mixed.task_text(request), "only this task")
        request["input"][-1]["content"][0]["text"] = "unknown"
        with self.assertRaises(ValueError):
            mixed.task_text(request)

    def test_model_mismatch_and_cooldown(self):
        mid = "gemini-4-carbon-low"
        data = '\n'.join(json.dumps(event) for event in [
            {"event": "init", "init": {"model": mid}},
            {"event": "result", "result": {"status": "SUCCESS", "response": "yes"}}])
        self.assertEqual(mixed.parse_result(data, mid), "yes")
        for bad in ["[]", data.replace('"yes"', 'null'), data.replace('"SUCCESS"', '"ERROR"')]:
            with self.assertRaises(ValueError):
                mixed.parse_result(bad, mid)
        with self.assertRaises(ValueError):
            mixed.parse_result(data, "claude-sonnet-medium")
        mixed.report(mid, False)
        self.assertTrue(mixed.cooling(mid))
        with patch.object(time, "time", return_value=time.time() + 301):
            self.assertFalse(mixed.cooling(mid))
        mixed.report(mid, True)
        self.assertFalse(mixed.cooling(mid))

    def test_unknown_listener_rejected(self):
        with patch.object(mixed.subprocess, "check_output", return_value='"PID" = 42;'):
            with self.assertRaises(OSError):
                mixed.check_upstream()
        self.assertNotEqual(router.execution_channel("swarm_mix", "gpt-x"),
                            router.execution_channel("swarm_mix", "swarm/gemini-x"))

    def test_transport_outage_excludes_only_failed_variant_across_task_types(self):
        with patch.dict(os.environ, {"CODEX_HOME": str(self.folder), "SWARM_MIX_CLAUDE_BIN": "none",
                                     "SWARM_MIX_AGY_BIN": "none"}):
            mid = "claude-opus-5-5-medium"
            other = "claude-opus-5-5-high"
            mixed.report(mid, False)
            plan = router.compute_routing_plan("codex", live_agy=[mid, other])
            for entries in plan["rankings"].values():
                self.assertNotIn(mid, [item["id"] for item in entries])
                self.assertIn(other, [item["id"] for item in entries])
            mixed.report(mid, True)
            plan = router.compute_routing_plan("codex", live_agy=[mid, other])
            self.assertIn(mid, [item["id"] for item in plan["rankings"]["cross_verify"]])

    def test_file_review_cannot_use_text_route(self):
        model = {"channel": "native", "id": "swarm/claude-a (medium)", "vendor": "anthropic"}
        plan = {"models": [model], "task_profiles": {"cross_verify": {"require_heterogeneous_family": True}},
                "recommendations": {}, "rankings": {"cross_verify": [model]}}
        cat = [{"id": "swarm/claude-a", "efforts": ["medium"], "hidden": False}]
        self.assertEqual(dispatch.select_dispatches(plan, cat, {})["cross_verify"]["basis"], "unavailable")
        self.assertEqual(dispatch.select_dispatches(plan, cat, {}, text_only=True)["cross_verify"]["model"], "swarm/claude-a")

    def test_dynamic_role_and_complete_ranked_list(self):
        choices = [{"channel": "native", "id": f"{name} (medium)", "score": score}
                   for name, score in (("missing", 1.1), ("hidden", 1), ("new", .9), ("other", .8))]
        profile = {"tier": "l2", "preferred_effort": "medium"}
        plan = {"models": choices, "recommendations": {}, "task_profiles": {"new_task": profile},
                "rankings": {"new_task": choices}}
        catalog = [{"id": name, "efforts": ["medium"], "hidden": name == "hidden"}
                   for name in ("hidden", "new", "other")]
        selection = dispatch.select_dispatches(plan, catalog, {})["new_task"]
        self.assertEqual((selection["agent_type"], selection["model"]), ("worker", "new"))
        self.assertEqual(dispatch.select_dispatches(plan, catalog, {}, exclude=["new"])["new_task"]["model"], "other")
        self.assertEqual(dispatch.select_dispatches(plan, None, {})["new_task"]["basis"], "unavailable")
        (self.folder / "custom.toml").write_text('# swarm-mix: author\nname="special"\nmodel="new"\n'
                                               'model_reasoning_effort="medium"\ndeveloper_instructions="test"')
        roles = dispatch.read_profiles(self.folder, self.folder)
        self.assertEqual(dispatch.select_dispatches(plan, catalog, roles)["new_task"]["agent_type"], "special")

    def test_rollout_exactly_once_and_retry_is_separate(self):
        path = self.folder / "child.jsonl"
        events = [
            ("session_meta", {"parent_thread_id": "root", "id": "child", "model_provider": "swarm_mix"}),
            ("turn_context", {"turn_id": "turn", "model": "swarm/gemini-4-carbon", "effort": "medium"}),
            ("response_item", {"type": "agent_message", "content": [
                {"text": "Message Type: NEW_TASK\n"},
                {"encrypted_content": "[swarm-task=frontend_ui planned=other retry_of=original] task body"}]}),
            ("event_msg", {"type": "task_complete", "turn_id": "turn", "last_agent_message": "done",
                           "duration_ms": 2800, "completed_at": time.time()})]
        path.write_text("\n".join(json.dumps({"type": k, "payload": p}) for k, p in events))
        self.assertEqual(router.ingest_rollout(path), 1)
        self.assertEqual(router.ingest_rollout(path), 0)
        rows = router.load_evidence()[("frontend_ui", "swarm/gemini-4-carbon", "medium", "native:swarm_mix")]
        self.assertEqual((rows[0]["planned"], rows[0]["retry_of"]), ("other", "original"))
        self.assertEqual(rows[0]["elapsed"], 2.8)
        self.assertIsNone(rows[0]["verdict"])
        self.assertNotIn("task body", str(rows))

    def test_cold_start_decay_and_scope(self):
        now = time.time()
        row = {"status": "success", "finished": now, "verdict": "reworked"}
        current = router.adjustments([row], {}, now)
        old = router.adjustments([row], {}, now + 30*86400)
        self.assertLess(current["quality"], old["quality"])
        self.assertEqual(current["cost"], 0)
        self.assertEqual(current["latency"], 0)
        self.assertEqual(router.adjustments([], {}, now)["quality"], 0)
        self.assertGreater(current["reliability"], 0)
        self.assertLess(router.adjustments([{"status": "auth", "finished": now}], {}, now)["reliability"], 0)
