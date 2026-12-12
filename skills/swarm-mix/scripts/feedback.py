"""Import artifact assessments from a trusted CI or independent acceptance process.

The local account running this CLI is the trust boundary. Transcripts, worker
tool exits and worker-supplied JSON are never imported as assessments.
"""

import argparse
import json
import math
import re
import subprocess
import sys
import time
from contextlib import contextmanager

IDENTITY = {"decision_id", "run_id", "artifact"}
REVIEW_TARGET = {"reviewed_run_id", "reviewed_artifact"}
DIGEST = re.compile(r"(?:sha256:[0-9a-f]{64}|git:(?:[0-9a-f]{40}|[0-9a-f]{64}))")
ID = re.compile(r"[A-Za-z0-9_.:/-]{1,160}")
KINDS = {"test", "build", "review"}
STATUSES = {"passed", "failed", "unknown"}
REVIEW_RESULTS = {
    "confirmed_defect": "passed",
    "confirmed_clean": "passed",
    "false_positive": "failed",
    "missed_defect": "failed",
}


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS quality_feedback (
            run_id TEXT PRIMARY KEY, decision_id TEXT NOT NULL, artifact TEXT NOT NULL,
            required TEXT NOT NULL, reviewed_run_id TEXT, reviewed_artifact TEXT,
            source TEXT, checks TEXT, verdict TEXT)""")
        yield


def validate_identity(payload, allowed, required):
    if not isinstance(payload, dict) or not required <= payload.keys() <= allowed:
        raise ValueError("Invalid feedback fields")
    for key in IDENTITY | REVIEW_TARGET:
        if key in payload:
            pattern = DIGEST if "artifact" in key else ID
            if not isinstance(payload[key], str) or not pattern.fullmatch(payload[key]):
                raise ValueError("Invalid " + key)
    if bool("reviewed_run_id" in payload) != bool("reviewed_artifact" in payload):
        raise ValueError("A reviewed execution and artifact must be supplied together")


def verified_run(db, payload, channel_host):
    row = db.execute("""SELECT r.*, a.decision, a.session, d.task AS decision_task,
        d.session AS decision_session, d.created, d.snapshot
        FROM runs r JOIN attempts a ON r.run_id = a.run_id
        JOIN decisions d ON a.decision = d.id WHERE r.run_id = ?""",
        (payload["run_id"],)).fetchone()
    if not row or row["status"] != "success" or row["actual"] in ("", "unknown"):
        raise ValueError("Feedback requires a successful execution with observed model identity")
    snap = json.loads(row["snapshot"])
    if (row["decision"] != payload["decision_id"] or row["task"] != row["decision_task"]
            or not row["session"] or row["session"] != row["decision_session"]
            or not isinstance(row["created"], (float, int)) or row["finished"] < row["created"] - 5
            or channel_host(row["channel"]) != snap.get("host", "codex")):
        raise ValueError("Execution identity does not match the recorded dispatch")
    if (snap.get("external") and row["channel"].startswith("native:")
            or snap.get("channel") == "native" and not row["channel"].startswith("native:")):
        raise ValueError("Execution channel does not match the recorded dispatch")
    if snap.get("external") and row["channel"].split(":")[-1] != snap.get("channel"):
        raise ValueError("Execution channel does not match the recorded dispatch")
    return row


def check_policy(value):
    if not isinstance(value, list) or not value or any(not isinstance(k, str) or k not in KINDS for k in value):
        raise ValueError("Choose required test, build or review checks")
    if len(value) != len(set(value)):
        raise ValueError("Duplicate required check")
    return sorted(value)


def bind(db, payload, channel_host, family):
    validate_identity(payload, IDENTITY | REVIEW_TARGET | {"required_checks"}, IDENTITY | {"required_checks"})
    required = check_policy(payload["required_checks"])
    with transaction(db):
        run = verified_run(db, payload, channel_host)
        review = run["task"] == "cross_verify"
        target = payload.get("reviewed_run_id")
        if review != bool(target) or (review and required != ["review"]) or (not review and "review" in required):
            raise ValueError("Review checks require a review execution and one independently bound author artifact")
        if review:
            author = db.execute("""SELECT q.artifact, r.actual, r.task FROM quality_feedback q
                JOIN runs r ON q.run_id = r.run_id WHERE q.run_id = ?""", (target,)).fetchone()
            if not author or author["task"] == "cross_verify" or author["artifact"] != payload["reviewed_artifact"]:
                raise ValueError("Review target does not match a bound author artifact")
            families = {family(author["actual"]), family(run["actual"])}
            if len(families) != 2 or "other" in families:
                raise ValueError("Review requires distinct, observed model families")
        wanted = (payload["decision_id"], payload["artifact"], json.dumps(required), target,
                  payload.get("reviewed_artifact"))
        previous = db.execute("""SELECT decision_id,artifact,required,reviewed_run_id,reviewed_artifact
            FROM quality_feedback WHERE run_id = ?""", (run["run_id"],)).fetchone()
        if previous:
            if tuple(previous) != wanted:
                raise ValueError("Conflicting feedback binding")
            return False
        if run["artifact"] and run["artifact"] != payload["artifact"]:
            raise ValueError("Artifact conflicts with an existing assessment")
        if not review and db.execute(
            "SELECT 1 FROM quality_feedback WHERE artifact = ? AND reviewed_run_id IS NULL",
            (payload["artifact"],),
        ).fetchone():
            raise ValueError("Artifact is already bound to a different author execution")
        db.execute("""INSERT INTO quality_feedback(run_id,decision_id,artifact,required,reviewed_run_id,reviewed_artifact)
            VALUES (?,?,?,?,?,?)""", (run["run_id"], *wanted))
        return True


def matching_binding(db, payload, channel_host):
    run = verified_run(db, payload, channel_host)
    binding = db.execute("SELECT * FROM quality_feedback WHERE run_id = ?", (run["run_id"],)).fetchone()
    if not binding or any(binding[key] != payload.get(key) for key in IDENTITY | REVIEW_TARGET):
        raise ValueError("Feedback does not match the registered execution and artifact")
    return run, binding


def parsed_checks(items):
    if not isinstance(items, list) or not items:
        raise ValueError("Supply at least one structured check")
    result = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"kind", "status"}:
            raise ValueError("Invalid check fields")
        kind, status = item["kind"], item["status"]
        if (not isinstance(kind, str) or kind not in KINDS or kind in result
                or not isinstance(status, str) or status not in STATUSES):
            raise ValueError("Invalid or duplicate feedback check")
        result[kind] = status
    return result


def apply_result(db, payload, channel_host, *, finalize_ci=False):
    validate_identity(payload, IDENTITY | REVIEW_TARGET | {"checks", "source", "verdict"},
                      IDENTITY | {"checks", "source"})
    source, verdict = payload["source"], payload.get("verdict")
    if source not in ("ci", "independent") or (verdict is not None and (not isinstance(verdict, str) or not verdict)):
        raise ValueError("Invalid feedback source or verdict")
    incoming = parsed_checks(payload["checks"])
    with transaction(db):
        run, binding = matching_binding(db, payload, channel_host)
        required = json.loads(binding["required"])
        if not set(incoming) <= set(required):
            raise ValueError("Feedback check is outside the registered acceptance suite")
        if source != "independent" and "review" in incoming:
            raise ValueError("Review results require independent adjudication")
        adjudicating = (binding["source"] == "ci" and source == "independent"
                        and not binding["verdict"] and verdict and set(incoming) == set(required))
        if binding["source"] and binding["source"] != source and not adjudicating:
            raise ValueError("Conflicting feedback source")
        before = json.loads(binding["checks"] or "{}")
        checks = dict(before)
        for kind, status in incoming.items():
            old = checks.get(kind, "unknown")
            if old != "unknown" and status not in ("unknown", old) and not adjudicating:
                raise ValueError("Conflicting check result for the same artifact")
            checks[kind] = old if status == "unknown" else status
        all_passed = all(checks.get(k) == "passed" for k in required)
        if finalize_ci and all_passed:
            verdict = "first_pass"
        if verdict:
            if binding["reviewed_run_id"]:
                valid = verdict in REVIEW_RESULTS and REVIEW_RESULTS[verdict] == checks.get("review")
            elif verdict == "first_pass":
                valid = all_passed
            else:
                valid = verdict == "reworked" and source == "independent" and "failed" in checks.values()
            if not valid:
                raise ValueError("Verdict requires matching independent acceptance evidence")
            if run["verdict"] and (run["artifact"], run["verdict"]) != (binding["artifact"], verdict):
                raise ValueError("Conflicting final assessment")
        verdict = verdict or binding["verdict"]
        changed = (source, checks, verdict) != (binding["source"], before, binding["verdict"])
        if changed:
            db.execute("UPDATE quality_feedback SET source=?, checks=?, verdict=? WHERE run_id=?",
                       (source, json.dumps(checks, sort_keys=True), verdict, run["run_id"]))
            if verdict and not run["verdict"]:
                db.execute("UPDATE runs SET artifact=?, verdict=?, confirmed=? WHERE run_id=?",
                           (binding["artifact"], verdict, time.time(), run["run_id"]))
        return changed


def summaries(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'quality_feedback'").fetchone():
        return {}
    results = {}
    for rid, source, raw_checks, raw_required in db.execute(
        "SELECT run_id,source,checks,required FROM quality_feedback WHERE source IS NOT NULL"
    ):
        checks = json.loads(raw_checks)
        results[rid] = {
            "source": source,
            "checks": [{"kind": kind, "status": checks.get(kind, "unknown")} for kind in json.loads(raw_required)],
        }
    return results


def clean_head():
    def git(*args):
        return subprocess.check_output(("git", *args), text=True, stderr=subprocess.DEVNULL).strip()
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("The acceptance checkout must have a clean working tree")
    return "git:" + git("rev-parse", "--verify", "HEAD")


def run_check(evidence_db, payload, channel_host, kind, argv, timeout):
    validate_identity(payload, IDENTITY, IDENTITY)
    if not argv or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Supply a trusted check command and a positive timeout")
    with evidence_db() as db, transaction(db):
        _, binding = matching_binding(db, payload, channel_host)
        if kind not in json.loads(binding["required"]) or binding["source"] not in (None, "ci"):
            raise ValueError("Check does not match the registered CI acceptance suite")
    if clean_head() != payload["artifact"]:
        raise ValueError("The acceptance checkout does not match the bound Git commit")
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        status = "passed" if result.returncode == 0 else "failed" if result.returncode > 0 else "unknown"
    except (subprocess.TimeoutExpired, OSError):
        status = "unknown"
    if clean_head() != payload["artifact"]:
        raise ValueError("The artifact changed during acceptance")
    with evidence_db() as db:
        recorded = apply_result(db, {**payload, "source": "ci", "checks": [{"kind": kind, "status": status}]},
                                channel_host, finalize_ci=status == "passed")
    return recorded, status


def main(argv, evidence_db, channel_host, family):
    parser = argparse.ArgumentParser(prog="swarm-router feedback", description=__doc__)
    parser.add_argument("action", choices=("bind", "submit", "run"), nargs="?", default="submit")
    parser.add_argument("--kind", choices=("test", "build"))
    parser.add_argument("--timeout", type=float, default=600)
    args, command = parser.parse_known_args(argv)
    if args.action != "run" and (command or args.kind or "--timeout" in argv):
        parser.error("Check options are for feedback run")
    if args.action == "run" and (not args.kind or command[:1] != ["--"]):
        parser.error("Use feedback run --kind test|build [--timeout seconds] -- command [arguments]")
    try:
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise ValueError("Feedback JSON is too large")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ValueError("Invalid feedback JSON") from exc
        result = {}
        if args.action == "run":
            changed, result["check_status"] = run_check(evidence_db, payload, channel_host, args.kind,
                                                        command[1:], args.timeout)
        else:
            with evidence_db() as db:
                changed = (bind(db, payload, channel_host, family) if args.action == "bind"
                           else apply_result(db, payload, channel_host))
        print(json.dumps({"recorded": changed, "run_id": payload["run_id"], **result}))
        return int(result.get("check_status") in ("failed", "unknown"))
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        if isinstance(exc, ValueError):
            parser.error(str(exc))
        parser.error("Unable to verify the acceptance checkout")
