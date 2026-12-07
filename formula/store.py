"""formula.db 公式定义与监视运行态持久化仓储层。"""

from __future__ import annotations

import csv
import difflib
import io
import json
import math
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import normalize_relative_db_path
from .parser import normalize_role, validate_var_name
from .rtdb_schema import sync_table_registry
from .templates import BUILTIN_FORMULA_TEMPLATES

DEFAULT_FORMULA_TYPES: list[tuple[int, str, int, str]] = [
    (1, "遥测计算", 10, "遥测点换算、加权与合成"),
    (2, "功率统计", 20, "母线、支路与机组总有功/无功统计"),
    (3, "效率与损耗", 30, "变换器效率、线损与储能充放效率"),
    (4, "状态与逻辑", 40, "越限标志、条件切换与组合状态"),
]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sys_formula_type (
    type_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    remark TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sys_formula_define (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    target_app TEXT NOT NULL DEFAULT 'scada',
    formula_type INTEGER NOT NULL DEFAULT 1,
    update_type INTEGER NOT NULL DEFAULT 1,
    update_time INTEGER NOT NULL DEFAULT 5,
    trigger_time INTEGER NOT NULL DEFAULT 0,
    compute_order INTEGER NOT NULL DEFAULT 100,
    formula_string TEXT NOT NULL DEFAULT 'y = x1',
    val_num INTEGER NOT NULL DEFAULT 2,
    enabled INTEGER NOT NULL DEFAULT 1,
    sync_qual_time INTEGER NOT NULL DEFAULT 1,
    operands_json TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (formula_type) REFERENCES sys_formula_type(type_id)
);

CREATE TABLE IF NOT EXISTS sys_formula_operand (
    formula_id INTEGER NOT NULL,
    slot_index INTEGER NOT NULL,
    var_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('read', 'write', 'readwrite')),
    db_path TEXT NOT NULL DEFAULT '',
    table_name TEXT NOT NULL DEFAULT '',
    pk_json TEXT NOT NULL DEFAULT '{}',
    column_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    default_value REAL,
    PRIMARY KEY (formula_id, slot_index),
    UNIQUE (formula_id, var_name),
    FOREIGN KEY (formula_id) REFERENCES sys_formula_define(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS formula_runtime_state (
    formula_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'idle',
    last_run_at TEXT,
    last_epoch_ms INTEGER,
    duration_ms REAL,
    prev_output REAL,
    output_value REAL,
    write_back INTEGER NOT NULL DEFAULT 0,
    operand_snapshot_json TEXT NOT NULL DEFAULT '[]',
    error_message TEXT NOT NULL DEFAULT '',
    run_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (formula_id) REFERENCES sys_formula_define(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS formula_calc_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    formula_id INTEGER NOT NULL,
    run_at TEXT NOT NULL,
    epoch_ms INTEGER NOT NULL,
    status TEXT NOT NULL,
    prev_output REAL,
    output_value REAL,
    duration_ms REAL,
    write_back INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    operand_snapshot_json TEXT NOT NULL DEFAULT '[]',
    FOREIGN KEY (formula_id) REFERENCES sys_formula_define(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS formula_version_history (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    formula_id INTEGER NOT NULL,
    version_no INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT 'engineer',
    action TEXT NOT NULL DEFAULT 'update',
    summary TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    formula_string TEXT NOT NULL,
    operands_json TEXT NOT NULL DEFAULT '[]',
    meta_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (formula_id) REFERENCES sys_formula_define(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sys_auth_user (
    username TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK(role IN ('viewer', 'engineer')),
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sys_formula_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sys_formula_template (
    template_id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_key TEXT UNIQUE,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '遥测计算',
    target_app TEXT NOT NULL DEFAULT 'scada',
    update_type INTEGER NOT NULL DEFAULT 1,
    update_time INTEGER NOT NULL DEFAULT 5,
    compute_order INTEGER NOT NULL DEFAULT 50,
    sync_qual_time INTEGER NOT NULL DEFAULT 1,
    formula_string TEXT NOT NULL,
    operands_json TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    is_builtin INTEGER NOT NULL DEFAULT 0,
    author TEXT NOT NULL DEFAULT 'system',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sys_audit_log (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    epoch_ms INTEGER NOT NULL,
    actor TEXT NOT NULL DEFAULT 'engineer',
    role TEXT NOT NULL DEFAULT 'engineer',
    action TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT '',
    target_id TEXT NOT NULL DEFAULT '',
    target_name TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'ok',
    client_ip TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sys_ai_session (
    session_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'default',
    title TEXT NOT NULL DEFAULT '新会话',
    model TEXT NOT NULL DEFAULT 'deepseek-chat',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sys_ai_message (
    msg_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    reasoning TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    tool_call_id TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sys_ai_session(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_formula_define_type ON sys_formula_define(formula_type, compute_order, id);
CREATE INDEX IF NOT EXISTS idx_formula_define_app ON sys_formula_define(target_app, enabled, compute_order);
CREATE INDEX IF NOT EXISTS idx_formula_history_fid_time ON formula_calc_history(formula_id, epoch_ms DESC);
CREATE INDEX IF NOT EXISTS idx_formula_history_time ON formula_calc_history(epoch_ms DESC);
CREATE INDEX IF NOT EXISTS idx_formula_history_perf ON formula_calc_history(history_id DESC, formula_id, duration_ms, status, run_at);
CREATE INDEX IF NOT EXISTS idx_formula_history_fid_hid ON formula_calc_history(formula_id, history_id DESC);
CREATE INDEX IF NOT EXISTS idx_formula_version_fid_no ON formula_version_history(formula_id, version_no DESC);
CREATE INDEX IF NOT EXISTS idx_audit_log_time ON sys_audit_log(epoch_ms DESC, audit_id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_log_action ON sys_audit_log(action, epoch_ms DESC);
CREATE INDEX IF NOT EXISTS idx_ai_message_sid ON sys_ai_message(session_id, msg_id ASC);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _default_var_name(slot_index: int, role: str) -> str:
    if slot_index == 1 and role in ("write", "readwrite"):
        return "y"
    return f"x{slot_index - 1}" if slot_index > 1 else f"v{slot_index}"


class FormulaStore:
    """formula.db SQLite 仓储封装。"""

    def __init__(
        self,
        formula_db: Path,
        workspace_root: Path,
        *,
        history_limit_per_formula: int = 500,
    ) -> None:
        self.formula_db = Path(formula_db).resolve()
        self.workspace_root = Path(workspace_root).resolve()
        self.history_limit_per_formula = max(20, int(history_limit_per_formula))
        self._rev_lock = threading.Lock()
        self._ai_write_lock = threading.RLock()
        self._perf_cache_lock = threading.Lock()
        self._perf_cache: dict[tuple[float | None, int, str], tuple[int, float, dict[str, Any]]] = {}
        self._revision: int = 1
        self.initialize()

    @property
    def revision(self) -> int:
        with self._rev_lock:
            return self._revision

    def bump_revision(self) -> int:
        with self._rev_lock:
            self._revision += 1
            return self._revision

    def _connect(self) -> sqlite3.Connection:
        self.formula_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.formula_db), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 20000")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _migrate_operand_table_if_needed(self, conn: sqlite3.Connection) -> None:
        """无损迁移旧版 sys_formula_operand（补充 var_name 并升级角色为 read/write/readwrite）。"""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='sys_formula_operand'"
        ).fetchone()
        if row is None:
            return
        ddl = row["sql"] or ""
        cols = {c[1] for c in conn.execute("PRAGMA table_info(sys_formula_operand)").fetchall()}
        if "var_name" in cols and "'readwrite'" in ddl:
            return

        old_rows = conn.execute("SELECT * FROM sys_formula_operand ORDER BY formula_id, slot_index").fetchall()
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with conn:
                conn.execute("ALTER TABLE sys_formula_operand RENAME TO _sys_formula_operand_old")
                conn.execute(
                    """
                    CREATE TABLE sys_formula_operand (
                        formula_id INTEGER NOT NULL,
                        slot_index INTEGER NOT NULL,
                        var_name TEXT NOT NULL,
                        role TEXT NOT NULL CHECK(role IN ('read', 'write', 'readwrite')),
                        db_path TEXT NOT NULL DEFAULT '',
                        table_name TEXT NOT NULL DEFAULT '',
                        pk_json TEXT NOT NULL DEFAULT '{}',
                        column_name TEXT NOT NULL DEFAULT '',
                        display_name TEXT NOT NULL DEFAULT '',
                        default_value REAL,
                        PRIMARY KEY (formula_id, slot_index),
                        UNIQUE (formula_id, var_name),
                        FOREIGN KEY (formula_id) REFERENCES sys_formula_define(id) ON DELETE CASCADE
                    )
                    """
                )
                migrated_by_fid: dict[int, list[dict[str, Any]]] = {}
                for r in old_rows:
                    fid = r["formula_id"]
                    slot = int(r["slot_index"])
                    new_role = normalize_role(r["role"], default="write" if slot == 1 else "read")
                    raw_name = r["var_name"] if "var_name" in cols else ""
                    vname = str(raw_name or "").strip() or _default_var_name(slot, new_role)
                    conn.execute(
                        """
                        INSERT INTO sys_formula_operand(
                            formula_id, slot_index, var_name, role, db_path, table_name,
                            pk_json, column_name, display_name, default_value
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            fid,
                            slot,
                            vname,
                            new_role,
                            r["db_path"],
                            r["table_name"],
                            r["pk_json"],
                            r["column_name"],
                            r["display_name"],
                            r["default_value"],
                        ),
                    )
                    migrated_by_fid.setdefault(fid, []).append(
                        {
                            "slot_index": slot,
                            "var_name": vname,
                            "role": new_role,
                            "db_path": r["db_path"],
                            "table_name": r["table_name"],
                            "pk": json.loads(r["pk_json"] or "{}"),
                            "column_name": r["column_name"],
                            "display_name": r["display_name"],
                            "default_value": r["default_value"],
                        }
                    )
                for fid, ops in migrated_by_fid.items():
                    conn.execute(
                        "UPDATE sys_formula_define SET operands_json = ? WHERE id = ?",
                        (json.dumps(ops, ensure_ascii=False), fid),
                    )
                # 将旧的默认样例 '$1 = $2' 同步为 'y = x1'（仅当操作数确实是默认 y/x1 时）
                conn.execute(
                    "UPDATE sys_formula_define SET formula_string = 'y = x1' WHERE TRIM(formula_string) = '$1 = $2'"
                )
                conn.execute("DROP TABLE _sys_formula_operand_old")
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_ai_tables_if_needed(self, conn: sqlite3.Connection) -> None:
        """无损迁移 AI 会话与消息表，补齐多人隔离 owner_id 与指令轮次 turn_id。"""
        sess_cols = {c[1] for c in conn.execute("PRAGMA table_info(sys_ai_session)").fetchall()}
        msg_cols = {c[1] for c in conn.execute("PRAGMA table_info(sys_ai_message)").fetchall()}
        with conn:
            if "owner_id" not in sess_cols:
                conn.execute("ALTER TABLE sys_ai_session ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'default'")
            if "turn_id" not in msg_cols:
                conn.execute("ALTER TABLE sys_ai_message ADD COLUMN turn_id TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_session_owner ON sys_ai_session(owner_id, updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_message_turn ON sys_ai_message(turn_id, msg_id ASC)"
            )

    def initialize(self) -> None:
        """初始化表结构、WAL 日志模式、默认分类、旧库迁移与 RTDB 结构登记。"""
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA_SQL)
            self._migrate_operand_table_if_needed(conn)
            self._migrate_ai_tables_if_needed(conn)
            now = _now_iso()
            with conn:
                cnt = conn.execute("SELECT COUNT(*) FROM sys_formula_type").fetchone()[0]
                if cnt == 0:
                    conn.executemany(
                        """
                        INSERT INTO sys_formula_type(type_id, name, sort_order, remark, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        [(tid, name, order, remark, now, now) for tid, name, order, remark in DEFAULT_FORMULA_TYPES],
                    )
                self._ensure_builtin_templates_tx(conn, now)
                sync_table_registry(
                    conn,
                    self.formula_db,
                    "sys_formula_type",
                    "公式分类表",
                    {"type_id": "分类号", "name": "分类名称", "sort_order": "排序", "remark": "备注"},
                )
                sync_table_registry(
                    conn,
                    self.formula_db,
                    "sys_formula_define",
                    "公式定义表",
                    {
                        "id": "ID",
                        "code": "英文标识",
                        "name": "中文名称",
                        "target_app": "目标应用",
                        "formula_type": "公式分类",
                        "update_type": "更新类型",
                        "update_time": "更新周期(s)",
                        "trigger_time": "触发周期(s)",
                        "compute_order": "优先级",
                        "formula_string": "Python公式代码",
                        "val_num": "变量个数",
                        "enabled": "启用状态",
                        "sync_qual_time": "联动更新质量与时标",
                    },
                )
                sync_table_registry(
                    conn,
                    self.formula_db,
                    "sys_formula_operand",
                    "公式变量映射表",
                    {
                        "formula_id": "公式ID",
                        "slot_index": "顺序号",
                        "var_name": "变量名",
                        "role": "角色(read/write/readwrite)",
                        "db_path": "数据库相对路径",
                        "table_name": "表名",
                        "pk_json": "行主键定位",
                        "column_name": "字段名",
                        "display_name": "显示名称",
                        "default_value": "缺省值",
                    },
                )
                sync_table_registry(
                    conn,
                    self.formula_db,
                    "formula_runtime_state",
                    "公式运行监视状态表",
                )
                sync_table_registry(
                    conn,
                    self.formula_db,
                    "formula_calc_history",
                    "公式计算历史记录表",
                )
        finally:
            conn.close()

    # -------------------- 公式分类管理 --------------------

    def list_types(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT t.type_id, t.name, t.sort_order, t.remark, t.created_at, t.updated_at,
                       COUNT(f.id) AS formula_count,
                       SUM(CASE WHEN f.enabled = 1 THEN 1 ELSE 0 END) AS enabled_count
                FROM sys_formula_type t
                LEFT JOIN sys_formula_define f ON f.formula_type = t.type_id
                GROUP BY t.type_id
                ORDER BY t.sort_order ASC, t.type_id ASC
                """
            ).fetchall()
            return [
                {
                    "type_id": r["type_id"],
                    "name": r["name"],
                    "sort_order": r["sort_order"],
                    "remark": r["remark"],
                    "formula_count": r["formula_count"],
                    "enabled_count": r["enabled_count"] or 0,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]
        finally:
            conn.close()

    def create_type(self, name: str, sort_order: int | None = None, remark: str = "") -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("分类名称不能为空")
        now = _now_iso()
        conn = self._connect()
        try:
            with conn:
                next_id = (
                    conn.execute("SELECT COALESCE(MAX(type_id), 0) + 1 FROM sys_formula_type").fetchone()[0]
                )
                order = int(sort_order) if sort_order is not None else next_id * 10
                conn.execute(
                    """
                    INSERT INTO sys_formula_type(type_id, name, sort_order, remark, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (next_id, clean_name, order, remark.strip(), now, now),
                )
            return {
                "type_id": next_id,
                "name": clean_name,
                "sort_order": order,
                "remark": remark.strip(),
                "formula_count": 0,
                "enabled_count": 0,
                "created_at": now,
                "updated_at": now,
            }
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"分类名称已存在: {clean_name}") from exc
        finally:
            conn.close()

    def update_type(
        self,
        type_id: int,
        *,
        name: str | None = None,
        sort_order: int | None = None,
        remark: str | None = None,
    ) -> dict[str, Any]:
        conn = self._connect()
        try:
            cur_row = conn.execute(
                "SELECT * FROM sys_formula_type WHERE type_id = ?", (type_id,)
            ).fetchone()
            if cur_row is None:
                raise KeyError(f"公式分类不存在: {type_id}")
            new_name = cur_row["name"] if name is None else name.strip()
            if not new_name:
                raise ValueError("分类名称不能为空")
            new_order = cur_row["sort_order"] if sort_order is None else int(sort_order)
            new_remark = cur_row["remark"] if remark is None else remark.strip()
            now = _now_iso()
            with conn:
                conn.execute(
                    """
                    UPDATE sys_formula_type
                    SET name = ?, sort_order = ?, remark = ?, updated_at = ?
                    WHERE type_id = ?
                    """,
                    (new_name, new_order, new_remark, now, type_id),
                )
            return next(t for t in self.list_types() if t["type_id"] == type_id)
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"分类名称已存在: {name}") from exc
        finally:
            conn.close()

    def delete_type(self, type_id: int) -> None:
        conn = self._connect()
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM sys_formula_define WHERE formula_type = ?", (type_id,)
            ).fetchone()[0]
            if cnt > 0:
                raise ValueError(f"该分类下仍有 {cnt} 条公式，请先清空或迁移后再删除")
            with conn:
                cur = conn.execute("DELETE FROM sys_formula_type WHERE type_id = ?", (type_id,))
                if cur.rowcount == 0:
                    raise KeyError(f"公式分类不存在: {type_id}")
        finally:
            conn.close()

    def clear_type_formulas(self, type_id: int) -> int:
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    "DELETE FROM sys_formula_define WHERE formula_type = ?", (type_id,)
                )
                removed = cur.rowcount
        finally:
            conn.close()
        self.bump_revision()
        return removed

    # -------------------- 变量映射标准化与校验 --------------------

    def _normalize_operands(self, operands: list[dict[str, Any]], val_num: int | None = None) -> list[dict[str, Any]]:
        if not operands:
            count = max(1, int(val_num or 2))
            return [
                {
                    "slot_index": idx,
                    "var_name": _default_var_name(idx, "write" if idx == 1 else "read"),
                    "role": "write" if idx == 1 else "read",
                    "db_path": "",
                    "table_name": "",
                    "pk": {},
                    "column_name": "",
                    "display_name": "",
                    "default_value": None,
                }
                for idx in range(1, count + 1)
            ]

        normalized: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        ordered = sorted(
            enumerate(operands, start=1),
            key=lambda pair: int(pair[1].get("slot_index") or pair[0]),
        )
        for new_slot, (_, item) in enumerate(ordered, start=1):
            role = normalize_role(item.get("role"), default="write" if new_slot == 1 else "read")
            raw_vname = str(item.get("var_name") or "").strip()
            if not raw_vname:
                raw_vname = _default_var_name(new_slot, role)
            ok_name, err_name = validate_var_name(raw_vname)
            if not ok_name:
                raise ValueError(err_name)
            if raw_vname in seen_names:
                raise ValueError(f"变量名重复: '{raw_vname}'")
            seen_names.add(raw_vname)

            raw_db = str(item.get("db_path") or "").strip()
            rel_db = normalize_relative_db_path(raw_db, self.workspace_root) if raw_db else ""
            pk = item.get("pk")
            if pk is None and "pk_json" in item:
                pk_raw = item["pk_json"]
                pk = json.loads(pk_raw) if isinstance(pk_raw, str) and pk_raw else {}
            if pk is None:
                pk = {}
            if not isinstance(pk, dict):
                raise ValueError(f"变量 '{raw_vname}' 主键定位必须为对象")
            dval = item.get("default_value")
            dval_num = None if (dval == "" or dval is None) else float(dval)

            normalized.append(
                {
                    "slot_index": new_slot,
                    "var_name": raw_vname,
                    "role": role,
                    "db_path": rel_db,
                    "table_name": str(item.get("table_name") or "").strip(),
                    "pk": pk,
                    "column_name": str(item.get("column_name") or "").strip(),
                    "display_name": str(item.get("display_name") or "").strip(),
                    "default_value": dval_num,
                }
            )
        return normalized

    def _hydrate_formula_rows(
        self, conn: sqlite3.Connection, rows: list[sqlite3.Row]
    ) -> list[dict[str, Any]]:
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)

        op_rows = conn.execute(
            f"""
            SELECT * FROM sys_formula_operand
            WHERE formula_id IN ({placeholders})
            ORDER BY formula_id ASC, slot_index ASC
            """,
            ids,
        ).fetchall()
        ops_by_fid: dict[int, list[dict[str, Any]]] = {fid: [] for fid in ids}
        for op in op_rows:
            ops_by_fid[op["formula_id"]].append(
                {
                    "slot_index": op["slot_index"],
                    "var_name": op["var_name"],
                    "role": op["role"],
                    "db_path": op["db_path"],
                    "table_name": op["table_name"],
                    "pk": json.loads(op["pk_json"] or "{}"),
                    "column_name": op["column_name"],
                    "display_name": op["display_name"],
                    "default_value": op["default_value"],
                }
            )

        rt_rows = conn.execute(
            f"SELECT * FROM formula_runtime_state WHERE formula_id IN ({placeholders})", ids
        ).fetchall()
        rt_by_fid = {r["formula_id"]: r for r in rt_rows}

        type_rows = conn.execute("SELECT type_id, name FROM sys_formula_type").fetchall()
        type_names = {r["type_id"]: r["name"] for r in type_rows}

        result: list[dict[str, Any]] = []
        for r in rows:
            fid = r["id"]
            rt = rt_by_fid.get(fid)
            runtime_info = (
                {
                    "status": "disabled" if not r["enabled"] else rt["status"],
                    "last_run_at": rt["last_run_at"],
                    "last_epoch_ms": rt["last_epoch_ms"],
                    "duration_ms": rt["duration_ms"],
                    "prev_output": rt["prev_output"],
                    "output_value": rt["output_value"],
                    "write_back": bool(rt["write_back"]),
                    "operand_snapshot": json.loads(rt["operand_snapshot_json"] or "[]"),
                    "error_message": rt["error_message"],
                    "run_count": rt["run_count"],
                    "error_count": rt["error_count"],
                }
                if rt is not None
                else {
                    "status": "disabled" if not r["enabled"] else "idle",
                    "last_run_at": None,
                    "last_epoch_ms": None,
                    "duration_ms": None,
                    "prev_output": None,
                    "output_value": None,
                    "write_back": False,
                    "operand_snapshot": [],
                    "error_message": "",
                    "run_count": 0,
                    "error_count": 0,
                }
            )
            result.append(
                {
                    "id": fid,
                    "code": r["code"],
                    "name": r["name"],
                    "target_app": r["target_app"],
                    "formula_type": r["formula_type"],
                    "formula_type_name": type_names.get(r["formula_type"], f"未定义({r['formula_type']})"),
                    "update_type": r["update_type"],
                    "update_time": r["update_time"],
                    "trigger_time": r["trigger_time"],
                    "compute_order": r["compute_order"],
                    "formula_string": r["formula_string"],
                    "val_num": r["val_num"],
                    "enabled": bool(r["enabled"]),
                    "sync_qual_time": bool(r["sync_qual_time"]),
                    "description": r["description"],
                    "operands": ops_by_fid.get(fid, []),
                    "runtime": runtime_info,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
            )
        return result

    # -------------------- 公式定义 CRUD --------------------

    def list_formulas(
        self,
        *,
        formula_type: int | None = None,
        target_app: str | None = None,
        enabled: bool | None = None,
        search: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if formula_type is not None:
            clauses.append("formula_type = ?")
            params.append(int(formula_type))
        if target_app:
            clauses.append("target_app = ?")
            params.append(target_app.strip())
        if enabled is not None:
            clauses.append("enabled = ?")
            params.append(1 if enabled else 0)
        kw = (search or "").strip()
        if kw:
            clauses.append("(code LIKE ? OR name LIKE ? OR formula_string LIKE ? OR target_app LIKE ?)")
            like = f"%{kw}%"
            params.extend([like, like, like, like])

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM sys_formula_define{where_sql} ORDER BY compute_order ASC, id ASC",
                params,
            ).fetchall()
            return self._hydrate_formula_rows(conn, rows)
        finally:
            conn.close()

    def get_formula(self, formula_id: int) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sys_formula_define WHERE id = ?", (formula_id,)
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_formula_rows(conn, [row])[0]
        finally:
            conn.close()

    def get_formula_by_code(self, code: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sys_formula_define WHERE code = ?", (code.strip(),)
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_formula_rows(conn, [row])[0]
        finally:
            conn.close()

    def create_formula(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        conn = self._connect()
        try:
            code = str(payload.get("code") or "").strip()
            if not code:
                next_seq = (
                    conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM sys_formula_define").fetchone()[0]
                )
                code = f"FORMULA_{next_seq:04d}"
            name = str(payload.get("name") or "新建公式").strip() or "新建公式"
            target_app = str(payload.get("target_app") or "scada").strip() or "scada"
            formula_type = int(payload.get("formula_type") or 1)
            update_type = int(payload.get("update_type", 1))
            update_time = max(1, int(payload.get("update_time", 5)))
            trigger_time = max(0, int(payload.get("trigger_time", 0)))
            compute_order = int(payload.get("compute_order", 100))
            formula_string = str(payload.get("formula_string") or "y = x1").strip()
            enabled = 1 if payload.get("enabled", True) else 0
            sync_qual_time = 1 if payload.get("sync_qual_time", True) else 0
            description = str(payload.get("description") or "").strip()

            operands = self._normalize_operands(
                payload.get("operands") or [], payload.get("val_num")
            )
            val_num = len(operands)

            with conn:
                t_exists = conn.execute(
                    "SELECT 1 FROM sys_formula_type WHERE type_id = ?", (formula_type,)
                ).fetchone()
                if t_exists is None:
                    first_type = conn.execute(
                        "SELECT type_id FROM sys_formula_type ORDER BY sort_order, type_id LIMIT 1"
                    ).fetchone()
                    if first_type is None:
                        raise ValueError("尚无可用的公式分类，请先创建分类")
                    formula_type = first_type[0]

                cur = conn.execute(
                    """
                    INSERT INTO sys_formula_define(
                        code, name, target_app, formula_type, update_type, update_time,
                        trigger_time, compute_order, formula_string, val_num, enabled,
                        sync_qual_time, operands_json, description, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        code,
                        name,
                        target_app,
                        formula_type,
                        update_type,
                        update_time,
                        trigger_time,
                        compute_order,
                        formula_string,
                        val_num,
                        enabled,
                        sync_qual_time,
                        json.dumps(operands, ensure_ascii=False),
                        description,
                        now,
                        now,
                    ),
                )
                fid = int(cur.lastrowid)
                self._replace_operands_tx(conn, fid, operands)
                meta_snap = {
                    "target_app": target_app,
                    "formula_type": formula_type,
                    "update_type": update_type,
                    "update_time": update_time,
                    "trigger_time": trigger_time,
                    "compute_order": compute_order,
                    "enabled": bool(enabled),
                    "sync_qual_time": bool(sync_qual_time),
                    "description": description,
                }
                self._insert_version_tx(
                    conn,
                    formula_id=fid,
                    code=code,
                    name=name,
                    formula_string=formula_string,
                    operands=operands,
                    meta=meta_snap,
                    author=str(payload.get("_author") or "engineer"),
                    action="create",
                    summary=str(payload.get("_version_summary") or "创建公式"),
                    created_at=now,
                )
            created = self.get_formula(fid)
            assert created is not None
            return created
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"公式英文标识 code 已存在或变量名冲突: {payload.get('code')}") from exc
        finally:
            conn.close()

    def _replace_operands_tx(
        self, conn: sqlite3.Connection, formula_id: int, operands: list[dict[str, Any]]
    ) -> None:
        conn.execute("DELETE FROM sys_formula_operand WHERE formula_id = ?", (formula_id,))
        conn.executemany(
            """
            INSERT INTO sys_formula_operand(
                formula_id, slot_index, var_name, role, db_path, table_name,
                pk_json, column_name, display_name, default_value
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    formula_id,
                    op["slot_index"],
                    op["var_name"],
                    op["role"],
                    op["db_path"],
                    op["table_name"],
                    json.dumps(op["pk"], ensure_ascii=False),
                    op["column_name"],
                    op["display_name"],
                    op["default_value"],
                )
                for op in operands
            ],
        )

    def update_formula(self, formula_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        existing = self.get_formula(formula_id)
        if existing is None:
            raise KeyError(f"公式不存在: {formula_id}")

        code = str(payload.get("code", existing["code"])).strip()
        if not code:
            raise ValueError("英文标识 code 不能为空")
        name = str(payload.get("name", existing["name"])).strip()
        if not name:
            raise ValueError("公式名称不能为空")
        target_app = str(payload.get("target_app", existing["target_app"])).strip() or "scada"
        formula_type = int(payload.get("formula_type", existing["formula_type"]))
        update_type = int(payload.get("update_type", existing["update_type"]))
        update_time = max(1, int(payload.get("update_time", existing["update_time"])))
        trigger_time = max(0, int(payload.get("trigger_time", existing["trigger_time"])))
        compute_order = int(payload.get("compute_order", existing["compute_order"]))
        formula_string = str(payload.get("formula_string", existing["formula_string"])).strip()
        enabled = 1 if payload.get("enabled", existing["enabled"]) else 0
        sync_qual_time = 1 if payload.get("sync_qual_time", existing["sync_qual_time"]) else 0
        description = str(payload.get("description", existing["description"])).strip()

        raw_operands = payload["operands"] if "operands" in payload else existing["operands"]
        operands = self._normalize_operands(raw_operands, payload.get("val_num"))
        val_num = len(operands)

        now = _now_iso()
        author = str(payload.get("_author") or "engineer")
        version_action = str(payload.get("_version_action") or "update")
        custom_summary = str(payload.get("_version_summary") or "")
        old_meta = {
            "target_app": existing["target_app"],
            "formula_type": existing["formula_type"],
            "update_type": existing["update_type"],
            "update_time": existing["update_time"],
            "trigger_time": existing["trigger_time"],
            "compute_order": existing["compute_order"],
            "enabled": bool(existing["enabled"]),
            "sync_qual_time": bool(existing["sync_qual_time"]),
            "description": existing["description"],
        }
        new_meta = {
            "target_app": target_app,
            "formula_type": formula_type,
            "update_type": update_type,
            "update_time": update_time,
            "trigger_time": trigger_time,
            "compute_order": compute_order,
            "enabled": bool(enabled),
            "sync_qual_time": bool(sync_qual_time),
            "description": description,
        }
        changed_parts = self._describe_formula_changes(
            existing,
            {"code": code, "name": name, "formula_string": formula_string, "operands": operands, **new_meta},
        )
        conn = self._connect()
        try:
            with conn:
                # 若老版本库中的公式尚无任何快照，先补录一版修改前基线快照，保证首次修改即可对比与回滚
                if changed_parts or version_action == "rollback":
                    ver_cnt = conn.execute(
                        "SELECT COUNT(*) FROM formula_version_history WHERE formula_id = ?",
                        (formula_id,),
                    ).fetchone()[0]
                    if ver_cnt == 0:
                        self._insert_version_tx(
                            conn,
                            formula_id=formula_id,
                            code=existing["code"],
                            name=existing["name"],
                            formula_string=existing["formula_string"],
                            operands=existing["operands"],
                            meta=old_meta,
                            author="system",
                            action="baseline",
                            summary="历史基线快照",
                            created_at=existing["updated_at"] or existing["created_at"] or now,
                        )
                conn.execute(
                    """
                    UPDATE sys_formula_define
                    SET code=?, name=?, target_app=?, formula_type=?, update_type=?,
                        update_time=?, trigger_time=?, compute_order=?, formula_string=?,
                        val_num=?, enabled=?, sync_qual_time=?, operands_json=?,
                        description=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        code,
                        name,
                        target_app,
                        formula_type,
                        update_type,
                        update_time,
                        trigger_time,
                        compute_order,
                        formula_string,
                        val_num,
                        enabled,
                        sync_qual_time,
                        json.dumps(operands, ensure_ascii=False),
                        description,
                        now,
                        formula_id,
                    ),
                )
                self._replace_operands_tx(conn, formula_id, operands)
                if changed_parts or version_action == "rollback":
                    summary = custom_summary or ("；".join(changed_parts) if changed_parts else "保存更新")
                    self._insert_version_tx(
                        conn,
                        formula_id=formula_id,
                        code=code,
                        name=name,
                        formula_string=formula_string,
                        operands=operands,
                        meta=new_meta,
                        author=author,
                        action=version_action,
                        summary=summary,
                        created_at=now,
                    )
            updated = self.get_formula(formula_id)
            assert updated is not None
            return updated
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"公式英文标识 code 冲突或分类无效: {code}") from exc
        finally:
            conn.close()

    def copy_formula(self, formula_id: int) -> dict[str, Any]:
        src = self.get_formula(formula_id)
        if src is None:
            raise KeyError(f"公式不存在: {formula_id}")
        base_code = f"{src['code']}_copy"
        code = base_code
        suffix = 2
        while self.get_formula_by_code(code) is not None:
            code = f"{base_code}{suffix}"
            suffix += 1
        return self.create_formula(
            {
                "code": code,
                "name": f"{src['name']} (副本)",
                "target_app": src["target_app"],
                "formula_type": src["formula_type"],
                "update_type": src["update_type"],
                "update_time": src["update_time"],
                "trigger_time": src["trigger_time"],
                "compute_order": src["compute_order"] + 1,
                "formula_string": src["formula_string"],
                "val_num": src["val_num"],
                "enabled": False,
                "sync_qual_time": src["sync_qual_time"],
                "description": src["description"],
                "operands": src["operands"],
            }
        )

    def delete_formula(self, formula_id: int) -> None:
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute("DELETE FROM sys_formula_define WHERE id = ?", (formula_id,))
                if cur.rowcount == 0:
                    raise KeyError(f"公式不存在: {formula_id}")
        finally:
            conn.close()
        self.bump_revision()

    def batch_set_enabled(self, formula_ids: list[int], enabled: bool) -> int:
        if not formula_ids:
            return 0
        now = _now_iso()
        placeholders = ",".join("?" for _ in formula_ids)
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    f"UPDATE sys_formula_define SET enabled = ?, updated_at = ? WHERE id IN ({placeholders})",
                    [1 if enabled else 0, now, *formula_ids],
                )
                count = cur.rowcount
        finally:
            conn.close()
        if count > 0:
            self.bump_revision()
        return count

    def export_bundle(self) -> dict[str, Any]:
        return {
            "version": 2,
            "exported_at": _now_iso(),
            "types": [
                {
                    "type_id": t["type_id"],
                    "name": t["name"],
                    "sort_order": t["sort_order"],
                    "remark": t["remark"],
                }
                for t in self.list_types()
            ],
            "formulas": [
                {
                    "code": f["code"],
                    "name": f["name"],
                    "target_app": f["target_app"],
                    "formula_type": f["formula_type"],
                    "update_type": f["update_type"],
                    "update_time": f["update_time"],
                    "trigger_time": f["trigger_time"],
                    "compute_order": f["compute_order"],
                    "formula_string": f["formula_string"],
                    "val_num": f["val_num"],
                    "enabled": f["enabled"],
                    "sync_qual_time": f["sync_qual_time"],
                    "description": f["description"],
                    "operands": f["operands"],
                }
                for f in self.list_formulas()
            ],
        }

    def import_bundle(self, bundle: dict[str, Any], *, overwrite: bool = False) -> dict[str, int]:
        types_added = 0
        created = 0
        updated = 0
        skipped = 0

        existing_types = {t["name"]: t["type_id"] for t in self.list_types()}
        type_id_remap: dict[int, int] = {}
        for item in bundle.get("types") or []:
            tname = str(item.get("name") or "").strip()
            old_tid = int(item.get("type_id") or 0)
            if not tname:
                continue
            if tname in existing_types:
                type_id_remap[old_tid] = existing_types[tname]
            else:
                new_t = self.create_type(
                    tname,
                    sort_order=item.get("sort_order"),
                    remark=str(item.get("remark") or ""),
                )
                existing_types[tname] = new_t["type_id"]
                type_id_remap[old_tid] = new_t["type_id"]
                types_added += 1

        for f in bundle.get("formulas") or []:
            payload = dict(f)
            orig_tid = int(payload.get("formula_type") or 1)
            if orig_tid in type_id_remap:
                payload["formula_type"] = type_id_remap[orig_tid]
            code = str(payload.get("code") or "").strip()
            existing = self.get_formula_by_code(code) if code else None
            if existing is not None:
                if overwrite:
                    self.update_formula(existing["id"], payload)
                    updated += 1
                else:
                    skipped += 1
            else:
                self.create_formula(payload)
                created += 1

        return {
            "types_added": types_added,
            "created": created,
            "updated": updated,
            "skipped": skipped,
        }

    # -------------------- 运行态与监视历史 --------------------

    @staticmethod
    def _compact_snapshot_for_history(
        operand_snapshot: list[dict[str, Any]], max_items: int = 64
    ) -> str:
        """为历史表生成紧凑快照 JSON，防止大向量（千行级）导致历史表写放大。"""
        compact: list[dict[str, Any]] = []
        for s in operand_snapshot:
            vb = s.get("values_before") or []
            va = s.get("values_after") or []
            row_labels = s.get("row_labels") or []
            compact.append(
                {
                    "slot_index": s.get("slot_index"),
                    "var_name": s.get("var_name"),
                    "role": s.get("role"),
                    "count": s.get("count", len(va) or len(vb)),
                    "value_before": s.get("value_before"),
                    "value_after": s.get("value_after"),
                    "values_before": vb[:max_items],
                    "values_after": va[:max_items],
                    "row_labels": row_labels[:max_items],
                    "changed": bool(s.get("changed", False)),
                    "written": bool(s.get("written", False)),
                    "updated_rows": int(s.get("updated_rows", 0) or 0),
                    "unchanged_rows": int(s.get("unchanged_rows", 0) or 0),
                    "ok": bool(s.get("ok", True)),
                    "error": s.get("error", ""),
                }
            )
        return json.dumps(compact, ensure_ascii=False)

    def record_calc_results_batch(
        self,
        records: list[dict[str, Any]],
        *,
        skip_redundant_noop_history: bool = False,
    ) -> None:
        """在单个 SQLite 事务内批量落库运行态与历史记录，大幅降低周期调度 I/O 写盘次数。"""
        if not records:
            return
        conn = self._connect()
        try:
            with conn:
                fids_to_prune: set[int] = set()
                for rec in records:
                    fid = int(rec["formula_id"])
                    status = str(rec["status"])
                    run_at = str(rec["run_at"])
                    epoch_ms = self._normalize_epoch_ms(rec["epoch_ms"]) or int(time.time() * 1000)
                    duration_ms = round(float(rec["duration_ms"]), 3)
                    prev_output = rec.get("prev_output")
                    output_value = rec.get("output_value")
                    write_back = bool(rec.get("write_back", False))
                    error_message = str(rec.get("error_message") or "")
                    operand_snapshot = list(rec.get("operand_snapshot") or [])
                    is_err = 1 if status == "error" else 0

                    # 运行态快照限制单向量保存上限（前 256 行）兼顾向量对照检视与高性能
                    rt_compact: list[dict[str, Any]] = []
                    for s in operand_snapshot:
                        item = dict(s)
                        for k in ("values_before", "values_after", "row_labels", "pks"):
                            seq = item.get(k)
                            if isinstance(seq, list) and len(seq) > 256:
                                item[k] = seq[:256]
                        rt_compact.append(item)
                    rt_snap_json = json.dumps(rt_compact, ensure_ascii=False)

                    prev_state = None
                    if skip_redundant_noop_history and not write_back and not is_err:
                        prev_state = conn.execute(
                            "SELECT status, output_value, run_count FROM formula_runtime_state WHERE formula_id = ?",
                            (fid,),
                        ).fetchone()

                    conn.execute(
                        """
                        INSERT INTO formula_runtime_state(
                            formula_id, status, last_run_at, last_epoch_ms, duration_ms,
                            prev_output, output_value, write_back, operand_snapshot_json,
                            error_message, run_count, error_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                        ON CONFLICT(formula_id) DO UPDATE SET
                            status = excluded.status,
                            last_run_at = excluded.last_run_at,
                            last_epoch_ms = excluded.last_epoch_ms,
                            duration_ms = excluded.duration_ms,
                            prev_output = excluded.prev_output,
                            output_value = excluded.output_value,
                            write_back = excluded.write_back,
                            operand_snapshot_json = excluded.operand_snapshot_json,
                            error_message = excluded.error_message,
                            run_count = formula_runtime_state.run_count + 1,
                            error_count = formula_runtime_state.error_count + excluded.error_count
                        """,
                        (
                            fid,
                            status,
                            run_at,
                            epoch_ms,
                            duration_ms,
                            prev_output,
                            output_value,
                            1 if write_back else 0,
                            rt_snap_json,
                            error_message,
                            is_err,
                        ),
                    )

                    # 可选历史降噪：连续相同无变化状态时跳过冗余历史行
                    if (
                        skip_redundant_noop_history
                        and prev_state is not None
                        and prev_state["status"] == status
                        and prev_state["output_value"] == output_value
                        and int(prev_state["run_count"] or 0) % 10 != 0
                    ):
                        continue

                    hist_snap_json = self._compact_snapshot_for_history(operand_snapshot, max_items=64)
                    conn.execute(
                        """
                        INSERT INTO formula_calc_history(
                            formula_id, run_at, epoch_ms, status, prev_output,
                            output_value, duration_ms, write_back, error_message, operand_snapshot_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            fid,
                            run_at,
                            epoch_ms,
                            status,
                            prev_output,
                            output_value,
                            duration_ms,
                            1 if write_back else 0,
                            error_message,
                            hist_snap_json,
                        ),
                    )
                    rc_row = conn.execute(
                        "SELECT run_count FROM formula_runtime_state WHERE formula_id = ?", (fid,)
                    ).fetchone()
                    if rc_row is not None and int(rc_row["run_count"] or 0) % 50 == 0:
                        fids_to_prune.add(fid)

                for fid in fids_to_prune:
                    cutoff_row = conn.execute(
                        """
                        SELECT history_id FROM formula_calc_history
                        WHERE formula_id = ?
                        ORDER BY history_id DESC
                        LIMIT 1 OFFSET ?
                        """,
                        (fid, self.history_limit_per_formula),
                    ).fetchone()
                    if cutoff_row is not None:
                        conn.execute(
                            "DELETE FROM formula_calc_history WHERE formula_id = ? AND history_id <= ?",
                            (fid, int(cutoff_row["history_id"])),
                        )
        finally:
            conn.close()
        self.bump_revision()

    def record_calc_result(
        self,
        *,
        formula_id: int,
        status: str,
        run_at: str,
        epoch_ms: int,
        duration_ms: float,
        prev_output: float | None,
        output_value: float | None,
        write_back: bool,
        operand_snapshot: list[dict[str, Any]],
        error_message: str = "",
    ) -> None:
        self.record_calc_results_batch(
            [
                {
                    "formula_id": formula_id,
                    "status": status,
                    "run_at": run_at,
                    "epoch_ms": epoch_ms,
                    "duration_ms": duration_ms,
                    "prev_output": prev_output,
                    "output_value": output_value,
                    "write_back": write_back,
                    "operand_snapshot": operand_snapshot,
                    "error_message": error_message,
                }
            ]
        )

    def get_formula_history(self, formula_id: int, limit: int = 120) -> list[dict[str, Any]]:
        limit = min(max(1, int(limit)), 1000)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT history_id, formula_id, run_at, epoch_ms, status,
                       prev_output, output_value, duration_ms, write_back,
                       error_message, operand_snapshot_json
                FROM formula_calc_history
                WHERE formula_id = ?
                ORDER BY history_id DESC
                LIMIT ?
                """,
                (formula_id, limit),
            ).fetchall()
            return [
                {
                    "history_id": r["history_id"],
                    "formula_id": r["formula_id"],
                    "run_at": r["run_at"],
                    "epoch_ms": self._normalize_epoch_ms(r["epoch_ms"]),
                    "status": r["status"],
                    "prev_output": r["prev_output"],
                    "output_value": r["output_value"],
                    "duration_ms": r["duration_ms"],
                    "write_back": bool(r["write_back"]),
                    "error_message": r["error_message"],
                    "operand_snapshot": json.loads(r["operand_snapshot_json"] or "[]"),
                }
                for r in reversed(rows)
            ]
        finally:
            conn.close()

    def get_recent_logs(self, limit: int = 100, status: str = "") -> list[dict[str, Any]]:
        limit = min(max(1, int(limit)), 500)
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("h.status = ?")
            params.append(status)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT h.history_id, h.formula_id, f.code, f.name, f.target_app,
                       h.run_at, h.epoch_ms, h.status, h.prev_output, h.output_value,
                       h.duration_ms, h.write_back, h.error_message
                FROM formula_calc_history h
                JOIN sys_formula_define f ON f.id = h.formula_id
                {where_sql}
                ORDER BY h.history_id DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def clear_history(self, formula_id: int | None = None) -> int:
        conn = self._connect()
        try:
            with conn:
                if formula_id is None:
                    cur = conn.execute("DELETE FROM formula_calc_history")
                else:
                    cur = conn.execute(
                        "DELETE FROM formula_calc_history WHERE formula_id = ?", (formula_id,)
                    )
                removed = cur.rowcount
        finally:
            conn.close()
        self.bump_revision()
        return removed

    def list_target_apps(self) -> list[str]:
        defaults = ["scada", "pas", "agc", "fes", "model", "simulator", "public"]
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT target_app FROM sys_formula_define WHERE target_app != '' ORDER BY target_app"
            ).fetchall()
            seen = list(defaults)
            for r in rows:
                val = r[0]
                if val not in seen:
                    seen.append(val)
            return seen
        finally:
            conn.close()

    # -------------------- 公式版本快照、差异对比与回滚 --------------------

    @staticmethod
    def _describe_formula_changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
        """对比公式修改前后差异，生成简洁中文变更摘要。"""
        parts: list[str] = []
        if (old.get("formula_string") or "") != (new.get("formula_string") or ""):
            old_lines = (old.get("formula_string") or "").splitlines()
            new_lines = (new.get("formula_string") or "").splitlines()
            added = 0
            removed = 0
            for line in difflib.unified_diff(old_lines, new_lines, lineterm="", n=0):
                if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
                    continue
                if line.startswith("+"):
                    added += 1
                elif line.startswith("-"):
                    removed += 1
            parts.append(f"代码变更 (+{added}/-{removed}行)")
        if json.dumps(old.get("operands") or [], sort_keys=True, ensure_ascii=False) != json.dumps(
            new.get("operands") or [], sort_keys=True, ensure_ascii=False
        ):
            parts.append(f"变量绑定 ({len(old.get('operands') or [])}→{len(new.get('operands') or [])})")
        for key, label in (
            ("code", "标识"),
            ("name", "名称"),
            ("target_app", "应用"),
            ("formula_type", "分类"),
            ("update_type", "触发方式"),
            ("update_time", "周期"),
            ("compute_order", "优先级"),
            ("enabled", "启停"),
            ("sync_qual_time", "质量位联动"),
            ("description", "说明"),
        ):
            if old.get(key) != new.get(key):
                parts.append(f"{label}变更")
        return parts

    def _insert_version_tx(
        self,
        conn: sqlite3.Connection,
        *,
        formula_id: int,
        code: str,
        name: str,
        formula_string: str,
        operands: list[dict[str, Any]],
        meta: dict[str, Any],
        author: str,
        action: str,
        summary: str,
        created_at: str,
        max_versions: int = 100,
    ) -> int:
        next_no = (
            conn.execute(
                "SELECT COALESCE(MAX(version_no), 0) + 1 FROM formula_version_history WHERE formula_id = ?",
                (formula_id,),
            ).fetchone()[0]
        )
        cur = conn.execute(
            """
            INSERT INTO formula_version_history(
                formula_id, version_no, created_at, author, action, summary,
                code, name, formula_string, operands_json, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                formula_id,
                int(next_no),
                created_at,
                author or "engineer",
                action or "update",
                summary or "",
                code,
                name,
                formula_string,
                json.dumps(operands, ensure_ascii=False),
                json.dumps(meta, ensure_ascii=False),
            ),
        )
        conn.execute(
            """
            DELETE FROM formula_version_history
            WHERE formula_id = ?
              AND version_id NOT IN (
                  SELECT version_id FROM formula_version_history
                  WHERE formula_id = ?
                  ORDER BY version_no DESC
                  LIMIT ?
              )
            """,
            (formula_id, formula_id, max_versions),
        )
        return int(cur.lastrowid)

    def _hydrate_version_row(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "version_id": r["version_id"],
            "formula_id": r["formula_id"],
            "version_no": r["version_no"],
            "created_at": r["created_at"],
            "author": r["author"],
            "action": r["action"],
            "summary": r["summary"],
            "code": r["code"],
            "name": r["name"],
            "formula_string": r["formula_string"],
            "operands": json.loads(r["operands_json"] or "[]"),
            "meta": json.loads(r["meta_json"] or "{}"),
        }

    def list_formula_versions(self, formula_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """获取指定公式的历史版本快照列表（按版本号倒序）；若老公式无记录则自动生成基线版本。"""
        formula = self.get_formula(formula_id)
        if formula is None:
            raise KeyError(f"公式不存在: {formula_id}")
        limit = min(max(1, int(limit)), 200)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM formula_version_history
                WHERE formula_id = ?
                ORDER BY version_no DESC
                LIMIT ?
                """,
                (formula_id, limit),
            ).fetchall()
            if not rows:
                with conn:
                    self._insert_version_tx(
                        conn,
                        formula_id=formula_id,
                        code=formula["code"],
                        name=formula["name"],
                        formula_string=formula["formula_string"],
                        operands=formula["operands"],
                        meta={
                            "target_app": formula["target_app"],
                            "formula_type": formula["formula_type"],
                            "update_type": formula["update_type"],
                            "update_time": formula["update_time"],
                            "trigger_time": formula["trigger_time"],
                            "compute_order": formula["compute_order"],
                            "enabled": bool(formula["enabled"]),
                            "sync_qual_time": bool(formula["sync_qual_time"]),
                            "description": formula["description"],
                        },
                        author="system",
                        action="baseline",
                        summary="初始基线版本",
                        created_at=formula["updated_at"] or formula["created_at"] or _now_iso(),
                    )
                rows = conn.execute(
                    """
                    SELECT * FROM formula_version_history
                    WHERE formula_id = ?
                    ORDER BY version_no DESC
                    LIMIT ?
                    """,
                    (formula_id, limit),
                ).fetchall()
            return [self._hydrate_version_row(r) for r in rows]
        finally:
            conn.close()

    def get_formula_version(self, formula_id: int, version_id: int) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM formula_version_history WHERE formula_id = ? AND version_id = ?",
                (formula_id, version_id),
            ).fetchone()
            return self._hydrate_version_row(row) if row is not None else None
        finally:
            conn.close()

    def diff_formula_versions(
        self,
        formula_id: int,
        *,
        from_version_id: int,
        to_version_id: int | None = None,
    ) -> dict[str, Any]:
        """对比历史版本与目标版本（默认对比当前生效公式）的代码行级差异及属性/变量变更。"""
        current = self.get_formula(formula_id)
        if current is None:
            raise KeyError(f"公式不存在: {formula_id}")
        from_ver = self.get_formula_version(formula_id, from_version_id)
        if from_ver is None:
            raise KeyError(f"历史版本不存在: {from_version_id}")

        if to_version_id is not None:
            to_ver = self.get_formula_version(formula_id, to_version_id)
            if to_ver is None:
                raise KeyError(f"目标版本不存在: {to_version_id}")
            to_label = f"v{to_ver['version_no']}"
            to_code_str = to_ver["formula_string"]
            to_ops = to_ver["operands"]
            to_meta = {"code": to_ver["code"], "name": to_ver["name"], **to_ver["meta"]}
        else:
            to_ver = None
            to_label = "当前生效版本"
            to_code_str = current["formula_string"]
            to_ops = current["operands"]
            to_meta = {
                "code": current["code"],
                "name": current["name"],
                "target_app": current["target_app"],
                "formula_type": current["formula_type"],
                "update_type": current["update_type"],
                "update_time": current["update_time"],
                "trigger_time": current["trigger_time"],
                "compute_order": current["compute_order"],
                "enabled": bool(current["enabled"]),
                "sync_qual_time": bool(current["sync_qual_time"]),
                "description": current["description"],
            }

        from_meta = {"code": from_ver["code"], "name": from_ver["name"], **from_ver["meta"]}
        old_lines = (from_ver["formula_string"] or "").splitlines()
        new_lines = (to_code_str or "").splitlines()

        matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
        diff_lines: list[dict[str, Any]] = []
        added_cnt = 0
        removed_cnt = 0
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for k in range(i2 - i1):
                    diff_lines.append(
                        {"type": "ctx", "old_no": i1 + k + 1, "new_no": j1 + k + 1, "text": old_lines[i1 + k]}
                    )
            elif tag == "delete":
                for i in range(i1, i2):
                    removed_cnt += 1
                    diff_lines.append({"type": "del", "old_no": i + 1, "new_no": None, "text": old_lines[i]})
            elif tag == "insert":
                for j in range(j1, j2):
                    added_cnt += 1
                    diff_lines.append({"type": "add", "old_no": None, "new_no": j + 1, "text": new_lines[j]})
            elif tag == "replace":
                for i in range(i1, i2):
                    removed_cnt += 1
                    diff_lines.append({"type": "del", "old_no": i + 1, "new_no": None, "text": old_lines[i]})
                for j in range(j1, j2):
                    added_cnt += 1
                    diff_lines.append({"type": "add", "old_no": None, "new_no": j + 1, "text": new_lines[j]})

        # 变量绑定差异
        from_op_map = {op.get("var_name"): op for op in from_ver["operands"]}
        to_op_map = {op.get("var_name"): op for op in to_ops}
        all_vnames = list(dict.fromkeys([*from_op_map.keys(), *to_op_map.keys()]))
        operand_changes: list[dict[str, Any]] = []
        for vn in all_vnames:
            o1 = from_op_map.get(vn)
            o2 = to_op_map.get(vn)
            if o1 is None:
                operand_changes.append({"var_name": vn, "change": "added", "before": None, "after": o2})
            elif o2 is None:
                operand_changes.append({"var_name": vn, "change": "removed", "before": o1, "after": None})
            elif json.dumps(o1, sort_keys=True, ensure_ascii=False) != json.dumps(
                o2, sort_keys=True, ensure_ascii=False
            ):
                operand_changes.append({"var_name": vn, "change": "modified", "before": o1, "after": o2})

        # 元数据字段差异
        meta_changes: list[dict[str, Any]] = []
        for key, label in (
            ("code", "英文标识"),
            ("name", "公式名称"),
            ("target_app", "目标应用"),
            ("formula_type", "分类ID"),
            ("update_type", "触发方式"),
            ("update_time", "周期(s)"),
            ("compute_order", "优先级"),
            ("enabled", "启用"),
            ("sync_qual_time", "质量位联动"),
            ("description", "描述"),
        ):
            if from_meta.get(key) != to_meta.get(key):
                meta_changes.append(
                    {"field": key, "label": label, "before": from_meta.get(key), "after": to_meta.get(key)}
                )

        return {
            "formula_id": formula_id,
            "from_version": from_ver,
            "to_version": to_ver,
            "from_label": f"v{from_ver['version_no']}",
            "to_label": to_label,
            "code_diff": diff_lines,
            "added_lines": added_cnt,
            "removed_lines": removed_cnt,
            "operand_changes": operand_changes,
            "meta_changes": meta_changes,
            "has_changes": bool(added_cnt or removed_cnt or operand_changes or meta_changes),
        }

    def rollback_formula_version(
        self, formula_id: int, version_id: int, *, author: str = "engineer"
    ) -> dict[str, Any]:
        """将公式一键回滚到指定历史版本，并生成一条新的 rollback 版本记录。"""
        current = self.get_formula(formula_id)
        if current is None:
            raise KeyError(f"公式不存在: {formula_id}")
        target = self.get_formula_version(formula_id, version_id)
        if target is None:
            raise KeyError(f"历史版本不存在: {version_id}")

        meta = target.get("meta") or {}
        # 若历史 code 与当前其他公式冲突，保留当前 code 避免唯一索引冲突
        desired_code = target["code"]
        if desired_code != current["code"]:
            conflict = self.get_formula_by_code(desired_code)
            if conflict is not None and conflict["id"] != formula_id:
                desired_code = current["code"]

        payload = {
            "code": desired_code,
            "name": target["name"],
            "target_app": meta.get("target_app", current["target_app"]),
            "formula_type": meta.get("formula_type", current["formula_type"]),
            "update_type": meta.get("update_type", current["update_type"]),
            "update_time": meta.get("update_time", current["update_time"]),
            "trigger_time": meta.get("trigger_time", current["trigger_time"]),
            "compute_order": meta.get("compute_order", current["compute_order"]),
            "formula_string": target["formula_string"],
            "enabled": meta.get("enabled", current["enabled"]),
            "sync_qual_time": meta.get("sync_qual_time", current["sync_qual_time"]),
            "description": meta.get("description", current["description"]),
            "operands": target["operands"],
            "_author": author,
            "_version_action": "rollback",
            "_version_summary": f"回滚至 v{target['version_no']}",
        }
        updated = self.update_formula(formula_id, payload)
        self.bump_revision()
        return updated

    # -------------------- 系统配置与计算性能统计 --------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT setting_value FROM sys_formula_settings WHERE setting_key = ?", (key,)
            ).fetchone()
            return str(row["setting_value"]) if row is not None else default
        finally:
            conn.close()

    def set_setting(self, key: str, value: str) -> None:
        now = _now_iso()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO sys_formula_settings(setting_key, setting_value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(setting_key) DO UPDATE SET
                        setting_value = excluded.setting_value,
                        updated_at = excluded.updated_at
                    """,
                    (key, str(value), now),
                )
        finally:
            conn.close()

    def get_slow_threshold_ms(self) -> float:
        raw = self.get_setting("slow_threshold_ms", "50.0")
        try:
            val = float(raw) if raw is not None else 50.0
            return max(0.5, min(60000.0, val))
        except (TypeError, ValueError):
            return 50.0

    def set_slow_threshold_ms(self, threshold_ms: float) -> float:
        val = max(0.5, min(60000.0, float(threshold_ms)))
        self.set_setting("slow_threshold_ms", f"{val:.2f}")
        self.bump_revision()
        return round(val, 2)

    @staticmethod
    def _percentile(sorted_vals: list[float], pct: float) -> float:
        if not sorted_vals:
            return 0.0
        if len(sorted_vals) == 1:
            return sorted_vals[0]
        rank = (len(sorted_vals) - 1) * pct
        lo = int(math.floor(rank))
        hi = min(len(sorted_vals) - 1, lo + 1)
        frac = rank - lo
        return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac

    def get_performance_stats(
        self,
        *,
        threshold_ms: float | None = None,
        limit: int = 100,
        sort_by: str = "p95_ms",
        max_samples: int = 5000,
    ) -> dict[str, Any]:
        """聚合全站公式的计算耗时统计（走覆盖索引 + 最近样本上限 + 版本化短缓存，避免全表扫大 JSON 页）。"""
        thr = self.get_slow_threshold_ms() if threshold_ms is None else max(0.5, float(threshold_ms))
        safe_limit = max(1, int(limit))
        cache_key = (round(thr, 3), safe_limit, str(sort_by))
        cur_rev = self.revision
        now = time.monotonic()
        with self._perf_cache_lock:
            cached = self._perf_cache.get(cache_key)
            if cached is not None and cached[0] == cur_rev and (now - cached[1]) < 1.5:
                return {
                    "summary": dict(cached[2]["summary"]),
                    "items": [dict(x) for x in cached[2]["items"]],
                }

        formulas = self.list_formulas()
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT formula_id, duration_ms, status, run_at
                FROM formula_calc_history
                WHERE duration_ms IS NOT NULL
                ORDER BY history_id DESC
                LIMIT ?
                """,
                (max(500, int(max_samples)),),
            ).fetchall()
        finally:
            conn.close()

        samples_by_fid: dict[int, list[float]] = {}
        err_by_fid: dict[int, int] = {}
        last_at_by_fid: dict[int, str] = {}
        last_ms_by_fid: dict[int, float] = {}
        for r in rows:
            fid = int(r["formula_id"])
            dur = float(r["duration_ms"])
            samples_by_fid.setdefault(fid, []).append(dur)
            if r["status"] == "error":
                err_by_fid[fid] = err_by_fid.get(fid, 0) + 1
            if fid not in last_at_by_fid:
                last_at_by_fid[fid] = r["run_at"]
                last_ms_by_fid[fid] = dur

        items: list[dict[str, Any]] = []
        all_samples: list[float] = []
        slow_formula_count = 0
        total_slow_runs = 0
        for f in formulas:
            fid = f["id"]
            durs = samples_by_fid.get(fid) or []
            if not durs and f["runtime"].get("duration_ms") is not None:
                durs = [float(f["runtime"]["duration_ms"])]
            all_samples.extend(durs)
            cnt = len(durs)
            if cnt > 0:
                s_sorted = sorted(durs)
                avg_ms = sum(durs) / cnt
                p50_ms = self._percentile(s_sorted, 0.50)
                p95_ms = self._percentile(s_sorted, 0.95)
                max_ms = s_sorted[-1]
                min_ms = s_sorted[0]
                slow_cnt = sum(1 for v in durs if v >= thr)
                slow_rate = (slow_cnt / cnt) * 100.0
                last_ms = last_ms_by_fid.get(fid, durs[0])
                is_slow = (p95_ms >= thr) or (last_ms >= thr)
            else:
                avg_ms = p50_ms = p95_ms = max_ms = min_ms = 0.0
                slow_cnt = 0
                slow_rate = 0.0
                last_ms = None
                is_slow = False

            if is_slow:
                slow_formula_count += 1
            total_slow_runs += slow_cnt

            items.append(
                {
                    "formula_id": fid,
                    "code": f["code"],
                    "name": f["name"],
                    "target_app": f["target_app"],
                    "formula_type_name": f["formula_type_name"],
                    "enabled": f["enabled"],
                    "update_type": f["update_type"],
                    "sample_count": cnt,
                    "error_count": err_by_fid.get(fid, 0),
                    "avg_ms": round(avg_ms, 3),
                    "p50_ms": round(p50_ms, 3),
                    "p95_ms": round(p95_ms, 3),
                    "max_ms": round(max_ms, 3),
                    "min_ms": round(min_ms, 3),
                    "last_ms": round(last_ms, 3) if last_ms is not None else None,
                    "slow_count": slow_cnt,
                    "slow_rate": round(slow_rate, 1),
                    "is_slow": is_slow,
                    "last_run_at": last_at_by_fid.get(fid) or f["runtime"].get("last_run_at"),
                }
            )

        valid_sort = {"p95_ms", "max_ms", "avg_ms", "slow_count", "last_ms", "sample_count"}
        sort_key = sort_by if sort_by in valid_sort else "p95_ms"
        items.sort(
            key=lambda x: (
                1 if x["is_slow"] else 0,
                float(x[sort_key] or 0.0),
                float(x["max_ms"] or 0.0),
            ),
            reverse=True,
        )
        all_sorted = sorted(all_samples)
        summary = {
            "threshold_ms": round(thr, 2),
            "total_formulas": len(formulas),
            "sampled_formulas": sum(1 for x in items if x["sample_count"] > 0),
            "slow_formulas": slow_formula_count,
            "total_samples": len(all_samples),
            "total_slow_runs": total_slow_runs,
            "global_avg_ms": round(sum(all_samples) / len(all_samples), 3) if all_samples else 0.0,
            "global_p95_ms": round(self._percentile(all_sorted, 0.95), 3) if all_sorted else 0.0,
            "global_max_ms": round(all_sorted[-1], 3) if all_sorted else 0.0,
        }
        result = {"summary": summary, "items": items[:safe_limit]}
        with self._perf_cache_lock:
            if len(self._perf_cache) > 32:
                self._perf_cache.clear()
            self._perf_cache[cache_key] = (
                cur_rev,
                time.monotonic(),
                {"summary": dict(summary), "items": [dict(x) for x in result["items"]]},
            )
        return result


    # -------------------- 常用公式模板库管理 --------------------

    def _ensure_builtin_templates_tx(self, conn: sqlite3.Connection, now: str) -> None:
        """幂等初始化内置高频公式模板（已有模板键不覆盖用户自定义）。"""
        for tpl in BUILTIN_FORMULA_TEMPLATES:
            key = tpl["template_key"]
            exists = conn.execute(
                "SELECT 1 FROM sys_formula_template WHERE template_key = ?", (key,)
            ).fetchone()
            if exists is not None:
                continue
            conn.execute(
                """
                INSERT INTO sys_formula_template(
                    template_key, name, category, target_app, update_type, update_time,
                    compute_order, sync_qual_time, formula_string, operands_json,
                    description, is_builtin, author, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'system', ?, ?)
                """,
                (
                    key,
                    tpl["name"],
                    tpl["category"],
                    tpl["target_app"],
                    int(tpl["update_type"]),
                    int(tpl["update_time"]),
                    int(tpl["compute_order"]),
                    1 if tpl.get("sync_qual_time", True) else 0,
                    tpl["formula_string"],
                    json.dumps(tpl["operands"], ensure_ascii=False),
                    tpl["description"],
                    now,
                    now,
                ),
            )

    @staticmethod
    def _hydrate_template_row(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "template_id": r["template_id"],
            "template_key": r["template_key"] or "",
            "name": r["name"],
            "category": r["category"],
            "target_app": r["target_app"],
            "update_type": r["update_type"],
            "update_time": r["update_time"],
            "compute_order": r["compute_order"],
            "sync_qual_time": bool(r["sync_qual_time"]),
            "formula_string": r["formula_string"],
            "operands": json.loads(r["operands_json"] or "[]"),
            "description": r["description"],
            "is_builtin": bool(r["is_builtin"]),
            "author": r["author"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def list_templates(self, *, category: str = "", search: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if category and category != "all":
            clauses.append("category = ?")
            params.append(category)
        if search.strip():
            kw = f"%{search.strip()}%"
            clauses.append("(name LIKE ? OR description LIKE ? OR formula_string LIKE ? OR category LIKE ?)")
            params.extend([kw, kw, kw, kw])
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT * FROM sys_formula_template
                {where_sql}
                ORDER BY is_builtin DESC, category ASC, template_id ASC
                """,
                params,
            ).fetchall()
            return [self._hydrate_template_row(r) for r in rows]
        finally:
            conn.close()

    def get_template(self, template_id: int) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sys_formula_template WHERE template_id = ?", (template_id,)
            ).fetchone()
            return self._hydrate_template_row(row) if row is not None else None
        finally:
            conn.close()

    def create_template(self, payload: dict[str, Any], *, author: str = "engineer") -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("模板名称不能为空")
        formula_string = str(payload.get("formula_string") or "").strip()
        if not formula_string:
            raise ValueError("模板公式代码不能为空")

        # 剥离具体业务库路径与行记录（保留变量名、角色、整列标志与缺省值），方便跨库套用
        raw_ops = payload.get("operands") or []
        clean_ops: list[dict[str, Any]] = []
        for idx, op in enumerate(raw_ops, start=1):
            pk = op.get("pk") if isinstance(op.get("pk"), dict) else {}
            keep_pk = {"mode": "all"} if pk.get("mode") == "all" else {}
            clean_ops.append(
                {
                    "slot_index": idx,
                    "var_name": str(op.get("var_name") or f"v{idx}").strip(),
                    "role": normalize_role(op.get("role"), default="read"),
                    "pk": keep_pk,
                    "default_value": op.get("default_value"),
                }
            )

        now = _now_iso()
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO sys_formula_template(
                        template_key, name, category, target_app, update_type, update_time,
                        compute_order, sync_qual_time, formula_string, operands_json,
                        description, is_builtin, author, created_at, updated_at
                    ) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        name,
                        str(payload.get("category") or "自定义模板").strip() or "自定义模板",
                        str(payload.get("target_app") or "scada").strip() or "scada",
                        int(payload.get("update_type", 1)),
                        max(1, int(payload.get("update_time", 5))),
                        int(payload.get("compute_order", 50)),
                        1 if payload.get("sync_qual_time", True) else 0,
                        formula_string,
                        json.dumps(clean_ops, ensure_ascii=False),
                        str(payload.get("description") or "").strip(),
                        author or "engineer",
                        now,
                        now,
                    ),
                )
                tid = int(cur.lastrowid)
            created = self.get_template(tid)
            assert created is not None
            return created
        finally:
            conn.close()

    def delete_template(self, template_id: int) -> None:
        tpl = self.get_template(template_id)
        if tpl is None:
            raise KeyError(f"公式模板不存在: {template_id}")
        if tpl["is_builtin"]:
            raise ValueError("内置官方模板受保护，不允许删除")
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM sys_formula_template WHERE template_id = ?", (template_id,))
        finally:
            conn.close()

    def apply_template_to_new_formula(
        self,
        template_id: int,
        *,
        overrides: dict[str, Any] | None = None,
        author: str = "engineer",
    ) -> dict[str, Any]:
        """根据指定模板一键创建一条新公式（自动匹配同名分类并生成唯一 code）。"""
        tpl = self.get_template(template_id)
        if tpl is None:
            raise KeyError(f"公式模板不存在: {template_id}")
        ov = overrides or {}
        # 优先按模板分类名匹配现有公式分类
        types = self.list_types()
        matched_type_id = types[0]["type_id"] if types else 1
        for t in types:
            if t["name"] == tpl["category"]:
                matched_type_id = t["type_id"]
                break
        if ov.get("formula_type") is not None:
            matched_type_id = int(ov["formula_type"])

        # 生成唯一英文标识
        desired_code = str(ov.get("code") or "").strip()
        if not desired_code:
            base = (tpl["template_key"] or f"TPL_{template_id}").upper()[:20]
            cand = base
            seq = 1
            while self.get_formula_by_code(cand) is not None:
                seq += 1
                cand = f"{base}_{seq}"
            desired_code = cand

        payload = {
            "code": desired_code,
            "name": str(ov.get("name") or tpl["name"]).strip() or tpl["name"],
            "target_app": str(ov.get("target_app") or tpl["target_app"]),
            "formula_type": matched_type_id,
            "update_type": int(ov.get("update_type", tpl["update_type"])),
            "update_time": int(ov.get("update_time", tpl["update_time"])),
            "compute_order": int(ov.get("compute_order", tpl["compute_order"])),
            "sync_qual_time": bool(ov.get("sync_qual_time", tpl["sync_qual_time"])),
            "enabled": bool(ov.get("enabled", False)),  # 刚套用模板尚未绑业务库，默认先置禁用更安全
            "formula_string": tpl["formula_string"],
            "description": str(ov.get("description") or tpl["description"]),
            "operands": [
                {
                    "slot_index": idx,
                    "var_name": op["var_name"],
                    "role": op.get("role", "read"),
                    "db_path": "",
                    "table_name": "",
                    "pk": op.get("pk") or {},
                    "column_name": "",
                    "display_name": "",
                    "default_value": op.get("default_value"),
                }
                for idx, op in enumerate(tpl["operands"], start=1)
            ],
            "_author": author,
            "_version_summary": f"套用模板: {tpl['name']}",
        }
        return self.create_formula(payload)

    # -------------------- 完整操作审计日志与报表导出 --------------------

    def record_audit(
        self,
        *,
        actor: str,
        role: str,
        action: str,
        target_type: str = "",
        target_id: str | int = "",
        target_name: str = "",
        detail: dict[str, Any] | None = None,
        status: str = "ok",
        client_ip: str = "",
        max_rows: int = 10000,
    ) -> int:
        now = _now_iso()
        epoch_ms = int(time.time() * 1000)
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO sys_audit_log(
                        created_at, epoch_ms, actor, role, action,
                        target_type, target_id, target_name, detail_json, status, client_ip
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        epoch_ms,
                        str(actor or "unknown"),
                        str(role or "viewer"),
                        str(action or ""),
                        str(target_type or ""),
                        str(target_id or ""),
                        str(target_name or ""),
                        json.dumps(detail or {}, ensure_ascii=False),
                        str(status or "ok"),
                        str(client_ip or ""),
                    ),
                )
                aid = int(cur.lastrowid)
                if aid % 200 == 0:
                    conn.execute(
                        """
                        DELETE FROM sys_audit_log
                        WHERE audit_id NOT IN (
                            SELECT audit_id FROM sys_audit_log ORDER BY audit_id DESC LIMIT ?
                        )
                        """,
                        (max_rows,),
                    )
                return aid
        finally:
            conn.close()

    @staticmethod
    def _normalize_epoch_ms(value: Any) -> int | None:
        """将正数 Unix 时间戳归一化为 13 位毫秒（兼容秒/微秒/纳秒）。"""
        if isinstance(value, bool) or value is None or value == "":
            return None
        try:
            num = int(value)
        except (TypeError, ValueError):
            return None
        if num <= 0:
            return None
        if num >= 10**17:
            return num // 1_000_000
        if num >= 10**14:
            return num // 1_000
        if num < 10**11:
            return num * 1_000
        return num

    @staticmethod
    def _parse_iso_to_epoch_ms(raw: str, *, end_of_day: bool = False) -> int | None:
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            if len(text) == 10:  # YYYY-MM-DD
                text = f"{text}T23:59:59.999" if end_of_day else f"{text}T00:00:00"
            elif len(text) == 16 and "T" in text:  # YYYY-MM-DDTHH:MM
                text = f"{text}:59.999" if end_of_day else f"{text}:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return int(dt.timestamp() * 1000)
        except Exception:
            return None

    def query_audit_logs(
        self,
        *,
        start_time: str = "",
        end_time: str = "",
        action: str = "",
        actor: str = "",
        search: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        lim = min(max(1, int(limit)), 5000)
        clauses: list[str] = []
        params: list[Any] = []

        start_ms = self._parse_iso_to_epoch_ms(start_time, end_of_day=False)
        end_ms = self._parse_iso_to_epoch_ms(end_time, end_of_day=True)
        if start_ms is not None:
            clauses.append("epoch_ms >= ?")
            params.append(start_ms)
        if end_ms is not None:
            clauses.append("epoch_ms <= ?")
            params.append(end_ms)
        if action and action != "all":
            clauses.append("action = ?")
            params.append(action)
        if actor and actor != "all":
            clauses.append("actor = ?")
            params.append(actor)
        if search.strip():
            kw = f"%{search.strip()}%"
            clauses.append("(target_name LIKE ? OR target_id LIKE ? OR detail_json LIKE ? OR action LIKE ? OR actor LIKE ?)")
            params.extend([kw, kw, kw, kw, kw])

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._connect()
        try:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM sys_audit_log{where_sql}", params).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM sys_audit_log
                {where_sql}
                ORDER BY epoch_ms DESC, audit_id DESC
                LIMIT ?
                """,
                [*params, lim],
            ).fetchall()
            actions = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT action FROM sys_audit_log ORDER BY action"
                ).fetchall()
            ]
            actors = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT actor FROM sys_audit_log ORDER BY actor"
                ).fetchall()
            ]
            items = [
                {
                    "audit_id": r["audit_id"],
                    "created_at": r["created_at"],
                    "epoch_ms": self._normalize_epoch_ms(r["epoch_ms"]),
                    "actor": r["actor"],
                    "role": r["role"],
                    "action": r["action"],
                    "target_type": r["target_type"],
                    "target_id": r["target_id"],
                    "target_name": r["target_name"],
                    "detail": json.loads(r["detail_json"] or "{}"),
                    "status": r["status"],
                    "client_ip": r["client_ip"],
                }
                for r in rows
            ]
            return {"total": total, "items": items, "actions": actions, "actors": actors}
        finally:
            conn.close()

    def export_audit_csv(self, **filters: Any) -> bytes:
        """导出带 UTF-8 BOM 的 Excel 友好 CSV 审计报表。"""
        data = self.query_audit_logs(**filters, limit=5000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ID", "时间", "操作人", "角色", "动作", "对象类型", "对象ID", "对象名称", "状态", "来源IP", "详情"])
        for it in data["items"]:
            writer.writerow(
                [
                    it["audit_id"],
                    it["created_at"],
                    it["actor"],
                    it["role"],
                    it["action"],
                    it["target_type"],
                    it["target_id"],
                    it["target_name"],
                    it["status"],
                    it["client_ip"],
                    json.dumps(it["detail"], ensure_ascii=False),
                ]
            )
        return buf.getvalue().encode("utf-8-sig")

    # -------------------- AI 助手会话、轮次与消息持久化（支持多人独立隔离） --------------------

    def create_ai_session(
        self,
        session_id: str,
        *,
        title: str = "新会话",
        model: str = "deepseek-chat",
        owner_id: str = "default",
    ) -> dict[str, Any]:
        now = _now_iso()
        oid = (owner_id or "default").strip()[:96] or "default"
        with self._ai_write_lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO sys_ai_session(session_id, owner_id, title, model, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (session_id, oid, (title or "新会话")[:80], model or "deepseek-chat", now, now),
                    )
                row = conn.execute(
                    "SELECT * FROM sys_ai_session WHERE session_id = ?", (session_id,)
                ).fetchone()
                assert row is not None
                return dict(row)
            finally:
                conn.close()

    def list_ai_sessions(self, limit: int = 50, *, owner_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            lim = min(max(1, int(limit)), 200)
            if owner_id is not None:
                rows = conn.execute(
                    """
                    SELECT s.*,
                           (SELECT COUNT(*) FROM sys_ai_message m WHERE m.session_id = s.session_id) AS msg_count
                    FROM sys_ai_session s
                    WHERE s.owner_id = ?
                    ORDER BY s.updated_at DESC
                    LIMIT ?
                    """,
                    (owner_id, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT s.*,
                           (SELECT COUNT(*) FROM sys_ai_message m WHERE m.session_id = s.session_id) AS msg_count
                    FROM sys_ai_session s
                    ORDER BY s.updated_at DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_ai_session(self, session_id: str, *, owner_id: str | None = None) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            if owner_id is not None:
                row = conn.execute(
                    "SELECT * FROM sys_ai_session WHERE session_id = ? AND owner_id = ?",
                    (session_id, owner_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM sys_ai_session WHERE session_id = ?", (session_id,)
                ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def update_ai_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        model: str | None = None,
        owner_id: str | None = None,
    ) -> None:
        now = _now_iso()
        with self._ai_write_lock:
            conn = self._connect()
            try:
                where = "WHERE session_id = ?"
                extra: tuple[Any, ...] = (session_id,)
                if owner_id is not None:
                    where = "WHERE session_id = ? AND owner_id = ?"
                    extra = (session_id, owner_id)
                with conn:
                    if title is not None and model is not None:
                        conn.execute(
                            f"UPDATE sys_ai_session SET title = ?, model = ?, updated_at = ? {where}",
                            (title[:80], model, now, *extra),
                        )
                    elif title is not None:
                        conn.execute(
                            f"UPDATE sys_ai_session SET title = ?, updated_at = ? {where}",
                            (title[:80], now, *extra),
                        )
                    elif model is not None:
                        conn.execute(
                            f"UPDATE sys_ai_session SET model = ?, updated_at = ? {where}",
                            (model, now, *extra),
                        )
                    else:
                        conn.execute(
                            f"UPDATE sys_ai_session SET updated_at = ? {where}",
                            (now, *extra),
                        )
            finally:
                conn.close()

    def delete_ai_session(self, session_id: str, *, owner_id: str | None = None) -> bool:
        with self._ai_write_lock:
            conn = self._connect()
            try:
                with conn:
                    if owner_id is not None:
                        cur = conn.execute(
                            "DELETE FROM sys_ai_session WHERE session_id = ? AND owner_id = ?",
                            (session_id, owner_id),
                        )
                    else:
                        cur = conn.execute(
                            "DELETE FROM sys_ai_session WHERE session_id = ?", (session_id,)
                        )
                    return cur.rowcount > 0
            finally:
                conn.close()

    def append_ai_message(
        self,
        session_id: str,
        *,
        role: str,
        content: str = "",
        reasoning: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str = "",
        tool_name: str = "",
        meta: dict[str, Any] | None = None,
        turn_id: str = "",
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._ai_write_lock:
            conn = self._connect()
            try:
                with conn:
                    cur = conn.execute(
                        """
                        INSERT INTO sys_ai_message(
                            session_id, turn_id, role, content, reasoning, tool_calls_json,
                            tool_call_id, tool_name, meta_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            (turn_id or "")[:64],
                            role,
                            content or "",
                            reasoning or "",
                            json.dumps(tool_calls or [], ensure_ascii=False),
                            tool_call_id or "",
                            tool_name or "",
                            json.dumps(meta or {}, ensure_ascii=False),
                            now,
                        ),
                    )
                    conn.execute(
                        "UPDATE sys_ai_session SET updated_at = ? WHERE session_id = ?",
                        (now, session_id),
                    )
                    mid = int(cur.lastrowid)
                return {
                    "msg_id": mid,
                    "session_id": session_id,
                    "turn_id": (turn_id or "")[:64],
                    "role": role,
                    "content": content or "",
                    "reasoning": reasoning or "",
                    "tool_calls": tool_calls or [],
                    "tool_call_id": tool_call_id or "",
                    "tool_name": tool_name or "",
                    "meta": meta or {},
                    "created_at": now,
                }
            finally:
                conn.close()

    def list_ai_messages(
        self,
        session_id: str,
        limit: int = 200,
        *,
        owner_id: str | None = None,
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if owner_id is not None:
                owns = conn.execute(
                    "SELECT 1 FROM sys_ai_session WHERE session_id = ? AND owner_id = ?",
                    (session_id, owner_id),
                ).fetchone()
                if owns is None:
                    return []
            rows = conn.execute(
                """
                SELECT * FROM sys_ai_message
                WHERE session_id = ?
                ORDER BY msg_id ASC
                LIMIT ?
                """,
                (session_id, min(max(1, int(limit)), 500)),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "msg_id": r["msg_id"],
                        "session_id": r["session_id"],
                        "turn_id": r["turn_id"] or "",
                        "role": r["role"],
                        "content": r["content"],
                        "reasoning": r["reasoning"],
                        "tool_calls": json.loads(r["tool_calls_json"] or "[]"),
                        "tool_call_id": r["tool_call_id"],
                        "tool_name": r["tool_name"],
                        "meta": json.loads(r["meta_json"] or "{}"),
                        "created_at": r["created_at"],
                    }
                )
            return out
        finally:
            conn.close()

    def _aggregate_turns_from_rows(self, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        """将原始消息行聚合为结构化指令轮次列表（兼容无 turn_id 的旧消息）。"""
        turns_order: list[str] = []
        turns_map: dict[str, dict[str, Any]] = {}
        legacy_key_by_session: dict[str, str] = {}

        for r in rows:
            sid = r["session_id"]
            role = r["role"]
            meta = json.loads(r["meta_json"] or "{}")
            is_steer = bool(meta.get("is_steer"))
            tid = (r["turn_id"] or "").strip()

            if not tid:
                if role == "user" and not is_steer:
                    tid = f"legacy_{sid}_{r['msg_id']}"
                    legacy_key_by_session[sid] = tid
                else:
                    tid = legacy_key_by_session.get(sid) or f"legacy_{sid}_{r['msg_id']}"

            if tid not in turns_map:
                turns_order.append(tid)
                turns_map[tid] = {
                    "turn_id": tid,
                    "session_id": sid,
                    "owner_id": r["owner_id"],
                    "model": r["model"],
                    "prompt": "",
                    "steers": [],
                    "reply_parts": [],
                    "reasoning_parts": [],
                    "tools": [],
                    "draft_proposal": None,
                    "status": "done",
                    "created_at": r["created_at"],
                    "updated_at": r["created_at"],
                    "msg_ids": [],
                    "_has_assistant": False,
                }

            t = turns_map[tid]
            t["msg_ids"].append(int(r["msg_id"]))
            t["updated_at"] = r["created_at"]
            if meta.get("model"):
                t["model"] = str(meta["model"])

            if role == "user":
                if is_steer:
                    txt = (r["content"] or "").strip()
                    if txt:
                        t["steers"].append(txt)
                elif not t["prompt"]:
                    t["prompt"] = (r["content"] or "").strip()
                else:
                    txt = (r["content"] or "").strip()
                    if txt:
                        t["steers"].append(txt)
            elif role == "assistant":
                t["_has_assistant"] = True
                if (r["content"] or "").strip():
                    t["reply_parts"].append(r["content"])
                if (r["reasoning"] or "").strip():
                    t["reasoning_parts"].append(r["reasoning"])
                if meta.get("status") in ("error", "cancelled"):
                    t["status"] = str(meta["status"])
            elif role == "tool":
                tool_status = str(meta.get("status") or "ok")
                t["tools"].append(
                    {
                        "name": r["tool_name"] or "tool",
                        "status": tool_status,
                        "risk_level": str(meta.get("risk_level") or "read"),
                        "duration_ms": meta.get("duration_ms"),
                        "content": r["content"] or "",
                    }
                )
                if r["tool_name"] == "formula_propose_editor_draft":
                    try:
                        parsed = json.loads(r["content"] or "{}")
                        if isinstance(parsed, dict) and parsed.get("formula_string"):
                            t["draft_proposal"] = parsed
                    except Exception:
                        pass

        result: list[dict[str, Any]] = []
        for tid in turns_order:
            t = turns_map[tid]
            reply_text = "\n\n".join(t["reply_parts"]).strip()
            reasoning_text = "\n".join(t["reasoning_parts"]).strip()
            status = t["status"]
            if not t["_has_assistant"] and not reply_text:
                status = "done" if t["tools"] else "error"
            result.append(
                {
                    "turn_id": t["turn_id"],
                    "session_id": t["session_id"],
                    "owner_id": t["owner_id"],
                    "model": t["model"],
                    "prompt": t["prompt"] or "—",
                    "steers": t["steers"],
                    "reply": reply_text,
                    "reasoning": reasoning_text,
                    "tool_count": len(t["tools"]),
                    "tools": t["tools"],
                    "draft_proposal": t["draft_proposal"],
                    "status": status,
                    "created_at": t["created_at"],
                    "updated_at": t["updated_at"],
                    "msg_ids": t["msg_ids"],
                }
            )
        result.sort(key=lambda x: (x["created_at"], x["msg_ids"][0] if x["msg_ids"] else 0), reverse=True)
        return result

    def list_ai_turns(
        self,
        *,
        owner_id: str = "default",
        session_id: str | None = None,
        limit: int = 120,
    ) -> list[dict[str, Any]]:
        """按指令轮次列出当前用户的 AI 历史记录（倒序，互不串台）。"""
        conn = self._connect()
        try:
            if session_id:
                rows = conn.execute(
                    """
                    SELECT m.*, s.owner_id, s.model
                    FROM sys_ai_message m
                    JOIN sys_ai_session s ON s.session_id = m.session_id
                    WHERE s.owner_id = ? AND m.session_id = ?
                    ORDER BY m.msg_id ASC
                    """,
                    (owner_id, session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT m.*, s.owner_id, s.model
                    FROM sys_ai_message m
                    JOIN sys_ai_session s ON s.session_id = m.session_id
                    WHERE s.owner_id = ?
                    ORDER BY m.msg_id ASC
                    """,
                    (owner_id,),
                ).fetchall()
            turns = self._aggregate_turns_from_rows(rows)
            return turns[: min(max(1, int(limit)), 300)]
        finally:
            conn.close()

    def delete_ai_turns(self, turn_ids: list[str], *, owner_id: str = "default") -> int:
        """删除当前用户指定的一条或多条历史指令轮次，并自动回收已清空的会话。"""
        clean_ids = {str(x).strip() for x in (turn_ids or []) if str(x).strip()}
        if not clean_ids:
            return 0
        with self._ai_write_lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT m.*, s.owner_id, s.model
                    FROM sys_ai_message m
                    JOIN sys_ai_session s ON s.session_id = m.session_id
                    WHERE s.owner_id = ?
                    ORDER BY m.msg_id ASC
                    """,
                    (owner_id,),
                ).fetchall()
                turns = self._aggregate_turns_from_rows(rows)
                msg_ids_to_del: list[int] = []
                touched_sessions: set[str] = set()
                deleted_turns = 0
                for t in turns:
                    if t["turn_id"] in clean_ids:
                        deleted_turns += 1
                        msg_ids_to_del.extend(t["msg_ids"])
                        touched_sessions.add(t["session_id"])

                if not msg_ids_to_del:
                    return 0

                with conn:
                    placeholders = ",".join("?" for _ in msg_ids_to_del)
                    conn.execute(
                        f"DELETE FROM sys_ai_message WHERE msg_id IN ({placeholders})",
                        msg_ids_to_del,
                    )
                    for sid in touched_sessions:
                        remain = conn.execute(
                            "SELECT COUNT(*) FROM sys_ai_message WHERE session_id = ?",
                            (sid,),
                        ).fetchone()[0]
                        if remain == 0:
                            conn.execute(
                                "DELETE FROM sys_ai_session WHERE session_id = ? AND owner_id = ?",
                                (sid, owner_id),
                            )
                return deleted_turns
            finally:
                conn.close()

    def clear_ai_history(
        self,
        *,
        owner_id: str = "default",
        keep_turn_ids: list[str] | None = None,
    ) -> int:
        """清空当前用户的历史指令（可保留正在运行的轮次），严禁影响其他用户。"""
        keep_set = {str(x).strip() for x in (keep_turn_ids or []) if str(x).strip()}
        with self._ai_write_lock:
            conn = self._connect()
            try:
                if not keep_set:
                    with conn:
                        cur = conn.execute(
                            "DELETE FROM sys_ai_session WHERE owner_id = ?",
                            (owner_id,),
                        )
                        return int(cur.rowcount)
                rows = conn.execute(
                    """
                    SELECT m.*, s.owner_id, s.model
                    FROM sys_ai_message m
                    JOIN sys_ai_session s ON s.session_id = m.session_id
                    WHERE s.owner_id = ?
                    ORDER BY m.msg_id ASC
                    """,
                    (owner_id,),
                ).fetchall()
                turns = self._aggregate_turns_from_rows(rows)
                del_ids = [t["turn_id"] for t in turns if t["turn_id"] not in keep_set]
            finally:
                conn.close()
        return self.delete_ai_turns(del_ids, owner_id=owner_id)
