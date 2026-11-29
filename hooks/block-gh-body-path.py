#!/usr/bin/python3
"""PreToolUse guard for gh text commands: refuse `-f body=@file`, and PR or issue text with no Chinese.

Chinese rule: rul-ruling-2026-11-14-pr-issue-text-chinese; only repositories outside the Owner's accounts (OWNER, OTHER_ORG) are not checked.
"""
import json
import re
import sys

RAW_BODY_FILE = re.compile(r"""(?:^|[\s;&|(])(?:-f|--raw-field)(?:\s+|=)['"]?body=@""")
GH_TEXT_COMMAND = re.compile(r"""(?:^|[\s;&|(])gh\s+(?:pr|issue)\s+(?:create|edit|comment|review|close|reopen)\b""")
GH_API = re.compile(r"""(?:^|[\s;&|(])gh\s+api\b""")
TEXT_FLAG = re.compile(r"""(?:^|\s)(?:--title|--body|--body-file|--comment|-t|-b)(?:\s|=)""")
API_BODY = re.compile(r"""(?:-f|-F|--raw-field|--field)(?:\s+|=)['"]?(?:body|title)=""")
GRAPHQL_BODY = re.compile(r"""mutation[\s\S]*\bbody\s*:""")
FOREIGN_REPO = re.compile(r"""(?:--repo(?:\s+|=)|-R\s+|repos/)['"]?(?!(?i:OWNER|other_org)/)[\w.-]+/""")
CHINESE = re.compile(r"[㐀-鿿]")


def needs_chinese(cmd: str) -> bool:
    if FOREIGN_REPO.search(cmd):
        return False
    if GH_TEXT_COMMAND.search(cmd) and TEXT_FLAG.search(cmd):
        return True
    return bool(GH_API.search(cmd) and (API_BODY.search(cmd) or GRAPHQL_BODY.search(cmd)))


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
        print("已拒绝：PR 和 issue 的标题、正文、评论与审查回复须用中文（rul-ruling-2026-11-14-pr-issue-text-chinese）。"
              "代码、标识符、路径、命令、记录编号、引文、署名行和 `Closes #N`/`Refs #N` 等关联关键词保持原样；"
              "正文请经标准输入写在本条命令里。", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
