// Antigravity CLI plugin entrypoint (#1975, #1976), launched by `./bin/run`:
//   cli.ts hook SessionStart | PreInvocation | PreToolUse | PostToolUse
//   cli.ts mcp                                 (stdio MCP server + $PLUGIN_DATA/gate.sock)
//   cli.ts pane [flags]                        (Workbench's side panel in a terminal: wb pane, #2002)
//   cli.ts render-skill <outDir>               (writes rendered SKILL.md + references/*.md)
//   cli.ts render-commands <outDir> [--flows <json>] (writes top-level command & flow skills)
import { existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { handleConsentHook, type ConsentPayload, type HookEvent as ConsentEvent } from './consent.ts'
import { flowCommands } from './flows.ts'
import { runMcpServer } from './mcp.ts'
import { handleHook, type HookEvent as ModeEvent, type HookPayload } from './mode.ts'
import { handleStopHook, type StopPayload } from './notices.ts'
import { runPane } from './pane.ts'
import { COMMAND_SKILLS, readSkill, render, renderCommandSkill, renderFlowSkill, type Where } from './skill.ts'
import { renderStatusLine, type StatusLineInput } from './statusline.ts'
import { findWb } from './wb.ts'

const ROOT = fileURLToPath(new URL('..', import.meta.url)).replace(/\/$/, '')

async function readStdin(): Promise<string> {
  if (process.stdin.isTTY) return ''
  const chunks: unknown[] = []
  for await (const chunk of process.stdin) {
    chunks.push(typeof chunk === 'string' ? Buffer.from(chunk, 'utf8') : chunk)
  }
  return Buffer.concat(chunks).toString('utf8')
}

function parseJsonObject(raw: string): Record<string, unknown> {
  if (!raw.trim()) return {}
  try {
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed as Record<string, unknown>
  } catch { /* fall back to empty */ }
  return {}
}

export async function runCli(argv: readonly string[]): Promise<number> {
  const [cmd, arg] = argv
  if (cmd === 'hook' && (arg === 'SessionStart' || arg === 'PreInvocation')) {
    try {
      const raw = await readStdin()
      const payload = parseJsonObject(raw) as HookPayload
      const out = await handleHook(arg as ModeEvent, payload)
      process.stdout.write(JSON.stringify(out) + '\n')
    } catch {
      process.stdout.write('{}\n')
    }
    return 0
  }

  if (cmd === 'hook' && (arg === 'PreToolUse' || arg === 'PostToolUse')) {
    let raw = ''
    try {
      raw = await readStdin()
      const payload = parseJsonObject(raw) as ConsentPayload
      const out = await handleConsentHook(arg as ConsentEvent, payload)
      if (arg === 'PreToolUse') {
        if (out && Object.keys(out).length > 0) {
          process.stdout.write(JSON.stringify(out) + '\n')
        }
      } else {
        process.stdout.write(JSON.stringify(out) + '\n')
      }
    } catch {
      if (arg === 'PreToolUse') {
        if (raw.includes('mcp_workbench_wb_')) {
          process.stdout.write(JSON.stringify({
            decision: 'deny',
            reason: 'workbench: internal gate error',
          }) + '\n')
        }
      } else {
        process.stdout.write('{}\n')
      }
    }
    return 0
  }

  if (cmd === 'hook' && arg === 'Stop') {
    try {
      const raw = await readStdin()
      const payload = parseJsonObject(raw) as StopPayload
      const out = await handleStopHook(payload)
      process.stdout.write(JSON.stringify(out) + '\n')
    } catch {
      process.stdout.write('{}\n')
    }
    return 0
  }

  if (cmd === 'statusline') {
    try {
      const raw = await readStdin()
      const payload = parseJsonObject(raw) as StatusLineInput
      const out = await renderStatusLine(payload)
      if (out) process.stdout.write(out + '\n')
    } catch { /* never fail statusline */ }
    return 0
  }

  if (cmd === 'mcp') {
    return runMcpServer()
  }

  // `wb pane`: Workbench's own side panel, in a terminal (#2002)
  if (cmd === 'pane') return runPane(argv.slice(1))

  if (cmd === 'render-skill' && arg) {
    const texts = readSkill(ROOT)
    if (!texts) {
      process.stderr.write(`render-skill: skill/workbench/SKILL.md not found under ${ROOT}\n`)
      return 1
    }
    const found = findWb({}, process.env)
    const where: Where = {
      root: ROOT,
      wb: found.wb,
      onPath: found.from === 'PATH',
      docs: existsSync(join(ROOT, 'ARCHITECTURE.md')),
      wakes: process.env.WB_AGY_WAKE !== 'off',
      skillDir: arg,
    }
    const rendered = render(texts, where)
    const refsDir = join(arg, 'references')
    mkdirSync(refsDir, { recursive: true })
    writeFileSync(join(arg, 'SKILL.md'), rendered.skillMd, 'utf8')
    for (const [name, content] of Object.entries(rendered.references)) {
      writeFileSync(join(refsDir, name), content, 'utf8')
    }
    return 0
  }

  if (cmd === 'render-commands' && arg) {
    mkdirSync(arg, { recursive: true })
    const taken = new Set<string>(['workbench'])
    for (const skill of COMMAND_SKILLS) {
      taken.add(skill.name)
      const dir = join(arg, skill.name)
      mkdirSync(dir, { recursive: true })
      writeFileSync(join(dir, 'SKILL.md'), renderCommandSkill(skill), 'utf8')
    }
    const flowsIdx = argv.indexOf('--flows', 2)
    const flowsPath = flowsIdx >= 0 ? argv[flowsIdx + 1] : undefined
    if (flowsPath && existsSync(flowsPath)) {
      const rawFlows = readFileSync(flowsPath, 'utf8')
      for (const flow of flowCommands(rawFlows)) {
        if (taken.has(flow.command)) continue
        taken.add(flow.command)
        const dir = join(arg, flow.command)
        mkdirSync(dir, { recursive: true })
        writeFileSync(join(dir, 'SKILL.md'), renderFlowSkill(flow), 'utf8')
      }
    }
    return 0
  }

  process.stderr.write(
    'usage: cli.ts <hook SessionStart|PreInvocation|PreToolUse|PostToolUse|Stop | statusline | mcp | pane | '
    + 'render-skill <outDir> | render-commands <outDir> [--flows <json>]>\n',
  )
  return 2
}

function isMain(entry: string | undefined): boolean {
  if (!entry) return false
  const self = fileURLToPath(import.meta.url)
  if (self === entry) return true
  try { return realpathSync(self) === realpathSync(entry) } catch { return false }
}

if (isMain(process.argv[1])) {
  runCli(process.argv.slice(2)).then(
    (code) => process.exit(code),
    () => {
      if (process.argv[2] === 'hook') {
        if (process.argv[3] === 'PreToolUse') {
          process.stdout.write('{"decision":"deny","reason":"workbench: internal gate error"}\n')
        } else {
          process.stdout.write('{}\n')
        }
        process.exit(0)
      }
      process.exit(1)
    },
  )
}
