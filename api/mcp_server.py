"""
Modly MCP Server
Exposes Modly's capabilities as MCP tools for external agents (Claude Desktop, Codex CLI, etc.).

Usage:
  python mcp_server.py

Configuration in Claude Desktop (~/.config/claude/claude_desktop_config.json):
  {
    "mcpServers": {
      "modly": {
        "command": "python",
        "args": ["C:/path/to/modly/desktop/api/mcp_server.py"]
      }
    }
  }

Requires Modly to be running. Its API is found through MODLY_API_URL, else the
port the app writes to <userData>/api-port, else http://127.0.0.1:8765.

Besides the hand-written tools below, every video, image and mesh operation
Modly has is offered as its own tool (modly_video_trim, modly_image_crop, ...),
built from the running app's catalog: a new operation shows up here with no
change to this file. modly_catalog lists everything, modly_list_assets finds
files, and modly_run starts any operation, process extension or model by its
process id. Results are JSON with the output's workspace-relative and absolute
paths, ready to pass to the next tool.

MODLY_MCP_OP_TOOLS shortens the tool list for hosts that load every tool up
front: "off" drops the per-operation tools, "video,image" keeps those families.
"""

import asyncio
import json
import mimetypes
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

def _modly_user_data() -> Path:
    """Electron's userData folder for Modly, where the app writes api-port."""
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Modly"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Modly"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Modly"


def resolve_api_url() -> str:
    """MODLY_API_URL, else the port the running app wrote to api-port, else 8765."""
    env = os.environ.get("MODLY_API_URL")
    if env:
        return env.rstrip("/")
    try:
        port = int((_modly_user_data() / "api-port").read_text().strip())
        return f"http://127.0.0.1:{port}"
    except (OSError, ValueError):
        return "http://127.0.0.1:8765"

# ------------------------------------------------------------------ #
# Tools built from the app's catalog
# ------------------------------------------------------------------ #

OP_FAMILIES = ("video", "image", "mesh")
# Mesh ops the hand-written tools below already cover.
HAND_WRITTEN_MESH_OPS = frozenset({
    "inspect_mesh", "suggest_fixes", "repair_mesh", "decimate", "smooth",
    "recenter", "drop_to_ground", "auto_orient", "normalize_scale",
})
_OP_TOOL = re.compile(rf"^modly_({'|'.join(OP_FAMILIES)})_([a-z0-9_]+)$")
_RUN_DONE = ("done", "error", "cancelled", "interrupted")
_RUN_STATUSES = ("pending", "running", *_RUN_DONE)
# Which families get one tool per operation. Every operation stays reachable
# through modly_catalog + modly_run either way; hosts that load every tool up
# front can switch the per-operation tools off to keep the list short.
OP_TOOLS_ENV = "MODLY_MCP_OP_TOOLS"
# One call never holds longer than this: several agent hosts end a tool call
# at 60 s, and a call cut off there loses its answer. The run itself keeps
# going in Modly; modly_run_status picks it up.
MAX_WAIT_SECONDS = 45.0
DEFAULT_WAIT_SECONDS = MAX_WAIT_SECONDS
_JSON_TYPES = {"int": "integer", "float": "number", "boolean": "boolean", "string": "string"}

_WAIT_PROPERTY = {
    "type": "number",
    "description": (
        f"Seconds to wait for the result before answering (default and most: {MAX_WAIT_SECONDS:g}). "
        "A run that takes longer answers with status running and its run_id: pass that to modly_run_status."
    ),
}
_REQUEST_KEY_PROPERTY = {
    "type": "string",
    "description": (
        "An id you choose for this request. If the call is cut off before you get the answer, send it "
        "again with the same request_key: you get the run already started (reused: true), not a second one."
    ),
}
_RESERVED_ARGS = ("path", "wait_seconds", "install", "request_key")
_PATH_HELP = {
    "video": "The input, as a workspace-relative path: a video file (see modly_list_assets with type video).",
    "frames": "The frames folder, as a workspace-relative path (see modly_list_assets with type frames).",
    "image": "The image, as a workspace-relative path (see modly_list_assets with type image).",
    "mesh": "The mesh, as a workspace-relative path (see modly_list_assets with type mesh).",
}


def param_property(schema: dict) -> dict:
    """One params_schema entry as a JSON-schema property."""
    kind = schema.get("type")
    if kind == "string_list":
        prop: dict[str, Any] = {"type": "array", "items": {"type": "string"}}
    elif kind == "select":
        values = [option.get("value") for option in schema.get("options") or []]
        numeric = bool(values) and all(isinstance(v, int) and not isinstance(v, bool) for v in values)
        prop = {"type": "integer" if numeric else "string", "enum": values}
    else:
        prop = {"type": _JSON_TYPES.get(kind, "string")}
    notes = [str(schema.get("tooltip") or schema.get("label") or schema.get("id") or "").strip()]
    if "min" in schema and "max" in schema:
        notes.append(f"Range {schema['min']} to {schema['max']}.")
    if schema.get("default") not in (None, ""):
        notes.append(f"Default {schema['default']}.")
    prop["description"] = " ".join(note for note in notes if note)
    return prop


def op_tool_name(op: dict) -> str:
    return f"modly_{op['family']}_{op['id']}"


def op_tool(op: dict) -> Tool:
    """The tool for one catalog operation: its path, every param, and how long to wait."""
    properties: dict[str, Any] = {
        "path": {"type": "string", "description": _PATH_HELP.get(op.get("input") or op["family"], _PATH_HELP[op["family"]])},
    }
    for schema in op.get("params_schema") or []:
        if schema.get("id") and schema["id"] not in _RESERVED_ARGS:
            properties[schema["id"]] = param_property(schema)
    if op.get("requirements"):
        properties["install"] = {
            "type": "boolean",
            "description": "Allow the one-time download this operation needs. Set it only after the user agreed.",
        }
    properties["wait_seconds"] = _WAIT_PROPERTY
    properties["request_key"] = _REQUEST_KEY_PROPERTY
    made = op.get("output")
    description = (op.get("description") or op.get("label") or op["id"]).strip()
    if made and made != "none":
        description += f" Writes a new {made} in the workspace and leaves the input untouched." if op["family"] != "mesh" else ""
    return Tool(
        name=op_tool_name(op),
        description=f"{description} (Modly {op['family']} operation {op['process']}.)",
        inputSchema={"type": "object", "properties": properties, "required": ["path"]},
    )


def op_tool_families(raw: Optional[str] = None) -> tuple[str, ...]:
    """Families to list per-operation tools for, from MODLY_MCP_OP_TOOLS:
    unset, "all" or "on" is every family; "none" or "off" is none; otherwise a
    comma-separated list such as "video,image"."""
    value = (os.environ.get(OP_TOOLS_ENV, "") if raw is None else raw).strip().lower()
    if value in ("", "all", "on", "1", "true", "yes"):
        return OP_FAMILIES
    if value in ("none", "off", "0", "false", "no"):
        return ()
    wanted = {part.strip() for part in value.split(",")}
    return tuple(family for family in OP_FAMILIES if family in wanted)


def catalog_tools(catalog: dict, families: Optional[tuple[str, ...]] = None) -> list[Tool]:
    """One tool per catalog operation that no hand-written tool already covers."""
    listed = op_tool_families() if families is None else families
    tools = []
    for op in catalog.get("ops") or []:
        if op.get("family") not in listed or not op.get("id") or not op.get("process"):
            continue
        if op["family"] == "mesh" and op["id"] in HAND_WRITTEN_MESH_OPS:
            continue
        tools.append(op_tool(op))
    return tools


async def _fetch_catalog() -> Optional[dict]:
    """The running app's catalog, or None when Modly is not reachable."""
    try:
        async with httpx.AsyncClient(base_url=resolve_api_url(), timeout=5.0) as client:
            r = await client.get("/catalog")
            r.raise_for_status()
            return r.json()
    except (httpx.HTTPError, ValueError):
        return None


GENERAL_TOOLS = [
    Tool(
        name="modly_catalog",
        description=(
            "Everything Modly can do, as JSON: data types, every operation and extension with its process id, "
            "input and output types and params, and which video encoder is in use. Call it first when unsure "
            "what to run. `section` narrows the answer."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "section": {
                    "type": "string",
                    "enum": ["all", "ops", "extensions", "data_types", "ffmpeg", "how_to", "input_conventions"],
                    "description": "Which part to return (default all).",
                },
                "family": {
                    "type": "string", "enum": list(OP_FAMILIES),
                    "description": "With section ops: only this family.",
                },
            },
        },
    ),
    Tool(
        name="modly_list_assets",
        description=(
            "List files in Modly's workspace, newest first, as JSON: relative_path, absolute path, type, size, "
            "modified time. The relative_path is what every other tool takes as `path`."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "type": {
                    "type": "string",
                    "enum": ["image", "video", "audio", "mesh", "text", "scene", "frames"],
                    "description": "Only this kind. `frames` lists folders of numbered images.",
                },
                "folder": {"type": "string", "description": "Workspace-relative folder to list. Omit for all of it."},
                "since": {"type": "number", "description": "Only files modified after this Unix time (see `now` in a previous answer)."},
                "limit": {"type": "integer", "description": "How many to return (default 50, at most 1000)."},
            },
        },
    ),
    Tool(
        name="modly_import_file",
        description=(
            "Copy a file from anywhere on disk into Modly's workspace so the other tools can use it. "
            "Returns its workspace-relative path. Never overwrites: a name that is taken gets a suffix."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of the file on disk."},
                "folder": {"type": "string", "description": "Workspace folder to copy into (default Inputs)."},
            },
            "required": ["path"],
        },
    ),
    Tool(
        name="modly_run",
        description=(
            "Start anything Modly can run on a workspace file, by process id from modly_catalog: "
            "'video/<op>', 'image/<op>', 'mesh/<op>', 'extension/<id>/<node>' or 'model/<model id>'. "
            "Waits for the result and returns JSON: status, progress, output (relative_path, path, type), "
            "details and what can be run next."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "process": {"type": "string", "description": "Process id, e.g. 'extension/video-tools/stabilize'."},
                "path": {"type": "string", "description": "Workspace-relative path of the input file."},
                "text": {"type": "string", "description": "Text input (a prompt), for processes that take text."},
                "params": {"type": "object", "description": "Params keyed by id, as listed in the catalog. Omitted ones keep their default."},
                "install": {"type": "boolean", "description": "Allow a one-time download the run said it needs. Set it only after the user agreed."},
                "wait_seconds": _WAIT_PROPERTY,
                "request_key": _REQUEST_KEY_PROPERTY,
            },
            "required": ["process"],
        },
    ),
    Tool(
        name="modly_run_status",
        description="Progress and result of a run started by modly_run or an operation tool, as JSON. Can wait for it to end.",
        inputSchema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "The run_id a previous answer gave."},
                "wait_seconds": {"type": "number", "description": f"Seconds to wait for the run to end (default 0: answer now; most {MAX_WAIT_SECONDS:g}). Call again while it is still running."},
            },
            "required": ["run_id"],
        },
    ),
    Tool(
        name="modly_cancel_run",
        description="Stop a run that is pending or running. Nothing half-written is left in the workspace.",
        inputSchema={
            "type": "object",
            "properties": {"run_id": {"type": "string", "description": "The run_id to stop."}},
            "required": ["run_id"],
        },
    ),
    Tool(
        name="modly_list_runs",
        description=(
            "Recent runs, newest first, as JSON, including runs from before Modly was last restarted. "
            "Use it to find a run whose run_id you lost, or to see what is still going."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": list(_RUN_STATUSES), "description": "Only runs in this status."},
                "limit": {"type": "integer", "description": "How many to return (default 20, at most 200)."},
            },
        },
    ),
    Tool(
        name="modly_system_status",
        description=(
            "The machine right now, as JSON: GPU memory total, used and free, runs in progress, loaded models "
            "and the video encoder. Check free GPU memory against a model's vram_gb before starting it."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
]


async def list_tools() -> list[Tool]:
    catalog = await _fetch_catalog()
    # Without the app there is no catalog: the general tools still describe how
    # to reach everything once it is running.
    return [*HAND_WRITTEN_TOOLS, *GENERAL_TOOLS, *(catalog_tools(catalog) if catalog else [])]


def _hand_written_tools() -> list[Tool]:
    return [
        Tool(
            name="modly_list_models",
            description="List all 3D generation models available in Modly (downloaded and ready to use).",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="modly_switch_model",
            description="Switch the active 3D generation model in Modly.",
            inputSchema={
                "type": "object",
                "properties": {
                    "model_id": {"type": "string", "description": "The model ID to activate."},
                },
                "required": ["model_id"],
            },
        ),
        Tool(
            name="modly_generate_from_image",
            description="Generate a 3D mesh from a 2D image file. Returns a job_id to track progress.",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_path": {
                        "type": "string",
                        "description": "Absolute path to the image file on disk.",
                    },
                    "model_id": {
                        "type": "string",
                        "description": "Which model to use. If omitted, uses the currently active model.",
                    },
                    "remesh": {
                        "type": "string",
                        "enum": ["quad", "triangle", "none"],
                        "description": "Remesh strategy after generation. Default: quad.",
                    },
                },
                "required": ["image_path"],
            },
        ),
        Tool(
            name="modly_get_generation_status",
            description="Poll the status of a 3D generation job. Call repeatedly until status is 'done' or 'error'.",
            inputSchema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "Job ID returned by modly_generate_from_image."},
                },
                "required": ["job_id"],
            },
        ),
        Tool(
            name="modly_inspect_mesh",
            description=(
                "Diagnose a mesh without modifying it: watertight, manifold, holes, "
                "self-intersections, parts, dimensions, volume, UVs/normals, printability."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative path to the mesh (e.g. 'Default/mesh.glb').",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="modly_suggest_fixes",
            description="Inspect a mesh and list the operations (with params) that would fix its problems.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative path to the mesh (e.g. 'Default/mesh.glb').",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="modly_repair_mesh",
            description=(
                "Repair a mesh automatically (holes, non-manifold edges, degenerate faces, "
                "flipped normals) until it is closed and manifold. Writes a new, untextured mesh."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative path to the mesh (e.g. 'Default/mesh.glb').",
                    },
                    "fill_holes": {
                        "type": "boolean",
                        "description": "Close holes (default true).",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="modly_arrange_mesh",
            description=(
                "Reposition a mesh in one call: auto_orient (lay flat), normalize_scale "
                "(resize), recenter (centre on origin), drop_to_ground (rest on ground). "
                "Steps always run in that order. Writes a new mesh file."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative path to the mesh (e.g. 'Default/mesh.glb').",
                    },
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["auto_orient", "normalize_scale", "recenter", "drop_to_ground"],
                        },
                    },
                    "size": {"type": "number", "description": "normalize_scale: target size in `unit`."},
                    "unit": {"type": "string", "enum": ["m", "cm", "mm"]},
                    "dimension": {"type": "string", "enum": ["longest", "x", "y", "z"]},
                },
                "required": ["path", "steps"],
            },
        ),
        Tool(
            name="modly_decimate_mesh",
            description="Reduce the polygon count of a mesh using quadric edge collapse decimation.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative path to the mesh (e.g. 'Default/mesh.glb').",
                    },
                    "target_faces": {
                        "type": "integer",
                        "description": "Target number of faces after decimation (minimum 100).",
                    },
                },
                "required": ["path", "target_faces"],
            },
        ),
        Tool(
            name="modly_smooth_mesh",
            description="Apply Laplacian smoothing to a mesh. More iterations = smoother surface but less detail.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative path to the mesh (e.g. 'Default/mesh.glb').",
                    },
                    "iterations": {
                        "type": "integer",
                        "description": "Number of smoothing iterations (1–20).",
                    },
                },
                "required": ["path", "iterations"],
            },
        ),
        Tool(
            name="modly_import_mesh",
            description="Import a mesh file from disk into Modly's workspace (.glb, .obj, .stl, .ply).",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path to the mesh file on disk.",
                    },
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="modly_unload_models",
            description="Unload all 3D generation models from GPU VRAM. Useful before running VRAM-intensive tasks.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="modly_get_settings",
            description="Get the current Modly settings (models directory, workspace directory).",
            inputSchema={"type": "object", "properties": {}},
        ),
    ]


HAND_WRITTEN_TOOLS = _hand_written_tools()


async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    api_url = resolve_api_url()  # per call: the app may restart on another port
    async with httpx.AsyncClient(base_url=api_url, timeout=60.0) as client:
        try:
            result = await _dispatch(client, name, arguments)
        except httpx.ConnectError:
            result = (
                f"Cannot connect to Modly API at {api_url}. "
                "Make sure Modly is running."
            )
        except httpx.HTTPStatusError as e:
            result = _refusal(e.response)
        except Exception as e:
            result = f"Error: {e}"

    return [TextContent(type="text", text=result)]


def _json(data: Any) -> str:
    return json.dumps(data, indent=2)


def _refusal(response: httpx.Response) -> str:
    """A 4xx/5xx answer as text. When Modly sent {code, message, hint}, pass it
    on whole so the caller can act on the code and the hint."""
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("code"):
        return _json({"status": "refused", "http_status": response.status_code, "error": error})
    return f"Modly API error {response.status_code}: {response.text[:300]}"


def _wait_seconds(args: dict, default: float) -> float:
    try:
        return max(0.0, min(MAX_WAIT_SECONDS, float(args.get("wait_seconds", default))))
    except (TypeError, ValueError):
        return default


async def _wait_for_run(client: httpx.AsyncClient, run: dict, seconds: float) -> dict:
    deadline = time.monotonic() + seconds
    while run.get("status") not in _RUN_DONE and time.monotonic() < deadline:
        await asyncio.sleep(0.5)
        r = await client.get(f"/process-runs/{run['run_id']}")
        r.raise_for_status()
        run = r.json()
    if run.get("status") not in _RUN_DONE:
        run = {**run, "hint": f"Still running. Call modly_run_status with run_id {run['run_id']} (wait_seconds lets it wait)."}
    return run


async def _start_run(client: httpx.AsyncClient, process: str, payload: dict, wait: float,
                     request_key: Optional[str] = None) -> str:
    body: dict[str, Any] = {"process": process, "input": payload}
    if request_key:
        body["request_key"] = request_key
    r = await client.post("/process-runs", json=body)
    r.raise_for_status()
    return _json(await _wait_for_run(client, r.json(), wait))


async def _dispatch_general(client: httpx.AsyncClient, name: str, args: dict) -> Optional[str]:
    """The catalog, asset and run tools. None when `name` is not one of them."""
    if name == "modly_catalog":
        r = await client.get("/catalog")
        r.raise_for_status()
        catalog = r.json()
        section = args.get("section") or "all"
        if section == "all":
            return _json(catalog)
        part = catalog.get(section)
        if section == "ops" and args.get("family"):
            part = [op for op in part or [] if op.get("family") == args["family"]]
        return _json({section: part})

    if name == "modly_list_assets":
        query = {key: args[key] for key in ("type", "folder", "since") if args.get(key) not in (None, "")}
        query["limit"] = max(1, min(1000, int(args.get("limit") or 50)))
        r = await client.get("/catalog/assets", params=query)
        r.raise_for_status()
        return _json(r.json())

    if name == "modly_import_file":
        body = {"path": args["path"]}
        if args.get("folder"):
            body["folder"] = args["folder"]
        r = await client.post("/catalog/import", json=body)
        r.raise_for_status()
        return _json(r.json())

    if name == "modly_run":
        payload: dict[str, Any] = {"params": args.get("params") or {}}
        for key in ("path", "text"):
            if args.get(key):
                payload[key] = args[key]
        if args.get("install") is True:
            payload["install"] = True
        return await _start_run(client, args["process"], payload, _wait_seconds(args, DEFAULT_WAIT_SECONDS),
                                args.get("request_key"))

    if name == "modly_run_status":
        r = await client.get(f"/process-runs/{args['run_id']}")
        r.raise_for_status()
        return _json(await _wait_for_run(client, r.json(), _wait_seconds(args, 0.0)))

    if name == "modly_cancel_run":
        r = await client.post(f"/process-runs/{args['run_id']}/cancel")
        r.raise_for_status()
        return _json(r.json())

    if name == "modly_list_runs":
        query: dict[str, Any] = {"limit": max(1, min(200, int(args.get("limit") or 20)))}
        if args.get("status"):
            query["status"] = args["status"]
        r = await client.get("/process-runs", params=query)
        r.raise_for_status()
        return _json(r.json())

    if name == "modly_system_status":
        r = await client.get("/system/status")
        r.raise_for_status()
        return _json(r.json())

    match = _OP_TOOL.match(name)
    if match:
        family, op_id = match.groups()
        params = {key: value for key, value in args.items() if key not in _RESERVED_ARGS and value is not None}
        payload = {"path": args["path"], "params": params}
        if args.get("install") is True:
            payload["install"] = True
        return await _start_run(client, f"{family}/{op_id}", payload, _wait_seconds(args, DEFAULT_WAIT_SECONDS),
                                args.get("request_key"))

    return None


async def _dispatch(client: httpx.AsyncClient, name: str, args: dict) -> str:
    general = await _dispatch_general(client, name, args)
    if general is not None:
        return general

    if name == "modly_list_models":
        r = await client.get("/model/all")
        r.raise_for_status()
        models = [m for m in r.json() if m.get("downloaded")]
        if not models:
            return "No models downloaded yet. Download one from the Models tab in Modly."
        return "\n".join(f"- {m['id']}: {m.get('name', m['id'])}" for m in models)

    elif name == "modly_switch_model":
        r = await client.post("/model/switch", params={"model_id": args["model_id"]})
        r.raise_for_status()
        return f"Switched active model to: {args['model_id']}"

    elif name == "modly_generate_from_image":
        image_path: str = args["image_path"]
        with open(image_path, "rb") as f:
            img_bytes = f.read()
        mime = mimetypes.guess_type(image_path)[0] or "image/png"
        filename = image_path.replace("\\", "/").split("/")[-1]

        form_data = {
            "remesh": args.get("remesh", "quad"),
        }
        if args.get("model_id"):
            form_data["model_id"] = args["model_id"]

        r = await client.post(
            "/generate/from-image",
            files={"image": (filename, img_bytes, mime)},
            data=form_data,
            timeout=30.0,
        )
        r.raise_for_status()
        job_id = r.json()["job_id"]
        return (
            f"Generation started. Job ID: {job_id}\n"
            f"Use modly_get_generation_status with this ID to track progress."
        )

    elif name == "modly_get_generation_status":
        r = await client.get(f"/generate/status/{args['job_id']}")
        r.raise_for_status()
        s = r.json()
        parts = [f"Status: {s['status']}", f"Progress: {s.get('progress', 0)}%"]
        if s.get("step"):
            parts.append(f"Step: {s['step']}")
        if s.get("output_url"):
            parts.append(f"Output: {s['output_url']}")
        if s.get("error"):
            parts.append(f"Error: {s['error']}")
        return " | ".join(parts)

    elif name in ("modly_inspect_mesh", "modly_suggest_fixes"):
        op = name.removeprefix("modly_")
        r = await client.post(f"/optimize/op/{op}", json={"path": args["path"]})
        r.raise_for_status()
        return json.dumps(r.json(), indent=2)

    elif name == "modly_repair_mesh":
        params = {} if args.get("fill_holes") is None else {"fill_holes": bool(args["fill_holes"])}
        r = await client.post(
            "/optimize/op/repair_mesh",
            json={"path": args["path"], "params": params},
        )
        r.raise_for_status()
        return json.dumps(r.json(), indent=2)

    elif name == "modly_arrange_mesh":
        scale = {k: args[k] for k in ("size", "unit", "dimension") if args.get(k) is not None}
        r = await client.post(
            "/optimize/arrange",
            json={
                "path": args["path"],
                "steps": args.get("steps") or [],
                "params": {"normalize_scale": scale} if scale else {},
            },
        )
        r.raise_for_status()
        return json.dumps(r.json(), indent=2)

    elif name == "modly_decimate_mesh":
        r = await client.post(
            "/optimize/mesh",
            json={"path": args["path"], "target_faces": args["target_faces"]},
        )
        r.raise_for_status()
        data = r.json()
        return f"Decimated mesh to {data.get('face_count', '?')} faces. New file: {data.get('url', '')}"

    elif name == "modly_smooth_mesh":
        r = await client.post(
            "/optimize/smooth",
            json={"path": args["path"], "iterations": args["iterations"]},
        )
        r.raise_for_status()
        data = r.json()
        return f"Smoothed mesh ({args['iterations']} iterations). New file: {data.get('url', '')}"

    elif name == "modly_import_mesh":
        r = await client.post("/optimize/import-by-path", json={"path": args["path"]})
        r.raise_for_status()
        data = r.json()
        return f"Mesh imported. URL: {data.get('url', '')}"

    elif name == "modly_unload_models":
        r = await client.post("/model/unload-all")
        r.raise_for_status()
        return "All 3D generation models unloaded from VRAM."

    elif name == "modly_get_settings":
        r = await client.get("/settings/paths")
        r.raise_for_status()
        data = r.json()
        return f"Models directory: {data.get('models_dir')}\nWorkspace directory: {data.get('workspace_dir')}"

    else:
        return f"Unknown tool: {name}"


def build_server() -> Server:
    """The MCP server, on either generation of the MCP Python SDK.

    SDK 1.x registers handlers with decorators; SDK 2.x dropped those and takes
    the handlers in the constructor.
    """
    if hasattr(Server, "list_tools"):
        built = Server("modly")
        built.list_tools()(list_tools)
        built.call_tool()(call_tool)
        return built

    from mcp import types

    async def on_list_tools(_context, _params) -> "types.ListToolsResult":
        return types.ListToolsResult(tools=await list_tools())

    async def on_call_tool(_context, params) -> "types.CallToolResult":
        return types.CallToolResult(content=await call_tool(params.name, params.arguments or {}))

    return Server("modly", on_list_tools=on_list_tools, on_call_tool=on_call_tool)


server = build_server()


async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
