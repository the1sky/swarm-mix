"""Read-only trends from captured routing scores and verified execution records."""
import contextlib
import json
import math
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from statistics import mean

from model_router import PAREN_EFFORT_RE, _state_dir, channel_host


DIMENSIONS = ("fit", "quality", "reliability", "latency", "cost", "capacity")
SIX_DIMENSION_VERSION = "six-v1"
SIGNALS = ("risk", "complexity", "deadline_seconds", "max_cost_units", "min_context",
           "throughput", "precision")
REVIEW_VERDICTS = {"confirmed_defect", "confirmed_clean", "false_positive", "missed_defect"}
WORK_VERDICTS = {"first_pass", "reworked"}
STATUSES = ("success", "timeout", "auth", "error", "cancelled")
HOSTS = {"codex", "claude", "agy"}
DAY = 86400


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[\w][\w./:-]{0,191}", value)


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _day(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()


def _snapshot_rows(db, clauses, args, host, buckets):
    for row in db.execute(f"SELECT created,task,snapshot FROM decisions WHERE {clauses} ORDER BY created,id", args):
        try:
            snap = _mapping(json.loads(row["snapshot"]))
        except (TypeError, ValueError):
            continue
        origin = snap.get("host", "codex")
        origin = origin if isinstance(origin, str) and origin in HOSTS else "unknown"
        if (host != "all" and origin != host) or not _identifier(row["task"]):
            continue
        policy = _mapping(snap.get("policy"))
        candidates = snap.get("rows")
        if not isinstance(candidates, list):
            continue
        seen = set()
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            model = candidate.get("identity")
            if not _identifier(model):
                display = candidate.get("id")
                model = PAREN_EFFORT_RE.sub("", display) if isinstance(display, str) else None
            effort = candidate.get("effort")
            channel = candidate.get("execution_channel")
            if channel is None:
                raw_channel = candidate.get("channel")
                if raw_channel in ("agy-cli", "claude-cli", "codex-cli"):
                    channel = raw_channel if origin == "codex" else f"{origin}:{raw_channel}"
                else:
                    # The stored native display channel alone cannot identify its provider.
                    channel = "unknown"
            if not all(map(_identifier, (model, effort, channel))):
                continue
            key = (origin, row["task"], model, effort, channel)
            if key in seen:
                continue
            seen.add(key)
            reasons = candidate.get("reasons")
            version = snap.get("score_version", SIX_DIMENSION_VERSION)
            evidence_at = policy.get("as_of")
            point = {"at": row["created"], "score": candidate.get("score"),
                     "components": _mapping(candidate.get("components")),
                     "metrics": _mapping(candidate.get("normalized")),
                     "weights": _mapping(policy.get("weights")),
                     "signals": _mapping(policy.get("signals")),
                     "calibration": _mapping(policy.get("calibration")),
                     "skills": _mapping(snap.get("skills")),
                     "version": version if _identifier(version) else "unknown",
                     "samples": candidate.get("samples"), "assessed": candidate.get("assessed"),
                     "selected": bool(candidate.get("rank") and candidate.get("id") == snap.get("selected")
                                      and candidate.get("channel") == snap.get("channel")),
                     "cooling": any(reason in ("通道冷却", "近期执行失败冷却")
                                    for reason in reasons) if isinstance(reasons, list) else False,
                     "evidence_at": evidence_at if _number(evidence_at) else row["created"],
                     "recorded_cutoff": _number(evidence_at)}
            buckets[key]["scores"].append(point)


def _run_rows(db, tables, start, end, host, task, buckets):
    tokens = "a.tokens" if "attempts" in tables else "NULL AS tokens"
    join = "LEFT JOIN attempts a ON a.run_id=r.run_id" if "attempts" in tables else ""
    task_clause = "AND r.task=?" if task != "all" else ""
    args = [start, start, end] + ([task] if task != "all" else [])
    for row in db.execute(f"""SELECT r.task,r.actual,r.effort,r.channel,r.status,r.finished,
                            r.elapsed,r.cost,r.verdict,r.confirmed,(r.retry_of IS NOT NULL) AS retry,
                            {tokens} FROM runs r {join}
                            WHERE (r.finished>=? OR r.confirmed>=?) AND r.finished<=? {task_clause}
                            ORDER BY r.finished""", args):
        if not all(map(_identifier, (row["task"], row["actual"], row["effort"], row["channel"]))):
            continue
        origin = channel_host(row["channel"])
        if host != "all" and origin != host:
            continue
        key = (origin, row["task"], row["actual"], row["effort"], row["channel"])
        if row["finished"] >= start or key in buckets:
            buckets[key]["runs"].append(row)


def _assessment(run, as_of):
    valid = REVIEW_VERDICTS if run["task"] == "cross_verify" else WORK_VERDICTS
    if (run["status"] == "success" and run["verdict"] in valid and _number(run["confirmed"])
            and run["finished"] <= run["confirmed"] <= as_of):
        return run["verdict"]
    return None


def _execution(runs, as_of):
    states = Counter(run["status"] for run in runs)
    attempts = sum(states[state] for state in STATUSES if state != "cancelled")
    verdicts = Counter(verdict for run in runs if (verdict := _assessment(run, as_of)))
    assessed = sum(verdicts.values())
    work_verdicts = sum(verdicts[v] for v in WORK_VERDICTS)
    quality = {"assessed": assessed, "unassessed": states["success"] - assessed,
               "verdicts": {v: count for v, count in sorted(verdicts.items()) if count},
               "first_pass_rate": verdicts["first_pass"] / work_verdicts if work_verdicts else None}
    execution = {"attempts": len(runs), "statuses": {state: states[state] for state in STATUSES},
                 "success_rate": states["success"] / attempts if attempts else None,
                 "retries": sum(run["retry"] for run in runs)}
    for field in ("elapsed", "cost", "tokens"):
        measurements = [run[field] for run in runs if _number(run[field]) and run[field] >= 0
                        and run["status"] != "cancelled" and (field != "elapsed" or run["status"] == "success")]
        execution[field + "_mean"] = mean(measurements) if measurements else None
        execution[field + "_samples"] = len(measurements)
    return quality, execution


def _timeline(scores, runs, end):
    score_days = defaultdict(list)
    run_days = defaultdict(list)
    for score in scores:
        score_days[_day(score["at"])].append(score)
    for run in runs:
        run_days[_day(run["finished"])].append(run)
    for day in sorted(score_days.keys() | run_days.keys()):
        rows = score_days[day]
        values = [row["score"] for row in rows if _number(row["score"])]
        versions = {row["version"] for row in rows if _number(row["score"])}
        comparable = len(versions) <= 1
        day_end = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() + DAY
        as_of = min(end, math.nextafter(day_end, -math.inf))
        quality, execution = _execution(run_days[day], as_of)
        yield {"day": day, "score": mean(values) if values and comparable else None,
               "score_min": min(values, default=None) if comparable else None,
               "score_max": max(values, default=None) if comparable else None,
               "mixed_scoring": not comparable,
               "samples": len(values), "unscored": len(rows) - len(values),
               "dispatches": sum(row["selected"] for row in rows),
               "cooling": sum(row["cooling"] for row in rows), "as_of": as_of,
               "quality": quality, "execution": execution}


def _score_contract(point):
    # Legacy six-factor snapshots are recognizable by their recorded arithmetic.
    for name in ("components", "weights", "metrics"):
        values = point[name]
        if values.keys() != set(DIMENSIONS) or not all(_number(v) for v in values.values()):
            return False
    if not math.isclose(sum(point["components"].values()), point["score"], abs_tol=1e-5):
        return False
    if not math.isclose(sum(point["weights"].values()), 1, abs_tol=1e-5):
        return False
    return all(math.isclose(point["weights"][dim] * point["metrics"][dim], point["components"][dim], abs_tol=1e-5)
               for dim in DIMENSIONS)


def _evidence_window(first, last, runs):
    start = first["evidence_at"]
    end = last["evidence_at"]
    if (not first["recorded_cutoff"] or not last["recorded_cutoff"] or start > end
            or start > first["at"] or end > last["at"]):
        return None, None
    finished = []
    verdicts = Counter()
    for run in runs:
        if start <= run["finished"] < end and run["status"] != "cancelled":
            finished.append(run)
        if (verdict := _assessment(run, end)) and start <= run["confirmed"] < end:
            verdicts[verdict] += 1
    return finished, verdicts


def _drivers(first, last, runs, changed):
    finished, verdicts = _evidence_window(first, last, runs)
    recorded_cutoffs = finished is not None
    states = Counter(run["status"] for run in finished) if recorded_cutoffs else None
    counts = {}
    if recorded_cutoffs:
        counts = {"quality": sum(verdicts.values()), "reliability": len(finished),
                  "latency": sum(r["status"] == "success" and _number(r["elapsed"]) for r in finished),
                  "cost": sum(_number(r["cost"]) for r in finished)}
    for dim in DIMENSIONS:
        w0, w1 = first["weights"][dim], last["weights"][dim]
        m0, m1 = first["metrics"][dim], last["metrics"][dim]
        delta = last["components"][dim] - first["components"][dim]
        weight_effect = (w1 - w0) * (m0 + m1) / 2
        metric_effect = (m1 - m0) * (w0 + w1) / 2
        count = counts.get(dim)
        c0, c1 = first["calibration"].get(dim), last["calibration"].get(dim)
        calibration_changed = _number(c0) and _number(c1) and c0 != c1
        if abs(weight_effect) < 1e-7 and abs(metric_effect) < 1e-7:
            reason = "stable"
        elif "signals_unavailable" in changed:
            reason = "unattributed"
        elif changed:
            reason = "task_conditions_changed"
        elif abs(metric_effect) >= 1e-7 and count and dim in {"quality", "reliability"}:
            reason = "feedback_observed"
        elif abs(metric_effect) >= 1e-7 and count:
            reason = "mixed_metric_inputs"
        elif calibration_changed and abs(weight_effect) > abs(metric_effect):
            reason = "calibration_changed"
        else:
            reason = "unattributed"
        sample_key = "assessed" if dim == "quality" else "samples"
        yield {"dimension": dim, "delta": round(delta, 7),
               "weight_effect": round(weight_effect, 7), "metric_effect": round(metric_effect, 7),
               "reason": reason, "evidence": {"snapshot_samples_before": first[sample_key]
                                              if _number(first[sample_key]) else None,
                                              "snapshot_samples_after": last[sample_key]
                                              if _number(last[sample_key]) else None,
                                              "new_observations": count,
                                              "recorded_cutoffs": recorded_cutoffs,
                                              "verdicts": verdicts if dim == "quality" else None,
                                              "statuses": states if dim == "reliability" else None,
                                              "calibration_delta": round(c1-c0, 7) if calibration_changed else None}}


def _change(scores, runs):
    first = scores[0] if scores else None
    last = scores[-1] if scores else None
    result = {"status": "insufficient_data", "score_delta": None, "drivers": [],
              "scored_snapshots": sum(_number(row["score"]) for row in scores)}
    for prefix, point in (("from", first), ("to", last)):
        result[f"{prefix}_score"] = point["score"] if point and _number(point["score"]) else None
        result[f"{prefix}_at"] = point["at"] if point else None
        result[f"{prefix}_day"] = _day(point["at"]) if point else None
    if not first:
        return result
    if result["from_score"] is None or result["to_score"] is None:
        return {**result, "status": "missing_score"}
    if first["at"] == last["at"]:
        return result
    if (first["version"] == "unknown" or first["version"] != last["version"]
            or not all(map(_score_contract, (first, last)))):
        return {**result, "status": "incompatible_scoring"}
    changed = [key for key in SIGNALS if first["signals"].get(key) != last["signals"].get(key)]
    if first["skills"] != last["skills"]:
        changed.append("skills")
    if not all(point["signals"] for point in (first, last)):
        changed.append("signals_unavailable")
    drivers = sorted(_drivers(first, last, runs, changed), key=lambda d: -abs(d["delta"]))
    return {**result, "status": "mixed_conditions" if changed else "comparable",
            "conditions_changed": changed, "drivers": drivers,
            "score_delta": round(last["score"] - first["score"], 7)}


def report(host="all", task="all", days=7):
    """Return observed UTC days and an endpoint-to-endpoint score breakdown."""
    if not isinstance(host, str) or host not in HOSTS | {"all"} or not _identifier(task):
        raise ValueError("Invalid trend host or task")
    if type(days) not in (str, int) or days not in (7, 30, "7", "30"):
        raise ValueError("Invalid trend host, task or days (use 7 or 30)")
    days = int(days)
    end = time.time()
    start = end - days * DAY
    result = {"host": host, "task": task, "days": days, "since": start, "until": end, "groups": []}
    path = _state_dir() / "execution-v2.sqlite"
    if not path.is_file():
        return result
    buckets = defaultdict(lambda: {"scores": [], "runs": []})
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "decisions" in tables:
            clauses = "created BETWEEN ? AND ?" + (" AND task=?" if task != "all" else "")
            args = [start, end] + ([task] if task != "all" else [])
            _snapshot_rows(db, clauses, args, host, buckets)
        if "runs" in tables:
            _run_rows(db, tables, start, end, host, task, buckets)
    for key, bucket in sorted(buckets.items()):
        scores = bucket["scores"]
        runs = [run for run in bucket["runs"] if run["finished"] >= start]
        quality, execution = _execution(runs, end)
        result["groups"].append({**dict(zip(("host", "task", "model", "effort", "channel"), key)),
                                 "points": list(_timeline(scores, runs, end)),
                                 "change": _change(scores, bucket["runs"]),
                                 "quality": quality, "execution": execution})
    return result
