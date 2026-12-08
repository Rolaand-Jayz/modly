"""Process runs kept on disk, so a run can still be read after the API restarts.

``services.process_runs`` holds live runs in memory. This store keeps the same
record (the dict a caller reads from GET /process-runs/{run_id}) in one JSON file
at the workspace root, next to the run history.

Rules, the same ones ``services.run_history`` follows:
- Writes are atomic (temp file + ``os.replace``).
- A missing file is an empty store; an unreadable one is moved aside.
- A record still pending or running in a file this process did not write it to
  was left behind by a backend that stopped mid-run: it becomes ``interrupted``.
- The store is capped; the oldest finished runs go first.
- I/O failures are logged, never raised: bookkeeping must not break a run.

The store is inert until ``start()`` gives it a path, so importing the services
(tests, tooling) never writes into a real workspace.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

PROCESS_RUNS_FILENAME = ".modly-process-runs.json"
DEFAULT_MAX_RECORDS = 500
TERMINAL_STATUSES = frozenset({"done", "error", "cancelled", "interrupted"})
INTERRUPTED_ERROR = "Interrupted: Modly stopped before this run finished"
INTERRUPTED_DETAIL = {
    "code": "interrupted",
    "message": INTERRUPTED_ERROR,
    "hint": "Nothing will finish this run. Start it again with a new request_key.",
}
_FILE_VERSION = 1


def mark_interrupted(record: dict[str, Any]) -> None:
    record["status"] = "interrupted"
    record["error"] = record.get("error") or INTERRUPTED_ERROR
    record["error_detail"] = record.get("error_detail") or dict(INTERRUPTED_DETAIL)
    # When it really stopped is unknown; finished_at stays empty rather than invented.


class ProcessRunStore:
    def __init__(self, max_records: int = DEFAULT_MAX_RECORDS) -> None:
        self.max_records = max_records
        self._lock = threading.RLock()
        self._path_provider: Optional[Callable[[], Path]] = None
        self._loaded_path: Optional[Path] = None
        self._records: dict[str, dict[str, Any]] = {}
        # Runs this process is still driving; any other unfinished record is stale.
        self._live: set[str] = set()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def start(self, path_provider: Callable[[], Path]) -> None:
        """Enable persistence. The provider is called per operation, so a relocated
        workspace is followed."""
        with self._lock:
            self._path_provider = path_provider
            self._loaded_path = None
            self._records = {}
            self._live = set()
            self._sync_path()

    def stop(self) -> None:
        """Graceful shutdown: runs still in flight will never finish."""
        with self._lock:
            if self._path_provider is None:
                return
            if self._live:
                self._sync_path()
                for run_id in self._live:
                    record = self._records.get(run_id)
                    if record is not None:
                        mark_interrupted(record)
                self._live = set()
                self._persist()
            self._path_provider = None
            self._loaded_path = None
            self._records = {}

    @property
    def enabled(self) -> bool:
        return self._path_provider is not None

    # ------------------------------------------------------------------ #
    # Writing and reading
    # ------------------------------------------------------------------ #

    def save(self, record: dict[str, Any]) -> None:
        """Insert or replace one run record (its public dict)."""
        if not self.enabled:
            return
        run_id = record.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return
        try:
            stored = json.loads(json.dumps(record, default=str))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._sync_path()
            if stored.get("status") in TERMINAL_STATUSES:
                self._live.discard(run_id)
            else:
                self._live.add(run_id)
            self._records[run_id] = stored
            self._apply_retention()
            self._persist()

    def get(self, run_id: str) -> Optional[dict[str, Any]]:
        if not self.enabled:
            return None
        with self._lock:
            self._sync_path()
            record = self._records.get(run_id)
            return copy.deepcopy(record) if record is not None else None

    def find_by_request_key(self, request_key: str) -> Optional[dict[str, Any]]:
        """The newest kept run that was started with this key."""
        if not self.enabled:
            return None
        with self._lock:
            self._sync_path()
            matching = [r for r in self._records.values() if r.get("request_key") == request_key]
            if not matching:
                return None
            return copy.deepcopy(max(matching, key=_created_at))

    def list(self, *, statuses: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
        """Every kept run, newest first."""
        if not self.enabled:
            return []
        wanted = set(statuses) if statuses else None
        with self._lock:
            self._sync_path()
            matching = [r for r in self._records.values() if wanted is None or r.get("status") in wanted]
            matching.sort(key=_created_at, reverse=True)
            return [copy.deepcopy(r) for r in matching]

    # ------------------------------------------------------------------ #
    # Internals (lock held)
    # ------------------------------------------------------------------ #

    def _sync_path(self) -> None:
        """(Re)load when the workspace path changed since the last load."""
        assert self._path_provider is not None
        path = Path(self._path_provider())
        if path == self._loaded_path:
            return
        live_records = {rid: self._records[rid] for rid in self._live if rid in self._records}
        self._loaded_path = path
        self._records = self._load(path)
        stale = False
        for run_id, record in self._records.items():
            if record.get("status") not in TERMINAL_STATUSES and run_id not in self._live:
                mark_interrupted(record)
                stale = True
        # Live runs keep being written wherever the workspace now is.
        self._records.update(live_records)
        if stale:
            self._persist()

    def _load(self, path: Path) -> dict[str, dict[str, Any]]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            print(f"[ProcessRuns] Cannot read {path}: {exc}")
            return {}
        try:
            data = json.loads(raw)
            entries = data["runs"] if isinstance(data, dict) else None
            if not isinstance(entries, list):
                raise ValueError("missing 'runs' list")
        except (ValueError, KeyError, TypeError) as exc:
            self._quarantine(path, exc)
            return {}
        records: dict[str, dict[str, Any]] = {}
        for entry in entries:
            # One bad record must not cost the whole store.
            if isinstance(entry, dict) and isinstance(entry.get("run_id"), str) \
                    and isinstance(entry.get("process"), str) and isinstance(entry.get("status"), str):
                records[entry["run_id"]] = entry
        return records

    @staticmethod
    def _quarantine(path: Path, exc: Exception) -> None:
        target = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            os.replace(path, target)
            print(f"[ProcessRuns] {path} is unreadable ({exc}); moved to {target.name}")
        except OSError as move_exc:
            print(f"[ProcessRuns] {path} is unreadable ({exc}) and could not be moved: {move_exc}")

    def _apply_retention(self) -> None:
        excess = len(self._records) - self.max_records
        if excess <= 0:
            return
        finished = sorted(
            (r for rid, r in self._records.items() if rid not in self._live),
            key=_created_at,
        )
        for record in finished[:excess]:
            del self._records[record["run_id"]]

    def _persist(self) -> None:
        path = self._loaded_path
        if path is None:
            return
        ordered = sorted(self._records.values(), key=_created_at, reverse=True)
        payload = {"version": _FILE_VERSION, "runs": ordered}
        tmp_name: Optional[str] = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
            tmp_name = None
        except OSError as exc:
            print(f"[ProcessRuns] Cannot write {path}: {exc}")
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass


def _created_at(record: dict[str, Any]) -> float:
    value = record.get("created_at")
    return float(value) if isinstance(value, (int, float)) else 0.0


process_run_store = ProcessRunStore()
