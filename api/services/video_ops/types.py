"""Shared types for Modly video operations.

Mirrors services.mesh_ops.types (same params_schema format, same AgentTool
contract) without importing it: that package pulls in the whole mesh stack.
"""

import threading
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

ProgressCallback = Callable[[int, str], None]


class VideoOpNotFoundError(LookupError):
    """Raised when a caller requests an operation that is not registered."""


class VideoOpInputError(ValueError):
    """Raised when an input file or a parameter is not usable by the operation."""


class VideoOpExecutionError(RuntimeError):
    """Raised when ffmpeg fails while running an operation."""


class VideoOpCancelled(RuntimeError):
    """Raised when the caller cancelled a running operation."""


@dataclass(frozen=True)
class AgentTool:
    """Exposes an operation to agents (chat agent, MCP server, CLI) as a tool.

    Same shape as services.mesh_ops.types.AgentTool: `params` maps each param
    shown to the model to its description; the others keep their default.
    """

    description: str
    params: Mapping[str, str] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    format_result: Optional[Callable[[Mapping[str, Any]], str]] = None


@dataclass(frozen=True)
class VideoOpContext:
    """Where an operation writes, and how it reports progress and is cancelled."""

    workspace_dir: Path
    progress_cb: Optional[ProgressCallback] = None
    cancel_event: Optional[threading.Event] = None
    # Resolves a caller-supplied path param (an audio file, another clip) to a
    # checked workspace path. The router supplies it so every extra path gets
    # the same containment rules as the main input.
    resolve_path: Optional[Callable[[str], Path]] = None

    @property
    def videos_dir(self) -> Path:
        return self.workspace_dir / "Videos"

    @property
    def images_dir(self) -> Path:
        # Same folder image ops and pasted images use.
        return self.workspace_dir / "Images"

    def progress(self, percent: int, label: str) -> None:
        if self.progress_cb is not None:
            self.progress_cb(percent, label)

    def resolve(self, raw: str) -> Path:
        if self.resolve_path is None:
            return Path(raw)
        return self.resolve_path(raw)


@dataclass(frozen=True)
class VideoOpResult:
    """What an operation produced.

    `path` is the new file or folder (None for read-only operations such as
    probe); `details` are JSON-safe facts about it.
    """

    path: Optional[Path] = None
    details: Mapping[str, Any] = field(default_factory=dict)


VideoOpFn = Callable[[Path, Mapping[str, Any], VideoOpContext], VideoOpResult]


@dataclass(frozen=True)
class VideoOp:
    """One callable operation and the metadata the UI and agents read.

    `input` and `output` name data types: "video", "image", "audio",
    "frames" (a folder of numbered image files) or "none".
    Every operation writes a new file and leaves its input untouched.
    """

    id: str
    label: str
    params_schema: tuple[Mapping[str, Any], ...]
    fn: VideoOpFn
    category: str
    input: str = "video"
    output: str = "video"
    agent: Optional[AgentTool] = None
    next: tuple[str, ...] = ()  # what a caller can usefully do with the result

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "category": self.category,
            "input": self.input,
            "output": self.output,
            "params_schema": deepcopy(list(self.params_schema)),
            "destructive": False,
            "description": self.agent.description if self.agent else "",
            "next": list(self.next),
        }
