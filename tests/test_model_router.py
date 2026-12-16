import importlib.util
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
ROUTER_SCRIPT = REPO_ROOT / "skills" / "swarm-mix" / "scripts" / "model_router.py"

spec = importlib.util.spec_from_file_location("model_router", ROUTER_SCRIPT)
mr = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(mr)


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class TestModelRouterStandaloneAndAdaptive(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.agy_dir = self.root / "agy"
        self.codex_dir = self.root / "codex"
        self.claude_dir = self.root / "claude"
        for d in (self.state_dir, self.agy_dir, self.codex_dir, self.claude_dir):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _base_env(self, **extra: str) -> dict:
        env = {
            "SWARM_MIX_STATE_DIR": str(self.state_dir),
            "ANTIGRAVITY_DATA_DIR": str(self.agy_dir),
            "CODEX_HOME": str(self.codex_dir),
            "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            "SWARM_MIX_AGY_BIN": "none",
            "SWARM_MIX_CODEX_BIN": "none",
            "SWARM_MIX_CLAUDE_BIN": "none",
            "SWARM_MIX_EXTERNAL_PROVIDERS": "0",
            "OPENAI_API_KEY": "",
        }
        env.update(extra)
        return env

    def test_standalone_antigravity_zero_external_clis(self) -> None:
        with patch.dict(os.environ, self._base_env(), clear=False):
            plan = mr.compute_routing_plan(host="agy")
            self.assertEqual(plan["host"], "agy")
            self.assertEqual(plan["pools"]["codex"], "codex_not_installed")
            self.assertEqual(plan["pools"]["claude_cli"], "claude_not_installed")

            recs = plan["recommendations"]
            self.assertTrue(all(r["channel"] == "native" for r in recs.values()))
            self.assertEqual(recs["architecture"]["recommended_model"], "claude-opus-5-5-high")
            self.assertEqual(recs["frontend_ui"]["recommended_model"], "gemini-4-carbon-medium")
            self.assertEqual(recs["backend_refactor"]["recommended_model"], "claude-sonnet-5-5-medium")
            self.assertEqual(recs["cross_verify"]["recommended_model"], "claude-opus-5-5-medium")
            self.assertEqual(recs["scout_daemon"]["recommended_model"], "gemini-4-hydrogen-medium")

            # CLI exit code must be 0
            rc = mr.main(["--host", "agy", "-m"])
            self.assertEqual(rc, 0)

    def test_standalone_claude_code_zero_external_clis(self) -> None:
        with patch.dict(os.environ, self._base_env(), clear=False):
            plan = mr.compute_routing_plan(host="claude")
            self.assertEqual(plan["host"], "claude")
            self.assertEqual(plan["pools"]["codex"], "codex_not_installed")
            self.assertEqual(plan["pools"]["agy_cli"], "agy_not_installed")

            recs = plan["recommendations"]
            self.assertTrue(all(r["channel"] == "native" for r in recs.values()))
            self.assertEqual(recs["architecture"]["recommended_model"], "opus (high)")
            self.assertEqual(recs["backend_refactor"]["recommended_model"], "sonnet (medium)")
            self.assertEqual(recs["scout_daemon"]["recommended_model"], "haiku (medium)")

            rc = mr.main(["--host", "claude", "-m"])
            self.assertEqual(rc, 0)

    def test_standalone_codex_and_unknown_future_model_inheritance(self) -> None:
        (self.codex_dir / "config.toml").write_text(
            'model = "gpt-7-zenith"\nmodel_catalog_json = "' + str(self.codex_dir / "catalog.json") + '"\n',
            encoding="utf-8",
        )
        catalog = {
            "models": [
                {
                    "slug": "gpt-7-zenith",
                    "display_name": "GPT-7 Zenith",
                    "priority": 0,
                    "context_window": 1000000,
                    "input_modalities": ["text", "image"],
                    "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                },
                {
                    "slug": "gpt-6-luna",
                    "display_name": "GPT-6 Luna",
                    "priority": 3,
                    "context_window": 400000,
                    "input_modalities": ["text"],
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}],
                },
                {
                    "slug": "lan-box/unverified-local-8b",
                    "display_name": "LAN Box 8B",
                    "priority": 0,
                    "context_window": 128000,
                    "input_modalities": ["text"],
                    "supported_reasoning_levels": [{"effort": "high"}],
                },
            ]
        }
        (self.codex_dir / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")

        with patch.dict(os.environ, self._base_env(), clear=False):
            plan = mr.compute_routing_plan(host="codex")
            self.assertEqual(plan["host"], "codex")
            self.assertEqual(plan["pools"]["claude_cli"], "claude_not_installed")
            self.assertEqual(plan["pools"]["agy_cli"], "agy_not_installed")

            zenith_cards = [m for m in plan["models"] if m["base_id"] == "gpt-7-zenith"]
            self.assertTrue(len(zenith_cards) >= 1)
            self.assertEqual(zenith_cards[0]["prior_source"], "inherited:openai:l1")
            self.assertTrue(zenith_cards[0]["auto_discovered"])
            self.assertIn("gpt-7-zenith", plan["new_models_detected"])
            self.assertEqual(zenith_cards[0]["context_window"], 1000000)

            recs = plan["recommendations"]
            self.assertEqual(recs["architecture"]["recommended_model"], "gpt-7-zenith (high)")
            self.assertEqual(recs["scout_daemon"]["recommended_model"], "gpt-6-luna (low)")
            self.assertNotIn("cross_verify", recs)  # no known independent family

    def test_auto_detect_new_generation_supersedes_old_bayesian_leader_and_prioritizes_cost_value(self) -> None:
        fake_codex = _write_exec(
            self.root / "fake_codex",
            "#!/bin/sh\nif [ \"$1\" = \"login\" ]; then echo 'Logged in using ChatGPT'; exit 0; fi\nexit 0\n",
        )
        # Simulate live server `models_cache.json` releasing brand-new `gpt-6.4-astra` & `gpt-6.4-sol`
        (self.codex_dir / "models_cache.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-6.4-sol",
                            "priority": 1,
                            "context_window": 272000,
                            "max_context_window": 1000000,
                            "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                        },
                        {
                            "slug": "gpt-6.4-astra",
                            "priority": 2,
                            "context_window": 272000,
                            "max_context_window": 1000000,
                            "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                        },
                        {
                            "slug": "gpt-6-astra",
                            "priority": 6,
                            "context_window": 272000,
                            "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        with patch.dict(os.environ, self._base_env(SWARM_MIX_CODEX_BIN=str(fake_codex)), clear=False):
            for i in range(14):
                mr.record_run(str(i), "cross_verify", "gpt-6-astra", "high", "codex-bridge", "success")
                mr.confirm_run(str(i), "artifact-" + str(i), "confirmed_defect")

            # Also simulate Gemini low quota (<15%) so UI task tests cost-value between Opus ($$$) and Sonnet ($$)
            agy_low_gemini = json.dumps(
                {
                    "models": [
                        "gemini-4-carbon-medium",
                        "gemini-4-hydrogen-medium",
                        "claude-opus-5-5-high",
                        "claude-opus-5-5-medium",
                        "claude-sonnet-5-5-medium",
                    ],
                    "quotas": {
                        "gemini-4-carbon-medium": {"quota_remaining": "8%"},
                        "gemini-4-hydrogen-medium": {"quota_remaining": "8%"},
                        "claude-opus-5-5-high": {"quota_remaining": "90%"},
                        "claude-opus-5-5-medium": {"quota_remaining": "90%"},
                        "claude-sonnet-5-5-medium": {"quota_remaining": "90%"},
                    },
                }
            )
            plan = mr.compute_routing_plan(host="agy", agy_models_json=agy_low_gemini)
            self.assertIn("gpt-6.4-astra", plan["new_models_detected"])
            self.assertIn("gpt-6.4-sol", plan["new_models_detected"])

            old_astra = next(m for m in plan["models"] if m["base_id"] == "gpt-6-astra")
            new_astra = next(m for m in plan["models"] if m["base_id"] == "gpt-6.4-astra")
            self.assertEqual(old_astra["superseded_by"], "gpt-6.4-astra")
            self.assertEqual(new_astra["context_window"], 1000000)
            self.assertTrue(all(not item["samples"] for item in plan["rankings"]["cross_verify"]
                                if "gpt-6.4-astra" in item["id"]))

            recs = plan["recommendations"]
            # Cross-verify must promote newly detected `gpt-6.4-astra (medium)` to #1 and demote legacy `gpt-6-astra`
            self.assertEqual(recs["cross_verify"]["recommended_model"], "gpt-6.4-astra (medium)")
            self.assertNotIn("gpt-6-astra", str(recs["cross_verify"]))
            # New-generation score is independent of the old model's confirmed reviews.
            self.assertEqual(recs["frontend_ui"]["recommended_model"], "gpt-6.4-sol (medium)")
            self.assertEqual(recs["frontend_ui"]["cost_tier"], "$$")
            self.assertEqual(recs["backend_refactor"]["recommended_model"], "gpt-6.4-sol (medium)")
            self.assertNotIn("claude", recs["scout_daemon"]["recommended_model"])

    def test_multi_vendor_low_quota_shifts_cross_verify_to_codex_bridge(self) -> None:
        fake_codex = _write_exec(
            self.root / "fake_codex",
            "#!/bin/sh\nif [ \"$1\" = \"login\" ]; then echo 'Logged in using ChatGPT'; exit 0; fi\nexit 0\n",
        )
        (self.codex_dir / "native-router-models.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-6-astra",
                            "priority": 1,
                            "context_window": 400000,
                            "input_modalities": ["text", "image"],
                            "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        agy_json = json.dumps(
            {
                "models": ["gemini-4-carbon-high", "gemini-4-hydrogen-medium", "claude-opus-5-5-medium", "claude-sonnet-5-5-high"],
                "quotas": {
                    "gemini-4-carbon-high": {"quota_remaining": "94%"},
                    "gemini-4-hydrogen-medium": {"quota_remaining": "94%"},
                    "claude-opus-5-5-medium": {"quota_remaining": "9%"},
                    "claude-sonnet-5-5-high": {"quota_remaining": "0%", "quota_note": ""},
                },
            }
        )

        with patch.dict(os.environ, self._base_env(SWARM_MIX_CODEX_BIN=str(fake_codex)), clear=False):
            plan = mr.compute_routing_plan(host="agy", agy_models_json=agy_json)
            recs = plan["recommendations"]
            # Low Claude quota (9% < 15%) shifts cross_verify against Google author onto OpenAI Codex bridge
            self.assertEqual(recs["cross_verify"]["recommended_model"], "gpt-6-astra (medium)")
            self.assertEqual(recs["cross_verify"]["channel"], "codex-bridge")
            # Exhausted sonnet (0% without credits) must be marked unavailable
            sonnet = next(m for m in plan["models"] if m["id"] == "claude-sonnet-5-5-high")
            self.assertFalse(sonnet["available"])

            # AI Credits note restores full availability even at 0%
            agy_credits_json = json.dumps(
                {
                    "models": ["claude-opus-5-5-medium"],
                    "quotas": {"claude-opus-5-5-medium": {"quota_remaining": "0%", "quota_note": "Using AI Credits"}},
                }
            )
            plan_cred = mr.compute_routing_plan(host="agy", agy_models_json=agy_credits_json)
            opus = next(m for m in plan_cred["models"] if m["id"] == "claude-opus-5-5-medium")
            self.assertTrue(opus["available"])
            self.assertEqual(opus["quota_pct"], 1.0)

    def test_layer3_passive_harvest_idempotency_and_bayesian_bounds(self) -> None:
        swarm_dir = self.agy_dir / "brain" / "conv-1234" / ".system_generated" / "swarm"
        swarm_dir.mkdir(parents=True, exist_ok=True)
        (swarm_dir / "members.json").write_text(
            json.dumps(
                {
                    "members": {
                        "coordinator": {"role": "coordinator", "model": "gemini-4-carbon-high"},
                        "core-author": {"role": "worker", "model": "gemini-4-argon-high", "killed": True},
                        "verifier": {"role": "worker", "model": "claude-opus-5-5-medium", "killed": True},
                    }
                }
            ),
            encoding="utf-8",
        )
        (swarm_dir / "board.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"seq": 1, "agent": "core-author", "text": "Implementation complete."}),
                    json.dumps({"seq": 2, "agent": "verifier", "text": "Found 1 blocking bug in line 42, needs fix."}),
                    json.dumps({"seq": 3, "agent": "core-author", "text": "Fixed line 42."}),
                    json.dumps({"seq": 4, "agent": "verifier", "text": "0 blocking issues, LGTM!"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        with patch.dict(os.environ, self._base_env(), clear=False):
            legacy = self.state_dir / "telemetry.json"
            legacy.write_text('{"models":{"gemini-4-argon":{"author_tasks":44,"author_first_pass":0}}}')
            plan = mr.compute_routing_plan(host="agy")
            self.assertTrue(all(item["samples"] == 0 for item in plan["rankings"]["backend_refactor"]))
            self.assertIn("44", legacy.read_text())
            self.assertEqual(mr.load_evidence(), {})
            for worker in ("a", "b"):
                self.assertTrue(mr.record_run(worker, "backend_refactor", worker, "medium", "native:agy", "success"))
                self.assertFalse(mr.record_run(worker, "backend_refactor", worker, "medium", "native:agy", "success"))
            self.assertTrue(mr.confirm_run("a", "patch-a", "reworked"))
            self.assertFalse(mr.confirm_run("a", "patch-a", "reworked"))
            self.assertIsNone(mr.load_evidence()[("backend_refactor", "b", "medium", "native:agy")][0]["verdict"])
            with self.assertRaises(ValueError):
                mr.confirm_run("b", "patch-a", "confirmed_defect")
            mr.record_run("bad", "backend_refactor", "b", "medium", "native:agy", "timeout")
            with self.assertRaises(ValueError):
                mr.confirm_run("bad", "patch-b", "reworked")

    def test_task_scoped_ranking_and_timeout_recovery(self):
        with patch.dict(os.environ, self._base_env(), clear=False):
            pool = json.dumps({"models": ["gemini-4-argon-medium", "claude-sonnet-5-5-medium"]})
            def rows(task):
                return mr.compute_routing_plan(host="agy", agy_models_json=pool)["rankings"][task]
            first, second = rows("backend_refactor")
            self.assertEqual(first["samples"], 0)
            for i in range(20):
                for row, result in ((first, "reworked"), (second, "first_pass")):
                    mid = row["id"]
                    rid = mid + str(i)
                    mr.record_run(rid, "backend_refactor", mid, "medium", "native:agy", "success")
                    mr.confirm_run(rid, rid, result)
            self.assertEqual(rows("backend_refactor")[0]["id"], second["id"])
            self.assertTrue(all(x["samples"] == 0 for x in rows("frontend_ui")))
            mr.record_run("timeout", "backend_refactor", second["id"], "medium", "native:agy", "timeout")
            self.assertEqual(rows("backend_refactor")[0]["id"], first["id"])
            with patch.object(mr.time, "time", return_value=mr.time.time() + 301):
                self.assertEqual(rows("backend_refactor")[0]["id"], second["id"])

    def test_vendor_and_channel_are_not_score_bonuses(self):
        with patch.dict(os.environ, self._base_env(), clear=False):
            pool = json.dumps({"models": ["gemini-4-argon-medium", "claude-sonnet-5-5-medium"]})
            original = mr.score_candidate
            def equal_cards(*args):
                m = original(*args)
                m.update(scores={key: .8 for key in mr.DIMS}, tier="l2", cost_units=.4,
                         channel="native" if m["vendor"] == "google" else "claude-cli")
                return m
            with patch.object(mr, "score_candidate", side_effect=equal_cards):
                plan = mr.compute_routing_plan(host="agy", agy_models_json=pool)
                a, b = plan["rankings"]["backend_refactor"]
                self.assertEqual(a["score"], b["score"])
                self.assertEqual(a["components"], b["components"])
    def test_low_native_claude_unlocks_external_claude_cli_and_codex_timeout_falls_back_to_fast_l2(self) -> None:
        import sys as _sys

        scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "swarm-mix" / "scripts"
        if str(scripts_dir) not in _sys.path:
            _sys.path.insert(0, str(scripts_dir))
        import codex_bridge as cb

        fake_claude = _write_exec(self.root / "fake_claude", "#!/bin/sh\necho '{\"loggedIn\":true}'\n")
        (self.claude_dir / ".credentials.json").write_text("{}", encoding="utf-8")
        agy_low_both = json.dumps(
            {
                "models": ["gemini-4-argon-medium", "claude-opus-5-5-medium"],
                "quotas": {
                    "gemini-4-argon-medium": {"quota_remaining": "11%"},
                    "claude-opus-5-5-medium": {"quota_remaining": "1%"},
                },
            }
        )
        with patch.dict(os.environ, self._base_env(SWARM_MIX_CLAUDE_BIN=str(fake_claude)), clear=False):
            plan = mr.compute_routing_plan(host="agy", agy_models_json=agy_low_both)
            # A low-quota native pool can yield to an eligible external route.
            self.assertEqual(plan["recommendations"]["architecture"]["channel"], "claude-cli")
            self.assertEqual(plan["recommendations"]["cross_verify"]["channel"], "claude-cli")
            self.assertEqual(plan["recommendations"]["frontend_ui"]["recommended_model"], "sonnet (medium)")

        # Verify codex_bridge timeout fallback onto fast L2 `gpt-6.1-sol` instead of returning UNAVAILABLE
        (self.codex_dir / "models_cache.json").write_text(
            json.dumps(
                {
                    "models": [
                        {"slug": "gpt-6.1-sol", "priority": 1},
                        {"slug": "gpt-6-astra", "priority": 2},
                        {"slug": "gpt-6-luna", "priority": 3},
                    ]
                }
            ),
            encoding="utf-8",
        )
        fake_codex = _write_exec(
            self.root / "fake_codex_fb",
            "#!/bin/sh\nif [ \"$1\" = \"login\" ]; then echo 'Logged in'; exit 0; fi\nexit 0\n",
        )
        calls = []

        def fake_run_and_parse(cmd, cwd, timeout):
            calls.append(cmd)
            if len(calls) == 1:
                return 124, "", {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}, "timeout after 600s"
            return 0, "Audit via fast L2 succeeded.", {"turns": 1, "input_tokens": 5000, "cache_read_tokens": 20000, "output_tokens": 800}, ""

        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with patch.dict(os.environ, self._base_env(SWARM_MIX_CODEX_BIN=str(fake_codex)), clear=False):
            with patch.object(cb, "_run_and_parse", side_effect=fake_run_and_parse):
                with redirect_stdout(buf):
                    rc = cb.main(["--mode", "review", "--model", "gpt-6-astra", "--effort", "high", "scan repo"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("[Fallback: gpt-6.1-sol (medium)]", out)
        self.assertIn('"model": "gpt-6.1-sol (medium)"', out)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
