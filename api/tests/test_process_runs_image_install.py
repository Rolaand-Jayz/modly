"""A headless image run never downloads anything unless the caller allowed it."""
import unittest
from types import SimpleNamespace
from unittest import mock

from routers import image
from services import process_runs


class _Requirement:
    kind = "model"

    def __init__(self, req_id: str, label: str, size: int, ready: bool = False) -> None:
        self.id = req_id
        self.label = label
        self.size = size
        self.ready = ready
        self.installs = 0

    def is_ready(self) -> bool:
        return self.ready

    def download_bytes(self) -> int:
        return self.size

    def install(self, progress) -> None:
        self.installs += 1
        progress({"percent": 50, "status": "Downloading"})
        self.ready = True


class ImageInstallTests(unittest.TestCase):
    def _run(self, requirements: list[_Requirement], payload: dict) -> process_runs.ProcessRun:
        run = process_runs.ProcessRun(run_id="r", process="image/cut")
        op = SimpleNamespace(requirements=tuple(requirements))
        with mock.patch.object(image, "_get_op", lambda _op_id: op):
            process_runs._install_image_requirements(run, "cut", payload)
        return run

    def test_missing_requirement_stops_the_run_and_says_what_it_would_fetch(self) -> None:
        runtime = _Requirement("test-runtime", "ONNX Runtime", 49_000_000)
        model = _Requirement("test-model", "BiRefNet-lite model", 200_000_000)
        for payload in ({}, {"install": False}, {"install": "true"}):
            with self.subTest(payload=payload), self.assertRaises(process_runs.ProcessRunError) as ctx:
                self._run([runtime, model], payload)
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("ONNX Runtime, BiRefNet-lite model, about 249 MB", ctx.exception.message)
            self.assertIn("install set to true", ctx.exception.message)
        self.assertEqual((runtime.installs, model.installs), (0, 0))

    def test_install_true_installs_only_what_is_missing_and_reports_progress(self) -> None:
        ready = _Requirement("test-ready", "Already here", 1, ready=True)
        missing = _Requirement("test-missing", "Model", 10)
        run = self._run([ready, missing], {"install": True})
        self.assertEqual((ready.installs, missing.installs), (0, 1))
        self.assertEqual(run.step, "Installing Model")
        # Installing fills at most the first half of the bar.
        self.assertEqual(run.progress, 25)

    def test_nothing_missing_needs_no_permission(self) -> None:
        ready = _Requirement("test-ready-2", "Already here", 1, ready=True)
        run = self._run([ready], {})
        self.assertEqual((ready.installs, run.progress, run.step), (0, 0, None))


if __name__ == "__main__":
    unittest.main()
