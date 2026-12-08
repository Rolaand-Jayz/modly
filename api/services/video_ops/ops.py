"""The built-in video operations, all run through ffmpeg.

Every operation writes a new file (or folder) in the workspace and leaves its
input untouched. H.264 output prefers the AMD hardware encoder (VAAPI on
Linux, AMF on Windows) and falls back to libx264; `details.encoder` always
says which one actually ran.
"""

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from services.media import ffmpeg
from services.media.ffmpeg import AUDIO_EXTENSIONS, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS

from .outputs import new_path
from .types import (
    VideoOpCancelled,
    VideoOpContext,
    VideoOpExecutionError,
    VideoOpInputError,
    VideoOpResult,
)

FRAMES_INFO = "frames.json"          # written beside extracted frames
MAX_FRAMES_WITHOUT_LIMIT = 20_000    # refuse to fill the disk by accident
THREADS_ENV = "MODLY_FFMPEG_THREADS"


def _threads() -> list[str]:
    """Software encodes use half the logical CPUs unless told otherwise, so a
    long encode does not pin every core of the user's machine."""
    raw = os.environ.get(THREADS_ENV)
    try:
        count = int(raw) if raw else max(1, (os.cpu_count() or 2) // 2)
    except ValueError:
        count = max(1, (os.cpu_count() or 2) // 2)
    return ["-threads", str(max(1, count))]


def _probe(path: Path, *, need_video: bool = True) -> dict[str, Any]:
    try:
        info = ffmpeg.probe(path)
    except ffmpeg.FfmpegUnavailableError as exc:
        raise VideoOpExecutionError(str(exc)) from exc
    except ffmpeg.FfmpegError as exc:
        raise VideoOpInputError(str(exc)) from exc
    if need_video and not info["has_video"]:
        raise VideoOpInputError(f"{path.name} has no video stream")
    return info


def _discard(target: Path) -> None:
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
    else:
        target.unlink(missing_ok=True)


def _run(args: Sequence[str], ctx: VideoOpContext, output: Path, *, duration: Optional[float], label: str) -> None:
    """Run ffmpeg; on any failure remove the partial output and raise a VideoOp error."""
    try:
        ffmpeg.run_ffmpeg(
            args, duration=duration, progress_cb=ctx.progress_cb, label=label,
            cancel_event=ctx.cancel_event,
        )
    except ffmpeg.FfmpegCancelled as exc:
        _discard(output)
        raise VideoOpCancelled("Cancelled") from exc
    except (ffmpeg.FfmpegError, ffmpeg.FfmpegUnavailableError) as exc:
        _discard(output)
        raise VideoOpExecutionError(str(exc)) from exc


def _h264(
    ctx: VideoOpContext,
    output: Path,
    *,
    inputs: Sequence[str],
    video_filters: Sequence[str] = (),
    graph: Optional[str] = None,
    maps: Sequence[str] = (),
    audio_args: Sequence[str] = (),
    extra: Sequence[str] = (),
    duration: Optional[float],
    label: str,
    prefer: str = "auto",
    crf: int = 18,
) -> str:
    """Encode one H.264 file and return the encoder that produced it.

    Give either `video_filters` (a simple chain on the first video stream) or
    `graph`, a filter_complex that ends in a `[v]` pad (and maps its own audio).
    With `prefer="auto"` a hardware failure (a size the GPU encoder refuses,
    for example) is retried once in software.
    """
    try:
        encoder = ffmpeg.choose_encoder(prefer, crf)
    except ffmpeg.FfmpegUnavailableError as exc:
        raise VideoOpExecutionError(str(exc)) from exc
    except (ffmpeg.FfmpegError, ValueError) as exc:
        raise VideoOpInputError(str(exc)) from exc

    def build(enc: ffmpeg.Encoder) -> list[str]:
        even = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        tail = ",".join([even, *enc.filters])
        args = [*enc.global_args, *inputs]
        if graph is not None:
            args += ["-filter_complex", f"{graph};[v]{tail}[vout]", "-map", "[vout]", *maps]
        else:
            args += ["-vf", ",".join([*video_filters, tail]), *maps]
        args += [*enc.codec_args, *([] if enc.hardware else _threads()), *audio_args, *extra]
        if output.suffix.lower() in (".mp4", ".mov", ".m4v"):
            args += ["-movflags", "+faststart"]
        return [*args, str(output)]

    try:
        _run(build(encoder), ctx, output, duration=duration, label=label)
        return encoder.name
    except VideoOpExecutionError:
        if not (encoder.hardware and prefer == "auto" and not os.environ.get(ffmpeg.ENCODER_ENV)):
            raise
    software = ffmpeg.choose_encoder("libx264", crf)
    _run(build(software), ctx, output, duration=duration, label=label)
    return software.name


def _result(path: Path, encoder: Optional[str] = None, **extra: Any) -> VideoOpResult:
    details: dict[str, Any] = dict(_probe(path, need_video=False))
    details.pop("path", None)
    if encoder:
        details["encoder"] = encoder
    details.update(extra)
    return VideoOpResult(path=path, details=details)


AAC = ("-c:a", "aac", "-b:a", "192k")
KEEP_AUDIO = ("-map", "0:v:0", "-map", "0:a:0?")


# ------------------------------------------------------------------ #
# Inspect
# ------------------------------------------------------------------ #

def probe_video(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = dict(_probe(path, need_video=False))
    info.pop("path", None)
    return VideoOpResult(path=None, details=info)


def thumbnail(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path)
    duration = info.get("duration") or 0.0
    at = min(float(params["time"]), max(0.0, duration - 0.05)) if duration else 0.0
    output = new_path(ctx.images_dir, path.name, "thumb", ".png")
    args = ["-ss", f"{at:.3f}", "-i", str(path), "-frames:v", "1"]
    if params["width"]:
        args += ["-vf", f"scale={int(params['width'])}:-2:flags=lanczos"]
    _run([*args, str(output)], ctx, output, duration=None, label="Thumbnail")
    if not output.is_file():
        raise VideoOpExecutionError("No frame could be read at that time")
    return VideoOpResult(path=output, details={"time": round(at, 3), "source": str(path)})


# ------------------------------------------------------------------ #
# Frames
# ------------------------------------------------------------------ #

def extract_frames(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path)
    source_fps = info.get("fps") or 0.0
    duration = info.get("duration") or 0.0
    start = float(params["start"])
    end = float(params["end"]) or duration
    if duration and start >= duration:
        raise VideoOpInputError(f"start ({start} s) is past the end of the video ({duration:.2f} s)")
    if end and end <= start:
        raise VideoOpInputError("end must be greater than start")
    span = max(0.0, (end or duration) - start)

    fps, every_n = float(params["fps"]), int(params["every_n"])
    filters: list[str] = []
    if fps > 0:
        filters.append(f"fps={fps:g}")
        effective = fps
    elif every_n > 1:
        filters.append(f"select=not(mod(n\\,{every_n}))")
        effective = source_fps / every_n if source_fps else 0.0
    else:
        effective = source_fps
    if params["width"]:
        filters.append(f"scale={int(params['width'])}:-2:flags=lanczos")

    limit = int(params["max_frames"])
    expected = int(span * effective) if effective else 0
    if not limit and expected > MAX_FRAMES_WITHOUT_LIMIT:
        raise VideoOpInputError(
            f"This would write about {expected} frames. Set max_frames, a lower fps, "
            f"every_n, or a start/end range (limit without max_frames: {MAX_FRAMES_WITHOUT_LIMIT})."
        )

    extension = ".jpg" if params["format"] == "jpg" else ".png"
    folder = new_path(ctx.videos_dir, path.name, "frames", "")
    folder.mkdir(parents=True)
    args = ["-ss", f"{start:.3f}", "-i", str(path)]
    if span and (params["end"] or start):
        args += ["-t", f"{span:.3f}"]
    if filters:
        args += ["-vf", ",".join(filters)]
    args += ["-fps_mode", "vfr", "-map", "0:v:0"]
    if limit:
        args += ["-frames:v", str(limit)]
    if extension == ".jpg":
        args += ["-q:v", "2"]
    args += ["-start_number", "1", str(folder / f"frame_%06d{extension}")]
    _run(args, ctx, folder, duration=span or None, label="Extracting frames")

    frames = sorted(folder.glob(f"frame_*{extension}"))
    if not frames:
        _discard(folder)
        raise VideoOpExecutionError("No frames were written")
    facts = {
        "frame_count": len(frames),
        "fps": round(effective, 4) if effective else None,
        "pattern": f"frame_%06d{extension}",
        "first_frame": str(frames[0]),
        "last_frame": str(frames[-1]),
        "source": str(path),
        "source_has_audio": info["has_audio"],
    }
    # Lets frames_to_video rebuild at the right speed without being told the fps.
    (folder / FRAMES_INFO).write_text(json.dumps(facts, indent=2), encoding="utf-8")
    return VideoOpResult(path=folder, details=facts)


def _natural(path: Path) -> list[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", path.name)]


def _frame_files(folder: Path) -> list[Path]:
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS]
    return sorted(files, key=_natural)


def frames_to_video(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    frames = _frame_files(path)
    if not frames:
        raise VideoOpInputError(f"No png, jpg or webp images in {path.name}")

    fps = float(params["fps"])
    source_audio: Optional[Path] = None
    info_file = path / FRAMES_INFO
    recorded: dict[str, Any] = {}
    if info_file.is_file():
        try:
            recorded = json.loads(info_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            recorded = {}
    if fps <= 0:
        fps = float(recorded.get("fps") or 24.0)

    audio_param = str(params["audio"]).strip()
    audio_note = "none"
    if audio_param:
        source_audio = ctx.resolve(audio_param)
        if _probe(source_audio, need_video=False)["has_audio"]:
            audio_note = f"from {source_audio.name}"
        elif source_audio.suffix.lower() in VIDEO_EXTENSIONS:
            # "Keep the original clip's sound" on a silent clip: the faithful
            # result is a silent video, not a failed rebuild.
            audio_note = f"none: {source_audio.name} has no sound"
            source_audio = None
        else:
            raise VideoOpInputError(f"{source_audio.name} has no audio stream")

    first = _probe(frames[0])
    width, height = int(first["width"]) // 2 * 2, int(first["height"]) // 2 * 2
    if width < 2 or height < 2:
        raise VideoOpInputError("Frames are too small to encode")

    output = new_path(ctx.videos_dir, path.name, "video", ".mp4")
    duration = len(frames) / fps
    # A list file handles any file names (image sequences need gap-free numbering).
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as listing:
        for frame in frames:
            escaped = str(frame.resolve()).replace("'", "'\\''")
            listing.write(f"file '{escaped}'\nduration {1.0 / fps:.9f}\n")
        list_path = Path(listing.name)
    try:
        inputs = ["-f", "concat", "-safe", "0", "-i", str(list_path)]
        maps = ["-map", "0:v:0"]
        audio_args: list[str] = []
        if source_audio is not None:
            inputs += ["-i", str(source_audio)]
            maps += ["-map", "1:a:0"]
            audio_args = [*AAC, "-shortest"]
        encoder = _h264(
            ctx, output, inputs=inputs,
            # One output frame per image, at exact k/fps timestamps.
            video_filters=[f"scale={width}:{height}:flags=lanczos", "setsar=1", f"setpts=N/({fps:g}*TB)"],
            maps=maps, audio_args=audio_args, extra=["-r", f"{fps:g}"],
            duration=duration, label="Building video", prefer=params["encoder"], crf=int(params["quality"]),
        )
    finally:
        list_path.unlink(missing_ok=True)
    return _result(output, encoder, frames_used=len(frames), audio=audio_note)


# ------------------------------------------------------------------ #
# Edit
# ------------------------------------------------------------------ #

def trim(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path)
    duration = info.get("duration") or 0.0
    start = float(params["start"])
    end = float(params["end"]) or duration
    if duration and start >= duration:
        raise VideoOpInputError(f"start ({start} s) is past the end of the video ({duration:.2f} s)")
    if end <= start:
        raise VideoOpInputError("end must be greater than start")
    span = min(end, duration or end) - start
    output = new_path(ctx.videos_dir, path.name, "trim", ".mp4")
    encoder = _h264(
        ctx, output, inputs=["-ss", f"{start:.3f}", "-i", str(path), "-t", f"{span:.3f}"],
        maps=KEEP_AUDIO, audio_args=AAC, duration=span, label="Trimming",
        prefer=params["encoder"], crf=int(params["quality"]),
    )
    return _result(output, encoder, start=start, end=round(start + span, 3))


def resize(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path)
    width, height = int(params["width"]), int(params["height"])
    if not width and not height:
        raise VideoOpInputError("Give a width, a height, or both")
    output = new_path(ctx.videos_dir, path.name, "resize", ".mp4")
    encoder = _h264(
        ctx, output, inputs=["-i", str(path)],
        video_filters=[f"scale={width or -2}:{height or -2}:flags=lanczos", "setsar=1"],
        maps=KEEP_AUDIO, audio_args=AAC, duration=info.get("duration"), label="Resizing",
        prefer=params["encoder"], crf=int(params["quality"]),
    )
    return _result(output, encoder)


def fps_convert(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path)
    fps = float(params["fps"])
    output = new_path(ctx.videos_dir, path.name, f"{fps:g}fps".replace(".", "_"), ".mp4")
    encoder = _h264(
        ctx, output, inputs=["-i", str(path)], video_filters=[f"fps={fps:g}"],
        maps=KEEP_AUDIO, audio_args=AAC, extra=["-r", f"{fps:g}"],
        duration=info.get("duration"), label="Changing frame rate",
        prefer=params["encoder"], crf=int(params["quality"]),
    )
    return _result(output, encoder, source_fps=info.get("fps"))


# ------------------------------------------------------------------ #
# Compose
# ------------------------------------------------------------------ #

def concat(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    others = [ctx.resolve(raw) for raw in params["clips"]]
    if not others:
        raise VideoOpInputError("clips must list at least one more video to append")
    clips = [path, *others]
    infos = [_probe(clip) for clip in clips]
    first = infos[0]
    width, height = int(first["width"]) // 2 * 2, int(first["height"]) // 2 * 2
    fps = first.get("fps") or 24.0
    with_audio = all(info["has_audio"] for info in infos)

    inputs: list[str] = []
    parts: list[str] = []
    pads = ""
    for index, clip in enumerate(clips):
        inputs += ["-i", str(clip)]
        # Every clip is fitted to the first clip's size and frame rate (letterboxed, never stretched).
        parts.append(
            f"[{index}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:g}[v{index}]"
        )
        pads += f"[v{index}]"
        if with_audio:
            parts.append(f"[{index}:a:0]aresample=48000,aformat=channel_layouts=stereo[a{index}]")
            pads += f"[a{index}]"
    parts.append(f"{pads}concat=n={len(clips)}:v=1:a={1 if with_audio else 0}[v]" + ("[a]" if with_audio else ""))

    total = sum(info.get("duration") or 0.0 for info in infos)
    output = new_path(ctx.videos_dir, path.name, "concat", ".mp4")
    encoder = _h264(
        ctx, output, inputs=inputs, graph=";".join(parts),
        maps=["-map", "[a]"] if with_audio else [], audio_args=AAC if with_audio else [],
        duration=total or None, label="Joining clips",
        prefer=params["encoder"], crf=int(params["quality"]),
    )
    audio_note = "kept" if with_audio else (
        "dropped: not every clip has an audio track" if any(i["has_audio"] for i in infos) else "none"
    )
    return _result(output, encoder, clips=len(clips), audio=audio_note)


def add_audio(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path)
    raw_audio = str(params["audio"]).strip()
    if not raw_audio:
        raise VideoOpInputError("audio is required: the path of an audio (or video) file in the workspace")
    audio = ctx.resolve(raw_audio)
    if not _probe(audio, need_video=False)["has_audio"]:
        raise VideoOpInputError(f"{audio.name} has no audio stream")

    # The video stream is copied, not re-encoded, so the container stays the same family.
    suffix = path.suffix.lower()
    extension = suffix if suffix in (".webm", ".mkv", ".mov") else ".mp4"
    codec = ["-c:a", "libopus", "-b:a", "160k"] if extension == ".webm" else list(AAC)
    mix = params["mode"] == "mix" and info["has_audio"]
    output = new_path(ctx.videos_dir, path.name, "audio", extension)
    args = ["-i", str(path), "-i", str(audio)]
    if mix:
        args += ["-filter_complex", "[0:a:0][1:a:0]amix=inputs=2:duration=first:normalize=0[a]",
                 "-map", "0:v:0", "-map", "[a]"]
    elif params["fit"] == "video":
        # Pad the new audio with silence (or cut it) to exactly the video's length.
        args += ["-filter_complex", "[1:a:0]apad[a]", "-map", "0:v:0", "-map", "[a]", "-shortest"]
    else:
        args += ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    args += ["-c:v", "copy", *codec]
    if extension in (".mp4", ".mov"):
        args += ["-movflags", "+faststart"]
    _run([*args, str(output)], ctx, output, duration=info.get("duration"), label="Adding audio")
    return _result(output, None, mode="mix" if mix else "replace", audio_source=str(audio))


def extract_audio(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path, need_video=False)
    if not info["has_audio"]:
        raise VideoOpInputError(f"{path.name} has no audio stream")
    codecs = {"wav": ["-c:a", "pcm_s16le"], "flac": ["-c:a", "flac"], "m4a": list(AAC)}
    kind = params["format"]
    output = new_path(ctx.workspace_dir / "Audio", path.name, "audio", f".{kind}")
    _run(["-i", str(path), "-vn", "-map", "0:a:0", *codecs[kind], str(output)], ctx, output,
         duration=info.get("duration"), label="Extracting audio")
    return _result(output)


# ------------------------------------------------------------------ #
# Convert
# ------------------------------------------------------------------ #

def to_gif(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path)
    fps, width = float(params["fps"]), int(params["width"])
    # `width` is a ceiling: a clip narrower than it keeps its own size.
    if width and info.get("width") and width >= int(info["width"]):
        width = 0
    scale = f",scale={width}:-2:flags=lanczos" if width else ""
    graph = f"[0:v:0]fps={fps:g}{scale},split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=sierra2_4a"
    output = new_path(ctx.videos_dir, path.name, "gif", ".gif")
    _run(["-i", str(path), "-filter_complex", graph, "-loop", "0", str(output)], ctx, output,
         duration=info.get("duration"), label="Making GIF")
    made = ffmpeg.probe(output)
    return VideoOpResult(path=output, details={
        "fps": fps, "width": made.get("width"), "height": made.get("height"),
        "size_bytes": output.stat().st_size, "duration": info.get("duration"),
    })


def to_webm(path: Path, params: Mapping[str, Any], ctx: VideoOpContext) -> VideoOpResult:
    info = _probe(path)
    output = new_path(ctx.videos_dir, path.name, "webm", ".webm")
    args = ["-i", str(path), "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", str(int(params["quality"])),
            "-row-mt", "1", "-cpu-used", "4", "-pix_fmt", "yuv420p", *_threads(),
            "-c:a", "libopus", "-b:a", "128k", str(output)]
    _run(args, ctx, output, duration=info.get("duration"), label="Converting to WebM")
    return _result(output, "libvpx-vp9")


__all__ = [
    "AUDIO_EXTENSIONS", "FRAMES_INFO", "VIDEO_EXTENSIONS",
    "add_audio", "concat", "extract_audio", "extract_frames", "fps_convert",
    "frames_to_video", "probe_video", "resize", "thumbnail", "to_gif", "to_webm", "trim",
]
