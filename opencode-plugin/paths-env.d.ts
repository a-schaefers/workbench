// The runtime paths.ts uses beyond env.d.ts's (#1928), in a file of its own so parts built at
// once each add theirs without touching one list (chat-env.d.ts's rule). Ambient declarations
// merge with env.d.ts's. OpenCode runs the plugin in its own Bun, where all of these exist.

declare module 'node:fs' {
  export function realpathSync(path: string): string
  export function statSync(path: string): { readonly dev: number; readonly ino: number }
}

declare module 'node:path' {
  export function basename(path: string): string
}
