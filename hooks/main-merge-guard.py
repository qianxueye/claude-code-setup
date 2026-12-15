#!/usr/bin/python3
"""PreToolUse guard: refuse a second merge of the base into a branch that already carries an unlanded base merge.

The override needs MAIN_MERGE_GUARD_ALLOW=1 plus MAIN_MERGE_GUARD_RULING=<id> of a current ruling that names the branch or its open PR;
a standing ruling also needs MAIN_MERGE_GUARD_EVIDENCE=<task id> of an evidence record that names the branch or PR and cites the ruling.
"""
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time

ALLOW_VAR = "MAIN_MERGE_GUARD_ALLOW"
RULING_VAR = "MAIN_MERGE_GUARD_RULING"
EVIDENCE_VAR = "MAIN_MERGE_GUARD_EVIDENCE"
# plain configuration: records actors of the coordinator, as fnmatch patterns
EVIDENCE_ACTORS = ("coordinator", "coordinator session *")
RECORDS = os.path.expanduser("~/.claude/tools/records.py")
RULING_STATUSES = ("current", "decided")  # plain configuration: statuses of a ruling in force
RULING_REJECT_DECISIONS = ("退回", "rejected")  # plain configuration: Owner decisions that void a ruling
HOOK_BUDGET_S = 18.0  # plain configuration: stays under the hook's 20 s timeout in settings.json, so a check is never cut off
GH_TIMEOUT_S = 8.0  # plain configuration: longest wait for the open-PR lookup inside the budget
DEADLINE = [time.monotonic() + HOOK_BUDGET_S]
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


# plain configuration: commands that run git subcommands, including the signing wrapper
GIT_COMMANDS = ("git", "git-signed")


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
    if not tokens or os.path.basename(tokens[0]) not in GIT_COMMANDS:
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
    p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=remaining(20))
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


def remaining(cap=None):
    """Seconds left before the shared deadline, at most cap; a spent budget makes the next call time out at once."""
    left = max(0.01, DEADLINE[0] - time.monotonic())
    return min(left, cap) if cap else left


def open_pr_numbers(repo, branch):
    """Numbers of open PRs whose head ref is branch; empty when gh fails."""
    try:
        p = subprocess.run(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number"],
                           cwd=repo, capture_output=True, text=True, timeout=remaining(GH_TIMEOUT_S))
        return [int(x["number"]) for x in json.loads(p.stdout)] if p.returncode == 0 else []
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return []


def records_json(cmd, rid):
    """Parsed output of records.py <cmd> rid, else None."""
    try:
        p = subprocess.run(["/usr/bin/python3", RECORDS, cmd, rid], capture_output=True, text=True, timeout=remaining(),
                           env=dict(os.environ, RECORDS_ACTOR=os.environ.get("RECORDS_ACTOR") or "main-merge-guard"))
        return json.loads(p.stdout) if p.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def get_record(rid):
    """The record rid as records.py prints it, else None."""
    rec = records_json("get", rid)
    return rec if isinstance(rec, dict) else None


def names_branch(text, branch, prs):
    """True when text names branch, or #n of one of its open PRs, as a whole word."""
    return bool(re.search(r"(?<![\w./-])%s(?![\w/-]|\.\w)" % re.escape(branch), text)
                or any(re.search(r"#%d(?!\d)" % n, text) for n in prs))


def ruling_gap(rid, evidence, repo, branch):
    """Why rid (with the evidence record for a standing ruling) does not grant this branch a second base merge; empty when it does."""
    if not rid:
        return "%s=<ruling id> is not set" % RULING_VAR
    if not re.fullmatch(r"rul-[A-Za-z0-9._-]+", rid):
        return "%s=%s is not a ruling id (rul-...)" % (RULING_VAR, rid)
    if not branch:
        return "HEAD is detached, so no ruling can name its branch"
    rec = get_record(rid)
    if rec is None:
        return "record %s does not exist or the records store cannot be read" % rid
    if rec.get("kind") != "ruling" or rec.get("status") not in RULING_STATUSES:
        return "record %s is not a ruling with status %s" % (rid, " or ".join(RULING_STATUSES))
    if rec.get("decision") in RULING_REJECT_DECISIONS:
        return "ruling %s carries the decision %s" % (rid, rec.get("decision"))
    data = rec.get("data") or {}
    prs = open_pr_numbers(repo, branch)
    target = "branch %s or %s" % (branch, " or ".join("#%d" % n for n in prs) or "an open PR of it")
    if names_branch("\n".join(str(data.get(k) or "") for k in ("title", "body", "quote")), branch, prs):
        return ""
    if not evidence:
        return ("ruling %s does not name %s; under a standing ruling pass %s=<task id> of the coordinator's evidence record "
                "that names it and cites %s" % (rid, target, EVIDENCE_VAR, rid))
    ev = get_record(evidence) if re.fullmatch(r"task-[A-Za-z0-9._-]+", evidence) else None
    if ev is None or ev.get("kind") != "task":
        return "%s=%s is not a task record in the store; pass the coordinator's evidence record (task-...)" % (EVIDENCE_VAR, evidence)
    hist = records_json("history", evidence)
    if not isinstance(hist, list) or not hist:
        return "the change history of evidence %s cannot be read" % evidence
    actors = [str(e.get("actor")) if isinstance(e, dict) else repr(e) for e in hist]
    others = sorted({a for a in actors if not any(fnmatch.fnmatchcase(a, p) for p in EVIDENCE_ACTORS)})
    if others:
        return "evidence %s was changed by %s; only the coordinator writes merge evidence" % (evidence, ", ".join(others))
    text = "\n".join(str((ev.get("data") or {}).get(k) or "") for k in ("title", "body"))
    if not names_branch(text, branch, prs):
        return "evidence %s does not name %s; pass the evidence record written for this branch" % (evidence, target)
    if not re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(rid), text):
        return "evidence %s does not cite ruling %s; pass the evidence record written under that ruling" % (evidence, rid)
    return ""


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
            if env.get(ALLOW_VAR) == "1" or os.environ.get(ALLOW_VAR) == "1":
                gap = ruling_gap(env.get(RULING_VAR) or os.environ.get(RULING_VAR, ""),
                                 env.get(EVIDENCE_VAR) or os.environ.get(EVIDENCE_VAR, ""), repo, branch)
                if not gap:
                    continue
                return "%s=1 refused for a second merge of %s at %s: %s" % (ALLOW_VAR, base, sha[:12], gap)
            return ("this branch already merged %s at %s without landing; merge the base only once, at the land "
                    "step just before the push. Land it, or fold it into the tree it conflicts with. To override "
                    "under an Owner ruling that names this branch or its PR, prefix the command with %s=1 %s=<ruling id>; under a "
                    "standing ruling add %s=<task id> of the coordinator's evidence record." % (base, sha[:12], ALLOW_VAR, RULING_VAR, EVIDENCE_VAR))
    return None


def main():
    DEADLINE[0] = time.monotonic() + HOOK_BUDGET_S
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if data.get("tool_name", "Bash") != "Bash":
        return 0
    command = (data.get("tool_input") or {}).get("command") or ""
    if "merge" not in command and "pull" not in command:
        return 0
    try:
        msg = check(command, data.get("cwd") or os.getcwd())
    except Exception as exc:  # noqa: BLE001 - an unexpected error must block, not let the merge through
        msg = "main-merge-guard: refused, the check failed: %r" % exc
    if msg:
        print(msg, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
