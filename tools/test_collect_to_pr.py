#!/usr/bin/python3
"""Tests for collect-to-pr.py in a scratch repo with stubbed gh, node-check, codex-local and records."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "collect-to-pr.py")
QUEUE = "5. [run] {pr=new base=main} work item\n6. [run] {pr=#9} other\n"


def git(cwd, *a):
    return subprocess.run(["git", "-C", cwd, *a], check=True, capture_output=True, text=True).stdout.strip()


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.origin, self.clone, self.bin = t + "/origin.git", t + "/clone", t + "/bin"
        self.log = t + "/calls.log"
        os.makedirs(self.bin)
        git(t, "init", "-q", "--bare", "-b", "main", self.origin)
        git(t, "clone", "-q", self.origin, self.clone)
        for k, v in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
            git(self.clone, "config", k, v)
        os.makedirs(self.clone + "/src")
        os.makedirs(self.clone + "/tests")
        self.write("src/a.py", "X = 1\n")
        self.write("tests/test_a.py", "from src import a\n")
        self.commit("base")
        git(self.clone, "push", "-q", "origin", "main")
        self.queue_file = t + "/queue.json"
        self.set_queue(QUEUE)
        self.pr_json = t + "/pr.json"
        self.list_json = t + "/list.json"
        open(self.list_json, "w").write("[]")
        self.cfg = t + "/cfg.json"
        open(self.cfg, "w").write(json.dumps({"*": {"pr_text_chinese": True}, "atc": {"queue_record": "task-queue-test"}, "plain": {}}))
        self.stub("gh", 'echo "gh $*" >> "$LOG"\n'
                  'case "$1 $2" in "pr view") cat "$PRJSON";; "pr create") cat >/dev/null; echo https://example.test/o/r/pull/77;; "pr list") cat "$LISTJSON";; esac')
        self.stub("node-check", 'echo "node $*" >> "$LOG"')
        self.stub("codex-local", 'echo "codex $*" >> "$LOG"')
        self.stub("records", 'echo "records $*" >> "$LOG"\n[ "$1" = get ] && cat "$QFILE"; exit 0')
        self.env = dict(os.environ, LOG=self.log, PRJSON=self.pr_json, LISTJSON=self.list_json, COLLECT_CONFIG=self.cfg, COLLECT_RETRY_DELAYS="0,0,0", QFILE=self.queue_file,
                        COLLECT_GH=self.bin + "/gh", COLLECT_NODE_CHECK=self.bin + "/node-check",
                        COLLECT_CODEX_LOCAL=self.bin + "/codex-local", COLLECT_RECORDS=self.bin + "/records")

    def tearDown(self):
        self.tmp.cleanup()

    def stub(self, name, body):
        p = self.bin + "/" + name
        open(p, "w").write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)

    def set_queue(self, body):
        json.dump({"data": {"body": body}}, open(self.queue_file, "w"))

    def write(self, name, text):
        open(self.clone + "/" + name, "w").write(text)

    def commit(self, msg):
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", msg)

    def feature(self, name="feat"):
        git(self.clone, "checkout", "-q", "-b", name)
        self.write("src/a.py", "X = 2\n")
        self.commit("change")
        return git(self.clone, "rev-parse", "HEAD")

    def run_tool(self, *a, stdin=None, repo="atc"):
        return subprocess.run([sys.executable, TOOL, "--repo", repo, *a], cwd=self.clone, env=self.env,
                              capture_output=True, text=True, input=stdin)

    def calls(self):
        return open(self.log).read() if os.path.exists(self.log) else ""

    def remote_has(self, branch):
        return subprocess.run(["git", "-C", self.origin, "rev-parse", "--verify", "-q", "refs/heads/" + branch],
                              capture_output=True, text=True).stdout.strip()

    def open_pr(self, head_branch="pr-branch"):
        """Create a PR head branch on origin from the current main and describe it to the gh stub."""
        git(self.clone, "push", "-q", "origin", "main:refs/heads/" + head_branch)
        sha = git(self.clone, "rev-parse", "main")
        json.dump({"headRefName": head_branch, "headRefOid": sha, "baseRefName": "main", "isCrossRepository": False}, open(self.pr_json, "w"))


class CollectTests(Env):
    def test_fast_forward_into_existing_pr(self):
        self.open_pr()
        head = self.feature()
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.remote_has("pr-branch"), head)
        self.assertIn("node test --clean pytest tests/test_a.py", self.calls())

    def test_non_fast_forward_refused(self):
        self.open_pr()
        git(self.clone, "checkout", "-q", "-b", "other", "origin/pr-branch")
        self.write("src/b.py", "Y = 1\n")
        self.commit("pr side")
        git(self.clone, "push", "-q", "origin", "other:pr-branch")
        pr_sha = git(self.clone, "rev-parse", "other")
        json.dump({"headRefName": "pr-branch", "headRefOid": pr_sha, "baseRefName": "main", "isCrossRepository": False}, open(self.pr_json, "w"))
        git(self.clone, "checkout", "-q", "main")
        self.feature()
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("fast-forward", r.stderr)
        self.assertEqual(self.remote_has("pr-branch"), pr_sha)

    def test_plus_prefixed_branch_is_not_a_force_refspec(self):
        git(self.clone, "push", "-q", "origin", "main:refs/heads/plusb")
        git(self.clone, "checkout", "-q", "-b", "+plusb")
        self.write("src/a.py", "X = 2\n")
        self.commit("change")
        r = self.run_tool("--branch", "+plusb", "--new", "--title", "标题", "--body-file", "-", "--tests", "tests/test_a.py", stdin="正文")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.remote_has("plusb"), git(self.clone, "rev-parse", "main"))
        self.assertEqual(self.remote_has("+plusb"), git(self.clone, "rev-parse", "HEAD"))

    def test_cross_repository_pr_refused(self):
        self.open_pr()
        info = json.load(open(self.pr_json))
        info.update(isCrossRepository=True, headRepositoryOwner={"login": "someone"})
        json.dump(info, open(self.pr_json, "w"))
        self.feature()
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py")
        self.assertEqual(r.returncode, 3)
        self.assertIn("another repository", r.stderr)
        self.assertEqual(self.remote_has("pr-branch"), git(self.clone, "rev-parse", "main"))

    def test_conftest_change_maps_to_directory_tests(self):
        self.write("tests/conftest.py", "import pytest\n")
        self.commit("fixture base")
        git(self.clone, "push", "-q", "origin", "main")
        git(self.clone, "checkout", "-q", "-b", "feat")
        self.write("tests/conftest.py", "import pytest\nX = 1\n")
        self.commit("fixture change")
        r = self.run_tool("--branch", "feat", "--new", "--title", "标题", "--body-file", "-", stdin="正文")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("node test --clean pytest tests/test_a.py\n", self.calls())

    def test_dirty_tree_refused(self):
        self.open_pr()
        self.feature()
        self.write("src/a.py", "X = 3\n")
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not clean", r.stderr)

    def test_missing_pr_new_refused_before_push(self):
        self.set_queue("5. [run] {pr=#4} work item\n")
        self.feature()
        r = self.run_tool("--branch", "feat", "--new", "--title", "标题", "--body-file", "-",
                          "--queue", "5", "--tests", "tests/test_a.py", stdin="正文")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pr=new", r.stderr)
        self.assertEqual(self.remote_has("feat"), "")
        self.assertNotIn("pr create", self.calls())

    def test_existing_marker_skips_node_run(self):
        self.open_pr()
        head = self.feature()
        d = self.clone + "/.git/targeted-ok"
        os.makedirs(d)
        open(d + "/" + head, "w").write("ok\n")
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("node ", self.calls())
        self.assertIn("skipped", r.stdout)

    def test_auto_maps_importing_test(self):
        self.open_pr()
        self.feature()
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tests/test_a.py", r.stdout)

    def test_auto_without_mapping_requires_tests(self):
        self.open_pr()
        git(self.clone, "checkout", "-q", "-b", "feat")
        self.write("docs.txt", "x\n")
        self.commit("doc")
        r = self.run_tool("--branch", "feat", "--into-pr", "9")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--tests", r.stderr)

    def test_dry_run_pushes_nothing(self):
        self.feature()
        r = self.run_tool("--branch", "feat", "--new", "--draft", "--title", "标题", "--body-file", "-",
                          "--queue", "5", "--retire", "run-1", "--tests", "tests/test_a.py", "--dry-run", stdin="正文")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.remote_has("feat"), "")
        c = self.calls()
        for word in ("pr create", "retire", "task-update", "node test"):
            self.assertNotIn(word, c)
        self.assertIn("[dry-run]", r.stdout)

    def test_new_pr_retires_and_updates_queue_with_number(self):
        head = self.feature()
        r = self.run_tool("--branch", "feat", "--new", "--draft", "--title", "标题", "--body-file", "-",
                          "--queue", "5", "--retire", "run-1", "--retire", "run-2", "--tests", "tests/test_a.py", stdin="正文")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.remote_has("feat"), head)
        c = self.calls()
        self.assertIn("pr create", c)
        self.assertIn("--draft", c)
        self.assertIn("codex retire --repo atc run-1 --reason collected into #77 (%s)" % head[:7], c)
        self.assertIn("codex retire --repo atc run-2", c)
        self.assertIn("task-update task-queue-test --replace 5. [run] {pr=new base=main} work item "
                      "5. [run] {pr=#77 base=main} work item", c)
        self.assertIn("#77", r.stdout)

    def test_queue_without_pr_new_after_publish_is_noted_for_into_pr(self):
        self.open_pr()
        self.feature()
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--queue", "6", "--tests", "tests/test_a.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("left unchanged", r.stdout)
        self.assertNotIn("task-update", self.calls())

    def test_rerun_into_pr_is_idempotent(self):
        self.open_pr()
        self.feature()
        a = ("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py")
        self.assertEqual(self.run_tool(*a).returncode, 0)
        self.assertEqual(self.calls().count("task-update"), 0)
        first = git(self.origin, "rev-parse", "pr-branch")
        json.dump({"headRefName": "pr-branch", "headRefOid": first, "baseRefName": "main", "isCrossRepository": False}, open(self.pr_json, "w"))
        r = self.run_tool(*a)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git(self.origin, "rev-parse", "pr-branch"), first)

    def test_rerun_new_reuses_open_pr(self):
        self.feature()
        json.dump([{"number": 77, "url": "https://example.test/o/r/pull/77"}], open(self.list_json, "w"))
        r = self.run_tool("--branch", "feat", "--new", "--title", "标题", "--body-file", "-", "--queue", "5",
                          "--retire", "run-1", "--tests", "tests/test_a.py", stdin="正文")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("pr create", self.calls())
        self.assertIn("{pr=#77 base=main}", self.calls())

    def test_network_failure_is_retried(self):
        self.open_pr()
        self.feature()
        self.stub("gh", 'echo "gh $*" >> "$LOG"\nn=$(cat "$LOG.n" 2>/dev/null || echo 0); echo $((n+1)) > "$LOG.n"\n'
                  '[ "$n" -lt 2 ] && exit 1\ncat "$PRJSON"')
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls().count("gh pr view"), 3)

    def test_exit_codes(self):
        self.open_pr()
        self.feature()
        self.stub("node-check", "exit 1")
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py")
        self.assertEqual(r.returncode, 4)
        self.assertEqual(self.remote_has("feat"), "")
        self.stub("codex-local", "exit 1")
        self.stub("node-check", "exit 0")
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--retire", "run-1", "--tests", "tests/test_a.py")
        self.assertEqual(r.returncode, 6)
        self.assertEqual(self.run_tool("--branch", "feat", "--into-pr", "9", "--queue", "5", repo="plain").returncode, 2)

    def test_new_without_chinese_refused(self):
        self.feature()
        r = self.run_tool("--branch", "feat", "--new", "--title", "title", "--body-file", "-", "--tests", "tests/test_a.py", stdin="body")
        self.assertEqual(r.returncode, 3)
        self.assertIn("Chinese", r.stderr)
        self.assertEqual(self.remote_has("feat"), "")


if __name__ == "__main__":
    unittest.main()
