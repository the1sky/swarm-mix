import importlib.util
import unittest
from pathlib import Path


DISPATCH_PATH = Path(__file__).resolve().parents[1] / "platforms/codex/models/dispatch.py"
SPEC = importlib.util.spec_from_file_location("codex_models_dispatch", DISPATCH_PATH)
dispatch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dispatch)


def make_plan(task, primary, fallback=None):
    return {
        "models": [
            {"id": variant, "channel": "native"}
            for variant in (primary, fallback)
            if variant is not None
        ],
        "recommendations": {
            task: {"recommended_model": primary, "fallback_model": fallback},
        },
    }


def catalog_entry(model, *efforts):
    return {"id": model, "efforts": list(efforts), "hidden": False}


class TestCodexDispatch(unittest.TestCase):
    def test_scout_uses_role_low_effort_for_same_model_recommended_at_medium(self):
        plan = make_plan("scout_daemon", "gpt-6-luna (medium)")
        catalog = [catalog_entry("gpt-6-luna", "low", "medium")]
        profiles = {"fast-scout": {"model": "gpt-6-luna", "effort": "low"}}

        selection = dispatch.select_dispatches(plan, catalog, profiles)["scout_daemon"]

        self.assertEqual(selection["agent_type"], "fast-scout")
        self.assertEqual(selection["model"], "gpt-6-luna")
        self.assertEqual(selection["effort"], "low")
        self.assertEqual(selection["basis"], "primary")

    def test_backend_uses_route_fallback_when_primary_has_no_eligible_role(self):
        plan = make_plan("backend_refactor", "gpt-6.2-sol (medium)", "gpt-6-luna (medium)")
        for primary_in_catalog in (True, False):
            with self.subTest(primary_in_catalog=primary_in_catalog):
                catalog = [catalog_entry("gpt-6-luna", "medium")]
                profiles = {"luna-worker": {"model": "gpt-6-luna", "effort": "medium"}}
                if primary_in_catalog:
                    catalog.append(catalog_entry("gpt-6.2-sol", "medium"))
                else:
                    profiles["std-author"] = {"model": "gpt-6.2-sol", "effort": "medium"}

                selection = dispatch.select_dispatches(plan, catalog, profiles)["backend_refactor"]

                self.assertEqual(selection["agent_type"], "luna-worker")
                self.assertEqual(selection["model"], "gpt-6-luna")
                self.assertEqual(selection["effort"], "medium")
                self.assertEqual(selection["basis"], "fallback")

    def test_readable_catalog_without_role_model_or_effort_is_unavailable(self):
        plan = make_plan("backend_refactor", "gpt-6.2-sol (medium)")
        profiles = {"std-author": {"model": "gpt-6.2-sol", "effort": "medium"}}
        catalogs = {
            "missing model": [catalog_entry("gpt-6-luna", "medium")],
            "missing effort": [catalog_entry("gpt-6.2-sol", "low")],
        }
        for condition, catalog in catalogs.items():
            with self.subTest(condition=condition):
                selection = dispatch.select_dispatches(plan, catalog, profiles)["backend_refactor"]

                self.assertEqual(selection["catalog_status"], "checked")
                self.assertEqual(selection["basis"], "unavailable")
                self.assertNotIn("agent_type", selection)
                self.assertNotIn("model", selection)
                self.assertNotIn("effort", selection)

    def test_monitor_does_not_use_fast_scout_profile(self):
        plan = make_plan("scout_daemon", "gpt-6-luna (medium)")
        catalog = [catalog_entry("gpt-6-luna", "low", "medium")]
        profiles = {"fast-scout": {"model": "gpt-6-luna", "effort": "low"}}

        selection = dispatch.select_dispatches(plan, catalog, profiles)["monitor"]

        self.assertEqual(selection["basis"], "unavailable")
        self.assertNotIn("agent_type", selection)
