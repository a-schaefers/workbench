// Addressed delivery (#1704, 2026-12-03; the threads plan's M3, #1694), for both hosts: the Claude
// Code mod (register.tsx's listen) and the OpenCode plugin (opencode-plugin/chat.ts's poll). A web
// or agent message may carry `thread`, the conversation it was sent to (the page names one only
// while two or more can take a message). A host delivers such a message only into its own
// conversation, listening or not, and claims it with `wb chat claim <id> --thread <that thread>`:
// wb refuses the claim to any other caller, a host from before this one included. A message with
// no `thread` takes the one listener's path, byte for byte as before. Pure, and nothing runs at
// import.

/** the conversation a waiting message was sent to, '' for none (the listener's) */
export function addressedTo(m: { thread?: unknown }): string {
  return typeof m.thread === 'string' && /^(?:claude|opencode):[\w-]{1,128}$/.test(m.thread) ? m.thread : ''
}

// A message delivered this long after it was sent says how old it is: its conversation couldn't
// take it until now (a terminal closed, out of workbench mode, a TUI on another session), and an
// answer written as if it were new would be wrong about the world it asked of
export const LATE_MS = 120_000

/** `(sent 14 minutes ago) ` for a message sent at ``ts`` (seconds) and delivered at ``now`` (ms), '' when not late */
export function lateNote(ts: unknown, now: number): string {
  const age = now - Number(ts ?? 0) * 1000
  if (!(Number(ts) > 0) || !(age >= LATE_MS)) return ''
  const min = Math.floor(age / 60_000)
  return min < 120 ? `(sent ${min} minutes ago) ` : `(sent ${Math.floor(min / 60)} hours ago) `
}
