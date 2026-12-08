import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from services.media import ffmpeg
from services.media.ffmpeg import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS
from tests.video_test_utils import ffmpeg_tool, make_clip, requires_ffmpeg



@requires_ffmpeg
class ProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.clip = make_clip(Path(cls.tmp.name) / "clip.mp4")

    def test_probe_describes_the_clip(self):
        info = ffmpeg.probe(self.clip)
        self.assertTrue(info["has_video"])
        self.assertTrue(info["has_audio"])
        self.assertEqual((info["width"], info["height"]), (320, 240))
        self.assertAlmostEqual(info["fps"], 24.0, delta=0.1)
        self.assertAlmostEqual(info["duration"], 2.0, delta=0.1)
        self.assertAlmostEqual(info["frame_count"], 48, delta=1)
        self.assertEqual(info["path"], str(self.clip))
        self.assertEqual(info["video_codec"], "h264")
        self.assertEqual(info["audio_codec"], "aac")
        self.assertEqual(info["sample_rate"], 44100)
        self.assertEqual(info["channels"], 1)
        self.assertTrue(info["size_bytes"] > 0)

    def test_probe_of_a_clip_without_audio(self):
        silent = make_clip(Path(self.tmp.name) / "silent.mp4", audio=False)
        info = ffmpeg.probe(silent)
        self.assertTrue(info["has_video"])
        self.assertFalse(info["has_audio"])
        self.assertNotIn("audio_codec", info)
        self.assertNotIn("channels", info)

    def test_probe_refuses_a_non_media_file(self):
        text = Path(self.tmp.name) / "notes.txt"
        text.write_text("not a video", encoding="utf-8")
        with self.assertRaises(ffmpeg.FfmpegError):
            ffmpeg.probe(text)
        garbage = Path(self.tmp.name) / "garbage.mp4"
        garbage.write_bytes(b"\x00\x01\x02not really a container")
        with self.assertRaises(ffmpeg.FfmpegError):
            ffmpeg.probe(garbage)


@unittest.skipUnless(ffmpeg.is_available(), "ffmpeg / ffprobe are not installed")
class FindToolTests(unittest.TestCase):
    def test_path_lookup_is_used_when_nothing_is_overridden(self):
        self.assertEqual(ffmpeg.find_tool("ffmpeg"), ffmpeg_tool("ffmpeg"))
        self.assertEqual(ffmpeg.find_tool("ffprobe"), ffmpeg_tool("ffprobe"))

    def test_missing_from_path_and_no_override_is_unavailable(self):
        with patch.dict(os.environ), patch("shutil.which", return_value=None) as which:
            os.environ.pop("MODLY_FFMPEG", None)
            os.environ.pop("MODLY_FFPROBE", None)
            with self.assertRaises(ffmpeg.FfmpegUnavailableError):
                ffmpeg.find_tool("ffmpeg")
            with self.assertRaises(ffmpeg.FfmpegUnavailableError):
                ffmpeg.find_tool("ffprobe")
            which.assert_called_with("ffprobe")
            self.assertFalse(ffmpeg.is_available())

    def test_override_pointing_at_a_missing_file_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"MODLY_FFMPEG": str(Path(tmp) / "missing-ffmpeg")}):
                with self.assertRaises(ffmpeg.FfmpegUnavailableError):
                    ffmpeg.find_tool("ffmpeg")

    def test_override_pointing_at_a_file_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "ffmpeg-custom"
            fake.write_bytes(b"#!/bin/sh\n")
            with patch.dict(os.environ, {"MODLY_FFMPEG": str(fake)}):
                self.assertEqual(ffmpeg.find_tool("ffmpeg"), str(fake))


class ChooseEncoderTests(unittest.TestCase):
    def setUp(self):
        ffmpeg.reset_encoder_cache()
        self.addCleanup(ffmpeg.reset_encoder_cache)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(ffmpeg.ENCODER_ENV, None)

    @requires_ffmpeg
    def test_env_override_selects_the_software_encoder(self):
        os.environ[ffmpeg.ENCODER_ENV] = "libx264"
        encoder = ffmpeg.choose_encoder()
        self.assertEqual(encoder.name, "libx264")
        self.assertFalse(encoder.hardware)
        self.assertEqual(encoder.describe(), {"name": "libx264", "hardware": False})
        self.assertIn("libx264", encoder.codec_args)

    @requires_ffmpeg
    def test_named_encoder_is_returned_when_it_works(self):
        encoder = ffmpeg.choose_encoder("libx264")
        self.assertEqual(encoder.name, "libx264")

    def test_auto_prefers_the_first_candidate_that_works(self):
        with patch.object(ffmpeg, "_works", lambda encoder: encoder.name == "libx264"):
            self.assertEqual(ffmpeg.choose_encoder("auto").name, "libx264")

    def test_auto_raises_when_no_encoder_works(self):
        with patch.object(ffmpeg, "_works", lambda encoder: False):
            with self.assertRaises(ffmpeg.FfmpegError) as caught:
                ffmpeg.choose_encoder("auto")
        self.assertIn("No working H.264 encoder", str(caught.exception))
        self.assertIn("h264_vaapi", str(caught.exception))

    def test_unknown_encoder_name_is_a_value_error(self):
        with self.assertRaises(ValueError) as caught:
            ffmpeg.choose_encoder("nope")
        self.assertIn("nope", str(caught.exception))
        with self.assertRaises(ValueError):
            ffmpeg._encoder("h264_nvenc")

    def test_named_encoder_that_does_not_work_is_an_ffmpeg_error(self):
        with patch.object(ffmpeg, "_works", lambda encoder: False):
            with self.assertRaises(ffmpeg.FfmpegError) as caught:
                ffmpeg.choose_encoder("h264_vaapi")
        self.assertIn("h264_vaapi", str(caught.exception))

    def test_auto_checks_hardware_before_software_and_caches_the_answer(self):
        tried = []

        def works(encoder):
            tried.append(encoder.name)
            return True

        with patch.object(ffmpeg, "_works", works), patch.object(ffmpeg.sys, "platform", "linux"):
            self.assertEqual(ffmpeg.choose_encoder("auto").name, "h264_vaapi")
            self.assertEqual(ffmpeg.choose_encoder("auto").name, "h264_vaapi")
        self.assertEqual(tried, ["h264_vaapi"])

    def test_auto_on_windows_prefers_amf(self):
        with patch.object(ffmpeg, "_works", lambda encoder: True), patch.object(ffmpeg.sys, "platform", "win32"):
            self.assertEqual(ffmpeg.choose_encoder("auto").name, "h264_amf")

    def test_candidates_by_platform(self):
        with patch.object(ffmpeg.sys, "platform", "win32"):
            self.assertEqual(ffmpeg._candidates(), ("h264_amf", "libx264"))
        with patch.object(ffmpeg.sys, "platform", "linux"):
            self.assertEqual(ffmpeg._candidates(), ("h264_vaapi", "libx264"))
        with patch.object(ffmpeg.sys, "platform", "darwin"):
            self.assertEqual(ffmpeg._candidates(), ("libx264",))

    def test_encoder_shapes_and_quality_clamping(self):
        vaapi = ffmpeg._encoder("h264_vaapi", crf=99)
        self.assertTrue(vaapi.hardware)
        self.assertEqual(vaapi.global_args[0], "-vaapi_device")
        self.assertEqual(vaapi.codec_args[-1], "51")
        self.assertEqual(vaapi.filters, ("format=nv12", "hwupload"))
        amf = ffmpeg._encoder("h264_amf", crf=-4)
        self.assertEqual(amf.codec_args[amf.codec_args.index("-qp_i") + 1], "0")
        self.assertEqual(amf.filters, ("format=nv12",))
        x264 = ffmpeg._encoder("libx264", crf=18)
        self.assertEqual(x264.codec_args, ("-c:v", "libx264", "-preset", "medium", "-crf", "18"))
        with patch.dict(os.environ, {ffmpeg.VAAPI_DEVICE_ENV: "/dev/dri/renderD129"}):
            self.assertEqual(ffmpeg._encoder("h264_vaapi").global_args[1], "/dev/dri/renderD129")

    def test_encode_args_builds_global_and_output_arguments(self):
        encoder = ffmpeg._encoder("h264_vaapi")
        before, after = ffmpeg.encode_args(encoder, ["scale=160:120"])
        self.assertEqual(before, ["-vaapi_device", ffmpeg.DEFAULT_VAAPI_DEVICE])
        self.assertEqual(after[0], "-vf")
        self.assertEqual(
            after[1],
            "scale=160:120,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=nv12,hwupload",
        )
        self.assertEqual(after[after.index("-c:v"):after.index("-movflags")], list(encoder.codec_args))
        self.assertEqual(after[-2:], ["-movflags", "+faststart"])
        before, after = ffmpeg.encode_args(ffmpeg._encoder("libx264"))
        self.assertEqual(before, [])
        self.assertEqual(after[1], "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p")

    def test_reset_encoder_cache_makes_the_choice_run_again(self):
        calls = []

        def works(encoder):
            calls.append(encoder.name)
            return True

        with patch.object(ffmpeg, "_works", works), patch.object(ffmpeg.sys, "platform", "win32"):
            ffmpeg.choose_encoder("auto")
            ffmpeg.reset_encoder_cache()
            ffmpeg.choose_encoder("auto")
        self.assertEqual(calls, ["h264_amf", "h264_amf"])

    def test_summary_reports_the_working_encoder(self):
        with patch.object(ffmpeg, "_works", lambda encoder: encoder.name == "libx264"):
            self.assertEqual(ffmpeg.summary(), {"available": True, "encoder": {"name": "libx264", "hardware": False}})

    def test_summary_reports_when_nothing_works(self):
        with patch.object(ffmpeg, "_works", lambda encoder: False):
            summary = ffmpeg.summary()
        self.assertTrue(summary["available"])
        self.assertIsNone(summary["encoder"])
        self.assertIn("No working H.264 encoder", summary["reason"])

    def test_summary_reports_a_missing_ffmpeg(self):
        with patch.object(ffmpeg, "is_available", return_value=False):
            self.assertEqual(ffmpeg.summary(), {"available": False, "reason": "ffmpeg / ffprobe not found on PATH"})

    @requires_ffmpeg
    def test_works_is_honest_about_an_encoder(self):
        self.assertTrue(ffmpeg._works(ffmpeg._encoder("libx264")))
        self.assertFalse(ffmpeg._works(ffmpeg.Encoder("nope", False, codec_args=("-c:v", "nope-encoder"))))
        self.assertFalse(ffmpeg._works(ffmpeg.Encoder("broken", False, filters=("no-such-filter",))))


@requires_ffmpeg
class RunFfmpegTests(unittest.TestCase):
    """`-re` reads the generated input at real-time speed, so these jobs run for
    seconds of wall-clock time unless the helper stops them."""

    REALTIME = ["-re", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24", "-c:v", "libx264",
                "-preset", "ultrafast", "-threads", "2", "-f", "null", "-"]

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MODLY_FFMPEG", None)
        os.environ.pop("MODLY_FFPROBE", None)

    def test_a_cancel_event_already_set_cancels_the_run(self):
        cancel = threading.Event()
        cancel.set()
        started = time.monotonic()
        with self.assertRaises(ffmpeg.FfmpegCancelled):
            ffmpeg.run_ffmpeg(self.REALTIME, cancel_event=cancel)
        self.assertLess(time.monotonic() - started, 4.0)

    def test_a_bad_argument_is_an_ffmpeg_error(self):
        with self.assertRaises(ffmpeg.FfmpegError) as caught:
            ffmpeg.run_ffmpeg(["-f", "lavfi", "-i", "no-such-lavfi-source=1", "-f", "null", "-"])
        self.assertTrue(str(caught.exception))

    def test_progress_reaches_100_on_success(self):
        seen = []
        args = ["-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=2", "-c:v", "libx264",
                "-preset", "ultrafast", "-threads", "2", "-f", "null", "-"]
        ffmpeg.run_ffmpeg(args, duration=2.0, progress_cb=lambda percent, label: seen.append((percent, label)),
                          label="Testing")
        self.assertEqual(seen[-1], (100, "Testing"))
        self.assertTrue(all(0 <= percent <= 100 for percent, _ in seen))
        self.assertEqual([percent for percent, _ in seen], sorted(percent for percent, _ in seen))
        self.assertGreater(len(seen), 1)

    def test_progress_is_not_reported_without_a_duration_or_callback(self):
        args = ["-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=1", "-c:v", "libx264",
                "-preset", "ultrafast", "-threads", "2", "-f", "null", "-"]
        seen = []
        ffmpeg.run_ffmpeg(args, progress_cb=lambda percent, label: seen.append(percent))
        self.assertEqual(seen, [100])

    def test_timeout_is_an_ffmpeg_error(self):
        with self.assertRaises(ffmpeg.FfmpegError) as caught:
            ffmpeg.run_ffmpeg(self.REALTIME, timeout=0.5)
        self.assertIn("did not finish within 0 s", str(caught.exception))

    def test_a_real_encode_writes_the_requested_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.mp4"
            ffmpeg.run_ffmpeg(["-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=1",
                               "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2", str(target)])
            self.assertEqual(ffmpeg.probe(target)["width"], 160)


class ErrorHierarchyTests(unittest.TestCase):
    def test_errors_are_runtime_errors(self):
        for error in (ffmpeg.FfmpegUnavailableError, ffmpeg.FfmpegError, ffmpeg.FfmpegCancelled):
            self.assertTrue(issubclass(error, RuntimeError))
        self.assertNotIsInstance(ffmpeg.FfmpegError("x"), ffmpeg.FfmpegUnavailableError)
        self.assertNotIsInstance(ffmpeg.FfmpegCancelled("x"), ffmpeg.FfmpegError)

    def test_extension_sets(self):
        self.assertEqual(ffmpeg.VIDEO_EXTENSIONS, frozenset({".mp4", ".mov", ".webm", ".mkv", ".m4v"}))
        self.assertEqual(ffmpeg.AUDIO_EXTENSIONS, frozenset({".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus"}))
        self.assertEqual(ffmpeg.IMAGE_EXTENSIONS, frozenset({".png", ".jpg", ".jpeg", ".webp"}))
        self.assertTrue(VIDEO_EXTENSIONS.isdisjoint(AUDIO_EXTENSIONS))


if __name__ == "__main__":
    unittest.main()
