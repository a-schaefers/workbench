// The runtime answers.ts uses beyond env.d.ts's, chat-env.d.ts's and notices-env.d.ts's (openSync,
// readSync, closeSync, TextDecoder) (#1708), in a file of its own as theirs are. Ambient module
// declarations merge. OpenCode runs the plugin in its own Bun, where all exist.

declare module 'node:fs' {
  export function fstatSync(fd: number): { readonly size: number }
}

declare module 'node:path' {
  export function basename(path: string): string
}
