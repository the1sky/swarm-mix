import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "swarm-mix" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import codex_bridge as cb  # noqa: E402


class TestCodexBridgeFastPath(unittest.TestCase):
    def test_load_attached_files_reads_out_of_repo_artifacts_and_marks_missing(self) -> None:
        with tempfile.TemporaryDirectory() as repo_dir, tempfile.TemporaryDirectory() as brain_dir:
            design = Path(brain_dir) / "design_v4.md"
            contracts = Path(brain_dir) / "contracts.json"
            design.write_text("# V4 Design\nDecouple L0 daemon and L1 profile.", encoding="utf-8")
            contracts.write_text('{"version": 4}', encoding="utf-8")
            missing = Path(brain_dir) / "missing.md"

            payload = cb._load_attached_files(
                [str(design), str(contracts), str(missing)],
                Path(repo_dir),
            )
            self.assertIn("# V4 Design", payload)
            self.assertIn('{"version": 4}', payload)
            self.assertIn(f'path="{design.resolve()}"', payload)
            self.assertIn('error="not_found_or_not_a_file"', payload)

    def test_build_cmd_uses_exec_with_stdin_capable_mode_when_files_attached(self) -> None:
        with tempfile.TemporaryDirectory() as repo_dir:
            repo = Path(repo_dir)
            (repo / ".git").mkdir()
            # Without prompt in a git repo, bare review uses `codex exec review --uncommitted`
            bare_cmd = cb._build_cmd(
                bin_path="/usr/local/bin/codex",
                mode="review",
                effort="high",
                sandbox="read-only",
                cwd=repo,
                prompt="",
                model_override="gpt-6.2-astra",
                has_attached_files=False,
            )
            self.assertEqual(bare_cmd[:4], ["/usr/local/bin/codex", "exec", "review", "--uncommitted"])

            # With attached files (e.g. brain/ artifact), must use `codex exec -C ... -s read-only` so stdin is appended
            file_cmd = cb._build_cmd(
                bin_path="/usr/local/bin/codex",
                mode="review",
                effort="high",
                sandbox="read-only",
                cwd=repo,
                prompt="",
                model_override="gpt-6.2-astra",
                has_attached_files=True,
            )
            self.assertEqual(file_cmd[:3], ["/usr/local/bin/codex", "exec", "-C"])
            self.assertIn("read-only", file_cmd)
            self.assertIn("gpt-6.2-astra", file_cmd)
            self.assertIn("<attached_file>", file_cmd[-1])

    def test_main_pipes_attached_file_stdin_across_primary_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as repo_dir, tempfile.TemporaryDirectory() as brain_dir:
            spec = Path(brain_dir) / "spec.md"
            spec.write_text("Spec body for cross-family review", encoding="utf-8")

            calls = []

            def fake_run(cmd, cwd, input, capture_output, text, timeout):
                calls.append({"cmd": cmd, "input": input})
                res = MagicMock()
                if len(calls) == 1:
                    res.returncode = 1
                    res.stdout = ""
                    res.stderr = "429 rate limit exceeded"
                else:
                    res.returncode = 0
                    res.stdout = "\n".join([
                        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "LGTM with 1 lock caveat."}}),
                        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 100, "output_tokens": 60}}),
                    ])
                    res.stderr = ""
                return res

            buf = io.StringIO()
            with patch.object(cb, "probe_codex", return_value={"available": True, "model": "gpt-6.2-sol", "binary": "/usr/local/bin/codex", "reason": "ok"}), \
                 patch.object(cb, "_pick_fast_l2_model", return_value="gpt-6.2-sol"), \
                 patch("subprocess.run", side_effect=fake_run), \
                 redirect_stdout(buf):
                rc = cb.main([
                    "--mode", "review",
                    "--cwd", repo_dir,
                    "--model", "gpt-6.2-astra",
                    "--effort", "high",
                    "--file", str(spec),
                    "Verify lock safety.",
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 2)
            self.assertIn("Spec body for cross-family review", calls[0]["input"])
            self.assertIn("Spec body for cross-family review", calls[1]["input"])
            out = buf.getvalue()
            self.assertIn("[Fallback: gpt-6.2-sol (medium)]", out)
            self.assertIn("LGTM with 1 lock caveat.", out)
            self.assertIn("[CODEX_BRIDGE_USAGE]", out)

    def test_find_codex_bin_prefers_newest_semver_and_series_fallback_skips_inaccessible_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_bin = Path(tmp) / "codex-old"
            new_bin = Path(tmp) / "codex-new"
            old_bin.write_text("#!/bin/sh\necho 'codex-cli 0.157.1'\n", encoding="utf-8")
            new_bin.write_text("#!/bin/sh\necho 'codex-cli 0.171.0-alpha.13.2'\n", encoding="utf-8")
            old_bin.chmod(0o755)
            new_bin.chmod(0o755)
            self.assertEqual(cb._parse_codex_semver(str(old_bin)), (0,157,1))
            self.assertEqual(cb._parse_codex_semver(str(new_bin)), (0,171,0))

            oc_dir = Path(tmp) / ".opencodex"
            oc_dir.mkdir()
            (oc_dir / "codex-runtime.json").write_text(json.dumps({"command": str(new_bin)}), encoding="utf-8")

            with patch.dict("os.environ", {"SWARM_MIX_CODEX_BIN": ""}, clear=False), \
                 patch("shutil.which", return_value=str(old_bin)), \
                 patch("os.path.isfile", side_effect=lambda p: str(p).startswith(tmp + "/")), \
                 patch.object(Path, "home", return_value=Path(tmp)):
                chosen = cb._find_codex_bin()
            self.assertEqual(chosen, str(new_bin))

        with patch.object(cb, "_iter_codex_catalog_slugs", return_value=["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-astra", "gpt-6-luna"]):
            fb = cb._pick_fast_l2_model(exclude="gpt-6.2-astra", exclude_series=True)
            self.assertEqual(fb, "gpt-6-astra")


if __name__ == "__main__":
    unittest.main()
