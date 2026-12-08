import asyncio
import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError

import routers.generation as generation
import services.generator_registry as registry
from schemas.generation import GenerateFromArtifactRequest
from services.artifact_input import RESERVED_ARTIFACT_PARAMS, TypedArtifactInput
from tests.video_test_utils import make_clip, requires_ffmpeg


class _Registry:
    def __init__(self, manifest=None):
        self.manifest = manifest or {"input": "video", "output": "video", "params_schema": []}
        self.switched = False
    def get_generator(self, model_id): return object()
    def get_manifest(self, model_id): return dict(self.manifest)
    def switch_model(self, model_id): self.switched = True


@requires_ffmpeg
class VideoGenerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        self.clip = make_clip(self.workspace / "Videos" / "clip.mp4")
        self.registry = _Registry()
        patches = [
            patch.object(generation, "generator_registry", self.registry),
            patch.object(registry, "WORKSPACE_DIR", self.workspace),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self._clear_jobs)

    @staticmethod
    def _clear_jobs():
        generation._jobs.clear()
        generation._cancel_events.clear()
        generation._cancelled.clear()
        generation._completed_at.clear()
        generation._job_generators.clear()

    def _queue(self, **overrides):
        request = GenerateFromArtifactRequest(**{
            "input_kind": "video", "input_path": "Videos/clip.mp4", "model_id": "demo/video", **overrides,
        })
        tasks = BackgroundTasks()
        result = asyncio.run(generation.generate_from_artifact(request, tasks))
        return result, tasks

    def test_queues_a_typed_video_and_strips_reserved_params(self):
        forged = {name: "/etc/passwd" for name in RESERVED_ARTIFACT_PARAMS}
        result, tasks = self._queue(params={**forged, "video_path": "/etc/passwd", "quality": "high"},
                                    collection="Videos")
        queued, = tasks.tasks
        self.assertEqual(result["job_id"], queued.args[0])
        typed = queued.args[1]
        self.assertIsInstance(typed, TypedArtifactInput)
        self.assertEqual(typed.kind, "video")
        self.assertEqual(typed.path, self.clip.resolve())
        params = queued.args[2]
        self.assertEqual(params["video_path"], str(self.clip.resolve()))
        self.assertEqual(params["quality"], "high")
        self.assertEqual(set(params), {"video_path", "quality"})
        self.assertNotIn("artifact_path", params)
        self.assertEqual(queued.args[3], "Videos")
        self.assertEqual(queued.args[4], "video")
        self.assertEqual(queued.args[5], "demo/video")
        self.assertFalse(self.registry.switched)

    def test_rejects_a_model_whose_manifest_does_not_accept_video(self):
        self.registry.manifest = {"input": "image"}
        tasks = BackgroundTasks()
        with self.assertRaises(HTTPException) as caught:
            asyncio.run(generation.generate_from_artifact(GenerateFromArtifactRequest(
                input_kind="video", input_path="Videos/clip.mp4", model_id="demo/image"), tasks))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("does not accept video input", caught.exception.detail)
        self.assertEqual(tasks.tasks, [])
        self.assertEqual(generation._jobs, {})
        self.assertFalse(self.registry.switched)

    def test_declared_inputs_list_decides_what_is_accepted(self):
        self.registry.manifest = {"inputs": ["video", "text"], "output": "video"}
        _, tasks = self._queue()
        self.assertEqual(tasks.tasks[0].args[4], "video")
        self.registry.manifest = {"inputs": ["image", "scene"]}
        with self.assertRaises(HTTPException):
            self._queue()

    def test_unsupported_input_kinds_fail_validation(self):
        for kind in ("audio", "capture", "image", "mesh", None):
            with self.subTest(kind=kind), self.assertRaises(ValidationError):
                GenerateFromArtifactRequest(input_kind=kind, input_path="Videos/clip.mp4", model_id="demo/video")

    def test_rejects_traversal_and_unreadable_inputs_before_queueing(self):
        for path in ("../outside.mp4", "/etc/passwd", "Videos/missing.mp4", "Videos/notes.txt"):
            with self.subTest(path=path), self.assertRaises(HTTPException) as caught:
                self._queue(input_path=path)
            self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(generation._jobs, {})
        self.assertFalse(self.registry.switched)

    def test_unknown_model_is_a_400(self):
        def missing(model_id):
            raise KeyError(model_id)
        self.registry.get_manifest = missing
        with self.assertRaises(HTTPException) as caught:
            self._queue(model_id="demo/nope")
        self.assertEqual(caught.exception.status_code, 400)


@requires_ffmpeg
class RunnerVideoInputTests(unittest.TestCase):
    """runner.py runs inside the model's own venv: import it the way test_runner does."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        self.clip = make_clip(self.workspace / "Videos" / "clip.mp4")
        extension = Path(self.tmp.name) / "ext"
        extension.mkdir()
        (extension / "manifest.json").write_text("{}", encoding="utf-8")
        with patch.dict(os.environ, {"EXTENSION_DIR": str(extension)}):
            self.runner = importlib.import_module("runner")

    def test_decode_typed_video_revalidates_against_the_worker_workspace(self):
        with patch.object(self.runner, "WORKSPACE_DIR", self.workspace):
            typed = self.runner.decode_model_input({"input": {"kind": "video", "path": str(self.clip)}})
            self.assertEqual(typed.kind, "video")
            self.assertEqual(typed.path, self.clip.resolve())
            self.assertIs(type(typed), TypedArtifactInput)

    def test_decode_rejects_videos_outside_the_worker_workspace_and_other_kinds(self):
        outside = make_clip(Path(self.tmp.name) / "outside.mp4")
        with patch.object(self.runner, "WORKSPACE_DIR", self.workspace):
            for value in ({"kind": "video", "path": str(outside)}, {"kind": "audio", "path": str(self.clip)},
                          {"kind": "scene", "path": str(self.clip)}, {"kind": "video", "path": str(self.clip), "x": 1},
                          {"kind": "video"}):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    self.runner.decode_model_input({"input": value})

    def test_decode_keeps_legacy_image_bytes(self):
        with patch.object(self.runner, "WORKSPACE_DIR", self.workspace):
            self.assertEqual(self.runner.decode_model_input({"image_b64": "aW1hZ2U="}), b"image")


if __name__ == "__main__":
    unittest.main()
