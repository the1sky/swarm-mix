#!/usr/bin/env python3
"""Start one mixed Codex session. No edits to the global provider or catalog."""
import argparse
import http.client
import json
import os
import re
import secrets
import signal
import select
import socket
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
from models_data import DESKTOP_CLI
from model_router import _state_dir, _find_bin, agy_cooling as cooling, compute_routing_plan, record_run
from model_router import add_pressure_flags, pressures, reserve_trial
import journal
import tool_bridge
import planner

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
    if (actual != mid or not isinstance(result, dict) or result.get("status") != "SUCCESS"
            or not isinstance(result.get("response"), str) or not result["response"].strip()):
        raise ValueError("Missing successful result or model mismatch")
    return result["response"].strip()


def run_with_cancellation(args, folder, packet, connection):
    import time
    deadline=time.monotonic()+285
    with subprocess.Popen(args, cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, start_new_session=True) as process:
        try:
            while True:
                try:
                    out,err=process.communicate(packet,timeout=2)
                    result=subprocess.CompletedProcess(args,process.returncode,out,err)
                    result.check_returncode()
                    return result
                except subprocess.TimeoutExpired:
                    packet=None
                    if time.monotonic()>deadline:
                        raise
                    if connection is not None and select.select([connection],[],[],0)[0]:
                        if connection.recv(1,socket.MSG_PEEK)==b"":
                            raise ConnectionAbortedError("Codex cancelled the turn") from None
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid,signal.SIGTERM)
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid,signal.SIGKILL)
                except ProcessLookupError:
                    pass


def run_text(binary, mid, text, usage=None, *, planning=False, connection=None):
    if not AGY_ID.fullmatch(mid) or not text.strip() or len(text.encode()) > MAX_TEXT:
        raise ValueError("Invalid model or task size")
    prompt = text if planning else "Answer this isolated text task directly. No tools, files, commands or delegation.\n" + text
    try:
        with tempfile.TemporaryDirectory(prefix="swarm-text-") as folder:
            proc = run_with_cancellation(planner.command(binary,mid),folder,planner.packet(prompt),connection)
        output = parse_result(proc.stdout, mid)
        if usage is not None:
            for line in proc.stdout.splitlines():
                event = json.loads(line)
                if event.get("event") == "result":
                    raw = event["result"].get("usage") or {}
                    usage.update(planner.usage_fields(raw))
    except (ConnectionAbortedError,ConnectionResetError):
        raise
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        report(mid, False)
        detail = str(getattr(exc, "stderr", "")).lower()
        if isinstance(exc, subprocess.TimeoutExpired) or any(k in detail for k in ("print_timeout", "timed out", "deadline_exceeded", "print timeout")):
            raise TimeoutError("Antigravity request timed out") from None
        if any(k in detail for k in ("unauthenticated", "not logged in", "oauth session expired")):
            raise PermissionError("Antigravity authentication failed") from None
        raise RuntimeError("Antigravity call failed or returned an unexpected model") from None
    report(mid, True)
    return output


def task_text(request):
    # Only a self-contained last user message crosses providers, never the system
    # prompt, developer messages, tool schemas, previous turns or HTTP headers.
    for msg in reversed(request["input"]):
        if msg.get("type") == "agent_message":
            parts = msg["content"]
            if (len(parts) == 2 and parts[0].get("text", "").startswith("Message Type: NEW_TASK\n")
                    and parts[1].get("type") == "encrypted_content"):
                return parts[1]["encrypted_content"]
            raise ValueError("Expected a standalone agent task")
        if msg.get("role") != "user":
            continue
        parts = msg["content"]
        if not isinstance(parts, list) or any(p.get("type") != "input_text" for p in parts):
            raise ValueError("Only text tasks supported")
        task = "\n".join(p["text"] for p in parts).strip()
        if not task or task.startswith(("<environment_context>", "# AGENTS.md", "<turn_aborted>")):
            raise ValueError("Expected a standalone task")
        return task
    raise ValueError("Missing user task")


def build_catalog(base, routes):
    rows = [row for row in base["models"] if not row["slug"].startswith("swarm/")]
    template = next(row for row in rows if row["slug"].startswith("gpt-"))
    result = list(rows)
    for slug, variants in routes.items():
        efforts = [effort for effort, mid in variants.items() if not cooling(mid)]
        if not efforts:
            continue
        row = {k: v for k, v in template.items() if not k.startswith("opencodex_")}
        row.pop("tool_mode", None)
        row.update(slug=slug, display_name=slug[6:] + " · Swarm Mix",
                   description="Antigravity worker. Explicit [swarm-tools] task scope enables Codex tools.",
                   visibility="list", priority=100 + len(result), input_modalities=["text"],
                   supports_search_tool=False, experimental_supported_tools=[], supports_reasoning_summaries=False,
                   supported_reasoning_levels=[{"effort": e, "description": e} for e in efforts],
                   default_reasoning_level="medium" if "medium" in efforts else efforts[0],
                   # Reported usage includes Antigravity's own prompt (~35k on
                   # Claude). Leave room above that baseline for tool results.
                   context_window=65536, max_context_window=65536, auto_compact_token_limit=57344)
        result.append(row)
    return {**base, "models": result}


def check_upstream():
    """Fail closed unless the installed user LaunchAgent owns the exact loopback listener."""
    try:
        def read(*args):
            return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=4)
        job = read("/bin/launchctl", "list", "com.didi.codex-native-router")
        match = re.search(r'"PID"\s*=\s*(\d+);', job)
        if match:
            pid = match[1]
            listener = read("/usr/sbin/lsof", "-nP", "-a", "-p", pid, "-iTCP:17100",
                            "-sTCP:LISTEN", "-Fn").splitlines()
            binary = read("/bin/ps", "-p", pid, "-o", "comm=").strip()
            expected = Path.home() / ".local/lib/node_modules/@bitkyc08/opencodex/node_modules/bun/bin/bun.exe"
            if "n127.0.0.1:17100" in listener and binary == str(expected):
                return
    except (OSError, subprocess.SubprocessError):
        pass
    raise OSError("Cannot verify the local OpenCodex service")


class Gateway(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        self.sessions=planner.Sessions()
        super().__init__(*args,**kwargs)

    def server_close(self):
        self.sessions.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    timeout = 75

    def log_message(self, *args):
        pass

    def do_GET(self):
        if (self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
                or self.headers.get("Origin") or self.path != self.server.path.removesuffix("responses")+"health"):
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Length","5")
        self.end_headers()
        self.wfile.write(b"ready")

    def do_POST(self):
        if (self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
                or self.path not in (self.server.path,self.server.path+"/compact") or self.headers.get("Origin")):
            return self.send_error(404)
        try:
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length",[]))!=1:
                return self.send_error(400,"Expected one Content-Length")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 64 * 1024 * 1024:
                return self.send_error(413)
            body = self.rfile.read(length)
            req = json.loads(body)
            slug = req["model"]
            if slug in self.server.upstream:
                return self.forward(body)
            if self.path != self.server.path:
                return self.send_error(400,"Unsupported compact operation")
            mid = self.server.routes[slug][req["reasoning"]["effort"]]
            if cooling(mid):
                return self.send_error(409, "Route cooling down")
            text = task_text(req)
            plan = tool_bridge.prepare(req, text)
            if len(text.encode()) > MAX_TEXT:
                return self.send_error(413)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            rid = "resp_" + secrets.token_hex(12)
            message = "msg_" + secrets.token_hex(12)
            base = {"id": rid, "object": "response", "model": slug, "created_at": int(time.time())}
            self.event("response.created", response={**base, "status": "in_progress", "output": []})
            try:
                usage = {}
                if plan:
                    answer=tool_bridge.pending(req)
                    session=self.headers.get("session-id")
                    if answer is None and session and hasattr(self.server,"sessions") and os.getenv("SWARM_MIX_FRESH_PROCESS")!="1":
                        try:
                            answer=self.server.sessions.step(self.server.binary,mid,session,text,req,plan,
                                self.connection,usage,tool_bridge.decision)
                            report(mid, True)
                        except (ConnectionAbortedError,ConnectionResetError):
                            raise
                        except (OSError,EOFError,RuntimeError) as exc:
                            report(mid, False)
                            if isinstance(exc,TimeoutError):
                                raise
                            raise RuntimeError("Planner failed") from None
                    elif answer is None:
                        answer=tool_bridge.decision(
                            run_text(self.server.binary, mid, plan[0], usage, planning=True,connection=self.connection),plan[1])
                else:
                    answer = run_text(self.server.binary, mid, text, usage,connection=self.connection)
            except (RuntimeError, TimeoutError, PermissionError, ValueError, KeyError, TypeError, AttributeError) as exc:
                reason = "timeout" if isinstance(exc, TimeoutError) else "unauthorized" if isinstance(exc, PermissionError) else "failure"
                if isinstance(exc,(ValueError,KeyError,TypeError,AttributeError)):
                    reason = "invalid or out-of-scope tool action"
                return self.event("response.failed", response={**base, "status": "failed",
                                  "error": {"code": "model_error", "message": "Antigravity " + reason + " for " + mid}})
            if all(k in usage for k in ("input_tokens","output_tokens","tokens")):
                base["usage"]={"input_tokens":usage["input_tokens"],"output_tokens":usage["output_tokens"],
                               "total_tokens":usage["tokens"]}
            if isinstance(answer,dict):
                self.event("response.output_item.added",output_index=0,item={**answer,"status":"in_progress"})
                self.event("response.output_item.done",output_index=0,item=answer)
                return self.event("response.completed",response={**base,"status":"completed","output":[answer]})
            item = {"id": message, "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": answer, "annotations": []}]}
            self.event("response.output_item.added", output_index=0, item={**item, "status": "in_progress", "content": []})
            self.event("response.output_text.delta", item_id=message, output_index=0, content_index=0, delta=answer)
            self.event("response.output_item.done", output_index=0, item=item)
            self.event("response.completed", response={**base, "status": "completed", "output": [item]})
        except (KeyError, ValueError, TypeError, AttributeError):
            self.send_error(400, "Unsupported model, effort or request")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except (OSError, http.client.HTTPException):
            self.send_error(502, "Local provider unavailable")

    def event(self, kind, **fields):
        self.wfile.write(("event: " + kind + "\ndata: " + json.dumps({"type": kind, **fields}) + "\n\n").encode())
        self.wfile.flush()

    def forward(self, body):
        # Fixed local OpenCodex upstream only. Never forward a request to a user-supplied URL.
        con = http.client.HTTPConnection("127.0.0.1", 17100, timeout=600)
        try:
            con.connect()
            check_upstream()
            con.auto_open = False
            headers = {k: v for k, v in self.headers.items() if k.lower() not in
                       {"host", "connection", "content-length", "transfer-encoding", "accept-encoding"}}
            con.request("POST", "/v1/responses"+("/compact" if self.path.endswith("/compact") else ""), body, headers)
            res = con.getresponse()
            self.send_response(res.status)
            for k, v in res.getheaders():
                if k.lower() not in {"transfer-encoding", "connection", "content-length"}:
                    self.send_header(k, v)
            self.end_headers()
            while chunk := res.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        finally:
            con.close()


def external(args):
    parser = argparse.ArgumentParser(description="Run one self-contained text task over Antigravity stdin")
    parser.add_argument("--text-task", required=True)
    parser.add_argument("--family")
    parser.add_argument("--author-family")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--retry-of")
    add_pressure_flags(parser, dispatch=True)
    opts = parser.parse_args(args)
    context = pressures(opts, parser)
    text = sys.stdin.read(MAX_TEXT + 1)
    if not text.strip() or len(text.encode()) > MAX_TEXT:
        parser.error("Expected 1–96000 bytes of text on stdin")
    binary, routes = discover()
    live = {mid for variants in routes.values() for mid in variants.values()}
    plan = compute_routing_plan(host="codex", author_family=opts.author_family, live_agy=live, context=context)
    task = opts.text_task
    profile = plan["task_profiles"].get(task, {})
    effort = opts.effort or ("low" if profile.get("tier") == "l3" else profile.get("preferred_effort", "medium"))
    pool = {m["id"]: m for m in plan["models"] if m["channel"] == "agy-cli"}
    choices = [entry for entry in plan["rankings"].get(task, []) if entry["channel"] == "agy-cli"
               and entry["id"] in live and entry["id"] in pool and not cooling(entry["id"])
               and pool[entry["id"]]["effort"] == effort
               and (not opts.model or opts.model == entry["id"])
               and (not opts.family or opts.family == pool[entry["id"]]["vendor"])]
    if not choices:
        parser.error("No eligible live external model")
    rid = "agy-" + secrets.token_hex(16)
    index, trial = 0, {"reason": "no_trial"}
    if opts.risk == "low" and not opts.model and not opts.retry_of:
        options = [{"model": x["id"], "effort": effort, "evidence": x} for x in choices]
        index, trial = reserve_trial(task, options, opts.dispatch_id or rid, plan["exploration"], limit=opts.trial_budget)
        if trial["reason"] == "replay":
            parser.error("This dispatch ID is already reserved. Check its result before retrying.")
    mid = choices[index]["id"]
    decision = opts.dispatch_id or rid
    data = journal.snapshot(plan, task, {"evidence":choices[index], "exploration":trial}, choices,
                            external=True, family=opts.family, model=opts.model, effort=effort, context=context)
    journal.persist(decision, opts.session_id, data, allow_replay=False)
    print(json.dumps({"run_id": rid, "dispatch_id": decision, "route": choices[index], "exploration": trial}), file=sys.stderr, flush=True)
    usage = {}
    start = time.monotonic()
    status = "error"
    try:
        result = run_text(binary, mid, text, usage)
        status = "success"
        print(result)
        return 0
    except (RuntimeError, TimeoutError, PermissionError) as exc:
        status = "timeout" if isinstance(exc, TimeoutError) else "auth" if isinstance(exc, PermissionError) else "error"
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        record_run(rid, task, mid, effort, "agy-cli", status, elapsed=time.monotonic()-start,
                   planned=mid, retry_of=opts.retry_of, decision=decision, session=opts.session_id,
                   tokens=usage.get("tokens"))


def main():
    if sys.argv[1:2] in (["--help"], ["-h"]):
        print("swarm-codex [Codex CLI arguments]  ·  isolated OpenCodex + Antigravity session\n"
              "swarm-codex --text-task TASK [--family VENDOR] [--model ID] [--effort LEVEL] < task.txt")
        return 0
    if sys.argv[1:2] == ["--text-task"]:
        return external(sys.argv[1:])
    check_upstream()
    cli = str(DESKTOP_CLI) if DESKTOP_CLI.is_file() else shutil.which("codex")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    base = json.loads((home / "native-router-models.json").read_text())
    binary, routes = discover()
    with tempfile.TemporaryDirectory(prefix="swarm-mix-") as folder, Gateway(("127.0.0.1", 0), Handler) as server:
        catalog = Path(folder) / "catalog.json"
        catalog.write_text(json.dumps(build_catalog(base, routes)))
        server.binary, server.routes = binary, routes
        server.upstream = {r["slug"] for r in base["models"] if not r["slug"].startswith("swarm/")}
        prefix = secrets.token_urlsafe(32)
        server.path = f"/{prefix}/v1/responses"
        url = f"http://127.0.0.1:{server.server_port}/{prefix}/v1"
        env = dict(os.environ, SWARM_MIX_SESSION_CATALOG=str(catalog))
        provider = ('model_providers.swarm_mix={name="Swarm Mix",wire_api="responses",'
                    'requires_openai_auth=true,request_max_retries=0,stream_max_retries=0,'
                    'stream_idle_timeout_ms=340000,base_url="' + url + '"}')
        args = [cli, "-c", 'model_provider="swarm_mix"', "-c", provider,
                "-c", "model_catalog_json=" + json.dumps(str(catalog)), *sys.argv[1:]]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            return subprocess.call(args, env=env)
        finally:
            server.shutdown()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print("Mixed session unavailable:", str(error) if isinstance(error, OSError) else type(error).__name__,
              file=sys.stderr)
        sys.exit(2)
