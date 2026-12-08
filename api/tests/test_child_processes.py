import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

from services.child_processes import tied_to_parent

API_DIR = Path(__file__).resolve().parents[1]

PARENT = '''import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from services.child_processes import tied_to_parent
tied = tied_to_parent() if sys.argv[2] == "tied" else {}
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **tied)
print(child.pid, flush=True)
time.sleep(60)
'''


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@unittest.skipUnless(sys.platform.startswith("linux"), "the kernel feature is Linux only")
class TiedToParentTests(unittest.TestCase):
    def spawn(self, mode: str) -> tuple[subprocess.Popen, int]:
        parent = subprocess.Popen([sys.executable, "-c", PARENT, str(API_DIR), mode],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(parent.stdout.close)
        child_pid = int(parent.stdout.readline())
        self.addCleanup(lambda: alive(child_pid) and os.kill(child_pid, signal.SIGKILL))
        return parent, child_pid

    def kill_parent(self, parent: subprocess.Popen) -> None:
        parent.send_signal(signal.SIGKILL)
        parent.wait(timeout=10)

    def test_a_tied_child_dies_when_its_parent_is_killed(self):
        parent, child_pid = self.spawn("tied")
        self.assertTrue(alive(child_pid))
        self.kill_parent(parent)
        deadline = time.monotonic() + 10
        while alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(alive(child_pid))

    def test_an_untied_child_would_have_carried_on(self):
        parent, child_pid = self.spawn("loose")
        self.kill_parent(parent)
        time.sleep(0.5)
        self.assertTrue(alive(child_pid))

    def test_the_child_still_runs_and_reports_normally(self):
        done = subprocess.run([sys.executable, "-c", "print('ok')"], capture_output=True, text=True,
                              timeout=30, **tied_to_parent())
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "ok"))


class OtherSystemsTests(unittest.TestCase):
    def test_nothing_is_added_where_it_is_not_available(self):
        from unittest.mock import patch
        import services.child_processes as child_processes
        with patch.object(child_processes, "_libc", None):
            self.assertEqual(child_processes.tied_to_parent(), {})


if __name__ == "__main__":
    unittest.main()
