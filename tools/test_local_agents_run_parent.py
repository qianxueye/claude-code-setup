"""Tests for the agent-collector links of `local-agents-run.py run`: dispatch_id, AGENT_PARENT_RUN_ID and AGENT_LABELS;
run: /usr/bin/python3 -m pytest -q test_local_agents_run_parent.py"""
import contextlib
import http.server
import json
import os
import shlex
import socket
import threading
import time
import urllib.parse

import pytest

from test_local_agents_run_generalize import args, cl, configure, fake_git, fake_records  # noqa: F401 (cl is a fixture)
from test_local_agents_run_hosts import env as node_env, run_args, shipped, ssh_log  # noqa: F401 (node_env is a fixture)


def closed_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return "http://127.0.0.1:%d" % port


@contextlib.contextmanager
def collector(body):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            data = (body(self.path) if callable(body) else body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield "http://127.0.0.1:%d" % srv.server_address[1], seen
    finally:
        srv.shutdown()
        srv.server_close()


def events(cl):
    d = cl.INFLIGHT_EVENTS
    return [json.load(open(os.path.join(d, n))) for n in sorted(os.listdir(d)) if n.endswith(".json")]


def test_escape_rule_keeps_ids_apart(cl):
    assert cl.collector_run_id("dispatch", "c", host="a:b") != cl.collector_run_id("dispatch", "b:c", host="a")
    assert cl.collector_run_id("dispatch", "c", host="a:b") == "dispatch:a%3Ab:c"
    assert cl.collector_run_id("dispatch", "b:c", host="a") == "dispatch:a:b%3Ac"
    assert cl.run_id_part("a%3Ab") == "a%253Ab"
    assert cl.collector_run_id("s", "x%3Ay", host="h") != cl.collector_run_id("s", "x:y", host="h")


def test_unreachable_collector_falls_back_to_local_rule_quickly(cl, monkeypatch):
    monkeypatch.setenv("AGENT_COLLECTOR_URL", closed_url())
    monkeypatch.setattr(cl.socket, "gethostname", lambda: "box.example.lan")
    t = time.time()
    assert cl.dispatch_run_id("d1") == "dispatch:box:d1"
    assert time.time() - t < 1


def test_bad_answer_falls_back(cl, monkeypatch):
    monkeypatch.setattr(cl.socket, "gethostname", lambda: "box")
    with collector("not json") as (url, _):
        monkeypatch.setenv("AGENT_COLLECTOR_URL", url)
        assert cl.dispatch_run_id("d1") == "dispatch:box:d1"
    with collector('{"run_id": ""}') as (url, _):
        monkeypatch.setenv("AGENT_COLLECTOR_URL", url)
        assert cl.dispatch_run_id("d1") == "dispatch:box:d1"


@pytest.mark.parametrize("rid", ["dispatch:h:d1\u0000", "dispatch:h:d1\nX=1", "dispatch:h:d1 ", "dispatch:h:d\ud8001",
                                 "dispatch:h:other", "claude-code:h:d1", "dispatch:h:" + "x" * 600 + ":d1"])
def test_malformed_or_foreign_run_id_falls_back(cl, monkeypatch, rid):
    monkeypatch.setattr(cl.socket, "gethostname", lambda: "box")
    with collector(json.dumps({"run_id": rid})) as (url, _):
        monkeypatch.setenv("AGENT_COLLECTOR_URL", url)
        assert cl.dispatch_run_id("d1") == "dispatch:box:d1"


def test_collector_answer_is_used(cl, monkeypatch):
    monkeypatch.setattr(cl.socket, "gethostname", lambda: "box")
    with collector('{"run_id": "dispatch:collector-host:d%3A1", "host": "collector-host"}') as (url, seen):
        monkeypatch.setenv("AGENT_COLLECTOR_URL", url + "/")
        assert cl.dispatch_run_id("d:1") == "dispatch:collector-host:d%3A1"
    path, _, query = seen[0].partition("?")
    assert path == "/v1/run-id" and urllib.parse.parse_qs(query) == {"source": ["dispatch"], "session_id": ["d:1"]}


def test_labels_are_sanitized_truncated_and_empty_entries_dropped(cl):
    assert cl.dispatch_labels("codex", "medium", "fix-1") == "engine=codex,effort=medium,task=fix-1"
    got = cl.dispatch_labels("pi", "", "a b,c=d/" + "x" * 40)
    assert got == "engine=pi,task=" + ("a-b-c-d/" + "x" * 40)[:32]
    for entry in got.split(","):
        k, v = entry.split("=", 1)
        assert cl.re.fullmatch(r"[a-z0-9_.-]{1,32}", k) and cl.re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,32}", v)
    assert cl.dispatch_labels(None, None, None) == ""


def test_report_run_adds_link_fields_and_keeps_old_keys(cl):
    meta = {"repo": "demo", "task": "t1", "branch": "b", "wt": "/w", "model": "m", "engine": "codex", "effort": "high", "base": "main",
            "started": "2026-12-11T00:00:00Z", "dispatch_id": "abc", "claude_session": "sess", "parent_run_id": "",
            "labels": "engine=codex,effort=high,task=t1"}
    cl.report_run("start", meta, state="running", pid=7)
    meta["parent_run_id"] = "claude-code:host:sess"
    cl.report_run("end", meta, state="done")
    start, end = events(cl)
    old = {"repo", "task", "branch", "wt", "model", "engine", "effort", "base", "host", "remote_dir", "pid", "started", "state", "updated"}
    assert old <= set(start["run"]) and old | {"elapsed_s"} <= set(end["run"])
    assert (start["kind"], start["run"]["dispatch_id"], start["run"]["claude_session"], start["run"]["labels"]) == (
        "start", "abc", "sess", "engine=codex,effort=high,task=t1")
    assert "parent_run_id" not in start["run"]
    assert end["run"]["dispatch_id"] == "abc" and end["run"]["parent_run_id"] == "claude-code:host:sess"


def test_local_launch_sets_child_env_and_drops_inherited_links(cl, tmp_path, monkeypatch):
    home, root, _ = configure(cl, tmp_path, monkeypatch)
    records = fake_records(cl, home, monkeypatch)
    records.record = {"data": {"body": "Inspect fixture source."}}
    fake_git(cl, root, monkeypatch)
    wt = tmp_path / "wt"
    wt.mkdir()
    dump = tmp_path / "child-env.json"
    launcher = home / "generic-impl.sh"
    launcher.write_text('#!/bin/sh\n# codex-stall-watch.py\npython3 -c "import json, os; json.dump(dict(os.environ), open(%r, \'w\'))"\n'
                        'echo "local codex fixture exit=0"\n' % str(dump))
    launcher.chmod(0o755)
    monkeypatch.setattr(cl, "worktree_checks", lambda *a: str(wt))
    monkeypatch.setattr(cl, "heads", lambda *a: {})
    monkeypatch.setattr(cl, "load_models", lambda: {"fixture-model": ["medium"]})
    monkeypatch.setattr(cl, "slot_lock", contextlib.nullcontext)
    monkeypatch.setattr(cl.socket, "gethostname", lambda: "box.local")
    monkeypatch.setenv("AGENT_COLLECTOR_URL", closed_url())
    monkeypatch.setenv("AGENT_RUN_ID", "claude-code:box:sess-1")
    monkeypatch.setenv("AGENT_PARENT_RUN_ID", "grandparent")
    monkeypatch.setenv("AGENT_LABELS", "inherited=1")
    with pytest.raises(SystemExit) as exc:
        cl.cmd_run(args(repo_path=str(root), base="main", branch="feature/value", kind=None, wt=str(wt), model="fixture-model",
                        effort="medium", web=False, android=False, dry_run=False, force=False, stall_sec=30))
    assert exc.value.code == 0
    meta = json.loads((home / "fixture" / "run-meta.json").read_text())
    assert len(meta["dispatch_id"]) == 32 and meta["parent_run_id"] == "claude-code:box:sess-1"
    child = json.loads(dump.read_text())
    assert child["AGENT_PARENT_RUN_ID"] == "dispatch:box:" + meta["dispatch_id"]
    assert child["AGENT_LABELS"] == meta["labels"] == "engine=codex,effort=medium,task=fixture"
    assert "AGENT_RUN_ID" not in child and child["WT_OVERRIDE"] == str(wt)
    start, end = events(cl)
    assert start["run"]["dispatch_id"] == end["run"]["dispatch_id"] == meta["dispatch_id"]
    assert start["run"]["parent_run_id"] == "claude-code:box:sess-1" and end["run"]["state"] == "done"


def test_launch_env_survives_a_failing_lookup(cl, monkeypatch):
    def boom(_):
        raise RuntimeError("no collector")
    monkeypatch.setattr(cl, "dispatch_run_id", boom)
    monkeypatch.setenv("AGENT_LABELS", "inherited=1")
    env = cl.launch_env({"X": "1"}, {"dispatch_id": "d", "labels": "engine=codex"})
    assert env["X"] == "1" and "AGENT_PARENT_RUN_ID" not in env and "AGENT_LABELS" not in env


def test_host_run_exports_child_env_in_run_sh(node_env, monkeypatch):
    env = node_env
    monkeypatch.setenv("AGENT_RUN_ID", "claude-code:box:sess-1")
    def answer(path):
        sid = urllib.parse.parse_qs(path.partition("?")[2])["session_id"][0]
        return json.dumps({"run_id": "dispatch:collector-host:" + sid, "host": "collector-host"})
    with collector(answer) as (url, seen):
        monkeypatch.setenv("AGENT_COLLECTOR_URL", url)
        env.cl.cmd_run(run_args(env))
    meta = json.loads((env.home / "t1" / "run-meta.json").read_text())
    assert urllib.parse.parse_qs(seen[0].partition("?")[2])["session_id"] == [meta["dispatch_id"]]
    assert meta["parent_run_id"] == "claude-code:box:sess-1" and meta["labels"] == "engine=codex,effort=medium,task=t1"
    files, _ = shipped(next(e for e in ssh_log(env) if "tar -xf -" in e["cmd"]))
    lines = files["run.sh"].decode().splitlines()
    i = next(n for n, line in enumerate(lines) if line.startswith("export AGENT_"))
    assert shlex.split(lines[i]) == ["export", "AGENT_LABELS=engine=codex,effort=medium,task=t1",
                                     "AGENT_PARENT_RUN_ID=dispatch:collector-host:" + meta["dispatch_id"]]
    assert i < next(n for n, line in enumerate(lines) if " exec --json " in line)
    assert lines[i - 1] == "unset AGENT_RUN_ID AGENT_PARENT_RUN_ID AGENT_LABELS"
    assert all("AGENT_RUN_ID" not in line for line in lines[:i - 1] + lines[i:])
    start = events(env.cl)[0]
    assert start["run"]["dispatch_id"] == meta["dispatch_id"] and start["run"]["claude_session"] == "sess-1"


def test_run_script_quotes_child_env(node_env):
    env = node_env
    h = env.cl.host_cfg("n1")
    script = env.cl.run_script(h, run_args(env), "/Users/node", "/Users/node/work/runs/t1", "demo-demo",
                               child_env={"AGENT_PARENT_RUN_ID": "a b'$(x)", "AGENT_LABELS": "task=t1"})
    line = next(line for line in script.splitlines() if line.startswith("export AGENT_"))
    assert shlex.split(line) == ["export", "AGENT_LABELS=task=t1", "AGENT_PARENT_RUN_ID=a b'$(x)"]
    bare = env.cl.run_script(h, run_args(env), "/Users/node", "/Users/node/work/runs/t1", "demo-demo").splitlines()
    assert not any(line.startswith("export AGENT_") for line in bare)
    # stale links from the node's own environment or an ssh-forwarded variable never reach the child
    unset = bare.index("unset AGENT_RUN_ID AGENT_PARENT_RUN_ID AGENT_LABELS")
    assert unset < next(n for n, line in enumerate(bare) if " exec --json " in line)
    assert unset > max(n for n, line in enumerate(bare) if line.startswith("export "))
