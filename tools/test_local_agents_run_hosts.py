"""Tests for `local-agents-run.py run --host`, host reports and host status; run: /usr/bin/python3 -m pytest -q test_local_agents_run_hosts.py"""
import argparse
import importlib.util
import io
import json
import os
import subprocess
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).with_name("local-agents-run.py")
FAKE_SSH = '''#!/usr/bin/python3
import json, os, sys
d = os.environ["FAKE_SSH_DIR"]
args = sys.argv[1:]
cmd = args[-1]
stdin = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
n = len(os.listdir(os.path.join(d, "log")))
open(os.path.join(d, "log", "%03d.json" % n), "w").write(json.dumps({"args": args, "cmd": cmd}))
open(os.path.join(d, "log", "%03d.stdin" % n), "wb").write(stdin)
if os.path.exists(os.path.join(d, "fail")):
    sys.stderr.write("ssh: connect to host timed out\\n")
    sys.exit(255)
def out(name):
    p = os.path.join(d, name)
    sys.stdout.buffer.write(open(p, "rb").read() if os.path.exists(p) else b"")
if cmd == "bash -s":
    if b"echo PS" in stdin:
        out("probe.out")
    else:
        sys.stdout.write("PID 4242\\n")
elif cmd.startswith("tail -c +"):
    p = os.path.join(d, "files", "events.jsonl")
    skip = int(cmd.split("+")[1].split()[0]) - 1
    sys.stdout.buffer.write(open(p, "rb").read()[skip:] if os.path.exists(p) else b"")
elif cmd.startswith("cat "):
    p = os.path.join(d, "files", os.path.basename(cmd.split()[-1].strip("'")))
    if not os.path.exists(p):
        sys.exit(1)
    sys.stdout.buffer.write(open(p, "rb").read())
elif "git diff --binary" in cmd:
    out("node.patch")
'''
BASE_PROBE = "HOME /Users/node\nNOW 1000\nPS\n"


def git(path, *a):
    r = subprocess.run(["git", "-C", str(path)] + list(a), capture_output=True, text=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def make_repo(path, files):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    for name, text in files.items():
        (path / name).write_text(text)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return git(path, "rev-parse", "HEAD")


class FakeRecords:
    def __init__(self, path, body):
        self.path = path
        self.record = {"data": {"body": body}}

    def get_record(self, con, rid):
        return self.record

    def task_path(self, rec):
        return self.path

    def render_task(self, rec):
        self.path.write_text(rec["data"]["body"])


@pytest.fixture()
def env(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("local_agents_run_hosts_under_test", SRC)
    cl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cl)
    home = tmp_path / "home"
    home.mkdir()
    (home / "preamble.txt").write_text("Rules. Your task file is TASKFILE; read it.\n")
    registry = tmp_path / "repos.json"
    registry.write_text(json.dumps({"demo": {"home": str(home), "launcher": "generic-impl.sh", "repo": None,
                                                "wt_parent": str(tmp_path / "wts"), "gh": "q/<repo>", "triage_root": str(tmp_path)}}))
    monkeypatch.setattr(cl, "REGISTRY_PATH", str(registry))
    monkeypatch.setattr(cl, "REPOS", cl.load_registry())
    hosts = tmp_path / "hosts.json"
    hosts.write_text(json.dumps({"n1": {
        "ssh": "n1-alias", "codex": "~/codex/bin/codex", "stall_watch": "~/w/codex-stall-watch.py",
        "path_prefix": ["/opt/homebrew/bin", "$TC/cargo/bin"],
        "env": {"HTTPS_PROXY": "http://proxy:3128", "TC": "$HOME/tc"},
        "work_root": "~/work/runs", "writable_roots": ["~/Library/Developer"], "max_runs": 2}}))
    monkeypatch.setattr(cl, "HOSTS_PATH", str(hosts))
    monkeypatch.setattr(cl, "STATUS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(cl, "INFLIGHT_EVENTS", str(tmp_path / "events"))
    monkeypatch.setattr(cl, "SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(cl, "SLOT_LOCK", str(tmp_path / "slots.lock"))
    monkeypatch.setattr(cl, "active_runs", lambda: [])
    monkeypatch.setattr(cl, "load_models", lambda: {"m1": ["medium"]})
    gh = tmp_path / "GitHub"
    monkeypatch.setattr(cl, "SIBLING_ROOT", str(gh))
    base = make_repo(gh / "demo-demo", {"a.txt": "one\n"})
    sib_sha = make_repo(gh / "demo-sib", {"s.txt": "sib\n"})
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "ssh").write_text(FAKE_SSH)
    (fake / "ssh").chmod(0o755)
    sd = tmp_path / "ssh"
    (sd / "log").mkdir(parents=True)
    (sd / "files").mkdir()
    (sd / "probe.out").write_text(BASE_PROBE)
    monkeypatch.setenv("PATH", str(fake) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_SSH_DIR", str(sd))
    monkeypatch.setenv("LOCAL_AGENTS_RUN_POLL_S", "0")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    monkeypatch.setattr(cl, "records_store",
                        lambda: (FakeRecords(home / "task-t1.md", "Change a.txt."), SimpleNamespace(close=lambda: None)))
    return SimpleNamespace(cl=cl, home=home, tmp=tmp_path, repo=gh / "demo-demo", sib=gh / "demo-sib", base=base,
                           sib_sha=sib_sha,
                           sd=sd, wt=tmp_path / "wts" / "feat-x")


def ssh_log(env):
    out = []
    for p in sorted((env.sd / "log").glob("*.json")):
        e = json.loads(p.read_text())
        e["stdin"] = p.with_suffix(".stdin").read_bytes()
        out.append(e)
    return out


def run_args(env, **kw):
    v = dict(repo="demo", task="t1", repo_path=str(env.repo), base=env.base[:7], branch="feat/x", kind=None, model="m1",
             effort="medium", web=False, android=False, stall_sec=None, wt=None, force=False, dry_run=False, host="n1",
             sibling=None, wait=False)
    v.update(kw)
    return argparse.Namespace(**v)


def shipped(entry):
    tf = tarfile.open(fileobj=io.BytesIO(entry["stdin"]))
    return {m.name: tf.extractfile(m).read() for m in tf.getmembers()}, tf


def test_run_ships_bundles_and_starts_detached_run(env, capsys):
    env.cl.cmd_run(run_args(env, sibling=["demo-sib@" + env.sib_sha[:7]]))
    log = ssh_log(env)
    assert all(e["args"][-2] == "n1-alias" and "ConnectTimeout=12" in e["args"] for e in log)
    ship = next(e for e in log if "tar -xf -" in e["cmd"])
    files, tf = shipped(ship)
    assert set(files) >= {"task.md", "prompt.txt", "run.sh", "bundles/demo-demo.bundle", "bundles/demo-sib.bundle"}
    assert "/Users/node/work/runs/t1" in ship["cmd"]
    prompt = files["prompt.txt"].decode()
    assert "Your task file is /Users/node/work/runs/t1/task.md" in prompt and "Node override: this run is on build node n1" in prompt
    assert "~/actions-runner" in prompt and files["task.md"] == b"Change a.txt."
    run = files["run.sh"].decode()
    assert "python3 /Users/node/w/codex-stall-watch.py --events \"$D/events.jsonl\" --stall-sec 1800 -- /Users/node/codex/bin/codex exec --json" in run
    assert 'default_permissions="run"' in run and 'export HTTPS_PROXY="http://proxy:3128"' in run and 'export TC="/Users/node/tc"' in run
    assert 'export PATH="/opt/homebrew/bin:$TC/cargo/bin:$PATH"' in run
    assert '"/Users/node/work/runs/t1"="write","/Users/node/Library/Developer"="write"' in run and "'approval_policy=\"never\"'" in run
    assert tf.getmember("run.sh").mode == 0o755
    bundle = env.tmp / "b.bundle"
    bundle.write_bytes(files["bundles/demo-demo.bundle"])
    assert env.base in subprocess.run(["git", "bundle", "list-heads", str(bundle)], capture_output=True, text=True).stdout
    setup = next(e for e in log if e["stdin"].startswith(b"set -eu")) if any(e["stdin"].startswith(b"set -eu") for e in log) else None
    assert setup is not None
    st = setup["stdin"].decode()
    assert "git -C src/demo-demo checkout -q -b feat/x %s" % env.base in st
    assert "checkout -q --detach %s" % env.sib_sha in st and "os.setsid()" in st
    assert git(env.repo, "for-each-ref", "refs/codex-local") == ""
    meta = json.loads((env.home / "t1" / "run-meta.json").read_text())
    assert (meta["host"], meta["remote_dir"], meta["pid"], meta["claude_session"], meta["base_sha"], meta["wt"]) == (
        "n1", "/Users/node/work/runs/t1", 4242, "sess-1", env.base, str(env.wt))
    assert meta["siblings"] == ["demo-sib@" + env.sib_sha]
    assert "start t1:" in capsys.readouterr().out


def test_run_refuses_when_host_is_full_counting_foreign_codex(env):
    (env.sd / "probe.out").write_text(BASE_PROBE.replace(
        "PS\n", "RUN /Users/node/work/runs/old\nALIVE 1\nPID 7\nEXIT \nPS\n  900  1 05:00 node /x/bin/codex exec --skip-git-repo-check -m other -o /tmp/o.txt -\n"
        "  901  900 05:00 /x/vendor/codex exec --skip-git-repo-check -m other\n"))
    env.cl.HOST_LOAD_WAIT_S = 0
    with pytest.raises(SystemExit) as exc:
        env.cl.cmd_run(run_args(env))
    assert exc.value.code == 2
    assert not (env.home / "t1" / "run-meta.json").exists()
    assert len([e for e in ssh_log(env) if "tar -xf -" in e["cmd"]]) == 0
    env.cl.cmd_run(run_args(env, force=True))
    assert (env.home / "t1" / "run-meta.json").exists()


def test_run_unreachable_host_fails_before_any_write(env, capsys):
    (env.sd / "fail").write_text("1")
    with pytest.raises(SystemExit):
        env.cl.cmd_run(run_args(env))
    assert "cannot reach host n1" in capsys.readouterr().err
    assert not (env.home / "t1").exists()


def test_run_wait_prints_exit_line_with_local_worktree(env, capsys):
    (env.sd / "probe.out").write_text(BASE_PROBE)
    calls = {"n": 0}
    real = env.cl.ssh_run

    def ssh_run(h, cmd, stdin=None, timeout=30):
        if stdin and b"echo PS" in stdin and b"probe /Users/node/work/runs/t1 " in stdin:
            calls["n"] += 1
            body = "HOME /Users/node\nRUN /Users/node/work/runs/t1\nALIVE %d\nPID 4242\nEXIT %s\nPS\n" % (
                1 if calls["n"] == 1 else 0, "" if calls["n"] == 1 else "local codex t1 exit=3 wt=/Users/node/work/runs/t1/src/demo-demo dirty=2 end=1500")
            return subprocess.CompletedProcess([], 0, body.encode(), b"")
        return real(h, cmd, stdin, timeout)

    env.cl.ssh_run = ssh_run
    with pytest.raises(SystemExit) as exc:
        env.cl.cmd_run(run_args(env, wait=None))
    assert exc.value.code == 3
    out = capsys.readouterr().out
    assert "local codex t1 exit=3 wt=%s dirty=2 end=1500" % env.wt in out and "next: local-agents-run.py report t1 --repo demo" in out
    assert "local codex t1 exit=3 wt=%s dirty=2" % env.wt in (env.home / "t1" / "launch.log").read_text()
    events = [json.loads(p.read_text()) for p in sorted((env.tmp / "events").glob("*.json"))]
    assert [(e["kind"], e["run"]["state"], e["run"]["host"], e["run"]["task"]) for e in events] == [
        ("start", "running", "n1", "t1"), ("end", "failed", "n1", "t1")]
    assert not list((env.tmp / "events").glob(".*.tmp"))


def make_patch(env):
    """A node patch against base: one modified file, one new file, one binary file."""
    work = env.tmp / "nodecopy"
    subprocess.run(["git", "clone", "-q", str(env.repo), str(work)], check=True)
    (work / "a.txt").write_text("one\ntwo\n")
    (work / "new dir").mkdir()
    (work / "new dir" / "n.txt").write_text("new\n")
    (work / "b.bin").write_bytes(bytes(range(256)))
    git(work, "add", "-N", ".")
    return git(work, "diff", "--binary", env.base) + "\n"


def finish_remote(env, patch):
    (env.sd / "probe.out").write_text(
        "HOME /Users/node\nRUN /Users/node/work/runs/t1\nALIVE 0\nPID 4242\n"
        "EXIT local codex t1 exit=0 wt=/Users/node/work/runs/t1/src/demo-demo dirty=3 end=1500\nPS\n")
    (env.sd / "node.patch").write_text(patch)
    (env.sd / "files" / "events.jsonl").write_text('{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":3}}\n')
    (env.sd / "files" / "last-message.md").write_text("Files changed:\n- `a.txt`\n")


def report_args(env, **kw):
    return argparse.Namespace(repo="demo", task="t1", wt=kw.get("wt"), branch=None, repo_path=None, expect_sha256=kw.get("expect"))


def test_report_applies_only_the_verified_patch_and_retire_marks_the_run(env, capsys):
    env.cl.cmd_run(run_args(env))
    finish_remote(env, make_patch(env))
    with pytest.raises(SystemExit):
        env.cl.cmd_report(report_args(env, expect="0" * 64))
    assert "differs from the verified one" in capsys.readouterr().err and not (env.wt / "a.txt").exists()
    env.cl.cmd_retire(argparse.Namespace(repo="demo", task="t1", reason="rejected"))
    assert "rejected" in (env.home / "t1" / "RETIRED").read_text()


def test_report_applies_node_patch_to_new_worktree_and_is_idempotent(env, capsys):
    env.cl.cmd_run(run_args(env))
    finish_remote(env, make_patch(env))
    capsys.readouterr()
    env.cl.cmd_report(report_args(env))
    out = capsys.readouterr().out
    assert "applied node patch" in out and "exit: local codex t1 exit=0 wt=%s dirty=3" % env.wt in out
    assert (env.wt / "a.txt").read_text() == "one\ntwo\n" and (env.wt / "new dir" / "n.txt").read_text() == "new\n"
    assert (env.wt / "b.bin").read_bytes() == bytes(range(256))
    assert git(env.wt, "rev-parse", "--abbrev-ref", "HEAD") == "feat/x" and git(env.wt, "rev-parse", "HEAD") == env.base
    assert (env.home / "t1" / "events.jsonl").exists() and (env.home / "t1" / "last-message.md").exists()
    patch_cmd = next(e["cmd"] for e in ssh_log(env) if "git diff --binary" in e["cmd"])
    assert "git add -N ." in patch_cmd and "git diff --binary %s" % env.base in patch_cmd
    env.cl.cmd_report(report_args(env))
    assert "applied node patch" not in capsys.readouterr().out
    assert (env.wt / "a.txt").read_text() == "one\ntwo\n"


def test_report_refuses_dirty_worktree_and_wrong_base(env, capsys):
    env.cl.cmd_run(run_args(env))
    finish_remote(env, make_patch(env))
    git(env.repo, "worktree", "add", "-q", "-b", "feat/x", str(env.wt), env.base)
    (env.wt / "mine.txt").write_text("local work\n")
    with pytest.raises(SystemExit) as exc:
        env.cl.cmd_report(report_args(env))
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "not clean" in err and "mine.txt" in err and "node.patch" in err
    assert (env.wt / "a.txt").read_text() == "one\n"
    (env.wt / "mine.txt").unlink()
    git(env.wt, "checkout", "-q", "--orphan", "other")
    git(env.wt, "commit", "-q", "-m", "unrelated")
    with pytest.raises(SystemExit):
        env.cl.cmd_report(report_args(env))
    assert "does not descend from the run's base" in capsys.readouterr().err
    assert (env.wt / "a.txt").read_text() == "one\n"


def test_report_while_running_fetches_but_applies_nothing(env, capsys):
    env.cl.cmd_run(run_args(env))
    (env.sd / "probe.out").write_text("HOME /Users/node\nRUN /Users/node/work/runs/t1\nALIVE 1\nPID 4242\nEXIT \nPS\n")
    (env.sd / "files" / "events.jsonl").write_text("")
    env.cl.cmd_report(report_args(env))
    assert "state: RUNNING t1 (pid 4242" in capsys.readouterr().out
    assert not env.wt.exists()
    assert not any("git diff --binary" in e["cmd"] for e in ssh_log(env))


def write_cache(env, **host):
    ent = {"runs": {}, "other": [], "ok": True, "error": "", "checked_at": time.time() - 5, "attempt_at": time.time() - 5}
    ent.update(host)
    os.makedirs(env.cl.STATUS_CACHE, exist_ok=True)
    Path(env.cl.host_cache_path()).write_text(json.dumps({"v": 1, "hosts": {"n1": ent}}))


def snap(env):
    before = len(ssh_log(env))
    s = env.cl.status_snapshot()
    assert len(ssh_log(env)) == before
    return s


def test_status_reads_cache_without_ssh_and_shows_other_codex(env):
    env.cl.cmd_run(run_args(env))
    n = len(ssh_log(env))
    rdir = "/Users/node/work/runs/t1"
    write_cache(env, runs={rdir: {"alive": True, "pid": "4242", "exit": "", "size": 10, "changed": 4, "missing": False, "seen_at": time.time()}},
                other=[{"pid": 900, "etime": "05:00", "elapsed_s": 300, "cwd": "/x", "model": "o", "output": "o.txt"}])
    mirror = Path(env.cl.mirror_path("n1", rdir))
    mirror.parent.mkdir(parents=True)
    mirror.write_text('{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":3}}\n')
    s = snap(env)
    assert len(ssh_log(env)) == n
    r = next(r for r in s["runs"] if r["task"] == "t1")
    assert (r["state"], r["host"], r["pid"], r["changed_files"], r["host_fresh"], r["tokens"]["input_tokens"]) == ("running", "n1", 4242, 4, True, 10)
    assert s["hosts"][0]["state"] == "ok" and s["hosts"][0]["other_codex"][0]["pid"] == 900
    assert {"exit", "updated", "usage", "last_command", "filtered"} <= set(r)


def test_active_only_lists_a_running_node_run_that_has_no_local_process(env):
    env.cl.cmd_run(run_args(env))
    rdir = "/Users/node/work/runs/t1"
    write_cache(env, runs={rdir: {"alive": True, "pid": "4242", "exit": "", "size": 10, "changed": 4, "missing": False, "seen_at": time.time()}})
    runs = env.cl.status_snapshot(active_only=True)["runs"]
    assert [(r["task"], r["state"], r["host"]) for r in runs] == [("t1", "running", "n1")]


def test_status_marks_stale_and_unreachable_hosts(env):
    env.cl.cmd_run(run_args(env))
    write_cache(env, checked_at=time.time() - 900)
    s = snap(env)
    r = next(r for r in s["runs"] if r["task"] == "t1")
    assert s["hosts"][0]["state"] == "stale" and r["state"] == "running" and r["host_fresh"] is False
    write_cache(env, ok=False, error="ssh: connect timed out")
    s = snap(env)
    assert s["hosts"][0]["state"] == "unreachable" and "timed out" in s["hosts"][0]["error"]
    assert next(r for r in s["runs"] if r["task"] == "t1")["host_fresh"] is False
    Path(env.cl.host_cache_path()).unlink()
    assert snap(env)["hosts"][0]["state"] == "unknown"


def test_status_exited_run_uses_cached_exit_then_local_launch_log(env):
    env.cl.cmd_run(run_args(env))
    rdir = "/Users/node/work/runs/t1"
    write_cache(env, runs={rdir: {"alive": False, "pid": "4242", "exit": "local codex t1 exit=0 wt=/n dirty=2 end=%d" % int(time.time()),
                                  "size": 1, "changed": None, "missing": False, "seen_at": time.time()}})
    r = next(r for r in snap(env)["runs"] if r["task"] == "t1")
    assert (r["state"], r["exit"], r["changed_files"]) == ("done", 0, 2)
    assert [r["task"] for r in env.cl.status_snapshot(active_only=True)["runs"]] == []
    assert [r["task"] for r in env.cl.status_snapshot(session="other")["runs"]] == []
    assert [r["task"] for r in env.cl.status_snapshot(session="sess-1")["runs"]] == ["t1"]


def test_status_rerun_under_a_reused_task_name_is_running_not_the_old_exit(env):
    env.cl.cmd_run(run_args(env))
    _, tdir, _ = env.cl.task_paths("demo", "t1")
    with open(os.path.join(tdir, "launch.log"), "a") as f:
        f.write("local codex t1 exit=0 wt=/n dirty=1 end=%d\n" % (int(time.time()) - 7200))
    rdir = "/Users/node/work/runs/t1"
    write_cache(env, runs={rdir: {"alive": True, "pid": "4242", "exit": "", "size": 1, "changed": None, "missing": False, "seen_at": time.time()}})
    r = next(r for r in snap(env)["runs"] if r["task"] == "t1")
    assert (r["state"], r["exit"]) == ("running", None)
    write_cache(env, runs={})
    assert next(r for r in snap(env)["runs"] if r["task"] == "t1")["state"] == "running"
    old = {"alive": False, "pid": "1111", "exit": "local codex t1 exit=0 wt=/n dirty=1 end=%d" % (int(time.time()) - 7200),
           "size": 1, "changed": None, "missing": False, "seen_at": time.time()}
    write_cache(env, runs={rdir: old})
    assert next(r for r in snap(env)["runs"] if r["task"] == "t1")["state"] == "running"
    (env.sd / "probe.out").write_text("HOME /Users/node\nRUN %s\nALIVE 1\nPID 4242\nEXIT \nPS\n" % rdir)
    env.cl.refresh_hosts()
    assert rdir.encode() in ssh_log(env)[-1]["stdin"]
    with open(os.path.join(tdir, "launch.log"), "a") as f:
        f.write("local codex t1 exit=0 wt=/n dirty=1 end=%d\n" % int(time.time()))
    write_cache(env, runs={rdir: {"alive": True, "pid": "4242", "exit": "", "size": 1, "changed": None, "missing": False, "seen_at": time.time()}})
    assert next(r for r in snap(env)["runs"] if r["task"] == "t1")["state"] == "done"


def test_cmd_status_triggers_one_detached_refresh_and_never_calls_ssh(env, monkeypatch, capsys):
    popen = []
    monkeypatch.setattr(env.cl.subprocess, "Popen", lambda args, **kw: popen.append((args, kw)))
    ns = argparse.Namespace(json=True, active_only=False, session=None)
    env.cl.cmd_status(ns)
    env.cl.cmd_status(ns)
    assert len(popen) == 1 and popen[0][0][-1] == "hosts-refresh" and popen[0][1]["start_new_session"] is True
    assert ssh_log(env) == []
    assert json.loads(capsys.readouterr().out.splitlines()[0])["hosts"][0]["state"] == "unknown"
    os.remove(os.path.join(env.cl.STATUS_CACHE, "hosts-refresh.stamp"))
    write_cache(env)
    env.cl.cmd_status(ns)
    assert len(popen) == 1


def test_refresh_writes_cache_mirror_and_separates_foreign_codex(env):
    env.cl.cmd_run(run_args(env))
    rdir = "/Users/node/work/runs/t1"
    (env.sd / "files" / "events.jsonl").write_text('{"type":"thread.started","thread_id":"th-9"}\n')
    (env.sd / "probe.out").write_text(
        "HOME /Users/node\nNOW 1\nRUN %s\nALIVE 1\nPID 4242\nEXIT \nSIZE 50\nCHANGED 3\nPS\n"
        "  4300  4242 00:30 node /Users/node/codex/bin/codex exec --json -C %s/src/demo-demo -m m1\n"
        "  4301  4300 00:30 /v/codex exec --json -C %s/src/demo-demo -m m1\n"
        "  900  1 05:00 node /x/bin/codex exec --skip-git-repo-check -C /w/foreign -m gpt-x -o /o/last.txt -\n"
        "  901  900 05:00 /v/codex exec --skip-git-repo-check -m gpt-x\n" % (rdir, rdir, rdir))
    env.cl.refresh_hosts()
    c = json.loads(Path(env.cl.host_cache_path()).read_text())["hosts"]["n1"]
    assert c["ok"] is True and c["runs"][rdir]["changed"] == 3 and c["runs"][rdir]["alive"] is True
    assert [(o["pid"], o["cwd"], o["model"], o["output"]) for o in c["other"]] == [(900, "/w/foreign", "gpt-x", "last.txt")]
    assert "th-9" in Path(env.cl.mirror_path("n1", rdir)).read_text()
    assert "thread_id" in json.dumps(snap(env)["runs"][0]) and snap(env)["runs"][0]["thread_id"] == "th-9"
    (env.sd / "fail").write_text("1")
    env.cl.refresh_hosts()
    c = json.loads(Path(env.cl.host_cache_path()).read_text())["hosts"]["n1"]
    assert c["ok"] is False and "timed out" in c["error"] and c["runs"][rdir]["alive"] is True


def test_hosts_file_validation_and_absent_file(env, monkeypatch, tmp_path, capsys):
    good = env.cl.HOSTS_PATH
    monkeypatch.setattr(env.cl, "HOSTS_PATH", str(tmp_path / "none.json"))
    assert env.cl.load_hosts() == {}
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"x": {"ssh": "a", "codex": "c", "work_root": "w", "max_runs": 0}}))
    monkeypatch.setattr(env.cl, "HOSTS_PATH", str(bad))
    with pytest.raises(SystemExit):
        env.cl.load_hosts()
    assert "max_runs" in capsys.readouterr().err
    monkeypatch.setattr(env.cl, "HOSTS_PATH", good)
    with pytest.raises(SystemExit):
        env.cl.cmd_run(run_args(env, host="nope"))
    assert "unknown host 'nope'" in capsys.readouterr().err


def test_dry_run_with_host_writes_nothing_and_calls_no_ssh(env, capsys):
    env.cl.cmd_run(run_args(env, dry_run=True, sibling=["demo-sib@" + env.sib_sha[:7]]))
    out = capsys.readouterr().out
    assert "dry-run: task task-demo-t1" in out and "codex-stall-watch.py" in out
    assert ssh_log(env) == [] and not (env.home / "t1").exists()


def test_probe_script_exits_zero_when_no_codex_process_matches(env):
    script = env.cl.probe_script(env.cl.load_hosts()["n1"], [("/d", "r")], scan='"$HOME/x"/*/')
    assert script.rstrip().endswith("grep -v grep\nexit 0")
    r = subprocess.run(["bash", "-s"], input=script.replace("codex +exec ", "no-such-process-xyz "), capture_output=True, text=True)
    assert r.returncode == 0 and "RUN /d" in r.stdout and "MISSING" in r.stdout


def test_running_run_missing_from_a_fresh_cache_is_not_marked_fresh(env):
    env.cl.cmd_run(run_args(env))
    write_cache(env)
    r = next(r for r in snap(env)["runs"] if r["task"] == "t1")
    assert (r["state"], r["host_fresh"], r["changed_files"]) == ("running", False, None)


@pytest.fixture()
def webapp(env):
    env.cl.REPOS["webapp"] = {"home": str(env.home), "launcher": "local-impl.sh", "repo": str(env.repo),
                           "wt_parent": str(env.tmp / "wts"), "gh": "q/webapp", "mode": "web", "artifacts": [".venv"], "pg": True}
    real = os.path.realpath(env.home)
    (env.home / "t1-inputs").mkdir()
    (env.home / "t1-inputs" / "records.json").write_text("{}")
    env.body = "Read %s/t1-inputs/records.json and %s/t1-inputs/records.json." % (real, env.home)
    env.cl.records_store = lambda: (FakeRecords(env.home / "task-t1.md", env.body), SimpleNamespace(close=lambda: None))
    return env


def webapp_args(env, **kw):
    return run_args(env, repo="webapp", repo_path=None, **kw)


def test_webapp_run_ships_inputs_rewrites_paths_and_sets_origin_main(webapp):
    webapp.cl.cmd_run(webapp_args(webapp))
    log = ssh_log(webapp)
    files, _ = shipped(next(e for e in log if "tar -xf -" in e["cmd"]))
    assert files["inputs/records.json"] == b"{}"
    task = files["task.md"].decode()
    assert task == "Read /Users/node/work/runs/t1/inputs/records.json and /Users/node/work/runs/t1/inputs/records.json."
    assert (webapp.home / "task-t1.md").read_text() == webapp.body
    setup = next(e for e in log if e["stdin"].startswith(b"set -eu"))["stdin"].decode()
    assert "git -C src/demo-demo update-ref refs/remotes/origin/main %s" % webapp.base in setup
    prompt = files["prompt.txt"].decode()
    assert "python -m pytest -q -o addopts=" in prompt and "origin/main" in prompt and "/Users/node/work/runs/t1/inputs" in prompt
    assert "swift" not in prompt


def test_webapp_run_sh_syncs_environment_before_codex_and_demo_does_not(webapp):
    webapp.cl.cmd_run(webapp_args(webapp))
    run = shipped(next(e for e in ssh_log(webapp) if "tar -xf -" in e["cmd"]))[0]["run.sh"].decode()
    assert run.index("uv sync --frozen --extra dev --extra structure --extra charts") < run.index("codex exec")
    assert "TEST_PG_REQUIRED=1" in run and 'UV_CACHE_DIR="$NC/cache/uv"' in run and "/src/demo-demo/.venv/bin" in run
    assert "/Users/node/node-check/cache" in run and 'TEST_PG_DSN="postgresql+asyncpg://codex@127.0.0.1:$port/app_test"' in run
    assert run.index('pg_ctl -D "$D/pg" -w') < run.index("codex exec") < run.rindex("-m fast stop")
    other = webapp.cl.run_script(webapp.cl.load_hosts()["n1"], run_args(webapp), "/Users/node", "/Users/node/work/runs/t1", "demo-demo")
    assert "uv sync" not in other and "node-check" not in other and "inputs" not in other


def test_demo_run_ships_no_inputs_and_no_origin_ref(env):
    (env.home / "t1-inputs").mkdir()
    (env.home / "t1-inputs" / "x.txt").write_text("x")
    env.cl.cmd_run(run_args(env))
    log = ssh_log(env)
    files, _ = shipped(next(e for e in log if "tar -xf -" in e["cmd"]))
    assert not [n for n in files if n.startswith("inputs/")]
    assert "origin/main" not in next(e for e in log if e["stdin"].startswith(b"set -eu"))["stdin"].decode()


def test_webapp_sync_failure_ends_run_with_clear_status_and_no_codex(webapp):
    root = webapp.tmp / "node"
    rdir = root / "runs" / "t1"
    src = rdir / "src" / "demo-demo"
    src.mkdir(parents=True)
    (root / "node-check" / "tools" / "uvenv" / "bin").mkdir(parents=True)
    uv = root / "node-check" / "tools" / "uvenv" / "bin" / "uv"
    uv.write_text("#!/bin/bash\necho boom >&2\nexit 7\n")
    uv.chmod(0o755)
    marker = root / "codex-started"
    watch = root / "watch.py"
    watch.write_text("open(%r, 'w').close()\n" % str(marker))
    h = dict(webapp.cl.load_hosts()["n1"], stall_watch=str(watch), codex="/bin/true", path_prefix=[], env={})
    script = webapp.cl.run_script(h, run_args(webapp, repo="webapp"), str(root), str(rdir), "demo-demo")
    (rdir / "run.sh").write_text(script)
    (rdir / "prompt.txt").write_text("p")
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    r = subprocess.run(["bash", str(rdir / "run.sh")], env=dict(os.environ, HOME=str(root)), capture_output=True, text=True, timeout=60)
    assert r.returncode == 70
    assert not marker.exists()
    assert "environment setup failed (uv sync rc=7)" in (rdir / "stderr.log").read_text()
    assert "boom" in (rdir / "sync.log").read_text()
    status = (rdir / "exit-status").read_text()
    assert status.startswith("local codex t1 exit=70 wt=%s dirty=0 end=" % src)
    assert webapp.cl.exit_code_of(status) == 70 and (rdir / "events.jsonl").exists()
