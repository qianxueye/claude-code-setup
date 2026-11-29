import type { EngineInterface, Register, ThemeSetArgs } from 'claude-code'

import { makeColors } from './make-colors.js'
import { SCENE } from './scene'

// A new scene name per drawing, so a surface that keeps the last drawing of a name redraws after an edit.
function fnv(text: string): string {
  let hash = 0x811c9dc5
  for (let i = 0; i < text.length; i++) {
    hash = Math.imul(hash ^ text.charCodeAt(i), 0x01000193)
  }
  return (hash >>> 0).toString(36)
}

// A session that set an older scene id keeps it after this module reloads, so draw for any id of this mod.
const SCENE_PREFIX = 'espresso-clawd-'
// Each set mints a fresh id: a surface that kept an empty drawing for an id would otherwise never redraw it.
function sceneId(): string {
  return `${SCENE_PREFIX}${fnv(SCENE)}-${Date.now().toString(36)}`
}
const SCENE_ID = sceneId()

// Dark espresso surfaces sampled from the illustration, orange accent from the hair and crab.
const { theme, problems } = makeColors({
  label: 'Espresso Clawd',
  only: 'dark',
  roles: { accent: '#e8834a', danger: '#e5534b', success: '#7fb069', warning: '#e0a84a', pro: '#b98ad6' },
  dark: {
    gray: {
      anchors: {
        'surface-0': '#1c140f',
        'surface-1': '#241913',
        'surface-2': '#2b1f18',
        'surface-3': '#32251d',
        'text-primary': '#f2e6dc',
        'text-secondary': '#cdb9aa',
        'text-muted': '#a8927f',
      },
    },
  },
})

// Temporary trace: one JSON line per lifecycle event, flushed per session to ~/.claude/plugin-traces/espresso-clawd/<session>.log.
const INSTANCE = SCENE_ID.slice(SCENE_ID.lastIndexOf('-') + 1)
const pending: string[] = []
const asks = new Map<string, number>()
let flushing = false
let ticking = false

function trace(event: string, data: Record<string, unknown> = {}): void {
  pending.push(JSON.stringify({ t: new Date().toISOString(), instance: INSTANCE, event, ...data }))
}

async function flush($: EngineInterface): Promise<void> {
  if (flushing || pending.length === 0) {
    return
  }
  flushing = true
  try {
    const [sid, home] = await Promise.all([$.session.id(), $.env.get('HOME')])
    const path = `${home}/.claude/plugin-traces/espresso-clawd/${sid}.log`
    const before = await $.fs.read(path).catch(() => '')
    const lines = pending.splice(0)
    await $.fs.write(path, (before + lines.join('\n') + '\n').slice(-200_000))
  } catch {
    // tracing never disturbs the look
  } finally {
    flushing = false
  }
}

function tick($: EngineInterface): void {
  void flush($)
  if (!ticking) {
    ticking = true
    $.clock.every(5000, () => void flush($))
  }
}

trace('module.loaded', { scene: SCENE_ID })

function look(scene: string): ThemeSetArgs {
  return {
    colors: theme,
    overrideColorScheme: 'dark',
    backdrop: { scene, glass: { blur: 0, tint: '#1c140f', opacity: 0.2 } },
  }
}

// One theme stands per session and any plugin's clear wipes it (theme-examples clears after each fireworks show).
async function restore($: EngineInterface): Promise<void> {
  asks.clear()
  const set = await $.theme.set(look(sceneId()))
  trace('theme.restore.result', { ...set })
  void flush($)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    trace('session.start', { surface: e.surface })
    const unpainted = problems.find(line => line.startsWith("Desktop won't paint"))

    if (unpainted !== undefined) {
      $.ui.toast(unpainted)
    }
    const set = await $.theme.set(look(SCENE_ID))
    trace('theme.set.result', { ...set })

    if (!set.isDrawn) {
      $.ui.status(set.reason)
    }
    tick($)

    return next(e)
  })

  on('theme.set', async ($, e, next) => {
    const result = await next(e)
    trace('theme.set.seen', { scene: e.backdrop && 'scene' in e.backdrop ? e.backdrop.scene : null, result })
    return result
  })

  on('theme.clear', async ($, e, next) => {
    const result = await next(e)
    trace('theme.clear.seen', { origin: next.origin.plugin, result })
    if (next.origin.plugin !== $.plugin.name) {
      $.clock.after(0, () => void restore($))
    }
    return result
  })

  on('session.attach', async ($, e, next) => {
    trace('session.attach', { surface: e.surface })
    tick($)
    return next(e)
  })

  on('session.detach', async ($, e, next) => {
    trace('session.detach', { surface: e.surface })
    return next(e)
  })

  on('prompt.submit', async ($, e, next) => {
    trace('prompt.submit')
    tick($)
    return next(e)
  })

  on('ui.render', { component: 'Backdrop' }, ($, e, next) => {
    const draws = (e.surface === 'desktop' || e.surface === 'mobile') && e.props.plugin === $.plugin.name && e.props.scene.startsWith(SCENE_PREFIX)
    const key = `${e.surface} ${e.props.plugin} ${e.props.scene} ${draws}`
    const count = (asks.get(key) ?? 0) + 1
    asks.set(key, count)
    if (count === 1 || count % 50 === 0) {
      trace('backdrop.ask', { surface: e.surface, plugin: e.props.plugin, scene: e.props.scene, draws, count, requestId: e.requestId })
    }
    if (!draws) {
      return next(e)
    }
    const { Svg } = $.ui.resolve(e)

    return <Svg source={SCENE} alt="A digital portrait on a dark brown night, a pixel mascot hopping and asterisks twinkling" isInteractive />
  })
}
