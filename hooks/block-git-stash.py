#!/usr/bin/python3
"""PreToolUse guard: refuse `git stash`, moving work by copying patches (cherry-pick, am, apply, patch) and zsh-mangled git, scp and rsync paths.

It stops what an agent writes by mistake or out of habit; it is no barrier against a command hidden on purpose, and no reading of shell text can be one.
"""
import json
import os
import re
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


# A quoted text is one step of these patterns and never read twice, so the time grows with the length also when a quote is left open.
DOUBLE = r"""\"[^"\\]*(?:\\.[^"\\]*)*\""""
ANSI_REST = r"[^'\\]*(?:\\.[^'\\]*)*'"
DOLLAR = r"\$\$|\$'" + ANSI_REST  # the second dollar sign of `$$` starts nothing
SPOTS = re.compile(DOLLAR + r"""|\\.|['"`]|[$<>]\(""", re.S)
INSIDE = {"(": re.compile(DOLLAR + r"|\\.|'[^']*'?|" + DOUBLE + "?|[()]", re.S), "`": re.compile(r"\\.|`", re.S)}


def masked(cmd):
    """(command with `${_}` in place of each substitution, the texts inside them); comments are left out before."""
    out, parts, double, i, kept = [], [], False, 0, 0
    while True:
        m = SPOTS.search(cmd, i)
        if not m:
            break
        spot, i = m.group(0), m.end()
        if spot[0] == "\\" or spot == "$$":
            continue
        if spot[:2] == "$'":
            i = m.start() + 1 if double else i  # no quote of its own in double quotes
        elif spot == '"':
            double = not double
        elif spot == "`" or spot[-1] == "(" and (spot[0] == "$" or not double):
            depth, start = 1, i
            for m2 in INSIDE[spot[-1]].finditer(cmd, start):
                depth += {"(": 1, ")": -1, "`": -1}.get(m2.group(0), 0)
                if not depth:
                    break
            else:
                break  # never closed
            out += [cmd[kept:m.start()], "${_}"]
            parts.append(cmd[start:m2.start()])
            i = kept = m2.end()
        elif spot == "'" and not double:
            i = cmd.find("'", i) + 1
            if not i:
                break
    return "".join(out) + cmd[kept:], parts


def substitutions(cmd):
    return masked(cmd)[1]


HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z_0-9]*)\2")
SHELL_FED = re.compile(r"(^|[\s;&|(/'\"])(ba|z)?sh(\s|$|['\"])|(^|[\s;&|(/])ssh(\s|$)")
RAW_STASH = re.compile(r"(^|[\s;&|(`'\"])git(\s+(-[Cc]\s+\S+|--\S+|-\S+))*\s+stash(\s|$|;|&|\|)")


# `(#qN)` is a glob flag of zsh; every other `#` starts a comment at the start of a word.
# `_` stands for continued lines, which the shell joins before it looks for an operator.
SCAN = re.compile(r"""\\.|['"`\n)}]|\(_#(?:[^\s()'"`]|\\\n|'[^'\s]*'|"[^"\s]*")+\)|(?:[$<>]_)?\(|\$_[{$']|#|<_<(?:_<)?""".replace("_", r"(?:\\\n)*"), re.S)
ANSI_END = re.compile(ANSI_REST, re.S)
BODY_LINE = {True: re.compile(r"[^\n]*"), False: re.compile(r"[^\\\n]*(?:\\.[^\\\n]*)*", re.S)}


def closing_line(text, i, header):
    """(start, end) of the line that closes the heredoc body from `i` on; a body with a plain word has its continued lines joined."""
    dash, quote, word = header.groups()
    while i < len(text):
        m = BODY_LINE[bool(quote)].match(text, i)
        line = m.group(0) if quote else m.group(0).replace("\\\n", "")
        if (line.lstrip("\t") if dash else line) == word:
            return i, m.end() + 1
        i = m.end() + 1
    return None


def split_heredocs(cmd):
    """Command text with continued lines joined and without comments and heredoc bodies, plus the bodies that a shell reads as commands.
    A header becomes `<<<` when its body is read, so that no later line closes it if the text is split again."""
    if not re.search(r"#|<<|\\\n", cmd):
        return cmd, []
    joined = cmd.replace("\\\n", "")
    ends = {line.lstrip("\t") for line in (cmd + "\n" + joined).split("\n")} if "<<" in joined else set()
    out, line, size, shell_bodies, opened, headers = [], [], 0, [], [], []
    i = kept = 0
    glued = -1  # where a word goes on although the character before could end one
    tick = None  # place of the open backtick in `opened`

    def body(text, at, source, i):
        """Bounds of the closing line in `source` for the header at `at`; the body goes to `shell_bodies` if a shell reads it."""
        header = HEREDOC.match(text, at)
        if not header or header.group(3) not in ends:
            return None
        closed = closing_line(source, i, header)
        if not closed:
            ends.discard(header.group(3))
        elif SHELL_FED.search(text[text.rfind("\n", 0, at) + 1:at]):
            shell_bodies.append(source[i:closed[0]])
        return closed

    while True:
        m = SCAN.search(cmd, i)
        if not m:
            break
        spot, at, i, top = m.group(0), m.start(), m.end(), opened[-1] if opened else ""
        plain = at != glued and (not at or cmd[at - 1] in " \t\n;&|()`")
        if top == '"' and spot[0] not in "\\\"`$":
            i = at + 1
            continue
        place = size + at - kept  # in the joined line
        if spot[0] != "\\" and "\\\n" in spot:
            spot = spot.replace("\\\n", "")
            line += [cmd[kept:at], spot]
            size, kept = place + len(spot), i
        if spot == "\\\n":
            line.append(cmd[kept:at])
            size, kept = place, i
            glued = glued if plain else i
        elif spot[0] == "\\":
            glued = i
        elif spot == "`" and tick is not None:
            del opened[tick:]  # the next backtick closes it, whatever is open inside
            tick, glued = None, i
        elif spot == '"' and top == spot:
            opened.pop()
            glued = i
        elif spot == '"' or spot == "`":
            tick = len(opened) if spot == "`" else tick
            opened.append(spot)
        elif spot == "$$" or top == '"' and spot != "$(":
            continue
        elif spot == "$'":
            m = ANSI_END.match(cmd, i)
            if not m:
                break
            i = m.end()
        elif spot == "'":
            i = cmd.find("'", i) + 1
            if not i:
                break
        elif spot[-1] in "({" and (top != "${" or spot != "("):
            opened.append(spot)
        elif spot == ")" and top[-1:] == "(" or spot == "}" and top == "${":
            opened.pop()
            glued = i if top != "(" else glued
        elif top == "${":
            continue  # neither a comment nor a heredoc starts here
        elif spot == "#" and plain:
            line.append(cmd[kept:at])
            size = place
            stop = re.compile(r"\n" if tick is None else r"[\n`]").search(cmd, i)
            i = kept = stop.start() if stop else len(cmd)
        elif spot == "<<":
            headers.append(place)
        elif spot == "\n" and headers:
            text, copied = "".join(line) + cmd[kept:i], 0
            for header in headers:
                closed = body(text, header, cmd, i)
                if closed:  # else not a heredoc, keep the lines as commands
                    out += [text[copied:header], "<"]
                    copied, i = header, closed[1]
            out.append(text[copied:])
            line, size, headers, kept = [], 0, [], i
    text = "".join(out + line) + cmd[kept:]
    end = i = 0
    for at in (m.start() for m in re.finditer("<<", text)):  # those in quotes, for another shell
        if end <= at < i:
            continue
        if at >= end:
            end = text.find("\n", at)
            if end < 0:
                break
            i = end + 1
        closed = body(text, at, text, i)
        i = closed[1] if closed else i
    return text, shell_bodies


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


PIECE = DOLLAR + r"""|\\.|'[^']*'|""" + DOUBLE
TOKEN = re.compile(r"""[ \t\r]+|([;&|()\n]+)|((?:""" + PIECE + r"""|[^ \t\r\n;&|()'"\\])+)|(.)""", re.S)


def unquoted(m):
    piece = m.group(0)
    if piece == "$$":
        return piece
    if piece[0] == "$":
        return re.sub(r"\\(.)", r"\1", piece[2:-1], flags=re.S)
    return piece[1:] if piece[0] == "\\" else piece[1:-1] if piece[0] == "'" else re.sub(r'\\(["\\])', r"\1", piece[1:-1])


def tokenize(cmd):
    """Return (tokens, ok); a separator token is kept as its own element."""
    toks = []
    for m in TOKEN.finditer(cmd):
        sep, word, stray = m.groups()
        if stray:
            return [], False  # a quote that is never closed, or a backslash at the end
        if sep or word:
            toks.append(sep or re.sub(PIECE, unquoted, word, flags=re.S))
    return toks, True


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
            if re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", t) or t in {"!", "{", "time", "if", "then", "elif", "else", "do", "while", "until"}:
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
UNBRACED = r"\$[A-Za-z_][A-Za-z_0-9]*(?=:[A-Za-z])"
MARKED = re.compile(r"\$(\w+)\0(?=:([A-Za-z][^\s'\";&|()<>`]*))")  # looks ahead, so it finds a second one in the same argument
ZSH_MODIFIERS = set("aAcefFghlPqQrstuwW")  # p and x change nothing outside history expansion


def mark(m):
    """The match with a mark behind each variable; the mark stays with the argument when the command is split."""
    piece = m.group(0)
    return piece + "\0" if piece[0] == "$" and piece[1] not in "$'" else re.sub(r"\\.|\$\$|" + UNBRACED, mark, piece, flags=re.S) if piece[0] == '"' else piece


def modifier_hits(cmd):
    """(name, rest) of each unbraced `$NAME:<letter>` that zsh changes in a git, scp or rsync argument, not in single quotes or heredoc bodies."""
    text = split_heredocs(cmd)[0]
    if not re.search(UNBRACED, text):
        return []
    text, parts = masked(text)
    marked = re.sub(PIECE + "|" + UNBRACED, mark, text, flags=re.S)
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


PID_FIRST = re.compile(r"\$(?:\\\n)*\$(?=(?:\\\n)*['{(])")


def readings(cmd):
    """The command as bash and as zsh read it: in `$$'a'`, `$${a}` and `$$(a)` zsh takes the second dollar sign with what follows."""
    return dict.fromkeys([cmd, PID_FIRST.sub(r"\\$$", cmd)])


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if data.get("tool_name") != "Bash":
        return
    cmd = (data.get("tool_input") or {}).get("command") or ""
    invs = [inv for text in readings(cmd) for inv in invocations(text, data.get("cwd") or os.getcwd())]
    if any(inv["sub"] == "stash" for inv in invs):
        print(STASH_REFUSAL, file=sys.stderr)
        sys.exit(2)
    if any(is_copy(inv) for inv in invs):
        print(COPY_REFUSAL, file=sys.stderr)
        sys.exit(2)
    if any(bypasses(inv) for inv in invs):
        print(BYPASS_REFUSAL, file=sys.stderr)
        sys.exit(2)
    for name, rest in (hit for text in readings(cmd) for hit in modifier_hits(text)):
        print(MODIFIER_REFUSAL % ("$%s:%s" % (name, rest), name, name, rest), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
