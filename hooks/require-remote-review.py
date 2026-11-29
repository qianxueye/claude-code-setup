#!/usr/bin/python3
"""PreToolUse guard: refuse `gh pr merge` on gated GitHub accounts unless remote-codex-review reviewed the PR head.
Allowed: verdict=clean, or verdict=findings with every review thread resolved. Fails closed on any lookup error."""
import json
import os
import re
import shlex
import subprocess
import sys

GATED = tuple(a.strip().casefold() for a in os.environ.get("REMOTE_REVIEW_GATE_ACCOUNTS", "OTHER_ORG").split(",") if a.strip())
BOT = "remote-codex-review"
MERGE = re.compile(r"(?:^|[\s;&|(])gh\s+pr\s+merge\b([^;&|\n]*)")
API_MERGE = re.compile(r"(?:^|[\s;&|(])gh\s+api\b[^;&|\n]*?/repos/([^/\s]+)/([^/\s]+)/pulls/(\d+)/merge\b")
MARK = re.compile(r"<!--\s*remote-codex-review\s+head=([0-9a-f]{7,40})\s+verdict=([a-z]+)")
REPO_URL = re.compile(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?(?:/|$)")


def refuse(message):
    print(message, file=sys.stderr)
    sys.exit(2)


def gh(args, cwd):
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=45, cwd=cwd or None)
    except (OSError, subprocess.TimeoutExpired) as exc:
        refuse(f"已拒绝：门禁无法读取 PR（gh {' '.join(args[:2])}）：{exc}")
    if proc.returncode:
        refuse(f"已拒绝：门禁无法读取 PR（gh {' '.join(args[:2])} 退出码 {proc.returncode}）：{proc.stderr.strip()[:300]}")
    return proc.stdout


def normalize_repo(value):
    match = REPO_URL.search(value or "") or re.search(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", value or "")
    return f"{match.group(1)}/{match.group(2)}" if match else value


def repo_from_cwd(cwd):
    try:
        proc = subprocess.run(["git", "-C", cwd or ".", "remote", "get-url", "origin"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = REPO_URL.search(proc.stdout.strip()) if proc.returncode == 0 else None
    return f"{match.group(1)}/{match.group(2)}" if match else None


def gate(repo, selector, cwd, flags):
    if repo.split("/")[0].casefold() not in GATED:
        return
    if "--admin" in flags:
        refuse("已拒绝：`--admin` 绕过分支规则。规则：受门禁仓库只能在 remote-codex-review 审查通过后正常合并。")
    if "--auto" in flags:
        refuse("已拒绝：`--auto` 会在以后的 head 上自动合并，跳过审查标记检查。规则：等当前 head 的审查标记出来后再执行 `gh pr merge`。")
    view = ["pr", "view", *( [selector] if selector else [] ), "-R", repo, "--json", "number,headRefOid,reviews"]
    data = json.loads(gh(view, cwd))
    head, number = data["headRefOid"], data["number"]
    verdict = None
    for review in data.get("reviews") or []:
        if (review.get("author") or {}).get("login") != BOT:
            continue
        match = MARK.search(review.get("body") or "")
        if match and head.startswith(match.group(1)):
            verdict = match.group(2)
    if verdict is None:
        refuse(f"已拒绝：{repo}#{number} 当前 head {head[:12]} 没有 remote-codex-review 的审查标记。"
               "规则：受门禁仓库的每个待合并 head 都要有该 App 的审查。等审查发出；超过 30 分钟未到，先查 sp1 的服务状态。")
    if verdict == "clean":
        return
    if verdict == "findings":
        owner, name = repo.split("/", 1)
        query = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)"
                 "{reviewThreads(first:100){nodes{isResolved}}}}}")
        out = json.loads(gh(["api", "graphql", "-f", f"query={query}", "-F", f"o={owner}", "-F", f"r={name}", "-F", f"n={number}"], cwd))
        nodes = out["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
        unresolved = sum(1 for thread in nodes if not thread.get("isResolved"))
        if unresolved:
            refuse(f"已拒绝：{repo}#{number} head {head[:12]} 审查结论为 findings，仍有 {unresolved} 个未解决的审查线程。"
                   "规则：每条发现在原线程回复并解决后才能合并。")
        return
    refuse(f"已拒绝：{repo}#{number} head {head[:12]} 的审查标记 verdict={verdict}，审查没有完成。"
           "规则：等 sp1 重新审查并发出 clean 或 findings 的标记后再合并。")


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if data.get("tool_name") != "Bash":
        return
    cmd = (data.get("tool_input") or {}).get("command") or ""
    cwd = data.get("cwd")
    for match in MERGE.finditer(cmd):
        try:
            args = shlex.split(match.group(1))
        except ValueError:
            args = [re.sub(r"[^\w./:@#=-]", "", token) for token in match.group(1).split()]
        repo, selector, flags, i = None, None, [], 0
        while i < len(args):
            arg = args[i]
            if arg in ("-R", "--repo") and i + 1 < len(args):
                repo, i = args[i + 1], i + 2
                continue
            if arg.startswith("--repo="):
                repo = arg.split("=", 1)[1]
            elif arg.startswith("-"):
                flags.append(arg)
            elif selector is None:
                selector = arg
            i += 1
        repo = normalize_repo(repo) if repo else (normalize_repo(selector) if selector and "github.com" in selector else repo_from_cwd(cwd))
        if repo and "$" in repo:
            refuse("已拒绝：`-R` 的值含未展开的变量，门禁读不到仓库名。请在命令里写出字面的 `-R owner/repo`。")
        if not repo or "/" not in repo:
            refuse("已拒绝：无法确定 `gh pr merge` 的目标仓库（当前目录不是 git 仓库）。请加 `-R owner/repo`。")
        gate(repo, selector, cwd, flags)
    for match in API_MERGE.finditer(cmd):
        gate(f"{match.group(1)}/{match.group(2)}", match.group(3), cwd, [])


if __name__ == "__main__":
    main()
