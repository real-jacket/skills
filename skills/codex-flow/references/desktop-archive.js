// Run one managed job in the Codex host. Only the host has access to the desktop tools.
async function openDesktopBoard(tools, script, ready, dispatch = false) {
  if (!script.startsWith('/') || !script.endsWith('/scripts/board.py') ||
      (dispatch && typeof tools.mcp__codex_app__send_message_to_thread !== 'function') ||
      typeof tools.mcp__codex_app__read_thread !== 'function' ||
      typeof tools.mcp__codex_app__set_thread_archived !== 'function') {
    throw new Error('Desktop board requires a trusted skill path and Codex App tools')
  }
  const command = "stty -echo && exec python3 -IB '" + script.replaceAll("'", "'\\''") + "' --control --desktop" + (dispatch ? " --dispatch" : "")
  const board = await tools.exec_command({cmd:command, tty:true, yield_time_ms:500})
  if (!board.session_id) throw new Error('Desktop board failed to start')
  await serveArchives(tools, board.session_id, ready, board.output, dispatch)
}

async function serveArchives(tools, sessionId, ready = () => {}, initial = '', dispatch = false) {
  const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
  const unpack = result => {
    if (result.isError) throw new Error('Desktop call failed')
    return JSON.parse(result.content[0].text)
  }
  async function handle(request, kind) {
    const assign = kind === 'FLOW_DISPATCH'
    const retry = kind === 'FLOW_RETRY'
    const {threadId, expires, cwd} = request
    if (typeof threadId !== 'string' || !uuid.test(threadId) || typeof cwd !== 'string' ||
        !Number.isSafeInteger(expires) || expires <= Date.now()) return 'expired'
    const {thread} = unpack(await tools.mcp__codex_app__read_thread({threadId, includeTurns:false}))
    if (thread.id !== threadId || thread.hostId !== 'local' || thread.kind !== 'codex' ||
        thread.cwd !== cwd) return 'mismatch'
    const working = t => t.status?.type === 'active' && Array.isArray(t.status.activeFlags) && !t.status.activeFlags.length
    if (kind === 'FLOW_IDLE' && working(thread)) return 'active'
    if (thread.status?.type !== 'idle' && !(assign && thread.status?.type === 'notLoaded')) return 'busy'
    if (expires <= Date.now()) return 'expired'
    if (kind === 'FLOW_IDLE') return 'idle'
    if (assign || retry) {
      if (typeof request.event !== 'string' || !/^[0-9a-f]{32}$/.test(request.event)) return 'mismatch'
      if (retry) {
        if (!uuid.test(request.lead) || threadId === request.lead || typeof request.root !== 'string') return 'mismatch'
        const {thread:lead} = unpack(await tools.mcp__codex_app__read_thread({threadId:request.lead,includeTurns:false}))
        if (lead.id !== request.lead || lead.hostId !== 'local' || lead.kind !== 'codex' || lead.cwd !== request.root) return 'mismatch'
        if (lead.status?.type !== 'idle' && !(request.watch === true && working(lead))) return 'busy'
        if (expires <= Date.now()) return 'expired'
      }
      const prompt = (retry ? '$codex-flow retry ' : '$codex-flow receive ') + request.event
      const response = unpack(await tools.mcp__codex_app__send_message_to_thread({threadId, prompt}))
      return response.turnId && (!response.threadId || response.threadId === threadId) ? 'ok' : 'unknown'
    }
    const result = unpack(await tools.mcp__codex_app__set_thread_archived({threadId, archived:true}))
    return result.threadId === threadId && result.archived === true ? 'ok' : 'unknown'
  }
  const pause = ms => new Promise(resolve => setTimeout(resolve,ms))
  const recent = new Map()
  let input = '', buffer = initial, announced = false, delay = 250
  for (;;) {
    const started = Date.now()
    let chunk
    try {
      chunk = await tools.write_stdin({session_id:sessionId, chars:input || 'ping\n', yield_time_ms:input ? 250 : 2000})
    } catch {
      // Retry only the heartbeat or an idempotent receipt on this same managed terminal.
      await pause(delay)
      delay = Math.min(4000, delay * 2)
      continue
    }
    if (!chunk.session_id) return
    delay = 250
    input = ''
    buffer += chunk.output
    while (buffer.includes('\n')) {
      const index = buffer.indexOf('\n')
      const line = buffer.slice(0,index).trim()
      buffer = buffer.slice(index+1)
      if (!announced && /^http:\/\/127\.0\.0\.1:\d+\/[\w-]+\/$/.test(line)) {
        announced = true
        ready(line)
      }
      const kind = line.split(' ',1)[0]
      if (kind !== 'FLOW_ARCHIVE' && !(dispatch && ['FLOW_DISPATCH','FLOW_IDLE','FLOW_RETRY'].includes(kind))) continue
      let request
      try { request = JSON.parse(line.slice(line.indexOf(' ')+1)) } catch { continue }
      if (typeof request?.id !== 'string' || !/^[0-9a-f]{32}$/.test(request.id)) continue
      if (!recent.has(request.id)) {
        let status = 'unknown'
        try { status = await handle(request, kind) } catch { /* verify from the archive list */ }
        recent.set(request.id,status)
        if (recent.size > 64) recent.delete(recent.keys().next().value)
      }
      input += JSON.stringify({id:request.id,status:recent.get(request.id)}) + '\n'
    }
    if (!input && Date.now()-started < 1000) await pause(1000)
  }
}
