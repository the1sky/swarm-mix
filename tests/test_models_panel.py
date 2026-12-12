"""HTTP integration checks with temporary routing history and an isolated catalog."""

import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platforms/codex/models"))
import models_data
import serve
import simulation
import feedback
import model_router as router


class PanelTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        home = Path(root)
        self.enterContext(patch.dict(os.environ, CODEX_HOME=root, SWARM_MIX_STATE_DIR=root,
                                     SWARM_MIX_SESSION_CATALOG="", SWARM_MIX_AGY_BIN="none",
                                     SWARM_MIX_CLAUDE_BIN="none", SWARM_MIX_CODEX_BIN="none"))
        slug = "gpt-6.2-sol"
        (home / "native-router-models.json").write_text(json.dumps({"models": [
            {"slug": slug, "supported_reasoning_levels": [{"effort": "medium"}]}]}))
        self.enterContext(patch.object(models_data, "read_catalog", return_value=[
            {"model": slug, "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]))
        self.enterContext(patch.dict(simulation._PROBES, codex=simulation._ProbeCache()))
        self.home = home
        server = self.enterContext(serve.ModelsServer(home / "sessions", None))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.base = "http://" + server.host + server.prefix

    def get(self, path):
        with urlopen(self.base + "api/" + path, timeout=10) as response:
            return json.load(response)

    def test_feedback_changes_real_snapshot_and_trends_only_after_verified(self):
        def dispatch(key):
            models_data.get_model_view(self.home, dispatch_id=key, tasks=["frontend_ui"],
                                       session_id="fixture", context={"risk": "normal"})
            return self.get("decision/" + key)

        first = dispatch("test-before")
        router.record_run("test-run", "frontend_ui", "gpt-6.2-sol", "medium",
                          "native:openai", "success", elapsed=4, decision="test-before",
                          session="fixture", steps=[{"tool": "test", "status": "success"}])
        path = "simulate?host=codex&task=frontend_ui"
        before = self.get(path)["snapshot"]
        self.assertEqual(before["rows"][0]["assessed"], 0)
        link = {"run_id": "test-run", "decision_id": "test-before", "artifact": "sha256:" + "a"*64}
        with router.evidence_db() as db:
            feedback.bind(db, {**link, "required_checks": ["test"]}, router.channel_host, lambda _: "openai")
            feedback.apply_result(db, {**link, "source": "independent", "verdict": "first_pass",
                                  "checks": [{"kind": "test", "status": "passed"}]}, router.channel_host)
        simulated = self.get(path)["snapshot"]
        self.assertEqual(simulated["rows"][0]["assessed"], 1)
        self.assertGreater(simulated["rows"][0]["normalized"]["quality"], before["rows"][0]["normalized"]["quality"])
        last = dispatch("test-after")
        self.assertAlmostEqual(last["rows"][0]["score"], simulated["rows"][0]["score"], places=5)
        history = self.get("models?host=codex")["history"]
        self.assertEqual(len(history), 2)
        self.assertNotIn(link["artifact"], json.dumps(history))
        self.assertEqual(history[-1]["attempts"][0]["feedback"]["checks"][0]["status"], "passed")
        self.assertEqual(self.get("decision/test-before"), first)
        trends = self.get("trends?host=codex&task=frontend_ui&days=7")
        group = next(g for g in trends["groups"] if g["execution"]["attempts"])
        self.assertEqual(group["quality"]["first_pass_rate"], 1)
        self.assertEqual(group["change"]["scored_snapshots"], 2)
        self.assertEqual(group["change"]["status"], "comparable")
        self.assertEqual(next(d for d in group["change"]["drivers"] if d["dimension"] == "quality")
                         ["evidence"]["new_observations"], 1)

    def test_reject_invalid_requests(self):
        for path in ("simulate?host=codex&host=agy", "simulate?run=true", "simulate?complexity=nan",
                     "trends?host=codex&days=90&task=all", "trends?host=invalid&days=7&task=all"):
            with self.subTest(path=path):
                with self.assertRaises(HTTPError) as error:
                    self.get(path)
                with error.exception as response:
                    self.assertEqual(response.code, 400)
