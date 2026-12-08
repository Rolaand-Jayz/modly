import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover - depends on httpx being installed
    TestClient = None

import routers.video as video_router
import services.generator_registry as registry
from services.video_ops import VideoOpCancelled, VideoOpExecutionError, VideoOpResult
from tests.video_test_utils import make_clip, requires_ffmpeg, use_software_encoder

needs_test_client = unittest.skipUnless(TestClient is not None, "fastapi.testclient needs httpx")


@needs_test_client
@requires_ffmpeg
class VideoRouterTests(unittest.TestCase):
    def setUp(self):
        use_software_encoder(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        outside = make_clip(Path(self.tmp.name) / "outside" / "clip.mp4")
        self.relative = "Videos/clip.mp4"
        self.clip = self.workspace / self.relative
        self.clip.parent.mkdir(parents=True)
        shutil.copyfile(outside, self.clip)
        patcher = patch.object(registry, "WORKSPACE_DIR", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        app = FastAPI()
        app.include_router(video_router.router, prefix="/video")
        self.client = TestClient(app)

    def post(self, op, path, params=None):
        return self.client.post(f"/video/op/{op}", json={"path": path, "params": params or {}})

    def test_ops_lists_the_catalog_and_the_ffmpeg_summary(self):
        response = self.client.get("/video/ops")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["ops"], video_router.video_ops_registry.describe())
        self.assertEqual([op["id"] for op in body["ops"]][:4], ["probe", "thumbnail", "extract_frames", "frames_to_video"])
        self.assertEqual(body["ffmpeg"], {"available": True, "encoder": {"name": "libx264", "hardware": False}})

    def test_probe_reports_the_clip(self):
        response = self.post("probe", self.relative)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["op"], "probe")
        self.assertEqual(body["details"]["width"], 320)
        self.assertTrue(body["details"]["has_audio"])
        self.assertNotIn("path", body)
        self.assertNotIn("url", body)
        self.assertEqual([step["op"] for step in body["next"]], ["video/thumbnail", "video/extract_frames", "video/trim"])
        for step in body["next"]:
            self.assertIn("POST /video/op/", step["how"])
            self.assertIn("the same path", step["how"])

    def test_accepts_relative_absolute_and_workspace_url_forms(self):
        expected = self.post("probe", self.relative).json()["details"]
        for path in (str(self.clip), f"/workspace/{self.relative}", f"  {self.relative}  "):
            with self.subTest(path=path):
                response = self.post("probe", path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["details"], expected)

    def test_paths_outside_the_workspace_are_refused(self):
        for path in (str(Path(self.tmp.name) / "outside" / "clip.mp4"), "../outside/clip.mp4",
                     str(self.workspace / "Videos" / ".." / ".." / "outside" / "clip.mp4")):
            with self.subTest(path=path):
                response = self.post("probe", path)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["detail"]["code"], "outside_workspace")
        self.assertEqual(self.post("probe", "").status_code, 400)
        self.assertEqual(self.post("probe", "").json()["detail"]["code"], "missing_path")

    def test_missing_file_unknown_op_and_bad_params(self):
        response = self.post("probe", "Videos/missing.mp4")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "not_found")
        response = self.post("nope", self.relative)
        self.assertEqual(response.status_code, 404)
        self.assertIn("Unknown video operation: nope", response.json()["detail"])
        for params in ({"start": "later"}, {"start": 1, "bogus": 2}, {"start": 5}, {"encoder": "magic"}):
            with self.subTest(params=params):
                response = self.post("trim", self.relative, params)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIsInstance(response.json()["detail"], str)

    def test_only_videos_and_audio_reach_a_video_op(self):
        image = self.workspace / "Images" / "frame.png"
        image.parent.mkdir()
        image.write_bytes(b"\x89PNG fake")
        response = self.post("trim", "Images/frame.png")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "wrong_type")
        response = self.post("trim", "Videos")
        self.assertEqual(response.status_code, 400)
        response = self.post("frames_to_video", self.relative)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "wrong_type")
        self.assertIn("folder of images", response.json()["detail"]["message"])
        (self.workspace / "Videos" / "broken.mp4").write_bytes(b"not a video")
        response = self.post("trim", "Videos/broken.mp4")
        self.assertEqual(response.status_code, 400)

    def test_a_successful_trim_answers_with_the_file_reference(self):
        response = self.post("trim", self.relative, {"start": 0.5, "end": 1.5})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["op"], "trim")
        self.assertTrue(Path(body["path"]).is_file())
        self.assertEqual(Path(body["path"]), Path(body["path"]).resolve())
        self.assertTrue(body["relative_path"].startswith("Videos/"))
        self.assertTrue("-trim-" in body["relative_path"])
        self.assertTrue(body["url"].startswith("/workspace/"))
        self.assertEqual(body["url"], f"/workspace/{body['relative_path']}")
        self.assertEqual(body["type"], "video")
        self.assertAlmostEqual(body["details"]["duration"], 1.0, delta=0.15)
        self.assertEqual(body["details"]["width"], 320)
        self.assertEqual(body["next"], [])

    def test_frames_flow_through_the_router(self):
        extracted = self.post("extract_frames", self.relative, {"fps": 4}).json()
        self.assertEqual(extracted["type"], "frames")
        self.assertEqual(extracted["details"]["frame_count"], 8)
        self.assertNotIn("url", extracted)
        self.assertNotIn("size_bytes", extracted)
        self.assertEqual(extracted["next"][0]["op"], "video/frames_to_video")
        self.assertIn("this result's relative_path", extracted["next"][0]["how"])
        rebuilt = self.post("frames_to_video", extracted["relative_path"], {"audio": self.relative})
        self.assertEqual(rebuilt.status_code, 200, rebuilt.text)
        self.assertEqual(rebuilt.json()["type"], "video")
        self.assertTrue(rebuilt.json()["details"]["has_audio"])
        thumbnail = self.post("thumbnail", self.relative, {"width": 160}).json()
        self.assertEqual(thumbnail["type"], "image")
        self.assertTrue(thumbnail["url"].startswith("/workspace/Images/"))

    def test_audio_only_files_are_accepted(self):
        self.post("extract_audio", self.relative)
        audio = next((self.workspace / "Audio").glob("*.wav"))
        response = self.post("extract_audio", f"Audio/{audio.name}", {"format": "m4a"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["type"], "audio")


@requires_ffmpeg
class RunVideoOpHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        (self.workspace / "Videos").mkdir(parents=True)
        patcher = patch.object(registry, "WORKSPACE_DIR", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.video = self.workspace / "Videos" / "clip.mp4"
        self.video.write_bytes(b"x")

    def test_unknown_op_lists_what_exists(self):
        with self.assertRaises(HTTPException) as caught:
            video_router.get_video_op("nope")
        self.assertEqual(caught.exception.status_code, 404)
        self.assertIn("trim", caught.exception.detail)
        self.assertEqual(video_router.get_video_op("trim").id, "trim")

    def test_input_resolution_errors(self):
        with self.assertRaises(HTTPException) as caught:
            video_router.resolve_video_op_input(video_router.get_video_op("probe"), "")
        self.assertEqual((caught.exception.status_code, caught.exception.detail["code"]), (400, "missing_path"))
        with self.assertRaises(HTTPException) as caught:
            video_router.resolve_video_op_input(video_router.get_video_op("probe"), "Videos/missing.mp4")
        self.assertEqual((caught.exception.status_code, caught.exception.detail["code"]), (404, "not_found"))
        with self.assertRaises(HTTPException) as caught:
            video_router.resolve_video_op_input(video_router.get_video_op("probe"), "/etc/hosts")
        self.assertEqual((caught.exception.status_code, caught.exception.detail["code"]), (403, "outside_workspace"))
        video = self.workspace / "Videos" / "clip.mp4"
        video.write_bytes(b"x")
        with self.assertRaises(HTTPException) as caught:
            video_router.resolve_video_op_input(video_router.get_video_op("frames_to_video"), "Videos/clip.mp4")
        self.assertEqual((caught.exception.status_code, caught.exception.detail["code"]), (400, "wrong_type"))
        with self.assertRaises(video_router.VideoOpInputError):
            video_router._extra_path("../outside.mp4")
        self.assertEqual(video_router._extra_path("/workspace/Videos/clip.mp4"), video.resolve())

    def test_response_shape(self):
        op = video_router.get_video_op("probe")
        response = video_router.video_op_response(op, VideoOpResult(details={"width": 320}))
        self.assertEqual(response, {"op": "probe", "details": {"width": 320}, "next": [
            {"op": "video/thumbnail", "how": 'POST /video/op/thumbnail with {"path": <the same path>}'},
            {"op": "video/extract_frames", "how": 'POST /video/op/extract_frames with {"path": <the same path>}'},
            {"op": "video/trim", "how": 'POST /video/op/trim with {"path": <the same path>}'},
        ]})
        produced = self.workspace / "Videos" / "clip-trim-20260101-010101-abcdef.mp4"
        produced.write_bytes(b"x")
        response = video_router.video_op_response(video_router.get_video_op("trim"), VideoOpResult(path=produced, details={"a": 1}))
        self.assertEqual(response["relative_path"], "Videos/clip-trim-20260101-010101-abcdef.mp4")
        self.assertEqual(response["url"], "/workspace/Videos/clip-trim-20260101-010101-abcdef.mp4")
        self.assertEqual(response["type"], "video")
        self.assertEqual(response["next"], [])

    def test_cancellations_and_failures_are_mapped(self):
        with patch.object(video_router.video_ops_registry, "run", side_effect=VideoOpCancelled("Cancelled")):
            with self.assertRaises(VideoOpCancelled):
                video_router.run_video_op("probe", "Videos/clip.mp4", {})
        with patch.object(video_router.video_ops_registry, "run", side_effect=VideoOpExecutionError("ffmpeg died")):
            with self.assertRaises(HTTPException) as caught:
                video_router.run_video_op("probe", "Videos/clip.mp4", {})
            self.assertEqual(caught.exception.status_code, 500)
            with patch.object(video_router.ffmpeg, "is_available", return_value=False):
                with self.assertRaises(HTTPException) as caught:
                    video_router.run_video_op("probe", "Videos/clip.mp4", {})
                self.assertEqual(caught.exception.status_code, 503)
        with patch.object(video_router.video_ops_registry, "run", side_effect=FileNotFoundError("gone")):
            with self.assertRaises(HTTPException) as caught:
                video_router.run_video_op("probe", "Videos/clip.mp4", {})
            self.assertEqual(caught.exception.status_code, 404)

    def test_run_video_op_wires_progress_cancel_and_path_resolution(self):
        seen = []
        cancel = threading.Event()
        context_captured = {}

        def fake_run(op_name, input_path, params, context):
            context_captured.update(op=op_name, input=input_path, workspace=context.workspace_dir,
                                    progress_cb=context.progress_cb, cancel=context.cancel_event,
                                    resolve=context.resolve_path)
            context.progress(50, "Half way")
            return VideoOpResult(details={"ok": True})

        with patch.object(video_router.video_ops_registry, "run", fake_run):
            response = video_router.run_video_op("probe", "Videos/clip.mp4", {"x": 1},
                                                 progress_cb=lambda percent, label: seen.append((percent, label)),
                                                 cancel_event=cancel)
        self.assertEqual(response["details"], {"ok": True})
        self.assertEqual(seen, [(50, "Half way")])
        self.assertEqual(context_captured["input"], self.video.resolve())
        self.assertEqual(context_captured["workspace"], self.workspace)
        self.assertIs(context_captured["cancel"], cancel)
        self.assertEqual(context_captured["resolve"]("Videos/clip.mp4"), self.video.resolve())


if __name__ == "__main__":
    unittest.main()
