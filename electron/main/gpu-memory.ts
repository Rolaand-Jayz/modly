/**
 * VRAM sampling for the status-bar indicator.
 *
 * NVIDIA is read with nvidia-smi on every platform it exists on; AMD is read on
 * Linux from the amdgpu sysfs files (no process is spawned for AMD).
 *
 * The renderer polls this every couple of seconds, so the sampler:
 *   - never runs two nvidia-smi processes at once (concurrent calls share one),
 *   - kills a stalled nvidia-smi after a timeout (the driver can hang while a
 *     model is generating) and reports null for that sample,
 *   - stops spawning for the rest of the session once nvidia-smi turns out not
 *     to exist, and keeps reading AMD sysfs on Linux in that case,
 *   - reports the NVIDIA GPU unless an AMD GPU has strictly more memory, and
 *   - returns null on macOS without spawning or reading anything.
 */

import { spawn } from 'child_process'
import { readdirSync, readFileSync } from 'fs'

export interface NvidiaGpu {
  index:    number
  name:     string
  totalMiB: number
  usedMiB:  number
}

/** Bytes. Mirrors the `system:gpuMemory` IPC contract. */
export interface GpuMemory {
  total:     number
  used:      number
  available: number
  name:      string
}

const MIB = 1024 * 1024

/** AMD's PCI vendor id, as written to `<card>/device/vendor`. */
const AMD_VENDOR_ID = '0x1002'

export const AMD_SYSFS_ROOT = '/sys/class/drm'

export const NVIDIA_SMI_ARGS = [
  '--query-gpu=index,name,memory.total,memory.used',
  '--format=csv,noheader,nounits',
]

// ─── Pure helpers ─────────────────────────────────────────────────────────────

/**
 * Parses `nvidia-smi --query-gpu=index,name,memory.total,memory.used
 * --format=csv,noheader,nounits`, e.g. "0, NVIDIA GeForce RTX 4090, 24564, 1234".
 * The name sits between the index and the two numbers, so a name that itself
 * contains commas is rebuilt from the middle fields. Lines that do not parse
 * (blank, "[N/A]", error text) are skipped.
 */
export function parseNvidiaSmiGpus(stdout: string): NvidiaGpu[] {
  const gpus: NvidiaGpu[] = []
  for (const raw of stdout.split(/\r?\n/)) {
    const parts = raw.split(',').map((s) => s.trim())
    if (parts.length < 4) continue
    const index    = Number(parts[0])
    const totalMiB = Number(parts[parts.length - 2])
    const usedMiB  = Number(parts[parts.length - 1])
    const name     = parts.slice(1, -2).join(', ').replace(/\s+/g, ' ').trim()
    if (parts[0] === '' || !Number.isInteger(index)) continue
    if (!Number.isFinite(totalMiB) || !Number.isFinite(usedMiB)) continue
    if (totalMiB <= 0 || usedMiB < 0) continue
    gpus.push({ index, name, totalMiB, usedMiB })
  }
  return gpus
}

/** The GPU with the most memory (where heavy models end up); first one wins ties. */
export function pickGpu(gpus: NvidiaGpu[]): NvidiaGpu | null {
  let best: NvidiaGpu | null = null
  for (const gpu of gpus) {
    if (!best || gpu.totalMiB > best.totalMiB) best = gpu
  }
  return best
}

export function toGpuMemory(gpu: NvidiaGpu): GpuMemory {
  const total = gpu.totalMiB * MIB
  const used  = Math.min(gpu.usedMiB * MIB, total)
  return { total, used, available: total - used, name: gpu.name || `GPU ${gpu.index}` }
}

/** One AMD GPU as described by the amdgpu sysfs files. Memory values in bytes. */
export interface AmdGpu {
  index:      number
  name:       string
  totalBytes: number
  usedBytes:  number
}

/** The slice of Node's `fs` that `readAmdSysfsGpus` needs, so tests can fake it. */
export interface AmdSysfsFs {
  readdirSync(p: string): string[]
  readFileSync(p: string, enc: 'utf8'): string
}

const nodeSysfsFs: AmdSysfsFs = {
  readdirSync: (p) => readdirSync(p),
  readFileSync: (p, encoding) => readFileSync(p, encoding),
}

/** A decimal byte count from sysfs, or null when the text is not one. */
function parseSysfsBytes(text: string | null): number | null {
  if (text === null || !/^\d+$/.test(text)) return null
  const value = Number(text)
  return Number.isSafeInteger(value) ? value : null
}

/**
 * Lists the AMD GPUs under `/sys/class/drm` (`<root>/card<N>/device/...`).
 * Connectors such as `card0-DP-4`, non-AMD cards, and cards whose vendor,
 * memory total or memory used cannot be read as expected are skipped, so the
 * result is simply shorter. Never throws. Returned sorted by card index.
 */
export function readAmdSysfsGpus(root: string = AMD_SYSFS_ROOT, fs: AmdSysfsFs = nodeSysfsFs): AmdGpu[] {
  const gpus: AmdGpu[] = []

  let entries: string[]
  try {
    entries = fs.readdirSync(root)
  } catch {
    return []
  }

  for (const entry of entries) {
    const match = /^card(\d+)$/.exec(entry)
    if (!match) continue

    const device = `${root}/${entry}/device`
    const read = (file: string): string | null => {
      try {
        return fs.readFileSync(`${device}/${file}`, 'utf8').trim()
      } catch {
        return null
      }
    }

    if (read('vendor') !== AMD_VENDOR_ID) continue

    const totalBytes = parseSysfsBytes(read('mem_info_vram_total'))
    const usedBytes  = parseSysfsBytes(read('mem_info_vram_used'))
    if (totalBytes === null || totalBytes <= 0) continue
    if (usedBytes === null || usedBytes < 0) continue

    const productName = read('product_name')
    const deviceId    = (read('device') ?? '').replace(/^0x/i, '').trim()
    const name = productName
      || (deviceId ? `AMD Radeon (${deviceId})` : 'AMD Radeon')

    gpus.push({ index: Number(match[1]), name, totalBytes, usedBytes })
  }

  return gpus.sort((a, b) => a.index - b.index)
}

/** The GPU with the most memory (where heavy models end up); first one wins ties. */
export function pickAmdGpu(gpus: AmdGpu[]): AmdGpu | null {
  let best: AmdGpu | null = null
  for (const gpu of gpus) {
    if (!best || gpu.totalBytes > best.totalBytes) best = gpu
  }
  return best
}

export function amdToGpuMemory(gpu: AmdGpu): GpuMemory {
  const used = Math.min(gpu.usedBytes, gpu.totalBytes)
  return { total: gpu.totalBytes, used, available: gpu.totalBytes - used, name: gpu.name }
}

// ─── Sampler ──────────────────────────────────────────────────────────────────

/**
 * Outcome of one nvidia-smi run. `missing` means the binary is not there and
 * never will be this session; `failed` covers timeouts and non-zero exits,
 * which may clear up on the next sample.
 */
export type NvidiaSmiResult =
  | { kind: 'ok'; stdout: string }
  | { kind: 'missing' }
  | { kind: 'failed' }

export type NvidiaSmiRunner = (args: string[], timeoutMs: number) => Promise<NvidiaSmiResult>

export const runNvidiaSmi: NvidiaSmiRunner = (args, timeoutMs) =>
  new Promise((resolve) => {
    let settled = false
    const finish = (result: NvidiaSmiResult): void => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(result)
    }

    const proc = spawn('nvidia-smi', args, {
      stdio:       ['ignore', 'pipe', 'ignore'],
      windowsHide: true,
    })
    const timer = setTimeout(() => {
      proc.kill()
      finish({ kind: 'failed' })
    }, timeoutMs)

    let out = ''
    proc.stdout?.on('data', (d: Buffer) => { out += d.toString() })
    proc.on('close', (code) => finish(code === 0 ? { kind: 'ok', stdout: out } : { kind: 'failed' }))
    proc.on('error', (err: NodeJS.ErrnoException) =>
      finish(err.code === 'ENOENT' ? { kind: 'missing' } : { kind: 'failed' }))
  })

export interface GpuMemorySamplerOptions {
  run?:       NvidiaSmiRunner
  /** Reads the AMD GPUs; only called on Linux. Defaults to the amdgpu sysfs reader. */
  readAmd?:   () => AmdGpu[]
  platform?:  NodeJS.Platform
  timeoutMs?: number
}

export function createGpuMemorySampler(options: GpuMemorySamplerOptions = {}): () => Promise<GpuMemory | null> {
  const run       = options.run ?? runNvidiaSmi
  const readAmd   = options.readAmd ?? readAmdSysfsGpus
  const platform  = options.platform ?? process.platform
  const timeoutMs = options.timeoutMs ?? 3000
  const isLinux   = platform === 'linux'

  let unavailable  = platform === 'darwin'
  let nvidiaMissing = false
  let inFlight: Promise<GpuMemory | null> | null = null

  /** Null `memory` when there is no usable AMD card; `noCards` is false when the reader threw. */
  const sampleAmd = (): { memory: GpuMemory | null; noCards: boolean } => {
    try {
      const gpu = pickAmdGpu(readAmd())
      return { memory: gpu ? amdToGpuMemory(gpu) : null, noCards: gpu === null }
    } catch {
      return { memory: null, noCards: false }
    }
  }

  const sampleNvidia = async (): Promise<GpuMemory | null> => {
    if (nvidiaMissing) return null
    try {
      const result = await run(NVIDIA_SMI_ARGS, timeoutMs)
      if (result.kind === 'missing') nvidiaMissing = true
      if (result.kind !== 'ok') return null
      const gpu = pickGpu(parseNvidiaSmiGpus(result.stdout))
      return gpu ? toGpuMemory(gpu) : null
    } catch {
      return null
    }
  }

  const sampleOnce = async (): Promise<GpuMemory | null> => {
    const amd = isLinux ? sampleAmd() : null
    const nvidia = await sampleNvidia()
    const amdMemory = amd?.memory ?? null

    // nvidia-smi is gone and there is no AMD card to read instead (a reader that
    // threw does not count): stop trying for the rest of the session.
    if (nvidiaMissing && !amdMemory && amd?.noCards !== false) unavailable = true

    if (nvidia && amdMemory) return amdMemory.total > nvidia.total ? amdMemory : nvidia
    return nvidia ?? amdMemory
  }

  return () => {
    if (unavailable) return Promise.resolve(null)
    if (!inFlight) {
      inFlight = sampleOnce().finally(() => { inFlight = null })
    }
    return inFlight
  }
}

/** Session-wide sampler used by the `system:gpuMemory` IPC handler. */
export const sampleGpuMemory = createGpuMemorySampler()
