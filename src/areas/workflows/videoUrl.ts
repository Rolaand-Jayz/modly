// Where a workspace video can be played from.
//
// Video is never read into the renderer as base64 (files run to gigabytes):
// the <video> element streams it from the API's /workspace/ route, which
// answers byte-range requests, so seeking works on files of any size.

export const VIDEO_EXTENSIONS = ['mp4', 'mov', 'webm', 'mkv', 'm4v'] as const

function normalize(path: string): string {
  return path.replace(/\\/g, '/')
}

/** The workspace-relative path of an absolute file path, or undefined when it is outside the workspace. */
export function workspaceRelativePath(filePath: string, workspaceDir: string): string | undefined {
  const file = normalize(filePath)
  const root = normalize(workspaceDir).replace(/\/+$/, '')
  if (!root || !file.startsWith(`${root}/`)) return undefined
  const relative = file.slice(root.length + 1)
  if (!relative || relative.split('/').some((part) => part === '..' || part === '')) return undefined
  return relative
}

/**
 * A playable URL for `source`, which is either a `/workspace/...` output URL
 * or an absolute path inside the workspace. Undefined when the file is outside
 * the workspace (it cannot be served) or the API address is not known yet.
 */
export function workspaceVideoUrl(source: string | undefined, workspaceDir: string, apiUrl: string): string | undefined {
  if (!source || !apiUrl) return undefined
  const relative = source.startsWith('/workspace/')
    ? source.slice('/workspace/'.length)
    : workspaceRelativePath(source, workspaceDir)
  if (!relative) return undefined
  const encoded = relative.split('/').map(encodeURIComponent).join('/')
  return `${apiUrl.replace(/\/+$/, '')}/workspace/${encoded}`
}

/** "1920×1080 · 12.4 s" from a loaded <video> element's metadata. */
export function describeVideo(width: number, height: number, duration: number): string {
  const parts: string[] = []
  if (width > 0 && height > 0) parts.push(`${width}×${height}`)
  if (Number.isFinite(duration) && duration > 0) {
    parts.push(duration >= 60
      ? `${Math.floor(duration / 60)} min ${Math.round(duration % 60)} s`
      : `${duration.toFixed(1)} s`)
  }
  return parts.join(' · ')
}

/**
 * The video a finished run should put in front of the user: the one feeding a
 * Preview Video node, otherwise the last video a step produced. `videoOutputs`
 * maps node id → `/workspace/...` URL; source nodes (Load Video, For Each) are
 * inputs, not results.
 */
export function resultVideoOf(
  nodes: ReadonlyArray<{ id: string; type?: string }>,
  edges: ReadonlyArray<{ source: string; target: string }>,
  videoOutputs: Readonly<Record<string, string>>,
): string | undefined {
  const isSource = new Set(nodes.filter((node) => node.type === 'videoNode' || node.type === 'forEachNode').map((node) => node.id))
  const previews = new Set(nodes.filter((node) => node.type === 'videoPreviewNode').map((node) => node.id))
  let previewed: string | undefined
  for (const edge of edges) {
    if (previews.has(edge.target) && !isSource.has(edge.source) && videoOutputs[edge.source]) previewed = videoOutputs[edge.source]
  }
  if (previewed) return previewed
  let last: string | undefined
  for (const node of nodes) {
    if (!isSource.has(node.id) && videoOutputs[node.id]) last = videoOutputs[node.id]
  }
  return last
}
