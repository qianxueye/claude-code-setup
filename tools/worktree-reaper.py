#!/usr/bin/python3
"""Remove finished git worktrees and their local branches for local-agents-run repositories; a dry run unless --apply.

A worktree goes only when it is no open PR's head, no run uses it, it holds no unpushed or uncommitted work, no process
has files open in it, and its work is finished: on the default branch, a merged or closed PR head, a retired run's
branch, or a merged or closed PR's branch. Any unreadable source keeps everything and exits 3.
"""
import argparse
import datetime
import fcntl
import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

TOOLS = os.path.dirname(os.path.realpath(__file__))
REGISTRY = os.environ.get("REAPER_REGISTRY") or os.path.join(TOOLS, "local-agents-run.repos.json")
RDISPATCH_RUNS = os.environ.get("REAPER_RDISPATCH_RUNS") or os.path.join(TOOLS, "remote-dispatch", "runs")
LOG = os.environ.get("REAPER_LOG") or os.path.join(TOOLS, "worktree-reaper.log")
LOCK = os.environ.get("REAPER_LOCK") or os.path.join(TOOLS, "worktree-reaper.lock")
GH = os.environ.get("REAPER_GH") or "gh"
MIN_AGE_H = float(os.environ.get("REAPER_MIN_AGE_H") or 24)  # plain configuration: a worktree only on main stays this long
RDISPATCH_FINAL = {"accepted", "handback", "refused", "orphaned"}


class Unreadable(Exception):
    pass


def run(args: List[str], cwd: Optional[str] = None, ok: Tuple[int, ...] = (0,), timeout: int = 120) -> Tuple[int, str]:
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unreadable("%s: %s" % (" ".join(args[:4]), e))
    if r.returncode not in ok:
        raise Unreadable("%s exited %d: %s" % (" ".join(args[:4]), r.returncode, " ".join(r.stderr.split())[:200]))
    return r.returncode, r.stdout


def git(path: str, *args: str, ok: Tuple[int, ...] = (0,), timeout: int = 120) -> Tuple[int, str]:
    return run(["git", "--no-optional-locks", "-C", path, *args], ok=ok, timeout=timeout)


def norm(p: str) -> str:
    return os.path.normpath(os.path.realpath(p))


def log(path: str, text: str) -> None:
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("%s\t%s\t%s\n" % (at, path, text))


def worktrees(repo: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for rec in git(repo, "worktree", "list", "--porcelain", "-z")[1].split("\0\0"):
        w: Dict[str, Any] = {}
        for field in rec.split("\0"):
            key, _, val = field.partition(" ")
            if key == "worktree":
                w["path"] = val
            elif key == "HEAD":
                w["head"] = val
            elif key == "branch":
                w["branch"] = val[len("refs/heads/"):] if val.startswith("refs/heads/") else val
            elif key in ("bare", "locked", "prunable", "detached"):
                w[key] = True
        if w.get("path"):
            out.append(w)
    return out


def run_index(home: str, repo_key: str) -> Dict[str, Dict[str, Set[str]]]:
    """local-agents-run and rdispatch runs by worktree path and branch: {"active": {...}, "retired": {...}}."""
    idx: Dict[str, Set[str]] = {"active": set(), "retired": set()}
    try:
        entries = list(os.scandir(home))
    except OSError as e:
        raise Unreadable("local-agents-run home %s: %s" % (home, e))
    for ent in entries:
        if not ent.is_dir(follow_symlinks=False):
            continue
        try:
            with open(os.path.join(ent.path, "run-meta.json"), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        retired = os.path.exists(os.path.join(ent.path, "RETIRED"))
        kind = "retired" if retired else None if meta.get("reported") is True else "active"
        if kind:
            for key in ("wt:" + norm(meta["wt"]) if meta.get("wt") else "", "br:" + meta["branch"] if meta.get("branch") else ""):
                if key:
                    idx[kind].add(key)
    if os.path.isdir(RDISPATCH_RUNS):
        for ent in os.scandir(RDISPATCH_RUNS):
            try:
                with open(os.path.join(ent.path, "state.json"), encoding="utf-8") as f:
                    st = json.load(f)
            except (OSError, ValueError):
                continue
            spec = st.get("spec") if isinstance(st, dict) else None
            if not isinstance(spec, dict) or spec.get("repo") != repo_key or not spec.get("branch"):
                continue
            if st.get("status") not in RDISPATCH_FINAL or not st.get("acked"):
                idx["active"].add("br:" + spec["branch"])
    return idx


class Repo:
    def __init__(self, key: str, cfg: Dict[str, Any], single: bool):
        self.key, self.cfg = key, cfg
        self.path, self.root, self.gh = cfg["repo"], norm(cfg["wt_parent"]), cfg["gh"]
        self.artifacts = {a.rstrip("/") for a in cfg.get("artifacts", [])}
        if not single:
            git(self.path, "fetch", "--quiet", "origin", timeout=600)
        self.default = "origin/" + (git(self.path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", ok=(0, 1, 128))[1]
                                    .strip().split("/", 1)[-1] or "main")
        git(self.path, "rev-parse", "--verify", "--quiet", self.default)
        opened = json.loads(run([GH, "pr", "list", "-R", self.gh, "--state", "open", "--json", "headRefName,headRefOid",
                                 "--limit", "1000"], timeout=120)[1] or "null")
        if not isinstance(opened, list):
            raise Unreadable("gh pr list returned no list")
        self.open_branches = {p["headRefName"] for p in opened}
        self.open_oids = open_oids = {p["headRefOid"] for p in opened}
        refs = git(self.path, "ls-remote", "origin", "refs/pull/*/head", timeout=300)[1]
        self.pr_heads = {line.split("\t", 1)[0] for line in refs.splitlines() if "\t" in line}
        self.closed_heads = self.pr_heads - open_oids
        self.runs = run_index(cfg["home"], key)

    def branch_pr_closed(self, branch: str) -> bool:
        got = json.loads(run([GH, "pr", "list", "-R", self.gh, "--head", branch, "--state", "all", "--json", "state",
                              "--limit", "50"], timeout=120)[1] or "null")
        if not isinstance(got, list):
            raise Unreadable("gh pr list --head %s returned no list" % branch)
        return any(p.get("state") in ("MERGED", "CLOSED") for p in got)

    def dirty(self, path: str) -> bool:
        out = git(path, "status", "--porcelain=v1", "-z", "--untracked-files=normal")[1]
        fields = out.split("\0")
        i = 0
        while i < len(fields):
            f = fields[i]
            i += 1
            if not f:
                continue
            if f[0] in "RC":
                i += 1
            if not (f[:2] == "??" and f[3:].rstrip("/") in self.artifacts):
                return True
        return False

    def age_h(self, path: str) -> float:
        gd = git(path, "rev-parse", "--absolute-git-dir")[1].strip()
        return (time.time() - os.stat(os.path.join(gd, "commondir")).st_mtime) / 3600

    def judge(self, w: Dict[str, Any], check_open: bool = True) -> Tuple[bool, str]:
        """(removable, reason) for one registered worktree."""
        path, branch, head = norm(w["path"]), w.get("branch") or "", w.get("head") or ""
        if w.get("bare") or not path.startswith(self.root + os.sep):
            return False, "outside the worktree root"
        if w.get("locked"):
            return False, "locked"
        if w.get("prunable"):
            return False, "directory missing (git worktree prune clears it)"
        if branch and branch in self.open_branches:
            return False, "open PR head"
        if head in self.open_oids:  # a local branch may carry an open PR under another name
            return False, "head is an open PR head"
        upstream = git(self.path, "for-each-ref", "--format=%(upstream:short)", "refs/heads/" + branch)[1].strip() if branch else ""
        if upstream.startswith("origin/") and upstream[len("origin/"):] in self.open_branches:
            return False, "tracks an open PR branch"
        keys = {"wt:" + path, "br:" + branch if branch else ""} - {""}
        if keys & self.runs["active"]:
            return False, "run not retired or collected"
        if git(self.path, "rev-list", "-n", "1", head, "--not", "--remotes=origin")[1].strip() and head not in self.pr_heads:
            return False, "commits on no remote and in no PR"
        if self.dirty(path):
            return False, "uncommitted changes"
        if keys & self.runs["retired"]:
            reason = "branch of a retired run"
        else:
            if head in self.closed_heads:
                reason = "head is a merged or closed PR head"
            elif git(self.path, "merge-base", "--is-ancestor", head, self.default, ok=(0, 1))[0] == 0:
                reason = "head is on %s" % self.default
            elif branch and self.branch_pr_closed(branch):
                reason = "branch of a merged or closed PR"
            else:
                return False, "work not finished"
            # A worktree just cut from main or from a PR head looks finished; only a retired run proves it is.
            if self.age_h(path) < MIN_AGE_H:
                return False, "finished but younger than %g h" % MIN_AGE_H
        if check_open:
            rc, out = run(["lsof", "+D", path], ok=(0, 1), timeout=300)
            if out.strip():
                return False, "files open in it"
        return True, reason


def size_kb(path: str) -> int:
    try:
        r = subprocess.run(["du", "-sk", path], capture_output=True, text=True, timeout=600)
        return int(r.stdout.split()[0])
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return 0


def remove(repo: Repo, w: Dict[str, Any], reason: str) -> bool:
    path, branch = w["path"], w.get("branch") or ""
    try:
        cur = [x for x in worktrees(repo.path) if norm(x["path"]) == norm(path)]
        ok, why = repo.judge(cur[0]) if cur and cur[0].get("head") == w.get("head") else (False, "changed since the scan")
        if not ok:
            log(path, "kept: %s" % why)
            return True
        git(repo.path, "worktree", "remove", "--force", path, timeout=600)
        if branch:
            git(repo.path, "branch", "-D", branch)
        log(path, "removed worktree%s: %s" % (" and branch " + branch if branch else "", reason))
        return True
    except Unreadable as e:
        log(path, "remove failed: %s" % e)
        return False


def load_repo_cfg(key: str) -> Dict[str, Any]:
    with open(REGISTRY, encoding="utf-8") as f:
        cfg = json.load(f).get(key)
    if not isinstance(cfg, dict) or not cfg.get("repo") or not cfg.get("wt_parent") or "<" in cfg.get("gh", "<"):
        sys.exit("repo %s has no fixed repo, wt_parent and gh in %s" % (key, REGISTRY))
    return cfg


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", action="append", required=True, help="local-agents-run registry key; repeatable")
    ap.add_argument("--path", help="judge only this worktree (used when a run is retired)")
    ap.add_argument("--apply", action="store_true", help="remove; without it nothing changes")
    ap.add_argument("--quiet", action="store_true", help="print only the summary")
    a = ap.parse_args()
    if a.path and len(a.repo) != 1:
        ap.error("--path takes exactly one --repo")
    lock_f = open(LOCK, "a")
    if a.apply:
        try:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another worktree-reaper is running; skipped")
            return 0
    code = 0
    for key in a.repo:
        cfg = load_repo_cfg(key)
        if a.path and not norm(a.path).startswith(norm(cfg["wt_parent"]) + os.sep):
            print("keep %s: outside the worktree root" % a.path)
            continue
        try:
            repo = Repo(key, cfg, single=bool(a.path))
            wts = worktrees(repo.path)
            if a.path:
                wts = [w for w in wts if norm(w["path"]) == norm(a.path)]
                if not wts:
                    print("%s: path absent, nothing to remove" % a.path if not os.path.exists(a.path)
                          else "keep %s: not a registered worktree" % a.path)
                    continue
            verdicts = [(w,) + repo.judge(w) for w in wts if not w.get("bare")]
        except Unreadable as e:
            print("%s: source unreadable, nothing removed: %s" % (key, e), file=sys.stderr)
            if a.apply:
                log(cfg["wt_parent"], "run skipped, source unreadable: %s" % e)
            code = 3
            continue
        removable = [(w, r) for w, ok, r in verdicts if ok]
        kept: Dict[str, int] = {}
        for w, ok, r in verdicts:
            if not ok:
                kept[r] = kept.get(r, 0) + 1
            if not a.quiet:
                print("%s\t%s\t%s" % ("remove" if ok else "keep", r, w["path"]))
        registered = {norm(w["path"]) for w in wts}
        stray = [] if a.path else sorted(e.path for e in os.scandir(cfg["wt_parent"])
                                         if e.is_dir(follow_symlinks=False) and norm(e.path) not in registered)
        if a.apply:
            for w, r in removable:
                if not remove(repo, w, r):
                    code = 3
            git(repo.path, "worktree", "prune", ok=(0, 1, 128))
            print("%s: removed %d; kept %d" % (key, len(removable), sum(kept.values())))
        else:
            kb = sum(size_kb(w["path"]) for w, _ in removable)
            print("%s: removable %d (%.1f GiB); kept %d: %s" % (key, len(removable), kb / 1048576, sum(kept.values()),
                  ", ".join("%s %d" % kv for kv in sorted(kept.items(), key=lambda kv: -kv[1])) or "none"))
        if stray:
            print("%s: %d directories under %s are not registered worktrees; not touched" % (key, len(stray), cfg["wt_parent"]))
            if not a.quiet:
                for p in stray:
                    print("unregistered\t%s" % p)
    return code


if __name__ == "__main__":
    sys.exit(main())
