"""Workspace files as agents see them: a data type per file, safe path
resolution, and a listing an agent can filter.

The renderer has its own asset library (electron/main/artifact-registry-service.ts)
for the 3D-focused Assets page. This module answers the simpler question an
agent asks over HTTP: "which files of type X are in the workspace?"
"""

import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Iterable, Optional

import services.generator_registry as registry
from services.media.ffmpeg import AUDIO_EXTENSIONS, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS

MESH_EXTENSIONS = frozenset({".glb", ".gltf", ".obj", ".stl", ".ply", ".splat", ".fbx"})
TEXT_EXTENSIONS = frozenset({".txt", ".md"})
ANIMATED_IMAGE_EXTENSIONS = frozenset({".gif"})
SCENE_MANIFEST = "scene-manifest.json"
FRAMES_INFO = "frames.json"
SKIPPED_DIRS = frozenset({"tmp", "temp", "cache", "__pycache__", "node_modules"})

DATA_TYPES = ("image", "video", "audio", "mesh", "text", "scene", "frames")
MAX_LISTED = 1000
MAX_SCANNED = 50_000


class WorkspacePathError(ValueError):
    """A caller-supplied path that cannot be used; `status` is the HTTP status."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def data_type_of(path: Path) -> Optional[str]:
    """The Modly data type of a workspace file or folder, None when it has none."""
    if path.is_dir():
        if (path / SCENE_MANIFEST).is_file():
            return "scene"
        if (path / FRAMES_INFO).is_file():
            return "frames"
        return None
    suffix = path.suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    if suffix in IMAGE_EXTENSIONS or suffix in ANIMATED_IMAGE_EXTENSIONS:
        return "image"
    if suffix in AUDIO_EXTENSIONS:
        return "audio"
    if suffix in MESH_EXTENSIONS:
        return "mesh"
    if suffix in TEXT_EXTENSIONS:
        return "text"
    return None


def resolve_workspace_path(
    raw_path: str,
    *,
    types: Optional[Iterable[str]] = None,
    what: str = "path",
) -> Path:
    """A caller's path as a resolved path inside the workspace.

    Accepts an absolute path or a workspace-relative one, and a leading
    `/workspace/` (the url form the API hands out). Checked after resolving,
    so `..` and symlinks leading out of the workspace are refused.
    `types` restricts the data types accepted.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise WorkspacePathError(400, "missing_path", f"{what} is required")
    cleaned = raw_path.strip()
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/"):]
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = registry.WORKSPACE_DIR / candidate
    resolved = candidate.resolve()
    if not registry.is_within_workspace(resolved):
        raise WorkspacePathError(
            403, "outside_workspace",
            f"{what} must be inside the workspace folder ({registry.WORKSPACE_DIR}). "
            "Copy the file into the workspace first.",
        )
    if not resolved.exists():
        raise WorkspacePathError(404, "not_found", f"{what} not found: {raw_path}")
    if types is not None:
        allowed = tuple(types)
        found = data_type_of(resolved)
        if found not in allowed:
            raise WorkspacePathError(
                400, "wrong_type",
                f"{what} must be {' or '.join(allowed)}; {resolved.name} is {found or 'not a supported file'}",
            )
    return resolved


def workspace_relative(path: Path) -> Optional[str]:
    try:
        return path.resolve().relative_to(registry.WORKSPACE_DIR.resolve()).as_posix()
    except ValueError:
        return None


def describe_file(path: Path) -> dict[str, Any]:
    """The reference to a workspace file that every agent-facing response uses."""
    relative = workspace_relative(path)
    described: dict[str, Any] = {
        "path": str(path.resolve()),
        "relative_path": relative,
        "type": data_type_of(path),
    }
    if relative is not None and path.is_file():
        described["url"] = f"/workspace/{relative}"
    return described


def list_assets(
    *,
    data_type: Optional[str] = None,
    folder: str = "",
    since: Optional[float] = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Workspace files (and scene / frames folders) with a data type, newest first."""
    workspace = registry.WORKSPACE_DIR.resolve()
    root = resolve_workspace_path(folder, what="folder") if folder else workspace
    if not root.is_dir():
        raise WorkspacePathError(400, "not_a_folder", f"folder is not a folder: {folder}")
    limit = max(1, min(MAX_LISTED, int(limit)))

    found: list[tuple[float, Path, str]] = []
    scanned = 0
    truncated = False
    for current, dirs, files in os.walk(root):
        here = Path(current)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d.lower() not in SKIPPED_DIRS)
        folder_type = data_type_of(here) if here != workspace else None
        if folder_type is not None:
            found.append((here.stat().st_mtime, here, folder_type))
            if folder_type == "frames":
                dirs[:] = []
                continue  # the frames are one asset, not hundreds of images
        for name in files:
            scanned += 1
            if scanned > MAX_SCANNED:
                truncated = True
                break
            if name.startswith("."):
                continue
            path = here / name
            kind = data_type_of(path)
            if kind is None:
                continue
            try:
                found.append((path.stat().st_mtime, path, kind))
            except OSError:
                continue
        if truncated:
            break

    matching = [
        item for item in found
        if (data_type is None or item[2] == data_type) and (since is None or item[0] > since)
    ]
    matching.sort(key=lambda item: item[0], reverse=True)
    assets = []
    for modified, path, kind in matching[:limit]:
        entry = describe_file(path)
        entry["type"] = kind
        entry["modified"] = round(modified, 3)
        if path.is_file():
            entry["size_bytes"] = path.stat().st_size
        assets.append(entry)
    return {
        "workspace": str(workspace),
        "assets": assets,
        "total": len(matching),
        "truncated": truncated or len(matching) > limit,
        "now": round(time.time(), 3),
    }


IMPORT_FOLDER = "Inputs"
MAX_IMPORT_BYTES = 16 * 1024**3


def import_file(raw_path: str, folder: str = IMPORT_FOLDER) -> dict[str, Any]:
    """Copy a file from anywhere on this machine into the workspace.

    Ops and models only read workspace files; this is how a headless caller
    brings one in. Only files with a Modly data type are accepted, the source
    is left untouched, and an existing workspace file is never overwritten.
    A file that is already in the workspace is returned as it is.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise WorkspacePathError(400, "missing_path", "path is required")
    source = Path(raw_path.strip()).expanduser()
    if not source.is_absolute():
        raise WorkspacePathError(400, "not_absolute", "path must be an absolute path to a file on this machine")
    source = source.resolve()
    if not source.is_file():
        raise WorkspacePathError(404, "not_found", f"File not found: {raw_path}")
    kind = data_type_of(source)
    if kind is None:
        raise WorkspacePathError(400, "wrong_type", f"{source.name} is not an image, video, audio, mesh or text file")
    if registry.is_within_workspace(source):
        return {**describe_file(source), "imported": False}
    if source.stat().st_size > MAX_IMPORT_BYTES:
        raise WorkspacePathError(400, "too_large", f"{source.name} is larger than the 16 GiB import limit")
    # No trailing space: Windows drops it, so "Inputs " would collide with "Inputs".
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9 _-]{0,62}[A-Za-z0-9_-])?", folder or ""):
        raise WorkspacePathError(400, "bad_folder", "folder must be a simple folder name")
    target_dir = registry.WORKSPACE_DIR / folder
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", source.stem).strip("-_")[:60] or kind
    target = target_dir / f"{stem}{source.suffix.lower()}"
    while target.exists():
        target = target_dir / f"{stem}-{secrets.token_hex(3)}{source.suffix.lower()}"
    shutil.copyfile(source, target)
    return {**describe_file(target), "imported": True, "source": str(source)}
