import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from services.media import ffmpeg
from services.video_ops import (
    AgentTool,
    VideoOp,
    VideoOpCancelled,
    VideoOpContext,
    VideoOpExecutionError,
    VideoOpInputError,
    VideoOpNotFoundError,
    VideoOpResult,
    VideoOpsRegistry,
    video_ops_registry,
)
from services.video_ops import ops, outputs
from tests.video_test_utils import (
    make_audio_only_mp4,
    make_clip,
    make_long_clip,
    make_silent_clip,
    requires_ffmpeg,
    sha256_of,
    use_software_encoder,
    workspace_path_resolver,
)

BUILTIN_IDS = [
    "probe", "thumbnail", "extract_frames", "frames_to_video", "trim", "resize", "fps_convert",
    "concat", "add_audio", "extract_audio", "to_gif", "to_webm",
]


def workspace_files(workspace: Path) -> set[str]:
    return {str(path.relative_to(workspace)) for path in workspace.rglob("*") if path.is_file()}


@requires_ffmpeg
class ClipTestCase(unittest.TestCase):
    """A temp workspace holding two tiny clips (with and without sound). Every
    test class gets its own; a class cleanup checks that no op modified them."""

    @classmethod
    def setUpClass(cls):
        use_software_encoder(cls)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.ws = Path(cls.tmp.name) / "workspace"
        cls.clip = make_clip(cls.ws / "Videos" / "clip.mp4")
        cls.silent = make_silent_clip(cls.ws / "Videos" / "silent.mp4")
        cls.source_hashes = {path: sha256_of(path) for path in (cls.clip, cls.silent)}
        cls.addClassCleanup(cls.assert_sources_untouched)
        cls.ctx = VideoOpContext(cls.ws, resolve_path=workspace_path_resolver(cls.ws))

    @classmethod
    def assert_sources_untouched(cls):
        for path, before in cls.source_hashes.items():
            if sha256_of(path) != before:
                raise AssertionError(f"{path.name} was modified by a video operation")

    def run_op(self, op_id, path=None, params=None, ctx=None):
        return video_ops_registry.run(op_id, self.clip if path is None else path, params, ctx or self.ctx)

    def files(self, folder) -> list[Path]:
        return sorted(p for p in Path(folder).iterdir() if p.is_file())


class ProbeAndThumbnailTests(ClipTestCase):
    def test_probe_reports_the_streams_and_writes_nothing(self):
        before = workspace_files(self.ws)
        result = self.run_op("probe")
        self.assertIsNone(result.path)
        self.assertNotIn("path", result.details)
        self.assertEqual(result.details["width"], 320)
        self.assertEqual(result.details["height"], 240)
        self.assertEqual(result.details["fps"], 24.0)
        self.assertEqual(result.details["frame_count"], 48)
        self.assertAlmostEqual(result.details["duration"], 2.0, delta=0.1)
        self.assertTrue(result.details["has_video"])
        self.assertTrue(result.details["has_audio"])
        self.assertEqual(result.details["video_codec"], "h264")
        self.assertEqual(result.details["audio_codec"], "aac")
        self.assertEqual(workspace_files(self.ws), before)

    def test_probe_reads_an_audio_only_file_and_a_clip_without_audio(self):
        audio_only = make_audio_only_mp4(self.ws / "Audio" / "voice.mp4", self.clip)
        details = self.run_op("probe", audio_only).details
        self.assertFalse(details["has_video"])
        self.assertTrue(details["has_audio"])
        self.assertNotIn("width", details)
        details = self.run_op("probe", self.silent).details
        self.assertTrue(details["has_video"])
        self.assertFalse(details["has_audio"])
        self.assertNotIn("audio_codec", details)

    def test_thumbnail_writes_a_png_into_images(self):
        result = self.run_op("thumbnail")
        self.assertEqual(result.path.parent, self.ws / "Images")
        self.assertEqual(result.path.suffix, ".png")
        self.assertTrue(result.path.is_file())
        info = ffmpeg.probe(result.path)
        self.assertEqual((info["width"], info["height"]), (320, 240))
        self.assertEqual(result.details["time"], 0.0)
        self.assertEqual(result.details["source"], str(self.clip))
        self.assertNotIn("encoder", result.details)

    def test_thumbnail_honours_time_and_width(self):
        result = self.run_op("thumbnail", params={"time": 1.0, "width": 160})
        self.assertEqual(result.details["time"], 1.0)
        info = ffmpeg.probe(result.path)
        self.assertEqual((info["width"], info["height"]), (160, 120))
        late = self.run_op("thumbnail", params={"time": 99})
        self.assertEqual(late.details["time"], 1.95)
        self.assertTrue(late.path.is_file())

    def test_thumbnail_needs_a_video_stream(self):
        audio_only = make_audio_only_mp4(self.ws / "Audio" / "voice.mp4", self.clip)
        with self.assertRaises(VideoOpInputError):
            self.run_op("thumbnail", audio_only)
        garbage = self.ws / "Videos" / "garbage.mp4"
        garbage.write_bytes(b"not a video")
        with self.assertRaises(VideoOpInputError):
            self.run_op("probe", garbage)


class ExtractFramesTests(ClipTestCase):
    def test_extract_frames_at_4_fps_writes_a_folder_with_frames_json(self):
        result = self.run_op("extract_frames", params={"fps": 4})
        folder = result.path
        self.assertEqual(folder.parent, self.ws / "Videos")
        self.assertTrue(folder.is_dir())
        self.assertIn("-frames-", folder.name)
        frames = [p for p in folder.iterdir() if p.suffix == ".png"]
        self.assertGreaterEqual(len(frames), 7)
        self.assertLessEqual(len(frames), 9)
        self.assertEqual([p.name for p in sorted(frames)[:2]], ["frame_000001.png", "frame_000002.png"])
        self.assertEqual(result.details["frame_count"], len(frames))
        self.assertEqual(result.details["fps"], 4.0)
        self.assertEqual(result.details["pattern"], "frame_%06d.png")
        self.assertTrue(result.details["source_has_audio"])
        facts = json.loads((folder / "frames.json").read_text(encoding="utf-8"))
        self.assertEqual(facts["frame_count"], len(frames))
        self.assertEqual(facts["fps"], 4.0)
        self.assertEqual(facts["source"], str(self.clip))
        self.assertEqual(sorted(p.name for p in folder.iterdir() if p.suffix != ".png"), ["frames.json"])

    def test_extract_frames_every_n_max_frames_and_jpeg(self):
        every_other = self.run_op("extract_frames", params={"every_n": 2})
        self.assertAlmostEqual(every_other.details["frame_count"], 24, delta=1)
        self.assertEqual(every_other.details["fps"], 12.0)

        limited = self.run_op("extract_frames", params={"max_frames": 3, "format": "jpg"})
        self.assertEqual([p.name for p in self.files(limited.path)], [
            "frame_000001.jpg", "frame_000002.jpg", "frame_000003.jpg", "frames.json"])
        self.assertEqual(limited.details["frame_count"], 3)
        self.assertEqual(limited.details["pattern"], "frame_%06d.jpg")

        everything = self.run_op("extract_frames")
        self.assertEqual(everything.details["frame_count"], len([p for p in everything.path.iterdir() if p.suffix == ".png"]))
        self.assertEqual(everything.details["fps"], 24.0)

    def test_extract_frames_honours_a_time_range_and_width(self):
        result = self.run_op("extract_frames", params={"fps": 4, "start": 0.5, "end": 1.5, "width": 160})
        self.assertGreaterEqual(result.details["frame_count"], 3)
        self.assertLessEqual(result.details["frame_count"], 5)
        info = ffmpeg.probe(result.details["first_frame"])
        self.assertEqual(info["width"], 160)

    def test_extract_frames_refuses_to_fill_the_disk_without_a_limit(self):
        with patch.object(ops, "MAX_FRAMES_WITHOUT_LIMIT", 5):
            with self.assertRaises(VideoOpInputError) as caught:
                self.run_op("extract_frames", params={"fps": 4})
            self.assertIn("max_frames", str(caught.exception))
            before = workspace_files(self.ws)
            with self.assertRaises(VideoOpInputError):
                self.run_op("extract_frames")
            self.assertEqual(workspace_files(self.ws), before)
            allowed = self.run_op("extract_frames", params={"fps": 4, "max_frames": 5})
            self.assertLessEqual(allowed.details["frame_count"], 5)
        self.assertEqual(ops.MAX_FRAMES_WITHOUT_LIMIT, 20_000)

    def test_extract_frames_rejects_ranges_outside_the_video(self):
        before = workspace_files(self.ws)
        for params in ({"start": 5}, {"start": 2.0}, {"start": 1.0, "end": 0.5}, {"start": 1.0, "end": 1.0}):
            with self.subTest(params=params), self.assertRaises(VideoOpInputError):
                self.run_op("extract_frames", params=params)
        self.assertEqual(workspace_files(self.ws), before)


class FramesToVideoTests(ClipTestCase):
    def frames(self, **params):
        return self.run_op("extract_frames", params={"fps": 4, **params}).path

    def test_rebuilds_at_the_rate_the_frames_were_extracted_at(self):
        folder = self.frames()
        count = len([p for p in folder.iterdir() if p.suffix == ".png"])
        result = self.run_op("frames_to_video", folder, {})
        self.assertEqual(result.path.parent, self.ws / "Videos")
        self.assertEqual(result.path.suffix, ".mp4")
        info = ffmpeg.probe(result.path)
        self.assertEqual(info["frame_count"], count)
        self.assertEqual(info["fps"], 4.0)
        self.assertAlmostEqual(info["duration"], 2.0, delta=0.15)
        self.assertFalse(info["has_audio"])
        self.assertEqual(result.details["frames_used"], count)
        self.assertEqual(result.details["encoder"], "libx264")
        self.assertNotIn("path", result.details)

        faster = self.run_op("frames_to_video", folder, {"fps": 8})
        self.assertEqual(ffmpeg.probe(faster.path)["fps"], 8.0)
        self.assertAlmostEqual(ffmpeg.probe(faster.path)["duration"], 1.0, delta=0.15)
        self.assertEqual(faster.details["frames_used"], count)

    def test_takes_the_sound_from_the_clip_it_came_from(self):
        folder = self.frames()
        result = self.run_op("frames_to_video", folder, {"audio": "Videos/clip.mp4"})
        info = ffmpeg.probe(result.path)
        self.assertTrue(info["has_audio"])
        self.assertEqual(info["audio_codec"], "aac")
        self.assertEqual(info["frame_count"], result.details["frames_used"])
        self.assertEqual(result.details["audio"], f"from {self.clip.name}")
        self.assertEqual(self.run_op("frames_to_video", folder, {}).details["audio"], "none")

    def test_reads_jpeg_frames_and_unrecorded_folders(self):
        jpgs = self.frames(max_frames=4, format="jpg")
        result = self.run_op("frames_to_video", jpgs, {})
        self.assertEqual(result.details["frames_used"], 4)
        self.assertEqual(ffmpeg.probe(result.path)["frame_count"], 4)

        loose = self.ws / "Videos" / "loose-frames"
        loose.mkdir()
        template = next(self.frames().glob("frame_*.png"))
        for name in (1, 10, 2):
            (loose / f"frame_{name}.png").write_bytes(template.read_bytes())
        result = self.run_op("frames_to_video", loose, {})
        info = ffmpeg.probe(result.path)
        self.assertEqual(result.details["frames_used"], 3)
        self.assertEqual(info["fps"], 24.0)
        self.assertAlmostEqual(info["duration"], 3 / 24, delta=0.05)

    def test_rejects_folders_without_images_and_soundtracks_without_audio(self):
        empty = self.ws / "Videos" / "empty"
        empty.mkdir()
        with self.assertRaises(VideoOpInputError):
            self.run_op("frames_to_video", empty, {})
        folder = self.frames()
        silent_source = self.run_op("frames_to_video", folder, {"audio": "Videos/silent.mp4"})
        self.assertEqual(silent_source.details["audio"], f"none: {self.silent.name} has no sound")
        self.assertFalse(ffmpeg.probe(silent_source.path)["has_audio"])
        self.assertEqual(silent_source.details["frames_used"], 8)
        disguised = self.ws / "Audio" / "quiet.wav"
        disguised.parent.mkdir()
        shutil.copyfile(self.silent, disguised)
        with self.assertRaises(VideoOpInputError) as caught:
            self.run_op("frames_to_video", folder, {"audio": "Audio/quiet.wav"})
        self.assertIn("no audio stream", str(caught.exception))
        with self.assertRaises(VideoOpInputError):
            self.run_op("frames_to_video", folder, {"audio": "Videos/missing.mp4"})


class EditOpsTests(ClipTestCase):
    def test_trim_keeps_the_slice_and_its_audio(self):
        result = self.run_op("trim", params={"start": 0.5, "end": 1.5})
        self.assertIn("-trim-", result.path.name)
        self.assertEqual(result.path.parent, self.ws / "Videos")
        info = ffmpeg.probe(result.path)
        self.assertAlmostEqual(info["duration"], 1.0, delta=0.15)
        self.assertTrue(info["has_audio"])
        self.assertAlmostEqual(info["frame_count"], 24, delta=1)
        self.assertEqual(result.details["start"], 0.5)
        self.assertEqual(result.details["end"], 1.5)
        self.assertEqual(result.details["encoder"], "libx264")
        self.assertEqual(result.details["duration"], info["duration"])

    def test_trim_to_the_end_and_a_clip_without_audio(self):
        whole = self.run_op("trim", params={"end": 0})
        self.assertAlmostEqual(ffmpeg.probe(whole.path)["duration"], 2.0, delta=0.15)
        quiet = self.run_op("trim", self.silent, {"start": 0.5, "end": 1.5})
        info = ffmpeg.probe(quiet.path)
        self.assertFalse(info["has_audio"])
        self.assertAlmostEqual(info["duration"], 1.0, delta=0.15)
        self.assertNotIn("audio_codec", quiet.details)

    def test_trim_rejects_ranges_outside_the_video(self):
        before = workspace_files(self.ws)
        for params in ({"start": 5}, {"start": 2.0}, {"start": 1.0, "end": 0.5}, {"start": 1.0, "end": 1.0}):
            with self.subTest(params=params), self.assertRaises(VideoOpInputError):
                self.run_op("trim", params=params)
        self.assertEqual(workspace_files(self.ws), before)

    def test_trim_reports_progress_up_to_100(self):
        seen = []
        ctx = VideoOpContext(self.ws, progress_cb=lambda percent, label: seen.append((percent, label)),
                             resolve_path=workspace_path_resolver(self.ws))
        self.run_op("trim", params={"start": 0.5, "end": 1.5}, ctx=ctx)
        self.assertEqual(seen[-1], (100, "Trimming"))
        self.assertTrue(all(label == "Trimming" for _, label in seen))
        self.assertEqual([p for p, _ in seen], sorted(p for p, _ in seen))
        self.assertGreater(len(seen), 1)

    def test_resize_follows_the_dimension_it_is_given(self):
        for params, size in (({"width": 160}, (160, 120)), ({"height": 120}, (160, 120)),
                             ({"width": 320, "height": 180}, (320, 180)), ({"width": 161}, (160, 120))):
            with self.subTest(params=params):
                result = self.run_op("resize", params=params)
                info = ffmpeg.probe(result.path)
                self.assertEqual((info["width"], info["height"]), size)
                self.assertEqual((result.details["width"], result.details["height"]), size)
                self.assertIn("-resize-", result.path.name)
                self.assertTrue(info["has_audio"])
                self.assertAlmostEqual(info["duration"], 2.0, delta=0.15)

    def test_resize_needs_at_least_one_dimension(self):
        with self.assertRaises(VideoOpInputError):
            self.run_op("resize", params={"width": 0, "height": 0})

    def test_fps_convert_changes_the_rate_and_keeps_the_length(self):
        result = self.run_op("fps_convert", params={"fps": 12})
        info = ffmpeg.probe(result.path)
        self.assertEqual(info["fps"], 12.0)
        self.assertAlmostEqual(info["frame_count"], 24, delta=1)
        self.assertAlmostEqual(info["duration"], 2.0, delta=0.15)
        self.assertEqual(result.details["source_fps"], 24.0)
        self.assertIn("-12fps-", result.path.name)
        self.assertTrue(info["has_audio"])

        slow = self.run_op("fps_convert", params={"fps": 0})
        self.assertEqual(ffmpeg.probe(slow.path)["fps"], 1.0)
        self.assertIn("-1fps-", slow.path.name)


class ComposeOpsTests(ClipTestCase):
    def test_concat_joins_clips_and_keeps_the_audio(self):
        result = self.run_op("concat", params={"clips": ["Videos/clip.mp4"]})
        info = ffmpeg.probe(result.path)
        self.assertAlmostEqual(info["duration"], 4.0, delta=0.2)
        self.assertTrue(info["has_audio"])
        self.assertAlmostEqual(info["frame_count"], 96, delta=2)
        self.assertEqual(result.details["audio"], "kept")
        self.assertEqual(result.details["clips"], 2)
        self.assertEqual(result.details["encoder"], "libx264")
        self.assertIn("-concat-", result.path.name)

    def test_concat_drops_the_audio_when_not_every_clip_has_one(self):
        result = self.run_op("concat", params={"clips": ["Videos/silent.mp4"]})
        self.assertTrue(result.details["audio"].startswith("dropped"))
        self.assertFalse(ffmpeg.probe(result.path)["has_audio"])
        self.assertAlmostEqual(result.details["duration"], 4.0, delta=0.2)
        reversed_order = self.run_op("concat", self.silent, {"clips": ["Videos/clip.mp4"]})
        self.assertTrue(reversed_order.details["audio"].startswith("dropped"))
        self.assertEqual(self.run_op("concat", self.silent, {"clips": ["Videos/silent.mp4"]}).details["audio"], "none")

    def test_concat_fits_later_clips_to_the_first_clip(self):
        small = make_clip(self.ws / "Videos" / "small.mp4", size="160x120")
        result = self.run_op("concat", params={"clips": ["Videos/small.mp4"]})
        info = ffmpeg.probe(result.path)
        self.assertEqual((info["width"], info["height"]), (320, 240))
        self.assertAlmostEqual(info["duration"], 4.0, delta=0.2)
        result = self.run_op("concat", small, {"clips": ["Videos/clip.mp4"]})
        self.assertEqual((ffmpeg.probe(result.path)["width"], ffmpeg.probe(result.path)["height"]), (160, 120))

    def test_concat_rejects_empty_and_unusable_clip_lists(self):
        audio_only = make_audio_only_mp4(self.ws / "Audio" / "voice.mp4", self.clip)
        for clips in ([], ["Videos/missing.mp4"], [str(self.ws / "Videos" / "garbage.mp4")]):
            with self.subTest(clips=clips), self.assertRaises(VideoOpInputError):
                self.run_op("concat", params={"clips": clips})
        with self.assertRaises(VideoOpInputError):
            self.run_op("concat", params={"clips": ["Audio/voice.mp4"]})
        with self.assertRaises(TypeError):
            self.run_op("concat", params={"clips": "Videos/clip.mp4"})
        with self.assertRaises(TypeError):
            self.run_op("concat", params={"clips": [1, 2]})

    def test_add_audio_replaces_the_soundtrack_without_reencoding_the_picture(self):
        source = ffmpeg.probe(self.silent)["video_codec"]
        result = self.run_op("add_audio", self.silent, {"audio": "Videos/clip.mp4"})
        info = ffmpeg.probe(result.path)
        self.assertTrue(info["has_audio"])
        self.assertEqual(info["video_codec"], source)
        self.assertEqual(info["audio_codec"], "aac")
        self.assertAlmostEqual(info["duration"], 2.0, delta=0.15)
        self.assertEqual(result.details["mode"], "replace")
        self.assertEqual(result.details["audio_source"], str(self.clip))
        self.assertIn("-audio-", result.path.name)
        self.assertNotIn("encoder", result.details)

    def test_add_audio_can_mix_or_stop_at_the_shorter_stream(self):
        mixed = self.run_op("add_audio", params={"audio": "Videos/clip.mp4", "mode": "mix"})
        self.assertEqual(mixed.details["mode"], "mix")
        self.assertTrue(ffmpeg.probe(mixed.path)["has_audio"])
        replaced = self.run_op("add_audio", params={"audio": "Videos/clip.mp4", "fit": "shortest"})
        self.assertEqual(replaced.details["mode"], "replace")
        self.assertTrue(ffmpeg.probe(replaced.path)["has_audio"])
        audio_only = make_audio_only_mp4(self.ws / "Audio" / "voice.mp4", self.clip)
        self.assertTrue(ffmpeg.probe(self.run_op("add_audio", self.silent, {"audio": "Audio/voice.mp4"}).path)["has_audio"])

    def test_add_audio_needs_a_usable_audio_file(self):
        for params in ({"audio": ""}, {"audio": "   "}, {"audio": "Videos/silent.mp4"}, {"audio": "Videos/missing.mp4"}):
            with self.subTest(params=params), self.assertRaises(VideoOpInputError):
                self.run_op("add_audio", params=params)
        with self.assertRaises(ValueError):
            self.run_op("add_audio", params={"audio": "Videos/clip.mp4", "mode": "bogus"})
        with self.assertRaises(TypeError):
            self.run_op("add_audio", params={"audio": 5})

    def test_extract_audio_writes_into_the_audio_folder(self):
        result = self.run_op("extract_audio")
        self.assertEqual(result.path.parent, self.ws / "Audio")
        self.assertEqual(result.path.suffix, ".wav")
        info = ffmpeg.probe(result.path)
        self.assertTrue(info["has_audio"])
        self.assertFalse(info["has_video"])
        self.assertEqual(info["audio_codec"], "pcm_s16le")
        self.assertAlmostEqual(info["duration"], 2.0, delta=0.15)
        self.assertNotIn("width", result.details)
        self.assertIn("-audio-", result.path.name)

        m4a = self.run_op("extract_audio", params={"format": "m4a"})
        self.assertEqual((m4a.path.suffix, ffmpeg.probe(m4a.path)["audio_codec"]), (".m4a", "aac"))
        flac = self.run_op("extract_audio", params={"format": "flac"})
        self.assertEqual((flac.path.suffix, ffmpeg.probe(flac.path)["audio_codec"]), (".flac", "flac"))

    def test_extract_audio_needs_an_audio_stream(self):
        with self.assertRaises(VideoOpInputError) as caught:
            self.run_op("extract_audio", self.silent, {})
        self.assertIn("no audio stream", str(caught.exception))
        audio_only = make_audio_only_mp4(self.ws / "Audio" / "voice.mp4", self.clip)
        self.assertTrue(self.run_op("extract_audio", audio_only, {}).path.is_file())


class ConvertOpsTests(ClipTestCase):
    def test_to_gif_writes_a_looping_gif(self):
        result = self.run_op("to_gif", params={"fps": 6, "width": 0})
        self.assertEqual(result.path.parent, self.ws / "Videos")
        self.assertEqual(result.path.suffix, ".gif")
        self.assertGreater(result.path.stat().st_size, 0)
        info = ffmpeg.probe(result.path)
        self.assertEqual(info["video_codec"], "gif")
        self.assertFalse(info["has_audio"])
        self.assertEqual(result.details["fps"], 6.0)
        self.assertAlmostEqual(result.details["duration"], 2.0, delta=0.1)
        self.assertAlmostEqual(info["frame_count"], 12, delta=1)
        self.assertEqual(result.details["size_bytes"], result.path.stat().st_size)
        default = self.run_op("to_gif")
        self.assertEqual(default.details["fps"], 12.0)
        self.assertIn("-gif-", default.path.name)

    def test_to_gif_width_shrinks_but_never_enlarges(self):
        # The test clip is 320x240 and the default width is 480.
        default = self.run_op("to_gif")
        self.assertEqual((default.details["width"], default.details["height"]), (320, 240))
        self.assertEqual(ffmpeg.probe(default.path)["width"], 320)
        small = self.run_op("to_gif", params={"width": 160})
        self.assertEqual((small.details["width"], small.details["height"]), (160, 120))
        self.assertEqual(ffmpeg.probe(small.path)["width"], 160)
        self.assertEqual(self.run_op("to_gif", params={"width": 4096}).details["width"], 320)

    def test_to_webm_encodes_vp9_and_opus(self):
        result = self.run_op("to_webm")
        info = ffmpeg.probe(result.path)
        self.assertEqual(result.path.suffix, ".webm")
        self.assertEqual(info["video_codec"], "vp9")
        self.assertTrue(info["has_audio"])
        self.assertEqual(info["audio_codec"], "opus")
        self.assertEqual(result.details["encoder"], "libvpx-vp9")
        quiet = self.run_op("to_webm", self.silent, {"quality": 40})
        self.assertFalse(ffmpeg.probe(quiet.path)["has_audio"])


class FailureHandlingTests(ClipTestCase):
    """How ops translate ffmpeg and encoder failures; no real encode runs here."""

    def test_unreadable_and_missing_inputs(self):
        garbage = self.ws / "Videos" / "garbage.mp4"
        garbage.write_bytes(b"\x00\x01 not a video")
        for op_id in ("probe", "trim", "thumbnail", "to_webm", "extract_audio"):
            with self.subTest(op_id=op_id), self.assertRaises(VideoOpInputError):
                self.run_op(op_id, garbage)
        with self.assertRaises(FileNotFoundError):
            self.run_op("trim", self.ws / "Videos" / "missing.mp4")
        with self.assertRaises(VideoOpInputError):
            self.run_op("frames_to_video", self.clip, {})

    def test_ffmpeg_failures_leave_no_partial_output(self):
        before = workspace_files(self.ws)
        software = ffmpeg._encoder("libx264")
        for failure in (ffmpeg.FfmpegError("encode exploded"), ffmpeg.FfmpegUnavailableError("no ffmpeg")):
            with self.subTest(failure=type(failure).__name__):
                def explode(args, *_rest, **_kwargs):
                    Path(args[-1]).write_bytes(b"partial")
                    raise failure
                with patch.object(ops.ffmpeg, "run_ffmpeg", explode), \
                        patch.object(ops.ffmpeg, "choose_encoder", lambda prefer, crf=18: software):
                    with self.assertRaises(VideoOpExecutionError):
                        self.run_op("trim", params={"start": 0.5, "end": 1.5})
                    with self.assertRaises(VideoOpExecutionError):
                        self.run_op("extract_frames", params={"fps": 4})
        self.assertEqual(workspace_files(self.ws), before)

    def test_cancellation_removes_the_partial_output(self):
        software = ffmpeg._encoder("libx264")

        def cancel(args, *_rest, **_kwargs):
            Path(args[-1]).write_bytes(b"partial")
            raise ffmpeg.FfmpegCancelled("Cancelled")
        before = workspace_files(self.ws)
        with patch.object(ops.ffmpeg, "run_ffmpeg", cancel), \
                patch.object(ops.ffmpeg, "choose_encoder", lambda prefer, crf=18: software):
            with self.assertRaises(VideoOpCancelled):
                self.run_op("trim", params={"start": 0.5, "end": 1.5})
            with self.assertRaises(VideoOpCancelled):
                self.run_op("extract_frames", params={"fps": 4})
        self.assertEqual(workspace_files(self.ws), before)

    def test_encoder_refusals_are_input_errors(self):
        for failure in (ffmpeg.FfmpegError("The encoder h264_vaapi is not usable on this machine"),
                        ValueError("Unsupported encoder 'nope'")):
            with self.subTest(failure=type(failure).__name__), patch.object(ops.ffmpeg, "choose_encoder", side_effect=failure):
                with self.assertRaises(VideoOpInputError):
                    self.run_op("trim", params={"encoder": "h264_vaapi"})
        with patch.object(ops.ffmpeg, "choose_encoder", side_effect=ffmpeg.FfmpegUnavailableError("no ffmpeg")):
            with self.assertRaises(VideoOpExecutionError):
                self.run_op("trim")

    def test_hardware_encoder_falls_back_to_software_only_in_auto_mode(self):
        hardware = ffmpeg.Encoder("h264_vaapi", True, global_args=("-vaapi_device", "/dev/dri/renderD128"))
        software = ffmpeg.Encoder("libx264", False)
        runs = []

        def fake_run(args, ctx, output, *, duration, label):
            runs.append(list(args))
            if "-vaapi_device" in args:
                raise VideoOpExecutionError("hardware refused the size")

        def choose(prefer, crf=18):
            return software if prefer == "libx264" else hardware

        with patch.object(ops.ffmpeg, "choose_encoder", choose), patch.object(ops, "_run", fake_run), \
                patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ffmpeg.ENCODER_ENV, None)
            self.assertEqual(ops._h264(self.ctx, self.ws / "Videos" / "out.mp4", inputs=["-i", "x"], duration=1.0,
                                       label="x"), "libx264")
            self.assertEqual(len(runs), 2)
            self.assertIn("-vaapi_device", runs[0])
            self.assertNotIn("-vaapi_device", runs[1])
            self.assertIn("-threads", runs[1])
            self.assertNotIn("-threads", runs[0])
            runs.clear()
            with self.assertRaises(VideoOpExecutionError):
                ops._h264(self.ctx, self.ws / "Videos" / "out.mp4", inputs=["-i", "x"], duration=1.0, label="x",
                          prefer="h264_vaapi")
            self.assertEqual(len(runs), 1)
            runs.clear()
            os.environ[ffmpeg.ENCODER_ENV] = "h264_vaapi"
            with self.assertRaises(VideoOpExecutionError):
                ops._h264(self.ctx, self.ws / "Videos" / "out.mp4", inputs=["-i", "x"], duration=1.0, label="x")
            self.assertEqual(len(runs), 1)

    def test_h264_passes_the_encoder_args_and_even_sizes(self):
        captured = {}

        def fake_run(args, ctx, output, *, duration, label):
            captured["args"] = list(args)

        with patch.object(ops, "_run", fake_run), patch.object(ops.ffmpeg, "choose_encoder",
                                                               lambda prefer, crf=18: ffmpeg._encoder("libx264", 22)):
            encoder = ops._h264(self.ctx, self.ws / "Videos" / "out.mp4", inputs=["-i", "in.mp4"],
                                video_filters=["scale=161:-2"], maps=ops.KEEP_AUDIO, audio_args=ops.AAC,
                                duration=2.0, label="x")
        self.assertEqual(encoder, "libx264")
        args = captured["args"]
        self.assertEqual(args[:2], ["-i", "in.mp4"])
        self.assertEqual(args[args.index("-vf") + 1],
                         "scale=161:-2,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p")
        self.assertIn("-crf", args)
        self.assertEqual(args[args.index("-crf") + 1], "22")
        self.assertEqual(args[-3:], ["-movflags", "+faststart", str(self.ws / "Videos" / "out.mp4")])
        self.assertEqual(ops._threads(), ["-threads", "2"])
        with patch.dict(os.environ, {"MODLY_FFMPEG_THREADS": "abc"}):
            self.assertEqual(ops._threads(), ["-threads", str(max(1, (os.cpu_count() or 2) // 2))])
        with patch.dict(os.environ, {"MODLY_FFMPEG_THREADS": "0"}):
            self.assertEqual(ops._threads(), ["-threads", "1"])


class CancelTests(ClipTestCase):
    def test_cancelling_a_long_trim_leaves_nothing_behind(self):
        long_clip = make_long_clip(self.ws / "Inputs" / "long.mp4")
        long_hash = sha256_of(long_clip)
        before = {str(p) for p in (self.ws / "Videos").iterdir()}
        cancel = threading.Event()
        seen = []
        ctx = VideoOpContext(self.ws, cancel_event=cancel, progress_cb=lambda percent, label: seen.append(percent),
                             resolve_path=workspace_path_resolver(self.ws))
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.run_op, "trim", long_clip, {"start": 0, "end": 20}, ctx)
            timer = threading.Timer(0.3, cancel.set)
            timer.start()
            try:
                with self.assertRaises(VideoOpCancelled):
                    future.result(timeout=60)
            finally:
                timer.cancel()
                cancel.set()
        self.assertLess(time.monotonic() - started, 15.0)
        self.assertNotIn(100, seen)
        after = {str(p) for p in (self.ws / "Videos").iterdir()}
        self.assertEqual(after - before, set())
        self.assertEqual(sha256_of(long_clip), long_hash)


class VideoOpsRegistryTests(unittest.TestCase):
    def test_every_builtin_op_is_described_completely(self):
        described = video_ops_registry.describe()
        self.assertEqual([op["id"] for op in described], BUILTIN_IDS)
        for op in video_ops_registry:
            entry = op.describe()
            for key in ("id", "label", "category", "input", "output", "params_schema", "description", "next", "destructive"):
                self.assertIn(key, entry)
            self.assertTrue(entry["label"])
            self.assertTrue(entry["category"])
            self.assertFalse(entry["destructive"])
            self.assertIsInstance(op.agent, AgentTool)
            self.assertTrue(op.agent.description.strip())
            self.assertEqual(entry["description"], op.agent.description)
            json.dumps(entry)
        for schema in (op.params_schema for op in video_ops_registry):
            for param in schema:
                self.assertTrue(param["id"] and param["label"] and param["type"])

    def test_input_and_output_types(self):
        expected = {
            "probe": ("video", "none"), "thumbnail": ("video", "image"), "extract_frames": ("video", "frames"),
            "frames_to_video": ("frames", "video"), "trim": ("video", "video"), "resize": ("video", "video"),
            "fps_convert": ("video", "video"), "concat": ("video", "video"), "add_audio": ("video", "video"),
            "extract_audio": ("video", "audio"), "to_gif": ("video", "image"), "to_webm": ("video", "video"),
        }
        self.assertEqual({op.id: (op.input, op.output) for op in video_ops_registry}, expected)

    def test_every_suggested_next_step_is_a_registered_op(self):
        suggestions = 0
        for op in video_ops_registry:
            for next_id in op.next:
                suggestions += 1
                self.assertEqual(video_ops_registry.get(next_id).id, next_id)
        self.assertGreater(suggestions, 0)
        for op in video_ops_registry:
            self.assertNotIn(op.id, op.next)

    def test_agent_tool_params_name_schema_params(self):
        for op in video_ops_registry:
            ids = {schema["id"] for schema in op.params_schema}
            self.assertTrue(set(op.agent.params) <= ids, op.id)
            self.assertTrue(set(op.agent.required) <= set(op.agent.params), op.id)
        self.assertEqual(video_ops_registry.get("concat").agent.required, ("clips",))

    def test_agent_result_formatters_produce_a_line(self):
        sample = {"relative_path": "Videos/x.mp4", "path": "/ws/Videos/x.mp4", "details": {
            "width": 320, "height": 240, "fps": 24.0, "duration": 2.0, "encoder": "libx264", "frame_count": 8,
            "pattern": "frame_%06d.png", "has_video": True, "video_codec": "h264", "audio_codec": "aac"}}
        for op in video_ops_registry:
            if op.agent.format_result is not None:
                with self.subTest(op=op.id):
                    line = op.agent.format_result(sample)
                    self.assertIsInstance(line, str)
                    self.assertTrue(line.strip())
        probe_line = video_ops_registry.get("probe").agent.format_result({"details": {"has_video": False, "has_audio": True}})
        self.assertIn("No video stream", probe_line)

    def test_describe_copies_the_schema(self):
        op = video_ops_registry.get("concat")
        entry = op.describe()
        entry["params_schema"][0]["default"].append("Videos/x.mp4")
        entry["next"].append("nope")
        self.assertEqual(op.params_schema[0]["default"], [])
        self.assertEqual(op.next, ())

    def test_unknown_op_is_a_lookup_error(self):
        for call in (lambda: video_ops_registry.get("nope"), lambda: video_ops_registry.run("nope", Path("x"), {}, None),
                     lambda: video_ops_registry.resolve_params("nope", None)):
            with self.assertRaises(VideoOpNotFoundError):
                call()
        self.assertTrue(issubclass(VideoOpNotFoundError, LookupError))
        self.assertTrue(issubclass(VideoOpInputError, ValueError))

    def test_unknown_params_are_rejected(self):
        with self.assertRaises(ValueError) as caught:
            video_ops_registry.resolve_params("trim", {"start": 1, "nope": 1, "other": 2})
        self.assertEqual(str(caught.exception), "Unknown parameter(s) for trim: nope, other")

    def test_defaults_are_applied_without_mutating_the_schema(self):
        self.assertEqual(video_ops_registry.resolve_params("probe", None), {})
        self.assertEqual(video_ops_registry.resolve_params("trim", None),
                         {"start": 0.0, "end": 0.0, "encoder": "auto", "quality": 18})
        self.assertEqual(video_ops_registry.resolve_params("concat", None), {"clips": [], "encoder": "auto", "quality": 18})
        self.assertEqual(video_ops_registry.resolve_params("extract_frames", None), {
            "fps": 0.0, "every_n": 1, "start": 0.0, "end": 0.0, "max_frames": 0, "width": 0, "format": "png"})
        params = {"clips": ["a.mp4"]}
        first = video_ops_registry.resolve_params("concat", params)
        first["clips"].append("b.mp4")
        self.assertEqual(params, {"clips": ["a.mp4"]})
        self.assertEqual(video_ops_registry.resolve_params("concat", params)["clips"], ["a.mp4"])
        self.assertEqual(video_ops_registry.get("concat").params_schema[0]["default"], [])

    def test_numbers_are_clamped_and_coerced(self):
        resolved = video_ops_registry.resolve_params("trim", {"start": -5, "end": 999999, "quality": 99})
        self.assertEqual(resolved["start"], 0.0)
        self.assertEqual(resolved["end"], 86400.0)
        self.assertEqual(resolved["quality"], 51)
        self.assertEqual(video_ops_registry.resolve_params("resize", {"width": 99999, "height": 3.0}), {
            "width": 8192, "height": 3, "encoder": "auto", "quality": 18})
        self.assertIsInstance(video_ops_registry.resolve_params("trim", {"start": 1})["start"], float)
        self.assertEqual(video_ops_registry.resolve_params("trim", {"start": 1})["start"], 1.0)
        self.assertEqual(video_ops_registry.resolve_params("to_webm", {"quality": -1})["quality"], 0)

    def test_wrong_types_are_rejected(self):
        for op_id, bad in (("trim", {"start": "1"}), ("trim", {"start": True}), ("resize", {"width": 160.5}),
                          ("resize", {"width": "160"}), ("add_audio", {"audio": 5}), ("concat", {"clips": "a.mp4"}),
                          ("concat", {"clips": [1]}), ("concat", {"clips": {"a.mp4"}}), ("trim", {"encoder": ["auto"]}),
                          ("thumbnail", {"time": None})):
            with self.subTest(op_id=op_id, bad=bad), self.assertRaises(TypeError):
                video_ops_registry.resolve_params(op_id, bad)

    def test_selects_and_lists_are_validated(self):
        self.assertEqual(video_ops_registry.resolve_params("trim", {"encoder": "libx264"})["encoder"], "libx264")
        with self.assertRaises(ValueError) as caught:
            video_ops_registry.resolve_params("trim", {"encoder": "nope"})
        self.assertIn("encoder", str(caught.exception))
        with self.assertRaises(ValueError):
            video_ops_registry.resolve_params("extract_audio", {"format": "mp3"})
        with self.assertRaises(ValueError):
            video_ops_registry.resolve_params("extract_frames", {"format": 2})
        clips = [f"c{index}.mp4" for index in range(257)]
        with self.assertRaises(ValueError):
            video_ops_registry.resolve_params("concat", {"clips": clips})
        self.assertEqual(len(video_ops_registry.resolve_params("concat", {"clips": clips[:256]})["clips"]), 256)
        self.assertEqual(video_ops_registry.resolve_params("concat", {"clips": ("a.mp4",)})["clips"], ["a.mp4"])
        for value in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                video_ops_registry.resolve_params("trim", {"start": value})

    def test_register_rejects_duplicate_and_invalid_ids(self):
        registry = VideoOpsRegistry()
        self.assertEqual(registry.describe(), [])
        self.assertEqual(list(registry), [])
        op = VideoOp(id="good-1_op", label="Good", params_schema=(), fn=lambda *a: None, category="test")
        registry.register(op)
        self.assertEqual([item.id for item in registry], ["good-1_op"])
        with self.assertRaises(ValueError) as caught:
            registry.register(op)
        self.assertIn("Duplicate", str(caught.exception))
        with self.assertRaises(ValueError):
            video_ops_registry.register(video_ops_registry.get("trim"))
        self.assertEqual(len(list(video_ops_registry)), len(BUILTIN_IDS))
        for bad_id in ("Bad Id", "", "1abc", "-abc", "../x", "a/b", "probe ", "ß"):
            with self.subTest(bad_id=bad_id), self.assertRaises(ValueError):
                VideoOpsRegistry([VideoOp(id=bad_id, label="x", params_schema=(), fn=lambda *a: None, category="x")])
        with self.assertRaises(ValueError):
            registry.register(VideoOp(id="with.dot", label="x", params_schema=(), fn=lambda *a: None, category="x"))

    def test_run_checks_the_input_before_calling_the_op(self):
        calls = []

        def fn(path, params, ctx):
            calls.append((path, params, ctx))
            return VideoOpResult(details={"ok": True})

        registry = VideoOpsRegistry([
            VideoOp(id="video_op", label="v", params_schema=(), fn=fn, category="test"),
            VideoOp(id="frames_op", label="f", params_schema=(), fn=fn, category="test", input="frames", output="video"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = root / "a.mp4"
            file.write_bytes(b"x")
            ctx = VideoOpContext(root)
            self.assertEqual(registry.run("video_op", file, None, ctx).details, {"ok": True})
            self.assertEqual(calls[-1][2], ctx)
            with self.assertRaises(FileNotFoundError):
                registry.run("video_op", root / "missing.mp4", None, ctx)
            with self.assertRaises(VideoOpInputError):
                registry.run("frames_op", file, None, ctx)
            self.assertEqual(registry.run("frames_op", root, None, ctx).details, {"ok": True})
            self.assertEqual(calls[-1][0], root)
            self.assertEqual(registry.run("video_op", str(file), None, ctx).details, {"ok": True})
            self.assertEqual(calls[-1][0], file)


class OutputNameTests(unittest.TestCase):
    def test_new_path_never_returns_an_existing_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "nested" / "Videos"
            first = outputs.new_path(folder, "clip.mp4", "trim", ".mp4")
            self.assertFalse(first.exists())
            self.assertTrue(folder.is_dir())
            first.write_bytes(b"x")
            second = outputs.new_path(folder, "clip.mp4", "trim", ".mp4")
            self.assertNotEqual(first, second)
            self.assertFalse(second.exists())
            self.assertEqual(second.parent, folder)

    def test_names_follow_the_stem_tag_stamp_hex_pattern(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = outputs.new_path(folder, "clip.mp4", "trim", ".mp4")
            self.assertRegex(path.name, r"^clip-trim-\d{8}-\d{6}-[0-9a-f]{6}\.mp4$")
            self.assertRegex(outputs.new_path(folder, "clip.mp4", "12fps", ".mp4").name,
                             r"^clip-12fps-\d{8}-\d{6}-[0-9a-f]{6}\.mp4$")

    def test_earlier_operation_tags_are_stripped_from_the_stem(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = outputs.new_path(folder, "a-trim-20260101-010101-abcdef.mp4", "resize", ".mp4")
            self.assertTrue(path.name.startswith("a-resize-"), path.name)
            chained = outputs.new_path(folder, "a-trim-20260101-010101-abcdef-resize-20260101-010203-123456.mp4", "gif", ".gif")
            self.assertTrue(chained.name.startswith("a-gif-"), chained.name)
            deep = outputs.new_path(folder, "a-trim-20260101-010101-abcdef-12fps-20260101-010203-123456.mp4", "webm", ".webm")
            self.assertTrue(deep.name.startswith("a-webm-"), deep.name)
            kept = outputs.new_path(folder, "holiday-2024.mp4", "trim", ".mp4")
            self.assertTrue(kept.name.startswith("holiday-2024-trim-"), kept.name)
            lookalike = outputs.new_path(folder, "x-abcdef-12345678.mp4", "trim", ".mp4")
            self.assertTrue(lookalike.name.startswith("x-abcdef-12345678-trim-"), lookalike.name)

    def test_empty_extension_names_a_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = outputs.new_path(Path(tmp), "clip.mp4", "frames", "")
            self.assertEqual(path.suffix, "")
            self.assertEqual(path.parent, Path(tmp))
            self.assertRegex(path.name, r"^clip-frames-\d{8}-\d{6}-[0-9a-f]{6}$")
            path.mkdir()
            (path / "frame_000001.png").write_bytes(b"x")
            other = outputs.new_path(Path(tmp), "clip.mp4", "frames", "")
            self.assertNotEqual(path, other)

    def test_sanitize_stem(self):
        cases = {
            "My Video!.mp4": "My-Video", "clip": "clip", "": "video", "   ": "video", ".mp4": "mp4",
            "con.mp4": "video", "AUX.mp4": "video", "com1.mp4": "video", "lpt9.mov": "video",
            "café.mp4": "cafe", "video.mp4": "video", "a/b\\c.mp4": "c", "x" * 80 + ".mp4": "x" * 60,
            "__init__.py": "init", "one - two.mp4": "one-two", "-clip-.mp4": "clip",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(outputs.sanitize_stem(name), expected)
        self.assertEqual(outputs.sanitize_stem("", fallback="clip"), "clip")

    def test_gives_up_when_every_name_is_taken(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixed = type("FixedClock", (), {"now": staticmethod(lambda: datetime(2026, 1, 1, 1, 1, 1))})
            with patch.object(outputs, "datetime", fixed), patch.object(outputs.secrets, "token_hex", lambda n: "a1b2c3"):
                taken = outputs.new_path(Path(tmp), "clip.mp4", "trim", ".mp4")
                taken.write_bytes(b"x")
                with self.assertRaises(FileExistsError):
                    outputs.new_path(Path(tmp), "clip.mp4", "trim", ".mp4")
            self.assertEqual(taken.name, "clip-trim-20260101-010101-a1b2c3.mp4")


if __name__ == "__main__":
    unittest.main()
