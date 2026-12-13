#!/usr/bin/env python3
"""Pre-push gate: refuse a push to an open PR whose remote review already ran on max_rounds or more heads since its last redesign.

A redesign is a pushed commit carrying the trailer `<trailer>: <record id>` that redesign_check accepts; rounds count again from it,
and a record id resets the count once; a record id matching gate_only_pattern lets one push through but never resets the count.
A push that only merges <remote>/<main> passes. Unreadable GitHub or record state refuses.
Usage (from a pre-push hook, once per pushed ref): round-gate.py <local sha> <remote sha or zeros> <branch> [<push url>]
Config: ROUND_GATE_CONFIG (default ~/.claude/tools/round-gate.json); keys in config/round-gate.example.json, design in the README.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

CONFIG_PATH = os.environ.get("ROUND_GATE_CONFIG") or os.path.expanduser("~/.claude/tools/round-gate.json")
DEFAULTS = {
    "gh_repo": "",  # owner/name holding the PRs; empty uses the push destination
    "remote": "origin",
    "pr_remote": "",  # remote that hosts the PR refs (the upstream when pushing from a fork); empty uses remote
    "main": "main",
    "report_deadline_s": 20,  # plain configuration: seconds for the whole advisory thread read before pre-push moves on
    "max_rounds": 3,  # plain configuration: reviewed heads since the last redesign before fix rounds stop
    "review_author": "remote-codex-review[bot]",  # exact login of the review app (account type Bot); others are not counted
    "review_marker": r"<!--\s*remote-codex-review\s+head=([0-9a-f]{7,40})",  # group 1 is the reviewed head
    "trailer": "Redesign-Record",
    "redesign_check": [],  # argv with {id} and {pr}; exit 0 with redesign_cite in stdout accepts; empty accepts no redesign
    "redesign_reject_exit": [1],  # verifier exit codes meaning "rejected"; any other nonzero exit means the record was unreadable
    "redesign_cite": "",  # text ({id} and {pr} expanded) the verifier's output must contain to accept
    "gate_only_pattern": "",  # regex on the record id of a gate-only fix record; empty means none
}
ZERO = "0" * 40
REPO_URL = re.compile(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")


class Unknown(RuntimeError):
    """A fact the decision needs could not be read."""


def load_config() -> dict:
    try:
        with open(CONFIG_PATH) as fh:
            user = json.load(fh)
    except FileNotFoundError:
        user = {}
    return dict(DEFAULTS, **user)


CFG = load_config()
MARK = re.compile(CFG["review_marker"])
MAIN = "%s/%s" % (CFG["remote"], CFG["main"])


def sh(*a: str, timeout: int = 60) -> str:
    return subprocess.run(a, capture_output=True, text=True, check=True, timeout=timeout).stdout


def gh_json(path: str):
    for _ in range(3):
        try:
            return json.loads(sh("gh", "api", path, "--paginate", "--slurp"))
        except Exception:
            continue
    raise Unknown(f"GitHub read failed: {path}")


def repo_of(url: str) -> str:
    m = REPO_URL.search(url.strip())
    if not m:
        raise Unknown(f"push destination {url.strip()!r} names no GitHub repository")
    return f"{m.group(1)}/{m.group(2)}"


def is_ancestor(a: str, b: str) -> bool:
    rc = subprocess.run(["git", "merge-base", "--is-ancestor", a, b], capture_output=True).returncode
    if rc not in (0, 1):
        raise Unknown(f"cannot compare {a[:12]} with {b[:12]}")
    return rc == 0


def own_trailers(*revs: str) -> list:
    """[(sha, [record ids])] of the PR's own commits (not on main), newest first, read from git's trailer block."""
    fmt = "%H%x00%(trailers:key=" + CFG["trailer"] + ",valueonly,separator=%x01)"
    out = sh("git", "log", "--topo-order", "--format=" + fmt, *revs, "^" + MAIN)
    rows = []
    for line in out.splitlines():
        if "\x00" in line:
            c, ids = line.split("\x00", 1)
            rows.append((c, [i.strip() for i in ids.split("\x01") if i.strip()]))
    return rows


def gate_only(rid: str) -> bool:
    return bool(CFG["gate_only_pattern"]) and re.search(CFG["gate_only_pattern"], rid) is not None


def redesign_ok(rid: str, pr: int) -> bool:
    if not CFG["redesign_check"]:
        return False
    fill = lambda x: x.replace("{id}", rid).replace("{pr}", str(pr))  # noqa: E731
    try:
        p = subprocess.run([os.path.expanduser(fill(x)) for x in CFG["redesign_check"]], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise Unknown(f"redesign check for {rid} did not run: {e}")
    if p.returncode in CFG["redesign_reject_exit"]:
        return False
    if p.returncode != 0:
        raise Unknown(f"redesign check for {rid} exited {p.returncode}")
    return fill(CFG["redesign_cite"]) in p.stdout


def report_unanswered(repo: str, n: int) -> None:
    """Print the PR's unresolved review threads within the report deadline; a partial read says so, another failure prints nothing; never refuses."""
    q = ("query($o:String!,$r:String!,$n:Int!,$c:String){repository(owner:$o,name:$r){pullRequest(number:$n){reviewThreads(first:100,after:$c)"
         "{pageInfo{hasNextPage endCursor} nodes{isResolved path line comments(first:1){nodes{author{login}}}}}}}}")
    nodes, cursor, complete = [], None, False
    deadline = time.monotonic() + CFG["report_deadline_s"]
    try:
        o, r = repo.split("/")
        for _ in range(50):  # bounded: 5000 threads
            left = deadline - time.monotonic()
            if left <= 0:
                break
            args = ["gh", "api", "graphql", "-f", f"query={q}", "-f", f"o={o}", "-f", f"r={r}", "-F", f"n={n}"] + (["-f", f"c={cursor}"] if cursor else [])
            page = json.loads(sh(*args, timeout=left))["data"]["repository"]["pullRequest"]["reviewThreads"]
            nodes += page["nodes"]
            if not page["pageInfo"]["hasNextPage"]:
                complete = True
                break
            cursor = page["pageInfo"]["endCursor"]
    except subprocess.TimeoutExpired:
        pass
    except Exception:
        return
    open_ = [t for t in nodes if not t["isResolved"]]
    if not complete:
        print(f"pre-push report: PR #{n} review thread read incomplete: {len(nodes)} thread(s) read, {len(open_)} unresolved so far", file=sys.stderr)
        return
    print(f"pre-push report: PR #{n} has {len(open_)} unresolved review thread(s)" + "".join(
        f"\n  {t['path']}:{t['line'] or '-'} ({((t['comments']['nodes'] or [{}])[0].get('author') or {}).get('login', '?')})" for t in open_[:10]), file=sys.stderr)


def check_pr(n: int, repo: str, sha: str, remote: str) -> int:
    author = CFG["review_author"]
    report_unanswered(repo, n)
    reviews = [r for page in gh_json(f"repos/{repo}/pulls/{n}/reviews?per_page=100") for r in page]
    heads = set()
    for r in reviews:
        user = r.get("user") or {}
        if user.get("login") != author or user.get("type") != "Bot":
            continue
        for m in MARK.finditer(r.get("body") or ""):  # the review's own commit_id names the head; the marker only selects it
            cid = r.get("commit_id") or ""
            heads.add(cid if cid.startswith(m.group(1)) else m.group(1))
    if len(heads) < CFG["max_rounds"]:  # no redesign can raise the count
        return 0
    sh("git", "fetch", "-q", CFG["pr_remote"] or CFG["remote"], f"pull/{n}/head")
    # rounds since the newest accepted redesign already on the PR; a reused id never moves the reset point
    hist = own_trailers(remote) if remote != ZERO else []
    order = [c for c, _ in hist]
    oldest = {}
    for c, ids in hist:
        for r in ids:
            if not gate_only(r) and redesign_ok(r, n):
                oldest[r] = c
    since = min(oldest.values(), key=order.index) if oldest else None
    rounds = len(heads)
    if since:
        full = set()
        for h in heads:
            try:
                full.add(sh("git", "rev-parse", "--verify", f"{h}^{{commit}}").strip())
            except subprocess.CalledProcessError:
                raise Unknown(f"reviewed head {h[:12]} of PR #{n} is not available locally")
        rounds = sum(1 for h in full if h != since and is_ancestor(since, h))
    if rounds < CFG["max_rounds"]:
        return 0
    # only the branch's own new commits count; each must be a two-parent merge of main
    new = sh("git", "rev-list", sha, f"^{MAIN}", *([f"^{remote}"] if remote != ZERO else [])).split()
    if new and all(len(sh("git", "rev-list", "--parents", "-n", "1", c).split()) == 3 for c in new) \
            and all(is_ancestor(sh("git", "rev-parse", f"{c}^2").strip(), MAIN) for c in new):
        return 0
    used = {r for _, ids in hist for r in ids}  # one redesign, one reset
    new_set = set(new)
    for c, ids in own_trailers(sha):
        if c in new_set and any(r not in used and redesign_ok(r, n) for r in ids):
            print(f"pre-push: PR #{n} past {CFG['max_rounds']} review rounds; redesign or gate-only commit {c[:8]} accepted", file=sys.stderr)
            return 0
    print(f"pre-push: PR #{n} has had {rounds} review rounds since its last redesign: stop and redesign. "
          f"Push only with a commit carrying the trailer '{CFG['trailer']}: <record id>' for an accepted redesign record, "
          f"or a push that only merges {MAIN}.", file=sys.stderr)
    return 1


def main() -> int:
    sha, remote, branch = sys.argv[1:4]
    push_url = sys.argv[4] if len(sys.argv) > 4 else sh("git", "remote", "get-url", "--push", CFG["remote"])
    head_repo = repo_of(push_url)
    repo = CFG["gh_repo"] or head_repo
    head = urllib.parse.quote(f"{head_repo.split('/')[0]}:{branch}", safe=":/")
    pulls = [p for page in gh_json(f"repos/{repo}/pulls?head={head}&state=open&per_page=100") for p in page]
    if not pulls:
        return 0
    sh("git", "fetch", "-q", CFG["remote"], CFG["main"])
    return max(check_pr(p["number"], repo, sha, remote) for p in pulls)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # unreadable state refuses
        print(f"pre-push: round gate could not read state ({e}); refused. Retry when it is readable.", file=sys.stderr)
        sys.exit(1)
