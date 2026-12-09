import { expect, test } from 'bun:test'
import { fileURLToPath } from 'node:url'
import { join } from 'node:path'
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs'
import { runCli } from '../cli.ts'
import {
  HOST_LINES,
  REMOVED_HOST_PATTERNS,
  TERMINAL_ONLY,
  hostLineMatches,
  line,
  render,
  renderFlowSkill,
  skillDir,
  skillFor,
  splitSections,
  type Where,
} from '../skill.ts'

const ROOT = fileURLToPath(new URL('../..', import.meta.url)).replace(/\/$/, '')
const DIR = join(ROOT, 'skill', 'workbench')
const REF_FILES = readdirSync(join(DIR, 'reference')).filter((n) => n.endsWith('.md')).sort()
const FILES = ['SKILL.md', ...REF_FILES.map((n) => `reference/${n}`)]
const TEXTS: Record<string, string> = Object.fromEntries(FILES.map((f) => [f, readFileSync(join(DIR, f), 'utf8')]))
const W: Where = {
  root: '/opt/workbench',
  wb: '/opt/workbench/bin/wb',
  onPath: false,
  docs: true,
  wakes: true,
  skillDir: '/home/u/.gemini/config/skills/workbench',
}
const R = render(TEXTS, W)

const ALL_RENDERED: Record<string, string> = {
  'SKILL.md': R.skillMd,
  ...Object.fromEntries(Object.entries(R.references).map(([k, v]) => [`references/${k}`, v])),
}

const offenders = (bad: RegExp, target: Record<string, string> = ALL_RENDERED): string[] =>
  Object.entries(target).flatMap(([name, text]) =>
    text.split('\n').flatMap((l, i) => (bad.test(l) ? [`${name}:${i + 1}: ${l.trim()}`] : [])))

const headingsOf = (md: string): string[] =>
  md.split('\n').filter((l) => /^#{1,3} /.test(l)).map((l) => l.trim())

test('render-commands writes every command skill, /workbench-status among them, each user-invoked only', async () => {
  const scratchBase = process.env.TMPDIR || join(process.env.HOME || '.', '.cache', 'wb-scratch')
  mkdirSync(scratchBase, { recursive: true })
  const outDir = mkdtempSync(join(scratchBase, 'wb-agy-commands-'))
  try {
    expect(await runCli(['render-commands', outDir])).toBe(0)
    const names = readdirSync(outDir).sort()
    expect(names).toEqual(['deepmode', 'workbench-deepmode', 'workbench-models', 'workbench-quit',
      'workbench-quit-and-hand-back', 'workbench-status', 'workbench-update'])
    const status = readFileSync(join(outDir, 'workbench-status', 'SKILL.md'), 'utf8')
    expect(status).toContain('name: workbench-status')
    expect(status).toContain('disable-model-invocation: true')
    expect(status).toContain('Follow the `[workbench]`')
    expect(status.toLowerCase()).toContain('do not run `wb status` again')
    for (const n of names) {
      const text = readFileSync(join(outDir, n, 'SKILL.md'), 'utf8')
      expect(text).toContain('disable-model-invocation: true')
    }
  } finally {
    rmSync(outDir, { recursive: true, force: true })
  }
})

test('Claude Code copy of every skill file is the file itself, byte for byte', () => {
  for (const f of FILES) {
    expect(skillFor('claude-code', f, TEXTS[f] ?? '', W)).toBe(TEXTS[f])
  }
  expect(FILES.length).toBeGreaterThan(1)
})

test('every host line matches the Claude Code text it rewrites (zero unmatched rules)', () => {
  const unmatched = hostLineMatches(TEXTS).flatMap((n, i) => (n === 0 ? [HOST_LINES[i]?.from.source] : []))
  expect(unmatched).toEqual([])
})

test('a recurring rule ahead of an exact rule fails hostLineMatches', () => {
  const exact = line('ask in the chat (`wb chat reply`) and end', 'ask in the chat and end')
  const recurring = { from: /`wb chat reply`/g, to: '`mcp_workbench_wb_chat_reply`', files: '*' as const }
  const sample = { 'SKILL.md': 'So ask in the chat (`wb chat reply`) and end your turn.' }
  expect(hostLineMatches(sample, W, [exact, recurring])).toEqual([1, 0])
  expect(hostLineMatches(sample, W, [recurring, exact])).toEqual([1, 0])
})

test('entry SKILL.md stays under 20,000 bytes and 400 lines; every references/*.md stays under 40,000 bytes and 700 lines', () => {
  const entryBytes = Buffer.byteLength(R.skillMd, 'utf8')
  const entryLines = R.skillMd.split('\n').length
  expect(entryBytes).toBeLessThan(20_000)
  expect(entryLines).toBeLessThan(400)

  const expectedRefs = [
    'planning-and-roles.md',
    'spec-and-dispatch.md',
    'review-and-finish.md',
    ...REF_FILES,
  ].sort()
  expect(Object.keys(R.references).sort()).toEqual(expectedRefs)

  for (const [name, content] of Object.entries(R.references)) {
    const bytes = Buffer.byteLength(content, 'utf8')
    const lines = content.split('\n').length
    expect({ name, bytesOk: bytes < 40_000, linesOk: lines < 700 }).toEqual({
      name,
      bytesOk: true,
      linesOk: true,
    })
  }
})

test('content-completeness & order invariant: every heading of SKILL.md appears in exact order across the 4 slices and reassembly matches byte-for-byte', () => {
  const srcBody = (TEXTS['SKILL.md'] ?? '').replace(/^---\n[\s\S]*?\n---\n\n*/, '')
  const srcHeadings = headingsOf(srcBody)
  expect(srcHeadings.length).toBeGreaterThan(10)

  const slices = [
    R.entryBodyWithoutIndex,
    R.references['planning-and-roles.md'] ?? '',
    R.references['spec-and-dispatch.md'] ?? '',
    R.references['review-and-finish.md'] ?? '',
  ]
  expect(slices.every((s) => s.length > 0)).toBe(true)

  // Reassembling the 4 bodies equals the full rendered SKILL.md body byte-for-byte
  expect(slices.join('')).toBe(R.fullBody)

  // Every #, ##, and ### heading from source SKILL.md appears in exact source order
  const renderedHeadings = slices.flatMap(headingsOf)
  expect(renderedHeadings).toEqual(srcHeadings)

  // splitSections round-trips byte-for-byte
  const sections = splitSections(R.fullBody)
  expect(sections.map((s) => s.body).join('')).toBe(R.fullBody)
})

test('zero leftover Claude Codeisms and every agy MCP tool / skillDir path is rendered cleanly', () => {
  for (const pat of REMOVED_HOST_PATTERNS) {
    if (pat.source.includes('Claude(?!')) {
      const bareClaude = Object.entries(ALL_RENDERED).flatMap(([name, text]) =>
        [...text.matchAll(/\bClaude(?!\s+Code)/g)].map(
          (m) => `${name}: …${text.slice(Math.max(0, (m.index ?? 0) - 30), (m.index ?? 0) + 20)}…`,
        ),
      )
      expect(bareClaude).toEqual([])
      continue
    }
    expect(offenders(pat)).toEqual([])
  }

  // $ARGUMENTS is replaced in SKILL.md and its 3 split slices (deep.md still documents command-file $ARGUMENTS)
  const coreOnly = {
    'SKILL.md': R.skillMd,
    'references/planning-and-roles.md': R.references['planning-and-roles.md'] ?? '',
    'references/spec-and-dispatch.md': R.references['spec-and-dispatch.md'] ?? '',
    'references/review-and-finish.md': R.references['review-and-finish.md'] ?? '',
  }
  expect(offenders(/\$ARGUMENTS/, coreOnly)).toEqual([])

  // Key agy replacements appear
  const tools = [
    'mcp_workbench_wb_start',
    'mcp_workbench_wb_status',
    'mcp_workbench_wb_diff',
    'mcp_workbench_wb_feedback',
    'mcp_workbench_wb_accept',
    'mcp_workbench_wb_discard',
    'mcp_workbench_wb_wait',
    'mcp_workbench_wb_route',
    'mcp_workbench_wb_settings_set',
    'mcp_workbench_wb_patch_send',
    'mcp_workbench_wb_chat_reply',
    'mcp_workbench_wb_run',
  ]
  for (const t of tools) {
    expect(R.skillMd).toContain(t)
  }
  // Deep workflows start on the host (#2039): the *Deep workflows* section and its flow skill say so,
  // and the skill says where a sandbox hides ~/.config
  expect(R.fullBody).toContain('`wb run` in this section is `mcp_workbench_wb_run`')
  expect(renderFlowSkill({ command: 'audit-pr', flow: 'audit', description: 'Audit', params: {} }))
    .toContain('mcp_workbench_wb_run')
  expect(R.skillMd).toContain('`--sandbox` hides `~/.config`')
  expect(R.skillMd).toContain('wb doctor')
  expect(R.skillMd).toContain(`${skillDir(W)}/references/planning-and-roles.md`)
  expect(R.references['review-and-finish.md'] ?? '').toContain('agy -r <id>')
  expect(R.references['review-and-finish.md'] ?? '').toContain(TERMINAL_ONLY)
  expect(R.references['driving.md'] ?? '').toContain('~/.gemini/config/AGENTS.md')
  expect(R.references['driving.md'] ?? '').toContain('agy -p')
  expect(R.references['driving.md'] ?? '').toContain('ask_question')
  expect(R.references['creative.md'] ?? '').toContain("Studio › Antigravity's notes")
})
