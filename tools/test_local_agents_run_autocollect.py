"""local-agents-run auto-collect retires ended runs whose work is already in a pushed PR or origin/main; run with pytest."""
import argparse
import datetime as dt
import importlib.util
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).with_name("local-agents-run.py")
ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
NOW = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git(path, *a, date=None):
    env = dict(ENV, **({"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}))
    return subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(path), *a], capture_output=True, text=True, check=True, env=env).stdout.strip()


class World:
    def __init__(self, tmp, cl, monkeypatch):
        self.cl, self.tmp, self.prs, self.running = cl, tmp, [], []
        self.origin, self.repo, self.dev = tmp / "origin.git", tmp / "repo", tmp / "dev"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True, capture_output=True)
        (self.repo / "base.txt").write_text("base\n")
        git(self.repo, "add", "."), git(self.repo, "commit", "-q", "-m", "base"), git(self.repo, "push", "-q", "origin", "HEAD:main")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.dev)], check=True, capture_output=True)
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.home = tmp / "home"
        self.home.mkdir()
        self.gh_json, self.gh_rc = tmp / "gh.json", tmp / "gh.rc"
        self.gh_rc.write_text("0")
        stub = tmp / "bin" / "gh"
        stub.parent.mkdir()
        stub.write_text('#!/bin/sh\ncat "%s"\nexit "$(cat "%s")"\n' % (self.gh_json, self.gh_rc))
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setenv("PATH", str(stub.parent) + os.pathsep + os.environ["PATH"])
        monkeypatch.setitem(cl.REPOS, "t", {"home": str(self.home), "repo": str(self.repo), "gh": "o/r", "launcher": "x.sh"})
        monkeypatch.setattr(cl, "active_runs", lambda: [{"repo": "t", "task": t} for t in self.running])
    
    def commit(self, where, files, branch=None, msg="work"):
        if branch:
            git(where, "checkout", "-q", "-B", branch, self.base)
        for name, text in files.items():
            (Path(where) / name).write_text(text)
        git(where, "add", "."), git(where, "commit", "-q", "-m", msg, date="2026-12-01T00:00:00Z" if where == self.repo else "2026-12-02T00:00:00Z")
        return git(where, "rev-parse", "HEAD")

    def pr(self, n, where, sha, state="OPEN"):
        git(where, "push", "-q", "origin", "%s:refs/pull/%d/head" % (sha, n))
        self.prs.append({"number": n, "headRefOid": sha, "headRefName": "pr%d" % n, "state": state, "updatedAt": NOW})
        self.gh_json.write_text(json.dumps(self.prs))

    def run(self, task, branch, patch=None):
        d = self.home / task
        d.mkdir()
        (d / "run-meta.json").write_text(json.dumps({"task": task, "repo": "t", "branch": branch, "base_sha": self.base, "started": NOW}))
        if patch is not None:
            (d / "node.patch").write_text(patch)
        return d

    def collect(self, apply=True):
        self.cl.cmd_auto_collect(argparse.Namespace(repo="t", apply=apply, since_hours=72))


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "tools").mkdir()
    shutil.copy(SRC, tmp_path / "tools" / "local-agents-run.py")
    entry = {"home": str(tmp_path / "home"), "launcher": "x.sh", "repo": str(tmp_path / "repo"), "wt_parent": str(tmp_path / "wt"), "gh": "o/r"}
    (tmp_path / "tools" / "local-agents-run.repos.json").write_text(json.dumps({"t": entry}))
    spec = importlib.util.spec_from_file_location("local_agents_run_autocollect", tmp_path / "tools" / "local-agents-run.py")
    cl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cl)
    return World(tmp_path, cl, monkeypatch)


def test_branch_tip_that_is_an_ancestor_of_a_pr_head_is_retired(world):
    tip = world.commit(world.repo, {"a.txt": "a\n"}, "fix/a")
    world.pr(1, world.repo, tip)
    d = world.run("run-a", "fix/a")
    world.collect()
    assert "auto: collected into #1 (%s)" % tip[:7] in (d / "RETIRED").read_text()


def test_cherry_picked_equivalent_commits_are_retired_by_patch_id(world):
    world.commit(world.repo, {"b1.txt": "1\n"}, "fix/b")
    world.commit(world.repo, {"b2.txt": "2\n"})
    world.commit(world.dev, {"b1.txt": "1\n"}, "pr", msg="other message")
    head = world.commit(world.dev, {"b2.txt": "2\n"})
    world.pr(2, world.dev, head)
    d = world.run("run-b", "fix/b")
    world.collect()
    assert "collected into #2" in (d / "RETIRED").read_text()


def test_a_trimmed_commit_is_not_retired(world):
    world.commit(world.repo, {"c1.txt": "1\n", "c2.txt": "2\n"}, "fix/c")
    head = world.commit(world.dev, {"c1.txt": "1\n"}, "pr")
    world.pr(3, world.dev, head)
    d = world.run("run-c", "fix/c")
    world.collect()
    assert not (d / "RETIRED").exists()


def test_a_deleted_branch_is_retired_only_when_node_patch_is_fully_contained(world):
    both = world.commit(world.repo, {"d1.txt": "1\n", "d2.txt": "2\n"}, "tmp/d")
    patch = git(world.repo, "diff", "--binary", world.base, both)
    head = world.commit(world.dev, {"d1.txt": "1\n", "d2.txt": "2\n"}, "pr4")
    world.pr(4, world.dev, head)
    half = world.commit(world.dev, {"e1.txt": "1\n"}, "pr5")
    world.pr(5, world.dev, half)
    git(world.repo, "checkout", "-q", "--detach"), git(world.repo, "branch", "-D", "tmp/d")
    full = world.run("run-d", "gone/d", patch)
    world.collect()
    assert "collected into #4" in (full / "RETIRED").read_text()
    part_patch = patch + "diff --git a/zz.txt b/zz.txt\nnew file mode 100644\n--- /dev/null\n+++ b/zz.txt\n@@ -0,0 +1 @@\n+zz\n"
    partial = world.run("run-d2", "gone/d2", part_patch)
    world.collect()
    assert not (partial / "RETIRED").exists()


def test_a_running_run_is_untouched(world):
    tip = world.commit(world.repo, {"a.txt": "a\n"}, "fix/e")
    world.pr(6, world.repo, tip)
    d = world.run("run-e", "fix/e")
    world.running = ["run-e"]
    world.collect()
    assert not (d / "RETIRED").exists()


def test_a_gh_failure_retires_nothing(world, capsys):
    tip = world.commit(world.repo, {"a.txt": "a\n"}, "fix/f")
    world.pr(7, world.repo, tip)
    world.gh_rc.write_text("1")
    d = world.run("run-f", "fix/f")
    world.collect()
    assert not (d / "RETIRED").exists() and "skip" in capsys.readouterr().out


def test_a_dry_run_writes_nothing(world, capsys):
    tip = world.commit(world.repo, {"a.txt": "a\n"}, "fix/g")
    world.pr(8, world.repo, tip)
    d = world.run("run-g", "fix/g")
    world.collect(apply=False)
    assert not (d / "RETIRED").exists() and "run-g" in capsys.readouterr().out


def test_a_node_run_whose_diff_was_never_fetched_is_not_retired(world, monkeypatch):
    retired = []
    monkeypatch.setattr(world.cl, "write_retired", lambda tdir, reason: retired.append(tdir))
    tip = world.commit(world.repo, {"a.txt": "a\n"}, "fix/n")
    world.pr(9, world.repo, tip)
    d = world.run("run-n", "fix/n")
    meta = json.loads((d / "run-meta.json").read_text())
    (d / "run-meta.json").write_text(json.dumps(dict(meta, host="mac-x", remote_dir="/r/run-n")))
    world.collect()
    assert retired == []


def test_write_retired_does_not_follow_a_planted_tmp_link(world, tmp_path):
    d = world.home / "run-link"
    d.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n")
    (d / "RETIRED.tmp").symlink_to(victim)
    world.cl.write_retired(str(d), "test")
    assert victim.read_text() == "keep\n" and "test" in (d / "RETIRED").read_text()
