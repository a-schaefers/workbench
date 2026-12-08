// Ambient runtime declarations for `BUN_BE_BUN=1 opencode check -p agy-plugin --no-pretty`
// without node_modules (#1975). Only what agy-plugin uses.

declare const process: {
  readonly env: Record<string, string | undefined>
  readonly platform: string
  readonly pid: number
  readonly ppid: number
  readonly argv: readonly string[]
  cwd(): string
  exit(code?: number): never
  readonly stdin: AsyncIterable<Buffer | string> & {
    setEncoding?(encoding: string): void
    readonly isTTY?: boolean
  }
  readonly stdout: { write(chunk: string): boolean }
  readonly stderr: { write(chunk: string): boolean }
}

declare interface Buffer {
  readonly length: number
  toString(encoding?: string): string
}

declare const Buffer: {
  concat(list: readonly unknown[]): Buffer
  from(data: string, encoding?: string): Buffer
  byteLength(str: string, encoding?: string): number
}

interface ImportMeta {
  readonly url: string
}

declare class URL {
  constructor(url: string, base?: string)
  readonly href: string
}

declare module 'node:url' {
  export function fileURLToPath(url: string | URL): string
}

declare module 'node:fs' {
  export interface Stat {
    isFile(): boolean
    isDirectory(): boolean
    readonly mode: number
    readonly size: number
    readonly mtimeMs: number
  }
  export function statSync(path: string, options: { throwIfNoEntry: false }): Stat | undefined
  export function existsSync(path: string): boolean
  export function readFileSync(path: string, encoding: 'utf8'): string
  export function realpathSync(path: string): string
  export function writeFileSync(path: string, data: string, encoding?: 'utf8'): void
  export function mkdirSync(path: string, options?: { recursive?: boolean }): string | undefined
  export function renameSync(oldPath: string, newPath: string): void
  export function readdirSync(path: string): string[]
  export function unlinkSync(path: string): void
  export function mkdtempSync(prefix: string): string
  export function rmSync(path: string, options?: { recursive?: boolean; force?: boolean }): void
}

declare module 'node:path' {
  export const delimiter: string
  export function join(...parts: string[]): string
  export function isAbsolute(path: string): boolean
  export function resolve(...parts: string[]): string
  export function dirname(path: string): string
  export function basename(path: string, suffix?: string): string
}

declare module 'node:crypto' {
  export interface Hash {
    update(data: string): Hash
    digest(encoding: 'hex'): string
  }
  export function createHash(algorithm: 'sha256'): Hash
}

declare module 'node:child_process' {
  export interface ExecFileOptions {
    readonly env?: Record<string, string | undefined>
    readonly cwd?: string
    readonly timeout?: number
    readonly maxBuffer?: number
  }
  export interface ChildProcess {
    readonly stdout: { on(event: 'data', listener: (chunk: unknown) => void): void }
    readonly stderr: { on(event: 'data', listener: (chunk: unknown) => void): void }
    readonly stdin: { end(data: string): void }
    on(event: 'error', listener: (error: unknown) => void): void
    on(event: 'close', listener: (code: number | null) => void): void
    kill(signal?: string): boolean
  }
  export function execFile(
    file: string,
    args: readonly string[],
    options: ExecFileOptions,
    callback: (error: Error | null, stdout: string, stderr: string) => void,
  ): ChildProcess
  export function execFileSync(
    file: string,
    args: readonly string[],
    options?: ExecFileOptions & { readonly encoding?: 'utf8' },
  ): string
  export function spawn(
    command: string,
    args: readonly string[],
    options: { env: Record<string, string | undefined>; stdio: readonly string[] },
  ): ChildProcess
}

declare module 'bun:test' {
  export function test(name: string, body: () => unknown): void
  export function expect(value: unknown): {
    toBe(expected: unknown): void
    toEqual(expected: unknown): void
    toContain(expected: unknown): void
    toBeLessThan(expected: number): void
    toBeGreaterThan(expected: number): void
    toBeUndefined(): void
    toThrow(expected?: unknown): void
  }
}
