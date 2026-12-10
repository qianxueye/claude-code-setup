import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { CodexLimits, CodexRun, NodeCheck, CodexStatus, CodexView, CodexWindow } from '../types'

const COPY = {
  title: 'Codex',
  running: 'running',
  setup: 'starting',
  done: 'done',
  failed: 'failed',
  blocked: 'blocked',
  timeout: 'timed out',
  readFailed: 'read failed',
  older: 'older',
  failedCount: 'failed',
  commands: 'cmds',
  tokens: 'tokens',
  cached: 'cached',
  output: 'out',
  context: 'context',
  subagent: 'subagent',
  subagents: 'subagents',
  exit: 'exit',
  ago: ' ago',
  snapshot: 'snapshot',
  week: 'week limit',
  fiveHour: '5h limit',
  resets: 'resets',
  asOf: 'as of',
  credits: 'credits',
  unlimited: 'unlimited',
  left: 'left',
  files: 'files',
  stale: '(stale)',
  nodeChecks: 'Node checks',
  waitingNode: 'waiting for a node',
  uncommitted: ' +uncommitted',
} as const

const PANE = 'codex'
const FAST_MS = 5000
const EMPTY: CodexView = { status: null, fetchedAt: 0, failedAt: null }
const view = atom({ plugin: 'codex-runs', key: 'view' } as const, EMPTY, {
  shape: 'view-1',
})

const dur = (s: number): string => {
  const n = Math.max(0, Math.round(s))
  if (n < 60) return `${n}s`
  if (n < 3600) return `${Math.floor(n / 60)}m`
  const m = Math.floor((n % 3600) / 60)
  return `${Math.floor(n / 3600)}h${String(m).padStart(2, '0')}m`
}

const kilo = (n: number): string =>
  n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1000 ? `${Math.round(n / 1000)}k` : String(n)

const usageText = (r: CodexRun): string => {
  const u = r.usage
  const subs = r.usage_subagents
  const main = u
    ? ` · ${COPY.tokens} ${kilo(u.total)} (${COPY.cached} ${kilo(u.cached_input)} · ${COPY.output} ${kilo(u.output)})` +
      (u.context_used != null && u.context_window
        ? ` · ${COPY.context} ${Math.round((u.context_used / u.context_window) * 100)}%`
        : '')
    : r.tokens
      ? ` · ${COPY.tokens} ${kilo(r.tokens.input_tokens)}/${kilo(r.tokens.output_tokens)}`
      : ''
  const sub = subs ? ` · ${subs.count} ${subs.count === 1 ? COPY.subagent : COPY.subagents} ${kilo(subs.total)}` : ''

  return main + sub + filesText(r)
}

const filesText = (r: CodexRun): string =>
  r.changed_files !== null && r.changed_files !== undefined ? ` · ${r.changed_files} ${COPY.files}` : ''

const leftS = (r: CodexRun): number | null =>
  r.maxsec === null || r.maxsec === undefined ? null : Math.max(0, r.maxsec - r.elapsed_s)

const totalTokens = (r: CodexRun): number | null =>
  r.usage ? r.usage.total + (r.usage_subagents?.total ?? 0) : null
const isActive = (r: CodexRun): boolean => r.state === 'running' || r.state === 'setup'

const hostText = (r: CodexRun): string =>
  r.host ? ` ${r.host}${r.host_fresh === false ? ` ${COPY.stale}` : ''}` : ''

const baseName = (p: string): string => p.split('/').filter(Boolean).pop() ?? p

const checkText = (c: NodeCheck): string =>
  `${c.cmd} ${c.node ?? COPY.waitingNode} ${c.head.slice(0, 8)}${c.uncommitted ? COPY.uncommitted : ''} ${baseName(c.worktree)} ${dur(c.elapsed_s)}`

const note = (r: CodexRun): string =>
  (r.last_kind === 'command'
    ? r.last_command || r.last_reasoning
    : r.last_reasoning || r.last_command
  )
    .split(/\s+/)
    .join(' ')

const width = (t: string): number =>
  [...t].reduce((n, c) => n + ((c.codePointAt(0) ?? 0) >= 0x2e80 ? 2 : 1), 0)
const pad = (t: string, to: number): string => t + ' '.repeat(Math.max(0, to - width(t)))

const MAX_FINISHED = 5
const BAR_CELLS = 20
const STALE_LIMIT_S = 30 * 60
const LOW_TIME_S = 600

const EIGHTHS = '▏▎▍▌▋▊▉'

const barParts = (pct: number): { fill: string; empty: string } => {
  const clamped = Math.max(0, Math.min(100, pct))
  const eighths = clamped > 0 ? Math.max(1, Math.round((clamped / 100) * BAR_CELLS * 8)) : 0
  const full = Math.floor(eighths / 8)
  const part = eighths % 8 > 0 ? (EIGHTHS[(eighths % 8) - 1] ?? '') : ''

  return {
    fill: '█'.repeat(full) + part,
    empty: '░'.repeat(BAR_CELLS - full - (part ? 1 : 0)),
  }
}
const barColor = (pct: number): 'success' | 'warning' | 'error' =>
  pct >= 90 ? 'error' : pct >= 70 ? 'warning' : 'success'
const thousands = (n: number): string =>
  String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, ',')

const creditsText = (l: CodexLimits): string => {
  const c = l.credits
  const credits =
    c && c.unlimited
      ? ` · ${COPY.credits} ${COPY.unlimited}`
      : c && c.has_credits && c.balance !== null
        ? ` · ${COPY.credits} ${thousands(c.balance)}`
        : ''

  return `${l.plan}${credits}`
}

let inFlight = false
let lastPollAt = 0
let isStarted = false

async function poll($: EngineInterface): Promise<void> {
  const home = await $.env.get('HOME')
  const now = await $.clock.now()
  const session = await $.session.id()
  let next: CodexStatus | null = null
  try {
    const done = await $.process.run(
      ['/usr/bin/python3', `${home}/.claude/tools/local-agents-run.py`, 'status', '--json', '--session', session],
      { timeoutMs: 10000 },
    )
    if (done.exitCode === 0) next = JSON.parse(done.stdout) as CodexStatus
  } catch {
    next = null
  }
  if (next === null || !Array.isArray(next.runs)) {
    await update($, view, v => ({ ...v, failedAt: now }))
    return
  }
  const fresh = next
  await update($, view, () => ({ status: fresh, fetchedAt: now, failedAt: null }))
}

async function tick($: EngineInterface): Promise<void> {
  if (inFlight) return
  const isOpen = (await $.ui.panes()).some(p => p.id === PANE)
  const now = await $.clock.now()
  if (!isOpen) return
  inFlight = true
  lastPollAt = now
  try {
    await poll($)
  } finally {
    inFlight = false
  }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'codex',
      description: 'Show or hide the Codex runs pane',
    })
    $.ui.status(undefined)
    if (!isStarted) {
      isStarted = true
      $.clock.every(FAST_MS, () => void tick($))
      void tick($)
    }

    return next(e)
  })

  on('command.run', { command: 'codex' }, async $ => {
    const isOpen = (await $.ui.panes()).some(p => p.id === PANE)
    if (isOpen) {
      await $.ui.close({ id: PANE })

      return { text: '' }
    }
    await $.ui.open({ id: PANE, title: COPY.title })
    void tick($)

    return { text: '' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const v = await read($, view)
    const now = await $.clock.now()
    const status = v.status
    const label = (r: CodexRun): string => COPY[r.state]
    const color = (r: CodexRun) =>
      r.state === 'failed' || r.state === 'timeout' || r.state === 'blocked'
        ? 'error'
        : r.state === 'done'
          ? 'success'
          : 'warning'
    const failure =
      v.failedAt !== null ? (
        <Text dimColor wrap="truncate-end">
          {COPY.readFailed}
          {status ? ` · ${COPY.snapshot} ${dur((now - v.fetchedAt) / 1000)}${COPY.ago}` : ''}
        </Text>
      ) : null
    if (status === null) {
      return <Box flexDirection="column">{failure ?? <Text dimColor>{COPY.title}</Text>}</Box>
    }
    const active = status.runs.filter(isActive)
    const byEnd = (r: CodexRun): number => Date.parse(r.updated) || 0
    const finished = status.runs
      .filter(r => !isActive(r))
      .sort((x, y) => byEnd(y) - byEnd(x))
    const shown = finished.slice(0, MAX_FINISHED)
    const hidden = finished.length - shown.length
    const generated = Date.parse(status.generated_at) || v.fetchedAt
    const nameWidth = Math.max(0, ...shown.map(r => width(r.task)))
    const gap = <Text> </Text>
    const blocks: (typeof gap)[] = []
    const limits = status.limits
    if (limits && (limits.weekly || limits.five_hour)) {
      const row = (label: string, w: CodexWindow) => {
        const parts = barParts(w.used_percent)
        const c = barColor(w.used_percent)

        return (
          <Text wrap="truncate-end">
            {label} <Text dimColor>▕</Text>
            <Text color={c}>{parts.fill}</Text>
            <Text dimColor>{parts.empty}▏</Text> <Text color={c}>{Math.round(w.used_percent)}%</Text>
            {w.resets_label ? ` · ${COPY.resets} ${w.resets_label}` : ''}
          </Text>
        )
      }
      const ageS = now / 1000 - limits.observed_at
      blocks.push(
        <Box flexDirection="column">
          {limits.weekly && row(COPY.week.padEnd(COPY.week.length), limits.weekly)}
          {limits.five_hour && row(COPY.fiveHour.padEnd(COPY.week.length), limits.five_hour)}
          {limits.plan && (
            <Text dimColor wrap="truncate-end">
              {creditsText(limits)}
              {ageS > STALE_LIMIT_S ? ` · ${COPY.asOf} ${dur(ageS)}${COPY.ago}` : ''}
            </Text>
          )}
        </Box>,
      )
    }
    if (active.length > 0) {
      blocks.push(
        <Box flexDirection="column">
          {active.map(r => (
            <Box flexDirection="column">
              <Text wrap="truncate-end">
                <Text bold>{r.task}</Text> {r.repo}
                {hostText(r)} {r.model}/{r.effort} {dur(r.elapsed_s)}
                {leftS(r) !== null && (
                  <Text color={(leftS(r) ?? 0) <= LOW_TIME_S ? 'warning' : undefined}>
                    {' · '}
                    {dur(leftS(r) ?? 0)} {COPY.left}
                  </Text>
                )}{' '}
                <Text color={color(r)}>{label(r)}</Text>
              </Text>
              <Text dimColor wrap="truncate-end">
                {note(r)}
              </Text>
              <Text dimColor wrap="truncate-end">
                {COPY.commands} {r.commands}
                {r.commands_nonzero > 0 ? ` · ${COPY.failedCount} ${r.commands_nonzero}` : ''}
                {usageText(r)}
              </Text>
            </Box>
          ))}
        </Box>,
      )
    }
    const checks = status.node_checks ?? []
    if (checks.length > 0) {
      blocks.push(
        <Box flexDirection="column">
          <Text bold>{COPY.nodeChecks}</Text>
          {checks.map(c => (
            <Text wrap="truncate-end">{checkText(c)}</Text>
          ))}
        </Box>,
      )
    }
    if (shown.length > 0) {
      blocks.push(
        <Box flexDirection="column">
          {shown.map(r => (
            <Text wrap="truncate-end">
              {pad(r.task, nameWidth)}{' '}
              {r.state === 'done' ? (
                <Text dimColor>{label(r)}</Text>
              ) : (
                <Text color={color(r)}>{label(r)}</Text>
              )}
              {r.state === 'failed' && r.exit !== null ? ` ${COPY.exit} ${r.exit}` : ''}{' '}
              <Text dimColor>
                {dur((generated - (byEnd(r) || generated)) / 1000)}
                {COPY.ago}
              </Text>
              {r.elapsed_s > 0 ? ` · ${dur(r.elapsed_s)}` : ''}
              {totalTokens(r) !== null ? ` · ${kilo(totalTokens(r) ?? 0)}` : ''}
              {r.host ? ` ·${hostText(r)}` : ''}
            </Text>
          ))}
          {hidden > 0 && (
            <Text dimColor>
              {hidden} {COPY.older}
            </Text>
          )}
        </Box>,
      )
    }
    return (
      <Box flexDirection="column">
        {failure}
        {blocks.flatMap((b, i) => (i === 0 ? [b] : [gap, b]))}
      </Box>
    )
  })
}
