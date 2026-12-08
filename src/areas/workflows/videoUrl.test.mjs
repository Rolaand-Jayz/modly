import test from 'node:test'
import assert from 'node:assert/strict'
import { buildSync } from 'esbuild'
import { createRequire } from 'node:module'
import { mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const outfile = join(mkdtempSync(join(tmpdir(), 'modly-video-url-')), 'videoUrl.cjs')
writeFileSync(outfile, buildSync({
  entryPoints: [resolve('src/areas/workflows/videoUrl.ts')], bundle: true, platform: 'node', format: 'cjs', write: false,
}).outputFiles[0].text, 'utf8')
const { VIDEO_EXTENSIONS, workspaceRelativePath, workspaceVideoUrl, describeVideo, resultVideoOf } = createRequire(import.meta.url)(outfile)

const API = 'http://127.0.0.1:8765'

test('the extension list matches what the backend accepts', () => {
  assert.deepEqual([...VIDEO_EXTENSIONS], ['mp4', 'mov', 'webm', 'mkv', 'm4v'])
})

test('workspaceRelativePath only answers for files inside the workspace', () => {
  assert.equal(workspaceRelativePath('/ws/Videos/a.mp4', '/ws'), 'Videos/a.mp4')
  assert.equal(workspaceRelativePath('/ws/Videos/a.mp4', '/ws/'), 'Videos/a.mp4')
  assert.equal(workspaceRelativePath('C:\\ws\\Videos\\a.mp4', 'C:\\ws'), 'Videos/a.mp4')
  // A sibling folder that merely starts with the same letters is outside.
  assert.equal(workspaceRelativePath('/ws-other/a.mp4', '/ws'), undefined)
  assert.equal(workspaceRelativePath('/elsewhere/a.mp4', '/ws'), undefined)
  assert.equal(workspaceRelativePath('/ws/../etc/passwd', '/ws'), undefined)
  assert.equal(workspaceRelativePath('/ws/Videos//a.mp4', '/ws'), undefined)
  assert.equal(workspaceRelativePath('/ws', '/ws'), undefined)
  assert.equal(workspaceRelativePath('/ws/Videos/a.mp4', ''), undefined)
})

test('workspaceVideoUrl streams from the API and escapes each path part', () => {
  assert.equal(workspaceVideoUrl('/ws/Videos/a.mp4', '/ws', API), `${API}/workspace/Videos/a.mp4`)
  assert.equal(workspaceVideoUrl('/workspace/Videos/a.mp4', '', `${API}/`), `${API}/workspace/Videos/a.mp4`)
  assert.equal(
    workspaceVideoUrl('/ws/My Clips/take #1?.mp4', '/ws', API),
    `${API}/workspace/My%20Clips/take%20%231%3F.mp4`,
  )
})

test('workspaceVideoUrl is undefined when the file cannot be served', () => {
  assert.equal(workspaceVideoUrl(undefined, '/ws', API), undefined)
  assert.equal(workspaceVideoUrl('/ws/Videos/a.mp4', '/ws', ''), undefined)
  assert.equal(workspaceVideoUrl('/elsewhere/a.mp4', '/ws', API), undefined)
  assert.equal(workspaceVideoUrl('/workspace/', '/ws', API), undefined)
})

test('describeVideo formats size and length, skipping what is unknown', () => {
  assert.equal(describeVideo(1920, 1080, 12.44), '1920×1080 · 12.4 s')
  assert.equal(describeVideo(1920, 1080, 125), '1920×1080 · 2 min 5 s')
  assert.equal(describeVideo(0, 0, 3), '3.0 s')
  assert.equal(describeVideo(640, 480, Number.NaN), '640×480')
  assert.equal(describeVideo(640, 480, Infinity), '640×480')
  assert.equal(describeVideo(0, 0, 0), '')
})

test('resultVideoOf picks what feeds Preview Video, else the last video a step made', () => {
  const nodes = [
    { id: 'src', type: 'videoNode' }, { id: 'a', type: 'extensionNode' },
    { id: 'b', type: 'extensionNode' }, { id: 'preview', type: 'videoPreviewNode' },
  ]
  const outputs = { src: '/workspace/Inputs/in.mp4', a: '/workspace/Videos/a.mp4', b: '/workspace/Videos/b.mp4' }
  // Preview is wired to the first step, so that is what the user asked to see.
  assert.equal(resultVideoOf(nodes, [{ source: 'src', target: 'a' }, { source: 'a', target: 'b' }, { source: 'a', target: 'preview' }], outputs), '/workspace/Videos/a.mp4')
  // No preview: the last step's video.
  assert.equal(resultVideoOf(nodes.slice(0, 3), [{ source: 'src', target: 'a' }, { source: 'a', target: 'b' }], outputs), '/workspace/Videos/b.mp4')
  // A preview wired straight to the input is not a result.
  assert.equal(resultVideoOf(nodes, [{ source: 'src', target: 'preview' }], { src: outputs.src }), undefined)
  // For Each emits inputs too; only the step's output counts.
  assert.equal(resultVideoOf([{ id: 'each', type: 'forEachNode' }, { id: 'a', type: 'extensionNode' }], [], { each: '/workspace/Clips/x.mp4', a: outputs.a }), outputs.a)
  assert.equal(resultVideoOf(nodes, [], {}), undefined)
})
