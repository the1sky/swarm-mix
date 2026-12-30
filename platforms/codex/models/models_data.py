"""Combine the upstream routing plan, the Codex catalog, and local run metadata."""

import argparse
import json
import os
import select
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dispatch import read_profiles, select_dispatches, task_policy


ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "skills" / "swarm-mix" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from model_router import compute_routing_plan, add_pressure_flags, pressures, reserve_trial, agent_name
from swarm_tokens import _parse_codex_rollout
import journal
import route_health


DESKTOP_CLI = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
ROLE_TIERS = {
    "std-author": "L2",
    "luna-worker": "L2",
    "fast-scout": "L3",
    "monitor": "L3",
}


def read_catalog():
    cli = str(DESKTOP_CLI) if DESKTOP_CLI.is_file() else shutil.which("codex")
    if not cli:
        raise OSError("Codex CLI unavailable")

    args = [cli]
    if os.environ.get("SWARM_MIX_SESSION_CATALOG"):
        args.extend(["-c", "model_catalog_json=" + json.dumps(os.environ["SWARM_MIX_SESSION_CATALOG"])])
    with subprocess.Popen([*args, "app-server", "--stdio"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            return query_catalog(process)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()


def query_catalog(process):
    buffer = bytearray()
    deadline = time.monotonic() + 8

    def send(packet):
        process.stdin.write(json.dumps(packet).encode() + b"\n")
        process.stdin.flush()

    def request(number, method, params):
        send({"id": number, "method": method, "params": params})
        while time.monotonic() < deadline:
            offset = buffer.find(b"\n")
            if offset < 0:
                remaining = max(0, deadline - time.monotonic())
                ready, _, _ = select.select([process.stdout], [], [], remaining)
                chunk = os.read(process.stdout.fileno(), 65536) if ready else b""
                if not chunk:
                    break
                buffer.extend(chunk)
                continue
            message = json.loads(buffer[:offset])
            del buffer[:offset + 1]
            if message.get("id") == number:
                if "error" in message:
                    raise OSError(f"{method} failed")
                return message["result"]
        raise TimeoutError(f"{method} did not return a response")

    request(0, "initialize", {"clientInfo": {"name": "swarm_mix_models", "version": "1.0.0"}})
    send({"method": "initialized"})
    models = []
    cursor = None
    for number in range(1, 11):
        params = {"includeHidden": True, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        page = request(number, "model/list", params)
        models.extend(page["data"])
        cursor = page.get("nextCursor")
        if not cursor:
            return models
    raise OSError("model/list did not finish paginating")


def catalog_row(raw):
    return {
        "id": raw.get("model") or raw["id"],
        "display_name": raw.get("displayName"),
        "hidden": bool(raw.get("hidden")),
        "efforts": [item["reasoningEffort"] for item in raw.get("supportedReasoningEfforts", [])],
    }


def read_catalog_rows():
    return [catalog_row(row) for row in read_catalog()]


def read_run_header(path):
    try:
        with path.open(encoding="utf-8") as stream:
            event = json.loads(stream.readline(65536))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(event, dict) or event.get("type") != "session_meta":
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return None
    session_id = payload.get("id") or payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    source = payload.get("source")
    spawn = source.get("subagent") if isinstance(source, dict) else None
    relation = spawn.get("thread_spawn") if isinstance(spawn, dict) else None
    return session_id, payload.get("parent_thread_id") or (relation.get("parent_thread_id") if isinstance(relation, dict) else None)


def read_runs(session_root, thread_id=None):
    paths = sorted(session_root.glob("*/*/*/rollout-*.jsonl"), key=lambda p: p.name, reverse=True)
    indexed = {}
    for path in paths[:240]:
        header = read_run_header(path)
        if header:
            indexed[header[0]] = (header[1], path)

    if thread_id is None:
        thread_id = next((info[0] for info in indexed.values() if info[0]), None)
    members = [path for sid, (parent, path) in indexed.items() if sid == thread_id or parent == thread_id] if thread_id else []
    if thread_id and thread_id not in indexed:
        members.extend(path for path in paths[240:] if path.name.endswith(f"-{thread_id}.jsonl"))
    runs = []
    for path in members[:40]:
        record = _parse_codex_rollout(path)
        if not record:
            continue
        leader = record["sid"] == thread_id
        role = "主会话" if leader else record["role"]
        runs.append({
            "tier": "L1" if leader else ROLE_TIERS.get(role),
            "role": role,
            "model": record["model_id"],
            "channel": route_health.route_name(record.get("provider"), record["model_id"]),
            "failure": record.get("failure", ""),
            "effort": record["effort"],
            "state": record["run_state"],
            "updated_at": datetime.fromtimestamp(record["mtime"], timezone.utc).isoformat(),
        })
    return {"thread": thread_id[:8] if thread_id else None, "runs": runs}


def get_model_view(codex_home, *, author_family=None, min_context=0, refresh=False, context=None,
                   dispatch_id=None, tasks=(), trial_budget=None, session_id=None, retry_of=None,
                   read_only=False, catalog_reader=None, **constraints):
    if read_only and dispatch_id:
        raise ValueError("Read-only routing cannot commit a dispatch")
    warnings = []
    plan_available = True
    try:
        plan = compute_routing_plan(host="codex", author_family=author_family,
                                    min_context=min_context, refresh_agy=refresh, context=context, read_only=read_only)
    except Exception as error:
        print(f"Models routing read failed: {type(error).__name__}", file=sys.stderr)
        warnings.append("Swarm Mix 路由暂不可用。")
        plan_available = False
        plan = {"recommendations": {}, "models": []}
    try:
        catalog = (catalog_reader or read_catalog_rows)()
        catalog_available = True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        warnings.append("Codex 模型目录暂不可用，目录状态显示为未知。")
        catalog = []
        catalog_available = False
    profiles = read_profiles(codex_home / "agents", ROOT / "platforms" / "codex" / "agents")
    def choose(task, options):
        if (context or {}).get("risk") != "low" or task not in tasks or retry_of:
            return 0, {"reason": "no_trial"}
        return reserve_trial(task, options, dispatch_id, plan.get("exploration", {}), limit=trial_budget)
    captured = {}
    dispatches = select_dispatches(plan, catalog if catalog_available else None, profiles,
                                   choose=choose if dispatch_id else None, capture=captured, **constraints)
    traces = {}
    for task, result in dispatches.items():
        profile = plan.get("task_profiles", {}).get("scout_daemon" if task == "monitor" else task)
        if profile is None:
            continue
        effort = result.get("effort") or constraints.get("requested_effort") or task_policy(task, profile)[1]
        traces[task] = journal.snapshot(plan, task, result, captured[task], context=context, min_context=min_context,
                    catalog=catalog if catalog_available else None, effort=effort,
                    family=constraints.get("family"), model=constraints.get("model"),
                    text_only=constraints.get("text_only"), scoped_tools=constraints.get("scoped_tools"),
                    exclude=constraints.get("exclude", ()), retry_of=retry_of)
        if dispatch_id and task in tasks and result.get("model"):
            traces[task] = journal.persist(dispatch_id, session_id, traces[task])
            result["dispatch_id"] = dispatch_id
            result["task_name"] = agent_name(dispatch_id)
    text_routes = select_dispatches(plan, catalog if catalog_available else None, profiles,
                                     **{**constraints, "text_only": True})
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "recommendations": plan["recommendations"],
        "plan_available": plan_available,
        "candidates": plan["models"],
        "catalog": catalog,
        "catalog_available": catalog_available,
        "dispatches": dispatches,
        "previews": traces,
        "text_dispatches": text_routes,
        "warnings": warnings,
    }


def get_snapshot(session_root, thread_id=None, host="codex"):
    if host in ("agy", "claude"):
        from swarm_dispatch import native_view
        view=native_view(host)
        view["generated_at"]=datetime.now(timezone.utc).isoformat()
        view["history"]=journal.history()
        group=[entry for entry in view["history"] if entry["host"]==host and entry["attempts"]]
        sid=thread_id or next((entry["session"] for entry in group if entry["session"]),None)
        view["execution"]={"thread":sid[:13] if sid else None,"runs":[
            {"role":run["channel"],"model":run["actual"],"effort":run["effort"],
             "state":"completed" if run["status"]=="success" else "error",
             "updated_at":datetime.fromtimestamp(run["finished"],timezone.utc).isoformat()}
            for entry in group if sid and entry["session"]==sid for run in entry["attempts"]]}
        return view
    view = get_model_view(session_root.parent)
    view["host"]="codex"
    view["routing"] = route_health.report(session_root.parent)
    for row in view["catalog"]:
        row["channel"] = (route_health.route_name("swarm_mix", row["id"])
                          if os.environ.get("SWARM_MIX_SESSION_CATALOG") or row["id"].startswith("swarm/")
                          else view["routing"]["default"])
    view["history"] = journal.history()
    try:
        view["execution"] = read_runs(session_root, thread_id)
    except OSError:
        view["warnings"].append("本机会话记录暂不可读取。")
        view["execution"] = {"thread": thread_id[:8] if thread_id else None, "runs": []}
    return view


def main():
    parser = argparse.ArgumentParser(description="Resolve native Codex dispatch from the Models routing plan.")
    parser.add_argument("--task", action="append", required=True)
    parser.add_argument("--family", help="Restrict to a vendor, e.g. google or anthropic")
    parser.add_argument("--model", help="Require an exact model ID")
    parser.add_argument("--effort", help="Explicit requested effort")
    parser.add_argument("--exclude", action="append", default=[], help="Exclude a failed model ID")
    parser.add_argument("--author-family")
    parser.add_argument("--retry-of", help="Failed run ID for a separate retry")
    parser.add_argument("--min-context", type=int, default=0)
    parser.add_argument("--refresh", action="store_true")
    add_pressure_flags(parser, dispatch=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--text-only", action="store_true", help="Allow text-only agents with no Codex tools")
    mode.add_argument("--scoped-tools", action="store_true", help="Use explicit Codex files and test scope")
    args = parser.parse_args()
    if args.dispatch_id and len(args.task) != 1:
        parser.error("A committed dispatch requires exactly one task")
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    view = get_model_view(codex_home, family=args.family, model=args.model, exclude=args.exclude,
                          author_family=args.author_family, min_context=args.min_context,
                          refresh=args.refresh, text_only=args.text_only, scoped_tools=args.scoped_tools,
                          requested_effort=args.effort,
                          context=pressures(args, parser), dispatch_id=args.dispatch_id,
                          tasks=args.task, trial_budget=args.trial_budget, session_id=args.session_id, retry_of=args.retry_of)
    for task in args.task:
        if task not in view["dispatches"]:
            parser.error("No routing profile available for " + task)
    selected = {task: view["dispatches"][task] for task in args.task}
    print(json.dumps({"dispatches": selected, "warnings": view["warnings"]}, ensure_ascii=False, indent=2))
    return 0 if view["plan_available"] and all(result.get("agent_type") for result in selected.values()) else 2


if __name__ == "__main__":
    sys.exit(main())
