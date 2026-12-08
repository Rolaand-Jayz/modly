"""Keep worker processes from outliving the API.

A run that was going when the API is killed is reported as ``interrupted``, with
"nothing will finish this run". For that to be true the ffmpeg or extension
worker behind it must stop too, instead of carrying on with nobody watching.

On Linux the kernel does it: the child asks to be sent SIGKILL when the thread
that started it goes away. Both callers wait for their child on that same
thread, so the signal cannot arrive early. Other systems are left as they are.
"""
from __future__ import annotations

import signal
import sys
from typing import Any

_PR_SET_PDEATHSIG = 1
_libc = None
if sys.platform.startswith("linux"):
    try:
        import ctypes
        _libc = ctypes.CDLL("libc.so.6", use_errno=True)
    except OSError:
        _libc = None


def _die_with_parent() -> None:
    # Runs in the child between fork and exec: nothing here may import or lock.
    _libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL)   # type: ignore[union-attr]


def tied_to_parent() -> dict[str, Any]:
    """Popen keyword arguments that make the child die with this process.
    Empty where that is not available."""
    return {"preexec_fn": _die_with_parent} if _libc is not None else {}
