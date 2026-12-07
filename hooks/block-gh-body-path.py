#!/usr/bin/python3
"""PreToolUse guard for gh text commands: refuse `-f body=@file`, PR or issue text with no Chinese, and direct PR creation in the repositories listed in the config.

Chinese rule; only repositories outside the user's accounts (your-account, your-org) are not checked.
"""
import json
import os
import re
import shlex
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
SEPARATORS = ";&|()`\n"
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
API_PULLS_PATH = re.compile(r"^/?repos/([^/\s]+/[^/\s]+)/pulls(?:\?.*)?$")
API_METHOD_FLAG = re.compile(r"^(?:-X|--method)(?:=?(\w+))?$", re.I)
API_WRITE_FLAG = re.compile(r"^(?:-f|-F|--field|--raw-field|--input)(?:=|$)|^-[fF]\S")
CD_TARGET = re.compile(r"""(?:^|[\s;&|(])cd\s+("[^"]+"|'[^']+'|\S+)""")
CONFIG = os.environ.get("PR_OPENING_CONFIG") or os.path.expanduser("~/.claude/hooks/block-gh-body-path.json")


class ConfigError(Exception):
    pass


def pr_open_config():
    """Return (gated repo slugs, ruling id); a missing file gates nothing, a broken one raises ConfigError."""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError) as e:
        raise ConfigError("%s: %s" % (CONFIG, e))
    repos = data.get("pr_open_repos", []) if isinstance(data, dict) else None
    ruling = data.get("pr_open_ruling", "") if isinstance(data, dict) else None
    if not (isinstance(repos, list) and all(isinstance(r, str) for r in repos) and isinstance(ruling, str)):
        raise ConfigError("%s: expected an object with a list pr_open_repos and a string pr_open_ruling" % CONFIG)
    return [slug_of(r) for r in repos], ruling


def slug_of(text: str) -> str:
    """Return the lower-case owner/name tail of a repository URL or slug, or an empty string."""
    parts = [x for x in re.split(r"[/:]", re.sub(r"\.git/?$", "", text.strip().rstrip("/"))) if x]
    return "/".join(parts[-2:]).lower() if len(parts) >= 2 else ""


def needs_chinese(cmd: str) -> bool:
    if FOREIGN_REPO.search(cmd):
        return False
    if GH_TEXT_COMMAND.search(cmd) and TEXT_FLAG.search(cmd):
        return True
    return bool(GH_API.search(cmd) and (API_BODY.search(cmd) or GRAPHQL_BODY.search(cmd)))


def literal(value: str) -> str:
    """Return value unless the shell would still expand it, in which case the repository is unknown."""
    return "" if re.search(r"[$`]", value) else value


def segments(cmd: str):
    """Yield the token list of each simple command in cmd, split on ; && || | newlines and subshell marks."""
    try:
        lex = shlex.shlex(cmd.replace("\\\n", " "), posix=True, punctuation_chars=SEPARATORS)
        lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
        tokens = list(lex)
    except ValueError:
        for part in re.split(r"[;&|()`\n]+", cmd):
            try:
                yield shlex.split(part)
            except ValueError:
                yield part.split()
        return
    seg = []
    for t in tokens:
        if t and all(c in SEPARATORS for c in t):
            if seg:
                yield seg
            seg = []
        else:
            seg.append(t)
    if seg:
        yield seg


def pr_creations(cmd: str, env=None, depth=0):
    """Return (named repo slug or '', GH_REPO slug or '', api endpoint has placeholder) for each PR creation in cmd."""
    env = dict(env or {})
    found = []
    for seg in segments(cmd):
        at = next((i for i, t in enumerate(seg) if os.path.basename(t) == "gh"), None)
        if at is None:
            if seg[0] == "export":
                env.update(t.partition("=")[::2] for t in seg[1:] if ASSIGNMENT.match(t))
            if depth < 3:
                for t in seg[1:]:
                    if "gh" in t and re.search(r"\s", t):
                        found += pr_creations(t, env, depth + 1)
            continue
        local = dict(env)
        local.update(t.partition("=")[::2] for t in seg[:at] if ASSIGNMENT.match(t))
        rest = seg[at:]
        args, gh_repo = rest[1:], slug_of(literal(local.get("GH_REPO", "")))
        named = ""
        for j, t in enumerate(args):
            m = re.match(r"^(?:--repo=|-R=?)(\S+)$", t) if t not in ("-R", "--repo") else None
            value = m.group(1) if m else (args[j + 1] if t in ("-R", "--repo") and j + 1 < len(args) else "")
            if slug_of(literal(value)):
                named = slug_of(value)
        if args[:1] == ["pr"]:
            sub = []
            skip = False
            for t in args[1:]:
                if skip:
                    skip = False
                elif t in ("-R", "--repo"):
                    skip = True
                elif not t.startswith("-"):
                    sub.append(t)
                    break
            if sub and sub[0] in ("create", "new"):
                found.append((named, gh_repo, False))
        elif args[:1] == ["api"]:
            endpoint = next((m for m in (API_PULLS_PATH.match(t) for t in args[1:]) if m), None)
            if not endpoint:
                continue
            methods = []
            for j, t in enumerate(args[1:], 1):
                m = API_METHOD_FLAG.match(t)
                value = m.group(1) or (args[j + 1] if j + 1 < len(args) else "") if m else ""
                if value:
                    methods.append(value.upper())
            writes = any(API_WRITE_FLAG.match(t) for t in args[1:])
            if (methods[-1] == "POST") if methods else writes:
                path_repo = endpoint.group(1)
                unknown = "{" in path_repo or literal(path_repo) == ""
                found.append(("" if unknown else slug_of(path_repo), gh_repo, unknown))
    return found


def creates_pr(cmd: str) -> bool:
    """True for `gh pr create` and for a `gh api` call that writes to a repository's /pulls endpoint."""
    return bool(pr_creations(cmd))


def clone_slugs(dirs):
    for d in dirs:
        url = subprocess.run(["git", "-C", d, "remote", "get-url", "origin"], capture_output=True, text=True).stdout
        if slug_of(url):
            yield slug_of(url)


def in_gated_clone(dirs, slugs) -> bool:
    return any(s in slugs for s in clone_slugs(dirs))


def pr_create_verdict(cmd: str, cwd: str = ""):
    """Return a refusal text for a direct PR creation aimed at a gated repository, else None."""
    creations = pr_creations(cmd)
    if not creations:
        return None
    try:
        slugs, ruling = pr_open_config()
    except ConfigError as e:
        return "PR-opening gate config is unusable, so PR creation is refused until it is fixed: %s" % e
    if not slugs:
        return None
    where = cwd or os.getcwd()
    dirs = [where] + [os.path.join(where, os.path.expanduser(d.strip("\"'"))) for d in CD_TARGET.findall(cmd)]
    for named, gh_repo, _placeholder in creations:
        target = named or gh_repo
        if (target in slugs) if target else in_gated_clone(dirs, slugs):
            return "Open PRs only with collect-to-pr.py --new (%s)" % ruling
    return None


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
