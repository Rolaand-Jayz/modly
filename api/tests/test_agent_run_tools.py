"""The chat agent's image, video, asset and run tools."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx

import routers.agent as agent
from services.image_ops import image_ops_registry
from services.video_ops import video_ops_registry


def _tool(name: str) -> dict:
    return next(t["function"] for t in agent.TOOLS if t["function"]["name"] == name)


class _Api:
    """A stand-in Modly API: records requests and answers process runs from a script."""

    def __init__(self, statuses: list[dict] | None = None, assets: list[dict] | None = None) -> None:
        self.statuses = list(statuses or [])
        self.assets = assets or []
        self.requests: list[tuple[str, str, object]] = []
        self._real = httpx.AsyncClient

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body if body is not None else dict(request.url.params)))
        path = request.url.path
        if request.method == "POST" and path == "/process-runs":
            return httpx.Response(200, json={"run_id": "run-1", "status": "pending", "progress": 0})
        if path == "/process-runs/missing":
            return httpx.Response(404, json={"detail": "not found"})
        if path.startswith("/process-runs/"):
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return httpx.Response(200, json={"run_id": "run-1", **status})
        if path == "/catalog/assets":
            return httpx.Response(200, json={"assets": self.assets})
        return httpx.Response(500, json={"detail": f"unexpected {path}"})

    def __call__(self, *args, **kwargs) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(self._handle)
        return self._real(*args, **kwargs)

    def run(self, name: str, arguments: dict, context: dict | None = None, timeout: float = 30.0):
        async def no_sleep(_seconds: float) -> None:
            return None
        with mock.patch.object(agent.httpx, "AsyncClient", self), mock.patch.object(agent.asyncio, "sleep", no_sleep):
            return asyncio.run(agent.execute_tool(name, arguments, context or {}, timeout=timeout))

    def started(self) -> dict:
        return next(body for method, path, body in self.requests if method == "POST" and path == "/process-runs")


class ToolSchemaTests(unittest.TestCase):
    def test_tool_names_are_unique(self) -> None:
        names = [t["function"]["name"] for t in agent.TOOLS]
        self.assertEqual(len(names), len(set(names)))

    def test_every_agent_exposed_op_has_a_prefixed_tool(self) -> None:
        names = {t["function"]["name"] for t in agent.TOOLS}
        for prefix, registry in (("video_", video_ops_registry), ("image_", image_ops_registry)):
            exposed = [op for op in registry if op.agent is not None]
            self.assertTrue(exposed, prefix)
            for op in exposed:
                self.assertIn(f"{prefix}{op.id}", names)

    def test_video_tool_takes_a_path_and_its_declared_params(self) -> None:
        params = _tool("video_add_audio")["parameters"]
        self.assertEqual(params["required"], ["path", "audio"])
        self.assertEqual(params["properties"]["mode"]["enum"], ["replace", "mix"])
        self.assertIn("video", params["properties"]["path"]["description"])

    def test_list_param_is_an_array_of_strings(self) -> None:
        clips = _tool("video_concat")["parameters"]["properties"]["clips"]
        self.assertEqual(clips["type"], "array")
        self.assertEqual(clips["items"], {"type": "string"})

    def test_numeric_select_is_sent_as_integers(self) -> None:
        size = _tool("image_auto_frame")["parameters"]["properties"]["size"]
        self.assertEqual(size["type"], "integer")
        self.assertEqual(size["enum"], [512, 768, 1024, 2048])

    def test_text_select_stays_a_string(self) -> None:
        prop = agent._agent_param({"type": "select", "options": [{"value": "a"}, {"value": "b"}]}, "Pick")
        self.assertEqual(prop["type"], "string")

    def test_only_image_tools_offer_the_install_switch(self) -> None:
        self.assertEqual(_tool("image_remove_background")["parameters"]["properties"]["install"]["type"], "boolean")
        self.assertNotIn("install", _tool("video_trim")["parameters"]["properties"])

    def test_system_prompt_lists_the_new_tools(self) -> None:
        for name in ("video_extract_frames", "image_crop", "list_assets", "run_extension", "get_run_status"):
            self.assertIn(f"**{name}(", agent.SYSTEM_PROMPT)

    def test_new_tools_run_on_the_server(self) -> None:
        offered = {t["function"]["name"] for t in agent.SERVER_TOOLS}
        self.assertTrue({"video_trim", "image_crop", "list_assets", "run_extension", "get_run_status"} <= offered)


class RunTextTests(unittest.TestCase):
    def test_done_run_names_the_new_file(self) -> None:
        run = {"run_id": "r", "status": "done", "output": {"relative_path": "Videos/a.mp4"}}
        self.assertEqual(agent._run_text(run, "Trim"), "Trim done. New file: Videos/a.mp4")

    def test_done_run_without_a_file_shows_its_details(self) -> None:
        text = agent._run_text({"run_id": "r", "status": "done", "details": {"width": 600}}, "Video Info")
        self.assertIn('"width": 600', text)

    def test_error_cancelled_and_running(self) -> None:
        self.assertEqual(agent._run_text({"status": "error", "error": "boom"}, "Trim"), "Trim failed: boom")
        self.assertEqual(agent._run_text({"status": "cancelled"}, "Trim"), "Trim was cancelled.")
        running = agent._run_text({"run_id": "r9", "status": "running", "progress": 40, "step": "Encoding"}, "Trim")
        self.assertIn("still running: 40% (Encoding)", running)
        self.assertIn("r9", running)
        self.assertIn("get_run_status", running)


class RunToolTests(unittest.TestCase):
    def test_video_tool_starts_a_process_run_with_only_its_declared_params(self) -> None:
        api = _Api([{"status": "running", "progress": 50}, {
            "status": "done", "output": {"relative_path": "Videos/a-trim.mp4"},
            "details": {"width": 600, "height": 320, "fps": 30.0, "duration": 1.0, "encoder": "libx264"},
        }])
        text, payload = api.run("video_trim", {"path": "Inputs/a.mp4", "start": 0, "end": 1, "made_up": 5, "quality": None})
        self.assertIsNone(payload)
        self.assertEqual(api.started(), {"process": "video/trim", "input": {"path": "Inputs/a.mp4", "params": {"start": 0, "end": 1}}})
        self.assertIn("Videos/a-trim.mp4", text)
        self.assertIn("600x320", text)

    def test_failed_run_reports_the_reason(self) -> None:
        api = _Api([{"status": "error", "error": "path not found: Inputs/nope.mp4"}])
        text, _ = api.run("video_resize", {"path": "Inputs/nope.mp4"})
        self.assertEqual(text, "Resize failed: path not found: Inputs/nope.mp4")

    def test_install_reaches_the_run_only_when_true(self) -> None:
        for given, expected in ((True, True), (False, False), (None, False)):
            with self.subTest(given=given):
                api = _Api([{"status": "done", "output": {"relative_path": "Images/a.png"}}])
                api.run("image_crop", {"path": "Images/a.png", "left": 10, "install": given})
                self.assertEqual(api.started()["input"].get("install", False), expected)

    def test_run_past_the_tool_timeout_is_reported_as_still_running(self) -> None:
        api = _Api([{"status": "running", "progress": 12, "step": "Encoding"}])
        # Only the agent module's clock jumps: the event loop keeps the real one.
        ticks = iter([0.0, 0.0, 100.0])
        clock = SimpleNamespace(monotonic=lambda: next(ticks, 100.0))
        with mock.patch.object(agent, "time", clock):
            text, _ = api.run("video_to_webm", {"path": "Inputs/a.mp4"}, timeout=30.0)
        polls = [path for method, path, _ in api.requests if method == "GET"]
        self.assertEqual(polls, ["/process-runs/run-1"])
        self.assertIn("still running: 12% (Encoding)", text)
        self.assertIn("run-1", text)

    def test_run_extension_passes_path_text_and_params(self) -> None:
        api = _Api([{"status": "done", "output": {"relative_path": "Videos/a-stabilized.mp4"}}])
        text, _ = api.run("run_extension", {
            "extension_id": "video-tools/stabilize", "path": "Inputs/a.mp4", "text": "hi", "params": {"smoothing": 20},
        })
        self.assertEqual(api.started(), {
            "process": "extension/video-tools/stabilize",
            "input": {"params": {"smoothing": 20}, "path": "Inputs/a.mp4", "text": "hi"},
        })
        self.assertEqual(text, "video-tools/stabilize done. New file: Videos/a-stabilized.mp4")

    def test_run_extension_needs_an_id(self) -> None:
        api = _Api()
        text, _ = api.run("run_extension", {"path": "Inputs/a.mp4"})
        self.assertIn("needs an extension_id", text)
        self.assertEqual(api.requests, [])

    def test_get_run_status_for_a_known_and_a_forgotten_run(self) -> None:
        api = _Api([{"status": "done", "process": "video/trim", "output": {"relative_path": "Videos/a.mp4"}}])
        text, _ = api.run("get_run_status", {"run_id": "run-1"})
        self.assertEqual(text, "video/trim done. New file: Videos/a.mp4")
        text, _ = api.run("get_run_status", {"run_id": "missing"})
        self.assertIn("No run with that id", text)


class ListAssetsToolTests(unittest.TestCase):
    def test_lists_paths_types_and_sizes(self) -> None:
        api = _Api(assets=[
            {"relative_path": "Videos/a.mp4", "type": "video", "size_bytes": 1_600_000},
            {"relative_path": "Videos/a-frames", "type": "frames"},
            {"relative_path": "Images/a.png", "type": "image", "size_bytes": 512},
        ])
        text, _ = api.run("list_assets", {"type": "video", "limit": 500})
        self.assertIn("- Videos/a.mp4 (video, 1.6 MB)", text)
        self.assertIn("- Videos/a-frames (frames)", text)
        self.assertIn("- Images/a.png (image, 512 bytes)", text)
        # The limit is capped, and only the filters given are sent.
        self.assertEqual(api.requests, [("GET", "/catalog/assets", {"limit": "100", "type": "video"})])

    def test_empty_workspace(self) -> None:
        text, _ = _Api().run("list_assets", {"type": "audio"})
        self.assertEqual(text, "No files of type audio in the workspace yet.")


class WorkflowGraphTests(unittest.TestCase):
    CONTEXT = {"extensions": [
        {"id": "video-tools/stabilize", "input": "video", "output": "video"},
        {"id": "mesh-optimizer/optimize", "input": "mesh", "output": "mesh"},
    ]}

    def _create(self, input_type: str, extension_id: str):
        return asyncio.run(agent.execute_tool(
            "create_workflow", {"name": "W", "input_type": input_type, "steps": [{"extension_id": extension_id}]}, self.CONTEXT,
        ))

    def test_video_chain_starts_with_load_video_and_ends_in_a_video_preview(self) -> None:
        _, payload = self._create("video", "video-tools/stabilize")
        self.assertEqual([n["type"] for n in payload["workflow"]["nodes"]], ["videoNode", "extensionNode", "videoPreviewNode"])

    def test_mesh_chain_still_ends_in_add_to_scene(self) -> None:
        _, payload = self._create("mesh", "mesh-optimizer/optimize")
        self.assertEqual([n["type"] for n in payload["workflow"]["nodes"]], ["meshNode", "extensionNode", "outputNode"])

    def test_scene_is_an_input_and_audio_is_not(self) -> None:
        _, payload = self._create("scene", "mesh-optimizer/optimize")
        self.assertEqual(payload["workflow"]["nodes"][0]["type"], "sceneNode")
        text, payload = self._create("audio", "mesh-optimizer/optimize")
        self.assertIsNone(payload)
        self.assertIn("Invalid input_type 'audio'", text)


if __name__ == "__main__":
    unittest.main()
