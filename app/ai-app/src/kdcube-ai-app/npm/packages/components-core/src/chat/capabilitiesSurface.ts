/**
 * `capabilities.open` — the scene surface-command contract for the capability
 * picker, mirroring `connections.hub.open`.
 *
 * EMIT (an Agent Card affordance that prefers a scene window): post a
 * `kdcube.surface.command` to the parent frame targeting
 * `sdk.agent.capabilities` and await the host's `{command_id, ok}` ack. An
 * acked command means a scene window opened (resizable/dockable like every
 * widget); a timeout or standalone context keeps the in-chat modal.
 *
 * RECEIVE (the served `capabilities` widget): parse the routed command, apply
 * `{agent_id?, conversation_id?, spotlight_tools?, section?}` at runtime,
 * and ack for host diagnostics. A conversation id keeps an expansion on the
 * same conversation-scoped selection; an omitted id opens Agent Card defaults.
 */

export const CAPABILITIES_SURFACE = 'sdk.agent.capabilities'
/** `connections.hub.open` target surfaces (the contract this one mirrors). */
export const CONNECTION_HUB_CONNECTIONS_SURFACE = 'connection_hub.connections'
export const CONNECTION_HUB_SETTINGS_SURFACE = 'connection_hub.settings'
export const SURFACE_COMMAND_MESSAGE_TYPE = 'kdcube.surface.command'
export const SURFACE_COMMAND_ACK_MESSAGE_TYPE = 'kdcube.surface.command.ack'
/** A widget tells its scene host that its command listener is installed; the
 *  host then delivers the command it queued for the window. */
export const SURFACE_READY_MESSAGE_TYPE = 'kdcube.surface.ready'
const CAPABILITIES_ACK_TIMEOUT_MS = 600

/** Runtime payload of one `capabilities.open` (the command's `ui_event`). */
export interface CapabilitiesOpenPayload {
  /** The bundle agent whose inventory the picker should manage. */
  agent_id?: string
  /** The conversation selection an expanded composer picker should manage. */
  conversation_id?: string
  /** Entries to highlight + scroll to (`alias.tool` or a namespace token). */
  spotlight_tools?: string[]
  /** Section to bring into view: model | skills | tools | mcp | services. */
  section?: string
}

export interface CapabilitiesOpenCommand {
  targetSurface: string
  commandId: string
  payload: CapabilitiesOpenPayload
}

type WindowLike = {
  parent: WindowLike | null
  postMessage?: (message: unknown, targetOrigin: string) => void
  addEventListener: (type: string, listener: (event: MessageEvent) => void) => void
  removeEventListener: (type: string, listener: (event: MessageEvent) => void) => void
  setTimeout: (handler: () => void, ms: number) => number
  clearTimeout: (id: number) => void
}

function defaultWindow(): WindowLike | null {
  return typeof window === 'undefined' ? null : (window as unknown as WindowLike)
}

/** Ask the HOST to open the capability picker as a scene window.
 *
 * Resolves true only on an explicit `{command_id, ok: true}` ack — the
 * caller keeps its in-chat presentation on timeout, a negative ack, or a
 * standalone (non-embedded) context. Never throws.
 */
export function openCapabilitiesOnHost(
  payload: CapabilitiesOpenPayload = {},
  options: { source?: string; widget?: string; timeoutMs?: number; win?: WindowLike | null } = {},
): Promise<boolean> {
  const ui_event: Record<string, unknown> = {}
  const agent = String(payload.agent_id || '').trim()
  if (agent) ui_event.agent_id = agent
  const conversation = String(payload.conversation_id || '').trim()
  if (conversation) ui_event.conversation_id = conversation
  const spotlight = (payload.spotlight_tools ?? []).map((item) => String(item || '').trim()).filter(Boolean)
  if (spotlight.length) ui_event.spotlight_tools = spotlight
  const section = String(payload.section || '').trim()
  if (section) ui_event.section = section
  return emitSurfaceOpenAndAwaitAck(CAPABILITIES_SURFACE, ui_event, 'caps', options)
}

/** Ask the HOST to open the Connection Hub as a scene window (the
 *  `connections.hub.open` contract). A consent payload targets the hub's
 *  provider-connections card and rides `ui_event` verbatim (tab + the deep
 *  link's query params); without one the hub opens on its settings surface.
 *  Same ack semantics as `openCapabilitiesOnHost` — the caller falls back to
 *  its deep link on false. Never throws. */
export function openConnectionsOnHost(
  consent?: { tab?: string; params?: Record<string, string> } | null,
  options: { source?: string; widget?: string; timeoutMs?: number; win?: WindowLike | null } = {},
): Promise<boolean> {
  const surface = consent ? CONNECTION_HUB_CONNECTIONS_SURFACE : CONNECTION_HUB_SETTINGS_SURFACE
  const ui_event: Record<string, unknown> = consent
    ? { tab: consent.tab || 'provider_connections', ...(consent.params || {}) }
    : {}
  return emitSurfaceOpenAndAwaitAck(surface, ui_event, 'connhub', options)
}

/** Ask the HOST to summon an arbitrary declared scene surface (a requirement
 *  affordance's on-scene target, e.g. `task_tracker.issue_list`). Same ack
 *  semantics as `openCapabilitiesOnHost` — resolves true only on an explicit
 *  positive ack, so the caller falls back to its absolute-URL new tab on
 *  false. Never throws. */
export function openSurfaceOnHost(
  targetSurface: string,
  ui_event: Record<string, unknown> = {},
  options: { source?: string; widget?: string; timeoutMs?: number; win?: WindowLike | null } = {},
): Promise<boolean> {
  const surface = String(targetSurface || '').trim()
  if (!surface) return Promise.resolve(false)
  return emitSurfaceOpenAndAwaitAck(surface, ui_event, 'surface', options)
}

/** Shared emitter: post one `open` surface command to the parent frame and
 *  resolve true only on an explicit `{command_id, ok: true}` ack. */
function emitSurfaceOpenAndAwaitAck(
  targetSurface: string,
  ui_event: Record<string, unknown>,
  idPrefix: string,
  options: { source?: string; widget?: string; timeoutMs?: number; win?: WindowLike | null } = {},
): Promise<boolean> {
  const win = options.win !== undefined ? options.win : defaultWindow()
  return new Promise((resolve) => {
    if (!win || !win.parent || win.parent === win || !win.parent.postMessage) {
      resolve(false)
      return
    }
    const commandId = `${idPrefix}_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`
    let settled = false
    const finish = (acked: boolean) => {
      if (settled) return
      settled = true
      win.removeEventListener('message', onMessage)
      win.clearTimeout(timer)
      resolve(acked)
    }
    function onMessage(event: MessageEvent) {
      const data = event.data as Record<string, unknown> | null
      if (!data || typeof data !== 'object') return
      if (data.type !== SURFACE_COMMAND_ACK_MESSAGE_TYPE) return
      if (String(data.command_id || '') !== commandId) return
      finish(data.ok !== false)
    }
    win.addEventListener('message', onMessage)
    const timer = win.setTimeout(() => finish(false), options.timeoutMs ?? CAPABILITIES_ACK_TIMEOUT_MS)
    try {
      const command: Record<string, unknown> = {
        type: SURFACE_COMMAND_MESSAGE_TYPE,
        target_surface: targetSurface,
        action: 'open',
        command_id: commandId,
        source: options.source || 'chat',
      }
      if (options.widget) command.widget = options.widget
      if (Object.keys(ui_event).length) command.ui_event = ui_event
      win.parent.postMessage(command, '*')
    } catch {
      finish(false)
    }
  })
}

/** Parse a routed `capabilities.open` surface command (widget side). */
export function parseCapabilitiesOpen(data: unknown): CapabilitiesOpenCommand | null {
  if (!data || typeof data !== 'object') return null
  const raw = data as Record<string, unknown>
  if (raw.type !== SURFACE_COMMAND_MESSAGE_TYPE) return null
  const target = typeof raw.target_surface === 'string' ? raw.target_surface.trim().toLowerCase() : ''
  if (target !== CAPABILITIES_SURFACE) return null
  const action = typeof raw.action === 'string' ? raw.action.trim().toLowerCase() : ''
  if (action && action !== 'open') return null
  const source = (raw.ui_event && typeof raw.ui_event === 'object' ? raw.ui_event : {}) as Record<string, unknown>
  const payload: CapabilitiesOpenPayload = {}
  const agent = typeof source.agent_id === 'string' ? source.agent_id.trim() : ''
  if (agent) payload.agent_id = agent
  const conversation = typeof source.conversation_id === 'string' ? source.conversation_id.trim() : ''
  if (conversation) payload.conversation_id = conversation
  if (Array.isArray(source.spotlight_tools)) {
    const spotlight = source.spotlight_tools.map((item) => String(item || '').trim()).filter(Boolean)
    if (spotlight.length) payload.spotlight_tools = spotlight
  }
  const section = typeof source.section === 'string' ? source.section.trim() : ''
  if (section) payload.section = section
  return {
    targetSurface: target,
    commandId: typeof raw.command_id === 'string' ? raw.command_id.trim() : '',
    payload,
  }
}

/** Widget-side diagnostics ack (the scene host acks the emitter itself). */
export function ackCapabilitiesOpen(
  command: CapabilitiesOpenCommand,
  reason: string,
  win: WindowLike | null = defaultWindow(),
): void {
  try {
    if (!win || !win.parent || win.parent === win || !win.parent.postMessage) return
    const ack: Record<string, unknown> = {
      type: SURFACE_COMMAND_ACK_MESSAGE_TYPE,
      target_surface: command.targetSurface,
      action: 'open',
      reason,
      ts: new Date().toISOString(),
    }
    if (command.commandId) {
      ack.command_id = command.commandId
      ack.ok = true
    }
    win.parent.postMessage(ack, '*')
  } catch {
    /* host diagnostics are best-effort only */
  }
}

/** Tell the scene host that this widget's `capabilities.open` listener is
 *  installed. A scene that declares message readiness for the window holds
 *  the open command until this arrives (an iframe's load does not prove the
 *  listener exists). Standalone: a no-op. Never throws. */
export function announceCapabilitiesReady(win: WindowLike | null = defaultWindow()): void {
  try {
    if (!win || !win.parent || win.parent === win || !win.parent.postMessage) return
    win.parent.postMessage({ type: SURFACE_READY_MESSAGE_TYPE, target_surfaces: [CAPABILITIES_SURFACE] }, '*')
  } catch {
    /* a standalone page has no scene queue to release */
  }
}

export interface CapabilitiesOpenInbox {
  /** Whether this page runs inside a host that may send an open command. */
  readonly embedded: boolean
  /** The latest command received so far, if any. */
  latest(): CapabilitiesOpenCommand | null
  /** Receive every later command; returns the unsubscribe. */
  subscribe(listener: (command: CapabilitiesOpenCommand) => void): () => void
  /** Wait for the first command: the latest one if it already arrived, else
   *  the next one, else null after `timeoutMs` (a direct open from the dock
   *  carries none). */
  first(timeoutMs: number): Promise<CapabilitiesOpenCommand | null>
}

/** Start listening for `capabilities.open` at once, before the widget's
 *  config handshake and first render, and keep the latest command. The scene
 *  delivers the open command when the window's frame has loaded (or when the
 *  widget announces readiness); a listener installed only after the handshake
 *  missed it, and the window then showed the Agent Card defaults instead of
 *  the conversation that asked. */
export function createCapabilitiesOpenInbox(win: WindowLike | null = defaultWindow()): CapabilitiesOpenInbox {
  let latest: CapabilitiesOpenCommand | null = null
  const listeners = new Set<(command: CapabilitiesOpenCommand) => void>()
  const embedded = Boolean(win && win.parent && win.parent !== win)
  if (win) {
    win.addEventListener('message', (event: MessageEvent) => {
      const command = parseCapabilitiesOpen(event.data)
      if (!command) return
      latest = command
      listeners.forEach((listener) => listener(command))
    })
  }
  return {
    embedded,
    latest: () => latest,
    subscribe(listener) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    first(timeoutMs: number) {
      if (latest) return Promise.resolve(latest)
      if (!win || !embedded) return Promise.resolve(null)
      return new Promise((resolve) => {
        let done = false
        const finish = (command: CapabilitiesOpenCommand | null) => {
          if (done) return
          done = true
          listeners.delete(onCommand)
          win.clearTimeout(timer)
          resolve(command)
        }
        const onCommand = (command: CapabilitiesOpenCommand) => finish(command)
        listeners.add(onCommand)
        const timer = win.setTimeout(() => finish(latest), Math.max(0, timeoutMs))
      })
    },
  }
}

/** Follow an inbox for a surface's lifetime: `onFirst` once, with the command
 *  the surface opened with (or `null` when none came within `timeoutMs`), then
 *  `onLater` for each command after it. Each command reaches exactly one of
 *  them, once: a command that arrives after the surface mounted is both the
 *  inbox's first and a subscriber event, and it is applied as the first only.
 *  Commands that arrive before the first is settled are applied, in order,
 *  right after it. Returns the stop. */
export function followCapabilitiesOpen(
  inbox: CapabilitiesOpenInbox,
  timeoutMs: number,
  handlers: {
    onFirst: (command: CapabilitiesOpenCommand | null) => void
    onLater: (command: CapabilitiesOpenCommand) => void
  },
): () => void {
  let active = true
  let settled = false
  const early: CapabilitiesOpenCommand[] = []
  const unsubscribe = inbox.subscribe((command) => {
    if (!active) return
    if (!settled) {
      early.push(command)
      return
    }
    handlers.onLater(command)
  })
  void inbox.first(timeoutMs).then((first) => {
    if (!active) return
    settled = true
    handlers.onFirst(first)
    for (const command of early.splice(0)) {
      if (command !== first) handlers.onLater(command)
    }
  })
  return () => {
    active = false
    unsubscribe()
  }
}
