# 并行会话（lane）的启动与收尾

一个大项目同时开几个 Claude 会话，每个会话持有一个角色（`coordinator`、`supervisor`、`package`），这样的会话叫 lane。本文规定角色、职责、交接，以及统一的启动和收尾流程。角色名和文件名保持英文，说明用中文。

## 要解决的两个问题

- 启动靠手工：lane 没有登记到 `roles.json`，它名下的工作项在停止守卫里找不到负责人，全部落到 `fallback_role`（协调者），协调者的停止被挡住数小时。登记必须在会话启动时自动完成。
- 收尾靠手工：用量接近周限额时，协调者逐项取消定时任务、停监控、给每个 lane 发停止消息、写恢复记录、确认没有 lane 还在干活。步骤靠记忆，容易漏。

## 模型

- 协调者（`coordinator`）：做需要判断的事，维护队列，向用户汇报；例行的派工、收取、推送、合入和等待由监督者负责（见「角色章程」）。它也是 `fallback_role`：没有登记会话的角色，其工作项落到它。
- lane：持有一个角色名的会话。常驻的只有协调者和监督者；一个需要多轮审查修复的工作包可以另开一个负责人会话（`package`），PR 合并或交回后结束，不留着等消息。
- 登记表 `roles.json`：`{"roles": {"<role>": {"session": "<id>", "at": <epoch>}}}`，位于欠账守卫的 `state_dir`。
- 路由 `routing`（在 `config.json` 里）：把工作项按类型和匹配文字分给角色。路由里出现、但 `roles.json` 里没有的角色，就是未登记的角色。
- 欠账守卫（`hooks/work-owed-guard.py`、`tools/work-owed-watch.py`）：读路由和登记表，决定某个会话停下时有没有欠账。

## 角色章程

每个角色的模型、推理强度、职责和上报事项写在 `lanes.json`（见「标准启动清单」），`lane-start.py <role>` 打印。下表只列归属和禁令。

| 角色 | 负责 | 绝不做 |
| --- | --- | --- |
| `coordinator` | 需要判断的事：设计席位的结果、重新设计和 gate-only 记录、用户的问题和裁定、跨工作包的冲突；记录、收尾 | 不做批量实现，不做例行 grep；不挂监控，不挂巡检定时任务 |
| `supervisor` | 巡检定时任务（board tick）、合并队列和欠账监控；启动 rdispatch 运行；收、归档和转交已结束的运行；推送、合入和等待；批次检查失败的分诊；分配空闲槽位；只有 P2/P3 且无未解决线程的 head 写审查结论标记 | 不处理重新设计、用户问题、设计取舍和 hold |
| `package` | 一个工作包从头到尾：修复轮、合入步骤、发布；通过带类型的 subagent 收自己的运行 | PR 合并或交回后不留着；不处理别的包 |

通用规则：

- 一个工作项同一时刻只有一个负责人。
- 交接只用可核实的动作。运行的交接必须改写该运行目录里的 `CLAIMED`（守卫先看 `CLAIMED`，再看 `run-meta.json` 的 owner，队列行不能转移运行）；只有归属由队列控制的项，才改队列行。一条消息不算交接。
- 一个 lane 遇到不属于自己的项，转给路由指定的角色，不自己做。
- 例行唤醒交给监督者：下一步是收取、推送、合入或等待的队列项，派工时在队列行写 `owner=supervisor`，欠账守卫就在监督者停下时拒绝；`dispatch`、`run`、`leftover` 三类项由现有的 `routing` 配置交给监督者。协调者只在四种情况下被唤醒：设计席位的结果、重新设计和 gate-only 记录、用户的问题和裁定、跨工作包的冲突，每次一条消息，带记录 id。
- 停滞 PR 的工作有可核实的在途运行时，欠账守卫不因这一项拒绝停止（规则见 README「欠账 Stop 守卫」）。
- 报告写在最终消息里，需要保存的文字交给项目的记录系统。

## 开几个会话

默认数量均为纯配置值。

- 常驻：协调者 1 个，监督者 1 个。没有按阶段或按领域常驻的 lane。
- 已结束的运行由带类型的短命 subagent 收：读运行记录、对照 Fix scope 看 diff、提交、发布、归档，然后结束。
- 一个工作包需要多轮审查修复时，可以开 1 个 `package` 会话，用 `lane-start.py package` 启动；PR 合并或交回后结束。
- 只有三种情况开新会话：工作包负责人；替换协调者或监督者（换账号，或上下文用到只剩 10%）；用户要求单独运行的工作。空闲执行槽位增加的是运行和 subagent，不增加会话。
- 结果写进记录，消息只带记录 id 和一行说明。

执行：人工；`lane-register.py --check` 只列出未登记的角色。

## subagent

- 开：每个已结束的运行一个；互相独立的只读检查（文案审查、对照 Fix scope 看 diff）；会话在本轮就要结果的调查。
- 不开：写同一个 worktree 的第二个写入者。
- 数量：不设固定上限，由机器负载限制同时开几个；用带类型的 subagent，努力等级取自 agent 定义。
- 收运行的 subagent 只提交和发布自己那个运行的分支，向开它的会话汇报。
- 执行：人工。

## 启动

1. 会话标题用 `lane: <role> (<用途>)`，或在环境里设 `LANE_ROLE=<role>`。
2. 在 `settings.json` 里加 SessionStart hook（示例见 `config/settings.example.json` 的 `SessionStart` 段）。会话启动时 `tools/lane-register.py` 取 hook 输入里的 `session_id`，角色按 `--role`、`LANE_ROLE`、会话标题的顺序取第一个非空的，写入 `roles.json`。标题从 hook 输入的 `transcript_path` 里最新的 `custom-title` 读取。
3. `roles.json` 存在但不是带 `roles` 映射的对象时，`lane-register.py` 拒绝写入并退出 2，原文件不动。写入先加文件锁，再写临时文件并 `os.replace`，其他角色的条目原样保留。取不到角色的普通会话什么也不写。
4. 用 `tools/lane-start.py <role>` 打印的启动说明作为该会话的第一条消息（角色标记登记时 hook 也会注入它）。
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

- `templates/lanes/coordinator.md`：协调者简报；`templates/lanes/lanes.example.json`：三个角色的启动清单示例。
- `tools/lane-register.py`：登记与检查。
- `tools/lane-wind-down.py`：收尾计划。
- `tools/usage-threshold-warn.py`：用量阈值触发示例。
- `tools/test_lanes.py`：测试。

## 标准启动清单（`lanes.json`）

- 每个角色的模型、effort、职责、上报事项、要启动和到期重启的监控，以及启动时用的 hook 和工具，都写在一个配置文件里：`LANES_JSON`，默认 `~/.claude/tools/lanes.json`。示例见 `templates/lanes/lanes.example.json`。
- `tools/lane-start.py <role>` 打印该角色的标准启动说明。协调者只用这份说明启动或替换 lane，所以替换后的会话和原会话启动方式完全一致。需要按任务命名的角色用 `lane-start.py package <名称>`，会话以 `pkg-<名称>` 注册，使 owner 字段各指向各自的会话。
- 会话的提示里出现 `lane-role: <role>`（标记可用 `ROLE_MARKER` 改） 一行时，`hooks/role-autoregister.py` 登记角色，并把该角色的启动说明注入会话上下文。

## 切换 Claude 账号之后

- 本机的 hooks、工具、`lanes.json`、`roles.json` 和记录库不随账号变化，不需要处理。`roles.json` 里的会话 id 只是运行时状态：新会话带着角色标记启动时会覆盖旧 id，所以不需要手工清理。
- 随账号变化的项目，以及每项需要做的一步，写在 `lanes.json` 的 `common.after_account_switch` 里，`lane-start.py` 会把它们打印出来：重新打开 Remote Control、重新启用目录里的插件和 skill、重新发布仍然要用的 artifact。
