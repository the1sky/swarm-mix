"""Trend regression coverage uses only a temporary SQLite database."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm-mix/scripts"))
import model_router as router
import trends


class TrendsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "execution-v2.sqlite"
        env = patch.dict(os.environ, {"SWARM_MIX_STATE_DIR": directory.name})
        env.start()
        self.addCleanup(env.stop)
        self.now = 20_000 * trends.DAY + 400
        clock = patch.object(trends.time, "time", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def snapshot(self, dispatch, at, *, task="frontend_ui", model="test-model", host="codex",
                 channel="native:openai", effort="medium", quality=.75, risk="low",
                 weights=None, version=None, cooling=False, has_cutoff=True):
        weights = weights or dict.fromkeys(trends.DIMENSIONS, 1 / 6)
        normalized = dict.fromkeys(trends.DIMENSIONS, .5)
        normalized["quality"] = quality
        components = {name: weights[name] * normalized[name] for name in weights}
        display = f"{model} ({effort})"
        row = {"id": display, "identity": model, "effort": effort, "channel": "native",
               "execution_channel": channel, "rank": 1, "samples": 2, "assessed": 1,
               "normalized": normalized, "components": components}
        if cooling:
            row.update(rank=None, reasons=["通道冷却"])
        else:
            row.update(score=sum(components.values()))
        snapshot = {"host": host, "rows": [row], "selected": display, "channel": "native",
                    "session": "SECRET-SESSION", "prompt": "SECRET-PROMPT",
                    "policy": {"weights": weights, "signals": {"risk": risk}}}
        if has_cutoff:
            snapshot["policy"]["as_of"] = at - 1
        if version is not None:
            snapshot["score_version"] = version
        with router.evidence_db() as db:
            db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?)",
                       (dispatch, "SECRET-SESSION", at, task, display, effort, 0, json.dumps(snapshot)))

    def run_record(self, run_id, at, *, task="frontend_ui", model="test-model", effort="medium",
                   channel="native:openai", status="success", confirmation=None, verdict="first_pass",
                   **kwargs):
        router.record_run(run_id, task, model, effort, channel, status, finished=at, **kwargs)
        if confirmation is not None:
            with patch.object(router.time, "time", return_value=confirmation):
                router.confirm_run(run_id, "SECRET-ARTIFACT", verdict)

    def test_real_snapshots_not_current_scores_and_no_future_feedback(self):
        first = self.now - 3 * trends.DAY
        last = self.now - trends.DAY
        self.snapshot("SECRET-1", first, quality=.6)
        self.snapshot("SECRET-2", last, quality=.9)
        self.run_record("SECRET-EARLY", first + 2, confirmation=last - 2,
                        elapsed=12, tokens=10, cost=.024)
        self.run_record("SECRET-LATE", last - 2, confirmation=last + 2, verdict="reworked")
        self.run_record("SECRET-UNVERIFIED", last + 3)
        self.run_record("SECRET-TIMEOUT", last + 4, status="timeout", retry_of="SECRET-1")
        self.run_record("SECRET-CANCEL", last + 5, status="cancelled")
        with patch.object(router, "compute_routing_plan", side_effect=AssertionError("live scoring")):
            report = trends.report("codex", "frontend_ui", "7")
        result = report["groups"][0]
        self.assertEqual(result["change"]["status"], "comparable")
        self.assertAlmostEqual(result["change"]["score_delta"], .05)
        self.assertEqual(result["change"]["from_at"], first)
        self.assertEqual(result["change"]["to_at"], last)
        driver = result["change"]["drivers"][0]
        self.assertEqual(driver["dimension"], "quality")
        self.assertEqual(driver["reason"], "feedback_observed")
        self.assertEqual(driver["evidence"]["verdicts"], {"first_pass": 1})
        self.assertEqual(result["quality"]["verdicts"], {"first_pass": 1, "reworked": 1})
        self.assertEqual(result["quality"]["unassessed"], 1)
        self.assertEqual(result["execution"]["success_rate"], .75)
        self.assertEqual(result["execution"]["elapsed_samples"], 1)
        self.assertEqual(result["execution"]["tokens_mean"], 10)
        self.assertEqual(result["execution"]["retries"], 1)
        self.assertEqual(result["points"][0]["quality"]["unassessed"], 1)
        self.assertNotIn("SECRET", json.dumps(report, allow_nan=False))

    def test_conditions_and_scoring_formula_are_kept_distinct(self):
        at = self.now - 2 * trends.DAY
        self.snapshot("first", at)
        weights = dict.fromkeys(trends.DIMENSIONS, .1)
        weights["quality"] = .5
        self.snapshot("later", at + trends.DAY, risk="high", weights=weights, version="six-v1")
        change = trends.report()["groups"][0]["change"]
        self.assertEqual(change["status"], "mixed_conditions")
        self.assertEqual(change["conditions_changed"], ["risk"])
        driver = change["drivers"][0]
        self.assertEqual(driver["reason"], "task_conditions_changed")
        self.assertAlmostEqual(driver["weight_effect"], driver["delta"])
        self.assertEqual(driver["metric_effect"], 0)
        self.snapshot("upgraded", at + trends.DAY + 100, version="v3")
        group = trends.report()["groups"][0]
        self.assertEqual(group["change"]["status"], "incompatible_scoring")
        self.assertTrue(group["points"][-1]["mixed_scoring"])
        self.assertIsNone(group["points"][-1]["score"])

    def test_incomplete_legacy_arithmetic_is_not_compatible(self):
        at = self.now - 2 * trends.DAY
        self.snapshot("legacy", at)
        self.snapshot("current", at + trends.DAY, version="six-v1")
        with router.evidence_db() as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM decisions WHERE id='legacy'").fetchone()[0])
            del snapshot["rows"][0]["components"]["quality"]
            db.execute("UPDATE decisions SET snapshot=? WHERE id='legacy'", (json.dumps(snapshot),))
        change = trends.report()["groups"][0]["change"]
        self.assertEqual(change["status"], "incompatible_scoring")
        self.assertEqual(change["drivers"], [])

    def test_legacy_scores_with_missing_evidence_cutoff_are_still_comparable(self):
        at = self.now - 2 * trends.DAY
        self.snapshot("legacy", at, quality=.6, has_cutoff=False)
        self.snapshot("current", at + trends.DAY, quality=.9, version="six-v1")
        self.run_record("old-run", at + 2, confirmation=at + 3)
        change = trends.report()["groups"][0]["change"]
        self.assertEqual(change["status"], "comparable")
        self.assertAlmostEqual(change["score_delta"], .05)
        driver = change["drivers"][0]
        self.assertEqual(driver["reason"], "unattributed")
        self.assertIsNone(driver["evidence"]["new_observations"])

    def test_host_task_model_effort_channel_and_window_are_separate(self):
        old = self.now - 8 * trends.DAY
        now = self.now - 5
        self.snapshot("old", old)
        self.snapshot("cooling", now, cooling=True)
        self.run_record("agy", now, channel="native:agy")
        self.run_record("claude", now, channel="claude:codex-bridge")
        self.run_record("fallback", now, model="actual-fallback", planned="test-model", retry_of="failed")
        self.run_record("alternate-effort", now, effort="high")
        self.run_record("review", now, task="cross_verify", verdict="confirmed_defect", confirmation=now + 1)
        groups = trends.report("all", "frontend_ui", 7)["groups"]
        self.assertEqual(len(groups), 5)
        self.assertEqual({group["host"] for group in groups}, {"agy", "codex", "claude"})
        fallback, _, primary = trends.report("codex", "frontend_ui", 30)["groups"]
        self.assertEqual(fallback["model"], "actual-fallback")
        self.assertEqual(fallback["change"]["status"], "insufficient_data")
        self.assertEqual(primary["points"][0]["samples"], 1)
        self.assertEqual(primary["points"][-1]["cooling"], 1)
        self.assertIsNone(primary["points"][-1]["score"])
        self.assertEqual(primary["change"]["status"], "missing_score")
        self.assertIsNone(primary["change"]["score_delta"])
        review = trends.report("codex", "cross_verify", 7)["groups"][0]["quality"]
        self.assertEqual(review["verdicts"], {"confirmed_defect": 1})
        self.assertIsNone(review["first_pass_rate"])

    def test_legacy_codex_without_host(self):
        self.snapshot("original", self.now - 30)
        with router.evidence_db() as db:
            db.execute("UPDATE decisions SET snapshot=json_remove(snapshot,'$.host')")
        self.assertEqual(len(trends.report("codex")["groups"]), 1)
        self.assertFalse(trends.report("agy")["groups"])

    def test_missing_and_read_only_storage(self):
        self.assertEqual(trends.report()["groups"], [])
        self.assertFalse(self.database.exists())
        self.snapshot("dispatch", self.now - 10)
        before = self.database.read_bytes()
        self.assertEqual(trends.report()["groups"][0]["change"]["status"], "insufficient_data")
        self.assertEqual(self.database.read_bytes(), before)
        for days in ("7.5", "90", None):
            with self.assertRaises(ValueError):
                trends.report(days=days)


if __name__ == "__main__":
    unittest.main()
