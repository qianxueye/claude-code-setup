#!/usr/bin/python3
"""PreToolUse guard: refuse any Bash command that runs `git stash` (Owner 2026-10-13)."""
import json
import re
import shlex
import sys

OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def substitutions(cmd):
    quote = None
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if ch in {"'", '"'}:
            if quote == ch:
                quote = None
            elif quote is None:
                quote = ch
        elif quote != "'" and (ch == "`" or cmd.startswith("$(", i)):
            delimiter = "`" if ch == "`" else ")"
            start = i + (1 if ch == "`" else 2)
            depth = 1
            inner_quote = None
            j = start
            while j < len(cmd):
                c = cmd[j]
                if c == "\\" and inner_quote != "'":
                    j += 2
                    continue
                if c in {"'", '"'} and delimiter != "`":
                    if inner_quote == c:
                        inner_quote = None
                    elif inner_quote is None:
                        inner_quote = c
                elif inner_quote is None:
                    if c == "(" and delimiter == ")":
                        depth += 1
                    elif c == delimiter:
                        depth -= 1
                        if not depth:
                            yield cmd[start:j]
                            break
                j += 1
            i = j
        i += 1


HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z_0-9]*)\2")
SHELL_FED = re.compile(r"(^|[\s;&|(/'\"])(ba|z)?sh(\s|$|['\"])|(^|[\s;&|(/])ssh(\s|$)")
RAW_STASH = re.compile(r"(^|[\s;&|(`'\"])git(\s+(-[Cc]\s+\S+|--\S+|-\S+))*\s+stash(\s|$|;|&|\|)")


def split_heredocs(cmd):
    """Command text without heredoc bodies, plus the bodies that a shell reads as commands."""
    lines = cmd.split("\n")
    out, shell_bodies = [], []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in HEREDOC.finditer(line):
            word, strip_tabs = m.group(3), m.group(1) == "-"
            j, body = i, []
            while j < len(lines) and (lines[j].lstrip("\t") if strip_tabs else lines[j]) != word:
                body.append(lines[j])
                j += 1
            if j == len(lines):
                continue  # no terminator: not a heredoc, keep the lines as commands
            i = j + 1
            if SHELL_FED.search(line[:m.start()]):
                shell_bodies.append("\n".join(body))
    return "\n".join(out), shell_bodies


def runs_stash(cmd: str) -> bool:
    cmd, shell_bodies = split_heredocs(cmd)
    if any(runs_stash(body) for body in shell_bodies):
        return True
    if any(runs_stash(part) for part in substitutions(cmd)):
        return True
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return bool(RAW_STASH.search(cmd))  # unparsable: fail toward refusing
    segments = [[]]
    for token in tokens:
        if token and all(c in ";&|()\n" for c in token):
            segments.append([])
        else:
            segments[-1].append(token)
    for toks in segments:
        i = 0
        while i < len(toks):
            t = toks[i]
            if re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", t) or t in {"!", "if", "then", "elif", "do", "while", "until"}:
                i += 1
                continue
            name = t.rsplit("/", 1)[-1]
            if name in {"sudo", "xcrun", "builtin", "command", "exec", "env"}:
                options_with_arg = {
                    "sudo": {"-u", "-g", "-h", "-p", "-C", "-T", "-R", "-D", "--user", "--group", "--host", "--prompt", "--chroot", "--chdir"},
                    "xcrun": {"--sdk", "--toolchain", "-sdk", "-toolchain"},
                    "env": {"-u", "--unset", "-C", "--chdir"},
                    "exec": {"-a"},
                }.get(name, set())
                query_options = {
                    "sudo": {"-l", "--list", "-v", "--validate", "-V", "--version", "--help"},
                    "xcrun": {"-f", "--find", "--show-sdk-path", "--show-sdk-version", "--show-sdk-platform-path", "--show-sdk-platform-version", "--version", "--help"},
                    "command": {"-v", "-V"},
                    "env": {"--help", "--version"},
                }.get(name, set())
                i += 1
                while i < len(toks) and toks[i].startswith("-"):
                    option = toks[i]
                    if option in query_options:
                        i = len(toks)
                        break
                    i += 2 if option in options_with_arg else 1
                    if option == "--":
                        break
                continue
            if name in {"sh", "bash", "zsh"}:
                j = i + 1
                while j < len(toks) and toks[j].startswith("-"):
                    option = toks[j]
                    if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", option):
                        if j + 1 < len(toks) and runs_stash(toks[j + 1]):
                            return True
                        break
                    j += 2 if option in {"-o", "-O"} else 1
                    if option == "--":
                        break
                break
            if t.rsplit("/", 1)[-1] != "git":
                break
            j = i + 1
            while j < len(toks) and toks[j].startswith("-"):
                j += 2 if toks[j] in OPTS_WITH_ARG else 1
            if j < len(toks) and toks[j] == "stash":
                return True
            break
    return False


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if data.get("tool_name") != "Bash":
        return
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if runs_stash(cmd):
        print("已拒绝：业主 2026-10-13 规定不运行任何 `git stash` 命令（包括 `git stash list`）。"
              "需要保存改动时请提交到分支；需要查看 stash 时请告诉主会话，由业主执行。", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
