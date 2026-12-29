#!/usr/bin/python3
"""PreToolUse guard: refuse a second merge of the base into a branch that already carries an unlanded base merge.

The override needs MAIN_MERGE_GUARD_ALLOW=1 plus MAIN_MERGE_GUARD_RULING=<id> of a current ruling that names the branch or its open PR;
a standing ruling also needs MAIN_MERGE_GUARD_EVIDENCE=<task id> of an evidence record that names the branch or PR and cites the ruling.
"""
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time

ALLOW_VAR = "MAIN_MERGE_GUARD_ALLOW"
RULING_VAR = "MAIN_MERGE_GUARD_RULING"
EVIDENCE_VAR = "MAIN_MERGE_GUARD_EVIDENCE"
# plain configuration: records actors of the coordinator, as fnmatch patterns
EVIDENCE_ACTORS = ("coordinator", "coordinator session *")
RECORDS = os.path.expanduser("~/.claude/tools/records.py")
RULING_STATUSES = ("current", "decided")  # plain configuration: statuses of a ruling in force
RULING_REJECT_DECISIONS = ("退回", "rejected")  # plain configuration: Owner decisions that void a ruling
HOOK_BUDGET_S = 18.0  # plain configuration: stays under the hook's 20 s timeout in settings.json, so a check is never cut off
GH_TIMEOUT_S = 8.0  # plain configuration: longest wait for the open-PR lookup inside the budget
DEADLINE = [time.monotonic() + HOOK_BUDGET_S]
GIT_OPTS_WITH_ARG = {"-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def bases():
    raw = os.environ.get("MAIN_MERGE_GUARD_BASES", "")
    names = [b.strip() for b in raw.split(",") if b.strip()] or ["main", "master"]
    return {n.split("/", 1)[1] if n.startswith("origin/") else n for n in names}


def _groups(tokens):
    cur = []
    for t in tokens + ["\x02"]:
        if t != "\x02":
            cur.append(t)
        elif cur:
            yield cur
            cur = []


class Unclosed(ValueError):
    """What opens at position at is never closed."""

    def __init__(self, at):
        super().__init__("unclosed quote, parenthesis, substitution or heredoc")
        self.at = at


def unreadable_segments(line):
    """Yield what a line whose quotes do not close may do: its folder, its variables and its merges count as unknown."""
    for part in re.split(r"[;&|()]+", re.sub(r"[\"'\\]", "", line)):
        words = part.split()
        if {"cd", "pushd", "popd"} & set(words):
            yield ["cd", "$()"]
        yield from ([m[1] + "=$()"] for m in map(ASSIGN.match, words) if m)
        git = next((n for n, w in enumerate(words) if os.path.basename(w) in GIT_COMMANDS), len(words))
        yield from (["git", "-C", "$()", sub, "--unreadable"] for sub in ("merge", "pull") if sub in words[git:])


# a heredoc opener: the dash, then the end word, any part of which may be quoted
HEREDOC = re.compile(r"""<<(-?)[ \t]*((?:'[^'\n]*'|"[^"\n]*"|\\.|[^\s;&|()<>'"\\])+)""")
ANSI_QUOTE = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.S)
MARK_RE = re.compile(r"\x00(\d+)\x00")
REDIRECTION = re.compile(r"&>>?|<<<|<>|>>|>\||[<>]&|[<>]")
DESCRIPTOR = re.compile(r"(?:[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\})(?=[<>])")  # before < or > only: in 1&>x the 1 is a word


class Context:
    """One open quote, parenthesis or substitution: its text so far and whether a word starts here."""

    def __init__(self, kind, at=0, number=None):
        self.kind, self.at, self.number, self.out, self.word_start = kind, at, number, [], True

    def add(self, text, word_start=False):
        self.out.append(text)
        self.word_start = word_start


def _arithmetic_end(text, i):
    """Return the end of the (( )) that opens at i, else None."""
    depth = 0
    for j in range(i, len(text)):
        depth += (text[j] == "(") - (text[j] == ")")
        if depth == 0:
            return j + 1 if text[j - 1] == ")" else None
    return None


def _heredoc_body(command, i, delim, strip):
    """Return (body, position after it) for the heredoc that starts at i, None when its end word never comes."""
    body = []
    while i < len(command):
        line, sep, _ = command[i:].partition("\n")
        i += len(line) + len(sep)
        if (line.lstrip("\t") if strip else line) == delim:
            return "".join(body), i
        body.append(line + sep)
    return None


def _shift_markers(text, offset):
    """Add offset to every substitution marker number in text."""
    return MARK_RE.sub(lambda m: "\x00%d\x00" % (int(m.group(1)) + offset), text)


def clean(command, body=False):
    """Return (text, subs): no comments or heredoc bodies, and each substitution or subshell in subs, marked by number between NULs.
    Raises Unclosed when a quote, parenthesis, substitution or heredoc is never closed."""
    stack, subs, pending, i = [Context("body" if body else "plain")], [], [], 0

    def substitution(kind):
        stack[-1].add("\x00%d\x00" % len(subs))
        stack.append(Context(kind, i, len(subs)))
        subs.append(None)

    def close():
        done = stack.pop()
        text = "".join(done.out)
        if done.number is None:
            stack[-1].add('"%s"' % text if done.kind == '"' else "(%s)" % text)
        else:
            subs[done.number] = (done.kind == "(", text)

    def add_subs(cleaned, inner_subs):
        offset = len(subs)
        subs.extend((plain, _shift_markers(text, offset)) for plain, text in inner_subs)
        return _shift_markers(cleaned, offset)

    while i < len(command):
        top, c = stack[-1], command[i]
        arith_end, arith_sub = None, False
        if top.kind != "body":
            if command.startswith("$((", i):
                arith_sub = True
                arith_end = _arithmetic_end(command, i + 1)
            elif command.startswith("((", i) and top.kind != '"' and top.word_start:
                arith_end = _arithmetic_end(command, i)
        if c == "\\":
            if command[i + 1 : i + 2] not in ("\n", ""):
                top.add(command[i : i + 2])
            i += 2
        elif arith_end is not None:
            inner = command[i + (3 if arith_sub else 2) : arith_end - 2]
            try:
                cleaned, inner_subs = clean(inner, body=True)
            except Unclosed:
                raise Unclosed(stack[1].at if len(stack) > 1 else i) from None
            processed = add_subs(re.sub(r"[();|&<>\n]+", " \x02 ", cleaned), inner_subs)
            if arith_sub:
                num = len(subs)
                subs.append((False, processed))
                top.add("\x00%d\x00" % num)
            else:
                top.add(" \x02 " + processed + " \x02 ", True)
            i = arith_end
        elif c == "$" and top.kind not in ('"', "body") and command[i + 1 : i + 2] in ("'", '"'):
            quote = ANSI_QUOTE.match(command, i)
            if quote:
                text = quote[1].encode("latin-1", "backslashreplace").decode("unicode_escape", "replace")
                top.add(shlex.quote(re.sub(r"[\x00-\x02]", "", text)))
            elif command[i + 1] == "'":
                raise Unclosed(stack[1].at if len(stack) > 1 else i)
            i = quote.end() if quote else i + 1
        elif command.startswith("$(", i) and not (top.kind == "body" and command.startswith("$((", i)):
            substitution("$(")
            i += 2
        elif command.startswith(("<(", ">("), i) and top.kind not in ('"', "body"):
            substitution(command[i : i + 2])
            i += 2
        elif c == "`":
            close() if top.kind == "`" else substitution("`")
            i += 1
        elif top.kind == "body":
            top.add(c, c in " \t\r;|&\n")
            i += 1
        elif c == '"' or top.kind == '"':
            if c != '"':
                top.add(c)
            elif top.kind == '"':
                close()
            else:
                stack.append(Context('"', i))
            i += 1
        elif c == "'":
            end = command.find("'", i + 1) + 1
            if not end:
                raise Unclosed(stack[1].at if len(stack) > 1 else i)
            top.add(command[i:end])
            i = end
        elif c == "(":
            top.add(" \x02 \x00%d\x00 \x02 " % len(subs), True)
            stack.append(Context("(", i, len(subs)))
            subs.append(None)
            i += 1
        elif c == ")" and top.kind in ("(", "$(", "<(", ">("):
            close()
            i += 1
        elif c == ")":
            top.add(" \x02 ", True)
            i += 1
        else:
            named = DESCRIPTOR.match(command, i) if top.word_start else None
            at = named.end() if named else i
            opener, redirection = HEREDOC.match(command, at), REDIRECTION.match(command, at)
            if opener and not command.startswith("<<<", at):
                word = re.sub(r"""'([^']*)'|"([^"]*)"|\\(.)""", lambda m: m[1] or m[2] or m[3] or "", opener[2])
                pending.append((word, opener[1], re.search(r"""['"\\]""", opener[2]), at))
                top.add(" \x01 x ", True)
                i = opener.end()
            elif redirection:
                top.add(" \x01 ", True)
                i = redirection.end()
            elif c in ";|&\n":
                top.add(" \x02 ", True)
                i += 1
                if c == "\n":
                    for word, strip, quoted, at in pending:
                        found = _heredoc_body(command, i, word, strip)
                        if not found:
                            raise Unclosed(stack[1].at if len(stack) > 1 else at)
                        body_text, i = found
                        if not quoted:
                            try:
                                cleaned = add_subs(*clean(body_text, body=True))
                            except Unclosed:
                                raise Unclosed(stack[1].at if len(stack) > 1 else at) from None
                            for m in MARK_RE.finditer(cleaned):
                                top.add(m[0] + " \x02 ", True)
                    pending.clear()
            elif c == "#" and top.word_start:
                i = command.find("\n", i) if "\n" in command[i:] else len(command)
            else:
                top.add(c, c in " \t\r")
                i += 1
    if len(stack) != 1:
        raise Unclosed(stack[1].at)
    return "".join(stack[0].out), subs


LEADING = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "time", "command"}
SUB_BEGIN, SUB_END = object(), object()


def segments_text(text, subs):
    """Yield the segments of a cleaned text; those of a substitution or subshell come before their segment, between marks."""
    lex = shlex.shlex(text, posix=True, punctuation_chars=False)
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    for seg in _groups(list(lex)):
        for token in seg:
            for m in MARK_RE.finditer(token):
                yield SUB_BEGIN
                yield from segments_text(subs[int(m.group(1))][1], subs)
                yield SUB_END
        plain = {"\x00%d\x00" % n for n, s in enumerate(subs) if s and s[0]}  # subshells stand alone, between separators
        seg = [MARK_RE.sub("$()", t) for t in seg if t not in plain]
        seg = strip_redirections(seg)
        while seg and seg[0] in LEADING:
            seg.pop(0)
        if seg:
            yield seg


def segments(command):
    """Yield token lists, one per simple command, and the marks of substitutions. Only a line that cannot be read whole is read word by word."""
    rest = re.sub(r"[\x00-\x02]", "", command)
    while rest:
        try:
            yield from list(segments_text(*clean(rest)))
            return
        except ValueError as exc:
            start = rest.rfind("\n", 0, getattr(exc, "at", 0)) + 1
        line, _, after = rest[start:].partition("\n")
        if start:
            yield from segments(rest[:start - 1])
        yield from unreadable_segments(line)
        rest = after


# plain configuration: commands that run git subcommands, including the signing wrapper
GIT_COMMANDS = ("git", "git-signed")


def split_env(tokens):
    env = {}
    i = 0
    while i < len(tokens) and "=" in tokens[i] and not tokens[i].startswith("-") and tokens[i].split("=", 1)[0].isidentifier():
        k, v = tokens[i].split("=", 1)
        env[k] = v
        i += 1
    return env, tokens[i:]


def parse_git(tokens):
    """Return (dir, subcommand, args) for a git command, else None."""
    if not tokens or os.path.basename(tokens[0]) not in GIT_COMMANDS:
        return None
    i, cdir = 1, None
    while i < len(tokens) and tokens[i].startswith("-"):
        if tokens[i] == "-C" and i + 1 < len(tokens):
            cdir = tokens[i + 1]
            i += 2
        elif tokens[i] in GIT_OPTS_WITH_ARG:
            i += 2
        else:
            i += 1
    if i >= len(tokens):
        return None
    return cdir, tokens[i], tokens[i + 1:]


def target_base(sub, ops, names):
    """Return the base ref that the operands of a merge or pull would bring in, else None."""
    if sub == "merge":
        return next((a for a in ops if (a[len("origin/"):] if a.startswith("origin/") else a) in names), None)
    if sub == "pull" and ops and ops[-1] in names and (len(ops) == 1 or (len(ops) == 2 and ops[0] == "origin")):
        return "origin/" + ops[-1]
    return None


BASE, TOPIC, UNKNOWN = "base", "topic", "unknown"  # what a merge argument brings in
SHORT_WITH_ARG = {"pull": "mFsXoj", "fetch": "oj", "branch": "u", "tag": "mFu", "update-ref": "m"}
LONG_WITH_ARG = {"--message", "--file", "--strategy", "--strategy-option", "--into-name", "--cleanup", "--depth", "--deepen", "--upload-pack",
                 "--shallow-since", "--shallow-exclude", "--refmap", "--server-option", "--negotiation-tip", "--jobs", "--filter"}


def strip_redirections(args):
    """Drop each redirection marker word and the word after it."""
    out, words = [], iter(args)
    for a in words:
        if a == "\x01":
            next(words, None)
        else:
            out.append(a)
    return out


def operands(sub, args):
    """Arguments of a git command that writes refs, without options and their values; "-" is kept."""
    out, words = [], iter(args)
    for a in words:
        if not a.startswith("-") or a == "-":
            out.append(a)
        elif a in LONG_WITH_ARG or (not a.startswith("--") and re.fullmatch(r"-[^%s]*[%s]" % ((SHORT_WITH_ARG.get(sub, "-"),) * 2), a)):
            next(words, None)
    return out


# the options of merge and pull that exact() knows; a value follows as the next word or after "="
FLAGS = {"--ff-only", "--ff", "--no-ff", "--quiet", "--verbose", "--edit", "--no-edit", "--commit", "--no-commit", "--squash", "--no-squash", "--stat",
         "--no-stat", "--log", "--no-log", "--verify", "--no-verify", "--gpg-sign", "--no-gpg-sign", "--progress", "--no-progress", "--autostash",
         "--no-autostash", "--signoff", "--no-signoff", "--allow-unrelated-histories"}
FLAGS_OF = {
    "merge": FLAGS | {"--abort", "--continue", "--quit"},
    "pull": FLAGS | {"-r", "--rebase", "--no-rebase", "--tags", "--no-tags", "--prune", "--all", "--force",
                     "--dry-run", "--no-dry-run", "--keep", "--unshallow", "--update-shallow", "--ipv4", "--ipv6",
                     "--show-forced-updates", "--no-show-forced-updates", "--set-upstream", "--recurse-submodules",
                     "--no-recurse-submodules"},
}
WITH_VALUE = {"merge": {"--message", "--file", "--strategy", "--strategy-option", "--into-name", "--cleanup"},
              "pull": {"--message", "--file", "--strategy", "--strategy-option", "--into-name", "--cleanup",
                       "--depth", "--deepen", "--shallow-since", "--shallow-exclude", "--upload-pack", "--refmap",
                       "--server-option", "--negotiation-tip"}}
OPTIONAL_VALUE = {"merge": {"--log", "--gpg-sign"}, "pull": {"--log", "--gpg-sign", "--rebase"}}
EQ_VALUE = {"pull": {"--jobs"}}
SHORT_OPTIONS = re.compile(r"-[qven]*(?:S.*|([mFsX])(.*))?", re.S)


def exact(sub, args):
    """Return (options, operands) of a merge or pull when every option is known as it is written, else None."""
    options, ops, words = [], [], iter(args)
    for a in words:
        name, eq, value = a.partition("=")
        short = SHORT_OPTIONS.fullmatch(a)
        value_options = (FLAGS_OF[sub] & OPTIONAL_VALUE[sub]) | WITH_VALUE[sub] | EQ_VALUE.get(sub, set())
        if a == "--":
            ops.extend(words)
        elif not a.startswith("-") or a == "-":
            ops.append(a)
        elif a in FLAGS_OF[sub]:
            options.append((a, None))
        elif eq and name in value_options:
            options.append((name, value))
        elif a in WITH_VALUE[sub] or (short and short[1] and not short[2]):
            if next(words, None) is None:
                return None
        elif not short:
            return None
    return options, ops


def words_of(args):
    """Every word of a merge or pull that may be an operand when an option is not known."""
    return [a for a in args if not a.startswith("-") or a == "-"]


def spelled(args, *names):
    """True when args may hold one of these options: a long one in full or shortened, a letter alone or joined to others."""
    return any(len(a) > 3 and n.startswith(a) if n.startswith("--") else re.match(r"-\w*" + n, a) for a in args for n in names)


def dry_run(sub, args):
    """True when this fetch or pull surely changes nothing."""
    parsed = exact("pull", args) if sub in ("fetch", "pull") else None
    return bool(parsed) and "--dry-run" in [n for n, _ in parsed[0]] and not any(a.startswith("--no-d") for a in args)


def is_control(options, ops):
    """True when the whole command is one of --abort, --continue and --quit."""
    return not ops and [n for n, _ in options] in (["--abort"], ["--continue"], ["--quit"])


def expands(text):
    """True when the shell changes text before git sees it."""
    return "$" in text or "`" in text


def short_ref(name):
    return re.sub(r"^(refs/)?(heads|remotes|tags)/", "", name)


def base_refs(repo, names):
    """Full names of the local and origin base refs that exist, origin first."""
    want = ["refs/remotes/origin/" + n for n in sorted(names)] + ["refs/heads/" + n for n in sorted(names)]
    have = set(git_out(repo, "for-each-ref", "--format=%(refname)", *want).stdout.split())
    return [r for r in want if r in have]


def is_ancestor(repo, old, new):
    p = git_out(repo, "merge-base", "--is-ancestor", old, new)
    if p.returncode not in (0, 1):
        raise RuntimeError(p.stderr.strip() or "merge-base failed")
    return p.returncode == 0


def worst(kinds):
    return BASE if BASE in kinds else UNKNOWN if UNKNOWN in kinds else TOPIC


class Resolver:
    """Tell what a merge or pull brings in from what its arguments resolve to.
    The hook runs before the command, so refs that an earlier part of the same command moves are read from that part, or are UNKNOWN."""

    def __init__(self, names):
        self.names = names
        self.fetched = {}  # repo -> operands of the last fetch or pull there, None when they do not tell what it fetched
        self.written = {}  # short ref name -> (repo, remote, refspec) that writes it, None when it cannot be told
        self.moved = self.switched = False
        self.resolving = set()  # (repo, refspec) of the local fetches being followed

    def note(self, repo, sub, args):
        """Record what an earlier git command of the same shell command does to refs."""
        ops = operands(sub, args)
        if dry_run(sub, args):
            return
        if sub in ("fetch", "pull"):
            self.moved = True
            dry = spelled(args, "--dry-run")
            self.fetched[repo] = None if dry or spelled(args, "--append", "a") or (sub == "fetch" and spelled(args, "--all", "--multiple", "m")) else ops
            for spec in ops[1:]:
                if ":" in spec:
                    self.written[short_ref(spec.split(":", 1)[1])] = None if dry else (repo, ops[0], spec)
        elif sub == "remote" and "update" in ops:
            self.moved = True
            self.fetched[repo] = None
        elif sub in ("branch", "tag", "update-ref"):
            self.written.update((short_ref(o), None) for o in ops[:1])
        elif sub in ("checkout", "switch"):
            self.switched = True

    def config(self, repo, key):
        return git_out(repo, "config", "--get", key).stdout.strip()

    def full_name(self, repo, name):
        return git_out(repo, "rev-parse", "--symbolic-full-name", "--verify", "-q", name).stdout.strip()

    def named_base(self, ref):
        """True when ref spells the local or origin base, whatever it points at now."""
        return base_spelled(ref, self.names)

    def commit_kind(self, repo, sha, base_named=False):
        """BASE when sha is on a base's first-parent chain and not yet in HEAD.
        base_named: sha was fetched from a branch with a base name, so a descendant of the known base counts too."""
        if is_ancestor(repo, sha, "HEAD"):
            return TOPIC
        for ref in base_refs(repo, self.names):
            if sha in git_out(repo, "rev-list", "--first-parent", ref, "--not", "HEAD").stdout.split() or (base_named and is_ancestor(repo, ref, sha)):
                return BASE
        return TOPIC

    def is_origin(self, repo, remote):
        def url(r):
            p = git_out(repo, "remote", "get-url", r)
            u = re.sub(r"^\w+://", "", p.stdout.strip() if p.returncode == 0 else r)
            return re.sub(r"(\.git)?/*$", "", re.sub(r"^[^@/]+@", "", u).replace(":", "/")).casefold()
        return remote == "origin" or url(remote) == url("origin")

    def spec_kind(self, repo, remote, spec):
        """Kind of what refspec brings from remote."""
        src = spec.lstrip("+").split(":", 1)[0]
        if expands(src) or expands(remote) or "*" in src or src.startswith("refs/tags/"):
            return UNKNOWN
        if remote == ".":
            key = (repo, spec)
            if key in self.resolving:  # the fetch reads what it writes, as in topic:topic: judge the refs as they are now
                return Resolver(self.names).arg_kind(repo, src or "HEAD")
            self.resolving.add(key)
            try:
                return self.arg_kind(repo, src or "HEAD")
            finally:
                self.resolving.discard(key)
        name = re.sub(r"^(refs/)?heads/", "", src)
        if name in ("", "HEAD", "@"):
            return BASE if self.is_origin(repo, remote) and self.named_base(self.full_name(repo, "refs/remotes/origin/HEAD")) else UNKNOWN
        if name in self.names:
            return BASE if self.is_origin(repo, remote) else UNKNOWN
        if re.fullmatch(r"[0-9a-f]{40,64}", name):
            known = git_out(repo, "rev-parse", "--verify", "-q", name + "^{commit}")
            return self.commit_kind(repo, known.stdout.strip()) if known.returncode == 0 else UNKNOWN
        return TOPIC

    def upstream(self, repo):
        """(remote, ref) the current branch pulls from, else None."""
        branch = git_out(repo, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
        remote, ref = (self.config(repo, "branch.%s.%s" % (branch, k)) for k in ("remote", "merge"))
        return (remote, ref) if remote and ref else None

    def fetch_head_kind(self, repo):
        """Kind of FETCH_HEAD: from the fetch in this command, else from every for-merge line of the file, as git merge reads it."""
        if repo in self.fetched:
            ops = self.fetched[repo]
            if ops is None:
                return UNKNOWN
            if len(ops) > 1:
                return worst([self.spec_kind(repo, ops[0], s) for s in ops[1:]])
            up = self.upstream(repo)
            return self.spec_kind(repo, *up) if up and ops in ([], [up[0]]) else UNKNOWN
        path = os.path.join(repo, git_out(repo, "rev-parse", "--git-path", "FETCH_HEAD").stdout.strip())
        if not os.path.isfile(path):
            return TOPIC
        with open(path, encoding="utf-8", errors="replace") as f:
            rows = [line.rstrip("\n").split("\t", 2) for line in f]
        return worst([self.commit_kind(repo, r[0], any(r[2].startswith("branch '%s' of " % n) for n in self.names))
                      for r in rows if len(r) == 3 and not r[1]])

    def arg_kind(self, repo, arg):
        """Kind of one git merge argument."""
        if expands(arg) or arg.startswith(":"):  # :/text finds a commit by its message
            return UNKNOWN
        arg = "@{-1}" if arg == "-" else arg
        if self.switched and arg.startswith("@{-"):
            return UNKNOWN
        root = re.split(r"[~^]|@\{(?=[\dhmy])", arg, maxsplit=1)[0]  # the ref before ~n, ^{commit} or @{n}
        if arg == "FETCH_HEAD" or (root == "FETCH_HEAD" and repo in self.fetched):
            return self.fetch_head_kind(repo)
        full = self.full_name(repo, arg)
        if self.named_base(arg) or self.named_base(full):
            return BASE
        if short_ref(root) in self.written:
            source = self.written[short_ref(root)]
            return self.spec_kind(*source) if source else UNKNOWN
        if self.moved and root and root != arg and self.arg_kind(repo, root) == BASE:
            return BASE
        # the base name on a remote other than origin: judged by its commit, unknown when this command may move it
        remote, _, name = short_ref(full or arg).partition("/")
        tracking = remote in git_out(repo, "remote").stdout.split()
        other_base = tracking and name in self.names
        p = git_out(repo, "rev-parse", "--verify", "-q", arg + "^{commit}")
        if p.returncode != 0:
            return UNKNOWN if self.moved and (other_base or not tracking) else TOPIC
        kind = self.commit_kind(repo, p.stdout.strip(), other_base)
        return UNKNOWN if kind == TOPIC and other_base and self.moved else kind

    def rebases(self, repo, options):
        """True when this pull rebases instead of merging."""
        value = rebase_option(options)
        if value is None:
            branch = git_out(repo, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
            value = self.config(repo, "branch.%s.rebase" % branch) or self.config(repo, "pull.rebase")
        return rebases_with(value)

    def kind(self, repo, sub, args):
        """Kind of everything a merge or pull brings in."""
        if dry_run(sub, args):
            return TOPIC
        parsed = exact(sub, args)
        if parsed is None and sub == "pull":
            return UNKNOWN
        if parsed is None:  # the unknown option may take the only operand, and git then merges the upstream
            return worst([self.arg_kind(repo, a) for a in words_of(args) + ["@{upstream}"]])
        options, ops = parsed
        if is_control(options, ops):
            return TOPIC
        if sub == "merge":
            return worst([self.arg_kind(repo, a) for a in ops or ["@{upstream}"]])
        if self.rebases(repo, options):
            return TOPIC
        if len(ops) > 1:
            return worst([self.spec_kind(repo, ops[0], s) for s in ops[1:]])
        if ops and expands(ops[0]):
            return UNKNOWN
        up = self.upstream(repo)
        return self.spec_kind(repo, *up) if up and ops in ([], [up[0]]) else TOPIC


def git_out(cwd, *args):
    p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=remaining(20))
    return p


def base_merge_sha(cwd, base, landed=()):
    """Return the sha of a merge of base into HEAD within BASE..HEAD, else None. Merges reachable from a ref in landed are left out."""
    p = git_out(cwd, "rev-list", "--merges", "--parents", "HEAD", "--not", base, *landed)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "rev-list failed")
    for line in p.stdout.splitlines():
        sha, *parents = line.split()
        for parent in parents[1:]:
            anc = git_out(cwd, "merge-base", "--is-ancestor", parent, base)
            if anc.returncode == 0:
                return sha
            if anc.returncode != 1:
                raise RuntimeError(anc.stderr.strip() or "merge-base failed")
    return None


def remaining(cap=None):
    """Seconds left before the shared deadline, at most cap; a spent budget makes the next call time out at once."""
    left = max(0.01, DEADLINE[0] - time.monotonic())
    return min(left, cap) if cap else left


def open_pr_numbers(repo, branch):
    """Numbers of open PRs whose head ref is branch; empty when gh fails."""
    try:
        p = subprocess.run(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number"],
                           cwd=repo, capture_output=True, text=True, timeout=remaining(GH_TIMEOUT_S))
        return [int(x["number"]) for x in json.loads(p.stdout)] if p.returncode == 0 else []
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return []


def records_json(cmd, rid):
    """Parsed output of records.py <cmd> rid, else None."""
    try:
        p = subprocess.run(["/usr/bin/python3", RECORDS, cmd, rid], capture_output=True, text=True, timeout=remaining(),
                           env=dict(os.environ, RECORDS_ACTOR=os.environ.get("RECORDS_ACTOR") or "main-merge-guard"))
        return json.loads(p.stdout) if p.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def get_record(rid):
    """The record rid as records.py prints it, else None."""
    rec = records_json("get", rid)
    return rec if isinstance(rec, dict) else None


def names_branch(text, branch, prs):
    """True when text names branch, or #n of one of its open PRs, as a whole word."""
    return bool(re.search(r"(?<![\w./-])%s(?![\w/-]|\.\w)" % re.escape(branch), text)
                or any(re.search(r"#%d(?!\d)" % n, text) for n in prs))


def ruling_gap(rid, evidence, repo, branch):
    """Why rid (with the evidence record for a standing ruling) does not grant this branch a second base merge; empty when it does."""
    if not rid:
        return "%s=<ruling id> is not set" % RULING_VAR
    if not re.fullmatch(r"rul-[A-Za-z0-9._-]+", rid):
        return "%s=%s is not a ruling id (rul-...)" % (RULING_VAR, rid)
    if not branch:
        return "HEAD is detached, so no ruling can name its branch"
    rec = get_record(rid)
    if rec is None:
        return "record %s does not exist or the records store cannot be read" % rid
    if rec.get("kind") != "ruling" or rec.get("status") not in RULING_STATUSES:
        return "record %s is not a ruling with status %s" % (rid, " or ".join(RULING_STATUSES))
    if rec.get("decision") in RULING_REJECT_DECISIONS:
        return "ruling %s carries the decision %s" % (rid, rec.get("decision"))
    data = rec.get("data") or {}
    prs = open_pr_numbers(repo, branch)
    target = "branch %s or %s" % (branch, " or ".join("#%d" % n for n in prs) or "an open PR of it")
    if names_branch("\n".join(str(data.get(k) or "") for k in ("title", "body", "quote")), branch, prs):
        return ""
    if not evidence:
        return ("ruling %s does not name %s; under a standing ruling pass %s=<task id> of the coordinator's evidence record "
                "that names it and cites %s" % (rid, target, EVIDENCE_VAR, rid))
    ev = get_record(evidence) if re.fullmatch(r"task-[A-Za-z0-9._-]+", evidence) else None
    if ev is None or ev.get("kind") != "task":
        return "%s=%s is not a task record in the store; pass the coordinator's evidence record (task-...)" % (EVIDENCE_VAR, evidence)
    hist = records_json("history", evidence)
    if not isinstance(hist, list) or not hist:
        return "the change history of evidence %s cannot be read" % evidence
    actors = [str(e.get("actor")) if isinstance(e, dict) else repr(e) for e in hist]
    others = sorted({a for a in actors if not any(fnmatch.fnmatchcase(a, p) for p in EVIDENCE_ACTORS)})
    if others:
        return "evidence %s was changed by %s; only the coordinator writes merge evidence" % (evidence, ", ".join(others))
    text = "\n".join(str((ev.get("data") or {}).get(k) or "") for k in ("title", "body"))
    if not names_branch(text, branch, prs):
        return "evidence %s does not name %s; pass the evidence record written for this branch" % (evidence, target)
    if not re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(rid), text):
        return "evidence %s does not cite ruling %s; pass the evidence record written under that ruling" % (evidence, rid)
    return ""


VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def expand_var(text, variables):
    """Expand $NAME and ${NAME} from known variables then the environment; None on any other $ or unknown value."""
    out, last = [], 0
    for m in VAR_RE.finditer(text):
        if "$" in text[last : m.start()]:
            return None
        name = m.group(1) or m.group(2)
        val = variables[name] if name in variables else (None if name in ("PWD", "OLDPWD") else os.environ.get(name))
        if val is None:
            return None
        out.append(text[last : m.start()] + val)
        last = m.end()
    return None if "$" in text[last:] or "\x00" in text else "".join(out) + text[last:]


ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
DECL = ("export", "local", "declare", "typeset", "readonly")


def assign(tokens, variables):
    """Remember assignments that stand alone or follow a declaration builtin."""
    items = [t for t in tokens[1:] if not t.startswith("-")] if tokens and tokens[0] in DECL else tokens
    if not items or any(not ASSIGN.match(t) for t in items):
        return
    for t in items:
        name, value = ASSIGN.match(t).group(1, 2)
        variables[name] = None if "\x00" in value else expand_var(value, variables)


def folder(text, cur, unknown, variables, physical=False):
    """Resolve a folder argument from shell variables; return (path, unknown)."""
    val = expand_var(text, variables)
    if val is None:
        return None, True
    val = os.path.expanduser(val)
    if os.path.isabs(val):
        path = val
    elif unknown:
        return None, True
    else:
        path = os.path.join(cur, val)
    return (os.path.realpath(path) if physical else os.path.normpath(path)), False


def base_spelled(ref, names):
    """True when ref spells a base name in any local or origin form."""
    name = re.sub(r"^(refs/)?(heads/|remotes/(?=origin/))", "", ref)
    return (name[len("origin/"):] if name.startswith("origin/") else name) in names


def cd_target(args):
    """Return (target, physical) of cd: $HOME with no operand, the operand with one, else None."""
    ops, end, physical = [], False, False
    for a in args:
        if not end and a == "--":
            end = True
        elif not end and a.startswith("-") and a != "-":
            if not set(a[1:]) <= set("LPe@"):
                return None
            for c in a[1:]:
                if c == "L":
                    physical = False
                elif c == "P":
                    physical = True
        else:
            ops.append(a)
    if not ops:
        return "$HOME", physical
    return (ops[0], physical) if len(ops) == 1 else None


def ff_only(options):
    """True when the last of --ff-only, --ff and --no-ff is --ff-only."""
    value = False
    for name, _ in options:
        if name == "--ff-only":
            value = True
        elif name in ("--ff", "--no-ff"):
            value = False
    return value


def rebase_option(options):
    """Return the value of the last rebase option, None without one."""
    value = None
    for name, val in options:
        if name in ("--rebase", "-r"):
            value = "true" if val is None else val
        elif name == "--no-rebase":
            value = "false"
    return value


def rebases_with(value):
    """True only for a static value that enables rebase."""
    return value.lower() in ("true", "yes", "on", "1", "merges", "m", "interactive", "i")


def unknown_blocks(sub, args, names):
    """True when a merge or pull in an unreadable folder must be refused without the repository."""
    parsed = exact(sub, args)
    if parsed is None:
        return True
    if dry_run(sub, args):
        return False
    options, ops = parsed
    if is_control(options, ops) or ff_only(options) or (sub == "pull" and rebases_with(rebase_option(options) or "")):
        return False
    refs = ops if sub == "merge" else ops[1:]
    dynamic_remote = sub == "pull" and expands("".join(ops[:1]))
    return not refs or dynamic_remote or not all(
        re.fullmatch(r"[A-Za-z0-9_][\w./-]*", r) and not re.fullmatch(r"[0-9a-fA-F]{4,64}", r) and not r.endswith("HEAD") and not base_spelled(r, names)
        for r in refs)


def check(command, cwd):
    """Return a block message, or None to allow."""
    names = bases()
    resolver = Resolver(names)
    cur, unknown = cwd, False
    variables, saved = {"PWD": cwd, "OLDPWD": None}, []
    for seg in segments(command):
        if seg is SUB_BEGIN:
            saved.append((cur, unknown, dict(variables))); continue
        if seg is SUB_END:
            cur, unknown, variables = saved.pop(); continue
        assign(seg, variables)
        env, tokens = split_env(seg)
        if tokens and tokens[0] == "cd":
            target = cd_target(tokens[1:])
            old = None if unknown else cur
            if target is None:
                cur, unknown = None, True
            else:
                arg, physical = target
                if arg == "-":
                    dest = variables.get("OLDPWD")
                    if dest is not None and physical:
                        dest = os.path.realpath(dest)
                    cur, unknown = (dest, False) if dest is not None else (None, True)
                else:
                    cur, unknown = folder(arg, cur, unknown, variables, physical)
            variables["OLDPWD"] = None if unknown or old is None else old
            variables["PWD"] = None if unknown else cur
            continue
        parsed = parse_git(tokens)
        if not parsed:
            continue
        cdir, sub, args = parsed
        base = target_base(sub, (exact(sub, args) or (None, words_of(args)))[1], names) if sub in ("merge", "pull") and not dry_run(sub, args) else None
        repo, repo_unknown = (cur, unknown) if cdir is None else folder(cdir, cur, unknown, variables, True)
        if repo_unknown:
            if sub in ("merge", "pull") and unknown_blocks(sub, args, names):
                return "the folder of this `git %s` cannot be read before the command runs, so it cannot be checked; write out the folder as a path." % sub
            continue
        repo = os.path.realpath(repo)
        try:
            branch = git_out(repo, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
            kind = BASE if base else TOPIC
            # a command word that opens a backtick is nearly always an example in a text, not a command
            if sub in ("merge", "pull") and not base and branch not in names and not tokens[0].startswith("`"):
                kind = resolver.kind(repo, sub, args)
            resolver.note(repo, sub, args)
            refs = base_refs(repo, names) if kind != TOPIC else []
            if branch in names or kind == TOPIC or not (base or refs):
                continue
            hint = ""
            if not base:
                base = short_ref(refs[0])
                # the operands stay out of the message: a remote URL may carry credentials
                hint = "this `git %s` brings in %s: " % (sub, base)
                if kind == UNKNOWN:
                    hint = ("what this `git %s` brings in cannot be told before the command runs, so it counts as a merge of %s. For the base write "
                            "`git merge %s`; for another branch write its name, or run the fetch in a command of its own first. As a base merge: "
                            % (sub, base, base))
            # a merge of the other copy of the base (local against origin) counts too, unless it already landed
            sha = base_merge_sha(repo, base) or next(filter(None, (base_merge_sha(repo, r, [base]) for r in refs)), None)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            # the text of a timeout holds the git arguments, which may include a remote URL
            why = exc if isinstance(exc, RuntimeError) else type(exc).__name__
            print("main-merge-guard: allowed, git check failed: %s" % why, file=sys.stderr)
            continue
        if sha:
            if env.get(ALLOW_VAR) == "1" or os.environ.get(ALLOW_VAR) == "1":
                gap = ruling_gap(env.get(RULING_VAR) or os.environ.get(RULING_VAR, ""),
                                 env.get(EVIDENCE_VAR) or os.environ.get(EVIDENCE_VAR, ""), repo, branch)
                if not gap:
                    continue
                return hint + "%s=1 refused for a second merge of %s at %s: %s" % (ALLOW_VAR, base, sha[:12], gap)
            return hint + ("this branch already merged %s at %s without landing; merge the base only once, at the land "
                    "step just before the push. Land it, or fold it into the tree it conflicts with. To override "
                    "under an Owner ruling that names this branch or its PR, prefix the command with %s=1 %s=<ruling id>; under a "
                    "standing ruling add %s=<task id> of the coordinator's evidence record." % (base, sha[:12], ALLOW_VAR, RULING_VAR, EVIDENCE_VAR))
    return None


def main():
    DEADLINE[0] = time.monotonic() + HOOK_BUDGET_S
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if data.get("tool_name", "Bash") != "Bash":
        return 0
    command = (data.get("tool_input") or {}).get("command") or ""
    if "merge" not in command and "pull" not in command:
        return 0
    try:
        msg = check(command, data.get("cwd") or os.getcwd())
    except Exception as exc:  # noqa: BLE001 - an unexpected error must block, not let the merge through
        msg = "main-merge-guard: refused, the check failed: %s" % type(exc).__name__
    if msg:
        print(msg, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
