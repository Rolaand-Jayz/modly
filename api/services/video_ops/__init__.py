"""Video operation registry (probe, frames, trim, join, audio, ...) used by the /video API."""

from .builtin import BUILTIN_VIDEO_OPS
from .registry import VideoOpsRegistry
from .types import (
    AgentTool,
    VideoOp,
    VideoOpCancelled,
    VideoOpContext,
    VideoOpExecutionError,
    VideoOpInputError,
    VideoOpNotFoundError,
    VideoOpResult,
)

video_ops_registry = VideoOpsRegistry(BUILTIN_VIDEO_OPS)

__all__ = [
    "AgentTool",
    "VideoOp",
    "VideoOpCancelled",
    "VideoOpContext",
    "VideoOpExecutionError",
    "VideoOpInputError",
    "VideoOpNotFoundError",
    "VideoOpResult",
    "VideoOpsRegistry",
    "video_ops_registry",
]
