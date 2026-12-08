import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import services.generator_registry as registry
from services import process_runs
from services.media import ffmpeg
from services.process_run_store import PROCESS_RUNS_FILENAME, process_run_store
from services.process_extensions import (
    ProcessExtensionCancelled,
    ProcessExtensionError,
    list_process_extensions,
    run_process_extension,
)
from tests.video_test_utils import has_ffmpeg_filter, make_clip, make_long_clip, sha256_of, use_software_encoder

REPO_ROOT = Path(__file__).resolve().parents[2]
VIDEO_TOOLS = REPO_ROOT / "extensions" / "video-tools"

ECHO_PROCESSOR = '''import json
import sys

message = json.loads(sys.stdin.readline())
text = (message.get("input") or {}).get("text") or ""


def emit(event):
    print(json.dumps(event), flush=True)


print("plain log line", flush=True)
emit({"type": "log", "level": "info", "message": "working"})
emit({"type": "progress", "percent": 40, "label": "Uppercasing"})
upper = message.get("nodeId") == "upper"
emit({"type": "done", "result": {"text": text.upper() if upper else text.lower(),
                                 "node": message.get("nodeId"), "params": message.get("params")}})
'''

SLEEPER_PROCESSOR = '''import json
import sys
import time

message = json.loads(sys.stdin.readline())
print(json.dumps({"type": "progress", "percent": 5, "label": "Sleeping"}), flush=True)
time.sleep(30)
print(json.dumps({"type": "done", "result": {"slept": True}}), flush=True)
'''

BOOM_PROCESSOR = '''import sys
sys.stdin.readline()
print('{"type": "error", "message": "boom"}', flush=True)
print("some noise after the error", flush=True)
'''

CRASH_PROCESSOR = '''import sys
sys.stdin.readline()
print("kaboom trace", file=sys.stderr, flush=True)
sys.exit(3)
'''

QUIET_PROCESSOR = "import sys\nsys.stdin.readline()\n"


def write_extension(root: Path, extension_id: str, manifest: dict, source: str = "", entry: str = "processor.py") -> Path:
    folder = root / extension_id
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"entry": entry, **manifest}), encoding="utf-8")
    (folder / entry).write_text(source, encoding="utf-8")
    return folder


def build_extensions(root: Path) -> Path:
    ext = root / "ext"
    ext.mkdir()
    shutil.copytree(VIDEO_TOOLS, ext / "video-tools")
    write_extension(ext, "echo-upper", {
        "id": "echo-upper", "name": "Echo Upper", "type": "process", "entry": "processor.py",
        "description": "Changes the case of text.",
        "nodes": [
            {"id": "upper", "name": "Upper Case", "input": "text", "output": "text", "params_schema": []},
            {"id": "lower", "name": "Lower Case", "input": "text", "output": "text"},
        ],
    }, ECHO_PROCESSOR)
    write_extension(ext, "sleeper", {"id": "sleeper", "name": "Sleeper", "type": "process"}, SLEEPER_PROCESSOR)
    write_extension(ext, "boom", {"id": "boom", "name": "Boom", "type": "process"}, BOOM_PROCESSOR)
    write_extension(ext, "crash", {"id": "crash", "name": "Crash", "type": "process"}, CRASH_PROCESSOR)
    write_extension(ext, "quiet", {"id": "quiet", "name": "Quiet", "type": "process"}, QUIET_PROCESSOR)
    write_extension(ext, "js-fake", {"id": "js-fake", "name": "JS Fake", "type": "process", "entry": "processor.js"},
                    "// runs in electron\n", entry="processor.js")
    write_extension(ext, "model-fake", {"id": "model-fake", "name": "Model Fake", "type": "model"}, "x = 1\n")
    write_extension(ext, "no-manifest", {"id": "ignored"}, "", entry="README.md")
    (ext / "no-manifest" / "manifest.json").unlink()
    write_extension(ext, "bad-entry", {"id": "bad-entry", "name": "Bad Entry", "type": "process", "entry": "missing.py"})
    write_extension(ext, "escaping-entry", {"id": "escaping-entry", "name": "Escaping Entry", "type": "process",
                                            "entry": "../echo-upper/processor.py"})
    return ext


class ExtensionFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._class_tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._class_tmp.cleanup)
        cls.fixture = Path(cls._class_tmp.name)
        cls.extensions = build_extensions(cls.fixture)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "workspace"
        self.workspace.mkdir()
        for patcher in (patch.object(registry, "WORKSPACE_DIR", self.workspace),
                        patch.object(registry, "EXTENSIONS_DIR", self.extensions)):
            patcher.start()
            self.addCleanup(patcher.stop)


class ListProcessExtensionsTests(ExtensionFixture):
    def test_lists_python_and_javascript_nodes(self):
        listed = {entry["id"]: entry for entry in list_process_extensions()}
        self.assertEqual(sorted(listed), [
            "bad-entry", "boom", "crash", "echo-upper/lower", "echo-upper/upper", "escaping-entry", "js-fake",
            "quiet", "sleeper", "video-tools/smooth_fps", "video-tools/stabilize",
        ])
        for node_id in ("video-tools/stabilize", "video-tools/smooth_fps"):
            entry = listed[node_id]
            self.assertEqual((entry["runtime"], entry["headless"], entry["kind"]), ("python", True, "process"))
            self.assertEqual((entry["input"], entry["output"]), ("video", "video"))
            self.assertEqual(entry["ext_id"], "video-tools")
            self.assertEqual(entry["node_id"], node_id.split("/")[1])
            self.assertTrue(entry["name"])
            self.assertTrue(entry["description"])
            self.assertTrue(entry["params_schema"][0]["id"])
        self.assertEqual(listed["video-tools/stabilize"]["name"], "Stabilize Video")
        self.assertEqual([param["id"] for param in listed["video-tools/stabilize"]["params_schema"]],
                         ["smoothing", "shakiness", "zoom"])
        self.assertEqual((listed["echo-upper/upper"]["input"], listed["echo-upper/upper"]["output"]), ("text", "text"))
        self.assertEqual(listed["echo-upper/lower"]["name"], "Lower Case")
        self.assertEqual(listed["echo-upper/upper"]["description"], "Changes the case of text.")

    def test_manifests_without_nodes_are_one_node(self):
        listed = {entry["id"]: entry for entry in list_process_extensions()}
        for extension_id in ("sleeper", "boom", "quiet"):
            entry = listed[extension_id]
            self.assertEqual((entry["id"], entry["node_id"], entry["ext_id"]), (extension_id, "", extension_id))
            self.assertEqual((entry["input"], entry["output"]), ("mesh", "mesh"))
            self.assertEqual(entry["name"], {"sleeper": "Sleeper", "boom": "Boom", "quiet": "Quiet"}[extension_id])
            self.assertEqual(entry["params_schema"], [])

    def test_javascript_extensions_are_listed_as_not_headless(self):
        listed = {entry["id"]: entry for entry in list_process_extensions()}
        entry = listed["js-fake"]
        self.assertEqual((entry["runtime"], entry["headless"]), ("javascript", False))
        self.assertNotIn("model-fake", listed)
        self.assertNotIn("no-manifest", listed)
        with patch.object(registry, "EXTENSIONS_DIR", None):
            self.assertEqual(list_process_extensions(), [])
        with patch.object(registry, "EXTENSIONS_DIR", self.fixture / "missing"):
            self.assertEqual(list_process_extensions(), [])


class RunProcessExtensionTests(ExtensionFixture):
    def test_echo_extension_returns_its_result_and_reports_progress(self):
        progress = []
        result = run_process_extension("echo-upper", "upper", {"text": "hello"}, {"x": 1},
                                       progress_cb=lambda percent, label: progress.append((percent, label)))
        self.assertEqual(result, {"text": "HELLO", "node": "upper", "params": {"x": 1}})
        self.assertEqual(progress, [(40, "Uppercasing")])
        self.assertEqual(run_process_extension("echo-upper", "lower", {"text": "Hello"}, {})["text"], "hello")
        self.assertEqual(run_process_extension("echo-upper", "", {"text": "a"}, {})["text"], "a")

    def test_the_worker_gets_the_workspace_and_temp_folders(self):
        source = ECHO_PROCESSOR.replace('"node": message.get("nodeId")',
                                        '"node": message.get("nodeId"), "workspace": message.get("workspaceDir"), '
                                        '"temp": message.get("tempDir"), "file": (message.get("input") or {}).get("filePath")')
        write_extension(self.extensions, "env-probe", {"id": "env-probe", "name": "Env Probe", "type": "process"}, source)
        result = run_process_extension("env-probe", "", {"filePath": "/ws/x.txt", "extra": 1}, {})
        self.assertEqual(result["workspace"], str(self.workspace))
        self.assertEqual(result["temp"], tempfile.gettempdir())
        self.assertEqual(result["file"], "/ws/x.txt")

    def test_javascript_extensions_only_run_inside_the_app(self):
        with self.assertRaises(ProcessExtensionError) as caught:
            run_process_extension("js-fake", "", {}, {})
        self.assertIn("JavaScript process extension", str(caught.exception))
        self.assertIn("Modly app only", str(caught.exception))

    def test_unsafe_unknown_and_unusable_extensions_are_rejected(self):
        for extension_id in ("../x", "echo-upper/..", "", "nope", ".", ".hidden", "Echo-Upper", "x/y"):
            with self.subTest(extension_id=extension_id), self.assertRaises(ProcessExtensionError) as caught:
                run_process_extension(extension_id, "", {}, {})
            self.assertIn("not found", str(caught.exception))
        for extension_id in ("no-manifest", "sleeper/missing"):
            with self.subTest(extension_id=extension_id), self.assertRaises(ProcessExtensionError) as caught:
                run_process_extension(extension_id, "", {}, {})
            self.assertIn("not found", str(caught.exception))
        with self.assertRaises(ProcessExtensionError) as caught:
            run_process_extension("model-fake", "", {}, {})
        self.assertIn("not a process extension", str(caught.exception))
        for extension_id in ("bad-entry", "escaping-entry"):
            with self.subTest(extension_id=extension_id), self.assertRaises(ProcessExtensionError) as caught:
                run_process_extension(extension_id, "", {}, {})
            self.assertIn("no usable entry file", str(caught.exception))

    def test_error_events_and_crashes_are_reported(self):
        with self.assertRaises(ProcessExtensionError) as caught:
            run_process_extension("boom", "", {}, {})
        self.assertEqual(str(caught.exception), "boom")
        with self.assertRaises(ProcessExtensionError) as caught:
            run_process_extension("crash", "", {}, {})
        self.assertIn("kaboom trace", str(caught.exception))
        self.assertEqual(run_process_extension("quiet", "", {}, {}), {})
        with self.assertRaises(ProcessExtensionError):
            run_process_extension("nope", "", {}, {})

    def test_cancelling_a_running_extension_stops_it_quickly(self):
        cancel = threading.Event()
        started = time.monotonic()

        def on_progress(percent, label):
            cancel.set()

        with self.assertRaises(ProcessExtensionCancelled):
            run_process_extension("sleeper", "", {}, {}, progress_cb=on_progress, cancel_event=cancel)
        self.assertLess(time.monotonic() - started, 10)
        already = threading.Event()
        already.set()
        with self.assertRaises(ProcessExtensionCancelled):
            run_process_extension("sleeper", "", {}, {}, cancel_event=already)


class ProcessRunTests(ExtensionFixture):
    def setUp(self):
        super().setUp()
        use_software_encoder(self)
        self.addCleanup(self.drain)
        self.clip = make_clip(self.workspace / "Videos" / "clip.mp4")
        self.relative = "Videos/clip.mp4"

    def drain(self):
        for run in list(process_runs._runs.values()):
            process_runs.cancel(run.run_id)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if all(run.status in process_runs.TERMINAL for run in process_runs._runs.values()):
                break
            time.sleep(0.05)
        process_runs._runs.clear()
        process_runs._request_keys.clear()

    def start(self, process, payload, request_key=None):
        return process_runs.start(process, payload, request_key)

    def wait(self, run_id, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = process_runs.get(run_id)
            if state["status"] in process_runs.TERMINAL:
                return state
            time.sleep(0.02)
        self.fail(f"run {run_id} did not finish: {process_runs.get(run_id)}")

    def test_video_probe_run_reports_details(self):
        started = self.start("video/probe", {"path": self.relative})
        self.assertEqual(sorted(started), ["created_at", "details", "error", "error_detail", "finished_at", "next",
                                           "output", "outputs", "process", "progress", "request_key", "reused",
                                           "run_id", "status", "step"])
        self.assertEqual(started["process"], "video/probe")
        self.assertIn(started["status"], ("pending", "running"))
        final = self.wait(started["run_id"])
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["progress"], 100)
        self.assertIsNone(final["error"])
        self.assertIsNotNone(final["finished_at"])
        self.assertIsNone(final["output"])
        self.assertEqual(final["details"]["width"], 320)
        self.assertTrue(final["details"]["has_audio"])
        self.assertEqual([step["op"] for step in final["next"]], ["video/thumbnail", "video/extract_frames", "video/trim"])
        self.assertEqual(process_runs.get(started["run_id"]), final)

    def test_video_trim_run_publishes_its_output(self):
        before = sha256_of(self.clip)
        started = self.start("video/trim", {"path": self.relative, "params": {"start": 0.5, "end": 1.5}})
        final = self.wait(started["run_id"])
        self.assertEqual(final["status"], "done", final)
        output = final["output"]
        self.assertEqual(output["type"], "video")
        self.assertTrue(output["relative_path"].startswith("Videos/"))
        self.assertTrue("-trim-" in output["relative_path"])
        self.assertEqual(Path(output["path"]), Path(output["path"]).resolve())
        self.assertTrue(Path(output["path"]).is_file())
        self.assertTrue(output["url"].startswith("/workspace/"))
        self.assertEqual(output["relative_path"], self.relative.replace("clip.mp4", output["relative_path"].split("/")[-1]))
        self.assertAlmostEqual(final["details"]["duration"], 1.0, delta=0.15)
        self.assertEqual(sha256_of(self.clip), before)

    def test_extension_run_on_a_video(self):
        if not has_ffmpeg_filter("vidstabdetect"):
            self.skipTest("this ffmpeg build has no vidstabdetect filter")
        before = sha256_of(self.clip)
        started = self.start("extension/video-tools/stabilize", {"path": self.relative, "params": {"smoothing": 5}})
        final = self.wait(started["run_id"], timeout=120)
        self.assertEqual(final["status"], "done", final)
        output = final["output"]
        self.assertEqual(output["type"], "video")
        self.assertIn("-stabilized-", output["relative_path"])
        self.assertTrue(output["relative_path"].startswith("Videos/"))
        self.assertEqual(Path(output["path"]).is_file(), True)
        self.assertTrue(ffmpeg.probe(Path(output["path"]))["has_video"])
        self.assertEqual(final["details"], {})
        self.assertEqual(sha256_of(self.clip), before)
        self.assertNotIn("filePath", final["details"])

    def test_extension_run_on_text(self):
        started = self.start("extension/echo-upper/upper", {"text": "hi there", "params": {"x": 1}})
        final = self.wait(started["run_id"])
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["details"], {"text": "HI THERE"})
        self.assertIsNone(final["output"])
        self.assertEqual(final["progress"], 100)

    def test_extension_errors_end_the_run_with_the_message(self):
        started = self.start("extension/boom", {})
        final = self.wait(started["run_id"])
        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"], "boom")
        self.assertEqual(final["error_detail"], {"code": "failed", "message": "boom", "hint": None})
        self.assertEqual(final["outputs"], [])
        self.assertNotEqual(final["progress"], 100)
        started = self.start("extension/js-fake", {})
        final = self.wait(started["run_id"])
        self.assertEqual(final["status"], "error")
        self.assertIn("Modly app only", final["error"])

    def test_bad_requests_are_rejected_at_start(self):
        cases = [
            ("bogus/probe", {"path": self.relative}, 404),
            ("video", {"path": self.relative}, 400),
            ("model", {"path": self.relative}, 400),
            ("", {"path": self.relative}, 400),
            ("/probe", {"path": self.relative}, 404),
            ("video/", {"path": self.relative}, 404),
            ("video/nope", {"path": self.relative}, 404),
            ("video/probe", {}, 400),
            ("video/probe", {"path": ""}, 400),
            ("video/probe", {"path": 5}, 400),
            ("video/probe", {"path": self.relative, "params": ["x"]}, 400),
            ("video/probe", {"path": self.relative, "params": []}, 400),
            # A path that cannot work is refused before anything is queued.
            ("video/probe", {"path": "Videos/missing.mp4"}, 404),
            ("video/probe", {"path": "../outside.mp4"}, 403),
            ("image/crop", {"path": "Images/missing.png"}, 404),
            ("image/crop", {"path": self.relative}, 400),
            ("mesh/decimate", {"path": "Workflows/missing.glb"}, 404),
            ("video/probe", {"path": self.relative, "params": "none"}, 400),
            ("video/probe", None, 400),
            ("model/nope-model", {"path": self.relative}, 404),
        ]
        for process, payload, status in cases:
            with self.subTest(process=process, payload=payload):
                with self.assertRaises(process_runs.ProcessRunError) as caught:
                    self.start(process, payload)
                self.assertEqual(caught.exception.status, status)
                self.assertTrue(caught.exception.message)
                self.assertEqual(str(caught.exception), caught.exception.message)
        self.assertEqual(process_runs._runs, {})
        self.assertTrue(issubclass(process_runs.ProcessRunError, ValueError))

    def test_unusable_paths_say_why(self):
        (self.workspace / "Videos" / "nope.txt").write_text("x", encoding="utf-8")
        for payload, status, message in (({"path": "Videos/missing.mp4"}, 404, "not found"),
                                         ({"path": "../outside.mp4"}, 403, "inside the workspace"),
                                         ({"path": "Videos/nope.txt"}, 400, "must be video or audio")):
            with self.subTest(payload=payload):
                with self.assertRaises(process_runs.ProcessRunError) as caught:
                    self.start("video/probe", payload)
                self.assertEqual(caught.exception.status, status)
                self.assertIn(message, caught.exception.message)
        self.assertEqual(process_runs._runs, {})

    def test_cancelling_a_running_video_run_leaves_no_output(self):
        long_clip = make_long_clip(self.workspace / "Inputs" / "long.mp4", duration=8)
        before = sorted((self.workspace / "Videos").iterdir())
        started = self.start("video/trim", {"path": "Inputs/long.mp4", "params": {"start": 0, "end": 8}})
        deadline = time.monotonic() + 10
        while process_runs.get(started["run_id"])["status"] == "pending" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(process_runs.get(started["run_id"])["status"], "running")
        result = process_runs.cancel(started["run_id"])
        self.assertEqual(result, {"cancelled": True, "status": "running"})
        final = self.wait(started["run_id"])
        self.assertEqual(final["status"], "cancelled")
        self.assertIsNotNone(final["finished_at"])
        self.assertIsNone(final["output"])
        self.assertEqual(sorted((self.workspace / "Videos").iterdir()), before)
        self.assertTrue(long_clip.is_file())

    def test_cancelling_a_pending_run_and_a_finished_run(self):
        first = self.start("extension/sleeper", {})
        deadline = time.monotonic() + 10
        while process_runs.get(first["run_id"])["status"] == "pending" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(process_runs.get(first["run_id"])["status"], "running")
        queued = self.start("extension/sleeper", {})
        self.assertEqual(process_runs.get(queued["run_id"])["status"], "pending")
        self.assertEqual(process_runs.cancel(queued["run_id"]), {"cancelled": True, "status": "cancelled"})
        self.assertEqual(process_runs.cancel(first["run_id"])["cancelled"], True)
        self.assertEqual(self.wait(first["run_id"])["status"], "cancelled")
        self.assertEqual(self.wait(queued["run_id"])["status"], "cancelled")

        done = self.start("video/probe", {"path": self.relative})
        self.wait(done["run_id"])
        self.assertEqual(process_runs.cancel(done["run_id"]), {"cancelled": False, "status": "done"})
        failed = self.start("extension/boom", {})
        self.wait(failed["run_id"])
        self.assertEqual(process_runs.cancel(failed["run_id"]), {"cancelled": False, "status": "error"})

    def test_the_same_request_key_returns_the_run_it_started(self):
        payload = {"path": self.relative, "params": {"start": 0.5, "end": 1.5}}
        first = self.start("video/trim", payload, "trim-attempt-1")
        self.assertIs(first["reused"], False)
        self.assertEqual(first["request_key"], "trim-attempt-1")
        again = self.start("video/trim", payload, "  trim-attempt-1 ")
        self.assertIs(again["reused"], True)
        self.assertEqual(again["run_id"], first["run_id"])
        self.assertEqual(len(process_runs._runs), 1)
        done = self.wait(first["run_id"])
        self.assertEqual(done["status"], "done", done)
        # A retry after the run finished still answers with that run and its output.
        after = self.start("video/trim", payload, "trim-attempt-1")
        self.assertIs(after["reused"], True)
        self.assertEqual(after["status"], "done")
        self.assertEqual(after["output"], done["output"])
        self.assertEqual(len(list((self.workspace / "Videos").glob("clip-trim-*.mp4"))), 1)
        # Another key, or no key, is another run.
        other = self.start("video/trim", payload, "trim-attempt-2")
        unkeyed = self.start("video/probe", {"path": self.relative})
        self.assertEqual(len({first["run_id"], other["run_id"], unkeyed["run_id"]}), 3)
        self.assertIsNone(unkeyed["request_key"])
        self.assertIs(unkeyed["reused"], False)

    def test_a_request_key_cannot_be_reused_for_another_process_or_be_malformed(self):
        first = self.start("video/probe", {"path": self.relative}, "key-a")
        with self.assertRaises(process_runs.ProcessRunError) as caught:
            self.start("video/trim", {"path": self.relative}, "key-a")
        self.assertEqual(caught.exception.status, 409)
        self.assertIn(first["run_id"], caught.exception.message)
        for bad in ("", "   ", 7, "x" * 201):
            with self.subTest(bad=bad), self.assertRaises(process_runs.ProcessRunError) as caught:
                self.start("video/probe", {"path": self.relative}, bad)
            self.assertEqual(caught.exception.status, 400)
        # A request refused at start does not hold on to its key.
        with self.assertRaises(process_runs.ProcessRunError):
            self.start("video/probe", {"path": "Videos/missing.mp4"}, "key-b")
        self.assertNotIn("key-b", process_runs._request_keys)
        self.assertIs(self.start("video/probe", {"path": self.relative}, "key-b")["reused"], False)

    def test_identical_requests_arriving_together_start_one_run(self):
        results, errors = [], []

        def call():
            try:
                results.append(self.start("video/probe", {"path": self.relative}, "same"))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=call) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        self.assertEqual(len({result["run_id"] for result in results}), 1)
        self.assertEqual(sum(1 for result in results if not result["reused"]), 1)
        self.assertEqual(len(process_runs._runs), 1)

    def test_a_request_key_is_freed_when_its_run_is_purged(self):
        first = self.start("video/probe", {"path": self.relative}, "old")
        self.wait(first["run_id"])
        process_runs._runs[first["run_id"]].finished_at = time.time() - process_runs.RUN_TTL_SECONDS - 1
        fresh = self.start("video/probe", {"path": self.relative}, "old")
        self.assertIs(fresh["reused"], False)
        self.assertNotEqual(fresh["run_id"], first["run_id"])
        self.assertEqual(process_runs._request_keys, {"old": fresh["run_id"]})

    def test_unknown_runs_are_not_found(self):
        self.assertIsNone(process_runs.get("nope"))
        self.assertIsNone(process_runs.cancel("nope"))
        self.assertEqual(process_runs.list_recent(), [])

    def test_list_recent_is_newest_first_and_limited(self):
        ids = []
        for process, payload in (("video/probe", {"path": self.relative}), ("extension/quiet", {}),
                                 ("extension/boom", {})):
            ids.append(self.start(process, payload)["run_id"])
            self.wait(ids[-1])
        recent = process_runs.list_recent()
        self.assertEqual([run["run_id"] for run in recent], list(reversed(ids)))
        self.assertEqual([run["status"] for run in recent], ["error", "done", "done"])
        self.assertEqual(len(process_runs.list_recent(limit=2)), 2)
        self.assertEqual(process_runs.list_recent(limit=2)[0]["run_id"], ids[-1])
        with patch.object(process_runs, "TERMINAL", ("done", "error", "cancelled")):
            self.assertEqual(sorted(recent[0]), sorted(process_runs.get(ids[0])))


class DownloadConsentTests(ExtensionFixture):
    """A headless request never starts a download the caller did not allow."""

    drain = ProcessRunTests.drain
    start = ProcessRunTests.start

    def setUp(self):
        super().setUp()
        self.addCleanup(self.drain)
        (self.workspace / "Images").mkdir()
        (self.workspace / "Images" / "a.png").write_bytes(process_runs.PLACEHOLDER_PNG)

    def refused(self, process, payload):
        with self.assertRaises(process_runs.ProcessRunError) as ctx:
            self.start(process, payload, "consent")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "needs_download"))
        self.assertIn("install set to true", ctx.exception.hint)
        self.assertEqual(process_runs._runs, {})
        self.assertEqual(process_runs._request_keys, {})
        return ctx.exception.message

    def test_an_image_op_that_needs_a_download_is_refused_before_it_is_queued(self):
        from types import SimpleNamespace
        from routers import image

        class Requirement:
            id, label = "test-model", "BiRefNet-lite model"
            def is_ready(self): return False
            def download_bytes(self): return 200_000_000
            def install(self, progress): raise AssertionError("must not install")

        op = SimpleNamespace(requirements=(Requirement(),))
        with patch.object(image, "_get_op", lambda _op_id: op):
            message = self.refused("image/remove_background", {"path": "Images/a.png"})
        self.assertIn("BiRefNet-lite model, about 200 MB", message)

    def model(self, downloaded):
        from concurrent.futures import Future
        from routers import generation
        from services.generator_registry import generator_registry
        submitted = []

        def submit(*args, **kwargs):
            submitted.append(args)
            return Future()   # never finishes: only the hand-over is under test

        for patcher in (
            patch.object(generator_registry, "get_generator", return_value=object()),
            patch.object(generator_registry, "get_manifest", return_value={"input": "image", "output": "mesh"}),
            patch.object(generator_registry, "model_status", return_value={
                "id": "fake/shape", "name": "Fake Shape", "downloaded": downloaded, "loaded": False}),
            patch.object(generation._pinned_generation_executor, "submit", submit),
            patch.object(generation, "record_job_filed", lambda *args, **kwargs: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(generation._jobs.clear)
        self.addCleanup(generation._cancel_events.clear)
        return submitted

    def test_a_model_that_is_not_downloaded_is_refused_unless_allowed(self):
        submitted = self.model(downloaded=False)
        message = self.refused("model/fake/shape", {"path": "Images/a.png"})
        self.assertIn("Fake Shape", message)
        self.assertEqual(submitted, [])
        self.refused("model/fake/shape", {"path": "Images/a.png", "install": "true"})
        allowed = self.start("model/fake/shape", {"path": "Images/a.png", "install": True})
        self.assertEqual((allowed["status"], allowed["reused"]), ("pending", False))
        self.assertEqual(len(submitted), 1)

    def test_a_downloaded_model_needs_no_permission(self):
        submitted = self.model(downloaded=True)
        started = self.start("model/fake/shape", {"path": "Images/a.png"})
        self.assertEqual(started["status"], "pending")
        self.assertEqual(started["details"]["output_type"], "mesh")
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0][-1], "fake/shape")


class KeptRunTests(ExtensionFixture):
    """Runs are written to the workspace and read back after a restart."""

    drain = ProcessRunTests.drain
    start = ProcessRunTests.start
    wait = ProcessRunTests.wait

    def setUp(self):
        super().setUp()
        use_software_encoder(self)
        self.clip = make_clip(self.workspace / "Videos" / "clip.mp4")
        self.relative = "Videos/clip.mp4"
        self.file = self.workspace / PROCESS_RUNS_FILENAME
        process_run_store.start(lambda: self.file)
        self.addCleanup(process_run_store.stop)
        self.addCleanup(self.drain)

    def restart(self, graceful=True):
        """Forget everything in memory, as a new backend process would."""
        self.drain()
        if graceful:
            process_run_store.stop()
        process_run_store.start(lambda: self.file)

    def test_a_finished_run_is_read_back_after_a_restart(self):
        started = self.start("video/trim", {"path": self.relative, "params": {"start": 0, "end": 1}}, "trim-1")
        final = self.wait(started["run_id"])
        self.assertEqual(final["outputs"], [{"name": "result", **final["output"]}])
        self.restart()
        self.assertEqual(process_runs._runs, {})
        self.assertEqual(process_runs.get(started["run_id"]), final)
        self.assertEqual([run["run_id"] for run in process_runs.list_recent()], [started["run_id"]])
        self.assertEqual(process_runs.cancel(started["run_id"]), {"cancelled": False, "status": "done"})

    def test_a_request_key_is_recognised_after_a_restart(self):
        first = self.start("video/probe", {"path": self.relative}, "probe-1")
        final = self.wait(first["run_id"])
        self.restart()
        again = self.start("video/probe", {"path": self.relative}, "probe-1")
        self.assertIs(again["reused"], True)
        self.assertEqual({key: again[key] for key in final}, final)
        self.assertEqual(process_runs._runs, {})   # nothing was started
        with self.assertRaises(process_runs.ProcessRunError) as ctx:
            self.start("video/trim", {"path": self.relative}, "probe-1")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "request_key_conflict"))
        fresh = self.start("video/probe", {"path": self.relative}, "probe-2")
        self.assertIs(fresh["reused"], False)
        self.wait(fresh["run_id"])

    def test_a_key_outlives_the_in_memory_purge(self):
        first = self.start("video/probe", {"path": self.relative}, "old")
        self.wait(first["run_id"])
        process_runs._runs[first["run_id"]].finished_at = time.time() - process_runs.RUN_TTL_SECONDS - 1
        again = self.start("video/probe", {"path": self.relative}, "old")
        self.assertIs(again["reused"], True)
        self.assertEqual(again["run_id"], first["run_id"])
        self.assertEqual(process_runs._runs, {})

    def test_a_run_cut_off_by_a_crash_reads_as_interrupted(self):
        started = self.start("extension/sleeper", {}, "sleep-1")
        deadline = time.monotonic() + 20
        while process_runs.get(started["run_id"])["status"] != "running" and time.monotonic() < deadline:
            time.sleep(0.02)
        while process_run_store.get(started["run_id"])["status"] != "running" and time.monotonic() < deadline:
            time.sleep(0.02)
        on_disk = json.loads(self.file.read_text(encoding="utf-8"))["runs"]
        self.assertEqual([(run["run_id"], run["status"]) for run in on_disk], [(started["run_id"], "running")])
        # The crash: the file keeps saying "running"; a new process then opens it.
        crashed = self.file.read_text(encoding="utf-8")
        self.drain()
        self.file.write_text(crashed, encoding="utf-8")
        process_run_store._path_provider = None   # the old process is gone without stop()
        process_run_store.start(lambda: self.file)
        lost = process_runs.get(started["run_id"])
        self.assertEqual(lost["status"], "interrupted")
        self.assertEqual(lost["error_detail"]["code"], "interrupted")
        self.assertIn("new request_key", lost["error_detail"]["hint"])
        self.assertIsNone(lost["finished_at"])
        self.assertIn("interrupted", process_runs.TERMINAL)
        # The same key answers with the interrupted run: the caller decides to start over.
        again = self.start("extension/sleeper", {}, "sleep-1")
        self.assertEqual((again["reused"], again["status"]), (True, "interrupted"))
        self.assertEqual(process_runs.cancel(started["run_id"]), {"cancelled": False, "status": "interrupted"})
        self.assertEqual([run["status"] for run in process_runs.list_recent(status="interrupted")], ["interrupted"])
        self.assertEqual(process_runs.list_recent(status="done"), [])

    def test_a_graceful_stop_interrupts_what_was_running(self):
        started = self.start("extension/sleeper", {})
        deadline = time.monotonic() + 20
        while process_runs.get(started["run_id"])["status"] != "running" and time.monotonic() < deadline:
            time.sleep(0.02)
        while process_run_store.get(started["run_id"])["status"] != "running" and time.monotonic() < deadline:
            time.sleep(0.02)
        process_run_store.stop()
        process_run_store.start(lambda: self.file)
        self.assertEqual(process_run_store.get(started["run_id"])["status"], "interrupted")

    def test_live_and_kept_runs_are_listed_together_newest_first(self):
        old = self.start("video/probe", {"path": self.relative})
        self.wait(old["run_id"])
        self.restart()
        new = self.start("extension/quiet", {})
        self.wait(new["run_id"])
        self.assertEqual([run["run_id"] for run in process_runs.list_recent()], [new["run_id"], old["run_id"]])
        self.assertEqual(len(process_runs.list_recent(limit=1)), 1)

    def test_a_refused_request_is_not_kept(self):
        with self.assertRaises(process_runs.ProcessRunError) as ctx:
            self.start("video/probe", {"path": "Videos/missing.mp4"}, "bad")
        self.assertEqual(ctx.exception.code, "not_found")
        self.assertEqual(ctx.exception.detail()["message"], ctx.exception.message)
        self.assertEqual(process_run_store.list(), [])
        self.assertIsNone(process_run_store.find_by_request_key("bad"))

    def test_failures_carry_a_code(self):
        with patch.object(ffmpeg, "find_tool", side_effect=ffmpeg.FfmpegUnavailableError("ffmpeg was not found")):
            started = self.start("video/trim", {"path": self.relative, "params": {"start": 0, "end": 1}})
            final = self.wait(started["run_id"])
        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error_detail"]["code"], "ffmpeg_missing")
        self.assertIn("MODLY_FFMPEG", final["error_detail"]["hint"])
        self.assertEqual(process_run_store.get(started["run_id"])["error_detail"], final["error_detail"])
        cases = [
            (process_runs.ProcessRunError(409, "needs it", code="needs_download", hint="ask"), "needs_download", "ask"),
            (process_runs.ProcessRunError(400, "bad"), "invalid_input", None),
            (process_runs.ProcessRunError(500, "odd"), "failed", None),
            (process_runs.WorkspacePathError(400, "wrong_type", "not a video"), "wrong_type", None),
            (process_runs.HTTPException(404, "gone"), "not_found", None),
            (process_runs.HTTPException(400, {"code": "too_large", "message": "big"}), "too_large", None),
            (ffmpeg.FfmpegError("exit 1"), "ffmpeg_failed", None),
            (RuntimeError("boom"), "failed", None),
        ]
        for exc, code, hint in cases:
            with self.subTest(code=code):
                detail = process_runs._error_detail(exc)
                self.assertEqual((detail["code"], detail["hint"]), (code, hint))
                self.assertTrue(detail["message"])


if __name__ == "__main__":
    unittest.main()
