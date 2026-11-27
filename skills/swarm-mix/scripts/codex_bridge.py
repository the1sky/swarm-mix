#!/usr/bin/env python3
"""
codex_bridge.py — Optional OpenAI Codex CLI bridge for swarm-mix (Zero dependencies).

Safely probes or invokes a local `codex` CLI subscription from thin-shell Swarm workers,
emitting structured `[CODEX_BRIDGE_USAGE]` telemetry for `swarm-tokens` and the Sidecar UI.
Degrades cleanly with exit code 0 if `codex` is not installed, logged out, or unreachable.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

USAGE_TAG = "[CODEX_BRIDGE_USAGE]"
UNAVAILABLE_TAG = "[CODEX_BRIDGE_UNAVAILABLE]"
MODEL_RE = re.compile(r'^\s*model\s*=\s*"([^"]+)"')
SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
SERIES_PREFIX_RE = re.compile(r"^(gpt-\d+(?:\.\d+)?)-", re.IGNORECASE)
MAX_ATTACHED_FILE_BYTES = 262_144


def _load_attached_files(file_paths: List[str], cwd: Path) -> str:
    """Read attached files (e.g. out-of-repo brain/ design artifacts) on the host for stdin injection."""
    blocks: List[str] = []
    for raw in file_paths or []:
        s = str(raw or "").strip()
        if not s:
            continue
        p = Path(s).expanduser()
        if not p.is_absolute():
            cand = (cwd / p).resolve()
            p = cand if cand.exists() else p.resolve()
        else:
            p = p.resolve()
        if not p.exists() or not p.is_file():
            blocks.append(f'<attached_file path="{p}" error="not_found_or_not_a_file" />')
            continue
        try:
            data = p.read_bytes()
            truncated = len(data) > MAX_ATTACHED_FILE_BYTES
            text = data[:MAX_ATTACHED_FILE_BYTES].decode("utf-8", errors="replace")
            suffix = "\n...[truncated at 256 KiB]..." if truncated else ""
            blocks.append(f'<attached_file path="{p}">\n{text}{suffix}\n</attached_file>')
        except OSError as exc:
            blocks.append(f'<attached_file path="{p}" error="{exc}" />')
    return "\n\n".join(blocks)


def _codex_home() -> Path:
    env_home = os.environ.get("CODEX_HOME", "").strip()
    return Path(env_home) if env_home else (Path.home() / ".codex")


def _parse_codex_semver(bin_path: str) -> Tuple[int, int, int]:
    try:
        proc = subprocess.run(
            [bin_path, "--version"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        m = SEMVER_RE.search(f"{proc.stdout or ''} {proc.stderr or ''}")
        if m:
            return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return (0, 0, 0)


def _find_codex_bin() -> Optional[str]:
    """Locate the newest installed `codex` CLI binary across PATH and macOS app bundles.

    Older standalone Homebrew binaries (e.g. 0.157.x) get rejected by OpenAI's backend with
    `400 model_not_in_accessible_catalog` on newer models (such as `gpt-6.2-*`) even when the
    user's ChatGPT Pro/Plus subscription has full access via the newer bundled CLI (0.171+).
    """
    override = os.environ.get("SWARM_MIX_CODEX_BIN", "").strip()
    if override:
        return override if (os.path.isfile(override) and os.access(override, os.X_OK)) else None

    raw_candidates: List[str] = []
    which_bin = shutil.which("codex")
    if which_bin:
        raw_candidates.append(which_bin)

    oc_runtime = Path.home() / ".opencodex" / "codex-runtime.json"
    if oc_runtime.is_file():
        try:
            rt_doc = json.loads(oc_runtime.read_text(encoding="utf-8", errors="replace"))
            rt_cmd = str(rt_doc.get("command") or "").strip()
            if rt_cmd:
                raw_candidates.append(rt_cmd)
        except Exception:
            pass

    raw_candidates.extend([
        "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
        "/Applications/ChatGPT.app/Contents/Resources/codex",
        str(Path.home() / ".local" / "bin" / "codex"),
        "/opt/homebrew/bin/codex",
        "/usr/local/bin/codex",
    ])

    seen_real: set = set()
    valid: List[str] = []
    for cand in raw_candidates:
        if not cand or not (os.path.isfile(cand) and os.access(cand, os.X_OK)):
            continue
        real = os.path.realpath(cand)
        if real in seen_real:
            continue
        seen_real.add(real)
        valid.append(cand)

    if not valid:
        return None
    if len(valid) == 1:
        return valid[0]

    best_bin = max(valid, key=_parse_codex_semver)
    return best_bin


def _read_default_model() -> str:
    cfg = _codex_home() / "config.toml"
    if cfg.is_file():
        try:
            for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if s.startswith("["):
                    break
                m = MODEL_RE.match(line)
                if m:
                    return m.group(1).strip()
        except OSError:
            pass
    return "codex-default"


def _iter_codex_catalog_slugs() -> List[str]:
    slugs: List[str] = []
    chome = _codex_home()
    for p in sorted(chome.glob("*models*.json")):
        if not p.is_file():
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            items = [x for x in (doc.get("models") or []) if isinstance(x, dict) and x.get("visibility") != "hide"]
            items.sort(key=lambda x: int(x.get("priority", 999)))
            for item in items:
                slug = str(item.get("slug") or "").strip()
                if slug and "/" not in slug and slug not in slugs:
                    slugs.append(slug)
        except Exception:
            pass
    return slugs


def _pick_lightweight_model() -> str:
    """Resolve an L3 lightweight Codex model (e.g. gpt-6-luna) so scout/monitor never burn flagship quota."""
    for slug in _iter_codex_catalog_slugs():
        if any(k in slug.lower() for k in ("luna", "mini", "nano", "flash")):
            return slug
    return "gpt-6-luna"


def _pick_fast_l2_model(exclude: str = "", exclude_series: bool = False) -> str:
    """Resolve a high-throughput L2 Codex model for timeout/overload/catalog fallback."""
    ex = exclude.strip().lower()
    m_ser = SERIES_PREFIX_RE.match(ex) if exclude_series else None
    blocked_prefix = f"{m_ser.group(1)}-" if m_ser else ""
    l3 = _pick_lightweight_model().lower()
    for slug in _iter_codex_catalog_slugs():
        low = slug.lower()
        if low == ex or low == l3:
            continue
        if blocked_prefix and low.startswith(blocked_prefix):
            continue
        if any(k in low for k in ("sol", "astra")):
            return slug
    return _pick_lightweight_model()


def probe_codex() -> Dict[str, Any]:
    bin_path = _find_codex_bin()
    if not bin_path:
        return {"available": False, "model": None, "reason": "codex_not_installed"}

    has_api_key = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    if not has_api_key:
        try:
            proc = subprocess.run(
                [bin_path, "login", "status"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            out = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
            if proc.returncode != 0 or ("not logged in" in out and "logged in" not in out.replace("not logged in", "")):
                return {"available": False, "model": None, "reason": "codex_not_authenticated"}
        except (OSError, subprocess.SubprocessError):
            return {"available": False, "model": None, "reason": "codex_probe_failed"}

    return {
        "available": True,
        "model": _read_default_model(),
        "binary": bin_path,
        "reason": "ok",
    }


def _is_git_repo(cwd: Path) -> bool:
    cur = cwd.resolve()
    while True:
        if (cur / ".git").exists():
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def _safe_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return 0


def _build_cmd(
    bin_path: str,
    mode: str,
    effort: str,
    sandbox: str,
    cwd: Path,
    prompt: str,
    model_override: Optional[str] = None,
    base: Optional[str] = None,
    commit: Optional[str] = None,
    has_attached_files: bool = False,
    enable_mcp: bool = False,
) -> List[str]:
    in_git = _is_git_repo(cwd)
    mcp_flags = [] if enable_mcp else ["-c", "mcp_servers={}"]
    if not has_attached_files and mode == "review" and in_git and (commit or base or not prompt):
        cmd = [bin_path, "exec", "review"]
        if commit:
            cmd.extend(["--commit", commit])
        elif base:
            cmd.extend(["--base", base])
        else:
            cmd.append("--uncommitted")
        cmd.extend(["--ephemeral", "--json", "-c", f'model_reasoning_effort="{effort}"', *mcp_flags])
        if model_override:
            cmd.extend(["-m", model_override])
        if prompt and (commit or base):
            cmd.append(prompt)
        return cmd

    default_prompt = (
        "Review the attached <attached_file> documents against the repository context and report concrete architectural, concurrency, security, or contract flaws."
        if has_attached_files
        else "Review the repository changes and report concrete bugs."
    )
    cmd = [
        bin_path,
        "exec",
        "-C",
        str(cwd),
        "--skip-git-repo-check",
        "--ephemeral",
        "-s",
        "read-only" if mode == "review" else sandbox,
        "--json",
        "-c",
        f'model_reasoning_effort="{effort}"',
        *mcp_flags,
    ]
    if model_override:
        cmd.extend(["-m", model_override])
    cmd.append(prompt or default_prompt)
    return cmd


def _run_and_parse(
    cmd: List[str],
    cwd: Path,
    timeout_sec: int,
    stdin_text: Optional[str] = None,
) -> Tuple[int, str, Dict[str, int], str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return 124, "", {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}, "timeout"
    except OSError as exc:
        return 127, "", {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}, str(exc)

    messages: List[str] = []
    errors: List[str] = []
    turns = uncached_in = cached_in = out_tok = 0

    for raw in (proc.stdout or "").splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict):
                itype = item.get("type")
                if itype == "agent_message" and item.get("text"):
                    messages.append(str(item["text"]))
                elif itype == "error" and item.get("message"):
                    errors.append(str(item["message"]))
        elif etype in ("turn.completed", "turn.failed"):
            if etype == "turn.failed" and isinstance(ev.get("error"), dict):
                errors.append(str(ev["error"].get("message") or "turn_failed"))
            usage = ev.get("usage")
            if isinstance(usage, dict):
                turns += 1
                raw_in = _safe_int(usage.get("input_tokens"))
                c_in = _safe_int(usage.get("cached_input_tokens"))
                cw_in = _safe_int(usage.get("cache_write_input_tokens"))
                uncached_in += max(0, raw_in - c_in) + cw_in
                cached_in += c_in
                out_tok += _safe_int(usage.get("output_tokens"))
        elif etype == "error" and ev.get("message"):
            errors.append(str(ev["message"]))

    text = "\n\n".join(m.strip() for m in messages if m.strip())
    err_summary = "; ".join(errors) or (proc.stderr or "").strip()
    stats = {
        "turns": turns,
        "input_tokens": uncached_in,
        "cache_read_tokens": cached_in,
        "output_tokens": out_tok,
    }
    return proc.returncode, text, stats, err_summary


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Optional OpenAI Codex CLI bridge for swarm-mix.")
    parser.add_argument("--probe", action="store_true", help="Check whether local Codex CLI is installed and logged in.")
    parser.add_argument("--mode", choices=["review", "exec"], default="review", help="Execution mode (default: review).")
    parser.add_argument(
        "--role",
        choices=["auto", "review", "author", "scout", "monitor"],
        default="auto",
        help="Worker role tier; scout/monitor automatically downgrade to lightweight L3 model.",
    )
    parser.add_argument("--effort", choices=["low", "medium", "high"], default="medium", help="Reasoning effort.")
    parser.add_argument("--sandbox", choices=["read-only", "workspace-write"], default="read-only", help="Sandbox mode for exec.")
    parser.add_argument("--cwd", default=".", help="Target working directory.")
    parser.add_argument("--base", default=None, help="Git base branch for review mode.")
    parser.add_argument("--commit", default=None, help="Git commit SHA for review mode.")
    parser.add_argument("--model", default=None, help="Optional explicit Codex model override.")
    parser.add_argument(
        "-f",
        "--file",
        action="append",
        default=[],
        help="Attach file(s) (e.g. out-of-repo design artifacts) via stdin so read-only sandbox never misses them.",
    )
    parser.add_argument(
        "--enable-mcp",
        action="store_true",
        help="Keep user ~/.codex/config.toml MCP servers enabled (disabled by default to avoid dead-MCP startup stalls).",
    )
    parser.add_argument("--timeout", type=int, default=600, help="Subprocess timeout in seconds.")
    parser.add_argument("prompt", nargs="?", default="", help="Instruction or review focus.")
    args = parser.parse_args(argv)

    status = probe_codex()
    if args.probe:
        print(json.dumps(status, ensure_ascii=False))
        return 0

    if not status.get("available"):
        print(f"{UNAVAILABLE_TAG} {json.dumps(status, ensure_ascii=False)}")
        return 0

    bin_path = str(status["binary"])
    env_role = os.environ.get("SWARM_MIX_ROLE", "").strip().lower()
    eff_role = env_role if args.role == "auto" and env_role else args.role
    resolved_model_override = args.model
    active_effort = args.effort
    if eff_role in ("scout", "monitor") and not resolved_model_override:
        resolved_model_override = _pick_lightweight_model()
        active_effort = "low"

    active_model = resolved_model_override or str(status.get("model") or "codex-default")
    cwd = Path(args.cwd).resolve()
    if not cwd.is_dir():
        cwd = Path.cwd()

    stdin_payload = _load_attached_files(args.file, cwd)
    has_files = bool(stdin_payload)

    cmd = _build_cmd(
        bin_path=bin_path,
        mode=args.mode,
        effort=active_effort,
        sandbox=args.sandbox,
        cwd=cwd,
        prompt=args.prompt,
        model_override=resolved_model_override,
        base=args.base,
        commit=args.commit,
        has_attached_files=has_files,
        enable_mcp=args.enable_mcp,
    )
    run_kw = {"stdin_text": stdin_payload} if has_files else {}
    rc, text, stats, err_msg = _run_and_parse(cmd, cwd, args.timeout, **run_kw)

    # Automatic in-pool Codex fallback on timeout (flagship -> fast L2 e.g. gpt-6.2-sol / gpt-6.1-sol) or catalog/quota error
    if (rc != 0 or not text) and eff_role not in ("scout", "monitor"):
        low_err = err_msg.lower()
        is_timeout = any(k in low_err for k in ("timeout", "timed out"))
        is_catalog_mismatch = any(k in low_err for k in ("model_not_in_accessible_catalog", "model_not_found", "not found"))
        is_quota_or_cap = is_catalog_mismatch or any(
            k in low_err for k in ("quota", "rate limit", "429", "usage limit", "capacity", "overloaded")
        )
        if is_timeout or is_quota_or_cap:
            fb_model = (
                _pick_fast_l2_model(exclude=active_model)
                if is_timeout
                else (
                    _pick_fast_l2_model(exclude=active_model, exclude_series=is_catalog_mismatch)
                    if args.model
                    else _pick_lightweight_model()
                )
            )
            if fb_model and (fb_model != active_model or active_effort == "high"):
                fb_cmd = _build_cmd(
                    bin_path=bin_path,
                    mode=args.mode,
                    effort="medium",
                    sandbox=args.sandbox,
                    cwd=cwd,
                    prompt=args.prompt,
                    model_override=fb_model,
                    base=args.base,
                    commit=args.commit,
                    has_attached_files=has_files,
                    enable_mcp=args.enable_mcp,
                )
                rc2, text2, stats2, err_msg2 = _run_and_parse(fb_cmd, cwd, args.timeout, **run_kw)
                if rc2 == 0 and text2:
                    rc, text, err_msg = rc2, f"[Fallback: {fb_model} (medium)]\n{text2}", err_msg2
                    active_model = fb_model
                    active_effort = "medium"
                    for k in stats:
                        stats[k] += stats2[k]

    if rc != 0 and not text:
        fail_payload = {
            "available": False,
            "model": active_model,
            "reason": "codex_exec_failed",
            "detail": err_msg[:300],
        }
        print(f"{UNAVAILABLE_TAG} {json.dumps(fail_payload, ensure_ascii=False)}")
        if stats["turns"] > 0 or stats["input_tokens"] > 0:
            telemetry = {"model": f"{active_model} ({active_effort})", **stats}
            print(f"{USAGE_TAG} {json.dumps(telemetry, ensure_ascii=False)}")
        return 0

    if text:
        print(text)
    telemetry = {"model": f"{active_model} ({active_effort})", **stats}
    print(f"\n{USAGE_TAG} {json.dumps(telemetry, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
