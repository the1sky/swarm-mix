#!/usr/bin/env python3
"""Run Codex natively, with explicit, isolated compatibility and external routes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "skills/swarm-mix/scripts"))
from route_health import classify_error, listening, local_port, report, settings, studio_profile  # noqa: E402

HELP = """swarm-codex [Codex arguments]     Use the configured Codex CLI (OpenAI by default)
  --mixed [Codex arguments]       Opt into an isolated OpenCodex + Antigravity gateway
  --mac-studio [Codex arguments]  Use the local mac-studio-deepseek profile
  --text-task TASK ...            Send an authorized text task to Antigravity via stdin
  --doctor                        Read local channel and CLI authentication status
  --diagnose                      Classify an error from stdin without printing its contents
  --migrate-native                Back up and migrate a managed desktop gateway to native
  --version                       Show Swarm Mix version"""


def create_private(path, content):
    with open(path, "x", encoding="utf-8", newline="", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        stream.write(content)


def migrate(home):
    """Only migrate the exact global switch written by the legacy desktop installer."""
    import fcntl
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    path = home / "config.toml"
    if path.is_symlink():
        raise ValueError("Refusing to replace a configuration symlink")
    root = home / "providers/swarm-mix"
    with path.open("r", encoding="utf-8", newline="") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        raw = stream.read()
        cfg = tomllib.loads(raw)
        if cfg.get("model_provider", "openai") == "openai":
            print("Codex already uses openai. No changes.")
            return
        catalog = str(root / "catalog.json")
        provider = 'model_provider = "swarm_mix"\n'
        source = "model_catalog_json = " + json.dumps(catalog) + "\n"
        block = "# >>> swarm-mix desktop (managed)\n[model_providers.swarm_mix]\n"
        endpoint = cfg.get("model_providers", {}).get("swarm_mix", {}).get("base_url")
        if (cfg.get("model_provider") != "swarm_mix" or cfg.get("model_catalog_json") != catalog
                or raw.count(provider) != 1 or raw.count(source) != 1 or raw.count(block) != 1
                or raw.count("# <<< swarm-mix desktop (managed)") != 1 or not local_port(endpoint)
                or root.is_symlink() or not root.is_dir()):
            raise ValueError("Unrecognized provider or managed block. No changes.")
        converted = raw.replace(provider, 'model_provider = "openai"\n', 1).replace(source, "", 1)
        cfg.pop("model_catalog_json")
        cfg["model_provider"] = "openai"
        if tomllib.loads(converted) != cfg:
            raise ValueError("Unrelated configuration change")
        profile = home / "swarm-compat.config.toml"
        if profile.is_symlink() or (profile.exists() and settings(profile) != tomllib.loads(provider + source)):
            raise ValueError("Existing compatibility profile differs. No changes.")
        backup = root / ("config-" + str(time.time_ns()) + ".backup")
        create_private(backup, raw)
        if not profile.exists():
            create_private(profile, provider + source)
        with tempfile.TemporaryDirectory(dir=home) as folder:
            stage = Path(folder) / "config.toml"
            create_private(stage, converted)
            if path.is_symlink() or path.read_bytes() != raw.encode():
                raise RuntimeError("Concurrent configuration change. Refusing to replace it.")
            os.replace(stage, path)
        print("Native default enabled. Saved", backup.name, "· previous route: codex -p swarm-compat")


def main(args):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    option = args[0] if args else ""
    if option in ("-h", "--help"):
        print(HELP)
        return 0
    if option in ("--doctor", "--version", "--migrate-native", "--diagnose"):
        if len(args) != 1:
            raise ValueError("Unexpected arguments")
        if option == "--doctor":
            print(json.dumps(report(home, probe_auth=True), ensure_ascii=False, indent=2))
        elif option == "--version":
            print(json.loads((HERE.parents[2] / "plugin.json").read_text())["version"])
        elif option == "--diagnose":
            print(classify_error(sys.stdin.read(65536)))
        else:
            migrate(home)
        return 0
    if option in ("--mixed", "--text-task"):
        rest = args[1:] if option == "--mixed" else args
        return subprocess.call([sys.executable, "-B", str(HERE / "mixed.py"), *rest])
    from models_data import DESKTOP_CLI
    cli = str(DESKTOP_CLI) if DESKTOP_CLI.is_file() else shutil.which("codex")
    if not cli:
        raise OSError("Codex CLI unavailable")
    if option == "--mac-studio":
        if any(arg in ("--ignore-user-config", "--profile", "-p", "--config", "-c", "--oss")
               or arg.startswith(("--profile=", "--config=", "-p=", "-c=")) for arg in args[1:]):
            raise ValueError("Mac Studio cannot be combined with provider or profile overrides")
        port = studio_profile(home, settings(home / "config.toml"))
        if not port or not listening(port):
            raise OSError("Mac Studio profile or local tunnel unavailable. No fallback.")
        args = ["-p", "mac-studio-deepseek", *args[1:]]
    elif settings(home / "config.toml").get("model_provider") == "swarm_mix":
        raise ValueError("Legacy default detected. Use --migrate-native or explicitly select --mixed.")
    env = os.environ.copy()
    env.pop("SWARM_MIX_SESSION_CATALOG", None)
    return subprocess.call([cli, *args], env=env)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError, ImportError, AttributeError) as exc:
        print("Swarm Mix:", exc, file=sys.stderr)
        sys.exit(2)
