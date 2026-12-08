import type { WorkflowExtension } from './mockExtensions'

/**
 * Scene is model-only and must be the node's single `input` (never inside
 * `inputs`). Mirrors assertSupportedSceneNodeShape on the install side.
 */
export function hasUnsupportedSceneShape(ext: Pick<WorkflowExtension, 'type' | 'input' | 'inputs' | 'output'>): boolean {
  const usesSceneInput = ext.input === 'scene' || ext.inputs?.includes('scene') === true
  if (ext.type === 'process') return usesSceneInput || ext.output === 'scene'
  if (hasUnsupportedVideoShape(ext)) return true
  return usesSceneInput && (ext.inputs !== undefined || ext.input !== 'scene')
}

/**
 * A model node reads a video as a workspace path (never uploaded bytes), so
 * video must be its single `input`. Process nodes can mix video with other
 * inputs. Mirrors assertSupportedSceneNodeShape on the install side.
 */
export function hasUnsupportedVideoShape(ext: Pick<WorkflowExtension, 'type' | 'input' | 'inputs'>): boolean {
  if (ext.type === 'process') return false
  const usesVideoInput = ext.input === 'video' || ext.inputs?.includes('video') === true
  return usesVideoInput && (ext.inputs !== undefined || ext.input !== 'video')
}
