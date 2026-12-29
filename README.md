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
- `block-git-stash.py`：拦截 `git stash`，并拦截用补丁复制搬运工作的 `git cherry-pick`、`git am`、`git apply` 和接 `git diff`/`git show` 管道的 `patch`（只看 `--` 之前的参数：`cherry-pick`、`am` 只带 `--abort`、`--quit`、`--skip` 时放行；`apply` 带 `--check`、`--stat`、`--numstat`、`--summary` 且没有 `--apply` 时放行）；应合并原分支。也拦截会被 zsh 改掉的路径：未加花括号的变量后面跟冒号和字母，在 `scp`、`rsync` 的参数里一律拦截，在 git 的参数里只拦截 zsh 当作修饰符的字母；应写成 `"${h}:path"`。
- `block-gh-body-path.py`：拦截把文件路径当正文发出的 `gh` 命令，并检查 PR 和 issue 文字是否为中文。
- `block-record-files.py`：禁止把报告、笔记之类的文字写进临时目录。`local-agents-run.repos.json` 中各仓库根目录下的 `preamble.txt` 除外。
- `chinese-reply-guard.py`、`chinese-narration-guard.py`：检查回复是否为中文、有没有多余的过程旁白。
- `require-remote-review.py`、`require-pre-tag-record.py`：合并和打 tag 之前检查远程审查与记录。
- `subagent-records-context.py`、`project-map-write-guard.sh`：给子 agent 补规则、保护项目地图目录。
- `dispatch-stop-guard.py`：派工 Stop 守卫，由 `chinese-reply-guard.py` 的同一个 Stop 入口调用。会话近期派过活，而监控报告显示有空闲 worker、队列里有待办、已有 `IDLE_MIN` 分钟没派新活时（监控报告过期同样算），拒绝结束这一轮（每次停止只拒绝一次）。
  - 会话由 `note_dispatch()` 登记：在派工前的 hook 或启动器里调用（`local-agents-run.py run` 已调用）。
  - 在 `DISPATCH_GUARD_STATE_DIR` 下建 `HOLD-DISPATCH` 文件即可停止拦截；周用量到 99% 也会放行。
  - `owed()` 也由欠账守卫的唤醒器读取，用来唤醒负责派工的会话（见「唤醒与全局通知」）。
  - 路径可用 `DISPATCH_GUARD_STATE_DIR`、`DISPATCH_GUARD_REPORT`、`DISPATCH_GUARD_RATE_FILE`、`DISPATCH_GUARD_LOG` 覆盖；`DISPATCH_GUARD_REPOS` 覆盖 `local-agents-run.repos.json` 的路径，`DISPATCH_GUARD_TOOLS` 覆盖 rdispatch 所在的工具目录，`DISPATCH_GUARD_RDISPATCH_RUNS` 覆盖 rdispatch 的运行目录。
  - 按项目的派工检查：在 `DISPATCH_GUARD_PROJECTS`（默认 `<状态目录>/projects.json`，示例见 `config/projects.example.json`）里为每个项目写一条，守卫就对每个项目单独检查。没有这个文件时只服务一个项目，行为与原来相同。
    - 会话归哪个项目从运行记录推出，不看工作目录，启动时也不写登记：`local-agents-run` 的运行记录是 `<registry[repo]["home"]>/<task>/run-meta.json`（注册表默认 `~/.claude/tools/local-agents-run.repos.json`，可用 `DISPATCH_GUARD_REPOS` 覆盖）；rdispatch 的派工记录是 `state_dir/runs/<id>/state.json`（`state_dir` 取自 rdispatch 自己的 `load_config()`；rdispatch 从 `DISPATCH_GUARD_TOOLS` 或 `~/.claude/tools` 导入，读不出配置时退回 `~/.claude/tools/remote-dispatch/runs` 并记日志）。运行只有启动过才算数：`run-meta.json` 里有 `pid`，或运行目录里有 `launch.log`；空闲时间也只按这些启动过的运行的 `started` 计算。会话在最近 `dispatcher_window_h`（默认 48）小时内启动过该项目的运行，或是该项目运行中派工且 pid 仍存活的 owner（只认会话 id 形式的 owner），才受这个项目的检查。
    - 该项目的报告显示空闲执行器名额减去排队等名额的 rdispatch 派工后仍大于 0、队列里有就绪条目、且已有 `IDLE_MIN` 分钟没有启动过该项目的运行时，拒绝结束这一轮（每次停止只拒绝一次）。报告过期同样拒绝；该项目的 `hold` 文件存在或周用量到 99% 时放行。
    - 报告由 `tools/project-slots.py` 生成，和监控放在同一个定时器里运行。名额按来源统计：`hosts` 用 `local-agents-run.py status --json` 的 hosts 列表，状态不是 ok 的节点跳过，各节点 `max_runs` 加本机上限减去任意类别的运行数，再减去节点的 `other_codex`；`rdispatch` 用 rdispatch 自己的 `load_config()`、provider 的 `available(model, now)`（只计 `levels` 里分给该 provider 的模型可用的 provider）和 `nodes(repo)` 统计，走隧道的 provider 不计，探测失败只记录、不写 `node-health.json`，每个节点对每个 provider 只探测一次（由该项目的第一个准入它的仓库探测）；`local` 只算本机。报告的 rdispatch 运行目录同样认 `DISPATCH_GUARD_RDISPATCH_RUNS`。
    - 会话启动了项目文件没有列出的仓库的运行时，守卫提示该仓库，不静默放过。已提示记录在 `<状态目录>/unlisted-notices.json`（`{会话: {仓库: 送达时间}}`）：扫描未列出仓库的每一条已启动运行，没有时间上限；已送达记录永不清理（每个会话和未列出仓库一条），只有值是有限数值的时间戳的记录才算已送达（`NaN`、`Infinity` 不算）；持锁后先重新核对列表再保存，同一会话的另一次停止已记下的仓库不再提示，没有新标记时不保存。读、加锁或写这个文件失败时，提示照样显示、不写入并记日志，并在提示里说明记录失败，下一次停止会再提示。
    - 报告的 `usable` 为 false（队列读取或名额统计失败、项目配置不合法、`rdispatch.json` 读不出、`hosts` 与 `rdispatch` 同时配置，或每个计入的 provider 探测的节点全部失败）时，守卫按报告不可读处理并拒绝；`project-slots.py` 此时退出码为 1。失败只写类别（退出码、超时、异常类型），不写命令参数或文件内容；探测失败列在报告的 `probe_failures`。某个项目的配置或报告出错只写一份 `usable` 为 false 的报告并继续，不影响其他项目的检查。
- `main-merge-guard.py`：PreToolUse（Bash）守卫。分支里已经有一次未落地的「合入基线」提交（`BASE..HEAD` 中第二个及之后的父提交可从基线到达）时，拒绝再次 `git merge <base>` 或 `git pull [origin] <base>`，退出码 2。判断看参数解析到什么，不看写法：`FETCH_HEAD`、提交号、`refs/remotes/origin/main`、`@{u}`、不带参数的 `git merge` 和 `git pull`，以及指向基线首父链上未合入提交的标签或分支，都算合入基线。同一条命令里先 `git fetch` 再合入时，按 fetch 写明的分支判断；判断不了的（没写分支、参数含 `$` 或反引号）也按合入基线处理，并提示改写成 `git merge origin/main` 或写明分支名。命令整条读取：跨行的引号、注释、heredoc 正文和 `$(…)` 按 shell 的规则区分，读不完整时退回逐行读取。`cd` 和 `git -C` 的文件夹可以来自同一条命令里的变量；文件夹读不出来又要合入基线时，拒绝并提示写明路径（`--ff-only` 除外）。首次合入基线和合入其他主题分支不受影响。基线只合一次，放在推送前的落地步骤。
  - 识别 `git [-C dir] merge origin/main|main|origin/master|master` 和 `git pull [origin] main|master`，也识别 `cd dir && git ...`；echo、提交说明里出现这些词不算。当前分支就是基线时放行。
  - 有意放行须在命令前同时给出 `MAIN_MERGE_GUARD_ALLOW=1` 和 `MAIN_MERGE_GUARD_RULING=<ruling id>`：这条 ruling 状态为 `current` 或 `decided`，没有被退回，并写明这个分支或它的未关闭 PR；长期有效的 ruling 还须 `MAIN_MERGE_GUARD_EVIDENCE=<task id>`，即协调者写的、写明该分支或 PR 并引用该 ruling 的证据记录。只设 `MAIN_MERGE_GUARD_ALLOW=1` 不再放行。`MAIN_MERGE_GUARD_BASES`（逗号分隔）覆盖基线名。git 出错时放行，并在 stderr 写一行。
  - 测试：`python3 -m unittest discover -s hooks/tests -p 'test_main_merge_guard.py'`。
- `role-autoregister.py`：UserPromptSubmit 钩子。提示里每一行形如 `lane-role: <名字>`（不分大小写，名字为小写字母、数字和连字符）就为本会话登记该角色，并输出 `additionalContext`：`registered role X -> session Y`。没有标记时什么也不输出，任何错误只写一行 stderr 并退出 0。
  - 标记用环境变量 `ROLE_MARKER` 改（默认 `lane-role`）。登记函数取自同目录的 `dispatch-stop-guard.py`，或 `STOP_GUARD_PATH` 指定的文件：优先导入并调用其中的 `register_role(name)`，导入失败则运行 `<文件> --role <名字>`。会话号和消息套接字来自 hook 自身环境里的 `CLAUDE_CODE_SESSION_ID`、`CLAUDE_CODE_MESSAGING_SOCKET`。
  - 本仓库的 `dispatch-stop-guard.py` 没有 `register_role`，需要你自己的守卫提供该函数，并用 `STOP_GUARD_PATH` 指向它；状态目录由该守卫自己的环境变量决定。
  - 测试：`python3 -m unittest discover -s hooks/tests -p 'test_role_autoregister.py'`。
- `work-owed-guard.py`：欠账 Stop 守卫，见下文「欠账 Stop 守卫」。
- `dispatch-route-guard.py`：PreToolUse（Agent）守卫。派工说明里出现配置中列出的文字、而子 agent 又可能改代码时，说明里必须写清路线和任务记录，否则不放行，并列出三条路线：派工工具、独立会话、子 agent。
  - 说明里要有且只有一行 `Route: subagent; <原因键>; <一句话说明>`，并写出任务记录编号。只查不改的写 `Route: read-only`。这一行前面不能有列表或引用符号。`read_only_agents` 里的 agent 类型不检查。
  - 检查范围只看说明里有没有出现 `match` 列出的文字（不分大小写，`"*"` 表示全部），不看会话所在目录，也不解析网址和路径。只是顺带提到也算，所以 `match` 应写得具体，例如完整的 `账号/仓库`。
  - 配置：`config/dispatch-route-guard.example.json` 复制为 `~/.claude/tools/dispatch-route-guard.json`。没有这个文件时不检查。`dispatch_tool` 是拒绝时给出的派工工具说明；`reasons` 的键可以改，但不能含分号。
  - 只挡漏写，不判断理由是否成立；子 agent 自己再派的、给已有 agent 续发的消息不检查。每次放行和拒绝都记在 `~/.claude/tools/dispatch-route-guard.log`。
  - 出错时放行并显示一条警告；配置格式不对（例如没有 `match`，或 `match` 不是文字列表）也算出错。临时关闭：`DISPATCH_ROUTE_GUARD=0`。
- `remote-dispatch-guard.py`：`rdispatch.py` 周边的 hook，见下文「远程派工 rdispatch」。
- `tests/`：hook 的测试，单独能跑。

### 派工给 Codex `tools/` 和 `skills/`
- `local-agents-run.py`：把任务派给本机或 SSH 节点上的 Codex，之后收报告、提交改动。
  - 每次派工在开始和结束时各写一条运行上报到 `INFLIGHT_EVENTS_DIR`（默认 `~/.cache/inflight/events`），供 inflight 看板的采集器读取；写入失败不影响派工。
  - 与 agent-collector 看板关联：`run` 为每次派工生成 `dispatch_id`（记入 run-meta，开始和结束两条上报共用），并把派工会话自己的 run id（环境变量 `AGENT_RUN_ID`，由 SessionStart hook 写入，没有则留空）记为 `parent_run_id`；上报的 `run` 里另有 `dispatch_id`、`claude_session`、`parent_run_id`（非空时）和 `labels`，原有字段不变。agent-collector 把每条派工记为一个 dispatch 运行，父运行是 `parent_run_id`，没有时是 `claude_session`。启动 agent 时给子进程设 `AGENT_PARENT_RUN_ID`（这次派工运行的 run id：先向本机采集器 `GET /v1/run-id?source=dispatch&session_id=<dispatch_id>` 要，0.5 秒内拿不到就按采集器的规则 `source:host:session_id` 自己算，主机名取短名；采集器地址可用 `AGENT_COLLECTOR_URL` 覆盖）和 `AGENT_LABELS`（`engine=…,effort=…,task=…`，值里不允许的字符换成 `-`，最长 32 个字符）。子进程不继承派工会话的 `AGENT_RUN_ID`、`AGENT_PARENT_RUN_ID` 和 `AGENT_LABELS`。节点运行在 `run.sh` 里 `export` 这两个变量，子运行自己的 run id 由节点上的采集器计算，父运行指向本机的派工运行。这些步骤任一失败都不影响派工。测试：`python3 -m pytest -q tools/test_local_agents_run_parent.py`。
  - 归属与交接：`run` 把 `--owner`（会话 id 或欠账守卫角色表里的角色）或 `CLAUDE_CODE_SESSION_ID` 记入 run-meta 的 `owner`。`handoff <任务> --repo <键> --to <新 owner> --reason <原因>` 追加 `HANDOFFS.jsonl` 并写 `CLAIMED`。运行的 owner 以 `CLAIMED` 第一行为准，没有 `CLAIMED` 时取 run-meta 的 `owner`。`report` 只允许 owner 的会话执行，`handoff` 另外允许欠账守卫 `fallback_role`（默认 `coordinator`）的会话执行；调用方不是这些会话或没有 `CLAUDE_CODE_SESSION_ID` 时，没有 `ENFORCE-ON` 只警告，有则拒绝。角色表和 `ENFORCE-ON` 取自欠账守卫配置的 `state_dir`（`WORK_OWED_CONFIG`，默认 `~/.claude/work-owed`），可用 `LOCAL_AGENTS_RUN_ROLES_FILE`、`LOCAL_AGENTS_RUN_ENFORCE_FILE` 覆盖。`retire --stopped` 写 `STOPPED`（有意停止）而不是 `RETIRED`。
  - 收取后清理：`report` 收取或 `retire` 之后，对已结束且已收取的运行，停掉本机 `pg_ctl` 并删除 `pg` 目录；节点运行则先把运行目录顶层的小文件（小于 20 MB，不含 `pid`，含点号开头的文件）复制到 `<运行目录>/node-files` 并逐个核对，未收取过补丁的运行还把节点检出的改动存为 `node-files/uncollected.patch`，再在节点上复核 pid 和进程表后删除远端目录。列出、复制、核对或删除任一步失败时推迟清理。`LOCAL_AGENTS_RUN_RETENTION_H`（默认 24）只在调用方传入当前时间时才限制清理，`report` 和 `retire` 不传，所以收取后立即清理。
  - 状态：`<任务>.prev-<时间>` 旧运行目录不进状态和上报扫描；节点上的运行目录消失且记录的 pid 已不在时，状态为 `lost`。
  - 节点主机条目新增字段 `os`（`darwin` 或 `linux`，默认 `darwin`）、`enabled`（默认 `true`）、`note`；`enabled` 为 `false` 的节点不进状态、刷新和额度轮询，`run --host` 拒绝使用它。`--web` 需要 `darwin` 节点。
  - `run --host` 新参数：`--merge-ref <sha>` 把该提交一并打包为 `refs/codex/merge-target`，在节点上 `git merge --no-edit`（输出写入 `merge.log`；合并没有开始时启动失败），提示词追加合并说明；`report` 应用补丁后让本地工作树处于合并中，下一次提交把该提交记为父提交。`--slot-limit N` 限制本次运行所属类别（Codex，或 pi 的同一 provider）在该节点上同时运行的数量，默认 `max_runs`；pi 运行只与同 provider 的运行共用名额。
  - 等待：`run --host` 在节点 1 分钟负载不低于核数时等待，节点运行数到达 `--slot-limit`（默认 `max_runs`）时等空位，总等待不超过 `CODEX_HOST_LOAD_WAIT_S`（默认 900）秒，每 `CODEX_HOST_LOAD_POLL_S`（默认 20）秒复查；仍不满足则退出。`--dry-run` 不等待，`--force` 不等空位。
  - 周额度闸门：新的 Codex 引擎运行在周用量不低于 `LOCAL_AGENTS_RUN_QUOTA_GATE_PCT`（默认 98）时被拒绝（退出码 2），除非额度信息显示不限额度或余额大于 0；读数缓存 `LOCAL_AGENTS_RUN_QUOTA_TTL_S`（默认 60）秒，读不到或读数的周窗口已过 `resets_at` 时放行。周窗口的 `resets_at` 变化或用量下降 `LOCAL_AGENTS_RUN_QUOTA_DROP_PCT`（默认 20）个百分点记为重置。pi 引擎和 `--dry-run` 不受限。状态文件默认 `<状态缓存目录>/quota.json`，可用 `LOCAL_AGENTS_RUN_QUOTA_FILE` 指定；`status --json` 多一个 `quota` 块。
  - 节点配置：SSH 连接超时默认 12 秒（`LOCAL_AGENTS_RUN_SSH_CONNECT_TIMEOUT_S`）；节点上的测试用 PostgreSQL 从任务名哈希出的端口起向上用 `nc -z` 探测空闲端口，范围 `LOCAL_AGENTS_RUN_PG_PORT_BASE`（默认 55400）起 `LOCAL_AGENTS_RUN_PG_PORT_SPAN`（默认 400）个端口，最多启动三次，仍失败则以环境失败结束。
- `conflict-matrix.py`：找出一组分支相对基线的真实合并冲突，派工前用。测试：`python3 -m unittest tools/test_conflict_matrix.py`。
  - 对每个分支取 `git diff --name-only BASE...REF`，对共享文件的分支两两运行 `git merge-tree --write-tree --name-only`，解析冲突文件，再按冲突关系求连通分组。冲突分组共用一棵树和一个 PR；只有文件重叠、没有冲突的组合可以并行。
  - 来源可叠加：`--ref 名字=REF`（可重复）、`--open-prs`（`gh pr list` 的开放 PR，取 `origin/<headRefName>`）、`--local-ahead [--branch-glob GLOB]`。`--exclude GLOB` 排除合并队列会重新生成的文件；仓库根目录的 `.conflict-matrix.json`（`{"exclude": [...]}`，示例见 `config/conflict-matrix.example.json`）提供默认排除。`--base` 默认 `origin/main`，其次 `origin/master`；`--fetch` 先 `git fetch -q origin`；`--json` 输出结构化结果。
  - 退出码 0；用法或 git 错误为 2；读不出的分支只报告，不中断。示例：`python3 ~/.claude/tools/conflict-matrix.py --open-prs --exclude 'uv.lock'`。
- `work-owed-watch.py`、`work_sources/gh_queue.py`：欠账守卫的报告生成器和一个示例工作来源（`gh` 加队列文件）。
- `project-slots.py`：按 `DISPATCH_GUARD_PROJECTS` 为每个项目写一份报告（空闲执行器名额、排队等名额的 rdispatch 派工数、就绪队列条目、探测失败 `probe_failures`），供派工 Stop 守卫按项目检查。rdispatch 名额取自 rdispatch 自己的 `load_config()`、`available()` 和 `nodes()`，探测失败不写 `node-health.json`；每个项目的配置先校验，某个项目出错时写一份 `usable` 为 false 并带失败类别的报告，其他项目照常写。`--project <键>` 只写一个项目，`--print` 打印结果；运行了项目文件没有列出的仓库时逐个列出。报告的 rdispatch 运行目录认 `DISPATCH_GUARD_RDISPATCH_RUNS`。
- `wave.py`：wave 的分拣、集成、验证和状态，见下文「Wave」。`rdispatch.py run` 的规格带 `wave` 时，把分支登记为成员。
- `round-gate.py`：pre-push 时检查审查轮次上限，见下文「审查轮次上限」。
- `codex-stall-watch.py`：Codex 卡住时发现并处理。
- `pi-exec.py`：节点上代替 `codex exec` 运行 pi，用于 Codex 以外的模型，见下文「pi 节点」。
- `rdispatch.py`：远程派工的统一入口，包在 `local-agents-run.py run --host` 外面，自己做验收，只交回一张简短回执，见下文「远程派工 rdispatch」。
- `node-check.py`：在空闲的构建节点上跑定向测试、预检和前端检查。节点名用 `NODE_CHECK_NODES`（逗号分隔）、本机名用 `NODE_CHECK_LOCAL` 设定。检查不按耗时停止，`--timeout` 会被拒绝；只有进程树连续 `--stall-sec` 秒（默认 1800）既没有输出又没有 CPU 时才停止，退出码 124，结论为 `STALLED`（未验证，不算红）。测试：`python3 -m pytest -q tools/test_node_check_stall.py`。
  - 每次运行在同步前清理该节点的工作目录：删除闲置超过 `NODE_CHECK_WT_IDLE_HOURS`（默认 12）小时的目录；剩余空间低于 `NODE_CHECK_WT_MIN_FREE_GB`（默认 100）GB 时，从最久未用的开始删。当前运行和其他运行正在用的目录不删。
  - 本机只在显式 `--node` 时使用；设 `NODE_CHECK_LOCAL_AUTO=1` 后也参与自动挑选。自动挑选跳过负载达到或超过自身核数的远程节点。
  - 定向通过标记：干净的已提交 HEAD 上，`test --clean` 或 `web` 通过时写 `.git/targeted-ok/<sha>`；同一 HEAD 的任何一组选择失败时，在 `.git/targeted-fail/<sha>/<组>` 记红并撤掉通过标记，该组之后通过时才清除。没有跑任何测试的运行（`--collect-only`、pytest 退出码 4 或 5、选中 0 个测试且退出码 0、vitest 找不到测试文件）既不记红也不记通过。
  - 预检前启动一个临时 PostgreSQL，DSN 写入 `NODE_CHECK_PG_DSN_VAR`（默认 `TEST_PG_DSN`）和 `DATABASE_URL`。
  - 测试：`python3 -m pytest -q tools/test_node_check_runs.py`（需关闭提交签名，并在 `tools/` 放一个 `local-agents-run.repos.json`）。
- `codex-sandbox-deny.py`、`codex-sandbox-deny.txt`：Codex 沙箱不许读的路径清单。
- `collect-to-pr.py`：把收取好的分支推进 PR。发布前的定向测试默认经 `node-check.py` 在构建节点上跑；`collect-to-pr.json` 里某个仓库键设了 `test_cmd`（字符串或参数列表）时，改为在当前 worktree 里用这条命令跑，测试文件附在命令末尾。
  - 开 PR 预算（`pr_budget`，普通配置）：`--new` 统计最近 `window_h` 小时（默认 24）内新开的工作 PR，达到 `per_window`（默认 12）或差异少于 `min_lines`（默认 40）行时拒绝；头分支以 `exclude_prefixes` 开头的 PR 不计，`count_from` 之前开的也不计。带 `--queue` 时把该队列行改为 `[later]` 并写一条带 `hold_tag` 的说明（设了 `hold_ruling` 时再加 `ruling:<id>`，示例工作来源据此放过这条 `[later]` 行），再运行 `work-owed-watch.py --report`；PR 开出后该行回到 `[run]`。wave PR 只计数不拒绝；`--budget-exception main-red|p0|migration-step` 可越过预算，每次记入 `collect-to-pr-budget.log.json`。读不到 PR 数时拒绝。
  - 定向测试的选择：`src_roots`（普通配置，例如 `["src"]`）列出源码根目录，查找导入改动模块的测试前先去掉这一层（测试写 `import app.x`，不写 `src.app.x`）。`web_dir`（普通配置）下的改动文件另用 `node-check.py web --files` 测试，显式给出 `--tests` 或已有通过标记时也照跑（标记只跳过 pytest）；`node-check.py web` 只会构建和测试 `webadmin/`，所以 `web_dir` 只能不设、设为 `null` 或 `webadmin`。`src_roots`、`web_dir`、`scan_tests` 在配置载入时检查：没写的键取默认值（`[]`、`null`、`null`）；写了的键必须是这里说明的类型和取值，类型不对的假值（例如 `scan_tests: {}`、`web_dir: false`、`src_roots: {}`）以退出码 2 拒绝，不当作关闭。`--tests` 显式给出的路径在 worktree 里不存在时，以退出码 2 拒绝；这些检查都在读通过标记、运行任何测试之前完成。配置里写了 `push_checks` 时以退出码 2 拒绝：推送前检查已撤回，待重新设计（撤回记录见 PR #51 的说明），不会被悄悄忽略。
  - 扫描步骤（`scan_tests`，普通配置，默认不设）：`{"marker": 文本, "args": [pytest 参数]}`。定向测试通过后（已有通过标记时也照跑），在 worktree 根目录下运行，把 `tests_dir` 下文件内容含 `marker` 的测试文件全部再跑一遍，参数附在前面，例如 `["-m", "source_scan"]`。没有文件含 `marker` 时不运行 pytest，只在结果里注明。这类检查整个源码树的测试不会被定向选择选中，而合并队列的预检会跑。
- `local-agents-run.py` 节点运行的 `--wt`：新 worktree 的父目录必须已存在（配置的 `wt_parent` 本身除外），否则拒绝，避免把重复了根目录的路径建成一串空目录。
- `worktree-reaper.py`：清理已经完成的 worktree 及其本地分支。按 `local-agents-run.repos.json` 里的 `repo`、`wt_parent`、`gh`、`home` 判断，`--repo <键>` 可重复；不加 `--apply` 时只列出结果，不改任何东西。
  - 同时满足以下条件才删除：分支不是未关闭 PR 的头；没有未收尾的 local-agents-run 运行或 rdispatch 派工在用它；没有未推送也不在任何 PR 里的提交；除注册表 `artifacts` 外没有未提交的改动；`lsof +D` 显示没有进程打开其中的文件；工作已完成（头在默认分支上、等于已合并或已关闭 PR 的头、属于已 retire 的运行、或分支的 PR 已合并或关闭）。
  - 除「属于已 retire 的运行」外，其余几种完成依据都要求 worktree 创建已满 `REAPER_MIN_AGE_H`（默认 24）小时，免得删掉刚从默认分支或某个 PR 头建好的 worktree。
  - 删除用 `git worktree remove --force` 和 `git branch -D`，最后 `git worktree prune`；不直接删目录。每次删除在 `worktree-reaper.log` 记一行：时间、路径、原因，不记提交号。
  - `gh`、git 或 `lsof` 任一读取失败时，整个仓库一个也不删，退出码 3。`--path <worktree>` 只判断这一个；`--apply` 持锁运行，另一实例在跑时直接跳过。
  - 定时运行可用 launchd，每 6 小时一次：`ProgramArguments` 为 `python3 ~/.claude/tools/worktree-reaper.py --apply --quiet --repo <键>`，`StartInterval` 为 `21600`，`EnvironmentVariables.PATH` 须包含 `gh` 所在目录。
- `skills/local-agents-run`：告诉 Claude 什么时候、怎么用上面这个工具。
- `skills/board-coordinator`：协调者循环：每轮填满空闲 worker、并行清理积压，直到看板清空。
- `skills/dev-workflow-ops`：开发流程文档 `docs/dev-workflow.md` 的第 1 节（派工）、第 6 节（合入）和第 7 节（合并队列），按需加载；文档里只留指向它的一行。
- `instructions-budget.py`：SessionStart hook（matcher `startup|resume|compact`，示例见 `config/settings.example.json`）。统计每次会话都会加载的指令文字（用户级 `CLAUDE.md` 及其导入、项目 `CLAUDE.md`、`MEMORY.md`），超过预算时输出一行提示，否则不输出。预算由环境变量 `INSTRUCTIONS_BUDGET_CHARS` 设定（默认 48000 个字符，普通配置）。

### 记录库 `tools/records.py`
- 只追加的 SQLite 记录库，存裁定、验收、文案、后置项、任务和 Claude 记忆；Markdown 文件由它生成，只读，不要手改。测试：`python3 -m unittest tools/test_records.py tools/test_records_tasks.py`（队列压缩的 3 个测试需要同目录下的看板工具，缺少时跳过）。
- 记忆的 `MEMORY.md` 每行一条链接，链接后的说明直接取该记忆的 `description`，所以索引不会和记忆内容不一致。
  - `memory-update` 换正文时必须同时给 `--description`；原说明仍然成立时加 `--keep-description`。`--label` 改链接文字。
  - `records.py check` 会报告没有 description 的索引条目，以及旧格式里残留的说明文字；用 `memory-index --normalize` 改成新格式。
  - `memory-index --check` 在 MEMORY.md 超过字节或行数预算的 80% 时多输出一行 `WARNING`，退出码不变；可以放进每日任务，提前提醒清理索引。
- 检索（`records_search.py`，须与 `records.py` 放在同一目录；需要 SQLite 3.43 及以上，带 FTS5）：
  - `records.py search 词…`：全文检索全部记录，按相关度排序，给出字段、行号和片段。每个词按子串匹配，至少 2 个字符，中文可用。`--history` 连同后来被改掉的文字一起搜，结果带变更号；`read <id> --line N [--at 变更号]` 读那一段。
  - `records.py log-search 词…`：检索 Claude Code 的原始会话日志（用户文字、助手文字、工具输入），`log-read <会话> --line N` 读前后几行，含工具结果。默认不搜子 agent，加 `--subagents` 才搜。
  - `records.py sql "SELECT …"`：只读 SQL，可同时查记录库和两个索引；只打开语句用到的索引；不带语句时列出可查的表。查 `records` 时可以把 `data` 里的字段当列名写，`id` 等同于 `record_id`，例如 `SELECT id, title, quote FROM records`；没有任何记录用过的名字仍然报错。这样写的字段也会出现在同一语句的 `SELECT *` 里；不能与 `NATURAL JOIN` 同用。
  - 两个索引文件 `records-index.sqlite3`、`transcripts-index.sqlite3` 放在库目录里，由记录库和会话日志派生，可以随时删除（连同同名的 `-wal`、`-shm`）。文件带有专用标记；同名但没有标记的文件、链接，或同组和他人可访问的文件，一律拒绝使用，不会改动。换用另一个 `RECORDS_MEMORY_ROOT` 时，日志索引要用 `index-sync --logs --rebuild` 重建。每次检索前自动补齐；首次构建较慢，先运行 `records.py index-sync --jobs 3`，之后可放进每日任务。日志索引不另存原文，会话日志被删除后只能知道它曾经命中。
  - 输出会遮盖形似凭据的文字。索引可能含敏感内容，权限为 0600，不要导出或公开。
- 路径默认在家目录下，可用环境变量覆盖：`RECORDS_HOME`（默认 `~/records-store`）、`RECORDS_MEMORY_ROOT`（默认 `~/.claude/projects`）、`RECORDS_DEFAULT_SLUG`（默认由当前目录推出）。写入时要设 `RECORDS_ACTOR`。队列任务防重号：`RECORDS_QUEUE_TASKS`（逗号分隔的任务记录 id，默认空，即不检查）列出的记录在 `task-add`/`task-update` 时，若有两行以同一个条目 id 开头就拒绝；行首格式由 `RECORDS_QUEUE_ITEM_RE` 指定（默认 `^\s*-?\s*(\S+)\. \[`，与欠账守卫示例来源读取队列行的写法相同，第 1 组为条目 id）。`RECORDS_NO_REF_REPOS`（逗号分隔的 Codex 仓库键，默认空）列出的仓库里，分支已删除的运行也可按已合并的 PR 关闭。
- `records.py queue-archive <队列记录 id> [--apply] [--age-hours N]`：把队列记录里超过 `--age-hours`（默认 24，普通配置）没有变化、且没有被 `[wait]` 行指向的 `[done]` 行，原样移到 `<id>-archive` 记录；默认只打印计划，加 `--apply` 才在一个事务里写两条记录。归档记录应写进环境变量 `RECORDS_LIVING_TASKS`（逗号分隔），否则会被当作可关闭的任务。
- 权限：库目录 0700，数据库和 `-wal`/`-shm` 0600，打开已有的库时也会收紧到这个权限；生成的 Markdown 一律是 0400；从旧版本升级后运行一次 `records.py render`，把内容没变的旧文件也收紧到 0400，`check` 会报告仍能被其他用户读取的生成文件。`backup` 先写临时文件并校验，目标已存在时拒绝，不会覆盖。`--dry-run` 和不带 `--apply` 的命令以只读方式打开库，不建库也不迁移。

### 项目看板 `tools/board-sync.py` 和 `skills/github-project-board`
- `board-sync.py`：按证据给 GitHub Projects（v2）看板上的议题和 PR 卡片设置 Status。人工专属的状态（如待裁定、后置、完成）不会被它移出；新议题按标签分流，没有标签的进入待裁定，从不进入积压。看板、字段名和状态名写在配置里，项目、字段和选项的 id 每次运行时按名称查出，不写死。
  - 用法：`python3 ~/.claude/tools/board-sync.py --dry-run` 预览；不加参数即写入；`--only N,M` 只同步这几项；`doctor` 只读报告内置工作流与配置的差异、每个单选选项的卡片数、下次同步会改的卡片，以及同步不改但与证据不符的卡片，`--json` 输出 JSON，`--archived` 同时统计已归档卡片（较慢）。
  - 配置：`config/board-sync.example.json` 复制为 `~/.claude/tools/board-sync.json`，或用 `--config`、`BOARD_SYNC_CONFIG` 指定；都是普通配置。`sources` 里的队列记录、合并队列目录、派工登记和裁定台账都可省略；队列记录需要的适配模块 `train_followups` 和 `atc-reconcile` 不在本仓库中，配置 `queue_record` 前须自备；不配 `github_request` 时用 gh CLI 访问 GitHub。
- `skills/github-project-board`：看板状态机（各状态由谁设置、进入和离开的条件、证据来源）、唯一写入途径、分流规则、内置工作流设置、只读核对报告和待验收列的处理。各项目在本机副本末尾加自己的一节（看板、状态名、证据来源、字段约定）。

### 配置 `config/`
- `statusline.py`、`statusline-command.sh`：状态栏。
- `board-sync.example.json`：`board-sync.py` 的配置示例，复制为 `~/.claude/tools/board-sync.json`。
- `work-owed.example.json`：欠账守卫的配置示例。
- `wave.example.json`：`wave.py` 的配置示例。
- `rdispatch.example.json`：`rdispatch.py` 的配置示例，复制为 `~/.claude/tools/rdispatch.json`。
- `ruling-check.example.json`：派工前核对任务所引裁定的命令，可选，复制为 `~/.claude/tools/ruling-check.json`，或用 `RULING_CHECK_CONFIG` 指定路径。没有这个文件就不核对。`local-agents-run.py run` 和 `rdispatch.py run` 把裁定编号作为参数交给 `cmd`，每条裁定给 `timeout_s` 秒，另加 60 秒。命令以 3 退出时拒绝派工；以其他非零值退出、超时或无法运行时，只在 stderr 提示，照常派工。
- `round-gate.example.json`：`round-gate.py` 的配置示例。
- `conflict-matrix.example.json`：`conflict-matrix.py` 默认排除文件的示例，复制到仓库根目录并改名为 `.conflict-matrix.json`。
- `settings.example.json`：主题、状态栏、hooks 和插件启用项的示例，自己合并进 `~/.claude/settings.json`。
- `codex/AGENTS.md`：Codex 任务运行的通用说明。装到每台运行 Codex 的主机上（见「安装」里的「Codex 主机」）；仓库自己的 `AGENTS.md` 在它之上补充本仓库的细则。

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

### Codex 主机

每台运行 Codex 的主机（本机和 `local-agents-run.hosts.json` 里的每个节点）都要有 `~/.codex/AGENTS.md`，Codex 把它当作所有运行的全局说明；设了 `CODEX_HOME` 的主机放到 `$CODEX_HOME/AGENTS.md`。只装这一个文件，不要改各仓库自己的 `AGENTS.md`。

```bash
mkdir -p ~/.codex && test ! -e ~/.codex/AGENTS.md && cp config/codex/AGENTS.md ~/.codex/AGENTS.md
```

远端节点（`<节点>` 换成 `local-agents-run.hosts.json` 里的主机名）：

```bash
ssh <节点> 'mkdir -p ~/.codex && test ! -e ~/.codex/AGENTS.md' && scp config/codex/AGENTS.md <节点>:.codex/AGENTS.md
```

两条命令只在目标文件还不存在时复制；目标已存在时不复制，并以非零状态退出。这时先备份原文件（例如 `cp -p ~/.codex/AGENTS.md ~/.codex/AGENTS.md.bak`），把其中要保留的规则合并进新文件，再替换。

装好后用 `shasum -a 256` 核对各主机上的副本与仓库里的文件一致。`config/codex/AGENTS.md` 更新后，每台主机都要按同样的方法重新装一次：先备份旧文件，再替换。

### pi 节点

Codex 以外的模型（例如 DeepSeek）在节点上由 pi 运行。`local-agents-run.py run --host <节点> --engine pi` 在节点上调用 `pi-exec.py`；它接受 `codex exec` 的参数，输出 Codex 格式的事件，所以收取、验收和状态命令都不用改。

- 只在 macOS 节点上运行：pi 本身没有沙箱，`pi-exec.py` 用 `sandbox-exec` 把写入限制在 Codex 的可写目录、`/tmp` 和 `$TMPDIR` 内（与 Codex 的 workspace-write 相同），并禁止读取任何 `~/.<名称>/api_key`。没有 `sandbox-exec` 时以退出码 70 拒绝运行。
- 密钥：每个 provider 一个文件 `~/.<provider>/api_key`，权限 0600，沙箱禁止 pi 及其子进程读这个目录。`pi-exec.py` 读取密钥后只留在自己的进程里：它在 127.0.0.1 上为本次运行开一个代理，把 pi 的模型配置指向这个代理，并给 pi 一个随机令牌代替密钥。代理只转发带这个令牌的 `POST /chat/completions`（其他请求回 401 或 403），转发时换上真正的密钥；上游地址取自 pi 自带的模型数据，沙箱写不到。pi 的环境里没有任何 `*_API_KEY` 变量，所以 pi 启动的命令读不到密钥。令牌写在本次运行的 pi 配置目录里，沙箱内的命令能读到，它只在本次运行期间对这个代理有效。代理日志 `pi-proxy.log` 只记方法、路径、请求头名称和状态码。密钥出现在事件、最后消息或 stderr 里时替换为 `[redacted]`；出现在检出的改动里时，重置检出，以退出码 3 结束。
- pi 在 JSON 模式下请求失败也返回 0，`pi-exec.py` 按最后一条模型消息的 `stopReason` 判定：`error`、`aborted`、`length` 或没有消息都算失败（退出码 1），错误文字写进 stderr，派工器据此区分 API 故障。
- 节点上的 `~/.codex/AGENTS.md` 也作为追加的系统提示传给 pi。
- pi 不认识的 provider（例如自建的 OpenAI 兼容服务）由 rdispatch 在每次运行前写入的模型文件定义：`<work_root>/.rdispatch/<任务名>.pi-models.json`，内容是 pi `models.json` 的格式。`pi-exec.py` 把它复制进本次运行的 pi 配置目录；有这个文件时可以没有密钥文件。运行结束时 rdispatch 删除它。

安装（在节点上；版本号写成你核对过的版本）：

```bash
mkdir ~/pi-cli && cd ~/pi-cli && printf '{"name":"pi-cli","private":true}\n' > package.json && npm install --ignore-scripts --save-exact @earendil-works/pi-coding-agent@<版本>
```

然后把 `tools/pi-exec.py` 复制到节点的 `~/pi-cli/pi-exec.py`（`chmod 0755`），在 `local-agents-run.hosts.json` 的节点条目里加 `"pi": "~/pi-cli/pi-exec.py"`。`pi-exec.py` 默认使用同目录下的 `node_modules/.bin/pi`，也可以用 `PI_EXEC_BIN` 指定；代理的上游地址总是从同目录下 `node_modules` 里 pi 的模型数据读取。

### 注册 main-merge-guard 和 role-autoregister

合并进 `settings.json` 的 `hooks`：

```json
{
  "hooks": {
    "PreToolUse": [
      {"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/bin/python3 $HOME/.claude/hooks/main-merge-guard.py", "timeout": 20}]}
    ],
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "/usr/bin/python3 $HOME/.claude/hooks/role-autoregister.py", "timeout": 20}]}
    ]
  }
}
```

### 按仓库配置结构检查

在 `local-agents-run.repos.json` 的对应仓库条目里加入 `structure`。`rule_globs` 填相对仓库根目录的 Python 模块路径模式，`static_checks` 按顺序填写命令，每条命令从 `python` 开始。

```json
"structure": {
  "rule_globs": ["tests/checks/*.py", "scripts/checks/check_*.py"],
  "static_checks": [["python", "-m", "pytest", "tests/checks"], ["python", "scripts/checks/check_layout.py"]]
}
```

带 `--base` 的任务从该提交提取模块说明，写入 `structure-rules.log`，并在本机和节点的任务提示里附上检查命令。节点会收到同一份日志。省略 `structure` 即跳过这一步。

用 `local-agents-run.py static-checks --repo project-a --wt <dir>` 列出命令。加 `--run` 会在该目录依次执行，优先使用 `.venv/bin/python`，否则用 `python3`。输出包含每条命令的退出码和耗时，任一检查失败时命令退出码为 1。

## 欠账 Stop 守卫

会话停下之前，检查它名下有没有超期未动的工作项，有就拒绝结束这一轮。

### 设计

- 工作项：已结束但没收的运行、停滞的 PR、没推送的分支、没有队列行的遗留分支、等协调者回答的队列项。每个工作项只有一个负责人（角色或会话 id）。
- 释放：只有守卫自己能核实的状态变化才释放一项：提交或推送、合并、关闭、标记 ready、新的 head、分支被删、运行开始或退役。消息、队列备注、台账行都不释放。
- 交接：运行目录里的 `CLAIMED` 文件写入新负责人，阻拦随之转给新负责人。负责人在停止时即时解析，不读报告里旧的标注。
- 等待：`[wait]` 行只在依赖未解决时有效（依赖是开着的 PR、没标 done 的队列行；PR 状态读不到时按未解决处理）。`[later]` 行引用一个有效的 `ruling:<id>` 时，其分支被搁置。
- 每个 head 只拒绝一次：对一个工作项，停止被拒绝一次，记下当时的 head（PR 的 head、分支或遗留项的 sha，没有时用项 id）；同一 head 上之后的停止放行，该项记为已升级，进入报告的 `escalations`；监督者每次巡检时读取它，或读 `work-owed-watch.py --report` 输出的 `ESCALATED` 行。head 变了再拒绝一次。一轮的续停链里最多拒绝 `refusal_cap` 次，超过后放行并把这些项记为已升级。项不再出现在新报告里时，它记下的 head 和升级记录一并清空（拒绝次数保留）。每个项的状态文件单独写入，只拒绝写入成功的项；一项都没写成时，这次停止直接放行。
- 监督者路由：`config/work-owed.example.json` 把 `run`、`leftover`、`dispatch` 路由到 `supervisor`；监督者没有在线会话时这些项按上面的规则落到 `fallback_role`。路由只对没有记录负责人的运行生效；运行默认属于启动它的会话，要让监督者收，启动时加 `--owner supervisor`。路由唤醒不转移收取权：只有记录的负责人能收取，所以收到唤醒的 `fallback_role` 会话要先执行 `local-agents-run.py handoff <任务> --repo <键> --to <自己的会话 id 或角色> --reason <原因>`，再收取。例行唤醒交给监督者：下一步是收取、推送、合入或等待的队列项，派工时在队列行写 `owner=supervisor`（例如 `{pr=#N owner=supervisor}`），守卫据此把这些项算在监督者名下；监督者自己启动的运行本来就属于它。没有新的配置项。
- 在途的停滞 PR：一个停滞 PR 项的工作仍在运行时，这一项不作为拒绝停止的理由。只在停止判断（`owned_items`）里检查，唤醒的项和唤醒记录不变。证据要同时满足三条：项带 `repo`，并且等于运行记录的仓库（rdispatch 状态的 `spec.repo`，run-meta 的 `repo`）；运行的任务名以 `<N>-` 或 `pr<N>-` 开头，或者项的 `cross` 为 false（不是 fork）且运行分支等于 PR 分支；运行记录的 pid 仍在，且 `ps -o lstart=` 读出的启动时间不晚于记录的 `started` 加 1 秒（pid 被后来的进程复用时不算）。来源只有两种：`status` 为 running 的 rdispatch 状态（目录按 `remote-dispatch-guard.py` 的规则解析），以及 `runs_dir` 下没有 `host`、没有结束标记的 run-meta（远端运行的 pid 在构建节点上，本机无法核实；本机运行的 run-meta 目前不记 pid，所以现在只有 rdispatch 状态能提供证据）。rdispatch 被接管后 pid 换成新的派工进程，`started` 不变，这样的派工不算在途。任何记录读不出、格式不对或超出 `stop_budget_s`，都不算证据，按原规则拒绝。示例来源 `gh_queue.py` 给 PR 项写 `repo`：`local-agents-run.repos.json`（rdispatch 也读它）里 `gh` 等于队列仓库的那个键，没有或不止一个时为空，空值不给豁免；`cross` 取 PR 的 `isCrossRepository`。
- 角色过期：角色登记超过 `role_expiry_min` 分钟，且记录过的收件 socket 都已不存在时，不再拥有工作项，这些项落到 `fallback_role`；从未记录过 socket（没有 `CLAUDE_CODE_MESSAGING_SOCKET`）或登记里没有时间的条目不过期。
- 读取失败不丢项：来源某个采集器失败时，报告保留它上一轮的项并标 `unverified`，在 `suppressed` 里列出。
- 可见性：报告里的 `suppressed` 列出所有被隐藏的项和原因，`escalations` 列出所有升级项。
- 年龄：从首次看到起算（`age_min`），`minutes` 是来源报告的距上次动作的时间。
- 读取不到时按未动处理：`gh` 或 `git` 读取失败时来源返回 `None` 或 `0`，该项按未动处理，仍受上面的每个 head 一次的规则约束。一次停止里没能在 `stop_budget_s` 内核实的项跳过并写入日志，不拒绝。守卫自身异常时记入 `guard-errors.log`，报告列在 `suppressed`；默认放行这次停止。`error_refusal` 设为真时，对已登记、已启用（`ENFORCE-ON`）的会话这一轮拒绝一次并写明「could not check owed work」，续停（`stop_hook_active`）放行。

### 文件

- `hooks/work-owed-guard.py`：Stop hook。`--role NAME` 把当前会话（`CLAUDE_CODE_SESSION_ID`）登记为角色 NAME。
- `tools/work-owed-watch.py`：按定时（5 到 15 分钟）运行，调用工作来源，写出报告。`--report` 只打印，不写状态。
- `tools/work_sources/gh_queue.py`：示例工作来源。
- `config/work-owed.example.json`：配置示例，复制为 `~/.claude/work-owed/config.json`，或用 `WORK_OWED_CONFIG` 指定路径。

### 配置（都是普通配置，有默认值）

`state_dir`、`report`、`runs_dir`、`source`、`fallback_role`、`routing`（按工作项类型分发：`rules` 里 `match` 文字出现在路由键中则用该 `role`，否则用 `default`）、`refusal_cap`（3，一轮续停链内最多拒绝的次数；每个 head 只拒绝一次）、`stop_budget_s`（20，一次停止用于核实的总时间，超出的项跳过并写入日志，不拒绝）、`report_stale_min`（40）、`branch_min_age_min`（60，分支和遗留项从首次看到起算）、`seen_keep_min`（45）、`role_expiry_min`（60，记录过的收件 socket 都已不存在的角色登记，超过这么久后不再拥有工作项）、`message_prefix`（`[work-owed] `，唤醒消息的开头）、`week_stop_pct`（99）、`rate_limits_file`（空表示不检查；JSON，含 `seven_day.used_percentage`，也可在 `rate_limits` 下）、`error_refusal`（false）、`dispatch_guard`（空表示同目录的 `dispatch-stop-guard.py`）、`dispatch_wake_idle_min`（20）。示例来源的 `gh_queue` 段：`repo`、`clone`、`queue_file`、`rulings_file`、`stale_pr_min`、`unpushed_min`、`uncollected_min`、`run_start_grace_min`、`gh_budget_s`（8）、`git_budget_s`（5）、`wait_stale_min`（1440，等一个仍在动的基础 PR 时最多搁置这么久，超过后按欠账列出并写明「waits on moving #N for H h」）、`contained_budget_s`（60，一次采集比较补丁的时间上限，没来得及检查的分支仍算欠账）、`base_ref`（`origin/main`）、`scheduled_workflow`（空表示不检查；工作流文件名，例如 `nightly.yml`）、`scheduled_branch`（`main`）、`scheduled_requery_min`（60）：该工作流在 `scheduled_branch` 上最近一次已完成的定时运行失败、且没有未完成的队列行写出它的运行 id 时，来源返回一条通知，交给 `fallback_role` 的会话；只是通知，不成为拒绝停止的工作项。定时运行失败不会暂停任何东西，没有这条通知就无人认领。只有结论属于 `scheduled_alert_conclusions`（默认 `failure`、`timed_out`、`startup_failure`）才算失败，`skipped`、`neutral`、`cancelled` 等结论清除失败。`gh` 返回的原始结果（不是判定）连同仓库、工作流和分支缓存在 `state_dir/scheduled-run.json`，每次按当前的 `scheduled_alert_conclusions` 重新判定；间隔不足 `scheduled_requery_min` 分钟或 `gh` 查询失败时沿用上次结果，这三项任一改变，旧结果作废。缓存和 `gh` 的结果按同一条规则解析成三种状态之一：空列表表示没有失败（已确认消失）；恰好一条记录、`conclusion` 是非空字符串、`databaseId` 是正整数时是一次运行，只有它的结论属于 `scheduled_alert_conclusions` 才通知；其他一切（`[null]`、多条记录、空的 `conclusion`、字符串形式的 id 等）都是未知。缓存读不出来（不存在、损坏、属于另一组仓库/工作流/分支，或解析为未知）且 `gh` 查询失败或结果解析为未知（或检查出错）时状态未知：来源不返回这类通知，在 `notices_unknown` 里写 `scheduled-red-`，唤醒器保留已发送的这类记录，也不发送这类新通知，等下一次读到结果再判定；所以同一次失败只通知一次。队列认领在任何状态下都生效：来源每次都把未完成队列行里出现的每个数字写成 `scheduled-red-<数字>`，列在 `notices_cleared` 里，经报告交给唤醒器；已发送记录按会话存在 `state_dir/wake-state.json` 的 `global_woken` 里，唤醒器从每个会话的记录中清除这些 key，不只清当前 `fallback_role` 会话的。

守卫在停止时会调用来源的 `pr_state`、`branch_tip`、`branch_activity`。这些调用的超时之和要明显小于 hook 超时（示例为 30 秒），否则 hook 被杀掉就无法拒绝。

### 唤醒与全局通知

报告写出后，`work-owed-watch.py` 调用守卫的 `wake`：向每个逾期项负责人会话的收件 socket 发一条 JSON 用户消息（socket 路径取自环境变量 `CLAUDE_CODE_MESSAGING_SOCKET`，在 `--role` 登记时和每次 Stop 时记入 `sockets.json`；socket 文件必须存在）。同一负责人、同一批项（项 id 加 head）只发一次，只有发送成功才计入；这批项变了，或清空后又出现，才再发；没有 `ENFORCE-ON` 时只在 `guard.log` 写 `would-wake`。多个报告生成器同时运行时，唤醒状态的读取、发送和写回在 `wake.lock` 下进行，锁被占用时本次跳过唤醒；`sockets.json` 的更新同样加锁（`sockets.lock`）。

唤醒器还读取派工守卫（`dispatch_guard`）的 `owed()`：记录过派工、有空闲槽位和待办项、并且 `dispatch_wake_idle_min` 分钟没有派工（或派工监控报告已过期）时，加一项 `dispatch`，按 `routing.dispatch` 分派，没有规则时发给 `fallback_role`。派工守卫文件不存在时跳过这一项；派工守卫出错，或派工状态文件存在但读不出来时，这一轮既不给派工负责人发唤醒，也不清除它的唤醒记录，其他负责人不受影响；它自己的 `HOLD-DISPATCH` 和周用量上限同样让这一项不出现。

全局通知只发给 `fallback_role` 的会话，条件成立期间每个 key 只发一次，条件确认消失后再出现会再发（输入读不到时不算消失：`rate_limits_file` 没有可读的数值，或没有新鲜报告时的来源通知）：`HOLD` 文件存在；`rate_limits_file` 里的周用量达到 `week_stop_pct`；来源 `collect()` 返回的 `notices`。来源在 `notices_unknown` 里列出的 key 前缀表示这类通知本次读不到：已发送的同类 key 不算消失，同类的新通知也先不发；`notices_cleared` 里的 key 已确认消失，即使属于读不到的类别，也从所有会话的已发送记录中清除。

`state_dir` 下的开关文件：`ENFORCE-ON` 存在时才真正拒绝（缺失时只写日志 `would-refuse`）；`HOLD` 存在时暂停全部拒绝。

### 工作来源接口

`source` 指向一个 Python 文件，里面的 `Source(cfg)` 提供：

- `collect(now)`：返回 `{"items": [...], "suppressed": [(规则, 项)], "failed": [采集器名]}`。项含 `id`、`kind`（`run`、`pr`、`branch`、`leftover`、`wait`）、`minutes`、`branch`、`sha`、`pr`、`head`、`draft`、`busy`、`owner_hint`、`owner_fallback`（`owner_hint` 没有在线会话时再试的角色）、`route_key`、`next`。返回值可另含 `notices`：`[{"key": ..., "text": ...}]`，写入报告，由唤醒器发给 `fallback_role` 的会话；以及 `notices_unknown`：本次读不到的通知 key 前缀列表；`notices_cleared`：这些类别中已确认消失的 key。两者都写入报告。
- `pr_state(number)`：`{"state": "OPEN"|"CLOSED", "isDraft", "headRefOid"}`，未知返回 `None`。
- `branch_tip(branch)`：sha；分支已不存在返回 `""`；未知返回 `None`。
- `branch_activity(branch)`：最新提交或推送的 epoch 秒，未知返回 `0`。

示例来源读取的队列文件，每行一项：`<id>. [<标记> <目标>] {k=v} <时间> (<角色>): <备注> | <更早的备注>`。标记为 `run`、`wait`、`ask`（等协调者回答）、`later`、`done`；目标是 `#N`（PR）或别的行 id。`{pr=#N}` 记这一项的开放 PR，`{owner=<角色>}` 指定负责人。运行目录 `runs_dir/<名字>/` 里：`run-meta.json` 含 `branch`、`started`、`ended_at`（epoch 秒）；`CLAIMED` 写当前负责人，交接就是改写它；`RETIRED` 或 `STOPPED` 表示这次运行已退役。

没推送的分支按下列顺序确定负责人：分支上最近一次 Codex 运行的负责人（`CLAIMED`，其次 `run-meta.json` 的 `owner`）；点名该分支的队列行，或点名该分支开放 PR（`pr=#N`）的队列行上的 `owner=`；该行最新备注里的角色（`owner=` 的角色没有在线会话时也会试它）；`routing`。PR 关联只认同一仓库的 PR，来自 fork 的同名分支不算；`[later]` 裁定写在 `pr=#N` 队列行上时同样作用于该分支。开放 PR 列表读不到时，没推送分支的检查记为失败，沿用上一次的项。所以给 PR 分支的队列行写上 `owner=<角色>`，否则这个分支上没推送的提交（例如合并基础分支）被拦下时，按 `routing` 分派。

示例来源还做这几件事：没推送的分支若与某个开放 PR 的 head 是同一提交（即使远端跟踪引用没拉取）则搁置；分支的提交全部已在 `base_ref` 或某个开放 PR 的 head 里（先看祖先关系；含合并提交的分支只认祖先关系；其余用 `git cherry` 判断补丁等价，结果按各 tip 的 sha 缓存在 `state_dir/contained-cache.json`）则不列为没推送或遗留项；停滞 PR 的负责人先取队列行 `{pr=#N}` 花括号里的 `owner=`，再取备注里的角色；最近 `run_start_grace_min` 分钟内有提交、并流入该 PR 的本地分支（PR 的 head 分支、`pr=#N` 队列行点名的分支、PR head 的祖先）使该 PR 被搁置。示例来源没有做的事：不设置 `busy`（守卫支持，来源可自行设置）；`[wait]` 只搁置分支，不搁置 PR；没有心跳、合并队列搁置和运行事件上报。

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

每个会话在开始时登记一次角色：推荐用 `tools/lane-register.py`（SessionStart hook，见「并行会话」）；也可手工运行 `python3 ~/.claude/hooks/work-owed-guard.py --role <角色名>`，同一项目只选其一。报告生成器用 cron 或 launchd 定时运行 `python3 ~/.claude/tools/work-owed-watch.py`。测试：`python3 -m pytest hooks/tests/test_work_owed.py`。

## 并行会话（lane）

大项目同时开几个会话时，每个会话持有一个角色，启动时自动登记，收尾时按清单停。完整说明见 `docs/lanes.md`。

- `docs/lanes.md`：lane 模型、各角色章程（负责什么、绝不做什么、如何交接）、项目如何选角色、启动与收尾流程。
- `templates/lanes/coordinator.md`、`templates/lanes/lanes.example.json`：协调者简报，以及协调者、监督者和工作包负责人三个角色的启动清单示例（`tools/lane-start.py <role>` 读它）。
- `tools/lane-register.py`：SessionStart hook。把当前会话登记为角色（角色取自 `--role`、环境变量 `LANE_ROLE` 或标题 `lane: <role>`），原子写入 `roles.json`，保留其他角色；标题从会话记录读取，刚启动的会话可能还没有标题，可靠做法是设 `LANE_ROLE`。`--check` 列出路由引用了但没有登记的角色。`config/settings.example.json` 里有 `SessionStart` 示例。
- `tools/session-state.py`：协调者状态快照。快照是记录库里的一条 task 记录（`record`），正文为标题行、说明行和编号条目 `N. 文字`。`show` 原样输出；`set N 文字`、`drop N`、`write`（正文从标准输入）经 `records.py task-update --body-file -` 写回，需要环境变量 `RECORDS_ACTOR`。总字符数、条目数、每条字符数任一超过 `max_body_chars`、`max_items`、`max_item_chars`（都是普通配置，默认 6000、40、400）时拒绝写入，退出码 2，正文不变。
  - `hook`：SessionStart 入口。会话在 `roles_file` 里登记的角色是 `role`，时输出快照；`source` 为 `clear`、角色查不到且 `cwd` 等于 `workspace_root` 时只输出一行 `clear_hint`；其他情况什么也不输出。出错只向 stderr 写一行并退出 0。Claude Code 对每个 hook 的输出限 10000 字符，上限应低于它。
  - `check [--brief]`：把快照与进行中的工作对账。列出 `runs_dir` 里最近 `run_lookback_hours` 小时内、属于本会话而快照未提及的 run（missing）、已验收且 `clone` 工作区仍有未提交改动超过 `dirty_grace_min` 分钟的 run（owed）、快照提及的 run 在快照之后已结束（changed）、可从快照删去的条目（stale），以及未推送的分支。`queue_record` 与 `queue_parser` 都配置且解析工具存在时，另核对属于本角色的 `[run]` 队列行；任一为空则跳过。另做内容漂移检查：条目里的 `#N` 对应的 PR，若在 `github_cache_dir` 的 `snapshot.json` 中已不再开放、头提交与条目写的 sha 不符，或有晚于条目设置时间的审查结论，报 drift（`home_repos` 之外的仓库前缀的 `#N`、前面带 base/local/unpushed 的 sha 不计）。各条目的设置时间记在正文标题部分的 `<!-- set-times ... -->` 行；缓存比条目更旧时跳过该条并写入 notes，缓存缺失则不检查。整个检查受 `check_deadline_s` 秒限制，超时或出错只报 incomplete，不拒绝。有 missing、owed、changed 或 drift 时退出码为 1。
  - 运行位置：`hook` 在协调者会话启动时于快照后追加一行（至多 300 字符）；`hooks/dispatch-stop-guard.py` 的 `_snapshot_reason` 在协调者结束回合时调用同一检查，同一组缺项每个会话只拒绝一次。`stop_refuse` 为 `true` 才拒绝，否则只写日志；这是配置开关，默认值见示例配置。
  - 配置：`config/session-state.example.json`，复制为 `~/.claude/tools/session-state.json`，或用 `SESSION_STATE_CONFIG` 指定。`config/settings.example.json` 里有 `startup|resume|compact|clear` 的 `SessionStart` 示例。
- `tools/lane-wind-down.py`：收尾计划，默认 dry run（`--dry-run` 显式写出也可）。列出协调者要停的定时任务和监控、发给每个 lane 的停止消息、恢复记录骨架，并读欠账报告列出仍欠的项。`--apply --resume-file` 才写恢复记录（文件已存在则拒绝，`--overwrite` 才替换）。
- `tools/usage-threshold-warn.py`：读限额 JSON 的 `rate_limits.seven_day.used_percentage`（兼容根上的 `seven_day`），达到阈值（默认 85，`LANE_WARN_AT` 可改）退出码为 3。
- 测试：`python3 -m pytest tools/test_lanes.py`。

## Wave

一次分拣选出点名的队列项和本 lane 的就绪项，从同一个基础提交并行开发。成员分支在 wave 收尾前不推送；收尾时整批集成一次、验证一次，然后一起发布。

### 流程

1. `wave.py open`：读队列文件，选出点名的项和本 lane 的就绪项（见下面「就绪」），记录基础提交（先 fetch，默认取 `<remote>/<main>`）和收尾期限。已有开放 PR 的项直接成为成员，其余列为待派。
2. 派工：`rdispatch.py run` 的规格写 `"wave": "<id>"`，可省略 `base`，默认取 wave 的基础提交；写了 `base` 时，它解析出的提交必须等于 wave 的基础提交。派工开始时分支登记为成员，派工结束（通过、交回、拒绝或被 `reap` 收尾）时标记为已结束。已是成员的分支再修一轮，仍用 `local-agents-run.py run <task> --repo <repo_key> --base <基础提交> --branch <分支> --wave <id>`。没有 Codex 运行的分支用 `wave.py add` 登记，用 `wave.py mark --branch <分支> --ended` 标记结束。
3. 收尾 `wave.py close <id>`：所有成员运行都已结束，或开启后已满 `close_after_h` 小时，才能收尾。到期仍在运行的成员移出 wave，按普通规则处理。`--dry-run` 用 `git merge-tree` 预演合并顺序和冲突，不写任何引用或工作树。
   - 带迁移的成员先合，按迁移链排序：先把链上前一个成员合进来，再运行 `migrations.rechain` 重新编号。
   - 所有成员按顺序合进基础提交上的集成引用 `refs/waves/<id>/integration`。只在 `generated_files` 上冲突时取本方并运行 `regenerate`；其他冲突的成员不进集成。全部合完后再运行一次 `regenerate`。
4. 验证 `wave.py verify <id>`：在集成提交的临时工作树里运行 `verify.command`。失败按成员归因；修好成员分支后重新 `close`，再用 `verify --delta` 只重跑上次失败的部分。通过时记录各成员的 head 和集成 head，并在 git 公共目录的 `pass_marker_dir` 下为每个 head 写一个标记。
5. 发布 `collect-to-pr.py --repo <repo_key> --wave <id> [--spec <json>]`：整个 wave 只发布一个 PR。从收尾时建好的集成提交建分支 `wave/<id>` 并推送；集成引用已不是记录的提交时，拒绝发布。首次发布用 `--spec`（`{title, body, draft}`，`-` 表示从标准输入读）里的标题和正文开 PR，PR 号写回 wave 文件；之后重跑会推到同一个 PR。成员分支不各自开 PR。`wave.py passed-heads` 列出这个 PR 和它的集成 head，供合并队列整批合并。

### 欠账规则

`hooks/work-owed-guard.py` 对 wave 成员分支放宽欠账：wave 收尾（最晚为收尾期限）后再过 `grace_min` 分钟，成员分支才算欠账。wave 状态或配置读不出时，按原来的 `branch_min_age_min` 规则判断。`work-owed-watch.py` 的报告在 `suppressed` 里写明分支属于哪个 wave、从何时起欠账。

### 配置

`WAVE_CONFIG`（默认 `~/.claude/tools/wave.json`），示例见 `config/wave.example.json`。下面的时长和数量都是普通配置：

- `repo_key`：成员运行用的 local-agents-run 仓库键。`clone`：集成用的本地克隆（`WAVE_REPO` 可覆盖）。`remote`、`main`：默认 `origin`、`main`。
- `wave_dir`：状态目录，每个 wave 一个 JSON 文件（`WAVE_DIR` 可覆盖）。
- `close_after_h`（4）：开启多久后到收尾期限。`grace_min`（240）：收尾后多久成员分支开始算欠账。
- `queue_file`、`gh_repo`、`ready_marks`（`["next"]`）：分拣来源，见下面「就绪」。不设 `queue_file` 时跳过分拣，成员只经 `run --wave` 或 `wave.py add` 加入。
- `generated_files`、`regenerate`：生成文件清单和重新生成命令（参数数组，在集成工作树里运行）。
- `migrations`：`dir`（Alembic 风格，文件里有 `revision` 和 `down_revision`）、`rechain`（参数数组，`{wt}` 和 `{base}` 换成成员工作树和链上父提交）、`heads_check`（集成后检查迁移只有一个 head）。不设即不按迁移排序。
- `verify`：`command`（参数数组）、`timeout_s`（10800，一次完整验证的时间预算）、`env`（额外的环境变量）。
- `pass_marker_dir`（`targeted-ok`；设为 `""` 不写标记）、`sign_commits` 和 `git_signed`（成员分支上的合并和重新编号提交是否签名、用哪个 git 包装）、`commit_trailer`。
- `risks`（`money`、`stop`、`security`）：标了风险的成员只能带一个队列项，单独成 PR。`risk_hint`：分拣时匹配队列行文字，命中的待派项标 `risk?`。

### 就绪

队列文件沿用欠账守卫示例来源的格式（见上文「工作来源接口」），由 `tools/work_sources/gh_queue.py` 读取。候选行只有两类：被 `open --item` 点名、或其 `{pr=#N}` 被 `open --pr` 点名的行；最新备注里的角色等于 `open --lane` 的行。候选行中下列行会被选中：被点名；标记属于 `ready_marks`；`[wait]` 行的依赖都已解决（判断与欠账守卫相同）；`[wait]` 行的每个目标都在本次选中的项或它们的 PR 里。不给 `--item`、`--pr`、`--lane` 时什么都不选。`--pr` 给出的编号没有对应的队列行时拒绝，不建波次。带 `{hold=…}` 的行和标记为 `done`、`later`、`ask` 的行不选。行上的 `{pr=#N}` 指向开放 PR 时，该 PR 的分支直接成为成员。

### 验证命令约定

`verify.command` 在集成提交的分离工作树里运行，标准输出和标准错误追加到 `<wave_dir>/<id>.verify.log`。环境变量：`WAVE_ID`、`WAVE_BASE`、`WAVE_HEAD`、`WAVE_MEMBERS`（JSON，成员编号到 head）、`WAVE_LOG`、`WAVE_RESULT`；`--delta` 时另有 `WAVE_DELTA`，指向 JSON 文件 `{"test_ids", "tests", "steps"}`。命令把结果以 JSON 写入 `WAVE_RESULT`：`status`（`pass` 或 `fail`）、`drop`（失败归因的成员编号）、`tests`、`test_ids`、`steps`、`reason`、`degraded`、`seconds`、`runner`。没写结果、超时、`degraded` 为真，或失败却没指出任何测试和步骤时，记为 `undecided`，既不算通过也不算失败。

测试：`python3 -m pytest tools/test_wave.py`（只用临时 git 仓库，不需要注册表文件）。

## 远程派工 rdispatch

`tools/rdispatch.py` 把一次编码任务派到构建节点上的模型，由派工器自己验收，主会话只收到一张简短回执。派工引擎仍是 `local-agents-run.py`：rdispatch 只给 `run --host` 加了 `--verify-file`、`--seed-patch` 和 `--engine` 三个参数；不带这些参数时，节点上的 `run.sh` 与原来逐字节相同。

### 用法

```bash
/usr/bin/python3 ~/.claude/tools/rdispatch.py run <<'EOF'
{"task": "fix-x-1", "difficulty": 3, "difficulty_reason": "边界处理明确，改动限于一个模块", "goal": "修正 x 的边界处理并补一个回归测试",
 "allowed_write_paths": ["src/x.py", "tests/x/"], "verify_cmd": "python -m pytest -q tests/x/test_x.py",
 "base": "origin/main", "branch": "fix/x-1"}
EOF
```

- 必填：`difficulty`（1 到 5 的整数，由派工的会话判断）、`difficulty_reason`（一句话说明为什么是这个难度）、`goal`、`allowed_write_paths`、`verify_cmd`、`base`（带 `wave` 时可省略）、`branch`。`branch` 已在本地存在且 `apply` 为 true 时，这次派工是该分支的修复轮：从分支头开始，`base` 必须是分支头的祖先；分支已签出的工作树必须干净，验收通过的补丁应用到那个工作树。`allowed_write_paths` 的每一项是仓库内的相对路径或 glob；不含通配符的路径同时覆盖它下面的所有文件。不能是绝对路径，不能含 `..`，也不能是 `*` 或 `**`。不填 `repo` 时取配置里的 `default_repo`。`verify_cmd` 里像仓库文件的路径在基础提交的根目录下不存在、又不在 `allowed_write_paths` 内时，只在回执里提示，不拒绝：命令可能先切换目录，也可能自己生成该文件；验收真的没有选中测试时，由下文的 `verify_no_tests` 规则在第一次尝试后交回。
- 可选：`provider`（指定试用某个 provider）与 `provider_reason`：有效级别不高于 `limits.provider_reason_max_level`（默认 3）时，指定 `provider` 必须同时给出非空的 `provider_reason`，否则拒绝；省略 `provider` 由梯级自己挑选。`review_round`（这次派工是第几轮审查修复，非负整数，只记入回执和遥测，不改变有效级别）、`package`（`slim` 或 `refactor`：各自有最低难度，有效级别取 `difficulty` 与该最低难度中较大者，且必须写 `steps`）、`wave`（见上文「Wave」）、`allow_duplicate`（原因字符串，传给 `local-agents-run.py run --allow-duplicate`：队列项已由别的分支、PR 或运行承载时仍然派工）、`steps`、`context`（`{"interfaces": [路径], "slices": [{"path": 路径, "lines": "A-B"}]}`）、`timeout_sec`、`max_turns`、`max_diff_lines`、`repair_rounds`、`max_rungs`、`apply`（默认 true，验收通过后把补丁应用到本地 worktree）、`fallback_provider`（另一个配了 `rungs` 的 provider，只在 `provider` 也指定了配有 `rungs` 的 provider 时可写：梯级在指定 provider 的 `rungs` 之后接上它的 `rungs`，同属试用级；指定的 provider 不可用或运行时出现基础设施故障，派工转到它，两者都不可用才交回；不写时照旧交回，指定试用某个模型的派工不会被悄悄换掉；回执的标题行和每次尝试都写明实际运行的 provider）、`run_checks`（默认 true；为 false 时任务说明要求模型不跑任何测试和检查，包括仓库自己的说明要求的那些，验收命令只由派工进程在运行结束后执行；用于只读或只写报告的任务，例如识读图片）、`seed_dispatch`（一次已结束派工的 id：取它最后保留的补丁，经 `--seed-patch` 放进每一级第一次尝试的工作区，任务说明让模型先跑验收命令；两次派工的基础提交必须相同。用于交回的补丁只差修正规格，例如 `verify_cmd` 写错）。交回回执的 `next:` 按情况指路：验收已通过、只是应用失败的，用 `local-agents-run.py report <task> --repo <repo> --wt <基础提交上的干净 worktree>` 应用；没通过的，带上 `seed_dispatch` 重新派工。
- 结构化字段（可选）：
  - `red_test`：pytest 节点 id 的列表，相对仓库根，形如 `tests/test_x.py::test_y`。`verify_cmd` 通过后，同一个验收脚本再跑两遍：在改动后的检出上，每个都必须通过；在基础提交的副本上，只放进补丁里测试文件的改动（`test_*.py`、`*_test.py`、`conftest.py`、`tests/` 或 `test/` 下的文件，以及这些 id 所在的文件），每个都必须以失败结束。结果从 pytest 的 junit XML 读取，error、skipped 和没有收集到的测试都不算失败。副本用 `git read-tree` 和 `git checkout-index` 建在运行的 `$TMPDIR` 下，不登记为 worktree；运行时把副本放在 `PYTHONPATH` 最前面，让它的代码排在已安装的包之前。pytest 命令取配置项 `pytest`（默认 `python3 -m pytest -p no:cacheprovider -q`）。
  - `must_not_change`：路径、目录前缀或 `路径::函数`（类方法写 `类.方法`）的列表。它和白名单一起在验收前检查，补丁碰到任一项就拒绝。`路径::函数` 在派工开始时按基础提交用 `ast` 求出函数的行范围（含装饰器），只有改动的行落在范围内才拒绝；基础提交里没有这个函数时，规格不合格。
- 每次派工都要求模型在任务文件所在目录写 `report.json`，形如 `{"changed": [{"file", "line", "reason"}], "red": [{"test", "base_outcome", "evidence_line"}], "green": {"cmd", "passed", "failed"}, "pins_to_rerecord": [], "not_done": []}`；没跑测试时 `green` 写空命令和 0。派工器只检查结构和类型，回执打印精简的一行；`last-message.md` 照旧保留。验收已通过、但 `report.json` 缺失或不是 JSON 对象时，派工器不再修复，而是按补丁和验收结果自己写一份最小的 `report.json`（带 `synthesized: true`，`changed` 取自补丁，`pins_to_rerecord` 为空，`not_done` 注明未知），回执的报告行标 `report=synth`；执行方留下的原文改存为 `report.executor.json`。
- 可选的验收规则，默认都关闭，都是普通配置，示例见 `config/rdispatch.example.json`：
  - `require_design_record`：`enabled` 为 true 时，有效级别不低于 4 且 `allowed_write_paths` 与 `paths` 重叠的派工必须带 `design_record`，该任务记录的 `State model`、`Invariants`、`Verify` 三节都非空，且 `Verify` 写明测试 id（`路径::名称`）或命令；否则拒绝。
  - `cheap_verify_first`：`enabled` 为 true 且 `spec.repo` 在 `repos` 里时，验收脚本先运行 `cmd`（仓库的快速检查阶段），失败则不再跑指定的测试；`max_seconds` 是启用它的时长上限（实测值）。
  - `refuse_added_tests`：`enabled` 为 true 时，补丁新增测试文件或测试函数而规格没有 `test_approval` 就拒绝；`test_approval` 必须是库里存在的、种类为 `ruling`、状态为 `current` 或 `decided` 的记录 id，否则规格被拒绝。
  - `limits.review_round_budget`（默认 2，规格里的 `review_round_budget` 可覆盖）：写进任务说明，执行方在这个审查轮数用完时停手，在 `not_done` 里报告需要重新设计。
- `goal` 写一句话，细节放进 `steps`。超过 `limits.goal_sentences` 句（默认 2）时规格不合格，拒绝信息写明句数。
- 「」检查只看主会话自己写的 `goal`、`steps`、`allow_duplicate` 和 `rulings`。local-agents-run 的 `run` 提供 `--quotes-checked` 时，rdispatch 传这个参数，local-agents-run 就不再检查整份任务正文，因为正文里的仓库内容片段和日志可能引用界面文字。
- 退出码：0 表示通过；3 表示交回主会话；2 表示规格不合格或环境不允许，没有派工。`run --dry-run` 只打印任务正文和模型梯级。
- 其他子命令：`status [--all]`、`receipt <id>`、`ack <id>`（接手交回的任务后确认）、`abort <id>`、`collect <id>`（派工进程已经不在、远端运行还在时接管：照常走闸门、验证和完整性检查，写出回执；不做修复轮，也不换下一级模型）、`reap [<id>]`（派工进程已经不在时收尾，会中止仍在跑的远端运行；节点可达但运行目录已不存在时视为已消失，wave 工具报分支「不是成员」时视为无需收尾）。派工进程只在启动时载入一次 local-agents-run；启动后读到的主机条目留在句柄里，之后的轮询不再重读主机文件。local-agents-run 拒绝它的配置文件时，派工进程重新载入 local-agents-run 再试一次。

### 一次派工的过程

1. 按有效级别排出模型梯级：有效级别取 `difficulty` 与 `package` 的最低难度中较大者，梯级是配置里 `levels` 从这一级到 L5 的条目，每级主选（`primary`）在前、备选（`fallback`）在后，同一模型在多个级别出现时只排一次。同一级里相邻、`balance` 值相同的条目属于一个均衡组：组内按各 provider 当前活动运行数从少到多排序，相同时最久未被派工的在前（顺序取自最近的派工状态，读不到时保持配置顺序）；活动运行数由 local-agents-run 登记的运行按 provider 统计，排序前先刷新一次节点状态，节点上已经结束的运行不计入。均衡组内某个 provider 没有可用节点而同组后面的另一个有时，转到那一个，不占用梯级数。某级配了 `share` 时，任务名的 sha256 前 8 位十六进制数除以 `0xffffffff` 小于 `share.fraction` 的任务，把 `share` 的模型排在该级最前。`spec.pool` 已不再接受，写了会被拒绝。不可用的 provider 跳过，并写进回执。`codex` 以外的 provider 都经 pi 运行（见「pi 节点」）；它在 `enabled` 为 false 或处于 `peak_utc` 时段时不可用，配了 `tunnel` 的 provider 在服务端没有空闲槽位或答 5xx 时也不可用；local-agents-run 的周额度闸门关闭时 `codex` 不可用，梯级转到经 pi 运行的 provider。spec 用 `provider` 指定一个配了 `rungs` 的 provider 时，梯级先是它自己的 `rungs`，之后照常接各级的梯级（各级里该 provider 的条目除外）；它的 `rungs` 都不可用，或者在这一级运行时出现基础设施故障（服务端出错、没有可用节点）时，派工直接交回；只有模型做了但没通过验收，才接着走下一级：模型没通过验收时，派工跳到第一个属于更高级别的条目，同级的备选只在主选不可用（出错、高峰时段、节点忙）时顶上，不因验收失败而尝试。
2. 选有空位、未在冷却期的节点，按 `base` 建独立检出；local-agents-run 的 `run` 支持 `--slot-limit` 时，启动命令带上该节点生效的槽位上限（与选节点时用的同一个值）。local-agents-run 的 `run` 提供 `--gate-only` 时，派工器先用它跑一遍启动闸门，再写任务记录；闸门拒绝时不留下任务记录，回执写明拒绝原因。已经写下却从未启动的任务，用 `local-agents-run.py retire <任务> --reason <原因>` 收尾：它为该任务建目录并写入 `RETIRED`，状态列表和看门程序就不再把它列为未开始。任务正文只含目标、步骤、允许路径、验收命令、限额和指定的接口摘要与文件切片，不带主会话的历史。
3. 模型退出后，派工器取回补丁，检查改动路径是否都在白名单内、是否碰到 `must_not_change`、改动行数是否超过上限。都通过后才写 go 文件，节点趁环境还在时运行 `verify_cmd`，带 `red_test` 时接着跑红绿两遍测试。`verify_cmd` 在子 shell 里运行，`TMPDIR` 换成 `/tmp/rdv.XXXXXX` 这样的短目录、退出时删除（删除路径在设置 trap 时就已展开，`verify_cmd` 再嵌套一层子 shell 运行，它自己的变量影响不到清理）：运行自己的 `$TMPDIR` 层级太深，测试在其下建的 Unix socket 路径会超过约 103 字节的上限。验收通过后，派工器读取 `report.json`。验收脚本和 `run.sh` 用 sha256 校验，验收前后补丁摘要必须一致。
4. 处理结果：
   - 验收退出码非 0：以失败补丁为种子，附上压缩后的错误，最多修 `repair_rounds` 轮；同一错误指纹出现两次就停止修复。同一次派工里，两个不同的补丁验收失败、压缩后的错误输出相同（且不为空；只忽略耗时和内存地址，其他数字都要相同）时，判为规格或环境问题，以 `verify_same_failure` 交回主会话，不换下一级模型；补丁相同时照原规则处理。
   - 验收失败、且输出显示没有选中任何测试时，判为规格问题，以 `verify selected no tests` 立即交回主会话，不再修复，也不换模型。判断依据是配置项 `verify_no_tests`（普通配置）：退出码和逐行匹配的正则组成的列表，默认 `5`（pytest 没有收集到测试）、`^collected 0 items\s*$`、`^=* ?no tests ran in [\d.]+s`（pytest 的结尾摘要行）和 `^\s*No test files found`（vitest）；正则对每一行单独从行首匹配（配置里不写 `^` 也一样），测试输出里引用到这些文字不算；验收通过时不看这一项。
   - 红测试在改动上没通过、在基础副本上没失败，或 `report.json` 是 JSON 对象但结构不合格：以这次的补丁为种子，附上原因再修一轮（共 `limits.check_repairs` 轮，默认 1）；仍不满足就交回主会话，不换下一级模型。
   - 路径越界、碰到 `must_not_change`、超过改动上限或补丁为空：保存失败补丁，写一条不超过 `error_chars` 字的提示，只重置这个节点的检出，换梯级上的下一个模型；梯级用完后交回主会话。同一次派工里每种原因保留最新一条提示，下一次尝试的任务说明带上全部原因的提示，后来的失败不会冲掉先前另一种原因的提示。
   - 基础设施故障（ssh 不通、节点忙、API 错误、卡死）：节点进入冷却，冷却时间逐次加倍；本机自己的 ssh 报 `No user exists for uid` 时是本机的用户查询失败，节点不进入冷却；换节点或同级模型重试，不算升级。
   - 超过 `timeout_sec` 或 `max_turns`（按完成的工具调用计数）时中止；运行中的工作区相对基础提交的差异（含未跟踪文件）连续 `limits.idle_abort_min` 分钟（默认 60，可在 `providers.<名>.limits.idle_abort_min` 覆盖）没有变化时也中止，原因写作 idle。读不到差异（没有检出、基础提交不可解析或有未跟踪文件读取失败）时这一项不起作用。
5. 回执不超过 `receipt_lines` 行，完整日志在 `<state_dir>/runs/<id>/`。每次派工在 `<state_dir>/telemetry.jsonl` 追加一行，含 task_id、level（有效级别，如 `L3`；走了 `share` 的写 `L4+share`）、model、effort、node、status、escalated、tokens、wall_time 等字段。

### Hooks（`hooks/remote-dispatch-guard.py`）

- PreToolUse（Bash）`pre`：拒绝直接启动 Codex 的命令 `local-agents-run.py run`、`codex-queue.py submit` 和 `codex-queue.py drain`，派工一律走 `rdispatch.py run`；`--help`、`--dry-run` 和只读、收尾命令（`status`、`report`、`retire`、`cancel`、`list`）不受影响。`hooks.direct_codex_wave_open` 为 true（默认）时放行 `local-agents-run.py run --wave`，留给成员分支的修复轮。这项拦截不看 `ENFORCE`，单独的关闭开关是 `<state_dir>/hooks-off/direct-launch`。拒绝 force-push（`--force`、`-f`、`--force-with-lease`、`+refspec`，只认命令位置上的 `git ... push`）；拒绝递归删除 `/`、家目录、`~/.claude`、`local-agents-run.repos.json` 里的仓库根目录和 worktree 父目录，以及 `hooks.protected_paths` 里的路径。在构建节点上用裸 ssh 启动编码 agent、派工规格缺 `verify_cmd` 或 `allowed_write_paths` 这两种情况默认只记日志，`<state_dir>/ENFORCE` 存在时才拦截。
- PostToolUseFailure（Bash）`post-failure`：派工命令异常结束时，提示用 `status` 查看、用 `reap` 收尾。
- PostToolUse（Edit|Write|MultiEdit）`post-edit`：改完 .py 做编译检查，改完 .json 做解析检查；失败时退出码 2。hook 自身的解释器编译 .py 报错时，用本机更新的 python3 复核；没有更新的解释器就放行。
- PostToolBatch `batch`：同一批有两个以上派工时，汇总各自的回执首行，并指出允许路径重叠的组合。
- SessionEnd `session-end`：给本会话还没结束的派工打上 `session_ended` 标记。
- Stop：`dispatch-stop-guard.py` 调用 `stop_reason()`。本会话有派工进程已消失的派工，或有未确认的交回时，拒绝结束这一轮；同一组欠账最多拒绝 `stop_block_cap` 次。
- 关闭开关：环境变量 `REMOTE_DISPATCH_HOOKS_OFF=1`，或建 `<state_dir>/hooks-off/all`、`<state_dir>/hooks-off/<模式>`（模式名同上，Stop 检查为 `stop`）。任何异常都放行（退出 0），并写进 `<state_dir>/hooks.log`。
- 注册：`config/settings.example.json` 里有这五个条目。

### 配置

- `levels`（`L1` 到 `L5`）按难度路由：每级的 `entries` 列出 `provider`、`model`、`effort` 和 `role`（`primary` 或 `fallback`），可选的 `share` 给出 `fraction` 和一个模型。`packages` 里的每一项用 `min_difficulty` 设定该类任务的最低难度，`require_steps` 要求必须写 `steps`。示例配置里这些都是普通配置，按自己的模型和节点调整。
- 把 `config/rdispatch.example.json` 复制为 `~/.claude/tools/rdispatch.json`，或用 `RDISPATCH_CONFIG` 指定路径；指定的文件不存在、读不了或不是 JSON 对象时，`rdispatch.py` 拒绝运行，不改用默认值。节点名取自 `local-agents-run.hosts.json`；`providers.codex.host_flag_by_repo` 写成 `{"<仓库键>": "<主机字段>"}` 时，该仓库只用这个字段为真的节点。
- `providers` 里 `codex` 以外的每一项是一个经 pi 运行的 provider，名字就是 pi 的 provider id，梯级里的 `model` 是 pi 的模型 id。字段：`enabled`、`peak_utc`（该 provider 的高峰价时段，这段时间跳过）、`nodes`、`host_flag_by_repo`（与 `codex` 相同）。只用 `local-agents-run.hosts.json` 里有 `pi` 字段的节点，与 Codex 共用节点的运行名额。
- 只有本机能访问的模型服务（例如在本机所在的私有网络里）：给 provider 配 `tunnel: {"target": "<主机>:<端口>", "port": <节点端口>}` 和 `pi_models`（pi `models.json` 里单个 provider 的内容，不写 `baseUrl`）。每次运行时 rdispatch 从本机开一条 `ssh -R 127.0.0.1:<节点端口>:<target>` 反向隧道，经隧道确认服务应答后写入模型文件（`baseUrl` 指向隧道），运行结束时关闭隧道；隧道另有远端 `sleep` 兜底，派工器意外退出也会在限时后断开。可用性检查直接从本机访问 `<target>/slots`，不经代理。`tunnel.warmup_cmd`（命令参数列表，例如对模型主机执行一次网络层 ping）配了时，检查因服务端出错或连不上而失败，会先运行这条命令（限时 `slot_check_sec`），再检查一次；仍不行才算不可用。预热结果写进跳过原因，检查通过时写进这一级第一次尝试的记录，回执里也会列出。
- provider 的 `limits` 可以给它的梯级压低 `timeout_sec`、`max_turns`、`repair_rounds`（取与 spec 中较小的值）；`max_turns` 写 `null` 时，这个 provider 的运行不限工具步数，仍由 `timeout_sec` 和 `repair_rounds` 限定。`rungs` 是只在 spec 指定该 provider 时使用的梯级，适合试用期的模型：配了 `rungs` 的 provider 即使出现在 `levels` 里，没有被 spec 指定时也会跳过，不会被自动选用。
- 模型服务端故障（provider 经 pi 报 API 错误，或隧道不通）记为 `endpoint`：不让节点进入冷却，也不换节点重试。
- `limits` 里的值都是普通配置，有默认值，可以逐项覆盖。
- 不支持 wave：wave 成员继续用 `local-agents-run.py run --wave`。
- 测试：`python3 -m pytest -q tools/test_rdispatch.py hooks/tests/test_remote_dispatch_guard.py`。

## 审查轮次上限

一个 PR 自上次重新设计以来，远程审查已在 `max_rounds`（默认 3）个或更多 head 上运行过时，`tools/round-gate.py` 拒绝再向它推送修复，要求先重新设计。

- 轮次：作者登录名等于 `review_author` 且账户类型为 `Bot` 的审查，正文里有 `review_marker` 标记时计一个 head（按该审查的 `commit_id` 去重，标记只用来选中审查），只统计最近一次被接受的重新设计提交之后的 head。同一分支有多个开放 PR 时逐个检查，任一个到上限就拒绝。
- 重新设计：提交的尾注块（由 git 解析，正文里引用的同样文字不算）里有 `Redesign-Record: <记录 id>`，且 `redesign_check` 接受该记录。同一个记录 id 只重置一次计数；PR 上已有的 id 再次出现不算。计数和已用 id 都只看 PR 自己的提交（不在 `<remote>/<main>` 上的提交），不设条数上限。
- 放行：没有开放 PR 的分支；轮次未到上限；本次推送里分支自己的新提交都是合并 `<remote>/<main>` 的两父合并提交（重新生成文件、迁移重新编号和哈希固定值要放在这个合并提交里，合并之后再加的提交会被拒绝）。
- 检查某个 PR 时，`round-gate.py` 先把它未解决的审查线程打印到标准错误（只是报告，读取失败不打印也不拒绝）。
- 读不到 GitHub 或记录时拒绝推送，稍后重试。需要比较的已审 head 在本地取不到、校验命令启动失败、超时，或退出码既不是 0 也不在 `redesign_reject_exit` 里，都按读不到处理。

在仓库的 pre-push hook 里对每个推送的引用调用一次（hook 从标准输入逐行读到 `<本地引用> <本地 sha> <远程引用> <远程 sha>`，`branch` 取远程引用去掉 `refs/heads/` 后的部分；hook 的第 2 个参数是推送地址，传给第 4 个参数）：

```sh
/usr/bin/python3 ~/.claude/tools/round-gate.py "$local_sha" "$remote_sha" "$branch" "$2" || rc=1
```

配置：`ROUND_GATE_CONFIG`（默认 `~/.claude/tools/round-gate.json`），示例见 `config/round-gate.example.json`。都是普通配置：

- `gh_repo`：存放 PR 的仓库 `owner/name`，留空时用推送目的地（未给推送地址时取 `remote` 的推送地址）；PR 的 head 归属取推送目的地的 owner，所以从 fork 推送时把 `gh_repo` 设为上游仓库，并把 `pr_remote` 设为指向上游的远程名（PR 引用从它拉取，留空时用 `remote`）。`remote`、`main`：默认 `origin`、`main`。
- `max_rounds`（3）：允许的审查轮次。
- `review_author`（`remote-codex-review[bot]`）：审查 App 的完整登录名；只计登录名完全相同且账户类型为 `Bot` 的审查。
- `review_marker`：审查正文里标记已审 head 的正则，第 1 组是 head 的 sha。
- `trailer`（`Redesign-Record`）：重新设计提交的尾注名。
- `redesign_check`：检查记录的命令（参数数组，`{id}` 换成记录 id，`{pr}` 换成 PR 编号），退出码为 0 且输出含 `redesign_cite`（同样替换 `{id}`、`{pr}`）时接受。命令要能证明这是协调者为该 PR 批准的重新设计，例如记录里写明规则编号和 `#{pr}`。留空时不接受任何重新设计，示例配置也留空：装好能读取结构化字段（记录类型、PR 编号、批准人）并确认协调者已为该 PR 批准的校验命令后再填。
- `redesign_reject_exit`（`[1]`）：校验命令表示“记录被拒绝”的退出码；其他非 0 退出码表示读不到记录。校验命令应给读取失败单独的退出码。

## 本地敏感信息不提交

这个仓库是公开的，只放能分享的东西。下面这些留在本机，不要提交：

- `settings.json`、`settings.local.json`、记忆、历史、会话数据、凭据。
- `local-agents-run.hosts.json`、`local-agents-run.repos.json`：里面有节点主机名、代理和本机仓库路径。`local-agents-run.py` 从 `~/.claude/tools/` 读它们，自己建一份。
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
