// Kernel.Coding: the coding gate's rules (#92, #94, #1322) and each host's file tools. The user's
// `chosen` mode in coding.json combined with Asking first's `asks` verdict (`ask`, `never`, or ""
// when unknown), held against wb's cli.coding_mode() via `kernel.coding_twin`.
import type { Golden } from './run.js'

const a = (used: boolean, when = false, started = false) => ({ used, when, started })

export default {
  module: 'Kernel.Coding',
  cases: [
    // chosen × asks matrix
    { fn: 'codingGate', in: { chosen: '', asks: 'ask', allowed: [] }, out: { verdict: 'ask', open: -1 }, twin: 'kernel.coding_twin', why: 'none chosen + asks ask: ask' },
    { fn: 'codingGate', in: { chosen: '', asks: 'never', allowed: [] }, out: { verdict: 'pass', open: -1 }, twin: 'kernel.coding_twin', why: 'none chosen + asks never: pass' },
    { fn: 'codingGate', in: { chosen: '', asks: '', allowed: [] }, out: { verdict: 'pass', open: -1 }, why: 'none chosen + asks unknown: pass' },

    { fn: 'codingGate', in: { chosen: 'decide', asks: 'ask', allowed: [] }, out: { verdict: 'ask', open: -1 }, twin: 'kernel.coding_twin', why: 'decide + asks ask (line overrides): ask' },
    { fn: 'codingGate', in: { chosen: 'decide', asks: 'never', allowed: [] }, out: { verdict: 'pass', open: -1 }, twin: 'kernel.coding_twin', why: 'decide + asks never: pass' },
    { fn: 'codingGate', in: { chosen: 'decide', asks: '', allowed: [] }, out: { verdict: 'pass', open: -1 }, why: 'decide + asks unknown: pass' },

    { fn: 'codingGate', in: { chosen: 'ask', asks: 'ask', allowed: [] }, out: { verdict: 'ask', open: -1 }, twin: 'kernel.coding_twin', why: 'ask + asks ask: ask' },
    { fn: 'codingGate', in: { chosen: 'ask', asks: 'never', allowed: [] }, out: { verdict: 'pass', open: -1 }, twin: 'kernel.coding_twin', why: 'ask + asks never (line overrides): pass' },
    { fn: 'codingGate', in: { chosen: 'ask', asks: '', allowed: [] }, out: { verdict: 'ask', open: -1 }, why: 'ask + asks unknown: fail closed to chosen ask' },

    { fn: 'codingGate', in: { chosen: 'only', asks: 'ask', allowed: [] }, out: { verdict: 'refuse', open: -1 }, twin: 'kernel.coding_twin', why: 'only + asks ask: only stays refuse' },
    { fn: 'codingGate', in: { chosen: 'only', asks: 'never', allowed: [] }, out: { verdict: 'pass', open: -1 }, twin: 'kernel.coding_twin', why: 'only + asks never (line overrides): pass' },
    { fn: 'codingGate', in: { chosen: 'only', asks: '', allowed: [] }, out: { verdict: 'refuse', open: -1 }, why: 'only + asks unknown: fail closed to chosen only' },

    { fn: 'codingGate', in: { chosen: 'constructor', asks: 'ask', allowed: [] }, out: { verdict: 'ask', open: -1 }, twin: 'kernel.coding_twin', why: 'unknown chosen + asks ask: ask' },
    { fn: 'codingGate', in: { chosen: 'constructor', asks: 'never', allowed: [] }, out: { verdict: 'pass', open: -1 }, twin: 'kernel.coding_twin', why: 'unknown chosen + asks never: pass' },
    { fn: 'codingGate', in: { chosen: 'constructor', asks: '', allowed: [] }, out: { verdict: 'pass', open: -1 }, why: 'unknown chosen + asks unknown: pass' },

    // allowances
    { fn: 'codingGate', in: { chosen: 'only', asks: 'ask', allowed: [a(true)] }, out: { verdict: 'refuse', open: -1 }, twin: 'kernel.coding_twin', why: 'Only when I say, every yes handed back: refused' },
    { fn: 'codingGate', in: { chosen: 'only', asks: 'ask', allowed: [a(true), a(false)] }, out: { verdict: 'pass', open: 1 }, twin: 'kernel.coding_twin', why: 'the user’s yes not yet handed back' },
    { fn: 'codingGate', in: { chosen: 'ask', asks: 'ask', allowed: [a(false, true)] }, out: { verdict: 'start', open: 0 }, twin: 'kernel.coding_twin', why: 'a one-task exception’s first edit: stamped started (#94)' },
    { fn: 'codingGate', in: { chosen: 'ask', asks: 'ask', allowed: [a(false, true, true), a(false, true)] }, out: { verdict: 'pass', open: 0 }, twin: 'kernel.coding_twin', why: 'an exception under way: only the first open one counts' },
    {
      fn: 'editTools', in: null, why: 'each host’s file tools and the field that names the file',
      out: [
        { host: 'claude-code', tool: 'Edit', field: 'file_path' },
        { host: 'claude-code', tool: 'MultiEdit', field: 'file_path' },
        { host: 'claude-code', tool: 'Write', field: 'file_path' },
        { host: 'claude-code', tool: 'NotebookEdit', field: 'notebook_path' },
        { host: 'opencode', tool: 'edit', field: 'path' },
        { host: 'opencode', tool: 'write', field: 'path' },
      ],
    },
  ],
} satisfies Golden
