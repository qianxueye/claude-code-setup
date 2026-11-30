"""Dispatch Stop guard: refuses a dispatcher's stop only while slots are free, queue items wait and nobody dispatched."""
import importlib.util
import json
import os
import time

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def guard(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("dispatch_stop_guard", os.path.join(HERE, "dispatch-stop-guard.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for name in ("STATE", "HOLD", "REPORT", "RATE", "LOG"):
        monkeypatch.setattr(mod, name, str(tmp_path / name.lower()))
    monkeypatch.setattr(mod, "STATE_DIR", str(tmp_path))
    return mod


def write(path, obj):
    with open(path, "w") as fh:
        json.dump(obj, fh)


def report(mod, now, free, nxt, age_min=1):
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - age_min * 60))
    write(mod.REPORT, {"at": at, "free": free, "next": nxt})


def test_blocks_registered_session_when_slots_free_and_idle(guard):
    now = time.time()
    guard.note_dispatch("S1", now=now - 20 * 60)
    report(guard, now, {"mac-p02": 3, "local": 0}, 37)
    reason = guard.stop_reason({"session_id": "S1"}, now=now)
    assert reason and "mac-p02 3" in reason and "37 queue items" in reason


def test_stale_watch_report_still_blocks(guard):
    now = time.time()
    guard.note_dispatch("S1", now=now - 20 * 60)
    report(guard, now, {"local": 2}, 5, age_min=60)
    assert "60 min old" in guard.stop_reason({"session_id": "S1"}, now=now)


@pytest.mark.parametrize("case", ["stop_hook_active", "unregistered", "recent", "full", "no_next", "hold", "week99"])
def test_allows_stop(guard, case):
    now = time.time()
    guard.note_dispatch("S1", now=now - (5 if case == "recent" else 20) * 60)
    report(guard, now, {} if case == "full" else {"mac-p03": 2}, 0 if case == "no_next" else 5,
           age_min=60 if case == "stale" else 1)
    if case == "hold":
        open(guard.HOLD, "w").close()
    if case == "week99":
        write(guard.RATE, {"rate_limits": {"seven_day": {"used_percentage": 99}}})
    payload = {"session_id": "S2" if case == "unregistered" else "S1", "stop_hook_active": case == "stop_hook_active"}
    assert guard.stop_reason(payload, now=now) is None


def test_heartbeat_wakes_after_long_idle(guard, capsys):
    now = time.time()
    guard.note_dispatch("S1", now=now - 45 * 60)
    report(guard, now, {"local": 2}, 4)
    write(os.path.join(guard.STATE_DIR, "dispatcher-sessions.json"), {"sessions": ["local_x"]})
    guard.heartbeat()
    out = capsys.readouterr().out
    assert out.startswith("WAKE free=local:2 next=4") and "local_x" in out


def test_a_message_registers_the_session_but_does_not_reset_the_idle_clock(guard):
    now = time.time()
    guard.note_dispatch("", via="launcher run", now=now - 30 * 60)
    guard.note_dispatch("S1", via="message", now=now - 60, refresh=False)
    report(guard, now, {"local": 2}, 5)
    assert guard.stop_reason({"session_id": "S1"}, now=now) is not None


def test_an_uncollected_run_blocks_even_with_full_slots_but_never_started_does_not(guard):
    now = time.time()
    guard.note_dispatch("S1", now=now - 60)
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    write(guard.REPORT, {"at": at, "free": {}, "next": 0, "uncollected": [
        {"task": "r1", "branch": "fix/x", "min": 20}, {"task": "t0", "branch": "(never started)", "min": 90}]})
    reason = guard.stop_reason({"session_id": "S1"}, now=now)
    assert reason and "r1" in reason and "t0" not in reason
    write(guard.REPORT, {"at": at, "free": {}, "next": 0, "uncollected": [{"task": "r2", "branch": "fix/y", "min": 3}]})
    assert guard.stop_reason({"session_id": "S1"}, now=now) is None


def test_the_same_uncollected_snapshot_refuses_only_once(guard):
    now = time.time()
    guard.note_dispatch("S1", now=now - 60)
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    write(guard.REPORT, {"at": at, "free": {}, "next": 0, "uncollected": [{"task": "r1", "branch": "fix/x", "min": 20}]})
    assert guard.stop_reason({"session_id": "S1"}, now=now)
    assert guard.stop_reason({"session_id": "S1"}, now=now) is None


def test_a_run_committed_after_the_report_is_not_owed(guard, monkeypatch):
    now = time.time()
    guard.note_dispatch("S1", now=now - 60)
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))
    write(guard.REPORT, {"at": at, "free": {}, "next": 0, "uncollected": [{"task": "r1", "branch": "fix/x", "min": 20}]})
    monkeypatch.setattr(guard, "_committed_since", lambda branch, ended: True)
    assert guard.stop_reason({"session_id": "S1"}, now=now) is None
