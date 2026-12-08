"""Output naming for video ops: `<stem>-<tag>-YYYYMMDD-HHMMSS-<hex>.<ext>`.

Same convention as image ops (services.image_ops.outputs): sortable by time
and never overwriting an existing file or folder.
"""

import re
import secrets
import unicodedata
from datetime import datetime
from pathlib import Path

_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])$", re.IGNORECASE)
_MAX_STEM = 60
_EARLIER_TAGS = re.compile(r"(-[A-Za-z0-9_]+-\d{8}-\d{6}-[0-9a-f]{6})+$")


def sanitize_stem(name: str, fallback: str = "video") -> str:
    leaf = re.split(r"[\\/]", name or "")[-1]
    stem = Path(leaf).stem or leaf
    ascii_only = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", ascii_only)
    safe = re.sub(r"-{2,}", "-", safe).strip("-_")[:_MAX_STEM].rstrip("-_")
    if not safe or _WINDOWS_RESERVED.match(safe):
        return fallback
    return safe


def new_path(directory: Path, source_name: str, tag: str, extension: str, attempts: int = 20) -> Path:
    """A path in `directory` that does not exist yet. `extension` "" names a folder."""
    directory.mkdir(parents=True, exist_ok=True)
    # Drop the tags of earlier operations so chained outputs keep a short name.
    stem = _EARLIER_TAGS.sub("", sanitize_stem(source_name)) or "video"
    stamp = datetime.now()
    for _ in range(attempts):
        candidate = directory / f"{stem}-{tag}-{stamp:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}{extension}"
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"Could not find a free output name in {directory}")
