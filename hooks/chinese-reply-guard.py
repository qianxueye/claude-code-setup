#!/usr/bin/env python3
"""Stop hook: block a main-session reply whose user-visible prose is mostly English."""
import json
import os
import re
import sys

MIN_LATIN = 80
LOG = os.path.expanduser("~/.claude/hooks/chinese-reply-guard.log")


TAIL_BYTES = 4 * 1024 * 1024
ROLES = os.path.expanduser(os.environ.get("CHINESE_GUARD_ROLES") or "~/.claude/tools/atc-coordinator/roles.json")


def is_coordinator(session_id):
    """Only the registered coordinator session gets the language check; an unreadable registry skips it."""
    try:
        with open(ROLES) as fh:
            return bool(session_id) and session_id == json.load(fh)["roles"]["coordinator"]["session"]
    except (OSError, ValueError, KeyError, TypeError):
        return False


def tail_entries(path):
    """Parse only the transcript tail; the current turn is always at the end of the file."""
    import os
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - TAIL_BYTES)
        fh.seek(start)
        raw = fh.read()
    if start:
        raw = raw.split(b"\n", 1)[1] if b"\n" in raw else b""
    entries = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries


def has_final_text(entries, start):
    """True when the turn's newest assistant entry carries text, i.e. the closing reply is flushed."""
    for e in reversed(entries[start:]):
        if e.get("type") == "assistant":
            return any(isinstance(c, dict) and c.get("type") == "text" for c in (e.get("message") or {}).get("content") or [])
    return False


def turn_text(path):
    entries = tail_entries(path)
    start = 0
    for i, e in enumerate(entries):
        if e.get("type") != "user":
            continue
        content = (e.get("message") or {}).get("content")
        if isinstance(content, str) or (
            isinstance(content, list) and any(c.get("type") == "text" for c in content if isinstance(c, dict))
        ):
            start = i + 1
    if not has_final_text(entries, start):
        return None
    parts = []
    for e in entries[start:]:
        if e.get("type") != "assistant":
            continue
        for c in (e.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "text":
                parts.append(c.get("text") or "")
    return "\n".join(parts)


def prose(text):
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`[^`]*`", " ", text)
    text = re.sub(r"https?://\S+|file://\S+", " ", text)
    text = re.sub(r"(?:~|\.{0,2})/[\w./\-‘’]+", " ", text)
    text = re.sub(r"#\d+|\b[0-9a-f]{7,40}\b", " ", text)
    return text


def main():
    import time
    data = json.load(sys.stdin)
    if not is_coordinator(data.get("session_id")):
        reason = dispatch_reason(data)
        if reason:
            print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        return
    path = data.get("transcript_path")
    text, source, waited = data.get("last_assistant_message"), "input", 0.0
    if not (isinstance(text, str) and text.strip()):
        text, source = None, "transcript"
        while path and waited < 3.0:
            text = turn_text(path)
            if text is not None:
                break
            time.sleep(0.25)
            waited += 0.25
    if text is None:
        text, source = "", "none"
    body = prose(text)
    cjk = len(re.findall(r"[一-鿿]", body))
    latin = len(re.findall(r"[A-Za-z]", body))
    blocked = latin >= MIN_LATIN and cjk * 3 < latin
    try:
        with open(LOG, "a") as fh:
            fh.write("%s source=%s waited=%.2f cjk=%d latin=%d blocked=%s keys=%s\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%S"), source, waited, cjk, latin, blocked, ",".join(sorted(data))))
    except OSError:
        pass
    if blocked:
        print(json.dumps({
            "decision": "block",
            "reason": "本轮回复正文以英文为主（中文字符 %d，英文字母 %d）。按全局规则，主会话对用户可见的文字一律用中文；代码、路径、命令、标识符和原文引用保持原样。请用中文重写本轮回复。" % (cjk, latin),
        }, ensure_ascii=False))
        return
    reason = dispatch_reason(data)
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))


def dispatch_reason(data):
    """The dispatch guard shares this Stop hook entry; its failure never blocks a stop."""
    try:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dispatch-stop-guard.py")
        spec = importlib.util.spec_from_file_location("dispatch_stop_guard", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.stop_reason(data)
    except Exception:
        return None


if __name__ == "__main__":
    main()
