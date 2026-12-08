import assert from 'node:assert/strict'
import test from 'node:test'
import type { AmdSysfsFs } from './gpu-memory'

async function load() {
  return import(new URL('./gpu-memory.ts', import.meta.url).href)
}

const MIB = 1024 * 1024

test('parses a single GPU and converts MiB to bytes', async () => {
  const { parseNvidiaSmiGpus, pickGpu, toGpuMemory } = await load()
  const gpus = parseNvidiaSmiGpus('0, NVIDIA GeForce RTX 4090, 24564, 1234\n')
  assert.deepEqual(gpus, [{ index: 0, name: 'NVIDIA GeForce RTX 4090', totalMiB: 24564, usedMiB: 1234 }])
  assert.deepEqual(toGpuMemory(pickGpu(gpus)), {
    total:     24564 * MIB,
    used:      1234 * MIB,
    available: (24564 - 1234) * MIB,
    name:      'NVIDIA GeForce RTX 4090',
  })
})

test('picks the GPU with the most memory on a multi-GPU machine', async () => {
  const { parseNvidiaSmiGpus, pickGpu } = await load()
  const stdout = [
    '0, NVIDIA GeForce GTX 1650, 4096, 300',
    '1, NVIDIA GeForce RTX 3090, 24576, 9000',
    '2, NVIDIA GeForce RTX 3060, 12288, 100',
  ].join('\r\n')
  const gpus = parseNvidiaSmiGpus(stdout)
  assert.equal(gpus.length, 3)
  assert.equal(pickGpu(gpus).index, 1)
  assert.equal(pickGpu(gpus).name, 'NVIDIA GeForce RTX 3090')
})

test('keeps the first GPU on a tie', async () => {
  const { parseNvidiaSmiGpus, pickGpu } = await load()
  const gpus = parseNvidiaSmiGpus('0, A, 8192, 1\n1, B, 8192, 2\n')
  assert.equal(pickGpu(gpus).index, 0)
})

test('rebuilds names containing commas and collapses extra spaces', async () => {
  const { parseNvidiaSmiGpus } = await load()
  const [gpu] = parseNvidiaSmiGpus('  3 ,  Quadro  RTX,   8000 Rev,B  , 49152 , 0  ')
  assert.deepEqual(gpu, { index: 3, name: 'Quadro RTX, 8000 Rev, B', totalMiB: 49152, usedMiB: 0 })
})

test('skips lines with [N/A] or garbage and keeps the valid ones', async () => {
  const { parseNvidiaSmiGpus, pickGpu } = await load()
  const gpus = parseNvidiaSmiGpus('0, Tesla, [N/A], [N/A]\nnot a gpu\n1, RTX 4070, 12282, 512\n')
  assert.equal(gpus.length, 1)
  assert.equal(pickGpu(gpus).name, 'RTX 4070')
})

test('empty or error output yields no GPU', async () => {
  const { parseNvidiaSmiGpus, pickGpu } = await load()
  for (const stdout of ['', '\n\n', 'NVIDIA-SMI has failed because it couldn\'t communicate with the NVIDIA driver.', ', , ,', '0, X, 0, 0']) {
    assert.equal(pickGpu(parseNvidiaSmiGpus(stdout)), null, JSON.stringify(stdout))
  }
})

test('sampler returns the parsed GPU and passes the timeout', async () => {
  const { createGpuMemorySampler, NVIDIA_SMI_ARGS } = await load()
  const calls: Array<{ args: string[]; timeoutMs: number }> = []
  const sample = createGpuMemorySampler({
    platform: 'win32',
    timeoutMs: 3000,
    run: async (args: string[], timeoutMs: number) => {
      calls.push({ args, timeoutMs })
      return { kind: 'ok', stdout: '0, RTX, 8192, 2048\n' }
    },
  })
  const mem = await sample()
  assert.deepEqual(mem, { total: 8192 * MIB, used: 2048 * MIB, available: 6144 * MIB, name: 'RTX' })
  assert.deepEqual(calls, [{ args: NVIDIA_SMI_ARGS, timeoutMs: 3000 }])
})

test('sampler remembers a missing nvidia-smi and stops spawning', async () => {
  const { createGpuMemorySampler } = await load()
  let runs = 0
  const sample = createGpuMemorySampler({
    platform: 'linux',
    readAmd: () => [],
    run: async () => { runs++; return { kind: 'missing' } },
  })
  assert.equal(await sample(), null)
  assert.equal(await sample(), null)
  assert.equal(await sample(), null)
  assert.equal(runs, 1)
})

test('sampler retries after a transient failure (timeout / non-zero exit)', async () => {
  const { createGpuMemorySampler } = await load()
  const results = [{ kind: 'failed' }, { kind: 'ok', stdout: '0, RTX, 4096, 0' }]
  let runs = 0
  const sample = createGpuMemorySampler({
    platform: 'linux',
    readAmd: () => [],
    run: async () => results[runs++],
  })
  assert.equal(await sample(), null)
  assert.equal((await sample())?.name, 'RTX')
  assert.equal(runs, 2)
})

test('sampler shares one in-flight run between concurrent calls', async () => {
  const { createGpuMemorySampler } = await load()
  let runs = 0
  let release: (value: unknown) => void = () => {}
  const sample = createGpuMemorySampler({
    platform: 'win32',
    run: () => {
      runs++
      return new Promise((resolve) => { release = resolve })
    },
  })
  const a = sample()
  const b = sample()
  assert.equal(a, b)
  release({ kind: 'ok', stdout: '0, RTX, 4096, 1024' })
  const [ra, rb] = await Promise.all([a, b])
  assert.equal(runs, 1)
  assert.deepEqual(ra, rb)

  // Once settled, the next call starts a fresh run.
  const c = sample()
  release({ kind: 'failed' })
  assert.equal(await c, null)
  assert.equal(runs, 2)
})

test('sampler never spawns on macOS', async () => {
  const { createGpuMemorySampler } = await load()
  let runs = 0
  const sample = createGpuMemorySampler({
    platform: 'darwin',
    run: async () => { runs++; return { kind: 'ok', stdout: '0, X, 1024, 0' } },
  })
  assert.equal(await sample(), null)
  assert.equal(runs, 0)
})

test('sampler swallows a throwing runner', async () => {
  const { createGpuMemorySampler } = await load()
  const sample = createGpuMemorySampler({
    platform: 'linux',
    readAmd: () => [],
    run: async () => { throw new Error('boom') },
  })
  assert.equal(await sample(), null)
})

// ─── AMD (amdgpu sysfs) ───────────────────────────────────────────────────────

const GiB = 1024 * MIB

/** A sysfs tree as a map of absolute path -> file content, plus the fs slice the reader takes. */
function fakeSysfs(files: Record<string, string>): AmdSysfsFs {
  return {
    readdirSync: (dir) => {
      const prefix = `${dir}/`
      const names = Object.keys(files).filter((p) => p.startsWith(prefix)).map((p) => p.slice(prefix.length).split('/')[0])
      if (names.length === 0) throw new Error(`ENOENT: no such file or directory, scandir '${dir}'`)
      return names.filter((name, i) => names.indexOf(name) === i)
    },
    readFileSync: (path, _encoding) => {
      if (!(path in files)) throw new Error(`ENOENT: no such file or directory, open '${path}'`)
      return files[path]
    },
  }
}

const DRM = '/sys/class/drm'

test('readAmdSysfsGpus keeps valid AMD cards only and names them', async () => {
  const { readAmdSysfsGpus } = await load()
  const files: Record<string, string> = {
    // AMD card without a product_name: named after the PCI device id.
    [`${DRM}/card1/device/vendor`]: '0x1002\n',
    [`${DRM}/card1/device/device`]: '0x744c\n',
    [`${DRM}/card1/device/mem_info_vram_total`]: '17163091968\n',
    [`${DRM}/card1/device/mem_info_vram_used`]: '6700568576\n',
    // Connector of card1, not a GPU.
    [`${DRM}/card1-DP-1/status`]: 'connected\n',
    [`${DRM}/renderD129/status`]:                 'connected\n',
    // AMD card with a product_name.
    [`${DRM}/card0/device/vendor`]: '0x1002\n',
    [`${DRM}/card0/device/device`]: '0x744c\n',
    [`${DRM}/card0/device/product_name`]: 'AMD Radeon RX 7900 XTX\n',
    [`${DRM}/card0/device/mem_info_vram_total`]: String(24 * GiB),
    [`${DRM}/card0/device/mem_info_vram_used`]: String(1234 * MIB),
    [`${DRM}/card0-eDP-1/status`]: 'connected\n',
    // NVIDIA card.
    [`${DRM}/card2/device/vendor`]: '0x10de\n',
    [`${DRM}/card2/device/mem_info_vram_total`]: String(24 * GiB),
    [`${DRM}/card2/device/mem_info_vram_used`]: '0\n',
    // AMD card whose total cannot be read.
    [`${DRM}/card3/device/vendor`]: '0x1002\n',
    [`${DRM}/card3/device/device`]: '0x15bf\n',
    [`${DRM}/card3/device/mem_info_vram_used`]: '0\n',
    // AMD cards with a zero total and with a negative used value.
    [`${DRM}/card4/device/vendor`]: '0x1002\n',
    [`${DRM}/card4/device/mem_info_vram_total`]: '0\n',
    [`${DRM}/card4/device/mem_info_vram_used`]: '0\n',
    [`${DRM}/card5/device/vendor`]: '0x1002\n',
    [`${DRM}/card5/device/mem_info_vram_total`]: '512\n',
    [`${DRM}/card5/device/mem_info_vram_used`]: '-1\n',
  }
  assert.deepEqual(readAmdSysfsGpus(DRM, fakeSysfs(files)), [
    { index: 0, name: 'AMD Radeon RX 7900 XTX', totalBytes: 24 * GiB, usedBytes: 1234 * MIB },
    { index: 1, name: 'AMD Radeon (744c)', totalBytes: 17163091968, usedBytes: 6700568576 },
  ])
})

test('readAmdSysfsGpus names a card AMD Radeon when the device id is unreadable', async () => {
  const { readAmdSysfsGpus } = await load()
  const files: Record<string, string> = {
    [`${DRM}/card0/device/vendor`]: '0x1002\n',
    [`${DRM}/card0/device/product_name`]: '   \n',
    [`${DRM}/card0/device/mem_info_vram_total`]: '536870912\n',
    [`${DRM}/card0/device/mem_info_vram_used`]: '20955136\n',
  }
  assert.deepEqual(readAmdSysfsGpus(DRM, fakeSysfs(files)), [
    { index: 0, name: 'AMD Radeon', totalBytes: 536870912, usedBytes: 20955136 },
  ])
})

test('readAmdSysfsGpus returns [] when the root directory is missing', async () => {
  const { readAmdSysfsGpus } = await load()
  assert.deepEqual(readAmdSysfsGpus('/sys/class/nope', fakeSysfs({})), [])
})

test('pickAmdGpu takes the most VRAM, first on a tie, and amdToGpuMemory clamps used', async () => {
  const { pickAmdGpu, amdToGpuMemory } = await load()
  const integrated = { index: 0, name: 'AMD Radeon (164e)', totalBytes: 512 * MIB, usedBytes: 10 }
  const discrete   = { index: 1, name: 'AMD Radeon (744c)', totalBytes: 16 * GiB, usedBytes: 16 * GiB + 5 }
  const same       = { index: 2, name: 'AMD Radeon (other)', totalBytes: 16 * GiB, usedBytes: 0 }
  assert.deepEqual(pickAmdGpu([integrated, discrete, same]), discrete)
  assert.deepEqual(pickAmdGpu([same, discrete]), same)
  assert.equal(pickAmdGpu([]), null)
  assert.deepEqual(amdToGpuMemory(discrete), { total: 16 * GiB, used: 16 * GiB, available: 0, name: 'AMD Radeon (744c)' })
})

test('sampler reports AMD on linux with nvidia-smi missing, and spawns nvidia-smi only once', async () => {
  const { createGpuMemorySampler } = await load()
  let runs = 0
  let amdReads = 0
  const discrete = { index: 1, name: 'AMD Radeon (744c)', totalBytes: 16 * GiB, usedBytes: 6 * GiB }
  const sample = createGpuMemorySampler({
    platform: 'linux',
    run: async () => { runs++; return { kind: 'missing' } },
    readAmd: () => { amdReads++; return [{ index: 0, name: 'AMD Radeon (164e)', totalBytes: 512 * MIB, usedBytes: 0 }, discrete] },
  })
  for (let i = 0; i < 3; i++) {
    assert.deepEqual(await sample(), { total: 16 * GiB, used: 6 * GiB, available: 10 * GiB, name: 'AMD Radeon (744c)' })
  }
  assert.equal(runs, 1)
  assert.equal(amdReads, 3)
})

test('sampler gives up on linux with nvidia-smi missing and no AMD cards', async () => {
  const { createGpuMemorySampler } = await load()
  let runs = 0
  let amdReads = 0
  const sample = createGpuMemorySampler({
    platform: 'linux',
    run: async () => { runs++; return { kind: 'missing' } },
    readAmd: () => { amdReads++; return [] },
  })
  assert.equal(await sample(), null)
  assert.equal(await sample(), null)
  assert.equal(await sample(), null)
  assert.equal(runs, 1)
  assert.equal(amdReads, 1)
})

test('sampler keeps reading AMD after a throwing readAmd even with nvidia-smi missing', async () => {
  const { createGpuMemorySampler } = await load()
  let amdReads = 0
  const discrete = { index: 1, name: 'AMD Radeon (744c)', totalBytes: 16 * GiB, usedBytes: 0 }
  const sample = createGpuMemorySampler({
    platform: 'linux',
    run: async () => ({ kind: 'missing' }),
    readAmd: () => { amdReads++; if (amdReads === 1) throw new Error('boom'); return [discrete] },
  })
  assert.equal(await sample(), null)
  assert.equal((await sample())?.name, 'AMD Radeon (744c)')
  assert.equal(amdReads, 2)
})

test('sampler prefers the GPU with more memory on linux, NVIDIA on a tie', async () => {
  const { createGpuMemorySampler } = await load()
  const nvidia = { kind: 'ok', stdout: '0, RTX 4090, 24564, 1234\n' }
  const amd16 = [{ index: 1, name: 'AMD Radeon (744c)', totalBytes: 16 * GiB, usedBytes: 0 }]
  const amd32 = [{ index: 1, name: 'AMD Radeon RX 7900 XTX', totalBytes: 32 * GiB, usedBytes: 0 }]

  const biggerNvidia = await createGpuMemorySampler({ platform: 'linux', run: async () => nvidia, readAmd: () => amd16 })()
  assert.equal(biggerNvidia?.name, 'RTX 4090')

  const biggerAmd = await createGpuMemorySampler({ platform: 'linux', run: async () => nvidia, readAmd: () => amd32 })()
  assert.deepEqual(biggerAmd, { total: 32 * GiB, used: 0, available: 32 * GiB, name: 'AMD Radeon RX 7900 XTX' })

  const tie = await createGpuMemorySampler({
    platform: 'linux',
    run: async () => ({ kind: 'ok', stdout: '0, RTX 4090, 24576, 0\n' }),
    readAmd: () => [{ index: 1, name: 'AMD Radeon RX 7900 XTX', totalBytes: 24 * GiB, usedBytes: 0 }],
  })()
  assert.equal(tie?.name, 'RTX 4090')
})

test('sampler never calls readAmd on win32', async () => {
  const { createGpuMemorySampler } = await load()
  let amdReads = 0
  const readAmd = (): never[] => { amdReads++; return [] }

  const withNvidia = createGpuMemorySampler({
    platform: 'win32',
    run: async () => ({ kind: 'ok', stdout: '0, RTX, 8192, 1024\n' }),
    readAmd,
  })
  assert.equal((await withNvidia())?.name, 'RTX')

  const withoutNvidia = createGpuMemorySampler({
    platform: 'win32',
    run: async () => ({ kind: 'missing' }),
    readAmd,
  })
  assert.equal(await withoutNvidia(), null)
  assert.equal(await withoutNvidia(), null)
  assert.equal(amdReads, 0)
})

test('sampler swallows a throwing readAmd and still returns the NVIDIA GPU', async () => {
  const { createGpuMemorySampler } = await load()
  const sample = createGpuMemorySampler({
    platform: 'linux',
    run: async () => ({ kind: 'ok', stdout: '0, RTX, 8192, 1024\n' }),
    readAmd: () => { throw new Error('boom') },
  })
  assert.deepEqual(await sample(), { total: 8192 * MIB, used: 1024 * MIB, available: 7168 * MIB, name: 'RTX' })
})

