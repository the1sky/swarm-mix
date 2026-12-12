"""Read only linked execution metadata. Never infer quality from board prose."""

import json
import re
from datetime import datetime
from pathlib import Path
import model_router as mr

ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}")


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def rows(path):
    if path.is_symlink() or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Unsupported transcript")
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            item = json.loads(line)
            if isinstance(item, dict):
                yield item


def matches(text, key, task):
    marker = mr.TASK_MARKER.match(text.strip())
    return bool(marker and marker[1] == task and marker[4] == key)


def claude(session, key, task, child):
    if not child or not ID.fullmatch(child):
        raise ValueError("Supply the actual Claude agent ID")
    root = mr._claude_home() / "projects"
    files = list(root.glob(f"*/{session}/subagents/agent-{child}.jsonl"))
    if len(files) != 1 or root.resolve() not in files[0].resolve().parents:
        raise ValueError("No unique Claude transcript")
    turns = {}
    started = None
    for item in rows(files[0]):
        if item.get("agentId") != child or item.get("sessionId") != session:
            continue
        msg = item.get("message") or {}
        if item.get("type") == "user" and started is None:
            text = msg.get("content", "")
            if isinstance(text, list):
                text = next((x.get("text", "") for x in text if x.get("type") == "text"), "")
            if not matches(text, key, task):
                raise ValueError("Claude task marker mismatch")
            started = timestamp(item["timestamp"])
        if started and item.get("type") == "assistant" and msg.get("id"):
            turns[msg["id"]] = item
    if not turns:
        raise ValueError("No assistant evidence")
    last = list(turns.values())[-1]
    models = {t["message"].get("model") for t in turns.values()}
    if len(models) != 1 or not MODEL.fullmatch(last["message"].get("model", "")):
        raise ValueError("Mixed or unknown Claude model")
    if last["message"].get("stop_reason") != "end_turn" or last.get("isApiErrorMessage"):
        raise ValueError("No completed Claude response")
    actual = last["message"]["model"]
    effort = last.get("effort") or "unknown"
    if effort not in ("minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
        effort = "unknown"
    total = sum(
        (t["message"].get("usage") or {}).get(k, 0) or 0
        for t in turns.values()
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )
    return child, actual, effort, started, timestamp(last["timestamp"]), total or None, "native:claude"


def agy(session, key, task):
    name = mr.agent_name(key)
    roots = {p.resolve() for p in (mr._agy_root(), Path.home() / ".gemini" / "antigravity-cli")}
    found = []
    for base in roots:
        folder = base / "brain" / session / ".system_generated"
        roster = folder / "swarm" / "members.json"
        transcript = folder / "logs" / "transcript.jsonl"
        if roster.is_file():
            member = json.loads(roster.read_text()).get("members", {}).get(name)
            if member:
                board = folder / "swarm" / "board.jsonl"
                end = f"[swarm-complete={key}]"
                posts = list(rows(board))
                if not any(
                    row.get("agent") == name and str(row.get("text", "")).splitlines()[:1] == [end]
                    for row in posts
                ):
                    raise ValueError("No matching worker completion")
                if not any(
                    row.get("kind") == "brief" and matches(str(row.get("text", "")), key, task)
                    for row in posts
                ):
                    raise ValueError("No matching worker brief")
                found.append((base, member["conversation_id"], member.get("applied_model"), "native:agy"))
                continue
        if not transcript.is_file():
            continue
        pending = False
        for row in rows(transcript):
            if row.get("type") == "PLANNER_RESPONSE":
                pending = False
                for call in row.get("tool_calls") or []:
                    if call.get("name") != "invoke_subagent":
                        continue
                    args = call.get("args", {})
                    if args.get("TypeName", "").strip('"') != name:
                        continue
                    prompt = args.get("Prompt", "")
                    if prompt.startswith('"'):
                        prompt = json.loads(prompt)
                    pending = matches(prompt, key, task)
            elif pending and row.get("type") == "GENERIC" and row.get("status") == "DONE":
                content = row.get("content", "")
                match = re.search(
                    r'Created the following subagent:\s*\{\s*"conversationId":\s*"([a-zA-Z0-9_-]+)"',
                    content,
                )
                if match:
                    found.append((base, match[1], None, "native:agy:subagent"))
                    pending = False
    if len(found) != 1:
        raise ValueError("Missing or ambiguous linked Antigravity worker")
    base, child, applied, channel = found[0]
    if not ID.fullmatch(child):
        raise ValueError("Invalid child ID")
    path = base / "brain" / child / ".system_generated/logs/transcript.jsonl"
    if (base / "brain").resolve() not in path.resolve().parents:
        raise ValueError("Transcript outside host storage")
    events = list(rows(path))
    plans = [r for r in events if r.get("type") == "PLANNER_RESPONSE" and r.get("status") == "DONE"]
    if not plans or (
        channel == "native:agy:subagent" and (not plans[-1].get("content") or plans[-1].get("tool_calls"))
    ):
        raise ValueError("No completed native worker result")
    models = {r["model"] for r in plans if r.get("model")}
    if len(models) > 1 or any(
        c.get("name") in ("invoke_subagent", "run_command") and "bridge.py" in str(c)
        for p in plans
        for c in p.get("tool_calls") or []
    ):
        raise ValueError("Mixed or delegated worker evidence")
    actual = next(iter(models), applied)
    if not actual or not MODEL.fullmatch(actual):
        raise ValueError("Unknown Antigravity model")
    effort = mr.canonicalize_model_id(actual)[1] if mr.EFFORT_SUFFIX_RE.search(actual) else "unknown"
    total = sum(
        int(r.get(k, 0) or 0) for r in plans for k in ("input_tokens", "cache_read_tokens", "output_tokens")
    )
    return (
        child,
        actual,
        effort,
        timestamp(events[0]["created_at"]),
        timestamp(plans[-1]["created_at"]),
        total or None,
        channel,
    )


def sync(key, child=None):
    with mr.evidence_db() as db:
        row = db.execute("SELECT * FROM decisions WHERE id=?", (key,)).fetchone()
    if not row or not ID.fullmatch(row["session"] or ""):
        raise ValueError("Native sync requires a dispatch bound to a host session")
    snap = json.loads(row["snapshot"])
    host = snap.get("host")
    if host not in ("agy", "claude") or snap.get("external"):
        raise ValueError("Expected a native host decision")
    session, task = row["session"], row["task"]
    record = agy(session, key, task) if host == "agy" else claude(session, key, task, child)
    cid, actual, effort, start, end, tokens, channel = record
    if end < start or end < row["created"] - 5:
        raise ValueError("Invalid execution times")
    rid = host + ":" + session + ":" + cid
    planned = mr.PAREN_EFFORT_RE.sub("", row["model"])
    changed = mr.record_run(
        rid,
        task,
        actual,
        effort,
        channel,
        "success",
        finished=end,
        elapsed=end - start or None,
        planned=planned,
        session=session,
        tokens=tokens,
        decision=key,
        retry_of=snap.get("retry_of"),
    )
    return {
        "run_id": rid,
        "recorded": changed,
        "actual": actual,
        "effort": effort,
        "channel": channel,
        "model_match": mr.canonicalize_model_id(actual)[0] == mr.canonicalize_model_id(planned)[0],
        "effort_match": effort == row["effort"] if effort != "unknown" else None,
    }


def sync_pending(host):
    """Bounded import for registered native dispatches only. Ignore incomplete transcripts."""
    import time

    with mr.evidence_db() as db:
        pending = list(
            db.execute(
                """SELECT d.id,d.session FROM decisions d
          WHERE d.created>=? AND json_extract(d.snapshot,'$.host')=?
          AND json_extract(d.snapshot,'$.channel')='native' AND d.session IS NOT NULL
          AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.decision=d.id)
          ORDER BY d.created DESC LIMIT 24""",
                (time.time() - 7 * 86400, host),
            )
        )
    count = 0
    for key, session in pending:
        if not ID.fullmatch(session):
            continue
        try:
            child = None
            if host == "claude":
                root = mr._claude_home() / "projects"
                ids = []
                for path in root.glob(f"*/{session}/subagents/agent-*.jsonl"):
                    if root.resolve() not in path.resolve().parents or path.is_symlink():
                        continue
                    with path.open("rb") as f:
                        if ("dispatch=" + key + "]").encode() in f.read(65536):
                            ids.append(path.stem[6:])
                if len(ids) != 1:
                    continue
                child = ids[0]
            count += int(sync(key, child)["recorded"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return count
