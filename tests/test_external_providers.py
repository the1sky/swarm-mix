import contextlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "swarm-mix" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import model_router as mr
import provider_bridge as pb
import swarm_dispatch as sd
import swarm_tokens as st


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class _MockOpenAIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path == "/v1/models":
            if self.headers.get("Authorization") != "Bearer test-secret-token":
                self.send_response(401)
                self.end_headers()
                return
            body = json.dumps({"data": [{"id": "deepseek-reasoner"}, {"id": "deepseek-chat"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path == "/v1/chat/completions":
            if self.headers.get("Authorization") != "Bearer test-secret-token":
                self.send_response(401)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            resp = {
                "id": "chatcmpl-test",
                "model": req.get("model"),
                "choices": [{"message": {"role": "assistant", "content": "HTTP_REVIEW_OK"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
            }
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


class TestExternalProviders(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.agy_dir = self.root / "agy"
        self.codex_dir = self.root / "codex"
        self.claude_dir = self.root / "claude"
        self.qwen_dir = self.root / "qwen"
        self.cursor_dir = self.root / "cursor"
        self.xdg_cfg = self.root / "xdg_cfg"
        self.xdg_data = self.root / "xdg_data"
        for d in (
            self.state_dir,
            self.agy_dir,
            self.codex_dir,
            self.claude_dir,
            self.qwen_dir,
            self.cursor_dir,
            self.xdg_cfg,
            self.xdg_data,
        ):
            d.mkdir(parents=True, exist_ok=True)
        pb._HELP_CACHE.clear()

    def tearDown(self):
        pb._HELP_CACHE.clear()
        self._tmp.cleanup()

    def _base_env(self, **extra: str) -> dict:
        env = {
            "SWARM_MIX_STATE_DIR": str(self.state_dir),
            "ANTIGRAVITY_DATA_DIR": str(self.agy_dir),
            "CODEX_HOME": str(self.codex_dir),
            "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            "QWEN_CONFIG_DIR": str(self.qwen_dir),
            "CURSOR_CONFIG_DIR": str(self.cursor_dir),
            "XDG_CONFIG_HOME": str(self.xdg_cfg),
            "XDG_DATA_HOME": str(self.xdg_data),
            "SWARM_MIX_AGY_BIN": "none",
            "SWARM_MIX_CODEX_BIN": "none",
            "SWARM_MIX_CLAUDE_BIN": "none",
            "SWARM_MIX_QWEN_BIN": "none",
            "SWARM_MIX_OPENCODE_BIN": "none",
            "SWARM_MIX_CURSOR_AGENT_BIN": "none",
            "SWARM_MIX_PROVIDERS": "none",
            "SWARM_MIX_EXTERNAL_PROVIDERS": "1",
            "OPENAI_API_KEY": "",
            "ANTHROPIC_API_KEY": "",
            "CURSOR_API_KEY": "",
            "QWEN_API_KEY": "",
            "DASHSCOPE_API_KEY": "",
            "OPENCODE_API_KEY": "",
            "OPENROUTER_API_KEY": "",
        }
        env.update(extra)
        return env

    def test_example_providers_template_is_valid_and_has_no_gemini_cli(self):
        tpl = REPO_ROOT / "skills" / "swarm-mix" / "data" / "providers.example.json"
        data = json.loads(tpl.read_text(encoding="utf-8"))
        ids = {p["id"] for p in data["providers"]}
        self.assertIn("qwen-cli", ids)
        self.assertIn("opencode-cli", ids)
        self.assertIn("cursor-agent-cli", ids)
        self.assertIn("deepseek-api", ids)
        self.assertNotIn("gemini-cli", ids)
        self.assertNotIn("gemini-cli", pb.BUILTIN_CLI_PRESETS)

    def test_qwen_cli_auto_discovery_legacy_and_json_execution(self):
        (self.qwen_dir / "settings.json").write_text(
            json.dumps({"selectedAuthType": "openai", "model": "qwen3-coder-max"}),
            encoding="utf-8",
        )
        fake_qwen_legacy = _write_exec(
            self.root / "qwen-legacy",
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if '--help' in sys.argv:\n"
            "  print('Qwen Code -p --prompt -m --model')\n"
            "  sys.exit(0)\n"
            "prompt = sys.stdin.read().strip()\n"
            "print('LEGACY_QWEN_OK:' + prompt)\n",
        )
        with patch.dict(os.environ, self._base_env(SWARM_MIX_QWEN_BIN=str(fake_qwen_legacy)), clear=False):
            plan = mr.compute_routing_plan(host="claude")
            self.assertEqual(plan["pools"].get("qwen-cli"), "qwen_cli")
            self.assertEqual(plan["recommendations"]["cross_verify"]["channel"], "qwen-cli")

            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, "stdin", io.StringIO("review diff")), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = sd.main([
                    "--host", "claude", "--task", "cross_verify",
                    "--channel", "qwen-cli", "--effort", "medium", "--run",
                ])
            self.assertEqual(rc, 0)
            self.assertIn("LEGACY_QWEN_OK:review diff", out.getvalue())

        # Modern qwen CLI with -o json & --approval-mode plan
        fake_qwen_json = _write_exec(
            self.root / "qwen-json",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if '--help' in sys.argv:\n"
            "  print('Qwen Code -p -m -o, --output-format --approval-mode')\n"
            "  sys.exit(0)\n"
            "assert '--approval-mode' in sys.argv and 'plan' in sys.argv\n"
            "assert '-o' in sys.argv and 'json' in sys.argv\n"
            "model = sys.argv[sys.argv.index('-m') + 1]\n"
            "print(json.dumps({'model': model, 'response': 'JSON_QWEN_OK', 'usage': {'input_tokens': 88, 'output_tokens': 22}}))\n",
        )
        with patch.dict(os.environ, self._base_env(SWARM_MIX_QWEN_BIN=str(fake_qwen_json)), clear=False):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, "stdin", io.StringIO("audit patch")), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = sd.main([
                    "--host", "agy", "--task", "cross_verify",
                    "--channel", "qwen-cli", "--effort", "medium", "--run",
                ])
            self.assertEqual(rc, 0)
            self.assertIn("JSON_QWEN_OK", out.getvalue())
            self.assertIn("[SWARM_BRIDGE_USAGE]", err.getvalue())
            parsed = st._parse_external_bridge_lines(err.getvalue())
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0][0], "qwen-cli")
            self.assertEqual(parsed[0][3], 88)
            self.assertEqual(parsed[0][5], 22)

    def test_opencode_and_cursor_agent_presets_discovery_and_execution(self):
        oc_cfg = self.xdg_cfg / "opencode"
        oc_cfg.mkdir(parents=True, exist_ok=True)
        (oc_cfg / "opencode.json").write_text(
            json.dumps({"model": "deepseek/deepseek-reasoner"}),
            encoding="utf-8",
        )
        fake_opencode = _write_exec(
            self.root / "opencode",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "assert sys.argv[1] == 'run' and '--format' in sys.argv and 'json' in sys.argv\n"
            "model = sys.argv[sys.argv.index('--model') + 1]\n"
            "print(json.dumps({'type': 'text', 'part': {'text': 'OPENCODE_OK', 'model': model}}))\n"
            "print(json.dumps({'type': 'step_finish', 'part': {'tokens': {'input': 60, 'output': 30, 'cache': {'read': 10}}, 'cost': 0.002}}))\n",
        )
        fake_cursor = _write_exec(
            self.root / "cursor-agent",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if '--help' in sys.argv:\n"
            "  print('Cursor Agent CLI --print --output-format json --model')\n"
            "  sys.exit(0)\n"
            "assert '-p' in sys.argv and '--mode=ask' in sys.argv\n"
            "model = sys.argv[sys.argv.index('--model') + 1]\n"
            "print(json.dumps({'result': 'CURSOR_OK', 'model': model, 'usage': {'input_tokens': 50, 'output_tokens': 25}, 'total_cost_usd': 0.003}))\n",
        )
        with patch.dict(
            os.environ,
            self._base_env(
                SWARM_MIX_OPENCODE_BIN=str(fake_opencode),
                SWARM_MIX_CURSOR_AGENT_BIN=str(fake_cursor),
                CURSOR_API_KEY="cursor-test-key",
            ),
            clear=False,
        ):
            plan = mr.compute_routing_plan(host="agy")
            self.assertEqual(plan["pools"].get("opencode-cli"), "opencode_cli")
            self.assertEqual(plan["pools"].get("cursor-agent-cli"), "cursor_agent_cli")

            out1, err1 = io.StringIO(), io.StringIO()
            with patch.object(sys, "stdin", io.StringIO("check oc")), \
                 contextlib.redirect_stdout(out1), contextlib.redirect_stderr(err1):
                rc1 = sd.main(["--host", "agy", "--task", "cross_verify", "--channel", "opencode-cli", "--run"])
            self.assertEqual(rc1, 0)
            self.assertIn("OPENCODE_OK", out1.getvalue())
            self.assertIn("[SWARM_BRIDGE_USAGE]", err1.getvalue())

            out2, err2 = io.StringIO(), io.StringIO()
            with patch.object(sys, "stdin", io.StringIO("check cursor")), \
                 contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                rc2 = sd.main(["--host", "agy", "--task", "cross_verify", "--channel", "cursor-agent-cli", "--run"])
            self.assertEqual(rc2, 0)
            self.assertIn("CURSOR_OK", out2.getvalue())

    def test_openai_compat_provider_config_text_only_guard_and_execution(self):
        server = HTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg_path = self.root / "providers.json"
            cfg_path.write_text(
                json.dumps({
                    "auto_discover": {"qwen-cli": False, "opencode-cli": False, "cursor-agent-cli": False},
                    "providers": [
                        {
                            "id": "deepseek-api",
                            "type": "openai-compat",
                            "enabled": True,
                            "base_url": f"http://127.0.0.1:{port}/v1",
                            "api_key_env": "TEST_DEEPSEEK_KEY",
                            "vendor": "deepseek",
                            "discover_models": True,
                        }
                    ],
                }),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                self._base_env(
                    SWARM_MIX_PROVIDERS=str(cfg_path),
                    TEST_DEEPSEEK_KEY="test-secret-token",
                ),
                clear=False,
            ):
                plan = mr.compute_routing_plan(host="claude")
                self.assertEqual(plan["pools"].get("deepseek-api"), "openai_compat")
                # text_only HTTP provider must NOT enter native agent-tools tasks like architecture
                arch_channels = {r["channel"] for r in plan["rankings"]["architecture"]}
                self.assertNotIn("deepseek-api", arch_channels)
                # but IS eligible for cross_verify
                cv_channels = {r["channel"] for r in plan["rankings"]["cross_verify"]}
                self.assertIn("deepseek-api", cv_channels)

                out, err = io.StringIO(), io.StringIO()
                with patch.object(sys, "stdin", io.StringIO("verify diff")), \
                     contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = sd.main([
                        "--host", "claude", "--task", "cross_verify",
                        "--channel", "deepseek-api", "--effort", "medium", "--run",
                    ])
                self.assertEqual(rc, 0)
                self.assertIn("HTTP_REVIEW_OK", out.getvalue())
                parsed = st._parse_external_bridge_lines(err.getvalue())
                self.assertEqual(parsed, [("deepseek-api", "deepseek-reasoner", 1, 120, 0, 45)])
        finally:
            server.shutdown()
            server.server_close()

    def test_providers_json_can_disable_auto_discovered_cli_and_run_generic_cli(self):
        (self.qwen_dir / "settings.json").write_text(json.dumps({"selectedAuthType": "openai"}), encoding="utf-8")
        fake_qwen = _write_exec(self.root / "qwen-bin", "#!/bin/sh\necho ok\n")
        fake_generic = _write_exec(
            self.root / "custom-cli",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "text = sys.stdin.read().strip()\n"
            "print(json.dumps({'model': 'custom-m1', 'result': 'GENERIC:' + text, 'usage': {'input_tokens': 11, 'output_tokens': 7}}))\n",
        )
        cfg_path = self.root / "providers.json"
        cfg_path.write_text(
            json.dumps({
                "auto_discover": {"qwen-cli": False},
                "providers": [
                    {
                        "id": "my-cli",
                        "type": "cli",
                        "preset": "generic-cli",
                        "enabled": True,
                        "binary": str(fake_generic),
                        "command": ["{binary}", "--model", "{model}"],
                        "stdin": True,
                        "output_format": "json",
                        "models": [{"id": "custom-m1", "vendor": "other", "tier": "l2"}],
                    }
                ],
            }),
            encoding="utf-8",
        )
        with patch.dict(
            os.environ,
            self._base_env(
                SWARM_MIX_QWEN_BIN=str(fake_qwen),
                SWARM_MIX_PROVIDERS=str(cfg_path),
            ),
            clear=False,
        ):
            plan = mr.compute_routing_plan(host="agy")
            self.assertNotIn("qwen-cli", plan["pools"])
            self.assertEqual(plan["pools"].get("my-cli"), "custom_cli")
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sys, "stdin", io.StringIO("hello")), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = sd.main([
                    "--host", "agy", "--task", "backend_refactor",
                    "--channel", "my-cli", "--effort", "medium", "--run",
                ])
            self.assertEqual(rc, 0)
            self.assertIn("GENERIC:hello", out.getvalue())


if __name__ == "__main__":
    unittest.main()
