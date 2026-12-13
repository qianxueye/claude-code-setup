#!/usr/bin/python3
"""Report when the always-loaded instruction set exceeds its character budget; silent otherwise."""
import json
import os
import re
import sys

# Plain configuration: characters of the always-loaded set (user CLAUDE.md, its imports, project CLAUDE.md, MEMORY.md).
BUDGET = int(os.environ.get("INSTRUCTIONS_BUDGET_CHARS", "48000"))
HOME = os.path.expanduser("~")


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def with_imports(path, seen):
    real = os.path.realpath(path)
    if real in seen:
        return []
    seen.add(real)
    text = read(path)
    out = [(real, len(text))] if text else []
    for m in re.finditer(r"(?m)^@(\S+)", text):
        rel = os.path.expanduser(m.group(1))
        for base in dict.fromkeys((os.path.dirname(os.path.abspath(path)), os.path.dirname(real))):
            cand = os.path.join(base, rel)
            if os.path.exists(cand):
                out += with_imports(cand, seen)
    return out


def project_files(cwd):
    files, d = [], cwd
    while d and d != os.path.dirname(d):
        p = os.path.join(d, "CLAUDE.md")
        if os.path.isfile(p) and os.path.realpath(p) != os.path.realpath(os.path.join(HOME, ".claude", "CLAUDE.md")):
            files.append(p)
        d = os.path.dirname(d)
    return files


def main():
    try:
        cwd = json.load(sys.stdin).get("cwd") or os.getcwd()
    except ValueError:
        cwd = os.getcwd()
    seen = set()
    parts = with_imports(os.path.join(HOME, ".claude", "CLAUDE.md"), seen)
    for p in project_files(cwd):
        parts += with_imports(p, seen)
    mem = os.path.join(HOME, ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd), "memory", "MEMORY.md")
    parts += [(mem, len(read(mem)))] if read(mem) else []
    total = sum(n for _, n in parts)
    if total > BUDGET:
        top = ", ".join("%s %d" % (os.path.basename(p), n) for p, n in sorted(parts, key=lambda x: -x[1])[:4])
        print("Instruction budget exceeded: %d chars always loaded, budget %d (plain configuration, tools/instructions-budget.py); largest: %s"
              % (total, BUDGET, top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
