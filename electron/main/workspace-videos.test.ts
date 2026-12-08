import assert from 'node:assert/strict'
import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import test from 'node:test'

import {
  VIDEO_EXTENSIONS,
  WORKSPACE_VIDEO_INPUTS_DIR,
  importVideoIntoWorkspace,
  isInsideDirectory,
  isVideoFileName,
  sanitizeVideoBaseName,
} from './workspace-videos'

async function withDirs(run: (workspaceDir: string, outsideDir: string) => Promise<void>) {
  const root = await mkdtemp(path.join(tmpdir(), 'modly-videos-'))
  const workspaceDir = path.join(root, 'workspace')
  const outsideDir = path.join(root, 'outside')
  await mkdir(workspaceDir)
  await mkdir(outsideDir)
  try {
    await run(workspaceDir, outsideDir)
  } finally {
    await rm(root, { recursive: true, force: true })
  }
}

test('isVideoFileName accepts the supported containers in any case and nothing else', () => {
  for (const extension of VIDEO_EXTENSIONS) {
    assert.equal(isVideoFileName(`clip.${extension}`), true)
    assert.equal(isVideoFileName(`CLIP.${extension.toUpperCase()}`), true)
  }
  for (const name of ['clip.gif', 'clip.avi', 'clip.mp3', 'clip', 'mp4', 'clip.mp4.txt']) {
    assert.equal(isVideoFileName(name), false, name)
  }
})

test('sanitizeVideoBaseName keeps a short safe stem and never a path or device name', () => {
  assert.equal(sanitizeVideoBaseName('/home/me/My Clip (final).mp4'), 'My-Clip-final')
  assert.equal(sanitizeVideoBaseName('café déjà.mov'), 'cafe-deja')
  assert.equal(sanitizeVideoBaseName('../../etc/passwd.mp4'), 'passwd')
  assert.equal(sanitizeVideoBaseName('***.mp4'), 'video')
  assert.equal(sanitizeVideoBaseName('con.mp4'), 'video')
  assert.equal(sanitizeVideoBaseName(`${'a'.repeat(200)}.mp4`).length, 60)
})

test('isInsideDirectory is true only for paths strictly below the directory', () => {
  assert.equal(isInsideDirectory('/ws/Videos/a.mp4', '/ws'), true)
  assert.equal(isInsideDirectory('/ws', '/ws'), false)
  assert.equal(isInsideDirectory('/ws-other/a.mp4', '/ws'), false)
  assert.equal(isInsideDirectory('/elsewhere/a.mp4', '/ws'), false)
})

test('a video already in the workspace is used in place, without a copy', () => withDirs(async (workspaceDir) => {
  await mkdir(path.join(workspaceDir, 'Videos'))
  const source = path.join(workspaceDir, 'Videos', 'take.mp4')
  await writeFile(source, 'video-bytes')
  assert.equal(await importVideoIntoWorkspace(source, workspaceDir), source)
  assert.deepEqual(await readdir(workspaceDir), ['Videos'])
}))

test('a video from elsewhere is copied into Inputs and the original is left alone', () => withDirs(async (workspaceDir, outsideDir) => {
  const source = path.join(outsideDir, 'My Clip.MP4')
  await writeFile(source, 'video-bytes')
  const imported = await importVideoIntoWorkspace(source, workspaceDir)
  assert.equal(imported, path.join(workspaceDir, WORKSPACE_VIDEO_INPUTS_DIR, 'My-Clip.mp4'))
  assert.equal(await readFile(imported, 'utf8'), 'video-bytes')
  assert.equal(await readFile(source, 'utf8'), 'video-bytes')
}))

test('an existing file in Inputs is never overwritten', () => withDirs(async (workspaceDir, outsideDir) => {
  const source = path.join(outsideDir, 'clip.mp4')
  await writeFile(source, 'new')
  await mkdir(path.join(workspaceDir, WORKSPACE_VIDEO_INPUTS_DIR))
  const existing = path.join(workspaceDir, WORKSPACE_VIDEO_INPUTS_DIR, 'clip.mp4')
  await writeFile(existing, 'old')

  const suffixes = ['aaa', 'bbb']
  const first = await importVideoIntoWorkspace(source, workspaceDir, () => suffixes[0])
  assert.equal(path.basename(first), 'clip-aaa.mp4')
  // The first suffix is now taken too, so the next import moves on to another.
  let calls = 0
  const second = await importVideoIntoWorkspace(source, workspaceDir, () => suffixes[Math.min(calls++, 1)])
  assert.equal(path.basename(second), 'clip-bbb.mp4')
  assert.equal(await readFile(existing, 'utf8'), 'old')
  assert.equal(await readFile(first, 'utf8'), 'new')

  await assert.rejects(importVideoIntoWorkspace(source, workspaceDir, () => 'aaa'), /free file name/)
}))

test('non-video files, folders and missing files are refused', () => withDirs(async (workspaceDir, outsideDir) => {
  const text = path.join(outsideDir, 'notes.txt')
  await writeFile(text, 'hello')
  await assert.rejects(importVideoIntoWorkspace(text, workspaceDir), /Unsupported video type: use mp4, mov, webm, mkv, m4v/)
  const folder = path.join(outsideDir, 'folder.mp4')
  await mkdir(folder)
  await assert.rejects(importVideoIntoWorkspace(folder, workspaceDir), /not a file/)
  await assert.rejects(importVideoIntoWorkspace(path.join(outsideDir, 'missing.mp4'), workspaceDir), /ENOENT/)
  assert.deepEqual(await readdir(workspaceDir), [])
}))
