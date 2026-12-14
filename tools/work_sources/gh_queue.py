"""Example work source for the work-owed gate: open PRs from `gh`, local git branches, run directories and a queue file.

Interface and queue-file format: README section "欠账 Stop 守卫". Unknown never releases: a failed read returns None or 0.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import time

SCHEDULED = "scheduled-red-"  # notice key prefix of a failed scheduled run; the run id follows
LINE = re.compile(r"^\s*-?\s*(\S+)\. \[(\w+)([^\]]*)\]\s*(\{[^}]*\})?\s*(.*)$")
NOTE_OWNER = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\dZ \(([a-z][a-z0-9-]*)\)")
OWNER_FIELD = re.compile(r"\bowner=([a-z][a-z0-9-]*)")
RULING = re.compile(r"\bruling:([\w.-]+)")
REGISTRY = os.path.join(os.environ.get("RDISPATCH_TOOLS") or os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
                        "local-agents-run.repos.json")  # the registry rdispatch and remote-dispatch-guard read
DEFAULTS = {
    "repo": "your-account/your-repo",  # gh -R value
    "clone": "",  # local clone used for branch reads; empty means the current directory
    "queue_file": "",
    "rulings_file": "",  # JSON list of ruling ids that currently resolve
    "gh_budget_s": 8,  # timeout of the gh call; the gate runs it, so keep it well under the hook timeout
    "git_budget_s": 5,  # timeout of each git call the gate makes
    "stale_pr_min": 60,  # minutes without a head commit or push before an open PR is stale
    "unpushed_min": 60,  # minutes since the last commit before a committed, unpushed branch is owed
    "uncollected_min": 15,  # minutes a finished run may wait for collection
    "run_start_grace_min": 90,  # a run started on a PR holds it this long, once; it never resets the PR's age
    "list_limit": 1000,  # open PRs read per call; a full page means the list may be truncated, which counts as unknown
    "wait_stale_min": 1440,  # a stale PR waiting on a moving base PR stays held this long, then it is owed
    "contained_budget_s": 60,  # seconds one pass may spend on patch comparison; branches not checked in time stay owed
    "base_ref": "origin/main",  # ref whose commits (and open PR heads) can contain a local branch's work
    "skip_prefixes": ["batch/", "backup/", "verify/"],
    "scheduled_workflow": "",  # workflow file whose scheduled runs on scheduled_branch are watched; empty: off
    "scheduled_branch": "main",
    "scheduled_requery_min": 60,  # minutes between gh queries of the latest scheduled run; a failed query keeps the last answer
    "scheduled_alert_conclusions": ["failure", "timed_out", "startup_failure"],  # other conclusions (skipped, neutral, cancelled) clear
}


def _names(text, names):
    return any(re.search(r"(?<![\w/.#-])" + re.escape(n) + r"(?![\w/-])", text) for n in names if n)


class Source:
    def __init__(self, cfg):
        self.c = dict(DEFAULTS, **(cfg.get("gh_queue") or {}))
        for k in ("clone", "queue_file", "rulings_file"):
            self.c[k] = os.path.expanduser(self.c[k])
        self.runs_dir = cfg.get("runs_dir") or ""
        self.state_dir = os.path.expanduser(cfg.get("state_dir") or "")
        self._cstart, self._cused, self._ctx = None, {}, None
        self._prs = "unread"
        self._repo_key = None
        self._views = {}
        self.deadline = None  # set by the gate: epoch by which every call must have returned
        self.sup = []

    def _run(self, argv, timeout=30):
        if self.deadline is not None:
            timeout = min(timeout, max(0.5, self.deadline - time.time()))
        try:
            return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None

    def _git(self, *args, slow=False):
        return self._run(["git", "-C", self.c["clone"] or ".", *args], 60 if slow else self.c["git_budget_s"])

    def open_prs(self):
        """Open PRs from one gh call per process; None when gh failed or its output is unreadable (unknown, never "all closed")."""
        if self._prs == "unread":
            r = self._run(["gh", "pr", "list", "-R", self.c["repo"], "--state", "open", "--limit", str(self.c["list_limit"]), "--json",
                           "number,isDraft,headRefOid,headRefName,createdAt,baseRefName,isCrossRepository"], self.c["gh_budget_s"])
            try:
                rows = json.loads(r.stdout) if r is not None and r.returncode == 0 else None
            except ValueError:
                rows = None
            self._prs = rows if isinstance(rows, list) and len(rows) < self.c["list_limit"] else None
        return self._prs

    def pr_state(self, number):
        """OPEN from the open list; a number missing from it is confirmed with `gh pr view` before it counts as merged or closed."""
        number = int(number)
        hit = next((dict(p, state="OPEN") for p in self.open_prs() or [] if p["number"] == number), None)
        if hit or number in self._views:
            return hit or self._views[number]
        r = self._run(["gh", "pr", "view", str(number), "-R", self.c["repo"], "--json", "state,isDraft,headRefOid"], self.c["gh_budget_s"])
        try:
            doc = json.loads(r.stdout) if r is not None and r.returncode == 0 else None
        except ValueError:
            doc = None
        self._views[number] = doc if isinstance(doc, dict) and doc.get("state") else None
        return self._views[number]

    def branch_tip(self, branch):
        r = self._git("rev-parse", "--verify", "-q", "refs/heads/" + branch)
        return None if r is None else r.stdout.strip() if r.returncode == 0 else "" if r.returncode == 1 else None

    def branch_activity(self, branch):
        log = self._git("log", "-1", "--format=%ct", "refs/heads/" + branch)
        push = self._git("reflog", "show", "--date=unix", "--format=%gd", "-1", "refs/remotes/origin/" + branch)
        out = [int(log.stdout.strip())] if log is not None and log.stdout.strip().isdigit() else []
        return max(out + [int(x) for x in re.findall(r"@\{(\d+)\}\s*$", push.stdout.strip())] if push is not None else out, default=0)

    def queue_lines(self):
        try:
            with open(self.c["queue_file"]) as fh:
                return fh.read().splitlines()
        except OSError:
            return []

    def ruling_current(self, rid):
        try:
            with open(self.c["rulings_file"]) as fh:
                return rid in json.load(fh)
        except (OSError, ValueError, TypeError):
            return False

    def wait_holds(self, line, lines, open_nums):
        """True while a [wait] line names a dependency that is unresolved: an open PR or a queue line not marked done.

        open_nums None (unknown) holds, because unknown never releases a wait."""
        m = LINE.match(line)
        if not m or m.group(2) != "wait":
            return False
        targets = m.group(3).split()
        prs = {int(t[1:]) for t in targets if re.fullmatch(r"#\d+", t)}
        ids = [t for t in targets if not t.startswith("#")]
        open_ids = {x.group(1) for x in map(LINE.match, lines) if x and x.group(2) != "done"}
        return any(t in open_ids for t in ids) or (bool(prs) and (open_nums is None or bool(prs & set(open_nums))))

    def deferred_by(self, lines, names):
        """Rule text when a [later] line naming the branch cites a ruling that resolves in its newest note, else ''."""
        for line in lines:
            m = LINE.match(line)
            if m and m.group(2) == "later" and _names(line, names):
                for rid in RULING.findall(m.group(5).split(" | ")[0]):
                    if self.ruling_current(rid):
                        return "deferred by ruling " + rid
        return ""

    @staticmethod
    def _epoch(v):
        """Epoch seconds from a number or the ISO-8601 UTC string codex-local writes; None when neither."""
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                pass
            try:
                return dt.datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()
            except ValueError:
                return None
        return None

    def run_starts(self):
        """(branch, job, started epoch) for every run directory with a readable run-meta.json."""
        out = []
        try:
            names = os.listdir(self.runs_dir)
        except OSError:
            return out
        for n in names:
            try:
                with open(os.path.join(self.runs_dir, n, "run-meta.json")) as fh:
                    m = json.load(fh)
            except (OSError, ValueError):
                continue
            started = self._epoch(m.get("started")) if isinstance(m, dict) else None
            if started is not None and isinstance(m.get("branch") or "", str):
                out.append((m.get("branch") or "", n, started))
        return out

    def repo_key(self):
        """The local-agents-run registry key whose gh value is this queue's repo; "" when none or several match, or the registry is unreadable."""
        if self._repo_key is None:
            try:
                with open(REGISTRY) as fh:
                    reg = json.load(fh)
                keys = [k for k, v in reg.items() if isinstance(v, dict) and isinstance(v.get("gh"), str) and v["gh"].lower() == self.c["repo"].lower()]
            except (OSError, ValueError, AttributeError):
                keys = []
            self._repo_key = keys[0] if len(keys) == 1 else ""
        return self._repo_key

    def _marked_owner(self, lines, n):
        """owner= from the braces of the open queue line carrying pr=#N, else ""."""
        for x in lines:
            m = LINE.match(x)
            if m and m.group(2) != "done" and re.search(r"\bpr=#%d\b" % n, m.group(4) or ""):
                o = OWNER_FIELD.search(m.group(4))
                if o:
                    return o.group(1)
        return ""

    def feeding_branches(self, now, p, lines):
        """[(local branch, minutes since its last commit)] committed within run_start_grace_min and going into PR p.

        Goes into: the PR's head branch, named by an open queue line carrying pr=#N, or an ancestor of the PR head."""
        r = self._git("for-each-ref", "refs/heads", "--format=%(refname:short)|%(committerdate:unix)")
        if r is None or not r.stdout:
            return []
        n, head, out = p["number"], p.get("headRefOid") or "", []
        marked = [x for x in lines if (m := LINE.match(x)) and m.group(2) != "done" and re.search(r"\bpr=#%d\b" % n, m.group(4) or "")]
        for row in r.stdout.splitlines():
            b, _, ts = row.partition("|")
            if b in ("main", "HEAD") or b.startswith(tuple(self.c["skip_prefixes"])) or not ts.isdigit():
                continue
            age = int((now.timestamp() - int(ts)) / 60)
            if age >= self.c["run_start_grace_min"]:
                continue
            ahead = self._git("rev-list", "--count", "%s..%s" % (self.c["base_ref"], b))
            if ahead is None or ahead.stdout.strip() in ("", "0"):
                continue
            anc = head and self._git("merge-base", "--is-ancestor", b, head)
            if (b == p["headRefName"] and not p.get("isCrossRepository")) or _names("\n".join(marked), [b]) or (anc is not None and anc and getattr(anc, "returncode", 1) == 0):
                out.append((b, age))
        return out

    def _cgit(self, *args):
        """One git call capped at what is left of contained_budget_s; None once the budget is spent."""
        left = self.c["contained_budget_s"] - (time.monotonic() - self._cstart)
        return self._run(["git", "-C", self.c["clone"] or ".", *args], min(self.c["git_budget_s"], left)) if left > 0 else None

    def _contain_ctx(self, prs):
        """(base tip, [(label, head oid)]) for the pass, computed once; None when the base ref or a PR object is unreadable."""
        if self._ctx is None:
            base = self._cgit("rev-parse", "--verify", "-q", self.c["base_ref"])
            targets = []
            for p in prs:
                oid = p.get("headRefOid") or ""
                have = self._cgit("cat-file", "-e", oid + "^{commit}") if oid else None
                if oid and have is None:
                    targets = None
                    break
                if have is not None and have.returncode == 0:
                    targets.append(("PR #%d" % p["number"], oid))
            self._ctx = (base.stdout.strip(), targets) if base is not None and base.returncode == 0 and targets is not None else False
        return self._ctx or None

    def contained_in(self, sha, prs):
        """Where every commit of the branch already is (base_ref or an open PR head, by ancestry or patch), "" when not, None when unchecked.

        Needs a git result for every comparison; a failed call or an exhausted contained_budget_s leaves the branch owed."""
        if self._cstart is None:
            self._cstart = time.monotonic()
        ctx = self._contain_ctx(prs)
        if ctx is None:
            return None
        base_tip, targets = ctx
        key = hashlib.sha256(json.dumps([sha, base_tip, sorted(o for _, o in targets)]).encode()).hexdigest()
        cache = self._ccache()
        if key in cache:
            self._cused[key] = cache[key]
            return cache[key]
        found = self._contained_where(sha, targets)
        if found is not None:
            self._cused[key] = cache[key] = found
        return found

    def _contained_where(self, sha, targets):
        base = self.c["base_ref"]
        merges = self._cgit("rev-list", "--merges", "%s..%s" % (base, sha))
        cherry = self._cgit("cherry", base, sha)
        if merges is None or cherry is None or merges.returncode != 0 or cherry.returncode != 0:
            return None
        if merges.stdout.strip():
            for where, oid in targets:
                anc = self._cgit("merge-base", "--is-ancestor", sha, oid)
                if anc is None or anc.returncode not in (0, 1):
                    return None
                if anc.returncode == 0:
                    return where
            return ""  # a merge commit has no patch id to compare
        plus = {row[2:] for row in cherry.stdout.splitlines() if row.startswith("+ ")}
        if not plus:
            return base
        for where, oid in targets:
            ch = self._cgit("cherry", oid, sha)
            if ch is None or ch.returncode != 0:
                return None
            if not plus & {row[2:] for row in ch.stdout.splitlines() if row.startswith("+ ")}:
                return where
        return ""

    def _ccache(self):
        if not hasattr(self, "_cdata"):
            try:
                with open(os.path.join(self.state_dir, "contained-cache.json")) as fh:
                    self._cdata = json.load(fh)
            except (OSError, ValueError):
                self._cdata = {}
        return self._cdata

    def save_contained_cache(self):
        """Rewrite the cache with the entries this pass used; a failed write is ignored."""
        if self.state_dir and self._cused:
            try:
                os.makedirs(self.state_dir, exist_ok=True)
                tmp = os.path.join(self.state_dir, "contained-cache.json.tmp.%d" % os.getpid())
                with open(tmp, "w") as fh:
                    json.dump(self._cused, fh)
                os.replace(tmp, os.path.join(self.state_dir, "contained-cache.json"))
            except OSError:
                pass

    def stale_prs(self, now, prs, lines, runs_started=None):
        """Open PRs with no head commit or push for stale_pr_min minutes, as pr items; held PRs are listed as suppressed."""
        starts = self.run_starts() if runs_started is None else runs_started
        by_head = {p["headRefName"]: p for p in prs if not p.get("isCrossRepository")}
        last = {}
        for p in prs:
            n, br = p["number"], p["headRefName"]
            local = not p.get("isCrossRepository")  # a fork's head name says nothing about the local branch of that name
            named = [x for x in lines if (m := LINE.match(x)) and m.group(2) != "done" and (_names(x, [br]) or re.search(r"\bpr=#%d\b" % n, m.group(4) or ""))]
            deferred = self.deferred_by(named, [br] + ["#%d" % n])
            grace = [job for b, job, t in starts if ((local and b == br) or job.startswith("%d-" % n)) and (now.timestamp() - t) / 60 < self.c["run_start_grace_min"]]
            if deferred or grace:
                self.sup.append((deferred or "run-start grace (%s, %d min)" % (grace[0], self.c["run_start_grace_min"]), "pr:%d" % n))
                continue
            ct = self._git("show", "-s", "--format=%ct", p["headRefOid"], slow=True)
            head = int(ct.stdout.strip()) if ct is not None and ct.stdout.strip().isdigit() else 0
            try:
                created = dt.datetime.strptime(p["createdAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp()
            except (KeyError, ValueError):
                created = 0
            t = max(head, self.branch_activity(br) if local else 0, created)
            last[n] = (int((now.timestamp() - t) / 60), "head commit or push" if t > created else "PR opened") if t else (None, "no readable progress")
        stale = {n for n, (m, _) in last.items() if m is None or m > self.c["stale_pr_min"]}
        out = []
        for n in sorted(stale):
            p = next(x for x in prs if x["number"] == n)
            base = by_head.get(p.get("baseRefName"))
            waits = ""
            if base and base["number"] != n and base["number"] in last:
                if base["number"] in stale:
                    self.sup.append(("waits on a stale open PR #%d" % base["number"], "pr:%d" % n))
                    continue
                if last[n][0] is not None and last[n][0] <= self.c["wait_stale_min"]:
                    self.sup.append(("waits on a moving open PR #%d" % base["number"], "pr:%d" % n))
                    continue
                if last[n][0] is not None:
                    waits = "waits on moving #%d for %d h" % (base["number"], last[n][0] // 60)
            feeding = self.feeding_branches(now, p, lines)
            if feeding:
                self.sup.append(("branch %s feeding it committed %d min ago" % feeding[0], "pr:%d" % n))
                continue
            named = [x for x in lines if _names(x, [p["headRefName"]]) or re.search(r"\bpr=#%d\b" % n, x)]
            field = self._marked_owner(lines, n)
            note = next((o.group(1) for x in named if (o := NOTE_OWNER.search(x))), "")
            out.append({"id": "pr:%d" % n, "kind": "pr", "pr": n, "head": (p.get("headRefOid") or "")[:7], "draft": bool(p.get("isDraft")),
                        "branch": p["headRefName"], "repo": self.repo_key(), "cross": p.get("isCrossRepository"),
                        "minutes": last[n][0], "last": last[n][1], "owner_hint": field or note,
                        "owner_fallback": note if field and note != field else "",
                        "next": ("%s: " % waits if waits else "") + "PR #%d has no progress (%s): start its round, push, land it or mark it ready; "
                                "a queue note or a ledger line is no progress" % (n, last[n][1])})
        return sorted(out, key=lambda x: -(x["minutes"] if x["minutes"] is not None else 10 ** 9))

    def unpushed_branches(self, now, lines, open_nums, pr_numbers=None, prs=None):
        """Committed local branches with commits on no remote, older than unpushed_min.

        Named by a live queue line, or its open PR (pr_numbers: branch -> PR number) is: a branch item. Named by none: a leftover.
        Held: stacked on another unpushed branch or an open PR, an unresolved [wait], a ruling that resolves."""
        r = self._git("for-each-ref", "refs/heads", "--format=%(refname:short)|%(objectname)|%(committerdate:unix)", slow=True)
        if r is None or r.returncode != 0:
            raise RuntimeError("git for-each-ref failed")
        mine = {}
        for row in r.stdout.splitlines():
            b, _, rest = row.partition("|")
            sha, _, ts = rest.partition("|")
            if b in ("main", "HEAD") or b.startswith(tuple(self.c["skip_prefixes"])) or not ts.isdigit():
                continue
            rl = self._git("rev-list", b, "--not", "--remotes", slow=True)
            if rl is None or rl.returncode != 0:
                raise RuntimeError("git rev-list failed for " + b)
            own = set(rl.stdout.split())
            if own:
                mine[b] = (sha, int(ts), own)
        out = []
        live = [x for x in lines if (m := LINE.match(x)) and m.group(2) != "done"]
        runs = {b: job for b, job, _ in sorted(self.run_starts(), key=lambda r: r[2]) if b}  # newest run of each branch
        prs = prs or []
        self._ctx = None
        heads = {p["headRefName"]: p["headRefOid"] for p in prs if p.get("headRefName") and p.get("headRefOid") and not p.get("isCrossRepository")}
        for b, (sha, ts, own) in mine.items():
            age = int((now.timestamp() - ts) / 60)
            if age <= self.c["unpushed_min"]:
                continue
            if heads.get(b) == sha:
                self.sup.append(("head of an open PR at the same commit", "branch:" + b))
                continue
            where = self.contained_in(sha, prs)
            if where:
                self.sup.append(("contained in %s" % where, "branch:" + b))
                continue
            parent = next((c for c, (csha, _, _) in mine.items() if c != b and csha != sha and csha in own), None)
            if parent:
                self.sup.append(("built on unpushed branch %s" % parent, "branch:" + b))
                continue
            pr = (pr_numbers or {}).get(b)
            pr_rows = [x for x in live if re.search(r"\bpr=#%d\b" % pr, LINE.match(x).group(4) or "")] if pr else []
            named = [x for x in live if _names(x, [b])] or pr_rows
            deferred = self.deferred_by(named + pr_rows, [b] + (["#%d" % pr] if pr else []))
            stacked = {int(x) for line in named for x in re.findall(r"stacked on #(\d+)", line)} & set(open_nums or ())
            held = [LINE.match(x).group(1) for x in named if self.wait_holds(x, lines, open_nums)]
            if deferred or stacked or held:
                self.sup.append((deferred or ("stacked on open #%d" % min(stacked) if stacked else "wait %s unresolved" % held[0]), "branch:" + b))
                continue
            field = next((o.group(1) for x in named if (o := OWNER_FIELD.search(LINE.match(x).group(4) or ""))), "")
            note = next((o.group(1) for x in named if (o := NOTE_OWNER.search(x))), "")
            if named:
                out.append({"id": "branch:" + b, "kind": "branch", "branch": b, "sha": sha, "minutes": age, "owner_hint": field or note,
                            "owner_fallback": note if field and note != field else "", "task": runs.get(b, ""),
                            "next": "branch %s is committed but on no remote: push it as a PR (stacked if needed) or fold it" % b})
            else:
                out.append({"id": "branch:" + b, "kind": "leftover", "leftover": "no-line", "branch": b, "sha": sha, "minutes": age,
                            "next": "leftover %s has no queue line: route it in a live queue line with an owner, or push, land or delete it" % b})
        return sorted(out, key=lambda x: -x["minutes"])

    def uncollected_runs(self, now):
        """Finished runs (run-meta.json has ended_at) with no RETIRED or STOPPED file and no commit since they ended, older than uncollected_min."""
        out = []
        for br, job, _ in self.run_starts():
            d = os.path.join(self.runs_dir, job)
            try:
                with open(os.path.join(d, "run-meta.json")) as fh:
                    ended = float(json.load(fh).get("ended_at") or 0)
            except (OSError, ValueError, TypeError):
                continue
            if not ended or any(os.path.exists(os.path.join(d, m)) for m in ("RETIRED", "STOPPED")):
                continue
            if br and self.branch_activity(br) >= ended:
                self.sup.append(("branch committed since the run ended", "run:" + job))
                continue
            mins = int((now.timestamp() - ended) / 60)
            if mins >= self.c["uncollected_min"]:
                out.append({"id": "run:" + job, "kind": "run", "task": job, "branch": br, "minutes": mins,
                            "next": "collect run %s (%s): review the diff and commit, or hand it off by writing the new owner into %s/CLAIMED" % (job, br, job)})
        return out

    def scheduled_red(self, now, lines):
        """Notice fields for the latest completed scheduled run of scheduled_workflow; never raises.

        An open queue line naming a run's id claims it in every state, and the claimed keys are always listed; an unread run state is unknown."""
        if not self.c["scheduled_workflow"]:
            return {}
        claimed = {d for x in lines if (m := LINE.match(x)) and m.group(2) != "done" for d in re.findall(r"\d+", x)}  # also a run URL's id
        out = {"notices_cleared": sorted(SCHEDULED + d for d in claimed)}
        try:
            state, row = self._scheduled_row(now)
            if state != "unknown":
                alert = self.c["scheduled_alert_conclusions"]
                alert = {alert} if isinstance(alert, str) else {a for a in alert if isinstance(a, str)}
                if state == "clear" or row["conclusion"] not in alert or str(row["databaseId"]) in claimed:
                    return out
                run = str(row["databaseId"])
                return dict(out, notices=[{"key": SCHEDULED + run,
                                     "text": "scheduled run %s of %s on %s %s (%s) ended %s and no queue line names it: route it in a queue line"
                                     % (run, self.c["scheduled_workflow"], self.c["scheduled_branch"], str(row.get("headSha") or "")[:10],
                                        row.get("createdAt") or "", row["conclusion"])}])
        except Exception:  # noqa: BLE001 - report-only; an unread state is unknown, never a clear
            pass
        return dict(out, notices_unknown=[SCHEDULED])

    def _scheduled_row(self, now):
        """(state, row) of the latest completed scheduled run from a fresh cache, else gh, else a stale cache; ("unknown", None) when none answers.

        The cache holds gh's raw answer and counts only for this watch's ident; both go through _runs_state, so they parse the same way."""
        ident = "%s/%s@%s" % (self.c["repo"], self.c["scheduled_workflow"], self.c["scheduled_branch"])
        cache = os.path.join(self.state_dir, "scheduled-run.json") if self.state_dir else ""
        try:
            with open(cache) as fh:
                prev = json.load(fh)
        except (OSError, ValueError):
            prev = None
        if not (isinstance(prev, dict) and prev.get("ident") == ident and type(prev.get("checked")) in (int, float)):
            prev = None
        last = self._runs_state(prev.get("runs")) if prev else ("unknown", None)
        if last[0] != "unknown" and now.timestamp() - prev["checked"] < self.c["scheduled_requery_min"] * 60:
            return last
        r = self._run(["gh", "run", "list", "-R", self.c["repo"], "--workflow", self.c["scheduled_workflow"], "--event", "schedule",
                       "--branch", self.c["scheduled_branch"], "--status", "completed", "--limit", "1",
                       "--json", "databaseId,conclusion,headSha,createdAt"], self.c["gh_budget_s"])
        try:
            runs = json.loads(r.stdout) if r is not None and r.returncode == 0 else None
        except ValueError:
            runs = None
        got = self._runs_state(runs)
        if got[0] == "unknown":
            return last  # a failed or malformed query keeps the last readable answer
        if cache:
            try:
                os.makedirs(self.state_dir, exist_ok=True)
                with open(cache + ".tmp", "w") as fh:
                    json.dump({"ident": ident, "checked": now.timestamp(), "runs": runs}, fh)
                os.replace(cache + ".tmp", cache)
            except OSError:
                pass
        return got

    @staticmethod
    def _runs_state(runs):
        """("clear", None) for an empty run list, ("run", row) for exactly one row with a non-empty conclusion and a positive int run id,
        else ("unknown", None): [null], several rows, an empty conclusion (still running) or a string id is never a confirmed clear."""
        if isinstance(runs, list) and not runs:
            return "clear", None
        row = runs[0] if isinstance(runs, list) and len(runs) == 1 and isinstance(runs[0], dict) else {}
        c, i = row.get("conclusion"), row.get("databaseId")
        if isinstance(c, str) and c.strip() and type(i) is int and i > 0:
            return "run", row
        return "unknown", None

    def coordinator_waits(self, lines):
        """[ask] lines: queue items that wait on a coordinator answer until the line is marked done or changes mark."""
        return [{"id": "wait:" + m.group(1), "kind": "wait", "branch": "", "minutes": None,
                 "next": "queue %s waits on a coordinator answer: answer it in the queue" % m.group(1)}
                for m in map(LINE.match, lines) if m and m.group(2) == "ask"]

    def collect(self, now):
        self.sup, items, failed = [], [], []
        self._cstart, self._cused = None, {}
        lines = self.queue_lines()
        prs = self.open_prs()
        open_nums = None if prs is None else {p["number"] for p in prs}
        if prs is None:
            failed.append("stale PR check: open PR list unreadable or truncated")
        def branches():
            if prs is None:  # a branch linked only by pr=#N cannot be told from a leftover
                raise RuntimeError("open PR list unreadable")
            local = [p for p in prs if not p.get("isCrossRepository")]
            return self.unpushed_branches(now, lines, open_nums, {p["headRefName"]: p["number"] for p in local}, prs)
        for name, fn in (("stale PR check", lambda: self.stale_prs(now, prs, lines) if prs is not None else []),
                         ("unpushed branch check", branches),
                         ("uncollected run check", lambda: self.uncollected_runs(now)),
                         ("coordinator wait check", lambda: self.coordinator_waits(lines))):
            try:
                items += [dict(i, collector=name) for i in fn()]
            except Exception as e:
                failed.append("%s: %s" % (name, str(e)[:100]))
        self.save_contained_cache()
        return dict(self.scheduled_red(now, lines), items=items, suppressed=self.sup, failed=failed)
