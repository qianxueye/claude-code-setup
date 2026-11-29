export type CodexTokens = {
  input_tokens: number
  cached_input_tokens: number
  output_tokens: number
  reasoning_output_tokens: number
}

export type CodexUsage = {
  input: number
  cached_input: number
  output: number
  reasoning_output: number
  total: number
  context_used: number | null
  context_window: number | null
}

export type CodexSubagents = {
  count: number
  input: number
  cached_input: number
  output: number
  total: number
}

export type CodexWindow = {
  used_percent: number
  resets_at: number | null
  window_minutes: number
  resets_label?: string
}

export type CodexCredits = {
  has_credits: boolean
  unlimited: boolean
  balance: number | null
}

export type CodexLimits = {
  plan: string
  weekly: CodexWindow | null
  five_hour: CodexWindow | null
  credits: CodexCredits | null
  observed_at: number
}

export type CodexRunState = 'setup' | 'running' | 'done' | 'failed' | 'blocked' | 'timeout'

export type CodexRun = {
  repo: string
  task: string
  state: CodexRunState
  model: string
  effort: string
  branch: string
  base: string
  wt: string
  started: string
  elapsed_s: number
  pid: number | null
  maxsec: number | null
  changed_files: number | null
  thread_id: string
  turns: number
  commands: number
  commands_nonzero: number
  last_reasoning: string
  last_command: string
  last_kind: 'reasoning' | 'command' | ''
  last_agent_message: string
  tokens: CodexTokens | null
  usage: CodexUsage | null
  usage_subagents: CodexSubagents | null
  exit: number | null
  updated: string
  host?: string | null
  host_fresh?: boolean
}

export type NodeCheck = {
  cmd: string
  worktree: string
  head: string
  uncommitted: boolean
  state: 'waiting' | 'running'
  node: string | null
  started_at: number
  elapsed_s: number
  claude_session: string
}

export type CodexThread = {
  id: string
  cwd: string
  mtime: string
  age_s: number
  last_agent_message: string
  source?: string
}

export type CodexStatus = {
  generated_at: string
  limits: CodexLimits | null
  runs: CodexRun[]
  node_checks?: NodeCheck[]
  threads?: CodexThread[]
}

export type CodexView = {
  status: CodexStatus | null
  fetchedAt: number
  failedAt: number | null
}

declare module 'claude-code' {
  interface PluginState {
    'codex-runs': { view: Shaped<CodexView> }
  }
}
