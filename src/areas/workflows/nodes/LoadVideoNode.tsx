import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Handle, Position, useReactFlow } from '@xyflow/react'
import type { WFNodeData } from '@shared/types/electron.d'
import { useAppStore } from '@shared/stores/appStore'
import BaseNode from './BaseNode'
import { describeVideo, workspaceVideoUrl } from '../videoUrl'

const OUTPUT_COLOR = '#fb923c'

/**
 * Video source node. The picker copies a file from outside the workspace into
 * the workspace Inputs folder, so the stored path is always a workspace file:
 * that is what model nodes accept and what the preview can stream.
 */
export default function LoadVideoNode({ id, data, selected }: { id: string; data: WFNodeData; selected?: boolean }) {
  const { updateNodeData } = useReactFlow()
  const apiUrl             = useAppStore((s) => s.apiUrl)
  const ioRowRef           = useRef<HTMLDivElement>(null)
  const [handleTop, setHandleTop]       = useState('50%')
  const [workspaceDir, setWorkspaceDir] = useState('')
  const [facts, setFacts]               = useState('')
  const [error, setError]               = useState<string | undefined>(undefined)
  const [busy, setBusy]                 = useState(false)

  useLayoutEffect(() => {
    if (ioRowRef.current) {
      const center = ioRowRef.current.offsetTop + ioRowRef.current.offsetHeight / 2
      setHandleTop(`${center}px`)
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    void window.electron.settings.get().then((settings) => {
      if (!cancelled) setWorkspaceDir(settings.workspaceDir)
    })
    return () => { cancelled = true }
  }, [])

  const filePath = typeof data.params.filePath === 'string' ? data.params.filePath : undefined
  // A workflow written by an agent or by hand may carry only the path.
  const fileName = typeof data.params.fileName === 'string' ? data.params.fileName : filePath?.split(/[\\/]/).pop()
  const videoUrl = workspaceVideoUrl(filePath, workspaceDir, apiUrl)

  useEffect(() => { setFacts(''); setError(undefined) }, [filePath])

  const browse = useCallback(async () => {
    setBusy(true)
    setError(undefined)
    try {
      // Copying a large file into the workspace can take a moment.
      const picked = await window.electron.fs.selectVideoFile()
      if (!picked) return
      const name = picked.split(/[\\/]/).pop() ?? picked
      updateNodeData(id, { params: { ...data.params, filePath: picked, fileName: name } })
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }, [id, data.params, updateNodeData])

  return (
    <BaseNode
      id={id}
      selected={selected}
      title="Load Video"
      showInGenerate={data.showInGenerate ?? false}
      minWidth={200}
      icon={
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke={OUTPUT_COLOR} strokeWidth="2">
          <rect x="2" y="5" width="14" height="14" rx="2" />
          <path d="M16 10l6-3v10l-6-3z" />
        </svg>
      }
      subheader={
        <div ref={ioRowRef} className="flex items-center justify-end px-3 py-2">
          <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[9px] font-medium border border-orange-500/30 bg-orange-500/10 text-orange-400">video</span>
        </div>
      }
      handles={
        <Handle type="source" position={Position.Right}
          style={{ background: OUTPUT_COLOR, width: 14, height: 14, border: '2.5px solid #18181b', top: handleTop }} />
      }
    >
      <div className="px-3 py-2.5 flex flex-col gap-2">
        {videoUrl && (
          <video
            key={videoUrl}
            src={videoUrl}
            controls
            muted
            preload="metadata"
            onLoadedMetadata={(event) => {
              const video = event.currentTarget
              setFacts(describeVideo(video.videoWidth, video.videoHeight, video.duration))
            }}
            onError={() => setError('This video cannot be played here. It can still be used by nodes.')}
            className="nodrag w-full max-h-40 rounded bg-black"
          />
        )}
        <button
          onClick={browse}
          disabled={busy}
          className={`nodrag w-full rounded-lg border border-zinc-700 px-2.5 py-2 text-left text-[10px] text-zinc-300 transition-colors hover:border-orange-500/40 hover:bg-orange-500/5 ${busy ? 'opacity-50 cursor-wait' : ''}`}
        >
          {busy ? 'Copying into the workspace…' : (fileName ?? 'Choose a video…')}
        </button>
        {facts && <div className="text-[10px] text-zinc-500">{facts}</div>}
        {filePath && workspaceDir && !videoUrl && (
          <div className="text-[10px] text-rose-400">This file is outside the workspace. Choose it again to copy it in.</div>
        )}
        {error && <div className="text-[10px] text-rose-400">{error}</div>}
      </div>
    </BaseNode>
  )
}
