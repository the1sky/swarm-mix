"""Local routing metadata only. No prompts, credentials, URLs or raw errors in reports."""
import json
import os
import re
import shutil
import socket
import subprocess
from urllib.parse import urlsplit


def classify_error(value):
    text = str(value).lower()
    if "transport_dispatch_not_replayed" in text or "upstream_reset_replay_refused" in text:
        return "本机转发失败 · 未重放"
    if "insufficient_quota" in text or "usage_limit_reached" in text:
        return "用量额度不足"
    if re.search(r"\b401\b|unauthorized|not logged in|invalid_api_key|token_expired|authentication required", text):
        return "认证失败"
    if "rate_limit_exceeded" in text:
        return "限流错误码 · 需核对来源"
    if re.search(r"\b429\b|too many requests", text):
        return "429 · 来源未确认"
    if re.search(r"websocket|timeout|timed out|econnreset|no route to host|connection reset|dns|tls handshake", text):
        return "网络或连接异常"
    if re.search(r"\b50[234]\b|bad gateway|local provider unavailable", text):
        return "网关或上游异常"
    return "未分类错误"


def route_name(provider, model=""):
    if provider == "swarm_mix":
        return "混合网关 → Antigravity" if model.startswith("swarm/") else "混合网关 → OpenCodex"
    return {"openai": "Codex · OpenAI", "mac_studio_omlx": "Mac Studio · oMLX",
            "claude-cli": "Claude CLI", "agy-cli": "Antigravity CLI",
            "codex-bridge": "Codex CLI"}.get(provider, "其他提供方" if provider else "通道未知")


def settings(path):
    if not path.exists():
        return {}
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    return tomllib.loads(path.read_text(encoding="utf-8"))


def local_port(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and not parsed.username:
            return parsed.port if (parsed.port or 0) >= 1024 else None
    except (ValueError, TypeError, AttributeError):
        pass
    return None


def listening(port):
    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def studio_profile(home, config):
    profile = settings(home / "mac-studio-deepseek.config.toml")
    if profile.get("model_provider") != "mac_studio_omlx" or not profile.get("model"):
        return None
    key = "mac_studio_omlx"
    base = config.get("model_providers", {}).get(key, {})
    override = profile.get("model_providers", {}).get(key, {})
    return local_port(override.get("base_url", base.get("base_url")))


def cli_status(name, args, logged_in):
    binary = os.environ.get("SWARM_MIX_" + name.upper() + "_BIN") or name
    if not shutil.which(binary):
        return "未安装", "warn"
    try:
        result = subprocess.run([binary, *args], stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=4)
        if logged_in(result):
            return "已登录", "good"
        return "未登录" if result.returncode in (0, 1) else "状态未知", "warn"
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return "状态未知", "neutral"


def report(home, probe_auth=False):
    """Only explicit doctor calls run CLI login checks. Never execute a model request."""
    try:
        config = settings(home / "config.toml")
        provider = config.get("model_provider", "openai")
        if not isinstance(provider, str):
            raise ValueError("Invalid provider")
    except (OSError, ImportError, ValueError, TypeError, AttributeError):
        return {"default": "配置不可读", "channels": [], "issue": "检查 TOML 格式与 Python 3.11+ 环境"}
    try:
        port = studio_profile(home, config)
    except (OSError, ValueError, TypeError, AttributeError):
        port = None
    custom = any(config.get(k) for k in ("openai_base_url", "chatgpt_base_url")) or bool(os.getenv("OPENAI_BASE_URL"))
    default = route_name(provider)
    if provider == "openai" and custom:
        default += " · 自定义地址"
    channels = []

    def add(name, dependency, state, tone="neutral"):
        channels.append(dict(name=name, dependency=dependency, state=state, tone=tone))

    def installed(name):
        binary = os.environ.get("SWARM_MIX_" + name.upper() + "_BIN") or name
        return ("已安装", "neutral") if shutil.which(binary) else ("未安装", "warn")

    codex, claude = installed("codex"), installed("claude")
    if probe_auth:
        codex = cli_status("codex", ["login", "status"], lambda r:
                           r.returncode == 0 and "logged in" in (r.stdout + r.stderr).lower()
                           and "not logged in" not in (r.stdout + r.stderr).lower())
        claude = cli_status("claude", ["auth", "status", "--json"], lambda r:
                            r.returncode == 0 and json.loads(r.stdout).get("loggedIn") is True)
    add("Codex CLI", "Codex 登录或 API 凭据", *codex)
    add("Claude", "claude CLI · 独立认证", *claude)
    add("Gemini", "agy CLI · 独立认证", *installed("agy"))
    if port:
        add("Mac Studio", "oMLX · 本机隧道", *(
            ("端口可达", "good") if listening(port) else ("隧道不可达", "warn")))
    else:
        add("Mac Studio", "mac-studio-deepseek 配置", "未配置")
    providers = config.get("model_providers", {})
    gateway = providers.get("swarm_mix", {}) if isinstance(providers, dict) else {}
    gateway_port = local_port(gateway.get("base_url")) if isinstance(gateway, dict) else None
    if gateway_port:
        ready = listening(gateway_port) and listening(17100)
        add("混合兼容", "Swarm Mix 网关 · OpenCodex",
            "端口可达" if ready else "依赖不可达", "neutral" if ready or provider != "swarm_mix" else "warn")
    else:
        add("混合兼容", "可选 · OpenCodex", "未配置")
    return {"default": default, "channels": channels,
            "issue": "默认仍走旧网关，可用 swarm-codex --migrate-native 迁移" if provider == "swarm_mix" else ""}
