#!/usr/bin/python3
"""worktree-reaper.py against scratch git repos with a stubbed gh."""
import json
import os
import subprocess
import sys

import pytest

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worktree-reaper.py")


def git(cwd, *a):
    return subprocess.run(["git", "-C", cwd, *a], check=True, capture_output=True, text=True).stdout.strip()


class Env:
    def __init__(self, tmp):
        t = str(tmp)
        self.t, self.origin, self.repo, self.root, self.home = t, t + "/origin.git", t + "/repo", t + "/wt", t + "/home"
        os.makedirs(self.root)
        os.makedirs(self.home)
        os.makedirs(t + "/runs")
        git(t, "init", "-q", "--bare", "-b", "main", self.origin)
        git(t, "clone", "-q", self.origin, self.repo)
        for k, v in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
            git(self.repo, "config", k, v)
        self.commit(self.repo, "base")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "remote", "set-head", "origin", "main")
        self.open_json = t + "/open.json"
        self.set_open([])
        gh = t + "/gh"
        with open(gh, "w") as f:
            f.write('#!/bin/sh\necho "$*" >> "$T/gh.log"\n[ -f "$T/gh-fail" ] && exit 1\n'
                    'case "$*" in *"--state open"*) cat "$T/open.json";; *) echo "[]";; esac\n')
        os.chmod(gh, 0o755)
        with open(t + "/reg.json", "w") as f:
            json.dump({"x": {"home": self.home, "repo": self.repo, "wt_parent": self.root, "gh": "o/r", "artifacts": [".venv"]}}, f)
        self.env = dict(os.environ, T=t, REAPER_REGISTRY=t + "/reg.json", REAPER_RDISPATCH_RUNS=t + "/runs",
                        REAPER_LOG=t + "/reaper.log", REAPER_LOCK=t + "/reaper.lock", REAPER_GH=gh, REAPER_MIN_AGE_H="0")

    def set_open(self, branches):
        with open(self.open_json, "w") as f:
            json.dump([{"headRefName": b, "headRefOid": "0" * 40} for b in branches], f)

    def commit(self, cwd, msg):
        git(cwd, "commit", "-q", "--allow-empty", "-m", msg)
        return git(cwd, "rev-parse", "HEAD")

    def wt(self, name, push=False, commit=True):
        path = self.root + "/" + name
        git(self.repo, "worktree", "add", "-q", "-b", name, path, "origin/main")
        head = self.commit(path, name) if commit else git(path, "rev-parse", "HEAD")
        if push:
            git(path, "push", "-q", "origin", name)
        return path, head

    def run(self, *a, env=None):
        return subprocess.run([sys.executable, TOOL, "--repo", "x", *a], capture_output=True, text=True, env=env or self.env)

    def verdicts(self, *a):
        r = self.run(*a)
        assert r.returncode == 0, r.stderr
        return {line.split("\t")[2]: tuple(line.split("\t")[:2]) for line in r.stdout.splitlines()
                if line.startswith(("keep\t", "remove\t"))}


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_dry_run_keeps_live_and_unfinished_work_and_removes_nothing(env):
    merged, head = env.wt("merged", push=True)
    git(env.origin, "update-ref", "refs/pull/1/head", head)
    opened, _ = env.wt("opened", push=True)
    env.set_open(["opened"])
    unpushed, _ = env.wt("unpushed")
    dirty, _ = env.wt("dirty", commit=False)
    open(dirty + "/note.txt", "w").write("x")
    artifact, _ = env.wt("artifact", commit=False)
    os.symlink(env.t, artifact + "/.venv")
    running, _ = env.wt("running", push=True)
    os.makedirs(env.home + "/t1")
    json.dump({"wt": running, "branch": "running"}, open(env.home + "/t1/run-meta.json", "w"))
    retired, _ = env.wt("retired", push=True)
    os.makedirs(env.home + "/t2")
    json.dump({"wt": retired, "branch": "retired"}, open(env.home + "/t2/run-meta.json", "w"))
    open(env.home + "/t2/RETIRED", "w").write("done\n")
    pending, _ = env.wt("pending", push=True)

    v = env.verdicts()
    assert v[merged] == ("remove", "head is a merged or closed PR head")
    assert v[opened] == ("keep", "open PR head")
    assert v[unpushed] == ("keep", "commits on no remote and in no PR")
    assert v[dirty] == ("keep", "uncommitted changes")
    assert v[artifact] == ("remove", "head is on origin/main")
    assert v[running] == ("keep", "run not retired or collected")
    assert v[retired] == ("remove", "branch of a retired run")
    assert v[pending] == ("keep", "work not finished")
    assert os.path.isdir(merged) and not os.path.exists(env.env["REAPER_LOG"])


def test_young_worktree_on_main_and_open_files_are_kept(env):
    young, _ = env.wt("young", commit=False)
    busy, _ = env.wt("busy", commit=False)
    p = subprocess.Popen(["sleep", "30"], cwd=busy)
    try:
        v = env.verdicts()
    finally:
        p.kill()
    assert v[busy] == ("keep", "files open in it")
    assert v[young] == ("remove", "head is on origin/main")
    merged, head = env.wt("merged", push=True)
    git(env.origin, "update-ref", "refs/pull/1/head", head)
    retired, _ = env.wt("retired", push=True)
    os.makedirs(env.home + "/t2")
    json.dump({"wt": retired, "branch": "retired"}, open(env.home + "/t2/run-meta.json", "w"))
    open(env.home + "/t2/RETIRED", "w").write("done\n")
    env.env["REAPER_MIN_AGE_H"] = "24"
    v = env.verdicts()
    assert v[young][0] == v[merged][0] == "keep"
    assert v[retired] == ("remove", "branch of a retired run")


def test_apply_removes_worktree_and_branch_and_logs_without_sha(env):
    merged, head = env.wt("merged", push=True)
    git(env.origin, "update-ref", "refs/pull/1/head", head)
    kept, _ = env.wt("unpushed")
    r = env.run("--apply")
    assert r.returncode == 0, r.stderr
    assert not os.path.exists(merged) and os.path.isdir(kept)
    assert "merged" not in git(env.repo, "branch", "--list", "merged")
    text = open(env.env["REAPER_LOG"]).read()
    assert "removed worktree and branch merged" in text and head not in text and head[:7] not in text


def test_unreadable_gh_keeps_everything_and_exits_3(env):
    merged, head = env.wt("merged", push=True)
    git(env.origin, "update-ref", "refs/pull/1/head", head)
    open(env.t + "/gh-fail", "w").close()
    r = env.run("--apply")
    assert r.returncode == 3 and os.path.isdir(merged)


def test_path_mode_judges_one_worktree(env):
    merged, head = env.wt("merged", push=True)
    git(env.origin, "update-ref", "refs/pull/1/head", head)
    other, head2 = env.wt("other", push=True)
    git(env.origin, "update-ref", "refs/pull/2/head", head2)
    r = env.run("--apply", "--path", merged)
    assert r.returncode == 0, r.stderr
    assert not os.path.exists(merged) and os.path.isdir(other)
    assert "keep" in env.run("--path", env.t + "/elsewhere").stdout
