import json
import tempfile
import unittest
from pathlib import Path

from services.process_run_store import (
    INTERRUPTED_ERROR,
    PROCESS_RUNS_FILENAME,
    ProcessRunStore,
)


def record(run_id, status="done", created_at=1.0, **extra):
    return {"run_id": run_id, "process": "video/probe", "status": status, "created_at": created_at, **extra}


class ProcessRunStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / PROCESS_RUNS_FILENAME

    def store(self, **kwargs):
        store = ProcessRunStore(**kwargs)
        store.start(lambda: self.path)
        self.addCleanup(store.stop)
        return store

    def on_disk(self):
        return json.loads(self.path.read_text(encoding="utf-8"))["runs"]

    def test_it_does_nothing_until_started(self):
        store = ProcessRunStore()
        store.save(record("a"))
        self.assertFalse(store.enabled)
        self.assertIsNone(store.get("a"))
        self.assertIsNone(store.find_by_request_key("k"))
        self.assertEqual(store.list(), [])
        self.assertFalse(self.path.exists())

    def test_a_saved_run_is_read_back_by_a_new_store(self):
        first = self.store()
        first.save(record("a", output={"relative_path": "Videos/a.mp4"}, request_key="k"))
        second = self.store()
        self.assertEqual(second.get("a")["output"], {"relative_path": "Videos/a.mp4"})
        self.assertEqual(second.find_by_request_key("k")["run_id"], "a")
        self.assertIsNone(second.find_by_request_key("other"))
        self.assertIsNone(second.get("missing"))

    def test_reads_are_copies(self):
        store = self.store()
        store.save(record("a", details={"n": 1}))
        store.get("a")["details"]["n"] = 2
        self.assertEqual(store.get("a")["details"], {"n": 1})

    def test_runs_left_unfinished_by_another_process_become_interrupted(self):
        first = self.store()
        first.save(record("pending", status="pending", created_at=1))
        first.save(record("running", status="running", created_at=2, progress=40))
        first.save(record("done", status="done", created_at=3))
        # A crash: nothing calls stop(). A new process opens the same file.
        second = ProcessRunStore()
        second.start(lambda: self.path)
        self.addCleanup(second.stop)
        for run_id in ("pending", "running"):
            stale = second.get(run_id)
            self.assertEqual(stale["status"], "interrupted")
            self.assertEqual(stale["error"], INTERRUPTED_ERROR)
            self.assertEqual(stale["error_detail"]["code"], "interrupted")
            self.assertIsNone(stale.get("finished_at"))
        self.assertEqual(second.get("running")["progress"], 40)
        self.assertEqual(second.get("done")["status"], "done")
        self.assertEqual({run["run_id"]: run["status"] for run in self.on_disk()},
                         {"pending": "interrupted", "running": "interrupted", "done": "done"})

    def test_a_graceful_stop_marks_live_runs_interrupted(self):
        store = ProcessRunStore()
        store.start(lambda: self.path)
        store.save(record("a", status="running"))
        store.save(record("b", status="done"))
        store.stop()
        self.assertEqual({run["run_id"]: run["status"] for run in self.on_disk()},
                         {"a": "interrupted", "b": "done"})
        self.assertFalse(store.enabled)

    def test_this_process_s_own_live_runs_are_not_interrupted(self):
        store = self.store()
        store.save(record("a", status="running"))
        self.assertEqual(store.get("a")["status"], "running")
        store.save(record("a", status="done"))
        self.assertEqual(store.get("a")["status"], "done")

    def test_list_is_newest_first_and_filters_by_status(self):
        store = self.store()
        store.save(record("old", created_at=1))
        store.save(record("new", created_at=3, status="error"))
        store.save(record("mid", created_at=2))
        self.assertEqual([run["run_id"] for run in store.list()], ["new", "mid", "old"])
        self.assertEqual([run["run_id"] for run in store.list(statuses=["done"])], ["mid", "old"])

    def test_the_newest_run_wins_a_shared_request_key(self):
        store = self.store()
        store.save(record("a", created_at=1, request_key="k"))
        store.save(record("b", created_at=2, request_key="k"))
        self.assertEqual(store.find_by_request_key("k")["run_id"], "b")

    def test_the_oldest_finished_runs_go_first_when_full(self):
        store = self.store(max_records=3)
        store.save(record("live", status="running", created_at=0))
        for index in range(1, 5):
            store.save(record(f"r{index}", created_at=index))
        self.assertEqual(sorted(run["run_id"] for run in store.list()), ["live", "r3", "r4"])

    def test_an_unreadable_file_is_moved_aside(self):
        self.path.write_text("{not json", encoding="utf-8")
        store = self.store()
        self.assertEqual(store.list(), [])
        self.assertEqual(len(list(self.path.parent.glob(f"{PROCESS_RUNS_FILENAME}.corrupt-*"))), 1)
        store.save(record("a"))
        self.assertEqual([run["run_id"] for run in self.on_disk()], ["a"])

    def test_bad_entries_are_skipped_and_the_rest_kept(self):
        self.path.write_text(json.dumps({"version": 1, "runs": [
            record("good"), "text", {"run_id": 5}, {"run_id": "no-status", "process": "video/probe"},
        ]}), encoding="utf-8")
        self.assertEqual([run["run_id"] for run in self.store().list()], ["good"])

    def test_records_that_cannot_be_written_as_json_are_made_safe(self):
        store = self.store()
        store.save(record("a", details={"path": Path("/x/y")}))
        self.assertEqual(store.get("a")["details"], {"path": "/x/y"})
        store.save({"status": "done"})   # no run_id: ignored
        self.assertEqual(len(store.list()), 1)

    def test_a_moved_workspace_is_followed(self):
        other = Path(self.tmp.name) / "other" / PROCESS_RUNS_FILENAME
        where = {"path": self.path}
        store = ProcessRunStore()
        store.start(lambda: where["path"])
        self.addCleanup(store.stop)
        store.save(record("first"))
        store.save(record("live", status="running", created_at=2))
        where["path"] = other
        store.save(record("second", created_at=3))
        self.assertEqual(sorted(run["run_id"] for run in store.list()), ["live", "second"])
        self.assertEqual(store.get("live")["status"], "running")
        self.assertTrue(other.exists())


if __name__ == "__main__":
    unittest.main()
