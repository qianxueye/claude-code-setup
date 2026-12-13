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
import math
import os
import re
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
DEFAULTS = {
    "state_dir": HOME + "/.claude/work-owed",  # holds roles.json, state.json, item-state/, ENFORCE-ON, HOLD
    "report": "",  # default: <state_dir>/report.json
    "runs_dir": "",  # one directory per run: run-meta.json, CLAIMED, RETIRED, STOPPED
    "source": "",  # path of a work-source module; default: tools/work_sources/gh_queue.py next to this hook
    "fallback_role": "coordinator",
    "routine_role": "supervisor",  # takes items no routed role holds while reachable(); else fallback_role does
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
    "notice_recipients": {},  # notice key ("hold", "week", "src:<key>", "*") -> roles; empty: built in cfg() from the two roles
    "socket_probe_s": 0.5,  # connect timeout of the reachable() inbox probe
    "rdispatch_runs": "",  # rdispatch runs directory read for in-flight evidence; empty disables
    "rdispatch_repos": {},  # rdispatch spec.repo key -> "owner/name"; an unmapped run is no evidence
    "agent_pr_key": "Work-PR",  # leading prompt lines "Work-PR: owner/name#N, <pull URL>" declare a background Agent's PRs
    "pr_url_hosts": ["github.com"],  # hosts whose https://<host>/owner/name/pull/N URLs count on a Work-PR line
    "pr_ref_digits": [2, 6],  # digit count range of a PR number in an rdispatch task or land/ branch name
    "in_flight_max_min": 90,  # minutes a launched background Agent counts as its PRs' work in flight
}
SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SOURCE = []


def config_path():
    return os.environ.get("WORK_OWED_CONFIG") or os.path.join(DEFAULTS["state_dir"], "config.json")


def cfg():
    """Config: DEFAULTS overlaid by the JSON file named in WORK_OWED_CONFIG (default <state_dir>/config.json)."""
    doc = _load(config_path(), {})
    out = dict(DEFAULTS, **(doc if isinstance(doc, dict) else {}))
    for k in ("state_dir", "report", "runs_dir", "source", "dispatch_guard", "rdispatch_runs"):
        out[k] = os.path.expanduser(out[k])
    out["report"] = out["report"] or os.path.join(out["state_dir"], "report.json")
    fb, rt, t = out["fallback_role"], out["routine_role"], out["notice_recipients"]
    # A configured non-empty table replaces the default whole.
    out["notice_recipients"] = t if isinstance(t, dict) and t else {"hold": [fb, rt], "week": [fb, rt], "*": [rt]}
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


_REACH = {}  # session id -> _reach() answer, cleared at the start of each stop or wake pass


def _reach(sid):
    """True when sid is a registered session and a connect to its inbox socket succeeds within socket_probe_s; cached per pass."""
    if sid not in _REACH:
        ok, sock = False, (_socket_of(sid) if sid and sid in live_sessions() else "")
        if sock:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                    c.settimeout(float(cfg()["socket_probe_s"]))
                    c.connect(sock)
                ok = True
            except (OSError, ValueError):
                ok = False
        _REACH[sid] = ok
    return _REACH[sid]


def reachable(label):
    """True when the session a role or session id resolves to answers the _reach() probe."""
    return bool(label) and _reach(_session_of(label, _roles()))


def _routine_fallback():
    """routine_role while reachable(), else fallback_role: the owner of work no routed role holds."""
    c = cfg()
    return c["routine_role"] if c["routine_role"] and reachable(c["routine_role"]) else c["fallback_role"]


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


CLAIM_TIME = re.compile(r"\s+[0-9]{2}:[0-9]{2}Z$")  # the stamp hand-written CLAIMED lines carry


def _handoff_wrote(d, line):
    """True when line is the `to` of any HANDOFFS.jsonl record, or that file exists but a record cannot be read.

    Any record, not only the last: handoff appends the log before it rewrites CLAIMED."""
    try:
        with open(os.path.join(d, "HANDOFFS.jsonl"), encoding="utf-8") as fh:
            recs = [l for l in fh.read().splitlines() if l.strip()]
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    for l in recs:
        try:
            rec = json.loads(l)
        except ValueError:
            return True
        if not (isinstance(rec, dict) and isinstance(rec.get("to"), str)) or rec["to"].strip() == line:
            return True
    return False


def _claim(item, roles):
    """Owner named by CLAIMED's first line; never a prefix of it. Rules: README "欠账 Stop 守卫", 交接.

    A line handoff wrote is exact; a hand-written one is looked up whole, then without a trailing HH:MMZ stamp."""
    d = _run_dir(item)
    if not d:
        return ""
    try:
        with open(os.path.join(d, "CLAIMED")) as fh:
            line = fh.readline().strip()
    except (OSError, ValueError):
        return ""
    if not line or _session_of(line, roles) or _handoff_wrote(d, line):
        return line
    bare = CLAIM_TIME.sub("", line)
    return bare if bare != line and _session_of(bare, roles) else line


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
    """The single owner (a role or a session id) of one item; an owner with no live session falls to _routine_fallback().

    Resolved at stop time: a hand-off (a new CLAIMED file) moves the block to the new owner; a run with no claim belongs to the
    owner its run-meta.json records, as `local-agents-run.py report` reads it, not to the lane its host routes to."""
    c, roles, live = cfg(), _roles(), live_sessions()
    fallback = c["fallback_role"]
    if item.get("kind") == "wait":
        return fallback
    meta = _run_meta(item)
    hints = {} if item.get("unverified") and item.get("kind") == "run" else item  # carried-over run fields were not re-read
    key = hints.get("route_key") or (meta.get("host") if item.get("kind") == "run" else "") or item.get("branch") or ""
    raw = meta.get("owner") if isinstance(meta.get("owner"), str) else ""
    entry = roles.get(raw)   # one registry snapshot: a registered role keeps its exact spelling (names may hold spaces), anything else is trimmed
    recorded = raw if isinstance(entry, dict) and entry.get("session") else raw.strip()
    routine = _session_of(c["routine_role"], roles) if c["routine_role"] else ""
    # A claim is the recorded hand-off and stands alone (a gone recipient takes the fallback); without one the run-meta owner is next.
    for label in (_claim(item, roles) or recorded, hints.get("owner_hint"), hints.get("owner_fallback"), _route(item.get("kind"), key)):
        sid = _session_of(label, roles)
        if label and sid and sid in live and (sid != routine or _reach(sid)):
            return label
    return _routine_fallback()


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

    unknown is True when the dispatch guard failed, including owed() raising StateUnreadable; no item is None when the guard
    is missing or no dispatch was ever recorded."""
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
        _log("dispatch guard failed (%r); dispatch key kept, no dispatch wake this pass" % e)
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


ENDED_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
QUALIFIED = re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})#([0-9]{1,9})")
# /owner/name/pull/N, then at most one listed subpath: files, checks, commits or commits/<sha>.
PR_PATH = re.compile(r"/([^/]+)/([^/]+)/pull/([0-9]{1,9})(?:/(?:files|checks|commits(?:/[0-9a-f]{7,40})?))?/?")


def declared_prs(prompt):
    """{(owner/name, N)} from the prompt's leading agent_pr_key lines; nothing else in a prompt is evidence."""
    c, out = cfg(), set()
    hosts = {h.lower() for h in c["pr_url_hosts"] if isinstance(h, str)} if isinstance(c["pr_url_hosts"], list) else set()
    key = str(c["agent_pr_key"]).lower() + ":"
    for line in str(prompt or "").strip().split("\n"):
        line = line.strip()
        if not line.lower().startswith(key):
            break
        for tok in re.split(r"[\s,]+", line[len(key):].strip()):
            tok, m = tok.strip("`<>"), None
            if tok.lower().startswith(("http://", "https://")):
                try:
                    u = urlsplit(tok)
                    pm = PR_PATH.fullmatch(u.path) if u.hostname in hosts else None
                    m = QUALIFIED.fullmatch("%s/%s#%s" % pm.groups()) if pm else None
                except ValueError:
                    m = None
            else:
                m = QUALIFIED.fullmatch(tok)
            if m:
                out.add((("%s/%s" % (m.group(1), m.group(2))).lower(), int(m.group(3))))
    return out


def _prune_markers(now):
    """Unlink start records and end markers older than in_flight_max_min; age is the only criterion."""
    for d in (path("agent-started"), path("agent-ended")):
        with contextlib.suppress(OSError):
            for n in os.listdir(d):
                with contextlib.suppress(OSError):
                    if now - os.stat(os.path.join(d, n)).st_mtime > cfg()["in_flight_max_min"] * 60:
                        os.unlink(os.path.join(d, n))


def note_agent(payload, now=None):
    """PreToolUse Agent hook: write one start record per background dispatch that declares its PRs on Work-PR lines."""
    ti, now = payload.get("tool_input") or {}, now or time.time()
    if ti.get("run_in_background") not in (True, "true"):
        return
    tid = payload.get("tool_use_id")
    if not (isinstance(tid, str) and ENDED_ID.fullmatch(tid)):  # the id becomes a file name
        _log("agent dispatch without a usable tool_use_id (%s): no in-flight evidence" % str(ti.get("description") or "")[:80])
        return
    _prune_markers(now)
    refs = declared_prs(ti.get("prompt"))
    if refs:
        _save(path(os.path.join("agent-started", tid + ".json")),
              {"at": now, "tid": tid, "refs": sorted([r, n] for r, n in refs), "transcript": payload.get("transcript_path") or ""})


def note_agent_stop(payload):
    """SubagentStop hook: write end markers for the payload's agent id and, when its meta file is readable, its tool use id."""
    ids = [payload.get("agent_id")]
    t = payload.get("agent_transcript_path") or ""
    meta = _load(os.path.splitext(t)[0] + ".meta.json", {}) if t else {}
    ids.append(meta.get("toolUseId") if isinstance(meta, dict) else None)
    os.makedirs(path("agent-ended"), exist_ok=True)
    for i in ids:
        if isinstance(i, str) and ENDED_ID.fullmatch(i):
            with open(os.path.join(path("agent-ended"), i), "a"):
                pass


def _proc(pid, budget):
    """(ps state, start epoch) of a process, or None when ps cannot say within budget seconds."""
    if budget <= 0:
        return None
    try:
        r = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=budget,
                           env=dict(os.environ, LC_ALL="C"))
        stat, _, when = r.stdout.strip().partition(" ")
        return (stat, time.mktime(time.strptime(when.strip(), "%a %b %d %H:%M:%S %Y"))) if r.returncode == 0 and stat else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _rdispatch_flight(st, deadline):
    """(repo, PRs, branch, evidence) for a running rdispatch state whose dispatcher is the same live process; None otherwise.

    Same process: kill(pid, 0) succeeds, ps state is not Z, and lstart is no later than started + 1 s (1 s resolution)."""
    sp = st.get("spec") if isinstance(st.get("spec"), dict) else {}
    repo = (cfg()["rdispatch_repos"] or {}).get(str(sp.get("repo") or ""))
    if st.get("status") != "running" or not isinstance(repo, str) or not repo:
        return None
    try:
        pid = int(st["pid"])
        os.kill(pid, 0)
        started = datetime.datetime.strptime(st["started"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except (OSError, KeyError, TypeError, ValueError):
        return None
    p = _proc(pid, min(2.0, deadline - time.time()))
    if p is None or p[0].startswith("Z") or p[1] > started + 1:
        return None
    lo, hi = cfg()["pr_ref_digits"]
    task, branch = str(st.get("task") or ""), str(sp.get("branch") or "")
    prs = {int(m.group(1)) for m in (re.fullmatch(r"#(\d+)", str(sp.get("dest") or "")),
                                     re.match(r"(?:pr)?(\d{%d,%d})-" % (lo, hi), task),
                                     re.match(r"land/(\d{%d,%d})-" % (lo, hi), branch)) if m}
    return repo.lower(), prs, branch, "rdispatch %s (%s)" % (st.get("id") or "?", task)


def _agent_launches(transcript, deadline, cache):
    """{tool use id: agent id} from the subagent meta files beside a session transcript; a non-object meta file is skipped."""
    d = os.path.join(os.path.splitext(transcript)[0], "subagents")
    if d not in cache:
        cache[d] = {}
        if time.time() >= deadline:
            return cache[d]
        with contextlib.suppress(OSError):
            for n in os.listdir(d):
                if time.time() >= deadline:
                    break
                meta = _load(os.path.join(d, n), None) if n.startswith("agent-") and n.endswith(".meta.json") else None
                if isinstance(meta, dict) and isinstance(meta.get("toolUseId"), str):
                    cache[d][meta["toolUseId"]] = n[len("agent-"):-len(".meta.json")]
    return cache[d]


def _mtime(entry):
    try:
        return entry.stat().st_mtime
    except OSError:
        return 0


def _ended(d, ids, deadline):
    """True when an end marker for one of ids exists or cannot be ruled out: only FileNotFoundError means no marker."""
    for i in ids:
        if time.time() >= deadline:
            return True
        try:
            os.stat(os.path.join(d, i))
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def _flights(now, deadline):
    """Running work as (repo, PRs, branch, evidence): rdispatch runs newest first, then launched, unended Agent dispatches.

    No read starts after deadline; work not read by then is no evidence."""
    out, runs, named = [], cfg()["rdispatch_runs"], []
    if runs and time.time() < deadline:
        try:
            with os.scandir(runs) as it:
                for e in it:
                    if time.time() >= deadline:
                        return out
                    named.append((_mtime(e), e.path))
        except OSError:
            named = []
    for _m, p in sorted(named, reverse=True):
        if time.time() >= deadline:
            return out
        st = _load(os.path.join(p, "state.json"), None)
        f = _rdispatch_flight(st, deadline) if isinstance(st, dict) else None
        if f:
            out.append(f)
    d, ended, cache = path("agent-started"), path("agent-ended"), {}
    try:
        names = os.listdir(d) if time.time() < deadline else []
    except OSError:
        names = []
    for n in names:
        if time.time() >= deadline:
            break
        tid = n[:-5] if n.endswith(".json") else ""  # skips _save's leftover .tmp.<pid> files
        x = _load(os.path.join(d, n), None) if tid and ENDED_ID.fullmatch(tid) else None
        try:  # a malformed record is skipped alone; _prune_markers removes it by age
            at = float(x["at"]) if isinstance(x, dict) else math.nan
            if not (isinstance(x, dict) and x.get("tid") == tid and isinstance(x.get("refs"), list)
                    and math.isfinite(at) and 0 <= now - at < cfg()["in_flight_max_min"] * 60):
                continue
            aid = _agent_launches(str(x.get("transcript") or ""), deadline, cache).get(tid)
            if not aid or _ended(ended, [i for i in (tid, aid) if ENDED_ID.fullmatch(i)], deadline):
                continue
            refs = [r for r in x["refs"] if isinstance(r, list) and len(r) == 2 and isinstance(r[0], str) and isinstance(r[1], int)]
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        for repo in {r[0] for r in refs}:
            out.append((repo, {r[1] for r in refs if r[0] == repo}, "", "agent %s" % tid))
    return out


def in_flight(item, scan):
    """Evidence text when a pr item's work is verifiably running, else ""; scan = {"now", "deadline"} and caches the read.

    Needs a verified identity, the item's repository, an exact PR match (a branch match only for a non-fork PR) and no end
    marker; any read error, malformed record or spent deadline is no evidence. Rules: README "欠账 Stop 守卫"."""
    if item.get("kind") != "pr" or not isinstance(item.get("repo"), str) or not item["repo"]:
        return ""
    try:
        n, repo, head = int(item["pr"]), item["repo"].lower(), item.get("branch") or ""
        if "flights" not in scan:
            scan["flights"] = _flights(scan["now"], scan["deadline"])
        for frepo, prs, branch, ev in scan["flights"]:
            if frepo == repo and (n in prs or (branch and branch == head and item.get("cross") is False)):
                return ev
    except Exception as e:  # noqa: BLE001 - a failed read is no evidence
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
        if _head_key(i) in (_load(item_state_path(i["id"]), {}) or {}).get("refused_heads", []):
            _count_refusal([i], sid, now, escalate=True)
            continue
        out.append(dict(i, unverified=True) if unverified else i)
    scan, kept = {"now": now, "deadline": end}, []
    for i in out:
        ev = in_flight(i, scan)
        if ev:
            _log("in-flight item=%s (%s); not refused" % (i["id"], ev))
        else:
            kept.append(i)
    return kept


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
                                             " [could not verify]" if i.get("unverified") else "", i.get("next", "")) for i in items[:SHOWN])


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
        _REACH.clear()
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
    """({key: text}, unknown keys) for conditions that concern the lanes: HOLD, weekly usage, the source's notices.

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


def recipients(key):
    """Roles that get one global notice: the reachable() roles notice_recipients lists for its key (else "*"); fallback_role when none."""
    c = cfg()
    names = c["notice_recipients"].get(key) or c["notice_recipients"].get("*") or []
    return [r for r in names if isinstance(r, str) and r and reachable(r)] or [c["fallback_role"]]


def _wake_key(item):
    """Wake-ledger key of an item: its id at its PR head or branch sha, so a new head is woken again."""
    head = item.get("head") if item.get("kind") == "pr" else item.get("sha") if item.get("kind") in ("branch", "leftover") else ""
    return "%s@%s" % (item["id"], head) if head else item["id"]


SHOWN = 12  # plain configuration: items named in one refusal or wake message


def due(led, key, now):
    """True when key is not in a session's wake ledger; a key leaves the ledger only when its item stops being owed."""
    return key not in led


def wake(now=None):
    """Post a wake message to each owner of overdue items and to each recipient of a global notice once; returns log lines.

    One pass at a time: the wake-state read, the sends and the save run under wake.lock; a busy lock skips the pass."""
    with _locked("wake") as got:
        ws = _read_state(path("wake-state.json")) if got else None
        if ws is None:
            _log("wake skipped: wake.lock busy or wake-state.json unreadable")
            return ["wake skipped: another wake pass holds the lock or the wake state is unreadable"]
        _REACH.clear()
        return _wake(now or time.time(), ws)


def _wake(now, ws):
    c, out, on, roles = cfg(), [], os.path.exists(path("ENFORCE-ON")), _roles()
    fb, routine = _session_of(c["fallback_role"], roles), _session_of(c["routine_role"], roles)

    def send(sid, key, text, kind):
        if not on:
            _log("would-wake%s session=%s items=%s" % (kind, sid, key))
            return False
        sock = _socket_of(sid)
        ok = bool(sock) and _post(sock, c["message_prefix"] + text)
        _log("wake%s session=%s ok=%s items=%s" % (kind, sid, ok, key))
        out.append("woke %s (%s)" % (sid, key) if ok else "could not wake %s: no live inbox socket recorded (%s)" % (sid, key))
        return ok

    def deliver(sid, key, text, kind):
        """The session that received the message; a failed send to routine_role goes to fallback_role in the same pass."""
        if send(sid, key, text, kind):
            return sid
        if on and fb and sid == routine and sid != fb and send(fb, key, "%s unreachable; %s" % (c["routine_role"], text), kind + "-fallback"):
            return fb
        return ""

    rep, _at = _fresh_report(now)
    notices, unknown = global_notices(rep)
    # A key confirmed absent is cleared for every recipient; an unreadable input (or no fresh report) keeps it.
    old = ws.get("global_woken") if isinstance(ws.get("global_woken"), dict) else {}
    gw = ws["global_woken"] = {k: v for k, v in old.items() if isinstance(v, dict) and (
        k in notices or k in unknown or (rep is None and k.startswith("src:")))}
    pending, unsent = {}, []
    for k in sorted(notices):
        sids = {_session_of(r, roles) for r in recipients(k)}
        if "" in sids:
            unsent.append(k)
        for sid in sids - set(gw.get(k) or {}) - {""}:
            pending.setdefault(sid, []).append(k)
    if unsent:
        _log("global notice not sent: no session registered for %s (keys %s)" % (c["fallback_role"], ",".join(unsent)))
    for sid in sorted(set(pending) - {fb}) + [fb]:  # fallback_role last, so keys a failed routine send moved to it join its message
        new = list(dict.fromkeys(k for k in pending.get(sid) or [] if sid not in (gw.get(k) or {})))
        if new and send(sid, ",".join(new), "; ".join(notices[k] for k in new), "-global"):
            for k in new:
                gw.setdefault(k, {})[sid] = now
        elif new and on and fb and sid == routine and sid != fb:
            pending.setdefault(fb, []).extend(new)
    by_sid, owed, paused = {}, set(), os.path.exists(path("HOLD"))
    if not paused:
        scan = {"now": now, "deadline": time.time() + c["stop_budget_s"]}
        for i in (rep or {}).get("items") or []:
            if _owed_item(i):
                owed.add(_wake_key(i))  # an item in flight stays owed for pruning, so its return is not a new wake
                if not in_flight(i, scan):
                    by_sid.setdefault(owner_session(i), []).append(i)
        d, unknown = _dispatch_item(now)
        if unknown:
            owed.add("dispatch")  # an unreadable dispatch state keeps its key and sends nothing for it this pass
        if d:
            owed.add(_wake_key(d))
            by_sid.setdefault(owner_session(d), []).append(d)
    if by_sid.pop("", None):
        _log("wake unresolved owners: no session registered for the owner role (register with --role)")
    old = ws.get("woken") if isinstance(ws.get("woken"), dict) else {}
    woken = {sid: {k: t for k, t in led.items() if isinstance(t, (int, float)) and (k in owed or not rep or paused)}
             for sid, led in old.items() if isinstance(led, dict)}
    woken = ws["woken"] = {sid: led for sid, led in woken.items() if led}
    for sid, items in sorted(by_sid.items()):
        led = woken.get(sid) or {}
        if not any(due(led, _wake_key(i), now) for i in items):
            continue
        # Never-sent items first, then the longest unsent, so a cut at SHOWN rotates instead of starving the tail.
        shown = sorted(items, key=lambda i: led.get(_wake_key(i), float("-inf")))[:SHOWN]
        keys = [_wake_key(i) for i in shown]  # only the keys the message names are stamped
        got = deliver(sid, ",".join(keys), "Work owed by this session: %s. Act on each now." % _items_text(shown), "")
        for x in {got, sid} if got else ():  # the owner's ledger too, so a fallback delivery is not repeated every pass
            woken.setdefault(x, {}).update(dict.fromkeys(keys, now))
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
        except Exception as e:  # noqa: BLE001 - a recording failure only means no in-flight evidence
            record_error(sys.argv[1], e)
        sys.exit(0)
    reason = stop_reason(json.load(sys.stdin))
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
