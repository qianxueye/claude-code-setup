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
    "routine_role": "supervisor",  # routine items and global notices go here while it has a live session, else to fallback_role
    "routing": {},  # kind -> {"rules": [{"match": [text], "role": r}], "default": r}
    "refusal_cap": 3,  # refusals per turn (a stop_hook_active chain) before the stop ends and the items escalate
    "stop_budget_s": 20,  # total time one stop may spend verifying items; keep it under the hook timeout
    "report_stale_min": 40,  # an older report is not judged
    "branch_min_age_min": 60,  # a branch or leftover item younger than this (since first seen) is not owed yet
    "seen_keep_min": 45,  # an item absent this long, with every collector healthy, loses its first-seen time
    "wake_repeat_min": 20,  # the same owner is woken for the same item set at most this often
    "message_prefix": "[work-owed] ",  # starts every message the waker posts
    "week_stop_pct": 99,  # weekly usage at or above this sends the fallback-role session a notice
    "rate_limits_file": "",  # JSON with seven_day.used_percentage (optionally under rate_limits); empty disables the notice
    "error_refusal": True,  # a gate exception refuses once per turn for an armed registered session instead of releasing
    "dispatch_guard": "",  # dispatch Stop guard whose owed() the waker reads; default: dispatch-stop-guard.py next to this hook
    "dispatch_wake_idle_min": 20,  # minutes without any dispatch, with free slots and ready items, before the dispatch owner is woken
    "in_flight_max_min": 90,  # minutes a background Agent dispatch that named a PR counts as that PR's work in flight
    "agent_skip_marker": "no-attach",  # an Agent prompt line containing this names no PR for the in-flight check
    "rdispatch_runs": "~/.claude/tools/remote-dispatch/runs",  # rdispatch run states read for live runs; empty disables
}
SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SOURCE = []


def cfg():
    """Config: DEFAULTS overlaid by the JSON file named in WORK_OWED_CONFIG (default <state_dir>/config.json)."""
    path = os.environ.get("WORK_OWED_CONFIG") or os.path.join(DEFAULTS["state_dir"], "config.json")
    doc = _load(path, {})
    out = dict(DEFAULTS, **(doc if isinstance(doc, dict) else {}))
    for k in ("state_dir", "report", "runs_dir", "source", "dispatch_guard", "rdispatch_runs"):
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
    """Sessions that can own work: those registered to a role (register with --role NAME)."""
    return {r.get("session") for r in _roles().values() if isinstance(r, dict) and r.get("session")}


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


def _socket_of(sid):
    """Existing inbox socket of a session: the recorded one, else the one its role entry names; "" when none exists."""
    cands = [(_load(path("sockets.json"), {}) or {}).get(sid)]
    cands += [e.get("socket") for e in _roles().values() if isinstance(e, dict) and e.get("session") == sid]
    return next((p for p in cands if isinstance(p, str) and p and os.path.exists(p)), "")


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


def _routine_fallback(roles=None, live=None):
    """routine_role while it has a live session, else fallback_role."""
    roles = _roles() if roles is None else roles
    sid = _session_of(cfg()["routine_role"], roles)
    return cfg()["routine_role"] if sid and sid in (live_sessions() if live is None else live) else cfg()["fallback_role"]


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
    return _routine_fallback(roles, live)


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
    """A "dispatch" item when the dispatch guard's owed() reports free slots and ready items past dispatch_wake_idle_min; else None.

    None also when no dispatch was ever recorded, or the dispatch guard is missing or fails (the work-owed wake still runs)."""
    c = cfg()
    p = c["dispatch_guard"] or os.path.join(HERE, "dispatch-stop-guard.py")
    if not os.path.isfile(p):
        return None
    try:
        if p not in _DISPATCH:
            spec = importlib.util.spec_from_file_location("dispatch_stop_guard", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _DISPATCH[p] = mod
        o = _DISPATCH[p].owed(now, c["dispatch_wake_idle_min"])
    except Exception as e:  # noqa: BLE001 - a broken dispatch guard must not stop the work-owed wake
        _log("dispatch guard failed (%r); no dispatch wake this pass" % e)
        return None
    if not o or o[2] is None:  # no dispatch ever recorded: no dispatching session to wake
        return None
    free, nxt, idle, stale = o
    text = ("dispatch owed: free worker slots %s, %d ready items, no dispatch for %s min" % (free, nxt, idle) if free else
            "dispatch watch report %s and no dispatch for %s min" % ("%s min old" % stale if stale is not None else "missing", idle))
    return {"id": "dispatch", "kind": "dispatch", "minutes": idle, "next": text}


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


def note_agent(payload, now=None):
    """PreToolUse Agent hook: record a background dispatch and the PRs (#N) its prompt names off agent_skip_marker lines."""
    ti, now = payload.get("tool_input") or {}, now or time.time()
    if payload.get("agent_id") or str(ti.get("run_in_background")).lower() != "true":
        return
    marker = cfg()["agent_skip_marker"]
    text = "\n".join(l for l in str(ti.get("prompt") or "").splitlines() if not (marker and marker in l))
    prs = sorted(set(int(n) for n in re.findall(r"(?<![\w&/])#(\d{1,6})(?!\w)", text)))
    if prs:
        _agent_log(now, {"at": now, "tid": payload.get("tool_use_id") or "", "desc": str(ti.get("description") or "")[:200],
                         "transcript": payload.get("transcript_path") or "", "prs": prs})


def note_agent_stop(payload, now=None):
    """SubagentStop hook: mark the dispatch whose tool use launched this subagent as ended (its meta file names the tool use)."""
    t = payload.get("agent_transcript_path") or ""
    tid = (_load(os.path.splitext(t)[0] + ".meta.json", {}) or {}).get("toolUseId") if t else None
    if tid:
        now = now or time.time()
        _agent_log(now, {"at": now, "ended": tid})


def _agent_log(now, ent):
    """Append one line to agent-prs.jsonl under its lock, dropping lines older than in_flight_max_min."""
    with _locked("agent-prs") as got:
        if not got:
            return
        try:
            with open(path("agent-prs.jsonl")) as fh:
                keep = [l for l in fh if _agent_entry(l, now)]
        except OSError:
            keep = []
        tmp = "%s.tmp.%d" % (path("agent-prs.jsonl"), os.getpid())
        with open(tmp, "w") as fh:
            fh.writelines(keep + [json.dumps(ent) + "\n"])
        os.replace(tmp, path("agent-prs.jsonl"))


def _agent_entry(line, now):
    try:
        e = json.loads(line)
        return e if now - float(e["at"]) < cfg()["in_flight_max_min"] * 60 else None
    except (ValueError, KeyError, TypeError):
        return None


def _agent_launched(e):
    """True when a subagent meta file written after the dispatch names its tool use (it launched)."""
    d = os.path.join(os.path.splitext(e.get("transcript") or "")[0], "subagents")
    try:
        names = [n for n in os.listdir(d) if n.startswith("agent-") and n.endswith(".meta.json")]
    except OSError:
        return False
    for n in names:
        p = os.path.join(d, n)
        try:
            if os.stat(p).st_mtime < float(e["at"]) - 60:
                continue
        except OSError:
            continue
        meta = _load(p, {}) or {}
        if (meta.get("toolUseId") == e["tid"]) if e.get("tid") else (meta.get("description") == e.get("desc")):
            return True
    return False


def _work_in_flight(now):
    """[(PR numbers or None, branch, task, evidence)] for live rdispatch runs and open background Agent dispatches."""
    out, runs = [], cfg()["rdispatch_runs"]
    try:
        names = os.listdir(runs) if runs else []
    except OSError:
        names = []
    for n in names:
        st = _load(os.path.join(runs, n, "state.json"), None)
        if not isinstance(st, dict) or st.get("status") != "running":
            continue
        try:
            os.kill(int(st["pid"]), 0)  # the liveness rule of rdispatch.py pid_alive
        except PermissionError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            continue
        sp = st.get("spec") if isinstance(st.get("spec"), dict) else {}
        dest = re.fullmatch(r"#(\d+)", str(sp.get("dest") or ""))
        out.append(({int(dest.group(1))} if dest else None, str(sp.get("branch") or ""), str(st.get("task") or ""), "rdispatch " + n))
    try:
        with open(path("agent-prs.jsonl")) as fh:
            entries = [e for e in (_agent_entry(l, now) for l in fh) if e]
    except OSError:
        entries = []
    ended = {e["ended"] for e in entries if e.get("ended")}
    for e in entries:
        if e.get("prs") and e.get("tid") not in ended and _agent_launched(e):
            out.append((set(e["prs"]), "", "", "agent dispatch %s" % (e.get("tid") or e.get("desc"))))
    return out


def in_flight(item, now, cache):
    """Structured evidence that a pr item's work is running, "" when none; a read failure is no evidence."""
    if item.get("kind") != "pr" or not item.get("pr"):
        return ""
    try:
        if "flight" not in cache:
            cache["flight"] = _work_in_flight(now)
        n, head = int(item["pr"]), item.get("branch") or ""
        for prs, branch, task, ev in cache["flight"]:
            if ((prs and n in prs) or re.match(r"(?:pr)?%d(?:-|$)" % n, task)
                    or (branch and (branch == head or branch.startswith("land/%d-" % n)))):
                return ev
    except Exception as e:
        record_error("in-flight", e)
    return ""


def owned_items(sid, now):
    """Overdue items of a fresh report whose owner resolves to this session and that have not moved since."""
    rep, at = _fresh_report(now)
    if not rep or not sid:
        return []
    end, out = time.time() + cfg()["stop_budget_s"], []
    try:
        source().deadline = end
    except AttributeError:
        pass
    for i in rep.get("items") or []:
        if not _owed_item(i) or owner_session(i) != sid:
            continue
        try:
            if time.time() < end and moved(i, at):
                continue
            unverified = time.time() >= end
        except Exception as e:
            record_error("moved", e)
            unverified = True
        out.append(dict(i, unverified=True) if unverified else i)
    cache, kept = {}, []
    for i in out:
        ev = in_flight(i, now, cache)
        if ev:
            _log("in-flight item=%s (%s); not refused" % (i["id"], ev))
        else:
            kept.append(i)
    return kept


def item_state_path(item_id):
    return path(os.path.join("item-state", hashlib.sha1(item_id.encode()).hexdigest()[:16] + ".json"))


def _count_refusal(items, sid, now, escalate):
    """Add one refusal to each item's state file; mark the items escalated when a cap ended the stop."""
    for i in items:
        p = item_state_path(i["id"])
        ent = _load(p, {}) or {}
        ent.update(id=i["id"], owner_sid=sid, refusals=int(ent.get("refusals") or 0) + (0 if escalate else 1))
        if escalate and not ent.get("escalated_at"):
            ent.update(escalated_at=now, escalated_sid=sid)
        try:
            _save(p, ent)
        except OSError:
            pass


def _items_text(items):
    return "; ".join("%s (%s min)%s: %s" % (i["id"], i.get("age_min", i.get("minutes")) if i.get("age_min", i.get("minutes")) is not None else "?",
                                             " [could not verify]" if i.get("unverified") else "", i.get("next", "")) for i in items[:12])


def enforce_reason(payload, now):
    """Refusal while this session owns overdue items, at most refusal_cap times within one turn.

    Past the cap the stop ends and the items escalate; every later turn is refused again until they move."""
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
    _count_refusal(items, sid, now, escalate=False)
    _log("block session=%s n=%d items=%s" % (sid, chain + 1, key))
    return ("Work owed by this session: %s. Act on each now; only the item's own state change releases it: a commit or push "
            "on its branch, a merge, a close, ready for review, a new head, a deleted branch, a run started or retired. A message, "
            "a queue note or a ledger line does not. A hand-off moves the block to the new owner. After %d refusals in a turn "
            "the stop ends and the items go on the escalation list; every later turn is refused again until they move."
            % (_items_text(items), c["refusal_cap"]))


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
    """({key: text}, unknown keys) for conditions that concern every session: HOLD, weekly usage, the source's notices.

    "week" is unknown when rate_limits_file is set but holds no numeric reading."""
    c, out, unknown = cfg(), {}, set()
    if os.path.exists(path("HOLD")):
        out["hold"] = "stop file %s is present: start no new work" % path("HOLD")
    doc = _load(os.path.expanduser(c["rate_limits_file"]), {}) if c["rate_limits_file"] else {}
    doc = doc if isinstance(doc, dict) else {}
    week = doc.get("rate_limits") if isinstance(doc.get("rate_limits"), dict) else doc
    pct = (week.get("seven_day") or {}).get("used_percentage") if isinstance(week.get("seven_day"), dict) else None
    if isinstance(pct, (int, float)) and pct >= c["week_stop_pct"]:
        out["week"] = "weekly usage %s%%: bring work in hand to a coherent stop and halt" % pct
    elif c["rate_limits_file"] and not isinstance(pct, (int, float)):
        unknown.add("week")
    for n in (rep or {}).get("notices") or []:
        if isinstance(n, dict) and n.get("key") and n.get("text"):
            out["src:%s" % n["key"]] = str(n["text"])
    return out, unknown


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
    (notices, unknown), gseen = global_notices(rep), ws.setdefault("global_woken", {})
    fb = _session_of(_routine_fallback(), _roles())
    if fb:
        # A notice that clears is sent again when it returns; an unreadable input (or no fresh report) keeps its key.
        done = [k for k in gseen.get(fb) or [] if k in notices or k in unknown or (rep is None and k.startswith("src:"))]
        new = [k for k in sorted(notices) if k not in done]
        if new and send(fb, ",".join(new), "; ".join(notices[k] for k in new), "-global"):
            done += new
        gseen[fb] = done
    by_sid = {}
    if not os.path.exists(path("HOLD")):
        cache = {}
        for i in (rep or {}).get("items") or []:
            if _owed_item(i) and not in_flight(i, now, cache):
                by_sid.setdefault(owner_session(i), []).append(i)
        d = _dispatch_item(now)
        if d:
            by_sid.setdefault(owner_session(d), []).append(d)
    if by_sid.pop("", None):
        _log("wake unresolved owners: no session registered for the owner role (register with --role)")
    woken = ws.setdefault("woken", {})
    for sid, items in sorted(by_sid.items()):
        key = ",".join(sorted(i["id"] for i in items))
        last = woken.get(sid) or {}
        if last.get("key") == key and now - last.get("at", 0) < c["wake_repeat_min"] * 60:
            continue
        if send(sid, key, "Work owed by this session: %s. Act on each now." % _items_text(items), ""):
            woken[sid] = {"key": key, "at": now}
    try:
        _save(path("wake-state.json"), ws)
    except OSError:
        pass
    return out


if __name__ == "__main__":
    if sys.argv[1:2] == ["--role"] and len(sys.argv) == 3:
        print(register_role(sys.argv[2]))
        sys.exit(0)
    if sys.argv[1:2] in (["--agent-dispatch"], ["--agent-stop"]):
        try:
            (note_agent if sys.argv[1] == "--agent-dispatch" else note_agent_stop)(json.load(sys.stdin))
        except Exception as e:  # a recording failure only means no in-flight evidence
            record_error(sys.argv[1], e)
        sys.exit(0)
    reason = stop_reason(json.load(sys.stdin))
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
