"""Shared, isolated Antigravity inference transport. Tool authority stays with the host."""

import json
import os
import re
import select
import signal
import socket
import subprocess
import tempfile
import time

import planner
from model_router import _find_bin, _state_dir

AGY_ID = re.compile(r"((?:gemini|claude)-[a-z0-9.-]+)-(low|medium|high|xhigh|max|ultra)")
MAX_TEXT = 96000


def discover():
    binary = _find_bin("SWARM_MIX_AGY_BIN", "agy")
    if not binary:
        raise RuntimeError("Antigravity CLI unavailable")
    probe = subprocess.run([binary, "models"], capture_output=True, text=True, timeout=60, check=True)
    routes = {}
    for line in probe.stdout.splitlines():
        mid = line.strip().split()[0] if line.strip() else ""
        match = AGY_ID.fullmatch(mid)
        if match and "orchestrator" not in mid:
            routes.setdefault("swarm/" + match[1], {})[match[2]] = mid
    if not routes:
        raise RuntimeError("No eligible Antigravity models")
    return binary, routes


def health_file(mid):
    if not AGY_ID.fullmatch(mid):
        raise ValueError("Invalid model id")
    return _state_dir() / "codex-health" / (mid + ".json")


def report(mid, ok):
    target = health_file(mid)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as tmp:
        json.dump({"ok": ok, "at": time.time()}, tmp)
    os.replace(tmp.name, target)


def parse_result(data, mid):
    actual, result = None, {}
    for line in data.splitlines():
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("Malformed event")
        if event.get("event") == "init":
            if not isinstance(event.get("init"), dict) or actual is not None:
                raise ValueError("Missing or repeated model identity")
            actual = event["init"].get("model")
        if event.get("event") == "result":
            result = event["result"]
    if (
        actual != mid
        or not isinstance(result, dict)
        or result.get("status") != "SUCCESS"
        or not isinstance(result.get("response"), str)
        or not result["response"].strip()
    ):
        raise ValueError("Missing successful result or model mismatch")
    return result["response"].strip()


def run_with_cancellation(args, folder, packet, connection):
    import time

    deadline = time.monotonic() + 285
    with subprocess.Popen(
        args,
        cwd=folder,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            while True:
                try:
                    out, err = process.communicate(packet, timeout=2)
                    result = subprocess.CompletedProcess(args, process.returncode, out, err)
                    result.check_returncode()
                    return result
                except subprocess.TimeoutExpired:
                    packet = None
                    if time.monotonic() > deadline:
                        raise
                    if connection is not None and select.select([connection], [], [], 0)[0]:
                        if connection.recv(1, socket.MSG_PEEK) == b"":
                            raise ConnectionAbortedError("Codex cancelled the turn") from None
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def run_text(binary, mid, text, usage=None, *, planning=False, connection=None):
    if not AGY_ID.fullmatch(mid) or not text.strip() or len(text.encode()) > MAX_TEXT:
        raise ValueError("Invalid model or task size")
    prompt = (
        text
        if planning
        else "Answer this isolated text task directly. No tools, files, commands or delegation.\n" + text
    )
    try:
        with tempfile.TemporaryDirectory(prefix="swarm-text-") as folder:
            proc = run_with_cancellation(
                planner.command(binary, mid), folder, planner.packet(prompt), connection
            )
        if usage is not None:
            for line in proc.stdout.splitlines():
                event = json.loads(line)
                if (
                    isinstance(event, dict)
                    and event.get("event") == "init"
                    and isinstance(event.get("init"), dict)
                ):
                    observed = event["init"].get("model")
                    if isinstance(observed, str) and AGY_ID.fullmatch(observed):
                        usage["observed_model"] = observed
                    break
        output = parse_result(proc.stdout, mid)
        if usage is not None:
            for line in proc.stdout.splitlines():
                event = json.loads(line)
                if event.get("event") == "result":
                    raw = event["result"].get("usage") or {}
                    usage.update(planner.usage_fields(raw))
    except (ConnectionAbortedError, ConnectionResetError):
        raise
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        report(mid, False)
        detail = str(getattr(exc, "stderr", "")).lower()
        if isinstance(exc, subprocess.TimeoutExpired) or any(
            k in detail for k in ("print_timeout", "timed out", "deadline_exceeded", "print timeout")
        ):
            raise TimeoutError("Antigravity request timed out") from None
        if any(k in detail for k in ("unauthenticated", "not logged in", "oauth session expired")):
            raise PermissionError("Antigravity authentication failed") from None
        raise RuntimeError("Antigravity call failed or returned an unexpected model") from None
    report(mid, True)
    return output
