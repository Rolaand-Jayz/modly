"""Turn one solid character mesh into an articulated toy figure through Modly.

    python tools/parts/build_figure.py <spec.json> [--api http://127.0.0.1:8765]

The spec names a workspace mesh and the steps to run on it, in order:

    {
      "source": "Inputs/figure.glb",        # workspace-relative or absolute inside the workspace
      "clay": true,                          # strip textures to plain clay first (optional)
      "solid": false,                        # run make_solid before cutting (optional)
      "cuts": [ {...}, ... ],                # cut_parts entries (see SKILL.md, "Character parts")
      "joints": [ {...}, ... ],              # add_joint params, one per joint, applied in order
      "replace": [ {...}, ... ],             # replace_part params (e.g. a new head), optional
      "mirror": [ {...}, ... ]               # mirror_part params (e.g. copy a fixed hand), optional
    }

Each step is a `mesh/<op>` process run, so it is the same work the app and the
in-app agent do, and every intermediate file stays in the workspace (nothing is
overwritten). The last file is printed as JSON with its parts and joints.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

TERMINAL = {"done", "error", "cancelled", "interrupted"}


def _call(api: str, method: str, path: str, body: Any = None, timeout: float = 60) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(api + path, method=method, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path} failed: HTTP {exc.code} {exc.read().decode(errors='replace')[:2000]}")


def run_op(api: str, op: str, path: str, params: dict[str, Any], label: str) -> dict[str, Any]:
    started = time.time()
    run = _call(api, "POST", "/process-runs", {"process": f"mesh/{op}", "input": {"path": path, "params": params}})
    while run.get("status") not in TERMINAL:
        time.sleep(1.0)
        run = _call(api, "GET", f"/process-runs/{run['run_id']}")
    if run["status"] != "done":
        detail = run.get("error_detail") or {}
        raise SystemExit(f"{label}: {op} {run['status']}: {run.get('error')} {detail.get('hint') or ''}".strip())
    details = run.get("details") or {}
    for warning in details.get("warnings") or []:
        print(f"  warning: {warning}", file=sys.stderr)
    output = run.get("output") or {}
    print(f"{label:28s} {time.time() - started:6.1f}s -> {output.get('relative_path')}", file=sys.stderr, flush=True)
    return {"path": output.get("relative_path") or path, "details": details}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("spec", help="JSON spec file")
    parser.add_argument("--api", default=os.environ.get("MODLY_API_URL", "http://127.0.0.1:8765"))
    args = parser.parse_args()
    api = args.api.rstrip("/")
    spec = json.loads(open(args.spec, encoding="utf-8").read())

    path = spec["source"]
    if spec.get("clay"):
        path = run_op(api, "to_clay", path, spec.get("clay_params", {}), "clay")["path"]
    if spec.get("solid"):
        path = run_op(api, "make_solid", path, {}, "make solid")["path"]
    if spec.get("cuts"):
        path = run_op(api, "cut_parts", path, {"cuts": spec["cuts"]}, f"cut {len(spec['cuts'])} parts")["path"]
    for step in spec.get("replace", []):
        path = run_op(api, "replace_part", path, step, f"replace {step.get('part')}")["path"]
    for step in spec.get("mirror", []):
        path = run_op(api, "mirror_part", path, step, f"mirror {step.get('part')}")["path"]
    for joint in spec.get("joints", []):
        name = joint.get("name") or f"{joint.get('parent')}-{joint.get('child')}"
        path = run_op(api, "add_joint", path, joint, f"joint {name} ({joint.get('type')})")["path"]

    report = run_op(api, "list_parts", path, {}, "list parts")["details"]
    print(json.dumps({
        "ok": True,
        "relative_path": path,
        "parts": [{key: part.get(key) for key in ("name", "faces", "watertight", "size")} for part in report.get("parts", [])],
        "joints": [{key: joint.get(key) for key in ("name", "type", "parent", "child")} for joint in report.get("joints", [])],
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
