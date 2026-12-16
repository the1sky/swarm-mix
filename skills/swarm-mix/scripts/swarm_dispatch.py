#!/usr/bin/env python3
"""One dispatch contract for native hosts and isolated, bounded text calls."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
import agy_bridge
import codex_bridge
import journal
import model_router as mr
import provider_bridge

ROOT = Path(__file__).resolve().parents[3]
HOSTS = ("agy", "claude", "codex")
SAFE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,158}")


def claude_ready():
    binary = mr._find_bin("SWARM_MIX_CLAUDE_BIN", "claude")
    if not binary:
        return False
    if os.environ.get("ANTHROPIC_API_KEY"):
        return True
    try:
        p = subprocess.run([binary, "auth", "status", "--json"], capture_output=True, text=True, timeout=5)
        return p.returncode == 0 and json.loads(p.stdout).get("loggedIn") is True
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return False


def native_probe(host, *, explicit_agy=False):
    """Use the same ready check for native dispatch and its read-only preview."""
    if host == "claude" and not claude_ready():
        return None, ("native",)
    if host == "agy" and not explicit_agy:
        try:
            _, routes = agy_bridge.discover()
            return frozenset(mid for variants in routes.values() for mid in variants.values()), ()
        except (RuntimeError, OSError, subprocess.SubprocessError):
            return None, ("native",)
    return None, ()


def preflight(
    plan,
    task,
    *,
    channel="native",
    model=None,
    family=None,
    effort=None,
    exclude=(),
    session=None,
    dispatch=None,
    trial_budget=None,
    context=None,
    min_context=0,
    retry_of=None,
    blocked=(),
    execute=False,
    include_unavailable=False,
):
    """Rank once, then filter for the requested execution surface before exploration."""
    host = plan["host"]
    profile = plan["task_profiles"][task]
    context = context or {}
    effort = effort or profile.get("preferred_effort", "medium")
    candidates = {(m["channel"], m["id"]): m for m in plan["models"]}
    options, reasons = [], {}
    for record in plan["rankings"].get(task, []):
        mid, route = record["id"], record["channel"]
        m = candidates.get((route, mid))
        if not m:
            continue
        name = mr.PAREN_EFFORT_RE.sub("", mid)
        if execute and route == "native":
            reasons[mid] = ["外部执行不能冒充原生代理"]
        elif route in blocked:
            reasons[mid] = ["通道未登录或不可用"]
        elif not SAFE.fullmatch(name) or "orchestrator" in name:
            reasons[mid] = ["非可执行模型"]
        elif (
            m["effort"] != effort
            or name in exclude
            or (model and model != name)
            or (family and family != m["vendor"])
        ):
            continue
        elif channel != "auto" and channel != route:
            continue
        elif route == "native" and host == "agy" and plan["pools"].get("agy") == "agy_builtin_fallback":
            reasons[mid] = ["没有实时候选目录"]
        elif route == "agy-cli" and not agy_bridge.AGY_ID.fullmatch(name):
            reasons[mid] = ["外部 CLI 未声明支持该型号"]
        else:
            options.append({"model": name, "effort": effort, "channel": route, "evidence": record})
    if not options and not include_unavailable:
        return {"basis": "unavailable", "host": host, "task": task, "blocked": list(blocked)}, None
    index, trial = 0, {"reason": "no_trial"}
    if options and dispatch and context.get("risk") == "low" and not model and not retry_of:
        index, trial = mr.reserve_trial(
            task, options, dispatch, plan["exploration"], limit=trial_budget, host=host
        )
    result = (
        dict(options[index], host=host, task=task, exploration=trial)
        if options else {"basis": "unavailable", "host": host, "task": task, "blocked": list(blocked)}
    )
    if not options and "native" in blocked:
        for candidate in plan["models"]:
            if candidate["channel"] == "native":
                reasons.setdefault(candidate["id"], ["通道未登录或不可用"])
    snap = journal.snapshot(
        plan,
        task,
        result,
        [o["evidence"] for o in options],
        external=execute,
        channel_filter=channel,
        model=model,
        family=family,
        effort=effort,
        exclude=exclude,
        min_context=min_context,
        context=context,
        retry_of=retry_of,
        exclusions=reasons,
    )
    if not options:
        return result, snap
    if dispatch:
        snap = journal.persist(dispatch, session, snap, allow_replay=not execute)
        result.update(dispatch_id=dispatch, task_name=mr.agent_name(dispatch))
    result.update(
        basis=snap["basis"], alternatives=[o["model"] for i, o in enumerate(options) if i != index][:3]
    )
    if result["channel"] == "native":
        result["carrier"] = {"agy": "swarm.add", "claude": "Agent", "codex": "spawn_agent"}[host]
    else:
        result["carrier"] = result["channel"]
    return result, snap


def native_view(host):
    """Read-only preview. No dispatch ID, no trial budget consumption."""
    plan = mr.compute_routing_plan(host)
    blocked = [] if host != "claude" or claude_ready() else ["native"]
    rows, previews = {}, {}
    for task in plan["task_profiles"]:
        result, snap = preflight(plan, task, blocked=blocked)
        rows[task] = result
        if snap:
            previews[task] = snap
    return {
        "host": host,
        "plan_available": True,
        "catalog_available": True,
        "warnings": ["Claude Code 未登录。仅显示模型建议。"] if blocked else [],
        "catalog": [
            {
                "id": m["id"],
                "display_name": m["display_name"],
                "hidden": not m["available"],
                "efforts": [m["effort"]],
            }
            for m in plan["models"]
            if m["channel"] == "native"
        ],
        "recommendations": plan["recommendations"],
        "candidates": plan["models"],
        "previews": previews,
        "dispatches": rows,
        "text_dispatches": {},
    }


def _claude(text, slug, effort):
    binary = mr._find_bin("SWARM_MIX_CLAUDE_BIN", "claude")
    with tempfile.TemporaryDirectory(prefix="sm-claude-") as folder:
        p = subprocess.run(
            [
                binary,
                "-p",
                "--model",
                slug,
                "--effort",
                effort,
                "--tools",
                "",
                "--no-session-persistence",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--output-format",
                "json",
            ],
            input=text,
            text=True,
            capture_output=True,
            cwd=folder,
            timeout=280,
            env={k: v for k, v in os.environ.items() if k != "CLAUDECODE"},
        )
    if p.returncode:
        if any(k in (p.stderr + p.stdout).lower() for k in ("oauth", "not logged in", "authenticate")):
            raise PermissionError("Claude authentication failed")
        raise RuntimeError("Claude CLI did not complete")
    result = json.loads(p.stdout)
    models = list(result.get("modelUsage", {}))
    if (
        len(models) != 1
        or not SAFE.fullmatch(models[0])
        or result.get("is_error")
        or not result.get("result")
    ):
        raise ValueError("Missing verified Claude model or response")
    raw = result.get("usage", {})
    tokens = sum(
        raw.get(k, 0)
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )
    return models[0], result["result"], tokens or None, result.get("total_cost_usd")


def _codex(text, slug, effort):
    binary = codex_bridge._find_codex_bin()
    if not binary:
        raise RuntimeError("Codex unavailable")
    with tempfile.TemporaryDirectory(prefix="sm-codex-") as folder:
        args = [binary, "exec", "--skip-git-repo-check", "--json", "-s", "read-only", "-m", slug]
        for option in (
            f'model_reasoning_effort="{effort}"',
            "features.apps=false",
            "features.plugins=false",
            "features.shell_tool=false",
            "skills.include_instructions=false",
            "features.memories=false",
        ):
            args.extend(["-c", option])
        try:
            import tomllib

            config = tomllib.loads((mr._codex_home() / "config.toml").read_text())
            for name in config.get("mcp_servers", {}):
                if re.fullmatch(r"[\w-]+", name):
                    args.extend(["-c", f"mcp_servers.{name}.enabled=false"])
        except (ImportError, OSError, ValueError):
            pass
        proc = subprocess.run(
            [*args, "-"], cwd=folder, input=text, text=True, capture_output=True, timeout=280
        )
    if proc.returncode:
        raise RuntimeError("Codex did not complete")
    events = [json.loads(s) for s in proc.stdout.splitlines() if s.startswith("{")]
    sid = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
    messages = [
        e["item"]["text"]
        for e in events
        if e.get("type") == "item.completed" and e.get("item", {}).get("type") == "agent_message"
    ]
    done = next((e for e in reversed(events) if e.get("type") == "turn.completed"), None)
    if not sid or not messages or not done:
        raise ValueError("No Codex execution evidence")
    import contextlib

    path = mr._codex_home() / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT model,reasoning_effort FROM threads WHERE id=?", (sid,)).fetchone()
    if not row or not row[0] or row[1] != effort:
        raise ValueError("Unverified Codex execution")
    usage = done.get("usage", {})
    return (
        row[0],
        messages[-1],
        (usage.get("input_tokens", 0) + usage.get("output_tokens", 0)) or None,
        None,
    )


def execute(result, text, session=None, retry_of=None):
    mid, effort = result["model"], result["effort"]
    decision = result["dispatch_id"]
    channel = result["evidence"]["execution_channel"]
    actual = "unknown"
    usage = {}
    rid = result["host"] + "-" + secrets.token_hex(16)
    status = "error"
    tokens = cost = None
    start = time.monotonic()
    try:
        if result["channel"] == "agy-cli":
            answer = agy_bridge.run_text(mr._find_bin("SWARM_MIX_AGY_BIN", "agy"), mid, text, usage)
            actual = usage.get("observed_model", "unknown")
            tokens = usage.get("tokens")
        elif result["channel"] == "codex-bridge":
            actual, answer, tokens, cost = _codex(text, mid, effort)
        elif result["channel"] == "claude-cli":
            actual, answer, tokens, cost = _claude(text, mid, effort)
        elif provider_bridge.is_external_channel(result["channel"]):
            res = provider_bridge.run_provider(result["channel"], mid, effort, text)
            actual = res["actual_model"]
            answer = res["answer"]
            tokens = res["tokens"]
            cost = res["cost"]
            usage["model_observed_mode"] = res.get("model_observed_mode", "declared")
            if res.get("input_tokens") is not None or res.get("output_tokens") is not None:
                usage["bridge_telemetry"] = {
                    "channel": result["channel"],
                    "model": actual,
                    "turns": 1,
                    "input_tokens": res.get("input_tokens") or 0,
                    "cache_read_tokens": res.get("cache_read_tokens") or 0,
                    "output_tokens": res.get("output_tokens") or 0,
                }
        else:
            raise ValueError("Only explicit CLI routes can be executed")
        if not answer.strip():
            raise ValueError("Empty response")
        if usage.get("model_observed_mode", "observed") == "observed" and mr.canonicalize_model_id(actual)[0] != mr.canonicalize_model_id(mid)[0]:
            raise ValueError("Requested and actual models differ")
        status = "success"
        if usage.get("bridge_telemetry"):
            print(
                "[SWARM_BRIDGE_USAGE] " + json.dumps(usage["bridge_telemetry"], ensure_ascii=False),
                file=sys.stderr,
            )
        return answer
    except (TimeoutError, subprocess.TimeoutExpired):
        status = "timeout"
        raise
    except PermissionError:
        status = "auth"
        raise
    except KeyboardInterrupt:
        status = "cancelled"
        raise
    finally:
        actual = usage.get("observed_model", actual)
        elapsed = time.monotonic() - start
        mr.record_run(
            rid,
            result["task"],
            actual,
            effort,
            channel,
            status,
            planned=mid,
            elapsed=elapsed,
            retry_of=retry_of,
            cost=cost,
            decision=decision,
            session=session,
            tokens=tokens,
        )
        print(
            json.dumps(
                {
                    "run_id": rid,
                    "decision": decision,
                    "actual": actual,
                    "channel": channel,
                    "status": status,
                    "elapsed": round(elapsed, 3),
                    "tokens": tokens,
                }
            ),
            file=sys.stderr,
        )


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    argv = sys.argv[1:] if argv is None else argv
    selector = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    selector.add_argument("--host")
    selector.add_argument("--channel")
    selector.add_argument("--run", action="store_true")
    route, remaining = selector.parse_known_args(argv)
    if route.host == "codex" and not route.run and route.channel in (None, "native"):
        entry = ROOT / "platforms/codex/models/models_data.py"
        if not entry.is_file():
            p.error("Codex native dispatch requires the full plugin")
        return subprocess.call([sys.executable, "-B", str(entry), *remaining])
    if argv[:1] == ["sync"]:
        import native_evidence

        p.add_argument("--dispatch-id", required=True)
        p.add_argument("--agent-id")
        a = p.parse_args(argv[1:])
        print(json.dumps(native_evidence.sync(a.dispatch_id, a.agent_id)))
        return 0
    p.add_argument("--host", choices=HOSTS, required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--channel", help="Execution channel: native, auto, agy-cli, claude-cli, codex-bridge, or a configured external provider ID")
    p.add_argument("--run", action="store_true", help="Execute an authorized text task from stdin")
    p.add_argument("--model")
    p.add_argument("--family")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max", "ultra"])
    p.add_argument("--retry-of")
    p.add_argument("--exclude", action="append", default=[])
    p.add_argument("--min-context", type=int, default=0)
    p.add_argument("--author-family")
    p.add_argument("--agy-models-json")
    p.add_argument("--claude-models", help="Comma-separated native IDs, for an authenticated host")
    mr.add_pressure_flags(p, dispatch=True)
    opts = p.parse_args(argv)
    context = mr.pressures(opts, p)
    channel = opts.channel or ("auto" if opts.run else "native")
    builtin_channels = ("native", "auto", "agy-cli", "claude-cli", "codex-bridge")
    if channel not in builtin_channels and not provider_bridge.is_external_channel(channel):
        p.error(f"Unknown channel: {channel}")
    if (
        opts.dispatch_id
        and not opts.run
        and (not opts.session_id or not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", opts.session_id))
    ):
        p.error("Native dispatch requires the actual parent --session-id")
    if opts.run and channel == "native":
        p.error("Native tools are invoked by the host. Select an explicit CLI channel")
    if not opts.run and channel != "native":
        p.error("Only native preflight is available without --run")
    if opts.run and not opts.dispatch_id:
        opts.dispatch_id = opts.host + "-" + secrets.token_hex(12)
    if opts.task not in mr.load_priors()["task_profiles"]:
        p.error("Unknown task profile")
    text = sys.stdin.read(agy_bridge.MAX_TEXT + 1) if opts.run else ""
    if opts.run and (not text.strip() or len(text.encode()) > agy_bridge.MAX_TEXT):
        p.error("A non-empty authorized task of at most 96000 bytes is required")
    agy_ids, native_blocked = (None, ()) if opts.run else native_probe(opts.host, explicit_agy=bool(opts.agy_models_json))
    blocked = list(native_blocked)
    if opts.run and channel in ("auto", "codex-bridge") and not codex_bridge.probe_codex()["available"]:
        blocked.append("codex-bridge")
    if opts.run and (opts.host == "claude" or channel in ("auto", "claude-cli")):
        if not claude_ready():
            blocked.append("claude-cli")
    if opts.run and channel in ("auto", "agy-cli"):
        try:
            _, routes = agy_bridge.discover()
            agy_ids = {mid for variants in routes.values() for mid in variants.values()}
        except (RuntimeError, OSError, subprocess.SubprocessError):
            blocked.append("agy-cli")
    if opts.run:
        ext_targets = provider_bridge.list_external_channel_ids() if channel == "auto" else (
            [channel] if provider_bridge.is_external_channel(channel) else []
        )
        for ext_id in ext_targets:
            if not provider_bridge.probe_external_channel(ext_id).get("available"):
                blocked.append(ext_id)
    if opts.agy_models_json:
        data = json.loads(opts.agy_models_json)
        if not data.get("models") or not all(SAFE.fullmatch(v) for v in data["models"]):
            p.error("Invalid Antigravity catalog")
    native_ids = None
    if opts.claude_models:
        if opts.host != "claude" or not all(SAFE.fullmatch(x) for x in opts.claude_models.split(",")):
            p.error("Invalid Claude host catalog")
        native_ids = [
            (x, opts.effort or mr.load_priors()["task_profiles"][opts.task]["preferred_effort"])
            for x in opts.claude_models.split(",")
        ]
    plan = mr.compute_routing_plan(
        opts.host,
        context=context,
        min_context=opts.min_context,
        author_family=opts.author_family,
        live_agy=agy_ids,
        agy_models_json=opts.agy_models_json,
        live_claude=native_ids,
        cli_execution=opts.run,
    )
    chosen, _ = preflight(
        plan,
        opts.task,
        channel=channel,
        effort=opts.effort,
        model=opts.model,
        family=opts.family,
        session=opts.session_id,
        dispatch=opts.dispatch_id,
        context=context,
        trial_budget=opts.trial_budget,
        execute=opts.run,
        retry_of=opts.retry_of,
        exclude=opts.exclude,
        min_context=opts.min_context,
        blocked=blocked,
    )
    print(json.dumps(chosen, ensure_ascii=False), file=sys.stderr if opts.run else sys.stdout, flush=True)
    if chosen["basis"] == "unavailable":
        return 2
    if opts.run:
        print(execute(chosen, text, opts.session_id, opts.retry_of))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error) as exc:
        print("Dispatch failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(2)
