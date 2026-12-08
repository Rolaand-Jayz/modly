"""The MCP server's catalog-built tools and its run, asset and catalog tools."""
import asyncio
import json
import unittest
from unittest import mock

import httpx

import mcp_server

TRIM = {
    "id": "trim", "family": "video", "process": "video/trim", "label": "Trim", "input": "video", "output": "video",
    "description": "Cut a section out of a video.",
    "params_schema": [
        {"id": "start", "label": "Start", "type": "float", "default": 0.0, "min": 0.0, "max": 86400.0, "tooltip": "Start time in seconds."},
        {"id": "encoder", "label": "Encoder", "type": "select", "default": "auto",
         "options": [{"value": "auto"}, {"value": "libx264"}]},
        {"id": "clips", "label": "Clips", "type": "string_list", "default": []},
        {"id": "path", "label": "Shadows the input", "type": "string"},
    ],
}
CATALOG = {
    "ops": [
        TRIM,
        {"id": "frames_to_video", "family": "video", "process": "video/frames_to_video", "input": "frames", "output": "video", "params_schema": []},
        {"id": "remove_background", "family": "image", "process": "image/remove_background", "output": "image",
         "params_schema": [], "requirements": [{"kind": "model", "id": "birefnet-lite", "label": "BiRefNet-lite model"}]},
        {"id": "auto_frame", "family": "image", "process": "image/auto_frame", "output": "image",
         "params_schema": [{"id": "size", "type": "select", "default": 1024, "options": [{"value": 512}, {"value": 1024}]}]},
        {"id": "decimate", "family": "mesh", "process": "mesh/decimate", "params_schema": []},
        {"id": "prepare_for_web", "family": "mesh", "process": "mesh/prepare_for_web", "params_schema": []},
        {"id": "mystery", "family": "audio", "process": "audio/mystery", "params_schema": []},
    ],
    "extensions": [{"id": "video-tools/stabilize"}],
    "ffmpeg": {"available": True},
}


def _schema(tool) -> dict:
    """A tool's input schema, whichever name the installed MCP SDK gives the field."""
    return tool.model_dump(by_alias=True)["inputSchema"]


class _Api:
    def __init__(self, statuses: list[dict] | None = None) -> None:
        self.statuses = list(statuses or [])
        self.requests: list[tuple[str, str, object]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body if body is not None else dict(request.url.params)))
        path = request.url.path
        if path == "/catalog":
            return httpx.Response(200, json=CATALOG)
        if path == "/catalog/assets":
            return httpx.Response(200, json={"assets": [{"relative_path": "Videos/a.mp4"}], "total": 1})
        if path == "/catalog/import":
            return httpx.Response(200, json={"relative_path": "Inputs/a.mov", "imported": True})
        if request.method == "POST" and path == "/process-runs":
            return httpx.Response(200, json={"run_id": "run-1", "status": "pending"})
        if path.endswith("/cancel"):
            return httpx.Response(200, json={"cancelled": True})
        if request.method == "GET" and path == "/process-runs":
            return httpx.Response(200, json={"runs": [{"run_id": "run-1", "status": "interrupted"}]})
        if path == "/system/status":
            return httpx.Response(200, json={"gpu": {"primary": {"available_gb": 10.0}}})
        if path == "/process-runs/refused":
            return httpx.Response(409, json={"detail": "needs a download", "error": {
                "code": "needs_download", "message": "needs a download", "hint": "Ask the user first."}})
        if path == "/process-runs/missing":
            return httpx.Response(404, json={"detail": "Process run missing not found"})
        if path.startswith("/process-runs/"):
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return httpx.Response(200, json={"run_id": "run-1", **status})
        return httpx.Response(500, json={"detail": f"unexpected {path}"})

    def call(self, name: str, arguments: dict) -> str:
        real = httpx.AsyncClient

        def client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(self.handle)
            return real(*args, **kwargs)

        async def no_sleep(_seconds: float) -> None:
            return None

        with mock.patch.object(mcp_server.httpx, "AsyncClient", client), \
             mock.patch.object(mcp_server.asyncio, "sleep", no_sleep), \
             mock.patch.object(mcp_server, "resolve_api_url", lambda: "http://modly.test"):
            return asyncio.run(mcp_server.call_tool(name, arguments))[0].text

    def started(self) -> dict:
        return next(body for method, path, body in self.requests if method == "POST" and path == "/process-runs")


class CatalogToolTests(unittest.TestCase):
    def test_param_property_types(self) -> None:
        start = mcp_server.param_property(TRIM["params_schema"][0])
        self.assertEqual(start["type"], "number")
        self.assertEqual(start["description"], "Start time in seconds. Range 0.0 to 86400.0. Default 0.0.")
        encoder = mcp_server.param_property(TRIM["params_schema"][1])
        self.assertEqual((encoder["type"], encoder["enum"]), ("string", ["auto", "libx264"]))
        clips = mcp_server.param_property(TRIM["params_schema"][2])
        self.assertEqual((clips["type"], clips["items"]), ("array", {"type": "string"}))
        size = mcp_server.param_property(CATALOG["ops"][3]["params_schema"][0])
        self.assertEqual((size["type"], size["enum"]), ("integer", [512, 1024]))

    def test_op_tool_has_path_params_and_wait(self) -> None:
        tool = mcp_server.op_tool(TRIM)
        self.assertEqual(tool.name, "modly_video_trim")
        self.assertIn("Cut a section out of a video.", tool.description)
        self.assertIn("video/trim", tool.description)
        properties = _schema(tool)["properties"]
        self.assertEqual(list(properties), ["path", "start", "encoder", "clips", "wait_seconds", "request_key"])
        # A param called "path" must not replace the input path's own description.
        self.assertIn("workspace-relative", properties["path"]["description"])
        self.assertEqual(_schema(tool)["required"], ["path"])

    def test_frames_input_and_install_switch(self) -> None:
        frames = mcp_server.op_tool(CATALOG["ops"][1])
        self.assertIn("frames folder", _schema(frames)["properties"]["path"]["description"])
        self.assertNotIn("install", _schema(frames)["properties"])
        background = mcp_server.op_tool(CATALOG["ops"][2])
        self.assertEqual(_schema(background)["properties"]["install"]["type"], "boolean")

    def test_catalog_tools_skip_covered_mesh_ops_and_unknown_families(self) -> None:
        names = [tool.name for tool in mcp_server.catalog_tools(CATALOG)]
        self.assertEqual(names, [
            "modly_video_trim", "modly_video_frames_to_video", "modly_image_remove_background",
            "modly_image_auto_frame", "modly_mesh_prepare_for_web",
        ])

    def test_per_operation_tools_can_be_switched_off_or_narrowed(self) -> None:
        cases = {
            None: mcp_server.OP_FAMILIES, "": mcp_server.OP_FAMILIES, "all": mcp_server.OP_FAMILIES,
            "ON": mcp_server.OP_FAMILIES, "off": (), "none": (), "0": (),
            "video": ("video",), " mesh , video ": ("video", "mesh"), "audio": (),
        }
        for raw, families in cases.items():
            with self.subTest(raw=raw):
                environment = {} if raw is None else {mcp_server.OP_TOOLS_ENV: raw}
                with mock.patch.dict(mcp_server.os.environ, environment, clear=False):
                    if raw is None:
                        mcp_server.os.environ.pop(mcp_server.OP_TOOLS_ENV, None)
                    self.assertEqual(mcp_server.op_tool_families(), families)
        self.assertEqual(mcp_server.catalog_tools(CATALOG, ()), [])
        self.assertEqual([tool.name for tool in mcp_server.catalog_tools(CATALOG, ("image",))],
                         ["modly_image_remove_background", "modly_image_auto_frame"])

        async def catalog():
            return CATALOG
        with mock.patch.object(mcp_server, "_fetch_catalog", catalog), \
                mock.patch.dict(mcp_server.os.environ, {mcp_server.OP_TOOLS_ENV: "off"}):
            names = [tool.name for tool in asyncio.run(mcp_server.list_tools())]
        self.assertFalse([name for name in names if mcp_server._OP_TOOL.match(name)])
        for kept in ("modly_catalog", "modly_run", "modly_list_runs", "modly_system_status", "modly_decimate_mesh"):
            self.assertIn(kept, names)

    def test_list_tools_adds_catalog_tools_when_the_app_answers(self) -> None:
        async def catalog():
            return CATALOG
        with mock.patch.object(mcp_server, "_fetch_catalog", catalog):
            names = [tool.name for tool in asyncio.run(mcp_server.list_tools())]
        self.assertEqual(len(names), len(set(names)))
        for expected in ("modly_list_models", "modly_catalog", "modly_run", "modly_video_trim"):
            self.assertIn(expected, names)

    def test_list_tools_without_the_app_keeps_the_fixed_tools(self) -> None:
        async def nothing():
            return None
        with mock.patch.object(mcp_server, "_fetch_catalog", nothing):
            names = [tool.name for tool in asyncio.run(mcp_server.list_tools())]
        self.assertIn("modly_run", names)
        self.assertIn("modly_decimate_mesh", names)
        self.assertFalse([name for name in names if name.startswith("modly_video_")])

    def test_server_builds_on_the_installed_sdk(self) -> None:
        built = mcp_server.build_server()
        self.assertEqual(built.name, "modly")
        self.assertIsNotNone(built.create_initialization_options().capabilities.tools)


class DispatchTests(unittest.TestCase):
    def test_op_tool_starts_a_run_and_returns_its_json(self) -> None:
        api = _Api([{"status": "running"}, {"status": "done", "output": {"relative_path": "Videos/a-trim.mp4"}}])
        result = json.loads(api.call("modly_video_trim", {"path": "Inputs/a.mp4", "start": 1, "encoder": None, "wait_seconds": 30}))
        self.assertEqual(api.started(), {"process": "video/trim", "input": {"path": "Inputs/a.mp4", "params": {"start": 1}}})
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["output"]["relative_path"], "Videos/a-trim.mp4")
        self.assertNotIn("hint", result)

    def test_request_key_goes_beside_the_input_not_into_the_params(self) -> None:
        api = _Api([{"status": "done"}])
        api.call("modly_video_trim", {"path": "Inputs/a.mp4", "start": 1, "request_key": "trim-1"})
        self.assertEqual(api.started(), {
            "process": "video/trim", "input": {"path": "Inputs/a.mp4", "params": {"start": 1}}, "request_key": "trim-1",
        })
        api = _Api([{"status": "done"}])
        api.call("modly_run", {"process": "video/probe", "path": "Inputs/a.mp4", "request_key": "probe-1"})
        self.assertEqual(api.started()["request_key"], "probe-1")
        self.assertNotIn("request_key", api.started()["input"])

    def test_one_call_never_waits_longer_than_the_cap(self) -> None:
        self.assertLessEqual(mcp_server.MAX_WAIT_SECONDS, 45)
        self.assertEqual(mcp_server.DEFAULT_WAIT_SECONDS, mcp_server.MAX_WAIT_SECONDS)
        self.assertEqual(mcp_server._wait_seconds({"wait_seconds": 3600}, 0.0), mcp_server.MAX_WAIT_SECONDS)
        self.assertEqual(mcp_server._wait_seconds({"wait_seconds": -5}, 0.0), 0.0)
        self.assertEqual(mcp_server._wait_seconds({"wait_seconds": "soon"}, 12.0), 12.0)
        self.assertEqual(mcp_server._wait_seconds({}, mcp_server.DEFAULT_WAIT_SECONDS), mcp_server.MAX_WAIT_SECONDS)

    def test_zero_wait_answers_at_once_with_a_hint(self) -> None:
        api = _Api([{"status": "running"}])
        result = json.loads(api.call("modly_run", {
            "process": "extension/video-tools/stabilize", "path": "Inputs/a.mp4", "params": {"smoothing": 20},
            "install": True, "wait_seconds": 0,
        }))
        self.assertEqual(api.started(), {
            "process": "extension/video-tools/stabilize",
            "input": {"params": {"smoothing": 20}, "path": "Inputs/a.mp4", "install": True},
        })
        self.assertEqual(result["status"], "pending")
        self.assertIn("modly_run_status", result["hint"])
        self.assertEqual([path for method, path, _ in api.requests if method == "GET"], [])

    def test_run_status_cancel_and_unknown_run(self) -> None:
        api = _Api([{"status": "done"}])
        self.assertEqual(json.loads(api.call("modly_run_status", {"run_id": "run-1"}))["status"], "done")
        self.assertEqual(json.loads(api.call("modly_cancel_run", {"run_id": "run-1"})), {"cancelled": True})
        self.assertIn("Modly API error 404", api.call("modly_run_status", {"run_id": "missing"}))

    def test_list_runs_and_system_status(self) -> None:
        api = _Api()
        self.assertEqual(json.loads(api.call("modly_list_runs", {"status": "interrupted", "limit": 999}))["runs"][0]["status"],
                         "interrupted")
        self.assertEqual(api.requests[-1], ("GET", "/process-runs", {"limit": "200", "status": "interrupted"}))
        api.call("modly_list_runs", {})
        self.assertEqual(api.requests[-1], ("GET", "/process-runs", {"limit": "20"}))
        self.assertEqual(json.loads(api.call("modly_system_status", {}))["gpu"]["primary"]["available_gb"], 10.0)

    def test_an_interrupted_run_ends_the_wait(self) -> None:
        api = _Api([{"status": "running"}, {"status": "interrupted", "error_detail": {"code": "interrupted"}}])
        answer = json.loads(api.call("modly_run_status", {"run_id": "run-1", "wait_seconds": 30}))
        self.assertEqual(answer["status"], "interrupted")
        self.assertNotIn("hint", answer)

    def test_a_refusal_with_a_code_is_passed_on_whole(self) -> None:
        api = _Api()
        answer = json.loads(api.call("modly_run_status", {"run_id": "refused"}))
        self.assertEqual(answer, {"status": "refused", "http_status": 409, "error": {
            "code": "needs_download", "message": "needs a download", "hint": "Ask the user first."}})

    def test_catalog_sections(self) -> None:
        api = _Api()
        self.assertEqual(json.loads(api.call("modly_catalog", {"section": "ffmpeg"})), {"ffmpeg": {"available": True}})
        mesh = json.loads(api.call("modly_catalog", {"section": "ops", "family": "mesh"}))
        self.assertEqual([op["id"] for op in mesh["ops"]], ["decimate", "prepare_for_web"])
        self.assertEqual(set(json.loads(api.call("modly_catalog", {}))), {"ops", "extensions", "ffmpeg"})

    def test_assets_and_import(self) -> None:
        api = _Api()
        listed = json.loads(api.call("modly_list_assets", {"type": "video", "limit": 5000, "folder": ""}))
        self.assertEqual(listed["assets"][0]["relative_path"], "Videos/a.mp4")
        self.assertEqual(api.requests[-1], ("GET", "/catalog/assets", {"type": "video", "limit": "1000"}))
        imported = json.loads(api.call("modly_import_file", {"path": "/home/me/a.mov"}))
        self.assertEqual(imported["relative_path"], "Inputs/a.mov")
        self.assertEqual(api.requests[-1], ("POST", "/catalog/import", {"path": "/home/me/a.mov"}))

    def test_hand_written_tools_still_dispatch(self) -> None:
        api = _Api()
        self.assertIn("Unknown tool", api.call("modly_not_a_tool", {}))


if __name__ == "__main__":
    unittest.main()
