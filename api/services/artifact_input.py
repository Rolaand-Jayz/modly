"""Typed model artifact inputs shared by the API, worker bridge, and runner."""
from dataclasses import dataclass
from pathlib import Path

from services.scene_input import validate_scene_input
from services.video_input import validate_video_input

SUPPORTED_ARTIFACT_INPUTS = frozenset({"scene", "video"})

# The param a generator reads its validated input path from, per kind.
ARTIFACT_PATH_PARAMS = {
    "scene": "scene_manifest_path",
    "video": "video_path",
}

# Transport parameters set by the host; callers must not be able to forge them.
RESERVED_ARTIFACT_PARAMS = frozenset({
    "artifact_path", "input_kind", "input_path", "scene_path", "scene_manifest_path",
    "video_path",
})


@dataclass(frozen=True)
class TypedArtifactInput:
    kind: str
    path: Path


def validate_artifact_input(workspace: Path, kind: str, input_path: str) -> TypedArtifactInput:
    if kind not in SUPPORTED_ARTIFACT_INPUTS:
        raise ValueError(f"Unsupported artifact input kind: {kind}")
    if kind == "scene":
        return TypedArtifactInput(kind="scene", path=validate_scene_input(workspace, input_path))
    if kind == "video":
        return TypedArtifactInput(kind="video", path=validate_video_input(workspace, input_path))
    raise ValueError(f"Unsupported artifact input kind: {kind}")


def artifact_path_param(kind: str) -> str:
    """Name of the reserved param that carries a typed input's validated path."""
    try:
        return ARTIFACT_PATH_PARAMS[kind]
    except KeyError as exc:
        raise ValueError(f"Unsupported artifact input kind: {kind}") from exc


def revalidate_artifact_input(workspace: Path, value: TypedArtifactInput) -> TypedArtifactInput:
    try:
        relative = value.path.resolve(strict=True).relative_to(workspace.resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise ValueError("Artifact input is outside the workspace") from exc
    return validate_artifact_input(workspace, value.kind, relative.as_posix())
