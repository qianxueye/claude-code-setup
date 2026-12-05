#!/usr/bin/python3
"""PreToolUse guard: refuse a second merge of the base into a branch that already carries an unlanded base merge."""
import json
import os
import shlex
import subprocess
import sys

ALLOW_VAR = "MAIN_MERGE_GUARD_ALLOW"
OPS = {";", "&&", "||", "|", "&", "(", ")", "|&"}
MERGE_OPTS_WITH_ARG = {"-m", "-F", "-s", "-X", "--into-name", "--file", "--strategy", "--strategy-option", "--message"}
PULL_OPTS_WITH_ARG = MERGE_OPTS_WITH_ARG | {"--depth", "--deepen", "--upload-pack", "--recurse-submodules"}
GIT_OPTS_WITH_ARG = {"-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def bases():
    raw = os.environ.get("MAIN_MERGE_GUARD_BASES", "")
    names = [b.strip() for b in raw.split(",") if b.strip()] or ["main", "master"]
    return {n.split("/", 1)[1] if n.startswith("origin/") else n for n in names}


def segments(command):
    """Yield token lists, one per simple command."""
    for line in command.split("\n"):
        lex = shlex.shlex(line, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        try:
            tokens = list(lex)
        except ValueError:
            continue
        cur = []
        for t in tokens:
            if t in OPS:
                if cur:
                    yield cur
                cur = []
            else:
                cur.append(t)
        if cur:
            yield cur


def split_env(tokens):
    env = {}
    i = 0
    while i < len(tokens) and "=" in tokens[i] and not tokens[i].startswith("-") and tokens[i].split("=", 1)[0].isidentifier():
        k, v = tokens[i].split("=", 1)
        env[k] = v
        i += 1
    return env, tokens[i:]


def parse_git(tokens):
    """Return (dir, subcommand, args) for a git command, else None."""
    if not tokens or os.path.basename(tokens[0]) != "git":
        return None
    i, cdir = 1, None
    while i < len(tokens) and tokens[i].startswith("-"):
        if tokens[i] == "-C" and i + 1 < len(tokens):
            cdir = tokens[i + 1]
            i += 2
        elif tokens[i] in GIT_OPTS_WITH_ARG:
            i += 2
        else:
            i += 1
    if i >= len(tokens):
        return None
    return cdir, tokens[i], tokens[i + 1:]


def positionals(args, with_arg):
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a in with_arg:
            skip = True
        elif a.startswith("-"):
            continue
        else:
            out.append(a)
    return out


def target_base(sub, args, names):
    """Return the base ref a merge or pull would bring in, else None."""
    if sub == "merge":
        for a in positionals(args, MERGE_OPTS_WITH_ARG):
            name = a.split("/", 1)[1] if a.startswith("origin/") else a
            if name in names:
                return a
    elif sub == "pull":
        pos = positionals(args, PULL_OPTS_WITH_ARG)
        if pos and pos[-1] in names and (len(pos) == 1 or (len(pos) == 2 and pos[0] == "origin")):
            return "origin/" + pos[-1]
    return None


def git_out(cwd, *args):
    p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=20)
    return p


def base_merge_sha(cwd, base):
    """Return the sha of a merge of base into HEAD within BASE..HEAD, else None."""
    p = git_out(cwd, "rev-list", "--merges", "--parents", "%s..HEAD" % base)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "rev-list failed")
    for line in p.stdout.splitlines():
        sha, *parents = line.split()
        for parent in parents[1:]:
            anc = git_out(cwd, "merge-base", "--is-ancestor", parent, base)
            if anc.returncode == 0:
                return sha
            if anc.returncode != 1:
                raise RuntimeError(anc.stderr.strip() or "merge-base failed")
    return None


def check(command, cwd):
    """Return a block message, or None to allow."""
    names = bases()
    cur = cwd
    for seg in segments(command):
        env, tokens = split_env(seg)
        if tokens and tokens[0] == "cd" and len(tokens) > 1:
            cur = os.path.normpath(os.path.join(cur, os.path.expanduser(tokens[1])))
            continue
        parsed = parse_git(tokens)
        if not parsed:
            continue
        cdir, sub, args = parsed
        base = target_base(sub, args, names)
        if not base:
            continue
        if env.get(ALLOW_VAR) == "1":
            return None
        repo = os.path.normpath(os.path.join(cur, os.path.expanduser(cdir))) if cdir else cur
        try:
            branch = git_out(repo, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
            if branch in names:
                continue
            sha = base_merge_sha(repo, base)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print("main-merge-guard: allowed, git check failed: %s" % exc, file=sys.stderr)
            continue
        if sha:
            return ("this branch already merged %s at %s without landing; merge the base only once, at the land "
                    "step just before the push. Land it, or fold it into the tree it conflicts with. To override "
                    "deliberately, prefix the command with %s=1." % (base, sha[:12], ALLOW_VAR))
    return None


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if data.get("tool_name", "Bash") != "Bash" or os.environ.get(ALLOW_VAR) == "1":
        return 0
    command = (data.get("tool_input") or {}).get("command") or ""
    if "merge" not in command and "pull" not in command:
        return 0
    msg = check(command, data.get("cwd") or os.getcwd())
    if msg:
        print(msg, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
