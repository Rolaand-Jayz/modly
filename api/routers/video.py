"""
Video operations (probe, frames, trim, join, audio, ...) on workspace files.

Same shape as the mesh and image op routes: `GET /video/ops` is the catalog,
`POST /video/op/{op}` runs one. Every op writes a new file and answers with
its path, its workspace url, facts about it, and what to do next. Long jobs
can run in the background with progress through `POST /process-runs`.
"""
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

import services.generator_registry as registry
from services.media import ffmpeg
from services.video_ops import (
    VideoOp,
    VideoOpCancelled,
    VideoOpContext,
    VideoOpExecutionError,
    VideoOpInputError,
    VideoOpNotFoundError,
    video_ops_registry,
)
from services.workspace_files import WorkspacePathError, describe_file, resolve_workspace_path

router = APIRouter(tags=["video"])

_INPUT_TYPES = {
    "video": ("video", "audio"),   # probe / extract_audio also read audio files
    "frames": None,                # a folder of images, with or without frames.json
}


class VideoOpRequest(BaseModel):
    path: str
    params: dict[str, Any] = Field(default_factory=dict)


def get_video_op(op_name: str) -> VideoOp:
    try:
        return video_ops_registry.get(op_name)
    except VideoOpNotFoundError as exc:
        known = ", ".join(op.id for op in video_ops_registry)
        raise HTTPException(404, f"Unknown video operation: {op_name}. Available: {known}") from exc


def _http_path_error(exc: WorkspacePathError) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "message": exc.message})


def _extra_path(raw: str) -> Path:
    """Resolver for path-valued params (an audio file, clips to append)."""
    try:
        return resolve_workspace_path(raw, types=("video", "audio"), what="file")
    except WorkspacePathError as exc:
        raise VideoOpInputError(exc.message) from exc


def resolve_video_op_input(op: VideoOp, raw_path: str) -> Path:
    try:
        resolved = resolve_workspace_path(raw_path, types=_INPUT_TYPES.get(op.input))
    except WorkspacePathError as exc:
        raise _http_path_error(exc) from exc
    if op.input == "frames" and not resolved.is_dir():
        raise HTTPException(400, {"code": "wrong_type", "message": "path must be a folder of images"})
    return resolved


def video_op_response(op: VideoOp, result) -> dict[str, Any]:
    response: dict[str, Any] = {"op": op.id, "details": dict(result.details)}
    if result.path is not None:
        response.update(describe_file(result.path))
        response["type"] = op.output
    source = "this result's relative_path" if result.path is not None else "the same path"
    response["next"] = [
        {"op": f"video/{next_id}", "how": f"POST /video/op/{next_id} with {{\"path\": <{source}>}}"}
        for next_id in op.next
    ]
    return response


def run_video_op(
    op_name: str,
    raw_path: str,
    params: Optional[dict[str, Any]],
    progress_cb=None,
    cancel_event=None,
) -> dict[str, Any]:
    """Run one op synchronously. Shared by the route and by process runs."""
    op = get_video_op(op_name)
    input_path = resolve_video_op_input(op, raw_path)
    context = VideoOpContext(
        workspace_dir=registry.WORKSPACE_DIR, progress_cb=progress_cb,
        cancel_event=cancel_event, resolve_path=_extra_path,
    )
    try:
        result = video_ops_registry.run(op_name, input_path, params, context)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except VideoOpCancelled:
        raise
    except (VideoOpInputError, TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except VideoOpExecutionError as exc:
        raise HTTPException(503 if not ffmpeg.is_available() else 500, str(exc)) from exc
    return video_op_response(op, result)


@router.get("/ops")
def list_video_operations():
    return {"ops": video_ops_registry.describe(), "ffmpeg": ffmpeg.summary()}


@router.post("/op/{op_name}")
async def run_video_operation(op_name: str, body: VideoOpRequest):
    # ffmpeg can run for minutes: keep the event loop free.
    return await run_in_threadpool(run_video_op, op_name, body.path, body.params)
