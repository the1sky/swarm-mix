#!/usr/bin/env python3
"""
model_router.py — 3-Layer Capability Discovery & Adaptive Router for swarm-mix.

Zero external dependencies (Python 3.9+ stdlib). Works standalone in any single
host (Antigravity, Claude Code, or OpenAI Codex) and automatically unlocks
cross-company routing when peer CLIs/catalogs are detected on the machine:
  - Layer 1 (Hard Catalog Facts): Context window, effort levels, modalities, live quota %.
  - Layer 2 (Benchmark Priors): 5D capability card (`data/model_priors.json`) + unknown-model inheritance.
  - Layer 3 (Empirical Feedback): task-scoped runtime outcomes and confirmed artifact verdicts,
    with time decay and prior shrinkage. No board-text inference.
"""
from __future__ import annotations

import argparse
import hashlib
import contextlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PRIORS_PATH = SCRIPT_DIR.parent / "data" / "model_priors.json"

DIMS = (
    "architecture_refactor",
    "algorithm_state",
    "frontend_multimodal",
    "bug_hunting",
    "throughput_efficiency",
)

EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max|ultra)$", re.IGNORECASE)
PAREN_EFFORT_RE = re.compile(r"\s*\((low|medium|high|xhigh|max|ultra)\)\s*$", re.IGNORECASE)
TOML_STR_RE = re.compile(r"""^\s*([a-zA-Z0-9_]+)\s*=\s*["']([^"']+)["']""")
TOML_INT_RE = re.compile(r"^\s*([a-zA-Z0-9_]+)\s*=\s*(\d+)")

def _state_dir() -> Path:
    override = os.environ.get("SWARM_MIX_STATE_DIR", "").strip()
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".cache")
    return base / "swarm-mix"


def _agy_cache_path() -> Path:
    return _state_dir() / "agy_catalog_cache.json"


def _discovered_registry_path() -> Path:
    return _state_dir() / "discovered_models.json"


def _agy_root() -> Path:
    return Path(os.environ.get("ANTIGRAVITY_DATA_DIR", str(Path.home() / ".gemini" / "antigravity")))


def _codex_home() -> Path:
    env_home = os.environ.get("CODEX_HOME", "").strip()
    return Path(env_home) if env_home else (Path.home() / ".codex")


def _claude_home() -> Path:
    env_home = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(env_home) if env_home else (Path.home() / ".claude")


def load_priors() -> Dict[str, Any]:
    candidates = [
        PRIORS_PATH,
        _codex_home() / "skills" / "swarm-mix" / "data" / "model_priors.json",
        Path.home() / ".gemini" / "config" / "plugins" / "swarm-mix" / "skills" / "swarm-mix" / "data" / "model_priors.json",
        _claude_home() / "skills" / "swarm-mix" / "data" / "model_priors.json",
    ]
    for p in candidates:
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
    return {"bayesian_config": {}, "task_profiles": {}, "models": {}, "vendor_tier_defaults": {}}


def canonicalize_model_id(raw_model: str) -> Tuple[str, str]:
    """Split a full model identifier into (base_model_key, effort_level)."""
    s = str(raw_model or "").strip().rstrip("*")
    effort = "medium"
    pm = PAREN_EFFORT_RE.search(s)
    if pm:
        effort = pm.group(1).lower()
        s = s[: pm.start()].strip()
    sm = EFFORT_SUFFIX_RE.search(s)
    if sm:
        effort = sm.group(1).lower()
        s = s[: sm.start()].strip()
    low = s.lower()
    alias_map = {
        "opus": "claude-opus-5-5",
        "sonnet": "claude-sonnet-5-5",
        "haiku": "claude-haiku-4-5",
        "gemini-pro-orchestrator": "gemini-4-carbon",
        "gemini-pro-orchestrator-argon": "gemini-4-argon",
        "gemini-flash": "gemini-3.8-flash",
    }
    return alias_map.get(low, low), effort


def infer_vendor_and_tier(base_id: str, priority: Optional[int] = None) -> Tuple[str, str]:
    m = base_id.lower()
    if "gemini" in m:
        vendor = "google"
    elif "deepseek" in m:
        vendor = "deepseek"
    elif "qwen" in m:
        vendor = "qwen"
    elif "kimi" in m or "moonshot" in m:
        vendor = "moonshot"
    elif "glm" in m:
        vendor = "zhipu"
    elif "claude" in m or m in ("opus", "sonnet", "haiku"):
        vendor = "anthropic"
    elif "gpt-oss" in m:
        vendor = "openai-oss"
    elif m.startswith(("gpt-", "o1", "o3", "o4", "codex")) or "/gpt-" in m:
        vendor = "openai"
    else:
        vendor = "other"

    if any(k in m for k in ("hydrogen", "flash", "mini", "nano", "haiku", "luna", "lite", "oss", "turbo")):
        tier = "l3"
    elif any(k in m for k in ("argon", "sonnet", "sol", "terra", "plus", "chat")):
        tier = "l2"
    elif any(k in m for k in ("carbon", "opus", "astra", "pro", "o3", "max", "reasoner")):
        tier = "l1"
    elif priority is not None:
        tier = "l1" if priority <= 1 else ("l3" if priority == 3 else "l2")
    else:
        tier = "l2"
    return vendor, tier


LINEAGE_TOKENS = (
    "carbon", "argon", "hydrogen", "flash", "pro",
    "opus", "sonnet", "haiku",
    "astra", "sol", "terra", "luna", "mini", "nano", "zenith", "oss",
)
VER_NUM_RE = re.compile(r"(\d+)(?:[._-](\d+))?")


def parse_model_lineage(base_id: str, vendor: str, tier: str) -> Tuple[str, Tuple[int, int]]:
    """Extract `(lineage_key, (major, minor))` for zero-token generation comparison.

    Examples:
      - `gpt-6.2-astra`     -> `("openai:astra", (6, 2))`
      - `gpt-6-astra`       -> `("openai:astra", (6, 0))`
      - `claude-opus-5-5`   -> `("anthropic:opus", (5, 5))`
      - `claude-sonnet-6-0` -> `("anthropic:sonnet", (6, 0))`
      - `gemini-4.2-argon`  -> `("google:argon", (4, 2))`
    """
    low = base_id.lower()
    if "/" in low:
        return (f"custom:{low}", (0, 0))
    line_tok = next((t for t in LINEAGE_TOKENS if re.search(rf"(?:^|[-_.]){t}(?:$|[-_.])", low)), tier)
    cleaned = re.sub(r"\b\d+b\b", "", low)
    m = VER_NUM_RE.search(cleaned)
    if m:
        maj = int(m.group(1))
        mino = int(m.group(2)) if m.group(2) is not None else 0
        # Avoid treating `120` in `gpt-oss-120b` or `20260514` date suffixes as major versions
        if maj > 30:
            ver = (0, 0)
        else:
            ver = (maj, mino)
    else:
        ver = (0, 0)
    return (f"{vendor}:{line_tok}", ver)


def estimate_cost_profile(vendor: str, tier: str, effort: str) -> Tuple[float, str]:
    """Estimate relative token/quota cost units (`0.10` cheapest .. `1.10` heaviest) and `$` tier."""
    base_cost = {"l3": 0.14, "l2": 0.36, "l1": 0.82}.get(tier, 0.45)
    eff_mult = {"low": 0.78, "medium": 1.0, "high": 1.26, "xhigh": 1.45, "max": 1.55, "ultra": 1.55}.get(effort, 1.0)
    units = round(min(1.15, max(0.08, base_cost * eff_mult)), 3)
    cost_tier = "$" if units <= 0.22 else ("$$" if units <= 0.52 else "$$$")
    return units, cost_tier


def sync_discovered_registry(base_ids_meta: List[Tuple[str, str, str]], static_models: Dict[str, Any], *, read_only=False) -> Dict[str, Any]:
    """Persist first-seen timestamps for auto-discovered models not listed in static `model_priors.json`."""
    reg_path = _discovered_registry_path()
    reg: Dict[str, Any] = {}
    if reg_path.is_file():
        try:
            loaded = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                reg = loaded
        except Exception:
            reg = {}
    now = time.time()
    changed = False
    for bid, vendor, tier in base_ids_meta:
        if not bid or "/" in bid or bid in static_models:
            continue
        if bid not in reg:
            lineage, ver = parse_model_lineage(bid, vendor, tier)
            reg[bid] = {
                "first_seen_ts": now,
                "vendor": vendor,
                "tier": tier,
                "lineage": lineage,
                "version": list(ver),
            }
            changed = True
    if changed and not read_only:
        try:
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = reg_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(reg, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(reg_path)
        except OSError:
            pass
    return reg


# ---------------------------------------------------------------------------
# Layer 1: Multi-Host Zero-Token Catalog Discovery (Isolated & Safe)
# ---------------------------------------------------------------------------

def _find_bin(env_var: str, default_name: str) -> Optional[str]:
    override = os.environ.get(env_var, "").strip()
    if override:
        if override.lower() in ("none", "off", "false", "0"):
            return None
        return override if (os.path.isfile(override) and os.access(override, os.X_OK)) else None
    found = shutil.which(default_name)
    if found or default_name != "codex":
        return found
    for app_bin in (
        "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
        "/Applications/ChatGPT.app/Contents/Resources/codex",
    ):
        if os.path.isfile(app_bin) and os.access(app_bin, os.X_OK):
            return app_bin
    return None


def _parse_quota_pct(raw: Any, note: str = "") -> Optional[float]:
    if "credit" in str(note or "").lower():
        return 1.0
    if raw is None:
        return None
    s = str(raw).strip().rstrip("%")
    try:
        val = float(s)
        return max(0.0, min(1.0, val / 100.0 if val > 1.0 or "%" in str(raw) else val))
    except ValueError:
        return None


def _save_agy_catalog_cache(source: str, entries: List[Dict[str, Any]]) -> None:
    try:
        cpath = _agy_cache_path()
        cpath.parent.mkdir(parents=True, exist_ok=True)
        clean_models = [{k: v for k, v in e.items() if k != "channel"} for e in entries]
        cpath.write_text(
            json.dumps({"updated_at": time.time(), "source": source, "models": clean_models}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _load_agy_catalog_cache(is_native: bool) -> Optional[Dict[str, Any]]:
    cpath = _agy_cache_path()
    if not cpath.is_file():
        return None
    try:
        doc = json.loads(cpath.read_text(encoding="utf-8"))
        age = time.time() - float(doc.get("updated_at") or 0)
        if age > 21600:  # 6h catalog TTL
            return None
        raw_models = doc.get("models") or []
        if not raw_models:
            return None
        keep_quota = age < 900  # 15m live quota TTL
        entries = []
        for item in raw_models:
            e = dict(item)
            if not keep_quota:
                e["quota_pct"] = None
            e["channel"] = "native" if is_native else "agy-cli"
            entries.append(e)
        return {"available": True, "source": f"{doc.get('source', 'agy')}_cached", "models": entries}
    except Exception:
        return None


def discover_agy_pool(agy_models_json: Optional[str], is_native: bool, refresh_agy: bool = False, *, read_only=False) -> Dict[str, Any]:
    """Discover Antigravity model pool from swarm(models) JSON, local cache, or `agy models` CLI."""
    entries: List[Dict[str, Any]] = []
    if agy_models_json:
        try:
            data = json.loads(agy_models_json)
            models = data.get("models") or []
            dnames = data.get("display_names") or {}
            quotas = data.get("quotas") or {}
            for mid in models:
                qinfo = quotas.get(mid) if isinstance(quotas, dict) else {}
                if not isinstance(qinfo, dict):
                    qinfo = {}
                qpct = _parse_quota_pct(qinfo.get("quota_remaining"), str(qinfo.get("quota_note") or ""))
                base_id, eff = canonicalize_model_id(mid)
                entries.append({
                    "id": str(mid),
                    "display_name": str(dnames.get(mid) or mid),
                    "base_id": base_id,
                    "effort": eff,
                    "quota_pct": qpct,
                    "channel": "native" if is_native else "agy-cli",
                })
            if entries:
                if not read_only:
                    _save_agy_catalog_cache("swarm_models_json", entries)
                return {"available": True, "source": "swarm_models_json", "models": entries}
        except Exception:
            pass

    agy_bin = _find_bin("SWARM_MIX_AGY_BIN", "agy")
    if not is_native and not agy_bin:
        return {"available": False, "source": "agy_not_installed", "models": []}

    if refresh_agy and agy_bin:
        try:
            proc = subprocess.run([agy_bin, "models"], capture_output=True, text=True, timeout=6.0)
            if proc.returncode == 0 and proc.stdout.strip():
                for raw in proc.stdout.splitlines():
                    clean = raw.rsplit("\r", 1)[-1].strip()
                    if not clean or "fetching" in clean.lower():
                        continue
                    parts = re.split(r"\s{2,}|\t", clean, maxsplit=1)
                    mid = parts[0].strip()
                    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", mid):
                        continue
                    dname = parts[1].strip() if len(parts) > 1 else mid
                    base_id, eff = canonicalize_model_id(mid)
                    entries.append({
                        "id": mid,
                        "display_name": dname,
                        "base_id": base_id,
                        "effort": eff,
                        "quota_pct": None,
                        "channel": "native" if is_native else "agy-cli",
                    })
                if entries:
                    if not read_only:
                        _save_agy_catalog_cache("agy_cli", entries)
                    return {"available": True, "source": "agy_cli", "models": entries}
        except (OSError, subprocess.SubprocessError):
            pass

    cached = _load_agy_catalog_cache(is_native=is_native)
    if cached:
        return cached

    if is_native or agy_bin:
        for mid in (
            "gemini-4-carbon-high",
            "gemini-4-carbon-medium",
            "gemini-4-argon-high",
            "gemini-4-argon-medium",
            "gemini-4-hydrogen-medium",
            "claude-opus-5-5-medium",
            "claude-opus-5-5-high",
            "claude-sonnet-5-5-high",
            "claude-sonnet-5-5-medium",
        ):
            base_id, eff = canonicalize_model_id(mid)
            entries.append({
                "id": mid,
                "display_name": mid,
                "base_id": base_id,
                "effort": eff,
                "quota_pct": None,
                "channel": "native" if is_native else "agy-cli",
            })
        return {
            "available": True,
            "source": "agy_installed" if agy_bin else "agy_builtin_fallback",
            "models": entries,
        }

    return {"available": False, "source": "unavailable", "models": []}


def discover_codex_pool(is_native: bool) -> Dict[str, Any]:
    """Discover OpenAI Codex models from ~/.codex/config.toml & model_catalog_json."""
    codex_bin = _find_bin("SWARM_MIX_CODEX_BIN", "codex")
    if not is_native and not codex_bin:
        return {"available": False, "source": "codex_not_installed", "models": []}

    if not is_native and codex_bin and not os.environ.get("OPENAI_API_KEY", "").strip():
        try:
            proc = subprocess.run([codex_bin, "login", "status"], capture_output=True, text=True, timeout=2.5)
            out = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
            if proc.returncode != 0 or ("not logged in" in out and "logged in" not in out.replace("not logged in", "")):
                return {"available": False, "source": "codex_not_authenticated", "models": []}
        except (OSError, subprocess.SubprocessError):
            return {"available": False, "source": "codex_probe_failed", "models": []}

    chome = _codex_home()
    cfg_path = chome / "config.toml"
    default_model = "gpt-6-astra"
    cfg_ctx: Optional[int] = None
    catalog_path = None
    provider = "openai"

    if cfg_path.is_file():
        try:
            for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().startswith("["):
                    break
                sm = TOML_STR_RE.match(line)
                if sm:
                    k, v = sm.group(1), sm.group(2).strip()
                    if k == "model":
                        default_model = v
                    elif k == "model_provider":
                        provider = v
                    elif k == "model_catalog_json":
                        catalog_path = Path(v).expanduser()
                im = TOML_INT_RE.match(line)
                if im and im.group(1) == "model_context_window":
                    cfg_ctx = int(im.group(2))
        except OSError:
            pass

    entries: List[Dict[str, Any]] = []
    seen_slugs = set()

    # Explicit catalogs are authoritative. Never merge retired gateway models
    # into the official model pool after switching providers.
    server_cache = chome / "models_cache.json"
    if is_native and os.environ.get("SWARM_MIX_SESSION_CATALOG"):
        catalog_path = Path(os.environ["SWARM_MIX_SESSION_CATALOG"])
    official = provider == "openai" and not catalog_path
    if official and default_model.startswith(("swarm/", "mac-studio/")):
        return {"available": False, "source": "provider_model_mismatch", "models": []}
    if not catalog_path:
        catalog_path = (chome / "native-router-models.json" if provider == "swarm_mix"
                        else server_cache)
    catalog_candidates = [catalog_path]
    for cfile in catalog_candidates:
        try:
            cat = json.loads(cfile.read_text(encoding="utf-8", errors="replace"))
            raw_list = cat if isinstance(cat, list) else (cat.get("models") if isinstance(cat, dict) else [])
            if isinstance(raw_list, list):
                for item in raw_list:
                    if not isinstance(item, dict):
                        continue
                    if item.get("visibility") == "hide":
                        continue
                    slug = str(item.get("slug") or item.get("id") or "").strip()
                    if official and slug.startswith(("swarm/", "mac-studio/")):
                        continue
                    if not slug or slug in seen_slugs or (not is_native and slug.startswith("swarm/")):
                        continue
                    seen_slugs.add(slug)
                    efforts = [
                        str(e.get("effort"))
                        for e in (item.get("supported_reasoning_levels") or [])
                        if isinstance(e, dict) and e.get("effort")
                    ] or ["low", "medium", "high"]
                    raw_ctx = item.get("context_window")
                    max_ctx = item.get("max_context_window")
                    ctx_vals = [int(v) for v in (raw_ctx, max_ctx) if isinstance(v, int) and v > 0]
                    ctx_win: Optional[int] = max(ctx_vals) if ctx_vals else None
                    if slug == default_model and cfg_ctx:
                        ctx_win = max(int(ctx_win or 0), cfg_ctx)
                    prio = item.get("priority") if isinstance(item.get("priority"), int) else None
                    base_id, _ = canonicalize_model_id(slug.removeprefix("swarm/"))
                    # Native dispatch scores each supported effort separately.
                    _, inferred_tier = infer_vendor_and_tier(base_id, prio)
                    target_effs = ["medium", "high"] if inferred_tier in ("l1", "l2") else ["medium"]
                    if is_native or "low" in efforts:
                        target_effs = efforts
                    for eff in target_effs:
                        if eff not in efforts:
                            eff = efforts[-1]
                        entries.append({
                            "id": f"{slug} ({eff})",
                            "raw_slug": slug,
                            "display_name": f"{item.get('display_name') or slug} ({eff})",
                            "base_id": base_id,
                            "effort": eff,
                            "priority": prio,
                            "context_window": int(ctx_win) if isinstance(ctx_win, int) else None,
                            "modalities": item.get("input_modalities") if isinstance(item.get("input_modalities"), list) else None,
                            "quota_pct": None,
                            "channel": "native" if is_native else "codex-bridge",
                        })
        except Exception:
            pass

    if not entries:
        # Standalone Codex fallback when no catalog file exists on disk
        base_id, _ = canonicalize_model_id(default_model)
        for eff in ("medium", "high"):
            entries.append({
                "id": f"{default_model} ({eff})",
                "raw_slug": default_model,
                "display_name": f"{default_model} ({eff})",
                "base_id": base_id,
                "effort": eff,
                "priority": 1,
                "context_window": cfg_ctx or 272000,
                "modalities": ["text", "image"],
                "quota_pct": None,
                "channel": "native" if is_native else "codex-bridge",
            })

    return {"available": True, "source": "codex_catalog", "default_model": default_model, "models": entries}


def discover_claude_pool(is_native: bool) -> Dict[str, Any]:
    """Discover Claude Code native subagent models or standalone `claude` CLI availability."""
    if not is_native:
        claude_bin = _find_bin("SWARM_MIX_CLAUDE_BIN", "claude")
        if not claude_bin:
            return {"available": False, "source": "claude_not_installed", "models": []}
        chome = _claude_home()
        has_auth = (
            bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
            or (chome / ".credentials.json").is_file()
            or Path.home().joinpath(".claude.json").is_file()
            or chome.is_dir()
        )
        if not has_auth:
            return {"available": False, "source": "claude_not_authenticated", "models": []}
        if not os.environ.get("ANTHROPIC_API_KEY"):
            try:
                status = subprocess.run([claude_bin, "auth", "status", "--json"],
                                        capture_output=True, text=True, timeout=4)
                if json.loads(status.stdout).get("loggedIn") is False:
                    return {"available": False, "source": "claude_not_authenticated", "models": []}
            except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
                return {"available": False, "source": "claude_auth_unknown", "models": []}

    specs = [
        ("opus", "claude-opus-5-5", "high", "Claude Opus (High)"),
        ("opus", "claude-opus-5-5", "medium", "Claude Opus (Medium)"),
        ("sonnet", "claude-sonnet-5-5", "high", "Claude Sonnet (High)"),
        ("sonnet", "claude-sonnet-5-5", "medium", "Claude Sonnet (Medium)"),
        ("haiku", "claude-haiku-4-5", "medium", "Claude Haiku (Medium)"),
    ]
    # Zero-token passive scan of `~/.claude/settings.json` & newest session tails for newly released `claude-*` models
    chome_scan = _claude_home()
    known_bases = {b for _, b, _, _ in specs}
    discovered_claude: List[str] = []
    settings_p = chome_scan / "settings.json"
    if settings_p.is_file():
        try:
            st_doc = json.loads(settings_p.read_text(encoding="utf-8", errors="replace"))
            sm = str(st_doc.get("model") or "").strip().lower()
            sm = re.sub(r"-\d{8}$", "", sm)
            if sm.startswith("claude-") and sm not in known_bases:
                discovered_claude.append(sm)
        except Exception:
            pass
    proj_root = chome_scan / "projects"
    if proj_root.is_dir():
        try:
            recent_logs = sorted(proj_root.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]
            for lp in recent_logs:
                with lp.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 6144), os.SEEK_SET)
                    tail = fh.read().decode("utf-8", errors="replace")
                for m_hit in re.findall(r'"model"\s*:\s*"(claude-[a-z0-9.-]+)"', tail):
                    clean_id = re.sub(r"-\d{8}$", "", m_hit.lower())
                    if clean_id not in known_bases and clean_id not in discovered_claude:
                        discovered_claude.append(clean_id)
        except OSError:
            pass
    for new_cid in discovered_claude:
        _, c_tier = infer_vendor_and_tier(new_cid)
        effs = ("high", "medium") if c_tier in ("l1", "l2") else ("medium",)
        for eff in effs:
            specs.append((new_cid, new_cid, eff, f"{new_cid} ({eff})"))
    entries = []
    for alias, base_id, eff, dname in specs:
        entries.append({
            "id": f"{alias} ({eff})",
            "raw_slug": alias,
            "display_name": dname,
            "base_id": base_id,
            "effort": eff,
            "quota_pct": None,
            "channel": "native" if is_native else "claude-cli",
        })
    return {"available": True, "source": "claude_code", "models": entries}


def detect_current_host(requested_host: str) -> str:
    if requested_host in ("agy", "claude", "codex"):
        return requested_host
    if os.environ.get("ANTIGRAVITY_LS_ADDRESS") or os.environ.get("ANTIGRAVITY_AGENT"):
        return "agy"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    if _find_bin("SWARM_MIX_AGY_BIN", "agy"):
        return "agy"
    if _find_bin("SWARM_MIX_CLAUDE_BIN", "claude"):
        return "claude"
    return "codex"


# ---------------------------------------------------------------------------
# Layer 3. v1 aggregate data is preserved in place, never joined to individual runs.
@contextlib.contextmanager
def evidence_db():
    folder = _state_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(folder / "execution-v2.sqlite", timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY, task TEXT NOT NULL, actual TEXT NOT NULL, effort TEXT NOT NULL,
            channel TEXT NOT NULL, status TEXT NOT NULL, finished REAL NOT NULL, elapsed REAL,
            planned TEXT, retry_of TEXT, cost REAL, artifact TEXT, verdict TEXT, confirmed REAL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS decisions(
            id TEXT PRIMARY KEY, session TEXT, created REAL, task TEXT, model TEXT,
            effort TEXT, trial INTEGER, snapshot TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS attempts(
            run_id TEXT PRIMARY KEY, decision TEXT, session TEXT, tokens INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS tool_steps(
            run_id TEXT PRIMARY KEY, summary TEXT NOT NULL)""")
        yield db


def record_run(run_id, task, actual, effort, channel, status, *, finished=None, elapsed=None,
               planned=None, retry_of=None, cost=None, decision=None, session=None, tokens=None, steps=None):
    if status not in {"success", "timeout", "auth", "error", "cancelled"}:
        raise ValueError("Invalid execution status")
    if not all(isinstance(v, str) and v.strip() for v in (run_id, task, actual, effort, channel)):
        raise ValueError("Missing execution identity")
    if any(v is not None and (not math.isfinite(v) or v < 0) for v in (elapsed, cost, finished)):
        raise ValueError("Invalid measurement")
    with evidence_db() as db:
        values = (run_id, task, actual, effort, channel, status, finished if finished is not None else time.time(),
                  elapsed, planned, retry_of, cost)
        cur = db.execute("""INSERT OR IGNORE INTO runs
            (run_id,task,actual,effort,channel,status,finished,elapsed,planned,retry_of,cost)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", values)
        if not cur.rowcount:
            old = db.execute("SELECT task,actual,effort,channel,status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if tuple(old) != values[1:6]:
                raise ValueError("Conflicting execution ID")
        db.execute("INSERT OR IGNORE INTO attempts VALUES(?,?,?,?)", (run_id, decision, session, tokens))
        if not cur.rowcount:
            old = db.execute("SELECT decision,session FROM attempts WHERE run_id=?", (run_id,)).fetchone()
            if any(saved is not None and incoming is not None and saved != incoming
                   for saved, incoming in zip(old, (decision, session))):
                raise ValueError("Conflicting dispatch linkage for execution")
            db.execute("""UPDATE attempts SET decision=COALESCE(decision,?),session=COALESCE(session,?)
                WHERE run_id=? AND (decision IS NULL OR session IS NULL)""", (decision, session, run_id))
        if steps:
            db.execute("INSERT OR IGNORE INTO tool_steps VALUES(?,?)", (run_id, json.dumps(steps)))
        return bool(cur.rowcount)


def confirm_run(run_id, artifact, verdict):
    if not artifact.strip():
        raise ValueError("Supply an immutable artifact ID")
    with evidence_db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not row or row["status"] != "success":
            raise ValueError("Only a completed execution can be assessed")
        review = row["task"] == "cross_verify"
        if verdict not in ({"confirmed_defect", "confirmed_clean", "false_positive", "missed_defect"}
                           if review else {"first_pass", "reworked"}):
            raise ValueError("Verdict does not match the task")
        if row["verdict"]:
            if (row["artifact"], row["verdict"]) != (artifact, verdict):
                raise ValueError("Conflicting assessment")
            return False
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='quality_feedback'").fetchone():
            bound = db.execute("SELECT 1 FROM quality_feedback WHERE run_id=?", (run_id,)).fetchone()
            if bound:
                raise ValueError("Use structured feedback for this bound artifact")
        db.execute("UPDATE runs SET artifact=?,verdict=?,confirmed=? WHERE run_id=?",
                   (artifact, verdict, time.time(), run_id))
        return True


TASK_MARKER = re.compile(r"^\[swarm-task=([\w.-]+)(?: planned=([\w./-]+))?(?: retry_of=([\w.:-]+))?(?: dispatch=([\w.:-]+))?\]")


def agy_cooling(mid):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]+", mid):
        return False
    try:
        row = json.loads((_state_dir() / "codex-health" / (mid + ".json")).read_text())
        return row["ok"] is False and 0 <= time.time() - row["at"] < 300
    except (OSError, ValueError, KeyError, TypeError):
        return False


def execution_channel(provider, slug):
    if provider == "swarm_mix" and not slug.startswith("swarm/"):
        return "native:opencodex"
    return "native:" + provider


def agent_name(decision):
    return "sm_" + hashlib.sha256(decision.encode()).hexdigest()[:16]


def ingest_rollout(path, task=None, dispatch_id=None):
    """Consume completed child turns only. No prompt, response or error body is stored."""
    meta, turns, labels = {}, {}, {}
    active = None
    tokens = None
    linked = None
    first_turn = None
    steps = {}
    count = 0
    with path.open(encoding="utf-8") as f:
        for line in f:
            event = json.loads(line)
            kind, p = event.get("type"), event.get("payload") or {}
            if kind == "session_meta":
                meta = p
                if not meta.get("parent_thread_id") or not meta.get("id"):
                    return 0
                name = (meta.get("agent_path") or "").split("/")[-1]
                if dispatch_id or name.startswith("sm_"):
                    with evidence_db() as db:
                        if dispatch_id:
                            linked = db.execute("SELECT * FROM decisions WHERE id=?", (dispatch_id,)).fetchone()
                            if not linked or (linked["session"] and linked["session"] != meta["parent_thread_id"]):
                                raise ValueError("Dispatch not found in this parent session")
                        else:
                            linked = next((r for r in db.execute("SELECT * FROM decisions WHERE session=? OR session IS NULL",
                                (meta["parent_thread_id"],)) if agent_name(r["id"])==name),None)
            elif kind == "turn_context":
                active = p["turn_id"]
                if active.startswith("auto-compact-"):
                    active = None
                    continue
                first_turn = first_turn or active
                turns[active] = p
                tokens = None
                steps = {}
            elif kind=="response_item" and active and p.get("type") in ("function_call","custom_tool_call"):
                cid = p.get("call_id")
                if not cid:
                    continue
                name = p.get("name")
                if name == "exec_command":
                    try:
                        cmd = json.loads(p["arguments"]).get("cmd","")
                        name = ("read" if cmd.startswith("/bin/cat ") else "search" if cmd.startswith("/usr/bin/grep ")
                                else "test" if cid.startswith("call_sm_") else "command")
                    except (ValueError,KeyError,TypeError,AttributeError):
                        name = "command"
                elif name!="apply_patch":
                    name = "mcp" if (p.get("namespace") or "").startswith("mcp__") else "other"
                steps[cid] = {"tool":name, "status":"unknown"}
            elif kind=="response_item" and active and p.get("type") in ("function_call_output","custom_tool_call_output"):
                step = steps.get(p.get("call_id"))
                if step is not None:
                    summary = str(p.get("output",""))[:280].split("Output:",1)[0]
                    code = re.search(r"(?:Process exited with code|Exit code:)\s*(-?\d+)",summary)
                    duration = re.search(r"Wall time:\s*([0-9.]+) seconds", summary)
                    if code:
                        step.update(status="success" if code[1]=="0" else "error",exit_code=int(code[1]))
                    if duration:
                        step.update(seconds=float(duration[1]))
            elif kind == "event_msg" and p.get("type") == "token_count":
                usage = (p.get("info") or {}).get("total_token_usage") or {}
                if len(turns) == 1 and isinstance(usage.get("total_tokens"), int):
                    tokens = usage["total_tokens"]
            elif kind == "response_item" and p.get("type") == "agent_message" and active:
                parts = p.get("content", [])
                if not parts or not parts[0].get("text", "").startswith("Message Type: NEW_TASK"):
                    continue
                value = parts[-1].get("encrypted_content") or parts[-1].get("text") or ""
                match = TASK_MARKER.match(value)
                if match:
                    labels[active] = match.groups()
            elif kind == "event_msg" and p.get("type") == "task_complete":
                tid = p.get("turn_id")
                ctx = turns.get(tid, {})
                label, planned, retry, decision = labels.get(tid, (task, None, None, None))
                if linked and tid == first_turn:
                    label, planned, decision = linked["task"], PAREN_EFFORT_RE.sub("", linked["model"]), linked["id"]
                    retry = json.loads(linked["snapshot"]).get("retry_of") or retry
                elif dispatch_id:
                    continue
                actual, effort = ctx.get("model"), ctx.get("effort")
                if not label or not actual or not effort or not p.get("completed_at") or not meta:
                    continue
                err = str(p.get("error") or "").lower()
                if not err and not p.get("last_agent_message"):
                    continue
                status = ("success" if not err else "timeout" if "timeout" in err else
                          "auth" if any(s in err for s in ("401", "oauth", "unauthorized")) else
                          "cancelled" if "cancel" in err else "error")
                channel = execution_channel(str(meta.get("model_provider") or "unknown"), actual)
                count += record_run(meta["id"] + ":" + tid, label, actual, effort, channel, status,
                                    elapsed=p["duration_ms"] / 1000 if p.get("duration_ms") is not None else None,
                                    finished=p["completed_at"], planned=planned, retry_of=retry,
                                    decision=decision, session=meta["parent_thread_id"], tokens=tokens,steps=list(steps.values()))
    return count


def sync_codex():
    # Query only recent finished/updated child sessions, never parse unrelated main chats.
    home = _codex_home()
    index = home / "state_5.sqlite"
    if not index.is_file():
        return
    try:
        with contextlib.closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute("SELECT rollout_path FROM threads WHERE agent_role IS NOT NULL "
                              "AND updated_at >= ? ORDER BY updated_at DESC LIMIT 80", (time.time()-7*86400,)).fetchall()
        for (raw,) in rows:
            try:
                path = Path(raw).resolve()
                if (home / "sessions").resolve() in path.parents and path.stat().st_size <= 16000000:
                    ingest_rollout(path)
            except (OSError, KeyError, ValueError, TypeError, AttributeError):
                continue
    except (sqlite3.Error, OSError):
        return


def load_evidence(*, read_only=False):
    groups = {}
    if read_only:
        path = _state_dir() / "execution-v2.sqlite"
        if not path.is_file():
            return groups
        connection = contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))
    else:
        connection = evidence_db()
    with connection as db:
        db.row_factory = sqlite3.Row
        for row in db.execute("SELECT * FROM runs WHERE finished>=? AND status!='cancelled' ORDER BY finished DESC",
                              (time.time() - 180 * 86400,)):
            key = (row["task"], row["actual"], row["effort"], row["channel"])
            groups.setdefault(key, []).append(dict(row))
    return groups


def adjustments(rows, cfg, now):
    """Signed evidence residuals around a neutral cold start. Missing measurements have zero weight."""
    half = max(1, cfg.get("half_life_days", 30)) * 86400
    prior = max(1, cfg.get("prior_pseudocount", 8))
    weighted = [(r, 2 ** (-max(0, now-r["finished"])/half)) for r in rows]
    def residual(metric, center, weight):
        pairs = [(v, w) for r, w in weighted if (v := metric(r)) is not None]
        return round(weight * sum((v-center)*w for v, w in pairs) / (prior + sum(w for _, w in pairs)), 6)
    def quality(r):
        if r.get("verdict"):
            return int(r["verdict"] in {"first_pass", "confirmed_defect", "confirmed_clean"})
    q = residual(quality, .75, 1)
    rel = residual(lambda r: int(r["status"] == "success"), .9, 1)
    speed = residual(lambda r: 1/(1+r["elapsed"]/max(1, cfg.get("latency_seconds", 60)))
                     if r["status"] == "success" and r.get("elapsed") is not None else None,
                     .5, 1)
    cost = residual(lambda r: 1/(1+r["cost"]/max(.001, cfg.get("cost_reference_usd", .1)))
                    if r.get("cost") is not None else None, .5, 1)
    latest = max(rows, key=lambda r: r["finished"], default=None)
    return {"quality": q, "reliability": rel, "latency": speed, "cost": cost,
            "successes": sum(r["status"] == "success" for r in rows),
            "positive": sum(quality(r) == 1 for r in rows),
            "confidence": sum(w for _, w in weighted) / (prior + sum(w for _, w in weighted)),
            "elapsed_mean": _mean(r.get("elapsed") for r in rows if r["status"] == "success"),
            "cost_mean": _mean(r.get("cost") for r in rows),
            "samples": len(rows), "assessed": sum(bool(r.get("verdict")) for r in rows),
            "updated": max((r.get("confirmed") or r["finished"] for r in rows), default=None),
            "cooling": bool(latest and latest["status"] in {"auth", "timeout", "error"}
                            and now-latest["finished"] < cfg.get("cooldown_seconds", 300))}
def _extrapolate_new_generation_prior(
    base_id: str,
    vendor: str,
    tier: str,
    lineage: str,
    ver: Tuple[int, int],
    model_cards: Dict[str, Any],
    vt_defaults: Dict[str, Any],
) -> Dict[str, float]:
    """Extrapolate 5D capability priors when a brand-new model generation appears before static catalog updates."""
    fallback_scores = dict(vt_defaults.get(tier) or {d: 0.78 for d in DIMS})
    if ver == (0, 0):
        return fallback_scores

    best_pred_ver = (0, 0)
    best_pred_scores: Optional[Dict[str, float]] = None
    for cid, cbody in model_cards.items():
        if not isinstance(cbody, dict) or str(cbody.get("vendor")) != vendor:
            continue
        c_tier = str(cbody.get("tier") or "l2")
        c_lin, c_ver = parse_model_lineage(cid, vendor, c_tier)
        # Match exact lineage (e.g. `openai:sol`) first, or same `(vendor, tier)` for brand-new sub-brands (`gpt-7-zenith`)
        if c_lin == lineage or (c_tier == tier and ver[0] > c_ver[0] > 0):
            if c_ver >= best_pred_ver:
                best_pred_ver = c_ver
                best_pred_scores = dict(cbody.get("scores") or {})

    if not best_pred_scores or ver <= best_pred_ver:
        return fallback_scores

    step = (ver[0] - best_pred_ver[0]) * 1.6 + max(0, ver[1] - best_pred_ver[1]) * 0.8
    bump = min(0.035, 0.015 * max(1.0, step))
    upgraded: Dict[str, float] = {}
    for d in DIMS:
        bval = float(best_pred_scores.get(d, fallback_scores.get(d, 0.78)))
        if d == "throughput_efficiency":
            upgraded[d] = round(min(0.96, bval + bump * 0.5), 3)
        else:
            upgraded[d] = round(min(0.99, bval + bump), 3)
    return upgraded


def score_candidate(
    cand: Dict[str, Any],
    priors_doc: Dict[str, Any],
    discovered_reg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    base_id = cand["base_id"]
    effort = cand.get("effort", "medium")
    prio = cand.get("priority")

    model_cards = priors_doc.get("models") or {}
    card = model_cards.get(base_id)
    if card:
        vendor = str(card.get("vendor") or "other")
        tier = str(card.get("tier") or "l2")
        lineage, ver = parse_model_lineage(base_id, vendor, tier)
        ctx_window = int(cand.get("context_window") or card.get("context_window") or 200000)
        modalities = list(cand.get("modalities") or card.get("modalities") or ["text"])
        raw_scores = dict(card.get("scores") or {})
        prior_source = "card"
        auto_discovered = False
    else:
        vendor, tier = infer_vendor_and_tier(base_id, prio)
        if cand.get("vendor_hint") and vendor == "other":
            vendor = str(cand["vendor_hint"]).strip().lower() or vendor
        if cand.get("tier_hint") in ("l1", "l2", "l3"):
            tier = str(cand["tier_hint"])
        lineage, ver = parse_model_lineage(base_id, vendor, tier)
        all_vt = priors_doc.get("vendor_tier_defaults") or {}
        vt_defaults = all_vt.get(vendor) or all_vt.get("other", {})
        raw_scores = _extrapolate_new_generation_prior(
            base_id, vendor, tier, lineage, ver, model_cards, vt_defaults
        )
        ctx_window = int(cand.get("context_window") or (1000000 if vendor == "google" else 200000))
        modalities = list(cand.get("modalities") or ["text"])
        prior_source = f"inherited:{vendor}:{tier}"
        auto_discovered = "/" not in base_id

    # Effort level adjustment
    eff_reason_delta = {"low": -0.05, "medium": 0.0, "high": 0.02, "xhigh": 0.035, "max": 0.04, "ultra": 0.04}.get(effort, 0.0)
    eff_speed_delta = {"low": 0.06, "medium": 0.0, "high": -0.04, "xhigh": -0.08, "max": -0.10, "ultra": -0.10}.get(effort, 0.0)

    scores: Dict[str, float] = {}
    for d in DIMS:
        base_val = float(raw_scores.get(d, 0.75))
        delta = eff_speed_delta if d == "throughput_efficiency" else eff_reason_delta
        scores[d] = max(0.0, min(1.0, base_val + delta))

    for d in DIMS:
        scores[d] = round(scores[d], 3)

    qpct = cand.get("quota_pct")
    quota_exhausted = qpct is not None and qpct <= 0.0
    cooling = bool(cand.get("cooling"))
    capabilities = list(cand.get("capabilities") or ["agent_tools", "text_only"])
    cost_units, cost_tier = estimate_cost_profile(vendor, tier, effort)
    qual_mean = (
        scores["architecture_refactor"] * 0.30
        + scores["algorithm_state"] * 0.30
        + scores["bug_hunting"] * 0.25
        + scores["frontend_multimodal"] * 0.15
    )
    value_score = round(qual_mean / (0.38 + 0.62 * cost_units), 2)

    reg_entry = (discovered_reg or {}).get(base_id) if isinstance(discovered_reg, dict) else None
    is_recent_new = bool(
        auto_discovered
        and (not reg_entry or (time.time() - float(reg_entry.get("first_seen_ts") or 0)) < 7 * 86400)
    )

    return {
        "id": cand["id"],
        "display_name": cand.get("display_name") or cand["id"],
        "base_id": base_id,
        "vendor": vendor,
        "tier": tier,
        "lineage": lineage,
        "version": list(ver),
        "effort": effort,
        "channel": cand["channel"],
        "context_window": ctx_window,
        "modalities": modalities,
        "quota_pct": qpct,
        "available": not quota_exhausted and not cooling,
        "unavailable_reason": "recent_transport_failure" if cooling else ("quota_exhausted" if quota_exhausted else None),
        "capabilities": capabilities,
        "prior_source": prior_source,
        "auto_discovered": auto_discovered,
        "is_new": is_recent_new,
        "superseded_by": None,
        "cost_units": cost_units,
        "cost_tier": cost_tier,
        "value_score": value_score,
        "scores": scores,
    }


def _mean(values):
    valid = [v for v in values if v is not None]
    return sum(valid)/len(valid) if valid else None


def add_pressure_flags(parser, dispatch=False):
    parser.add_argument("--risk", choices=["low", "normal", "high"], default="normal")
    parser.add_argument("--complexity", type=float, default=None, help="0 to 1")
    parser.add_argument("--deadline-seconds", type=float, help="Latency target, not an execution timeout")
    parser.add_argument("--max-cost-units", type=float, help="Hard cap on estimated relative cost per model")
    parser.add_argument("--min-fit", type=float, default=0, help="Minimum required capability fit (0–1)")
    if dispatch:
        parser.add_argument("--session-id", help="Codex session UUID or an opaque local group ID")
        parser.add_argument("--dispatch-id", help="Stable unique ID for a committed dispatch, omit for previews")
        parser.add_argument("--trial-budget", type=int, help="Lower the remaining daily ceiling, 0 disables trials")


def pressures(args, parser):
    for ident in ("dispatch_id", "session_id", "retry_of"):
        v = getattr(args, ident, None)
        if v is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", v):
            parser.error(ident + " must be an opaque ID")
    for name in ("complexity", "min_fit"):
        v = getattr(args, name)
        if v is not None and not 0 <= v <= 1:
            parser.error(name + " must be in [0,1]")
    for name in ("deadline_seconds", "max_cost_units"):
        v = getattr(args, name)
        if v is not None and (not math.isfinite(v) or v <= 0):
            parser.error(name + " must be positive and finite")
    if getattr(args, "trial_budget", None) is not None and args.trial_budget < 0:
        parser.error("trial budget must be non-negative")
    return {key: getattr(args, key) for key in ("risk", "complexity", "deadline_seconds", "max_cost_units", "min_fit")}


def dimension_policy(profile, inputs, rows, cfg, now, min_context=0):
    """Generate six decision weights. The five skill dimensions only describe task fit."""
    traits = profile.get("weights", {})
    speed = traits.get("throughput_efficiency", 0)
    precision = traits.get("bug_hunting", 0) + traits.get("algorithm_state", 0)
    risk = {"low": 0, "normal": .5, "high": 1}[inputs.get("risk", "normal")]
    complexity = inputs.get("complexity")
    if complexity is None:
        complexity = min(1, precision + traits.get("architecture_refactor", 0) + .4*traits.get("frontend_multimodal", 0))
    deadline = inputs.get("deadline_seconds")
    latency_ref = max(1, cfg.get("latency_seconds", 60))
    urgency = latency_ref / (latency_ref + deadline) if deadline else 0
    cap = inputs.get("max_cost_units")
    scarcity = 1 / (1 + cap) if cap is not None else 0
    load = min_context / (min_context + 100000) if min_context > 0 else 0
    demand = {
        "fit": 2 + 2*complexity + precision,
        "quality": .8 + 2*risk + precision + complexity,
        "reliability": .6 + 1.5*risk + urgency,
        "latency": .2 + speed + 3*urgency,
        "cost": .15 + .85*speed + 3*scarcity,
        "capacity": .35 + load*3 + .4*complexity,
    }
    # Aggregate only factual evidence. Old observations decay, missing dimensions are neutral.
    half = max(1, cfg.get("half_life_days", 30)) * 86400
    prior = max(1, cfg.get("prior_pseudocount", 8))
    outcomes = {k: [] for k in demand}
    for row in rows:
        w = 2 ** (-max(0, now-row["finished"])/half)
        ok = row["status"] == "success"
        outcomes["reliability"].append((float(not ok), w))
        if ok and row.get("verdict"):
            bad = row["verdict"] in {"reworked", "false_positive", "missed_defect"}
            outcomes["quality"].append((float(bad), w))
        if ok and row.get("elapsed") is not None:
            outcomes["latency"].append((float(row["elapsed"] > (deadline or latency_ref)), w))
        if row.get("cost") is not None:
            outcomes["cost"].append((float(row["cost"] > cfg.get("cost_reference_usd", .1)), w))
    shifts = {}
    for dim, pairs in outcomes.items():
        baseline = {"quality": .25, "reliability": .1}.get(dim, .5)
        delta = sum((v-baseline)*w for v,w in pairs) / (prior + sum(w for _,w in pairs))
        shifts[dim] = round(max(-.2, min(.2, delta)), 6)
        demand[dim] *= 1 + shifts[dim]
    total = sum(demand.values())
    return {"weights": {d: v/total for d,v in demand.items()},
            "signals": {"risk": inputs.get("risk", "normal"), "complexity": round(complexity, 4),
                        "deadline_seconds": deadline, "max_cost_units": cap, "min_context": min_context,
                        "throughput": speed, "precision": round(precision, 4)},
            "calibration": shifts, "observations": {d: len(v) for d,v in outcomes.items()}}


def trial_identity(model):
    return canonicalize_model_id(model.removeprefix("swarm/"))[0]


def reserve_trial(task, choices, dispatch_id, params, *, limit=None, now=None, host="codex"):
    """Consume at most one slot, after capability, cost, role and catalog filtering."""
    if not dispatch_id or not choices:
        return 0, {"reason": "preview"}
    now = time.time() if now is None else now
    day = int(now // 86400)
    effort = choices[0]["effort"]
    interval = max(1, int(params.get("interval", 5)))
    budget = max(0, int(params.get("per_day", 4)))
    global_cap = max(0, int(params.get("global_per_day", 12)))
    if limit is not None:
        budget = min(budget, max(0, limit))
        global_cap = min(global_cap, max(0, limit))
    if not budget or not global_cap:
        return 0, {"reason": "disabled"}
    scope = json.dumps([task, effort] if host=="codex" else [host,task,effort], separators=(",", ":"))
    by_key = {}
    for i, o in enumerate(choices):
        key = trial_identity(o["model"])
        if (o["evidence"].get("capability", 0) >= params.get("min_fit", .75)
                and not o["evidence"].get("superseded") and o["evidence"].get("trial_eligible", True)):
            by_key.setdefault(key, i)
    with evidence_db() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS trial_queue(
            seq INTEGER PRIMARY KEY, scope TEXT, model TEXT, UNIQUE(scope, model))""")
        db.execute("""CREATE TABLE IF NOT EXISTS dispatch_log(
            scope TEXT, request TEXT, day INTEGER, model TEXT, trial INTEGER, evidence TEXT,
            PRIMARY KEY(scope,request))""")
        previous = db.execute("SELECT * FROM dispatch_log WHERE scope=? AND request=?", (scope,dispatch_id)).fetchone()
        if previous:
            index = next((i for i,o in enumerate(choices) if o["model"] == previous["model"]), None)
            if index is None:
                raise ValueError("Previous choice unavailable. Use a separate retry ID")
            return index, {"reason": "replay", "trial": bool(previous["trial"])}
        known = {trial_identity(row[0]) for row in db.execute(
            "SELECT DISTINCT actual,channel FROM runs WHERE task=? AND effort=? AND status!='cancelled'", (task,effort))
            if channel_host(row[1]) == host}
        for row in db.execute("SELECT model,evidence FROM dispatch_log WHERE scope=? AND trial=1", (scope,)):
            if json.loads(row["evidence"]).get("reserved_until", 0) > now:
                known.add(trial_identity(row["model"]))
        for key in sorted(by_key.keys() - known):
            db.execute("INSERT OR IGNORE INTO trial_queue(scope,model) VALUES (?,?)", (scope,key))
        active = [r[0] for r in db.execute("SELECT model FROM trial_queue WHERE scope=? ORDER BY seq", (scope,))
                  if r[0] in by_key and r[0] not in known]
        count, spent = db.execute("SELECT count(*),coalesce(sum(CASE WHEN day=? THEN trial ELSE 0 END),0) "
                                  "FROM dispatch_log WHERE scope=?", (day,scope)).fetchone()
        all_spent = db.execute("SELECT count(*) FROM dispatch_log WHERE day=? AND trial=1", (day,)).fetchone()[0]
        remaining = max(0, min(budget-spent, global_cap-all_spent))
        use = bool(active and (count+1) % interval == 0 and remaining)
        index = by_key[active[0]] if use else 0
        selected = choices[index]
        explanation = {"reason": "fifo_trial" if use else "budget_exhausted" if not remaining else "ranked",
                       "trial": use, "interval": interval, "queue_length": len(active),
                       "remaining_today": remaining-int(use), "eligible_dispatch": count+1}
        if use:
            # A cancelled/unstarted reservation may rejoin at the tail after expiry.
            db.execute("DELETE FROM trial_queue WHERE scope=? AND model=?", (scope,active[0]))
        db.execute("INSERT INTO dispatch_log VALUES (?,?,?,?,?,?)",
                   (scope, dispatch_id, day, selected["model"], int(use),
                    json.dumps({"decision": explanation, "reserved_until": now+params.get("lease_seconds", 1800),
                                "score": selected["evidence"]}, ensure_ascii=False)))
        return index, explanation


def channel_host(channel):
    for host in ("agy","claude"):
        if channel=="native:"+host or channel.startswith("native:"+host+":") or channel.startswith(host+":"):
            return host
    return "codex"


def compute_routing_plan(
    host: str,
    agy_models_json: Optional[str] = None,
    author_family: Optional[str] = None,
    min_context: int = 0,
    refresh_agy: bool = False,
    live_agy=None,
    context=None,
    cli_execution=False,
    live_claude=None,
    read_only=False,
) -> Dict[str, Any]:
    resolved_host = detect_current_host(host)
    priors_doc = load_priors()
    if not read_only and resolved_host == "codex":
        sync_codex()
    elif not read_only and (SCRIPT_DIR/"native_evidence.py").is_file():
        import sys as _sys
        if str(SCRIPT_DIR) not in _sys.path:
            _sys.path.insert(0,str(SCRIPT_DIR))
        from native_evidence import sync_pending
        sync_pending(resolved_host)
    evidence = {key: rows for key,rows in load_evidence(read_only=read_only).items() if channel_host(key[3])==resolved_host}
    now = time.time()
    native_channel = "native:" + resolved_host
    if resolved_host == "codex":
        native_channel = "native:openai"
        config = _codex_home() / "config.toml"
        if os.environ.get("SWARM_MIX_SESSION_CATALOG"):
            native_channel = "native:swarm_mix"
        elif config.is_file():
            for line in config.read_text(encoding="utf-8").splitlines():
                if line.lstrip().startswith("["):
                    break
                match = TOML_STR_RE.match(line)
                if match and match[1]=="model_provider":
                    native_channel = "native:"+match[2]
                    break
    pools: Dict[str, Any] = {}
    raw_candidates: List[Dict[str, Any]] = []

    if resolved_host == "agy":
        p_agy = discover_agy_pool(agy_models_json, is_native=True, refresh_agy=refresh_agy, read_only=read_only)
        p_codex = discover_codex_pool(is_native=False)
        p_claude = discover_claude_pool(is_native=False)
        pools = {"agy": p_agy["source"], "codex": p_codex["source"], "claude_cli": p_claude["source"]}
        raw_candidates.extend(p_agy["models"])
        if p_codex["available"]:
            raw_candidates.extend(p_codex["models"])
        if p_claude["available"]:
            raw_candidates.extend(p_claude["models"])
    elif resolved_host == "claude":
        p_claude = discover_claude_pool(is_native=True)
        p_codex = discover_codex_pool(is_native=False)
        p_agy = discover_agy_pool(agy_models_json, is_native=False, refresh_agy=refresh_agy, read_only=read_only)
        pools = {"claude": p_claude["source"], "codex": p_codex["source"], "agy_cli": p_agy["source"]}
        raw_candidates.extend(p_claude["models"])
        if p_codex["available"]:
            raw_candidates.extend(p_codex["models"])
        if p_agy["available"]:
            raw_candidates.extend(m for m in p_agy["models"] if m["base_id"].startswith(("gemini-","claude-"))
                                  and "orchestrator" not in m["id"])
    else:  # codex
        p_codex = discover_codex_pool(is_native=True)
        p_claude = discover_claude_pool(is_native=False)
        p_agy = discover_agy_pool(agy_models_json, is_native=False, refresh_agy=refresh_agy, read_only=read_only)
        if live_agy is not None:
            quotas = {m["id"]: m.get("quota_pct") for m in p_agy["models"]}
            p_agy = {"source": "agy_live", "available": True, "models": [
                {"id": mid, "base_id": canonicalize_model_id(mid)[0], "effort": canonicalize_model_id(mid)[1],
                 "quota_pct": quotas.get(mid), "channel": "agy-cli"} for mid in sorted(live_agy)]}
        pools = {"codex": p_codex["source"], "claude_cli": p_claude["source"], "agy_cli": p_agy["source"]}
        raw_candidates.extend(p_codex["models"])
        if p_claude["available"]:
            raw_candidates.extend(p_claude["models"])
        if p_agy["available"]:
            raw_candidates.extend(m for m in p_agy["models"]
                                  if m["base_id"].startswith(("gemini-", "claude-"))
                                  and "orchestrator" not in m["id"])

    if live_agy is not None and resolved_host!="codex":
        source = "native" if resolved_host=="agy" else "agy-cli"
        quota = {m["id"]:m.get("quota_pct") for m in raw_candidates if m["channel"]==source}
        raw_candidates = [m for m in raw_candidates if m["channel"]!=source]
        raw_candidates.extend({"id":mid, "base_id":canonicalize_model_id(mid)[0],
                               "effort":canonicalize_model_id(mid)[1],"quota_pct":quota.get(mid),"channel":source}
                              for mid in sorted(live_agy))
        pools["agy" if source=="native" else "agy_cli"]="agy_live"
    if live_claude is not None:
        source = "native" if resolved_host=="claude" else "claude-cli"
        raw_candidates = [m for m in raw_candidates if m["channel"]!=source]
        raw_candidates.extend({"id":f"{slug} ({eff})","base_id":canonicalize_model_id(slug)[0],
                               "effort":eff,"quota_pct":None,"channel":source}
                              for slug,eff in live_claude)
    if cli_execution:
        for model in raw_candidates:
            if model["channel"]=="native":
                model["channel"]={"agy":"agy-cli","claude":"claude-cli","codex":"codex-bridge"}[resolved_host]
        raw_candidates = [m for m in raw_candidates if not m["id"].startswith("swarm/")]

    if (SCRIPT_DIR / "provider_bridge.py").is_file():
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import provider_bridge as _pb
        ext_pools, ext_candidates, _ = _pb.discover_external_pools(read_only=read_only)
        for ek, ev in ext_pools.items():
            pools.setdefault(ek, ev)
        raw_candidates.extend(ext_candidates)

    # Persist & flag newly discovered models outside static `model_priors.json`
    static_cards = priors_doc.get("models") or {}
    cand_meta = []
    for c in raw_candidates:
        b = c["base_id"]
        if b in static_cards:
            v, t = str(static_cards[b].get("vendor") or "other"), str(static_cards[b].get("tier") or "l2")
        else:
            v, t = infer_vendor_and_tier(b, c.get("priority"))
        cand_meta.append((b, v, t))
    discovered_reg = sync_discovered_registry(cand_meta, static_cards, read_only=read_only)

    scored_all = [score_candidate(c, priors_doc, discovered_reg) for c in raw_candidates]

    # Versions affect the capability prior, never transfer another run's verdict.
    lineage_latest: Dict[Tuple[str, str], Tuple[Tuple[int, int], str, Dict[str, Any]]] = {}
    vendor_tier_max_major: Dict[Tuple[str, str, str], Tuple[int, str]] = {}
    for m in scored_all:
        if not m["available"]:
            continue
        ver_t = tuple(m["version"])
        if ver_t == (0, 0):
            continue
        lkey = (m["channel"], m["lineage"])
        prev = lineage_latest.get(lkey)
        if not prev or ver_t > prev[0]:
            lineage_latest[lkey] = (ver_t, m["base_id"], m)
        vt_key = (m["channel"], m["vendor"], m["tier"])
        prev_maj = vendor_tier_max_major.get(vt_key)
        if not prev_maj or ver_t[0] > prev_maj[0]:
            vendor_tier_max_major[vt_key] = (ver_t[0], m["base_id"])

    for m in scored_all:
        ver_t = tuple(m["version"])
        if ver_t == (0, 0):
            continue
        lkey = (m["channel"], m["lineage"])
        latest = lineage_latest.get(lkey)
        if latest and ver_t < latest[0]:
            m["superseded_by"] = latest[1]
        else:
            vt_key = (m["channel"], m["vendor"], m["tier"])
            maj_info = vendor_tier_max_major.get(vt_key)
            if maj_info and ver_t[0] < maj_info[0]:
                m["superseded_by"] = maj_info[1]
    for m in scored_all:
        slug = PAREN_EFFORT_RE.sub("", m["id"])
        channel = execution_channel(native_channel[7:], slug) if m["channel"] == "native" else m["channel"]
        if m["channel"] != "native" and resolved_host != "codex":
            channel = resolved_host + ":" + m["channel"]
        m["execution_channel"] = channel
        m["identity"] = m["base_id"] if m["channel"] == "claude-cli" or channel == "native:claude" else slug
        if m["channel"] == "agy-cli" or (resolved_host == "codex" and slug.startswith("swarm/")):
            mid = m["id"] if m["channel"] == "agy-cli" else slug[6:] + "-" + m["effort"]
            if agy_cooling(mid):
                m.update(available=False, unavailable_reason="recent_transport_failure")
    eligible = [
        m for m in scored_all
        if m["available"] and m["context_window"] >= int(min_context or 0)
    ]

    # Infer default primary author vendor when not explicitly passed
    default_author_vendor = author_family
    if not default_author_vendor:
        default_author_vendor = {"agy": "google", "claude": "anthropic", "codex": "openai"}.get(resolved_host, "google")
    norm_author_vendor = {
        "gemini": "google",
        "google": "google",
        "claude": "anthropic",
        "anthropic": "anthropic",
        "gpt": "openai",
        "codex": "openai",
        "openai": "openai",
    }.get(str(default_author_vendor).lower(), str(default_author_vendor).lower())

    recommendations: Dict[str, Any] = {}
    rankings = {}
    policies = {}
    task_profiles = priors_doc.get("task_profiles") or {}

    context = context or {}
    trial_policy = priors_doc.get("exploration", {})
    for task_key, tprof in task_profiles.items():
        weights = tprof.get("weights") or {}
        pref_eff = tprof.get("preferred_effort", "medium")
        target_tier = tprof.get("tier", "l2")
        need_hetero = bool(tprof.get("require_heterogeneous_family"))
        if resolved_host == "codex" and target_tier == "l3":
            pref_eff = "low"
        cfg = {**priors_doc.get("bayesian_config", {}), **tprof.get("feedback", {})}
        rows = [row for (task, *_), group in evidence.items() if task == task_key for row in group]
        policy = dimension_policy(tprof, context, rows, cfg, now, min_context)
        policy["as_of"] = now
        policies[task_key] = policy
        if context.get("deadline_seconds"):
            cfg["latency_seconds"] = context["deadline_seconds"]
        w = policy["weights"]
        ranked = []
        for m in eligible:
            if context.get("max_cost_units") is not None and m["cost_units"] > context["max_cost_units"]:
                continue
            caps = set(m.get("capabilities") or ("agent_tools", "text_only"))
            if not cli_execution and task_key != "cross_verify" and "agent_tools" not in caps:
                continue
            fit = sum(float(weights.get(d, 0)) * m["scores"][d] for d in DIMS)
            if fit < context.get("min_fit", 0):
                continue
            # Tier suitability guards
            if task_key == "scout_daemon" and m["tier"] == "l1":
                tier_pen = -0.35
            elif task_key == "scout_daemon" and m["tier"] == "l2":
                tier_pen = -0.06
            elif task_key == "backend_refactor" and m["tier"] == "l1":
                tier_pen = -0.05
            elif target_tier in ("l1", "verify") and m["tier"] == "l3":
                tier_pen = -0.25
            else:
                tier_pen = 0.0

            if need_hetero and (m["vendor"] == "other" or m["vendor"].removesuffix("-oss") == norm_author_vendor.removesuffix("-oss")):
                continue
            slug, channel = m["identity"], m["execution_channel"]
            stats = adjustments(evidence.get((task_key, slug, m["effort"], channel), []), cfg, now)
            if stats["cooling"]:
                continue
            quota = m["quota_pct"]
            headroom = 1 - min_context / max(1, m["context_window"]) if min_context else .5
            metrics = {
                "fit": fit + tier_pen + (.03 if m["effort"] == pref_eff else 0) - (.12 if m.get("superseded_by") else 0),
                "quality": .75 + stats["quality"],
                "reliability": .9 + stats["reliability"],
                "latency": .5 + stats["latency"],
                "cost": .5 + (.5 - min(1, m["cost_units"])) * .5 + stats["cost"],
                "capacity": headroom if quota is None else min(headroom, quota / .3),
            }
            components = {d: round(w[d] * max(0, min(1, value)), 7) for d,value in metrics.items()}
            score = round(sum(components.values()), 6)
            detail = {"id": m["id"], "channel": m["channel"], "score": score, "identity":slug,
                      "normalized": {k:max(0,min(1,v)) for k,v in metrics.items()},
                      "raw": {k:stats[k] for k in ("successes","positive","confidence","elapsed_mean","cost_mean")},
                      "fit_adjustments": {"tier":tier_pen,"effort":.03 if m["effort"] == pref_eff else 0,
                                          "generation":-.12 if m.get("superseded_by") else 0},
                      "policy": policy, "capability": round(fit, 6), "cost_units": m["cost_units"],
                      "superseded": bool(m.get("superseded_by")), "trial_eligible": quota is None or quota >= .15,
                      "components": components, "samples": stats["samples"], "assessed": stats["assessed"],
                      "updated": stats["updated"], "execution_channel": channel,
                      "capabilities": m.get("capabilities") or ["agent_tools", "text_only"]}
            ranked.append((score, m, detail))

        ranked.sort(key=lambda x: x[0], reverse=True)
        rankings[task_key] = [item[2] for item in ranked]
        if ranked:
            best_score, best_m, detail = ranked[0]
            reason = "cross-family vs " + norm_author_vendor if need_hetero else "task profile"
            alt = next((item["id"] for _, item, _ in ranked[1:]
                        if item["base_id"] != best_m["base_id"]), None)
            recommendations[task_key] = {
                "task": task_key,
                "label": tprof.get("label", task_key),
                "recommended_model": best_m["id"],
                "vendor": best_m["vendor"],
                "channel": best_m["channel"],
                "cost_tier": best_m.get("cost_tier", "$$"),
                "value_score": best_m.get("value_score", 1.0),
                "match_score": best_score,
                "evidence": detail,
                "fallback_model": alt,
                "rationale": reason,
            }

    # Deduplicate model leaderboard by `id`, putting current-generation high-value models ahead of superseded legacy ones
    seen_ids = set()
    unique_models = []
    for m in sorted(
        scored_all,
        key=lambda x: (
            x["available"],
            not bool(x.get("superseded_by")),
            x["scores"]["architecture_refactor"] + x["scores"]["bug_hunting"] + 0.18 * (1.0 - float(x.get("cost_units") or 0.5)),
        ),
        reverse=True,
    ):
        if m["id"] in seen_ids:
            continue
        seen_ids.add(m["id"])
        unique_models.append(m)

    new_models = sorted({m["base_id"] for m in unique_models if m.get("is_new") and not m.get("superseded_by")})

    return {
        "host": resolved_host,
        "author_family_assumed": norm_author_vendor,
        "pools": pools,
        "new_models_detected": new_models,
        "recommendations": recommendations,
        "rankings": rankings,
        "policies": policies,
        "task_profiles": task_profiles,
        "exploration": trial_policy,
        "models": unique_models,
    }


def render_markdown(plan: Dict[str, Any]) -> str:
    lines = [
        f"### Swarm Mix Capability Routing (`host={plan['host']}`, pools: "
        + ", ".join(f"`{k}={v}`" for k, v in plan["pools"].items())
        + ")",
        "",
        "| Task Profile | Recommended Model | Channel | Score | Fallback | Rationale |",
        "| :--- | :--- | :--- | ---: | :--- | :--- |",
    ]
    for rec in plan["recommendations"].values():
        lines.append(
            f"| `{rec['task']}` | `{rec['recommended_model']}` | `{rec['channel']}` | "
            f"{rec['match_score']:.3f} | `{rec['fallback_model'] or '-'}` | {rec['rationale']} |"
        )
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] == "feedback":
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        from feedback import main as feedback_main
        return feedback_main(raw_args[1:], evidence_db, channel_host,
                             lambda model: infer_vendor_and_tier(canonicalize_model_id(
                                 model.removeprefix("swarm/"))[0])[0].removesuffix("-oss"))
    if raw_args and raw_args[0] == "record":
        rp = argparse.ArgumentParser(prog="swarm-router record")
        rp.add_argument("--run-id", required=True)
        rp.add_argument("--artifact", required=True)
        rp.add_argument("--verdict", required=True)
        ns = rp.parse_args(raw_args[1:])
        try:
            changed = confirm_run(ns.run_id, ns.artifact, ns.verdict)
        except ValueError as exc:
            rp.error(str(exc))
        print(json.dumps({"recorded": changed, "run_id": ns.run_id}))
        return 0

    if raw_args and raw_args[0] == "sync":
        rp = argparse.ArgumentParser(prog="swarm-router sync")
        rp.add_argument("--thread")
        rp.add_argument("--task")
        rp.add_argument("--dispatch-id")
        ns = rp.parse_args(raw_args[1:])
        if ns.thread:
            if not (ns.task or ns.dispatch_id) or not re.fullmatch(r"[a-f0-9-]{36}", ns.thread):
                rp.error("Expected a child thread UUID and --task or --dispatch-id")
            paths = list((_codex_home() / "sessions").glob("*/*/*/rollout-*-" + ns.thread + ".jsonl"))
            if len(paths) != 1:
                rp.error("Child rollout not found or ambiguous")
            ingest_rollout(paths[0], ns.task, ns.dispatch_id)
        else:
            sync_codex()
            if (SCRIPT_DIR/"native_evidence.py").is_file():
                if str(SCRIPT_DIR) not in sys.path:
                    sys.path.insert(0,str(SCRIPT_DIR))
                from native_evidence import sync_pending
                for host in ("agy","claude"):
                    sync_pending(host)
        with evidence_db() as db:
            print(json.dumps([dict(r) for r in db.execute(
                "SELECT run_id,task,actual,effort,channel,status,elapsed,planned,retry_of,verdict FROM runs "
                "ORDER BY finished DESC LIMIT 20")], ensure_ascii=False))
        return 0
    if raw_args and raw_args[0] in ("recommend", "route"):
        raw_args = raw_args[1:]

    p = argparse.ArgumentParser(description="3-layer capability discovery and task router for swarm-mix.")
    p.add_argument("--host", choices=["auto", "agy", "claude", "codex"], default="auto")
    p.add_argument("--agy-models-json", default=None, help="Raw JSON returned by swarm(action='models').")
    p.add_argument("--author-family", default=None, help="Author vendor family (google|anthropic|openai) for cross-verify routing.")
    p.add_argument("--min-context", type=int, default=0, help="Minimum context window filter.")
    p.add_argument("--refresh-agy", action="store_true", help="Refresh Antigravity model catalog via `agy models` CLI.")
    add_pressure_flags(p)
    p.add_argument("--markdown", "-m", action="store_true", help="Format output as a Markdown routing table.")
    args = p.parse_args(raw_args)

    plan = compute_routing_plan(
        host=args.host,
        agy_models_json=args.agy_models_json,
        author_family=args.author_family,
        min_context=args.min_context,
        refresh_agy=args.refresh_agy,
        context=pressures(args, p),
    )
    if args.markdown:
        print(render_markdown(plan))
    else:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
