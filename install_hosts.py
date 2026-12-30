"""Install managed Swarm Mix copies. Other host configuration and credentials stay untouched."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
SKILL = Path("skills/swarm-mix")
SCRIPTS = SKILL / "scripts"
MODELS = Path("platforms/codex/models")
VERSION = json.loads((ROOT / "plugin.json").read_text())["version"]
BACKUP = HOME / ".local/state/swarm-mix/backups" / (time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid()))
CLI = HOME / ".local/bin"
MANIFESTS = [
    "plugin.json",
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    "sidecars/swarm_board/package.json",
]
PLUGIN = "swarm-mix@swarm-mix-local"


def manifest_check():
    versions = {json.loads((ROOT / name).read_text())["version"] for name in MANIFESTS}
    versions.add(
        json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())["plugins"][0]["version"]
    )
    if versions != {VERSION}:
        raise ValueError("Version drift in plugin manifests")
    for path in (ROOT / MODELS / "index.html", ROOT / SKILL / "SKILL.md"):
        if VERSION not in path.read_text(encoding="utf-8"):
            raise ValueError(f"Version drift in {path.name}")


def codex_config():
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    config = HOME / ".codex/config.toml"
    return tomllib.loads(config.read_text(encoding="utf-8")) if config.exists() else {}


def codex_route():
    """Plugin registration may change plugin keys, never change the user's routing."""
    data = codex_config()
    return {key: data.get(key) for key in ("model", "model_provider", "model_catalog_json",
            "model_providers", "openai_base_url", "chatgpt_base_url", "profile")}


def refresh_local_codex(codex):
    """Only refresh an enabled, already registered local checkout. Never change its grant."""
    config = codex_config()
    market = config.get("marketplaces", {}).get("swarm-mix-local", {})
    if (market.get("source_type") != "local" or market.get("source") != str(ROOT)
            or config.get("plugins", {}).get(PLUGIN, {}).get("enabled") is not True):
        return False
    relative = Path("plugins/cache/swarm-mix-local/swarm-mix") / VERSION
    target = HOME / ".codex" / relative
    if target.resolve() != target or target.is_symlink():
        raise RuntimeError("Unexpected Codex cache symlink")
    if (target / "plugin.json").is_file():
        return True  # Managed files and version are verified by the common install path.
    if target.exists():
        raise RuntimeError("Incomplete Codex cache directory. Preserving existing files.")
    # The full app may wait on unrelated remote marketplaces. Resolve the local
    # package with the host CLI in a temporary home without copying login state.
    with tempfile.TemporaryDirectory(prefix="swarm-plugin-") as tmp:
        env = dict(os.environ, CODEX_HOME=tmp)
        def run(*args):
            return subprocess.run([codex, "plugin", *args], env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, check=True, timeout=45).stdout
        run("marketplace", "add", str(ROOT))
        run("add", PLUGIN, "--json")
        listing = json.loads(run("list", "--marketplace", "swarm-mix-local", "--json"))
        if not any(row.get("pluginId") == PLUGIN and row.get("version") == VERSION
                   and row.get("installed") and row.get("enabled")
                   and row.get("source", {}).get("path") == str(ROOT)
                   for row in listing.get("installed", [])):
            raise RuntimeError("Codex did not validate the expected local release")
        if not all(same(ROOT / f, Path(tmp) / relative / f) for f in files()):
            raise RuntimeError("Staged Codex package differs from checkout")
        if codex_config() != config or target.exists() or target.resolve() != target:
            raise RuntimeError("Codex registry changed while staging. Retry the installation.")
        replace(ROOT, target, package=True)
    return True


def files():
    for name in (
        "LICENSE",
        "README.md",
        "README.zh-CN.md",
        "docs/feedback.md",
        "plugin.json",
        "install.sh",
        "install_hosts.py",
    ):
        yield Path(name)
    for name in ("assets", "skills", "platforms", "rules", "sidecars", ".codex-plugin", ".claude-plugin"):
        for path in (ROOT / name).rglob("*"):
            if (
                path.is_file()
                and not path.is_symlink()
                and not set(path.parts) & {"__pycache__", "node_modules", ".git"}
                and path.suffix not in (".pyc", ".pyo")
                and path.name != ".DS_Store"
            ):
                yield path.relative_to(ROOT)


def same(a, b):
    return b.is_file() and a.read_bytes() == b.read_bytes()


def save(dest):
    if not dest.exists() and not dest.is_symlink():
        return None
    out = BACKUP / dest.relative_to(HOME)
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if out.exists() or out.is_symlink():
        raise RuntimeError("Backup already exists")
    os.replace(dest, out)
    return out


def replace(src, dest, link=False, package=False):
    if dest.resolve() == src.resolve():
        return
    if dest.is_dir() and not dest.is_symlink() and (dest / ".git").exists():
        status = subprocess.check_output(["git", "-C", str(dest), "status", "--porcelain"], text=True)
        if status:
            raise RuntimeError(f"Preserving modified checkout: {dest}")
    if not link and not dest.is_symlink():
        if not src.is_dir() and same(src, dest):
            return
        if package and all(same(ROOT / f, dest / f) for f in files()):
            return
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".swarm-stage-") as tmp:
        stage = Path(tmp) / "new"
        if link:
            stage.symlink_to(src)
        elif package:
            for f in files():
                (stage / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / f, stage / f)
        elif src.is_dir():
            shutil.copytree(src, stage, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"))
        else:
            shutil.copy2(src, stage)
        prev = save(dest)
        try:
            os.replace(stage, dest)
        except OSError:
            if prev:
                os.replace(prev, dest)
            raise


def quiet(args):
    try:
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=75)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def verify(label, target):
    required = [
        f for f in files() if f.parts[0] in ("skills", "platforms", "sidecars") or str(f) in MANIFESTS
    ]
    drift = [str(f) for f in required if not same(ROOT / f, target / f)]
    if drift:
        raise RuntimeError(f"{label} installation differs from source: {drift[:4]}")
    print(
        label,
        VERSION,
        hashlib.sha256((target / SCRIPTS / "model_router.py").read_bytes()).hexdigest()[:12],
        flush=True,
    )


SCRIPTS_FILES = [p.relative_to(ROOT) for p in (ROOT / SCRIPTS).glob("*.py")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--link", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--host", action="append", choices=["agy", "claude", "codex"])
    parser.add_argument(
        "--skip-marketplaces",
        action="store_true",
        help="Install standalone skills without changing registered plugin versions",
    )
    parser.add_argument(
        "--desktop-runtime",
        action="store_true",
        help="Refresh a previously installed user gateway; never activate a new provider",
    )
    args = parser.parse_args()
    manifest_check()
    hosts = args.host or [
        h
        for h, d, cmd in (
            ("agy", ".gemini", "agy"),
            ("claude", ".claude", "claude"),
            ("codex", ".codex", "codex"),
        )
        if (HOME / d).is_dir() or shutil.which(cmd)
    ]
    agy = HOME / ".gemini/config/plugins/swarm-mix"
    route = codex_route() if "codex" in hosts else None
    if not args.check:
        BACKUP.mkdir(mode=0o700, parents=True, exist_ok=False)
        print("Backup:", BACKUP, flush=True)
        for name, src in {
            "swarm-router": SCRIPTS / "model_router.py",
            "swarm-tokens": SCRIPTS / "swarm_tokens.py",
            "swarm-dispatch": SCRIPTS / "swarm_dispatch.py",
            "swarm-models": MODELS / "serve.py",
            "swarm-codex": MODELS / "launcher.py",
        }.items():
            replace(ROOT / src, CLI / name, link=True)
    if "codex" in hosts:
        if not same(ROOT / MODELS / "launcher.py", CLI / "swarm-codex"):
            raise RuntimeError("swarm-codex launcher is stale")
        if route["model_provider"] == "swarm_mix":
            print("Legacy gateway preserved. Optional migration: swarm-codex --migrate-native")
    if "agy" in hosts:
        if not args.check:
            replace(ROOT, agy, args.link, package=True)
        verify("Antigravity", agy)
    for host in ("claude", "codex"):
        if host not in hosts:
            continue
        home = HOME / ("." + host)
        dst = home / SKILL
        if not args.check:
            if not (dst.is_symlink() and dst.resolve() == (agy / SKILL).resolve() and "agy" in hosts):
                replace(ROOT / SKILL, dst, args.link)
            for role in (ROOT / "platforms" / host / "agents").glob("*"):
                target = home / "agents" / role.name
                if not target.exists() and not target.is_symlink():
                    replace(role, target, args.link)
        if not all(
            same(ROOT / f, home / f)
            for f in [*SCRIPTS_FILES, SKILL / "SKILL.md", SKILL / "data/model_priors.json"]
        ):
            raise RuntimeError(f"{host} standalone skill is stale")
        print(host, "standalone skill", VERSION, flush=True)
        if args.skip_marketplaces or not shutil.which(host):
            continue
        if not args.check:
            if host == "claude":
                registry = home / "plugins/known_marketplaces.json"
                known = json.loads(registry.read_text()) if registry.exists() else {}
                if "swarm-mix-local" not in known:
                    if not quiet(["claude", "plugin", "marketplace", "add", str(ROOT)]):
                        raise RuntimeError("Claude local marketplace registration failed")
                if not quiet(["claude", "plugin", "update", PLUGIN, "--scope", "user", "--json"]):
                    if not quiet(["claude", "plugin", "install", PLUGIN, "--scope", "user"]):
                        raise RuntimeError("Claude plugin update failed")
            else:
                app = Path(
                    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
                )
                codex = str(app) if app.exists() else "codex"
                if (
                    not (home / "config.toml").exists()
                    or "[marketplaces.swarm-mix-local]" not in (home / "config.toml").read_text()
                ):
                    if not quiet([codex, "plugin", "marketplace", "add", str(ROOT)]):
                        raise RuntimeError("Codex local marketplace registration failed")
                if not refresh_local_codex(codex) and not quiet([codex, "plugin", "add", PLUGIN, "--json"]):
                    raise RuntimeError("Codex local plugin update failed")
                if codex_route() != route:
                    raise RuntimeError("Codex routing changed during registration. Check concurrent edits.")
        cache = home / "plugins/cache/swarm-mix-local/swarm-mix" / VERSION
        if host == "claude":
            registry = json.loads((home / "plugins/installed_plugins.json").read_text())
            installs = registry["plugins"].get(PLUGIN, [])
            if not any(
                x.get("scope") == "user"
                and x.get("version") == VERSION
                and Path(x["installPath"]).resolve() == cache.resolve()
                for x in installs
            ):
                raise RuntimeError("Claude still points to a different release")
        if not args.check and cache.is_dir() and (cache / "plugin.json").is_file():
            # Plugin managers may reuse the same release directory. Refresh managed
            # package files only, preserving existing files in the installation backup.
            if cache.is_symlink() or cache.resolve() != cache:
                raise RuntimeError("Unexpected plugin cache symlink")
            for file in files():
                if not same(ROOT / file, cache / file):
                    if (cache / file).resolve() != cache / file:
                        raise RuntimeError("Unexpected managed file symlink")
                    replace(ROOT / file, cache / file)
        verify(host + " plugin", cache)
    if args.desktop_runtime:
        dest = HOME / ".codex/providers/swarm-mix/runtime"
        if not (dest / MODELS / "desktop.py").is_file():
            raise RuntimeError("No existing desktop runtime; not activating one")
        if not args.check:
            replace(ROOT, dest, False, package=True)
        verify("desktop disk copy", dest)
        if not args.check:
            print("Restart the user gateway when idle to load the refreshed runtime")
    if route is not None and codex_route() != route:
        raise RuntimeError("Codex routing changed while installing")
    if not args.check:
        print("Host processes may need a plugin reload. No credentials or provider settings changed.")


if __name__ == "__main__":
    try:
        main()
    except (ImportError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Installation incomplete:", exc, file=sys.stderr)
        sys.exit(2)
