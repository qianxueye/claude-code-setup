#!/usr/bin/python3
"""PreToolUse guard for gh text commands: refuse `-f body=@file`, PR or issue text with no Chinese, and direct PR creation in the repositories listed in the config.

Chinese rule; only repositories outside the user's accounts (your-account, your-org) are not checked.
"""
import json
import os
import re
import subprocess
import sys

RAW_BODY_FILE = re.compile(r"""(?:^|[\s;&|(])(?:-f|--raw-field)(?:\s+|=)['"]?body=@""")
GH_TEXT_COMMAND = re.compile(r"""(?:^|[\s;&|(])gh\s+(?:pr|issue)\s+(?:create|edit|comment|review|close|reopen)\b""")
GH_API = re.compile(r"""(?:^|[\s;&|(])gh\s+api\b""")
TEXT_FLAG = re.compile(r"""(?:^|\s)(?:--title|--body|--body-file|--comment|-t|-b)(?:\s|=)""")
API_BODY = re.compile(r"""(?:-f|-F|--raw-field|--field)(?:\s+|=)['"]?(?:body|title)=""")
GRAPHQL_BODY = re.compile(r"""mutation[\s\S]*\bbody\s*:""")
FOREIGN_REPO = re.compile(r"""(?:--repo(?:\s+|=)|-R\s+|repos/)['"]?(?!(?i:your-account|your-org)/)[\w.-]+/""")
CHINESE = re.compile(r"[㐀-鿿]")
PR_CREATE = re.compile(r"""(?:^|[\s;&|(])gh\s+pr\s+(?:(?:-R|--repo)(?:\s+|=)?\S+\s+)?(?:create|new)\b""")
REPO_FLAG = re.compile(r"""(?:--repo(?:\s+|=)|-R\s*)['"]?([\w.-]+/[\w.-]+)""")
API_PULLS = re.compile(r"""(?:^|[\s'"])/?repos/([^\s'"/]+/[^\s'"/]+)/pulls(?=[\s'"?]|$)""")
API_METHOD = re.compile(r"""(?:-X|--method)(?:\s+|=)['"]?(\w+)""", re.I)
API_WRITE = re.compile(r"""(?:^|\s)(?:-f|-F|--field|--raw-field|--input)""")
CD_TARGET = re.compile(r"""(?:^|[\s;&|(])cd\s+("[^"]+"|'[^']+'|\S+)""")
CONFIG = os.environ.get("PR_OPENING_CONFIG") or os.path.expanduser("~/.claude/hooks/block-gh-body-path.json")


def pr_open_config():
    """Return (gated repo slugs, ruling id) from the config file; no file gates nothing."""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return [], ""
    return [r.lower() for r in data.get("pr_open_repos", [])], data.get("pr_open_ruling", "")


def needs_chinese(cmd: str) -> bool:
    if FOREIGN_REPO.search(cmd):
        return False
    if GH_TEXT_COMMAND.search(cmd) and TEXT_FLAG.search(cmd):
        return True
    return bool(GH_API.search(cmd) and (API_BODY.search(cmd) or GRAPHQL_BODY.search(cmd)))


def creates_pr(cmd: str) -> bool:
    """True for `gh pr create` and for a `gh api` call that writes to a repository's /pulls endpoint."""
    if PR_CREATE.search(cmd):
        return True
    if not (GH_API.search(cmd) and API_PULLS.search(cmd)):
        return False
    method = API_METHOD.search(cmd)
    return method.group(1).upper() == "POST" if method else bool(API_WRITE.search(cmd))


def in_gated_clone(dirs, slugs) -> bool:
    for d in dirs:
        url = subprocess.run(["git", "-C", d, "remote", "get-url", "origin"], capture_output=True, text=True).stdout.lower()
        if any(s in url for s in slugs):
            return True
    return False


def pr_create_verdict(cmd: str, cwd: str = ""):
    """Return a refusal text for a direct PR creation aimed at a gated repository, else None."""
    slugs, ruling = pr_open_config()
    if not creates_pr(cmd) or not slugs:
        return None
    where = cwd or os.getcwd()
    dirs = [where] + [os.path.join(where, os.path.expanduser(d.strip("\"'"))) for d in CD_TARGET.findall(cmd)]
    if PR_CREATE.search(cmd):
        gated = any(n.lower() in slugs for n in REPO_FLAG.findall(cmd)) or in_gated_clone(dirs, slugs)
    else:
        named = [m.lower() for m in API_PULLS.findall(cmd)]
        gated = any(n in slugs for n in named) or (any("{" in n for n in named) and in_gated_clone(dirs, slugs))
    if not gated:
        return None
    return "Open PRs only with collect-to-pr.py --new (%s)" % ruling


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if data.get("tool_name") != "Bash":
        return
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if "gh" not in cmd:
        return
    if RAW_BODY_FILE.search(cmd):
        print("已拒绝：`-f body=@文件` 会把路径字符串当正文发出。请改用大写 `-F body=@-`（正文走标准输入），"
              "或用 `--body-file -` 从标准输入读正文，或 `--body \"$(cat <<'EOF' … EOF)\"`；不要为此先写文件。", file=sys.stderr)
        sys.exit(2)
    if needs_chinese(cmd) and not CHINESE.search(cmd):
        print("已拒绝：PR 和 issue 的标题、正文、评论与审查回复须用中文（）。"
              "代码、标识符、路径、命令、记录编号、引文、署名行和 `Closes #N`/`Refs #N` 等关联关键词保持原样；"
              "正文请经标准输入写在本条命令里。", file=sys.stderr)
        sys.exit(2)
    refusal = pr_create_verdict(cmd, data.get("cwd") or "")
    if refusal:
        print(refusal, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
