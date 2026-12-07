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
- `work-owed-guard.py`：欠账 Stop 守卫，见下文「欠账 Stop 守卫」。
- `tests/`：hook 的测试，单独能跑。

### 派工给 Codex `tools/` 和 `skills/`
- `codex-local.py`：把任务派给本机或 SSH 节点上的 Codex，之后收报告、提交改动。
  - 每次派工在开始和结束时各写一条运行上报到 `INFLIGHT_EVENTS_DIR`（默认 `~/.cache/inflight/events`），供 inflight 看板的采集器读取；写入失败不影响派工。
- `work-owed-watch.py`、`work_sources/gh_queue.py`：欠账守卫的报告生成器和一个示例工作来源（`gh` 加队列文件）。
- `wave.py`：wave 的分拣、集成、验证和状态，见下文「Wave」。`codex-local.py run --wave <id>` 把运行登记为成员。
- `codex-stall-watch.py`：Codex 卡住时发现并处理。
- `node-check.py`：在空闲的构建节点上跑定向测试、预检和前端检查。节点名用 `NODE_CHECK_NODES`（逗号分隔）、本机名用 `NODE_CHECK_LOCAL` 设定。
  - 每次运行在同步前清理该节点的工作目录：删除闲置超过 `NODE_CHECK_WT_IDLE_HOURS`（默认 12）小时的目录；剩余空间低于 `NODE_CHECK_WT_MIN_FREE_GB`（默认 100）GB 时，从最久未用的开始删。当前运行和其他运行正在用的目录不删。
- `codex-sandbox-deny.py`、`codex-sandbox-deny.txt`：Codex 沙箱不许读的路径清单。
- `skills/codex-local`：告诉 Claude 什么时候、怎么用上面这个工具。
- `skills/board-coordinator`：协调者循环：每轮填满空闲 worker、并行清理积压，直到看板清空。

### 配置 `config/`
- `statusline.py`、`statusline-command.sh`：状态栏。
- `work-owed.example.json`：欠账守卫的配置示例。
- `wave.example.json`：`wave.py` 的配置示例。
- `settings.example.json`：主题、状态栏、hooks 和插件启用项的示例，自己合并进 `~/.claude/settings.json`。

### 脚本 `scripts/`
- `check-secrets.sh`：扫密钥、令牌、本机路径和内网地址，pre-commit 和 CI 都会跑。
- `install-hooks.sh`：让这个克隆启用 `.githooks` 里的 pre-commit。

## 安装

```bash
mkdir -p ~/.claude/local-plugins ~/.claude/hooks ~/.claude/tools && cp -R plugins/. ~/.claude/local-plugins/
cp hooks/*.py ~/.claude/hooks/
cp tools/*.py tools/codex-sandbox-deny.txt ~/.claude/tools/
cp -R tools/work_sources ~/.claude/tools/
mkdir -p ~/.claude/work-owed/runs && cp -n config/work-owed.example.json ~/.claude/work-owed/config.json
cp -n config/wave.example.json ~/.claude/tools/wave.json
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

## 欠账 Stop 守卫

会话停下之前，检查它名下有没有超期未动的工作项，有就拒绝结束这一轮。

### 设计

- 工作项：已结束但没收的运行、停滞的 PR、没推送的分支、没有队列行的遗留分支、等协调者回答的队列项。每个工作项只有一个负责人（角色或会话 id）。
- 释放：只有守卫自己能核实的状态变化才释放一项：提交或推送、合并、关闭、标记 ready、新的 head、分支被删、运行开始或退役。消息、队列备注、台账行都不释放。
- 交接：运行目录里的 `CLAIMED` 文件写入新负责人，阻拦随之转给新负责人。负责人在停止时即时解析，不读报告里旧的标注。
- 等待：`[wait]` 行只在依赖未解决时有效（依赖是开着的 PR、没标 done 的队列行；PR 状态读不到时按未解决处理）。`[later]` 行引用一个有效的 `ruling:<id>` 时，其分支被搁置。
- 上限：一轮内拒绝超过 `refusal_cap` 次后放行这次停止，但该项标为已升级，之后每一轮停止都会再次被拒绝，直到它动起来。计数写不进去时，同一轮的续停直接放行，新的一轮仍然拒绝。
- 读取失败不丢项：来源某个采集器失败时，报告保留它上一轮的项并标 `unverified`，在 `suppressed` 里列出。
- 可见性：报告里的 `suppressed` 列出所有被隐藏的项和原因，`escalations` 列出所有升级项。
- 年龄：从首次看到起算（`age_min`），`minutes` 是来源报告的距上次动作的时间。
- 未知不放行：`gh` 或 `git` 读取失败时来源返回 `None` 或 `0`，该项保持阻拦。守卫自身异常时放行并记入 `guard-errors.log`，报告列在 `suppressed`。

### 文件

- `hooks/work-owed-guard.py`：Stop hook。`--role NAME` 把当前会话（`CLAUDE_CODE_SESSION_ID`）登记为角色 NAME。
- `tools/work-owed-watch.py`：按定时（5 到 15 分钟）运行，调用工作来源，写出报告。`--report` 只打印，不写状态。
- `tools/work_sources/gh_queue.py`：示例工作来源。
- `config/work-owed.example.json`：配置示例，复制为 `~/.claude/work-owed/config.json`，或用 `WORK_OWED_CONFIG` 指定路径。

### 配置（都是普通配置，有默认值）

`state_dir`、`report`、`runs_dir`、`source`、`fallback_role`、`routing`（按工作项类型分发：`rules` 里 `match` 文字出现在路由键中则用该 `role`，否则用 `default`）、`refusal_cap`（3，一轮内最多拒绝的次数）、`stop_budget_s`（20，一次停止用于核实的总时间，超出的项按「无法核实」拒绝而不是放行）、`report_stale_min`（40）、`branch_min_age_min`（60，分支和遗留项从首次看到起算）、`seen_keep_min`（45）。示例来源的 `gh_queue` 段：`repo`、`clone`、`queue_file`、`rulings_file`、`stale_pr_min`、`unpushed_min`、`uncollected_min`、`run_start_grace_min`、`gh_budget_s`（8）、`git_budget_s`（5）。

守卫在停止时会调用来源的 `pr_state`、`branch_tip`、`branch_activity`。这些调用的超时之和要明显小于 hook 超时（示例为 30 秒），否则 hook 被杀掉就无法拒绝。

`state_dir` 下的开关文件：`ENFORCE-ON` 存在时才真正拒绝（缺失时只写日志 `would-refuse`）；`HOLD` 存在时暂停全部拒绝。

### 工作来源接口

`source` 指向一个 Python 文件，里面的 `Source(cfg)` 提供：

- `collect(now)`：返回 `{"items": [...], "suppressed": [(规则, 项)], "failed": [采集器名]}`。项含 `id`、`kind`（`run`、`pr`、`branch`、`leftover`、`wait`）、`minutes`、`branch`、`sha`、`pr`、`head`、`draft`、`busy`、`owner_hint`、`route_key`、`next`。
- `pr_state(number)`：`{"state": "OPEN"|"CLOSED", "isDraft", "headRefOid"}`，未知返回 `None`。
- `branch_tip(branch)`：sha；分支已不存在返回 `""`；未知返回 `None`。
- `branch_activity(branch)`：最新提交或推送的 epoch 秒，未知返回 `0`。

示例来源读取的队列文件，每行一项：`<id>. [<标记> <目标>] {k=v} <时间> (<角色>): <备注> | <更早的备注>`。标记为 `run`、`wait`、`ask`（等协调者回答）、`later`、`done`；目标是 `#N`（PR）或别的行 id。运行目录 `runs_dir/<名字>/` 里：`run-meta.json` 含 `branch`、`started`、`ended_at`（epoch 秒）；`CLAIMED` 写当前负责人，交接就是改写它；`RETIRED` 或 `STOPPED` 表示这次运行已退役。

示例来源没有做的事：不设置 `busy`（守卫支持，来源可自行设置）；`[wait]` 只搁置分支，不搁置 PR；没有唤醒、心跳、合并队列搁置和运行事件上报。

### 运行前必须具备

- 已登录的 `gh`（`gh auth status` 通过），以及 `gh_queue.repo` 对应仓库的本地克隆 `gh_queue.clone`。
- 配置文件 `~/.claude/work-owed/config.json`（或 `WORK_OWED_CONFIG`）：`repo`、`clone`、`queue_file`、`runs_dir` 要改成自己的值；`rulings_file` 可选，不存在即没有有效裁定。
- 队列文件 `queue_file` 和运行目录 `runs_dir`（安装命令已建好 `runs`，队列文件由你维护）。
- 每个会话的环境变量 `CLAUDE_CODE_SESSION_ID`，并已用 `--role` 登记角色；没有登记会话的角色，其项落到 `fallback_role`。
- 报告生成器已运行过一次（守卫只读报告），并在 `state_dir` 建了 `ENFORCE-ON`（不建则只写日志）。

### 注册

```json
{
  "hooks": {
    "Stop": [
      {"hooks": [{"type": "command", "command": "/usr/bin/python3 $HOME/.claude/hooks/work-owed-guard.py", "timeout": 30}]}
    ]
  }
}
```

每个会话在开始时运行一次 `python3 ~/.claude/hooks/work-owed-guard.py --role <角色名>`。报告生成器用 cron 或 launchd 定时运行 `python3 ~/.claude/tools/work-owed-watch.py`。测试：`python3 -m pytest hooks/tests/test_work_owed.py`。

## Wave

一次分拣选出所有就绪的队列项，从同一个基础提交并行开发。成员分支在 wave 收尾前不推送；收尾时整批集成一次、验证一次，然后一起发布。

### 流程

1. `wave.py open`：读队列文件，选出就绪项，记录基础提交（先 fetch，默认取 `<remote>/<main>`）和收尾期限。已有开放 PR 的项直接成为成员，其余列为待派。
2. 派工：`codex-local.py run <task> --repo <repo_key> --base <基础提交> --branch <分支> --wave <id> [--item <队列项>]`。`--base` 解析出的提交必须等于 wave 的基础提交，运行启动后自动登记为成员。没有 Codex 运行的分支用 `wave.py add` 登记，用 `wave.py mark --branch <分支> --ended` 标记结束。
3. 收尾 `wave.py close <id>`：所有成员运行都已结束，或开启后已满 `close_after_h` 小时，才能收尾。到期仍在运行的成员移出 wave，按普通规则处理。`--dry-run` 用 `git merge-tree` 预演合并顺序和冲突，不写任何引用或工作树。
   - 带迁移的成员先合，按迁移链排序：先把链上前一个成员合进来，再运行 `migrations.rechain` 重新编号。
   - 所有成员按顺序合进基础提交上的集成引用 `refs/waves/<id>/integration`。只在 `generated_files` 上冲突时取本方并运行 `regenerate`；其他冲突的成员不进集成。全部合完后再运行一次 `regenerate`。
4. 验证 `wave.py verify <id>`（`close` 不带 `--no-verify` 时接着运行）：在集成提交的临时工作树里运行 `verify.command`。失败按成员归因；修好成员分支后重新 `close`，再用 `verify --delta` 只重跑上次失败的部分。通过时记录各成员的 head，并在 git 公共目录的 `pass_marker_dir` 下为每个 head 写一个标记。
5. 发布：按集成顺序把成员发布成 PR，迁移链上的成员叠在链上前一个成员上。`wave.py passed-heads` 列出验证通过覆盖的 PR head，供合并队列整批合并。

### 欠账规则

`hooks/work-owed-guard.py` 对 wave 成员分支放宽欠账：wave 收尾（最晚为收尾期限）后再过 `grace_min` 分钟，成员分支才算欠账。wave 状态或配置读不出时，按原来的 `branch_min_age_min` 规则判断。`work-owed-watch.py` 的报告在 `suppressed` 里写明分支属于哪个 wave、从何时起欠账。

### 配置

`WAVE_CONFIG`（默认 `~/.claude/tools/wave.json`），示例见 `config/wave.example.json`。下面的时长和数量都是普通配置：

- `repo_key`：成员运行用的 codex-local 仓库键。`clone`：集成用的本地克隆（`WAVE_REPO` 可覆盖）。`remote`、`main`：默认 `origin`、`main`。
- `wave_dir`：状态目录，每个 wave 一个 JSON 文件（`WAVE_DIR` 可覆盖）。
- `close_after_h`（4）：开启多久后到收尾期限。`grace_min`（240）：收尾后多久成员分支开始算欠账。
- `queue_file`、`gh_repo`、`ready_marks`（`["next"]`）：分拣来源，见下面「就绪」。不设 `queue_file` 时跳过分拣，成员只经 `run --wave` 或 `wave.py add` 加入。
- `generated_files`、`regenerate`：生成文件清单和重新生成命令（参数数组，在集成工作树里运行）。
- `migrations`：`dir`（Alembic 风格，文件里有 `revision` 和 `down_revision`）、`rechain`（参数数组，`{wt}` 和 `{base}` 换成成员工作树和链上父提交）、`heads_check`（集成后检查迁移只有一个 head）。不设即不按迁移排序。
- `verify`：`command`（参数数组）、`timeout_s`（10800，一次完整验证的时间预算）、`env`（额外的环境变量）。
- `pass_marker_dir`（`targeted-ok`；设为 `""` 不写标记）、`sign_commits` 和 `git_signed`（成员分支上的合并和重新编号提交是否签名、用哪个 git 包装）、`commit_trailer`。
- `risks`（`money`、`stop`、`security`）：标了风险的成员只能带一个队列项，单独成 PR。`risk_hint`：分拣时匹配队列行文字，命中的待派项标 `risk?`。

### 就绪

队列文件沿用欠账守卫示例来源的格式（见上文「工作来源接口」），由 `tools/work_sources/gh_queue.py` 读取。下列行会被选中：标记属于 `ready_marks`；被 `open --item` 点名；`[wait]` 行的依赖都已解决（判断与欠账守卫相同）；`[wait]` 行的每个目标都在本次选中的项或它们的 PR 里。带 `{hold=…}` 的行和标记为 `done`、`later`、`ask` 的行不选。行上的 `{pr=#N}` 指向开放 PR 时，该 PR 的分支直接成为成员。

### 验证命令约定

`verify.command` 在集成提交的分离工作树里运行，标准输出和标准错误追加到 `<wave_dir>/<id>.verify.log`。环境变量：`WAVE_ID`、`WAVE_BASE`、`WAVE_HEAD`、`WAVE_MEMBERS`（JSON，成员编号到 head）、`WAVE_LOG`、`WAVE_RESULT`；`--delta` 时另有 `WAVE_DELTA`，指向 JSON 文件 `{"test_ids", "tests", "steps"}`。命令把结果以 JSON 写入 `WAVE_RESULT`：`status`（`pass` 或 `fail`）、`drop`（失败归因的成员编号）、`tests`、`test_ids`、`steps`、`reason`、`degraded`、`seconds`、`runner`。没写结果、超时、`degraded` 为真，或失败却没指出任何测试和步骤时，记为 `undecided`，既不算通过也不算失败。

### 还没有的

一次发布全部成员的 `collect-to-pr.py --wave` 依赖还在 PR 里的 `collect-to-pr.py`，等它合入后再加。在此之前，新开的成员 PR 不会写回 wave 文件，`passed-heads` 只覆盖已登记 PR 号的成员（开 wave 时已有 PR，或用 `wave.py add --pr` 登记）。

测试：`python3 -m pytest tools/test_wave.py`（只用临时 git 仓库，不需要注册表文件）。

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
- `tools/` 下的测试要读上面没公开的两个注册表文件，没有它们跑不起来（`test_wave.py` 除外）。

## 许可

MIT
