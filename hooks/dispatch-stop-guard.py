#!/usr/bin/env python3
"""Keep a dispatching session from going idle while worker slots are free and queue items wait.

Used by the Stop hook, launchers on dispatch, and the work-owed waker.
Paths: DISPATCH_GUARD_STATE_DIR, DISPATCH_GUARD_REPORT, DISPATCH_GUARD_RATE_FILE, DISPATCH_GUARD_LOG,
DISPATCH_GUARD_PROJECTS, DISPATCH_GUARD_REPOS, DISPATCH_GUARD_TOOLS, DISPATCH_GUARD_RDISPATCH_RUNS.
"""
from __future__ import annotations

import datetime
import fcntl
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
PROJECTS_JSON = os.environ.get("DISPATCH_GUARD_PROJECTS") or STATE_DIR + "/projects.json"  # optional per-project configuration
REPOS_JSON = os.environ.get("DISPATCH_GUARD_REPOS") or HOME + "/.claude/tools/local-agents-run.repos.json"
TOOLS = os.environ.get("DISPATCH_GUARD_TOOLS") or HOME + "/.claude/tools"
RDISPATCH_RUNS = os.environ.get("DISPATCH_GUARD_RDISPATCH_RUNS") or ""
STATE_LOCK_WAIT_S = 2  # plain configuration: longest wait for the unlisted-notices lock; past it the notice is shown unsaved
SESSION_ID = __import__("re").compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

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


def _projects_cfg():
    """The projects file, or {} when it is missing or unreadable."""
    d = _load(PROJECTS_JSON, {})
    return d if isinstance(d, dict) else {}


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


def _lock_within(fh, seconds):
    """Take an exclusive flock, polling without blocking; False when seconds pass first."""
    end = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)


def _registry():
    """The local-agents-run repos registry as an object; raises when it is missing or unreadable."""
    with open(REPOS_JSON) as fh:
        reg = json.load(fh)
    if not isinstance(reg, dict):
        raise ValueError("repos registry is not an object")
    return reg


def _started(doc):
    """Epoch of doc["started"] in UTC, or None when it is missing or not parseable."""
    s = doc.get("started")
    if not isinstance(s, str):
        return None
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def _runs_of(repos, since):
    """(started epoch, claude_session) of each launched project run whose meta mtime and started are at or after since."""
    reg = _registry()
    for key in repos:
        ent = reg.get(key)
        home = ent.get("home") if isinstance(ent, dict) else None
        if not isinstance(home, str) or not home:
            continue
        try:
            with os.scandir(home) as entries:
                for dirent in entries:
                    try:
                        is_dir = dirent.is_dir()
                    except OSError:
                        continue
                    if not is_dir:
                        continue
                    path = os.path.join(dirent.path, "run-meta.json")
                    try:
                        if os.path.getmtime(path) < since:
                            continue
                        with open(path) as fh:
                            meta = json.load(fh)
                    except (OSError, ValueError):
                        continue
                    if not isinstance(meta, dict) or meta.get("repo") != key:
                        continue
                    started = _started(meta)
                    if started is None or started < since:
                        continue
                    if not meta.get("pid") and not os.path.exists(os.path.join(dirent.path, "launch.log")):
                        continue
                    yield started, meta.get("claude_session") or ""
        except OSError as e:
            _log("run home %s unreadable: %s" % (key, type(e).__name__))
            continue


def _unlisted_pairs(listed):
    """{(claude_session, repo)} of launched runs of every registry repo not in listed, with no age limit."""
    reg = _registry()
    pairs = set()
    for repo in reg:
        if repo in listed:
            continue
        for _started_at, session in _runs_of([repo], 0):
            if session:
                pairs.add((session, repo))
    return pairs


def _rdispatch_runs():
    """rdispatch runs directory from its own config, or the default with a log line when it cannot be loaded."""
    if RDISPATCH_RUNS:
        return RDISPATCH_RUNS
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("dispatch_guard_rdispatch", os.path.join(TOOLS, "rdispatch.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.load_config()["state_dir"] + "/runs"
    except Exception as e:  # noqa: BLE001 - a missing or broken rdispatch falls back to its default directory
        _log("rdispatch runs directory fallback: %s" % str(e)[:150])
        return HOME + "/.claude/tools/remote-dispatch/runs"


def _dispatches_of(repos):
    """(started epoch, owner, live) of each dispatch under rdispatch runs whose spec.repo is in repos."""
    root = _rdispatch_runs()
    try:
        names = os.listdir(root)
    except OSError:
        return
    for n in names:
        d = _load(os.path.join(root, n, "state.json"), {}) or {}
        if not isinstance(d, dict):
            continue
        spec = d.get("spec")
        if not isinstance(spec, dict) or spec.get("repo") not in repos:
            continue
        started = _started(d)
        if started is None:
            continue
        live = False
        if d.get("status") == "running":
            try:
                os.kill(int(d.get("pid")), 0)
                live = True
            except PermissionError:
                live = True
            except (TypeError, ValueError, OSError):
                live = False
        yield started, d.get("owner") or "", live


def _state_strict():
    """The state file as a dict; {} when it does not exist, an exception when it exists but does not load as a dict."""
    if not os.path.exists(STATE):
        return {}
    with open(STATE) as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict):
        raise ValueError("dispatch state is not an object")
    return doc


def owed(now, idle_min):
    """(free slots, ready count, idle minutes) when dispatch is owed, else None; raises when the state file exists but is unreadable."""
    if os.path.exists(HOLD):
        return None
    pct = (((_load(RATE, {}) or {}).get("rate_limits") or {}).get("seven_day") or {}).get("used_percentage")
    if isinstance(pct, (int, float)) and pct >= WEEK_STOP_PCT:
        return None
    last = _state_strict().get("last") or 0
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
    for check in (_project_dispatch_reason, _unconfigured_reason):
        try:
            reasons.append(check(payload, now or time.time()))
        except Exception as e:  # noqa: BLE001 - a per-project check failure is logged, never refused
            _log("%s error %s" % (check.__name__, str(e)[:150]))
    try:
        reasons.append(_remote_dispatch_reason(payload))
    except Exception as e:  # noqa: BLE001 - the rdispatch gate fails open
        _log("remote dispatch check error %s" % str(e)[:150])
    try:
        reasons.append(_snapshot_reason(payload))
    except Exception as e:  # noqa: BLE001 - the snapshot gate fails open
        _log("snapshot check error %s" % str(e)[:150])
    return "\n\n".join(r for r in reasons if r) or None


def _projects():
    return sorted((_projects_cfg().get("projects") or {}).items())


def report_path(key, p):
    """The project's report path: p["report"] when it is a non-empty string, else the default under STATE_DIR."""
    r = p.get("report") if isinstance(p, dict) else None
    return os.path.expanduser(r) if isinstance(r, str) and r else STATE_DIR + "/report.%s.json" % key


def _project_report(key, p, now):
    """(report, age in minutes) of the project's report; (None, None) when unreadable."""
    rep = _load(report_path(key, p), None)
    try:
        at = datetime.datetime.strptime(rep["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except (KeyError, ValueError, TypeError):
        return None, None
    return rep, int((now - at) / 60)


def project_dispatchers(key, p, now):
    """Sessions held to the project's check: its launched run sessions within dispatcher_window_h and SESSION_ID owners of live dispatches."""
    win = float(p.get("dispatcher_window_h") or REGISTERED_H) * 3600
    repos = p.get("repos") or ()
    out = set()
    try:
        out = {s for _, s in _runs_of(repos, now - win) if s}
    except (OSError, ValueError) as e:
        _log("project-dispatchers %s run records unreadable: %s" % (key, str(e)[:150]))
    for _started_at, owner, live in _dispatches_of(repos):
        if live and SESSION_ID.match(str(owner or "")):
            out.add(owner)
    return out


def project_owed(key, p, now, idle_min):
    """(free slots, ready count, idle minutes, stale minutes, rdispatch dispatches waiting) when the project owes dispatch, else None."""
    pct = (((_load(RATE, {}) or {}).get("rate_limits") or {}).get("seven_day") or {}).get("used_percentage")
    if os.path.exists(os.path.expanduser(p.get("hold") or STATE_DIR + "/HOLD-DISPATCH." + key)) or (
            isinstance(pct, (int, float)) and pct >= WEEK_STOP_PCT):
        return None
    win = float(p.get("dispatcher_window_h") or REGISTERED_H) * 3600
    since = now - win
    repos = p.get("repos") or ()
    try:
        starts = [t for t, _ in _runs_of(repos, since)]
    except (OSError, ValueError) as e:
        _log("project-owed %s run records unreadable: %s" % (key, str(e)[:150]))
        return {}, 0, None, "fresh, but the run records cannot be read (%s)" % type(e).__name__, 0
    last = max(starts) if starts else 0
    if now - last < idle_min * 60:
        return None
    idle = int((now - last) / 60) if last else None
    rep, age = _project_report(key, p, now)
    if rep is None or age > REPORT_STALE_MIN:
        return {}, 0, idle, "unreadable" if age is None else "%d min old" % age, 0  # a dead watch must not silence the guard
    if rep.get("usable") is False:
        return {}, 0, idle, "fresh but its generator failed (%s)" % ", ".join(map(str, rep.get("failed") or [])), 0
    free = {k: v for k, v in (rep.get("free") or {}).items() if isinstance(v, int) and v > 0}
    waiting, nxt = int(rep.get("rdispatch_waiting") or 0), int(rep.get("next") or 0)
    if sum(free.values()) - waiting <= 0 or not nxt:
        return None
    return free, nxt, idle, None, waiting


def _project_dispatch_reason(payload, now):
    """Dispatch-owed refusal for every project in the projects file that the session dispatches for; at most once per stop."""
    sid = payload.get("session_id") or ""
    if payload.get("stop_hook_active") or not sid:
        return None
    out = []
    for key, p in _projects():
        try:
            reason = _one_project_dispatch(key, p, sid, now)
        except Exception as e:  # noqa: BLE001 - one bad entry or report must not drop the other projects' checks
            _log("project-dispatch %s error %s" % (key, str(e)[:150]))
            continue
        if reason:
            out.append(reason)
    return "\n\n".join(out) or None


def _one_project_dispatch(key, p, sid, now):
    """The dispatch-owed refusal of one project for this session, or None."""
    if "dispatch_owed" not in (p.get("guards") or ()) or sid not in project_dispatchers(key, p, now):
        return None
    o = project_owed(key, p, now, IDLE_MIN)
    if not o:
        return None
    free, nxt, idle, stale, waiting = o
    name = p.get("name") or key
    hold = os.path.expanduser(p.get("hold") or STATE_DIR + "/HOLD-DISPATCH." + key)
    if not free:
        _log("project-block %s session=%s report=%s idle=%s" % (key, sid, stale, idle))
        return ("Dispatch check for %s: its report is %s and nothing of it was dispatched for %s min. Regenerate it "
                "(tools/project-slots.py), find out why it failed or the timer stopped, then fill the free worker slots from its "
                "ready items." % (name, stale, "?" if idle is None else idle))
    slots = ", ".join("%s %d" % kv for kv in sorted(free.items()))
    _log("project-block %s session=%s free=%s waiting=%d next=%d idle=%s" % (key, sid, slots, waiting, nxt, idle))
    return ("Dispatch owed for %s: %d free worker slots (%s%s), %d queue items ready, no %s run started for %s min. Before "
            "ending this turn, fill the free slots from the ready items in queue order on disjoint file sets, or hand them "
            "to a named session; move an item that cannot run yet out of the ready state with its condition. Only a stop "
            "file (%s) or %d%% weekly usage lifts this."
            % (name, sum(free.values()) - waiting, slots, "; %d rdispatch dispatches already wait for a slot" % waiting if waiting else "",
               nxt, name, "?" if idle is None else idle, hold, WEEK_STOP_PCT))


def _unconfigured_reason(payload, now):
    """Report unlisted repos this session started runs of; delivery is at least once, recorded in unlisted-notices.json."""
    sid = payload.get("session_id") or ""
    cfg = _projects_cfg() if sid and not payload.get("stop_hook_active") else {}
    if not cfg:
        return None
    listed = set()
    for p in (cfg.get("projects") or {}).values():
        if isinstance(p, dict) and isinstance(p.get("repos"), list):
            listed.update(r for r in p["repos"] if isinstance(r, str))
    pairs = _unlisted_pairs(listed)
    repos = sorted(r for s, r in pairs if s == sid)
    if not repos:
        return None
    path = os.path.join(STATE_DIR, "unlisted-notices.json")
    try:
        with open(path) as fh:
            doc = json.load(fh)
        if not isinstance(doc, dict):
            raise ValueError("unlisted-notices is not an object")
    except FileNotFoundError:
        doc = {}
    except (OSError, ValueError) as e:
        _log("unlisted-notices unreadable: %s" % str(e)[:150])
        doc = {}
    told = doc.get(sid) if isinstance(doc.get(sid), dict) else {}
    recorded = set(told)
    new = [r for r in repos if r not in recorded]
    if not new:
        return None
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(path + ".lock", "a") as lk:
            if not _lock_within(lk, STATE_LOCK_WAIT_S):
                _log("unlisted-notices lock busy for %ss; update skipped" % STATE_LOCK_WAIT_S)
            else:
                try:
                    with open(path) as fh:
                        doc = json.load(fh)
                except FileNotFoundError:
                    doc = {}
                if not isinstance(doc, dict):
                    raise ValueError("unlisted-notices is not an object")
                kept = {}
                for who, entries in doc.items():
                    if not isinstance(entries, dict):
                        raise ValueError("unlisted-notices entry is not an object")
                    live = {r: t for r, t in entries.items() if (who, r) in pairs}
                    if live:
                        kept[who] = live
                fresh = [r for r in new if r not in kept.get(sid, {})]
                if not fresh:
                    return None
                ent = kept.setdefault(sid, {})
                for r in fresh:
                    ent[r] = now
                _save(path, kept)
                new = fresh
    except (OSError, ValueError) as e:
        _log("unlisted-notices update skipped: %s" % str(e)[:150])
    _log("unconfigured session=%s repos=%s" % (sid, ",".join(new)))
    return ("This session started runs of repo %s, which no project in %s lists, so no per-project dispatch-owed check covers "
            "that work. Add the repo to a project entry or tell the user it stays unchecked. Shown once per repo, again if recording it failed." % (", ".join(new), PROJECTS_JSON))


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
    seen = ((_load(STATE, {}) or {}).get("sessions") or {}).get(sid)
    if not seen or now - seen > REGISTERED_H * 3600:
        return None
    late = uncollected(now)
    if late:
        key = "%s|%s|%s" % (sid, (_load(REPORT, {}) or {}).get("at"), ",".join(sorted(t for t, _ in late)))
        st = _load(STATE, {}) or {}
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
    except (OSError, ValueError) as e:
        _log("dispatch state unreadable (%r); stop passes" % e)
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
