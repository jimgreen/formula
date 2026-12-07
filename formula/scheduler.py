"""后台周期公式计算调度器与 SQLite 测点变位事件监听器。"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import resolve_db_path
from .engine import BatchCalcResult, FormulaEngine
from .sqlite_io import has_vector_changed, read_vector


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


class FormulaScheduler:
    """按周期驱动定时公式，并监听源 SQLite 测点变位自动触发 update_type=2 关联公式。"""

    def __init__(
        self,
        engine: FormulaEngine,
        *,
        tick_seconds: float = 1.0,
        event_watch_enabled: bool = True,
    ) -> None:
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

        # 事件触发（SQLite 测点变位自动监听）运行状态
        self._event_watch_enabled = bool(event_watch_enabled)
        self._event_watch_trigger_count = 0
        self._event_watch_last_at: str | None = None
        self._file_sigs: dict[str, tuple[int, int, int, int]] = {}
        self._point_values: dict[str, list[float | None]] = {}

    def start(self) -> bool:
        """启动后台周期调度与变位监听线程。"""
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

    def set_event_watch(self, enabled: bool) -> dict[str, Any]:
        """开启或关闭源 SQLite 测点变位自动监听。"""
        with self._lock:
            self._event_watch_enabled = bool(enabled)
            if not self._event_watch_enabled:
                self._file_sigs.clear()
                self._point_values.clear()
        self.engine.store.bump_revision()
        return self.status()

    def _file_signature(self, abs_path: Path) -> tuple[int, int, int, int]:
        """读取主库及 WAL 文件的 mtime_ns 与 size 构成零 SQL 变更签名。"""
        try:
            st = os.stat(abs_path)
            m1, s1 = int(st.st_mtime_ns), int(st.st_size)
        except OSError:
            m1, s1 = 0, 0
        wal = Path(f"{abs_path}-wal")
        try:
            st2 = os.stat(wal)
            m2, s2 = int(st2.st_mtime_ns), int(st2.st_size)
        except OSError:
            m2, s2 = 0, 0
        return (m1, s1, m2, s2)

    @staticmethod
    def _binding_key(b: dict[str, Any]) -> str:
        pk_str = json.dumps(b.get("pk") or {}, sort_keys=True, ensure_ascii=False)
        return f"{b['db_path']}::{b['table_name']}::{b['column_name']}::{pk_str}"

    def poll_db_changes(self, *, force_read: bool = False) -> dict[str, Any] | None:
        """检测所有触发模式 (update_type=2) 公式源测点是否变位，若变位则立即触发计算。"""
        bindings = self.engine.list_watched_trigger_bindings()
        if not bindings:
            self._file_sigs.clear()
            self._point_values.clear()
            return None

        # 去重同一物理测点（多条触发公式可能监听同一测点）
        unique_points: dict[str, dict[str, Any]] = {}
        dbs_needed: set[str] = set()
        for b in bindings:
            key = self._binding_key(b)
            if key not in unique_points:
                unique_points[key] = b
                dbs_needed.add(b["db_path"])

        # 清理不再被监听的历史缓存键
        for stale in list(self._point_values.keys()):
            if stale not in unique_points:
                self._point_values.pop(stale, None)

        changed_dbs: set[str] = set()
        new_keys = {k for k in unique_points if k not in self._point_values}
        for dbp in dbs_needed:
            try:
                abs_p = resolve_db_path(dbp, self.engine.workspace_root)
            except ValueError as exc:
                from .runtime_log import get_runtime_logger
                rlog = get_runtime_logger()
                if rlog is not None:
                    rlog.log_throttled(f"formula:watch_db:{dbp}", "WARNING", "scheduler", "watch_db_invalid", f"变位监听源库路径无效：{dbp}", cooldown_sec=120.0, exc=exc)
                continue
            sig = self._file_signature(abs_p)
            prev_sig = self._file_sigs.get(dbp)
            if force_read or prev_sig is None or sig != prev_sig:
                changed_dbs.add(dbp)
                self._file_sigs[dbp] = sig

        if not changed_dbs and not new_keys:
            return None

        changed_points: list[dict[str, Any]] = []
        for key, pt in unique_points.items():
            if pt["db_path"] not in changed_dbs and key not in new_keys:
                continue
            try:
                res = read_vector(
                    self.engine.workspace_root,
                    pt["db_path"],
                    pt["table_name"],
                    pt["pk"],
                    pt["column_name"],
                    default_value=pt.get("default_value"),
                )
                cur_vals = list(res.values)
            except Exception as exc:
                from .runtime_log import get_runtime_logger
                rlog = get_runtime_logger()
                if rlog is not None:
                    rlog.log_throttled(f"formula:watch_pt:{key}", "WARNING", "scheduler", "watch_read_failed", f"变位监听读取测点失败：{pt.get('db_path')}:{pt.get('table_name')}.{pt.get('column_name')}", cooldown_sec=60.0, exc=exc)
                continue
            prev_vals = self._point_values.get(key)
            self._point_values[key] = cur_vals
            if prev_vals is None:
                # 首次建立监听基线，不误报变位
                continue
            if has_vector_changed(prev_vals, cur_vals, tol=self.engine.change_tol):
                changed_points.append(
                    {
                        "db_path": pt["db_path"],
                        "table_name": pt["table_name"],
                        "pk": pt["pk"],
                        "column_name": pt["column_name"],
                    }
                )

        if not changed_points:
            return None

        evt = self.engine.trigger_by_events(
            points=changed_points,
            source="db_change",
            cascade=True,
            write_back=True,
            only_enabled=True,
            only_trigger_type=True,
        )
        with self._lock:
            self._event_watch_trigger_count += 1
            self._event_watch_last_at = evt.get("triggered_at")
        return evt

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                # 1. 先检查测点变位事件触发（update_type=2）
                if self._event_watch_enabled:
                    self.poll_db_changes()

                # 2. 再检查到期的周期公式（update_type=1）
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
                from .runtime_log import get_runtime_logger
                rlog = get_runtime_logger()
                if rlog is not None:
                    rlog.clear_throttle("formula:sched_loop", "公式后台调度主循环已恢复正常", log_type="scheduler", event="loop_recovered")
            except Exception as exc:
                with self._lock:
                    self._last_tick_at = _now_iso()
                    self._last_error = str(exc)
                from .runtime_log import get_runtime_logger
                rlog = get_runtime_logger()
                if rlog is not None:
                    rlog.log_throttled("formula:sched_loop", "ERROR", "scheduler", "loop_error", "公式后台调度主循环异常", cooldown_sec=60.0, exc=exc)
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
        bindings = self.engine.list_watched_trigger_bindings()
        watched_fids = {b["formula_id"] for b in bindings}
        unique_pts = {self._binding_key(b) for b in bindings}
        with self._lock:
            return {
                "running": self._running,
                "tick_seconds": self.tick_seconds,
                "cycle_count": self._cycle_count,
                "last_tick_at": self._last_tick_at,
                "last_batch": self._last_batch,
                "last_error": self._last_error,
                "event_watch": {
                    "enabled": self._event_watch_enabled,
                    "active": self._running and self._event_watch_enabled,
                    "watched_formulas": len(watched_fids),
                    "watched_points": len(unique_pts),
                    "trigger_count": self._event_watch_trigger_count,
                    "last_event_at": self._event_watch_last_at,
                },
            }
