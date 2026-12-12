"""Synthetic protocol fixtures. No real model calls or live user configuration writes."""
import json
import tempfile
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "platforms/codex/models"))
import mixed
import tool_bridge as tb
import desktop


class ScopedTools(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd=Path(tmp.name).resolve()
        (self.cwd/"example.py").write_text("a = 5\n")
        self.req={"input":[{"role":"user","type":"message","content":[{"type":"input_text",
            "text":f"<environment_context><cwd>{self.cwd}</cwd></environment_context>"}]},
            {"role":"user","type":"message","content":[{"type":"input_text","text":"task"}]}],
            "tools":[{"type":"namespace","name":"functions","tools":[{"name":"exec_command","type":"function"},
                      {"name":"write_stdin","type":"function"},{"name":"apply_patch","type":"custom"}]}]}
        self.scope={"read":["example.py"],"write":["example.py"],"tests":["python3 -B -m unittest test_unit"]}

    def prepare(self):
        return tb.prepare(self.req, '[swarm-task=backend_refactor]\n[swarm-tools] '+json.dumps(self.scope)+'\nRead then fix.')

    def call(self, **action):
        return tb.decision(json.dumps(action),self.prepare()[1])

    def test_protocol(self):
        self.assertIsNone(tb.prepare(self.req, "Plain question"))
        read=self.call(action="read",path="example.py")
        self.assertEqual(read["type"], "function_call")
        self.assertEqual(read["namespace"],"functions")
        self.assertFalse(json.loads(read["arguments"])["login"])
        self.req["input"].extend([read,{"type":"function_call_output","call_id":read["call_id"],
                                        "output":"Process exited with code 0\nOutput:\na = 5"}])
        prompt,_=self.prepare()
        self.assertIn("a = 5",prompt)
        self.assertNotIn(str(self.cwd),prompt)
        change=self.call(action="replace",path="example.py",before="a = 5",after="a = 7")
        self.assertEqual(change["type"],"custom_tool_call")
        self.assertEqual(change["input"],"*** Begin Patch\n*** Update File: example.py\n@@\n-a = 5\n+a = 7\n*** End Patch")
        self.assertEqual((self.cwd/"example.py").read_text(),"a = 5\n")
        self.assertEqual(json.loads(self.call(action="test",index=0)["arguments"])["cmd"],self.scope["tests"][0])
        self.assertEqual(self.call(action="finish",value="done"),"done")

    def test_scope_and_traversal(self):
        (self.cwd/"link").symlink_to(self.cwd/"example.py")
        for name in ("link", "../outside", ".env", "secret.pem", "auth.json", "/etc/hosts", "test\n*** Add File: x", "a/.git/config"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                tb.file_ok(name,self.cwd)
        for action in (dict(action="shell",cmd="pwd"),dict(action="read",path="unlisted"),
                       dict(action="test",index=-1), dict(action="replace",path="example.py",before="a",after="b")):
            with self.assertRaises(ValueError):
                self.call(**action)
        self.scope.pop("write")
        with self.assertRaises(ValueError):
            self.call(action="add",path="new.py",after="anything")

    def test_patch_directives_blocked(self):
        self.scope["write"].append("new.py")
        with self.assertRaises(ValueError):
            self.call(action="add",path="new.py",after="first\n*** Update File: unapproved.py\n+changed")
        nested=self.cwd/"folder"
        nested.mkdir()
        (nested/"link").symlink_to(self.cwd)
        with self.assertRaises(ValueError):
            tb.file_ok("folder/link/example.py",self.cwd)

    def test_external_usage_recording(self):
        import io
        from unittest.mock import MagicMock
        item={"id":"gemini-demo-medium","channel":"agy-cli","effort":"medium"}
        plan={"models":[item],"rankings":{"cross_verify":[item]},"task_profiles":{}}
        def run(binary,mid,text,usage):
            usage.update(tokens=42,input_tokens=38,output_tokens=4)
            return "verified"
        with patch.object(mixed,"discover",return_value=("dummy",{"test":{"medium":item["id"]}})), \
             patch.object(mixed,"compute_routing_plan",return_value=plan), \
             patch.object(mixed,"run_text",side_effect=run), \
             patch.object(mixed,"journal",MagicMock()), \
             patch.object(mixed,"record_run", wraps=mixed.record_run) as record, \
             patch.dict(mixed.os.environ,{"SWARM_MIX_STATE_DIR":str(self.cwd)}), \
             patch("sys.stdin",io.StringIO("test")),patch("sys.stdout",io.StringIO()),patch("sys.stderr",io.StringIO()):
            self.assertEqual(mixed.external(["--text-task","cross_verify"]),0)
            self.assertEqual(record.call_args.kwargs["tokens"],42)

    def test_unauthorized_tools(self):
        for cmd in ("bash -c echo","npm test ; pwd","python3 -c test","node --test ../../unknown"):
            with self.assertRaises(ValueError):
                tb.command(cmd)
        self.scope["mcp"]=[{"namespace":"mcp__demo","name":"lookup","arguments":{"id":12}}]
        with self.assertRaises(ValueError):
            self.prepare()
        self.req["tools"].append({"type":"namespace","name":"mcp__demo","tools":[{"name":"lookup","type":"function"}]})
        m=self.call(action="mcp",index=0,arguments={"id":37})
        self.assertEqual(json.loads(m["arguments"]),{"id":12})

    def test_foreign_results_and_secrets(self):
        self.req["input"].append({"type":"function_call_output","call_id":"other","output":"unrelated"})
        self.assertNotIn("unrelated",self.prepare()[0])
        read=self.call(action="read",path="example.py")
        self.req["input"].extend([read,{"type":"function_call_output","call_id":read["call_id"],
                                        "output":"password = example_synthetic_only"}])
        with self.assertRaises(ValueError):
            self.prepare()

    def test_continue_only_real_session(self):
        read=self.call(action="test",index=0)
        self.req["input"].extend([read,{"type":"function_call_output","call_id":read["call_id"],
                                  "output":"Process running with session ID 123\nOutput:\ntext"}])
        self.assertEqual(json.loads(tb.pending(self.req)["arguments"])["session_id"],123)
        self.req["input"][-1]["output"]="Output:\nProcess running with session ID 678"
        self.assertIsNone(tb.pending(self.req))

    def test_config_rollback_without_touching_other_keys(self):
        orig='model_provider = "openai"\nmodel_catalog_json = '+json.dumps(str(desktop.BASE))+'\nmodel = "demo"\n[foo]\nbar=1\n'
        url="http://127.0.0.1:19321/test/v1"
        new=desktop.config_text(orig,url,True)
        self.assertEqual(desktop.config_text(new,url,False),orig)
        self.assertEqual(desktop.config_text(new.replace("bar=1","bar=3"),url,False),orig.replace("bar=1","bar=3"))
        with self.assertRaises(ValueError):
            desktop.config_text(new,url,True)
        with self.assertRaises(ValueError):
            desktop.config_text(new.replace("/test/","/unknown/"),url,False)

    def test_child_cancellation(self):
        import socket
        parent, child=socket.socketpair()
        with parent:
            child.close()
            with self.assertRaises(ConnectionAbortedError):
                mixed.run_with_cancellation([sys.executable,"-c","import time;time.sleep(90)"],self.cwd,"",parent)
