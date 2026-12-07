#!/usr/bin/python3
"""Find the real merge conflicts among a set of branches against a base."""
import argparse
import fnmatch
import itertools
import json
import os
import subprocess
import sys


class GitError(Exception):
    pass


def git(repo, *args, ok=(0,)):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if p.returncode not in ok:
        raise GitError("git %s: %s" % (" ".join(args), p.stderr.strip() or p.returncode))
    return p


def ref_exists(repo, ref):
    return subprocess.run(["git", "-C", repo, "rev-parse", "-q", "--verify", ref + "^{commit}"],
                          capture_output=True).returncode == 0


def pick_base(repo, base):
    if base:
        return base
    for cand in ("origin/main", "origin/master"):
        if ref_exists(repo, cand):
            return cand
    raise GitError("no base: origin/main and origin/master not found; pass --base")


def excluded(path, patterns):
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(os.path.basename(path), p) for p in patterns)


def changed_files(repo, base, ref, patterns):
    out = git(repo, "diff", "--name-only", "%s...%s" % (base, ref)).stdout
    return sorted(f for f in out.splitlines() if f and not excluded(f, patterns))


def conflicted_files(repo, a, b, patterns):
    p = git(repo, "merge-tree", "--write-tree", "--name-only", a, b, ok=(0, 1))
    if p.returncode == 0:
        return []
    files = []
    for line in p.stdout.splitlines()[1:]:
        if not line:
            break
        files.append(line)
    return sorted(f for f in set(files) if not excluded(f, patterns))


def clusters_of(names, conflicts):
    parent = {n: n for n in names}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in conflicts:
        parent[find(a)] = find(b)
    groups = {}
    for n in names:
        groups.setdefault(find(n), []).append(n)
    return sorted(sorted(g) for g in groups.values() if len(g) > 1)


def open_pr_refs(repo):
    p = subprocess.run(["gh", "pr", "list", "--state", "open", "--limit", "200", "--json", "number,headRefName"],
                       cwd=repo, capture_output=True, text=True)
    if p.returncode != 0:
        raise GitError("gh pr list: %s" % (p.stderr.strip() or p.returncode))
    return [("pr-%d" % x["number"], "origin/" + x["headRefName"]) for x in json.loads(p.stdout)]


def local_ahead_refs(repo, base, glob):
    out = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.split()
    refs = []
    for name in out:
        if glob and not fnmatch.fnmatch(name, glob):
            continue
        if git(repo, "rev-list", "--count", "%s..%s" % (base, name)).stdout.strip() != "0":
            refs.append((name, name))
    return refs


def load_config_excludes(repo):
    path = os.path.join(repo, ".conflict-matrix.json")
    if not os.path.isfile(path):
        return []
    with open(path) as fh:
        return list(json.load(fh).get("exclude", []))


def analyse(repo, base, refs, patterns):
    result = {"base": base, "refs": {}, "unreadable": {}, "pairs": [], "clusters": []}
    files = {}
    for name, ref in refs:
        try:
            files[name] = changed_files(repo, base, ref, patterns)
            result["refs"][name] = {"ref": ref, "files": files[name]}
        except GitError as exc:
            result["unreadable"][name] = str(exc)
    conflicts = []
    for a, b in itertools.combinations(sorted(files), 2):
        shared = sorted(set(files[a]) & set(files[b]))
        if not shared:
            continue
        pair = {"a": a, "b": b, "shared": shared, "conflict": False, "conflict_files": []}
        try:
            cf = conflicted_files(repo, result["refs"][a]["ref"], result["refs"][b]["ref"], patterns)
            pair["conflict_files"] = cf
            pair["conflict"] = bool(cf)
        except GitError as exc:
            pair["error"] = str(exc)
        if pair["conflict"]:
            conflicts.append((a, b))
        result["pairs"].append(pair)
    result["clusters"] = clusters_of(sorted(files), conflicts)
    return result


def render(result):
    lines = []
    for p in result["pairs"]:
        if p["conflict"]:
            lines.append("CONFLICT  %s x %s: %s" % (p["a"], p["b"], ", ".join(p["conflict_files"])))
    for p in result["pairs"]:
        if not p["conflict"]:
            note = "  (merge-tree failed: %s)" % p["error"] if p.get("error") else ""
            lines.append("overlap   %s x %s: %d shared file(s)%s" % (p["a"], p["b"], len(p["shared"]), note))
    for name, why in sorted(result["unreadable"].items()):
        lines.append("unreadable %s: %s" % (name, why))
    if not result["pairs"]:
        lines.append("no overlapping files between any pair")
    cl = "; ".join("{%s}" % ", ".join(c) for c in result["clusters"]) or "none"
    lines.append("clusters: %s" % cl)
    lines.append("legend: conflict clusters share one tree/PR; overlap-only pairs can run in parallel")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--base")
    ap.add_argument("--ref", action="append", default=[], metavar="NAME=REF")
    ap.add_argument("--open-prs", action="store_true")
    ap.add_argument("--local-ahead", action="store_true")
    ap.add_argument("--branch-glob")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB")
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    repo = os.path.abspath(args.repo)
    try:
        git(repo, "rev-parse", "--git-dir")
        if args.fetch:
            git(repo, "fetch", "-q", "origin")
        base = pick_base(repo, args.base)
        if not ref_exists(repo, base):
            raise GitError("base %s not found" % base)
        refs = []
        for item in args.ref:
            if "=" not in item:
                raise GitError("--ref expects NAME=REF, got %r" % item)
            refs.append(tuple(item.split("=", 1)))
        if args.open_prs:
            refs += open_pr_refs(repo)
        if args.local_ahead:
            refs += local_ahead_refs(repo, base, args.branch_glob)
        patterns = load_config_excludes(repo) + args.exclude
        seen, uniq = set(), []
        for name, ref in refs:
            if name not in seen:
                seen.add(name)
                uniq.append((name, ref))
        result = analyse(repo, base, uniq, patterns)
    except (GitError, ValueError, OSError) as exc:
        print("conflict-matrix: %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2) if args.json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
