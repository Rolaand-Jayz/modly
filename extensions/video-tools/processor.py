"""Video Tools: a Modly process extension that works on video files.

Protocol (the same for the app and for headless runs):
  stdin   one JSON line  {input: {filePath, nodeId}, params, workspaceDir, tempDir}
  stdout  JSON lines     {type: progress|log|done|error, ...}

It uses Modly's own ffmpeg helper (MODLY_API_DIR is set by the host), so the
result is encoded with the AMD hardware encoder when one works and with
libx264 otherwise.
"""
import json
import os
import secrets
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.environ.get("MODLY_API_DIR", ""))

from services.media import ffmpeg  # noqa: E402  (needs MODLY_API_DIR on the path)


def emit(message: dict) -> None:
    print(json.dumps(message), flush=True)


def progress(base: int, span: int):
    def report(percent: int, label: str = "") -> None:
        emit({"type": "progress", "percent": base + percent * span // 100, "label": label})
    return report


def output_path(workspace: Path, source: Path, tag: str) -> Path:
    folder = workspace / "Videos"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return folder / f"{source.stem[:60]}-{tag}-{stamp}-{secrets.token_hex(3)}.mp4"


def encode(source: Path, target: Path, temp: Path, filters: list[str], duration, label: str, report, extra=()) -> str:
    """One H.264 encode keeping the audio; returns the encoder used.

    The file is written in the temp folder and moved into the workspace only
    when it is complete, so a cancelled run leaves no half-written video there.
    """
    with tempfile.TemporaryDirectory(dir=temp) as work:
        draft = Path(work) / target.name

        def run(encoder: ffmpeg.Encoder) -> None:
            before, after = ffmpeg.encode_args(encoder, filters)
            ffmpeg.run_ffmpeg(
                [*before, "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?", *after,
                 "-c:a", "aac", "-b:a", "192k", *extra, str(draft)],
                duration=duration, progress_cb=report, label=label,
            )

        encoder = ffmpeg.choose_encoder()
        try:
            run(encoder)
        except ffmpeg.FfmpegError:
            if not encoder.hardware:
                raise
            draft.unlink(missing_ok=True)
            encoder = ffmpeg.choose_encoder("libx264")
            run(encoder)
        shutil.move(str(draft), str(target))
    return encoder.name


def filter_path(path: Path) -> str:
    """A path as a filter option value (ffmpeg splits options on ':' and '\\')."""
    return str(path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def stabilize(source: Path, workspace: Path, temp: Path, params: dict, info: dict) -> Path:
    smoothing = int(params.get("smoothing", 15))
    shakiness = int(params.get("shakiness", 5))
    zoom = float(params.get("zoom", 0.0))
    duration = info.get("duration")
    with tempfile.TemporaryDirectory(dir=temp) as work:
        transforms = Path(work) / "transforms.trf"
        ffmpeg.run_ffmpeg(
            ["-i", str(source), "-vf",
             f"vidstabdetect=shakiness={shakiness}:accuracy=15:result='{filter_path(transforms)}'",
             "-an", "-f", "null", "-"],
            duration=duration, progress_cb=progress(0, 45), label="Measuring camera shake",
        )
        if not transforms.is_file():
            raise RuntimeError("The stabilizer could not measure any motion in this video")
        target = output_path(workspace, source, "stabilized")
        zoom_option = f":zoom={zoom:g}:optzoom=0" if zoom > 0 else ":optzoom=1"
        encode(
            source, target, temp,
            [f"vidstabtransform=input='{filter_path(transforms)}':smoothing={smoothing}{zoom_option}",
             "unsharp=5:5:0.8:3:3:0.4"],
            duration, "Stabilizing", progress(45, 55),
        )
    return target


def smooth_fps(source: Path, workspace: Path, temp: Path, params: dict, info: dict) -> Path:
    fps = float(params.get("fps", 60.0))
    method = params.get("method", "motion")
    if method == "motion":
        chain = f"minterpolate=fps={fps:g}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1"
    else:
        chain = f"minterpolate=fps={fps:g}:mi_mode=blend"
    target = output_path(workspace, source, f"{fps:g}fps".replace(".", "_"))
    encode(source, target, temp, [chain], info.get("duration"), "Creating in-between frames",
           progress(0, 100), extra=["-r", f"{fps:g}"])
    return target


NODES = {"stabilize": stabilize, "smooth_fps": smooth_fps}


def main() -> None:
    message = json.loads(sys.stdin.readline())
    payload = message.get("input") or {}
    node = message.get("nodeId") or payload.get("nodeId") or "stabilize"
    if node not in NODES:
        raise ValueError(f"Unknown Video Tools node: {node}")
    raw = payload.get("filePath")
    if not raw:
        raise ValueError("Video Tools needs a video file")
    source = Path(raw)
    if not source.is_file():
        raise ValueError(f"Video file not found: {source}")
    info = ffmpeg.probe(source)
    if not info["has_video"]:
        raise ValueError(f"{source.name} has no video stream")
    target = NODES[node](
        source, Path(message["workspaceDir"]), Path(message.get("tempDir") or tempfile.gettempdir()),
        message.get("params") or {}, info,
    )
    emit({"type": "done", "result": {"filePath": str(target)}})


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # reported to the host; the exit code stays 0 so the message is what the user sees
        emit({"type": "error", "message": str(exc)})
