import type { EngineInterface, Register, SessionUsage } from 'claude-code'

const REFRESH_MS = 5000 // plain configuration: how often the band rereads its facts
const WARN_AT = 70 // plain configuration: percent drawn in the warning color
const DANGER_AT = 85 // plain configuration: percent drawn in the danger color
const PROBE_MS = 1500 // plain configuration: the longest a git or token probe may take
const CODEX_EVERY_MS = 30000 // plain configuration: how often the Codex status is reread
const CODEX_TIMEOUT_MS = 20000 // plain configuration: the longest a Codex status call may take while it rechecks hosts
const RECORDS_EVERY_MS = 60000 // plain configuration: how often the records store is reread
const RECORDS_TIMEOUT_MS = 10000 // plain configuration: the longest one records query may take
// A deferred item counts as finished in these states; every other state, none included, is still open.
const DEFERRED_CLOSED = new Set(['done', 'closed', 'resolved', 'superseded', 'obsolete', 'obsolete-premise', 'gone', 'delivered', 'accepted'])
// plain configuration: the records store's names for a project, by its repositories; any other repository's own name is its project.
const PROJECTS: { repo: RegExp; labels: string[] }[] = [
  { repo: /^(project-a|project-a)$/, labels: ['project-a', 'webapp'] },
  { repo: /^demo(-|$)/, labels: ['demo'] },
]
const STALE_MS = 3600 * 1000 // plain configuration: a Codex quota reading this old says how old it is

const INK = { accent: '#e8834a', soft: '#cdb9aa', muted: '#a8927f', ok: '#7fb069', warn: '#e0a84a', danger: '#e5534b', pro: '#b98ad6' }
// The inflight board's model-family colours, so a Pi chip matches the run's colour there.
const FAMILY_INK: Record<string, string> = { DeepSeek: '#4d6bfe', Qwen: '#8e5cf7' }
const CHIP = 'rgba(242, 230, 220, 0.06)' // a faint veil that keeps the backdrop visible
const RULE = 'rgba(242, 230, 220, 0.10)'

const ICONS = {
  context: '<path d="M12 14l4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/>',
  tokens: '<ellipse cx="12" cy="6" rx="7" ry="3"/><path d="M5 6v6c0 1.7 3.1 3 7 3s7-1.3 7-3V6"/><path d="M5 12v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/>',
  thinking: '<path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-4 10.5c.7.7 1 1.5 1 2.5h6c0-1 .3-1.8 1-2.5A6 6 0 0 0 12 3z"/>',
  cost: '<circle cx="12" cy="12" r="9"/><path d="M12 6.5v11M15 9.5c-.5-1-1.6-1.5-3-1.5-1.7 0-3 .9-3 2s1.3 1.6 3 2 3 .9 3 2-1.3 2-3 2c-1.4 0-2.5-.5-3-1.5"/>',
  codex: '<path d="M12.00 3.70A3.07 3.07 0 0 1 17.34 5.64A3.07 3.07 0 0 1 20.17 10.56A3.07 3.07 0 0 1 19.19 16.15A3.07 3.07 0 0 1 14.84 19.80A3.07 3.07 0 0 1 9.16 19.80A3.07 3.07 0 0 1 4.81 16.15A3.07 3.07 0 0 1 3.83 10.56A3.07 3.07 0 0 1 6.66 5.64A3.07 3.07 0 0 1 12.00 3.70Z"/><path d="M8.4 9.6l2.4 2.2-2.4 2.2"/><path d="M12.6 14.4h3.4"/>',
  ruling: '<path d="M12 3v18M7 21h10M5 7h14"/><path d="M5 7l-3 6a3 3 0 0 0 6 0zM19 7l-3 6a3 3 0 0 0 6 0z"/>',
  deferred: '<path d="M5 21V4h12l-2 4 2 4H5"/>',
  task: '<path d="M9 6h11M9 12h11M9 18h11"/><path d="M4.5 6h.01M4.5 12h.01M4.5 18h.01"/>',
  hosts: '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
  test: '<path d="M9 3h6M10 3v6l-5.4 9.3A1.8 1.8 0 0 0 6.2 21h11.6a1.8 1.8 0 0 0 1.6-2.7L14 9V3"/><path d="M7.5 15h9"/>',
  branch: '<circle cx="6" cy="6" r="2"/><circle cx="6" cy="18" r="2"/><circle cx="18" cy="8" r="2"/><path d="M6 8v8M18 10c0 4-6 3-10 6"/>',
  worktree: '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 13l9 5 9-5"/>',
  pi: '<path d="M3 7h13"/><path d="M6.5 7v11"/><path d="M12 7v11"/><path d="M17 17.5h4"/>',
}
type IconName = keyof typeof ICONS | MarkName
// The Claude star is the cd-asterisk of the owner's espresso-clawd artwork; the Codex icon outlines the Codex app's cloud and prompt.
const STAR = 'M1.70 0.00L10.56 0.00M1.47 0.85L9.77 5.64M0.85 1.47L6.00 10.39M0.00 1.70L0.00 10.92M-0.85 1.47L-5.82 10.08M-1.47 0.85L-9.15 5.28M-1.70 0.00L-11.28 0.00M-1.47 -0.85L-10.39 -6.00M-0.85 -1.47L-5.46 -9.46M-0.00 -1.70L-0.00 -11.64M0.85 -1.47L5.28 -9.15M1.47 -0.85L9.77 -5.64'
type MarkName = 'claude'

const GLYPHS: Record<IconName, string> = {
  claude: '✳',
  context: '◔', tokens: '≋', thinking: '◌', cost: '¤', codex: '☁', hosts: '▭', ruling: '⚖', deferred: '⚑', task: '☰',
  test: '⚗', branch: '⎇', worktree: '◇', pi: 'π',
}

const WEEK_BAR = 36 // plain configuration: width of a weekly-use bar in pixels
const STILL = '@media (prefers-reduced-motion: reduce){*{animation:none!important}}'
const WEEK_MS = 7 * 24 * 3600 * 1000

type Bar = { percent: number; ink: string; width: number; marker?: number }
type Chip = {
  key: string
  icon: IconName
  ink: string
  text: string
  detail?: string
  bar?: Bar
  ring?: number
  motion?: 'glow' | 'blink'
}
type Git = { branch: string; sha: string; ahead: number; behind: number; changes: number; worktree?: string; repo?: string }
type Tokens = { input: number; output: number; cache_read: number; cache_write: number }
type Records = { rulings: number; rulingsToday: number; deferredOpen: number; deferredUrgent: number; tasksOpen: number }
type Codex = {
  running: number
  /** Runs pi drives on another provider's model, counted by model family. */
  pi: { name: string; count: number }[]
  weekly?: { used: number; resetsAt?: number; windowMs?: number; observedAt?: number }
  credits?: number
  hosts: { name: string; ok: boolean }[]
  nodes: { live: NodeCheck[]; last?: NodeCheck; ownWorktree?: string }
}
type NodeCheck = { cmd: string; node?: string; head: string; worktree?: string; uncommitted: boolean; startedAt?: number; finishedAt?: number; exitCode?: number }
type Facts = {
  path: string
  now: number
  usage?: SessionUsage
  thinking?: boolean
  git?: Git
  codex?: Codex
  tokens?: Tokens
  records?: Records
}

let facts: Facts = { path: '', now: 0 }
// The transcript is read from where the last read stopped, so a long session costs only its new lines.
let ledger: { sessionId: string; file?: string; offset: number; lastId: string; sums: Tokens } | undefined
let isShown = true

// No <filter> anywhere: the desktop app stops every CSS animation in a document that uses one.
function iconSvg(name: IconName, ink: string, motion?: Chip['motion']): string {
  if (name === 'claude') {
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="-12.5 -12.5 25 25" fill="none" stroke="${ink}" stroke-width="2.2" stroke-linecap="round"><path d="${STAR}"/></svg>`
  }
  const extra =
    motion === 'glow'
      ? `<style>.g{animation:g 2.4s ease-in-out infinite;transform-origin:12px 9px}@keyframes g{0%,100%{opacity:.15;transform:scale(.8)}50%{opacity:.5;transform:scale(1.15)}}${STILL}</style><circle class="g" cx="12" cy="9" r="8" fill="${ink}" stroke="none"/>`
      : motion === 'blink'
        ? `<style>.b{animation:b 1s steps(1) infinite}@keyframes b{50%{opacity:0}}${STILL}</style>`
        : ''
  // The blinking part is an icon's last path: the prompt cursor of the Codex and Pi marks.
  const body = motion === 'blink' ? ICONS[name].replace(/<path(?![\s\S]*<path)/, '<path class="b"') : ICONS[name]
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="${ink}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${extra}${body}</svg>`
}

function barSvg({ percent, ink, width, marker }: Bar): string {
  const filled = Math.max(0, Math.min(width, (percent / 100) * width))
  const tick =
    marker === undefined
      ? ''
      : `<rect x="${Math.max(0, Math.min(width - 1.5, (marker / 100) * width)).toFixed(1)}" y="0" width="1.5" height="6" fill="${INK.soft}" fill-opacity=".85"/>`
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${width} 6">` +
    `<rect width="${width}" height="6" rx="3" fill="${INK.soft}" fill-opacity=".2"/>` +
    `<rect width="${filled.toFixed(1)}" height="6" rx="3" fill="${ink}"/>${tick}</svg>`
  )
}

// The context icon is a ring filled to the share of the window in use.
function donutSvg(percent: number, ink: string): string {
  const share = Math.max(0, Math.min(100, percent)).toFixed(1)
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke-width="3.5">` +
    `<circle cx="12" cy="12" r="8.5" stroke="${INK.soft}" stroke-opacity=".25"/>` +
    `<circle cx="12" cy="12" r="8.5" stroke="${ink}" stroke-linecap="round" pathLength="100" stroke-dasharray="${share} 100" transform="rotate(-90 12 12)"/></svg>`
  )
}

function inkFor(percent: number, calm: string): string {
  return percent >= DANGER_AT ? INK.danger : percent >= WARN_AT ? INK.warn : calm
}

function compact(n: number): string {
  if (n >= 1e9) {
    return `${(n / 1e9).toFixed(2)}B`
  }
  if (n >= 1e6) {
    return `${(n / 1e6).toFixed(1)}M`
  }
  return n >= 1000 ? `${Math.round(n / 1000)}k` : String(n)
}

// A reset within a day reads as its time, a later one as its day of month; a weekday would repeat today's name.
function resetText(when: string | number | undefined, now: number): string | undefined {
  if (when === undefined) {
    return undefined
  }
  const at = new Date(when)
  if (Number.isNaN(at.getTime())) {
    return undefined
  }
  if (at.getTime() - now < 24 * 3600 * 1000) {
    return `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')} 重置`
  }
  return `${at.getDate()}日重置`
}

// A time from another day carries its date, so an old result does not read as today's.
function clock(when: number, now: number): string {
  const at = new Date(when)
  const time = `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`
  return at.toDateString() === new Date(now).toDateString() ? time : `${at.getMonth() + 1}月${at.getDate()}日 ${time}`
}

function duration(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000))
  return s >= 60 ? `${Math.floor(s / 60)} 分 ${s % 60} 秒` : `${s} 秒`
}

// Line one is the session and its git, line two the weekly quotas, Codex and node checks, line three the records store.
function linesOf({ now, usage, thinking, git, codex, tokens, records }: Facts): Chip[][] {
  const state: Chip[] = []
  const context = usage?.context
  if (context !== undefined) {
    const percent = context.percent ?? (context.tokens === undefined ? undefined : (context.tokens / context.window) * 100)
    const ink = percent === undefined ? INK.muted : inkFor(percent, INK.ok)
    const used = context.tokens === undefined ? '—' : compact(context.tokens)
    state.push({
      key: 'context',
      icon: 'context',
      ink,
      text: percent === undefined ? used : `${Math.round(percent)}%`,
      detail: `${used} / ${compact(context.window)}`,
      ring: percent,
    })
  }
  if (tokens !== undefined) {
    const total = tokens.input + tokens.output + tokens.cache_read + tokens.cache_write
    state.push({ key: 'tokens', icon: 'tokens', ink: INK.accent, text: compact(total), detail: `输出 ${compact(tokens.output)}` })
  }
  if (usage?.cost !== undefined) {
    state.push({ key: 'cost', icon: 'cost', ink: INK.soft, text: `$${usage.cost.usd.toFixed(2)}` })
  }
  if (thinking !== undefined) {
    state.push({
      key: 'thinking',
      icon: 'thinking',
      ink: thinking ? INK.pro : INK.muted,
      text: thinking ? '思考开启' : '思考关闭',
      motion: thinking ? 'glow' : undefined,
    })
  }

  const place: Chip[] = []
  if (git !== undefined) {
    const sync = [git.ahead > 0 ? `↑${git.ahead}` : '', git.behind > 0 ? `↓${git.behind}` : ''].filter(Boolean).join(' ')
    // A worktree folder named after its branch says nothing new, so only a different name is shown.
    const folder = git.worktree !== undefined && git.worktree !== git.branch.replace(/\//g, '-') ? git.worktree : ''
    place.push({
      key: 'branch',
      icon: git.worktree === undefined ? 'branch' : 'worktree',
      ink: git.changes > 0 ? INK.warn : INK.accent,
      text: git.branch || '分离 HEAD',
      detail: [git.sha === '' ? '' : `@${git.sha}`, sync, git.changes > 0 ? `${git.changes} 个未提交` : '', folder].filter(Boolean).join(' · ') || undefined,
    })
  }
  const quota: Chip[] = []
  for (const limit of usage?.rateLimits ?? []) {
    if (limit.kind === 'five_hour') {
      continue
    }
    const ink = inkFor(limit.percentUsed, INK.accent)
    const resetMs = limit.resetsAt === undefined ? NaN : new Date(limit.resetsAt).getTime()
    // The tick marks how much of the week has passed, so usage ahead of it is spending fast.
    const marker = limit.kind === 'seven_day' && !Number.isNaN(resetMs) ? ((now - (resetMs - WEEK_MS)) / WEEK_MS) * 100 : undefined
    quota.push({
      key: `limit-${limit.kind}`,
      icon: 'claude',
      ink,
      text: `${limit.kind === 'seven_day' ? '本周' : limit.kind} ${Math.round(limit.percentUsed)}%`,
      detail: resetText(limit.resetsAt, now),
      bar: { percent: limit.percentUsed, ink, width: WEEK_BAR, marker },
    })
  }

  const helper: Chip[] = []
  const credits =
    codex?.credits === undefined ? '' : codex.credits === Infinity ? 'credits 不限' : `credits ${compact(Math.round(codex.credits))}`
  if (codex?.weekly !== undefined) {
    const { used, resetsAt, windowMs, observedAt } = codex.weekly
    const ink = inkFor(used, INK.ok)
    const marker = resetsAt !== undefined && windowMs !== undefined ? ((now - (resetsAt - windowMs)) / windowMs) * 100 : undefined
    const age = observedAt === undefined ? 0 : now - observedAt
    const stale = age >= STALE_MS ? `${Math.floor(age / 3600000)} 小时前读数` : ''
    helper.push({
      key: 'codex-weekly',
      icon: 'codex',
      ink,
      text: `本周 ${Math.round(used)}%`,
      detail: [resetText(resetsAt, now), stale, credits].filter(Boolean).join(' · ') || undefined,
      bar: { percent: used, ink, width: WEEK_BAR, marker },
    })
  }
  if (codex !== undefined && codex.running > 0) {
    helper.push({ key: 'codex', icon: 'codex', ink: INK.ok, text: `Codex ${codex.running} 个运行中`, motion: 'blink' })
  }
  for (const { name, count } of codex?.pi ?? []) {
    helper.push({ key: `pi-${name}`, icon: 'pi', ink: FAMILY_INK[name] ?? INK.soft, text: `${name} ${count} 个运行中`, motion: 'blink' })
  }
  if (codex !== undefined && codex.hosts.length > 0) {
    const down = codex.hosts.filter(h => !h.ok).map(h => h.name)
    helper.push({
      key: 'codex-hosts',
      icon: 'hosts',
      ink: down.length === 0 ? INK.ok : INK.warn,
      text: `节点 ${codex.hosts.length - down.length}/${codex.hosts.length}`,
      detail: down.length === 0 ? undefined : `${down.join('、')} 异常`,
    })
  }
  const where = (check: NodeCheck) => [
    check.node,
    check.worktree?.split('/').filter(Boolean).pop(),
    `@${check.head.slice(0, 7)}${check.uncommitted ? ' 含未提交改动' : ''}`,
  ]
  const nodes = codex?.nodes
  nodes?.live.forEach((check, i) => {
    const waiting = check.node === undefined
    helper.push({
      key: `node-check-${i}`,
      icon: 'test',
      ink: INK.ok,
      text: `${check.cmd} ${waiting ? '等待节点' : '运行中'}`,
      detail: [...where(check), check.startedAt === undefined ? '' : duration(now - check.startedAt)].filter(Boolean).join(' · '),
      motion: waiting ? undefined : 'glow',
    })
  })
  const last = nodes?.last
  if (nodes?.live.length === 0 && last !== undefined) {
    const verdict = last.exitCode === 0 ? '通过' : last.exitCode === 124 ? '超时' : '未通过'
    helper.push({
      key: 'node-check-last',
      icon: 'test',
      ink: last.exitCode === 0 ? INK.ok : INK.danger,
      text: `${last.cmd} ${verdict}`,
      detail: [...where(last), last.finishedAt === undefined ? '' : `${clock(last.finishedAt, now)} 完成`].filter(Boolean).join(' · '),
    })
  }
  const ledgerLine: Chip[] = []
  if (records !== undefined) {
    ledgerLine.push({
      key: 'rulings',
      icon: 'ruling',
      ink: INK.accent,
      text: `裁决 ${records.rulings}`,
      detail: records.rulingsToday > 0 ? `今日 +${records.rulingsToday}` : undefined,
    })
    ledgerLine.push({
      key: 'deferred',
      icon: 'deferred',
      ink: records.deferredUrgent > 0 ? INK.warn : INK.soft,
      text: `后置 ${records.deferredOpen} 项未完成`,
      detail: records.deferredUrgent > 0 ? `P0/P1 ${records.deferredUrgent}` : undefined,
    })
    ledgerLine.push({ key: 'tasks', icon: 'task', ink: INK.soft, text: `任务 ${records.tasksOpen} 项未完成` })
  }
  return [[...state, ...place], [...quota, ...helper], ledgerLine].filter(line => line.length > 0)
}

async function run($: EngineInterface, argv: readonly string[], cwd: string, timeoutMs = PROBE_MS): Promise<string | undefined> {
  try {
    const result = await $.process.run(argv, { cwd, timeoutMs })
    return result.exitCode === 0 ? result.stdout.trim() : undefined
  } catch {
    return undefined
  }
}

async function readGit($: EngineInterface, cwd: string): Promise<Git | undefined> {
  const top = await run($, ['git', 'rev-parse', '--show-toplevel'], cwd)
  if (top === undefined) {
    return undefined
  }
  const [branch, sha, counts, status, gitDir, commonDir, origin] = await Promise.all([
    run($, ['git', 'branch', '--show-current'], cwd),
    run($, ['git', 'rev-parse', '--short=7', 'HEAD'], cwd),
    run($, ['git', 'rev-list', '--left-right', '--count', '@{upstream}...HEAD'], cwd),
    run($, ['git', 'status', '--porcelain'], cwd),
    run($, ['git', 'rev-parse', '--absolute-git-dir'], cwd),
    run($, ['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], cwd),
    run($, ['git', 'remote', 'get-url', 'origin'], cwd),
  ])
  const [behind = 0, ahead = 0] = (counts ?? '').split(/\s+/).map(Number).filter(n => !Number.isNaN(n))
  const isWorktree = gitDir !== undefined && commonDir !== undefined && gitDir !== commonDir
  return {
    branch: branch ?? '',
    sha: sha ?? '',
    ahead,
    behind,
    changes: status === undefined || status === '' ? 0 : status.split('\n').length,
    worktree: isWorktree ? top.split('/').filter(Boolean).pop() : undefined,
    repo: origin?.replace(/\.git$/, '').split(/[/:]/).filter(Boolean).pop(),
  }
}

type CodexStatus = {
  runs?: { state?: string; model?: string }[]
  limits?: {
    weekly?: { used_percent?: number; resets_at?: number; window_minutes?: number } | null
    credits?: { balance?: number; unlimited?: boolean } | null
    observed_at?: number
  }
  hosts?: { name?: string; state?: string }[]
}
type NodesOut = { live?: NodeCheckRecord[]; last?: NodeCheckRecord | null; own_worktree?: unknown }
type NodeCheckRecord = {
  cmd?: unknown
  node?: unknown
  head?: unknown
  worktree?: unknown
  uncommitted?: unknown
  started_at?: unknown
  finished_at?: unknown
  exit_code?: unknown
}

function nodeCheckOf(r: NodeCheckRecord | null | undefined): NodeCheck | undefined {
  if (r == null || typeof r.cmd !== 'string' || typeof r.head !== 'string') {
    return undefined
  }
  const seconds = (v: unknown) => (typeof v === 'number' ? v * 1000 : undefined)
  return {
    cmd: r.cmd,
    node: typeof r.node === 'string' ? r.node : undefined,
    head: r.head,
    worktree: typeof r.worktree === 'string' ? r.worktree : undefined,
    uncommitted: r.uncommitted === true,
    startedAt: seconds(r.started_at),
    finishedAt: seconds(r.finished_at),
    exitCode: typeof r.exit_code === 'number' ? r.exit_code : undefined,
  }
}

// The build nodes are shared, so their checks come from every session; only the git stand-in is this session's own.
async function readNodes($: EngineInterface, sessionId: string, cwd: string): Promise<Codex['nodes']> {
  const out = await run($, ['/usr/bin/python3', `${$.plugin.root}/hooks/nodes.py`, sessionId], cwd)
  let parsed: NodesOut
  try {
    parsed = JSON.parse(out ?? '{}') as NodesOut
  } catch {
    parsed = {}
  }
  return {
    live: (parsed.live ?? []).map(nodeCheckOf).filter((c): c is NodeCheck => c !== undefined),
    last: nodeCheckOf(parsed.last),
    ownWorktree: typeof parsed.own_worktree === 'string' ? parsed.own_worktree : undefined,
  }
}

// local-agents-run.py answers from its own cached checks, so a call per refresh stays cheap.
async function readCodex($: EngineInterface, home: string | undefined, sessionId: string, cwd: string): Promise<Codex | undefined> {
  if (home === undefined) {
    return undefined
  }
  const [out, nodes] = await Promise.all([
    run($, ['/usr/bin/python3', `${home}/.claude/tools/local-agents-run.py`, 'status', '--json', '--active-only', '--session', sessionId], cwd, CODEX_TIMEOUT_MS),
    readNodes($, sessionId, cwd),
  ])
  let status: CodexStatus
  try {
    status = JSON.parse(out ?? '') as CodexStatus
  } catch {
    return undefined
  }
  const weekly = status.limits?.weekly
  const credits = status.limits?.credits
  const live = (status.runs ?? []).filter(r => r.state === 'setup' || r.state === 'running')
  // A run pi drives names its model as provider/model, such as deepseek/deepseek-flash.
  const pi = new Map<string, number>()
  for (const r of live.filter(r => r.model?.includes('/'))) {
    const name = /deepseek/i.test(r.model ?? '') ? 'DeepSeek' : /qwen/i.test(r.model ?? '') ? 'Qwen' : 'Pi'
    pi.set(name, (pi.get(name) ?? 0) + 1)
  }
  return {
    running: live.filter(r => !r.model?.includes('/')).length,
    pi: [...pi].map(([name, count]) => ({ name, count })),
    weekly:
      typeof weekly?.used_percent === 'number'
        ? {
            used: weekly.used_percent,
            resetsAt: typeof weekly.resets_at === 'number' ? weekly.resets_at * 1000 : undefined,
            windowMs: typeof weekly.window_minutes === 'number' ? weekly.window_minutes * 60000 : undefined,
            observedAt: typeof status.limits?.observed_at === 'number' ? status.limits.observed_at * 1000 : undefined,
          }
        : undefined,
    credits: credits?.unlimited === true ? Infinity : typeof credits?.balance === 'number' ? credits.balance : undefined,
    hosts: (status.hosts ?? []).map(h => ({ name: h.name ?? '?', ok: h.state === 'ok' })),
    nodes,
  }
}

async function readTokens($: EngineInterface, home: string | undefined, sessionId: string, cwd: string): Promise<Tokens | undefined> {
  if (ledger === undefined || ledger.sessionId !== sessionId) {
    ledger = { sessionId, offset: 0, lastId: '', sums: { input: 0, output: 0, cache_read: 0, cache_write: 0 } }
  }
  if (ledger.file === undefined) {
    if (home === undefined) {
      return undefined
    }
    const found = await run($, ['find', `${home}/.claude/projects`, '-maxdepth', '2', '-name', `${sessionId}.jsonl`], cwd)
    ledger.file = found?.split('\n')[0] || undefined
    if (ledger.file === undefined) {
      return undefined
    }
  }
  const out = await run($, ['/usr/bin/python3', `${$.plugin.root}/hooks/tokens.py`, ledger.file, String(ledger.offset), ledger.lastId], cwd)
  try {
    const next = JSON.parse(out ?? '') as Tokens & { offset: number; last_id: string }
    const { sums } = ledger
    ledger = {
      ...ledger,
      offset: next.offset,
      lastId: next.last_id,
      sums: {
        input: sums.input + next.input,
        output: sums.output + next.output,
        cache_read: sums.cache_read + next.cache_read,
        cache_write: sums.cache_write + next.cache_write,
      },
    }
  } catch {
    // A failed read leaves the offset where it was, so the next refresh counts those lines.
  }
  return ledger.sums
}

async function readThinking($: EngineInterface): Promise<boolean | undefined> {
  const configured = await $.settings.read({ key: 'alwaysThinkingEnabled' })
  return typeof configured === 'boolean' ? configured : undefined
}

// Keeps ~/.claude/rate-limits.json in the shape statusline.py writes, for agents that pace on it.
async function saveRateLimits($: EngineInterface, home: string | undefined, sessionId: string, usage: SessionUsage, now: number): Promise<void> {
  if (home === undefined || usage.rateLimits.length === 0) {
    return
  }
  const path = `${home}/.claude/rate-limits.json`
  type Limit = { used_percentage: number; resets_at?: number }
  let previous: Record<string, Limit> = {}
  try {
    previous = (JSON.parse(await $.fs.read(path)) as { rate_limits?: Record<string, Limit> }).rate_limits ?? {}
  } catch {
    previous = {}
  }
  const limits: Record<string, Limit> = {}
  for (const limit of usage.rateLimits) {
    const reset = limit.resetsAt === undefined ? undefined : Math.floor(new Date(limit.resetsAt).getTime() / 1000)
    const resets = reset === undefined || Number.isNaN(reset) ? undefined : reset
    const old = previous[limit.kind]
    // Usage never falls within one window, so a lower reading for the same reset is an older one.
    const used = old !== undefined && old.resets_at === resets ? Math.max(old.used_percentage, limit.percentUsed) : limit.percentUsed
    limits[limit.kind] = { used_percentage: used, ...(resets === undefined ? {} : { resets_at: resets }) }
  }
  await $.fs.write(`${path}.glass.tmp`, JSON.stringify({ captured_at: Math.floor(now / 1000), session_id: sessionId, rate_limits: limits }))
  await run($, ['mv', '-f', `${path}.glass.tmp`, path], home)
}

type RecordRow = { status?: string | null; priority?: string | null; date?: string | null; project?: string | null; repo?: string | null }
type RecordRows = { rulings: RecordRow[]; deferred: RecordRow[]; tasks: RecordRow[] }

async function queryRecords($: EngineInterface, home: string, kind: string): Promise<RecordRow[] | undefined> {
  const out = await run($, ['/usr/bin/python3', `${home}/.claude/tools/records.py`, 'query', '--kind', kind, '--json', '--limit', '1000000', '--fields', 'status,priority,date,project,repo'], home, RECORDS_TIMEOUT_MS)
  try {
    const rows: unknown = JSON.parse(out ?? '')
    return Array.isArray(rows) ? (rows as RecordRow[]) : undefined
  } catch {
    return undefined
  }
}

async function readRecordRows($: EngineInterface, home: string | undefined): Promise<RecordRows | undefined> {
  if (home === undefined) {
    return undefined
  }
  const [rulings, deferred, tasks] = await Promise.all([
    queryRecords($, home, 'ruling'),
    queryRecords($, home, 'deferred'),
    queryRecords($, home, 'task'),
  ])
  return rulings === undefined || deferred === undefined || tasks === undefined ? undefined : { rulings, deferred, tasks }
}

function projectLabels(repo: string): Set<string> {
  return new Set(PROJECTS.find(p => p.repo.test(repo))?.labels ?? [repo])
}

// Only the session's own project counts; a record naming no project belongs to none. Open P0/P1 counts include items with no priority, as the workspace rules count them.
function recordsOf(all: RecordRows | undefined, repo: string | undefined, now: number): Records | undefined {
  if (all === undefined || repo === undefined) {
    return undefined
  }
  const labels = projectLabels(repo)
  const mine = (rows: RecordRow[]) => rows.filter(r => (r.project != null && labels.has(r.project)) || (r.repo != null && labels.has(r.repo)))
  const [rulings, deferred, tasks] = [mine(all.rulings), mine(all.deferred), mine(all.tasks)]
  const at = new Date(now)
  const today = `${at.getFullYear()}-${String(at.getMonth() + 1).padStart(2, '0')}-${String(at.getDate()).padStart(2, '0')}`
  const open = deferred.filter(r => !(r.status != null && (DEFERRED_CLOSED.has(r.status) || r.status.startsWith('done'))))
  return {
    rulings: rulings.length,
    rulingsToday: rulings.filter(r => r.date === today).length,
    deferredOpen: open.length,
    deferredUrgent: open.filter(r => r.priority == null || r.priority === 'P0' || r.priority === 'P1').length,
    tasksOpen: tasks.filter(r => r.status === 'open').length,
  }
}

let recordRows: RecordRows | undefined
let recordsBusy = false
let recordsAt = 0

async function pollRecords($: EngineInterface, home: string | undefined, now: number): Promise<void> {
  recordsBusy = true
  recordsAt = now
  try {
    recordRows = (await readRecordRows($, home)) ?? recordRows
    facts = { ...facts, records: recordsOf(recordRows, facts.git?.repo, facts.now) }
    $.ui.invalidate('ui.render')
  } finally {
    recordsBusy = false
  }
}

let codexLatest: Codex | undefined
let codexBusy = false
let codexAt = 0

// local-agents-run.py rechecks its hosts when its cache is old, which takes seconds, so it runs apart from the refresh.
async function pollCodex($: EngineInterface, home: string | undefined, sessionId: string, cwd: string, now: number): Promise<void> {
  codexBusy = true
  codexAt = now
  try {
    codexLatest = (await readCodex($, home, sessionId, cwd)) ?? codexLatest
    const git = facts.git ?? (await readCheckedGit($))
    facts = { ...facts, codex: codexLatest, git }
    $.ui.invalidate('ui.render')
  } finally {
    codexBusy = false
  }
}

// A session started outside a repository works through other worktrees; the one its newest node check used stands in.
async function readCheckedGit($: EngineInterface): Promise<Git | undefined> {
  const worktree = codexLatest?.nodes.ownWorktree
  return worktree === undefined ? undefined : readGit($, worktree)
}

async function refresh($: EngineInterface): Promise<void> {
  const [path, usage, now, sessionId, home] = await Promise.all([
    $.session.cwd(),
    $.session.usage(),
    $.clock.now(),
    $.session.id(),
    $.env.get('HOME'),
  ])
  const [thinking, git, tokens] = await Promise.all([
    readThinking($),
    readGit($, path).then(found => found ?? readCheckedGit($)),
    readTokens($, home, sessionId, path),
  ])
  if (!codexBusy && now - codexAt >= CODEX_EVERY_MS) {
    void pollCodex($, home, sessionId, path, now)
  }
  if (!recordsBusy && now - recordsAt >= RECORDS_EVERY_MS) {
    void pollRecords($, home, now)
  }
  facts = { path, now, usage, thinking, git, codex: codexLatest, tokens, records: recordsOf(recordRows, git?.repo, now) }
  $.ui.invalidate('ui.render')
  await saveRateLimits($, home, sessionId, usage, now).catch(() => undefined)
}

let started = false
let isErrorShown = false

async function safeRefresh($: EngineInterface): Promise<void> {
  try {
    await refresh($)
  } catch (err) {
    if (!isErrorShown) {
      isErrorShown = true
      $.ui.toast(`glass-panel: ${String(err)}`)
    }
  }
}

// A session that loads this module by hot reload never runs session.start, so its next prompt registers /glass and starts the refresh; never a render hook.
function start($: EngineInterface): void {
  if (started) {
    return
  }
  started = true
  void $.command.register({ name: 'glass', description: '显示或隐藏输入框上方的会话信息' }).catch(() => undefined)
  void safeRefresh($)
  $.clock.every(REFRESH_MS, () => {
    void safeRefresh($)
  })
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    start($)
    return next(e)
  })

  on('prompt.submit', async ($, e, next) => {
    start($)
    return next(e)
  })

  on('command.run', { command: 'glass' }, async ($, e, next) => {
    start($)
    isShown = !isShown
    $.ui.invalidate('ui.render')
    return { text: isShown ? '会话信息已显示' : '会话信息已隐藏' }
  })

  on('ui.render', { component: 'AbovePrompt' }, ($, e, next) => {
    if (!isShown || e.props.hasSurvey || e.plugin !== $.plugin.name) {
      return next(e)
    }
    let lines: Chip[][]
    try {
      lines = linesOf(facts)
    } catch (err) {
      const { Text } = $.ui.resolve(e)
      return <Text size="footnote" color="text-muted">{`glass-panel: ${String(err)}`}</Text>
    }
    if (lines.length === 0) {
      const { Text } = $.ui.resolve(e)
      return <Text size="footnote" color="text-muted">{started ? '会话信息加载中' : '发送消息或运行 /glass 后显示会话信息'}</Text>
    }
    if (e.surface === 'desktop' || e.surface === 'mobile') {
      const { Box, Text, Svg } = $.ui.resolve(e)
      return (
        <Box flexDirection="column" rowGap="xs" paddingBottom="xs" borderStyle="single" borderColor={RULE}>
          {lines.map((line, row) => (
            <Box key={`line-${row}`} flexDirection="row" flexWrap="wrap" alignItems="center" columnGap="sm" rowGap="xs">
              {line.map(chip => (
                <Box
                  key={chip.key}
                  flexDirection="row"
                  alignItems="center"
                  columnGap="xs"
                  paddingX="sm"
                  paddingY="xs"
                  backgroundColor={CHIP}
                  hover={{ backgroundColor: RULE }}
                >
                  <Svg
                    source={chip.ring === undefined ? iconSvg(chip.icon, chip.ink, chip.motion) : donutSvg(chip.ring, chip.ink)}
                    alt={chip.key}
                    width={13}
                    height={13}
                    isInteractive={chip.motion === undefined ? undefined : true}
                  />
                  {chip.bar === undefined ? null : <Svg source={barSvg(chip.bar)} alt={chip.text} width={chip.bar.width} height={6} />}
                  <Text size="footnote" tabular color="text-secondary">
                    {chip.text}
                  </Text>
                  {chip.detail === undefined ? null : (
                    <Text size="footnote" tabular color="text-muted">
                      {chip.detail}
                    </Text>
                  )}
                </Box>
              ))}
            </Box>
          ))}
        </Box>
      )
    }
    const { Box, Text } = $.ui.resolve(e)
    return (
      <Box flexDirection="column">
        {lines.map((line, row) => (
          <Text key={`line-${row}`} color="text-secondary" wrap="truncate">
            {line.map(chip => `${GLYPHS[chip.icon]} ${chip.text}${chip.detail === undefined ? '' : ` ${chip.detail}`}`).join('   ')}
          </Text>
        ))}
      </Box>
    )
  })
}
