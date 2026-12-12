"""All records in these tests are synthetic, stored in a temporary database."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platforms/codex/models"))
import models_data as md
import journal
import model_router as mr


class DecisionHistory(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = patch.dict(os.environ, {"SWARM_MIX_STATE_DIR":folder.name, "CODEX_HOME":folder.name,
                                     "SWARM_MIX_AGY_BIN":"none", "SWARM_MIX_CLAUDE_BIN":"none",
                                     "SWARM_MIX_SESSION_CATALOG":""})
        env.start()
        self.addCleanup(env.stop)
        self.ids = ["gpt-6.2-sol","gpt-6.1-sol","gpt-6.3-astra"]
        (self.root/"native-router-models.json").write_text(json.dumps({"models":[
            {"slug":mid,"supported_reasoning_levels":[{"effort":"medium"}]} for mid in self.ids]}))

    def view(self, key, risk):
        raw = [{"model":m,"supportedReasoningEfforts":[{"reasoningEffort":"medium"}]} for m in self.ids]
        with patch.object(md, "read_catalog", return_value=raw):
            return md.get_model_view(self.root, context={"risk":risk}, session_id="TEST-session",
                    dispatch_id=key, tasks=["frontend_ui"])["dispatches"]["frontend_ui"]

    def test_immutable_choice_and_retry(self):
        first = self.view("TEST-1","low")
        original = journal.read_snapshot("TEST-1")
        self.assertEqual(original["selected"],first["evidence"]["id"])
        mr.record_run("TEST-run1","frontend_ui",first["model"],"medium","native:openai","timeout",decision="TEST-1")
        second = self.view("TEST-2","high")
        self.assertNotEqual(first["model"],second["model"])
        mr.record_run("TEST-run2","frontend_ui",second["model"],"medium","native:openai","success",
                      decision="TEST-2", retry_of="TEST-run1",tokens=85)
        mr.confirm_run("TEST-run2","TEST-artifact","first_pass")
        self.assertEqual(journal.read_snapshot("TEST-1"),original)
        self.assertNotEqual(journal.read_snapshot("TEST-2")["policy"]["weights"],original["policy"]["weights"])
        latest, prior = journal.history()
        self.assertEqual(latest["attempts"][0]["previous"],"TEST-1")
        self.assertEqual(prior["attempts"][0]["retries"],["TEST-2"])
        self.assertEqual(latest["attempts"][0]["tokens"],85)
        self.assertIsNone(prior["attempts"][0]["tokens"])
        self.assertNotIn("TEST-artifact",json.dumps(journal.history()))
        self.assertIsNone(journal.read_snapshot("TEST-missing"))

    def test_trial_and_snapshot_omit_contents(self):
        for n in range(1,6):
            result = self.view(f"TEST-{n}","low")
        self.assertEqual(result["basis"],"trial")
        self.assertEqual(journal.history()[0]["trial"],1)
        mr.record_run("TEST-old","old","other","low","native:openai","success")
        self.assertTrue(journal.history()[0]["legacy"])
        self.assertIsNone(journal.history()[0]["attempts"][0]["verdict"])
        self.assertNotIn("prompt",json.dumps(journal.read_snapshot("TEST-5")))

    def test_global_cap_and_expiration(self):
        cfg = {"interval":1,"per_day":4,"global_per_day":1,"lease_seconds":30}
        pool = [{"model":"new","effort":"medium","evidence":{"capability":.93}}]
        def take(task,key,now):
            return mr.reserve_trial(task,pool,key,cfg,now=now)[1]
        self.assertTrue(take("task1","first",100)["trial"])
        self.assertFalse(take("task2","next",120)["trial"])
        self.assertTrue(take("task1","rejoin",86500)["trial"])

    def test_opaque_agent_payload_is_linked_by_generated_name(self):
        picked = self.view("TEST-private", "low")
        events = [
            ("session_meta",{"id":"TEST-child","parent_thread_id":"TEST-session",
              "model_provider":"openai","agent_path":"/root/"+picked["task_name"]}),
            ("turn_context",{"turn_id":"auto-compact-0"}),
            ("turn_context",{"turn_id":"first","model":picked["model"],"effort":"medium"}),
            ("response_item",{"type":"agent_message","content":[{"text":"Message Type: NEW_TASK"},
               {"encrypted_content":"not-readable"}]}),
            ("event_msg",{"type":"token_count","info":{"total_token_usage":{"total_tokens":42}}}),
            ("event_msg",{"type":"task_complete","turn_id":"first","completed_at":10000,
              "last_agent_message":"TEST-only content","duration_ms":5500})]
        path=self.root/"TEST.jsonl"
        path.write_text("\n".join(json.dumps({"type":kind,"payload":payload}) for kind,payload in events))
        self.assertEqual(mr.ingest_rollout(path),1)
        self.assertEqual(mr.ingest_rollout(path),0)
        row=journal.history()[0]
        self.assertEqual(row["id"],"TEST-private")
        self.assertEqual(row["attempts"][0]["tokens"],42)
        self.assertNotIn("TEST-only content",json.dumps(row))
