#!/usr/bin/python3
"""Coordinator state snapshot: capped edits of one task record and a SessionStart hook that injects it."""
import argparse
import calendar
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RECORDS = os.path.join(HERE, "records.py")
ITEM = re.compile(r"^(\d+)\. ")
TIMES = re.compile(r"^<!-- set-times ([\d= ]*)-->$")
SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
BASE_BEFORE = re.compile(r"\b(?:base|local|unpushed)\W+(?:\w+\W+){0,2}$", re.I)
OTHER_REPO = re.compile(r"([\w.-]+/[\w.-]+|[A-Za-z]+(?:-[A-Za-z]+)+)(?:\s+PR)?\s*$")


def cfg():
    with open(os.path.expanduser(os.environ.get("SESSION_STATE_CONFIG") or os.path.join(HERE, "session-state.json"))) as f:
        return json.load(f)


def records(args, stdin=None, timeout=30):
    return subprocess.run(["/usr/bin/python3", RECORDS] + args, input=stdin, capture_output=True, text=True, timeout=timeout)


def get_record(rid, timeout=30):
    r = records(["get", rid], timeout=timeout)
    if r.returncode:
        raise RuntimeError("records get failed: " + r.stderr.strip()[:200])
    return json.loads(r.stdout)


def read_body(rid):
    return get_record(rid)["data"]["body"]


def split(body):
    """Header lines and {number: text} items; a non-item line after the first item continues the previous item."""
    head, items, last = [], {}, None
    for ln in body.rstrip("\n").split("\n"):
        m = ITEM.match(ln)
        if m:
            last = int(m.group(1))
            items[last] = ln[m.end():]
        elif last is None:
            head.append(ln)
        else:
            items[last] += "\n" + ln
    return head, items


def join(head, items):
    return "\n".join(head + ["%d. %s" % (n, items[n]) for n in sorted(items)]) + "\n"


def pop_times(head):
    """Head without its set-times line, and {item number: epoch seconds the item was last set}."""
    times, rest = {}, []
    for ln in head:
        m = TIMES.match(ln)
        if m:
            times.update({int(k): int(v) for k, _, v in (p.partition("=") for p in m.group(1).split()) if k.isdigit() and v.isdigit()})
        else:
            rest.append(ln)
    return rest, times


def put_times(head, times, items):
    live = {n: t for n, t in times.items() if n in items}
    return head + (["<!-- set-times %s -->" % " ".join("%d=%d" % (n, live[n]) for n in sorted(live))] if live else [])


def cap_check(body, items, c):
    if len(body) > c["max_body_chars"]:
        return "body %d chars exceeds max_body_chars %d" % (len(body), c["max_body_chars"])
    if len(items) > c["max_items"]:
        return "%d items exceeds max_items %d" % (len(items), c["max_items"])
    for n, t in items.items():
        for i, seg in enumerate(t.split("\n")):
            size = len("%d. %s" % (n, seg)) if i == 0 else len(seg)
            if size > c["max_item_chars"]:
                return "item %d line is %d chars, exceeds max_item_chars %d" % (n, size, c["max_item_chars"])
    return ""


def store(rid, body, items, current=None):
    c = cfg()
    why = cap_check(body, items, c)
    if why:
        print("refused: " + why, file=sys.stderr)
        return 2
    if body == current:
        print("unchanged")
        return 0
    if not os.environ.get("RECORDS_ACTOR"):
        print("refused: RECORDS_ACTOR is not set", file=sys.stderr)
        return 2
    r = records(["task-update", rid, "--body-file", "-"], stdin=body)
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    return r.returncode


def role_of(sid, c):
    try:
        with open(os.path.expanduser(c["roles_file"])) as f:
            roles = json.load(f).get("roles") or {}
    except (OSError, ValueError):
        return []
    return [k for k, v in roles.items() if isinstance(v, dict) and v.get("session") == sid]


def _utc(s):
    try:
        return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Budget:
    """One wall-clock deadline for a whole check; left() raises TimeoutError once it has passed."""

    def __init__(self, total):
        self.end = time.monotonic() + total

    def left(self):
        r = self.end - time.monotonic()
        if r <= 0:
            raise TimeoutError("deadline")
        return r


def _git(args, b):
    return subprocess.run(["git"] + args, capture_output=True, text=True, timeout=b.left()).stdout


def _worktrees(clone, b):
    """{branch: worktree path} from one `git worktree list --porcelain`."""
    out, path, res = _git(["-C", clone, "worktree", "list", "--porcelain"], b), None, {}
    for ln in out.splitlines():
        if ln.startswith("worktree "):
            path = ln[9:]
        elif ln.startswith("branch refs/heads/") and path:
            res[ln[18:]] = path
    return res


def _runs_of(c, now):
    """Run states started within run_lookback_hours."""
    res = []
    d = os.path.expanduser(c["runs_dir"])
    for name in os.listdir(d) if os.path.isdir(d) else []:
        try:
            with open(os.path.join(d, name, "state.json")) as f:
                st = json.load(f)
        except (OSError, ValueError):
            continue
        t = _utc(st.get("started") or st.get("updated"))
        if t and now - t <= c["run_lookback_hours"] * 3600:
            res.append(st)
    return res


def _queue_lines(c, b, role):
    """[run] queue items whose owner= is the role, through the queue parser tool; none when queue_record or the parser is absent."""
    parser = os.path.join(HERE, c.get("queue_parser") or "")
    if not c.get("queue_record") or not c.get("queue_parser") or not os.path.isfile(parser):
        return []
    body = get_record(c["queue_record"], b.left())["data"]["body"]
    mod = _load_module("queue_parser", parser)
    return [i for i in mod.parse_queue(body)["items"] if i["mark"] == "run" and i.get("owner") == role]


def _cache(c):
    """GitHub snapshot and PR/issue number types from the cache directory; no fetch."""
    d = os.path.expanduser(c.get("github_cache_dir", "~/.claude/tools/atc-coordinator"))
    out = []
    for name in ("snapshot.json", "numbers.json"):
        try:
            with open(os.path.join(d, name)) as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            out.append({})
    return out


def _drift(body, wrote, c):
    """(drift lines, notes): snapshot items whose PR facts in the cached GitHub snapshot moved since the item was set."""
    snap, types = _cache(c)
    home = set(c.get("home_repos") or [])
    if not isinstance(snap, dict) or snap.get("v") != 1:
        return [], []
    opens = {p["number"]: p for p in snap.get("open") or []}
    fetched = snap.get("fetched_at") or 0
    head, items = split(body)
    times = pop_times(head)[1]
    drift, skipped = [], []
    for n in sorted(items):
        text, set_at = items[n], times.get(n) or wrote
        prs, owned, cur_pr = [], {}, None
        for m in re.finditer(r"#(\d+)\b|\b[0-9a-f]{7,40}\b", text):
            before = text[:m.start()]
            if m.group(1):
                o = OTHER_REPO.search(before)
                cur_pr = None if o and o.group(1) not in home else int(m.group(1))
                if o and o.group(1) not in home:
                    continue
                prs.append(cur_pr)
                continue
            sha = m.group(0)
            if cur_pr is None or not re.search(r"[a-f]", sha) or re.match(r"^[a-f]\d+$", sha) or BASE_BEFORE.search(before):
                continue
            owned.setdefault(cur_pr, [])
            if sha not in owned[cur_pr]:
                owned[cur_pr].append(sha)
        prs = sorted(set(prs))
        if not prs:
            continue
        if fetched < set_at:
            skipped.append(n)
            continue
        for num in prs:
            shas = owned.get(num, [])
            pr = opens.get(num)
            if pr is None:
                if types.get(str(num)) != "pr" and str(num) in types:
                    continue
                state = ((snap.get("refs") or {}).get(str(num)) or {}).get("state") or "not open"
                if not re.search(r"merged|closed|superseded", text, re.I):
                    drift.append("drift: item %d #%d %s" % (n, num, state.lower()))
                continue
            cur = pr.get("head") or ""
            if shas and not any(cur.startswith(s) for s in shas):
                drift.append("drift: item %d #%d head now %s, item names %s" % (n, num, cur[:7], ",".join(shas)))
            marks = [m for m in pr.get("markers") or [] if m.get("sha") == cur and _utc(m.get("at")) > set_at]
            if marks:
                m = max(marks, key=lambda x: _utc(x.get("at")))
                drift.append("drift: item %d #%d verdict %s on %s at %s after the item" % (n, num, m.get("verdict"), cur[:7], m.get("at")))
    return drift, (["drift: skipped items %s (set after the GitHub cache)" % ",".join(map(str, skipped))] if skipped else [])


def _compute(rid, c, b):
    now = time.time()
    with open(os.path.expanduser(c["roles_file"])) as f:
        roles = json.load(f).get("roles") or {}
    holders = {v.get("session") for v in roles.values() if isinstance(v, dict)}
    me = (roles.get(c["role"]) or {}).get("session")
    if not me:
        raise RuntimeError("role %s not registered" % c["role"])
    rec = get_record(rid, b.left())
    body, wrote = rec["data"]["body"], _utc(rec.get("updated_at"))
    res = {"missing": [], "owed": [], "changed": [], "stale": [], "drift": [], "notes": []}
    res["drift"], res["notes"] = _drift(body, wrote, c)
    runs = _runs_of(c, now)
    mine = [r for r in runs if r.get("owner") == me or r.get("owner") not in holders]
    named = lambda r: r["id"] in body or bool((r.get("spec") or {}).get("task") and r["spec"]["task"] in body)
    branch = lambda r: (r.get("spec") or {}).get("branch") or ""
    wt, dirt = _worktrees(os.path.expanduser(c["clone"]), b), {}

    def dirty(br):
        if br not in dirt:
            p = wt.get(br)
            dirt[br] = bool(p and os.path.isdir(p) and _git(["-C", p, "status", "--porcelain"], b).strip())
        return dirt[br]

    for r in mine:
        if r.get("owner") in (me, os.environ.get("CLAUDE_CODE_SESSION_ID")) and (r.get("status") in ("running", "setup") or not r.get("acked")) and not named(r):
            res["missing"].append("missing: run %s %s (%s%s)" % (r["id"], (r.get("spec") or {}).get("task", ""), r.get("status"),
                                                                "" if r.get("acked") else ", not acked"))
        if named(r) and r.get("status") not in ("running", "setup") and _utc(r.get("updated")) > wrote:
            res["changed"].append("changed since snapshot: %s now %s" % (r["id"], r.get("status")))
    newest = {}
    for r in mine:
        if branch(r) and _utc(r.get("updated")) >= _utc((newest.get(branch(r)) or {}).get("updated")):
            newest[branch(r)] = r
    for br, r in sorted(newest.items()):
        if r.get("status") == "accepted" and r.get("acked") and now - _utc(r.get("updated")) > c["dirty_grace_min"] * 60 and dirty(br):
            res["owed"].append("collection owed: %s %s" % (r["id"], br))
    refs = {}
    for ln in _git(["-C", os.path.expanduser(c["clone"]), "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/remotes/origin"], b).splitlines():
        name, _, sha = ln.partition(" ")
        refs[name] = sha
    guard = None
    for br in sorted({branch(r) for r in mine if branch(r)}):
        head, remote = refs.get("refs/heads/" + br), refs.get("refs/remotes/origin/" + br)
        if not head or head == remote or br in body or head[:7] in body:
            continue
        if _git(["-C", os.path.expanduser(c["clone"]), "for-each-ref", "--count=1", "--contains", head, "refs/remotes/origin"], b).strip():
            continue  # pushed: origin is ahead, or the PR branch has another name (collect-to-pr pushes land/* there)
        guard = guard or _load_module("dispatch_stop_guard_w", os.path.join(os.path.dirname(HERE), "hooks", "dispatch-stop-guard.py"))
        if not getattr(guard, "_wave_exempt", lambda _b: False)(br):
            res["missing"].append("missing: branch %s unpushed (head %s)" % (br, head[:7]))
    for q in _queue_lines(c, b, c["role"]):
        n = q.get("pr")
        named = re.search(r"#%d\b" % n, body) if n else re.search(r"(?<![\d.])%s(?!\d)" % re.escape(str(q["id"])), body)
        if not named:  # an item without a PR yet (pr=new) is named by its queue id
            res["missing"].append("missing: queue %s %s" % (q["id"], "#%d" % n if n else "(no PR number)"))
    for r in runs:
        if r["id"] in body and r.get("status") not in ("running", "setup") and r.get("acked") and not dirty(branch(r)):
            res["stale"].append("stale: %s" % r["id"])
    return res


def check(rid=None):
    """In-flight work the snapshot does not name: {missing, owed, changed, stale, incomplete}; never raises."""
    res = {"missing": [], "owed": [], "changed": [], "stale": [], "drift": [], "notes": [], "incomplete": ""}
    try:
        c = cfg()
        res.update(_compute(rid or c["record"], c, _Budget(c["check_deadline_s"])))
    except (TimeoutError, subprocess.TimeoutExpired):
        res["incomplete"] = "deadline"
    except Exception as ex:
        res["incomplete"] = "%s: %s" % (type(ex).__name__, str(ex)[:100])
    return res


def brief(res):
    """One line of at most 300 chars, empty when nothing needs saying."""
    if res["incomplete"]:
        return "Snapshot check: incomplete (%s)" % res["incomplete"]
    parts = res["missing"] + res["owed"] + res["changed"] + res["drift"]
    line = "Snapshot check: " + "; ".join(parts)
    return "" if not parts else line if len(line) <= 300 else line[:297] + "..."


def refusable(res):
    return [] if res["incomplete"] else res["missing"] + res["owed"] + res["changed"] + res["drift"]


def cmd_check(rid, short):
    res = check(rid)
    if short:
        line = brief(res)
        if line:
            print(line)
    elif res["incomplete"]:
        print(brief(res))
    else:
        for k in ("missing", "owed", "changed", "drift", "notes", "stale"):
            for ln in res[k]:
                print(ln)
        if not any(res.values()):
            print("clean")
    return 1 if refusable(res) else 0


def hook():
    try:
        c = cfg()
        d = json.load(sys.stdin)
        roles = role_of(d.get("session_id"), c)
        if c["role"] in roles:
            print("Coordinator state snapshot (%s):" % c["record"])
            print(read_body(c["record"]))
            line = brief(check())
            if line:
                print(line)
        elif d.get("source") == "clear" and not roles and d.get("cwd") == c["workspace_root"]:
            print(c["clear_hint"])
    except Exception as ex:
        print("session-state hook: %s: %s" % (type(ex).__name__, str(ex)[:150]), file=sys.stderr)
    return 0


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    ck = sub.add_parser("check")
    ck.add_argument("--record")
    ck.add_argument("--brief", action="store_true")
    for name in ("show", "set", "drop", "write", "hook"):
        s = sub.add_parser(name)
        if name != "hook":
            s.add_argument("--record")
        if name == "set":
            s.add_argument("n", type=int)
            s.add_argument("text")
        if name == "drop":
            s.add_argument("n", type=int)
    a = p.parse_args()
    if a.cmd == "check":
        return cmd_check(a.record, a.brief)
    if a.cmd == "hook":
        return hook()
    rid = a.record or cfg()["record"]
    if a.cmd == "show":
        sys.stdout.write(read_body(rid))
        return 0
    if a.cmd == "write":
        body = sys.stdin.read()
        cur = read_body(rid)
        old = split(cur)
        head, times = pop_times(split(body)[0])
        items = split(body)[1]
        times = {**pop_times(old[0])[1], **times}
        times.update({n: int(time.time()) for n, t in items.items() if old[1].get(n) != t})
        return store(rid, join(put_times(head, times, items), items), items, cur)
    cur = read_body(rid)
    head, items = split(cur)
    head, times = pop_times(head)
    if a.cmd == "set":
        items[a.n] = a.text
        times[a.n] = int(time.time())
    elif a.n in items:
        del items[a.n]
    else:
        print("refused: item %d absent" % a.n, file=sys.stderr)
        return 2
    return store(rid, join(put_times(head, times, items), items), items, cur)


if __name__ == "__main__":
    sys.exit(main())
