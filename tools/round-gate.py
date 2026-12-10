#!/usr/bin/env python3
"""Pre-push gate: refuse a push to an open PR whose remote review already ran on max_rounds or more heads since its last redesign.

A redesign is a pushed commit carrying the trailer `<trailer>: <record id>` that redesign_check accepts; rounds count again from it,
and a record id resets the count once. A push that only merges <remote>/<main> passes. Unreadable GitHub or record state refuses.
Usage (from a pre-push hook, once per pushed ref): round-gate.py <local sha> <remote sha or zeros> <branch>
Config: ROUND_GATE_CONFIG (default ~/.claude/tools/round-gate.json); keys in config/round-gate.example.json, design in the README.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

CONFIG_PATH = os.environ.get("ROUND_GATE_CONFIG") or os.path.expanduser("~/.claude/tools/round-gate.json")
DEFAULTS = {
    "gh_repo": "",  # owner/name; empty reads it from the remote's URL
    "remote": "origin",
    "main": "main",
    "max_rounds": 3,  # plain configuration: reviewed heads since the last redesign before fix rounds stop
    "review_marker": r"<!--\s*remote-codex-review\s+head=([0-9a-f]{7,40})",  # group 1 is the reviewed head
    "trailer": "Redesign-Record",
    "redesign_check": [],  # argv with {id}; exit 0 and redesign_cite in stdout accept the record; empty accepts any id
    "redesign_cite": "",  # text the accepted record must contain (for example the rule it implements); empty skips the check
}
ZERO = "0" * 40
REPO_URL = re.compile(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")


def load_config() -> dict:
    try:
        with open(CONFIG_PATH) as fh:
            user = json.load(fh)
    except FileNotFoundError:
        user = {}
    return dict(DEFAULTS, **user)


CFG = load_config()
MARK = re.compile(CFG["review_marker"])
TRAILER = re.compile(r"^%s:\s*(\S+)\s*$" % re.escape(CFG["trailer"]), re.M)
MAIN = "%s/%s" % (CFG["remote"], CFG["main"])


def sh(*a: str, timeout: int = 60) -> str:
    return subprocess.run(a, capture_output=True, text=True, check=True, timeout=timeout).stdout


def gh_json(path: str):
    for _ in range(3):
        try:
            return json.loads(sh("gh", "api", path, "--paginate", "--slurp"))
        except Exception:
            continue
    raise RuntimeError(f"GitHub read failed: {path}")


def gh_repo() -> str:
    if CFG["gh_repo"]:
        return CFG["gh_repo"]
    m = REPO_URL.search(sh("git", "remote", "get-url", CFG["remote"]).strip())
    if not m:
        raise RuntimeError("gh_repo not set and the remote URL names no GitHub repository")
    return f"{m.group(1)}/{m.group(2)}"


def is_ancestor(a: str, b: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], capture_output=True).returncode == 0


def redesign_ok(rid: str) -> bool:
    if not CFG["redesign_check"]:
        return bool(rid)
    try:
        out = sh(*[os.path.expanduser(x.replace("{id}", rid)) for x in CFG["redesign_check"]])
    except Exception:
        return False
    return CFG["redesign_cite"] in out


def main() -> int:
    sha, remote, branch = sys.argv[1:4]
    repo = gh_repo()
    pulls = [p for page in gh_json(f"repos/{repo}/pulls?head={repo.split('/')[0]}:{branch}&state=open&per_page=100") for p in page]
    if not pulls:
        return 0
    n = pulls[0]["number"]
    reviews = [r for page in gh_json(f"repos/{repo}/pulls/{n}/reviews?per_page=100") for r in page]
    heads = {m.group(1) for r in reviews for m in MARK.finditer(r.get("body") or "")}
    sh("git", "fetch", "-q", CFG["remote"], f"pull/{n}/head", CFG["main"])
    full = set()
    for h in heads:
        try:
            full.add(sh("git", "rev-parse", "--verify", f"{h}^{{commit}}").strip())
        except Exception:
            pass
    # rounds since the newest redesign commit already on the PR
    base = remote if remote != ZERO else ""
    since = None
    oldest = {}  # record id -> its first commit; a reused id never moves the reset point
    hist = sh("git", "rev-list", "--first-parent", "-n", "400", base or sha).split()
    for c in hist:
        for r in TRAILER.findall(sh("git", "log", "-1", "--format=%B", c)):
            if redesign_ok(r):
                oldest[r] = c
    if oldest:
        since = min(oldest.values(), key=hist.index)
    rounds = sum(1 for h in full if since is None or (h != since and is_ancestor(since, h)))
    if rounds < CFG["max_rounds"]:
        return 0
    # commits main brought in are not the branch's own; only the branch's own new commits must be merges of main
    new = sh("git", "rev-list", sha, f"^{remote}", f"^{MAIN}").split() if remote != ZERO else []
    if new and all(len(sh("git", "rev-list", "--parents", "-n", "1", c).split()) > 2 for c in new) \
            and all(is_ancestor(sh("git", "rev-parse", f"{c}^2").strip(), MAIN) for c in new):
        return 0
    used = set(TRAILER.findall(sh("git", "log", "--format=%B", "-n", "400", remote))) if remote != ZERO else set()
    for c in new:
        # a record id already on the PR does not reset the count again: one redesign, one reset
        if any(redesign_ok(r) and r not in used for r in TRAILER.findall(sh("git", "log", "-1", "--format=%B", c))):
            print(f"pre-push: PR #{n} past {CFG['max_rounds']} review rounds; redesign commit {c[:8]} accepted", file=sys.stderr)
            return 0
    print(f"pre-push: PR #{n} has had {rounds} review rounds since its last redesign: stop and redesign. "
          f"Push only with a commit carrying '{CFG['trailer']}: <record id>' for an accepted redesign record, "
          f"or a push that only merges {MAIN}.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # unreadable state refuses
        print(f"pre-push: round gate could not read state ({e}); refused. Retry when GitHub is reachable.", file=sys.stderr)
        sys.exit(1)
