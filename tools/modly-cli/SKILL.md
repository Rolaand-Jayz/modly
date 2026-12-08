---
name: modly-cli
description: Use when an agent needs to call a running Modly desktop instance from the terminal to generate/export image-to-3D assets, or to find, edit and convert video, image and mesh files in its workspace, through canonical JSON-first automation commands.
version: 1.3.0
author: Modly
license: MIT
metadata:
  hermes:
    tags: [modly, image-to-3d, video, cli, automation, agents]
    related_skills: []
---

# Modly CLI

## Overview

Modly exposes a local API at `http://127.0.0.1:8765` while the official desktop app is running. If another program holds that port, the app uses the next free one and writes it to `api-port` in its user data folder (`%APPDATA%/Modly`, `~/Library/Application Support/Modly`, `~/.config/Modly`); the CLI reads it, and `MODLY_API_URL` overrides both. The stdlib-only CLI at `tools/modly-cli/agent.py` is an agent helper over the canonical automation contract:

- `health`
- `model`
- `workflow-run`
- `capability`
- `assets`
- `run`, `video`, `image`
- `process-run`

Final machine-readable JSON is printed to stdout. Progress JSON lines, when requested, are printed to stderr.

## Prerequisites

Launch the official Modly desktop app first, then check readiness:

```bash
python tools/modly-cli/agent.py health
```

Use `--compact` when another agent needs single-line JSON:

```bash
python tools/modly-cli/agent.py --compact health
```

`GET /health` is checked before business operations. If the app is unavailable, failures are structured:

```json
{
  "ok": false,
  "code": "API_UNAVAILABLE",
  "message": "Cannot reach Modly API at ..."
}
```

## Canonical Commands

Inspect models through `/model/*`:

```bash
python tools/modly-cli/agent.py model list
python tools/modly-cli/agent.py model status
python tools/modly-cli/agent.py model params --model active
```

Start or resume workflow runs:

```bash
python tools/modly-cli/agent.py workflow-run start --image ./input.png --wait
python tools/modly-cli/agent.py workflow-run status <run_id>
python tools/modly-cli/agent.py workflow-run cancel <run_id>
```

Generate from an image and export the finished mesh:

```bash
python tools/modly-cli/agent.py generate \
  --image ./input.png \
  --output ./export.glb \
  --progress
```

`generate` is a friendly wrapper around `POST /workflow-runs/from-image` and `GET /workflow-runs/{run_id}`. It does not silently fall back to `/generate/*`. The JSON includes recovery metadata:

```json
{
  "ok": true,
  "run": {"kind": "workflowRun", "id": "..."},
  "workspace_path": "Default/model.glb",
  "export_path": "/absolute/path/to/export.glb",
  "meta": {
    "status_command": "python tools/modly-cli/agent.py workflow-run status ...",
    "cancel_command": "python tools/modly-cli/agent.py workflow-run cancel ...",
    "legacy": false
  }
}
```

Use `--no-export` when the caller only needs the workspace path. The hidden `export` helper remains available to download an existing workspace mesh, but it is not part of the canonical root command set:

```bash
python tools/modly-cli/agent.py export --path Default/model.glb --output ./model.glb
```

Discover capabilities or process runs only when the running server exposes the canonical contract:

```bash
python tools/modly-cli/agent.py capability list
python tools/modly-cli/agent.py process-run status <run_id>
```

`capability list` is the one call that says everything the running app can do: its data types (`image`, `video`, `audio`, `mesh`, `text`, `scene`, `frames`), every operation and extension with its process id, input and output type and params, and which video encoder is in use.

If the contract is absent, the CLI fails closed:

```json
{
  "ok": false,
  "code": "UNSUPPORTED_PROCESS",
  "message": "This process is not available through the canonical process-run contract."
}
```

## Video, Images and Workspace Files

Everything here works on files inside Modly's workspace and names them by **workspace-relative path** (`Videos/clip.mp4`). No operation changes its input: each writes a new file and reports where.

Find files, or bring one in from disk:

```bash
python tools/modly-cli/agent.py assets list --type video
python tools/modly-cli/agent.py assets list --type frames --since 1796680000
python tools/modly-cli/agent.py assets import ~/Downloads/clip.mov
```

`assets import` copies the file into the workspace `Inputs` folder (never overwriting) and prints its `relative_path`.

Run an operation and wait for the result:

```bash
python tools/modly-cli/agent.py video ops
python tools/modly-cli/agent.py video probe Inputs/clip.mov
python tools/modly-cli/agent.py video trim Inputs/clip.mov --set start=2 --set end=7.5
python tools/modly-cli/agent.py video extract-frames Inputs/clip.mov --set fps=12
python tools/modly-cli/agent.py image ops
python tools/modly-cli/agent.py image crop Images/frame.png --set left=10 --set right=10
```

`video ops` and `image ops` list each operation with its params. The video operations are `probe`, `thumbnail`, `extract_frames`, `frames_to_video`, `trim`, `resize`, `fps_convert`, `concat`, `add_audio`, `extract_audio`, `to_gif` and `to_webm`; dashes work in place of underscores. `--set key=value` sets one param: the value is read as JSON when it parses (`2`, `true`, `["a.mp4","b.mp4"]`) and as text otherwise (`libx264`).

`run` does the same for anything with a process id, including process extensions and models:

```bash
python tools/modly-cli/agent.py run extension/video-tools/stabilize Inputs/clip.mov --set smoothing=20
python tools/modly-cli/agent.py run video/to_webm Videos/clip-stabilized-....mp4 --no-wait
python tools/modly-cli/agent.py process-run wait <run_id>
```

A finished run prints the two fields to chain on:

```json
{
  "ok": true,
  "relative_path": "Videos/clip-trim-20261207-171144-4bf21a.mp4",
  "output_path": "/absolute/path/to/workspace/Videos/clip-trim-20261207-171144-4bf21a.mp4",
  "run": {"kind": "processRun", "id": "..."},
  "status": {"status": "done", "details": {"encoder": "h264_vaapi", "width": 1920, "height": 1080, "fps": 30.0, "duration": 5.5}, "next": []}
}
```

Pass `relative_path` to the next command. A failed run exits 1 with `code: "PROCESS_RUN_FAILED"` and the reason in `message`; a cancelled one with `PROCESS_RUN_CANCELLED`. When `--timeout` runs out the run is left going, the exit code is 1 with `code: "TIMEOUT"`, and the message gives the `process-run wait` command that picks it up. `--no-wait` returns at once with `meta.wait_command`, `meta.status_command` and `meta.cancel_command`.

**Retrying safely.** A run belongs to Modly, not to the command that started it, so it keeps going if your call is cut off. Give every run you start your own id with `--request-key <id>`. If the call ends before you see the answer, run the same command again with the same key: you get the run that is already going (`status.reused: true`), not a second one. Use a new key for a new request; the same key with a different process is refused with HTTP 409.

**Keep single waits short.** Several agent hosts end a tool call after 60 seconds. For anything that may take longer, start it with `--no-wait` (or `--timeout 40`) and pick it up with `process-run wait <run_id> --timeout 40`, repeating until the status is `done`, `error`, `cancelled` or `interrupted`.

**Runs are kept.** The last 500 runs are stored in the workspace and survive a restart of Modly. `process-run list [--status <status>] [--limit N]` shows them newest first, so a lost `run_id` can be found again, and a `--request-key` is still recognised after a restart. A run that was going when Modly stopped has the status `interrupted`: nothing will finish it, so start it again with a new key.

**When a run fails.** A failed run has `error` (the message) and `error_detail` with `code`, `message` and `hint`; the CLI prints the same object as `detail`. Branch on the code, not on the wording: `needs_download` (ask the user, then repeat with `--install`), `not_found`, `wrong_type`, `invalid_input`, `request_key_conflict`, `ffmpeg_missing`, `ffmpeg_failed`, `generation_failed`, `interrupted`, `failed`.

**Check the machine first.** `system status` reports GPU memory (total, used and free, for NVIDIA and for AMD on Linux), the runs in progress and the loaded models. Compare a model's `vram_gb` in the catalog with `gpu.primary.available_gb` before starting it; filling the GPU can stall the whole desktop.

**How inputs are read.** `capability list` returns `input_conventions`: what `path`, `text`, `params`, `mesh_path`, `collection` and `install` mean for each kind of process. Read it once instead of guessing field names.

Encoding uses the GPU when it works (VAAPI on Linux, AMF on Windows) and software x264 otherwise; `status.details.encoder` says which one ran. Force one with `--set encoder=libx264`.

`image remove-background` needs a one-time download of about 250 MB. Without `--install` it stops and says so; ask the user, then run it again with `--install`. The same holds for a model the catalog lists with `downloaded: false`: `run model/<id>` is refused with the code `needs_download` until you pass `--install`, because starting it downloads the model's weights.

JavaScript process extensions only run inside the app: `run` answers with that reason, and they belong in a workflow instead. `capability list` marks each extension `headless: true` or `false`.

### Recipes

Change every frame of a clip, then rebuild it with its sound:

```bash
cli="python tools/modly-cli/agent.py --compact"
field() { python -c "import json,sys; print(json.load(sys.stdin)['$1'])"; }

frames=$($cli video extract-frames Inputs/clip.mov | field output_path)   # folder of frame_000001.png, ...
edited="$frames-edited"; mkdir "$edited"
for frame in "$frames"/frame_*.png; do
  out=$($cli image crop "$frame" --set top=10 --set bottom=10 | field output_path)
  mv "$out" "$edited/$(basename "$frame")"
done
cp "$frames/frames.json" "$edited/"
$cli video frames-to-video "$edited" --set audio=Inputs/clip.mov
```

Paths inside the workspace may be given absolute, as here, or workspace-relative. Each image operation writes its result to `Images/` under a new name, so the loop moves it back to the frame's own name: `frames_to_video` takes the files in name order. It reads the frame rate from `frames.json` (written by `extract_frames`), so the rebuilt clip keeps the original timing; without that file, pass `--set fps=<rate>`. Any process that takes an image works in the loop, `run extension/<id> "$frame"` included.

Put a voice or music track on a video:

```bash
python tools/modly-cli/agent.py assets import ./narration.wav
python tools/modly-cli/agent.py video add-audio Videos/scene.mp4 --set audio=Inputs/narration.wav --set mode=replace
```

`mode=mix` keeps the video's own sound under the new track. The result is as long as the video; `--set fit=shortest` stops at the shorter of the two.

Steady a shaky clip and make a small copy to share:

```bash
python tools/modly-cli/agent.py --compact run extension/video-tools/stabilize Inputs/shaky.mp4
python tools/modly-cli/agent.py --compact video to-webm Videos/shaky-stabilized-<stamp>.mp4
python tools/modly-cli/agent.py --compact video to-gif Videos/shaky-stabilized-<stamp>.mp4 --set width=480 --set fps=12
```

## Character Parts (toy figures)

These mesh operations turn one solid character into separate parts with real toy joints (ball, swivel, hinge, ball-and-swivel), strip textures back to clay, and swap or mirror single parts. Like everything else, each one writes a new file and never changes its input. A **parts file** is a GLB with one scene node per part; each node's origin is that part's pivot, and the scene's `modly_parts` extras record parents, pivots, axes and joints, so later steps (and any glTF tool) see the hierarchy.

```bash
python tools/modly-cli/agent.py mesh ops                       # all mesh ops; category "parts" is this set
python tools/modly-cli/agent.py mesh list-parts Parts/figure.glb
python tools/modly-cli/agent.py mesh to-clay Inputs/textured.glb --set color=#B8B4AC
```

| Op | What it does | Key params |
| --- | --- | --- |
| `to_clay` | Drop every texture and colour; one plain clay material. For models whose texture "colours outside the lines". | `color`, `roughness` |
| `list_parts` | Parts (faces, closed or not, bounds, centre, size) plus recorded pivots and joints. Read-only. | |
| `make_solid` | Make every part a closed solid: weld, then repair, then voxel remesh as a last resort. | `voxel_fallback`, `voxel_resolution` |
| `split_parts` | Split into separate parts by connected pieces. | `mode`, `min_faces` |
| `cut_parts` | Cut parts off at planes, cap the cuts so every part is closed. | `cuts` (list) |
| `add_joint` | Join a parent and child part with a joint built into the geometry, and record it. | `parent`, `child`, `type`, `hinge_axis`, `radius_ratio`, `clearance` |
| `replace_part` | Put another mesh in place of a part (a new head), scaled and placed to fit it. | `part`, `mesh_path`, `fit`, `anchor`, `offset` |
| `mirror_part` | Mirror a part across a plane as a new part (fix one hand, mirror it for the other). | `part`, `new_name`, `axis`, `plane` |
| `assemble_parts` | Merge several parts files or meshes into one parts file. | `parts` (list) |
| `remove_parts` | Drop parts by name. | `parts` (list) |

Coordinates are glTF: **Y up, the figure faces +Z, units as in the file** (Rodin and most generators: metres, about 1.9 tall). Read sizes with `list_parts` before choosing cut points.

**A cut** is `{"name", "from", "point", "normal", "radius", "length", "limits"}`:
- `point` and `normal` define the cut plane; the normal points **from the body into the part being cut off** (up for a head, down for a leg, outwards for an arm).
- `radius` (and `length`) only choose which pieces past the plane belong to the new part: pieces touching the plane within `radius` of `point`. Everything else past the plane stays with the body, so a hand resting on a hip is not cut off with the leg.
- `limits` is a list of extra half-spaces `{"point", "normal"}` the part must lie in, e.g. `x > 0` for the left thigh, or `y > 0.8` so an arm cut doesn't take the legs.
- `from` is the part to cut from (default the first part). Cut parents before children: arm before forearm.
- Loose islands left floating after a cut go to the side they are closest to; the result lists them in `warnings`.

**A joint** goes between a `parent` and the `child` that was cut from it, centred on the cut face (`center_on_cut`). `ball`: a ball on the child in a socket in the parent (neck). `swivel`: a peg that turns about the cut normal (waist, wrists). `hinge`: a knuckle and a separate `<name>_pin` part, turning about `hinge_axis` (elbows, knees; give an axis across the limb, roughly left-right). `ball_swivel`: a ball plus a swivel cut (shoulders, hips). `radius_ratio` (default 0.55 of the cut face's inner radius) sizes it, and `clearance` (default 4%) is the gap for printing.

Build a whole figure from one spec, check it, and pose it:

```bash
python tools/parts/build_figure.py tools/parts/examples/jonnie.json --api "$MODLY_API_URL"
blender -b -P tools/parts/render_parts.py -- <workspace>/<relative_path> /tmp/fig
blender -b -P tools/parts/render_parts.py -- <workspace>/<relative_path> /tmp/fig_pose tools/parts/examples/pose_test.json
```

`build_figure.py` runs `to_clay`, `cut_parts`, any `replace_part`/`mirror_part` steps and then each joint as `mesh/<op>` runs, and prints the final `relative_path` with its parts and joints. `examples/jonnie.json` is a full 11-part, 10-joint figure (neck, shoulders, elbows, waist, hips, knees) to copy from. The renders colour each part differently; the pose file turns parts about their pivots (`{"head": [0, 0, 30]}`, degrees), so a bad cut or a joint in the wrong place shows at once. A full 2M-face figure takes about 35 s.

### Recipes

Swap in a new head made elsewhere (Rodin, TripoSG): import it, cut the old head off, replace it, then joint it:

```bash
python tools/modly-cli/agent.py assets import ~/heads/new_head.glb
python tools/modly-cli/agent.py mesh replace-part Parts/figure_cut.glb --set part=head --set mesh_path=Inputs/new_head.glb --set fit=height --set anchor=bottom
python tools/modly-cli/agent.py mesh add-joint <result> --set parent=body --set child=head --set type=ball --set name=neck
```

`fit=height` scales the new head to the old head's height (`bbox` matches all three sizes, `none` keeps its size, `scale_factor` adjusts after). `anchor=bottom` puts its base on the neck cut. `offset=[x,y,z]` nudges it. If the new head's file is Z up, add `--set up=z`.

Better hands: cut each hand at the wrist (`normal` along the forearm), make one good hand as its own model (an image edit of the hand, then a 3D model of just that hand), `replace_part` it in, then `mesh mirror-part <file> --set part=L_hand --set new_name=R_hand`: a `new_name` that already exists is replaced in place and keeps its parent (the right forearm). Joint the wrists with `swivel` or `ball`.

A prop (sword, gun): generate it from an image as its own model, `to_clay`, then `assemble_parts` with the figure if it should ship in one file.

Refine a rough model with Direct3D-V3 (it re-sculpts the mesh from a front image, adding surface detail while keeping the shape): the model takes the image as `path` and the mesh as `--mesh`:

```bash
python tools/modly-cli/agent.py run model/direct3d-v3/refine Inputs/front.png --mesh Inputs/coarse.glb --set resolution=1024 --set target_faces=800000 --timeout 40
python tools/modly-cli/agent.py process-run wait <run_id> --timeout 40      # repeat until done
```

The front image should show the same pose as the mesh, facing the camera. The refined mesh comes back in the input's own position and size (`keep_input_frame`), so it lines up with the original. It is one solid with no texture: refine first, then cut and joint. Expect about 10 minutes on a 16 GB GPU, most of it loading.

## MCP Server

`api/mcp_server.py` offers the same surface to MCP clients over stdio: `modly_catalog`, `modly_list_assets`, `modly_import_file`, `modly_run`, `modly_run_status`, `modly_cancel_run`, and one tool per operation built from the running app's catalog (`modly_video_trim`, `modly_image_crop`, `modly_mesh_prepare_for_web`, ...). Tool results are the same run JSON as above. Every run tool takes `request_key` (same meaning as `--request-key`) and `wait_seconds`, which is capped at 45: a longer run answers with `status: running`, its `run_id` and a hint to call `modly_run_status`. `modly_list_runs` and `modly_system_status` match `process-run list` and `system status`. A refused request comes back as `{status: "refused", http_status, error: {code, message, hint}}`.

Hosts that load every tool up front can shorten the list with the `MODLY_MCP_OP_TOOLS` environment variable: `off` drops the per-operation tools (every operation stays reachable through `modly_catalog` and `modly_run`), and a list such as `video,image` keeps only those families. Unset, all of them are listed.

## Model Selection

`--model auto` uses the active model reported by `/model/status`, then validates that id against `/model/all`. Explicit `--model` values are also validated against `/model/all`. The CLI does not infer hidden capabilities from model names, labels, or string fragments.

## Legacy Compatibility

The old `/generate/*` endpoints are explicit compatibility commands:

```bash
python tools/modly-cli/agent.py legacy job <job_id>
python tools/modly-cli/agent.py legacy cancel <job_id>
python tools/modly-cli/agent.py legacy generate --image ./input.png --output ./legacy.glb
```

Legacy responses include `meta.legacy: true`. Top-level `job`, `cancel`, `models`, and `params` aliases may still parse for older scripts, but they are not the documented canonical surface.

## Developer-Only API Helpers

Headless startup helpers live under `dev`:

```bash
python tools/modly-cli/agent.py dev serve-api --print-command
python tools/modly-cli/agent.py dev ensure-server
python tools/modly-cli/agent.py dev ensure-server --start --detach
```

These commands start or inspect only the FastAPI backend. They do not imply Electron/Desktop bridge readiness, scene operation readiness, extension process execution readiness, or full workflow support. Prefer launching the official desktop app for real agent workflows.

## Experimental ComfyUI Helpers

ComfyUI orchestration is outside the canonical Modly contract and lives under `experimental`:

```bash
python tools/modly-cli/agent.py experimental comfy-image \
  --workflow Trellis2Workflow \
  --prompt "clean object render, isolated on white" \
  --comfy-output ./source.png

python tools/modly-cli/agent.py experimental generate-from-workflow \
  --workflow Trellis2-Full \
  --prompt "clean orthographic product render of a stylized robot toy" \
  --output ./export.glb
```

`experimental generate-from-workflow --workflow <name> --output <path>` treats `--output` as the final artifact location. If the ComfyUI history contains a downloadable `.glb`, `.gltf`, `.obj`, `.stl`, or `.ply`, the CLI downloads that asset directly and does not call Modly health or generation. If the workflow only produces an image, the CLI downloads that image and falls back through the canonical Modly workflow-run generation path. If no supported asset or image is found, it fails with `code: "NO_WORKFLOW_OUTPUT"`.

## Hidden Helper Aliases

The top-level `status`, `export`, and `batch` helpers remain parseable for older scripts and agent ergonomics, but root help does not present them as canonical automation primitives. Prefer `health`, `model`, `workflow-run`, `capability`, `assets`, `run`, `video`, `image` and `process-run` when documenting the supported contract.

## Batch Workflow

The hidden `batch` helper generates meshes sequentially from a directory or manifest JSON through the canonical `generate` path:

```bash
python tools/modly-cli/agent.py batch \
  --input-dir ./images \
  --output-dir ./meshes \
  --continue-on-error

python tools/modly-cli/agent.py batch \
  --manifest ./jobs.json \
  --output-dir ./meshes
```

Manifest files may be a JSON list, or an object with `jobs` or `images`. Each entry can be a string image path or an object with `image`, optional `output`, and optional `format`.

## Verification Checklist

- [ ] `python tools/modly-cli/agent.py health` returns `ok: true`.
- [ ] `python tools/modly-cli/agent.py model list` returns model entries.
- [ ] `python tools/modly-cli/agent.py generate --image <image> --output <mesh>` returns `ok: true`, `run.kind: workflowRun`, and recovery metadata.
- [ ] The reported `export_path` exists and has non-zero size when export is enabled.
- [ ] `python tools/modly-cli/agent.py workflow-run status <run_id>` can resume polling from metadata.
- [ ] `python tools/modly-cli/agent.py video probe <workspace video>` returns `ok: true` with the clip's size and duration in `status.details`.
- [ ] `python tools/modly-cli/test_agent.py` passes.
