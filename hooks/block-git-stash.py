#!/usr/bin/python3
"""PreToolUse guard: refuse `git stash`, moving work by copying patches (cherry-pick, am, apply, patch) and zsh-mangled git, scp and rsync paths."""
import json
import os
import re
import shlex
import sys

COPY_REFUSAL = ("已拒绝：不得用复制补丁的方式搬运工作（git cherry-pick、git am、git apply、patch）。"
                "请合并或快进原分支；目标不对时请让协调者在目标分支头上重新派工。")
MODIFIER_REFUSAL = ("已拒绝：参数 %s 里未加花括号的 $%s 后面跟冒号和字母，zsh 即使在双引号里也会把许多字母当作修饰符，路径会被改掉。"
                    "请写成 \"${%s}:%s\"。")
STASH_REFUSAL = ("已拒绝：用户规定不运行任何 `git stash` 命令（包括 `git stash list`）。"
                 "需要保存改动时请提交到分支；需要查看 stash 时请告诉主会话，由用户执行。")

OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}

BYPASS_REFUSAL = ("已拒绝：不得跳过签名或钩子（--no-gpg-sign、--no-verify、-c commit.gpgsign=false、core.hooksPath）。"
                  "请通过项目的签名包装器提交，并修复钩子拒绝的原因，而不是绕过它。")


# A `#` starts a comment only at the start of a word; group 1 is a word with any `#` in it.
COMMENT = re.compile(r"""((?:(?:\\[^\n]|'[^']*'|"(?:\\.|[^"\\])*"|[^\s;&|()<>`'"\\#])#*)+)|#[^\n]*""", re.S)


def without_comments(text):
    return COMMENT.sub(lambda m: m.group(1) or "", text)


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
        elif ch == "#" and quote is None and (not i or cmd[i - 1] in " \t\n;&|()<>`"):
            i = (cmd + "\n").index("\n", i)
        elif quote != "'" and (ch == "`" or cmd.startswith("$(", i)) or quote is None and cmd.startswith(("<(", ">("), i):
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

RAW_COPY = re.compile(r"(^|[\s;&|(`'\"])git(\s+(-[Cc]\s+\S+|--\S+|-\S+))*\s+(cherry-pick|am|apply)(\s|$|;|&|\|)")
GIT_DIFFISH = re.compile(r"\bgit\s+(?:-\S+\s+(?:\S+\s+)?)*(?:diff|show|format-patch)\b")
RECOVERY = {"cherry-pick": {"--abort", "--quit", "--skip"}, "am": {"--abort", "--quit", "--skip"}, "apply": {"--check", "--stat", "--numstat", "--summary"}}
WRAPPERS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-T", "-R", "-D", "--user", "--group", "--host", "--prompt", "--chroot", "--chdir"},
    "xcrun": {"--sdk", "--toolchain", "-sdk", "-toolchain"},
    "env": {"-u", "--unset", "-C", "--chdir"},
    "exec": {"-a"},
    "builtin": set(),
    "command": set(),
}
QUERY_OPTIONS = {
    "sudo": {"-l", "--list", "-v", "--validate", "-V", "--version", "--help"},
    "xcrun": {"-f", "--find", "--show-sdk-path", "--show-sdk-version", "--show-sdk-platform-path", "--show-sdk-platform-version", "--version", "--help"},
    "command": {"-v", "-V"},
    "env": {"--help", "--version"},
}


def masked(cmd):
    """(command with `${_}` in place of each substitution, the texts inside them), so that a quote or separator in one stays there."""
    parts = list(substitutions(cmd))
    for part in parts:
        for opening, end in (("$(", ")"), ("<(", ")"), (">(", ")"), ("`", "`")):
            cmd = cmd.replace(opening + part + end, "${_}")
    return cmd, parts


def tokenize(cmd):
    """Return (tokens, ok); a separator token is kept as its own element."""
    lexer = shlex.shlex(without_comments(cmd), posix=True, punctuation_chars=";&|()\n")
    lexer.commenters = ""  # shlex takes a `#` inside a word for a comment and drops the line break behind one
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        return list(lexer), True
    except ValueError:
        return [], False


def invocations(cmd, cwd=None):
    """Yield one dict per git or patch invocation: sub, args, dir (cwd after -C and cd); a patch also has fed (piped from git diff/show)."""
    cmd, shell_bodies = split_heredocs(cmd)
    for body in shell_bodies:
        yield from invocations(body, cwd)
    cmd, parts = masked(cmd)
    for part in parts:
        yield from invocations(part, cwd)
    toks, ok = tokenize(cmd)
    if not ok:
        for m in RAW_STASH.finditer(cmd):
            yield {"sub": "stash", "args": [], "dir": cwd}
        for m in RAW_COPY.finditer(cmd):
            yield {"sub": m.group(4), "args": [], "dir": cwd}
        return
    segments, seps = [[]], [""]
    for token in toks:
        if token and all(c in ";&|()\n" for c in token):
            if not segments[-1] and not token.strip("\n") and seps[-1].strip("\n") == "|":
                continue  # a line break after a pipe continues the pipeline
            segments.append([])
            seps.append(token)
        else:
            segments[-1].append(token)
    cur, prev = cwd, ""
    for toks, sep in zip(segments, seps):
        before, prev = prev, " ".join(toks)
        i = 0
        while i < len(toks):
            t = toks[i]
            if re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", t) or t in {"!", "if", "then", "elif", "else", "do", "while", "until"}:
                i += 1
                continue
            name = t.rsplit("/", 1)[-1]
            if name in WRAPPERS:
                i += 1
                while i < len(toks) and toks[i].startswith("-"):
                    option = toks[i]
                    if option in QUERY_OPTIONS.get(name, set()):
                        i = len(toks)
                        break
                    i += 2 if option in WRAPPERS[name] else 1
                    if option == "--":
                        break
                continue
            if name in {"sh", "bash", "zsh"}:
                j = i + 1
                while j < len(toks) and toks[j].startswith("-"):
                    option = toks[j]
                    if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", option):
                        if j + 1 < len(toks):
                            yield from invocations(toks[j + 1], cur)
                        break
                    j += 2 if option in {"-o", "-O"} else 1
                    if option == "--":
                        break
                break
            if name == "cd":
                if i + 1 < len(toks) and not toks[i + 1].startswith("-"):
                    cur = os.path.join(cur or os.getcwd(), os.path.expanduser(toks[i + 1]))
                break
            if name == "patch":
                yield {"sub": "patch", "args": toks[i + 1:], "dir": cur, "fed": sep.strip("\n") == "|" and bool(GIT_DIFFISH.search(before))}
                break
            if name in REMOTE_COPY:
                yield {"sub": name, "args": toks[i + 1:], "dir": cur}
                break
            if name != "git":
                break
            j = i + 1
            where = cur
            while j < len(toks) and toks[j].startswith("-"):
                if toks[j] == "-C" and j + 1 < len(toks):
                    where = os.path.join(where or os.getcwd(), os.path.expanduser(toks[j + 1]))
                j += 2 if toks[j] in OPTS_WITH_ARG else 1
            if j < len(toks):
                yield {"sub": toks[j], "args": toks[j + 1:], "dir": where, "globals": toks[i + 1:j]}
            break


def runs_stash(cmd: str) -> bool:
    return any(inv["sub"] == "stash" for inv in invocations(cmd))


REMOTE_COPY = {"scp", "rsync"}
UNBRACED = re.compile(r"\$[A-Za-z_][A-Za-z_0-9]*(?=:[A-Za-z])")
MARKED = re.compile(r"\$(\w+)\0(?=:([A-Za-z][^\s'\";&|()<>`]*))")  # looks ahead, so it finds a second one in the same argument
ZSH_MODIFIERS = set("aAcefFghlPqQrstuwW")  # p and x change nothing outside history expansion


def modifier_hits(cmd):
    """(name, rest) of each unbraced `$NAME:<letter>` that zsh changes in a git, scp or rsync argument, not in single quotes or heredoc bodies."""
    text, parts = masked(split_heredocs(cmd)[0])
    text = without_comments(text)
    quote, i, marked = None, 0, ""
    while i < len(text):
        ch = text[i]
        n = 2 if ch == "\\" and quote != "'" else 1
        if ch in {"'", '"'} and quote in (None, ch):
            quote = None if quote else ch
        elif ch == "$" and quote != "'":
            m = UNBRACED.match(text, i)
            if m:
                marked += m.group(0) + "\0"  # the mark stays with the argument when the command is split
                i = m.end()
                continue
        marked += text[i:i + n]
        i += n
    return [hit for part in parts for hit in modifier_hits(part)] + [
        (name, rest.replace("\0", "")) for inv in invocations(marked) for arg in inv["args"] for name, rest in MARKED.findall(arg)
        if inv["sub"] in REMOTE_COPY or rest[0] in ZSH_MODIFIERS]


BYPASS_ARGS = {"--no-gpg-sign", "--no-verify"}
BYPASS_CONFIG = re.compile(r"^(commit|tag)\.gpg[sS]ign=(false|no|off|0)$|^core\.hooks[pP]ath=")


def bypasses(inv):
    """A git call that skips signing or hooks, by option or by -c configuration."""
    return bool(BYPASS_ARGS.intersection(inv["args"])) or any(BYPASS_CONFIG.match(t) for t in inv.get("globals", []))


def is_copy(inv):
    sub, args = inv["sub"], inv["args"]
    if sub in RECOVERY:
        opts = args[:args.index("--")] if "--" in args else args  # operands after -- are never mode flags
        if sub == "apply":
            return "--apply" in opts or not RECOVERY[sub].intersection(opts)
        return not (opts and "--" not in args and set(opts) <= RECOVERY[sub])
    return sub == "patch" and "--dry-run" not in args and inv["fed"]


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if data.get("tool_name") != "Bash":
        return
    cmd = (data.get("tool_input") or {}).get("command") or ""
    invs = list(invocations(cmd, data.get("cwd") or os.getcwd()))
    if any(inv["sub"] == "stash" for inv in invs):
        print(STASH_REFUSAL, file=sys.stderr)
        sys.exit(2)
    if any(is_copy(inv) for inv in invs):
        print(COPY_REFUSAL, file=sys.stderr)
        sys.exit(2)
    if any(bypasses(inv) for inv in invs):
        print(BYPASS_REFUSAL, file=sys.stderr)
        sys.exit(2)
    for name, rest in modifier_hits(cmd):
        print(MODIFIER_REFUSAL % ("$%s:%s" % (name, rest), name, name, rest), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
