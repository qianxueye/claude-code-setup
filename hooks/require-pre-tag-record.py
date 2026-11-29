#!/usr/bin/python3
"""PreToolUse guard: refuse a `v*` tag push or `gh release create` to your-account/your-repo without a passing pre-tag record.
Records live in ~/.claude/tools/pre-tag-check/records/<sha>.json; see that directory's README. Fails closed."""
import json
import os
import re
import shlex
import subprocess
import sys

RECORDS_DIR = os.environ.get("PRE_TAG_RECORDS_DIR") or os.path.expanduser("~/.claude/tools/pre-tag-check/records")
SEPARATORS = ";&|()\n"
GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
PUSH_OPTS_WITH_ARG = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
GH_OPTS_WITH_ARG = {"-R", "--repo", "--target", "-t", "--title", "-n", "--notes", "-F", "--notes-file",
                    "--discussion-category", "--notes-start-tag"}
WRAPPER_OPTS_WITH_ARG = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-T", "-R", "-D", "--user", "--group", "--host", "--prompt", "--chroot", "--chdir"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "exec": {"-a"},
    "nice": {"-n", "--adjustment"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
}
WRAPPERS = {"sudo", "builtin", "command", "exec", "env", "nice", "nohup", "time", "timeout", "xcrun"}
HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z_0-9]*)\2")
SHELL_FED = re.compile(r"(^|[\s;&|(/'\"])(ba|z)?sh(\s|$|['\"])")
RAW_PUBLISH = re.compile(r"\bgit\b[^\n;&|]*\bpush\b|\bgh\b[^\n;&|]*\brelease\s+create\b")
TAG_NAME = re.compile(r"^v")
GATED_REPO = re.compile(r"(?:(?:https?|ssh|git)://(?:[^@/]+@)?github\.com(?::\d+)?/|(?:[^@/:]+@)?github\.com:|(?:github\.com/)?)"
                        r"your-account/your-repo")
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z_0-9]*)=(.*)$", re.S)
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z_0-9]*)\}|\$([A-Za-z_][A-Za-z_0-9]*)")
BULK_FLAGS = {"--tags", "--mirror", "--all", "--follow-tags"}


class Refused(Exception):
    pass


def is_gated(url):
    """True when `url` names your-account/your-repo, the only repository whose tags are gated."""
    u = url.strip().lower().rstrip("/")
    return GATED_REPO.fullmatch(u[:-4] if u.endswith(".git") else u) is not None


def looks_like_url(remote):
    return "://" in remote or remote.startswith(("/", "./", "../", "~")) or re.match(r"^[^/:]+:", remote) is not None


def expand(value, variables):
    """`value` with `$NAME`/`${NAME}` replaced from literal assignments, or None when unknown."""
    if value is None or "`" in value or "$" in VARIABLE.sub("", value):
        return None
    names = [a or b for a, b in VARIABLE.findall(value)]
    if any(variables.get(n) is None for n in names):
        return None
    return VARIABLE.sub(lambda m: variables[m.group(1) or m.group(2)], value)


def substitutions(cmd):
    """Bodies of `$( … )` and backtick substitutions outside single quotes."""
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
            depth, inner_quote, j = 1, None, start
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


def split_heredocs(cmd):
    """Command text without heredoc bodies, plus the bodies a shell reads as commands."""
    lines = cmd.split("\n")
    out, shell_bodies, i = [], [], 0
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
                continue
            i = j + 1
            if SHELL_FED.search(line[:m.start()]):
                shell_bodies.append("\n".join(body))
    return "\n".join(out), shell_bodies


def segments(cmd):
    """Simple commands as token lists; raises ValueError on unbalanced quoting."""
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=SEPARATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    out = [[]]
    for token in lexer:
        if token and all(c in SEPARATORS for c in token):
            out.append([])
        else:
            out[-1].append(token)
    return [seg for seg in out if seg]


def git(base, args, cwd, timeout=20):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        proc = subprocess.run(base + args, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


class Context:
    def __init__(self, cwd, variables=None):
        self.cwd = cwd
        self.variables = dict(variables or {})

    def child(self):
        return Context(self.cwd, self.variables)

    def assign(self, toks):
        for t in toks:
            m = ASSIGNMENT.match(t)
            if m:
                literal = "$" not in m.group(2) and "`" not in m.group(2)
                self.variables[m.group(1)] = m.group(2) if literal else None

    def chdir(self, target):
        target = expand(target, self.variables)
        if self.cwd is None or not target or target == "-":
            self.cwd = None
            return
        path = os.path.expanduser(target)
        self.cwd = os.path.normpath(path if os.path.isabs(path) else os.path.join(self.cwd, path))


def strip_wrappers(toks):
    i = 0
    while i < len(toks):
        t = toks[i]
        if re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", t) or t in {"!", "if", "then", "elif", "else", "do", "while", "until", "{"}:
            i += 1
            continue
        name = t.rsplit("/", 1)[-1]
        if name in WRAPPERS:
            with_arg = WRAPPER_OPTS_WITH_ARG.get(name, set())
            i += 1
            while i < len(toks) and toks[i].startswith("-"):
                option = toks[i]
                i += 2 if option in with_arg else 1
                if option == "--":
                    break
            if name == "timeout" and i < len(toks):
                i += 1
            continue
        return toks[i:]
    return []


def scan(cmd, ctx, found):
    """Append every publishing invocation in `cmd` to `found` as (kind, argv, cwd)."""
    cmd, shell_bodies = split_heredocs(cmd)
    for body in shell_bodies:
        scan(body, ctx.child(), found)
    for body in substitutions(cmd):
        scan(body, ctx.child(), found)
    try:
        segs = segments(cmd)
    except ValueError:
        if RAW_PUBLISH.search(cmd):
            raise Refused("已拒绝：命令的引号不配对，门禁无法判断它是否推送 `v*` 标签或创建 release。请改写成引号配对的命令。")
        return
    for seg in segs:
        if all(ASSIGNMENT.match(t) for t in seg):
            ctx.assign(seg)
            continue
        if seg[0] == "export":
            ctx.assign(seg[1:])
            continue
        toks = strip_wrappers(seg)
        if not toks:
            continue
        name = toks[0].rsplit("/", 1)[-1]
        if name in {"cd", "pushd"}:
            ctx.chdir(toks[1] if len(toks) > 1 else os.path.expanduser("~"))
        elif name in {"sh", "bash", "zsh", "eval"}:
            if name == "eval":
                scan(" ".join(toks[1:]), ctx.child(), found)
                continue
            j = 1
            while j < len(toks) and toks[j].startswith("-"):
                if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", toks[j]):
                    if j + 1 < len(toks):
                        scan(toks[j + 1], ctx.child(), found)
                    break
                j += 2 if toks[j] in {"-o", "-O"} else 1
        elif name == "git":
            globals_, j = [], 1
            while j < len(toks) and toks[j].startswith("-"):
                if toks[j] in GIT_OPTS_WITH_ARG and j + 1 < len(toks):
                    globals_ += toks[j:j + 2]
                    j += 2
                else:
                    globals_.append(toks[j])
                    j += 1
            if j < len(toks) and toks[j] == "push":
                found.append(("push", globals_, toks[j + 1:], ctx.cwd, dict(ctx.variables)))
        elif name == "gh" and toks[1:3] == ["release", "create"]:
            found.append(("release", [], toks[3:], ctx.cwd, dict(ctx.variables)))
        elif name == "xargs" and any(t.rsplit("/", 1)[-1] == "git" for t in toks) and "push" in toks:
            raise Refused("已拒绝：`xargs … git push` 的参数在运行时才确定，门禁无法判断是否推送 `v*` 标签。请写出字面的推送命令。")


def git_base(globals_, variables):
    """`git` plus the repository-selecting global options, or None when a value holds an unknown variable."""
    base, i = ["git"], 0
    while i < len(globals_):
        option = globals_[i]
        if option in {"-C", "--git-dir", "--work-tree"} and i + 1 < len(globals_):
            value = expand(globals_[i + 1], variables)
            if value is None:
                return None
            base += [option, os.path.expanduser(value)]
            i += 2
            continue
        if option.startswith(("--git-dir=", "--work-tree=")):
            key, value = option.split("=", 1)
            value = expand(value, variables)
            if value is None:
                return None
            base.append(f"{key}={value}")
        i += 1
    return base


def commit_of(base, cwd, rev, label):
    sha = git(base, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], cwd)
    if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Refused(f"已拒绝：无法在本地仓库解析 {label} 指向的提交（`git rev-parse {rev}^{{commit}}` 失败）。"
                      "门禁按“无法判断”处理。请先在本地创建该标签，并在该仓库目录中执行推送。")
    return sha


def is_local(base, cwd, ref):
    return git(base, ["show-ref", "--verify", "--quiet", ref], cwd) is not None


def expand_tag_keyword(refspecs):
    out, k = [], 0
    while k < len(refspecs):
        if refspecs[k] == "tag" and k + 1 < len(refspecs):
            out.append("refs/tags/" + refspecs[k + 1])
            k += 2
            continue
        out.append(refspecs[k])
        k += 1
    return out


def may_name_v_tag(spec):
    raw = spec[1:] if spec.startswith("+") else spec
    if "$" in raw or "`" in raw:
        return True
    src, dst = raw.split(":", 1) if ":" in raw else (raw, "")
    name = dst or src
    if name.startswith("refs/heads/"):
        name = name[len("refs/heads/"):]
    return name.startswith(("v", "refs/tags/"))


def global_config_pushes_tags(remote):
    for scope in ("--global", "--system"):
        for key in ("push.followTags", f"remote.{remote}.mirror"):
            if git(["git"], ["config", scope, "--bool", key], "/") == "true":
                return True
    return False


def push_targets(globals_, args, cwd, variables):
    """(label, rev) pairs for every `v*` tag this push would publish to your-account/your-repo."""
    positional, flags, i = [], set(), 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positional += args[i + 1:]
            break
        if arg in PUSH_OPTS_WITH_ARG:
            if arg == "--repo" and i + 1 < len(args):
                flags.add("repo=" + args[i + 1])
            i += 2
            continue
        if arg.startswith("--"):
            flags.add(arg.split("=", 1)[0])
        elif arg.startswith("-") and len(arg) > 1:
            flags.update("-" + c for c in arg[1:])
        else:
            positional.append(arg)
        i += 1
    if flags & {"-n", "--dry-run"}:
        return []
    deleting = bool(flags & {"-d", "--delete"})
    remote = positional[0] if positional else next((f[5:] for f in flags if f.startswith("repo=")), None)
    refspecs = expand_tag_keyword(positional[1:])
    if remote is None:
        remote = "origin"
    explicit_tag = bool(flags & BULK_FLAGS) or any(may_name_v_tag(s) for s in refspecs)
    base = git_base(globals_, variables)
    resolvable = (base is not None and cwd is not None and os.path.isdir(cwd)
                  and git(base, ["rev-parse", "--git-dir"], cwd) is not None)
    url = git(base, ["remote", "get-url", "--push", remote], cwd) if resolvable else None
    if url is None and looks_like_url(remote):
        url = remote
    if url is not None and not is_gated(url):
        return []
    if not resolvable:
        if not explicit_tag and not global_config_pushes_tags(remote):
            return []
        raise Refused("已拒绝：无法确定 `git push` 所在的仓库目录（目录或 `-C` 含未知变量、不存在或不是 git 仓库），"
                      "而这次推送可能发布 `v*` 标签。请在仓库目录中直接执行推送。")
    if not refspecs and "--tags" not in flags and "--mirror" not in flags and "--all" not in flags:
        configured = git(base, ["config", "--get-all", f"remote.{remote}.push"], cwd)
        refspecs = expand_tag_keyword(configured.split("\n")) if configured else []
    bulk = None
    if "--tags" in flags or "--mirror" in flags:
        bulk = "--tags" if "--tags" in flags else "--mirror"
    elif git(base, ["config", "--bool", f"remote.{remote}.mirror"], cwd) == "true":
        bulk = f"remote.{remote}.mirror"
    elif "--follow-tags" in flags or (
            "--no-follow-tags" not in flags and git(base, ["config", "--bool", "push.followTags"], cwd) == "true"):
        bulk = "--follow-tags" if "--follow-tags" in flags else "push.followTags"
    targets = []
    for spec in refspecs:
        if deleting:
            continue
        raw = spec[1:] if spec.startswith("+") else spec
        src, dst = (raw.split(":", 1) + [None])[:2] if ":" in raw else (raw, None)
        if dst is not None and not src:
            continue
        if "*" in raw:
            if "refs/tags/" in raw or raw.startswith("v"):
                bulk = bulk or spec
            continue
        if "$" in raw or "`" in raw:
            raise Refused(f"已拒绝：推送的 refspec `{spec}` 含未展开的变量，门禁无法判断是否推送 `v*` 标签。请写出字面的标签名。")
        name = dst if dst is not None else src
        short = name[len("refs/tags/"):] if name.startswith("refs/tags/") else name
        if name.startswith("refs/tags/"):
            if TAG_NAME.match(short):
                targets.append((short, src))
            continue
        if name.startswith("refs/") or not TAG_NAME.match(short):
            continue
        if dst is None:
            if is_local(base, cwd, "refs/tags/" + src) or not is_local(base, cwd, "refs/heads/" + src):
                targets.append((short, "refs/tags/" + src if is_local(base, cwd, "refs/tags/" + src) else src))
        elif not (src.startswith("refs/heads/") or (
                is_local(base, cwd, "refs/heads/" + src) and not is_local(base, cwd, "refs/tags/" + src))):
            targets.append((short, src))
    if bulk is not None:
        targets += bulk_targets(base, cwd, remote, bulk)
    return [(label, commit_of(base, cwd, rev, f"标签 `{label}`")) for label, rev in targets]


def bulk_targets(base, cwd, remote, how):
    """Local `v*` tags the remote lacks; a bulk push may publish any of them."""
    local = git(base, ["for-each-ref", "--format=%(refname:short)", "refs/tags/v*"], cwd)
    names = [n for n in (local or "").split("\n") if n]
    if not names:
        return []
    listing = git(base, ["ls-remote", "--tags", "--refs", remote], cwd, timeout=40)
    if listing is None:
        raise Refused(f"已拒绝：`{how}` 会推送本地的 `v*` 标签，门禁无法读取远端 `{remote}` 的标签列表来判断推送哪些。"
                      "请按名字推送单个标签：`git push origin vX.Y.Z`。")
    remote_tags = {line.split("refs/tags/", 1)[1] for line in listing.split("\n") if "refs/tags/" in line}
    return [(n, "refs/tags/" + n) for n in names if n not in remote_tags]


def release_targets(args, cwd, variables):
    tag, repo, i = None, None, 0
    while i < len(args):
        arg = args[i]
        if arg in {"-R", "--repo"}:
            repo = args[i + 1] if i + 1 < len(args) else ""
        elif arg.startswith("--repo="):
            repo = arg.split("=", 1)[1]
        if arg in GH_OPTS_WITH_ARG:
            i += 2
            continue
        if not arg.startswith("-") and tag is None:
            tag = arg
        i += 1
    if repo is not None:
        known = expand(repo, variables)
        if known is not None and not is_gated(known):
            return []
    in_repo = cwd is not None and os.path.isdir(cwd) and git(["git"], ["rev-parse", "--git-dir"], cwd) is not None
    if repo is None and in_repo:
        remotes = git(["git"], ["remote", "-v"], cwd) or ""
        if not any(is_gated(line.split()[1]) for line in remotes.split("\n") if len(line.split()) > 1):
            return []
    if not tag or "$" in tag or "`" in tag:
        raise Refused("已拒绝：`gh release create` 没有写出字面的标签名，门禁无法判断发布的是哪个提交。")
    if not in_repo:
        raise Refused("已拒绝：`gh release create` 不在 git 仓库目录中执行，门禁无法解析标签指向的提交。请在仓库目录中执行。")
    if not is_local(["git"], cwd, "refs/tags/" + tag):
        raise Refused(f"已拒绝：本地没有标签 `{tag}`。`gh release create` 会在远端新建标签，门禁无法核对它的提交。"
                      "请先在本地创建并按名字推送该标签，再创建 release。")
    return [(tag, commit_of(["git"], cwd, "refs/tags/" + tag, f"标签 `{tag}`"))]


def check_record(label, sha):
    path = os.path.join(RECORDS_DIR, f"{sha}.json")
    where = f"标签 `{label}` 指向的提交 {sha[:12]}"
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        raise Refused(f"已拒绝：{where} 没有发布前检查记录（{path}）。缺少：本地走查、台账检查、用户截图确认。"
                      "先运行 ~/.claude/tools/pre-tag-check/walk。") from None
    except (OSError, ValueError) as exc:
        raise Refused(f"已拒绝：{where} 的检查记录无法读取（{type(exc).__name__}）。") from None
    if not isinstance(record, dict) or record.get("sha") != sha:
        raise Refused(f"已拒绝：{path} 的 `sha` 字段与 {where} 不一致。")
    if record.get("walk") != "PASS":
        raise Refused(f"已拒绝：{where} 的本地走查结果是 `{record.get('walk')}`，不是 PASS。缺少：通过的本地走查。")
    ledger = record.get("ledger") if isinstance(record.get("ledger"), dict) else {}
    hanging = ledger.get("hanging")
    if not ledger.get("path") or not isinstance(hanging, int) or isinstance(hanging, bool) or hanging < 0:
        raise Refused(f"已拒绝：{where} 的记录缺少台账检查结果（`ledger.path` 与整数 `ledger.hanging`）。缺少：台账检查。")
    deferred = ledger.get("deferred_by_owner") or []
    if hanging and (not isinstance(deferred, list) or len([d for d in deferred if str(d).strip()]) < hanging):
        raise Refused(f"已拒绝：{where} 的台账有 {hanging} 项已批准未完成，只有 {len(deferred) if isinstance(deferred, list) else 0} 项"
                      "列出了用户同意延后的评论 id。缺少：每个悬挂项的用户延后评论 id。")
    confirmation = record.get("owner_confirmation") if isinstance(record.get("owner_confirmation"), dict) else {}
    if not all(str(confirmation.get(key) or "").strip() for key in ("quote", "at", "where")):
        raise Refused(f"已拒绝：{where} 的记录缺少用户对截图的确认（`owner_confirmation` 的 quote、at、where）。缺少：用户截图确认。")


def check_followups():
    """Refuse while a merge-train followups row is unclassified or its necessary fix is pending; fails closed."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "tools"))
        try:
            import train_followups
        finally:
            sys.path.pop(0)
        text = train_followups.refusal(train_followups.row_states())
    except Exception as exc:
        raise Refused("已拒绝：无法读取合并脚本放行的审查发现的状态（%s），门禁按“无法判断”处理。" % (str(exc)[:100] or type(exc).__name__)) from None
    if text:
        raise Refused(text)


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if data.get("tool_name") != "Bash":
        return
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if "push" not in cmd and "release" not in cmd:
        return
    try:
        found, gated = [], False
        scan(cmd, Context(data.get("cwd") or os.getcwd()), found)
        for kind, globals_, args, cwd, variables in found:
            targets = (push_targets(globals_, args, cwd, variables) if kind == "push"
                       else release_targets(args, cwd, variables))
            for label, sha in targets:
                check_record(label, sha)
            gated = gated or bool(targets)
        if gated:
            check_followups()
    except Refused as refusal:
        print(str(refusal), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
