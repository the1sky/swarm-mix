#!/usr/bin/env python3
"""External CLI & OpenAI-compatible provider discovery and execution bridge.

Zero-config auto-discovery covers installed & authenticated CLI presets:
  - qwen-cli
  - opencode-cli
  - cursor-agent-cli

Optional `~/.config/swarm-mix/providers.json` (or `$SWARM_MIX_PROVIDERS`) layers
overrides, disables presets, adds `generic-cli` adapters, or registers
`openai-compat` HTTP endpoints (storing `api_key_env` names only, never secrets).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

BUILTIN_RESERVED_CHANNELS = frozenset({"native", "auto", "agy-cli", "claude-cli", "codex-bridge"})
CHANNEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
MAX_TEXT = 96_000
HEALTH_TTL = 300
DEFAULT_HTTP_DISCOVER_TIMEOUT = 2.0
DEFAULT_EXEC_TIMEOUT = 180.0

BUILTIN_CLI_PRESETS: Dict[str, Dict[str, Any]] = {
    "qwen-cli": {
        "id": "qwen-cli",
        "type": "cli",
        "preset": "qwen-cli",
        "bin_env": "SWARM_MIX_QWEN_BIN",
        "binaries": ["qwen"],
        "capabilities": ["agent_tools", "text_only"],
        "default_vendor": "qwen",
        "default_models": [
            {"id": "qwen3-coder-max", "vendor": "qwen", "tier": "l1", "context_window": 256000},
            {"id": "qwen3-coder-plus", "vendor": "qwen", "tier": "l2", "context_window": 256000},
        ],
    },
    "opencode-cli": {
        "id": "opencode-cli",
        "type": "cli",
        "preset": "opencode-cli",
        "bin_env": "SWARM_MIX_OPENCODE_BIN",
        "binaries": ["opencode"],
        "capabilities": ["agent_tools", "text_only"],
        "default_vendor": "other",
        "default_models": [],
    },
    "cursor-agent-cli": {
        "id": "cursor-agent-cli",
        "type": "cli",
        "preset": "cursor-agent-cli",
        "bin_env": "SWARM_MIX_CURSOR_AGENT_BIN",
        "binaries": ["cursor-agent", "agent"],
        "capabilities": ["agent_tools", "text_only"],
        "default_vendor": "other",
        "mode": "ask",
        "default_models": [
            {"id": "sonnet-4.5", "vendor": "anthropic", "tier": "l2", "context_window": 200000},
            {"id": "gpt-5", "vendor": "openai", "tier": "l1", "context_window": 272000},
        ],
    },
}

_HELP_CACHE: Dict[str, str] = {}


def _state_dir() -> Path:
    env = os.environ.get("SWARM_MIX_STATE_DIR")
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "swarm-mix"


def _health_path(provider_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", provider_id)
    return _state_dir() / "provider_health" / f"{safe}.json"


def provider_cooling(provider_id: str, now: Optional[float] = None) -> bool:
    path = _health_path(provider_id)
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return not data.get("ok") and (now or time.time()) - float(data.get("at", 0)) < HEALTH_TTL
    except (OSError, ValueError, TypeError):
        return False


def report_health(provider_id: str, ok: bool, reason: str = "", *, read_only: bool = False) -> None:
    if read_only:
        return
    path = _health_path(provider_id)
    try:
        if ok:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"ok": False, "at": time.time(), "reason": reason[:160]}),
            encoding="utf-8",
        )
    except OSError:
        pass


def external_providers_disabled() -> bool:
    flag = os.environ.get("SWARM_MIX_EXTERNAL_PROVIDERS", "").strip().lower()
    return flag in ("0", "false", "no", "off", "none")


def config_paths() -> List[Path]:
    env = os.environ.get("SWARM_MIX_PROVIDERS")
    if env is not None:
        val = env.strip()
        if not val or val.lower() in ("none", "0", "false"):
            return []
        return [Path(val).expanduser()]
    return [
        Path.home() / ".config" / "swarm-mix" / "providers.json",
        _state_dir() / "providers.json",
    ]


def load_providers_config() -> Dict[str, Any]:
    if external_providers_disabled():
        return {"auto_discover": {}, "providers": [], "_source": "disabled"}
    for path in config_paths():
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {
                        "auto_discover": data.get("auto_discover") if isinstance(data.get("auto_discover"), dict) else {},
                        "providers": data.get("providers") if isinstance(data.get("providers"), list) else [],
                        "_source": str(path),
                    }
            except (OSError, ValueError):
                return {"auto_discover": {}, "providers": [], "_source": f"invalid:{path}"}
    return {"auto_discover": {}, "providers": [], "_source": "none"}


def _find_binary(bin_env: Optional[str], candidates: List[str]) -> Optional[str]:
    if bin_env:
        override = os.environ.get(bin_env)
        if override is not None:
            v = override.strip()
            if not v or v.lower() in ("none", "0", "false"):
                return None
            p = Path(v).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
            return shutil.which(v)
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    return None


def _get_help_text(binary: str) -> str:
    if binary in _HELP_CACHE:
        return _HELP_CACHE[binary]
    try:
        proc = subprocess.run(
            [binary, "--help"],
            capture_output=True,
            text=True,
            timeout=2.5,
            stdin=subprocess.DEVNULL,
        )
        text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    except (OSError, subprocess.SubprocessError):
        text = ""
    _HELP_CACHE[binary] = text
    return text


def _is_cursor_agent_binary(binary: str) -> bool:
    name = Path(binary).name.lower()
    if "cursor" in name:
        return True
    help_text = _get_help_text(binary).lower()
    return "cursor" in help_text or ("--output-format" in help_text and "--print" in help_text)


def _normalize_model_entry(item: Any, default_vendor: str = "other") -> Optional[Dict[str, Any]]:
    if isinstance(item, str):
        mid = item.strip()
        if not mid:
            return None
        return {"id": mid, "vendor": default_vendor}
    if isinstance(item, dict):
        mid = str(item.get("id") or item.get("model") or item.get("slug") or "").strip()
        if not mid:
            return None
        out: Dict[str, Any] = {"id": mid}
        for key in ("vendor", "tier", "context_window", "display_name", "effort", "modalities"):
            if item.get(key) is not None:
                out[key] = item[key]
        out.setdefault("vendor", default_vendor)
        return out
    return None


def _qwen_home() -> Path:
    return Path(os.environ.get("QWEN_CONFIG_DIR") or (Path.home() / ".qwen")).expanduser()


def _opencode_config_paths() -> Tuple[Path, Path]:
    cfg_root = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).expanduser()
    data_root = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")).expanduser()
    return cfg_root / "opencode" / "opencode.json", data_root / "opencode" / "auth.json"


def _cursor_home() -> Path:
    return Path(os.environ.get("CURSOR_CONFIG_DIR") or (Path.home() / ".cursor")).expanduser()


def _probe_qwen(spec: Dict[str, Any]) -> Dict[str, Any]:
    binary = _find_binary(spec.get("bin_env"), spec.get("binaries") or ["qwen"])
    if not binary:
        return {"available": False, "source": "qwen_not_installed", "models": []}
    settings_path = _qwen_home() / "settings.json"
    settings: Dict[str, Any] = {}
    if settings_path.is_file():
        try:
            parsed = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(parsed, dict):
                settings = parsed
        except (OSError, ValueError):
            pass
    has_auth = bool(
        os.environ.get("QWEN_API_KEY", "").strip()
        or os.environ.get("DASHSCOPE_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
        or settings.get("selectedAuthType")
        or settings.get("security")
    )
    if not has_auth:
        return {"available": False, "source": "qwen_not_authenticated", "models": [], "binary": binary}

    models: List[Dict[str, Any]] = []
    seen = set()
    cfg_models = spec.get("models")
    if isinstance(cfg_models, list) and cfg_models:
        for item in cfg_models:
            norm = _normalize_model_entry(item, "qwen")
            if norm and norm["id"] not in seen:
                seen.add(norm["id"])
                models.append(norm)
    else:
        cfg_model = settings.get("model")
        if isinstance(cfg_model, dict):
            cfg_model = cfg_model.get("name") or cfg_model.get("id")
        if isinstance(cfg_model, str) and cfg_model.strip():
            seen.add(cfg_model.strip())
            models.append({"id": cfg_model.strip(), "vendor": "qwen"})
        for item in spec.get("default_models") or []:
            norm = _normalize_model_entry(item, "qwen")
            if norm and norm["id"] not in seen:
                seen.add(norm["id"])
                models.append(norm)
    return {
        "available": bool(models),
        "source": "qwen_cli",
        "binary": binary,
        "models": models,
    }


def _probe_opencode(spec: Dict[str, Any]) -> Dict[str, Any]:
    binary = _find_binary(spec.get("bin_env"), spec.get("binaries") or ["opencode"])
    if not binary:
        return {"available": False, "source": "opencode_not_installed", "models": []}

    cfg_path, auth_path = _opencode_config_paths()
    cfg_data: Dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                cfg_data = loaded
        except (OSError, ValueError):
            pass

    auth_has_keys = False
    if auth_path.is_file():
        try:
            auth_doc = json.loads(auth_path.read_text(encoding="utf-8", errors="replace"))
            auth_has_keys = bool(isinstance(auth_doc, dict) and auth_doc)
        except (OSError, ValueError):
            pass

    has_auth = bool(
        auth_has_keys
        or os.environ.get("OPENCODE_API_KEY", "").strip()
        or os.environ.get("OPENROUTER_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
        or os.environ.get("ANTHROPIC_API_KEY", "").strip()
        or cfg_data.get("provider")
        or cfg_data.get("model")
    )
    if not has_auth:
        return {"available": False, "source": "opencode_not_authenticated", "models": [], "binary": binary}

    models: List[Dict[str, Any]] = []
    seen = set()
    for item in spec.get("models") or []:
        norm = _normalize_model_entry(item, "other")
        if norm and norm["id"] not in seen:
            seen.add(norm["id"])
            models.append(norm)

    if not models:
        top_model = cfg_data.get("model")
        if isinstance(top_model, str) and top_model.strip():
            seen.add(top_model.strip())
            models.append({"id": top_model.strip(), "vendor": _vendor_from_slug(top_model.strip())})
        providers_map = cfg_data.get("provider")
        if isinstance(providers_map, dict):
            for prov_name, prov_body in providers_map.items():
                if not isinstance(prov_body, dict):
                    continue
                pm = prov_body.get("models")
                if isinstance(pm, dict):
                    for mid in pm.keys():
                        slug = f"{prov_name}/{mid}" if "/" not in str(mid) else str(mid)
                        if slug not in seen:
                            seen.add(slug)
                            models.append({"id": slug, "vendor": _vendor_from_slug(slug)})

    if not models and spec.get("discover_models", True):
        try:
            proc = subprocess.run(
                [binary, "models"],
                capture_output=True,
                text=True,
                timeout=2.5,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0:
                for line in (proc.stdout or "").splitlines():
                    tok = line.strip().split()[0] if line.strip() else ""
                    if "/" in tok and not tok.startswith("#") and tok not in seen:
                        seen.add(tok)
                        models.append({"id": tok, "vendor": _vendor_from_slug(tok)})
                        if len(models) >= 24:
                            break
        except (OSError, subprocess.SubprocessError):
            pass

    if not models:
        return {"available": False, "source": "opencode_no_models", "models": [], "binary": binary}
    return {"available": True, "source": "opencode_cli", "binary": binary, "models": models}


def _probe_cursor_agent(spec: Dict[str, Any]) -> Dict[str, Any]:
    binary = _find_binary(spec.get("bin_env"), spec.get("binaries") or ["cursor-agent", "agent"])
    if not binary:
        return {"available": False, "source": "cursor_agent_not_installed", "models": []}
    if not _is_cursor_agent_binary(binary):
        return {"available": False, "source": "cursor_agent_not_installed", "models": []}

    chome = _cursor_home()
    has_auth = bool(
        os.environ.get("CURSOR_API_KEY", "").strip()
        or (chome / "cli-config.json").is_file()
        or (chome / "auth.json").is_file()
    )
    if not has_auth:
        try:
            proc = subprocess.run(
                [binary, "status"],
                capture_output=True,
                text=True,
                timeout=2.5,
                stdin=subprocess.DEVNULL,
            )
            out = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
            has_auth = proc.returncode == 0 and "not logged in" not in out and (
                "logged in" in out or "authenticated" in out
            )
        except (OSError, subprocess.SubprocessError):
            has_auth = False

    if not has_auth:
        return {"available": False, "source": "cursor_agent_not_authenticated", "models": [], "binary": binary}

    models: List[Dict[str, Any]] = []
    seen = set()
    src_models = spec.get("models") if isinstance(spec.get("models"), list) and spec.get("models") else spec.get("default_models") or []
    for item in src_models:
        norm = _normalize_model_entry(item, "other")
        if norm and norm["id"] not in seen:
            seen.add(norm["id"])
            models.append(norm)
    return {
        "available": bool(models),
        "source": "cursor_agent_cli",
        "binary": binary,
        "models": models,
    }


def _probe_generic_cli(spec: Dict[str, Any]) -> Dict[str, Any]:
    raw_bin = str(spec.get("binary") or "").strip()
    if not raw_bin and isinstance(spec.get("command"), list) and spec["command"]:
        first = str(spec["command"][0])
        if first != "{binary}":
            raw_bin = first
    binary = _find_binary(spec.get("bin_env"), [raw_bin] if raw_bin else [])
    if not binary:
        return {"available": False, "source": "cli_not_installed", "models": []}
    auth_env = str(spec.get("auth_env") or "").strip()
    if auth_env and not os.environ.get(auth_env, "").strip():
        return {"available": False, "source": "cli_not_authenticated", "models": [], "binary": binary}
    models = []
    seen = set()
    default_vendor = str(spec.get("vendor") or "other")
    for item in spec.get("models") or []:
        norm = _normalize_model_entry(item, default_vendor)
        if norm and norm["id"] not in seen:
            seen.add(norm["id"])
            models.append(norm)
    if not models:
        return {"available": False, "source": "cli_no_models", "models": [], "binary": binary}
    return {"available": True, "source": "custom_cli", "binary": binary, "models": models}


def _probe_openai_compat(spec: Dict[str, Any], *, read_only: bool = False) -> Dict[str, Any]:
    pid = spec["id"]
    base_url = str(spec.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        return {"available": False, "source": "http_missing_base_url", "models": []}
    api_key_env = str(spec.get("api_key_env") or "").strip()
    api_key = os.environ.get(api_key_env, "").strip() if api_key_env else ""
    if api_key_env and not api_key:
        return {"available": False, "source": "http_not_authenticated", "models": []}

    default_vendor = str(spec.get("vendor") or "other")
    models: List[Dict[str, Any]] = []
    seen = set()
    for item in spec.get("models") or []:
        norm = _normalize_model_entry(item, default_vendor)
        if norm and norm["id"] not in seen:
            seen.add(norm["id"])
            models.append(norm)

    if spec.get("discover_models"):
        if provider_cooling(pid):
            return {"available": bool(models), "source": "http_cooling" if not models else "http_configured", "models": models}
        url = f"{base_url}/models"
        headers = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        timeout = float(spec.get("discover_timeout_seconds") or DEFAULT_HTTP_DISCOVER_TIMEOUT)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            rows = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and row.get("id"):
                        mid = str(row["id"]).strip()
                        if mid and mid not in seen:
                            seen.add(mid)
                            models.append({"id": mid, "vendor": default_vendor})
            report_health(pid, True, read_only=read_only)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            report_health(pid, False, f"discover:{type(exc).__name__}", read_only=read_only)
            if not models:
                return {"available": False, "source": "http_unreachable", "models": []}

    if not models:
        return {"available": False, "source": "http_no_models", "models": []}
    return {"available": True, "source": "openai_compat", "models": models}


def _vendor_from_slug(slug: str) -> str:
    low = slug.lower()
    if "/" in low:
        head = low.split("/", 1)[0]
        mapped = {
            "anthropic": "anthropic",
            "openai": "openai",
            "google": "google",
            "deepseek": "deepseek",
            "qwen": "qwen",
            "alibaba": "qwen",
            "dashscope": "qwen",
        }
        if head in mapped:
            return mapped[head]
    for tok, vendor in (
        ("claude", "anthropic"),
        ("sonnet", "anthropic"),
        ("opus", "anthropic"),
        ("haiku", "anthropic"),
        ("gpt-", "openai"),
        ("o3", "openai"),
        ("o4", "openai"),
        ("gemini", "google"),
        ("deepseek", "deepseek"),
        ("qwen", "qwen"),
    ):
        if tok in low:
            return vendor
    return "other"


def resolve_provider_specs() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Merge built-in CLI auto-discover presets with optional user providers.json."""
    if external_providers_disabled():
        return {}, {}
    cfg = load_providers_config()
    auto_flags = cfg.get("auto_discover") or {}
    specs: Dict[str, Dict[str, Any]] = {}
    skipped: Dict[str, str] = {}

    for pid, preset in BUILTIN_CLI_PRESETS.items():
        if auto_flags.get(pid, True) is False:
            skipped[pid] = "disabled_by_config"
            continue
        merged = dict(preset)
        merged["enabled"] = True
        merged["_auto"] = True
        specs[pid] = merged

    for entry in cfg.get("providers") or []:
        if not isinstance(entry, dict):
            continue
        pid = str(entry.get("id") or "").strip().lower()
        if not pid or not CHANNEL_ID_RE.fullmatch(pid) or pid in BUILTIN_RESERVED_CHANNELS:
            continue
        if entry.get("enabled") is False:
            specs.pop(pid, None)
            skipped[pid] = "disabled_by_config"
            continue
        preset_name = str(entry.get("preset") or "").strip().lower()
        base = dict(BUILTIN_CLI_PRESETS.get(preset_name) or BUILTIN_CLI_PRESETS.get(pid) or {})
        merged = {**base, **entry, "id": pid, "enabled": True, "_auto": False}
        merged.setdefault("type", base.get("type") or "cli")
        if merged["type"] == "openai-compat":
            merged.setdefault("capabilities", ["text_only"])
        else:
            merged.setdefault("capabilities", ["agent_tools", "text_only"])
        specs[pid] = merged
        skipped.pop(pid, None)
    return specs, skipped


def discover_external_pools(*, read_only: bool = False) -> Tuple[Dict[str, str], List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Discover all enabled external CLI and openai-compat providers.

    Returns `(pool_statuses, candidate_models, resolved_specs)`.
    Uninstalled auto-discovered presets are omitted from `pool_statuses` unless
    explicitly declared in `providers.json`, keeping summary output clean.
    """
    specs, _ = resolve_provider_specs()
    pool_statuses: Dict[str, str] = {}
    candidates: List[Dict[str, Any]] = []
    active_specs: Dict[str, Dict[str, Any]] = {}

    for pid, spec in specs.items():
        ptype = spec.get("type", "cli")
        preset = str(spec.get("preset") or "").strip().lower()
        if ptype == "openai-compat":
            res = _probe_openai_compat(spec, read_only=read_only)
        elif preset == "qwen-cli":
            res = _probe_qwen(spec)
        elif preset == "opencode-cli":
            res = _probe_opencode(spec)
        elif preset == "cursor-agent-cli":
            res = _probe_cursor_agent(spec)
        else:
            res = _probe_generic_cli(spec)

        source = str(res.get("source") or "unavailable")
        is_auto_missing = bool(spec.get("_auto")) and source.endswith("_not_installed")
        if not is_auto_missing:
            pool_statuses[pid] = source

        if not res.get("available"):
            continue

        resolved = dict(spec)
        if res.get("binary"):
            resolved["_binary"] = res["binary"]
        active_specs[pid] = resolved

        caps = list(spec.get("capabilities") or (["text_only"] if ptype == "openai-compat" else ["agent_tools", "text_only"]))
        cooling = provider_cooling(pid)

        for item in res.get("models") or []:
            mid = item["id"]
            efforts = item.get("effort")
            if isinstance(efforts, str):
                target_efforts = [efforts]
            elif isinstance(efforts, list) and efforts:
                target_efforts = [str(e) for e in efforts]
            else:
                target_efforts = ["medium", "high"]
            for eff in target_efforts:
                cand: Dict[str, Any] = {
                    "id": f"{mid} ({eff})",
                    "raw_slug": mid,
                    "display_name": f"{item.get('display_name') or mid} ({eff})",
                    "base_id": mid.lower(),
                    "effort": eff,
                    "vendor_hint": item.get("vendor") or spec.get("vendor") or spec.get("default_vendor"),
                    "tier_hint": item.get("tier"),
                    "context_window": item.get("context_window"),
                    "modalities": item.get("modalities") or ["text"],
                    "quota_pct": None,
                    "channel": pid,
                    "capabilities": caps,
                    "provider_type": ptype,
                }
                if cooling:
                    cand["cooling"] = True
                candidates.append(cand)

    return pool_statuses, candidates, active_specs


def list_external_channel_ids() -> List[str]:
    specs, _ = resolve_provider_specs()
    return sorted(specs.keys())


def is_external_channel(channel: Optional[str]) -> bool:
    if not channel or channel in BUILTIN_RESERVED_CHANNELS:
        return False
    specs, _ = resolve_provider_specs()
    return channel in specs


def probe_external_channel(channel: str) -> Dict[str, Any]:
    specs, _ = resolve_provider_specs()
    spec = specs.get(channel)
    if not spec:
        return {"available": False, "source": "unknown_provider", "models": []}
    ptype = spec.get("type", "cli")
    preset = str(spec.get("preset") or "").strip().lower()
    if ptype == "openai-compat":
        return _probe_openai_compat(spec, read_only=True)
    if preset == "qwen-cli":
        return _probe_qwen(spec)
    if preset == "opencode-cli":
        return _probe_opencode(spec)
    if preset == "cursor-agent-cli":
        return _probe_cursor_agent(spec)
    return _probe_generic_cli(spec)


def _json_path_get(obj: Any, dotted: Optional[str]) -> Any:
    if not dotted:
        return None
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def _extract_tokens_dict(usage_obj: Any) -> Dict[str, Optional[int]]:
    if not isinstance(usage_obj, dict):
        return {"input_tokens": None, "cache_read_tokens": 0, "output_tokens": None, "total_tokens": None}
    inp = usage_obj.get("input_tokens")
    if inp is None:
        inp = usage_obj.get("prompt_tokens")
    if inp is None:
        inp = usage_obj.get("input")
    out = usage_obj.get("output_tokens")
    if out is None:
        out = usage_obj.get("completion_tokens")
    if out is None:
        out = usage_obj.get("output")
    cache = usage_obj.get("cache_read_tokens") or usage_obj.get("cached_input_tokens") or 0
    if isinstance(usage_obj.get("cache"), dict):
        cache = usage_obj["cache"].get("read") or cache
    total = usage_obj.get("total_tokens")
    if total is None and isinstance(inp, int) and isinstance(out, int):
        total = inp + out
    return {
        "input_tokens": int(inp) if isinstance(inp, (int, float)) else None,
        "cache_read_tokens": int(cache) if isinstance(cache, (int, float)) else 0,
        "output_tokens": int(out) if isinstance(out, (int, float)) else None,
        "total_tokens": int(total) if isinstance(total, (int, float)) else None,
    }


def _parse_json_or_jsonl(raw: str) -> Tuple[Optional[Any], List[Dict[str, Any]]]:
    stripped = raw.strip()
    if not stripped:
        return None, []
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed, [parsed]
        return parsed, []
    except ValueError:
        pass
    events: List[Dict[str, Any]] = []
    for line in stripped.splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
            if isinstance(ev, dict):
                events.append(ev)
        except ValueError:
            continue
    return (events[-1] if events else None), events


def _run_qwen_cli(binary: str, model: str, text: str, timeout: float) -> Dict[str, Any]:
    help_text = _get_help_text(binary)
    supports_json = "--output-format" in help_text or " -o," in help_text
    supports_plan = "--approval-mode" in help_text
    cmd = [binary, "-m", model]
    if supports_plan:
        cmd.extend(["--approval-mode", "plan"])
    if supports_json:
        cmd.extend(["-o", "json"])
    cmd.extend(["-p", ""])

    proc = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").lower()
        if any(k in err for k in ("unauthorized", "401", "api key", "login", "auth")):
            raise PermissionError("qwen-cli authentication failed")
        raise RuntimeError(f"qwen-cli exited with {proc.returncode}")

    stdout = (proc.stdout or "").strip()
    if supports_json:
        doc, events = _parse_json_or_jsonl(stdout)
        if isinstance(doc, dict):
            answer = str(doc.get("response") or doc.get("result") or doc.get("text") or "").strip()
            stats = doc.get("stats") or doc.get("usage") or {}
            tok = _extract_tokens_dict(stats)
            observed = str(doc.get("model") or model)
            if isinstance(stats, dict) and isinstance(stats.get("models"), dict) and stats["models"]:
                first_m = next(iter(stats["models"].keys()))
                observed = str(first_m)
                m_tok = stats["models"][first_m].get("tokens") if isinstance(stats["models"][first_m], dict) else None
                if isinstance(m_tok, dict):
                    tok = _extract_tokens_dict(m_tok)
            if answer:
                return {
                    "actual_model": observed,
                    "answer": answer,
                    "tokens": tok["total_tokens"],
                    "input_tokens": tok["input_tokens"],
                    "cache_read_tokens": tok["cache_read_tokens"],
                    "output_tokens": tok["output_tokens"],
                    "cost": None,
                    "model_observed_mode": "observed" if doc.get("model") else "declared",
                }
        for ev in reversed(events):
            if ev.get("result") or ev.get("response"):
                return {
                    "actual_model": str(ev.get("model") or model),
                    "answer": str(ev.get("result") or ev.get("response")).strip(),
                    "tokens": _extract_tokens_dict(ev.get("usage"))["total_tokens"],
                    "input_tokens": _extract_tokens_dict(ev.get("usage"))["input_tokens"],
                    "cache_read_tokens": _extract_tokens_dict(ev.get("usage"))["cache_read_tokens"],
                    "output_tokens": _extract_tokens_dict(ev.get("usage"))["output_tokens"],
                    "cost": None,
                    "model_observed_mode": "observed" if ev.get("model") else "declared",
                }

    if not stdout:
        raise RuntimeError("qwen-cli returned empty output")
    return {
        "actual_model": model,
        "answer": stdout,
        "tokens": None,
        "input_tokens": None,
        "cache_read_tokens": 0,
        "output_tokens": None,
        "cost": None,
        "model_observed_mode": "declared",
    }


def _run_opencode_cli(binary: str, model: str, text: str, timeout: float) -> Dict[str, Any]:
    cmd = [binary, "run", "--model", model, "--format", "json", text]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").lower()
        if any(k in err for k in ("unauthorized", "401", "api key", "auth", "credential")):
            raise PermissionError("opencode-cli authentication failed")
        raise RuntimeError(f"opencode-cli exited with {proc.returncode}")

    _, events = _parse_json_or_jsonl(proc.stdout or "")
    chunks: List[str] = []
    observed_model = model
    in_tok = out_tok = cache_tok = 0
    has_tok = False
    total_cost: Optional[float] = None
    for ev in events:
        etype = str(ev.get("type") or "").lower()
        part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        if ev.get("model"):
            observed_model = str(ev["model"])
        elif part.get("model"):
            observed_model = str(part["model"])
        if etype in ("text", "message", "assistant"):
            t = part.get("text") or ev.get("text") or ev.get("content")
            if isinstance(t, str) and t:
                chunks.append(t)
        elif etype in ("result", "final"):
            t = ev.get("result") or ev.get("text")
            if isinstance(t, str) and t:
                chunks.append(t)
        tok_src = part.get("tokens") or ev.get("tokens") or ev.get("usage")
        if isinstance(tok_src, dict):
            parsed_tok = _extract_tokens_dict(tok_src)
            if parsed_tok["input_tokens"] is not None or parsed_tok["output_tokens"] is not None:
                has_tok = True
                in_tok += parsed_tok["input_tokens"] or 0
                out_tok += parsed_tok["output_tokens"] or 0
                cache_tok += parsed_tok["cache_read_tokens"] or 0
        cval = part.get("cost") if part.get("cost") is not None else ev.get("cost")
        if isinstance(cval, (int, float)):
            total_cost = (total_cost or 0.0) + float(cval)

    answer = "\n".join(c.strip() for c in chunks if c.strip()).strip()
    if not answer:
        answer = (proc.stdout or "").strip()
    if not answer:
        raise RuntimeError("opencode-cli returned empty output")
    return {
        "actual_model": observed_model,
        "answer": answer,
        "tokens": (in_tok + out_tok) if has_tok else None,
        "input_tokens": in_tok if has_tok else None,
        "cache_read_tokens": cache_tok if has_tok else 0,
        "output_tokens": out_tok if has_tok else None,
        "cost": total_cost,
        "model_observed_mode": "observed" if observed_model else "declared",
    }


def _run_cursor_agent_cli(binary: str, model: str, text: str, spec: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    mode = str(spec.get("mode") or "ask").strip()
    cmd = [binary, "-p", "--output-format", "json", "--model", model]
    if mode:
        cmd.append(f"--mode={mode}")
    cmd.append(text)
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").lower()
        if any(k in err for k in ("unauthorized", "401", "login", "not logged in", "api key")):
            raise PermissionError("cursor-agent-cli authentication failed")
        raise RuntimeError(f"cursor-agent-cli exited with {proc.returncode}")

    doc, events = _parse_json_or_jsonl(proc.stdout or "")
    target = doc if isinstance(doc, dict) else (events[-1] if events else {})
    if isinstance(target, dict) and target.get("is_error"):
        raise RuntimeError(str(target.get("result") or "cursor-agent-cli returned error"))
    answer = str(target.get("result") or target.get("text") or target.get("response") or "").strip()
    if not answer:
        answer = (proc.stdout or "").strip()
    if not answer:
        raise RuntimeError("cursor-agent-cli returned empty output")
    tok = _extract_tokens_dict(target.get("usage"))
    observed = str(target.get("model") or model)
    cost = target.get("total_cost_usd") if isinstance(target.get("total_cost_usd"), (int, float)) else None
    return {
        "actual_model": observed,
        "answer": answer,
        "tokens": tok["total_tokens"],
        "input_tokens": tok["input_tokens"],
        "cache_read_tokens": tok["cache_read_tokens"],
        "output_tokens": tok["output_tokens"],
        "cost": float(cost) if cost is not None else None,
        "model_observed_mode": "observed" if target.get("model") else "declared",
    }


def _run_generic_cli(binary: str, model: str, effort: str, text: str, spec: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    template = spec.get("command")
    if not isinstance(template, list) or not template:
        raise ValueError(f"generic-cli provider {spec['id']} requires non-empty command list")
    use_stdin = bool(spec.get("stdin", True))
    cmd = []
    for part in template:
        s = str(part)
        s = s.replace("{binary}", binary).replace("{model}", model).replace("{effort}", effort)
        if "{prompt}" in s:
            s = s.replace("{prompt}", text)
            use_stdin = False
        cmd.append(s)
    proc = subprocess.run(
        cmd,
        input=text if use_stdin else None,
        stdin=None if use_stdin else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").lower()
        if any(k in err for k in ("unauthorized", "401", "api key", "auth")):
            raise PermissionError(f"{spec['id']} authentication failed")
        raise RuntimeError(f"{spec['id']} exited with {proc.returncode}")

    fmt = str(spec.get("output_format") or "text").lower()
    stdout = (proc.stdout or "").strip()
    if fmt in ("json", "jsonl"):
        doc, events = _parse_json_or_jsonl(stdout)
        target = doc if isinstance(doc, dict) else (events[-1] if events else {})
        ans = _json_path_get(target, spec.get("response_path")) or target.get("result") or target.get("response") or target.get("text")
        obs = _json_path_get(target, spec.get("model_path")) or target.get("model") or model
        tok_raw = _json_path_get(target, spec.get("tokens_path")) or target.get("usage")
        tok = _extract_tokens_dict(tok_raw) if isinstance(tok_raw, dict) else {
            "input_tokens": None,
            "cache_read_tokens": 0,
            "output_tokens": None,
            "total_tokens": int(tok_raw) if isinstance(tok_raw, (int, float)) else None,
        }
        answer = str(ans or "").strip() or stdout
        return {
            "actual_model": str(obs),
            "answer": answer,
            "tokens": tok["total_tokens"],
            "input_tokens": tok["input_tokens"],
            "cache_read_tokens": tok["cache_read_tokens"],
            "output_tokens": tok["output_tokens"],
            "cost": None,
            "model_observed_mode": "observed" if target.get("model") or _json_path_get(target, spec.get("model_path")) else "declared",
        }
    if not stdout:
        raise RuntimeError(f"{spec['id']} returned empty output")
    return {
        "actual_model": model,
        "answer": stdout,
        "tokens": None,
        "input_tokens": None,
        "cache_read_tokens": 0,
        "output_tokens": None,
        "cost": None,
        "model_observed_mode": "declared",
    }


def _run_openai_compat(model: str, text: str, spec: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    base_url = str(spec.get("base_url") or "").strip().rstrip("/")
    api_key_env = str(spec.get("api_key_env") or "").strip()
    api_key = os.environ.get(api_key_env, "").strip() if api_key_env else ""
    if api_key_env and not api_key:
        raise PermissionError(f"Missing env var {api_key_env} for provider {spec['id']}")

    url = f"{base_url}/chat/completions"
    body: Dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": text}],
    }
    if isinstance(spec.get("extra_body"), dict):
        body.update(spec["extra_body"])

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if isinstance(spec.get("headers"), dict):
        for hk, hv in spec["headers"].items():
            headers[str(hk)] = str(hv)

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise PermissionError(f"{spec['id']} HTTP {exc.code}") from exc
        raise RuntimeError(f"{spec['id']} HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{spec['id']} network error: {exc.reason}") from exc

    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices:
        raise RuntimeError(f"{spec['id']} returned no choices")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
    content = msg.get("content") if isinstance(msg, dict) else ""
    if isinstance(content, list):
        content = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    answer = str(content or "").strip()
    if not answer:
        raise RuntimeError(f"{spec['id']} returned empty content")
    tok = _extract_tokens_dict(payload.get("usage"))
    observed = str(payload.get("model") or model)
    return {
        "actual_model": observed,
        "answer": answer,
        "tokens": tok["total_tokens"],
        "input_tokens": tok["input_tokens"],
        "cache_read_tokens": tok["cache_read_tokens"],
        "output_tokens": tok["output_tokens"],
        "cost": None,
        "model_observed_mode": "observed" if payload.get("model") else "declared",
    }


def run_provider(channel: str, model: str, effort: str, text: str) -> Dict[str, Any]:
    """Execute an authorized bounded text call on an external CLI or HTTP provider."""
    if not text.strip() or len(text.encode("utf-8")) > MAX_TEXT:
        raise ValueError("Input text must be non-empty and within MAX_TEXT bytes")
    specs, _ = resolve_provider_specs()
    spec = specs.get(channel)
    if not spec:
        raise ValueError(f"Unknown external provider channel: {channel}")
    timeout = float(spec.get("timeout_seconds") or DEFAULT_EXEC_TIMEOUT)
    ptype = spec.get("type", "cli")
    preset = str(spec.get("preset") or "").strip().lower()

    try:
        if ptype == "openai-compat":
            res = _run_openai_compat(model, text, spec, timeout)
        else:
            probe = probe_external_channel(channel)
            binary = probe.get("binary")
            if not probe.get("available") or not binary:
                raise PermissionError(f"Provider {channel} is not ready ({probe.get('source')})")
            if preset == "qwen-cli":
                res = _run_qwen_cli(binary, model, text, timeout)
            elif preset == "opencode-cli":
                res = _run_opencode_cli(binary, model, text, timeout)
            elif preset == "cursor-agent-cli":
                res = _run_cursor_agent_cli(binary, model, text, spec, timeout)
            else:
                res = _run_generic_cli(binary, model, effort, text, spec, timeout)
        report_health(channel, True)
        return res
    except PermissionError:
        raise
    except Exception as exc:
        report_health(channel, False, type(exc).__name__)
        raise
