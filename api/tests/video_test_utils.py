"""Shared helpers for the video backend tests: tiny real clips made with ffmpeg.

Clips stay at most a few seconds and 640x360 so the whole suite runs quickly.
"""
import hashlib
import os
import re
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from services.media import ffmpeg

ENCODER_ENV = {"MODLY_FFMPEG_ENCODER": "libx264", "MODLY_FFMPEG_THREADS": "2"}

requires_ffmpeg = unittest.skipUnless(ffmpeg.is_available(), "ffmpeg / ffprobe are not installed")


def ffmpeg_tool(name: str) -> str:
    return ffmpeg.find_tool(name)


def run_ffmpeg_raw(args) -> None:
    done = subprocess.run(
        [ffmpeg_tool("ffmpeg"), "-loglevel", "error", "-y", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if done.returncode != 0:
        raise AssertionError(f"ffmpeg failed while making a test clip: {done.stderr.strip()[-800:]}")


def make_clip(destination, *, audio: bool = True, size: str = "320x240", rate: int = 24, duration: float = 2.0):
    """Encode a test clip (moving test pattern, optional 440 Hz tone); returns its Path."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    args = ["-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration={duration:g}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration:g}"]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-threads", "2"]
    if audio:
        args += ["-c:a", "aac", "-shortest"]
    run_ffmpeg_raw([*args, str(destination)])
    return destination


def make_silent_clip(destination, **kwargs):
    return make_clip(destination, audio=False, **kwargs)


def make_long_clip(destination, *, audio: bool = False, size: str = "640x360", duration: float = 20.0):
    """A clip long enough that an encode of it is still running a moment later."""
    return make_clip(destination, audio=audio, size=size, rate=24, duration=duration)


def make_audio_only_mp4(destination, source):
    """An .mp4 holding only an audio stream (what `-vn` leaves behind)."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg_raw(["-i", str(source), "-vn", "-c:a", "aac", str(destination)])
    return destination


def sha256_of(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def use_software_encoder(test_case: unittest.TestCase) -> None:
    """Pin encodes to libx264 with two threads for a whole test class (or module)."""
    env_patch = patch.dict(os.environ, ENCODER_ENV)
    env_patch.start()
    ffmpeg.reset_encoder_cache()
    cleanup = _EncoderCleanup(env_patch)
    if isinstance(test_case, type):
        test_case.addClassCleanup(cleanup)
    else:
        test_case.addCleanup(cleanup)


class _EncoderCleanup:
    def __init__(self, env_patch) -> None:
        self.env_patch = env_patch

    def __call__(self) -> None:
        ffmpeg.reset_encoder_cache()
        self.env_patch.stop()


def workspace_path_resolver(workspace: Path):
    """The router's path resolver for extra path params, reduced to a temp workspace."""
    root = Path(workspace).resolve()

    def resolve(raw: str) -> Path:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = root / raw
        resolved = candidate.resolve()
        if resolved != root and root not in resolved.parents:
            raise ValueError("path must be inside the workspace")
        return resolved

    return resolve


def has_ffmpeg_filter(name: str) -> bool:
    """True when ffmpeg lists `name` in `ffmpeg -filters` (each line starts with 3 flag chars)."""
    pattern = re.compile(rf"^.{{3}}\s+{re.escape(name)}\s")
    done = subprocess.run(
        [ffmpeg_tool("ffmpeg"), "-hide_banner", "-filters"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return done.returncode == 0 and any(pattern.match(line) for line in done.stdout.splitlines())
