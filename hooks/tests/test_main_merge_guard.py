#!/usr/bin/python3
"""Pipe events into main-merge-guard.py inside temporary git repositories."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "main-merge-guard.py")


def sh(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


def run(command, cwd, env=None):
    e = {k: v for k, v in os.environ.items() if not k.startswith("MAIN_MERGE_GUARD")}
    e.update(env or {})
    event = {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}
    p = subprocess.run([sys.executable, HOOK], input=json.dumps(event), capture_output=True, text=True, env=e, timeout=30)
    return p.returncode, p.stderr


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = self.tmp.name
        sh(self.repo, "init", "-q", "-b", "main")
        sh(self.repo, "config", "user.email", "t@example.com")
        sh(self.repo, "config", "user.name", "t")
        sh(self.repo, "config", "commit.gpgsign", "false")
        self.commit("base.txt", "base")
        sh(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        sh(self.repo, "checkout", "-q", "-b", "feature")
        self.commit("feature.txt", "feature")

    def commit(self, name, text):
        with open(os.path.join(self.repo, name), "w") as fh:
            fh.write(text)
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-q", "-m", text)

    def advance_main(self, name):
        sh(self.repo, "checkout", "-q", "main")
        self.commit(name, name)
        sh(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        sh(self.repo, "checkout", "-q", "feature")

    def merge_main(self):
        self.advance_main("m%d.txt" % len(os.listdir(self.repo)))
        sh(self.repo, "merge", "-q", "--no-edit", "origin/main")

    def test_first_merge_allowed(self):
        self.advance_main("m1.txt")
        self.assertEqual(run("git merge origin/main", self.repo)[0], 0)

    def test_branch_without_base_merge_allowed(self):
        self.assertEqual(run("git pull origin main", self.repo)[0], 0)

    def test_second_merge_blocked(self):
        self.merge_main()
        self.advance_main("m2.txt")
        code, err = run("git merge origin/main", self.repo)
        self.assertEqual(code, 2)
        self.assertIn("already merged origin/main at", err)
        self.assertIn("MAIN_MERGE_GUARD_ALLOW=1", err)
        self.assertEqual(run("git pull origin main", self.repo)[0], 2)
        self.assertEqual(run("git merge --no-edit main", self.repo)[0], 2)

    def test_override_allowed(self):
        self.merge_main()
        self.assertEqual(run("MAIN_MERGE_GUARD_ALLOW=1 git merge origin/main", self.repo)[0], 0)
        self.assertEqual(run("git merge origin/main", self.repo, {"MAIN_MERGE_GUARD_ALLOW": "1"})[0], 0)

    def test_prefix_exempts_only_its_own_segment(self):
        self.merge_main()
        self.assertEqual(run("MAIN_MERGE_GUARD_ALLOW=1 git merge origin/main && git merge origin/main", self.repo)[0], 2)
        self.assertEqual(run("git merge origin/main && MAIN_MERGE_GUARD_ALLOW=1 git merge origin/main", self.repo)[0], 2)

    def test_non_merge_commands_ignored(self):
        self.merge_main()
        for cmd in ('echo "git merge origin/main"', 'git commit -m "git merge origin/main"',
                    "git merge other-branch", "git log origin/main", "git status && echo merge main"):
            self.assertEqual(run(cmd, self.repo)[0], 0, cmd)

    def test_dash_c_detected(self):
        self.merge_main()
        code, _ = run("git -C %s merge origin/main" % self.repo, os.path.dirname(self.repo))
        self.assertEqual(code, 2)

    def test_cd_prefix_and_chain_detected(self):
        self.merge_main()
        self.assertEqual(run("cd %s && git merge origin/main" % self.repo, os.path.dirname(self.repo))[0], 2)

    def test_base_branch_itself_ignored(self):
        self.merge_main()
        sh(self.repo, "checkout", "-q", "main")
        self.assertEqual(run("git merge origin/main", self.repo)[0], 0)

    def test_git_error_allowed(self):
        with tempfile.TemporaryDirectory() as d:
            code, err = run("git merge origin/main", d)
        self.assertEqual(code, 0)
        self.assertIn("allowed", err)

    def test_bases_override(self):
        self.merge_main()
        sh(self.repo, "branch", "trunk", "origin/main")
        sh(self.repo, "update-ref", "refs/remotes/origin/trunk", "origin/main")
        self.assertEqual(run("git merge origin/trunk", self.repo)[0], 0)
        self.assertEqual(run("git merge origin/trunk", self.repo, {"MAIN_MERGE_GUARD_BASES": "trunk"})[0], 2)


if __name__ == "__main__":
    unittest.main()
