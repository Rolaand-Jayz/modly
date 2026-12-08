import test from 'node:test'
import assert from 'node:assert/strict'
import { build } from 'esbuild'
import { createRequire } from 'node:module'
import { mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const dir = mkdtempSync(join(tmpdir(), 'modly-video-run-'))
const stub = (name, source) => { const path = join(dir, name); writeFileSync(path, source); return path }
const appStoreStub = stub('app.ts', `
export const appState: any = { apiUrl: 'http://modly.test', currentJob: null,
 setCurrentJob(value: any) { this.currentJob = value },
 updateCurrentJob(value: any) { this.currentJob = { ...(this.currentJob ?? {}), ...value } } }
export const useAppStore: any = (selector: any) => selector(appState)
useAppStore.getState = () => appState
`)
const axiosStub = stub('axios.ts', `const axios: any = { create: () => (globalThis as any).__videoClient, put: async () => ({ data: {} }) }; export default axios; export type AxiosInstance = any`)
const extStub = stub('ext.ts', `export const getWorkflowExtension = (id: string, all: any[]) => all.find((value) => value.id === id); export type WorkflowExtension = any`)
const notifyStub = stub('notify.ts', `export const showCompletionNotification = async () => {}; export const showRunErrorNotification = async () => {}`)
const aliases = new Map([
  ['axios', axiosStub], ['@shared/stores/appStore', appStoreStub],
  ['./mockExtensions', extStub], ['@shared/utils/notification', notifyStub],
])
const outfile = join(dir, 'store.cjs')
writeFileSync(outfile, (await build({
  entryPoints: [resolve('src/areas/workflows/workflowRunStore.ts')], bundle: true,
  platform: 'node', format: 'cjs', write: false,
  plugins: [{ name: 'aliases', setup(build) { build.onResolve({ filter: /.*/ }, (args) => aliases.has(args.path) ? { path: aliases.get(args.path) } : null) } }],
})).outputFiles[0].text)
const { useWorkflowRunStore } = createRequire(import.meta.url)(outfile)

const store = () => useWorkflowRunStore.getState()
const node = (id, type, data = {}) => ({ id, type, position: { x: 0, y: 0 }, data: { enabled: true, params: {}, ...data } })
const edge = (id, source, target) => ({ id, source, target })
const wf = (nodes, edges) => ({ id: 'wf', name: 'Video', description: '', createdAt: '', updatedAt: '', nodes, edges })
const loadVideo = (filePath) => node('source', 'videoNode', { params: { filePath } })
const videoModel = { id: 'pixal/video', name: 'Video Model', type: 'model', input: 'video', output: 'video', params: [] }
const videoProcess = { id: 'video-tools/stabilize', name: 'Stabilize', type: 'process', input: 'video', output: 'video', params: [] }

/** Fake Electron bridge + API client; records what the run asked of each. */
function setup({ workspaceDir = '/workspace', listFiles = async () => [], runProcess, outputUrl = '/workspace/Workflows/result/out.mp4' } = {}) {
  const calls = { posts: [], processes: [], listings: [], reads: [] }
  globalThis.window = { electron: {
    settings: { get: async () => ({ workspaceDir }) },
    fs: {
      deleteDirectory: async () => ({ success: true }),
      listFiles: async (folder, exts) => { calls.listings.push({ folder, exts }); return listFiles(folder, exts) },
      readFileBase64: async (path) => { calls.reads.push(path); throw new Error('a video must never be read as base64') },
    },
    extensions: {
      runProcess: async (extensionId, input, params) => {
        calls.processes.push({ extensionId, input, params })
        return runProcess ? runProcess(input) : { success: true, result: { filePath: `${workspaceDir}/Workflows/run/stable.mp4` } }
      },
    },
  } }
  globalThis.__videoClient = {
    post: async (url, body) => { calls.posts.push({ url, body }); return { data: { job_id: 'video-job' } } },
    get: async () => ({ data: { status: 'done', progress: 100, output_url: outputUrl } }),
  }
  return calls
}

test('a video model gets its input as a workspace-relative path, never as bytes', async () => {
  const calls = setup()
  const workflow = wf(
    [loadVideo('/workspace/Inputs/clip one.mp4'), node('model', 'extensionNode', { extensionId: 'pixal/video', params: { strength: 0.5 } }), node('preview', 'videoPreviewNode')],
    [edge('a', 'source', 'model'), edge('b', 'model', 'preview')],
  )
  await store().run(workflow, [videoModel])
  assert.equal(store().runState.status, 'done', store().runState.error)
  assert.equal(calls.posts.length, 1)
  assert.equal(calls.posts[0].url, '/generate/from-artifact')
  assert.deepEqual(calls.posts[0].body, {
    input_kind: 'video', input_path: 'Inputs/clip one.mp4',
    model_id: 'pixal/video', collection: 'Workflows', params: { strength: 0.5 },
    parent_run_id: store().liveRecord.id,
  })
  assert.deepEqual(calls.reads, [])
  // The result is reported by path (the 3D viewer only takes meshes) and offered to Preview Video.
  assert.equal(store().runState.outputPath, '/workspace/Workflows/result/out.mp4')
  assert.equal(store().runState.outputUrl, undefined)
  assert.equal(store().nodeVideoOutputs.model, '/workspace/Workflows/result/out.mp4')
  assert.equal(store().nodeVideoOutputs.source, '/workspace/Inputs/clip one.mp4')
})

test('an absolute path inside a differently named workspace folder is made relative', async () => {
  const calls = setup({ workspaceDir: '/home/me/Modly', outputUrl: '/workspace/Workflows/r/out.mp4' })
  const workflow = wf(
    [loadVideo('/home/me/Modly/Inputs/clip.mp4'), node('model', 'extensionNode', { extensionId: 'pixal/video' })],
    [edge('a', 'source', 'model')],
  )
  await store().run(workflow, [videoModel])
  assert.equal(store().runState.status, 'done', store().runState.error)
  assert.equal(calls.posts[0].body.input_path, 'Inputs/clip.mp4')
  assert.equal(store().runState.outputPath, '/home/me/Modly/Workflows/r/out.mp4')
  assert.equal(store().nodeVideoOutputs.model, '/workspace/Workflows/r/out.mp4')
})

test('a video model refuses a file outside the workspace, and a missing connection', async () => {
  const calls = setup({ workspaceDir: '/home/me/Modly' })
  await store().run(wf(
    [loadVideo('/elsewhere/clip.mp4'), node('model', 'extensionNode', { extensionId: 'pixal/video' })],
    [edge('a', 'source', 'model')],
  ), [videoModel])
  assert.equal(store().runState.status, 'error')
  assert.match(store().runState.error, /needs a video inside the workspace folder/)
  assert.deepEqual(calls.posts, [])

  await store().run(wf([node('model', 'extensionNode', { extensionId: 'pixal/video' })], []), [videoModel])
  assert.equal(store().runState.status, 'error')
  assert.match(store().runState.error, /needs an incoming video connection/)
  assert.deepEqual(calls.posts, [])
})

test('a process node receives the video as filePath and its result feeds Preview Video', async () => {
  const calls = setup()
  const workflow = wf(
    [loadVideo('/workspace/Inputs/shaky.mp4'), node('step', 'extensionNode', { extensionId: 'video-tools/stabilize', params: { smoothing: 12 } }), node('preview', 'videoPreviewNode')],
    [edge('a', 'source', 'step'), edge('b', 'step', 'preview')],
  )
  await store().run(workflow, [videoProcess])
  assert.equal(store().runState.status, 'done', store().runState.error)
  assert.equal(calls.processes.length, 1)
  assert.equal(calls.processes[0].extensionId, 'video-tools')
  assert.equal(calls.processes[0].input.filePath, '/workspace/Inputs/shaky.mp4')
  assert.equal(calls.processes[0].input.nodeId, 'stabilize')
  assert.deepEqual(calls.processes[0].params, { smoothing: 12 })
  assert.deepEqual(calls.posts, [])
  assert.equal(store().nodeVideoOutputs.step, '/workspace/Workflows/run/stable.mp4')
  assert.equal(store().runState.outputPath, '/workspace/Workflows/run/stable.mp4')
  assert.equal(store().runState.outputUrl, undefined)
})

test('a process node without a video connection fails with a clear message', async () => {
  const calls = setup()
  await store().run(wf([node('step', 'extensionNode', { extensionId: 'video-tools/stabilize' })], []), [videoProcess])
  assert.equal(store().runState.status, 'error')
  assert.match(store().runState.error, /Stabilize needs an incoming video connection/)
  assert.deepEqual(calls.processes, [])
})

test('For Each in video mode lists video files and runs the body once per file', async () => {
  const calls = setup({
    listFiles: async () => ['a.mp4', 'b.webm'],
    runProcess: (input) => ({ success: true, result: { filePath: input.filePath.replace('/Clips/', '/Workflows/run/') } }),
  })
  const workflow = wf(
    [node('each', 'forEachNode', { params: { mode: 'video', dir: '/workspace/Clips/' } }), node('step', 'extensionNode', { extensionId: 'video-tools/stabilize' })],
    [edge('a', 'each', 'step')],
  )
  await store().run(workflow, [videoProcess])
  assert.equal(store().runState.status, 'done', store().runState.error)
  assert.deepEqual(calls.listings, [{ folder: '/workspace/Clips/', exts: ['mp4', 'mov', 'webm', 'mkv', 'm4v'] }])
  assert.deepEqual(calls.processes.map((call) => call.input.filePath), ['/workspace/Clips/a.mp4', '/workspace/Clips/b.webm'])
  assert.deepEqual(calls.reads, [])
  assert.equal(store().nodeVideoOutputs.step, '/workspace/Workflows/run/b.webm')
})

test('For Each in video mode stops when the folder has no videos', async () => {
  const calls = setup({ listFiles: async () => [] })
  await store().run(wf(
    [node('each', 'forEachNode', { params: { mode: 'video', dir: '/workspace/Clips' } }), node('step', 'extensionNode', { extensionId: 'video-tools/stabilize' })],
    [edge('a', 'each', 'step')],
  ), [videoProcess])
  assert.equal(store().runState.status, 'error')
  assert.match(store().runState.error, /no matching files in \/workspace\/Clips/)
  assert.deepEqual(calls.processes, [])
})
