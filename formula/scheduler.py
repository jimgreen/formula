"""后台周期公式计算调度器。"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any

from .engine import BatchCalcResult, FormulaEngine


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


class FormulaScheduler:
    """按各公式配置的 update_time 周期驱动后台自动计算。"""

    def __init__(self, engine: FormulaEngine, *, tick_seconds: float = 1.0) -> None:
        self.engine = engine
        self.tick_seconds = max(0.2, float(tick_seconds))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._running = False
        self._cycle_count = 0
        self._last_tick_at: str | None = None
        self._last_batch: dict[str, Any] | None = None
        self._last_error: str = ""

    def start(self) -> bool:
        """启动后台周期调度线程。"""
        with self._lock:
            if self._running:
                return False
            self._stop_event.clear()
            self._running = True
            self._thread = threading.Thread(
                target=self._loop, name="formula-scheduler", daemon=True
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 3.0) -> bool:
        """停止后台周期调度线程。"""
        with self._lock:
            if not self._running:
                return False
            self._running = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        return True

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                batch = self.engine.calc_due(write_back=True)
                with self._lock:
                    self._cycle_count += 1
                    self._last_tick_at = _now_iso()
                    self._last_error = ""
                    if batch.total > 0:
                        self._last_batch = {
                            "total": batch.total,
                            "succeeded": batch.succeeded,
                            "failed": batch.failed,
                            "skipped": batch.skipped,
                            "duration_ms": batch.duration_ms,
                            "run_at": batch.run_at,
                        }
            except Exception as exc:
                with self._lock:
                    self._last_tick_at = _now_iso()
                    self._last_error = str(exc)
            elapsed = time.monotonic() - started
            wait_sec = max(0.05, self.tick_seconds - elapsed)
            self._stop_event.wait(wait_sec)

    def run_once(
        self,
        *,
        formula_type: int | None = None,
        target_app: str | None = None,
        write_back: bool = True,
    ) -> BatchCalcResult:
        """立即手动触发一次全量/按条件计算。"""
        batch = self.engine.calc_all(
            formula_type=formula_type,
            target_app=target_app,
            only_enabled=True,
            write_back=write_back,
        )
        with self._lock:
            self._last_tick_at = batch.run_at
            self._last_batch = {
                "total": batch.total,
                "succeeded": batch.succeeded,
                "failed": batch.failed,
                "skipped": batch.skipped,
                "duration_ms": batch.duration_ms,
                "run_at": batch.run_at,
            }
        return batch

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "tick_seconds": self.tick_seconds,
                "cycle_count": self._cycle_count,
                "last_tick_at": self._last_tick_at,
                "last_batch": self._last_batch,
                "last_error": self._last_error,
            }
