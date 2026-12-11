"""node-check: 不按耗时停止检查，只在无输出且无 CPU 时由 --stall-sec 停止。"""
import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent / "node-check.py"


@pytest.fixture()
def nc():
    spec = importlib.util.spec_from_file_location("node_check_stall_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_runner(nc, tmp_path, stall, script):
    path = tmp_path / "nc_run.py"
    path.write_text(nc.RUNNER)
    p = subprocess.Popen([sys.executable, str(path), str(stall), "bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    t0 = time.time()
    try:
        out = p.stdout.read()
        rc = p.wait(60)
    finally:
        p.stdin.close()
        p.kill()
    return rc, out, time.time() - t0


def test_timeout_flag_is_refused(nc, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["node-check", "test", "--timeout", "5", "pytest", "tests/x.py"])
    with pytest.raises(SystemExit) as e:
        nc.main()
    assert e.value.code == 2
    assert "--timeout is refused" in capsys.readouterr().err


def test_runner_keeps_a_check_that_prints_past_stall_sec(nc, tmp_path):
    rc, out, took = run_runner(nc, tmp_path, 2, "for i in $(seq 1 14); do echo tick $i; sleep 0.5; done")
    assert took > 5 and rc == 0
    assert "tick 14" in out and "NC-RUNNER exit 0" in out and "stalled" not in out


def test_runner_keeps_a_silent_check_that_burns_cpu(nc, tmp_path):
    rc, out, took = run_runner(nc, tmp_path, 2, "python3 -c 'import time; e=time.time()+6\nwhile time.time()<e: pass'")
    assert took > 5 and rc == 0 and "NC-RUNNER exit 0" in out


def test_runner_stops_a_check_with_no_output_and_no_cpu(nc, tmp_path):
    rc, out, took = run_runner(nc, tmp_path, 2, "echo start; sleep 30")
    assert took < 15 and rc == 124
    assert "stalled: no output and no CPU for 2 s" in out and "NC-RUNNER stalled" in out
    assert "start" in out


def test_stalled_marker_gives_stalled_verdict(nc):
    info = {"marker": ("stalled", 0), "summary": None, "junit": None, "ssh_rc": 124, "stall_sec": 7}
    assert nc.verdict("pytest", info) == ("STALLED", "stalled: no output and no CPU for 7 s")
