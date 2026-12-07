"""多级目录 SQLite 工作区发现、表结构自省与精确单元格读写层。"""

from __future__ import annotations

import math
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .config import ALLOWED_DB_SUFFIXES, normalize_relative_db_path, resolve_db_path

# 与原平台 CTHFormulaCalc::ModifyCalcValue 一致的计算值质量位掩码 (1 << (15 - 1))
MENU_STATE_YC_CALC_MASK = 1 << (15 - 1)

# 大库快速元信息阈值：超过该体积时默认跳过全表 SELECT COUNT(*) 防止 GB 级库卡死
_LARGE_DB_FAST_THRESHOLD_BYTES = 16 * 1024 * 1024
_TABLE_LIST_CACHE_TTL_S = 15.0
_TABLE_LIST_CACHE_LOCK = threading.Lock()
_TABLE_LIST_CACHE: dict[
    tuple[str, bool, bool], tuple[float, int, int, list[dict[str, Any]]]
] = {}

_INTERNAL_TABLE_PREFIXES = (
    "sqlite_",
    "rtdb_schema_",
    "rtdb_web_",
    "_scada_",
)
_IGNORED_DIR_NAMES = {
    "__pycache__",
    "backups",
    "logs",
    ".git",
    "node_modules",
}


@dataclass(frozen=True)
class CellReadResult:
    """单元格读取结果。"""

    exists: bool
    value: float | None
    raw_value: Any
    row_label: str
    error: str = ""


@dataclass(frozen=True)
class CellWriteResult:
    """单元格写入结果。"""

    written: bool
    prev_value: float | None
    new_value: float
    updated_rows: int
    synced_qual: bool = False
    synced_time: bool = False
    error: str = ""


@dataclass(frozen=True)
class VectorReadResult:
    """向量读取结果（可为空、单元素或多元素）。"""

    ok: bool
    values: list[float | None]
    pks: list[dict[str, Any]]
    row_labels: list[str]
    error: str = ""
    db_values: list[float | None] = field(default_factory=list)
    col_type: str = ""


@dataclass(frozen=True)
class VectorWriteResult:
    """向量批量写回结果。"""

    written: bool
    prev_values: list[float | None]
    new_values: list[float]
    updated_rows: int
    synced_qual: bool = False
    synced_time: bool = False
    error: str = ""
    ok: bool = True
    unchanged_rows: int = 0


def _coerce_target_value(val: float, col_type: str = "") -> int | float:
    """按目标列 SQLite 声明类型规范化待写入数值。"""
    return int(round(val)) if "INT" in (col_type or "").upper() else float(val)


def _values_equal(
    prev_val: float | None,
    new_val: float,
    *,
    col_type: str = "",
    tol: float = 1e-12,
) -> bool:
    """比较数据库原值与待写入新值是否等价（原值为 None 一律视为不相等）。"""
    if prev_val is None:
        return False
    if "INT" in (col_type or "").upper():
        return int(round(float(prev_val))) == int(round(float(new_val)))
    pf = float(prev_val)
    nf = float(new_val)
    if math.isnan(pf) or math.isnan(nf):
        return False
    return math.isclose(pf, nf, rel_tol=0.0, abs_tol=max(0.0, float(tol)))


def has_vector_changed(
    prev_values: list[float | None],
    new_values: list[float],
    *,
    col_type: str = "",
    tol: float = 1e-12,
) -> bool:
    """判断计算后的目标向量相对数据库原值是否发生变化。

    - 若目标行数为 0（prev_values 为空），无需写回，返回 False。
    - 若 new_values 长度为 1 且目标行数 > 1，按广播语义逐行比较。
    - 若长度不匹配（非 1 且 != len(prev_values)），返回 True 交由写回接口报告错误。
    """
    n_target = len(prev_values)
    if n_target == 0:
        return False
    if len(new_values) == 1 and n_target > 1:
        expanded = [float(new_values[0])] * n_target
    elif len(new_values) == n_target:
        expanded = [float(v) for v in new_values]
    else:
        return True
    return any(
        not _values_equal(prev, nv, col_type=col_type, tol=tol)
        for prev, nv in zip(prev_values, expanded)
    )


def normalize_row_selector(pk: dict[str, Any] | None) -> dict[str, Any]:
    """将行定位规范化为统一向量选择器。

    支持形态：
    - `{}` / `None` / `{"mode": "empty"}` -> `{"mode": "empty"}`（空向量 []）
    - `{"mode": "all"}` -> `{"mode": "all"}`（整表全部行）
    - `{"mode": "rows", "pks": [...]}` -> 多行主键列表（pks 为空则等价于空向量）
    - 旧版单行 `{"idx": 1}` -> `{"mode": "rows", "pks": [{"idx": 1}]}`
    """
    if not pk or not isinstance(pk, dict):
        return {"mode": "empty"}
    mode = pk.get("mode")
    if mode == "empty":
        return {"mode": "empty"}
    if mode == "all":
        return {"mode": "all"}
    if mode == "rows":
        raw_pks = pk.get("pks") or []
        valid_pks = [p for p in raw_pks if isinstance(p, dict) and len(p) > 0]
        if not valid_pks:
            return {"mode": "empty"}
        return {"mode": "rows", "pks": valid_pks}
    # 兼容旧版直接主键字典，如 {"idx": 1} 或复合主键 {"dev_type": "PV", "dev_name": "PV1"}
    return {"mode": "rows", "pks": [pk]}


def _quote_ident(name: str) -> str:
    """安全转义 SQLite 标识符。"""
    if not name or "\x00" in name:
        raise ValueError(f"非法 SQLite 标识符: {name!r}")
    return '"' + name.replace('"', '""') + '"'


def _connect_readonly(path: Path) -> sqlite3.Connection:
    """尽量以只读模式打开外部业务 SQLite 库，避免与采集/SCADA 进程产生写锁冲突。

    若目标库处于 WAL 模式且所在目录对当前进程为只读权限，首次查询可能因无法映射 -shm
    抛出 OperationalError，此处通过探活自动回退到 immutable=1 只读快照模式。
    """
    posix = path.resolve().as_posix()
    uri = f"file:/{quote(posix, safe=':/')}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        uri_imm = f"file:/{quote(posix, safe=':/')}?mode=ro&immutable=1"
        return sqlite3.connect(uri_imm, uri=True, timeout=5.0)


def _connect_readwrite(path: Path) -> sqlite3.Connection:
    """以读写模式打开 SQLite 库并启用与连接超时一致的忙等待超时。"""
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


class SQLiteIOCache:
    """单次/批量计算周期内的 SQLite 连接与表结构缓存，消除重复建连与 PRAGMA 开销。"""

    def __init__(self) -> None:
        self._ro_conns: dict[str, sqlite3.Connection] = {}
        self._rw_conns: dict[str, sqlite3.Connection] = {}
        self._pragma_cache: dict[tuple[str, str], list[tuple[Any, ...]]] = {}

    def get_readonly(self, abs_path: Path) -> sqlite3.Connection:
        key = str(abs_path.resolve())
        # 若本周期已经打开过同库读写连接，优先复用读写连接（可即时读到刚回写的最新值且避免额外句柄）
        rw = self._rw_conns.get(key)
        if rw is not None:
            return rw
        conn = self._ro_conns.get(key)
        if conn is None:
            conn = _connect_readonly(abs_path)
            self._ro_conns[key] = conn
        return conn

    def get_readwrite(self, abs_path: Path) -> sqlite3.Connection:
        key = str(abs_path.resolve())
        conn = self._rw_conns.get(key)
        if conn is None:
            conn = _connect_readwrite(abs_path)
            self._rw_conns[key] = conn
        return conn

    def get_pragma(
        self, conn: sqlite3.Connection, abs_path: Path, table_name: str
    ) -> list[tuple[Any, ...]]:
        key = (str(abs_path.resolve()), table_name)
        cached = self._pragma_cache.get(key)
        if cached is None:
            cached = conn.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
            self._pragma_cache[key] = cached
        return cached

    def close(self) -> None:
        for pool in (self._ro_conns, self._rw_conns):
            for conn in pool.values():
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            pool.clear()
        self._pragma_cache.clear()

    def __enter__(self) -> SQLiteIOCache:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def _is_numeric_decl(decl: str, rtdb_type: str = "") -> bool:
    rt = (rtdb_type or "").lower()
    if rt in ("int", "long", "short", "uint", "float", "double", "real", "number"):
        return True
    d = (decl or "").upper()
    return any(tok in d for tok in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC"))


def scan_databases(
    workspace_root: Path,
    *,
    include_hidden: bool = False,
    exclude_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    """递归扫描工作根目录下所有 SQLite 数据库文件（采用 os.scandir 复用目录项 stat 加速）。"""
    root = workspace_root.resolve()
    if not root.exists():
        return []
    excluded = exclude_paths or set()
    items: list[dict[str, Any]] = []

    def _walk(cur_dir: Path, rel_prefix: str, depth: int) -> None:
        try:
            with os.scandir(cur_dir) as it:
                entries = list(it)
        except OSError:
            return
        subdirs: list[tuple[str, Path]] = []
        for entry in entries:
            name = entry.name
            if not include_hidden and name.startswith("."):
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if not include_hidden and name in _IGNORED_DIR_NAMES:
                    continue
                subdirs.append((name, Path(entry.path)))
                continue
            low = name.lower()
            if not low.endswith(ALLOWED_DB_SUFFIXES):
                continue
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if rel in excluded:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                size_bytes = st.st_size
                mtime = st.st_mtime
            except OSError:
                size_bytes = 0
                mtime = 0.0
            items.append(
                {
                    "path": rel,
                    "name": name,
                    "dir": rel_prefix,
                    "depth": depth,
                    "size_bytes": size_bytes,
                    "mtime": mtime,
                }
            )
        subdirs.sort(key=lambda pair: pair[0].lower())
        for dname, dpath in subdirs:
            next_prefix = f"{rel_prefix}/{dname}" if rel_prefix else dname
            _walk(dpath, next_prefix, depth + 1)

    _walk(root, "", 0)
    items.sort(key=lambda x: x["path"].lower())
    return items


def build_database_tree(
    workspace_root: Path,
    *,
    include_hidden: bool = False,
    exclude_paths: set[str] | None = None,
    dbs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """将工作区所有数据库组装为可折叠的多级目录树结构（支持复用已扫描列表避免重复扫盘）。"""
    if dbs is None:
        dbs = scan_databases(workspace_root, include_hidden=include_hidden, exclude_paths=exclude_paths)
    root_node: dict[str, Any] = {
        "type": "dir",
        "name": workspace_root.resolve().name or str(workspace_root),
        "path": "",
        "db_count": len(dbs),
        "children": [],
    }
    dir_map: dict[str, dict[str, Any]] = {"": root_node}

    for item in dbs:
        parts = item["path"].split("/")
        cur_path = ""
        for part in parts[:-1]:
            next_path = f"{cur_path}/{part}" if cur_path else part
            if next_path not in dir_map:
                node = {
                    "type": "dir",
                    "name": part,
                    "path": next_path,
                    "db_count": 0,
                    "children": [],
                }
                dir_map[cur_path]["children"].append(node)
                dir_map[next_path] = node
            dir_map[next_path]["db_count"] += 1
            cur_path = next_path
        dir_map[cur_path]["children"].append(
            {
                "type": "db",
                "name": item["name"],
                "path": item["path"],
                "size_bytes": item["size_bytes"],
                "mtime": item["mtime"],
            }
        )

    def _sort_children(node: dict[str, Any]) -> None:
        if node.get("type") != "dir":
            return
        node["children"].sort(key=lambda c: (0 if c["type"] == "dir" else 1, c["name"].lower()))
        for child in node["children"]:
            _sort_children(child)

    _sort_children(root_node)
    return root_node


def _read_sqlite_stat1_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """尝试从 sqlite_stat1 零扫表读取各表估算行数（不存在时返回空字典）。"""
    counts: dict[str, int] = {}
    try:
        has_stat1 = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
        ).fetchone()
        if not has_stat1:
            return counts
        for tbl, stat in conn.execute("SELECT tbl, stat FROM sqlite_stat1").fetchall():
            if not tbl or tbl in counts or not stat:
                continue
            head = str(stat).split(" ", 1)[0]
            if head.isdigit():
                counts[str(tbl)] = int(head)
    except sqlite3.Error:
        pass
    return counts


def list_tables(
    workspace_root: Path,
    db_path: str,
    *,
    include_internal: bool = False,
    exact_counts: bool = False,
) -> list[dict[str, Any]]:
    """列出指定 SQLite 库内的业务表（自动融合 rtdb_schema_tables 的中文表名，大库跳过全表 COUNT 提速）。"""
    abs_path = resolve_db_path(db_path, workspace_root)
    if not abs_path.exists():
        raise FileNotFoundError(f"数据库文件不存在: {db_path}")

    try:
        st = abs_path.stat()
        mtime_ns = st.st_mtime_ns
        size_bytes = st.st_size
    except OSError:
        mtime_ns = 0
        size_bytes = 0

    is_large_db = size_bytes > _LARGE_DB_FAST_THRESHOLD_BYTES
    effective_exact = exact_counts or (not is_large_db)
    cache_key = (str(abs_path), bool(include_internal), bool(effective_exact))
    now = time.monotonic()
    with _TABLE_LIST_CACHE_LOCK:
        cached = _TABLE_LIST_CACHE.get(cache_key)
        if (
            cached is not None
            and (now - cached[0]) < _TABLE_LIST_CACHE_TTL_S
            and cached[1] == mtime_ns
            and cached[2] == size_bytes
        ):
            return [dict(item) for item in cached[3]]

    conn = _connect_readonly(abs_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') ORDER BY name"
        ).fetchall()
        table_names = [r[0] for r in rows]

        # 读取可能存在的 RTDB 中文表名
        chn_map: dict[str, str] = {}
        if "rtdb_schema_tables" in table_names:
            try:
                for tname, chn in conn.execute(
                    "SELECT table_name, chn_name FROM rtdb_schema_tables"
                ).fetchall():
                    chn_map[tname] = chn or tname
            except sqlite3.Error:
                pass

        stat1_counts = {} if effective_exact else _read_sqlite_stat1_counts(conn)

        result: list[dict[str, Any]] = []
        for tname in table_names:
            if not include_internal and tname.startswith(_INTERNAL_TABLE_PREFIXES):
                continue
            if effective_exact:
                try:
                    cnt = conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(tname)}").fetchone()[0]
                except sqlite3.Error:
                    cnt = -1
            else:
                cnt = stat1_counts.get(tname, -1)
            result.append(
                {
                    "name": tname,
                    "chn_name": chn_map.get(tname, tname),
                    "row_count": cnt,
                }
            )
    finally:
        conn.close()

    with _TABLE_LIST_CACHE_LOCK:
        if len(_TABLE_LIST_CACHE) > 256:
            _TABLE_LIST_CACHE.clear()
        _TABLE_LIST_CACHE[cache_key] = (time.monotonic(), mtime_ns, size_bytes, [dict(x) for x in result])
    return result


def describe_table(workspace_root: Path, db_path: str, table_name: str) -> dict[str, Any]:
    """获取指定表的列元信息与主键信息。"""
    abs_path = resolve_db_path(db_path, workspace_root)
    if not abs_path.exists():
        raise FileNotFoundError(f"数据库文件不存在: {db_path}")

    conn = _connect_readonly(abs_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name=?",
            (table_name,),
        ).fetchone()
        if not exists:
            raise ValueError(f"表不存在: {table_name}")

        rtdb_cols: dict[str, tuple[str, str]] = {}
        has_rtdb = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rtdb_schema_columns'"
        ).fetchone()
        if has_rtdb:
            try:
                for eng, chn, dtype in conn.execute(
                    "SELECT eng_name, chn_name, data_type FROM rtdb_schema_columns WHERE table_name=?",
                    (table_name,),
                ).fetchall():
                    rtdb_cols[eng] = (chn or eng, dtype or "")
            except sqlite3.Error:
                pass

        pragma_rows = conn.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
        columns: list[dict[str, Any]] = []
        pk_cols: list[tuple[int, str]] = []
        for cid, name, col_type, notnull, dflt, pk_order in pragma_rows:
            chn_name, rtdb_type = rtdb_cols.get(name, (name, ""))
            if pk_order > 0:
                pk_cols.append((pk_order, name))
            columns.append(
                {
                    "cid": cid,
                    "name": name,
                    "chn_name": chn_name,
                    "sqlite_type": col_type or "",
                    "rtdb_type": rtdb_type,
                    "is_pk": pk_order > 0,
                    "pk_order": pk_order,
                    "is_numeric": _is_numeric_decl(col_type, rtdb_type),
                    "notnull": bool(notnull),
                }
            )
        pk_cols.sort(key=lambda x: x[0])
        pk_names = [name for _, name in pk_cols]
        uses_rowid = len(pk_names) == 0
        if uses_rowid:
            pk_names = ["_rowid_"]

        return {
            "db_path": normalize_relative_db_path(db_path, workspace_root),
            "table_name": table_name,
            "pk_columns": pk_names,
            "uses_rowid": uses_rowid,
            "columns": columns,
        }
    finally:
        conn.close()


def _extract_row_label(row_dict: dict[str, Any], pk: dict[str, Any]) -> str:
    """从行记录中生成简洁易读的对象标识。"""
    for cand in ("name", "chn_name", "dev_name", "code", "label", "device_name", "c1"):
        val = row_dict.get(cand)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ", ".join(f"{k}={v}" for k, v in pk.items())


def query_table_rows(
    workspace_root: Path,
    db_path: str,
    table_name: str,
    *,
    search: str = "",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """分页浏览指定表的数据，支持关键字模糊筛选，供 Web 单元格拾取弹窗使用。"""
    meta = describe_table(workspace_root, db_path, table_name)
    abs_path = resolve_db_path(db_path, workspace_root)
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 200)
    offset = (page - 1) * page_size

    col_names = [c["name"] for c in meta["columns"]]
    uses_rowid = meta["uses_rowid"]
    pk_cols = meta["pk_columns"]

    select_exprs = [f"{_quote_ident(c)}" for c in col_names]
    if uses_rowid:
        select_exprs = ['rowid AS "_rowid_"'] + select_exprs
    select_sql = ", ".join(select_exprs)

    where_sql = ""
    params: list[Any] = []
    kw = (search or "").strip()
    if kw:
        like_val = f"%{kw}%"
        search_cols = col_names[:16]
        clauses = [f"CAST({_quote_ident(c)} AS TEXT) LIKE ?" for c in search_cols]
        where_sql = " WHERE " + " OR ".join(clauses)
        params = [like_val] * len(clauses)

    order_sql = " ORDER BY " + ", ".join(
        "rowid" if c == "_rowid_" else _quote_ident(c) for c in pk_cols
    )

    try:
        size_bytes = abs_path.stat().st_size
    except OSError:
        size_bytes = 0
    fast_large_page = (not kw) and (size_bytes > _LARGE_DB_FAST_THRESHOLD_BYTES)

    conn = _connect_readonly(abs_path)
    try:
        if fast_large_page:
            raw_plus = conn.execute(
                f"SELECT {select_sql} FROM {_quote_ident(table_name)}{order_sql} LIMIT ? OFFSET ?",
                [page_size + 1, offset],
            ).fetchall()
            has_more = len(raw_plus) > page_size
            raw_rows = raw_plus[:page_size]
            est = _read_sqlite_stat1_counts(conn).get(table_name)
            min_total = offset + len(raw_rows) + (1 if has_more else 0)
            total = max(est, min_total) if (est is not None and est > 0) else min_total
        else:
            total = conn.execute(
                f"SELECT COUNT(*) FROM {_quote_ident(table_name)}{where_sql}", params
            ).fetchone()[0]
            raw_rows = conn.execute(
                f"SELECT {select_sql} FROM {_quote_ident(table_name)}{where_sql}{order_sql} LIMIT ? OFFSET ?",
                [*params, page_size, offset],
            ).fetchall()

        keys = (["_rowid_"] if uses_rowid else []) + col_names
        rows: list[dict[str, Any]] = []
        for raw in raw_rows:
            row_map = dict(zip(keys, raw))
            pk = {k: row_map[k] for k in pk_cols}
            # 过滤 bytes/BLOB 避免 JSON 序列化失败
            clean_values = {
                c: (f"<BLOB {len(row_map[c])}B>" if isinstance(row_map[c], (bytes, bytearray)) else row_map[c])
                for c in col_names
            }
            rows.append(
                {
                    "pk": pk,
                    "row_label": _extract_row_label(clean_values, pk),
                    "values": clean_values,
                }
            )

        return {
            **meta,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, (total + page_size - 1) // page_size),
            "rows": rows,
        }
    finally:
        conn.close()


def _build_pk_where(pk: dict[str, Any], valid_cols: set[str]) -> tuple[str, list[Any]]:
    if not pk:
        raise ValueError("行定位主键 pk 不能为空")
    clauses: list[str] = []
    params: list[Any] = []
    for key, val in pk.items():
        if key == "_rowid_":
            clauses.append("rowid = ?")
            params.append(val)
            continue
        if key not in valid_cols:
            raise ValueError(f"主键列不存在: {key}")
        if val is None:
            clauses.append(f"{_quote_ident(key)} IS NULL")
        else:
            clauses.append(f"{_quote_ident(key)} = ?")
            params.append(val)
    return " AND ".join(clauses), params


def _to_float_or_none(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return 1.0 if raw else 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if not text:
        return None
    return float(text)


def read_cell(
    workspace_root: Path,
    db_path: str,
    table_name: str,
    pk: dict[str, Any],
    column_name: str,
) -> CellReadResult:
    """从指定 SQLite 库/表/主键行/列读取单个数值单元格。"""
    try:
        abs_path = resolve_db_path(db_path, workspace_root)
    except ValueError as exc:
        return CellReadResult(False, None, None, "", str(exc))
    if not abs_path.exists():
        return CellReadResult(False, None, None, "", f"数据库不存在: {db_path}")

    conn = _connect_readonly(abs_path)
    try:
        pragma = conn.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
        if not pragma:
            return CellReadResult(False, None, None, "", f"表不存在: {table_name}")
        valid_cols = {c[1] for c in pragma}
        if column_name not in valid_cols:
            return CellReadResult(False, None, None, "", f"字段不存在: {table_name}.{column_name}")

        where_sql, params = _build_pk_where(pk, valid_cols)
        label_col = next(
            (c for c in ("name", "chn_name", "dev_name", "code", "label") if c in valid_cols),
            None,
        )
        if label_col and label_col != column_name:
            sql = f"SELECT {_quote_ident(column_name)}, {_quote_ident(label_col)} FROM {_quote_ident(table_name)} WHERE {where_sql} LIMIT 1"
        else:
            sql = f"SELECT {_quote_ident(column_name)} FROM {_quote_ident(table_name)} WHERE {where_sql} LIMIT 1"

        row = conn.execute(sql, params).fetchone()
        if row is None:
            return CellReadResult(False, None, None, "", f"未找到记录: {table_name} ({pk})")
        raw_val = row[0]
        row_label = (
            str(row[1]).strip()
            if label_col and label_col != column_name and row[1] is not None
            else ", ".join(f"{k}={v}" for k, v in pk.items())
        )
        try:
            num_val = _to_float_or_none(raw_val)
        except ValueError:
            return CellReadResult(
                True, None, raw_val, row_label, f"字段 {column_name} 值不可转为数值: {raw_val!r}"
            )
        return CellReadResult(True, num_val, raw_val, row_label)
    except sqlite3.Error as exc:
        return CellReadResult(False, None, None, "", f"SQLite 读取失败: {exc}")
    finally:
        conn.close()


def write_cell(
    workspace_root: Path,
    db_path: str,
    table_name: str,
    pk: dict[str, Any],
    column_name: str,
    value: float,
    *,
    sync_qual_time: bool = True,
    calc_qual_mask: int = MENU_STATE_YC_CALC_MASK,
) -> CellWriteResult:
    """将公式计算结果原子写回目标 SQLite 单元格，并可选同步更新同表 <col>_qual 与 <col>_time。"""
    try:
        abs_path = resolve_db_path(db_path, workspace_root)
    except ValueError as exc:
        return CellWriteResult(False, None, float(value), 0, error=str(exc))
    if not abs_path.exists():
        return CellWriteResult(False, None, float(value), 0, error=f"目标数据库不存在: {db_path}")

    conn = _connect_readwrite(abs_path)
    try:
        pragma = conn.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
        if not pragma:
            return CellWriteResult(False, None, float(value), 0, error=f"目标表不存在: {table_name}")
        col_types = {c[1]: (c[2] or "").upper() for c in pragma}
        valid_cols = set(col_types.keys())
        if column_name not in valid_cols:
            return CellWriteResult(
                False, None, float(value), 0, error=f"目标字段不存在: {table_name}.{column_name}"
            )

        where_sql, where_params = _build_pk_where(pk, valid_cols)
        prev_row = conn.execute(
            f"SELECT {_quote_ident(column_name)} FROM {_quote_ident(table_name)} WHERE {where_sql} LIMIT 1",
            where_params,
        ).fetchone()
        if prev_row is None:
            return CellWriteResult(
                False, None, float(value), 0, error=f"目标记录不存在: {table_name} ({pk})"
            )
        try:
            prev_val = _to_float_or_none(prev_row[0])
        except ValueError:
            prev_val = None

        target_decl = col_types[column_name]
        write_val: int | float = int(round(value)) if "INT" in target_decl else float(value)

        set_clauses = [f"{_quote_ident(column_name)} = ?"]
        set_params: list[Any] = [write_val]
        synced_qual = False
        synced_time = False

        if sync_qual_time:
            base_name = column_name[:-4] if column_name.endswith("_pre") else column_name
            qual_col = f"{base_name}_qual"
            time_col = f"{base_name}_time"
            if qual_col in valid_cols:
                set_clauses.append(f"{_quote_ident(qual_col)} = ?")
                set_params.append(int(calc_qual_mask))
                synced_qual = True
            if time_col in valid_cols:
                set_clauses.append(f"{_quote_ident(time_col)} = ?")
                set_params.append(int(time.time() * 1000))
                synced_time = True

        with conn:
            cur = conn.execute(
                f"UPDATE {_quote_ident(table_name)} SET {', '.join(set_clauses)} WHERE {where_sql}",
                [*set_params, *where_params],
            )
        return CellWriteResult(
            written=cur.rowcount > 0,
            prev_value=prev_val,
            new_value=float(write_val),
            updated_rows=cur.rowcount,
            synced_qual=synced_qual,
            synced_time=synced_time,
        )
    except sqlite3.Error as exc:
        return CellWriteResult(False, None, float(value), 0, error=f"SQLite 写回失败: {exc}")
    finally:
        conn.close()


def _resolve_target_pks(
    conn: sqlite3.Connection,
    table_name: str,
    selector: dict[str, Any],
    pragma_rows: list[tuple[Any, ...]],
) -> list[dict[str, Any]]:
    """根据选择器解析出有序的目标主键列表。"""
    norm = normalize_row_selector(selector)
    mode = norm["mode"]
    if mode == "empty":
        return []
    if mode == "rows":
        return list(norm["pks"])

    # mode == "all": 按主键（或 rowid）升序读取全表主键
    pk_pairs = sorted([(c[5], c[1]) for c in pragma_rows if c[5] > 0], key=lambda x: x[0])
    pk_cols = [name for _, name in pk_pairs]
    uses_rowid = len(pk_cols) == 0
    if uses_rowid:
        rows = conn.execute(f"SELECT rowid FROM {_quote_ident(table_name)} ORDER BY rowid ASC").fetchall()
        return [{"_rowid_": r[0]} for r in rows]
    sel_sql = ", ".join(_quote_ident(c) for c in pk_cols)
    rows = conn.execute(
        f"SELECT {sel_sql} FROM {_quote_ident(table_name)} ORDER BY {sel_sql} ASC"
    ).fetchall()
    return [dict(zip(pk_cols, r)) for r in rows]


def _fetch_rows_for_selector(
    conn: sqlite3.Connection,
    table_name: str,
    norm: dict[str, Any],
    column_name: str,
    pragma: list[tuple[Any, ...]],
    valid_cols: set[str],
    *,
    include_label: bool = True,
) -> list[tuple[dict[str, Any], Any, str]]:
    """批量读取选择器对应的 (pk_dict, raw_value, row_label) 列表，彻底消除 N+1 查询。"""
    mode = norm["mode"]
    if mode == "empty":
        return []

    label_col = (
        next(
            (c for c in ("name", "chn_name", "dev_name", "code", "label") if c in valid_cols and c != column_name),
            None,
        )
        if include_label
        else None
    )
    tbl_q = _quote_ident(table_name)
    col_q = _quote_ident(column_name)
    lbl_sel = f", {_quote_ident(label_col)}" if label_col else ""

    # 1. mode == "all"：单条 SQL 一次性按主键升序读完整个表的目标列
    if mode == "all":
        pk_pairs = sorted([(c[5], c[1]) for c in pragma if c[5] > 0], key=lambda x: x[0])
        pk_cols = [name for _, name in pk_pairs]
        uses_rowid = len(pk_cols) == 0
        if uses_rowid:
            sql = f"SELECT rowid, {col_q}{lbl_sel} FROM {tbl_q} ORDER BY rowid ASC"
            raw_rows = conn.execute(sql).fetchall()
            out: list[tuple[dict[str, Any], Any, str]] = []
            for r in raw_rows:
                pk_d = {"_rowid_": r[0]}
                lbl = str(r[2]).strip() if (label_col and r[2] is not None) else f"_rowid_={r[0]}"
                out.append((pk_d, r[1], lbl))
            return out

        pk_sel = ", ".join(_quote_ident(c) for c in pk_cols)
        n_pk = len(pk_cols)
        sql = f"SELECT {pk_sel}, {col_q}{lbl_sel} FROM {tbl_q} ORDER BY {pk_sel} ASC"
        raw_rows = conn.execute(sql).fetchall()
        out = []
        for r in raw_rows:
            pk_d = dict(zip(pk_cols, r[:n_pk]))
            raw_val = r[n_pk]
            lbl = (
                str(r[n_pk + 1]).strip()
                if (label_col and r[n_pk + 1] is not None)
                else ", ".join(f"{k}={v}" for k, v in pk_d.items())
            )
            out.append((pk_d, raw_val, lbl))
        return out

    # 2. mode == "rows"：单列主键时走分批 IN (...) 查询，保持用户指定的主键顺序
    target_pks: list[dict[str, Any]] = list(norm["pks"])
    if not target_pks:
        return []

    first_keys = tuple(target_pks[0].keys())
    if (
        len(first_keys) == 1
        and all(len(p) == 1 and first_keys[0] in p and p[first_keys[0]] is not None for p in target_pks)
    ):
        pk_key = first_keys[0]
        if pk_key != "_rowid_" and pk_key not in valid_cols:
            raise ValueError(f"主键列不存在: {pk_key}")
        pk_expr = "rowid" if pk_key == "_rowid_" else _quote_ident(pk_key)
        fetched_map: dict[Any, tuple[Any, str]] = {}
        chunk_size = 500
        all_vals = [p[pk_key] for p in target_pks]
        for start in range(0, len(all_vals), chunk_size):
            chunk = all_vals[start : start + chunk_size]
            ph = ",".join("?" for _ in chunk)
            sql = f"SELECT {pk_expr}, {col_q}{lbl_sel} FROM {tbl_q} WHERE {pk_expr} IN ({ph})"
            for r in conn.execute(sql, chunk).fetchall():
                k_val = r[0]
                lbl = str(r[2]).strip() if (label_col and r[2] is not None) else f"{pk_key}={k_val}"
                fetched_map[k_val] = (r[1], lbl)
        out = []
        for pk in target_pks:
            kv = pk[pk_key]
            hit = fetched_map.get(kv)
            if hit is None:
                # 兼容字符串/整数主键类型细微差异的兜底查找
                hit = fetched_map.get(str(kv))
                if hit is None and isinstance(kv, str):
                    try:
                        hit = fetched_map.get(int(kv))
                    except ValueError:
                        pass
            if hit is None:
                raise ValueError(f"未找到记录: {table_name} ({pk})")
            out.append((pk, hit[0], hit[1]))
        return out

    # 3. 复合主键或含 NULL 主键：逐行精确查询（复用连接）
    out = []
    for pk in target_pks:
        where_sql, params = _build_pk_where(pk, valid_cols)
        sql = f"SELECT {col_q}{lbl_sel} FROM {tbl_q} WHERE {where_sql} LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        if row is None:
            raise ValueError(f"未找到记录: {table_name} ({pk})")
        lbl = (
            str(row[1]).strip()
            if (label_col and row[1] is not None)
            else ", ".join(f"{k}={v}" for k, v in pk.items())
        )
        out.append((pk, row[0], lbl))
    return out


def read_vector(
    workspace_root: Path,
    db_path: str,
    table_name: str,
    selector: dict[str, Any] | None,
    column_name: str,
    *,
    default_value: float | None = None,
    io_cache: SQLiteIOCache | None = None,
) -> VectorReadResult:
    """从指定 SQLite 库/表/选择器/列批量读取数值向量（允许 0、1 或多个元素）。"""
    norm = normalize_row_selector(selector)
    if norm["mode"] == "empty":
        return VectorReadResult(ok=True, values=[], pks=[], row_labels=[])

    try:
        abs_path = resolve_db_path(db_path, workspace_root)
    except ValueError as exc:
        return VectorReadResult(ok=False, values=[], pks=[], row_labels=[], error=str(exc))
    if not abs_path.exists():
        return VectorReadResult(ok=False, values=[], pks=[], row_labels=[], error=f"数据库不存在: {db_path}")

    conn = io_cache.get_readonly(abs_path) if io_cache is not None else _connect_readonly(abs_path)
    try:
        pragma = (
            io_cache.get_pragma(conn, abs_path, table_name)
            if io_cache is not None
            else conn.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
        )
        if not pragma:
            return VectorReadResult(ok=False, values=[], pks=[], row_labels=[], error=f"表不存在: {table_name}")
        col_types = {c[1]: (c[2] or "").upper() for c in pragma}
        valid_cols = set(col_types.keys())
        if column_name not in valid_cols:
            return VectorReadResult(
                ok=False, values=[], pks=[], row_labels=[], error=f"字段不存在: {table_name}.{column_name}"
            )
        target_col_type = col_types[column_name]

        rows = _fetch_rows_for_selector(
            conn, table_name, norm, column_name, pragma, valid_cols, include_label=True
        )
        if not rows:
            return VectorReadResult(
                ok=True, values=[], pks=[], row_labels=[], db_values=[], col_type=target_col_type
            )

        values: list[float | None] = []
        db_values: list[float | None] = []
        resolved_pks: list[dict[str, Any]] = []
        labels: list[str] = []

        for pk, raw_val, lbl in rows:
            try:
                raw_num = _to_float_or_none(raw_val)
            except ValueError:
                return VectorReadResult(
                    ok=False,
                    values=values,
                    pks=resolved_pks,
                    row_labels=labels,
                    error=f"字段 {column_name} 值不可转为数值: {raw_val!r}",
                    db_values=db_values,
                    col_type=target_col_type,
                )
            db_values.append(raw_num)
            num = float(default_value) if (raw_num is None and default_value is not None) else raw_num
            values.append(num)
            resolved_pks.append(pk)
            labels.append(lbl)

        return VectorReadResult(
            ok=True,
            values=values,
            pks=resolved_pks,
            row_labels=labels,
            db_values=db_values,
            col_type=target_col_type,
        )
    except (sqlite3.Error, ValueError) as exc:
        return VectorReadResult(ok=False, values=[], pks=[], row_labels=[], error=f"SQLite 读取失败: {exc}")
    finally:
        if io_cache is None:
            conn.close()


def write_vector(
    workspace_root: Path,
    db_path: str,
    table_name: str,
    selector: dict[str, Any] | None,
    column_name: str,
    values: list[float],
    *,
    sync_qual_time: bool = True,
    calc_qual_mask: int = MENU_STATE_YC_CALC_MASK,
    only_if_changed: bool = True,
    change_tol: float = 1e-12,
    io_cache: SQLiteIOCache | None = None,
) -> VectorWriteResult:
    """将计算后的数值向量原子批量写回目标 SQLite 的 0 / 1 / 多行记录。

    支持：
    - 目标 0 行：安全空操作（updated_rows=0）
    - values 长度 == 目标行数：按序逐行写回
    - values 长度 == 1 且目标行数 > 1：自动广播到全部目标行
    - only_if_changed=True（默认）：仅对值发生变化的记录执行批量 UPDATE，未变化行不触发写锁与 _qual/_time 刷新
    """
    norm = normalize_row_selector(selector)
    if norm["mode"] == "empty":
        return VectorWriteResult(
            written=False, prev_values=[], new_values=[], updated_rows=0, ok=True, unchanged_rows=0
        )

    try:
        abs_path = resolve_db_path(db_path, workspace_root)
    except ValueError as exc:
        return VectorWriteResult(
            written=False, prev_values=[], new_values=[], updated_rows=0, error=str(exc), ok=False
        )
    if not abs_path.exists():
        return VectorWriteResult(
            written=False,
            prev_values=[],
            new_values=[],
            updated_rows=0,
            error=f"目标数据库不存在: {db_path}",
            ok=False,
        )

    conn = io_cache.get_readwrite(abs_path) if io_cache is not None else _connect_readwrite(abs_path)
    try:
        pragma = (
            io_cache.get_pragma(conn, abs_path, table_name)
            if io_cache is not None
            else conn.execute(f"PRAGMA table_info({_quote_ident(table_name)})").fetchall()
        )
        if not pragma:
            return VectorWriteResult(
                written=False,
                prev_values=[],
                new_values=[],
                updated_rows=0,
                error=f"目标表不存在: {table_name}",
                ok=False,
            )
        col_types = {c[1]: (c[2] or "").upper() for c in pragma}
        valid_cols = set(col_types.keys())
        if column_name not in valid_cols:
            return VectorWriteResult(
                written=False,
                prev_values=[],
                new_values=[],
                updated_rows=0,
                error=f"目标字段不存在: {table_name}.{column_name}",
                ok=False,
            )

        # 一次性批量读取全部目标行当前值，彻底消除 N+1 SELECT
        fetched = _fetch_rows_for_selector(
            conn, table_name, norm, column_name, pragma, valid_cols, include_label=False
        )
        if not fetched:
            return VectorWriteResult(
                written=False, prev_values=[], new_values=[], updated_rows=0, ok=True, unchanged_rows=0
            )

        if len(values) == 1 and len(fetched) > 1:
            write_seq = [float(values[0])] * len(fetched)
        elif len(values) == len(fetched):
            write_seq = [float(v) for v in values]
        else:
            return VectorWriteResult(
                written=False,
                prev_values=[],
                new_values=[],
                updated_rows=0,
                error=f"写回向量长度不匹配：代码输出 {len(values)} 个元素，但目标绑定了 {len(fetched)} 行",
                ok=False,
            )

        target_decl = col_types[column_name]
        base_name = column_name[:-4] if column_name.endswith("_pre") else column_name
        qual_col = f"{base_name}_qual"
        time_col = f"{base_name}_time"
        do_qual = sync_qual_time and qual_col in valid_cols
        do_time = sync_qual_time and time_col in valid_cols

        prev_values: list[float | None] = []
        new_values: list[float] = []
        # 按 where_sql 模板分组以便用 executemany 一次性批量更新
        grouped_updates: dict[str, list[list[Any]]] = {}
        unchanged_rows = 0
        now_ms = int(time.time() * 1000)

        for (pk, raw_prev, _), val in zip(fetched, write_seq):
            try:
                prev_val = _to_float_or_none(raw_prev)
            except ValueError:
                prev_val = None
            prev_values.append(prev_val)

            wval = _coerce_target_value(val, target_decl)
            new_values.append(float(wval))

            if only_if_changed and _values_equal(prev_val, float(wval), col_type=target_decl, tol=change_tol):
                unchanged_rows += 1
                continue

            where_sql, where_params = _build_pk_where(pk, valid_cols)
            row_params: list[Any] = [wval]
            if do_qual:
                row_params.append(int(calc_qual_mask))
            if do_time:
                row_params.append(now_ms)
            row_params.extend(where_params)
            grouped_updates.setdefault(where_sql, []).append(row_params)

        # 全部行均无变化：跳过写事务，避免无意义的 SQLite 写锁与时间戳刷新
        if not grouped_updates:
            return VectorWriteResult(
                written=False,
                prev_values=prev_values,
                new_values=new_values,
                updated_rows=0,
                synced_qual=False,
                synced_time=False,
                ok=True,
                unchanged_rows=unchanged_rows,
            )

        set_clauses = [f"{_quote_ident(column_name)} = ?"]
        if do_qual:
            set_clauses.append(f"{_quote_ident(qual_col)} = ?")
        if do_time:
            set_clauses.append(f"{_quote_ident(time_col)} = ?")
        set_sql = ", ".join(set_clauses)
        tbl_q = _quote_ident(table_name)

        updated_rows = 0
        with conn:
            for where_sql, param_rows in grouped_updates.items():
                sql = f"UPDATE {tbl_q} SET {set_sql} WHERE {where_sql}"
                cur = conn.executemany(sql, param_rows)
                updated_rows += cur.rowcount if cur.rowcount >= 0 else len(param_rows)

        return VectorWriteResult(
            written=updated_rows > 0,
            prev_values=prev_values,
            new_values=new_values,
            updated_rows=updated_rows,
            synced_qual=do_qual and updated_rows > 0,
            synced_time=do_time and updated_rows > 0,
            ok=True,
            unchanged_rows=unchanged_rows,
        )
    except (sqlite3.Error, ValueError) as exc:
        return VectorWriteResult(
            written=False,
            prev_values=[],
            new_values=[],
            updated_rows=0,
            error=f"SQLite 写回失败: {exc}",
            ok=False,
        )
    finally:
        if io_cache is None:
            conn.close()


def validate_operand_target(
    workspace_root: Path,
    db_path: str,
    table_name: str,
    pk: dict[str, Any],
    column_name: str,
) -> tuple[bool, str, dict[str, Any]]:
    """校验单个变量向量定位是否有效且指向数值字段（允许空向量 []）。"""
    norm = normalize_row_selector(pk)
    if norm["mode"] == "empty" and (not db_path or not table_name or not column_name):
        return True, "", {"db_path": db_path, "count": 0, "values": []}
    if not db_path or not table_name or not column_name:
        return False, "库路径、表名与字段名均不能为空", {}
    try:
        rel_path = normalize_relative_db_path(db_path, workspace_root)
        meta = describe_table(workspace_root, rel_path, table_name)
    except Exception as exc:
        return False, str(exc), {}

    col_info = next((c for c in meta["columns"] if c["name"] == column_name), None)
    if col_info is None:
        return False, f"字段不存在: {table_name}.{column_name}", {}
    if not col_info["is_numeric"]:
        return (
            False,
            f"字段 {table_name}.{column_name} 类型为 {col_info['sqlite_type'] or 'TEXT'}，非数值计算字段",
            {"column": col_info},
        )
    if norm["mode"] == "empty":
        return True, "", {"db_path": rel_path, "count": 0, "values": [], "column": col_info}
    vec = read_vector(workspace_root, rel_path, table_name, norm, column_name)
    if not vec.ok:
        return False, vec.error or "读取向量失败", {"column": col_info}
    return True, "", {
        "db_path": rel_path,
        "count": len(vec.values),
        "values": vec.values,
        "row_label": ", ".join(vec.row_labels[:3]),
        "current_value": vec.values[0] if vec.values else None,
        "column": col_info,
    }
