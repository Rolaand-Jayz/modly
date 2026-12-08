"""Process extensions seen from the API, so they can run without the app window.

In the app, Electron runs process extensions (electron/main/process-runner.ts).
This is the same protocol for the ones written in Python, which is what a
headless caller (CLI, MCP, another agent) can use:

  stdin   one JSON line  {input, params, nodeId, workspaceDir, tempDir}
  stdout  JSON lines     {type: progress|log|done|error, ...}

JavaScript process extensions run in an Electron worker thread and are listed
here as `headless: false`.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import services.generator_registry as registry
from services.child_processes import tied_to_parent

API_DIR = Path(__file__).resolve().parent.parent
ProgressCallback = Callable[[int, str], None]


class ProcessExtensionError(RuntimeError):
    """The extension is missing, not runnable here, or failed."""


class ProcessExtensionCancelled(RuntimeError):
    pass


def _manifest(ext_dir: Path) -> Optional[dict]:
    try:
        manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _nodes(manifest: dict) -> list[dict]:
    nodes = manifest.get("nodes")
    if isinstance(nodes, list) and nodes:
        return [node for node in nodes if isinstance(node, dict)]
    return [{
        "id": "", "name": manifest.get("name", manifest.get("id", "")),
        "input": manifest.get("input", "mesh"), "output": manifest.get("output", "mesh"),
        "params_schema": manifest.get("params_schema", []),
    }]


def list_process_extensions() -> list[dict[str, Any]]:
    """Every installed process extension node, with its I/O types and params."""
    root = registry.EXTENSIONS_DIR
    if root is None or not root.is_dir():
        return []
    listed = []
    for ext_dir in sorted(root.iterdir()):
        if not ext_dir.is_dir() or not registry.is_safe_extension_id(ext_dir.name):
            continue
        manifest = _manifest(ext_dir)
        if manifest is None or manifest.get("type") != "process":
            continue
        entry = str(manifest.get("entry") or "processor.js")
        python = entry.endswith(".py")
        for node in _nodes(manifest):
            node_id = str(node.get("id") or "")
            listed.append({
                "id": f"{ext_dir.name}/{node_id}" if node_id else ext_dir.name,
                "ext_id": ext_dir.name,
                "node_id": node_id,
                "name": node.get("name") or manifest.get("name") or ext_dir.name,
                "description": node.get("description") or manifest.get("description", ""),
                "kind": "process",
                "runtime": "python" if python else "javascript",
                "headless": python,
                "input": node.get("input", "mesh"),
                "inputs": node.get("inputs"),
                "output": node.get("output", "mesh"),
                "params_schema": node.get("params_schema", manifest.get("params_schema", [])),
            })
    return listed


def _python_for(ext_dir: Path) -> str:
    candidates = (
        [ext_dir / "venv" / "Scripts" / "python.exe"] if sys.platform == "win32"
        else [ext_dir / "venv" / "bin" / "python", ext_dir / "venv" / "bin" / "python3"]
    )
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return sys.executable


def run_process_extension(
    extension_id: str,
    node_id: str,
    payload: dict[str, Any],
    params: dict[str, Any],
    *,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, Any]:
    """Run one Python process extension to completion and return its result.

    `payload` is the extension's `input` object ({filePath?, text?, texts?}).
    """
    root = registry.EXTENSIONS_DIR
    if root is None or not registry.is_safe_extension_id(extension_id):
        raise ProcessExtensionError(f'Extension "{extension_id}" not found')
    ext_dir = root / extension_id
    manifest = _manifest(ext_dir) if ext_dir.is_dir() else None
    if manifest is None:
        raise ProcessExtensionError(f'Extension "{extension_id}" not found')
    if manifest.get("type") != "process":
        raise ProcessExtensionError(f'Extension "{extension_id}" is not a process extension')
    entry = str(manifest.get("entry") or "processor.js")
    script = (ext_dir / entry).resolve()
    if ext_dir.resolve() not in script.parents or not script.is_file():
        raise ProcessExtensionError(f'Extension "{extension_id}" has no usable entry file')
    if not entry.endswith(".py"):
        raise ProcessExtensionError(
            f'Extension "{extension_id}" is a JavaScript process extension: it runs inside '
            "the Modly app only (workflow editor), not through the headless API."
        )

    workspace = str(registry.WORKSPACE_DIR)
    temp_dir = tempfile.gettempdir()
    message = {
        "input": {**payload, "nodeId": node_id},
        "params": params,
        "nodeId": node_id,
        "workspaceDir": workspace,
        "tempDir": temp_dir,
    }
    process = subprocess.Popen(
        [_python_for(ext_dir), str(script)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        env={
            **os.environ,
            "PYTHONUTF8": "1",
            "MODLY_API_DIR": str(API_DIR),
            "EXTENSION_DIR": str(ext_dir),
            "WORKSPACE_DIR": workspace,
            "TEMP_DIR": temp_dir,
        },
        **tied_to_parent(),
    )
    errors: list[str] = []
    drain = threading.Thread(target=lambda: errors.append(process.stderr.read()), daemon=True)
    drain.start()

    stop = threading.Event()
    cancelled = threading.Event()

    def watch() -> None:
        while not stop.wait(0.2):
            if cancel_event is not None and cancel_event.is_set():
                cancelled.set()
                process.kill()
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()

    result: Optional[dict[str, Any]] = None
    failure: Optional[str] = None
    try:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.close()
        for line in process.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # plain prints are log lines
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "progress" and progress_cb:
                progress_cb(int(event.get("percent") or 0), str(event.get("label") or ""))
            elif kind == "done":
                result = event.get("result") or {}
            elif kind == "error":
                failure = str(event.get("message") or "Unknown error")
        code = process.wait()
    except BrokenPipeError:
        code = process.wait()
    finally:
        stop.set()
        if process.poll() is None:
            process.kill()
            process.wait()
        drain.join(timeout=2.0)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None and not pipe.closed:
                pipe.close()

    if cancelled.is_set():
        raise ProcessExtensionCancelled("Cancelled")
    if failure is not None:
        raise ProcessExtensionError(failure)
    if result is None:
        if code == 0:
            return {}
        raise ProcessExtensionError(("".join(errors).strip() or f"Process exited with code {code}")[-2000:])
    return result
