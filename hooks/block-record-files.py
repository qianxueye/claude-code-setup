#!/usr/bin/python3
"""Refuse prose files (any common text extension) under briefs, temp and memory roots, including Bash write targets."""
import json
import os
import re
import shlex
import sys

HOME = os.path.expanduser("~")
ROOTS = sorted({
    os.path.join(HOME, "briefs"),
    os.path.realpath(os.path.join(HOME, "briefs")),
    "/private/tmp",
    "/tmp",
    os.path.realpath("/tmp"),
    os.path.join(HOME, ".claude", "projects"),
    os.path.realpath(os.path.join(HOME, ".claude", "projects")),
})
EXTS = (".md", ".markdown", ".txt", ".text", ".rst", ".adoc")
REPOS = os.path.join(HOME, ".claude", "tools", "local-agents-run.repos.json")


def preamble_paths():
    """The one allowed file per codex-local repo home: <home>/preamble.txt, read as executor configuration."""
    try:
        with open(REPOS, encoding="utf-8") as f:
            homes = [r.get("home") for r in json.load(f).values() if isinstance(r, dict)]
    except (OSError, ValueError, AttributeError):
        return set()
    return {os.path.join(os.path.realpath(h), "preamble.txt") for h in (os.path.expanduser(x) for x in homes if isinstance(x, str)) if os.path.isabs(h)}


TRASH = os.path.realpath(os.path.join(HOME, ".Trash"))
REASON = (
    "Record-like text (reports, surveys, briefs, plans, gate output, notes) goes into the records store, "
    "never into a file of any extension. A subagent returns its report in its final message. Text that must "
    "persist goes in via `/usr/bin/python3 ~/.claude/tools/records.py task-add --id task-<repo>-<topic> "
    "--repo <repo> --body-file -` with the text on stdin, or `records.py add|update` for rulings, copy, "
    "deferred items and acceptance. Command output that must be kept goes to a `.log` or `.json` file. "
    "Do not retry with another extension."
)
HEREDOC = re.compile(r"(<<-?\s*(['\"]?)([A-Za-z_]\w*)\2)([^\n]*)\n.*?(?:\n[ \t]*\3[ \t]*(?=\n|$)|$)", re.S)
PY_OPEN = re.compile(r"""\bopen\(\s*(['"])(.+?)\1\s*,\s*(?:mode\s*=\s*)?['"][wax][bt+]*['"]""")
PY_WRITE = re.compile(r"""\bPath\(\s*(['"])(.+?)\1\s*\)\s*\.write_(?:text|bytes)\(""")
SEP = re.compile(r";|&&|\|\||\||&|\n")
REDIR = re.compile(r"^\d*&?>{1,2}(.*)$")


def prose(path: str) -> bool:
    return path.lower().endswith(EXTS)


def in_root(p: str) -> bool:
    return any(p == r or p.startswith(r + "/") for r in ROOTS)


def prefix_unsafe(prefix: str) -> bool:
    p = os.path.normpath(prefix) + ("/" if prefix.endswith("/") else "")
    return in_root(p.rstrip("/") or "/") or any(r.startswith(p) for r in ROOTS)


def hits(raw: str, base) -> bool:
    if not raw or not prose(raw):
        return False
    raw = raw.replace("${HOME}", HOME).replace("$HOME", HOME)
    if raw == "~" or raw.startswith("~/"):
        raw = HOME + raw[1:]
    dyn = re.search(r"\$|`", raw)
    if dyn:
        prefix = raw[: dyn.start()]
        if not prefix.startswith("/"):
            if not prefix or base is None:
                return True
            prefix = os.path.join(base, prefix)
        return prefix_unsafe(prefix)
    if not raw.startswith("/"):
        if base is None:
            return True
        raw = os.path.join(base, raw)
    full = os.path.realpath(raw)
    if full == TRASH or full.startswith(TRASH + "/"):
        return False
    if full in preamble_paths():
        return False
    return in_root(full)


def split_quoted(cmd: str):
    out, cur, q = [], [], ""
    i = 0
    while i < len(cmd):
        c = cmd[i]
        if q:
            if c == "\\" and q == '"' and i + 1 < len(cmd):
                cur.append(cmd[i:i + 2])
                i += 2
                continue
            if c == q:
                q = ""
        elif c in "'\"":
            q = c
        elif c == "\\" and i + 1 < len(cmd):
            cur.append(cmd[i:i + 2])
            i += 2
            continue
        elif SEP.match(cmd, i):
            out.append("".join(cur))
            cur = []
            i += len(SEP.match(cmd, i).group(0))
            continue
        cur.append(c)
        i += 1
    out.append("".join(cur))
    return out


def tokens(seg: str):
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def cd_target(args, base):
    args = [a for a in args if a != "--"]
    if not args:
        return HOME
    d = args[0].replace("${HOME}", HOME).replace("$HOME", HOME)
    if d == "~" or d.startswith("~/"):
        d = HOME + d[1:]
    if "$" in d or "`" in d or d == "-":
        return None
    if d.startswith("/"):
        return os.path.normpath(d)
    return None if base is None else os.path.normpath(os.path.join(base, d))


def seg_targets(seg: str, base, depth: int):
    """Return (targets, new_base) for one simple command segment."""
    toks = tokens(seg)
    out = []
    i = 0
    while i < len(toks):
        m = REDIR.match(toks[i])
        if m:
            tgt = m.group(1)
            if not tgt and i + 1 < len(toks):
                tgt = toks[i + 1]
                i += 1
            out.append(tgt)
        i += 1
    words = [t for t in toks if not REDIR.match(t)]
    while words and (re.match(r"^\w+=", words[0]) or words[0] in ("sudo", "command", "env")):
        words.pop(0)
    if not words:
        return out, base
    cmd, args = os.path.basename(words[0]), words[1:]
    if cmd in ("cd", "pushd"):
        return out, cd_target(args, base)
    if cmd == "tee":
        out += [a for a in args if not a.startswith("-")]
    elif cmd in ("cp", "mv", "install"):
        out += copy_dests(args, base)
    elif cmd in ("sh", "bash", "zsh") and depth < 3 and "-c" in args:
        k = args.index("-c")
        if k + 1 < len(args):
            inner, base = scan(args[k + 1], base, depth + 1)
            return out + [raw for raw, _ in inner], base
    return out, base


def copy_dests(args, base):
    plain, dest = [], None
    skip = False
    for j, a in enumerate(args):
        if skip:
            skip = False
        elif a == "-t" and j + 1 < len(args):
            dest = args[j + 1]
            skip = True
        elif a.startswith("--target-directory="):
            dest = a.split("=", 1)[1]
        elif a.startswith("-"):
            continue
        else:
            plain.append(a)
    if dest is not None:
        return [os.path.join(dest, os.path.basename(s)) for s in plain]
    if len(plain) < 2:
        return []
    dest, srcs = plain[-1], plain[:-1]
    d = os.path.expanduser(dest)
    if base and not d.startswith("/"):
        d = os.path.join(base, d)
    if dest.endswith("/") or os.path.isdir(d):
        return [os.path.join(dest, os.path.basename(s)) for s in srcs]
    return [dest]


def scan(cmd: str, base, depth: int = 0):
    """Return (resolved targets as (raw, base) pairs, base after the command)."""
    shell_text = HEREDOC.sub(lambda m: m.group(1) + m.group(4), cmd)
    pairs = []
    for seg in split_quoted(shell_text):
        t, nb = seg_targets(seg, base, depth)
        pairs += [(x, base) for x in t]
        base = nb
    if re.search(r"python", cmd):
        for rx in (PY_OPEN, PY_WRITE):
            pairs += [(m.group(2), base) for m in rx.finditer(cmd)]
    return pairs, base


def main() -> int:
    try:
        event = json.load(sys.stdin)
        tool = event.get("tool_name", "")
        data = event.get("tool_input") or {}
        hit = None
        if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            p = data.get("file_path") or data.get("notebook_path") or ""
            if p and hits(os.path.expanduser(p), None):
                hit = p
        elif tool == "Bash":
            base = os.path.realpath(event.get("cwd") or os.getcwd())
            pairs, _ = scan(data.get("command") or "", base, 0)
            hit = next((raw for raw, b in pairs if hits(raw, b)), None)
    except Exception:
        return 0
    if not hit:
        return 0
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"{REASON} Refused path: {hit}",
    }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
