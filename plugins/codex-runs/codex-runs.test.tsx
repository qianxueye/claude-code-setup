import { expect, test } from 'claude-code/testing'

import type { CodexRun, CodexView, NodeCheck } from './types'

const run = (over: Partial<CodexRun>): CodexRun => ({
  repo: 'webapp', task: 'job', state: 'running', model: 'gpt-x', effort: 'high', branch: 'b', base: 'abc',
  wt: '/w', started: '2026-11-02T06:00:00Z', elapsed_s: 750, pid: 1, maxsec: 3600, changed_files: 21, thread_id: '01a19b02-e2b8',
  turns: 1, commands: 36, commands_nonzero: 5, last_reasoning: 'Analyzing timings', last_command: 'git diff',
  last_kind: 'reasoning', last_agent_message: '', tokens: null,
  usage: { input: 11000000, cached_input: 10800000, output: 36300, reasoning_output: 0, total: 11036300, context_used: 163595, context_window: 258400 },
  usage_subagents: { count: 5, input: 0, cached_input: 0, output: 0, total: 3100000 },
  exit: null, updated: '2026-11-02T06:12:00Z', ...over,
})

const seed = (view: CodexView) => ({ value: { value: { shape: 'view-1', value: view }, version: 1 } })

const PANE = {
  plugin: 'codex-runs',
  component: 'Pane',
  requestId: 'codex',
  props: { title: 'Codex', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 20 }, view: {} },
} as const

const LIMITS = {
  plan: 'pro',
  weekly: { used_percent: 21, resets_at: 1794208002, window_minutes: 10080, resets_label: 'Sat 14:05' },
  five_hour: { used_percent: 92, resets_at: 1793600000, window_minutes: 300, resets_label: 'Sun 03:00' },
  credits: { has_credits: true, unlimited: false, balance: 62275.16 },
  observed_at: 0,
}

const STATUS = {
  generated_at: '2026-11-02T06:12:30Z',
  limits: LIMITS,
  runs: [
    run({}),
    run({ task: 'a1', state: 'done', exit: 0, updated: '2026-11-02T03:00:00Z' }),
    run({ task: 'a3', state: 'done', exit: 0, updated: '2026-11-02T00:30:00Z' }),
    run({ task: 'old-one', state: 'failed', exit: 3, updated: '2026-11-02T04:12:30Z' }),
    run({ task: 'a2', state: 'done', exit: 0, updated: '2026-11-02T02:00:00Z' }),
    run({ task: 'zed', state: 'done', exit: 0, updated: '2026-11-02T06:10:30Z' }),
    run({ task: 't-out', state: 'timeout', exit: 142, updated: '2026-11-02T06:00:30Z' }),
  ],
  threads: [{ id: 'x', cwd: '/a/proj', mtime: '', age_s: 90, last_agent_message: 'hello' }],
}

test('the pane draws a running run, a finished run and a failed read', async ($, on) => {
  on('state.get', () => seed({ status: STATUS, fetchedAt: 1000, failedAt: 2000 }))
  on('clock.now', () => ({ value: 12000 }))

  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    const checks: [string, RegExp][] = [
      ['running', /job.*gpt-x\/high 12m · 47m left running/],
      ['reasoning', /^Analyzing timings$/],
      ['counts', /^cmds 36 · failed 5 · tokens 11\.0M \(cached 10\.8M · out 36k\) · context 63% · 5 subagents 3\.1M · 21 files$/],
      ['failed row', /^old-one failed exit 3 2h00m ago · 12m · 14\.1M$/],
      ['padded done row', /^zed {4} done 2m ago · 12m · 14\.1M$/],
      ['timeout row without exit', /^t-out {2} timed out 12m ago · 12m · 14\.1M$/],
      ['week row', /^week limit ▕█{4}▎░{15}▏ 21% · resets Sat 14:05$/],
      ['5h row', /^5h limit {3}▕█{18}▍░{1}▏ 92% · resets Sun 03:00$/],
      ['account row', /^pro · credits 62,275$/],
      ['older', /^1 older$/],
      ['failed read', /read failed.*snapshot 11s ago/],
    ]
    for (const absent of [/^a3 /, /01a19b02/, /exit 142/, /other threads/, /proj hello/]) {
      expect(await ui.find({ type: 'Text', text: absent })).toBeUndefined()
    }
    for (const [name, text] of checks) {
      const found = await ui.find({ type: 'Text', text })
      expect([name, found?.text ?? null, found !== undefined]).toEqual([name, found?.text ?? null, true])
    }
    await ui.unmount()
  }
})

test('a pane with a good read shows no failure line', async ($, on) => {
  on('state.get', () => seed({ status: STATUS, fetchedAt: 1000, failedAt: null }))
  on('clock.now', () => ({ value: 12000 }))
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /read failed/ })).toBeUndefined()
  await ui.unmount()
})

const BASE = { ...STATUS, limits: null, runs: [run({ maxsec: 900 })] }

test('no limits row without limits, and a low time-left warning', async ($, on) => {
  on('state.get', () => seed({ status: BASE, fetchedAt: 1000, failedAt: null }))
  on('clock.now', () => ({ value: 12000 }))
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /^week limit/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /^pro/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /12m · 2m left running/ })).toBeDefined()
  await ui.unmount()
})

test('a stale weekly reading with unlimited credits and no 5h window', async ($, on) => {
  const limits = { ...LIMITS, five_hour: null, credits: { has_credits: true, unlimited: true, balance: null }, observed_at: -2400 }
  on('state.get', () => seed({ status: { ...BASE, limits }, fetchedAt: 1000, failedAt: null }))
  on('clock.now', () => ({ value: 12000 }))
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /^5h/ })).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^pro/ }))?.text).toBe('pro · credits unlimited · as of 40m ago')
  await ui.unmount()
})

test('the bar fill is coloured by level and any value above zero draws a cell', async ($, on) => {
  let current: CodexView = { status: BASE, fetchedAt: 1000, failedAt: null }
  on('state.get', () => seed(current))
  on('clock.now', () => ({ value: 12000 }))
  const cases = [
    [1, 'success', /^▎$/],
    [75, 'warning', /^█{15}$/],
    [95, 'error', /^█{19}[▏▎▍▌▋▊▉]?$/],
  ] as const
  for (const [pct, colour, fill] of cases) {
    const limits = { ...LIMITS, weekly: { ...LIMITS.weekly, used_percent: pct }, five_hour: null }
    current = { status: { ...BASE, limits }, fetchedAt: 1000, failedAt: null }
    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    const found = await ui.find({ type: 'Text', text: fill })
    expect([pct, found?.props?.color]).toEqual([pct, colour])
    const number = await ui.find({ type: 'Text', text: new RegExp(`^${pct}%$`) })
    expect([pct, number?.props?.color]).toEqual([pct, colour])
    await ui.unmount()
  }
})

const check = (over: Partial<NodeCheck>): NodeCheck => ({
  cmd: 'pytest', worktree: '/w/project-a-wt/main-27f3', head: '0123456789abcdef0123456789abcdef01234567', uncommitted: false,
  state: 'running', node: 'mac-p02', started_at: 0, elapsed_s: 125, claude_session: 's', ...over,
})

test('a node Codex run shows its host, and a stale one is marked', async ($, on) => {
  const runs = [
    run({ task: 'fresh', host: 'mac-p01', host_fresh: true }),
    run({ task: 'old', host: 'mac-p03', host_fresh: false }),
    run({ task: 'local' }),
    run({ task: 'fin', state: 'done', exit: 0, host: 'mac-p02', host_fresh: true, updated: '2026-11-02T06:10:30Z' }),
  ]
  on('state.get', () => seed({ status: { ...BASE, runs }, fetchedAt: 1000, failedAt: null }))
  on('clock.now', () => ({ value: 12000 }))
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const checks: [string, RegExp][] = [
    ['fresh', /^fresh webapp mac-p01 gpt-x\/high 12m/],
    ['stale', /^old webapp mac-p03 \(stale\) gpt-x\/high 12m/],
    ['local', /^local webapp gpt-x\/high 12m/],
    ['finished', /^fin done .* · mac-p02$/],
  ]
  for (const [name, text] of checks) {
    const found = await ui.find({ type: 'Text', text })
    expect([name, found?.text ?? null, found !== undefined]).toEqual([name, found?.text ?? null, true])
  }
  await ui.unmount()
})

test('node checks list the node, short head and elapsed time, and wait rows say so', async ($, on) => {
  const node_checks = [
    check({}),
    check({ cmd: 'vitest', state: 'waiting', node: null, uncommitted: true, elapsed_s: 30 }),
  ]
  on('state.get', () => seed({ status: { ...BASE, node_checks }, fetchedAt: 1000, failedAt: null }))
  on('clock.now', () => ({ value: 12000 }))
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const checks: [string, RegExp][] = [
    ['heading', /^Node checks$/],
    ['running', /^pytest mac-p02 01234567 main-27f3 2m$/],
    ['waiting', /^vitest waiting for a node 01234567 \+uncommitted main-27f3 30s$/],
  ]
  for (const [name, text] of checks) {
    const found = await ui.find({ type: 'Text', text })
    expect([name, found?.text ?? null, found !== undefined]).toEqual([name, found?.text ?? null, true])
  }
  await ui.unmount()
})

test('no node checks block when the list is empty or missing', async ($, on) => {
  let current: CodexView = { status: { ...BASE, node_checks: [] }, fetchedAt: 1000, failedAt: null }
  on('state.get', () => seed(current))
  on('clock.now', () => ({ value: 12000 }))
  for (const node_checks of [[], undefined]) {
    current = { status: { ...BASE, node_checks }, fetchedAt: 1000, failedAt: null }
    const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
    expect(await ui.find({ type: 'Text', text: /^Node checks$/ })).toBeUndefined()
    await ui.unmount()
  }
})
