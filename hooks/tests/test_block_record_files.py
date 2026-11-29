#!/usr/bin/python3
"""Pipe events into block-record-files.py and assert deny or allow."""
import json
import os
import subprocess
import sys

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "block-record-files.py")
SP = "/private/tmp/claude-501/x/scratchpad"
REPO = "/Volumes/WORK/GitHub/project-a"
HOME = os.path.expanduser("~")


def run(stdin: str):
    p = subprocess.run([sys.executable, HOOK], input=stdin, capture_output=True, text=True, timeout=10)
    return p.returncode, p.stdout


def bash(cmd, cwd=SP):
    return {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": cmd}}


def tool(name, path):
    return {"tool_name": name, "cwd": SP, "tool_input": {"file_path": path}}


DENY = [
    ("Write tmp md", tool("Write", SP + "/a.md")),
    ("Write tmp txt", tool("Write", SP + "/a.txt")),
    ("cat > $S txt heredoc", bash("cat > $S/acc-survey-B.txt <<'EOF'\nbody\nEOF")),
    ("cd scratch && cat > md", bash("cd " + SP + " && cat > notes.md")),
    ("tee $S md", bash('echo hi | tee "$S/r.md"')),
    ("python open w", bash("python3 -c \"open('/tmp/r.txt','w').write('x')\"")),
    ("append ~/briefs txt", bash("echo hi >> ~/briefs/x.txt")),
    ("Write briefs md", tool("Write", HOME + "/briefs/foo/bar.md")),
    ("cp into tmp", bash("cp a.log /tmp/copy.rst")),
    ("mv into dir", bash("mv notes.md /tmp/")),
    ("relative with cwd in tmp", bash("echo x > plan.md")),
    ("python heredoc write_text", bash("python3 - <<'EOF'\nfrom pathlib import Path\nPath('/tmp/z.md').write_text('x')\nEOF")),
    ("bash -c nested", bash("bash -c 'cat > /tmp/q.txt'")),
    ("projects memory", tool("Write", HOME + "/.claude/projects/p/memory/m.md")),
]
ALLOW = [
    ("Write html", tool("Write", SP + "/page.html")),
    ("Write log", tool("Write", SP + "/run.log")),
    ("Write json", tool("Write", SP + "/data.json")),
    ("node-check to log", bash("node-check.py --pr 2b > $S/pr2b-s2-x.log")),
    ("rm txt", bash("rm $S/a.txt")),
    ("ls md glob", bash("ls $S/*.md")),
    ("cat txt", bash("cat $S/a.txt")),
    ("Edit repo wiki", tool("Edit", REPO + "/docs/wiki/ai.md")),
    ("cd repo && cat > wiki md", bash('cd "' + REPO + '" && cat > docs/wiki/x.md <<\'EOF\'\n> quoted > y.md\nEOF')),
    ("Edit agent md", tool("Edit", HOME + "/.claude/agents/sonnet-worker.md")),
    ("Edit CLAUDE.md", tool("Edit", HOME + "/.claude/CLAUDE.md")),
    ("gh body-file stdin", bash("gh pr comment 1 --body-file -")),
    ("literal prefix outside roots", bash("cat > /Volumes/x/$REPO/a.md", cwd=REPO)),
    ("stderr redirect", bash("make 2>&1 | tee build.log", cwd=REPO)),
    ("Trash md", tool("Write", HOME + "/.Trash/old.md")),
]


def main() -> int:
    fails = 0
    total = 0
    for want, cases in (("deny", DENY), ("allow", ALLOW)):
        for name, ev in cases:
            total += 1
            rc, out = run(json.dumps(ev))
            got = "deny" if '"permissionDecision": "deny"' in out else "allow"
            ok = rc == 0 and got == want and (want == "deny" or out == "")
            fails += not ok
            print(("PASS" if ok else "FAIL") + f" [{want}] {name}" + ("" if ok else f" -> got {got}, rc={rc}, out={out!r}"))
    total += 1
    rc, out = run("not json {")
    ok = rc == 0 and out == ""
    fails += not ok
    print(("PASS" if ok else "FAIL") + " [malformed] non-JSON stdin exits 0 silently")
    print(f"{total - fails} passed, {fails} failed of {total}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
