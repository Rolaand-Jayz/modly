"""
What Modly can do, for a caller that cannot see the app: data types, every
extension with its input/output types and params, every op, the workspace's
files, and one way to run any of it in the background.

  GET  /catalog                    everything below in one answer
  GET  /catalog/data-types
  GET  /catalog/extensions
  GET  /catalog/ops
  GET  /catalog/assets             workspace files by data type
  POST /catalog/import             copy a file from this machine into the workspace
  GET  /automation/capabilities    same as /catalog (the CLI's `capability list`)
  POST /process-runs               start {process, input}
  GET  /process-runs               recent runs, newest first (?status=&limit=)
  GET  /process-runs/{id}          poll
  POST /process-runs/{id}/cancel
  GET  /system/status              GPU memory, what is running, what is loaded
"""
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from services import gpu_memory, process_runs
from services.media import ffmpeg
from services.workspace_files import DATA_TYPES, WorkspacePathError, import_file, list_assets

router = APIRouter(tags=["catalog"])

_TYPE_NOTES = {
    "image": "png, jpg, jpeg, webp (gif is listed as an image but only video/to_gif writes it)",
    "video": "mp4, mov, webm, mkv, m4v",
    "audio": "wav, mp3, flac, ogg, m4a, aac, opus",
    "mesh": "glb, gltf, obj, stl, ply, splat, fbx",
    "text": "a string passed between nodes; txt and md files in the workspace",
    "scene": "a folder with scene-manifest.json",
    "frames": "a folder of numbered images written by video/extract_frames",
}


def _models() -> list[dict[str, Any]]:
    from services.generator_registry import generator_registry
    models = []
    for status in generator_registry.all_status():
        try:
            manifest = generator_registry.get_manifest(status["id"])
        except KeyError:
            continue
        models.append({
            "id": status["id"],
            "name": status["name"],
            "description": status.get("description", ""),
            "kind": "model",
            "headless": True,
            "input": manifest.get("input", "image"),
            "inputs": manifest.get("inputs"),
            "output": manifest.get("output", "mesh"),
            "params_schema": manifest.get("params_schema", []),
            "vram_gb": status.get("vram_gb"),
            "downloaded": status["downloaded"],
            "loaded": status["loaded"],
            "run": {
                "process": f"model/{status['id']}",
                "how": 'POST /process-runs {"process": "model/<id>", "input": {"path": <workspace file>, '
                       '"text": <prompt, optional>, "params": {...}}}',
            },
        })
    return models


def _processes() -> list[dict[str, Any]]:
    from services.process_extensions import list_process_extensions
    listed = []
    for extension in list_process_extensions():
        if extension["headless"]:
            extension["run"] = {
                "process": f"extension/{extension['id']}",
                "how": 'POST /process-runs {"process": "extension/<id>", "input": {"path": <workspace file>, '
                       '"text": <optional>, "params": {...}}}',
            }
        else:
            extension["run"] = None
            extension["note"] = "JavaScript process extension: runs inside the Modly app only."
        listed.append(extension)
    return listed


def extensions_catalog() -> list[dict[str, Any]]:
    return [*_models(), *_processes()]


OP_FAMILIES = ("video", "image", "mesh")


def ops_catalog() -> list[dict[str, Any]]:
    from services.image_ops import image_ops_registry
    from services.mesh_ops import mesh_ops_registry
    from services.video_ops import video_ops_registry

    ops: list[dict[str, Any]] = []
    for op in video_ops_registry:
        ops.append({**op.describe(), "family": "video", "process": f"video/{op.id}",
                    "route": f"POST /video/op/{op.id}"})
    # Every op carries the same keys whatever its family, so an agent reads one shape.
    for op in image_ops_registry:
        ops.append({**op.describe(), "family": "image", "process": f"image/{op.id}",
                    "route": f"POST /image/op/{op.id}", "input": "image", "output": "image",
                    "category": "image", "destructive": False, "next": [],
                    "ready": not op.missing()})
    for op in mesh_ops_registry:
        described = op.describe()
        ops.append({**described, "family": "mesh", "process": f"mesh/{op.id}",
                    "route": f"POST /optimize/op/{op.id}", "input": "mesh",
                    "output": "mesh" if described.get("undoable", True) else "none",
                    "description": op.agent.description if op.agent else "", "next": []})
    return ops


def data_types_catalog(extensions: list[dict[str, Any]], ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    described = []
    for name in DATA_TYPES:
        def uses(field: str, item: dict[str, Any]) -> bool:
            if field == "input":
                return name == item.get("input") or name in (item.get("inputs") or [])
            return name == item.get("output")
        described.append({
            "type": name,
            "files": _TYPE_NOTES[name],
            "produced_by": [
                *(f"extension:{e['id']}" for e in extensions if uses("output", e)),
                *(o["process"] for o in ops if uses("output", o)),
            ],
            "accepted_by": [
                *(f"extension:{e['id']}" for e in extensions if uses("input", e)),
                *(o["process"] for o in ops if uses("input", o)),
            ],
        })
    return described


# How the `input` object of POST /process-runs is read, per kind of process.
# The app's workflow runner follows the same rules, so a caller that builds its
# own sequence of runs gets the same result as the same nodes wired in the app.
INPUT_CONVENTIONS: dict[str, Any] = {
    "path": "The main input file. Workspace-relative (Videos/a.mp4); an absolute path inside the workspace "
            "and the /workspace/... url form are accepted too. Files outside the workspace are refused: "
            "bring them in with POST /catalog/import first.",
    "params": "An object with the op's or node's own settings, keyed by the ids in its params_schema. "
              "Anything left out takes the schema default.",
    "by_process": {
        "video/<op>": "path (required; a frames folder for frames_to_video) and params. "
                      "Other files an op needs (clips, audio) go in params as workspace-relative paths.",
        "image/<op>": "path (required) and params. install: true allows the one-time download an op lists "
                      "under requirements; without it the request is refused (needs_download) with what it "
                      "would download.",
        "mesh/<op>": "path (required) and params.",
        "extension/<id>[/<node>]": "path for a node whose input is a file, text for a text input, texts for "
                                   "several text inputs, and params. A node that takes several images reads "
                                   "the first from path and the rest from params.extra_image_paths "
                                   "(absolute paths). Use the process id exactly as the catalog lists it. "
                                   "Only Python process extensions run here; JavaScript ones run inside the app.",
        "model/<model id>": "An image model takes path (the image) and, when it also takes a mesh, mesh_path. "
                            "A text model takes text, which is passed to the model as params.prompt. "
                            "A scene or video model takes path; the host hands it to the model itself as "
                            "scene_manifest_path or video_path, so those two names cannot be set through params. "
                            "collection names the workspace folder the result is filed under (default Workflows). "
                            "A model whose `downloaded` is false is refused (needs_download) unless install is true: "
                            "starting it downloads its weights.",
    },
    "request_key": "Optional, beside process and input. Any string you choose per request. Sending the same "
                   "process with the same key again returns the run already started (reused: true) instead of "
                   "starting another, so a call can be retried safely after a timeout. A key is remembered "
                   "for as long as its run is kept, also across a restart of Modly.",
    "statuses": "pending, running, then one of done, error, cancelled, interrupted. interrupted means Modly "
                "stopped before the run finished: nothing will finish it, so start it again with a new "
                "request_key. output is set when the run wrote a file (outputs lists every file, output "
                "first); details holds what the run measured or reported.",
    "errors": "A run that ended in error or interrupted has error (the message) and error_detail "
              "{code, message, hint}. A request refused at the start answers 4xx with detail (the message) "
              "and error {code, message, hint}. Codes: invalid_input, missing_path, wrong_type, too_large, "
              "forbidden, not_found, needs_download, request_key_conflict, conflict, ffmpeg_missing, "
              "ffmpeg_failed, generation_failed, generation_lost, interrupted, failed.",
    "kept": "The last 500 runs are kept in the workspace and survive a restart. "
            "GET /process-runs lists them, newest first.",
    "waiting": "Start a run, then poll GET /process-runs/{run_id}. Keep any single wait under 45 seconds: "
               "several agent hosts end a tool call at 60. The run keeps going in the backend either way.",
}


def full_catalog() -> dict[str, Any]:
    extensions = extensions_catalog()
    ops = ops_catalog()
    return {
        "data_types": data_types_catalog(extensions, ops),
        "extensions": extensions,
        "ops": ops,
        "ffmpeg": ffmpeg.summary(),
        "input_conventions": INPUT_CONVENTIONS,
        "how_to": {
            "run_now": "POST /video/op/{id}, /image/op/{id} or /optimize/op/{id} with {path, params}: answers when done.",
            "run_in_background": 'POST /process-runs {"process": <process id>, "input": {"path": ..., "params": {...}}, '
                                 '"request_key": <your own id>}, then GET /process-runs/{run_id} until status is '
                                 "done, error, cancelled or interrupted. See input_conventions.",
            "check_the_machine": "GET /system/status: GPU memory in use and free, runs in progress, loaded models. "
                                 "Compare a model's vram_gb with the free GPU memory before starting it.",
            "find_files": "GET /catalog/assets?type=video (also image, audio, mesh, text, scene, frames).",
            "read_a_file": "GET /workspace/{relative_path} (supports byte ranges).",
            "bring_a_file_in": 'POST /catalog/import {"path": <absolute path on this machine>} copies it into the workspace.',
            "paths": "Every path is inside the workspace folder; answers carry both the absolute path and relative_path.",
        },
    }


@router.get("/catalog")
async def get_catalog():
    return await run_in_threadpool(full_catalog)


@router.get("/automation/capabilities")
async def automation_capabilities():
    return await run_in_threadpool(full_catalog)


@router.get("/catalog/extensions")
async def get_extensions():
    return {"extensions": await run_in_threadpool(extensions_catalog)}


@router.get("/catalog/ops")
async def get_ops(family: Optional[str] = Query(None, description="video, image or mesh")):
    if family and family not in OP_FAMILIES:
        raise HTTPException(400, f"Unknown op family: {family}. Use one of: {', '.join(OP_FAMILIES)}")
    ops = await run_in_threadpool(ops_catalog)
    if family:
        ops = [op for op in ops if op["family"] == family]
    return {"ops": ops}


@router.get("/catalog/data-types")
async def get_data_types():
    def build() -> list[dict[str, Any]]:
        return data_types_catalog(extensions_catalog(), ops_catalog())
    return {"data_types": await run_in_threadpool(build)}


@router.get("/catalog/assets")
async def get_assets(
    type: Optional[str] = Query(None, description="image, video, audio, mesh, text, scene or frames"),
    folder: str = Query("", description="Workspace-relative folder to list; empty for the whole workspace"),
    since: Optional[float] = Query(None, description="Only files modified after this Unix time"),
    limit: int = Query(200, ge=1, le=1000),
):
    if type is not None and type not in DATA_TYPES:
        raise HTTPException(400, f"Unknown type {type!r}: use one of {', '.join(DATA_TYPES)}")
    try:
        return await run_in_threadpool(
            lambda: list_assets(data_type=type, folder=folder, since=since, limit=limit)
        )
    except WorkspacePathError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from exc


class ImportRequest(BaseModel):
    path: str
    folder: str = "Inputs"


@router.post("/catalog/import")
async def import_into_workspace(body: ImportRequest):
    try:
        return await run_in_threadpool(import_file, body.path, body.folder)
    except WorkspacePathError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from exc


RUN_STATUSES = ("pending", "running", "done", "error", "cancelled", "interrupted")


def system_status() -> dict[str, Any]:
    from services.generator_registry import generator_registry
    runs = process_runs.list_recent(200)
    return {
        "gpu": gpu_memory.sample(),
        "runs": {
            "pending": sum(1 for run in runs if run.get("status") == "pending"),
            "running": [
                {"run_id": run["run_id"], "process": run["process"], "progress": run.get("progress"), "step": run.get("step")}
                for run in runs if run.get("status") == "running"
            ],
        },
        "loaded_models": [status["id"] for status in generator_registry.all_status() if status.get("loaded")],
        "ffmpeg": ffmpeg.summary(),
    }


@router.get("/system/status")
async def get_system_status():
    return await run_in_threadpool(system_status)


class ProcessRunRequest(BaseModel):
    process: str
    input: dict[str, Any] = Field(default_factory=dict)
    # Chosen by the caller. The same key sent again returns the run it started.
    request_key: Optional[str] = None


@router.post("/process-runs")
async def start_process_run(body: ProcessRunRequest):
    try:
        return await run_in_threadpool(process_runs.start, body.process, body.input, body.request_key)
    except process_runs.ProcessRunError as exc:
        # `detail` stays the plain message; `error` is the same refusal to branch on.
        return JSONResponse({"detail": exc.message, "error": exc.detail()}, status_code=exc.status)


@router.get("/process-runs")
async def list_process_runs(
    limit: int = Query(50, ge=1, le=200),
    status: Optional[str] = Query(None, description="Only runs in this status"),
):
    if status is not None and status not in RUN_STATUSES:
        raise HTTPException(400, f"Unknown status {status!r}: use one of {', '.join(RUN_STATUSES)}")
    return {"runs": await run_in_threadpool(process_runs.list_recent, limit, status)}


@router.get("/process-runs/{run_id}")
async def get_process_run(run_id: str):
    run = await run_in_threadpool(process_runs.get, run_id)
    if run is None:
        raise HTTPException(404, f"Process run {run_id} not found")
    return run


@router.post("/process-runs/{run_id}/cancel")
async def cancel_process_run(run_id: str):
    result = await run_in_threadpool(process_runs.cancel, run_id)
    if result is None:
        raise HTTPException(404, f"Process run {run_id} not found")
    return result
