"""GPU memory as the machine reports it right now.

Two sources, neither needs a Python GPU library:
- AMD on Linux: the amdgpu driver's sysfs files (bytes, whole device, so it
  includes what the desktop and other programs use).
- NVIDIA: ``nvidia-smi``.

Anything else (AMD on Windows, Intel, Apple) is not read; ``sample()`` then
answers with no GPUs and a note that says so.
"""
from __future__ import annotations

import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Optional

AMD_VENDOR = "0x1002"
DRM_ROOT = Path("/sys/class/drm")
NVIDIA_SMI_ARGS = ["--query-gpu=index,name,memory.total,memory.used", "--format=csv,noheader,nounits"]
NVIDIA_SMI_TIMEOUT = 3.0
MIB = 1024 * 1024
UNREAD_NOTE = (
    "No GPU memory figures on this machine: they are read for AMD on Linux (amdgpu) "
    "and for NVIDIA (nvidia-smi)."
)

_CARD = re.compile(r"^card(\d+)$")
_nvidia_lock = threading.Lock()
_nvidia_missing = False


def _gpu(index: int, vendor: str, name: str, total: int, used: int) -> dict[str, Any]:
    used = max(0, min(used, total))
    return {
        "index": index,
        "vendor": vendor,
        "name": name,
        "total_bytes": total,
        "used_bytes": used,
        "available_bytes": total - used,
        "total_gb": round(total / 1024 ** 3, 1),
        "available_gb": round((total - used) / 1024 ** 3, 1),
    }


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> Optional[int]:
    raw = _read(path)
    if raw is None or not raw.isdigit():
        return None
    return int(raw)


def read_amd_sysfs(root: Path = DRM_ROOT) -> list[dict[str, Any]]:
    """Every AMD card under ``root`` that reports its VRAM, lowest index first."""
    try:
        names = sorted(entry.name for entry in root.iterdir())
    except OSError:
        return []
    gpus = []
    for name in names:
        match = _CARD.match(name)   # card0, not the card0-DP-1 connector entries
        if match is None:
            continue
        device = root / name / "device"
        if (_read(device / "vendor") or "").lower() != AMD_VENDOR:
            continue
        total = _read_int(device / "mem_info_vram_total")
        used = _read_int(device / "mem_info_vram_used")
        if not total or used is None:
            continue
        device_id = (_read(device / "device") or "").lower().removeprefix("0x")
        label = _read(device / "product_name") or (f"AMD Radeon ({device_id})" if device_id else "AMD Radeon")
        gpus.append(_gpu(int(match.group(1)), "amd", label, total, used))
    return sorted(gpus, key=lambda gpu: gpu["index"])


def parse_nvidia_smi(stdout: str) -> list[dict[str, Any]]:
    """Parse ``index, name, memory.total, memory.used`` lines (MiB). The name sits
    between the index and the two numbers, so a name with commas is rebuilt."""
    gpus = []
    for raw in stdout.splitlines():
        parts = [part.strip() for part in raw.split(",")]
        if len(parts) < 4 or not parts[0].isdigit():
            continue
        try:
            total, used = float(parts[-2]), float(parts[-1])
        except ValueError:
            continue
        if total <= 0 or used < 0:
            continue
        label = re.sub(r"\s+", " ", ", ".join(parts[1:-2])).strip() or f"GPU {parts[0]}"
        gpus.append(_gpu(int(parts[0]), "nvidia", label, int(total * MIB), int(used * MIB)))
    return gpus


def read_nvidia() -> list[dict[str, Any]]:
    """NVIDIA cards, [] when there are none or nvidia-smi did not answer in time."""
    global _nvidia_missing
    if _nvidia_missing or sys.platform == "darwin":
        return []
    with _nvidia_lock:   # the driver can stall while a model runs: one call at a time
        try:
            done = subprocess.run(
                ["nvidia-smi", *NVIDIA_SMI_ARGS],
                capture_output=True, text=True, timeout=NVIDIA_SMI_TIMEOUT, check=False,
            )
        except FileNotFoundError:
            _nvidia_missing = True   # it will not appear later in this session
            return []
        except (OSError, subprocess.TimeoutExpired):
            return []
    return parse_nvidia_smi(done.stdout) if done.returncode == 0 else []


def sample() -> dict[str, Any]:
    """All readable GPUs, plus the one with the most memory as ``primary``
    (where a heavy model ends up)."""
    gpus = read_nvidia()
    if sys.platform.startswith("linux"):
        gpus = gpus + read_amd_sysfs()
    primary = max(gpus, key=lambda gpu: gpu["total_bytes"], default=None)
    answer: dict[str, Any] = {"gpus": gpus, "primary": primary}
    if not gpus:
        answer["note"] = UNREAD_NOTE
    return answer
