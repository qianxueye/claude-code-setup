"""Tests for node-check run records, node choice and targeted-pass markers; run with: python3 -m pytest -q tools/test_node_check_runs.py"""
import glob
import importlib.util
import json
import os
import subprocess
import sys
import time

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "node-check.py")
PASS_INFO = {"marker": ("exit", 0), "summary": "1 passed in 0.1s", "junit": None, "ssh_rc": 0}


class Holder:
    stdin = type("S", (), {"close": lambda self: None})()

    def wait(self):
        return 0


@pytest.fixture()
def nc(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("node_check_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-C", str(repo)] + args, check=True, capture_output=True)
    mod.repo = repo
    mod.runs = tmp_path / "runs"
    mod.seen = []
    monkeypatch.setattr(mod, "RUN_DIR", str(mod.runs))
    monkeypatch.setattr(mod, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(mod.cl, "load_hosts", lambda: {"node1": {"ssh": "x", "env": {}}})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-1")
    return mod


def records(nc):
    return [json.load(open(p)) for p in sorted(glob.glob(str(nc.runs / ("*-%d.json" % os.getpid()))))]


def drive(nc, monkeypatch, argv=("test", "--clean", "pytest", "tests/x.py"), info=PASS_INFO, tail=()):
    def acquire(hosts, want, wait_s, key):
        nc.seen.append(records(nc)[0].copy())
        return "node1", "/home/n", Holder(), 0

    def node_sync(*a, **k):
        nc.seen.append(records(nc)[0].copy())
        return "/w"

    monkeypatch.setattr(nc, "acquire", acquire)
    monkeypatch.setattr(nc, "node_sync", node_sync)
    monkeypatch.setattr(nc, "prune_wt", lambda *a, **k: None)
    monkeypatch.setattr(nc, "run_remote", lambda *a, **k: (0, list(tail), dict(info)))
    monkeypatch.setattr(sys, "argv", ["node-check", argv[0], "--worktree", str(nc.repo)] + list(argv[1:]))
    return nc.entry()


def test_waiting_running_done(nc, monkeypatch):
    assert drive(nc, monkeypatch) == 0
    waiting, running = nc.seen
    assert (waiting["state"], waiting["node"]) == ("waiting", None)
    assert (running["state"], running["node"]) == ("running", "node1")
    (done,) = records(nc)
    head = subprocess.run(["git", "-C", str(nc.repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert (done["state"], done["exit_code"], done["node"], done["cmd"]) == ("done", 0, "node1", "pytest")
    assert (done["head"], done["claude_session"], done["pid"], done["uncommitted"]) == (head, "sess-1", os.getpid(), False)
    assert done["finished_at"] >= done["node_at"] >= done["started_at"]
    assert done["deadline"] > done["started_at"] + 900
    assert done["summary"] == "PASS; pytest: 1 passed in 0.1s"


def test_session_id_comes_from_env(nc, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    drive(nc, monkeypatch)
    assert records(nc)[0]["claude_session"] == ""
    assert nc.seen[0]["claude_session"] == ""


def test_exit_through_fail_is_recorded(nc, monkeypatch, capsys):
    monkeypatch.setattr(nc, "acquire", lambda *a: nc.fail("no build node free", 3))
    monkeypatch.setattr(sys, "argv", ["node-check", "test", "--worktree", str(nc.repo), "--clean", "pytest", "x"])
    with pytest.raises(SystemExit) as e:
        nc.entry()
    assert e.value.code == 3
    assert capsys.readouterr().err == "node-check: no build node free\n"
    (rec,) = records(nc)
    assert (rec["state"], rec["exit_code"]) == ("done", 3)


def test_unwritable_record_dir_changes_nothing(nc, tmp_path, monkeypatch, capsys):
    assert drive(nc, monkeypatch) == 0
    good = capsys.readouterr()
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(nc, "RUN_DIR", str(blocker / "sub"))
    assert drive(nc, monkeypatch) == 0
    bad = capsys.readouterr()
    assert (bad.out.split("; log")[0], bad.err) == (good.out.split("; log")[0], good.err) and bad.out


def test_prune_removes_old_done_and_keeps_fresh(nc, monkeypatch):
    nc.runs.mkdir()
    now = time.time()
    for name, fin in (("old", now - 8 * 86400), ("fresh", now - 86400)):
        (nc.runs / (name + ".json")).write_text(json.dumps({"pid": 1, "started_at": fin - 5, "finished_at": fin, "state": "done"}))
    (nc.runs / "dead-old.json").write_text(json.dumps({"pid": 2 ** 22 + 12345, "started_at": now - 9 * 86400, "finished_at": None}))
    (nc.runs / "junk.json").write_text("{not json")
    drive(nc, monkeypatch)
    left = sorted(os.listdir(nc.runs))
    assert "old.json" not in left and "dead-old.json" not in left
    assert "fresh.json" in left and "junk.json" in left


def test_prune_does_not_need_codex_local_pid_helper(nc, monkeypatch):
    nc.runs.mkdir()
    monkeypatch.delattr(nc.cl, "pid_alive", raising=False)
    (nc.runs / "dead-old.json").write_text(json.dumps({"pid": 2 ** 22 + 12345, "started_at": time.time() - 9 * 86400, "finished_at": None}))
    drive(nc, monkeypatch)
    assert "dead-old.json" not in os.listdir(nc.runs)


class LockPopen:
    def __init__(self, argv, **kw):
        self.argv = argv
        self.stdout = type("O", (), {"readline": lambda s: b"LOCKED 0 /home/x\n"})()
        self.stdin = Holder.stdin

    def wait(self):
        return 0


@pytest.mark.parametrize("local", [False, True])
def test_load_gate_same_for_ssh_and_local_node(nc, monkeypatch, local):
    node = nc.LOCAL_NODE if local else "node1"
    hosts = {"node1": {"ssh": "x", "env": {}}, nc.LOCAL_NODE: nc.LOCAL_HOST}
    monkeypatch.setattr(nc, "MAX_LOAD", {node: 10.0})
    monkeypatch.setattr(nc.subprocess, "Popen", LockPopen)
    monkeypatch.setattr(nc.time, "sleep", lambda s: None)
    monkeypatch.setattr(nc, "probe_load", lambda n, h: (12.5 if n == node else 99.0, ""))
    with pytest.raises(SystemExit):
        nc.acquire(hosts, node, 0, "k")
    monkeypatch.setattr(nc, "probe_load", lambda n, h: (3.0, ""))
    assert nc.acquire(hosts, node, 0, "k")[0] == node


def test_local_node_runs_without_ssh_in_its_own_root(nc):
    h = nc.LOCAL_HOST
    assert nc.argv(h, "true")[-3:] == ["bash", "-c", "true"] and "ssh" not in nc.argv(h, "true")
    assert nc.LOCAL_NODE in nc.NODES and nc.nc_name(h) == "node-check-local"
    assert nc.load_all_hosts()[nc.LOCAL_NODE] is h
    assert nc.probe_load(nc.LOCAL_NODE, {nc.LOCAL_NODE: h})[0] >= 0
    assert nc.run(h, "echo $HOME").stdout.strip() == os.path.expanduser("~").encode()


def picked(nc, monkeypatch, loads, local_auto=False, cores=None):
    hosts = {"node1": {"ssh": "x", "env": {}}, "node2": {"ssh": "y", "env": {}}, nc.LOCAL_NODE: nc.LOCAL_HOST}
    monkeypatch.setattr(nc, "NODES", ("node1", "node2", nc.LOCAL_NODE))
    monkeypatch.setattr(nc, "LOCAL_AUTO", local_auto)
    monkeypatch.setattr(nc, "MAX_LOAD", {})
    monkeypatch.setattr(nc, "drained", lambda: set())
    monkeypatch.setattr(nc.subprocess, "Popen", LockPopen)
    monkeypatch.setattr(nc.time, "sleep", lambda s: None)

    def probe(n, h):
        if n in (cores or {}):
            nc.NCPU[n] = cores[n]
        return loads[n], ""

    monkeypatch.setattr(nc, "probe_load", probe)
    return nc.acquire(hosts, None, 0, "k")[0]


def test_automatic_pick_skips_a_remote_node_at_its_core_count(nc, monkeypatch):
    cores = {"node1": 8, "node2": 8}
    assert picked(nc, monkeypatch, {"node1": 8.0, "node2": 9.0, nc.LOCAL_NODE: 0.0}, True, cores) == nc.LOCAL_NODE
    assert picked(nc, monkeypatch, {"node1": 8.0, "node2": 7.9, nc.LOCAL_NODE: 0.0}, False, cores) == "node2"


def test_local_node_takes_no_automatic_work_unless_enabled(nc, monkeypatch):
    assert picked(nc, monkeypatch, {"node1": 5.0, "node2": 6.0, nc.LOCAL_NODE: 0.0}) == "node1"
    assert picked(nc, monkeypatch, {"node1": 5.0, "node2": 6.0, nc.LOCAL_NODE: 0.0}, local_auto=True) == nc.LOCAL_NODE


def test_probe_load_reads_the_remote_core_count(nc, monkeypatch):
    out = " 10:00  up 1 day, load averages: 3.50 3.00 2.00\n12\n"
    monkeypatch.setattr(nc.cl, "ssh_run", lambda h, c, timeout: subprocess.CompletedProcess(c, 0, out.encode(), b""))
    monkeypatch.setattr(nc.cl, "ssh_text", lambda r: r.stdout.decode())
    assert nc.probe_load("node1", {"node1": {"ssh": "x"}}) == (3.5, "")
    assert nc.NCPU["node1"] == 12


def markers(nc):
    common = subprocess.run(["git", "-C", str(nc.repo), "rev-parse", "--git-common-dir"], capture_output=True, text=True).stdout.strip()
    common = os.path.join(str(nc.repo), common) if not os.path.isabs(common) else common
    ok = os.listdir(os.path.join(common, "targeted-ok")) if os.path.isdir(os.path.join(common, "targeted-ok")) else []
    fail_root = os.path.join(common, "targeted-fail")
    red = [k for d in (os.listdir(fail_root) if os.path.isdir(fail_root) else []) for k in os.listdir(os.path.join(fail_root, d))]
    return ok, red


NONE_SELECTED = {"marker": ("exit", 0), "summary": "no tests ran in 0.1s", "junit": None, "ssh_rc": 0}


@pytest.mark.parametrize("argv,info,tail", [
    (("test", "--clean", "pytest", "--co", "tests/x.py"), NONE_SELECTED, ()),
    (("test", "--clean", "pytest", "tests/x.py"), dict(NONE_SELECTED, marker=("exit", 5)), ()),
    (("test", "--clean", "pytest", "-k", "nothing"), NONE_SELECTED, ()),
    (("test", "--clean", "pytest", "-k", "nothing"), dict(NONE_SELECTED, summary=None, junit=(0, 0, 0, 0)), ()),
    (("test", "--clean", "vitest", "src/none"), dict(NONE_SELECTED, marker=("exit", 1), summary=None), ("No test files found, exiting with code 1\n",)),
    (("test", "--clean", "vitest", "--passWithNoTests", "src/none"), dict(NONE_SELECTED, summary=None), ("No test files found, exiting with code 0\n",)),
    (("test", "--clean", "pytest", "tests/x.py"), dict(NONE_SELECTED, marker=None, ssh_rc=255), ()),
], ids=["collect-only", "exit-5", "none-selected-summary", "none-selected-junit", "vitest-no-file", "vitest-pass-with-no-tests",
        "connection-lost"])
def test_a_run_that_ran_no_test_writes_neither_marker(nc, monkeypatch, capsys, argv, info, tail):
    drive(nc, monkeypatch, argv, info, tail)
    assert markers(nc) == ([], [])
    assert "(unverified, not red)" in capsys.readouterr().out


def test_red_selection_withholds_the_pass_until_it_turns_green(nc, monkeypatch, capsys):
    failed = dict(PASS_INFO, marker=("exit", 1), summary="1 failed in 0.1s")
    other = ("test", "--clean", "pytest", "tests/y.py")
    assert drive(nc, monkeypatch) == 0
    assert len(markers(nc)[0]) == 1
    assert drive(nc, monkeypatch, other, failed) == 1
    assert markers(nc)[0] == [] and len(markers(nc)[1]) == 1
    assert "removed existing marker" in capsys.readouterr().out
    drive(nc, monkeypatch)
    assert markers(nc)[0] == [] and "still red" in capsys.readouterr().out
    drive(nc, monkeypatch, other)
    assert len(markers(nc)[0]) == 1 and markers(nc)[1] == []


def test_a_failure_recorded_while_a_pass_is_written_removes_the_pass(nc, tmp_path, monkeypatch):
    real = os.listdir
    calls = []

    def listdir(path):
        calls.append(path)
        if len(calls) == 1:  # the failing run writes its key right after the passing run's check
            os.makedirs(path, exist_ok=True)
            open(os.path.join(path, "other"), "w").close()
            return []
        return real(path)

    os.makedirs(tmp_path / "targeted-fail" / "abc")
    monkeypatch.setattr(nc.os, "listdir", listdir)
    lines = nc.record_targeted(str(tmp_path), "abc", "k1", "PASS", "1 passed")
    assert not (tmp_path / "targeted-ok" / "abc").exists() and "still red: other" in lines[0]


def test_vitest_selection_key_ignores_the_webadmin_prefix(nc, monkeypatch):
    vfail = dict(PASS_INFO, marker=("exit", 1), summary=None)
    drive(nc, monkeypatch, ("test", "--clean", "vitest", "webadmin/src/a.test.ts"), vfail)
    drive(nc, monkeypatch, ("test", "--clean", "vitest", "src/a.test.ts"), dict(PASS_INFO, summary=None))
    assert len(markers(nc)[0]) == 1 and markers(nc)[1] == []


def test_a_run_stopped_with_no_failure_is_not_red(nc, monkeypatch, capsys):
    mark = ("stalled", 0) if "stalled" in nc.RUNNER_MARK_RE.pattern else ("timeout", None)
    stopped = {"marker": mark, "summary": None, "junit": None, "ssh_rc": 124, "stall_sec": 5}
    assert drive(nc, monkeypatch, info=stopped) == 124
    assert markers(nc) == ([], [])
    assert "with no failure (unverified, not red)" in capsys.readouterr().out


def preflight_ok(nc):
    common = os.path.join(str(nc.repo), ".git", "preflight-ok")
    return os.listdir(common) if os.path.isdir(common) else []


@pytest.mark.parametrize("extra,recorded", [((), True), (("checkout changed during checks\n",), False)], ids=["over-cap", "drift"])
def test_preflight_refused_only_by_the_push_test_cap_records_the_head(nc, monkeypatch, extra, recorded):
    monkeypatch.setattr(nc, "preflight_phase", lambda top: "push")
    subprocess.run(["git", "-C", str(nc.repo), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    failed = {"marker": ("exit", 1), "summary": None, "junit": None, "ssh_rc": 1}
    drive(nc, monkeypatch, ("preflight",), failed, ("error: %s\n" % nc.OVER_CAP,) + extra)
    assert bool(preflight_ok(nc)) is recorded


def test_cap_message_outside_the_push_phase_records_nothing(nc, monkeypatch):
    subprocess.run(["git", "-C", str(nc.repo), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    failed = {"marker": ("exit", 1), "summary": None, "junit": None, "ssh_rc": 1}
    drive(nc, monkeypatch, ("preflight",), failed, ("error: %s\n" % nc.OVER_CAP,))
    assert preflight_ok(nc) == []


def test_post_merge_trap_keeps_the_scratch_postgres_cleanup(nc):
    trap = [l for l in nc.script_postmerge(["a.py"], ["b.py"]).splitlines() if "trap" in l]
    assert trap and all("pgstop" in l for l in trap)


def test_pg_ctl_socket_dir_is_quoted_for_its_inner_shell(nc):
    assert "-k '$pgd'" in nc.PG_SCRATCH


def test_dsn_variable_must_be_a_shell_name(nc, monkeypatch):
    monkeypatch.setattr(nc, "PG_DSN_VAR", "X;touch /tmp/p")
    with pytest.raises(SystemExit) as e:
        nc.script_preflight(str(nc.repo), ("true", "true", "false"), "abc")
    assert e.value.code == 2


def test_preflight_starts_a_scratch_postgres_under_the_configured_dsn_variable(nc):
    body = nc.script_preflight(str(nc.repo), ("true", "true", "false"), "abc")
    assert body.index("pgstart || exit 1") < body.index("run_preflight.py")
    assert 'export %s="postgresql+asyncpg://postgres@127.0.0.1:$port/app_test"' % nc.PG_DSN_VAR in body


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", os.path.abspath(__file__)]))
