#!/usr/bin/env python3
"""Keep a dispatching session from going idle while worker slots are free and queue items wait.

Used three ways: imported by the Stop hook (stop_reason), called by a launcher or pre-dispatch hook on each
dispatch (note_dispatch), and read by the work-owed waker (owed) to wake the dispatch owner.
Paths: DISPATCH_GUARD_STATE_DIR, DISPATCH_GUARD_REPORT, DISPATCH_GUARD_RATE_FILE, DISPATCH_GUARD_LOG.
"""
from __future__ import annotations

import datetime
import json
import os
import sys
import time

HOME = os.path.expanduser("~")
STATE_DIR = os.environ.get("DISPATCH_GUARD_STATE_DIR") or HOME + "/.claude/dispatch-guard"
STATE = STATE_DIR + "/dispatch-state.json"
HOLD = STATE_DIR + "/HOLD-DISPATCH"
REPORT = os.environ.get("DISPATCH_GUARD_REPORT") or HOME + "/.claude/dispatch-guard/watch.report.json"
RATE = os.environ.get("DISPATCH_GUARD_RATE_FILE") or HOME + "/.claude/rate-limits.json"
LOG = os.environ.get("DISPATCH_GUARD_LOG") or HOME + "/.claude/hooks/dispatch-stop-guard.log"
IDLE_MIN = 15  # plain configuration: minutes without any dispatch before a stop is refused
UNCOLLECTED_BLOCK_MIN = 15  # plain configuration: minutes a finished run may wait for collection before a stop is refused
REGISTERED_H = 48  # plain configuration: a session counts as a dispatcher this long after its last dispatch
REPORT_STALE_MIN = 40  # the watch runs every 15 min; an older report is not judged
WEEK_STOP_PCT = 99  # wind down only at 99% of the weekly limit

def _load(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def _log(line):
    try:
        with open(LOG, "a") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + line + "\n")
    except OSError:
        pass


def note_dispatch(session_id="", via="", now=None, refresh=True):
    """Register the session as a dispatcher; only a real slot fill (refresh) moves the last-dispatch time."""
    now = now or time.time()
    st = _load(STATE, {})
    if not isinstance(st, dict):
        st = {}
    sessions = st.get("sessions") if isinstance(st.get("sessions"), dict) else {}
    if session_id:
        sessions[session_id] = now
    st["sessions"] = {k: v for k, v in sessions.items() if now - v < REGISTERED_H * 3600}
    if refresh:
        st.update(last=now, via=via)
    try:
        _save(STATE, st)
    except OSError:
        pass


class StateUnreadable(OSError):
    """STATE exists but cannot be read as a JSON object."""


def owed(now, idle_min):
    """(free slots, ready count, idle minutes) when dispatch is owed, else None.

    Raises StateUnreadable rather than reading an unreadable STATE as "never dispatched", also while dispatch is held."""
    try:
        with open(STATE) as fh:
            st = json.load(fh)
    except FileNotFoundError:
        st = {}
    except (OSError, ValueError) as e:
        raise StateUnreadable(STATE) from e
    if not isinstance(st, dict):
        raise StateUnreadable(STATE)
    if os.path.exists(HOLD):
        return None
    pct = (((_load(RATE, {}) or {}).get("rate_limits") or {}).get("seven_day") or {}).get("used_percentage")
    if isinstance(pct, (int, float)) and pct >= WEEK_STOP_PCT:
        return None
    last = st.get("last") or 0
    if now - last < idle_min * 60:
        return None
    idle = int((now - last) / 60) if last else None
    rep = _load(REPORT, None)
    try:
        at = datetime.datetime.strptime(rep["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except (KeyError, ValueError, TypeError):
        at = 0
    if now - at > REPORT_STALE_MIN * 60:
        return {}, 0, idle, int((now - at) / 60) if at else None  # a dead watch must not silence the guard
    free = {k: v for k, v in (rep.get("free") or {}).items() if isinstance(v, int) and v > 0}
    nxt = rep.get("next") or 0
    if not free or not nxt:
        return None
    return free, nxt, idle, None


def uncollected(now):
    """Finished runs left uncollected for UNCOLLECTED_BLOCK_MIN or more, from a fresh report; never-started tasks excluded."""
    if os.path.exists(HOLD):
        return []
    rep = _load(REPORT, None)
    try:
        at = datetime.datetime.strptime(rep["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except (KeyError, ValueError, TypeError):
        return []
    if now - at > REPORT_STALE_MIN * 60:
        return []
    extra = int((now - at) / 60)
    late = [u for u in rep.get("uncollected") or []
            if u.get("branch") != "(never started)" and int(u.get("min") or 0) + extra >= UNCOLLECTED_BLOCK_MIN]
    return [(u.get("task", "?"), int(u.get("min") or 0) + extra) for u in late
            if not _committed_since(u.get("branch"), at - int(u.get("min") or 0) * 60)]


def _committed_since(branch, ended):
    """True when the branch tip is newer than the run's end, i.e. the run was collected after the report."""
    repo = os.environ.get("DISPATCH_GUARD_REPO", "")
    if not repo or not branch:
        return False
    import subprocess
    try:
        out = subprocess.run(["git", "-C", repo, "log", "-1", "--format=%ct", "refs/heads/" + branch],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        return out.isdigit() and int(out) >= ended
    except Exception:
        return False


def stop_reason(payload, now=None):
    """Reason to refuse this stop, or None: the dispatch and collection checks, then the rdispatch gate."""
    reasons = [_dispatch_reason(payload, now)]
    try:
        reasons.append(_remote_dispatch_reason(payload))
    except Exception as e:  # noqa: BLE001 - the rdispatch gate fails open
        _log("remote dispatch check error %s" % str(e)[:150])
    try:
        reasons.append(_snapshot_reason(payload))
    except Exception as e:  # noqa: BLE001 - the snapshot gate fails open
        _log("snapshot check error %s" % str(e)[:150])
    return "\n\n".join(r for r in reasons if r) or None


def _snapshot_reason(payload):
    """Coordinator end-of-turn gate: in-flight work the state snapshot does not name; refuses once per distinct set, only when stop_refuse is true."""
    import hashlib
    import importlib.util
    path = os.path.join(HOME, ".claude/tools/session-state.py")
    sid = payload.get("session_id") or ""
    if not sid or not os.path.exists(path):
        return None
    spec = importlib.util.spec_from_file_location("session_state", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    c = mod.cfg()
    if c["role"] not in mod.role_of(sid, c):
        return None
    items = mod.refusable(mod.check())
    if not items:
        return None
    if c.get("stop_refuse") is not True:
        _log("would-refuse snapshot session=%s items=%s" % (sid, "; ".join(items)[:300]))
        return None
    if payload.get("stop_hook_active"):
        return None
    key = hashlib.sha1("|".join(sorted(items)).encode()).hexdigest()[:16]
    st = _load(STATE, {}) or {}
    if (st.get("snapshot_block") or {}).get(sid) == key:
        return None
    st.setdefault("snapshot_block", {})[sid] = key
    try:
        _save(STATE, st)
    except OSError:
        pass
    _log("block session=%s snapshot=%s" % (sid, "; ".join(items)[:300]))
    return ("State snapshot does not name in-flight work: %s. Before ending this turn, add or update the snapshot items with "
            "`session-state.py set <n> <text>` (or collect the run); this stop is refused once per distinct set." % "; ".join(items))


def _remote_dispatch_reason(payload):
    """rdispatch end-of-turn gate (orphans, unacknowledged handbacks); an absent guard file means no refusal."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote-dispatch-guard.py")
    if not os.path.exists(path) or "PYTEST_CURRENT_TEST" in os.environ and not os.environ.get("RDISPATCH_STATE"):
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location("remote_dispatch_guard", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.stop_reason(payload)


def _dispatch_reason(payload, now=None):
    """Dispatch and collection refusal; refuses at most once per stop so a turn can always end."""
    now = now or time.time()
    if payload.get("stop_hook_active"):
        return None
    sid = payload.get("session_id") or ""
    st = _load(STATE, {})
    if not isinstance(st, dict):  # same exit as an unreadable STATE in owed(); the rdispatch gate still runs
        _log("dispatch state unreadable; dispatch check passed for session=%s" % sid)
        return None
    seen = (st.get("sessions") or {}).get(sid)
    if not seen or now - seen > REGISTERED_H * 3600:
        return None
    late = uncollected(now)
    if late:
        key = "%s|%s|%s" % (sid, (_load(REPORT, {}) or {}).get("at"), ",".join(sorted(t for t, _ in late)))
        fresh = _load(STATE, {})
        st = fresh if isinstance(fresh, dict) else st
        if st.get("last_collect_block") == key:
            late = []  # already refused once on this report snapshot; the next watch run re-checks live state
        else:
            st["last_collect_block"] = key
            try:
                _save(STATE, st)
            except OSError:
                pass
    if late:
        _log("block session=%s uncollected=%s" % (sid, ",".join(t for t, _ in late)))
        return ("Collection owed: finished worker runs with no commit since they ended: %s. Before ending this turn, "
                "collect them (review the diff, commit, start the land) or hand each one to its owner by name."
                % "; ".join("%s %d min" % tm for tm in late))
    try:
        o = owed(now, IDLE_MIN)
    except StateUnreadable:  # an unknown state cannot prove idleness; the waker keeps chasing it
        _log("dispatch state unreadable; dispatch check passed for session=%s" % sid)
        return None
    if not o:
        return None
    free, nxt, idle, stale = o
    if not free:
        _log("block session=%s watch-stale=%s idle=%s" % (sid, stale, idle))
        return ("Dispatch check: the watch report is %s min old and nothing was dispatched for %s min. "
                "Regenerate the report, find out why the watch stopped, "
                "then fill any free worker slots from the ready queue items before ending this turn."
                % (stale if stale is not None else "?", idle if idle is not None else "?"))
    slots = ", ".join("%s %d" % kv for kv in sorted(free.items()))
    _log("block session=%s free=%s next=%d idle=%s" % (sid, slots, nxt, idle))
    return ("Dispatch owed: %d free worker slots (%s), %d queue items ready, no dispatch for %s min. "
            "Before ending this turn, fill the free slots from the ready items in queue order. "
            "Waiting branches need an owner but never hold back new dispatch; skip only items that touch the same "
            "code as a waiting or in-flight package. Only a stop file (%s) or %d%% weekly usage lifts this."
            % (sum(free.values()), slots, nxt, idle if idle is not None else "?", HOLD, WEEK_STOP_PCT))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--note"]:
        note_dispatch(sys.argv[2] if len(sys.argv) > 2 else "", via="cli")
        sys.exit(0)
    reason = stop_reason(json.load(sys.stdin))
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
