// Ambient runtime declarations for `BUN_BE_BUN=1 opencode check -p agy-plugin --no-pretty`
// without node_modules (#1975, #1976). Only what agy-plugin uses.

declare const process: {
  readonly env: Record<string, string | undefined>
  readonly platform: string
  readonly pid: number
  readonly ppid: number
  readonly argv: readonly string[]
  cwd(): string
  exit(code?: number): never
  kill(pid: number, signal?: number | string): boolean
  /** the status a clean end of the program takes (0 unset), as a quit sets it */
  exitCode?: number
  on(event: 'SIGTERM' | 'SIGINT' | 'exit' | 'SIGWINCH' | 'SIGHUP', listener: () => void): void
  readonly stdin: AsyncIterable<Buffer | string> & {
    setEncoding?(encoding: string): void
    readonly isTTY?: boolean
    on(event: 'data' | 'end' | 'error' | 'close', listener: (chunk?: unknown) => void): void
    resume(): void
    setRawMode?(mode: boolean): void
    pause?(): void
    unref?(): void
  }
  readonly stdout: {
    write(chunk: string): boolean
    readonly isTTY?: boolean
    readonly columns?: number
    readonly rows?: number
    on?(event: 'resize', listener: () => void): void
  }
  readonly stderr: { write(chunk: string): boolean }
}

// `opencode-plugin/spans.ts` reads a Raster's cells (base64 of little-endian words)
declare function atob(data: string): string

declare interface Error {
  readonly code?: unknown
}

declare function setTimeout(callback: () => unknown, ms: number): unknown
declare function clearTimeout(timer: unknown): void
declare function setInterval(callback: () => unknown, ms: number): unknown
declare function clearInterval(timer: unknown): void
declare const performance: { now(): number }

declare interface AbortSignal {
  readonly aborted: boolean
  addEventListener?(type: 'abort', listener: () => void): void
  removeEventListener?(type: 'abort', listener: () => void): void
}

declare class AbortController {
  readonly signal: AbortSignal
  abort(): void
}

declare class TextDecoder {
  constructor(label?: string)
  decode(input?: unknown): string
}

// A Buffer is a Uint8Array at runtime; only the members agy-plugin touches are declared.
declare interface Buffer extends Uint8Array {
  subarray(start?: number, end?: number): Buffer
  indexOf(value: string | number, byteOffset?: number): number
  toString(encoding?: string, start?: number, end?: number): string
}

declare const Buffer: {
  concat(list: readonly unknown[]): Buffer
  from(data: string | Uint8Array | Buffer, encoding?: string): Buffer
  alloc(size: number): Buffer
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
    isSocket?(): boolean
    readonly mode: number
    readonly size: number
    readonly mtimeMs: number
    readonly dev: number
    readonly ino: number
  }
  export function statSync(path: string, options?: { throwIfNoEntry?: boolean }): Stat | undefined
  export function existsSync(path: string): boolean
  export function readFileSync(path: string, encoding: 'utf8'): string
  export function readlinkSync(path: string): string
  export function realpathSync(path: string): string
  export function symlinkSync(target: string, path: string): void
  export function writeFileSync(path: string, data: string, encoding?: 'utf8'): void
  export function mkdirSync(path: string, options?: { recursive?: boolean; mode?: number }): string | undefined
  export function chmodSync(path: string, mode: number): void
  export interface Dirent {
    readonly name: string
    isDirectory(): boolean
    isFile(): boolean
  }
  export function renameSync(oldPath: string, newPath: string): void
  export function readdirSync(path: string): string[]
  export function readdirSync(path: string, options: { withFileTypes: true }): Dirent[]
  export function unlinkSync(path: string): void
  export function openSync(path: string, flags: string): number
  export function fstatSync(fd: number): Stat
  export function readSync(fd: number, buffer: Buffer, offset: number, length: number, position: number | null): number
  export function closeSync(fd: number): void
  export function mkdtempSync(prefix: string): string
  export function rmSync(path: string, options?: { recursive?: boolean; force?: boolean }): void
}

declare module 'node:os' {
  export function endianness(): 'LE' | 'BE'
  export function hostname(): string
}

declare module 'node:path' {
  export const delimiter: string
  export function join(...parts: string[]): string
  export function isAbsolute(path: string): boolean
  export function resolve(...parts: string[]): string
  export function dirname(path: string): string
  export function basename(path: string, suffix?: string): string
  export function relative(from: string, to: string): string
}

declare module 'node:crypto' {
  export interface Hash {
    update(data: string): Hash
    digest(encoding: 'hex'): string
  }
  export function createHash(algorithm: 'sha256'): Hash
}

declare module 'node:net' {
  export interface Socket {
    readonly destroyed?: boolean
    readonly writable?: boolean
    on(event: 'data' | 'end' | 'error' | 'close' | 'connect', listener: (arg?: unknown) => void): Socket
    once(event: 'data' | 'end' | 'error' | 'close' | 'connect', listener: (arg?: unknown) => void): Socket
    write(data: string): boolean
    end(data?: string): void
    destroy(): void
    setTimeout(ms: number, cb?: () => void): Socket
  }
  export interface Server {
    on(event: 'error' | 'close', listener: (arg?: unknown) => void): Server
    listen(path: string, cb?: () => void): Server
    close(cb?: () => void): Server
  }
  export function createServer(onConnection: (socket: Socket) => void): Server
  export function connect(path: string): Socket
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
    readonly stdin: {
      end(data?: string): void
      on?(event: 'error', listener: () => void): void
    }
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
    options: ExecFileOptions & { readonly encoding: 'utf8' },
  ): string
  // Without `encoding` the bytes come back, not a UTF-8 string.
  export function execFileSync(
    file: string,
    args: readonly string[],
    options?: ExecFileOptions,
  ): Uint8Array
  export function spawn(
    command: string,
    args: readonly string[],
    options: { env: Record<string, string | undefined>; cwd?: string; stdio: readonly string[] },
  ): ChildProcess
  export function spawnSync(
    command: string,
    args: readonly string[],
    options?: {
      readonly env?: Record<string, string | undefined>
      readonly cwd?: string
      readonly input?: string
      readonly encoding?: 'utf8'
    },
  ): { readonly status: number | null; readonly stdout: string; readonly stderr: string }
}

// Darwin's KERN_PROCARGS2 is read in-process (#2018): no python3 stub to spawn.
declare module 'bun:ffi' {
  export type Pointer = number & { readonly __ptr?: unique symbol }
  export const FFIType: {
    readonly ptr: 'ptr'
    readonly u32: 'u32'
    readonly u64: 'u64'
    readonly i32: 'i32'
  }
  export function ptr(data: ArrayBufferView): Pointer
  export function dlopen<S extends Record<string, { readonly args: readonly string[]; readonly returns: string }>>(
    path: string,
    symbols: S,
  ): { readonly symbols: { readonly [K in keyof S]: (...args: any[]) => any } }
}

declare module 'bun:test' {
  interface Matchers {
    toBe(expected: unknown): void
    toEqual(expected: unknown): void
    toContain(expected: unknown): void
    toContainEqual(expected: unknown): void
    toMatch(expected: RegExp): void
    toBeLessThan(expected: number): void
    toBeLessThanOrEqual(expected: number): void
    toBeGreaterThan(expected: number): void
    toBeUndefined(): void
    toBeDefined(): void
    toBeNull(): void
    toBeTruthy(): void
    toBeFalsy(): void
    toHaveLength(expected: number): void
    toThrow(expected?: unknown): void
  }
  export function test(name: string, body: () => unknown, timeout?: number): void
  export function expect(value: unknown): Matchers & { readonly not: Matchers }
}
