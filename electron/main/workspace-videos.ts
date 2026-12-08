import { randomBytes } from 'node:crypto'
import { copyFile, mkdir, realpath, stat } from 'node:fs/promises'
import { basename, extname, isAbsolute, join, relative } from 'node:path'

// Videos are passed between nodes as workspace paths: model nodes receive a
// workspace-relative path (never uploaded bytes) and previews are streamed from
// the API's /workspace/ route. A video picked from elsewhere on disk is
// therefore copied into <workspaceDir>/Inputs/ once, when it is picked. The
// original file is never modified.

export const WORKSPACE_VIDEO_INPUTS_DIR = 'Inputs'
export const VIDEO_EXTENSIONS = ['mp4', 'mov', 'webm', 'mkv', 'm4v'] as const

const WINDOWS_RESERVED_NAME = /^(con|prn|aux|nul|com[0-9]|lpt[0-9])$/i
const MAX_BASE_NAME_LENGTH = 60

export function isVideoFileName(name: string): boolean {
  const extension = extname(name).slice(1).toLowerCase()
  return (VIDEO_EXTENSIONS as readonly string[]).includes(extension)
}

/** A filesystem-safe stem from a file name: only [A-Za-z0-9_-], else "video". */
export function sanitizeVideoBaseName(name: string): string {
  const leaf = basename(name)
  const stem = leaf.slice(0, leaf.length - extname(leaf).length) || leaf
  const safe = stem
    .normalize('NFKD')
    .replace(/[̀-ͯ]/g, '')
    .replace(/[^A-Za-z0-9_-]+/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/^[-_]+|[-_]+$/g, '')
    .slice(0, MAX_BASE_NAME_LENGTH)
    .replace(/[-_]+$/g, '')
  if (!safe || WINDOWS_RESERVED_NAME.test(safe)) return 'video'
  return safe
}

export function isInsideDirectory(filePath: string, directory: string): boolean {
  const rel = relative(directory, filePath)
  return rel !== '' && !rel.startsWith('..') && !isAbsolute(rel)
}

async function exists(path: string): Promise<boolean> {
  try {
    await stat(path)
    return true
  } catch {
    return false
  }
}

/**
 * The workspace path to use for a picked video: the file itself when it is
 * already in the workspace, otherwise a fresh copy under Inputs/ (an existing
 * file there is never overwritten).
 */
export async function importVideoIntoWorkspace(
  sourcePath: string,
  workspaceDir: string,
  suffix: () => string = () => randomBytes(3).toString('hex'),
): Promise<string> {
  if (!isVideoFileName(sourcePath)) {
    throw new Error(`Unsupported video type: use ${VIDEO_EXTENSIONS.join(', ')}`)
  }
  const source = await realpath(sourcePath)
  if (!(await stat(source)).isFile()) throw new Error('The selected video is not a file')
  await mkdir(workspaceDir, { recursive: true })
  const workspace = await realpath(workspaceDir)
  if (isInsideDirectory(source, workspace)) return source

  const targetDir = join(workspace, WORKSPACE_VIDEO_INPUTS_DIR)
  await mkdir(targetDir, { recursive: true })
  const stem = sanitizeVideoBaseName(source)
  const extension = extname(source).toLowerCase()
  let target = join(targetDir, `${stem}${extension}`)
  for (let attempt = 0; attempt < 20 && await exists(target); attempt++) {
    target = join(targetDir, `${stem}-${suffix()}${extension}`)
  }
  if (await exists(target)) throw new Error('Could not find a free file name in the workspace Inputs folder')
  await copyFile(source, target)
  return target
}
