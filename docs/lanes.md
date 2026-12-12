# 并行会话（lane）的启动与收尾

一个大项目同时开几个 Claude 会话，每个会话只负责一类工作，这样的会话叫 lane。本文规定角色、职责、交接，以及统一的启动和收尾流程。角色名和文件名保持英文，说明用中文。

## 要解决的两个问题

- 启动靠手工：lane 没有登记到 `roles.json`，它名下的工作项在停止守卫里找不到负责人，全部落到 `fallback_role`（协调者），协调者的停止被挡住数小时。登记必须在会话启动时自动完成。
- 收尾靠手工：用量接近周限额时，协调者逐项取消定时任务、停监控、给每个 lane 发停止消息、写恢复记录、确认没有 lane 还在干活。步骤靠记忆，容易漏。

## 模型

- 协调者（`coordinator`）：唯一的调度者，做需要判断的事：设计、裁定、用户问题、运行的 spec。它也是 `fallback_role`：没有登记会话的角色，其工作项在 supervisor 不可达时落到它。
- supervisor（`routine_role`，默认 `supervisor`）：接例行工作，填满空闲 worker、收取运行、处理积压。见「例行唤醒交给 supervisor」。
- lane：只做一类工作，持有一个角色名。同一角色默认只开一个会话；积压由该 lane 自己的 subagent 分担，不加编号会话（见「lane 的 subagent」）。
- 登记表 `roles.json`：`{"roles": {"<role>": {"session": "<id>", "at": <epoch>}}}`，位于欠账守卫的 `state_dir`。
- 路由 `routing`（在 `config.json` 里）：把工作项按类型和匹配文字分给角色。路由里出现、但 `roles.json` 里没有的角色，就是未登记的角色。
- 欠账守卫（`hooks/work-owed-guard.py`、`tools/work-owed-watch.py`）：读路由和登记表，决定某个会话停下时有没有欠账。

## 角色章程

每个角色的完整简报在 `templates/lanes/<role>.md`。下表只列归属和禁令。

| 角色 | 负责 | 绝不做 |
| --- | --- | --- |
| `codex-manager` | 把任务派给 Codex worker，管理空闲 worker 和重派 | 不收报告、不提交、不推送 |
| `collector` | 收已结束的运行：读报告、核对改动、提交到分支，写 `CLAIMED` | 不收别的 lane 已认领的运行；不推送；不越出自己负责的主机范围 |
| `closeout` | 推送、开 PR、更新队列标记、合并后清理 | 没有 collector 的证据（报告和测试结果）不推送；不改代码内容 |
| `review-threads` | 处理审查意见和 hold 标记，回复并解决线程 | 不合并；不为了让检查通过而删除或弱化意见 |
| `ops-watch` | 节点、hooks、CI、运维类工作 | 不改业务代码；不处理审查意见 |
| `dispatcher` | 把一批工作整理成可派发的包（范围、文件、验收、停止条件） | 不实现；不收运行 |
| `coordinator` | 调度、路由、需要用户裁定的事、收尾 | 不做批量实现，不做例行 grep |

通用规则：

- 一个工作项同一时刻只有一个负责人。
- 交接只用可核实的动作。运行的交接必须改写该运行目录里的 `CLAIMED`（守卫先看 `CLAIMED`，再看 `run-meta.json` 的 owner，队列行不能转移运行）；只有归属由队列控制的项，才改队列行。一条消息不算交接。
- 一个 lane 遇到不属于自己的项，转给路由指定的角色，不自己做。
- 报告写在最终消息里，需要保存的文字交给项目的记录系统。

## 谁来决定开哪些 lane

开哪些 lane 由负责的协调者会话决定，不每次问用户。用户已长期批准这一做法，并可随时推翻。

- 每个项目或阶段开始时，协调者按 `templates/lanes/lane-plan.md` 提出 lane 方案：角色、用途、中英双语标题（如 `lane: codex-manager (Codex 派发 / Codex dispatch)`）、模型和推理强度，然后直接启动这些 lane。
- 方案用中文或英文给出均可，写进项目的记录系统，不另建文件。
- 用户改了方案，以用户的为准；协调者按改后的方案增减 lane。

## 项目如何选角色

- 先只开 `coordinator` 和 `closeout`。小项目到此为止。
- 运行结束后无人收，加 `collector`。积压多了，不加第二个 collector，由 `collector` 开自己的 subagent 并行收。只有一个会话够不到另一台主机时，才加 `collector-2`，在路由里按主机分开。
- 派发的 worker 多，加 `codex-manager`。审查意见常有未处理的，加 `review-threads`。节点或 CI 经常出问题，加 `ops-watch`。需要批量整理待办，加 `dispatcher`。
- 路由里只写已有的角色。新加角色时，同时改路由和建会话；`lane-register.py --check` 会列出遗漏。

## 开几个会话

开工时按下面的分工，默认数量均为纯配置值。

- 协调者 1 个，只派发和汇报。
- 每个有稳定来源的阶段 1 个 lane：收运行、处理审查线程、收尾。默认 3 个。
- 每个有自己运行流的独立领域 1 个 lane（例如重构、文档清扫、一个 wave）。没有这样的领域就不开。
- 会话总数默认为 1 + 3 + 领域数，软上限 8。
- 只有三种情况开新会话：出现新的独立领域；某个 lane 的上下文用到只剩 10%；用户要求单独运行的工作。其余并行的活交给该 lane 的 subagent。
- 空闲执行槽位增加的是运行和 subagent，不增加会话。

依据：`rul-directive-2026-12-10-minimum-sessions-per-split`。执行：人工；`lane-register.py --check` 只列出未登记的角色。

## lane 的 subagent

依据：`rul-direction-2026-12-10-lane-backlog-subagents-not-sessions`。

- 开：已结束的运行在同一个 lane 等了超过 10 分钟且不少于 2 个；互相独立的只读检查（文案审查、对照 Fix scope 看 diff）；lane 在本轮就要结果的调查。
- 不开：写同一个 worktree 的第二个写入者；推送和开 PR；收尾归档。
- 数量：不设固定上限，由机器负载限制一个 lane 同时开几个（`rul-directive-2026-12-10-no-workspace-subagent-cap`）；用带类型的 subagent，努力等级取自 agent 定义。
- 归属：lane 仍是负责人。subagent 向它汇报，提交、推送和归档都由它做。
- 数字 2 和 10 分钟是纯配置值。执行：人工。

## 启动

1. 会话标题用 `lane: <role> (<用途>)`，或在环境里设 `LANE_ROLE=<role>`。
2. 在 `settings.json` 里加 SessionStart hook（示例见 `config/settings.example.json` 的 `SessionStart` 段）。会话启动时 `tools/lane-register.py` 取 hook 输入里的 `session_id`，角色按 `--role`、`LANE_ROLE`、会话标题的顺序取第一个非空的，写入 `roles.json`。标题从 hook 输入的 `transcript_path` 里最新的 `custom-title` 读取。
3. `roles.json` 存在但不是带 `roles` 映射的对象时，`lane-register.py` 拒绝写入并退出 2，原文件不动。写入先加文件锁，再写临时文件并 `os.replace`，其他角色的条目原样保留。取不到角色的普通会话什么也不写。
4. 把 `templates/lanes/<role>.md` 作为该会话的第一条消息。
5. 随时运行 `python3 tools/lane-register.py --check`：列出路由和 `fallback_role` 引用了、但没有登记会话的角色；有遗漏时退出码为 1。

刚启动的会话可能还没有标题，此时标题登记不会生效。可靠的自动路径是启动该会话时设 `LANE_ROLE`；标题只在 SessionStart 时已有时可用，也可手工 `--title`。

`roles.json` 有两个写入口：`lane-register.py`（加文件锁、临时文件加 `os.replace`）和守卫的 `work-owed-guard.py --role`（同样用 `os.replace`，不加锁）。同一项目只用前者；`roles.json` 无法解析时 `lane-register.py` 拒绝写入并退出 2，不覆盖原文件。

## 收尾

触发：用量达到配置的百分比（`tools/usage-threshold-warn.py` 读 `rate_limits.seven_day.used_percentage`，兼容根上的 `seven_day.used_percentage`，达到阈值退出码为 3，可由定时任务或状态栏调用），或用户下令。

`python3 tools/lane-wind-down.py [--dry-run]`（默认就是 dry run，不写任何文件；路径和过期时间读守卫的配置 `WORK_OWED_CONFIG`）输出：

1. 协调者要自己做的事：先建 `HOLD-DISPATCH`（在派工守卫的状态目录下，否则 Stop hook 仍会要求派新活），再取消定时任务、停监控；恢复时删除 `HOLD-DISPATCH`。工具不能调用 harness 的工具，只列出来；用 `--cron`、`--monitor` 补上具体名称。
2. 发给每个已登记会话（同一会话只列一行，持有协调者角色的会话不列）的停止消息；`roles.json` 读不出来时标为 `RECIPIENTS UNKNOWN`，先修复或手工逐个通知，不当作没有 lane：只做手上的活，不开新工作，没开始的包保持等待。
3. 恢复记录骨架：已知部分（要重启的 lane、收尾时仍欠的项）已填，链顺序、待决问题、分诊进度留 `TODO` 由协调者填。默认只打印；加 `--apply --resume-file <路径>` 才写文件，目标文件已存在时拒绝覆盖（退出 2），确要替换再加 `--overwrite`。
4. 仍欠的工作：读 `work-owed-watch.py` 写的 `report.json`。报告缺失、过期，或报告的 `suppressed` 里有采集器失败，明确标为未知，不当作没有；带 `unverified` 的项会标出。
5. 确认清单：每个 lane 回复 idle，或它剩下的工作已写进恢复记录；上面每个项都有负责人。

协调者按输出执行：取消定时任务、停监控、逐个发送停止消息、把恢复记录交给记录系统，最后确认没有 lane 还在工作，并回收会话（见下）。恢复时按恢复记录重启 lane，再取消停止状态。

### 回收（归档）会话

收尾的最后一步：已经结束的 lane 会话要归档，不留着。

- 一个 lane 回复 clear（idle），且没有活动工作，才可归档：没有运行中的 agent、后台任务、监控、watcher，也没有排队的消息。
- 还有活动的后台工作，先停掉它，再归档。
- 动作：桌面应用里的 `archive_session`，或侧栏的归档。`lane-wind-down.py` 的计划末尾逐个列出已登记的 lane，标为「archive after it reports clear」。

## 文件

- `templates/lanes/<role>.md`：各角色简报。
- `tools/lane-register.py`：登记与检查。
- `tools/lane-wind-down.py`：收尾计划。
- `tools/usage-threshold-warn.py`：用量阈值触发示例。
- `tools/test_lanes.py`：测试。

## 标准启动清单（`lanes.json`）

- 每个角色的模型、effort、职责、上报事项、要启动和到期重启的监控，以及启动时用的 hook 和工具，都写在一个配置文件里：`LANES_JSON`，默认 `~/.claude/tools/lanes.json`。示例见 `templates/lanes/lanes.example.json`。
- `tools/lane-start.py <role>` 打印该角色的标准启动说明。协调者只用这份说明启动或替换 lane，所以替换后的会话和原会话启动方式完全一致。
- 会话的提示里出现 `lane-role: <role>`（标记可用 `ROLE_MARKER` 改） 一行时，`hooks/role-autoregister.py` 登记角色，并把该角色的启动说明注入会话上下文。

## 切换 Claude 账号之后

- 本机的 hooks、工具、`lanes.json`、`roles.json` 和记录库不随账号变化，不需要处理。`roles.json` 里的会话 id 只是运行时状态：新会话带着角色标记启动时会覆盖旧 id，所以不需要手工清理。
- 随账号变化的项目，以及每项需要做的一步，写在 `lanes.json` 的 `common.after_account_switch` 里，`lane-start.py` 会把它们打印出来：重新打开 Remote Control、重新启用目录里的插件和 skill、重新发布仍然要用的 artifact。

## 例行唤醒交给 supervisor

- supervisor 接例行唤醒：board tick、rdispatch 的派发和收取、下一步是收取、推送、落地或等待的队列项，以及路由里没有在线角色接手的项。协调者只在这几种情况下被唤醒：设计席位的结果、重新设计和只修门禁的记录、用户的问题和答复、跨包冲突。
- 可达的意思是：角色解析到的会话已登记，并且能在 `socket_probe_s`（默认 0.5 秒）内连上它的收件 socket。守卫按会话 id 探测和比较，负责人记成角色名或会话 id 结果相同。supervisor 不可达时，上述项和通知归 `fallback_role`（协调者）；发给 supervisor 失败的消息，在同一轮改发给协调者。没有 supervisor 时，工作回到协调者，不会丢。
- 全局通知按 `notice_recipients` 分发。不配置时表由 `fallback_role` 和 `routine_role` 生成：`HOLD` 和周用量停止发给协调者，supervisor 可达时也发给它；其余通知（合并队列暂停、磁盘不足、主分支变红）只发给 supervisor，它不可达时发给协调者。配置了非空表时它整个替换默认表。用户答复类的来源通知只配给协调者。规则见 README「欠账 Stop 守卫」。
- 守卫为某个运行唤醒或拒绝的会话，也可以收取这个运行、记录它的交接（`local-agents-run.py report`、`handoff`）。协调者把自己名下的运行交给 supervisor 收取时，先记录交接，再发消息。
- supervisor 不可达时，守卫把例行运行路由给协调者；这时 supervisor 不是这个运行的 owner，就不能收取它。协调者用 `local-agents-run.py handoff <任务> --to supervisor` 记录交接后，supervisor 才能收取。
- 为 PR 工作派出的后台 Agent，提示词第一行写 `Work-PR: owner/name#N`；守卫只认这种开头的声明行作为工作在途的证据。

### board tick 的交接顺序

1. 迁移：已安装的 `lanes.json` 和 `work-owed/config.json` 都不会随示例更新（安装命令用 `cp -n`）。先把示例里 supervisor 的 `crons` 和 merge-queue 监控合并进本地 `LANES_JSON`，确认 `lane-start.py supervisor` 打印出 board tick；再在本地 `config.json` 里删除 `routing.dispatch`，或把它的 `default` 改成 `supervisor`（旧配置写的是 `coordinator`，代码默认值盖不过它），并且不设 `notice_recipients`（不设或为空表时用两个角色生成的默认表）。两步都完成后才退役旧的 tick。
2. supervisor 按启动说明设好 tick，把 cron id 发给协调者。
3. 协调者收到 cron id 后删除自己的 tick。定时任务只属于创建它的会话，别的会话无法确认它是否存在，所以 tick 不自行删除，交接按上面的顺序完成。
4. 收尾时协调者先建 `HOLD-DISPATCH`。tick 在它存在时不派新活，只收取和汇报。
