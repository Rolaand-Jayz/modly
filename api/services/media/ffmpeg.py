"""The one place that finds and runs ffmpeg / ffprobe.

Standard library only: the isolated model runner imports this (through
services.video_input) inside an extension's own environment.

Nothing here pretends: when ffmpeg or ffprobe is missing every caller gets
FfmpegUnavailableError, never an empty result or an untouched copy.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from services.child_processes import tied_to_parent

VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".webm", ".mkv", ".m4v"})
AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})

PROBE_TIMEOUT_SECONDS = 30.0
ENCODER_ENV = "MODLY_FFMPEG_ENCODER"   # e.g. libx264, h264_vaapi, h264_amf
VAAPI_DEVICE_ENV = "MODLY_VAAPI_DEVICE"
DEFAULT_VAAPI_DEVICE = "/dev/dri/renderD128"

ProgressCallback = Callable[[int, str], None]


class FfmpegUnavailableError(RuntimeError):
    """ffmpeg or ffprobe is not installed (or not on PATH)."""


class FfmpegError(RuntimeError):
    """ffmpeg or ffprobe ran and failed."""


class FfmpegCancelled(RuntimeError):
    """The caller's cancel event was set while ffmpeg was running."""


def find_tool(name: str) -> str:
    """Path of `ffmpeg` or `ffprobe`: MODLY_FFMPEG / MODLY_FFPROBE first, then PATH."""
    override = os.environ.get(f"MODLY_{name.upper()}")
    if override:
        if Path(override).is_file():
            return override
        raise FfmpegUnavailableError(f"MODLY_{name.upper()} points to a missing file: {override}")
    found = shutil.which(name)
    if not found:
        raise FfmpegUnavailableError(
            f"{name} was not found. Install FFmpeg and make sure `{name}` is on PATH "
            f"(or set MODLY_{name.upper()})."
        )
    return found


def is_available() -> bool:
    try:
        find_tool("ffmpeg")
        find_tool("ffprobe")
    except FfmpegUnavailableError:
        return False
    return True


def _no_window() -> dict:
    # Keep a console window from flashing on Windows.
    return {"creationflags": 0x08000000} if sys.platform == "win32" else {}


def _fraction(value: Any) -> Optional[float]:
    try:
        number = float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return None
    return number if number > 0 else None


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def probe(path: Path) -> dict[str, Any]:
    """Describe a media file. Raises FfmpegError when ffprobe cannot read it.

    Keys: path, format, duration (seconds), size_bytes, has_video, has_audio,
    and when there is a video stream: width, height, fps, frame_count
    (estimated from duration when the container does not store it),
    video_codec, pixel_format; with audio: audio_codec, sample_rate, channels.
    """
    path = Path(path)
    command = [
        find_tool("ffprobe"), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "--", str(path),
    ]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS, **_no_window(),
        )
    except subprocess.TimeoutExpired as exc:
        raise FfmpegError(f"ffprobe timed out reading {path.name}") from exc
    if done.returncode != 0:
        raise FfmpegError(f"ffprobe could not read {path.name}: {done.stderr.strip()[-400:]}")
    try:
        data = json.loads(done.stdout)
    except json.JSONDecodeError as exc:
        raise FfmpegError(f"ffprobe returned unreadable output for {path.name}") from exc

    streams = data.get("streams") or []
    container = data.get("format") or {}
    # A cover image in an audio file is reported as a video stream; it is not one.
    video = next(
        (s for s in streams if s.get("codec_type") == "video"
         and not (s.get("disposition") or {}).get("attached_pic")),
        None,
    )
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = _number(container.get("duration"))
    info: dict[str, Any] = {
        "path": str(path),
        "format": container.get("format_name"),
        "duration": duration,
        "size_bytes": int(_number(container.get("size")) or 0) or None,
        "has_video": video is not None,
        "has_audio": audio is not None,
    }
    if video is not None:
        fps = _fraction(video.get("avg_frame_rate")) or _fraction(video.get("r_frame_rate"))
        frames = _number(video.get("nb_frames"))
        stream_duration = _number(video.get("duration")) or duration
        if not frames and fps and stream_duration:
            frames = round(fps * stream_duration)
        info.update({
            "width": video.get("width"),
            "height": video.get("height"),
            "fps": round(fps, 4) if fps else None,
            "frame_count": int(frames) if frames else None,
            "video_codec": video.get("codec_name"),
            "pixel_format": video.get("pix_fmt"),
        })
    if audio is not None:
        info.update({
            "audio_codec": audio.get("codec_name"),
            "sample_rate": int(_number(audio.get("sample_rate")) or 0) or None,
            "channels": audio.get("channels"),
        })
    return info


_TIME = re.compile(r"out_time_(?:us|ms)=(\d+)")


def run_ffmpeg(
    args: Sequence[str],
    *,
    duration: Optional[float] = None,
    progress_cb: Optional[ProgressCallback] = None,
    label: str = "Encoding",
    cancel_event: Optional[threading.Event] = None,
    timeout: Optional[float] = 3600.0,
) -> None:
    """Run ffmpeg with `args` (everything after the binary). Raises on failure.

    With `duration` (seconds of output expected) and `progress_cb`, reports a
    0..100 percentage read from ffmpeg's own progress output.
    """
    command = [find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
               "-progress", "pipe:1", "-nostats", *args]
    if cancel_event is not None and cancel_event.is_set():
        raise FfmpegCancelled("Cancelled")
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=errors, text=True,
            encoding="utf-8", errors="replace", **_no_window(), **tied_to_parent(),
        )
        started = time.monotonic()
        stop_watch = threading.Event()
        reason: list[str] = []

        def watch() -> None:
            while not stop_watch.wait(0.2):
                if cancel_event is not None and cancel_event.is_set():
                    reason.append("cancelled")
                elif timeout is not None and time.monotonic() - started > timeout:
                    reason.append("timeout")
                else:
                    continue
                process.kill()
                return

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            assert process.stdout is not None
            for line in process.stdout:
                match = _TIME.match(line)
                if match and duration and progress_cb:
                    # Both keys carry microseconds (out_time_ms is a long-standing misnomer).
                    seconds = int(match.group(1)) / 1_000_000
                    progress_cb(max(0, min(99, int(seconds / duration * 100))), label)
            code = process.wait()
        finally:
            stop_watch.set()
            watcher.join(timeout=1.0)
            if process.poll() is None:
                process.kill()
                process.wait()
            if process.stdout is not None:
                process.stdout.close()
        if reason == ["cancelled"]:
            raise FfmpegCancelled("Cancelled")
        if reason == ["timeout"]:
            raise FfmpegError(f"ffmpeg did not finish within {int(timeout or 0)} s")
        if code != 0:
            errors.seek(0)
            message = errors.read().decode("utf-8", errors="replace").strip()
            raise FfmpegError(message[-1200:] or f"ffmpeg exited with code {code}")
    if progress_cb:
        progress_cb(100, label)


# ------------------------------------------------------------------ #
# Encoder choice: AMD hardware first, software as the fallback
# ------------------------------------------------------------------ #

@dataclass(frozen=True)
class Encoder:
    """How to encode H.264 with one encoder.

    `global_args` go before the inputs, `filters` are appended to the video
    filter chain (hardware upload), `codec_args` go before the output.
    """

    name: str
    hardware: bool
    global_args: tuple[str, ...] = ()
    filters: tuple[str, ...] = ()
    codec_args: tuple[str, ...] = ()

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "hardware": self.hardware}


def _quality(crf: int) -> int:
    return max(0, min(51, int(crf)))


def _encoder(name: str, crf: int = 18) -> Encoder:
    q = _quality(crf)
    if name == "h264_vaapi":
        device = os.environ.get(VAAPI_DEVICE_ENV) or DEFAULT_VAAPI_DEVICE
        return Encoder(
            name, True,
            global_args=("-vaapi_device", device),
            filters=("format=nv12", "hwupload"),
            codec_args=("-c:v", "h264_vaapi", "-rc_mode", "CQP", "-qp", str(q)),
        )
    if name == "h264_amf":
        return Encoder(
            name, True,
            filters=("format=nv12",),
            codec_args=("-c:v", "h264_amf", "-rc", "cqp", "-qp_i", str(q), "-qp_p", str(q),
                        "-qp_b", str(q), "-quality", "quality"),
        )
    if name == "libx264":
        return Encoder(
            name, False,
            filters=("format=yuv420p",),
            codec_args=("-c:v", "libx264", "-preset", "medium", "-crf", str(q)),
        )
    raise ValueError(f"Unsupported encoder {name!r}: use libx264, h264_vaapi or h264_amf")


def _candidates() -> tuple[str, ...]:
    # AMD first: VAAPI is the AMD path on Linux, AMF on Windows. Software last.
    if sys.platform == "win32":
        return ("h264_amf", "libx264")
    if sys.platform.startswith("linux"):
        return ("h264_vaapi", "libx264")
    return ("libx264",)


def _works(encoder: Encoder) -> bool:
    """Encode a few generated frames to nowhere: the only honest availability test.

    A listed encoder can still fail at run time (no render node, a driver
    without H.264 encode), so listing `ffmpeg -encoders` is not enough.
    """
    filters = ",".join(encoder.filters)
    args = [*encoder.global_args, "-f", "lavfi", "-i", "testsrc2=size=256x144:rate=10:duration=0.3"]
    if filters:
        args += ["-vf", filters]
    args += [*encoder.codec_args, "-f", "null", "-"]
    try:
        run_ffmpeg(args, timeout=20.0)
    except (FfmpegError, FfmpegUnavailableError, FfmpegCancelled, OSError):
        return False
    return True


_chosen: dict[str, str] = {}
_choice_lock = threading.Lock()


def reset_encoder_cache() -> None:
    with _choice_lock:
        _chosen.clear()


def choose_encoder(prefer: str = "auto", crf: int = 18) -> Encoder:
    """The H.264 encoder to use.

    `prefer` is "auto" or an encoder name. MODLY_FFMPEG_ENCODER overrides
    "auto". A named encoder that does not work is an error; "auto" tries the
    platform's hardware encoder and falls back to libx264. The test encode
    runs once per process and is cached.
    """
    requested = prefer if prefer and prefer != "auto" else (os.environ.get(ENCODER_ENV) or "auto")
    if requested != "auto":
        encoder = _encoder(requested, crf)
        with _choice_lock:
            known = _chosen.get(requested)
        if known is None:
            ok = _works(encoder)
            with _choice_lock:
                _chosen[requested] = "yes" if ok else "no"
            known = _chosen[requested]
        if known != "yes":
            raise FfmpegError(f"The encoder {requested} is not usable on this machine")
        return encoder

    with _choice_lock:
        cached = _chosen.get("auto")
    if cached is None:
        cached = next((name for name in _candidates() if _works(_encoder(name, crf))), "")
        with _choice_lock:
            _chosen["auto"] = cached
    if not cached:
        find_tool("ffmpeg")  # the clearer error when ffmpeg itself is missing
        raise FfmpegError("No working H.264 encoder was found (tried: " + ", ".join(_candidates()) + ")")
    return _encoder(cached, crf)


def encode_args(encoder: Encoder, filters: Sequence[str] = ()) -> tuple[list[str], list[str]]:
    """(args before the inputs, args before the output) for one H.264 mp4 encode.

    `filters` is the caller's own video filter chain; the encoder's pixel
    format / upload step is appended, and odd sizes are rounded down to even
    because H.264 4:2:0 needs even dimensions.
    """
    chain = [*filters, "scale=trunc(iw/2)*2:trunc(ih/2)*2", *encoder.filters]
    return list(encoder.global_args), ["-vf", ",".join(chain), *encoder.codec_args, "-movflags", "+faststart"]


def summary() -> Mapping[str, Any]:
    """What an agent needs to know before asking for video work."""
    if not is_available():
        return {"available": False, "reason": "ffmpeg / ffprobe not found on PATH"}
    try:
        encoder = choose_encoder()
    except FfmpegError as exc:
        return {"available": True, "encoder": None, "reason": str(exc)}
    return {"available": True, "encoder": encoder.describe()}
