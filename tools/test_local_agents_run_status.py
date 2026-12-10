"""Self-test for `local-agents-run.py status` on fixture dirs; run with: /usr/bin/python3 -m pytest -q test_local_agents_run_status.py"""
import importlib.util
import json
import os
import subprocess
import time

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local-agents-run.py")
TASK = "t1"


@pytest.fixture()
def cl(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("local_agents_run_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    home = tmp_path / "home"
    home.mkdir()
    registry = tmp_path / "repos.json"
    registry.write_text(json.dumps({"webapp": dict(mod.REPOS["webapp"], home=str(home))}))
    monkeypatch.setattr(mod, "REGISTRY_PATH", str(registry))
    monkeypatch.setattr(mod, "REPOS", mod.load_registry())
    monkeypatch.setattr(mod, "STATUS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(mod, "INFLIGHT_EVENTS", str(tmp_path / "events"))
    monkeypatch.setattr(mod, "HOSTS_PATH", str(tmp_path / "no-hosts.json"))
    monkeypatch.setattr(mod, "SESSIONS_DIR", str(tmp_path / "sessions"))
    mod.ps_out = ""
    monkeypatch.setattr(mod, "sh", lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=mod.ps_out, stderr=""))
    mod.home = home
    return mod


def j(o):
    return json.dumps(o, separators=(",", ":")) + "\n"


def ev(kind, **kw):
    return j(dict(type=kind, **kw))


def item(done, typ, **kw):
    return j({"type": "item.completed" if done else "item.started", "item": dict(type=typ, **kw)})


def make_run(cl, task=TASK, events="", launch=None, stderr=None, started="2026-11-02T06:00:00Z"):
    d = cl.home / task
    d.mkdir()
    (d / "run-meta.json").write_text(json.dumps({"model": "m1", "effort": "high", "branch": "b", "base": "abc", "wt": "/w", "started": started}))
    (d / "events.jsonl").write_text(events)
    if launch:
        (d / "launch.log").write_text(launch)
    if stderr is not None:
        (d / "stderr.log").write_text(stderr)
    return d


BASE = (ev("thread.started", thread_id="th-1") + ev("turn.started")
        + item(True, "reasoning", text="thinking hard")
        + item(False, "command_execution", command="ls -l", aggregated_output="", exit_code=None)
        + item(True, "command_execution", command="ls -l", aggregated_output='SECRET "exit_code": 9', exit_code=1)
        + item(True, "agent_message", text="first line\nsecond")
        + ev("turn.completed", usage={"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3, "reasoning_output_tokens": 1}))


def run_of(cl, task=TASK):
    return next(r for r in cl.status_snapshot()["runs"] if r["task"] == task)


def test_running_with_fake_ps(cl):
    make_run(cl, events=BASE)
    cl.ps_out = ("  4242  01:02:03  node /opt/codex exec --json -C /w -m m1 --sandbox x -o %s/%s/last-message.md prompt\n"
                 % (cl.home, TASK))
    r = run_of(cl)
    assert (r["state"], r["pid"], r["elapsed_s"]) == ("running", 4242, 3723)
    assert (r["thread_id"], r["turns"], r["commands"], r["commands_nonzero"]) == ("th-1", 1, 1, 1)
    assert r["last_agent_message"] == "first line"
    assert r["last_kind"] == "command" and r["last_command"] == "ls -l" and r["last_reasoning"] == "thinking hard"
    assert r["tokens"]["input_tokens"] == 10
    assert "aggregated_output" not in json.dumps(cl.status_snapshot()) and "SECRET" not in json.dumps(cl.status_snapshot())


def test_finished_blocked_timeout_failed(cl):
    make_run(cl, "done1", BASE, launch="local codex done1 exit=0 head=x\n")
    make_run(cl, "tmo", BASE, launch="local codex tmo exit=142 head=x\n")
    make_run(cl, "bad", BASE, launch="local codex bad exit=3 head=x\n")
    make_run(cl, "blk", BASE, launch="local codex blk exit=0 head=x\n",
             stderr='ERROR symlinked writable roots are not supported\n')
    st = {r["task"]: (r["state"], r["exit"]) for r in cl.status_snapshot()["runs"]}
    assert st == {"done1": ("done", 0), "tmo": ("timeout", 142), "bad": ("failed", 3), "blk": ("blocked", 0)}


def test_old_finished_run_left_out(cl):
    d = make_run(cl, "old", BASE, launch="local codex old exit=0 head=x\n")
    old = time.time() - 3 * 86400
    os.utime(d / "events.jsonl", (old, old))
    assert cl.status_snapshot()["runs"] == []


def test_cache_incremental_and_rescan(cl):
    d = make_run(cl, events=BASE, launch="local codex t1 exit=0 head=x\n")
    p = str(d / "events.jsonl")
    c1 = cl.scan_events(p)
    assert (c1["commands"], c1["offset"]) == (1, os.path.getsize(p))
    more = item(True, "command_execution", command="pwd", aggregated_output="", exit_code=0)
    with open(p, "a") as f:
        f.write(more + '{"type":"item.completed","item":{"type":"command_exec')  # partial last line
    c2 = cl.scan_events(p)
    assert c2["commands"] == 2 and c2["offset"] == c1["offset"] + len(more) and c2["last_command"] == "pwd"
    with open(p, "a") as f:
        f.write('ution","command":"x","aggregated_output":"","exit_code":0}}\n')
    assert cl.scan_events(p)["commands"] == 3
    # cache is really used: a poisoned counter survives while the file is unchanged
    cache = os.path.join(cl.STATUS_CACHE, os.listdir(cl.STATUS_CACHE)[0])
    data = json.load(open(cache))
    data["commands"] = 99
    json.dump(data, open(cache, "w"))
    assert cl.scan_events(p)["commands"] == 99
    # shrink: rescan from 0
    open(p, "w").write(ev("thread.started", thread_id="th-2"))
    c3 = cl.scan_events(p)
    assert (c3["commands"], c3["thread_id"]) == (0, "th-2")


def test_session_filter(cl, tmp_path, monkeypatch, capsys):
    day = tmp_path / "sessions" / time.strftime("%Y/%m/%d")
    day.mkdir(parents=True)
    meta = {"type": "session_meta", "payload": {"id": "11111111-2222-3333-4444-555555555555", "cwd": "/a", "thread_source": "user"}}
    (day / "rollout-x-11111111-2222-3333-4444-555555555555.jsonl").write_text(j(meta))
    for name, sess in (("mine", "S1"), ("theirs", "S2"), ("legacy", None)):
        d = make_run(cl, name, BASE, launch="local codex %s exit=0 head=x\n" % name)
        m = json.loads((d / "run-meta.json").read_text())
        if sess:
            m["claude_session"] = sess
        (d / "run-meta.json").write_text(json.dumps(m))
    snap = cl.status_snapshot(session="S1")
    assert [r["task"] for r in snap["runs"]] == ["mine"] and snap["threads"] == []
    assert sorted(r["task"] for r in cl.status_snapshot()["runs"]) == ["legacy", "mine", "theirs"]
    assert len(cl.status_snapshot()["threads"]) == 1
    monkeypatch.setattr("sys.argv", [SRC, "status", "--json", "--session", "none-such"])
    cl.main()
    out = capsys.readouterr().out
    assert "threads" not in json.loads(out) and json.loads(out)["runs"] == []


def test_threads(cl, tmp_path):
    day = tmp_path / "sessions" / time.strftime("%Y/%m/%d")
    day.mkdir(parents=True)
    tid, run_tid = "11111111-2222-3333-4444-555555555555", "99999999-2222-3333-4444-555555555555"
    meta = {"type": "session_meta", "payload": {"id": tid, "cwd": "/a/proj", "originator": "Codex Desktop", "source": "vscode", "thread_source": "user"}}
    msg = {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "hello\nworld"}}
    (day / ("rollout-x-%s.jsonl" % tid)).write_text(j(meta) + j(msg))
    meta2 = {"type": "session_meta", "payload": {"id": run_tid, "cwd": "/b", "thread_source": "user"}}
    (day / ("rollout-y-%s.jsonl" % run_tid)).write_text(j(meta2))
    make_run(cl, events=ev("thread.started", thread_id=run_tid))
    th = cl.status_snapshot()["threads"]
    assert [(t["id"], t["cwd"], t["last_agent_message"], t["source"]) for t in th] == [(tid, "/a/proj", "hello", "Codex Desktop/vscode")]


def tc(total, last_in, window=1000):
    t = {"input_tokens": total, "cached_input_tokens": total // 2, "output_tokens": 7, "reasoning_output_tokens": 3, "total_tokens": total + 7}
    return j({"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": t, "last_token_usage": {"input_tokens": last_in}, "model_context_window": window}}})


def rollout(tmp_path, tid, parent=None, body=""):
    day = tmp_path / "sessions" / time.strftime("%Y/%m/%d")
    day.mkdir(parents=True, exist_ok=True)
    meta = {"id": tid, "cwd": "/a", "thread_source": "subagent" if parent else "user"}
    if parent:
        meta["parent_thread_id"] = parent
    f = day / ("rollout-x-%s.jsonl" % tid)
    f.write_text(j({"type": "session_meta", "payload": meta}) + body)
    return f


def test_usage_newest_wins_and_subagents_sum(cl, tmp_path):
    parent = "aaaaaaaa-0000-0000-0000-000000000001"
    make_run(cl, events=ev("thread.started", thread_id=parent))
    f = rollout(tmp_path, parent, body=tc(100, 40) + tc(300, 60))
    rollout(tmp_path, "bbbbbbbb-0000-0000-0000-000000000002", parent, tc(50, 5))
    rollout(tmp_path, "cccccccc-0000-0000-0000-000000000003", parent, tc(20, 5) + tc(30, 5))
    rollout(tmp_path, "dddddddd-0000-0000-0000-000000000004", "other-parent", tc(999, 5))
    r = run_of(cl)
    assert r["usage"] == {"input": 300, "cached_input": 150, "output": 7, "reasoning_output": 3, "total": 307,
                          "context_used": 60, "context_window": 1000}
    assert r["usage_subagents"] == {"count": 2, "input": 80, "cached_input": 40, "output": 14, "total": 94}
    with open(f, "a") as h:
        h.write(tc(500, 90))
    assert run_of(cl)["usage"]["input"] == 500 and run_of(cl)["usage"]["context_used"] == 90


def test_usage_null_without_rollout_keeps_event_tokens(cl):
    make_run(cl, events=BASE)
    r = run_of(cl)
    assert r["usage"] is None and r["usage_subagents"] is None and r["tokens"]["input_tokens"] == 10


def tcl(ts, rl):
    t = {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1, "reasoning_output_tokens": 0, "total_tokens": 2}
    return j({"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": rl, "info": {
        "total_token_usage": t, "last_token_usage": {"input_tokens": 1}, "model_context_window": 10}}})


def test_weekly_limit_secondary_newest_wins_and_without_session(cl, tmp_path):
    tid = "aaaaaaaa-0000-0000-0000-000000000009"
    d = make_run(cl, events=ev("thread.started", thread_id=tid))
    m = json.loads((d / "run-meta.json").read_text())
    m["claude_session"] = "S1"
    (d / "run-meta.json").write_text(json.dumps(m))
    five = {"used_percent": 80.0, "window_minutes": 300, "resets_at": 1}
    old = {"limit_id": "codex", "plan_type": "pro", "primary": {"used_percent": 5.0, "window_minutes": 10080, "resets_at": 100}, "secondary": None}
    new = {"limit_id": "codex", "plan_type": "pro", "primary": five, "credits": {"has_credits": True, "unlimited": False, "balance": "62275.16"},
           "secondary": {"used_percent": 21.0, "window_minutes": 10080, "resets_at": 200}}
    only5 = {"limit_id": "codex", "primary": five, "secondary": None}
    rollout(tmp_path, tid, body=tcl("2026-11-02T01:00:00Z", old) + tcl("2026-11-02T02:00:00Z", new) + tcl("2026-11-02T03:00:00Z", only5))
    for snap in (cl.status_snapshot(session="S1"), cl.status_snapshot()):
        for w in (snap["limits"]["weekly"], snap["limits"]["five_hour"]):
            assert w.pop("resets_label")
        assert snap["limits"] == {"plan": "pro", "observed_at": 1793588400, "credits": {"has_credits": True, "unlimited": False, "balance": 62275.16},
                                  "weekly": {"used_percent": 21.0, "resets_at": 200, "window_minutes": 10080},
                                  "five_hour": {"used_percent": 80.0, "resets_at": 1, "window_minutes": 300}}


def test_weekly_limit_null_without_event(cl):
    make_run(cl, events=BASE)
    assert cl.status_snapshot()["limits"] is None


def test_maxsec_duration_and_git_ttl(cl, tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "STATUS_RECENT_S", 10 ** 9)
    wt = tmp_path / "wt"
    wt.mkdir()
    fake = tmp_path / "fakegit"
    counter = tmp_path / "calls"
    fake.write_text("#!/bin/sh\necho x >> %s\nprintf ' M a\\n?? b\\n'\n" % counter)
    fake.chmod(0o755)
    monkeypatch.setattr(cl, "GIT", str(fake))
    d = make_run(cl, "live", BASE, started="2026-11-02T06:00:00Z")
    m = json.loads((d / "run-meta.json").read_text())
    m.update(maxsec=5400, wt=str(wt))
    (d / "run-meta.json").write_text(json.dumps(m))
    cl.ps_out = "  4242  00:10:00  node /opt/codex exec --json -C %s -m m1 --sandbox x -o %s/live/last-message.md p\n" % (wt, cl.home)
    r = run_of(cl, "live")
    assert (r["maxsec"], r["elapsed_s"], r["changed_files"]) == (5400, 600, 2)
    run_of(cl, "live")
    assert len(counter.read_text().split()) == 1  # second call served from the 30 s cache
    cl.ps_out = ""
    done = make_run(cl, "fin", BASE, launch="local codex fin exit=0 head=x\n", started="2026-11-02T06:00:00Z")
    end = time.mktime(time.strptime("2026-11-02T06:41:00", "%Y-%m-%dT%H:%M:%S")) - time.timezone
    os.utime(done / "events.jsonl", (end, end))
    f = run_of(cl, "fin")
    assert (f["elapsed_s"], f["changed_files"]) == (41 * 60, None)
    assert len(counter.read_text().split()) == 1  # finished runs never run git


def test_git_missing_wt_and_error(cl, tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "GIT", str(tmp_path / "nope"))
    assert cl.changed_files("", 1.0) is None
    assert cl.changed_files(str(tmp_path / "absent"), 1.0) is None
    assert cl.changed_files(str(tmp_path), 1.0) is None


def write_check(cl, name, **over):
    now = time.time()
    rec = {"v": 1, "claude_session": "sess-1", "pid": os.getpid(), "cmd": "pytest", "worktree": "/w/x", "head": "a" * 40,
           "uncommitted": False, "state": "running", "node": "node-1", "started_at": now - 90, "node_at": now - 60,
           "finished_at": None, "deadline": now + 3000, "exit_code": None, "summary": "", "log": "/l"}
    rec.update(over)
    d = cl.NODE_RUNS_DIR
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name + ".json"), "w") as f:
        json.dump(rec, f)


def test_node_checks_lists_only_live_records_of_this_session(cl, tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "NODE_RUNS_DIR", str(tmp_path / "nc-runs"))
    write_check(cl, "mine")
    write_check(cl, "waiting", state="waiting", node=None, cmd="vitest")
    write_check(cl, "other", claude_session="sess-2")
    write_check(cl, "dead", pid=2 ** 22 + 12345)
    write_check(cl, "late", deadline=time.time() - 1)
    write_check(cl, "done", state="done", finished_at=time.time())
    write_check(cl, "shape", head=None)
    (tmp_path / "nc-runs" / "bad.json").write_text("{nope")
    (tmp_path / "nc-runs" / "list.json").write_text("[1]")
    got = cl.status_snapshot(session="sess-1")["node_checks"]
    assert sorted((c["cmd"], c["node"]) for c in got) == [("pytest", "node-1"), ("vitest", None)]
    assert all(85 <= c["elapsed_s"] <= 95 for c in got)
    both = cl.status_snapshot()["node_checks"]
    assert len(both) == 3 and {c["claude_session"] for c in both} == {"sess-1", "sess-2"}


def test_node_checks_empty_when_dir_missing(cl, tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "NODE_RUNS_DIR", str(tmp_path / "absent"))
    assert cl.status_snapshot(session="sess-1")["node_checks"] == []
