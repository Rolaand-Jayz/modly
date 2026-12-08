# Video Tools

A Modly process extension with two video nodes. It needs FFmpeg on PATH and downloads nothing.

| Node | What it does |
| --- | --- |
| Stabilize Video | Removes camera shake with a two-pass vid.stab run. |
| Smooth Frame Rate | Raises the frame rate by creating new in-between frames from motion. |

Results are written to `<workspace>/Videos/`. The source file is never changed.

Encoding uses the AMD GPU encoder when it works (VAAPI on Linux, AMF on Windows) and libx264 otherwise.
Stabilize needs an FFmpeg build with `libvidstab`; without it the node reports FFmpeg's error.

## Install

Copy or link this folder into Modly's extensions folder, then reload extensions.

## Headless use

```bash
python tools/modly-cli/agent.py process-run start --process extension/video-tools/stabilize --input-json '{"path": "Videos/clip.mp4", "params": {"smoothing": 20}}'
```
