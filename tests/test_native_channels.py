"""Offline integration checks for host routing, migration, diagnostics and upgrades."""
# ruff: noqa: E402
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "platforms/codex/models"))
sys.path.insert(0, str(ROOT))
import install_hosts
import launcher
import models_data
import model_router
import desktop
import route_health


class NativeChannels(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / ".codex"
        self.home.mkdir()
        self.cfg = self.home / "config.toml"
        self.cfg.write_text('model_provider = "openai"\nmodel = "gpt-test"\n')
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home), SWARM_MIX_SESSION_CATALOG="",
                                     OPENAI_BASE_URL="", SWARM_MIX_STATE_DIR=str(self.home / "state")))

    def legacy(self):
        root = self.home / "providers/swarm-mix"
        root.mkdir(parents=True)
        before = ('model_provider = "openai"\nmodel_catalog_json = ' + json.dumps(str(desktop.BASE))
                  + '\nmodel = "gpt-test"\n[plugins.sample]\nenabled = true\n')
        with patch.object(desktop, "CATALOG", root / "catalog.json"):
            body = desktop.config_text(before, "http://127.0.0.1:58000/private/v1", True)
        self.cfg.write_text(body)
        return body

    def test_default_touches_no_gateway_and_preserves_exit(self):
        with patch.object(subprocess, "call", return_value=17) as call, \
                patch.dict(os.environ, SWARM_MIX_SESSION_CATALOG="do-not-inherit"), \
                patch.object(desktop.mixed, "check_upstream", side_effect=AssertionError):
            self.assertEqual(launcher.main(["exec", "test"]), 17)
            self.assertEqual(call.call_args.args[0][1:], ["exec", "test"])
            self.assertNotIn("SWARM_MIX_SESSION_CATALOG", call.call_args.kwargs["env"])
            launcher.main(["--mixed", "exec", "test"])
            self.assertTrue(call.call_args.args[0][2].endswith("mixed.py"))
            self.assertEqual(call.call_args.args[0][3:], ["exec", "test"])
            launcher.main(["--text-task", "frontend_ui"])
            self.assertEqual(call.call_args.args[0][3:], ["--text-task", "frontend_ui"])

    def test_migration_is_opt_in_private_and_idempotent(self):
        old = self.legacy()
        with self.assertRaises(ValueError):
            launcher.main([])
        with contextlib.redirect_stdout(io.StringIO()):
            launcher.migrate(self.home)
            launcher.migrate(self.home)
        backup, = (self.home / "providers/swarm-mix").glob("*.backup")
        self.assertEqual(backup.read_text(), old)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        new = tomllib.loads(self.cfg.read_text())
        self.assertEqual(new["model_provider"], "openai")
        self.assertNotIn("model_catalog_json", new)
        compat = route_health.settings(self.home / "swarm-compat.config.toml")
        self.assertEqual(new | compat, tomllib.loads(old))

    def test_user_conflicts_are_preserved(self):
        old = self.legacy()
        custom = self.home / "swarm-compat.config.toml"
        custom.write_text('model = "my-model"\n')
        with self.assertRaises(ValueError):
            launcher.migrate(self.home)
        self.assertEqual(self.cfg.read_text(), old)
        self.assertEqual(custom.read_text(), 'model = "my-model"\n')
        self.cfg.write_text('model_provider = "custom"\n')
        with self.assertRaises(ValueError):
            launcher.migrate(self.home)
        self.assertEqual(self.cfg.read_text(), 'model_provider = "custom"\n')

    def test_legacy_activation_requires_explicit_choice(self):
        with patch.object(sys, "argv", ["desktop.py", "activate"]), \
                patch.object(desktop, "swap") as swap, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                desktop.main()
            swap.assert_not_called()

    def test_default_migration_leaves_a_native_catalog_alone(self):
        before = 'model_provider = "openai"\nmodel_catalog_json = "/user/active.json"\n'
        self.cfg.write_text(before)
        with contextlib.redirect_stdout(io.StringIO()):
            launcher.migrate(self.home)
        self.assertEqual(self.cfg.read_text(), before)
        self.assertFalse((self.home / "swarm-compat.config.toml").exists())

    def test_isolation_and_mixed_opt_in(self):
        legacy = self.home / "native-router-models.json"
        legacy.write_text(json.dumps({"models": [{"slug": "gpt-retired"}, {"slug": "swarm/demo"}]}))
        def models():
            return {x["raw_slug"] for x in model_router.discover_codex_pool(True)["models"]}
        self.assertEqual(models(), {"gpt-test"})
        (self.home / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-live"}, {"slug": "swarm/demo"}, {"slug": "mac-studio/test"}]}))
        self.assertEqual(models(), {"gpt-live"})
        with patch.dict(os.environ, SWARM_MIX_SESSION_CATALOG=str(legacy)):
            self.assertEqual(models(), {"gpt-retired", "swarm/demo"})

    def test_studio_is_separate_and_never_falls_back(self):
        profile = self.home / "mac-studio-deepseek.config.toml"
        profile.write_text('model_provider="mac_studio_omlx"\nmodel="DeepSeek"\n'
                           '[model_providers.mac_studio_omlx]\nbase_url="http://127.0.0.1:18180/v1"\n')
        with patch.object(subprocess, "call", return_value=0) as call, patch.object(launcher, "listening") as up:
            with self.assertRaises(ValueError):
                launcher.main(["--mac-studio", "-p", "swarm-compat"])
            up.return_value = False
            with self.assertRaises(OSError):
                launcher.main(["--mac-studio"])
            call.assert_not_called()
            up.return_value = True
            launcher.main(["--mac-studio", "exec", "hello"])
            self.assertEqual(call.call_args.args[0][1:], ["-p", "mac-studio-deepseek", "exec", "hello"])
        self.assertIsNone(route_health.local_port("http://example.com:18180"))

    def test_diagnostics_do_not_expose_prompts_or_private_routes(self):
        self.legacy()
        with patch.object(route_health, "listening", return_value=False), patch.object(subprocess, "run") as run:
            report = route_health.report(self.home)
            run.assert_not_called()
        self.assertNotIn("private", json.dumps(report))
        self.assertIn("OpenCodex", report["default"])
        for message, hint in [("HTTP 429", "未确认"), ("401 unauthorized", "认证"),
                              ("429 transport_dispatch_not_replayed", "本机转发"),
                              ("WebSocket timed out", "网络"), ("503", "网关"),
                              ("usage_limit_reached", "额度")]:
            self.assertIn(hint, route_health.classify_error(message))

    def test_panel_records_actual_provider_and_last_error(self):
        folder = self.home / "sessions/2026/12/30"
        folder.mkdir(parents=True)
        run = folder / "rollout-test.jsonl"
        events = [("session_meta", {"id":"root", "model_provider":"swarm_mix"}),
                  ("turn_context", {"model":"gpt-test"}),
                  ("event_msg", {"type":"error", "message":"429 transport_dispatch_not_replayed secret"})]
        run.write_text("".join(json.dumps(dict(type=t,payload=p))+"\n" for t,p in events))
        data = models_data.read_runs(self.home / "sessions", "root")
        self.assertIn("OpenCodex", data["runs"][0]["channel"])
        self.assertIn("本机转发", data["runs"][0]["failure"])
        self.assertNotIn("secret", json.dumps(data))

    def test_clean_install_and_check_preserve_config(self):
        before = self.legacy()
        env = dict(os.environ, HOME=str(self.home.parent))
        cmd = [sys.executable, "-B", str(ROOT / "install_hosts.py"), "--host", "codex", "--skip-marketplaces"]
        for args in ([], ["--check"]):
            result = subprocess.run(cmd + args, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(before, self.cfg.read_text())
        cli = self.home.parent / ".local/bin/swarm-codex"
        self.assertEqual(subprocess.check_output([cli, "--version"], text=True).strip(),
                         json.loads((ROOT / "plugin.json").read_text())["version"])

    def test_registered_upgrade_is_local_and_checks_host_result(self):
        i = install_hosts
        self.cfg.write_text('[marketplaces.swarm-mix-local]\nsource_type="local"\nsource='
                            + json.dumps(str(ROOT)) + '\n[plugins."swarm-mix@swarm-mix-local"]\nenabled=true\n')
        relative = Path("plugins/cache/swarm-mix-local/swarm-mix") / i.VERSION
        target = self.home / relative
        original = self.cfg.read_bytes()
        with patch.object(i, "HOME", self.home.parent), patch.object(i.subprocess, "run") as run:
            run.return_value.stdout = '{"installed":[]}'
            with self.assertRaises(RuntimeError):
                i.refresh_local_codex("codex")
            self.assertFalse(target.exists())
            def host(cmd, **kwargs):
                tmp = Path(kwargs["env"]["CODEX_HOME"])
                self.assertNotEqual(tmp, self.home)
                if cmd[2] == "add":
                    i.replace(ROOT, tmp / relative, package=True)
                row = dict(pluginId=i.PLUGIN, version=i.VERSION, installed=True,
                           enabled=True, source={"path": str(ROOT)})
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"installed":[row]}))
            run.side_effect = host
            self.assertTrue(i.refresh_local_codex("codex"))
            self.assertEqual(original, self.cfg.read_bytes())
            self.assertTrue((target / "plugin.json").is_file())
            run.reset_mock()
            self.assertTrue(i.refresh_local_codex("codex"))
            self.cfg.write_bytes(original.replace(b"enabled=true", b"enabled=false"))
            self.assertFalse(i.refresh_local_codex("codex"))
            run.assert_not_called()
