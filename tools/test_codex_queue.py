"""codex-queue: FIFO drain, argument fidelity, slot retry, drop and failure states."""
import importlib.util
import json
import os
import stat

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_DIR"]
args = sys.argv[1:]
with open(os.path.join(d, "calls.jsonl"), "a") as f:
    f.write(json.dumps(args) + "\\n")
mode = open(os.path.join(d, "mode")).read().strip() if os.path.exists(os.path.join(d, "mode")) else ""
if "slot" in args and not os.path.exists(os.path.join(d, "slot-seen")):
    open(os.path.join(d, "slot-seen"), "w").close()
    sys.exit("error: 3 Codex runs active on h1 (limit 3) after waiting 1s: x; next: retry later")
if "boom" in args:
    print("first line", file=sys.stderr)
    sys.exit("error: boom happened")
"""


@pytest.fixture
def q(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("codex_queue", os.path.join(HERE, "codex-queue.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake = tmp_path / "fake-cl.py"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("FAKE_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "DIR", str(tmp_path / "q"))
    monkeypatch.setattr(mod, "CL", str(fake))
    monkeypatch.setattr(mod, "POLL_S", 0)
    return mod


def submit(q, *args, name=""):
    entry = q.enqueue("h1", name, list(args))
    return entry["id"]


def calls(tmp_path):
    return [json.loads(ln) for ln in (tmp_path / "calls.jsonl").read_text().splitlines()]


def states(q):
    return {e["id"]: e["state"] for e in q._read("h1")}


def test_fifo_and_arguments_reach_codex_local_unchanged(q, tmp_path):
    weird = "a b 'c' \"d\" $x"
    submit(q, "one", weird)
    submit(q, "two")
    q.cmd_drain(type("A", (), {"host": "h1"}))
    assert calls(tmp_path) == [["run", "--host", "h1", "one", weird], ["run", "--host", "h1", "two"]]
    assert set(states(q).values()) == {"launched"}


def test_no_free_slot_keeps_entry_queued_and_retries(q, tmp_path):
    a = submit(q, "slot")
    b = submit(q, "next")
    q.drain_once("h1")
    assert [c[3] for c in calls(tmp_path)] == ["slot", "slot", "next"]
    assert states(q) == {a: "launched", b: "launched"}


def test_dropped_entry_is_skipped(q, tmp_path):
    a = submit(q, "one")
    b = submit(q, "two")
    assert q._set("h1", a, state="dropped")
    q.drain_once("h1")
    assert [c[3] for c in calls(tmp_path)] == ["two"]
    assert states(q) == {a: "dropped", b: "launched"}


def test_other_failure_marks_failed_with_last_stderr_line(q):
    a = submit(q, "boom")
    q.drain_once("h1")
    e = q._read("h1")[0]
    assert (e["id"], e["state"], e["error"]) == (a, "failed", "error: boom happened")


def test_old_entry_expires_without_running(q, tmp_path, monkeypatch):
    submit(q, "one")
    monkeypatch.setattr(q, "MAX_AGE_S", -1)
    q.drain_once("h1")
    assert states(q) and set(states(q).values()) == {"expired"} and not (tmp_path / "calls.jsonl").exists()
