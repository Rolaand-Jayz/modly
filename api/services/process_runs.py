"""Headless runs: start any op, process extension or model on a workspace file,
then poll one status shape until it is done.

A process id names what to run:

  video/<op>            a video operation          (services.video_ops)
  image/<op>            an image operation         (services.image_ops)
  mesh/<op>             a mesh operation           (services.mesh_ops)
  extension/<id>[/node] a Python process extension (services.process_extensions)
  model/<model id>      a model extension          (the generation queue)

Ops and process extensions run one at a time on a single worker, in the order
they were started. Model runs go to the generation queue, which already runs
one model at a time.

Live runs are held in memory. Each run is also written to
``services.process_run_store`` when it is created, starts and ends, so it can be
read (and its request_key recognised) after the API restarts. A run that was
still going when the API stopped reads as ``interrupted``.
"""

import asyncio
import base64
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException

import services.generator_registry as registry
from services.process_run_store import process_run_store
from services.workspace_files import WorkspacePathError, describe_file, resolve_workspace_path

RUN_TTL_SECONDS = 1800
TERMINAL = ("done", "error", "cancelled", "interrupted")
# What the app itself sends for a text-only model: a 1x1 transparent PNG.
PLACEHOLDER_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="modly-process-run")
_lock = threading.Lock()
# Held across "is this request_key known?" and "record the new run", so two
# identical requests arriving together still start one run.
_start_lock = threading.Lock()
MAX_REQUEST_KEY_LENGTH = 200


_STATUS_CODES = {400: "invalid_input", 403: "forbidden", 404: "not_found", 409: "conflict"}
_EXCEPTION_CODES = {
    "FfmpegUnavailableError": ("ffmpeg_missing", "Install ffmpeg, or set MODLY_FFMPEG and MODLY_FFPROBE to their paths."),
    "FfmpegError": ("ffmpeg_failed", None),
}


class ProcessRunError(ValueError):
    def __init__(self, status: int, message: str, code: Optional[str] = None, hint: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code or _STATUS_CODES.get(status, "failed")
        self.hint = hint

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "hint": self.hint}


@dataclass
class ProcessRun:
    run_id: str
    process: str
    status: str = "pending"
    progress: int = 0
    step: Optional[str] = None
    output: Optional[dict[str, Any]] = None
    details: dict[str, Any] = field(default_factory=dict)
    next: list[Any] = field(default_factory=list)
    error: Optional[str] = None
    # The same failure for a program to branch on: {code, message, hint}.
    error_detail: Optional[dict[str, Any]] = None
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    generation_job_id: Optional[str] = None
    request_key: Optional[str] = None
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def public(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "process": self.process,
            "request_key": self.request_key,
            "status": self.status,
            "progress": self.progress,
            "step": self.step,
            "output": self.output,
            # Every file the run produced, the main one first. `output` is outputs[0].
            "outputs": [{"name": "result", **self.output}] if self.output else [],
            "details": self.details,
            "next": self.next,
            "error": self.error,
            "error_detail": self.error_detail,
            "created_at": round(self.created_at, 3),
            "finished_at": round(self.finished_at, 3) if self.finished_at else None,
        }


_runs: dict[str, ProcessRun] = {}
_request_keys: dict[str, str] = {}   # request_key → run_id, for as long as the run is kept


def _purge() -> None:
    cutoff = time.time() - RUN_TTL_SECONDS
    with _lock:
        for run_id in [rid for rid, run in _runs.items() if run.finished_at and run.finished_at < cutoff]:
            run = _runs.pop(run_id, None)
            if run is not None and run.request_key and _request_keys.get(run.request_key) == run_id:
                _request_keys.pop(run.request_key, None)


def _request_key(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_REQUEST_KEY_LENGTH:
        raise ProcessRunError(400, f"request_key must be a non-empty string of at most {MAX_REQUEST_KEY_LENGTH} characters")
    return raw.strip()


def _persist(run: ProcessRun) -> None:
    process_run_store.save(run.public())


def _finish(run: ProcessRun, status: str, error: Optional[str] = None,
            detail: Optional[dict[str, Any]] = None) -> None:
    run.status = status
    run.error = error
    if error is not None:
        run.error_detail = detail or {"code": "failed", "message": error, "hint": None}
    run.finished_at = time.time()
    if status == "done":
        run.progress = 100
    _persist(run)


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            return str(detail.get("message") or detail)
        return str(detail)
    return str(exc) or type(exc).__name__


def _named_cause(exc: BaseException) -> Optional[tuple[str, Optional[str]]]:
    """The code for a known failure anywhere in the chain that led to `exc`:
    a route reports a missing ffmpeg as a plain HTTP error, with the real
    exception behind it."""
    seen: Optional[BaseException] = exc
    for _ in range(6):
        if seen is None:
            return None
        named = _EXCEPTION_CODES.get(type(seen).__name__)
        if named is not None:
            return named
        seen = seen.__cause__ or seen.__context__
    return None


def _error_detail(exc: BaseException) -> dict[str, Any]:
    hint: Optional[str] = None
    named_cause = _named_cause(exc)
    if named_cause is not None:
        code, hint = named_cause
    elif isinstance(exc, ProcessRunError):
        code, hint = exc.code, exc.hint
    elif isinstance(exc, WorkspacePathError):
        code = exc.code
    elif isinstance(exc, HTTPException):
        detail = exc.detail
        named = detail.get("code") if isinstance(detail, dict) else None
        code = named if isinstance(named, str) and named else _STATUS_CODES.get(exc.status_code, "failed")
    else:
        code = "failed"
    return {"code": code, "message": _error_text(exc), "hint": hint}


def _progress(run: ProcessRun):
    def report(percent: int, label: str = "") -> None:
        if percent > run.progress:
            run.progress = min(99, int(percent))
        if label:
            run.step = label
    return report


def _path(payload: dict[str, Any], *, required: bool = True) -> Optional[str]:
    raw = payload.get("path")
    if raw is None or raw == "":
        if required:
            raise ProcessRunError(400, 'input.path is required: a workspace-relative file path')
        return None
    if not isinstance(raw, str):
        raise ProcessRunError(400, "input.path must be a string")
    return raw


def _params(payload: dict[str, Any]) -> dict[str, Any]:
    params = payload.get("params")
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ProcessRunError(400, "input.params must be an object")
    return params


# ------------------------------------------------------------------ #
# Workers
# ------------------------------------------------------------------ #

def _work_video(run: ProcessRun, op_id: str, payload: dict[str, Any]) -> None:
    from routers.video import run_video_op
    from services.video_ops import VideoOpCancelled
    try:
        response = run_video_op(op_id, _path(payload), _params(payload), _progress(run), run.cancel_event)
    except VideoOpCancelled:
        _finish(run, "cancelled")
        return
    run.details = response.get("details") or {}
    run.next = response.get("next") or []
    if response.get("path"):
        run.output = {key: response.get(key) for key in ("path", "relative_path", "url", "type")}
    _finish(run, "done")


def _megabytes(size: int) -> str:
    return f", about {max(1, round(size / 1_000_000))} MB" if size > 0 else ""


_DOWNLOAD_HINT = "Ask the user first, then send the same request with install set to true."


def _pending_image_requirements(op_id: str, payload: dict[str, Any]) -> list[Any]:
    """What an image op still has to download. Refuses when there is something
    and the caller did not allow it.

    A headless caller never triggers a download by accident: without
    `input.install: true` the request is refused with a message that says what
    would be fetched and how to allow it.
    """
    from routers import image
    op = image._get_op(op_id)
    pending = [req for req in op.requirements if not req.is_ready()]
    if pending and payload.get("install") is not True:
        names = ", ".join(req.label for req in pending)
        size = sum(req.download_bytes() or 0 for req in pending)
        raise ProcessRunError(
            409,
            f"image/{op_id} needs a one-time download first: {names}{_megabytes(size)}. "
            "Run it again with install set to true (inside `input` over HTTP) to download it and run.",
            code="needs_download", hint=_DOWNLOAD_HINT,
        )
    return pending


def _install_image_requirements(run: ProcessRun, op_id: str, payload: dict[str, Any]) -> None:
    """Install what an image op still needs (the caller allowed it, or nothing is missing)."""
    from routers import image
    pending = _pending_image_requirements(op_id, payload)
    if not pending:
        return
    report = _progress(run)
    for index, req in enumerate(pending):
        def step(msg: dict, _index: int = index, _label: str = req.label) -> None:
            percent = max(0, min(100, msg.get("percent") or 0))
            # Installing fills the first half of the bar; the op itself the rest.
            report(int((_index * 100 + percent) / len(pending) / 2), f"Installing {_label}")
        lock = image._install_locks.setdefault(req.id, threading.Lock())
        with lock:
            if not req.is_ready():
                req.install(step)


def _work_image(run: ProcessRun, op_id: str, payload: dict[str, Any]) -> None:
    from routers import image
    _install_image_requirements(run, op_id, payload)
    response = asyncio.run(image.run_image_operation(
        op_id, image.ImageOpRequest(path=_path(payload), params=_params(payload)),
    ))
    run.output = {**describe_file(Path(response["path"])), "type": "image"}
    run.details = {key: value for key, value in response.items() if key not in ("path", "url")}
    _finish(run, "done")


def _work_mesh(run: ProcessRun, op_id: str, payload: dict[str, Any]) -> None:
    from routers import optimize
    response = optimize.run_mesh_operation(
        op_id, optimize.MeshOpRequest(path=_path(payload), params=_params(payload)),
    )
    if response.get("url"):
        produced = registry.WORKSPACE_DIR / str(response["path"])
        run.output = {**describe_file(produced), "type": "mesh"}
        run.details = {key: value for key, value in response.items() if key not in ("path", "url")}
    else:
        run.details = dict(response)
    _finish(run, "done")


def _work_extension(run: ProcessRun, target: str, payload: dict[str, Any]) -> None:
    from services.process_extensions import ProcessExtensionCancelled, run_process_extension
    extension_id, _, node_id = target.partition("/")
    message: dict[str, Any] = {}
    raw_path = _path(payload, required=False)
    if raw_path is not None:
        message["filePath"] = str(resolve_workspace_path(raw_path))
    if isinstance(payload.get("text"), str):
        message["text"] = payload["text"]
    if isinstance(payload.get("texts"), list):
        message["texts"] = payload["texts"]
    try:
        result = run_process_extension(
            extension_id, node_id, message, _params(payload),
            progress_cb=_progress(run), cancel_event=run.cancel_event,
        )
    except ProcessExtensionCancelled:
        _finish(run, "cancelled")
        return
    produced = result.get("filePath")
    if isinstance(produced, str) and produced:
        run.output = describe_file(Path(produced))
    if isinstance(result.get("text"), str):
        run.details = {"text": result["text"]}
    _finish(run, "done")


_WORKERS = {"video": _work_video, "image": _work_image, "mesh": _work_mesh, "extension": _work_extension}


def _execute(run: ProcessRun, family: str, target: str, payload: dict[str, Any]) -> None:
    if run.cancel_event.is_set():
        _finish(run, "cancelled")
        return
    run.status = "running"
    _persist(run)
    try:
        _WORKERS[family](run, target, payload)
    except Exception as exc:  # the run record is the only place a caller can see it
        if run.cancel_event.is_set():
            _finish(run, "cancelled")
        else:
            _finish(run, "error", _error_text(exc), _error_detail(exc))


# ------------------------------------------------------------------ #
# Model runs: handed to the generation queue
# ------------------------------------------------------------------ #

def _start_model(run: ProcessRun, model_id: str, payload: dict[str, Any]) -> None:
    from routers import generation
    from schemas.generation import JobStatus
    from services.artifact_input import (
        RESERVED_ARTIFACT_PARAMS, SUPPORTED_ARTIFACT_INPUTS, artifact_path_param, validate_artifact_input,
    )
    from services.generator_registry import generator_registry

    try:
        generator_registry.get_generator(model_id)
        manifest = generator_registry.get_manifest(model_id)
        status = generator_registry.model_status(model_id)
    except (KeyError, ValueError) as exc:
        raise ProcessRunError(404, str(exc)) from exc
    # The generation queue downloads a missing model by itself when it loads it.
    # A headless caller has to allow that, as for an image op's requirements.
    if not status.get("downloaded") and payload.get("install") is not True:
        raise ProcessRunError(
            409,
            f"model/{model_id} is not downloaded yet ({status.get('name') or model_id}). Starting it would "
            "download its weights. Run it again with install set to true (inside `input` over HTTP) to allow that.",
            code="needs_download", hint=_DOWNLOAD_HINT,
        )

    params = {key: value for key, value in _params(payload).items() if key not in RESERVED_ARTIFACT_PARAMS}
    text = payload.get("text")
    if isinstance(text, str) and text.strip():
        params.setdefault("prompt", text)
        params.setdefault("text", text)
    collection = generation.sanitize_collection(str(payload.get("collection") or "Workflows"))
    declared = manifest.get("inputs") or [manifest.get("input", "image")]
    artifact_kind = next((kind for kind in declared if kind in SUPPORTED_ARTIFACT_INPUTS), None)
    raw_path = _path(payload, required=False)

    if artifact_kind is not None:
        if raw_path is None:
            raise ProcessRunError(400, f"model {model_id} needs input.path: a workspace {artifact_kind}")
        resolved = resolve_workspace_path(raw_path)
        relative = resolved.relative_to(registry.WORKSPACE_DIR.resolve()).as_posix()
        try:
            model_input: Any = validate_artifact_input(registry.WORKSPACE_DIR, artifact_kind, relative)
        except ValueError as exc:
            raise ProcessRunError(400, str(exc)) from exc
        inputs = {artifact_kind: relative}
        params[artifact_path_param(artifact_kind)] = str(model_input.path)
    elif all(kind == "text" for kind in declared):
        if not params.get("prompt"):
            raise ProcessRunError(400, f"model {model_id} needs input.text: the prompt")
        model_input, inputs = PLACEHOLDER_PNG, {"text": params["prompt"]}
    else:
        if raw_path is None:
            raise ProcessRunError(400, f"model {model_id} needs input.path: a workspace image")
        image_path = resolve_workspace_path(raw_path, types=("image",))
        model_input, inputs = image_path.read_bytes(), {"image": image_path.name}
        mesh = payload.get("mesh_path")
        if isinstance(mesh, str) and mesh:
            resolved_mesh = resolve_workspace_path(mesh, types=("mesh",), what="mesh_path")
            params["mesh_path"] = resolved_mesh.relative_to(registry.WORKSPACE_DIR.resolve()).as_posix()

    job_id = str(uuid.uuid4())
    generation._purge_old_jobs()
    generation._jobs[job_id] = JobStatus(job_id=job_id, status="pending", progress=0)
    generation._cancel_events[job_id] = threading.Event()
    generation.record_job_filed(job_id, model_id, inputs, params, collection, None)
    future = generation._pinned_generation_executor.submit(
        generation._run_generation_impl, job_id, model_input, params, collection,
        manifest.get("output", "mesh"), model_id,
    )
    future.add_done_callback(lambda _done: generation._record_job_end(job_id))
    run.generation_job_id = job_id
    run.details = {"generation_job_id": job_id, "output_type": manifest.get("output", "mesh")}
    # Write the end state down even when nobody polls the run before a restart.
    future.add_done_callback(lambda _done: _sync_model(run))


def _sync_model(run: ProcessRun) -> None:
    """Copy the generation job's state onto the run (model runs only)."""
    if run.generation_job_id is None or run.status in TERMINAL:
        return
    from routers import generation
    job = generation._jobs.get(run.generation_job_id)
    if job is None:
        message = "The generation job is no longer known to the server"
        _finish(run, "error", message, {"code": "generation_lost", "message": message, "hint": None})
        return
    run.progress = job.progress
    run.step = job.step
    if job.status in ("pending", "running"):
        if run.status != job.status:
            run.status = job.status
            _persist(run)
        return
    if job.status == "done" and job.output_url:
        relative = job.output_url.removeprefix("/workspace/")
        run.output = {
            **describe_file(registry.WORKSPACE_DIR / relative),
            "type": run.details.get("output_type"),
        }
    detail = {"code": "generation_failed", "message": job.error, "hint": None} if job.error else None
    _finish(run, job.status, job.error, detail)


# ------------------------------------------------------------------ #
# Public API
# ------------------------------------------------------------------ #

def start(process: str, payload: dict[str, Any], request_key: Optional[str] = None) -> dict[str, Any]:
    """Queue a run. With `request_key`, sending the same request again (a caller
    whose first call timed out before the answer arrived) returns the run that
    request started, marked `reused`, instead of starting a second one."""
    key = _request_key(request_key)
    with _start_lock:
        _purge()
        if key is not None:
            with _lock:
                existing = _runs.get(_request_keys.get(key, ""))
            if existing is not None:
                if existing.process != process:
                    raise _key_conflict(key, existing.process, existing.run_id)
                _sync_model(existing)
                return {**existing.public(), "reused": True}
            # Not live any more (finished long ago, or from before a restart).
            stored = process_run_store.find_by_request_key(key)
            if stored is not None:
                if stored.get("process") != process:
                    raise _key_conflict(key, str(stored.get("process")), str(stored.get("run_id")))
                return {**stored, "reused": True}
        started = _start(process, payload, key)
    return {**started, "reused": False}


def _key_conflict(key: str, process: str, run_id: str) -> ProcessRunError:
    return ProcessRunError(
        409, f"request_key {key!r} already belongs to a {process} run ({run_id}). "
             "Use a new key for a different request.",
        code="request_key_conflict", hint="Use a new key for a different request.",
    )


def _start(process: str, payload: dict[str, Any], request_key: Optional[str]) -> dict[str, Any]:
    if not isinstance(process, str) or "/" not in process:
        raise ProcessRunError(
            400, 'process must look like "video/trim", "image/<op>", "mesh/<op>", '
                 '"extension/<id>" or "model/<model id>"; see GET /automation/capabilities',
        )
    if not isinstance(payload, dict):
        raise ProcessRunError(400, "input must be an object")
    family, _, target = process.partition("/")
    if family not in (*_WORKERS, "model") or not target:
        raise ProcessRunError(404, f"Unknown process: {process}. See GET /automation/capabilities")

    run = ProcessRun(run_id=str(uuid.uuid4()), process=process, request_key=request_key)
    try:
        if family == "model":
            _start_model(run, target, payload)
        else:
            # Fail now, not in the queue, on what can be checked up front.
            _params(payload)
            if family == "video":
                from routers.video import get_video_op, resolve_video_op_input
                resolve_video_op_input(get_video_op(target), _path(payload))
            elif family == "image":
                from routers.image import _resolve_image_path
                _resolve_image_path(_path(payload))
                _pending_image_requirements(target, payload)
            elif family == "mesh":
                from routers.optimize import _resolve_input_path
                _resolve_input_path(_path(payload))
    except WorkspacePathError as exc:
        raise ProcessRunError(exc.status, exc.message, code=exc.code) from exc
    except HTTPException as exc:
        raise ProcessRunError(exc.status_code, _error_text(exc), code=_error_detail(exc)["code"]) from exc
    with _lock:
        _runs[run.run_id] = run
        if request_key is not None:
            _request_keys[request_key] = run.run_id
    _persist(run)
    if family != "model":
        _executor.submit(_execute, run, family, target, payload)
    return run.public()


def get(run_id: str) -> Optional[dict[str, Any]]:
    with _lock:
        run = _runs.get(run_id)
    if run is None:
        return process_run_store.get(run_id)
    _sync_model(run)
    return run.public()


def cancel(run_id: str) -> Optional[dict[str, Any]]:
    with _lock:
        run = _runs.get(run_id)
    if run is None:
        stored = process_run_store.get(run_id)
        # A run only the store knows has ended: there is nothing left to stop.
        return None if stored is None else {"cancelled": False, "status": stored.get("status")}
    _sync_model(run)
    if run.status in TERMINAL:
        return {"cancelled": False, "status": run.status}
    run.cancel_event.set()
    if run.generation_job_id is not None:
        from routers import generation
        asyncio.run(generation.cancel_job(run.generation_job_id))
        _sync_model(run)
    elif run.status == "pending":
        _finish(run, "cancelled")
    return {"cancelled": True, "status": run.status}


def list_recent(limit: int = 50, status: Optional[str] = None) -> list[dict[str, Any]]:
    """Newest first: the live runs, then the ones only the store still has."""
    with _lock:
        live = list(_runs.values())
    for run in live:
        _sync_model(run)
    records = {run.run_id: run.public() for run in live}
    for stored in process_run_store.list():
        records.setdefault(str(stored.get("run_id")), stored)
    listed = [record for record in records.values() if status is None or record.get("status") == status]
    listed.sort(key=lambda record: record.get("created_at") or 0, reverse=True)
    return listed[:limit]
