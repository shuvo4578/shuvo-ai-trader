"""Serial scan scheduler: start, pause, run-once, with overlap protection."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from enum import Enum
from typing import Any, Callable

log = logging.getLogger("ai_trader.scheduler")


class SchedulerState(Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"


class ScanScheduler:
    """Runs scan cycles serially at the configured interval. A slow scan never overlaps the next."""

    def __init__(
        self,
        run_scan_fn: Callable[[], dict[str, Any]],
        get_interval_fn: Callable[[], int],
    ) -> None:
        self._run_scan = run_scan_fn
        self._get_interval = get_interval_fn
        self._state = SchedulerState.IDLE
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._scan_lock = threading.Lock()
        self._serial_owner: int | None = None
        self._last_scan_time: float | None = None
        self._next_scan_time: float | None = None
        self._current_cycle_id: str | None = None
        self._current_stage: str = ""
        self._last_result: dict[str, Any] = {}
        self._stage_info: dict[str, Any] = {}
        self._state_lock = threading.RLock()
        self._run_now = threading.Event()
        self._dashboard_state: dict[str, Any] = {}
        self._dashboard_candles: dict[str, Any] = {}
        self._management_result: dict[str, Any] = {}
        self._execution_results: list[dict[str, Any]] = []
        self._transitioning = False
        self._resume_after_transition = False
        self._state_before_transition = SchedulerState.IDLE

    @property
    def state(self) -> str:
        return self._state.value

    @property
    def last_scan_time(self) -> float | None:
        return self._last_scan_time

    @property
    def next_scan_time(self) -> float | None:
        return self._next_scan_time

    @property
    def current_stage(self) -> str:
        return self._current_stage

    @property
    def current_cycle_id(self) -> str | None:
        return self._current_cycle_id

    @property
    def last_result(self) -> dict[str, Any]:
        return self._last_result

    def start(self) -> bool:
        with self._state_lock:
            if self._state == SchedulerState.RUNNING or self._transitioning:
                return False
            if self._thread and self._thread.is_alive():
                # A stopped worker is still winding down; do not create a second one.
                return False
            self._stop_event.clear()
            self._run_now.set()
            self._state = SchedulerState.RUNNING
            self._thread = threading.Thread(target=self._loop, name="scan-scheduler", daemon=True)
            self._thread.start()
        log.info("Scheduler started")
        return True

    def pause(self) -> bool:
        with self._state_lock:
            if self._state != SchedulerState.RUNNING:
                return False
            self._state = SchedulerState.PAUSED
            self._next_scan_time = None
        log.info("Scheduler paused")
        return True

    def resume(self) -> bool:
        with self._state_lock:
            if self._state != SchedulerState.PAUSED or self._transitioning:
                return False
            self._run_now.set()
            self._state = SchedulerState.RUNNING
        log.info("Scheduler resumed")
        return True

    def stop(self) -> None:
        with self._state_lock:
            self._stop_event.set()
            self._state = SchedulerState.IDLE
            self._next_scan_time = None
            thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
        with self._state_lock:
            if self._thread is thread and thread is not None and not thread.is_alive():
                self._thread = None
        log.info("Scheduler stopped")

    def _state_snapshot(self) -> SchedulerState:
        with self._state_lock:
            return self._state

    def _transition_snapshot(self) -> bool:
        with self._state_lock:
            return self._transitioning

    def _set_next_scan_time(self, value: float | None) -> None:
        with self._state_lock:
            self._next_scan_time = value

    def _set_cycle_fields(self, cycle_id: str | None, stage: str = "") -> None:
        with self._state_lock:
            self._current_cycle_id = cycle_id
            self._current_stage = stage

    def _set_stage_info_locked(self, info: dict[str, Any]) -> None:
        with self._state_lock:
            self._stage_info = info

    def run_once(self) -> dict[str, Any]:
        """Trigger a single scan immediately and wait for it (blocking)."""
        if not self._scan_lock.acquire(blocking=False):
            return {"status": "busy", "message": "A scan is already running"}
        try:
            return self._execute_scan()
        finally:
            self._scan_lock.release()

    def trigger_scan_async(self) -> dict[str, Any]:
        """Start a one-off scan on a worker thread and return immediately.

        HTTP callers must not block for minutes on a full market scan.
        """
        if self._transitioning:
            return {"status": "blocked", "message": "Mode transition in progress; scan is paused"}
        if self._scan_lock.locked():
            return {"status": "busy", "message": "A scan is already running"}

        def _worker() -> None:
            if not self._scan_lock.acquire(blocking=False):
                return
            try:
                self._execute_scan()
            finally:
                self._scan_lock.release()

        threading.Thread(target=_worker, name="manual-scan", daemon=True).start()
        return {"status": "started", "message": "Scan started in the background"}

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "state": self._state.value,
                "transitioning": self._transitioning,
                "last_scan_time": self._last_scan_time,
                "next_scan_time": self._next_scan_time,
                "current_cycle_id": self._current_cycle_id,
                "current_stage": self._current_stage,
                "stage_info": dict(self._stage_info),
                "management_result": dict(self._management_result),
                "execution_results": list(self._execution_results),
                "interval_minutes": self._get_interval(),
            }

    def set_state(self, state: dict[str, Any], candles: dict[str, Any] | None = None) -> None:
        """Publish mid-cycle dashboard state (quotes, summaries, watchlist, candles)."""
        with self._state_lock:
            self._dashboard_state = state
            if candles:
                self._dashboard_candles = candles

    def dashboard_state(self) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._state_lock:
            return dict(self._dashboard_state), dict(self._dashboard_candles)

    def begin_mode_transition(self, wait_timeout: float = 20.0) -> None:
        """Pause scheduling and wait until an already-running scan exits."""
        deadline = time.monotonic() + max(0.0, float(wait_timeout))
        with self._state_lock:
            if self._transitioning:
                raise RuntimeError("Another mode transition is already in progress")
            self._transitioning = True
            self._state_before_transition = self._state
            self._resume_after_transition = self._state == SchedulerState.RUNNING
            self._state = SchedulerState.PAUSED
            self._next_scan_time = None
        while self._scan_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.05)
        if self._scan_lock.locked():
            self.abort_mode_transition()
            raise RuntimeError("Cannot switch mode while a scan is still running")

    def finish_mode_transition(self, resume: bool | None = None) -> None:
        with self._state_lock:
            should_resume = self._resume_after_transition if resume is None else resume
            previous_state = self._state_before_transition
            self._transitioning = False
            self._resume_after_transition = False
            self._state_before_transition = SchedulerState.IDLE
            self._next_scan_time = None
            if should_resume:
                self._state = SchedulerState.RUNNING
                self._run_now.set()
            else:
                self._state = previous_state if previous_state != SchedulerState.RUNNING else SchedulerState.PAUSED
                self._run_now.clear()

    def abort_mode_transition(self) -> None:
        """Release a failed transition without accidentally starting the scheduler."""
        with self._state_lock:
            self._transitioning = False
            self._resume_after_transition = False
            self._state = self._state_before_transition
            self._next_scan_time = None
            if self._state != SchedulerState.RUNNING:
                self._run_now.clear()
            self._state_before_transition = SchedulerState.IDLE

    def complete_mode_transition(self, resume: bool) -> None:
        """Finish a transition and optionally restore the pre-transition run state."""
        self.finish_mode_transition(resume=resume)

    def transition_active(self) -> bool:
        with self._state_lock:
            return self._transitioning

    def scan_running(self) -> bool:
        """Return whether a scan or independent management check owns the serial lock."""
        return self._scan_lock.locked()

    def try_acquire_serial_cycle(self) -> bool:
        """Reserve the serial cycle lock for a full scan or management check."""
        if self._transitioning:
            return False
        if not self._scan_lock.acquire(blocking=False):
            return False
        with self._state_lock:
            self._serial_owner = threading.get_ident()
        return True

    def release_serial_cycle(self) -> None:
        """Release the serial cycle lock, but only from the thread that owns it."""
        with self._state_lock:
            owner = self._serial_owner
            if owner is None or owner != threading.get_ident():
                return
            self._serial_owner = None
        self._scan_lock.release()

    def wait_for_scan(self, timeout: float = 20.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while self._scan_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self._scan_lock.locked()

    def is_transitioning(self) -> bool:
        with self._state_lock:
            return self._transitioning

    def set_stage(self, stage: str) -> None:
        with self._state_lock:
            self._current_stage = stage
            self._stage_info = {"stage": stage, "summary": "", "started_at": time.time()}

    def set_stage_info(self, summary: str, status: str = "running", **extra: Any) -> None:
        """Publish human-readable progress for the currently running stage."""
        with self._state_lock:
            self._stage_info = {
                "stage": self._current_stage,
                "summary": summary,
                "status": status,
                "started_at": self._stage_info.get("started_at") or time.time(),
                **extra,
            }

    def set_management_result(self, result: dict[str, Any]) -> None:
        with self._state_lock:
            self._management_result = dict(result)

    def set_execution_results(self, results: list[dict[str, Any]]) -> None:
        with self._state_lock:
            self._execution_results = [dict(item) for item in results]

    def clear_stage_after_monitor(self) -> None:
        with self._state_lock:
            if self._current_stage == "management_expert":
                self._current_stage = ""

    def _loop(self) -> None:
        # Start with a scan immediately; subsequent scans follow the configured interval.
        run_immediately = True
        while not self._stop_event.is_set():
            state = self._state_snapshot()
            if state == SchedulerState.PAUSED:
                time.sleep(0.25)
                continue

            if state != SchedulerState.RUNNING:
                time.sleep(0.25)
                continue

            if not run_immediately:
                interval_seconds = self._get_interval() * 60
                wait_start = time.time()
                self._set_next_scan_time(wait_start + interval_seconds)
                while not self._stop_event.is_set() and self._state_snapshot() == SchedulerState.RUNNING:
                    if self._run_now.is_set():
                        self._run_now.clear()
                        break
                    elapsed = time.time() - wait_start
                    if elapsed >= interval_seconds:
                        break
                    self._set_next_scan_time(wait_start + interval_seconds)
                    time.sleep(min(0.25, interval_seconds - elapsed))
                if self._stop_event.is_set():
                    break
                if self._state_snapshot() != SchedulerState.RUNNING:
                    continue

            run_immediately = False
            self._run_now.clear()
            if self._transition_snapshot():
                continue
            if self._scan_lock.acquire(blocking=False):
                try:
                    self._execute_scan()
                finally:
                    self._scan_lock.release()

    def _execute_scan(self) -> dict[str, Any]:
        self.set_execution_results([])
        cycle_id = uuid.uuid4().hex[:12]
        with self._state_lock:
            self._current_cycle_id = cycle_id
            self._current_stage = "starting"
            self._stage_info = {"stage": "starting", "summary": "Cycle started", "status": "running", "started_at": time.time()}
        log.info("Scan cycle %s starting", cycle_id)
        start = time.time()
        try:
            result = self._run_scan()
            elapsed = time.time() - start
            result["cycle_id"] = self._current_cycle_id
            result["elapsed_seconds"] = round(elapsed, 2)
            self._last_result = result
            log.info(
                "Scan cycle %s finished in %.1fs (status=%s, eligible=%s, entries=%s, mgmt=%s, errors=%s)",
                self._current_cycle_id,
                elapsed,
                result.get("status"),
                result.get("eligible_count"),
                len(result.get("entry_decisions") or []),
                len(result.get("management_actions") or []),
                len(result.get("errors") or []),
            )
        except Exception as exc:
            elapsed = time.time() - start
            result = {
                "cycle_id": self._current_cycle_id,
                "status": "error",
                "error": str(exc)[:500],
                "elapsed_seconds": round(elapsed, 2),
            }
            self._last_result = result
            log.exception("Scan cycle %s failed", self._current_cycle_id)
        finally:
            self._last_scan_time = time.time()
            self._current_stage = ""
            self._current_cycle_id = None
        return result
