#!/usr/bin/env python3
"""Stop hook: refuse a session's stop while it owns an overdue work item that has not moved.

Items come from the report written by tools/work-owed-watch.py. Design and config: README section "欠账 Stop 守卫".
Paths, roles, routing and thresholds come from one JSON config (WORK_OWED_CONFIG).
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
DEFAULTS = {
    "state_dir": HOME + "/.claude/work-owed",  # holds roles.json, state.json, item-state/, ENFORCE-ON, HOLD
    "report": "",  # default: <state_dir>/report.json
    "runs_dir": "",  # one directory per run: run-meta.json, CLAIMED, RETIRED, STOPPED
    "source": "",  # path of a work-source module; default: tools/work_sources/gh_queue.py next to this hook
    "fallback_role": "coordinator",
    "routing": {},  # kind -> {"rules": [{"match": [text], "role": r}], "default": r}
    "refusal_cap": 3,  # ceiling on refusals per turn (a stop_hook_active chain); each item head is refused once
    "stop_budget_s": 20,  # total time one stop may spend verifying items; keep it under the hook timeout
    "report_stale_min": 40,  # an older report is not judged
    "branch_min_age_min": 60,  # a branch or leftover item younger than this (since first seen) is not owed yet
    "seen_keep_min": 45,  # an item absent this long, with every collector healthy, loses its first-seen time
    "role_expiry_min": 60,  # a role entry with no inbox socket stops owning work this long after its registration
    "message_prefix": "[work-owed] ",  # starts every message the waker posts
    "week_stop_pct": 99,  # weekly usage at or above this sends the fallback-role session a notice
    "rate_limits_file": "",  # JSON with seven_day.used_percentage (optionally under rate_limits); empty disables the notice
    "error_refusal": False,  # true: a gate exception refuses once per turn for an armed registered session instead of releasing
    "dispatch_guard": "",  # dispatch Stop guard whose owed() the waker reads; default: dispatch-stop-guard.py next to this hook
    "dispatch_wake_idle_min": 20,  # minutes without any dispatch, with free slots and ready items, before the dispatch owner is woken
}
SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SOURCE = []


def cfg():
    """Config: DEFAULTS overlaid by the JSON file named in WORK_OWED_CONFIG (default <state_dir>/config.json)."""
    path = os.environ.get("WORK_OWED_CONFIG") or os.path.join(DEFAULTS["state_dir"], "config.json")
    doc = _load(path, {})
    out = dict(DEFAULTS, **(doc if isinstance(doc, dict) else {}))
    for k in ("state_dir", "report", "runs_dir", "source", "dispatch_guard"):
        out[k] = os.path.expanduser(out[k])
    out["report"] = out["report"] or os.path.join(out["state_dir"], "report.json")
    return out


def path(name):
    return os.path.join(cfg()["state_dir"], name)


def _load(p, default):
    try:
        with open(p) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _save(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = "%s.tmp.%d" % (p, os.getpid())
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, p)


def _log(line):
    try:
        with open(path("guard.log"), "a") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + line + "\n")
    except OSError:
        pass


def record_error(where, err):
    """Append one guard exception to guard-errors.log; the watch lists it under suppressed."""
    try:
        with open(path("guard-errors.log"), "a") as fh:
            fh.write(json.dumps({"at": time.time(), "where": where, "error": str(err)[:200]}) + "\n")
    except OSError:
        pass


def source():
    """The work source: an object with pr_state, branch_tip and branch_activity (see tools/work_sources/gh_queue.py)."""
    if not _SOURCE:
        src = cfg()["source"] or os.path.join(HERE, "..", "tools", "work_sources", "gh_queue.py")
        spec = importlib.util.spec_from_file_location("work_owed_source", src)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SOURCE.append(mod.Source(cfg()))
    return _SOURCE[0]


def _roles():
    return (_load(path("roles.json"), {}) or {}).get("roles") or {}


def _session_of(label, roles):
    ent = roles.get(label)
    return (ent.get("session") if isinstance(ent, dict) else None) or (label if SESSION_ID.match(label or "") else "")


def live_sessions():
    """Sessions that can own work: role holders (register with --role NAME), except an entry older than role_expiry_min whose recorded inbox sockets are all gone."""
    out, now = set(), time.time()
    for r in _roles().values():
        sid = r.get("session") if isinstance(r, dict) else None
        at = r.get("at") if isinstance(r, dict) else None
        if sid and (not _sockets_recorded(sid) or _socket_of(sid) or not isinstance(at, (int, float)) or now - at < cfg()["role_expiry_min"] * 60):
            out.add(sid)
    return out


ROLE_LOCK_WAIT_S = 3  # plain configuration: longest wait for roles.lock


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


@contextlib.contextmanager
def _locked(name):
    """Hold <state_dir>/<name>.lock for one read-modify-write; yields False when it stays busy past ROLE_LOCK_WAIT_S."""
    os.makedirs(cfg()["state_dir"], exist_ok=True)
    with open(path(name + ".lock"), "a") as fh:
        yield _lock_within(fh, ROLE_LOCK_WAIT_S)


def _read_state(p):
    """State file as a dict: {} when absent or unparsable, None when it exists but cannot be read."""
    try:
        with open(p) as fh:
            doc = json.load(fh)
    except (FileNotFoundError, ValueError):
        return {}
    except OSError:
        return None
    return doc if isinstance(doc, dict) else {}


def register_role(name, now=None):
    """Record the calling session (CLAUDE_CODE_SESSION_ID) as the holder of a role."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not sid:
        return "no CLAUDE_CODE_SESSION_ID: run this from inside the session that takes the role"
    with _locked("roles") as got:
        if not got:
            msg = "roles lock busy for %ss; role %s was not registered" % (ROLE_LOCK_WAIT_S, name)
            print("register_role: " + msg, file=sys.stderr)
            _log(msg)
            return msg
        doc = _load(path("roles.json"), {}) or {}
        roles = doc.get("roles") if isinstance(doc.get("roles"), dict) else {}
        roles[name] = {"session": sid, "socket": os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET", ""), "at": now or time.time()}
        _save(path("roles.json"), {"roles": roles})
    remember_socket(sid)
    return "role %s -> session %s" % (name, sid)


def remember_socket(sid):
    """Record the session's inbox socket path (CLAUDE_CODE_MESSAGING_SOCKET) for the waker; a failed write is ignored."""
    sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET", "")
    if not sid or not sock or (_load(path("sockets.json"), {}) or {}).get(sid) == sock:
        return
    try:
        with _locked("sockets") as got:
            socks = _read_state(path("sockets.json")) if got else None
            if socks is not None:
                socks[sid] = sock
                _save(path("sockets.json"), socks)
    except OSError:
        pass


def _sockets_recorded(sid):
    """Inbox socket paths recorded for a session: its sockets.json entry and the one its role entry names."""
    cands = [(_load(path("sockets.json"), {}) or {}).get(sid)]
    cands += [e.get("socket") for e in _roles().values() if isinstance(e, dict) and e.get("session") == sid]
    return [p for p in cands if isinstance(p, str) and p]


def _socket_of(sid):
    """Existing inbox socket of a session: the recorded one, else the one its role entry names; "" when none exists."""
    return next((p for p in _sockets_recorded(sid) if os.path.exists(p)), "")


def _run_dir(item):
    """Run directory of a run item, or of the Codex run a branch item carries in task."""
    base = cfg()["runs_dir"]
    job = item.get("task") or (item.get("id", "").split(":", 1)[-1] if item.get("kind") == "run" else "")
    return os.path.join(base, job) if base and job and item.get("kind") in ("run", "branch") else ""


def _started_since(path, at):
    """True when the run's run-meta.json records a start (epoch or codex-local's ISO-8601 UTC) at or after at; mtime is not read."""
    meta = _load(path, {})
    v = meta.get("started") if isinstance(meta, dict) else None
    try:
        t = float(v or 0)
    except (TypeError, ValueError):
        try:
            t = datetime.datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
        except (TypeError, ValueError):
            return False
    return t >= at


def _claim(item):
    """Owner named by the run's CLAIMED file: the recorded hand-off."""
    d = _run_dir(item)
    if not d:
        return ""
    try:
        with open(os.path.join(d, "CLAIMED")) as fh:
            return (fh.read().split() or [""])[0]
    except OSError:
        return ""


def _run_meta(item):
    """The run's run-meta.json as an object; anything else counts as no metadata."""
    d = _run_dir(item)
    meta = _load(os.path.join(d, "run-meta.json"), {}) if d else {}
    return meta if isinstance(meta, dict) else {}


def _route(kind, key):
    """Role of the first routing rule of this kind whose match text occurs in key, else the kind's default."""
    spec = (cfg()["routing"] or {}).get(kind) or {}
    for rule in spec.get("rules") or []:
        if any(m.lower() in (key or "").lower() for m in rule.get("match") or []):
            return rule.get("role", "")
    return spec.get("default", "")


def owner_of(item):
    """The single owner (a role or a session id) of one item; an owner with no live session falls to fallback_role.

    Resolved at stop time: a hand-off (a new CLAIMED file) moves the block to the new owner; a run with no claim belongs to the
    owner its run-meta.json records, as `local-agents-run.py report` reads it, not to the lane its host routes to."""
    fallback, roles, live = cfg()["fallback_role"], _roles(), live_sessions()
    if item.get("kind") == "wait":
        return fallback
    meta = _run_meta(item)
    key = item.get("route_key") or (meta.get("host") if item.get("kind") == "run" else "") or item.get("branch") or ""
    raw = meta.get("owner") if isinstance(meta.get("owner"), str) else ""
    entry = roles.get(raw)   # one registry snapshot: a registered role keeps its exact spelling (names may hold spaces), anything else is trimmed
    recorded = raw if isinstance(entry, dict) and entry.get("session") else raw.strip()
    # A claim is the recorded hand-off and stands alone (a gone recipient takes the fallback); without one the run-meta owner is next.
    for label in (_claim(item) or recorded, item.get("owner_hint"), item.get("owner_fallback"), _route(item.get("kind"), key)):
        sid = _session_of(label, roles)
        if label and sid and sid in live:
            return label
    return fallback


def owner_session(item):
    return _session_of(owner_of(item), _roles())


def _fresh_report(now):
    rep = _load(cfg()["report"], None)
    try:
        at = datetime.datetime.strptime(rep["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except (KeyError, ValueError, TypeError):
        return None, 0
    return (rep, at) if now - at <= cfg()["report_stale_min"] * 60 else (None, at)


WAVE = os.environ.get("WAVE_TOOL") or os.path.join(HERE, "..", "tools", "wave.py")
_WAVE = []


def _wave_exempt(branch, now=None):
    """Wave note when branch is a member of a wave not owed yet; "" otherwise, also when wave state is unreadable (the old rule applies)."""
    if not branch or not os.path.isfile(WAVE):
        return ""
    try:
        if not _WAVE:
            spec = importlib.util.spec_from_file_location("wave_tool", WAVE)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _WAVE.append(mod)
        ex = _WAVE[0].exempt_branches(now)
        if ex is None:
            _log("wave state unreadable; branch %s judged by the old rule" % branch)
        info = (ex or {}).get(branch)
        return _WAVE[0].exempt_note(info) if info else ""
    except Exception as e:  # noqa: BLE001 - a broken wave tool must not release or block the gate
        _log("wave tool failed (%r); branch %s judged by the old rule" % (e, branch))
        return ""


_DISPATCH = {}


def _dispatch_item(now):
    """(item, unknown): a "dispatch" item when owed() reports free slots and ready items past dispatch_wake_idle_min, else None.

    unknown is True when the dispatch guard failed or its state was unreadable; no item is None when no dispatch was ever recorded."""
    c = cfg()
    p = c["dispatch_guard"] or os.path.join(HERE, "dispatch-stop-guard.py")
    if not os.path.isfile(p):
        return None, False
    try:
        if p not in _DISPATCH:
            spec = importlib.util.spec_from_file_location("dispatch_stop_guard", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _DISPATCH[p] = mod
        o = _DISPATCH[p].owed(now, c["dispatch_wake_idle_min"])
    except Exception as e:  # noqa: BLE001 - a broken dispatch guard must not stop the work-owed wake
        _log("dispatch guard failed (%r); no dispatch wake this pass" % e)
        return None, True
    if not o or o[2] is None:  # no dispatch ever recorded: no dispatching session to wake
        return None, False
    free, nxt, idle, stale = o
    text = ("dispatch owed: free worker slots %s, %d ready items, no dispatch for %s min" % (free, nxt, idle) if free else
            "dispatch watch report %s and no dispatch for %s min" % ("%s min old" % stale if stale is not None else "missing", idle))
    return {"id": "dispatch", "kind": "dispatch", "minutes": idle, "next": text}, False


def _owed_item(item):
    """False for a branch or leftover item younger than branch_min_age_min since it was first seen, or a wave member before close + grace."""
    if item.get("kind") not in ("branch", "leftover"):
        return True
    if _wave_exempt(item.get("branch")):
        return False
    age = item.get("age_min", item.get("minutes"))
    return age is None or age >= cfg()["branch_min_age_min"]


def _pr_moved(item):
    """True when the source shows the PR merged or closed, marked ready, or (unless busy) at another head."""
    now = source().pr_state(item["pr"])
    if not isinstance(now, dict):
        return False  # unknown never releases
    head = item.get("head") or ""
    return (now.get("state") not in (None, "OPEN") or (item.get("draft") is True and now.get("isDraft") is False)
            or (not item.get("busy") and bool(head) and bool(now.get("headRefOid")) and not now["headRefOid"].startswith(head)))


def _run_started_on(item, at):
    base = cfg()["runs_dir"]
    try:
        names = [n for n in os.listdir(base) if n.startswith("%s-" % item.get("pr"))]
    except OSError:
        return False
    return any(_started_since(os.path.join(base, n, "run-meta.json"), at) for n in names)


def moved(item, at):
    """True when the item itself changed state after the report: commit, push, run start or end, merge, close, ready, new head, deleted branch.

    A message, a queue note or a ledger line is not a state and never releases an item."""
    kind, branch, src = item.get("kind"), item.get("branch") or "", source()
    if kind == "run":
        d = _run_dir(item)
        return any(os.path.exists(os.path.join(d, m)) for m in ("RETIRED", "STOPPED")) or (
            bool(branch) and (src.branch_activity(branch) or 0) >= at)
    if item.get("pr") and _pr_moved(item):
        return True
    if item.get("busy"):
        return False  # a busy root's own commits and pushes are its loop; only a merge or a ready flip releases it
    if branch and item.get("sha"):
        tip = src.branch_tip(branch)
        if tip is not None and tip != item["sha"]:
            return True  # a new commit, a reset or a deleted branch
    if kind in ("pr", "branch", "leftover") and branch and (src.branch_activity(branch) or 0) >= at:
        return True
    return kind == "pr" and _run_started_on(item, at)


RDISPATCH_GUARD = os.path.join(HERE, "remote-dispatch-guard.py")
_RDG = []
_RUNS = {}


def _run_records():
    """(path, is_rdispatch) of every rdispatch state.json and every run-meta.json under runs_dir; an unreadable directory adds none."""
    roots = [(cfg()["runs_dir"], "run-meta.json", False)]
    try:
        if not _RDG and os.path.isfile(RDISPATCH_GUARD):
            spec = importlib.util.spec_from_file_location("remote_dispatch_guard", RDISPATCH_GUARD)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _RDG.append(mod)
        if _RDG:
            roots.append((os.path.join(_RDG[0].STATE, "runs"), "state.json", True))
    except Exception as e:  # noqa: BLE001 - an unloadable rdispatch guard is no evidence
        record_error("in-flight rdispatch state", e)
    out = []
    for root, name, rd in roots:
        try:
            out += [(os.path.join(root, n, name), rd) for n in os.listdir(root)] if root else []
        except OSError:
            continue
    return out


def _run_identity(p, rd):
    """(repo, task, branch, pid, started) of one live-marked run record, else None: rdispatch status running, or a local run-meta not ended."""
    doc = _load(p, None)
    if not isinstance(doc, dict):
        return None
    if rd:
        sp = doc.get("spec")
        if doc.get("status") != "running" or not isinstance(sp, dict):
            return None
        repo, branch = sp.get("repo"), sp.get("branch")
    else:
        d = os.path.dirname(p)
        if doc.get("host") or doc.get("ended_at") or any(os.path.exists(os.path.join(d, m)) for m in ("RETIRED", "STOPPED")):
            return None  # a host run's pid lives on the build node and cannot be checked here
        repo, branch = doc.get("repo"), doc.get("branch")
    return repo, doc.get("task"), branch, doc.get("pid"), doc.get("started")


def _live_marked_runs(deadline):
    """Identities of live-marked run records plus an evidence label, read once per stop (keyed by its deadline)."""
    if deadline not in _RUNS:
        _RUNS.clear()
        out = []
        for p, rd in _run_records():
            if time.time() >= deadline:
                break
            r = _run_identity(p, rd)
            if r:
                out.append(r + ("%s %s" % ("rdispatch" if rd else "run", os.path.basename(os.path.dirname(p))),))
        _RUNS[deadline] = out
    return _RUNS[deadline]


def _alive_since(pid, started, deadline):
    """True when ps shows pid alive (not zombie or dead), started no later than the recorded UTC start plus 1 s (lstart has 1 s resolution)."""
    if type(pid) is not int or pid <= 0 or not isinstance(started, str) or time.time() >= deadline:
        return False
    t0 = datetime.datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    r = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                       universal_newlines=True, timeout=deadline - time.time(), env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    stat, when = (r.stdout.split(None, 1) + ["", ""])[:2]
    if r.returncode or not stat or stat[0] in "ZX" or not when.strip():
        return False
    return datetime.datetime.strptime(" ".join(when.split()), "%a %b %d %H:%M:%S %Y").replace(tzinfo=datetime.timezone.utc).timestamp() <= t0 + 1


def in_flight(item, deadline):
    """Evidence text when a stale-PR item's run is verifiably live, else ""; any unreadable input or a spent deadline is no evidence.

    Rules: README "欠账 Stop 守卫"."""
    try:
        repo, n, branch = item.get("repo"), item.get("pr"), item.get("branch") or ""
        if item.get("kind") != "pr" or not isinstance(repo, str) or not repo or type(n) is not int:
            return ""
        for r in _live_marked_runs(deadline):
            if time.time() >= deadline:
                return ""
            try:
                if r[0] != repo:
                    continue
                task, rbranch = r[1] if isinstance(r[1], str) else "", r[2] if isinstance(r[2], str) else ""
                named = re.match(r"(?:pr)?%d-" % n, task) or (item.get("cross") is False and rbranch and rbranch == branch)
                if named and _alive_since(r[3], r[4], deadline):
                    return r[5]
            except (OSError, ValueError, TypeError, OverflowError, subprocess.SubprocessError):
                continue  # one unreadable record is skipped alone
    except Exception as e:  # noqa: BLE001 - a failed read is no evidence, never a released stop
        record_error("in-flight", e)
    return ""


def owned_items(sid, now):
    """Overdue items of a fresh report whose owner resolves to this session, have not moved since and whose head was not refused yet.

    An item not checked within stop_budget_s is skipped and logged; an item on an already refused head only feeds the escalation list."""
    rep, at = _fresh_report(now)
    if not rep or not sid:
        return []
    end, out = time.time() + cfg()["stop_budget_s"], []
    _prune_refused_heads({i.get("id") for i in rep.get("items") or []} | {x.get("item") for x in rep.get("suppressed") or [] if isinstance(x, dict)}, end)
    try:
        source().deadline = end
    except AttributeError:
        pass
    for i in rep.get("items") or []:
        if not _owed_item(i) or owner_session(i) != sid:
            continue
        if time.time() >= end:
            _log("verify-timeout item=%s; stop passes" % i.get("id"))
            continue
        try:
            if moved(i, at):
                continue
            unverified = False
        except Exception as e:
            record_error("moved", e)
            unverified = True
        if time.time() >= end:  # the check itself used the budget: its answer may be an unknown from a timed-out read
            _log("verify-timeout item=%s; stop passes" % i.get("id"))
            continue
        ev = in_flight(i, end)
        if ev:
            _log("in-flight item=%s (%s); not a refusal reason" % (i.get("id"), ev))
            continue
        if _head_key(i) in (_load(item_state_path(i["id"]), {}) or {}).get("refused_heads", []):
            _count_refusal([i], sid, now, escalate=True)
            continue
        out.append(dict(i, unverified=True) if unverified else i)
    return out


def _prune_refused_heads(listed, deadline):
    """Clear refused heads and the escalation of every item-state file whose item is no longer in the fresh report; refusal counts stay."""
    d = path("item-state")
    try:
        names = os.listdir(d)
    except OSError:
        return
    for n in names:
        if time.time() >= deadline:
            return
        p = os.path.join(d, n)
        ent = _load(p, {}) or {}
        if (ent.get("refused_heads") or ent.get("escalated_at")) and ent.get("id") not in listed:
            ent["refused_heads"] = []
            for k in ("escalated_at", "escalated_head", "escalated_sid"):
                ent.pop(k, None)
            try:
                _save(p, ent)
            except OSError as e:
                record_error("item-state prune", e)


def item_state_path(item_id):
    return path(os.path.join("item-state", hashlib.sha1(item_id.encode()).hexdigest()[:16] + ".json"))


def _head_key(item):
    """The commit an item's single refusal is tied to: a PR head, or a branch or leftover sha; the item id when it has none."""
    return (item.get("head") if item.get("kind") == "pr" else item.get("sha") if item.get("kind") in ("branch", "leftover") else None) or item.get("id")


def _count_refusal(items, sid, now, escalate):
    """Add one refusal and its head to each item's state file, or mark the item escalated at its head; returns the items written."""
    written = []
    for i in items:
        p = item_state_path(i["id"])
        old = _load(p, {}) or {}
        ent = dict(old, id=i["id"], owner_sid=sid, refusals=int(old.get("refusals") or 0) + (0 if escalate else 1))
        hk = _head_key(i)
        if not escalate:
            ent["refused_heads"] = (old.get("refused_heads") or []) + [hk]
        elif not old.get("escalated_at") or old.get("escalated_head") != hk:
            ent.update(escalated_at=now, escalated_sid=sid, escalated_head=hk)
        try:
            _save(p, ent)
            written.append(i)
        except OSError as e:
            record_error("item-state write", e)
    return written


def _items_text(items):
    return "; ".join("%s (%s min)%s: %s" % (i["id"], i.get("age_min", i.get("minutes")) if i.get("age_min", i.get("minutes")) is not None else "?",
                                             " [could not verify]" if i.get("unverified") else "", i.get("next", "")) for i in items[:12])


def enforce_reason(payload, now):
    """Refuse a stop once per head of each overdue item this session owns, at most refusal_cap times in a chain.

    A repeat stop on a refused head passes and the item feeds the escalation list."""
    sid, c = payload.get("session_id") or "", cfg()
    if not sid or sid not in live_sessions() or os.path.exists(path("HOLD")):
        return None
    st = _load(path("state.json"), {}) or {}
    items = owned_items(sid, now)
    enf = st.setdefault("enforce", {})
    if not items:
        if enf.pop(sid, None) is not None:
            _save(path("state.json"), st)
        return None
    key = ",".join(sorted(i["id"] for i in items))
    if not os.path.exists(path("ENFORCE-ON")):
        _log("would-refuse session=%s items=%s" % (sid, key))
        return None
    ent = enf.get(sid)
    # A continued turn with no recorded chain means the counter could not be stored: end the turn instead of refusing forever.
    chain = (int(ent.get("chain") or 0) if ent else c["refusal_cap"]) if payload.get("stop_hook_active") else 0
    if chain >= c["refusal_cap"]:
        _count_refusal(items, sid, now, escalate=True)
        _log("refusal-cap-escalated session=%s chain=%d items=%s" % (sid, chain, key))
        return None
    enf[sid] = {"key": key, "chain": chain + 1}
    try:
        _save(path("state.json"), st)
    except OSError as e:
        record_error("state write", e)
    items = _count_refusal(items, sid, now, escalate=False)
    key = ",".join(sorted(i["id"] for i in items))
    if not items:
        _log("refusal-not-recorded session=%s; stop passes" % sid)  # an unrecorded refusal would repeat every turn
        return None
    _log("block session=%s n=%d items=%s" % (sid, chain + 1, key))
    return ("Work owed by this session: %s. Act on each now; only the item's own state change releases it: a commit or push "
            "on its branch, a merge, a close, ready for review, a new head, a deleted branch, a run started or retired. A message, "
            "a queue note or a ledger line does not. A hand-off moves the block to the new owner. This stop is refused once per "
            "item head (at most %d refusals in a chain); the next stop on the same head passes and the item goes on the escalation "
            "list. A new head is refused again." % (_items_text(items), c["refusal_cap"]))


def _error_refusal(payload, err):
    """One refusal per turn for an armed, registered session when the gate failed, so a failure never releases owed work."""
    try:
        sid = payload.get("session_id") or ""
        if (not cfg()["error_refusal"] or payload.get("stop_hook_active") or not sid or sid not in live_sessions()
                or not os.path.exists(path("ENFORCE-ON")) or os.path.exists(path("HOLD"))):
            return None
    except Exception:
        return None
    return "could not check owed work (%s: %s; see guard-errors.log)" % (type(err).__name__, str(err)[:150])


def stop_reason(payload, now=None):
    """Reason to refuse this stop, or None; an exception is recorded and refuses once per turn when armed (error_refusal)."""
    try:
        remember_socket(payload.get("session_id") or "")
        return enforce_reason(payload, now or time.time())
    except Exception as e:
        _log("enforce error %s" % str(e)[:150])
        record_error("enforce", e)
        return _error_refusal(payload, e)


POST_TIMEOUT_S = 5  # plain configuration: socket timeout of one wake message


def _post(sock, text):
    """Write one user message to a session's inbox socket; True when written."""
    try:
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(POST_TIMEOUT_S)
        c.connect(sock)
        c.sendall((json.dumps({"type": "user", "message": {"role": "user", "content": text}}, ensure_ascii=False) + "\n").encode())
        c.close()
        return True
    except OSError:
        return False


def global_notices(rep=None):
    """({key: text}, held, cleared) for conditions that concern every session: HOLD, weekly usage, the source's notices.

    held(key) is True for a sent key whose condition was not read this pass: "week" without a numeric reading, a source key with no
    fresh report, or one of a kind the report lists in notices_unknown; cleared holds the keys the report's notices_cleared confirms gone."""
    c, out = cfg(), {}
    if os.path.exists(path("HOLD")):
        out["hold"] = "stop file %s is present: start no new work" % path("HOLD")
    doc = _load(os.path.expanduser(c["rate_limits_file"]), {}) if c["rate_limits_file"] else {}
    doc = doc if isinstance(doc, dict) else {}
    week = doc.get("rate_limits") if isinstance(doc.get("rate_limits"), dict) else doc
    pct = (week.get("seven_day") or {}).get("used_percentage") if isinstance(week.get("seven_day"), dict) else None
    if isinstance(pct, (int, float)) and pct >= c["week_stop_pct"]:
        out["week"] = "weekly usage %s%%: bring work in hand to a coherent stop and halt" % pct
    week_unread = bool(c["rate_limits_file"]) and not isinstance(pct, (int, float))
    for n in (rep or {}).get("notices") or []:
        if isinstance(n, dict) and n.get("key") and n.get("text"):
            out["src:%s" % n["key"]] = str(n["text"])
    kinds = tuple("src:" + p for p in (rep or {}).get("notices_unknown") or [] if isinstance(p, str) and p)
    cleared = {"src:%s" % k for k in (rep or {}).get("notices_cleared") or [] if isinstance(k, str)}

    def held(k):
        if k == "week":
            return week_unread
        return k.startswith("src:") and (rep is None or k.startswith(kinds))
    return out, held, cleared


def wake(now=None):
    """Post a wake message to each owner of overdue items and the fallback-role session once per global notice; returns log lines.

    One pass at a time: the wake-state read, the sends and the save run under wake.lock; a busy lock skips the pass."""
    with _locked("wake") as got:
        ws = _read_state(path("wake-state.json")) if got else None
        if ws is None:
            _log("wake skipped: wake.lock busy or wake-state.json unreadable")
            return ["wake skipped: another wake pass holds the lock or the wake state is unreadable"]
        return _wake(now or time.time(), ws)


def _wake(now, ws):
    c, out, on = cfg(), [], os.path.exists(path("ENFORCE-ON"))

    def send(sid, key, text, kind):
        if not on:
            _log("would-wake%s session=%s items=%s" % (kind, sid, key))
            return False
        sock = _socket_of(sid)
        ok = bool(sock) and _post(sock, c["message_prefix"] + text)
        _log("wake%s session=%s ok=%s items=%s" % (kind, sid, ok, key))
        out.append("woke %s (%s)" % (sid, key) if ok else "could not wake %s: no live inbox socket recorded (%s)" % (sid, key))
        return ok

    rep, _at = _fresh_report(now)
    (notices, held, cleared), gseen = global_notices(rep), ws.setdefault("global_woken", {})
    for sid in gseen:  # a confirmed clear drops the key whichever session it was sent to, fallback or not
        gseen[sid] = [k for k in gseen[sid] or [] if k not in cleared]
    fb = _session_of(c["fallback_role"], _roles())
    if fb:
        # A notice that clears is sent again when it returns; a sent key whose condition was not read is kept, and none of its kind is sent.
        done = [k for k in gseen.get(fb) or [] if k in notices or held(k)]
        new = [k for k in sorted(notices) if k not in done and not held(k)]
        if new and send(fb, ",".join(new), "; ".join(notices[k] for k in new), "-global"):
            done += new
        gseen[fb] = done
    by_sid, frozen = {}, ""
    if not os.path.exists(path("HOLD")):
        for i in (rep or {}).get("items") or []:
            if _owed_item(i):
                by_sid.setdefault(owner_session(i), []).append(i)
        d, unknown_dispatch = _dispatch_item(now)
        if unknown_dispatch:
            frozen = owner_session({"id": "dispatch", "kind": "dispatch"})  # the dispatch owner keeps its wake record untouched this pass
        if d:
            by_sid.setdefault(owner_session(d), []).append(d)
    if by_sid.pop("", None):
        _log("wake unresolved owners: no session registered for the owner role (register with --role)")
    woken = ws.setdefault("woken", {})
    if rep and not os.path.exists(path("HOLD")):
        for sid in [x for x in woken if x not in by_sid and x != frozen]:
            del woken[sid]  # an emptied set is woken again when it returns
    for sid, items in sorted(by_sid.items()):
        if frozen and sid == frozen:
            continue
        key = ",".join(sorted(i["id"] if _head_key(i) == i["id"] else "%s@%s" % (i["id"], _head_key(i)) for i in items))
        ent = woken.get(sid) or {}
        if ent.get("key") == key and ent.get("seen", key) == key:
            continue
        if send(sid, key, "Work owed by this session: %s. Act on each now." % _items_text(items), ""):
            woken[sid] = {"key": key, "seen": key, "at": now}
        else:
            woken[sid] = dict(ent, seen=key)  # the batch changed but was not delivered: a later return to the delivered batch is announced again
    try:
        _save(path("wake-state.json"), ws)
    except OSError:
        pass
    return out


if __name__ == "__main__":
    if sys.argv[1:2] == ["--role"] and len(sys.argv) == 3:
        print(register_role(sys.argv[2]))
        sys.exit(0)
    reason = stop_reason(json.load(sys.stdin))
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
