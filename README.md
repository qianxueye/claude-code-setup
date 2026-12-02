# claude-code-setup

我自己用的 agent harness 基础配置，放在这里分享给大家。主要是 Claude Code 的主题、面板、hooks，以及把活派给 Codex 的工具。以后和 agent harness 有关的基础插件和配置，都往这个仓库放。

这些是我自己的工作流，拿去用之前请按你的环境改路径、账号和仓库名。文中的 `your-account`、`your-repo`、`project-a` 都是占位符。

## 里面有什么

### 插件 `plugins/`
- `espresso-clawd`：主题。深咖啡色配色，对话背后是会动的 Clawd 插画。
- `glass-panel`：提示框上方一行，显示目录、模型、上下文和费用。
- `codex-runs`：侧栏和状态栏，显示本机 Codex 任务、token 和周限额。
- `.claude-plugin/marketplace.json`：把上面三个插件列成一个本地 marketplace。

### Hooks `hooks/`
- `block-git-stash.py`：拦截 `git stash`。
- `block-gh-body-path.py`：拦截把文件路径当正文发出的 `gh` 命令，并检查 PR 和 issue 文字是否为中文。
- `block-record-files.py`：禁止把报告、笔记之类的文字写进临时目录。
- `chinese-reply-guard.py`、`chinese-narration-guard.py`：检查回复是否为中文、有没有多余的过程旁白。
- `require-remote-review.py`、`require-pre-tag-record.py`：合并和打 tag 之前检查远程审查与记录。
- `subagent-records-context.py`、`project-map-write-guard.sh`：给子 agent 补规则、保护项目地图目录。
- `dispatch-stop-guard.py`：派工 Stop 守卫，由 `chinese-reply-guard.py` 的同一个 Stop 入口调用。会话近期派过活，而监控报告显示有空闲 worker、队列里有待办、已有 `IDLE_MIN` 分钟没派新活时（监控报告过期同样算），拒绝结束这一轮（每次停止只拒绝一次）。
  - 会话由 `note_dispatch()` 登记：在派工前的 hook 或启动器里调用（`codex-local.py run` 已调用）。
  - 在 `DISPATCH_GUARD_STATE_DIR` 下建 `HOLD-DISPATCH` 文件即可停止拦截；周用量到 99% 也会放行。
  - `--heartbeat` 给定时任务用：输出 `OK`，或 `WAKE` 加要唤醒的会话。
  - 路径可用 `DISPATCH_GUARD_STATE_DIR`、`DISPATCH_GUARD_REPORT`、`DISPATCH_GUARD_RATE_FILE`、`DISPATCH_GUARD_LOG` 覆盖。
- `tests/`：hook 的测试，单独能跑。

### 派工给 Codex `tools/` 和 `skills/`
- `codex-local.py`：把任务派给本机或 SSH 节点上的 Codex，之后收报告、提交改动。
  - 每次派工在开始和结束时各写一条运行上报到 `INFLIGHT_EVENTS_DIR`（默认 `~/.cache/inflight/events`），供 inflight 看板的采集器读取；写入失败不影响派工。
- `codex-stall-watch.py`：Codex 卡住时发现并处理。
- `node-check.py`：在空闲的构建节点上跑定向测试、预检和前端检查。节点名用 `NODE_CHECK_NODES`（逗号分隔）、本机名用 `NODE_CHECK_LOCAL` 设定。
  - 每次运行在同步前清理该节点的工作目录：删除闲置超过 `NODE_CHECK_WT_IDLE_HOURS`（默认 12）小时的目录；剩余空间低于 `NODE_CHECK_WT_MIN_FREE_GB`（默认 100）GB 时，从最久未用的开始删。当前运行和其他运行正在用的目录不删。
- `codex-sandbox-deny.py`、`codex-sandbox-deny.txt`：Codex 沙箱不许读的路径清单。
- `skills/codex-local`：告诉 Claude 什么时候、怎么用上面这个工具。
- `skills/board-coordinator`：协调者循环：每轮填满空闲 worker、并行清理积压，直到看板清空。

### 配置 `config/`
- `statusline.py`、`statusline-command.sh`：状态栏。
- `settings.example.json`：主题、状态栏、hooks 和插件启用项的示例，自己合并进 `~/.claude/settings.json`。

### 脚本 `scripts/`
- `check-secrets.sh`：扫密钥、令牌、本机路径和内网地址，pre-commit 和 CI 都会跑。
- `install-hooks.sh`：让这个克隆启用 `.githooks` 里的 pre-commit。

## 安装

```bash
mkdir -p ~/.claude/local-plugins && cp -R plugins/. ~/.claude/local-plugins/
cp hooks/*.py ~/.claude/hooks/
cp tools/*.py tools/codex-sandbox-deny.txt ~/.claude/tools/
cp config/statusline.py ~/.claude/
```

然后把 `config/settings.example.json` 里要的部分合并进你的 `settings.json`。hook 命令默认 `/usr/bin/python3` 和 `~/.claude/...`。

### 按仓库配置结构检查

在 `codex-local.repos.json` 的对应仓库条目里加入 `structure`。`rule_globs` 填相对仓库根目录的 Python 模块路径模式，`static_checks` 按顺序填写命令，每条命令从 `python` 开始。

```json
"structure": {
  "rule_globs": ["tests/checks/*.py", "scripts/checks/check_*.py"],
  "static_checks": [["python", "-m", "pytest", "tests/checks"], ["python", "scripts/checks/check_layout.py"]]
}
```

带 `--base` 的任务从该提交提取模块说明，写入 `structure-rules.log`，并在本机和节点的任务提示里附上检查命令。节点会收到同一份日志。省略 `structure` 即跳过这一步。

用 `codex-local.py static-checks --repo project-a --wt <dir>` 列出命令。加 `--run` 会在该目录依次执行，优先使用 `.venv/bin/python`，否则用 `python3`。输出包含每条命令的退出码和耗时，任一检查失败时命令退出码为 1。

## 本地敏感信息不提交

这个仓库是公开的，只放能分享的东西。下面这些留在本机，不要提交：

- `settings.json`、`settings.local.json`、记忆、历史、会话数据、凭据。
- `codex-local.hosts.json`、`codex-local.repos.json`：里面有节点主机名、代理和本机仓库路径。`codex-local.py` 从 `~/.claude/tools/` 读它们，自己建一份。
- 账号、令牌、密钥、内网地址、本机绝对路径。

提交前会自动扫描，两层都开着：

- 本地：克隆后跑一次 `./scripts/install-hooks.sh`，之后每次 `git commit` 都先跑 `scripts/check-secrets.sh`，有命中就拒绝提交。
- CI：`.github/workflows/secrets.yml` 在每次 push 和 PR 上再跑一遍。本地 hook 可以被 `--no-verify` 跳过，CI 是兜底。

也可以随时手动跑：

```bash
./scripts/check-secrets.sh
```

`.gitignore` 已经挡掉常见的敏感文件名，但它不是保险，以脚本和你自己看 diff 为准。

## 没放进来的

- 绑定我私人服务的 hook 和工具（看板派发、协调器对账、记录库）。
- 体积很大、可以重新生成的 `.claude-plugin/types/claude-code*`。
- `tools/` 下的测试要读上面没公开的两个注册表文件，没有它们跑不起来。

## 许可

MIT
