import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover - depends on httpx being installed
    TestClient = None

import routers.catalog as catalog
import services.generator_registry as registry
from services import process_runs
from services.generator_registry import generator_registry
from tests.video_test_utils import make_clip, requires_ffmpeg, use_software_encoder

REPO_ROOT = Path(__file__).resolve().parents[2]
VIDEO_TOOLS = REPO_ROOT / "extensions" / "video-tools"

needs_test_client = unittest.skipUnless(TestClient is not None, "fastapi.testclient needs httpx")

FAKE_MODEL_STATUS = {
    "id": "fake/video", "name": "Fake Video Model", "description": "Turns a video into a better video.",
    "version": "1.0.0", "vram_gb": 8, "hf_repo": "", "tags": [], "downloaded": True, "loaded": False, "active": False,
}
FAKE_MODEL_MANIFEST = {"input": "video", "output": "video", "params_schema": [{"id": "strength", "type": "float"}]}
VIDEO_OP_IDS = {"probe", "thumbnail", "extract_frames", "frames_to_video", "trim", "resize", "fps_convert",
               "concat", "add_audio", "extract_audio", "to_gif", "to_webm"}
HOW_TO_KEYS = {"run_now", "run_in_background", "check_the_machine", "find_files", "read_a_file",
               "bring_a_file_in", "paths"}
CATALOG_KEYS = {"data_types", "extensions", "ops", "ffmpeg", "how_to", "input_conventions"}


def build_extensions(root: Path) -> Path:
    ext = root / "ext"
    ext.mkdir()
    shutil.copytree(VIDEO_TOOLS, ext / "video-tools")
    python = ext / "echo-fake"
    python.mkdir()
    (python / "manifest.json").write_text(json.dumps({
        "id": "echo-fake", "name": "Echo Fake", "type": "process", "entry": "processor.py",
        "nodes": [{"id": "upper", "name": "Upper", "input": "text", "output": "text", "params_schema": []}],
    }), encoding="utf-8")
    (python / "processor.py").write_text(
        "import json, sys\nm = json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'type': 'done', 'result': {'text': 'ok'}}), flush=True)\n", encoding="utf-8")
    sleeper = ext / "sleeper"
    sleeper.mkdir()
    (sleeper / "manifest.json").write_text(json.dumps({
        "id": "sleeper", "name": "Sleeper", "type": "process", "entry": "processor.py",
    }), encoding="utf-8")
    (sleeper / "processor.py").write_text(
        "import json, sys, time\nsys.stdin.readline()\n"
        "print(json.dumps({'type': 'progress', 'percent': 5, 'label': 'Sleeping'}), flush=True)\n"
        "time.sleep(30)\n", encoding="utf-8")
    javascript = ext / "js-fake"
    javascript.mkdir()
    (javascript / "manifest.json").write_text(json.dumps({
        "id": "js-fake", "name": "JS Fake", "type": "process", "entry": "processor.js",
    }), encoding="utf-8")
    (javascript / "processor.js").write_text("// electron only\n", encoding="utf-8")
    return ext


@needs_test_client
@requires_ffmpeg
class CatalogRouterTests(unittest.TestCase):
    def setUp(self):
        use_software_encoder(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        outside = make_clip(self.root / "downloads" / "clip.mp4")
        self.relative = "Videos/clip.mp4"
        self.clip = self.workspace / self.relative
        self.clip.parent.mkdir(parents=True)
        shutil.copyfile(outside, self.clip)
        self.outside = outside
        frames = self.workspace / "frames-1"
        frames.mkdir()
        (frames / "frames.json").write_text("{}", encoding="utf-8")
        (frames / "frame_000001.png").write_bytes(b"png")
        (self.workspace / "notes.txt").write_text("hello", encoding="utf-8")
        extensions = build_extensions(self.root)
        patchers = [
            patch.object(registry, "WORKSPACE_DIR", self.workspace),
            patch.object(registry, "EXTENSIONS_DIR", extensions),
            patch.object(generator_registry, "all_status", return_value=[dict(FAKE_MODEL_STATUS)]),
            patch.object(generator_registry, "get_manifest", return_value=dict(FAKE_MODEL_MANIFEST)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.drain_runs)
        app = FastAPI()
        app.include_router(catalog.router)
        self.client = TestClient(app)

    def drain_runs(self):
        for run in list(process_runs._runs.values()):
            process_runs.cancel(run.run_id)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not all(
                run.status in process_runs.TERMINAL for run in process_runs._runs.values()):
            time.sleep(0.05)
        process_runs._runs.clear()

    def get_json(self, path, status=200):
        response = self.client.get(path)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def entry(self, items, **match):
        found = [item for item in items if all(item.get(key) == value for key, value in match.items())]
        self.assertEqual(len(found), 1, f"expected exactly one entry matching {match}")
        return found[0]

    def test_catalog_has_every_section(self):
        body = self.get_json("/catalog")
        self.assertEqual(set(body), CATALOG_KEYS)
        self.assertEqual(body["ffmpeg"], {"available": True, "encoder": {"name": "libx264", "hardware": False}})
        self.assertEqual(set(body["how_to"]), HOW_TO_KEYS)
        for text in body["how_to"].values():
            self.assertIsInstance(text, str)
            self.assertTrue(text)
        self.assertIn("/process-runs", body["how_to"]["run_in_background"])
        self.assertEqual([data_type["type"] for data_type in body["data_types"]],
                         ["image", "video", "audio", "mesh", "text", "scene", "frames"])

    def test_every_op_names_its_family_process_and_route(self):
        ops = self.get_json("/catalog/ops")["ops"]
        self.assertEqual({op["family"] for op in ops}, {"video", "image", "mesh"})
        self.assertGreater(len(ops), len(VIDEO_OP_IDS))
        for op in ops:
            with self.subTest(op=op["process"]):
                # One shape for every family, so an agent never has to special-case one.
                for key in ("id", "label", "params_schema", "description", "input", "output", "family", "process",
                            "route", "category", "next", "destructive"):
                    self.assertIn(key, op)
                self.assertIsInstance(op["next"], list)
                self.assertIsInstance(op["destructive"], bool)
                self.assertEqual(op["process"], f"{op['family']}/{op['id']}")
                self.assertTrue(op["route"].startswith("POST /"))
                self.assertIn(f"/{op['id']}", op["route"])
                self.assertIn(op["input"], ("image", "video", "audio", "mesh", "frames", "scene", "none"))
        video = [op for op in ops if op["family"] == "video"]
        self.assertEqual({op["id"] for op in video}, VIDEO_OP_IDS)
        self.assertEqual({op["route"] for op in video}, {f"POST /video/op/{op_id}" for op_id in VIDEO_OP_IDS})
        for op in video:
            for key in ("category", "next", "destructive"):
                self.assertIn(key, op)
            self.assertIs(op["destructive"], False)
        self.assertEqual(self.entry(ops, family="video", id="trim")["input"], "video")
        self.assertEqual(self.entry(ops, family="video", id="probe")["output"], "none")
        for op in (item for item in ops if item["family"] == "image"):
            self.assertIsInstance(op["ready"], bool)

    def test_models_and_process_extensions_are_listed_with_how_to_run_them(self):
        extensions = self.get_json("/catalog/extensions")["extensions"]
        model = self.entry(extensions, id="fake/video")
        self.assertEqual(model["kind"], "model")
        self.assertTrue(model["headless"])
        self.assertEqual((model["input"], model["output"]), ("video", "video"))
        self.assertEqual(model["params_schema"], [{"id": "strength", "type": "float"}])
        self.assertEqual((model["downloaded"], model["loaded"], model["vram_gb"]), (True, False, 8))
        self.assertEqual(model["name"], "Fake Video Model")
        self.assertEqual(model["run"]["process"], "model/fake/video")
        self.assertIn("POST /process-runs", model["run"]["how"])

        stabilize = self.entry(extensions, id="video-tools/stabilize")
        self.assertEqual((stabilize["kind"], stabilize["runtime"], stabilize["headless"]), ("process", "python", True))
        self.assertEqual(stabilize["run"]["process"], "extension/video-tools/stabilize")
        self.assertEqual(stabilize["input"], "video")
        javascript = self.entry(extensions, id="js-fake")
        self.assertIsNone(javascript["run"])
        self.assertIn("runs inside the Modly app only", javascript["note"])
        self.assertEqual(self.entry(extensions, id="echo-fake/upper")["input"], "text")
        self.assertEqual({item["kind"] for item in extensions}, {"model", "process"})

    def test_data_types_say_what_produces_and_accepts_them(self):
        data_types = {item["type"]: item for item in self.get_json("/catalog/data-types")["data_types"]}
        self.assertEqual(sorted(data_types), ["audio", "frames", "image", "mesh", "scene", "text", "video"])
        video = data_types["video"]
        self.assertIn("video/trim", video["produced_by"])
        self.assertIn("video/trim", video["accepted_by"])
        self.assertIn("extension:video-tools/stabilize", video["produced_by"])
        self.assertIn("extension:video-tools/stabilize", video["accepted_by"])
        self.assertIn("extension:fake/video", video["produced_by"])
        self.assertIn("mp4", video["files"])
        self.assertIn("video/extract_frames", data_types["frames"]["produced_by"])
        self.assertEqual(data_types["frames"]["accepted_by"], ["video/frames_to_video"])
        self.assertIn("video/thumbnail", data_types["image"]["produced_by"])
        self.assertIn("video/to_gif", data_types["image"]["produced_by"])
        self.assertIn("video/extract_audio", data_types["audio"]["produced_by"])
        self.assertIn("extension:echo-fake/upper", data_types["text"]["accepted_by"])
        self.assertEqual(data_types["scene"]["produced_by"], [])
        for item in data_types.values():
            self.assertTrue(item["files"])
            self.assertIsInstance(item["produced_by"], list)
            self.assertIsInstance(item["accepted_by"], list)

    def test_automation_capabilities_is_the_same_catalog(self):
        self.assertEqual(self.get_json("/automation/capabilities"), self.get_json("/catalog"))

    def test_ops_can_be_filtered_by_family(self):
        video = self.get_json("/catalog/ops?family=video")["ops"]
        self.assertEqual({op["id"] for op in video}, VIDEO_OP_IDS)
        self.assertTrue(all(op["family"] == "video" for op in video))
        images = self.get_json("/catalog/ops?family=image")["ops"]
        self.assertTrue(images and all(op["family"] == "image" for op in images))
        meshes = self.get_json("/catalog/ops?family=mesh")["ops"]
        self.assertTrue(meshes and all(op["family"] == "mesh" for op in meshes))
        self.assertEqual(self.get_json("/catalog/ops")["ops"], self.get_json("/catalog")["ops"])
        unknown = self.client.get("/catalog/ops?family=bogus")
        self.assertEqual(unknown.status_code, 400)
        self.assertIn("video, image, mesh", unknown.json()["detail"])

    def test_assets_are_listed_by_type(self):
        assets = self.get_json("/catalog/assets")
        self.assertEqual({asset["relative_path"] for asset in assets["assets"]},
                         {self.relative, "frames-1", "notes.txt"})
        self.assertFalse(assets["truncated"])
        self.assertEqual(assets["workspace"], str(self.workspace.resolve()))
        video = self.get_json("/catalog/assets?type=video")
        self.assertEqual([asset["relative_path"] for asset in video["assets"]], [self.relative])
        self.assertEqual(video["assets"][0]["type"], "video")
        self.assertEqual(video["assets"][0]["url"], f"/workspace/{self.relative}")
        frames = self.get_json("/catalog/assets?type=frames")
        self.assertEqual([asset["relative_path"] for asset in frames["assets"]], ["frames-1"])
        self.assertEqual(self.get_json("/catalog/assets?type=audio")["assets"], [])
        inside = self.get_json("/catalog/assets?folder=Videos")
        self.assertEqual([asset["relative_path"] for asset in inside["assets"]], [self.relative])
        limited = self.get_json("/catalog/assets?limit=1")
        self.assertEqual((len(limited["assets"]), limited["total"], limited["truncated"]), (1, 3, True))
        self.assertEqual(self.get_json("/catalog/assets?since=%s" % (time.time() + 1000))["assets"], [])

    def test_assets_reject_unknown_types_and_bad_folders(self):
        response = self.client.get("/catalog/assets?type=bogus")
        self.assertEqual(response.status_code, 400)
        self.assertIn("bogus", response.json()["detail"])
        for query, status, code in (("type=image&folder=../outside", 403, "outside_workspace"),
                                    ("folder=nope", 404, "not_found"), ("folder=notes.txt", 400, "not_a_folder"),
                                    ("limit=0", 422, None)):
            with self.subTest(query=query):
                response = self.client.get(f"/catalog/assets?{query}")
                self.assertEqual(response.status_code, status, response.text)
                if code:
                    self.assertEqual(response.json()["detail"]["code"], code)

    def test_import_copies_a_file_into_the_workspace(self):
        before = self.outside.read_bytes()
        response = self.client.post("/catalog/import", json={"path": str(self.outside)})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["imported"])
        self.assertEqual(body["relative_path"], "Inputs/clip.mp4")
        self.assertTrue((self.workspace / "Inputs" / "clip.mp4").is_file())
        self.assertEqual(self.outside.read_bytes(), before)
        again = self.client.post("/catalog/import", json={"path": body["path"]}).json()
        self.assertFalse(again["imported"])
        listed = self.get_json("/catalog/assets?type=video")
        self.assertEqual(sorted(asset["relative_path"] for asset in listed["assets"]), ["Inputs/clip.mp4", self.relative])

    def test_import_rejects_what_it_cannot_do(self):
        for payload, status, code in (({"path": "relative/clip.mp4"}, 400, "not_absolute"),
                                      ({"path": str(self.root / "missing.mp4")}, 404, "not_found"),
                                      ({"path": str(self.outside), "folder": "../x"}, 400, "bad_folder"),
                                      ({"path": ""}, 400, "missing_path")):
            with self.subTest(payload=payload):
                response = self.client.post("/catalog/import", json=payload)
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.json()["detail"]["code"], code)
        self.assertEqual(self.client.post("/catalog/import", json={}).status_code, 422)
        self.assertEqual(self.client.post("/catalog/import", json={"path": str(self.outside)}).status_code, 200)

    def test_process_runs_round_trip_for_a_video_op(self):
        response = self.client.post("/process-runs", json={"process": "video/probe", "input": {"path": self.relative}})
        self.assertEqual(response.status_code, 200, response.text)
        started = response.json()
        self.assertEqual(started["process"], "video/probe")
        self.assertIn(started["status"], ("pending", "running", "done"))
        run_id = started["run_id"]
        self.assertIn("run_id", started)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = self.get_json(f"/process-runs/{run_id}")
            if state["status"] in process_runs.TERMINAL:
                break
            time.sleep(0.02)
        self.assertEqual(state["status"], "done", state)
        self.assertEqual(state["details"]["width"], 320)
        self.assertIsNone(state["output"])
        self.assertEqual(self.get_json(f"/process-runs/{run_id}"), state)
        listed = self.get_json("/process-runs")
        self.assertEqual([run["run_id"] for run in listed["runs"]], [run_id])
        cancelled = self.client.post(f"/process-runs/{run_id}/cancel")
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json(), {"cancelled": False, "status": "done"})

    def test_process_run_with_an_output_file(self):
        response = self.client.post("/process-runs", json={
            "process": "video/trim", "input": {"path": self.relative, "params": {"start": 0.5, "end": 1.5}}})
        run_id = response.json()["run_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and self.get_json(f"/process-runs/{run_id}")["status"] not in process_runs.TERMINAL:
            time.sleep(0.02)
        final = self.get_json(f"/process-runs/{run_id}")
        self.assertEqual(final["status"], "done", final)
        self.assertEqual(final["output"]["type"], "video")
        self.assertTrue(Path(final["output"]["path"]).is_file())
        self.assertTrue(final["output"]["url"].startswith("/workspace/Videos/"))

    def test_a_retried_process_run_request_returns_the_same_run(self):
        body = {"process": "video/probe", "input": {"path": self.relative}, "request_key": "probe-1"}
        first = self.client.post("/process-runs", json=body)
        self.assertEqual(first.status_code, 200, first.text)
        again = self.client.post("/process-runs", json=body)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["run_id"], first.json()["run_id"])
        self.assertIs(first.json()["reused"], False)
        self.assertIs(again.json()["reused"], True)
        self.assertEqual(self.get_json(f"/process-runs/{first.json()['run_id']}")["request_key"], "probe-1")
        clash = self.client.post("/process-runs", json={**body, "process": "video/thumbnail"})
        self.assertEqual(clash.status_code, 409)
        self.assertIn("probe-1", clash.json()["detail"])
        self.assertEqual(self.client.post("/process-runs", json={**body, "request_key": ""}).status_code, 400)

    def test_the_catalog_says_how_run_inputs_are_read(self):
        conventions = self.get_json("/catalog")["input_conventions"]
        self.assertEqual(conventions, self.get_json("/automation/capabilities")["input_conventions"])
        for key in ("path", "params", "by_process", "request_key", "statuses", "errors", "kept", "waiting"):
            self.assertIsInstance(conventions[key], (str, dict))
        self.assertIn("interrupted", conventions["statuses"])
        for code in ("needs_download", "request_key_conflict", "ffmpeg_missing", "not_found"):
            self.assertIn(code, conventions["errors"])
        self.assertEqual(set(conventions["by_process"]),
                         {"video/<op>", "image/<op>", "mesh/<op>", "extension/<id>[/<node>]", "model/<model id>"})
        # The names a caller must not guess are spelled out.
        text = json.dumps(conventions)
        for name in ("mesh_path", "extra_image_paths", "scene_manifest_path", "video_path", "install", "texts", "collection"):
            self.assertIn(name, text)

    def test_process_run_errors_and_unknown_runs(self):
        for process, status in (("video/nope", 404), ("nope", 400), ("bogus/trim", 404), ("video/", 404)):
            with self.subTest(process=process):
                response = self.client.post("/process-runs", json={"process": process, "input": {"path": self.relative}})
                self.assertEqual(response.status_code, status, response.text)
                self.assertIsInstance(response.json()["detail"], str)
                # The same refusal for a program: a code to branch on beside the message.
                error = response.json()["error"]
                self.assertEqual(set(error), {"code", "message", "hint"})
                self.assertEqual(error["message"], response.json()["detail"])
                self.assertEqual(error["code"], "not_found" if status == 404 else "invalid_input")
        missing_path = self.client.post("/process-runs", json={"process": "video/probe"})
        self.assertEqual(missing_path.status_code, 400)
        self.assertIn("input.path is required", missing_path.json()["detail"])
        missing_file = self.client.post("/process-runs", json={"process": "video/probe", "input": {"path": "Videos/no.mp4"}})
        self.assertEqual((missing_file.status_code, missing_file.json()["error"]["code"]), (404, "not_found"))
        self.client.post("/process-runs", json={"process": "video/probe", "input": {"path": self.relative}, "request_key": "k"})
        clash = self.client.post("/process-runs", json={"process": "video/trim", "input": {"path": self.relative}, "request_key": "k"})
        self.assertEqual((clash.status_code, clash.json()["error"]["code"]), (409, "request_key_conflict"))
        self.assertTrue(clash.json()["error"]["hint"])
        self.drain_runs()
        self.assertEqual(self.client.post("/process-runs", json={"input": {}}).status_code, 422)
        self.assertEqual(self.client.post("/process-runs", json={"process": "video/probe", "input": []}).status_code, 422)
        self.assertEqual(self.get_json("/process-runs/unknown", 404)["detail"], "Process run unknown not found")
        self.assertEqual(self.client.post("/process-runs/unknown/cancel").status_code, 404)
        self.assertEqual(self.get_json("/process-runs")["runs"], [])
        response = self.client.post("/process-runs", json={"process": "extension/js-fake", "input": {}})
        run_id = response.json()["run_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and self.get_json(f"/process-runs/{run_id}")["status"] not in process_runs.TERMINAL:
            time.sleep(0.02)
        failed = self.get_json(f"/process-runs/{run_id}")
        self.assertEqual(failed["status"], "error")
        self.assertIn("Modly app only", failed["error"])
        cancelled = self.client.post(f"/process-runs/{run_id}/cancel").json()
        self.assertEqual(cancelled, {"cancelled": False, "status": "error"})

    def test_runs_can_be_listed_by_status(self):
        started = self.client.post("/process-runs", json={"process": "video/probe", "input": {"path": self.relative}}).json()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and self.get_json(f"/process-runs/{started['run_id']}")["status"] != "done":
            time.sleep(0.02)
        self.assertEqual([run["run_id"] for run in self.get_json("/process-runs?status=done")["runs"]], [started["run_id"]])
        self.assertEqual(self.get_json("/process-runs?status=error")["runs"], [])
        self.assertIn("Unknown status", self.get_json("/process-runs?status=failed", 400)["detail"])

    def test_system_status_reports_gpu_memory_runs_and_loaded_models(self):
        gpu = {"gpus": [{"index": 1, "vendor": "amd", "name": "AMD Radeon (744c)", "total_bytes": 16, "used_bytes": 6,
                         "available_bytes": 10, "total_gb": 16.0, "available_gb": 10.0}]}
        gpu["primary"] = gpu["gpus"][0]
        loaded = [dict(FAKE_MODEL_STATUS, loaded=True), dict(FAKE_MODEL_STATUS, id="other/model", loaded=False)]
        with patch.object(catalog.gpu_memory, "sample", return_value=gpu), \
                patch.object(generator_registry, "all_status", return_value=loaded):
            body = self.get_json("/system/status")
        self.assertEqual(set(body), {"gpu", "runs", "loaded_models", "ffmpeg"})
        self.assertEqual(body["gpu"], gpu)
        self.assertEqual(body["runs"], {"pending": 0, "running": []})
        self.assertEqual(body["loaded_models"], [FAKE_MODEL_STATUS["id"]])
        self.assertEqual(body["ffmpeg"]["encoder"]["name"], "libx264")

    def test_system_status_lists_a_run_in_progress(self):
        started = self.client.post("/process-runs", json={"process": "extension/sleeper", "input": {}}).json()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.get_json(f"/process-runs/{started['run_id']}")["status"] != "running":
            time.sleep(0.02)
        running = self.get_json("/system/status")["runs"]["running"]
        self.assertEqual([(run["run_id"], run["process"]) for run in running], [(started["run_id"], "extension/sleeper")])

    def test_catalog_helpers_without_http(self):
        self.assertEqual(catalog.extensions_catalog()[0]["id"], "fake/video")
        status_without_manifest = {"id": "gone", "name": "Gone", "downloaded": False, "loaded": False}
        with patch.object(generator_registry, "all_status", return_value=[status_without_manifest]), \
                patch.object(generator_registry, "get_manifest", side_effect=KeyError("gone")):
            self.assertEqual(catalog._models(), [])
        with patch.object(generator_registry, "all_status", side_effect=KeyError("boom")):
            with self.assertRaises(KeyError):
                catalog._models()
        with patch("services.process_extensions.list_process_extensions", return_value=[]):
            self.assertEqual(catalog._processes(), [])
        self.assertEqual(catalog.ops_catalog()[0]["process"], "video/probe")
        with patch.object(catalog, "DATA_TYPES", ("video",)):
            self.assertEqual([item["type"] for item in catalog.data_types_catalog([], [])], ["video"])
            self.assertEqual(catalog.data_types_catalog([], [])[0]["accepted_by"], [])
        models_and_ops = catalog.data_types_catalog(
            [{"id": "m", "input": "video", "output": "text"}], [{"process": "video/trim", "input": "video", "output": "video"}])
        by_type = {item["type"]: item for item in models_and_ops}
        self.assertEqual(by_type["video"]["accepted_by"], ["extension:m", "video/trim"])
        self.assertEqual(by_type["text"]["produced_by"], ["extension:m"])
        self.assertEqual(by_type["image"], {"type": "image", "files": catalog._TYPE_NOTES["image"],
                                               "produced_by": [], "accepted_by": []})


if __name__ == "__main__":
    unittest.main()
