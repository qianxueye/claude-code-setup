#!/usr/bin/python3
"""Run role-autoregister.py against a temporary state dir and a stub or real stop guard."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HOOKS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
HOOK = os.path.join(HOOKS, "role-autoregister.py")
SID = "11111111-2222-3333-4444-555555555555"
STUB = '''import json, os, sys
D = os.environ["STUB_STATE"]
def register_role(name):
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    p = os.path.join(D, "roles.json")
    doc = json.load(open(p)) if os.path.exists(p) else {}
    doc[name] = {"session": sid, "socket": os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET", "")}
    json.dump(doc, open(p, "w"))
    return "role %s -> session %s" % (name, sid)
if __name__ == "__main__" and sys.argv[1:2] == ["--role"]:
    print(register_role(sys.argv[2]))
'''


class RoleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.guard = os.path.join(self.tmp.name, "guard.py")
        with open(self.guard, "w") as fh:
            fh.write(STUB)
        self.roles = os.path.join(self.tmp.name, "roles.json")

    def run_hook(self, prompt, guard=None, extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ROLE_") and k != "STOP_GUARD_PATH"}
        env.update({"STUB_STATE": self.tmp.name, "STOP_GUARD_PATH": guard or self.guard,
                    "CLAUDE_CODE_SESSION_ID": SID, "CLAUDE_CODE_MESSAGING_SOCKET": "/sock"})
        env.update(extra or {})
        p = subprocess.run([sys.executable, HOOK], input=json.dumps({"prompt": prompt}),
                           capture_output=True, text=True, env=env, timeout=30)
        return p

    def roles_doc(self):
        with open(self.roles) as fh:
            return json.load(fh)

    def test_marker_registers(self):
        p = self.run_hook("hello\n  Lane-Role: lane-a  \nmore")
        self.assertEqual(p.returncode, 0)
        ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(ctx, "registered role lane-a -> session " + SID)
        self.assertEqual(self.roles_doc()["lane-a"], {"session": SID, "socket": "/sock"})

    def test_two_markers(self):
        p = self.run_hook("lane-role: one\nlane-role: two-2")
        self.assertEqual(sorted(self.roles_doc()), ["one", "two-2"])
        self.assertIn("one", p.stdout)
        self.assertIn("two-2", p.stdout)

    def test_no_marker_does_nothing(self):
        p = self.run_hook("just a prompt, lane-role: inline mention")
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertFalse(os.path.exists(self.roles))

    def test_malformed_name_ignored(self):
        p = self.run_hook("lane-role: -bad\nlane-role: Bad_Name\nlane-role: a b")
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertFalse(os.path.exists(self.roles))

    def test_custom_marker(self):
        self.run_hook("my-role: x1", extra={"ROLE_MARKER": "my-role"})
        self.assertIn("x1", self.roles_doc())

    def test_import_failure_exits_zero(self):
        p = self.run_hook("lane-role: lane-a", guard=os.path.join(self.tmp.name, "missing.py"))
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "")
        self.assertIn("role-autoregister", p.stderr)

    def test_broken_guard_exits_zero(self):
        broken = os.path.join(self.tmp.name, "broken.py")
        with open(broken, "w") as fh:
            fh.write("import nonexistent_module_xyz\n" + STUB)
        p = self.run_hook("lane-role: lane-b", guard=broken)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("lane-b", p.stdout)
        self.assertIn("role-autoregister", p.stderr)

    def test_failed_role_does_not_block_later_roles_or_context(self):
        with open(self.guard, "w") as fh:
            fh.write(STUB.replace("    sid = os.environ", "    if name.startswith('bad'):\n        raise RuntimeError('boom')\n    sid = os.environ", 1))
        p = self.run_hook("lane-role: bad-one\nlane-role: good-two")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(sorted(self.roles_doc()), ["good-two"])
        self.assertIn("registered role good-two", json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertIn("bad-one", p.stderr)

    def test_system_exit_in_a_backend_skips_that_role_and_keeps_the_others(self):
        with open(self.guard, "w") as fh:
            fh.write(STUB.replace("    sid = os.environ", "    if name == 'two':\n        sys.exit()\n    sid = os.environ", 1))
        p = self.run_hook("lane-role: one\nlane-role: two")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(sorted(self.roles_doc()), ["one"])
        self.assertIn("registered role one", json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertIn("two", p.stderr)

    def test_relative_guard_path_is_refused(self):
        p = self.run_hook("lane-role: lane-a", guard="guard.py")
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertIn("absolute", p.stderr)
        self.assertFalse(os.path.exists(self.roles))

    def test_tilde_guard_path_is_expanded(self):
        p = self.run_hook("lane-role: lane-a", guard="~/guard.py", extra={"HOME": self.tmp.name})
        self.assertIn("registered role lane-a", p.stdout)


if __name__ == "__main__":
    unittest.main()
