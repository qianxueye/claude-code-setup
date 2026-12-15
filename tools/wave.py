#!/usr/bin/python3
"""Waves: every ready queue item in one parallel round from one base commit; one integration at close; then publish together.

Commands: open, add, remove, mark, status, close, verify, passed-heads. State: one JSON file per wave in the wave directory (no report files).
Config: WAVE_CONFIG (default ~/.claude/tools/wave.json); keys in config/wave.example.json, design in the README section "Wave".
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
CONFIG_PATH = os.environ.get("WAVE_CONFIG") or os.path.join(HOME, ".claude", "tools", "wave.json")
DEFAULTS = {
    "repo_key": "",  # local-agents-run repo key of the wave's runs
    "clone": "",  # local clone the wave integrates in
    "remote": "origin",
    "main": "main",
    "wave_dir": "~/.claude/waves",
    "close_after_h": 4,  # plain configuration: a wave closes this long after it opens, even with runs still going
    "grace_min": 240,  # plain configuration: members are owed this long after close
    "gh_repo": "",  # gh -R value for open PRs during triage
    "queue_file": "",  # queue file in the work_sources/gh_queue.py format; empty skips triage
    "ready_marks": ["next"],  # queue marks that make a line ready to dispatch
    "generated_files": [],  # files a merge may conflict on and the regenerate commands rewrite
    "regenerate": [],  # commands (argument lists) run in the integration worktree after the merges
    "migrations": None,  # {"dir", "rechain", "heads_check"}: Alembic-style revision chain; absent means none
    "verify": {"command": [], "timeout_s": 10800, "env": {}},  # timeout is plain configuration: budget of one full run
    "pass_marker_dir": "targeted-ok",  # under the git common dir; a marker per verified member head; "" writes none
    "sign_commits": False,  # sign the merge and rechain commits made on member branches
    "git_signed": "",  # optional git wrapper used for those signed commits
    "commit_trailer": "",
    "risks": ["money", "stop", "security"],
    "risk_hint": r"(?i)\b(money|payments?|billing|credentials?|secrets?|auth\w*|permissions?)\b",
}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
KV_RE = re.compile(r"(\w+)=([^\s}]+)")
LIVE = ("open", "closed", "verified")  # states whose member branches are not yet published
CLOSED_MARKS = ("done", "later", "ask")  # queue marks never selected, even when named


class Refuse(Exception):
    def __init__(self, msg, code=3):
        super().__init__(msg)
        self.code = code


def _load_cfg():
    """DEFAULTS overlaid by the config file, plus an error text when the file exists but cannot be used."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        doc = {}
    except (OSError, ValueError) as e:
        return dict(DEFAULTS), "wave config %s unreadable: %s" % (CONFIG_PATH, e)
    if not isinstance(doc, dict):
        return dict(DEFAULTS), "wave config %s is not a JSON object" % CONFIG_PATH
    cfg = dict(DEFAULTS, **doc)
    try:
        re.compile(cfg["risk_hint"])
    except (re.error, TypeError) as e:
        return dict(DEFAULTS), "wave config %s: risk_hint is not a regular expression (%s)" % (CONFIG_PATH, e)
    return cfg, ""


CFG, CFG_ERROR = _load_cfg()
WAVE_DIR = os.path.expanduser(os.environ.get("WAVE_DIR") or CFG["wave_dir"])
REPO = os.path.expanduser(os.environ.get("WAVE_REPO") or CFG["clone"])
REMOTE, MAIN = CFG["remote"], CFG["main"]
CLOSE_AFTER_H = CFG["close_after_h"]
RISKS = tuple(CFG["risks"])
RISK_HINT = re.compile(CFG["risk_hint"])
MIGRATIONS = CFG["migrations"] or {}
VERSIONS = MIGRATIONS.get("dir") or ""
TRAILER = "\n\n" + CFG["commit_trailer"] if CFG["commit_trailer"] else ""
LOCAL_AGENTS_RUN = shlex.split(os.environ.get("WAVE_LOCAL_AGENTS_RUN") or "") or [sys.executable, os.path.join(HERE, "local-agents-run.py")]
SOURCE = os.environ.get("WAVE_SOURCE") or os.path.join(HERE, "work_sources", "gh_queue.py")


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()


def git(*args, check=True, cwd=None, env=None):
    if not (cwd or REPO):
        raise Refuse('no clone: set "clone" in %s or WAVE_REPO' % CONFIG_PATH, 2)
    p = subprocess.run(["git", "-C", cwd or REPO, *args], capture_output=True, text=True, env=env)
    if check and p.returncode:
        raise Refuse("git %s failed: %s" % (" ".join(args), (p.stderr or p.stdout).strip()[:300]))
    return p


def member_git(*args, cwd):
    """git for a commit or merge that lands on a member branch; signed with -S (through git_signed when set) only when sign_commits is on."""
    exe = "git"
    if CFG["sign_commits"]:
        wrapper = os.path.expanduser(CFG["git_signed"] or "")
        exe = wrapper if wrapper and os.access(wrapper, os.X_OK) else "git"
        args = (args[0], "-S") + args[1:]
    return subprocess.run([exe, "-C", cwd, *args], capture_output=True, text=True)


def out(*args, cwd=None):
    return git(*args, cwd=cwd).stdout.strip()


def is_ancestor(a, b, cwd=None):
    return git("merge-base", "--is-ancestor", a, b, check=False, cwd=cwd).returncode == 0


def generated_files():
    return set(CFG["generated_files"] or [])


def regenerate(cwd):
    """Run the configured regenerate commands, then stage every generated file they changed; False when a command fails."""
    for cmd in CFG["regenerate"] or []:
        if subprocess.run(cmd, cwd=cwd, capture_output=True, text=True).returncode:
            return False
    gen = sorted(generated_files())
    if gen:
        changed = [line[3:] for line in git("status", "--porcelain", "--", *gen, cwd=cwd).stdout.splitlines() if line[3:]]
        if changed:
            git("add", "-A", "--", *changed, cwd=cwd)
    return True


def resolve_generated(cwd):
    """Finish a merge that stopped only on generated files (ours, then regenerate); False leaves the merge for the caller to abort."""
    u = out("diff", "--name-only", "--diff-filter=U", cwd=cwd).split()
    if not u or not set(u) <= generated_files() or git("rev-parse", "-q", "--verify", "MERGE_HEAD", check=False, cwd=cwd).returncode:
        return False
    git("checkout", "--ours", "--", *u, cwd=cwd)
    git("add", "--", *u, cwd=cwd)
    return regenerate(cwd) and not out("diff", "--name-only", "--diff-filter=U", cwd=cwd)


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- state

def wave_path(wid):
    if not ID_RE.match(wid or ""):
        raise Refuse("bad wave id %r" % wid, 2)
    return os.path.join(WAVE_DIR, wid + ".json")


@contextlib.contextmanager
def locked():
    os.makedirs(WAVE_DIR, exist_ok=True)
    fd = os.open(os.path.join(WAVE_DIR, ".lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def load(wid):
    try:
        with open(wave_path(wid), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise Refuse("no wave %s in %s" % (wid, WAVE_DIR))


def save(w):
    os.makedirs(WAVE_DIR, exist_ok=True)
    p = wave_path(w["id"])
    tmp = "%s.tmp.%d" % (p, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(w, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, p)


def all_waves():
    """Every wave file; a file (or the config) that cannot be read raises, so callers can fall back to their pre-wave rule."""
    if CFG_ERROR:
        raise ValueError(CFG_ERROR)
    if not os.path.isdir(WAVE_DIR):
        return []
    res = []
    for name in sorted(os.listdir(WAVE_DIR)):
        if name.endswith(".json") and not name.startswith("."):
            with open(os.path.join(WAVE_DIR, name), encoding="utf-8") as f:
                w = json.load(f)
            if not isinstance(w, dict) or not isinstance(w.get("members"), list) or "opened_at" not in w:
                raise ValueError("wave file %s is not a wave" % name)
            res.append(w)
    return res


def grace_min():
    v = CFG["grace_min"]
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else DEFAULTS["grace_min"]


def deadline(w):
    return parse_iso(w["opened_at"]) + CLOSE_AFTER_H * 3600


def owed_at(w, grace=None):
    """Time from which a member branch is owed again: close (at the latest the close deadline) plus the grace period."""
    end = deadline(w)
    if w.get("closed_at"):
        end = min(end, parse_iso(w["closed_at"]))
    return end + 60 * (grace_min() if grace is None else grace)


def exempt_branches(now=None):
    """{branch: {"wave", "until"}} of wave members not owed yet; None when wave state cannot be read (callers keep their old rule)."""
    now = time.time() if now is None else now
    try:
        ws, g = all_waves(), grace_min()
        res = {}
        for w in ws:
            if w.get("state") not in LIVE:
                continue
            until = owed_at(w, g)
            if now < until:
                for m in w["members"]:
                    if m.get("branch"):
                        res[m["branch"]] = {"wave": w["id"], "until": until}
        return res
    except (OSError, ValueError, KeyError, TypeError):
        return None


def exempt_note(info):
    return "wave %s member, owed from %s" % (info["wave"], iso(info["until"]))


def member(w, branch):
    for m in w["members"]:
        if m.get("branch") == branch:
            return m
    raise Refuse("branch %s is not a member of wave %s" % (branch, w["id"]))


def add_member(wid, branch, task="", owner="", items=(), pr=None, risk="", base=""):
    """Record one member; called by `wave.py add` and by local-agents-run run --wave after a successful launch."""
    items = [i for i in items if i]
    if risk and risk not in RISKS:
        raise Refuse("risk must be one of %s" % ", ".join(RISKS), 2)
    if risk and len(items) > 1:
        raise Refuse("a %s package keeps its own PR: one queue item per member, got %s" % (risk, ", ".join(items)))
    with locked():
        w = load(wid)
        if w.get("state") != "open":
            raise Refuse("wave %s is %s; members join only while it is open" % (wid, w.get("state")))
        if any(m.get("branch") == branch for m in w["members"]):
            raise Refuse("branch %s is already a member of wave %s" % (branch, wid))
        note, base_ref = "", ""
        if base in {x["branch"] for x in w["members"]}:
            base_ref = base
        elif base and base != w["base"]:
            note = "base %s differs from the wave base %s" % (base[:10], w["base"][:10])
        m = {"branch": branch, "task": task, "owner": owner, "items": list(items), "pr": pr, "risk": risk,
             "added_at": iso(time.time()), "note": note, "base_ref": base_ref}
        w["members"].append(m)
        w["pending"] = [p for p in w.get("pending", []) if p.get("item") not in items]
        save(w)
    return m


# ---------------------------------------------------------------- queue triage

def read_queue():
    """((source, lines), items) from the configured queue file through the gh_queue work source; (None, []) when none is configured."""
    if not CFG["queue_file"]:
        return None, []
    path = os.path.expanduser(CFG["queue_file"])
    if not os.path.isfile(path):
        raise Refuse("queue file %s not found" % path)
    mod = _module("wave_work_source", SOURCE)
    src = mod.Source({"gh_queue": {"repo": CFG["gh_repo"], "clone": REPO, "queue_file": path}})
    lines = src.queue_lines()
    items = []
    for line in lines:
        m = mod.LINE.match(line)
        if not m:
            continue
        kv = dict(KV_RE.findall(m.group(4) or ""))
        pr = kv.get("pr", "")
        items.append({"id": m.group(1), "mark": m.group(2), "targets": m.group(3).split(), "hold": kv.get("hold", ""),
                      "pr": int(pr[1:]) if re.fullmatch(r"#\d+", pr) else None, "text": m.group(5), "line": line,
                      "lane": (mod.NOTE_OWNER.search(m.group(5) or "") or [None, ""])[1]})  # the newest note comes first
    return (src, lines), items


def triage(src, lines, items, extra=(), exclude=(), lane=""):
    """Named items and the opening lane's own ready items (ready marks, waits already resolved), plus waits whose every target is
    inside the selection; hold excluded."""
    open_prs = src.open_prs()
    open_nums = None if open_prs is None else [p["number"] for p in open_prs]
    if open_nums is None:
        print("wave: open PRs unreadable; waits on PRs count as not delivered", file=sys.stderr)
    every = items
    items = [i for i in items if i["id"] not in exclude and (i["id"] in extra or (lane and i.get("lane") == lane))]
    held = [i["id"] for i in items if i.get("hold")]
    items = [i for i in items if not i.get("hold")]
    sel = {}
    for i in items:
        why = ("ready" if i["mark"] in CFG["ready_marks"] else "named" if i["id"] in extra
               else "wait delivered" if i["mark"] == "wait" and not src.wait_holds(i["line"], lines, open_nums) else "")
        if why and i["mark"] not in CLOSED_MARKS:
            sel[i["id"]] = dict(i, why=why)
    missing = [x for x in extra if x not in sel]
    if missing:
        print("wave: named items not selectable (absent, done, held or waiting for an answer): %s" % ", ".join(missing), file=sys.stderr)
    grew = True
    while grew:
        grew = False
        prs = {"#%d" % s["pr"] for s in sel.values() if s.get("pr")}
        for i in items:
            if i["id"] in sel or i["mark"] != "wait" or not i["targets"]:
                continue
            if all(t in sel or t in prs for t in i["targets"]):
                sel[i["id"]] = dict(i, why="waits on %s" % ", ".join(i["targets"]))
                grew = True
    prs = {"#%d" % s["pr"] for s in sel.values() if s.get("pr")}
    left = [h for h in held if any(t in sel or t in prs for t in next(i for i in every if i["id"] == h)["targets"])]
    if left:
        print("wave: held items left out (hold set on their queue line): %s" % ", ".join(left), file=sys.stderr)
    return list(sel.values())


def risk_hint(item):
    return "risk?" if RISK_HINT.search(item.get("text") or "") else ""


# ---------------------------------------------------------------- git facts of members

def head_of(branch):
    """Local branch tip, else the remote-tracking one; "" when neither exists here."""
    for ref in ("refs/heads/" + branch, "refs/remotes/%s/%s" % (REMOTE, branch)):
        p = git("rev-parse", "--verify", "-q", ref + "^{commit}", check=False)
        if p.returncode == 0:
            return p.stdout.strip()
    return ""


def own_migrations(base, head):
    """[(file, revision, down_revision)] added on head since its merge base with base; [] when no migrations dir is configured."""
    if not VERSIONS:
        return []
    mb = git("merge-base", base, head, check=False).stdout.strip()
    if not mb:
        return []
    files = [f for f in out("diff", "--no-renames", "--name-only", "--diff-filter=A", mb, head, "--", VERSIONS).split() if f.endswith(".py")]
    res = []
    for f in files:
        text = git("show", "%s:%s" % (head, f)).stdout
        rev = re.search(r'^revision\s*=\s*["\']([^"\']+)["\']', text, re.M)
        down = re.search(r'^down_revision\s*=\s*["\']([^"\']+)["\']', text, re.M)
        res.append((f, rev.group(1) if rev else "", down.group(1) if down else ""))
    return res


def plan_order(w, facts):
    """Members in integration order: migration-bearing ones first in chain order, then the rest; parents before stacked children."""
    ms = [m for m in w["members"] if facts.get(m["branch"], {}).get("head")]
    anc = {(x["branch"], y["branch"]) for x in ms for y in ms if x is not y and facts[x["branch"]]["head"] != facts[y["branch"]]["head"]
           and is_ancestor(facts[x["branch"]]["head"], facts[y["branch"]]["head"])}
    names = {m["branch"] for m in ms}  # a PR based on a member stays stacked on it after that member moves on
    anc |= {(facts[m["branch"]]["base_ref"], m["branch"]) for m in ms if facts[m["branch"]]["base_ref"] in names}
    revs = {}
    for m in ms:  # a revision several members carry belongs to the one the others are stacked on
        for _, r, _ in facts[m["branch"]]["migs"]:
            if r not in revs or (m["branch"], revs[r]) in anc:
                revs[r] = m["branch"]
    for m in ms:
        facts[m["branch"]]["migs"] = [x for x in facts[m["branch"]]["migs"] if revs.get(x[1]) == m["branch"]]
    by_pr = {m["pr"]: m["branch"] for m in ms if m.get("pr")}
    by_item = {i: m["branch"] for m in ms for i in m.get("items") or []}
    parents = {}
    for m in ms:
        f = facts[m["branch"]]
        ps = {revs[d] for _, r, d in f["migs"] if d in revs and revs[d] != m["branch"]}
        ps |= {by_item[t] for t in f.get("waits", []) if t in by_item} | {by_pr[int(t[1:])] for t in f.get("waits", [])
                                                                          if t.startswith("#") and t[1:].isdigit() and int(t[1:]) in by_pr}
        ps |= {x for x, y in anc if y == m["branch"]}
        ps -= {y for x, y in anc if x == m["branch"]}  # git ancestry outranks a queue wait on a member stacked on this one
        parents[m["branch"]] = ps - {m["branch"]}
    ordered, done = [], set()
    pool = sorted(ms, key=lambda m: (0 if facts[m["branch"]]["migs"] else 1, w["members"].index(m)))
    while pool:
        nxt = next((m for m in pool if parents[m["branch"]] <= done), pool[0])  # a cycle falls back to the listed order
        ordered.append(nxt)
        done.add(nxt["branch"])
        pool.remove(nxt)
    return ordered, parents


def member_facts(w, runs=None, queue_items=None):
    facts = {}
    waits = {i["id"]: i["targets"] for i in (queue_items or []) if i["mark"] == "wait"}
    for m in w["members"]:
        h = head_of(m["branch"])
        f = {"head": h, "migs": own_migrations(w["base"], h) if h else [], "base_ref": m.get("base_ref") or "",
             "waits": [t for i in m.get("items") or [] for t in waits.get(i, [])], "run": "", "contains_base": bool(h) and is_ancestor(w["base"], h)}
        if m.get("task") and runs is not None:
            f["run"] = runs.get(m["task"], "unknown")
        facts[m["branch"]] = f
    return facts


def run_states(repo_key=None):
    """{task: state} of the local-agents-run runs of the wave's repo key."""
    key = repo_key or CFG["repo_key"]
    p = subprocess.run(LOCAL_AGENTS_RUN + ["status", "--json"], capture_output=True, text=True, timeout=180)
    if p.returncode:
        raise Refuse("local-agents-run.py status failed: %s" % p.stderr.strip()[-300:])
    return {r.get("task"): r.get("state") or "" for r in json.loads(p.stdout).get("runs", []) if not key or r.get("repo") == key}


def ended(m, f):
    if m.get("ended"):
        return True
    return bool(m.get("task")) and f.get("run") not in ("setup", "running", "unknown", "")


# ---------------------------------------------------------------- open / status

def cmd_open(a):
    if not CFG["repo_key"]:
        raise Refuse('no repo_key: set the local-agents-run repo key in %s' % CONFIG_PATH, 2)
    got, items = read_queue()
    src, lines = got if got else (None, [])
    named = list(a.item or []) + [i["id"] for i in items if i.get("pr") in set(a.pr or [])]
    missing = sorted(set(a.pr or []) - {i.get("pr") for i in items})
    if missing:
        raise Refuse("--pr %s: no queue item carries that PR; nothing recorded" % ", ".join("#%d" % n for n in missing), 2)
    sel = triage(src, lines, items, extra=named, exclude=a.exclude or [], lane=a.lane or "") if src else []
    if not src:
        print("wave: no queue_file configured; triage skipped (members join with local-agents-run run --wave or wave.py add)")
    open_list = src.open_prs() if src else []
    if open_list is None:  # unknown never counts as "no open PR": items with a PR would be listed to dispatch again
        if not a.dry_run:
            raise Refuse("open PRs of %s unreadable; nothing recorded (check gh auth and gh_repo)" % (CFG["gh_repo"] or "gh_repo (unset)"))
        print("wave: dry run continues without open PRs", file=sys.stderr)
    if not a.dry_run:
        git("fetch", "-q", REMOTE, MAIN)
    base = out("rev-parse", (a.base or "%s/%s" % (REMOTE, MAIN)) + "^{commit}")
    wid = a.id or "w" + time.strftime("%Y%m%d-%H%M", time.gmtime())
    prs = {p["number"]: p for p in open_list or []}
    now = time.time()
    w = {"id": wid, "repo": CFG["repo_key"], "base": base, "opened_at": iso(now), "state": "open", "closed_at": None, "members": [],
         "pending": [], "removed": [], "verify": []}
    for i in sel:
        p = prs.get(i.get("pr") or 0)
        entry = {"item": i["id"], "mark": i["mark"], "why": i["why"], "pr": i.get("pr"), "hint": risk_hint(i)}
        if p:
            w["members"].append({"branch": p["headRefName"], "task": "", "owner": "", "items": [i["id"]], "pr": p["number"], "risk": "",
                                 "added_at": iso(now), "base_ref": p.get("baseRefName") or MAIN,
                                 "note": "existing PR%s" % (", draft" if p.get("isDraft") else "")})
        else:
            w["pending"].append(entry)
    seen, uniq = set(), []
    for m in w["members"]:  # one PR may carry several items
        if m["branch"] in seen:
            next(x for x in uniq if x["branch"] == m["branch"])["items"] += m["items"]
        else:
            seen.add(m["branch"])
            uniq.append(m)
    w["members"] = uniq
    print("wave %s: base %s (%s), opened %s, closes by %s, members owed from %s" % (
        wid, base[:10], a.base or "%s/%s" % (REMOTE, MAIN), w["opened_at"], iso(deadline(w)), iso(owed_at(w))))
    print("triage: %d ready item(s): %d with a PR (members now), %d to dispatch with local-agents-run run --wave %s"
          % (len(sel), len(w["members"]), len(w["pending"]), wid))
    facts = member_facts(w, None, items)
    order, parents = plan_order(w, facts)
    for n, m in enumerate(order, 1):
        f = facts[m["branch"]]
        print("  %2d. %-8s #%-5s %-40s head %s%s%s%s" % (
            n, ",".join(m["items"]), m["pr"], m["branch"], (f["head"] or "not here")[:10],
            "; migrations " + " ".join(r for _, r, _ in f["migs"]) if f["migs"] else "",
            "; after " + ", ".join(sorted(parents[m["branch"]])) if parents[m["branch"]] else "", "; " + m["note"]))
    for m in w["members"]:
        if not facts[m["branch"]]["head"]:
            print("  --  %-8s #%-5s %-40s head not in this clone (fetch it before close)" % (",".join(m["items"]), m["pr"], m["branch"]))
    for p in w["pending"]:
        print("  to dispatch: %-10s [%s] %s %s" % (p["item"], p["mark"], p["why"], p["hint"]))
    if a.dry_run:
        print("dry run: wave not recorded")
        return 0
    with locked():
        busy = [x for x in all_waves() if x.get("state") in ("open", "closed")]
        if busy and not a.force:
            raise Refuse("wave %s is still %s; close or abandon it first (or --force)" % (busy[0]["id"], busy[0]["state"]))
        if os.path.exists(wave_path(wid)):
            raise Refuse("wave %s exists" % wid)
        save(w)
    print("recorded %s" % wave_path(wid))
    return 0


def cmd_add(a):
    m = add_member(a.wave, a.branch, a.task or "", a.owner or "", a.item or [], a.pr, a.risk or "", a.base or "")
    print("wave %s: member %s%s" % (a.wave, m["branch"], " (%s)" % m["note"] if m["note"] else ""))
    return 0


def cmd_remove(a):
    with locked():
        w = load(a.wave)
        m = member(w, a.branch)
        w["members"].remove(m)
        w.setdefault("removed", []).append(dict(m, removed_at=iso(time.time()), reason=a.reason))
        save(w)
    print("wave %s: %s removed (%s); it is owed under the normal rule from now" % (a.wave, a.branch, a.reason))
    return 0


def cmd_mark(a):
    with locked():
        w = load(a.wave)
        if a.abandon:
            w["state"] = "abandoned"
            w["abandoned"] = {"at": iso(time.time()), "reason": a.abandon}
        else:
            member(w, a.branch)["ended"] = True
        save(w)
    print("wave %s: %s" % (a.wave, "abandoned" if a.abandon else "%s marked ended" % a.branch))
    return 0


def describe(w, runs=None):
    now = time.time()
    lines = ["wave %s: %s, base %s, opened %s, close by %s, members owed from %s%s" % (
        w["id"], w.get("state"), w["base"][:10], w["opened_at"], iso(deadline(w)), iso(owed_at(w)),
        " (now)" if now >= owed_at(w) else "")]
    for m in w["members"]:
        run = (runs or {}).get(m.get("task"), "") if m.get("task") else ("ended" if m.get("ended") else "no run")
        lines.append("  %-40s task %-24s run %-8s items %s%s%s" % (
            m["branch"], m.get("task") or "-", run or "?", ",".join(m.get("items") or []) or "-",
            " PR #%s" % m["pr"] if m.get("pr") else "", " risk %s" % m["risk"] if m.get("risk") else ""))
    for p in w.get("pending", []):
        lines.append("  to dispatch: %s [%s] %s" % (p["item"], p.get("mark"), p.get("why")))
    v = (w.get("verify") or [None])[-1]
    if v:
        lines.append("  last verify %s: %s (%s) on %s%s" % (v["at"], v["status"], v.get("mode"), v.get("integration", "")[:10],
                                                          "; " + v["reason"] if v.get("reason") else ""))
    return lines


def cmd_status(a):
    ws = [load(a.wave)] if a.wave else [w for w in all_waves() if a.all or w.get("state") in LIVE]
    if a.json:
        print(json.dumps(ws, ensure_ascii=False))
        return 0
    runs = None
    try:
        runs = run_states() if ws else None
    except (Refuse, OSError, ValueError, subprocess.TimeoutExpired) as e:
        print("wave: run states unreadable (%s)" % e, file=sys.stderr)
    for w in ws:
        print("\n".join(describe(w, runs)))
    if not ws:
        print("no live wave")
    return 0


# ---------------------------------------------------------------- close

def worktree_of(branch):
    cur = None
    for line in out("worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            cur = line[9:]
        elif line == "branch refs/heads/" + branch:
            return cur
    return ""


def git_version():
    m = re.search(r"(\d+)\.(\d+)", git("--version", cwd=REPO or ".").stdout)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def simulate(base, order, facts, parents=None):
    """Dry run of the integration with merge-tree and commit-tree: no worktree, branch or ref changes."""
    if git_version() < (2, 38):
        raise Refuse("the dry run needs git >= 2.38 for merge-tree --write-tree; found %d.%d" % git_version(), 2)
    tip, rows, prev, blocked, gen = base, [], base, set(), generated_files()
    env = dict(os.environ, GIT_AUTHOR_NAME="wave", GIT_AUTHOR_EMAIL="wave@localhost", GIT_COMMITTER_NAME="wave",
               GIT_COMMITTER_EMAIL="wave@localhost")

    def merge(a, b):
        p = git("merge-tree", "--write-tree", "--name-only", "--no-messages", a, b, check=False)
        lines = p.stdout.split()
        if p.returncode > 1 or not lines:
            return None, "error", [p.stderr.strip()[:200]]
        files = sorted(set(lines[1:]))
        if p.returncode == 0:
            return lines[0], "clean", []
        if files and set(files) <= gen:
            return lines[0], "clean after regenerating", files
        return None, "conflict", files

    for m in order:
        h = facts[m["branch"]]["head"]
        if (parents or {}).get(m["branch"], set()) & blocked:
            rows.append((m, "skipped", ["parent %s left out" % ", ".join(sorted(parents[m["branch"]] & blocked))]))
            blocked.add(m["branch"])
            continue
        note = ""
        if facts[m["branch"]]["migs"] and not is_ancestor(prev, h):
            tree, what, files = merge(h, prev)  # the rechain step merges the chain parent into the member first
            if tree is None:
                rows.append((m, "rechain merge " + what, files))
                blocked.add(m["branch"])
                continue
            note = "; rechain merge regenerates " + " ".join(files) if files else ""
            h = git("commit-tree", tree, "-p", h, "-p", prev, "-m", "wave dry run rechain", env=env).stdout.strip()
        if facts[m["branch"]]["migs"]:
            prev = h
        tree, what, files = merge(tip, h)
        if tree is None:
            rows.append((m, what, files))
            blocked.add(m["branch"])
            continue
        tip = git("commit-tree", tree, "-p", tip, "-p", h, "-m", "wave dry run", env=env).stdout.strip()
        rows.append((m, what + note, files))
    return tip, rows


def rechain_member(w, m, f, parent_head, parent_name, log):
    """Bring a migration member onto its chain parent (merge it, then run the rechain command); returns the new head or raises."""
    wt, temp = worktree_of(m["branch"]), False
    if wt and out("status", "--porcelain", cwd=wt):
        raise Refuse("worktree %s of %s is not clean" % (wt, m["branch"]))
    if not wt:
        if not git("rev-parse", "--verify", "-q", "refs/heads/" + m["branch"], check=False).stdout.strip():
            git("branch", m["branch"], f["head"])
        wt, temp = os.path.join(WAVE_DIR, "wt", "%s-%s" % (w["id"], re.sub(r"[^A-Za-z0-9._-]", "-", m["branch"]))), True
        git("worktree", "add", "-q", wt, m["branch"])
    try:
        if not is_ancestor(parent_head, "HEAD", cwd=wt):
            p = member_git("merge", "--no-ff", "-q", "-m", "Merge %s into %s for wave %s%s" % (parent_name, m["branch"], w["id"], TRAILER),
                           parent_head, cwd=wt)
            if p.returncode:
                files = out("diff", "--name-only", "--diff-filter=U", cwd=wt).split()
                if not (resolve_generated(wt) and member_git("commit", "-q", "--no-edit", cwd=wt).returncode == 0):
                    git("merge", "--abort", check=False, cwd=wt)
                    raise Refuse("merging %s into %s conflicts: %s" % (parent_name, m["branch"], " ".join(files) or p.stderr.strip()[:200]))
        if not temp and out("status", "--porcelain", cwd=wt):
            raise Refuse("worktree %s of %s changed during the rechain; left untouched" % (wt, m["branch"]))
        cmd = [x.replace("{wt}", wt).replace("{base}", parent_head) for x in MIGRATIONS.get("rechain") or []]
        if cmd:
            r = subprocess.run(cmd, cwd=wt, capture_output=True, text=True)
            log.append(r.stdout[-2000:])
            if r.returncode:
                git("restore", "--staged", "--worktree", "--source=HEAD", "--", ".", check=False, cwd=wt)
                raise Refuse("rechain exit %d on %s: %s" % (r.returncode, m["branch"], (r.stdout + r.stderr).strip().splitlines()[-1:]))
            git("add", "-A", cwd=wt)
        if out("diff", "--cached", "--name-only", cwd=wt):
            c = member_git("commit", "-q", "-m", "Rechain %s migrations onto %s for wave %s%s" % (m["branch"], parent_name, w["id"], TRAILER), cwd=wt)
            if c.returncode:
                git("restore", "--staged", "--worktree", "--source=HEAD", "--", ".", check=False, cwd=wt)
                raise Refuse("commit of the rechain on %s failed: %s" % (m["branch"], (c.stderr or c.stdout).strip()[:200]))
        return out("rev-parse", "HEAD", cwd=wt)
    finally:
        if temp:
            git("worktree", "remove", "--force", wt, check=False)


def integrate(w, order, facts, parents):
    """Real integration: rechain migration members onto their chain parent, merge every member onto the base, regenerate once."""
    log, rows, heads, stacked = [], [], {}, {}
    prev_mig = None
    blocked = set()
    for m in order:
        f = facts[m["branch"]]
        if parents[m["branch"]] & blocked:
            rows.append((m, "skipped", ["parent %s left out" % ", ".join(sorted(parents[m["branch"]] & blocked))]))
            blocked.add(m["branch"])
            continue
        if f["migs"]:
            parent_name, parent_head = (prev_mig, heads[prev_mig]) if prev_mig else ("the wave base", w["base"])
            try:
                f["head"] = rechain_member(w, m, f, parent_head, parent_name, log)
            except Refuse as e:
                rows.append((m, "rechain failed", [str(e)]))
                blocked.add(m["branch"])
                continue
            if prev_mig:
                stacked[m["branch"]] = prev_mig
            prev_mig = m["branch"]
        heads[m["branch"]] = f["head"]
    wt = os.path.join(WAVE_DIR, "wt", w["id"] + "-integration")
    git("worktree", "add", "-q", "--detach", wt, w["base"])
    hc = None
    try:
        nosign = ["-c", "commit.gpgsign=false"]
        for m in order:
            b = m["branch"]
            if b not in heads:
                continue
            p = git(*nosign, "merge", "--no-ff", "-q", "-m", "Wave %s: merge %s%s" % (w["id"], b, TRAILER), heads[b], check=False, cwd=wt)
            if p.returncode:
                files = out("diff", "--name-only", "--diff-filter=U", cwd=wt).split()
                if resolve_generated(wt) and git(*nosign, "commit", "-q", "--no-edit", check=False, cwd=wt).returncode == 0:
                    rows.append((m, "clean after regenerating", files))
                    continue
                git("merge", "--abort", check=False, cwd=wt)
                rows.append((m, "conflict", files))
                heads.pop(b)
                continue
            rows.append((m, "clean", []))
        if CFG["regenerate"] and regenerate(wt) and out("diff", "--cached", "--name-only", cwd=wt):
            git(*nosign, "commit", "-q", "-m", "Wave %s: regenerate generated files%s" % (w["id"], TRAILER), cwd=wt)
        if MIGRATIONS.get("heads_check"):
            hc = subprocess.run(MIGRATIONS["heads_check"], cwd=wt, capture_output=True, text=True)
        head = out("rev-parse", "HEAD", cwd=wt)
        git("update-ref", "refs/waves/%s/integration" % w["id"], head)
    finally:
        git("worktree", "remove", "--force", wt, check=False)
    heads_note = "" if hc is None or hc.returncode == 0 else " ".join((hc.stdout + hc.stderr).strip().splitlines()[-1:]) or "exit %d" % hc.returncode
    return head, heads, stacked, rows, heads_note, log


def review_first(w):
    """The wave repository's review_first flag from the collect-to-pr config; unreadable config counts as off."""
    try:
        return bool(_module("collect_to_pr_for_wave", os.path.join(HERE, "collect-to-pr.py")).load_config(CFG["repo_key"]).get("review_first"))
    except (OSError, ValueError, AttributeError, SyntaxError):
        return False


def cmd_close(a):
    w = load(a.wave)
    if w.get("state") not in ("open", "closed"):
        raise Refuse("wave %s is %s; only an open or closed (rebuild) wave closes" % (w["id"], w.get("state")))
    try:
        runs = run_states(w.get("repo"))
    except (Refuse, OSError, ValueError, subprocess.TimeoutExpired) as e:
        runs = None
        print("wave: run states unreadable (%s); runs count as not ended" % e, file=sys.stderr)
    try:
        _, qitems = read_queue()
    except (Refuse, OSError, ValueError, subprocess.TimeoutExpired) as e:
        qitems = []
        print("wave: queue unreadable (%s); chain order uses migrations and PR bases only" % e, file=sys.stderr)
    facts = member_facts(w, runs, qitems)
    now = time.time()
    going = [m for m in w["members"] if not ended(m, facts[m["branch"]])]
    due = now >= deadline(w)
    print("wave %s: %d member(s), %d still running, close deadline %s%s" % (
        w["id"], len(w["members"]), len(going), iso(deadline(w)), " (passed)" if due else ""))
    if going and not due and not a.force:
        for m in going:
            print("  running: %s (task %s, run %s)" % (m["branch"], m.get("task") or "-", facts[m["branch"]]["run"] or "no ended mark"))
        if not a.dry_run:
            raise Refuse("close rule not met: runs still going before %s (wave.py mark --ended for a member without a Codex run, or --force)"
                         % iso(deadline(w)))
        print("dry run continues as if the close rule were met")
    left_out = {m["branch"] for m in going} if (due or a.force) and not a.dry_run else set()
    absent = [m for m in w["members"] if not facts[m["branch"]]["head"]]
    for m in absent:
        print("  left out: %s has no head in this clone" % m["branch"])
    w_in = dict(w, members=[m for m in w["members"] if m["branch"] not in left_out])
    order, parents = plan_order(w_in, facts)
    print("integration order (migration members first, in chain order):")
    for n, m in enumerate(order, 1):
        f = facts[m["branch"]]
        print("  %2d. %-40s %s%s%s%s" % (
            n, m["branch"], (f["head"] or "")[:10], " PR #%s" % m["pr"] if m.get("pr") else "",
            "; migrations " + " ".join(r for _, r, _ in f["migs"]) if f["migs"] else "",
            "" if f["contains_base"] else "; does not contain the wave base (its land merge happens here)"))
    migs = [m for m in order if facts[m["branch"]]["migs"]]
    for k, m in enumerate(migs):
        par = migs[k - 1]["branch"] if k else "the wave base " + w["base"][:10]
        print("  rechain: %s own migrations %s onto %s%s" % (
            m["branch"], " ".join(r for _, r, _ in facts[m["branch"]]["migs"]), par, "; PR stacked on " + par if k else ""))
    if a.dry_run:
        tip, rows = simulate(w["base"], order, facts, parents)
        for m, what, files in rows:
            print("  merge %-40s %s%s" % (m["branch"], what, ": " + " ".join(files[:12]) if files else ""))
        bad = [m["branch"] for m, what, _ in rows if not what.startswith("clean")]
        print("dry run: integration tip would be %s; %d clean, %d not (%s); rechain and regeneration not simulated; nothing written"
              % (tip[:10], len(rows) - len(bad), len(bad), ", ".join(bad) or "none"))
        return 0
    with locked():
        head, heads, stacked, rows, heads_note, _log = integrate(w_in, order, facts, parents)
        w = load(a.wave)
        for m in list(w["members"]):
            if m["branch"] in left_out or not facts[m["branch"]]["head"]:  # not integrated: back to the normal rules
                w["members"].remove(m)
                w.setdefault("removed", []).append(dict(m, removed_at=iso(time.time()), reason="left out at close: " + (
                    "run still going" if m["branch"] in left_out else "no head in this clone")))
                continue
            m["head"] = heads.get(m["branch"], "")
            if m["branch"] in stacked:
                m["stacked_on"] = stacked[m["branch"]]
            m["close"] = next((what + (": " + " ".join(fl[:12]) if fl else "") for x, what, fl in rows if x["branch"] == m["branch"]), "")
        w.update(state="closed", closed_at=w.get("closed_at") or iso(time.time()),
                 integration={"ref": "refs/waves/%s/integration" % w["id"], "head": head, "order": [m["branch"] for m in order],
                              "heads_check": heads_note or "one head"})
        save(w)
    for m, what, files in rows:
        print("  %-40s %s%s" % (m["branch"], what, ": " + " ".join(files[:12]) if files else ""))
    for m in w.get("removed", []):
        if m.get("reason", "").startswith("left out at close"):
            print("  %-40s %s; owed under the normal rule from now" % (m["branch"], m["reason"]))
    print("integration %s at %s; heads check: %s" % (w["integration"]["ref"], head[:10], heads_note or "one head"))
    print("next: collect-to-pr.py --wave %s" % w["id"])
    if getattr(a, "verify", False) and not a.no_verify:
        return verify(a.wave)
    if review_first(w):
        print("wave: no local verify; tests wait for the PR's clean review verdict: --verify forces one")
    return 0


# ---------------------------------------------------------------- verify

def markers_dir():
    return os.path.join(out("rev-parse", "--path-format=absolute", "--git-common-dir"), CFG["pass_marker_dir"])


def read_result(path):
    try:
        with open(path, encoding="utf-8") as f:
            res = json.load(f)
        return res if isinstance(res, dict) else {}
    except (OSError, ValueError):
        return {}


def verify(wid, delta=False):
    """One verify run on the integration head (the full command, or only the last failures with delta); failures name members."""
    w = load(wid)
    if w.get("state") not in ("closed", "verified"):
        raise Refuse("wave %s is %s; verify needs a closed wave" % (wid, w.get("state")))
    vc = CFG["verify"] or {}
    if not vc.get("command"):
        raise Refuse("no verify.command in %s" % CONFIG_PATH, 2)
    integ = w["integration"]["head"]
    included = [m for m in w["members"] if m.get("head")]
    members = {str(n): m["head"] for n, m in enumerate(included, 1)}
    log = os.path.join(WAVE_DIR, "%s.verify.log" % wid)
    env = dict(os.environ, **{k: str(v) for k, v in (vc.get("env") or {}).items()})
    env.update(WAVE_ID=wid, WAVE_BASE=w["base"], WAVE_HEAD=integ, WAVE_MEMBERS=json.dumps(members), WAVE_LOG=log)
    env.pop("WAVE_DELTA", None)
    scope, delta_file = "full; base %s" % w["base"][:10], None
    if delta:
        last = next((v for v in reversed(w.get("verify") or []) if v["status"] == "fail"), None)
        if not last:
            raise Refuse("no failed verify to rerun as a delta")
        rows = {"test_ids": last.get("test_ids") or [], "tests": [] if last.get("test_ids") else last.get("tests") or [],
                "steps": last.get("steps") or []}
        if not any(rows.values()):
            raise Refuse("the last failure names no test id, file or step to rerun; run a full verify")
        fd, delta_file = tempfile.mkstemp(prefix="wave-%s-delta." % wid)
        with os.fdopen(fd, "w") as f:
            json.dump(rows, f)
        env["WAVE_DELTA"] = delta_file
        scope = "delta of the %s failure: %d row(s)" % (last["at"], sum(len(x) for x in rows.values()))
    result_dir = tempfile.mkdtemp(prefix="wave-")
    result = env["WAVE_RESULT"] = os.path.join(result_dir, "result.json")
    wt = os.path.join(WAVE_DIR, "wt", wid + "-verify")
    started = time.time()
    timeout = vc.get("timeout_s") or DEFAULTS["verify"]["timeout_s"]
    try:
        git("worktree", "add", "-q", "--detach", wt, integ)
        try:
            os.makedirs(WAVE_DIR, exist_ok=True)
            with open(log, "a", encoding="utf-8") as lf:
                lf.write("== %s %s verify of %s on %s\n" % (iso(started), "delta" if delta else "full", wid, integ))
                lf.flush()
                p = subprocess.run(vc["command"], cwd=wt, env=env, stdout=lf, stderr=subprocess.STDOUT, timeout=timeout)
            res = read_result(result) or {"status": "undecided", "reason": "verify command wrote no result (exit %d)" % p.returncode}
        except subprocess.TimeoutExpired:
            res = {"status": "undecided", "reason": "verify command timed out after %ds" % timeout}
        finally:
            git("worktree", "remove", "--force", wt, check=False)
    finally:
        shutil.rmtree(result_dir, ignore_errors=True)
        if delta_file and os.path.exists(delta_file):
            os.unlink(delta_file)
    by_n = {str(n): m["branch"] for n, m in enumerate(included, 1)}
    rec = {"at": iso(started), "mode": "delta" if delta else "full", "scope": scope, "integration": integ,
           "heads": {m["branch"]: m["head"] for m in included}, "seconds": res.get("seconds") or int(time.time() - started),
           "runner": res.get("runner") or "", "log": log}
    if res.get("status") == "pass":
        rec["status"] = "pass"
    elif res.get("status") == "fail" and not res.get("degraded") and (res.get("drop") or res.get("tests") or res.get("test_ids") or res.get("steps")):
        rec.update(status="fail", members=[by_n[str(d)] for d in res.get("drop") or [] if str(d) in by_n], tests=res.get("tests") or [],
                   test_ids=res.get("test_ids") or [], steps=res.get("steps") or [], reason=res.get("reason") or "")
    else:
        rec.update(status="undecided", reason=res.get("reason") or res.get("status") or "no result")
    with locked():
        w = load(wid)
        w.setdefault("verify", []).append(rec)
        if rec["status"] == "pass":
            w["state"] = "verified"
            if CFG["pass_marker_dir"]:
                d = markers_dir()
                os.makedirs(d, exist_ok=True)
                for h in list(rec["heads"].values()) + [integ]:
                    with open(os.path.join(d, h), "w") as f:
                        f.write("wave %s %s pass on integration %s\n" % (wid, rec["mode"], integ))
        save(w)
    print("wave %s verify (%s): %s%s" % (wid, rec["mode"], rec["status"], "; " + rec["reason"] if rec.get("reason") else ""))
    if rec["status"] == "fail":
        print("  attributed to: %s" % (", ".join(rec["members"]) or "no single member (see tests)"))
        for t in (rec["test_ids"] or rec["tests"])[:20]:
            print("  failing: %s" % t)
        print("next: fix in the member branch, wave.py close %s (rebuild), then wave.py verify %s --delta" % (wid, wid))
    return 0 if rec["status"] == "pass" else 1


def cmd_verify(a):
    return verify(a.wave, delta=a.delta)


# ---------------------------------------------------------------- publish and merge queue

def last_pass(w):
    v = next((v for v in reversed(w.get("verify") or []) if v["status"] in ("pass", "fail")), None)
    return v if v and v["status"] == "pass" else None


def current_pass(w):
    """The last pass while it still covers the integration (state verified or published), else None; a rebuild resets the state to closed."""
    return last_pass(w) if w.get("state") in ("verified", "published") else None


def publish_plan(wid):
    """Members in integration order with their heads and PR bases: the heads of a current pass, else the heads recorded at close."""
    w = load(wid)
    if w.get("state") not in ("closed", "verified", "published") or not (w.get("integration") or {}).get("head"):
        raise Refuse("wave %s is %s and has no integration head; close it first (wave.py close %s)" % (wid, w.get("state"), wid))
    v = current_pass(w)
    heads = v["heads"] if v else {m["branch"]: m["head"] for m in w["members"] if m.get("head")}
    order = w["integration"]["order"]
    plan = []
    for b in order:
        m = member(w, b)
        if b not in heads:
            continue
        h = head_of(b)
        if h != heads[b]:
            raise Refuse("%s moved to %s after %s on %s; rebuild with wave.py close" % (b, h[:10], "the pass" if v else "close", heads[b][:10]))
        plan.append({"branch": b, "head": h, "pr": m.get("pr"), "task": m.get("task") or "", "items": m.get("items") or [],
                     "base": m.get("stacked_on") or MAIN, "worktree": worktree_of(b), "risk": m.get("risk") or ""})
    return w, plan


def passed_heads():
    """[{wave, prs: {pr: head}}] of verified or published waves whose last decided verify passed; a merge queue reads this."""
    res = []
    for w in all_waves():
        v = last_pass(w) if w.get("state") in ("verified", "published") else None
        if v and w.get("pr"):
            res.append({"wave": w["id"], "prs": {str(w["pr"]): v["integration"]}, "order": [str(w["pr"])], "complete": True})
        elif v:
            ms = [member(w, b) for b in w["integration"]["order"] if b in v["heads"]]
            prs = {str(m["pr"]): v["heads"][m["branch"]] for m in ms if m.get("pr")}
            res.append({"wave": w["id"], "prs": prs, "order": [str(m["pr"]) for m in ms if m.get("pr")],
                        "complete": all(m.get("pr") for m in ms)})
    return res


def cmd_passed_heads(a):
    try:
        res = passed_heads()
    except (OSError, ValueError, KeyError) as e:
        print("wave: state unreadable (%s)" % e, file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(res))
    else:
        for r in res:
            for pr, h in sorted(r["prs"].items()):
                print("%s %s %s" % (pr, h, r["wave"]))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("open", help="Triage ready queue items and record a wave on one base commit.")
    p.add_argument("--id")
    p.add_argument("--base", help="base ref or sha (default <remote>/<main> after a fetch)")
    p.add_argument("--item", action="append", help="also take this queue item (repeatable)")
    p.add_argument("--pr", type=int, action="append", help="also take the queue item carrying this PR number (repeatable)")
    p.add_argument("--lane", help="also take ready queue items whose newest note names this lane")
    p.add_argument("--exclude", action="append", help="leave this queue item out (repeatable)")
    p.add_argument("--force", action="store_true", help="open although another wave is still open or closed")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_open)
    p = sub.add_parser("add", help="Record a member branch (local-agents-run run --wave does this itself).")
    p.add_argument("wave")
    p.add_argument("--branch", required=True)
    p.add_argument("--task")
    p.add_argument("--owner")
    p.add_argument("--item", action="append")
    p.add_argument("--pr", type=int)
    p.add_argument("--risk", choices=RISKS)
    p.add_argument("--base")
    p.set_defaults(fn=cmd_add)
    p = sub.add_parser("remove", help="Take a member out; it is owed under the normal rule from then on.")
    p.add_argument("wave")
    p.add_argument("--branch", required=True)
    p.add_argument("--reason", required=True)
    p.set_defaults(fn=cmd_remove)
    p = sub.add_parser("mark", help="Mark a member without a Codex run as ended, or abandon the wave.")
    p.add_argument("wave")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--branch")
    g.add_argument("--abandon", metavar="REASON")
    p.add_argument("--ended", action="store_true")
    p.set_defaults(fn=cmd_mark)
    p = sub.add_parser("status", help="Live waves (or one) with members and run states.")
    p.add_argument("wave", nargs="?")
    p.add_argument("--all", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser("close", help="Check the close rule and build the integration.")
    p.add_argument("wave")
    p.add_argument("--dry-run", action="store_true", help="simulate merges with merge-tree; no worktree, branch or ref changes")
    p.add_argument("--force", action="store_true", help="close before the deadline with runs still going (they are left out)")
    p.add_argument("--no-verify", action="store_true")
    p.add_argument("--verify", action="store_true", help="run the full verify after close even where review_first defers tests")
    p.set_defaults(fn=cmd_close)
    p = sub.add_parser("verify", help="Run the verify command (or --delta: only the last failures) on the integration head.")
    p.add_argument("wave")
    p.add_argument("--delta", action="store_true")
    p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("passed-heads", help="PR heads covered by a recorded wave pass (for a merge queue that batches a wave).")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_passed_heads)
    a = ap.parse_args(argv)
    if CFG_ERROR:
        print("wave: refused: %s" % CFG_ERROR, file=sys.stderr)
        return 2
    try:
        return a.fn(a)
    except Refuse as e:
        print("wave: refused: %s" % e, file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
