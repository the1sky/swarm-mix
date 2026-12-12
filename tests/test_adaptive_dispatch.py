import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platforms/codex/models"))
import models_data as md
import model_router as router


def options(*names):
    return [{"model": m, "effort": "medium", "evidence": {"capability": .95}} for m in names]


class AdaptiveRouting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, {"SWARM_MIX_STATE_DIR": tmp.name, "CODEX_HOME": tmp.name,
                                     "SWARM_MIX_AGY_BIN": "none", "SWARM_MIX_CLAUDE_BIN": "none"})
        env.start()
        self.addCleanup(env.stop)
        self.cfg = {"interval": 3, "per_day": 3}
        self.pool = options("incumbent", "new-c", "new-a", "new-b")
        router.record_run("baseline", "frontend_ui", "incumbent", "medium", "native:openai", "success")

    def test_dynamic_six_dimensions(self):
        profile = {"weights": {"throughput_efficiency": .4, "algorithm_state": .2}}
        def policy(rows=(), **args):
            result = router.dimension_policy(profile, args, rows, {}, 1000)
            self.assertEqual(set(result["weights"]), {"fit","quality","reliability","latency","cost","capacity"})
            self.assertAlmostEqual(sum(result["weights"].values()), 1)
            return result["weights"]
        base = policy()
        self.assertGreater(policy(risk="high")["quality"], base["quality"])
        self.assertGreater(policy(deadline_seconds=5)["latency"], base["latency"])
        self.assertGreater(policy(max_cost_units=.15)["cost"], base["cost"])
        self.assertGreater(policy(complexity=1)["fit"], base["fit"])
        rows = [{"status": "success", "verdict": "reworked", "finished": 998}] * 20
        self.assertGreater(policy(rows)["quality"], base["quality"])
        self.assertLessEqual(policy(rows)["quality"], 1.2 * base["quality"])
        self.assertEqual(policy([{"status":"success","finished":998}])["quality"] / policy([{"status":"success","finished":998}])["fit"],
                         base["quality"]/base["fit"])

    def test_fifo_bound_and_restart(self):
        schedule = []
        for n in range(1, 10):
            # A lexically earlier newcomer cannot cut in front of the original three.
            if n == 2:
                self.pool.extend(options("a-newcomer"))
            i, info = router.reserve_trial("frontend_ui", self.pool, str(n), self.cfg, now=100)
            if info["trial"]:
                schedule.append((n, self.pool[i]["model"]))
        self.assertEqual(schedule, [(3,"new-a"),(6,"new-b"),(9,"new-c")])
        for n in range(10, 13):
            i, info = router.reserve_trial("frontend_ui", self.pool, str(n), self.cfg, now=100)
            self.assertFalse(info["trial"])
        self.assertEqual(info["reason"], "budget_exhausted")
        for n in range(13,16):
            i, info = router.reserve_trial("frontend_ui", self.pool, str(n), self.cfg, now=86500)
        self.assertEqual(self.pool[i]["model"], "a-newcomer")
        self.assertTrue(info["trial"])

    def test_duplicate_and_alias_do_not_get_new_trials(self):
        pool = options("incumbent","swarm/claude-opus-5-5","opus","claude-opus-5-5-medium")
        def claim(_):
            return router.reserve_trial("frontend_ui", pool, "one", {"interval":1})
        with ThreadPoolExecutor(4) as ex:
            outcomes = list(ex.map(claim, range(4)))
        self.assertEqual(len(set(i for i, info in outcomes)), 1)
        self.assertEqual(sum(info["reason"] == "fifo_trial" for _,info in outcomes), 1)
        router.record_run("failed","frontend_ui","opus","medium","agy-cli","timeout")
        idx, info = router.reserve_trial("frontend_ui", pool, "next", {"interval":1})
        self.assertFalse(info["trial"])
        self.assertEqual(idx, 0)

    def test_preview_risk_budget_and_static_pin(self):
        models = [{"slug": name, "supported_reasoning_levels": [{"effort":"medium"}]}
                  for name in ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.3-astra")]
        (self.home/"native-router-models.json").write_text(json.dumps({"models":models}))
        raw = [{"model":row["slug"], "supportedReasoningEfforts":[{"reasoningEffort":"medium"}]} for row in models]
        def preview(risk="low", **opts):
            with patch.object(md,"read_catalog",return_value=raw):
                return md.get_model_view(self.home, context={"risk":risk}, tasks=["frontend_ui"], **opts)["dispatches"]["frontend_ui"]
        self.assertNotIn("exploration", preview())
        self.assertEqual(preview("high",dispatch_id="high")["exploration"]["reason"], "no_trial")
        self.assertEqual(preview(dispatch_id="none",trial_budget=0)["exploration"]["reason"], "disabled")
        self.assertNotIn("exploration", preview(dispatch_id="pin",model="gpt-6.2-sol"))
        self.assertEqual(preview(dispatch_id="first")["exploration"]["eligible_dispatch"], 1)
        plan = router.compute_routing_plan("codex", context={"max_cost_units":.01})
        self.assertTrue(all(not group for group in plan["rankings"].values()))

    def test_reliable_history_reweights_only_its_task(self):
        baseline = router.compute_routing_plan("codex")["rankings"]
        for i in range(5):
            rid = f"case-{i}"
            router.record_run(rid, "frontend_ui", "incumbent", "medium", "native:openai", "success")
            router.confirm_run(rid, rid, "reworked")
        result = router.compute_routing_plan("codex")["rankings"]
        def weights(plan,task):
            return plan[task][0]["policy"]["weights"]
        self.assertEqual(weights(baseline,"backend_refactor"),weights(result,"backend_refactor"))
        self.assertGreater(weights(result,"frontend_ui")["quality"],weights(baseline,"frontend_ui")["quality"])

    def test_minimum_fit_superseded_and_quota(self):
        for flags in [{"capability":.2}, {"superseded":True}, {"trial_eligible":False}]:
            pool = options("incumbent","candidate")
            pool[1]["evidence"].update(flags)
            self.assertEqual(router.reserve_trial("frontend_ui",pool,str(flags),{"interval":1})[0],0)
