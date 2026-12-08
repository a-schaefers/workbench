// The web chat's service worker: notifications only. It caches nothing and answers no fetch, so
// the page always comes from the computer (another app's offline caching gave iOS installed apps
// white screens). A push carries no payload (workbench/webpush.py): the worker fetches the state
// with the page's session, its cookie and the proof the page left it (#1707: never the token),
// and shows the newest thing that needs the user.
'use strict'
// the page's translations (i18n.ts, its own script): the language and catalog the page left in the
// cache beside the key, so a notification is in the page's language
importScripts('/i18n.js')

self.addEventListener('install', () => self.skipWaiting())
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()))

async function key() {
  const r = await (await caches.open('wb-chat')).match('/key')
  return r ? r.text() : ''
}
async function words() {
  try {
    const r = await (await caches.open('wb-chat')).match('/i18n')
    const d = r ? await r.json() : null
    i18nSet(d && d.lang, d && d.catalog, d && d.server)
  } catch { i18nSet('en', null) }
}

const plain = (t: unknown) => String(t || '').replace(/```[\s\S]*?```/g, ' ').replace(/[`*_#>]/g, '').replace(/\s+/g, ' ').trim()
const cut = (t: string, n: number) => t.length > n ? t.slice(0, n - 1) + '…' : t

// Claude's message or a waiting line, as /api/latest gives it (chat.latest), and the listener
interface Latest {
  now?: number; push?: { test?: number }
  messages?: { from: string; text: string; ts?: number; what?: string; driver?: { tool: string }; thread?: string }[]
  listener?: { tool?: string; driver?: { tool: string } } | null
}

// The title names the driver (#1319): a reply's own `driver`, else the listener's (Claude Code's
// before 2.2 named none), else Workbench: with no one listening it said Claude whoever drove (the
// owner, 2026-12-02). OpenCode's user got pushes titled "Claude"
const NAMES: Record<string, string> = { claude: 'Claude', opencode: 'OpenCode', agy: 'Antigravity' }
const named = (d?: { tool: string } | null) => (d && NAMES[d.tool]) || ''
const driver = (s: Latest) => named(s.listener && s.listener.driver)
  || (s.listener ? (s.listener.tool && NAMES[s.listener.tool]) || 'Claude' : 'Workbench')

// Where a click opens (#1703): the conversation a row came from (`#t/<id>`), which /api/latest
// names only while the page lists two or more; else the chat, as before. Its own tag too, so one
// conversation's notification never replaces another's
interface Shown { title: string; body: string; thread?: string }
async function what(): Promise<Shown> {
  const proof = await key()
  await words()
  // Claude's last word only: the whole state was up to a megabyte (#755)
  const r = await fetch('/api/latest', { headers: { 'X-WB-Session': proof }, credentials: 'same-origin', cache: 'no-store' })
  if (!r.ok) throw new Error('HTTP ' + r.status)
  const s: Latest = await r.json()
  const now = s.now || Date.now() / 1000
  // Claude's last word, or the line that it waits in the terminal (#959, #1350)
  const last = (s.messages || []).filter(m => m.from === 'claude' || m.from === 'notice').at(-1)
  const test = s.push && s.push.test
  if (test && now - test < 120 && test >= (last?.ts || 0)) return { title: t('Notifications work'), body: t("You'll hear from {who} here while you're away.", { who: driver(s) }) }
  // the command as it is: plain() would drop the `*` of `rm -rf runs/*`
  const at = last && last.thread ? { thread: last.thread } : {}
  if (last && last.from === 'notice') return { title: t(last.text),
    body: cut(String(last.what || '').replace(/\s+/g, ' ').trim() || t('Answer it in the terminal.'), 180), ...at }
  if (last) return { title: named(last.driver) || driver(s), body: cut(plain(last.text), 180), ...at }
  return { title: driver(s), body: t('Something new in the chat.') }
}

self.addEventListener('push', e => {
  e.waitUntil((async () => {
    let n: Shown
    try { n = await what() } catch { n = { title: 'Workbench', body: t('Something new in the chat.') } }
    await self.registration.showNotification(n.title, {
      body: n.body, icon: '/icon-192.png', badge: '/badge-96.png', tag: n.thread ? 'wb-chat-' + n.thread : 'wb-chat',
      renotify: true, data: { url: n.thread ? '/#t/' + n.thread : '/#chat' },
    } as NotificationOptions)  // renotify: lib.dom's options lack it, the browsers that take it read it
    // news the open page hasn't shown (a push is only for what no page saw): its line may be dead
    for (const c of await self.clients.matchAll({ type: 'window', includeUncontrolled: true })) c.postMessage({ kind: 'push' })
  })())
})

self.addEventListener('notificationclick', e => {
  e.notification.close()
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
    // to the thread, whichever view the page was on (#1284); to its conversation's (#1703)
    const data = e.notification.data as { url?: string } | null
    const url = data && typeof data.url === 'string' && /^\/#(chat|t\/[\w:-]+)$/.test(data.url) ? data.url : '/#chat'
    const w = wins.find(c => new URL(c.url).origin === self.location.origin)
    if (w) { w.postMessage({ kind: 'view', view: url.slice(2) }); return w.focus() }
    return self.clients.openWindow(url)
  })())
})
