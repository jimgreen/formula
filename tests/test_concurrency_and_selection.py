"""Formula SQLite 并发忙等待/重试及前端批量勾选契约回归测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from formula.sqlite_io import _connect_readwrite
from formula.store import FormulaStore


class FormulaConcurrencyAndSelectionTests(unittest.TestCase):
    def test_sqlite_busy_timeout_matches_connection_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            ext_db = ws / "ext.db"
            conn = _connect_readwrite(ext_db)
            try:
                timeout_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(timeout_ms, 15000)
            finally:
                conn.close()

            store = FormulaStore(ws / "formula.db", ws)
            sconn = store._connect()
            try:
                store_timeout_ms = sconn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(store_timeout_ms, 30000)
            finally:
                sconn.close()

    def test_store_write_tx_retries_on_transient_sqlite_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            store = FormulaStore(ws / "formula.db", ws)
            created = store.create_formula({"code": "F_RETRY", "name": "重试测试", "enabled": True})
            fid = created["id"]

            attempts = {"count": 0}
            real_connect = store._connect

            class _FlakyConn:
                """模拟前两次提交遇到 database is locked，第三次恢复正常的代理连接。"""

                def __init__(self, inner: sqlite3.Connection, should_fail: bool) -> None:
                    self._inner = inner
                    self._should_fail = should_fail

                def __enter__(self):
                    self._inner.__enter__()
                    if self._should_fail:
                        raise sqlite3.OperationalError("database is locked")
                    return self._inner

                def __exit__(self, exc_type, exc, tb):
                    return self._inner.__exit__(exc_type, exc, tb)

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            def flaky_connect():
                attempts["count"] += 1
                return _FlakyConn(real_connect(), should_fail=attempts["count"] <= 2)

            with mock.patch.object(store, "_connect", side_effect=flaky_connect), mock.patch(
                "formula.store.time.sleep", return_value=None
            ) as sleep_mock:
                updated = store.batch_set_enabled([fid], False)

            self.assertEqual(updated, 1)
            self.assertEqual(attempts["count"], 3)
            self.assertEqual(sleep_mock.call_count, 2)
            self.assertFalse(store.get_formula(fid)["enabled"])

    def test_store_write_tx_does_not_retry_non_busy_operational_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            store = FormulaStore(ws / "formula.db", ws)
            calls = {"count": 0}

            def bad_tx(conn: sqlite3.Connection):
                calls["count"] += 1
                raise sqlite3.OperationalError("no such table: missing_tbl")

            with mock.patch("formula.store.time.sleep", return_value=None) as sleep_mock:
                with self.assertRaises(sqlite3.OperationalError):
                    store._run_write_tx(bad_tx)

            self.assertEqual(calls["count"], 1)
            self.assertEqual(sleep_mock.call_count, 0)

    def test_frontend_selection_sync_and_pruning_contract(self):
        app_js = (Path(__file__).resolve().parents[1] / "formula" / "web" / "app.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("function pruneCheckedFormulasToVisible(", app_js)
        self.assertIn("function syncFormulaCheckAllState(", app_js)
        self.assertIn("chkAll.indeterminate =", app_js)
        self.assertIn("pruneCheckedFormulasToVisible(rows);", app_js)
        self.assertIn("syncFormulaCheckAllState(rows);", app_js)
        # doBatchEnable 成功后必须清空勾选集合
        batch_idx = app_js.index("const doBatchEnable = async (enabled) =>")
        batch_block = app_js[batch_idx : batch_idx + 600]
        self.assertIn("state.checkedFormulaIds.clear();", batch_block)
        # 取消全选仅取消当前可见项，与勾选对称
        chk_all_idx = app_js.index('$("#chkSelectAllDef").addEventListener("change"')
        chk_all_block = app_js[chk_all_idx : chk_all_idx + 350]
        self.assertIn("visible.forEach((f) => state.checkedFormulaIds.delete(f.id));", chk_all_block)


if __name__ == "__main__":
    unittest.main()
