import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import services.generator_registry as registry
from services import workspace_files
from services.workspace_files import (
    DATA_TYPES,
    WorkspacePathError,
    data_type_of,
    describe_file,
    import_file,
    list_assets,
    resolve_workspace_path,
    workspace_relative,
)

BASE = 1_700_000_000.0


def assert_path_error(test_case, status, code, call):
    with test_case.assertRaises(WorkspacePathError) as caught:
        call()
    test_case.assertEqual(caught.exception.status, status)
    test_case.assertEqual(caught.exception.code, code)
    return caught.exception


class WorkspaceFilesTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        patcher = patch.object(registry, "WORKSPACE_DIR", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)

    def touch(self, relative, data=b"x", mtime=None) -> Path:
        path = self.workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path


class DataTypeTests(WorkspaceFilesTestCase):
    def test_each_extension_family_has_a_data_type(self):
        families = {
            "video": (".mp4", ".MOV", ".mov", ".webm", ".mkv", ".m4v"),
            "image": (".png", ".jpg", ".jpeg", ".JPG", ".webp", ".gif"),
            "audio": (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus"),
            "mesh": (".glb", ".gltf", ".obj", ".stl", ".ply", ".splat", ".fbx"),
            "text": (".txt", ".md"),
        }
        for expected, suffixes in families.items():
            for suffix in suffixes:
                with self.subTest(suffix=suffix):
                    self.assertEqual(data_type_of(self.workspace / f"file{suffix}"), expected)
        for name in ("clip.json", "clip.mp3g", "clip", ".mp4", "clip.mp4.bak", "clip.py", "clip.pdf", "clip"):
            with self.subTest(name=name):
                self.assertIsNone(data_type_of(self.workspace / name))
        self.assertEqual(DATA_TYPES, ("image", "video", "audio", "mesh", "text", "scene", "frames"))

    def test_folders_are_scenes_or_frames_by_their_marker_file(self):
        scene = self.touch("scene-room/scene-manifest.json", b"{}")
        frames = self.touch("frames-1/frames.json", b"{}")
        self.touch("frames-1/frame_000001.png")
        both = self.touch("both/frames.json")
        self.touch("both/scene-manifest.json")
        for folder, expected in ((scene.parent, "scene"), (frames.parent, "frames"), (both.parent, "scene")):
            with self.subTest(folder=folder.name):
                self.assertEqual(data_type_of(folder), expected)
                self.assertEqual(data_type_of(self.workspace / folder.name / ".." / folder.name), expected)
        plain = self.workspace / "plain"
        plain.mkdir()
        self.assertIsNone(data_type_of(plain))
        video_named = self.workspace / "folder.mp4"
        video_named.mkdir()
        self.assertIsNone(data_type_of(video_named))
        self.assertEqual(data_type_of(self.workspace / "scene-room"), "scene")


class ResolveWorkspacePathTests(WorkspaceFilesTestCase):
    def setUp(self):
        super().setUp()
        self.clip = self.touch("Videos/clip.mp4", b"video")
        self.image = self.touch("Images/p.png", b"png")
        self.text = self.touch("notes.txt", b"txt")
        self.sibling = self.root / "workspace-other" / "clip.mp4"
        self.sibling.parent.mkdir()
        self.sibling.write_bytes(b"video")

    def test_accepts_relative_absolute_and_workspace_url_forms(self):
        expected = self.clip.resolve()
        for raw in ("Videos/clip.mp4", str(self.clip), "/workspace/Videos/clip.mp4", "  Videos/clip.mp4  ",
                    str(self.workspace / "Videos" / ".." / "Videos" / "clip.mp4")):
            with self.subTest(raw=raw):
                self.assertEqual(resolve_workspace_path(raw), expected)
        self.assertEqual(resolve_workspace_path("Videos/clip.mp4", types=("video",)), expected)
        self.assertEqual(resolve_workspace_path("Videos/clip.mp4", types=("video", "audio"), what="file"), expected)
        self.assertEqual(resolve_workspace_path(".", what="folder"), self.workspace.resolve())
        self.assertEqual(resolve_workspace_path("Videos", what="folder"), (self.workspace / "Videos").resolve())
        self.assertEqual(resolve_workspace_path("Videos", types=(None,), what="folder"),
                         (self.workspace / "Videos").resolve())

    def test_rejects_everything_outside_the_workspace(self):
        outside = self.root / "outside.mp4"
        outside.write_bytes(b"video")
        for raw in (str(outside), "../outside.mp4", "/etc/hosts", str(self.sibling),
                    str(self.workspace / "Videos" / ".." / ".." / "outside.mp4"), "/workspace/../outside.mp4"):
            with self.subTest(raw=raw):
                error = assert_path_error(self, 403, "outside_workspace", lambda: resolve_workspace_path(raw))
                self.assertIn("inside the workspace folder", error.message)
                self.assertIn(str(self.workspace), error.message)

    def test_rejects_missing_empty_and_wrongly_typed_paths(self):
        error = assert_path_error(self, 404, "not_found", lambda: resolve_workspace_path("Videos/missing.mp4"))
        self.assertIn("Videos/missing.mp4", error.message)
        assert_path_error(self, 404, "not_found", lambda: resolve_workspace_path("Videos/missing.mp4", what="clip"))
        for raw in ("", "   ", None, 5):
            with self.subTest(raw=raw):
                assert_path_error(self, 400, "missing_path", lambda: resolve_workspace_path(raw))
        error = assert_path_error(self, 400, "wrong_type", lambda: resolve_workspace_path("Images/p.png", types=("video",)))
        self.assertIn("must be video", error.message)
        error = assert_path_error(self, 400, "wrong_type",
                                  lambda: resolve_workspace_path("notes.txt", types=("video", "audio"), what="clip"))
        self.assertIn("must be video or audio", error.message)
        self.assertIn("text", error.message)
        self.touch("other.bin")
        error = assert_path_error(self, 400, "wrong_type", lambda: resolve_workspace_path("other.bin", types=("image",)))
        self.assertIn("not a supported file", error.message)

    def test_rejects_a_symlink_escaping_the_workspace_when_supported(self):
        outside = self.root / "outside.mp4"
        outside.write_bytes(b"video")
        link = self.workspace / "Videos" / "link.mp4"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"file symlinks are unavailable on this host: {exc}")
        assert_path_error(self, 403, "outside_workspace", lambda: resolve_workspace_path("Videos/link.mp4"))
        inside_link = self.workspace / "Videos" / "inside.mp4"
        inside_link.symlink_to(self.clip)
        self.assertEqual(resolve_workspace_path("Videos/inside.mp4"), self.clip.resolve())

    def test_describe_file_and_workspace_relative(self):
        self.assertEqual(workspace_relative(self.clip), "Videos/clip.mp4")
        self.assertIsNone(workspace_relative(self.root / "outside.mp4"))
        described = describe_file(self.clip)
        self.assertEqual(described, {
            "path": str(self.clip.resolve()), "relative_path": "Videos/clip.mp4", "type": "video",
            "url": "/workspace/Videos/clip.mp4",
        })
        self.assertEqual(describe_file(self.workspace / "Videos"), {
            "path": str((self.workspace / "Videos").resolve()), "relative_path": "Videos", "type": None,
        })


class ListAssetsTests(WorkspaceFilesTestCase):
    def setUp(self):
        super().setUp()
        self.assets = {
            "Videos/a.mp4": ("video", BASE + 10),
            "Videos/b.mp4": ("video", BASE + 20),
            "Images/p.png": ("image", BASE + 30),
            "Audio/s.wav": ("audio", BASE + 40),
            "model.glb": ("mesh", BASE + 50),
            "notes.txt": ("text", BASE + 60),
        }
        for relative, (_, mtime) in self.assets.items():
            self.touch(relative, mtime=mtime)
        scene = self.touch("scene-room/scene-manifest.json", b"{}", BASE + 70)
        self.touch("scene-room/model.glb", b"glb", BASE + 5)
        self.assets["scene-room"] = ("scene", BASE + 70)
        self.assets["scene-room/model.glb"] = ("mesh", BASE + 5)
        frames = self.touch("frames-1/frames.json", b"{}", BASE + 80)
        self.touch("frames-1/frame_000001.png", mtime=BASE + 81)
        self.touch("frames-1/frame_000002.png", mtime=BASE + 82)
        self.touch("frames-1/notes.txt", mtime=BASE + 83)
        self.assets["frames-1"] = ("frames", BASE + 80)
        for name in ("scene-room", "frames-1"):
            modified = self.assets[name][1]
            os.utime(self.workspace / name, (modified, modified))
        self.touch("other.json", b"{}")
        self.touch("README", b"")
        self.skipped = [
            ".hidden.mp4", ".dotdir/x.mp4", "tmp/t.mp4", "Temp/x.mp4", "cache/c.png", "node_modules/n.png",
            "__pycache__/m.pyc", "Videos/.secret.mp4", "Videos/tmp/deep.mp4",
        ]
        for relative in self.skipped:
            self.touch(relative, mtime=BASE + 100)
        self.expected_order = [relative for relative, _ in sorted(self.assets.items(), key=lambda item: -item[1][1])]

    def relatives(self, listing):
        return [entry["relative_path"] for entry in listing["assets"]]

    def test_lists_every_typed_asset_newest_first(self):
        listing = list_assets()
        self.assertEqual(self.relatives(listing), self.expected_order)
        self.assertEqual(listing["total"], len(self.expected_order))
        self.assertFalse(listing["truncated"])
        self.assertEqual(listing["workspace"], str(self.workspace.resolve()))
        self.assertLessEqual(listing["now"], time.time() + 1)
        for entry in listing["assets"]:
            self.assertEqual(entry["type"], self.assets[entry["relative_path"]][0])
            self.assertEqual(entry["modified"], self.assets[entry["relative_path"]][1])

    def test_filters_by_type(self):
        self.assertEqual(self.relatives(list_assets(data_type="video")), ["Videos/b.mp4", "Videos/a.mp4"])
        self.assertEqual(self.relatives(list_assets(data_type="image")), ["Images/p.png"])
        self.assertEqual(self.relatives(list_assets(data_type="frames")), ["frames-1"])
        self.assertEqual(self.relatives(list_assets(data_type="scene")), ["scene-room"])
        self.assertEqual(self.relatives(list_assets(data_type="mesh")), ["model.glb", "scene-room/model.glb"])
        self.assertEqual(self.relatives(list_assets(data_type="audio")), ["Audio/s.wav"])
        empty = list_assets(data_type="text", since=BASE + 1000)
        self.assertEqual(empty["assets"], [])
        self.assertEqual((empty["total"], empty["truncated"]), (0, False))

    def test_since_limit_and_truncated(self):
        recent = list_assets(since=BASE + 45)
        self.assertEqual(self.relatives(recent), ["frames-1", "scene-room", "notes.txt", "model.glb"])
        self.assertEqual(recent["total"], 4)
        self.assertEqual(list_assets(since=time.time() + 1000)["assets"], [])
        limited = list_assets(limit=3)
        self.assertEqual(self.relatives(limited), self.expected_order[:3])
        self.assertEqual((limited["total"], limited["truncated"]), (len(self.expected_order), True))
        exact = list_assets(limit=len(self.expected_order))
        self.assertEqual(exact["truncated"], False)
        self.assertEqual(len(list_assets(limit=0)["assets"]), 1)
        self.assertEqual(len(list_assets(limit=10_000)["assets"]), len(self.expected_order))

    def test_skips_hidden_files_and_scratch_folders(self):
        listed = set(self.relatives(list_assets()))
        for relative in (*self.skipped, "other.json", "README"):
            self.assertNotIn(relative, listed)
        self.assertNotIn("Videos", listed)

    def test_a_frames_folder_is_one_asset_and_its_images_are_not_listed(self):
        listing = list_assets(data_type="frames")
        self.assertEqual(len(listing["assets"]), 1)
        entry = listing["assets"][0]
        self.assertEqual(entry["relative_path"], "frames-1")
        self.assertEqual(entry["type"], "frames")
        self.assertEqual(entry["path"], str((self.workspace / "frames-1").resolve()))
        self.assertNotIn("url", entry)
        self.assertNotIn("size_bytes", entry)
        listed = self.relatives(list_assets(data_type="image"))
        self.assertEqual(listed, ["Images/p.png"])
        inside = list_assets(folder="frames-1")
        self.assertEqual(self.relatives(inside), ["frames-1"])

    def test_entry_shape(self):
        for entry in list_assets()["assets"]:
            with self.subTest(entry=entry["relative_path"]):
                self.assertEqual(Path(entry["path"]), (self.workspace / entry["relative_path"]).resolve())
                self.assertEqual(entry["modified"], self.assets[entry["relative_path"]][1])
                self.assertIsInstance(entry["modified"], float)
        video = list_assets(data_type="video")["assets"][-1]
        self.assertEqual(video["type"], "video")
        self.assertEqual(video["url"], "/workspace/Videos/a.mp4")
        self.assertEqual(video["size_bytes"], 1)
        scene = list_assets(data_type="scene")["assets"][0]
        self.assertEqual(scene["type"], "scene")
        self.assertNotIn("url", scene)
        self.assertNotIn("size_bytes", scene)

    def test_listing_a_subfolder(self):
        inside = list_assets(folder="Videos")
        self.assertEqual(self.relatives(inside), ["Videos/b.mp4", "Videos/a.mp4"])
        self.assertEqual(inside["total"], 2)
        inside = list_assets(folder="Videos", data_type="image")
        self.assertEqual(inside["assets"], [])
        self.assertEqual(list_assets(folder=str(self.workspace / "Videos"))["total"], 2)
        self.assertEqual(list_assets(folder="/workspace/Images")["total"], 1)

    def test_folder_errors(self):
        assert_path_error(self, 403, "outside_workspace", lambda: list_assets(folder="../outside"))
        assert_path_error(self, 404, "not_found", lambda: list_assets(folder="nope"))
        assert_path_error(self, 400, "not_a_folder", lambda: list_assets(folder="notes.txt"))


class ImportFileTests(WorkspaceFilesTestCase):
    def setUp(self):
        super().setUp()
        self.source = self.root / "downloads" / "clip.mp4"
        self.source.parent.mkdir()
        self.source.write_bytes(b"video-bytes")
        self.originals = {path: path.read_bytes() for path in self.source.parent.iterdir()}

    def test_copies_an_outside_file_into_inputs_without_touching_the_source(self):
        result = import_file(str(self.source))
        self.assertTrue(result["imported"])
        self.assertEqual(result["relative_path"], "Inputs/clip.mp4")
        self.assertEqual(Path(result["path"]), (self.workspace / "Inputs" / "clip.mp4").resolve())
        self.assertEqual(result["type"], "video")
        self.assertEqual(result["url"], "/workspace/Inputs/clip.mp4")
        self.assertEqual(result["source"], str(self.source.resolve()))
        self.assertEqual(Path(result["path"]).read_bytes(), b"video-bytes")
        self.assertEqual(self.source.read_bytes(), b"video-bytes")
        self.assertEqual({path: path.read_bytes() for path in self.source.parent.iterdir()}, self.originals)
        self.assertEqual(workspace_files.IMPORT_FOLDER, "Inputs")

    def test_never_overwrites_an_existing_file(self):
        first = import_file(str(self.source))
        other = self.root / "other" / "clip.mp4"
        other.parent.mkdir()
        other.write_bytes(b"a different clip with the same name")
        second = import_file(str(other))
        self.assertTrue(second["imported"])
        self.assertNotEqual(second["path"], first["path"])
        self.assertRegex(second["relative_path"], r"^Inputs/clip-[0-9a-f]{6}\.mp4$")
        self.assertEqual(Path(first["path"]).read_bytes(), b"video-bytes")
        self.assertEqual(Path(second["path"]).read_bytes(), b"a different clip with the same name")
        third = import_file(str(other))
        self.assertNotIn(third["relative_path"], (first["relative_path"], second["relative_path"]))

    def test_a_file_already_in_the_workspace_is_returned_as_is(self):
        imported = import_file(str(self.source))
        again = import_file(imported["path"])
        self.assertEqual(again["imported"], False)
        self.assertEqual(again["path"], imported["path"])
        self.assertEqual(again["relative_path"], imported["relative_path"])
        self.assertNotIn("source", again)
        self.assertEqual(sorted(p.name for p in (self.workspace / "Inputs").iterdir()), ["clip.mp4"])

    def test_rejects_relative_unsupported_and_missing_sources(self):
        error = assert_path_error(self, 400, "not_absolute", lambda: import_file("downloads/clip.mp4"))
        self.assertIn("absolute path", error.message)
        for name in ("notes.json", "script.py", "archive.zip", "noextension"):
            path = self.root / name
            path.write_bytes(b"x")
            with self.subTest(name=name):
                error = assert_path_error(self, 400, "wrong_type", lambda: import_file(str(path)))
                self.assertIn("not an image, video, audio, mesh or text file", error.message)
        assert_path_error(self, 404, "not_found", lambda: import_file(str(self.root / "missing.mp4")))
        assert_path_error(self, 404, "not_found", lambda: import_file(str(self.root / "downloads")))
        for raw in ("", "   ", None):
            with self.subTest(raw=raw):
                assert_path_error(self, 400, "missing_path", lambda: import_file(raw))
        self.assertFalse((self.workspace / "Inputs").exists())

    def test_rejects_bad_folder_names(self):
        for folder in ("", "../outside", "a/b", "Inputs/../..", ".hidden", " Inputs", "Inputs ", "x" * 65, "Inputs.", "Inputs/"):
            with self.subTest(folder=folder):
                error = assert_path_error(self, 400, "bad_folder", lambda: import_file(str(self.source), folder))
                self.assertIn("simple folder name", error.message)
        self.assertEqual(sorted(p.name for p in self.workspace.iterdir()), [])

    def test_rejects_files_over_the_import_limit(self):
        with patch.object(workspace_files, "MAX_IMPORT_BYTES", 10):
            error = assert_path_error(self, 400, "too_large", lambda: import_file(str(self.source)))
        self.assertIn("16 GiB", error.message)
        self.assertEqual(workspace_files.MAX_IMPORT_BYTES, 16 * 1024**3)

    def test_folder_choice_and_name_cleaning(self):
        result = import_file(str(self.source), "My Files")
        self.assertEqual(result["relative_path"], "My Files/clip.mp4")
        messy = self.root / "downloads" / "My Clip (1).MP4"
        messy.write_bytes(b"v")
        result = import_file(str(messy))
        self.assertEqual(result["relative_path"], "Inputs/My-Clip-1.mp4")
        self.assertEqual(result["type"], "video")
        long_name = self.root / "downloads" / (("y" * 80) + ".wav")
        long_name.write_bytes(b"a")
        self.assertEqual(import_file(str(long_name))["relative_path"], f"Inputs/{'y' * 60}.wav")
        for name, kind in (("notes.md", "text"), ("model.glb", "mesh"), ("tune.ogg", "audio")):
            path = self.root / "downloads" / name
            path.write_bytes(b"x")
            self.assertEqual(import_file(str(path))["type"], kind)


if __name__ == "__main__":
    unittest.main()
