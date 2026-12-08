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
                  'case "$1 $2" in "pr view") cat "$PRJSON";; "pr create") cat >"$LOG.body"; echo https://example.test/o/r/pull/77;; "pr list") case "$*" in *--head*) cat "$LISTJSON";; *) cat "$OPENJSON";; esac;; esac')
        self.stub("node-check", 'echo "node $*" >> "$LOG"')
        self.stub("codex-local", 'echo "codex $*" >> "$LOG"')
        self.open_json = t + "/open.json"
        self.ruling_file = t + "/ruling.json"
        open(self.open_json, "w").write("[]")
        self.stub("records", 'echo "records $*" >> "$LOG"\n[ "$1" = get ] && { case "$2" in rul-*) cat "$RFILE" || exit 1;; *) cat "$QFILE";; esac; }; exit 0')
        self.env = dict(os.environ, LOG=self.log, PRJSON=self.pr_json, LISTJSON=self.list_json, OPENJSON=self.open_json, RFILE=self.ruling_file, COLLECT_CONFIG=self.cfg, COLLECT_RETRY_DELAYS="0,0,0", QFILE=self.queue_file,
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


class OpeningRuleTests(Env):
    """--new decides from open PRs and ancestry; the gh stub serves open.json for the open-PR listing."""

    def push_pr(self, num, branch, base="main", parent=None):
        """Commit on top of parent (a local branch) as `branch`, push it and return its open-PR entry."""
        git(self.clone, "checkout", "-q", "-b", branch, parent or "main")
        self.write("src/%s.py" % branch.replace("-", "_"), "V = 1\n")
        self.commit(branch)
        git(self.clone, "push", "-q", "origin", branch)
        return {"number": num, "headRefName": branch, "headRefOid": git(self.clone, "rev-parse", branch), "baseRefName": base}

    def set_open(self, *prs):
        json.dump(list(prs), open(self.open_json, "w"))

    def new(self, *extra, repo="atc"):
        return self.run_tool("--branch", "feat", "--new", "--title", "标题", "--body-file", "-", "--tests", "tests/test_a.py", *extra, stdin="正文", repo=repo)

    def child(self, parent):
        git(self.clone, "checkout", "-q", "-b", "feat", parent)
        self.write("src/feat.py", "F = 1\n")
        self.commit("feat")

    def set_cfg(self, mode):
        json.dump({"*": {"pr_text_chinese": True, "followup_mode": mode}}, open(self.cfg, "w"))

    def slug(self):
        return os.path.basename(os.path.dirname(self.origin)) + "/origin"

    def set_ruling(self, decided_by="owner", text=None, kind="ruling", decision="批准1"):
        text = text or "PR %s#50 may stack" % self.slug()
        json.dump({"kind": kind, "decision": decision, "data": {"decided_by": decided_by, "application": text}}, open(self.ruling_file, "w"))

    def test_root_branch_opens_against_default(self):
        self.feature()
        r = self.new()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("decision: root package", r.stdout)
        self.assertIn("--base main", self.calls())

    def test_root_branch_with_other_base_refused(self):
        self.feature()
        r = self.new("--base", "dev")
        self.assertEqual(r.returncode, 3)
        self.assertIn("opens against main", r.stderr)

    def test_follow_up_of_root_pr_forces_base(self):
        self.set_open(self.push_pr(50, "root-a"))
        self.child("root-a")
        r = self.new()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("single follow-up of #50", r.stdout)
        self.assertIn("--base root-a", self.calls())
        self.assertEqual(self.new("--base", "main").returncode, 3)

    def test_second_follow_up_refused_naming_first(self):
        a = self.push_pr(50, "root-a")
        git(self.clone, "checkout", "-q", "main")
        b = self.push_pr(51, "follow-1", base="root-a", parent="root-a")
        self.set_open(a, b)
        self.child("root-a")
        r = self.new()
        self.assertEqual(r.returncode, 3)
        self.assertIn("#50 already has the follow-up #51", r.stderr)
        self.assertIn("--into-pr 51", r.stderr)
        self.assertEqual(self.remote_has("feat"), "")

    def test_branch_on_stacked_pr_refused_to_fold(self):
        a = self.push_pr(50, "root-a")
        b = self.push_pr(51, "follow-1", base="root-a", parent="root-a")
        self.set_open(a, b)
        self.child("follow-1")
        r = self.new()
        self.assertEqual(r.returncode, 3)
        self.assertIn("stacked PR #51", r.stderr)
        self.assertIn("--into-pr 51", r.stderr)

    def test_after_merge_mode_refused(self):
        self.set_cfg("after_merge")
        self.set_open(self.push_pr(50, "root-a"))
        self.child("root-a")
        r = self.new()
        self.assertEqual(r.returncode, 3)
        self.assertIn("after #50 merges", r.stderr)

    def test_unknown_mode_is_a_config_error(self):
        self.set_cfg("sideways")
        self.feature()
        self.assertEqual(self.new().returncode, 2)

    def test_owner_ruling_allows_stack_and_marks_body(self):
        a = self.push_pr(50, "root-a")
        b = self.push_pr(51, "follow-1", base="root-a", parent="root-a")
        self.set_open(a, b)
        self.child("follow-1")
        self.set_ruling(text="stack on %s#51 is fine" % self.slug())
        r = self.new("--owner-ruling", "rul-x")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--base follow-1", self.calls())
        self.assertIn("stacked on #51 under rul-x", r.stdout)
        self.assertEqual(open(self.log + ".body").read().rstrip("\n").splitlines()[-1], "Opened under rul-x")

    def test_ruling_line_follows_queue_line(self):
        a = self.push_pr(50, "root-a")
        b = self.push_pr(51, "follow-1", base="root-a", parent="root-a")
        self.set_open(a, b)
        self.child("follow-1")
        self.set_ruling(text="%s#51" % self.slug())
        r = self.new("--owner-ruling", "rul-x", "--queue", "5")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(self.log + ".body").read().strip().splitlines()[-3:], ["Queue: 5", "", "Opened under rul-x"])

    def test_owner_ruling_must_be_owner_and_name_the_pr(self):
        self.set_open(self.push_pr(50, "root-a"))
        self.set_cfg("after_merge")
        self.child("root-a")
        self.set_ruling(decided_by="main-session")
        r = self.new("--owner-ruling", "rul-x")
        self.assertEqual(r.returncode, 3)
        self.assertIn("not an Owner decision", r.stderr)
        self.set_ruling(text="mentions #5 and #500 only")
        r = self.new("--owner-ruling", "rul-x")
        self.assertEqual(r.returncode, 3)
        self.assertIn("does not mention", r.stderr)
        os.remove(self.ruling_file)
        self.assertEqual(self.new("--owner-ruling", "rul-x").returncode, 3)

    def test_owner_rejection_does_not_authorize_stack(self):
        self.set_open(self.push_pr(50, "root-a"))
        self.set_cfg("after_merge")
        self.child("root-a")
        self.set_ruling(decision="退回")
        r = self.new("--owner-ruling", "rul-x")
        self.assertEqual(r.returncode, 3)
        self.assertIn("not an affirmative ruling", r.stderr)
        self.set_ruling(kind="deferred")
        self.assertEqual(self.new("--owner-ruling", "rul-x").returncode, 3)
        self.assertEqual(self.remote_has("feat"), "")

    def test_ruling_for_another_repository_does_not_authorize_stack(self):
        self.set_open(self.push_pr(50, "root-a"))
        self.set_cfg("after_merge")
        self.child("root-a")
        self.set_ruling(text="elsewhere/other#50 and bare #50")
        r = self.new("--owner-ruling", "rul-x")
        self.assertEqual(r.returncode, 3)
        self.assertIn("does not mention", r.stderr)

    def test_fold_suggestion_is_shell_quoted(self):
        a = self.push_pr(50, "root-a")
        b = self.push_pr(51, "follow-1", base="root-a", parent="root-a")
        self.set_open(a, b)
        git(self.clone, "checkout", "-q", "-b", "feat;touch$x", "follow-1")
        self.write("src/feat.py", "F = 1\n")
        self.commit("feat")
        r = self.run_tool("--branch", "feat;touch$x", "--new", "--title", "标题", "--body-file", "-", "--tests", "tests/test_a.py", stdin="正文")
        self.assertEqual(r.returncode, 3)
        self.assertIn("--branch 'feat;touch$x' --into-pr 51", r.stderr)

    def test_ancestor_already_on_main_is_ignored(self):
        git(self.clone, "checkout", "-q", "-b", "merged")
        self.write("src/m.py", "M = 1\n")
        self.commit("merged work")
        entry = {"number": 40, "headRefName": "merged", "headRefOid": git(self.clone, "rev-parse", "merged"), "baseRefName": "main"}
        git(self.clone, "checkout", "-q", "main")
        git(self.clone, "merge", "-q", "--ff-only", "merged")
        git(self.clone, "push", "-q", "origin", "main")
        self.set_open(entry)
        self.child("main")
        r = self.new()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("decision: root package", r.stdout)

    def test_two_unchained_ancestors_refused(self):
        a = self.push_pr(50, "root-a")
        b = self.push_pr(51, "root-b")
        self.set_open(a, b)
        git(self.clone, "checkout", "-q", "-b", "feat", "root-a")
        git(self.clone, "merge", "-q", "--no-edit", "root-b")
        r = self.new()
        self.assertEqual(r.returncode, 3)
        self.assertIn("heads of #50 and #51", r.stderr)

    def test_dry_run_prints_decision_and_writes_nothing(self):
        self.set_open(self.push_pr(50, "root-a"))
        self.child("root-a")
        r = self.new("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("single follow-up of #50", r.stdout)
        self.assertNotIn("pr create", self.calls())
        self.assertEqual(self.remote_has("feat"), "")

    def test_rerun_with_own_open_pr_skips_rule(self):
        a = self.push_pr(50, "root-a")
        self.set_open(a, {"number": 77, "headRefName": "feat", "headRefOid": "0" * 40, "baseRefName": "root-a"})
        self.child("root-a")
        json.dump([{"number": 77, "url": "https://example.test/o/r/pull/77"}], open(self.list_json, "w"))
        r = self.new()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("decision:", r.stdout)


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
        self.assertEqual(git(self.clone, "rev-parse", "--abbrev-ref", "+plusb@{u}"), "origin/+plusb")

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

    def test_repo_test_cmd_runs_here_instead_of_node_check(self):
        self.stub("local-test", 'echo "local $*" >> "$LOG"')
        open(self.cfg, "w").write(json.dumps({"*": {"pr_text_chinese": True}, "plain": {"test_cmd": self.bin + "/local-test -q"}}))
        self.open_pr()
        self.feature()
        r = self.run_tool("--branch", "feat", "--into-pr", "9", "--tests", "tests/test_a.py", repo="plain")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("local -q tests/test_a.py\n", self.calls())
        self.assertNotIn("node ", self.calls())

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
