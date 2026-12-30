import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platforms/codex/models"))
import simulation


class ModelSimulation(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(scratch)
        self.state = self.home / "state"
        self.enterContext(patch.dict(os.environ, {
            "CODEX_HOME": scratch,
            "CLAUDE_CONFIG_DIR": scratch,
            "SWARM_MIX_STATE_DIR": str(self.state),
            "SWARM_MIX_AGY_BIN": "none",
            "SWARM_MIX_CLAUDE_BIN": "none",
            "SWARM_MIX_CODEX_BIN": "none",
            "SWARM_MIX_EXTERNAL_PROVIDERS": "0",
            "SWARM_MIX_SESSION_CATALOG": "",
        }))
        self.enterContext(patch.object(
            simulation, "_PROBES", {host: simulation._ProbeCache() for host in ("codex", "claude", "agy")}
        ))

    def test_codex_reuses_directory_and_selection_without_committing(self):
        slug = "gpt-6.2-sol"
        hidden = "gpt-6.3-astra"
        (self.home / "models_cache.json").write_text(json.dumps({
            "models": [{"slug": name, "supported_reasoning_levels": [{"effort": "medium"}]}
                       for name in (slug, hidden)]
        }), encoding="utf-8")
        raw = [{"model": name, "hidden": name == hidden, "supportedReasoningEfforts": [
            {"reasoningEffort": "medium"}]} for name in (slug, hidden)]
        with patch.object(simulation.models_data, "read_catalog", return_value=raw) as read_catalog:
            base = simulation.simulate(self.home, {"risk": "low", "author_family": " GPT "})
            exhausted = simulation.simulate(self.home, {"min_context": "1000000000", "risk": "high"})
            read_catalog.assert_called_once_with()

        self.assertEqual(base["inputs"]["author_family"], "openai")
        self.assertEqual(base["result"]["model"], slug)
        self.assertEqual(base["snapshot"]["selected"], f"{slug} (medium)")
        self.assertFalse(base["snapshot"]["trial"])
        self.assertTrue(any("目录缺失或隐藏" in row["reasons"] for row in base["snapshot"]["rows"]))
        self.assertEqual(exhausted["snapshot"]["basis"], "unavailable")
        self.assertIsNone(exhausted["snapshot"]["selected"])
        self.assertTrue(any("上下文不足" in row["reasons"] for row in exhausted["snapshot"]["rows"]))
        self.assertNotEqual(exhausted["snapshot"]["policy"]["weights"], base["snapshot"]["policy"]["weights"])
        self.assertFalse(self.state.exists())

    def test_tool_scope_does_not_grant_general_access(self):
        slug = "swarm/gemini-4-carbon"
        catalog = self.home / "mixed.json"
        self.enterContext(patch.dict(os.environ, SWARM_MIX_SESSION_CATALOG=str(catalog)))
        catalog.write_text(json.dumps({"models":[
            {"slug":slug,"supported_reasoning_levels":[{"effort":"medium"}]}]}))
        raw = [{"model":slug, "supportedReasoningEfforts":[{"reasoningEffort":"medium"}]}]
        with patch.object(simulation.models_data, "read_catalog", return_value=raw):
            for scope in ("native", "text", "scoped"):
                snap = simulation.simulate(self.home, {"scope":scope,"task":"frontend_ui"})["snapshot"]
                self.assertEqual(bool(snap["selected"]), scope!="native")
                self.assertEqual(snap["scoped_tools"], scope=="scoped")
                self.assertEqual(snap["text_only"], scope=="text")
            with self.assertRaises(ValueError):
                simulation.simulate(self.home, {"host":"agy", "scope":"scoped"})
        self.assertFalse(self.state.exists())

    def test_claude_unavailable_still_reports_weights_and_reasons(self):
        with patch.object(simulation.swarm_dispatch, "claude_ready", return_value=False) as ready:
            first = simulation.simulate(self.home, {"host": "claude"})
            second = simulation.simulate(self.home, {"host": "claude", "max_cost_units": ".01"})
            ready.assert_called_once_with()
        self.assertEqual(first["result"]["basis"], "unavailable")
        self.assertIn("Claude Code 未登录或不可用。", first["warnings"])
        for case in (first, second):
            self.assertAlmostEqual(sum(case["snapshot"]["policy"]["weights"].values()), 1)
            rows = case["snapshot"]["rows"]
            self.assertTrue(rows)
            self.assertTrue(all("通道未登录或不可用" in row["reasons"] for row in rows))
            self.assertFalse(any(row["rank"] for row in rows))
        self.assertFalse(self.state.exists())

    def test_claude_probe_refreshes_after_login(self):
        with patch.object(simulation, "monotonic", return_value=0) as now, patch.object(
            simulation.swarm_dispatch, "claude_ready", side_effect=[False, True]
        ) as ready:
            first = simulation.simulate(self.home, {"host": "claude"})
            now.return_value = 30
            recovered = simulation.simulate(self.home, {"host": "claude"})
        self.assertEqual(first["result"]["basis"], "unavailable")
        self.assertEqual(recovered["result"]["carrier"], "Agent")
        self.assertFalse(recovered["warnings"])
        self.assertEqual(ready.call_count, 2)

    def test_antigravity_uses_same_live_ids_and_enforces_author_family(self):
        google, claude = "gemini-4-carbon-medium", "claude-sonnet-5-5-medium"
        with patch.object(simulation.swarm_dispatch.agy_bridge, "discover", return_value=(
            "/isolated/agy", {"gemini": {"medium": google}, "claude": {"medium": claude}}
        )) as discover:
            result = simulation.simulate(self.home, {
                "host": "agy", "task": "cross_verify", "author_family": "gemini",
            })
            discover.assert_called_once_with()
        self.assertEqual(result["snapshot"]["selected"], claude)
        self.assertEqual(result["result"]["carrier"], "swarm.add")
        self.assertEqual({row["id"] for row in result["snapshot"]["rows"]}, {google, claude})
        rejected = next(row for row in result["snapshot"]["rows"] if row["id"] == google)
        self.assertIn("无法确认跨家族", rejected["reasons"])
        self.assertFalse(self.state.exists())

    def test_catalog_failure_remains_unknown_and_is_cached(self):
        with patch.object(simulation.models_data, "read_catalog", side_effect=OSError) as read_catalog:
            for _ in range(2):
                result = simulation.simulate(self.home, {"host": "codex", "task": "monitor"})
                self.assertEqual(result["inputs"]["task"], "monitor")
                self.assertEqual(result["result"]["catalog_status"], "unknown")
                self.assertTrue(result["snapshot"]["policy"])
                self.assertTrue(any("目录状态显示为未知" in warning for warning in result["warnings"]))
            read_catalog.assert_called_once_with()

    def test_rejects_invalid_fields_before_any_probe(self):
        invalid = {
            "host": "invalid", "task": "missing", "risk": "extreme", "complexity": "nan",
            "deadline_seconds": "inf", "max_cost_units": "0", "min_context": "-1",
            "author_family": "misspelled", "unknown": "anything",
        }
        with patch.object(simulation, "_read_catalog") as read_catalog:
            for field, value in invalid.items():
                with self.subTest(field=field), self.assertRaises(ValueError):
                    simulation.simulate(self.home, {field: value})
            with self.assertRaises(ValueError):
                simulation.simulate(self.home, {"host": "agy", "task": "monitor"})
            read_catalog.assert_not_called()


if __name__ == "__main__":
    unittest.main()
