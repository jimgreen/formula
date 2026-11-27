"""为 formula.db 同步 RTDB 原生 SQLite 元数据注册表（rtdb_schema_*）。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

IDENTIFIER_RE = re.compile(r"[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]*")


def _map_data_type(declaration: str) -> tuple[str, str]:
    decl = (declaration or "").upper()
    if "INT" in decl:
        return "int", "int"
    if any(tok in decl for tok in ("CHAR", "CLOB", "TEXT", "BLOB")) or not decl:
        return "str", "str"
    return "double", "double"


def _ensure_registry_tables(conn: sqlite3.Connection, db_path: Path, fallback_name: str) -> bool:
    existing = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rtdb_schema_database'"
    ).fetchone()
    if existing:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(rtdb_schema_database)")}
        if "storage_format" not in cols:
            return False
        row = conn.execute(
            "SELECT storage_format FROM rtdb_schema_database WHERE version=1"
        ).fetchone()
        return row is not None and row[0] == "native"

    conn.execute(
        """
        CREATE TABLE rtdb_schema_database (
            version INTEGER PRIMARY KEY CHECK(version=1),
            eng_name TEXT NOT NULL,
            chn_name TEXT NOT NULL,
            storage_format TEXT NOT NULL DEFAULT 'native'
        )
        """
    )
    stem = db_path.stem
    eng = stem if IDENTIFIER_RE.fullmatch(stem) else fallback_name
    conn.execute(
        "INSERT INTO rtdb_schema_database VALUES (1, ?, ?, 'native')",
        (eng, "公式定义与监视库"),
    )
    conn.execute(
        """
        CREATE TABLE rtdb_schema_tables (
            table_name TEXT PRIMARY KEY,
            chn_name TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            indexes_json TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE rtdb_schema_columns (
            table_name TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            eng_name TEXT NOT NULL,
            chn_name TEXT NOT NULL,
            data_type TEXT NOT NULL,
            primary_key INTEGER NOT NULL CHECK(primary_key IN (0,1)),
            disp_type TEXT NOT NULL,
            disp_menu TEXT NOT NULL,
            has_default INTEGER NOT NULL CHECK(has_default IN (0,1)),
            default_json TEXT,
            PRIMARY KEY(table_name, ordinal),
            UNIQUE(table_name, eng_name),
            FOREIGN KEY(table_name) REFERENCES rtdb_schema_tables(table_name) ON DELETE CASCADE
        )
        """
    )
    return True


def sync_table_registry(
    conn: sqlite3.Connection,
    db_path: Path,
    table_name: str,
    chn_name: str,
    column_labels: dict[str, str] | None = None,
) -> None:
    """将指定业务表结构登记到 rtdb_schema_tables / rtdb_schema_columns。"""
    if not _ensure_registry_tables(conn, db_path, table_name):
        return
    cols = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    if not cols or not any(c[5] for c in cols):
        return

    labels = column_labels or {}
    definitions = []
    for _, name, decl, _, default_sql, pk_pos in cols:
        if not IDENTIFIER_RE.fullmatch(name):
            continue
        dtype, disp = _map_data_type(decl)
        definitions.append(
            {
                "eng_name": name,
                "chn_name": labels.get(name, name),
                "data_type": dtype,
                "primary_key": bool(pk_pos),
                "disp_type": disp,
                "disp_menu": "",
                "has_default": default_sql is not None,
                "default_json": json.dumps(default_sql, ensure_ascii=False)
                if default_sql is not None
                else None,
            }
        )

    mapping = {"head": {"eng_name": table_name, "chn_name": chn_name}, "columns": definitions}
    fingerprint = hashlib.sha256(
        json.dumps(mapping, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    existing = conn.execute(
        "SELECT fingerprint FROM rtdb_schema_tables WHERE table_name=?", (table_name,)
    ).fetchone()
    if existing is not None and existing[0] == fingerprint:
        return

    conn.execute(
        """
        INSERT INTO rtdb_schema_tables(table_name, chn_name, ordinal, fingerprint)
        VALUES (?, ?, (SELECT COALESCE(MAX(ordinal), -1) + 1 FROM rtdb_schema_tables), ?)
        ON CONFLICT(table_name) DO UPDATE SET
            chn_name=excluded.chn_name,
            fingerprint=excluded.fingerprint,
            indexes_json=NULL
        """,
        (table_name, chn_name, fingerprint),
    )
    conn.execute("DELETE FROM rtdb_schema_columns WHERE table_name=?", (table_name,))
    conn.executemany(
        """
        INSERT INTO rtdb_schema_columns(
            table_name, ordinal, eng_name, chn_name, data_type,
            primary_key, disp_type, disp_menu, has_default, default_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                table_name,
                idx,
                col["eng_name"],
                col["chn_name"],
                col["data_type"],
                int(col["primary_key"]),
                col["disp_type"],
                col["disp_menu"],
                int(col["has_default"]),
                col["default_json"],
            )
            for idx, col in enumerate(definitions)
        ],
    )
