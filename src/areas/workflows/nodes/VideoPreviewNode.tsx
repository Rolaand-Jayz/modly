import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Handle, Position, useEdges, useNodes } from '@xyflow/react'
import type { WFNode } from '@shared/types/electron.d'
import { useAppStore } from '@shared/stores/appStore'
import { useWorkflowRunStore } from '../workflowRunStore'
import { resolveDataSource } from '../nodeBehaviors'
import { describeVideo, workspaceVideoUrl } from '../videoUrl'
import BaseNode from './BaseNode'

const IO_COLOR = '#fb923c'

/**
 * Video passthrough preview: a video in, the same video forwarded out
 * unchanged. Plays the file straight from the API's /workspace/ route, which
 * supports seeking, instead of loading it into memory.
 */
export default function VideoPreviewNode({ id, selected }: { id: string; selected?: boolean }) {
  const nodeVideoOutputs = useWorkflowRunStore((s) => s.nodeVideoOutputs)
  const apiUrl           = useAppStore((s) => s.apiUrl)
  const edges            = useEdges()
  const nodes            = useNodes()
  const ioRowRef         = useRef<HTMLDivElement>(null)
  const [handleTop, setHandleTop]       = useState('50%')
  const [workspaceDir, setWorkspaceDir] = useState('')
  const [facts, setFacts]               = useState('')
  const [failed, setFailed]             = useState(false)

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

  const incomingEdge = edges.find((e) => e.target === id)
  const nodeMap      = new Map(nodes.map((n) => [n.id, n as unknown as WFNode]))
  const realSourceId = incomingEdge ? resolveDataSource(incomingEdge.source, edges, nodeMap) : undefined
  const sourceNode   = realSourceId ? nodes.find((n) => n.id === realSourceId) : undefined
  const runOutput    = realSourceId ? nodeVideoOutputs[realSourceId] : undefined
  const pickedFile   = sourceNode?.type === 'videoNode'
    ? (sourceNode.data as { params?: { filePath?: string } })?.params?.filePath
    : undefined
  const videoUrl     = workspaceVideoUrl(runOutput ?? pickedFile, workspaceDir, apiUrl)

  useEffect(() => { setFacts(''); setFailed(false) }, [videoUrl])

  return (
    <BaseNode
      id={id}
      selected={selected}
      title="Preview Video"
      minWidth={220}
      icon={
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke={IO_COLOR} strokeWidth="2">
          <rect x="2" y="5" width="14" height="14" rx="2" />
          <path d="M16 10l6-3v10l-6-3z" />
        </svg>
      }
      subheader={
        <div ref={ioRowRef} className="flex items-center justify-between px-3 py-2">
          <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[9px] font-medium border border-orange-500/30 bg-orange-500/10 text-orange-400">video</span>
          <span className="text-[9px] text-zinc-600">&rarr;</span>
          <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[9px] font-medium border border-orange-500/30 bg-orange-500/10 text-orange-400">video</span>
        </div>
      }
      handles={
        <>
          <Handle
            type="target"
            position={Position.Left}
            style={{ background: IO_COLOR, width: 14, height: 14, border: '2.5px solid #18181b', top: handleTop }}
          />
          <Handle
            type="source"
            position={Position.Right}
            style={{ background: IO_COLOR, width: 14, height: 14, border: '2.5px solid #18181b', top: handleTop }}
          />
        </>
      }
    >
      <div className="px-2 pb-2 pt-1 flex-1 min-h-0 flex flex-col gap-1">
        {videoUrl && !failed ? (
          <>
            <video
              key={videoUrl}
              src={videoUrl}
              controls
              loop
              preload="metadata"
              onLoadedMetadata={(event) => {
                const video = event.currentTarget
                setFacts(describeVideo(video.videoWidth, video.videoHeight, video.duration))
              }}
              onError={() => setFailed(true)}
              className="nodrag w-full flex-1 min-h-0 object-contain rounded bg-black"
            />
            {facts && <div className="px-1 text-[10px] text-zinc-500">{facts}</div>}
          </>
        ) : (
          <p className="py-3 text-center text-[10px] text-zinc-600 italic">
            {failed ? 'This video cannot be played here (unsupported codec).' : 'Connect a video and run to preview.'}
          </p>
        )}
      </div>
    </BaseNode>
  )
}
