import test from 'node:test'
import assert from 'node:assert/strict'
import { buildSync } from 'esbuild'
import { createRequire } from 'node:module'
import { mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

function load(entry) {
  const outfile = join(mkdtempSync(join(tmpdir(), 'modly-video-preflight-')), 'module.cjs')
  const result = buildSync({ entryPoints: [resolve(entry)], bundle: true, platform: 'node', format: 'cjs', write: false })
  writeFileSync(outfile, result.outputFiles[0].text, 'utf8')
  return createRequire(import.meta.url)(outfile)
}

const { validateWorkflowPreflight } = load('src/areas/workflows/preflight.ts')
const { hasUnsupportedVideoShape, hasUnsupportedSceneShape } = load('src/areas/workflows/sceneShape.ts')

function ext(overrides = {}) {
  return {
    id: 'pack/node', extensionId: 'pack', extensionName: 'Pack', extensionAuthor: 'tester', nodeId: 'node',
    name: 'Video Node', description: '', input: 'video', output: 'video', params: [], builtin: false, type: 'process',
    ...overrides,
  }
}
const wf = (nodes, edges = []) => ({ id: 'wf', name: 'wf', description: '', nodes, edges, createdAt: '', updatedAt: '' })
const node = (id, type, data = {}) => ({ id, type, position: { x: 0, y: 0 }, data })
const loadVideo = (filePath = '/workspace/Inputs/clip.mp4') => node('video', 'videoNode', { params: filePath === null ? {} : { filePath } })
const step = (extensionId = 'pack/node') => node('step', 'extensionNode', { extensionId })
const edge = (id, source, target) => ({ id, source, target })

test('Load Video → video extension → Preview Video is valid for process and model nodes', () => {
  for (const type of ['process', 'model']) {
    const workflow = wf(
      [loadVideo(), step(), node('preview', 'videoPreviewNode')],
      [edge('a', 'video', 'step'), edge('b', 'step', 'preview')],
    )
    assert.deepEqual(validateWorkflowPreflight(workflow, [ext({ type })]), [], type)
  }
})

test('Load Video without a file is flagged', () => {
  for (const filePath of [null, '', '   ']) {
    const issues = validateWorkflowPreflight(wf([loadVideo(filePath)]), [])
    assert.deepEqual(issues.map((issue) => issue.key), ['video:video-missing'])
    assert.match(issues[0].message, /needs a video file/)
  }
})

test('a video cannot feed an image input, and an image cannot feed a video input', () => {
  const imageStep = ext({ input: 'image', output: 'mesh', name: 'Image To Mesh' })
  const issues = validateWorkflowPreflight(wf([loadVideo(), step()], [edge('e1', 'video', 'step')]), [imageStep])
  assert.ok(issues.some((issue) => issue.key === 'step:missing:image'))
  assert.ok(issues.some((issue) => issue.key === 'step:type:e1' && /outputs video/.test(issue.message)))

  const fromImage = validateWorkflowPreflight(
    wf([node('img', 'imageNode'), step()], [edge('e2', 'img', 'step')]), [ext()],
  )
  assert.ok(fromImage.some((issue) => issue.key === 'step:missing:video'))
  assert.ok(fromImage.some((issue) => issue.key === 'step:type:e2' && /outputs image/.test(issue.message)))
})

test('Preview Video accepts only video', () => {
  const issues = validateWorkflowPreflight(
    wf([node('img', 'imageNode'), node('preview', 'videoPreviewNode')], [edge('e', 'img', 'preview')]), [],
  )
  assert.deepEqual(issues.map((issue) => issue.key), ['preview:type:e'])
  assert.match(issues[0].message, /Preview Video expects video, but .* outputs image/)
})

test('For Each in video mode outputs video, and image by default', () => {
  const forEach = (mode) => node('each', 'forEachNode', { params: mode ? { mode, dir: '/workspace/Videos' } : { dir: '/workspace/Images' } })
  const edges = [edge('e', 'each', 'step')]
  const typeIssues = (mode) => validateWorkflowPreflight(wf([forEach(mode), step()], edges), [ext()])
    .filter((issue) => issue.key === 'step:type:e')
  assert.deepEqual(typeIssues('video'), [])
  assert.match(typeIssues(undefined)[0].message, /outputs image/)
  assert.match(typeIssues('mesh')[0].message, /outputs mesh/)
})

test('a model node must take video as its single input; a process node may mix it', () => {
  assert.equal(hasUnsupportedVideoShape(ext({ type: 'model' })), false)
  assert.equal(hasUnsupportedVideoShape(ext({ type: 'model', inputs: ['video', 'text'] })), true)
  assert.equal(hasUnsupportedVideoShape(ext({ type: 'model', inputs: ['video'] })), true)
  assert.equal(hasUnsupportedVideoShape(ext({ type: 'model', input: 'image', inputs: ['image', 'video'] })), true)
  assert.equal(hasUnsupportedVideoShape(ext({ type: 'process', inputs: ['video', 'text'] })), false)
  assert.equal(hasUnsupportedVideoShape(ext({ type: 'model', input: 'image', output: 'video' })), false)
  // The shared gate the run store and preflight use covers video too.
  assert.equal(hasUnsupportedSceneShape(ext({ type: 'model', inputs: ['video', 'text'] })), true)
  assert.equal(hasUnsupportedSceneShape(ext({ type: 'process', inputs: ['video', 'text'] })), false)

  const mixedModel = ext({ type: 'model', inputs: ['video', 'text'] })
  const issues = validateWorkflowPreflight(wf([loadVideo(), step()], [edge('e', 'video', 'step')]), [mixedModel])
  assert.ok(issues.some((issue) => issue.key === 'step:unsupported-scene-shape' && /scene or video/.test(issue.message)))
})
