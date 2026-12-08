"""Validation shared by the API and the isolated model runner for video inputs."""
from pathlib import Path

from services.media.ffmpeg import VIDEO_EXTENSIONS, FfmpegError, FfmpegUnavailableError, probe
from services.scene_input import _inside, _relative

MAX_VIDEO_BYTES = 16 * 1024**3


def _checked(path: Path) -> Path:
    if not path.is_file():
        raise ValueError("Video input is not a file")
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        allowed = ", ".join(sorted(ext.lstrip(".") for ext in VIDEO_EXTENSIONS))
        raise ValueError(f"Unsupported video type {path.suffix or '(none)'}: use {allowed}")
    if path.stat().st_size > MAX_VIDEO_BYTES:
        raise ValueError("Video input exceeds the 16 GiB limit")
    try:
        info = probe(path)
    except FfmpegUnavailableError as exc:
        raise ValueError(f"Video input cannot be checked: {exc}") from exc
    except FfmpegError as exc:
        raise ValueError(f"Video input is not a readable video: {exc}") from exc
    if not info["has_video"]:
        raise ValueError("Video input has no video stream")
    return path


def validate_video_input(workspace: Path, video_path: str) -> Path:
    """Return the canonical path of a workspace video file.

    The path must be workspace-relative and free of traversal and symlinks
    (same rules as scene inputs), have a video extension, stay under the size
    limit, and hold a video stream ffprobe can read.
    """
    root = workspace.resolve(strict=True)
    try:
        resolved = _inside(root / _relative(video_path), root)
    except ValueError as exc:
        raise ValueError(str(exc).replace("Scene referenced path", "Video path")
                         .replace("Scene path", "Video path")) from exc
    return _checked(resolved)


def validate_video_output(workspace: Path, output_path: Path) -> Path:
    """Check what a model with `output: "video"` returned before it is published."""
    root = workspace.resolve(strict=True)
    try:
        resolved = Path(output_path).resolve(strict=True)
        relative = resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise ValueError("Generated video output is outside the workspace") from exc
    try:
        return validate_video_input(root, relative.as_posix())
    except ValueError as exc:
        raise ValueError(f"Generated video output is not a valid workspace video: {exc}") from exc
