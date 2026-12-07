#!/usr/bin/python3
"""Tests for the direct PR-creation gate in block-gh-body-path.py."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

GH_HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "block-gh-body-path.py")


def run_hook(hook, cmd, cwd, env=None):
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run([sys.executable, hook], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd}),
                       capture_output=True, text=True, env=e, timeout=60)
    return p.returncode, p.stderr


class PrCreateGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="prgate-")
        cfg = cls.tmp + "/gate.json"
        with open(cfg, "w") as f:
            json.dump({"pr_open_repos": ["Your-Org/gated-repo"], "pr_open_ruling": "rul-test"}, f)
        cls.env = {"PR_OPENING_CONFIG": cfg}
        cls.lookalike = cls.tmp + "/lookalike"
        subprocess.run(["git", "init", "-q", cls.lookalike], check=True)
        subprocess.run(["git", "-C", cls.lookalike, "remote", "add", "origin", "git@github.com:your-org/gated-repo-fork.git"], check=True)
        cls.clone = cls.tmp + "/clone"
        subprocess.run(["git", "init", "-q", cls.clone], check=True)
        subprocess.run(["git", "-C", cls.clone, "remote", "add", "origin", "git@github.com:your-org/gated-repo.git"], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def refused(self, cmd, cwd="/tmp"):
        rc, err = run_hook(GH_HOOK, cmd, cwd, self.env)
        if rc == 2:
            self.assertIn("collect-to-pr.py --new", err)
        return rc == 2

    def test_direct_pr_create_refused_whatever_the_body(self):
        for cmd in ("gh pr create --repo Your-Org/gated-repo --title 修复 --body '中文正文'",
                    "gh pr create -R your-org/gated-repo --title 修复 --body 'x 中文\nQueue: 5'"):
            self.assertTrue(self.refused(cmd), cmd)

    def test_api_post_to_pulls_refused(self):
        for cmd in ("gh api -X POST repos/your-org/gated-repo/pulls -f title=中文 -f head=a -f base=main",
                    "gh api --method post /repos/your-org/gated-repo/pulls --input body.json",
                    "gh api repos/your-org/gated-repo/pulls -f title=中文 -f head=a"):
            self.assertTrue(self.refused(cmd), cmd)

    def test_api_reads_and_other_pull_endpoints_allowed(self):
        for cmd in ("gh api repos/your-org/gated-repo/pulls --paginate",
                    "gh api -X GET repos/your-org/gated-repo/pulls -f state=open",
                    "gh api repos/your-org/gated-repo/pulls/12/comments -f body=中文回复",
                    "gh api -X POST repos/your-org/gated-repo/issues -f title=中文"):
            self.assertFalse(self.refused(cmd), cmd)

    def test_clone_cwd_and_cd_route_gated(self):
        cmd = "gh pr create --title 修复 --body '中文正文'"
        self.assertTrue(self.refused(cmd, self.clone))
        self.assertTrue(self.refused('cd "%s" && %s' % (self.clone, cmd)))
        self.assertTrue(self.refused("gh api repos/{owner}/{repo}/pulls -X POST -f title=中文", self.clone))
        self.assertFalse(self.refused("gh api repos/someone/else/pulls -X POST -f title=中文", self.clone))
        self.assertFalse(self.refused(cmd, "/tmp"))

    def test_new_alias_and_flag_before_subcommand_gated(self):
        self.assertTrue(self.refused("gh pr new -R your-org/gated-repo --title 修复 --body 中文"))
        self.assertTrue(self.refused("gh pr -R your-org/gated-repo create --title 修复 --body 中文"))

    def test_other_repo_not_gated(self):
        self.assertFalse(self.refused("gh pr create -R someone/else --title t --body 'x 中文'"))
        self.assertFalse(self.refused("gh api -X POST repos/someone/else/pulls -f title=中文"))

    def test_no_config_gates_nothing(self):
        rc, _ = run_hook(GH_HOOK, "gh pr create -R your-org/gated-repo --title 修复 --body 中文", "/tmp", {"PR_OPENING_CONFIG": self.tmp + "/none.json"})
        self.assertEqual(rc, 0)

    def test_gh_repo_env_names_the_target(self):
        gated = "GH_REPO=your-org/gated-repo gh pr create --title 修复 --body 中文"
        self.assertTrue(self.refused(gated))
        self.assertTrue(self.refused("export GH_REPO=your-org/gated-repo; gh pr create --title 修复 --body 中文"))
        self.assertFalse(self.refused("GH_REPO=someone/else gh pr create --title 修复 --body 中文", self.clone))
        self.assertFalse(self.refused("GH_REPO=your-org/gated-repo gh pr create -R someone/else --title 修复 --body 中文"))

    def test_named_ungated_repo_not_blocked_by_gated_clone(self):
        self.assertFalse(self.refused("gh pr create -R someone/else --title 修复 --body 中文", self.clone))

    def test_similarly_named_clone_is_not_gated(self):
        self.assertFalse(self.refused("gh pr create --title 修复 --body 中文", self.lookalike))
        self.assertFalse(self.refused("gh pr create -R your-org/gated-repo-fork --title 修复 --body 中文"))

    def test_api_method_is_read_per_command(self):
        cmd = "gh api -X GET repos/someone/else/pulls && gh api repos/your-org/gated-repo/pulls -f title=中文 -f head=a"
        self.assertTrue(self.refused(cmd))
        self.assertTrue(self.refused(cmd.replace("&&", "\n")))
        self.assertTrue(self.refused("bash -c 'gh api repos/your-org/gated-repo/pulls -f title=中文'"))
        self.assertFalse(self.refused("gh api -X POST repos/someone/else/pulls -f title=中文; gh api -X GET repos/your-org/gated-repo/pulls"))

    def test_shell_wrappers_and_continuations_still_gated(self):
        g = "your-org/gated-repo"
        for cmd in ("gh pr create \\\n -R %s --title 修复 --body 中文" % g,
                    "gh api \\\n -X POST repos/%s/pulls -f title=中文" % g,
                    "if true; then gh pr create -R %s --title 修复 --body 中文; fi" % g,
                    "for i in 1; do gh pr create -R %s --title 修复 --body 中文; done" % g,
                    "xargs gh pr create -R %s --title 修复 --body 中文" % g,
                    "timeout 60 gh pr create -R %s --title 修复 --body 中文" % g,
                    "eval gh pr create -R %s --title 修复 --body 中文" % g,
                    "echo \"gh pr create -R %s --title 修复\" | sh" % g):
            self.assertTrue(self.refused(cmd), cmd)

    def test_unexported_or_unexpanded_target_falls_back_to_clone(self):
        self.assertTrue(self.refused("GH_REPO=someone/else; gh pr create --title 修复 --body 中文", self.clone))
        self.assertTrue(self.refused("O=someone; N=else; gh pr create -R $O/$N --title 修复 --body 中文", self.clone))

    def test_quoted_text_is_not_a_command(self):
        self.assertFalse(self.refused("gh pr comment 3 -R your-org/gated-repo --body '中文 gh pr create -R your-org/gated-repo'"))

    def test_broken_config_refuses_pr_creation(self):
        for text in ("{not json", "[]", '{"pr_open_repos": "your-org/gated-repo"}', '{"pr_open_repos": [1]}', ""):
            cfg = self.tmp + "/broken.json"
            with open(cfg, "w") as f:
                f.write(text)
            rc, err = run_hook(GH_HOOK, "gh pr create -R your-org/gated-repo --title 修复 --body 中文", "/tmp", {"PR_OPENING_CONFIG": cfg})
            self.assertEqual(rc, 2, text)
            self.assertIn("config", err)
            rc, _ = run_hook(GH_HOOK, "gh pr list -R your-org/gated-repo", "/tmp", {"PR_OPENING_CONFIG": cfg})
            self.assertEqual(rc, 0, text)


if __name__ == "__main__":
    unittest.main()
