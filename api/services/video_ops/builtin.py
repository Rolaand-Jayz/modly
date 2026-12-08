"""Built-in video operation definitions."""

from . import ops
from .types import AgentTool, VideoOp


def _time(param_id: str, label: str, tooltip: str) -> dict:
    return {"id": param_id, "label": label, "type": "float", "default": 0.0,
            "min": 0.0, "max": 86400.0, "tooltip": tooltip}


ENCODER = {
    "id": "encoder", "label": "Encoder", "type": "select", "default": "auto",
    "options": [
        {"value": "auto", "label": "Auto (GPU if available)"},
        {"value": "h264_vaapi", "label": "AMD / Intel GPU (VAAPI, Linux)"},
        {"value": "h264_amf", "label": "AMD GPU (AMF, Windows)"},
        {"value": "libx264", "label": "Software (libx264)"},
    ],
    "tooltip": "Auto uses the GPU encoder when it works and software otherwise.",
}
QUALITY = {
    "id": "quality", "label": "Quality", "type": "int", "default": 18, "min": 0, "max": 51,
    "tooltip": "Lower is better quality and a bigger file. 18 is visually lossless for most footage.",
}

_ENCODER_HELP = "Encoder: auto, h264_vaapi, h264_amf or libx264"
_QUALITY_HELP = "Quality, lower is better"


def _file_line(data: dict) -> str:
    details = data.get("details") or {}
    facts = []
    if details.get("width") and details.get("height"):
        facts.append(f"{details['width']}x{details['height']}")
    if details.get("fps"):
        facts.append(f"{details['fps']:g} fps")
    if details.get("duration") is not None:
        facts.append(f"{details['duration']:.2f} s")
    if details.get("encoder"):
        facts.append(f"encoder {details['encoder']}")
    return f"Done. New file: {data.get('relative_path') or data.get('path')}" + (f" ({', '.join(facts)})." if facts else ".")


def _probe_line(data: dict) -> str:
    d = data.get("details") or {}
    if not d.get("has_video"):
        return f"No video stream. Audio: {'yes' if d.get('has_audio') else 'no'}, duration {d.get('duration')} s."
    return (
        f"{d.get('width')}x{d.get('height')}, {d.get('fps')} fps, {d.get('duration')} s, "
        f"{d.get('frame_count')} frames, codec {d.get('video_codec')}, "
        f"audio: {d.get('audio_codec') or 'none'}."
    )


def _frames_line(data: dict) -> str:
    d = data.get("details") or {}
    return (
        f"Wrote {d.get('frame_count')} frames ({d.get('pattern')}) to folder "
        f"{data.get('relative_path') or data.get('path')} at {d.get('fps')} fps."
    )


BUILTIN_VIDEO_OPS = (
    VideoOp(
        id="probe", label="Video Info", category="inspect", output="none",
        params_schema=(),
        fn=ops.probe_video,
        agent=AgentTool(
            description="Read a video's size, frame rate, duration, frame count, codecs and whether it has audio. Changes nothing.",
            format_result=_probe_line,
        ),
        next=("thumbnail", "extract_frames", "trim"),
    ),
    VideoOp(
        id="thumbnail", label="Thumbnail", category="inspect", output="image",
        params_schema=(
            _time("time", "Time (s)", "Which moment to capture, in seconds from the start."),
            {"id": "width", "label": "Width", "type": "int", "default": 0, "min": 0, "max": 8192,
             "tooltip": "Width in pixels. 0 keeps the video's own size."},
        ),
        fn=ops.thumbnail,
        agent=AgentTool(
            description="Save one frame of a video as a PNG image, to look at the video or to feed an image tool.",
            params={"time": "Seconds from the start", "width": "Width in pixels, 0 keeps the original size"},
        ),
    ),
    VideoOp(
        id="extract_frames", label="Extract Frames", category="frames", output="frames",
        params_schema=(
            {"id": "fps", "label": "Frames per second", "type": "float", "default": 0.0, "min": 0.0, "max": 240.0,
             "tooltip": "How many frames to keep per second of video. 0 keeps every frame."},
            {"id": "every_n", "label": "Every Nth frame", "type": "int", "default": 1, "min": 1, "max": 10000,
             "tooltip": "Keep one frame out of N. Used when Frames per second is 0."},
            _time("start", "Start (s)", "Where to start, in seconds."),
            _time("end", "End (s)", "Where to stop, in seconds. 0 means the end of the video."),
            {"id": "max_frames", "label": "Max frames", "type": "int", "default": 0, "min": 0, "max": 100000,
             "tooltip": "Stop after this many frames. 0 means no limit (refused above 20,000 frames)."},
            {"id": "width", "label": "Width", "type": "int", "default": 0, "min": 0, "max": 8192,
             "tooltip": "Resize frames to this width. 0 keeps the video's own size."},
            {"id": "format", "label": "Format", "type": "select", "default": "png",
             "options": [{"value": "png", "label": "PNG (lossless)"}, {"value": "jpg", "label": "JPEG (smaller)"}],
             "tooltip": "Image format of the frames."},
        ),
        fn=ops.extract_frames,
        agent=AgentTool(
            description=(
                "Split a video into numbered image files in a new folder (frame_000001.png, ...). "
                "Use it before running an image tool on every frame; frames_to_video puts them back together."
            ),
            params={
                "fps": "Frames to keep per second, 0 keeps every frame",
                "every_n": "Keep one frame out of N (when fps is 0)",
                "start": "Start time in seconds",
                "end": "End time in seconds, 0 for the end of the video",
                "max_frames": "Stop after this many frames, 0 for no limit",
                "format": "png or jpg",
            },
            format_result=_frames_line,
        ),
        next=("frames_to_video",),
    ),
    VideoOp(
        id="frames_to_video", label="Frames to Video", category="frames", input="frames",
        params_schema=(
            {"id": "fps", "label": "Frames per second", "type": "float", "default": 0.0, "min": 0.0, "max": 240.0,
             "tooltip": "Playback speed. 0 uses the rate the frames were extracted at (24 when unknown)."},
            {"id": "audio", "label": "Audio file", "type": "string", "default": "",
             "tooltip": "Optional audio (or video) file in the workspace to use as the soundtrack."},
            ENCODER, QUALITY,
        ),
        fn=ops.frames_to_video,
        agent=AgentTool(
            description=(
                "Build an MP4 video from a folder of images, in file-name order. `path` is the folder. "
                "Pass the original video as `audio` to keep its soundtrack."
            ),
            params={
                "fps": "Frames per second, 0 uses the extraction rate (or 24)",
                "audio": "Workspace path of an audio or video file to take the sound from",
                "encoder": _ENCODER_HELP,
                "quality": _QUALITY_HELP,
            },
            format_result=_file_line,
        ),
        next=("probe", "add_audio", "to_gif"),
    ),
    VideoOp(
        id="trim", label="Trim", category="edit",
        params_schema=(
            _time("start", "Start (s)", "Where the kept part starts, in seconds."),
            _time("end", "End (s)", "Where the kept part ends, in seconds. 0 means the end of the video."),
            ENCODER, QUALITY,
        ),
        fn=ops.trim,
        agent=AgentTool(
            description="Cut a video down to the part between `start` and `end` (seconds). Frame-accurate; keeps the audio.",
            params={"start": "Start time in seconds", "end": "End time in seconds, 0 for the end of the video"},
            format_result=_file_line,
        ),
    ),
    VideoOp(
        id="resize", label="Resize", category="edit",
        params_schema=(
            {"id": "width", "label": "Width", "type": "int", "default": 0, "min": 0, "max": 8192,
             "tooltip": "New width in pixels. 0 follows the height and keeps the proportions."},
            {"id": "height", "label": "Height", "type": "int", "default": 0, "min": 0, "max": 8192,
             "tooltip": "New height in pixels. 0 follows the width and keeps the proportions."},
            ENCODER, QUALITY,
        ),
        fn=ops.resize,
        agent=AgentTool(
            description="Change a video's size in pixels. Give one of width/height to keep the proportions.",
            params={"width": "New width, 0 to follow the height", "height": "New height, 0 to follow the width"},
            format_result=_file_line,
        ),
    ),
    VideoOp(
        id="fps_convert", label="Change Frame Rate", category="edit",
        params_schema=(
            {"id": "fps", "label": "Frames per second", "type": "float", "default": 30.0, "min": 1.0, "max": 240.0,
             "tooltip": "New frame rate. Frames are dropped or repeated; the speed and length stay the same."},
            ENCODER, QUALITY,
        ),
        fn=ops.fps_convert,
        agent=AgentTool(
            description=(
                "Change a video's frame rate by dropping or repeating frames. Speed and length stay the same; "
                "it does not invent in-between frames."
            ),
            params={"fps": "New frames per second"},
            required=("fps",),
            format_result=_file_line,
        ),
    ),
    VideoOp(
        id="concat", label="Join Clips", category="compose",
        params_schema=(
            {"id": "clips", "label": "Clips to append", "type": "string_list", "default": [],
             "tooltip": "Workspace paths of the videos to add after this one, in order."},
            ENCODER, QUALITY,
        ),
        fn=ops.concat,
        agent=AgentTool(
            description=(
                "Join videos end to end: `path` first, then each of `clips`. Later clips are fitted to the first "
                "clip's size and frame rate. Audio is kept only when every clip has it."
            ),
            params={"clips": "Workspace paths of the videos to append, in order"},
            required=("clips",),
            format_result=_file_line,
        ),
    ),
    VideoOp(
        id="add_audio", label="Add Audio", category="compose",
        params_schema=(
            {"id": "audio", "label": "Audio file", "type": "string", "default": "",
             "tooltip": "Audio (or video) file in the workspace to take the sound from."},
            {"id": "mode", "label": "Mode", "type": "select", "default": "replace",
             "options": [{"value": "replace", "label": "Replace the sound"}, {"value": "mix", "label": "Mix with the existing sound"}],
             "tooltip": "Replace the video's sound or mix the new audio into it."},
            {"id": "fit", "label": "Length", "type": "select", "default": "video",
             "options": [{"value": "video", "label": "Match the video"}, {"value": "shortest", "label": "Stop at the shorter one"}],
             "tooltip": "Match the video pads short audio with silence and cuts long audio."},
        ),
        fn=ops.add_audio,
        agent=AgentTool(
            description=(
                "Put a voice, music or sound-effect file onto a video (replace or mix). "
                "The picture is copied without re-encoding."
            ),
            params={
                "audio": "Workspace path of the audio file",
                "mode": "replace or mix",
                "fit": "video (pad/cut audio to the video's length) or shortest",
            },
            required=("audio",),
            format_result=_file_line,
        ),
    ),
    VideoOp(
        id="extract_audio", label="Extract Audio", category="compose", output="audio",
        params_schema=(
            {"id": "format", "label": "Format", "type": "select", "default": "wav",
             "options": [{"value": "wav", "label": "WAV"}, {"value": "flac", "label": "FLAC"}, {"value": "m4a", "label": "M4A (AAC)"}],
             "tooltip": "Audio file format."},
        ),
        fn=ops.extract_audio,
        agent=AgentTool(
            description="Save a video's soundtrack as an audio file.",
            params={"format": "wav, flac or m4a"},
            format_result=_file_line,
        ),
    ),
    VideoOp(
        id="to_gif", label="To GIF", category="convert", output="image",
        params_schema=(
            {"id": "fps", "label": "Frames per second", "type": "float", "default": 12.0, "min": 1.0, "max": 50.0,
             "tooltip": "GIF frame rate. Lower is a smaller file."},
            {"id": "width", "label": "Width", "type": "int", "default": 480, "min": 0, "max": 4096,
             "tooltip": "Largest width in pixels. A narrower video keeps its own size; 0 never resizes."},
        ),
        fn=ops.to_gif,
        agent=AgentTool(
            description="Convert a video to an animated GIF (looping, no sound) for previews and sharing.",
            params={"fps": "GIF frames per second",
                    "width": "Largest width in pixels (never enlarges); 0 keeps the original size"},
        ),
    ),
    VideoOp(
        id="to_webm", label="To WebM", category="convert",
        params_schema=(
            {"id": "quality", "label": "Quality", "type": "int", "default": 32, "min": 0, "max": 63,
             "tooltip": "Lower is better quality and a bigger file."},
        ),
        fn=ops.to_webm,
        agent=AgentTool(
            description="Convert a video to WebM (VP9 + Opus), a small royalty-free format for the web and game engines.",
            params={"quality": "0-63, lower is better"},
            format_result=_file_line,
        ),
    ),
)
