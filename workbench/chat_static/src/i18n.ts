// The web app's translations (the owner, 2026-12-03; docs/translations.md). English is the source:
// a catalog (workbench/chat_static/i18n/<lang>.json) maps each English string, exactly as the page
// says it, to its translation, gettext's way, and `{name}` placeholders stay as they are. The
// server writes the language into the page it serves (<html lang dir>, chat.localized) with its
// catalog inline as JSON (#wb-i18n), read here before anything draws; the service worker gets the
// same from the page through the cache (app.ts's keepKey, sw.ts's words). A plain script, as the pages are: its
// names (t, tn, lang, dir) are the page's globals. English, or no catalog: every call is the
// source as it was, so nothing changes for an English user.
//
// t(source, vars?): the page's own words, literals that `scripts/web.py i18n strings` lists. A
// string the server sent (a Settings row's label and sentences, a refusal, the story's lines filled
// with a name) goes through t() too: found whole, or else matched against the server's templates,
// a key with `{name}`s read as a pattern ("{value} GPU model" matches "Complex coding GPU model").
// Only the server's own (chat.localized's `server`: the keys no page script says), never the
// page's ('{n} running' would take a refusal that ends in "running"), and a captured part is kept
// as sent: a task, a file or a model named "review" stays "review". Missing: the English, never blank.
// tn(source, count, vars?): a plural, its English forms as `one|other` in the source; a catalog's
// value is {one, other, few, many, two, zero} as Intl.PluralRules names the language's.
type I18nValue = string | Record<string, string>
interface I18nTemplate { re: RegExp; key: string; names: string[]; weight: number }
let I18N_LANG = 'en'
let I18N_CATALOG: Record<string, I18nValue> = {}
let I18N_TEMPLATES: I18nTemplate[] | null = null
let I18N_SERVER: string[] = []  // the keys a server string is matched against
const I18N_RTL = ['ar']
const I18N_FOUND = new Map<string, string>()  // a server string's translation, once matched
const I18N_FOUND_MAX = 2000

function i18nSet(code: unknown, catalog: unknown, server?: unknown) {
  I18N_LANG = typeof code === 'string' && code ? code : 'en'
  I18N_CATALOG = {}
  I18N_SERVER = Array.isArray(server) ? server.filter((k): k is string => typeof k === 'string') : []
  if (I18N_LANG !== 'en' && catalog && typeof catalog === 'object') {
    for (const [k, v] of Object.entries(catalog as Record<string, unknown>)) {
      if (typeof v === 'string' && v) I18N_CATALOG[k] = v
      else if (v && typeof v === 'object' && typeof (v as Record<string, unknown>).other === 'string') I18N_CATALOG[k] = v as Record<string, string>
    }
  }
  I18N_TEMPLATES = null
  I18N_FOUND.clear()
}
// the page's own: the catalog the server wrote into it (none for English)
function i18nBoot() {
  const doc = (globalThis as { document?: { getElementById(id: string): { textContent: string | null } | null } }).document
  const at = doc && doc.getElementById('wb-i18n')
  if (!at) return
  try { const d = JSON.parse(at.textContent || '{}'); i18nSet(d.lang, d.catalog, d.server) } catch {}
}
// what the page hands the service worker (sw.ts reads it back with i18nSet)
function i18nData(): { lang: string; catalog: Record<string, I18nValue>; server: string[] } { return { lang: I18N_LANG, catalog: I18N_CATALOG, server: I18N_SERVER } }
function lang(): string { return I18N_LANG }
function dir(): 'rtl' | 'ltr' { return I18N_RTL.includes(I18N_LANG.split('-')[0]) ? 'rtl' : 'ltr' }
// the locales a date or a number is said in: the browser's own in English (as the page always
// did), else the page's language
function i18nLocales(): string[] { return I18N_LANG === 'en' ? [] : [I18N_LANG] }

function i18nFill(text: string, vars?: Record<string, unknown>): string {
  if (!vars) return text
  return text.replace(/\{([A-Za-z_][A-Za-z0-9_]*)\}/g, (all: string, name: string) =>
    Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : all)
}
// a server key with placeholders as a pattern: at least three letters of its own, so "{value}"
// alone or "{a}: {b}" never takes every string; the longest first
function i18nTemplates(): I18nTemplate[] {
  if (I18N_TEMPLATES) return I18N_TEMPLATES
  const out: I18nTemplate[] = []
  for (const key of I18N_SERVER) {
    if (typeof I18N_CATALOG[key] !== 'string' || !/\{[A-Za-z_][A-Za-z0-9_]*\}/.test(key)) continue
    const own = key.replace(/\{[A-Za-z_][A-Za-z0-9_]*\}/g, '')
    if ((own.match(/\p{L}/gu) || []).length < 3) continue
    const names: string[] = []
    const src = key.split(/(\{[A-Za-z_][A-Za-z0-9_]*\})/).map((part, i) => {
      if (i % 2 === 0) return part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      const name = part.slice(1, -1), at = names.indexOf(name)
      if (at >= 0) return '\\' + (at + 1)  // the same name twice: the same words twice
      names.push(name)
      return '([\\s\\S]+?)'
    }).join('')
    try { out.push({ re: new RegExp('^' + src + '$'), key, names, weight: own.length }) } catch {}
  }
  out.sort((a, b) => b.weight - a.weight)
  return (I18N_TEMPLATES = out)
}
function i18nWhole(source: string): string | null {
  const v = I18N_CATALOG[source]
  return typeof v === 'string' ? v : v ? v.other ?? null : null
}
function i18nMatch(source: string): string | null {
  if (source.length > 4000) return null
  for (const tpl of i18nTemplates()) {
    const m = tpl.re.exec(source)
    if (!m) continue
    const vars: Record<string, string> = {}
    tpl.names.forEach((name, i) => { vars[name] = m[i + 1]! })
    return i18nFill(i18nWhole(tpl.key)!, vars)
  }
  return null
}

function t(source: string, vars?: Record<string, unknown>): string {
  if (I18N_LANG === 'en' || typeof source !== 'string' || !source) return i18nFill(String(source ?? ''), vars)
  const whole = i18nWhole(source)
  if (whole !== null) return i18nFill(whole, vars)
  if (vars) return i18nFill(source, vars)  // a literal of the page's with no translation yet
  const kept = I18N_FOUND.get(source)
  if (kept !== undefined) return kept
  const got = i18nMatch(source) ?? source
  if (I18N_FOUND.size >= I18N_FOUND_MAX) I18N_FOUND.clear()
  I18N_FOUND.set(source, got)
  return got
}
function tn(source: string, count: number, vars?: Record<string, unknown>): string {
  const all = { count, ...(vars || {}) }
  const v = I18N_LANG === 'en' ? undefined : I18N_CATALOG[source]
  if (typeof v === 'string') return i18nFill(v, all)
  if (v) {
    let cat = 'other'
    try { cat = new Intl.PluralRules(I18N_LANG).select(count) } catch {}
    return i18nFill(v[cat] ?? v.other!, all)
  }
  const [one, other] = source.split('|')
  return i18nFill(count === 1 || other === undefined ? one! : other, all)
}
// a source listed for translation (scripts/web.py's `build` finds it) and said later through t(): a
// name the code also compares in English, as Settings' group titles against a row's label
function i18nKey(source: string): string { return source }

i18nBoot()
