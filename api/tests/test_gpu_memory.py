import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services import gpu_memory

GIB = 1024 ** 3
MIB = 1024 * 1024


def card(root: Path, name: str, **files: str) -> None:
    device = root / name / "device"
    device.mkdir(parents=True)
    for key, value in files.items():
        (device / key).write_text(value + "\n", encoding="utf-8")


class AmdSysfsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_reads_every_amd_card_and_skips_the_rest(self):
        card(self.root, "card1", vendor="0x1002", device="0x744c",
             mem_info_vram_total=str(16 * GIB), mem_info_vram_used=str(6 * GIB))
        card(self.root, "card0", vendor="0x1002", device="0x164e", product_name="Integrated Radeon",
             mem_info_vram_total=str(512 * MIB), mem_info_vram_used=str(20 * MIB))
        card(self.root, "card2", vendor="0x10de", device="0x2684",
             mem_info_vram_total=str(24 * GIB), mem_info_vram_used="0")
        card(self.root, "card3", vendor="0x1002", device="0x7550", mem_info_vram_used="5")     # no total
        card(self.root, "card4", vendor="0x1002", mem_info_vram_total="lots", mem_info_vram_used="5")
        card(self.root, "card5", vendor="0x1002", mem_info_vram_total="0", mem_info_vram_used="0")
        (self.root / "card1-DP-1").mkdir()
        (self.root / "renderD128").mkdir()
        (self.root / "version").write_text("drm 1.1.0", encoding="utf-8")
        gpus = gpu_memory.read_amd_sysfs(self.root)
        self.assertEqual([gpu["index"] for gpu in gpus], [0, 1])
        self.assertEqual(gpus[0]["name"], "Integrated Radeon")
        self.assertEqual(gpus[1], {
            "index": 1, "vendor": "amd", "name": "AMD Radeon (744c)",
            "total_bytes": 16 * GIB, "used_bytes": 6 * GIB, "available_bytes": 10 * GIB,
            "total_gb": 16.0, "available_gb": 10.0,
        })

    def test_used_never_exceeds_total_and_the_name_has_a_fallback(self):
        card(self.root, "card0", vendor="0x1002", mem_info_vram_total="100", mem_info_vram_used="250")
        [gpu] = gpu_memory.read_amd_sysfs(self.root)
        self.assertEqual((gpu["used_bytes"], gpu["available_bytes"], gpu["name"]), (100, 0, "AMD Radeon"))

    def test_a_missing_folder_is_no_cards(self):
        self.assertEqual(gpu_memory.read_amd_sysfs(self.root / "nope"), [])


class NvidiaTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(gpu_memory, "_nvidia_missing", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_parses_names_with_commas_and_skips_garbage(self):
        gpus = gpu_memory.parse_nvidia_smi(
            "0, NVIDIA GeForce RTX 4090, 24564, 1234\n"
            "  3 ,  Quadro  RTX,   8000 Rev,B  , 49152 , 0  \n"
            "1, Tesla, [N/A], [N/A]\nnot a gpu\n2, X, 0, 0\n\n"
        )
        self.assertEqual([(gpu["index"], gpu["name"]) for gpu in gpus],
                         [(0, "NVIDIA GeForce RTX 4090"), (3, "Quadro RTX, 8000 Rev, B")])
        self.assertEqual(gpus[0]["total_bytes"], 24564 * MIB)
        self.assertEqual(gpus[0]["available_bytes"], (24564 - 1234) * MIB)
        self.assertEqual(gpus[0]["vendor"], "nvidia")

    def test_a_missing_nvidia_smi_is_remembered(self):
        with patch.object(gpu_memory.sys, "platform", "linux"), \
                patch.object(gpu_memory.subprocess, "run", side_effect=FileNotFoundError()) as run:
            self.assertEqual(gpu_memory.read_nvidia(), [])
            self.assertEqual(gpu_memory.read_nvidia(), [])
        self.assertEqual(run.call_count, 1)

    def test_a_stalled_or_failing_nvidia_smi_is_tried_again(self):
        stalled = subprocess.TimeoutExpired("nvidia-smi", 3)
        failed = subprocess.CompletedProcess([], 9, stdout="0, X, 100, 1\n", stderr="")
        good = subprocess.CompletedProcess([], 0, stdout="0, RTX 4070, 12282, 512\n", stderr="")
        with patch.object(gpu_memory.sys, "platform", "linux"), \
                patch.object(gpu_memory.subprocess, "run", side_effect=[stalled, failed, good]) as run:
            self.assertEqual(gpu_memory.read_nvidia(), [])
            self.assertEqual(gpu_memory.read_nvidia(), [])
            self.assertEqual(gpu_memory.read_nvidia()[0]["name"], "RTX 4070")
        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args.kwargs["timeout"], gpu_memory.NVIDIA_SMI_TIMEOUT)

    def test_macos_never_runs_nvidia_smi(self):
        with patch.object(gpu_memory.sys, "platform", "darwin"), patch.object(gpu_memory.subprocess, "run") as run:
            self.assertEqual(gpu_memory.read_nvidia(), [])
        run.assert_not_called()


class SampleTests(unittest.TestCase):
    def gpu(self, vendor, total_gb, index=0):
        return gpu_memory._gpu(index, vendor, f"{vendor} {total_gb}", total_gb * GIB, GIB)

    def test_primary_is_the_card_with_the_most_memory(self):
        with patch.object(gpu_memory.sys, "platform", "linux"), \
                patch.object(gpu_memory, "read_nvidia", return_value=[self.gpu("nvidia", 8)]), \
                patch.object(gpu_memory, "read_amd_sysfs", return_value=[self.gpu("amd", 1), self.gpu("amd", 16, 1)]):
            answer = gpu_memory.sample()
        self.assertEqual(len(answer["gpus"]), 3)
        self.assertEqual(answer["primary"]["name"], "amd 16")
        self.assertNotIn("note", answer)

    def test_amd_sysfs_is_only_read_on_linux(self):
        with patch.object(gpu_memory.sys, "platform", "win32"), \
                patch.object(gpu_memory, "read_nvidia", return_value=[]), \
                patch.object(gpu_memory, "read_amd_sysfs") as amd:
            answer = gpu_memory.sample()
        amd.assert_not_called()
        self.assertEqual((answer["gpus"], answer["primary"]), ([], None))
        self.assertEqual(answer["note"], gpu_memory.UNREAD_NOTE)


class LlmVramTests(unittest.TestCase):
    """The local language model's VRAM budget reads AMD cards too."""

    def setUp(self):
        from services import llm_server
        self.llm = llm_server
        patcher = patch.object(llm_server, "_vram_gb_cache", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def nvidia(self, stdout="", error=None):
        done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
        return patch.object(self.llm.subprocess, "run", side_effect=error, return_value=done)

    def test_nvidia_is_used_when_present(self):
        with self.nvidia("24564\n"), patch.object(gpu_memory, "read_amd_sysfs") as amd:
            self.assertEqual(self.llm.detect_vram_gb(), 24.0)
        amd.assert_not_called()

    def test_amd_on_linux_is_used_when_there_is_no_nvidia_card(self):
        cards = [gpu_memory._gpu(0, "amd", "igpu", 512 * MIB, 0), gpu_memory._gpu(1, "amd", "dgpu", 16 * GIB, GIB)]
        with self.nvidia(error=FileNotFoundError()), patch.object(self.llm.sys, "platform", "linux"), \
                patch.object(gpu_memory, "read_amd_sysfs", return_value=cards) as amd:
            self.assertEqual(self.llm.detect_vram_gb(), 16.0)
            self.assertEqual(self.llm.detect_vram_gb(), 16.0)
            self.assertGreater(self.llm.vram_budget_mb(), 15000)
        self.assertEqual(amd.call_count, 1)   # read once, then cached

    def test_nothing_readable_is_zero(self):
        with self.nvidia(error=FileNotFoundError()), patch.object(self.llm.sys, "platform", "win32"), \
                patch.object(gpu_memory, "read_amd_sysfs") as amd:
            self.assertEqual(self.llm.detect_vram_gb(), 0.0)
            self.assertEqual(self.llm.vram_budget_mb(), 0)
        amd.assert_not_called()
        with patch.object(self.llm, "_vram_gb_cache", None), self.nvidia(error=FileNotFoundError()), \
                patch.object(self.llm.sys, "platform", "linux"), \
                patch.object(gpu_memory, "read_amd_sysfs", side_effect=OSError("no sysfs")):
            self.assertEqual(self.llm.detect_vram_gb(), 0.0)


if __name__ == "__main__":
    unittest.main()
