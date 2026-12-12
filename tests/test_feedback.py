import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "swarm-mix" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import feedback
import model_router as router


def family(model):
    return router.infer_vendor_and_tier(router.canonicalize_model_id(model)[0])[0]


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = temp.name
        self.state = Path(self.temp) / "state"
        override = patch.dict(os.environ, SWARM_MIX_STATE_DIR=str(self.state))
        override.start()
        self.addCleanup(override.stop)

    def run_identity(self, rid="worker", host="codex", model="gpt-6-luna", status="success",
                     task="backend_refactor", channel=None, effort="medium", steps=None):
        decision, session = "dispatch-" + rid, "session-" + host
        actual_channel = channel or "native:" + host
        external = not actual_channel.startswith("native:")
        snap = {"host": host, "external": external,
                "channel": actual_channel.split(":")[-1] if external else "native"}
        with router.evidence_db() as db:
            db.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?)",
                       (decision, session, time.time(), task, model, effort, 0, json.dumps(snap)))
        router.record_run(rid, task, model, effort, actual_channel, status, decision=decision,
                          session=session, steps=steps)
        return {"decision_id": decision, "run_id": rid,
                "artifact": "sha256:" + hashlib.sha256(rid.encode()).hexdigest()}

    def bind(self, identity, *required):
        with router.evidence_db() as db:
            return feedback.bind(db, {**identity, "required_checks": list(required)}, router.channel_host, family)

    def submit(self, identity, kind="test", status="passed", source="independent", verdict=None):
        with router.evidence_db() as db:
            return feedback.apply_result(db, {**identity, "source": source,
                                              "checks": [{"kind": kind, "status": status}], "verdict": verdict},
                                         router.channel_host)

    def runs(self):
        with router.evidence_db() as db:
            return {r["run_id"]: dict(r) for r in db.execute("SELECT * FROM runs")}

    def test_receipt_isolated_to_one_author_and_task(self):
        left = self.run_identity()
        right = self.run_identity("peer", host="agy", model="gemini-4-carbon",
                                  steps=[{"tool": "test", "status": "success", "exit_code": 0}])
        other_task = self.run_identity("other", task="frontend_ui")
        self.assertTrue(self.bind(left, "test"))
        self.assertFalse(self.bind(left, "test"))
        with self.assertRaisesRegex(ValueError, "different author"):
            self.bind({**right, "artifact": left["artifact"]}, "test")
        self.assertTrue(self.submit(left, status="failed", verdict="reworked"))
        self.assertFalse(self.submit(left, status="failed", verdict="reworked"))
        self.assertEqual(self.runs()[left["run_id"]]["verdict"], "reworked")
        self.assertIsNone(self.runs()[right["run_id"]]["verdict"])
        self.assertIsNone(self.runs()[other_task["run_id"]]["verdict"])
        settings, now = {}, time.time()
        self.assertLess(router.adjustments([self.runs()[left["run_id"]]], settings, now)["quality"], 0)
        self.assertEqual(router.adjustments([self.runs()[other_task["run_id"]]], settings, now)["quality"], 0)

    def test_conflicts_and_failed_calls_remain_neutral(self):
        identity = self.run_identity("author", host="claude", model="claude-opus-5-5", channel="claude:agy-cli")
        timed_out = self.run_identity("timeout", status="timeout")
        with self.assertRaisesRegex(ValueError, "successful execution"):
            self.bind(timed_out, "test")
        with self.assertRaisesRegex(ValueError, "recorded dispatch"):
            self.bind({**identity, "decision_id": "other"}, "test")
        self.assertTrue(self.bind(identity, "test", "build"))
        with self.assertRaisesRegex(ValueError, "structured feedback"):
            router.confirm_run(identity["run_id"], identity["artifact"], "first_pass")
        with self.assertRaisesRegex(ValueError, "does not match the registered"):
            self.submit({**identity, "artifact": timed_out["artifact"]})
        with self.assertRaisesRegex(ValueError, "requires matching"):
            self.submit(identity, verdict="first_pass")
        self.assertTrue(self.submit(identity, status="unknown"))
        self.assertIsNone(self.runs()[identity["run_id"]]["verdict"])
        self.assertTrue(self.submit(identity))
        self.assertTrue(self.submit(identity, kind="build", verdict="first_pass"))
        self.assertEqual(self.runs()[identity["run_id"]]["verdict"], "first_pass")
        with self.assertRaisesRegex(ValueError, "Conflicting check"):
            self.submit(identity, status="failed")
        with router.evidence_db() as db:
            self.assertEqual(feedback.summaries(db)[identity["run_id"]], {"source": "independent", "checks": [
                {"kind": "build", "status": "passed"}, {"kind": "test", "status": "passed"}]})

    def test_reviews_bind_exact_target_and_credit_only_adjudicated_reviewer(self):
        author = self.run_identity()
        reviewer = self.run_identity("reviewer", "claude", "claude-opus-5-5", task="cross_verify")
        bystander = self.run_identity("bystander", "agy", "gemini-4-carbon", task="cross_verify")
        same_family = self.run_identity("same", task="cross_verify")
        self.bind(author, "test")
        target = {"reviewed_run_id": author["run_id"], "reviewed_artifact": author["artifact"]}
        with self.assertRaisesRegex(ValueError, "distinct"):
            self.bind({**same_family, **target}, "review")
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.bind({**reviewer, **target, "reviewed_artifact": bystander["artifact"]}, "review")
        verified = {**reviewer, **target}
        self.bind(verified, "review")
        self.bind({**bystander, **target}, "review")
        with self.assertRaisesRegex(ValueError, "independent adjudication"):
            self.submit(verified, kind="review", source="ci", verdict="confirmed_defect")
        self.assertTrue(self.submit(verified, kind="review", verdict="confirmed_defect"))
        self.assertEqual(self.runs()[reviewer["run_id"]]["verdict"], "confirmed_defect")
        self.assertIsNone(self.runs()[author["run_id"]]["verdict"])
        self.assertIsNone(self.runs()[bystander["run_id"]]["verdict"])

    def test_ci_failure_needs_adjudication_and_cannot_turn_into_automatic_first_pass(self):
        identity = self.run_identity()
        with self.assertRaisesRegex(ValueError, "Review checks"):
            self.bind(identity, "test", "review")
        self.bind(identity, "test")
        self.submit(identity, status="failed", source="ci")
        with self.assertRaisesRegex(ValueError, "Conflicting check"):
            self.submit(identity, status="passed", source="ci", verdict="first_pass")
        self.assertIsNone(self.runs()[identity["run_id"]]["verdict"])
        self.assertTrue(self.submit(identity, status="failed", verdict="reworked"))
        self.assertEqual(self.runs()[identity["run_id"]]["verdict"], "reworked")

    def test_concurrent_identical_import_has_one_writer(self):
        identity = self.run_identity()
        self.bind(identity, "test")
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            changed = list(pool.map(lambda _: self.submit(identity, verdict="first_pass"), range(12)))
        self.assertEqual(sum(changed), 1)

    def cli(self, argv, payload, *, cwd=None):
        return subprocess.run([sys.executable, "-B", str(SCRIPTS / "model_router.py"), "feedback", *argv],
                              input=json.dumps(payload), text=True, capture_output=True, cwd=cwd)

    def test_ci_runs_only_explicit_argv_in_matching_clean_checkout(self):
        checkout = Path(self.temp) / "checkout"
        checkout.mkdir()
        git = ("git", "-C", str(checkout))
        env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.test",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.test"}
        subprocess.run((*git, "init", "-q"), check=True)
        (checkout / "artifact.txt").write_text("fixture\n")
        subprocess.run((*git, "add", "artifact.txt"), check=True)
        tree = subprocess.check_output((*git, "write-tree"), text=True).strip()
        head = subprocess.check_output((*git, "-c", "commit.gpgsign=false", "commit-tree", tree, "-m", "Fixture"),
                                       text=True, env=env).strip()
        subprocess.run((*git, "update-ref", "HEAD", head), check=True)
        identity = {**self.run_identity(), "artifact": "git:" + head}
        bound = self.cli(["bind"], {**identity, "required_checks": ["test", "build"]}, cwd=checkout)
        self.assertEqual(bound.returncode, 0, bound.stderr)
        rejected = self.cli([], {**identity, "command": "unused"}, cwd=checkout)
        self.assertEqual(rejected.returncode, 2)
        argv = ["run", "--kind", "test", "--", str(checkout / "missing-runner")]
        result = self.cli(argv, identity, cwd=checkout)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["check_status"], "unknown")
        self.assertIsNone(self.runs()[identity["run_id"]]["verdict"])
        argv[4:] = [sys.executable, "-c", "pass"]
        result = self.cli(argv, identity, cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.runs()[identity["run_id"]]["verdict"])
        argv[2] = "build"
        (checkout / "artifact.txt").write_text("dirty\n")
        dirty = self.cli(argv, identity, cwd=checkout)
        self.assertEqual(dirty.returncode, 2)
        self.assertIn("clean working tree", dirty.stderr)
        (checkout / "artifact.txt").write_text("fixture\n")
        result = self.cli(argv, identity, cwd=checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs()[identity["run_id"]]["verdict"], "first_pass")


if __name__ == "__main__":
    unittest.main()
