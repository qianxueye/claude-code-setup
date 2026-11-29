#!/usr/bin/env python3
"""PostToolUse hook: feed back a block reason when the main-session narration that preceded this tool call is mostly English.
PreToolUse cannot see it: the transcript flushes the current assistant message only after tool execution starts."""
import hashlib
import json
import os
import re
import sys
import time

MIN_LATIN = 80
TAIL_BYTES = 4 * 1024 * 1024
LOG = os.path.expanduser("~/.claude/hooks/chinese-narration-guard.log")
STATE = os.path.expanduser("~/.claude/hooks/chinese-narration-guard.state")


def prose(text):
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`[^`]*`", " ", text)
    text = re.sub(r"https?://\S+|file://\S+", " ", text)
    text = re.sub(r"(?:~|\.{0,2})/[\w./\-‘’]+", " ", text)
    text = re.sub(r"#\d+|\b[0-9a-f]{7,40}\b", " ", text)
    return text


def tail_lines(path):
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        start = max(0, fh.tell() - TAIL_BYTES)
        fh.seek(start)
        raw = fh.read()
    if start and b"\n" in raw:
        raw = raw.split(b"\n", 1)[1]
    return raw.decode("utf-8", errors="replace").splitlines()


def narration(path, tool_use_id):
    """Assistant text written after the previous user/tool_result entry and before this tool_use.
    Text and tool_use blocks of one reply are stored as separate entries, often under different message ids."""
    texts, found = [], False
    for line in reversed(tail_lines(path)):
        if '"type":"assistant"' not in line and '"type":"user"' not in line and '"type": "assistant"' not in line and '"type": "user"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e.get("type")
        if kind not in ("assistant", "user"):
            continue
        blocks = [b for b in ((e.get("message") or {}).get("content") or []) if isinstance(b, dict)]
        if not found:
            if kind == "assistant" and any(b.get("type") == "tool_use" and b.get("id") == tool_use_id for b in blocks):
                found = True
            continue
        if kind == "user":
            break
        texts.extend(b.get("text") or "" for b in blocks if b.get("type") == "text")
    return "\n".join(reversed(texts))


def main():
    data = json.load(sys.stdin)
    path, tool_use_id = data.get("transcript_path"), data.get("tool_use_id")
    if not path or not tool_use_id or data.get("agent_id") or data.get("agent_type") or "/subagents/" in path:
        return
    try:
        text = narration(path, tool_use_id)
        message_id = hashlib.sha1(text.strip().encode("utf-8")).hexdigest()[:12]
    except OSError:
        return
    body = prose(text)
    cjk = len(re.findall(r"[一-鿿]", body))
    latin = len(re.findall(r"[A-Za-z]", body))
    blocked = latin >= MIN_LATIN and cjk * 3 < latin
    if text.strip():
        try:
            with open(LOG, "a") as fh:
                fh.write("%s tool=%s msg=%s cjk=%d latin=%d blocked=%s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), data.get("tool_name"), (message_id or "")[-6:], cjk, latin, blocked))
        except OSError:
            pass
    if not blocked:
        return
    try:
        with open(STATE) as fh:
            if fh.read().strip() == (message_id or ""):
                return
    except OSError:
        pass
    try:
        with open(STATE, "w") as fh:
            fh.write(message_id or "")
    except OSError:
        pass
    print(json.dumps({
        "decision": "block",
        "reason": "刚才写给用户的说明以英文为主（中文字符 %d，英文字母 %d）。主会话对用户可见的文字一律用中文；代码、路径、命令、标识符和原文引用保持原样。请用中文重述那段说明，之后的说明也用中文。" % (cjk, latin),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
