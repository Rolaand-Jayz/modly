import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services import video_input
from services.artifact_input import (
    ARTIFACT_PATH_PARAMS,
    RESERVED_ARTIFACT_PARAMS,
    SUPPORTED_ARTIFACT_INPUTS,
    TypedArtifactInput,
    artifact_path_param,
    revalidate_artifact_input,
    validate_artifact_input,
)
from services.scene_input import validate_scene_input
from services.video_input import validate_video_input, validate_video_output
from tests.video_test_utils import make_audio_only_mp4, make_clip, requires_ffmpeg


@requires_ffmpeg
class ValidateVideoInputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        self.clip = make_clip(self.workspace / "Videos" / "clip.mp4")
        self.relative = "Videos/clip.mp4"

    def test_accepts_a_workspace_clip_and_returns_its_canonical_path(self):
        resolved = validate_video_input(self.workspace, self.relative)
        self.assertEqual(resolved, self.clip.resolve())
        self.assertEqual(resolved, validate_video_input(self.workspace, "Videos\\clip.mp4"))
        self.assertIsInstance(resolved, Path)

    def test_rejects_absolute_traversal_and_empty_paths(self):
        for path in (str(self.clip), "/etc/passwd", "../outside.mp4", "Videos/../Videos/clip.mp4",
                     "Videos//clip.mp4", "Videos/./clip.mp4", "C:/outside.mp4", "", "   ", "Videos/%2e%2e/clip.mp4"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_video_input(self.workspace, path)
        with self.assertRaises(ValueError):
            validate_video_input(self.workspace, None)

    def test_rejects_a_symlink_that_escapes_the_workspace_when_supported(self):
        outside = make_clip(Path(self.tmp.name) / "outside.mp4")
        link = self.workspace / "Videos" / "link.mp4"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"file symlinks are unavailable on this host: {exc}")
        with self.assertRaises(ValueError):
            validate_video_input(self.workspace, "Videos/link.mp4")

    def test_rejects_wrong_extension_and_missing_files(self):
        text = self.workspace / "Videos" / "notes.txt"
        text.write_text("hello", encoding="utf-8")
        for path in ("Videos/notes.txt", "Videos/clip", "Videos/missing.mp4", "Videos"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_video_input(self.workspace, path)

    def test_rejects_a_file_that_is_not_a_video(self):
        garbage = self.workspace / "Videos" / "garbage.mp4"
        garbage.write_bytes(b"\x00\x01\x02\x03not a container at all")
        with self.assertRaises(ValueError) as caught:
            validate_video_input(self.workspace, "Videos/garbage.mp4")
        self.assertIn("not a readable video", str(caught.exception))

    def test_rejects_an_audio_only_file_with_a_video_extension(self):
        audio_only = make_audio_only_mp4(self.workspace / "Videos" / "audio-only.mp4", self.clip)
        self.assertFalse(video_input.probe(audio_only)["has_video"])
        with self.assertRaises(ValueError) as caught:
            validate_video_input(self.workspace, "Videos/audio-only.mp4")
        self.assertIn("no video stream", str(caught.exception))

    def test_rejects_files_over_the_size_limit(self):
        with patch.object(video_input, "MAX_VIDEO_BYTES", 10):
            with self.assertRaises(ValueError) as caught:
                validate_video_input(self.workspace, self.relative)
        self.assertIn("limit", str(caught.exception))
        self.assertEqual(video_input.MAX_VIDEO_BYTES, 16 * 1024**3)

    def test_reports_a_missing_ffmpeg_as_a_value_error(self):
        with patch.object(video_input, "probe", side_effect=video_input.FfmpegUnavailableError("no ffmpeg")):
            with self.assertRaises(ValueError) as caught:
                validate_video_input(self.workspace, self.relative)
        self.assertIn("cannot be checked", str(caught.exception))


@requires_ffmpeg
class ValidateVideoOutputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        self.clip = make_clip(self.workspace / "Workflows" / "out.mp4")
        self.outside = make_clip(Path(self.tmp.name) / "outside.mp4")

    def test_accepts_a_clip_inside_the_workspace(self):
        self.assertEqual(validate_video_output(self.workspace, self.clip), self.clip.resolve())

    def test_rejects_a_clip_outside_the_workspace(self):
        for path in (self.outside, self.workspace / "Workflows" / "missing.mp4"):
            with self.subTest(path=path), self.assertRaises(ValueError) as caught:
                validate_video_output(self.workspace, path)
        self.assertIn("outside the workspace", str(caught.exception))

    def test_rejects_a_non_video_inside_the_workspace(self):
        text = self.workspace / "Workflows" / "notes.txt"
        text.write_text("hello", encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            validate_video_output(self.workspace, text)
        self.assertIn("not a valid workspace video", str(caught.exception))

    def test_rejects_a_missing_workspace(self):
        with self.assertRaises(OSError):
            validate_video_output(self.workspace / "nope", self.clip)


class ArtifactInputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        self.scene = self.workspace / "Workflows" / "room"
        self.scene.mkdir(parents=True)
        self.manifest = self.scene / "scene-manifest.json"
        self.manifest.write_text('{"schema": "modly.scene-manifest.v1", "sceneRoot": ".", "assets": []}',
                                 encoding="utf-8")

    @requires_ffmpeg
    def test_video_kind_returns_a_typed_video_input(self):
        make_clip(self.workspace / "Videos" / "clip.mp4")
        typed = validate_artifact_input(self.workspace, "video", "Videos/clip.mp4")
        self.assertIsInstance(typed, TypedArtifactInput)
        self.assertEqual(typed.kind, "video")
        self.assertEqual(typed.path, (self.workspace / "Videos" / "clip.mp4").resolve())

    def test_scene_kind_returns_a_typed_scene_input(self):
        typed = validate_artifact_input(self.workspace, "scene", "Workflows/room")
        self.assertEqual(typed.kind, "scene")
        self.assertEqual(typed.path, self.manifest.resolve())
        self.assertEqual(typed.path, validate_scene_input(self.workspace, "Workflows/room"))

    def test_unsupported_kind_is_rejected(self):
        for kind in ("audio", "image", "capture", "", None):
            with self.subTest(kind=kind), self.assertRaises(ValueError) as caught:
                validate_artifact_input(self.workspace, kind, "Videos/clip.mp4")
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                artifact_path_param(kind)
        self.assertEqual(SUPPORTED_ARTIFACT_INPUTS, frozenset({"scene", "video"}))

    def test_invalid_inputs_raise_value_errors(self):
        with self.assertRaises(ValueError):
            validate_artifact_input(self.workspace, "video", "../outside.mp4")
        with self.assertRaises(ValueError):
            validate_artifact_input(self.workspace, "video", "Videos/missing.mp4")

    def test_path_params_per_kind(self):
        self.assertEqual(artifact_path_param("video"), "video_path")
        self.assertEqual(artifact_path_param("scene"), "scene_manifest_path")
        self.assertEqual(ARTIFACT_PATH_PARAMS, {"scene": "scene_manifest_path", "video": "video_path"})
        for name in ("video_path", "scene_manifest_path", "scene_path", "artifact_path", "input_kind", "input_path"):
            self.assertIn(name, RESERVED_ARTIFACT_PARAMS)

    def test_revalidate_repeats_the_containment_and_content_checks(self):
        self.assertEqual(
            revalidate_artifact_input(self.workspace, TypedArtifactInput("scene", self.manifest)),
            TypedArtifactInput("scene", self.manifest.resolve()),
        )
        outside = Path(self.tmp.name) / "scene-manifest.json"
        outside.write_text(self.manifest.read_text(encoding="utf-8"), encoding="utf-8")
        with self.assertRaises(ValueError):
            revalidate_artifact_input(self.workspace, TypedArtifactInput("scene", outside))
        with self.assertRaises(ValueError):
            revalidate_artifact_input(self.workspace, TypedArtifactInput("audio", self.manifest))
        with self.assertRaises(ValueError):
            revalidate_artifact_input(self.workspace, TypedArtifactInput("scene", self.workspace / "gone"))


if __name__ == "__main__":
    unittest.main()
