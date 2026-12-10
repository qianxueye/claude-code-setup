#!/usr/bin/env python3
"""Stop hook: refuse a session's stop while it owns an overdue work item that has not moved.

Items come from the report written by tools/work-owed-watch.py. Design and config: README section "欠账 Stop 守卫".
Paths, roles, routing and thresholds come from one JSON config (WORK_OWED_CONFIG).
"""
from __future__ import annotations

import datetime
import fcntl
import hashlib
import importlib.util
import json
import os
import re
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
    "refusal_cap": 3,  # refusals per turn (a stop_hook_active chain) before the stop ends and the items escalate
    "stop_budget_s": 20,  # total time one stop may spend verifying items; keep it under the hook timeout
    "report_stale_min": 40,  # an older report is not judged
    "branch_min_age_min": 60,  # a branch or leftover item younger than this (since first seen) is not owed yet
    "seen_keep_min": 45,  # an item absent this long, with every collector healthy, loses its first-seen time
}
SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SOURCE = []


def cfg():
    """Config: DEFAULTS overlaid by the JSON file named in WORK_OWED_CONFIG (default <state_dir>/config.json)."""
    path = os.environ.get("WORK_OWED_CONFIG") or os.path.join(DEFAULTS["state_dir"], "config.json")
    doc = _load(path, {})
    out = dict(DEFAULTS, **(doc if isinstance(doc, dict) else {}))
    for k in ("state_dir", "report", "runs_dir", "source"):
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


def register_role(name, now=None):
    """Record the calling session (CLAUDE_CODE_SESSION_ID) as the holder of a role."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not sid:
        return "no CLAUDE_CODE_SESSION_ID: run this from inside the session that takes the role"
    os.makedirs(cfg()["state_dir"], exist_ok=True)
    with open(path("roles.lock"), "a") as lock:
        if not _lock_within(lock, ROLE_LOCK_WAIT_S):
            msg = "roles lock busy for %ss; role %s was not registered" % (ROLE_LOCK_WAIT_S, name)
            print("register_role: " + msg, file=sys.stderr)
            _log(msg)
            return msg
        doc = _load(path("roles.json"), {}) or {}
        roles = doc.get("roles") if isinstance(doc.get("roles"), dict) else {}
        roles[name] = {"session": sid, "at": now or time.time()}
        _save(path("roles.json"), {"roles": roles})
    return "role %s -> session %s" % (name, sid)


def _run_dir(item):
    """Run directory of a run item, or of the Codex run a branch item carries in task."""
    base = cfg()["runs_dir"]
    job = item.get("task") or (item.get("id", "").split(":", 1)[-1] if item.get("kind") == "run" else "")
    return os.path.join(base, job) if base and job and item.get("kind") in ("run", "branch") else ""


def _started_since(path, at):
    """True when the run's run-meta.json records a start at or after at; the file's mtime is not read."""
    try:
        return float((_load(path, {}) or {}).get("started") or 0) >= at
    except (TypeError, ValueError):
        return False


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
    owner its run-meta.json records, as `codex-local.py report` reads it, not to the lane its host routes to."""
    fallback, roles, live = cfg()["fallback_role"], _roles(), live_sessions()
    if item.get("kind") == "wait":
        return fallback
    meta = _run_meta(item)
    key = item.get("route_key") or (meta.get("host") if item.get("kind") == "run" else "") or item.get("branch") or ""
    raw = meta.get("owner") if isinstance(meta.get("owner"), str) else ""
    entry = roles.get(raw)   # one registry snapshot: a registered role keeps its exact spelling (names may hold spaces), anything else is trimmed
    recorded = raw if isinstance(entry, dict) and entry.get("session") else raw.strip()
    # A claim is the recorded hand-off and stands alone (a gone recipient takes the fallback); without one the run-meta owner is next.
    for label in (_claim(item) or recorded, item.get("owner_hint"), _route(item.get("kind"), key)):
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
    return out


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


def stop_reason(payload, now=None):
    """Reason to refuse this stop, or None; an exception fails open and is recorded for the watch's suppressed list."""
    try:
        return enforce_reason(payload, now or time.time())
    except Exception as e:
        _log("enforce error %s" % str(e)[:150])
        record_error("enforce", e)
        return None


if __name__ == "__main__":
    if sys.argv[1:2] == ["--role"] and len(sys.argv) == 3:
        print(register_role(sys.argv[2]))
        sys.exit(0)
    reason = stop_reason(json.load(sys.stdin))
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
