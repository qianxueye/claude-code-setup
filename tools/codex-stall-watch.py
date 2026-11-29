#!/usr/bin/python3
"""Run a command in its own process group and stop it when its events file and group CPU time both stand still."""
import argparse
import os
import signal
import subprocess
import sys
import time


def cpu_seconds(pgid):
    """Summed CPU time of every process in the group, from `ps -axo pgid=,time=` (macOS M:SS.hh, H:MM:SS, D-HH:MM:SS)."""
    out = subprocess.run(["ps", "-axo", "pgid=,time="], capture_output=True, text=True).stdout
    total = 0.0
    for line in out.splitlines():
        f = line.split()
        if len(f) != 2 or f[0] != str(pgid):
            continue
        days, _, rest = f[1].rpartition("-")
        secs = 0.0
        for part in rest.split(":"):
            secs = secs * 60 + float(part)
        total += secs + (int(days) * 86400 if days else 0)
    return total


def signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def main():
    ap = argparse.ArgumentParser(usage="codex-stall-watch.py --events FILE --stall-sec N -- cmd args...")
    ap.add_argument("--events", required=True)
    ap.add_argument("--stall-sec", type=int, required=True)
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd or a.stall_sec <= 0:
        ap.error("need a command and a positive --stall-sec")
    try:
        proc = subprocess.Popen(cmd, start_new_session=True)
    except OSError as e:
        print("codex-stall-watch: cannot start %s: %s" % (cmd[0], e), file=sys.stderr)
        return 127
    pgid = proc.pid
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda n, _f: signal_group(pgid, n))

    def events_state():
        try:
            st = os.stat(a.events)
            return (st.st_size, st.st_mtime_ns)
        except OSError:
            return None

    interval = min(60.0, a.stall_sec / 5.0)
    last = (events_state(), cpu_seconds(pgid))
    last_change = time.monotonic()
    stalled = False
    while proc.poll() is None:
        try:
            proc.wait(timeout=interval)
        except subprocess.TimeoutExpired:
            pass
        if proc.poll() is not None:
            break
        cur = (events_state(), cpu_seconds(pgid))
        now = time.monotonic()
        if cur != last:
            last, last_change = cur, now
        elif now - last_change >= a.stall_sec:
            stalled = True
            print("codex-stall-watch: stalled: no events and no CPU for %d s" % a.stall_sec, file=sys.stderr, flush=True)
            signal_group(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            break
    signal_group(pgid, signal.SIGKILL)
    rc = proc.wait()
    if stalled:
        return 124
    return 128 - rc if rc < 0 else rc


if __name__ == "__main__":
    sys.exit(main())
