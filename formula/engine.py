"""公式计算引擎与统一 Python 调用接口（自定义变量、read/write/readwrite 角色、默认向量模型）。"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import FormulaConfig, normalize_relative_db_path
from .parser import (
    FormulaEvalError,
    FormulaSyntaxError,
    extract_unbound_vars,
    normalize_role,
    parse_formula,
    rename_identifier_in_code,
    validate_expression,
    validate_var_name,
)
from .sqlite_io import (
    MENU_STATE_YC_CALC_MASK,
    SQLiteIOCache,
    VectorWriteResult,
    build_database_tree,
    describe_table,
    has_vector_changed,
    list_tables,
    normalize_row_selector,
    query_table_rows,
    read_vector,
    scan_databases,
    validate_operand_target,
    write_vector,
)
from .store import FormulaStore


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _first_num(seq: list[float | None] | list[float] | None) -> float | None:
    if not seq:
        return None
    val = seq[0]
    return None if val is None else float(val)


@dataclass
class OperandSnapshot:
    """单个变量向量在某次计算中的读写快照。"""

    slot_index: int
    var_name: str
    role: str  # read | write | readwrite
    db_path: str
    table_name: str
    pk: dict[str, Any]
    column_name: str
    display_name: str
    count: int = 0
    values_before: list[float | None] = field(default_factory=list)
    values_after: list[float | None] = field(default_factory=list)
    row_labels: list[str] = field(default_factory=list)
    value_before: float | None = None
    value_after: float | None = None
    changed: bool = False
    written: bool = False
    updated_rows: int = 0
    unchanged_rows: int = 0
    ok: bool = True
    used_default: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationResult:
    """公式语法、自定义变量名与 SQLite 向量定位校核结果。"""

    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    referenced_vars: list[str] = field(default_factory=list)
    assigned_vars: list[str] = field(default_factory=list)
    used_functions: list[str] = field(default_factory=list)
    operand_checks: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CalcResult:
    """单条公式的执行结果。"""

    formula_id: int | None
    code: str
    name: str
    ok: bool
    status: str
    prev_output: float | None
    output_value: float | None
    written: bool
    write_back: bool
    synced_qual: bool
    synced_time: bool
    duration_ms: float
    run_at: str
    epoch_ms: int
    error: str = ""
    error_lineno: int | None = None
    error_line: str = ""
    outputs: dict[str, list[float]] = field(default_factory=dict)
    operands: list[OperandSnapshot] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["operands"] = [op.to_dict() for op in self.operands]
        return data


@dataclass
class BatchCalcResult:
    """批量公式执行汇总结果。"""

    total: int
    succeeded: int
    failed: int
    skipped: int
    duration_ms: float
    run_at: str
    results: list[CalcResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "skipped": self.skipped,
            "duration_ms": self.duration_ms,
            "run_at": self.run_at,
            "results": [r.to_dict() for r in self.results],
        }


class FormulaEngine:
    """面向多级 SQLite 数据库的向量化 Python 公式引擎。"""

    def __init__(
        self,
        formula_db: str | Path | None = None,
        workspace_root: str | Path | None = None,
        *,
        workspace: str | Path | None = None,
        runtime: str | None = None,
        scene: str | None = None,
        history_limit_per_formula: int = 500,
        db_writer: Callable[..., VectorWriteResult] | None = None,
        change_tol: float = 1e-12,
    ) -> None:
        self.config = FormulaConfig.from_env(
            workspace_root=workspace_root,
            formula_db=formula_db,
            workspace=workspace,
            runtime=runtime,
            scene=scene,
        )
        self.store = FormulaStore(
            self.config.formula_db,
            self.config.workspace_root,
            history_limit_per_formula=history_limit_per_formula,
        )
        self._db_writer: Callable[..., VectorWriteResult] = db_writer or write_vector
        self.change_tol: float = max(0.0, float(change_tol))
        self._calc_lock = threading.RLock()
        self._event_lock = threading.Lock()
        self._db_scan_lock = threading.Lock()
        self._db_scan_cache: dict[bool, tuple[float, list[dict[str, Any]]]] = {}
        self._db_scan_ttl_s: float = 10.0
        self._event_seq: int = 0
        self._event_log: deque[dict[str, Any]] = deque(maxlen=120)

    @property
    def workspace_root(self) -> Path:
        return self.config.workspace_root

    @property
    def workspace(self) -> Path:
        return self.config.workspace_root

    @property
    def runtime(self) -> str:
        return self.config.runtime

    @property
    def scene(self) -> str:
        return self.config.scene

    @property
    def formula_db(self) -> Path:
        return self.config.formula_db

    # -------------------- 代理定义与元信息查询 --------------------

    def list_types(self) -> list[dict[str, Any]]:
        return self.store.list_types()

    def create_type(self, name: str, sort_order: int | None = None, remark: str = "") -> dict[str, Any]:
        return self.store.create_type(name, sort_order=sort_order, remark=remark)

    def update_type(
        self,
        type_id: int,
        *,
        name: str | None = None,
        sort_order: int | None = None,
        remark: str | None = None,
    ) -> dict[str, Any]:
        return self.store.update_type(type_id, name=name, sort_order=sort_order, remark=remark)

    def delete_type(self, type_id: int) -> None:
        self.store.delete_type(type_id)

    def clear_type_formulas(self, type_id: int) -> int:
        return self.store.clear_type_formulas(type_id)

    def list_formulas(
        self,
        *,
        formula_type: int | None = None,
        target_app: str | None = None,
        enabled: bool | None = None,
        search: str = "",
    ) -> list[dict[str, Any]]:
        return self.store.list_formulas(
            formula_type=formula_type,
            target_app=target_app,
            enabled=enabled,
            search=search,
        )

    def get_formula(self, formula_id: int) -> dict[str, Any] | None:
        return self.store.get_formula(formula_id)

    def get_formula_by_code(self, code: str) -> dict[str, Any] | None:
        return self.store.get_formula_by_code(code)

    def create_formula(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.store.create_formula(payload)

    def update_formula(self, formula_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        return self.store.update_formula(formula_id, payload)

    def copy_formula(self, formula_id: int) -> dict[str, Any]:
        return self.store.copy_formula(formula_id)

    def delete_formula(self, formula_id: int) -> None:
        self.store.delete_formula(formula_id)

    # -------------------- 多级目录 SQLite 浏览代理 --------------------

    def scan_databases(
        self, *, include_hidden: bool = False, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        """扫描工作根目录下的 SQLite 数据库（带 10s 线程安全短缓存，避免高频重复扫盘）。"""
        key = bool(include_hidden)
        now = time.monotonic()
        if not force_refresh:
            with self._db_scan_lock:
                cached = self._db_scan_cache.get(key)
                if cached is not None and (now - cached[0]) < self._db_scan_ttl_s:
                    return [dict(item) for item in cached[1]]
        items = scan_databases(self.workspace_root, include_hidden=key)
        with self._db_scan_lock:
            self._db_scan_cache[key] = (time.monotonic(), [dict(item) for item in items])
        return items

    def build_database_tree(
        self,
        *,
        include_hidden: bool = False,
        force_refresh: bool = False,
        dbs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """构建多级数据库目录树（优先复用 scan_databases 缓存结果，杜绝双倍扫盘）。"""
        resolved_dbs = (
            dbs
            if dbs is not None
            else self.scan_databases(include_hidden=include_hidden, force_refresh=force_refresh)
        )
        return build_database_tree(
            self.workspace_root, include_hidden=include_hidden, dbs=resolved_dbs
        )

    def list_db_tables(
        self,
        db_path: str,
        *,
        include_internal: bool = False,
        exact_counts: bool = False,
    ) -> list[dict[str, Any]]:
        return list_tables(
            self.workspace_root,
            db_path,
            include_internal=include_internal,
            exact_counts=exact_counts,
        )

    def describe_db_table(self, db_path: str, table_name: str) -> dict[str, Any]:
        return describe_table(self.workspace_root, db_path, table_name)

    def query_db_rows(
        self,
        db_path: str,
        table_name: str,
        *,
        search: str = "",
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        return query_table_rows(
            self.workspace_root, db_path, table_name, search=search, page=page, page_size=page_size
        )

    # -------------------- 校核逻辑 --------------------

    def _resolve_formula_obj(self, target: int | str | dict[str, Any]) -> dict[str, Any]:
        if isinstance(target, dict):
            return target
        if isinstance(target, int):
            obj = self.store.get_formula(target)
            if obj is None:
                raise KeyError(f"公式不存在: id={target}")
            return obj
        if isinstance(target, str):
            obj = self.store.get_formula_by_code(target)
            if obj is None:
                raise KeyError(f"公式不存在: code={target}")
            return obj
        raise TypeError(f"不支持的公式参数类型: {type(target).__name__}")

    def validate_formula(
        self,
        target: int | str | dict[str, Any],
        *,
        check_databases: bool = True,
    ) -> ValidationResult:
        """全面校核 Python 语法、自定义变量名、角色配置与 SQLite 向量定位（允许空向量 []）。"""
        fdef = self._resolve_formula_obj(target)
        expr = str(fdef.get("formula_string") or "").strip()
        operands = list(fdef.get("operands") or [])

        errors: list[str] = []
        warnings: list[str] = []

        if not operands:
            errors.append("至少需要定义一个变量绑定")

        seen_names: set[str] = set()
        writable_vars: list[str] = []
        parsed_ops: list[tuple[int, str, str, dict[str, Any]]] = []
        for idx, op in enumerate(operands, start=1):
            slot = int(op.get("slot_index") or idx)
            vname = str(op.get("var_name") or "").strip()
            ok_name, err_name = validate_var_name(vname)
            if not ok_name:
                errors.append(f"第 {idx} 行变量: {err_name}")
            elif vname in seen_names:
                errors.append(f"变量名重复: '{vname}'")
            else:
                seen_names.add(vname)

            try:
                role = normalize_role(op.get("role"), default="read")
            except ValueError as exc:
                errors.append(f"变量 '{vname or idx}': {exc}")
                role = "read"

            if role in ("write", "readwrite") and ok_name:
                writable_vars.append(vname)
            parsed_ops.append((slot, vname, role, op))

        syntax_ok, syntax_errors, parsed = validate_expression(
            expr, writable_vars=writable_vars, require_assignment=True
        )
        errors.extend(syntax_errors)

        referenced = parsed.referenced_vars if parsed else []
        assigned = parsed.assigned_vars if parsed else []
        used_funcs = parsed.used_functions if parsed else []

        for _, vname, role, _ in parsed_ops:
            if role == "read" and vname and vname in assigned:
                warnings.append(f"只读变量 '{vname}' 在代码中被赋值，但运行后不会写回数据库")

        operand_checks: list[dict[str, Any]] = []
        for slot, vname, role, op in parsed_ops:
            db_path = str(op.get("db_path") or "").strip()
            table_name = str(op.get("table_name") or "").strip()
            col_name = str(op.get("column_name") or "").strip()
            selector = normalize_row_selector(op.get("pk"))

            if not db_path and selector["mode"] == "empty":
                warnings.append(f"变量 '{vname or slot}' 当前为空向量 []（未绑定行）")
                operand_checks.append(
                    {"slot_index": slot, "var_name": vname, "role": role, "ok": True, "count": 0, "error": ""}
                )
                continue

            if not check_databases:
                operand_checks.append(
                    {"slot_index": slot, "var_name": vname, "role": role, "ok": True, "error": ""}
                )
                continue

            ok, err, detail = validate_operand_target(
                self.workspace_root, db_path, table_name, selector, col_name
            )
            if not ok:
                errors.append(f"变量 '{vname}': {err}")
            elif detail.get("count", 0) == 0:
                warnings.append(f"变量 '{vname}' 向量为空 []（0 行）")
            operand_checks.append(
                {
                    "slot_index": slot,
                    "var_name": vname,
                    "role": role,
                    "ok": ok,
                    "error": err,
                    "count": detail.get("count", 0),
                    "values": detail.get("values", []),
                    "row_label": detail.get("row_label", ""),
                }
            )

        return ValidationResult(
            valid=syntax_ok and len(errors) == 0,
            errors=errors,
            warnings=warnings,
            referenced_vars=referenced,
            assigned_vars=assigned,
            used_functions=used_funcs,
            operand_checks=operand_checks,
        )

    # -------------------- 核心单条与批量计算 --------------------

    def _execute_formula_dict(
        self,
        fdef: dict[str, Any],
        *,
        write_back: bool = True,
        record_history: bool = True,
        overrides: dict[str, Any] | None = None,
        io_cache: SQLiteIOCache | None = None,
    ) -> CalcResult:
        t0 = time.perf_counter()
        run_at = _now_iso()
        epoch_ms = int(time.time() * 1000)
        fid = fdef.get("id")
        code = str(fdef.get("code") or "")
        name = str(fdef.get("name") or "")
        expr = str(fdef.get("formula_string") or "").strip()
        sync_qual_time = bool(fdef.get("sync_qual_time", True))
        operands_raw = sorted(
            fdef.get("operands") or [],
            key=lambda x: int(x.get("slot_index") or 0),
        )

        snapshots: list[OperandSnapshot] = []
        env: dict[str, Any] = {}
        outputs: dict[str, list[float]] = {}
        prev_output: float | None = None
        primary_output_var: str | None = None
        synced_qual_any = False
        synced_time_any = False
        written_any = False

        local_cache: SQLiteIOCache | None = None
        active_cache = io_cache
        if active_cache is None:
            local_cache = SQLiteIOCache()
            active_cache = local_cache

        try:
            parsed = parse_formula(expr, require_assignment=True)
            tracked_vars: list[str] = []
            # 记录 (快照, 变量配置, 数据库真实原值向量, 目标列类型)
            writable_ops: list[tuple[OperandSnapshot, dict[str, Any], list[float | None], str]] = []
            seen_names: set[str] = set()

            # 1. 校验变量名并按向量模式读取 SQLite 当前值（默认均为 list，可能为空 [] 或多元素）
            for idx, op in enumerate(operands_raw, start=1):
                slot = int(op.get("slot_index") or idx)
                vname = str(op.get("var_name") or "").strip()
                ok_name, err_name = validate_var_name(vname)
                if not ok_name:
                    raise FormulaEvalError(err_name)
                if vname in seen_names:
                    raise FormulaEvalError(f"变量名重复: '{vname}'")
                seen_names.add(vname)
                tracked_vars.append(vname)

                role = normalize_role(op.get("role"), default="read")
                db_path = str(op.get("db_path") or "").strip()
                table_name = str(op.get("table_name") or "").strip()
                selector = normalize_row_selector(op.get("pk"))
                col_name = str(op.get("column_name") or "").strip()
                disp = str(op.get("display_name") or "").strip()
                default_val = op.get("default_value")

                is_readable = role in ("read", "readwrite")
                is_writable = role in ("write", "readwrite")
                if is_writable and primary_output_var is None:
                    primary_output_var = vname

                # 试算覆写值（支持传列表或标量，统一按向量注入）
                if overrides and vname in overrides:
                    raw_ov = overrides[vname]
                    ov_vec = [float(x) for x in raw_ov] if isinstance(raw_ov, (list, tuple)) else [float(raw_ov)]
                    env[vname] = list(ov_vec)
                    if vname == primary_output_var:
                        prev_output = _first_num(ov_vec)
                    snap = OperandSnapshot(
                        slot_index=slot,
                        var_name=vname,
                        role=role,
                        db_path=db_path,
                        table_name=table_name,
                        pk=selector,
                        column_name=col_name,
                        display_name=disp or f"{table_name}.{col_name}",
                        count=len(ov_vec),
                        values_before=list(ov_vec),
                        values_after=list(ov_vec),
                        row_labels=[f"#{i + 1}" for i in range(len(ov_vec))],
                        value_before=_first_num(ov_vec),
                        value_after=_first_num(ov_vec),
                        ok=True,
                    )
                    snapshots.append(snap)
                    if is_writable:
                        writable_ops.append((snap, op, list(ov_vec), ""))
                    continue

                # 空向量或未选定行：合法注入空列表 []
                if selector["mode"] == "empty" or (not db_path and not table_name and not col_name):
                    env[vname] = []
                    snap = OperandSnapshot(
                        slot_index=slot,
                        var_name=vname,
                        role=role,
                        db_path=db_path,
                        table_name=table_name,
                        pk=selector,
                        column_name=col_name,
                        display_name=disp,
                        count=0,
                        values_before=[],
                        values_after=[],
                        row_labels=[],
                        value_before=None,
                        value_after=None,
                        ok=True,
                    )
                    snapshots.append(snap)
                    if is_writable:
                        writable_ops.append((snap, op, [], ""))
                    continue

                # 有非空行定位但库/表/列不完整 -> 报错
                if not db_path or not table_name or not col_name:
                    err_txt = f"变量 '{vname}' 的 SQLite 库、表名或字段尚未选择完整"
                    snapshots.append(
                        OperandSnapshot(
                            slot_index=slot,
                            var_name=vname,
                            role=role,
                            db_path=db_path,
                            table_name=table_name,
                            pk=selector,
                            column_name=col_name,
                            display_name=disp,
                            ok=False,
                            error=err_txt,
                        )
                    )
                    raise FormulaEvalError(err_txt)

                vec = read_vector(
                    self.workspace_root,
                    db_path,
                    table_name,
                    selector,
                    col_name,
                    default_value=default_val if is_readable else None,
                    io_cache=active_cache,
                )
                resolved_label = disp or (
                    f"{table_name}.{col_name}[{len(vec.values)}]" if table_name else col_name
                )
                if not vec.ok:
                    snapshots.append(
                        OperandSnapshot(
                            slot_index=slot,
                            var_name=vname,
                            role=role,
                            db_path=db_path,
                            table_name=table_name,
                            pk=selector,
                            column_name=col_name,
                            display_name=resolved_label,
                            ok=False,
                            error=vec.error or "读取向量失败",
                        )
                    )
                    raise FormulaEvalError(f"读取变量 '{vname}' 失败: {vec.error or '读取向量失败'}")

                # 选取出来的变量默认为向量 (list)，read / readwrite 注入读出的列表，write 注入空列表 []
                env[vname] = list(vec.values) if is_readable else []
                if vname == primary_output_var:
                    prev_output = _first_num(vec.values)

                snap = OperandSnapshot(
                    slot_index=slot,
                    var_name=vname,
                    role=role,
                    db_path=db_path,
                    table_name=table_name,
                    pk=selector,
                    column_name=col_name,
                    display_name=resolved_label,
                    count=len(vec.values),
                    values_before=list(vec.values),
                    values_after=list(vec.values) if is_readable else [],
                    row_labels=list(vec.row_labels[:256]),
                    value_before=_first_num(vec.values),
                    value_after=_first_num(vec.values) if is_readable else None,
                    ok=True,
                )
                snapshots.append(snap)
                if is_writable:
                    db_before = list(vec.db_values) if len(vec.db_values) == len(vec.values) else list(vec.values)
                    writable_ops.append((snap, op, db_before, vec.col_type))

            if not writable_ops:
                raise FormulaEvalError("公式至少需要定义一个「只写」或「可读写」变量")

            # 2. 执行原生 Python 代码 (exec)
            after_env = parsed.evaluate(env, tracked_vars=tracked_vars)

            # 更新所有快照中的执行后向量
            for snap in snapshots:
                if snap.var_name in after_env:
                    snap.values_after = list(after_env[snap.var_name])
                    snap.value_after = _first_num(snap.values_after)

            # 3. 收集并按需回写所有 write / readwrite 变量（仅值有变化时调用数据库接口，read 变量绝不写回）
            for snap, op, db_before, col_type in writable_ops:
                vname = snap.var_name
                if vname not in after_env:
                    if snap.role == "write" or vname in parsed.assigned_vars:
                        raise FormulaEvalError(f"可写变量 '{vname}' 执行后未得到结果")
                    continue
                new_vec = list(after_env[vname])
                outputs[vname] = new_vec
                selector = normalize_row_selector(op.get("pk"))

                # 仅当目标向量值相对数据库原值发生变化时才触发数据库回写接口
                changed = has_vector_changed(
                    db_before, new_vec, col_type=col_type, tol=self.change_tol
                )
                snap.changed = changed

                if write_back and selector["mode"] != "empty" and op.get("db_path"):
                    if not changed:
                        # 值无变化：直接跳过调用数据库回写接口
                        if len(new_vec) == 1 and len(db_before) > 1:
                            expanded = [float(new_vec[0])] * len(db_before)
                            snap.values_after = expanded
                            snap.value_after = _first_num(expanded)
                            outputs[vname] = expanded
                        snap.written = False
                        snap.updated_rows = 0
                        snap.unchanged_rows = len(db_before)
                        continue

                    write_kwargs: dict[str, Any] = {
                        "sync_qual_time": sync_qual_time,
                        "calc_qual_mask": MENU_STATE_YC_CALC_MASK,
                        "only_if_changed": True,
                        "change_tol": self.change_tol,
                    }
                    if self._db_writer is write_vector:
                        write_kwargs["io_cache"] = active_cache

                    wres = self._db_writer(
                        self.workspace_root,
                        str(op["db_path"]),
                        str(op["table_name"]),
                        selector,
                        str(op["column_name"]),
                        new_vec,
                        **write_kwargs,
                    )
                    if not wres.ok:
                        snap.ok = False
                        snap.error = wres.error or "写回失败"
                        raise FormulaEvalError(f"写回变量 '{vname}' 失败: {snap.error}")
                    snap.written = wres.written and wres.updated_rows > 0
                    snap.updated_rows = wres.updated_rows
                    snap.unchanged_rows = wres.unchanged_rows
                    snap.changed = wres.updated_rows > 0
                    snap.values_after = list(wres.new_values)
                    snap.value_after = _first_num(wres.new_values)
                    outputs[vname] = list(wres.new_values)
                    written_any = written_any or snap.written
                    synced_qual_any = synced_qual_any or wres.synced_qual
                    synced_time_any = synced_time_any or wres.synced_time

            if not outputs:
                raise FormulaEvalError("Python 代码未对任何可写变量产生输出结果")

            primary_vec = (
                outputs[primary_output_var]
                if primary_output_var and primary_output_var in outputs
                else next(iter(outputs.values()))
            )
            primary_val = _first_num(primary_vec)

            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            result = CalcResult(
                formula_id=fid,
                code=code,
                name=name,
                ok=True,
                status="ok",
                prev_output=prev_output,
                output_value=primary_val,
                written=written_any,
                write_back=write_back,
                synced_qual=synced_qual_any,
                synced_time=synced_time_any,
                duration_ms=duration_ms,
                run_at=run_at,
                epoch_ms=epoch_ms,
                error="",
                outputs=outputs,
                operands=snapshots,
            )
        except Exception as exc:
            from .runtime_log import get_runtime_logger
            rlog = get_runtime_logger()
            if rlog is not None:
                rlog.log_throttled(f"formula:eval:{fid}:{type(exc).__name__}", "ERROR", "formula", "eval_failed", f"公式计算失败 id={fid} code={code} name={name}", cooldown_sec=60.0, exc=exc)
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            err_lineno = getattr(exc, "lineno", None)
            err_line = getattr(exc, "code_line", "")
            result = CalcResult(
                formula_id=fid,
                code=code,
                name=name,
                ok=False,
                status="error",
                prev_output=prev_output,
                output_value=None,
                written=False,
                write_back=write_back,
                synced_qual=False,
                synced_time=False,
                duration_ms=duration_ms,
                run_at=run_at,
                epoch_ms=epoch_ms,
                error=str(exc),
                error_lineno=err_lineno,
                error_line=err_line,
                outputs=outputs,
                operands=snapshots,
            )
        finally:
            if local_cache is not None:
                local_cache.close()

        if record_history and fid is not None:
            self.store.record_calc_result(
                formula_id=int(fid),
                status=result.status,
                run_at=result.run_at,
                epoch_ms=result.epoch_ms,
                duration_ms=result.duration_ms,
                prev_output=result.prev_output,
                output_value=result.output_value,
                write_back=result.written,
                operand_snapshot=[s.to_dict() for s in result.operands],
                error_message=result.error,
            )
        return result

    def preview_formula(
        self,
        target: int | str | dict[str, Any],
        *,
        overrides: dict[str, Any] | None = None,
    ) -> CalcResult:
        fdef = self._resolve_formula_obj(target)
        return self._execute_formula_dict(
            fdef, write_back=False, record_history=False, overrides=overrides
        )

    def calc_formula(
        self,
        formula_id: int,
        *,
        write_back: bool = True,
        record_history: bool = True,
    ) -> CalcResult:
        with self._calc_lock:
            fdef = self._resolve_formula_obj(int(formula_id))
            return self._execute_formula_dict(
                fdef, write_back=write_back, record_history=record_history
            )

    def calc_by_code(
        self,
        code: str,
        *,
        write_back: bool = True,
        record_history: bool = True,
    ) -> CalcResult:
        with self._calc_lock:
            fdef = self._resolve_formula_obj(code)
            return self._execute_formula_dict(
                fdef, write_back=write_back, record_history=record_history
            )

    def calc_all(
        self,
        *,
        formula_type: int | None = None,
        target_app: str | None = None,
        only_enabled: bool = True,
        write_back: bool = True,
        record_history: bool = True,
    ) -> BatchCalcResult:
        with self._calc_lock:
            t0 = time.perf_counter()
            run_at = _now_iso()
            formulas = self.store.list_formulas(
                formula_type=formula_type,
                target_app=target_app,
                enabled=True if only_enabled else None,
            )
            results: list[CalcResult] = []
            pending_records: list[dict[str, Any]] = []
            succeeded = 0
            failed = 0
            with SQLiteIOCache() as io_cache:
                for fdef in formulas:
                    res = self._execute_formula_dict(
                        fdef,
                        write_back=write_back,
                        record_history=False,
                        io_cache=io_cache,
                    )
                    results.append(res)
                    if res.ok:
                        succeeded += 1
                    else:
                        failed += 1
                    if record_history and res.formula_id is not None:
                        pending_records.append(
                            {
                                "formula_id": int(res.formula_id),
                                "status": res.status,
                                "run_at": res.run_at,
                                "epoch_ms": res.epoch_ms,
                                "duration_ms": res.duration_ms,
                                "prev_output": res.prev_output,
                                "output_value": res.output_value,
                                "write_back": res.written,
                                "operand_snapshot": [s.to_dict() for s in res.operands],
                                "error_message": res.error,
                            }
                        )
            if pending_records:
                self.store.record_calc_results_batch(pending_records)
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return BatchCalcResult(
                total=len(formulas),
                succeeded=succeeded,
                failed=failed,
                skipped=0,
                duration_ms=duration_ms,
                run_at=run_at,
                results=results,
            )

    def calc_due(
        self,
        *,
        now_ms: int | None = None,
        target_app: str | None = None,
        write_back: bool = True,
    ) -> BatchCalcResult:
        with self._calc_lock:
            t0 = time.perf_counter()
            run_at = _now_iso()
            current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
            formulas = self.store.list_formulas(target_app=target_app, enabled=True)
            results: list[CalcResult] = []
            pending_records: list[dict[str, Any]] = []
            succeeded = 0
            failed = 0
            skipped = 0
            with SQLiteIOCache() as io_cache:
                for fdef in formulas:
                    if int(fdef.get("update_type", 1)) != 1:
                        skipped += 1
                        continue
                    period_ms = max(1, int(fdef.get("update_time", 5))) * 1000
                    last_ms = fdef["runtime"].get("last_epoch_ms")
                    if last_ms is not None and (current_ms - int(last_ms)) < period_ms:
                        skipped += 1
                        continue
                    res = self._execute_formula_dict(
                        fdef,
                        write_back=write_back,
                        record_history=False,
                        io_cache=io_cache,
                    )
                    results.append(res)
                    if res.ok:
                        succeeded += 1
                    else:
                        failed += 1
                    if res.formula_id is not None:
                        pending_records.append(
                            {
                                "formula_id": int(res.formula_id),
                                "status": res.status,
                                "run_at": res.run_at,
                                "epoch_ms": res.epoch_ms,
                                "duration_ms": res.duration_ms,
                                "prev_output": res.prev_output,
                                "output_value": res.output_value,
                                "write_back": res.written,
                                "operand_snapshot": [s.to_dict() for s in res.operands],
                                "error_message": res.error,
                            }
                        )
            if pending_records:
                # 后台周期调度开启冗余 NOOP 历史降噪，减少无效历史写盘
                self.store.record_calc_results_batch(
                    pending_records, skip_redundant_noop_history=True
                )
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return BatchCalcResult(
                total=len(results),
                succeeded=succeeded,
                failed=failed,
                skipped=skipped,
                duration_ms=duration_ms,
                run_at=run_at,
                results=results,
            )

    # -------------------- 代码辅助与公式读写依赖血缘分析 --------------------

    @staticmethod
    def rename_var_in_code(source: str, old_name: str, new_name: str) -> dict[str, Any]:
        """安全重命名公式 Python 代码中的指定变量标识符。"""
        updated, count = rename_identifier_in_code(source, old_name, new_name)
        return {"source": updated, "replaced": count}

    @staticmethod
    def extract_unbound_vars_from_code(
        source: str, bound_vars: list[str] | None = None
    ) -> list[dict[str, str]]:
        """从 Python 代码中提取尚未绑定的变量及推荐角色。"""
        return extract_unbound_vars(source, bound_vars or [])

    @staticmethod
    def _selectors_overlap(sel_a: dict[str, Any], sel_b: dict[str, Any]) -> bool:
        """判断同一 (db, table, col) 上的两个向量选择器是否存在交集。"""
        a = normalize_row_selector(sel_a)
        b = normalize_row_selector(sel_b)
        if a["mode"] == "empty" or b["mode"] == "empty":
            return False
        if a["mode"] == "all" or b["mode"] == "all":
            return True
        keys_a = {tuple(sorted(p.items())) for p in a.get("pks") or []}
        keys_b = {tuple(sorted(p.items())) for p in b.get("pks") or []}
        return bool(keys_a & keys_b)

    def analyze_dependencies(self, *, only_enabled: bool = False) -> dict[str, Any]:
        """分析公式间的读写数据流依赖图、优先级倒挂、写冲突与循环依赖。"""
        formulas = self.store.list_formulas(enabled=True if only_enabled else None)
        nodes = [
            {
                "id": f["id"],
                "code": f["code"],
                "name": f["name"],
                "target_app": f["target_app"],
                "compute_order": f["compute_order"],
                "enabled": f["enabled"],
                "status": f["runtime"]["status"],
            }
            for f in formulas
        ]

        # 按 (db_path, table_name, column_name) 建立读写索引
        writers_by_col: dict[tuple[str, str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        readers_by_col: dict[tuple[str, str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}

        for f in formulas:
            for op in f.get("operands") or []:
                dbp = str(op.get("db_path") or "").strip()
                tbl = str(op.get("table_name") or "").strip()
                col = str(op.get("column_name") or "").strip()
                sel = normalize_row_selector(op.get("pk"))
                if not dbp or not tbl or not col or sel["mode"] == "empty":
                    continue
                key = (dbp, tbl, col)
                role = normalize_role(op.get("role"), default="read")
                if role in ("write", "readwrite"):
                    writers_by_col.setdefault(key, []).append((f, op))
                if role in ("read", "readwrite"):
                    readers_by_col.setdefault(key, []).append((f, op))

        edges: list[dict[str, Any]] = []
        edge_seen: set[tuple[int, int, str]] = set()
        write_conflicts: list[dict[str, Any]] = []
        conflict_seen: set[tuple[int, int, str]] = set()

        for (dbp, tbl, col), wlist in writers_by_col.items():
            target_label = f"{tbl}.{col}"
            # 1. 写冲突检测（仅针对同为启用的不同公式）
            for i in range(len(wlist)):
                fa, opa = wlist[i]
                if not fa["enabled"]:
                    continue
                for j in range(i + 1, len(wlist)):
                    fb, opb = wlist[j]
                    if not fb["enabled"] or fa["id"] == fb["id"]:
                        continue
                    if self._selectors_overlap(opa.get("pk"), opb.get("pk")):
                        ck = (min(fa["id"], fb["id"]), max(fa["id"], fb["id"]), f"{dbp}:{target_label}")
                        if ck not in conflict_seen:
                            conflict_seen.add(ck)
                            write_conflicts.append(
                                {
                                    "formula_a": fa["code"],
                                    "formula_b": fb["code"],
                                    "formula_a_id": fa["id"],
                                    "formula_b_id": fb["id"],
                                    "db_path": dbp,
                                    "target": target_label,
                                }
                            )

            # 2. 上游写 -> 下游读数据流边与优先级倒挂检测
            rlist = readers_by_col.get((dbp, tbl, col), [])
            for fw, opw in wlist:
                for fr, opr in rlist:
                    if fw["id"] == fr["id"]:
                        continue
                    if not self._selectors_overlap(opw.get("pk"), opr.get("pk")):
                        continue
                    ek = (fw["id"], fr["id"], f"{dbp}:{target_label}")
                    if ek in edge_seen:
                        continue
                    edge_seen.add(ek)
                    order_inverted = (
                        fw["enabled"]
                        and fr["enabled"]
                        and int(fw["compute_order"]) > int(fr["compute_order"])
                    )
                    edges.append(
                        {
                            "from_id": fw["id"],
                            "from_code": fw["code"],
                            "from_order": fw["compute_order"],
                            "to_id": fr["id"],
                            "to_code": fr["code"],
                            "to_order": fr["compute_order"],
                            "db_path": dbp,
                            "target": target_label,
                            "from_var": opw.get("var_name", ""),
                            "to_var": opr.get("var_name", ""),
                            "order_inverted": order_inverted,
                        }
                    )

        # 3. 循环依赖检测（DFS 三色标记）
        adj: dict[int, list[int]] = {}
        id_to_code = {n["id"]: n["code"] for n in nodes}
        for e in edges:
            adj.setdefault(e["from_id"], []).append(e["to_id"])

        color: dict[int, int] = {}  # 0=未访, 1=访问中, 2=已完成
        path: list[int] = []
        cycles: list[list[str]] = []
        cycle_sigs: set[tuple[int, ...]] = set()

        def _dfs(u: int) -> None:
            color[u] = 1
            path.append(u)
            for v in adj.get(u, []):
                st = color.get(v, 0)
                if st == 1:
                    idx = path.index(v)
                    cyc_ids = path[idx:]
                    min_i = cyc_ids.index(min(cyc_ids))
                    norm_sig = tuple(cyc_ids[min_i:] + cyc_ids[:min_i])
                    if norm_sig not in cycle_sigs:
                        cycle_sigs.add(norm_sig)
                        cycles.append([id_to_code.get(x, str(x)) for x in norm_sig])
                elif st == 0:
                    _dfs(v)
            path.pop()
            color[u] = 2

        for n in nodes:
            if color.get(n["id"], 0) == 0:
                _dfs(n["id"])

        inverted_edges = [e for e in edges if e["order_inverted"]]
        return {
            "nodes": nodes,
            "edges": edges,
            "write_conflicts": write_conflicts,
            "order_inverted": inverted_edges,
            "cycles": cycles,
            "alert_count": len(write_conflicts) + len(inverted_edges) + len(cycles),
        }

    # -------------------- 监视视图数据汇总 --------------------

    def get_monitor_snapshot(
        self,
        *,
        formula_type: int | None = None,
        target_app: str | None = None,
        status_filter: str = "",
        search: str = "",
    ) -> dict[str, Any]:
        all_formulas = self.store.list_formulas()
        total = len(all_formulas)
        enabled_cnt = sum(1 for f in all_formulas if f["enabled"])
        ok_cnt = sum(1 for f in all_formulas if f["enabled"] and f["runtime"]["status"] == "ok")
        err_cnt = sum(1 for f in all_formulas if f["enabled"] and f["runtime"]["status"] == "error")
        idle_cnt = sum(1 for f in all_formulas if f["enabled"] and f["runtime"]["status"] == "idle")
        written_cnt = sum(1 for f in all_formulas if f["enabled"] and f["runtime"]["write_back"])
        durations = [
            f["runtime"]["duration_ms"]
            for f in all_formulas
            if f["runtime"]["duration_ms"] is not None
        ]
        avg_ms = round(sum(durations) / len(durations), 2) if durations else 0.0
        last_runs = [f["runtime"]["last_run_at"] for f in all_formulas if f["runtime"]["last_run_at"]]
        last_run_at = max(last_runs) if last_runs else None

        filtered = self.store.list_formulas(
            formula_type=formula_type,
            target_app=target_app,
            search=search,
        )
        if status_filter == "written":
            filtered = [f for f in filtered if f["runtime"]["write_back"]]
        elif status_filter and status_filter != "all":
            filtered = [f for f in filtered if f["runtime"]["status"] == status_filter]

        perf = self.store.get_performance_stats(limit=max(1, total))
        perf_by_fid = {item["formula_id"]: item for item in perf["items"]}
        slow_thr = float(perf["summary"]["threshold_ms"])
        for f in filtered:
            p = perf_by_fid.get(f["id"])
            if p is not None:
                f["runtime"]["p95_ms"] = p["p95_ms"]
                f["runtime"]["max_ms"] = p["max_ms"]
                f["runtime"]["avg_ms"] = p["avg_ms"]
                f["runtime"]["slow_count"] = p["slow_count"]
                f["runtime"]["is_slow"] = p["is_slow"]
            else:
                dur = f["runtime"].get("duration_ms")
                f["runtime"]["p95_ms"] = dur
                f["runtime"]["max_ms"] = dur
                f["runtime"]["avg_ms"] = dur
                f["runtime"]["slow_count"] = 0
                f["runtime"]["is_slow"] = bool(dur is not None and float(dur) >= slow_thr)

        return {
            "revision": self.store.revision,
            "summary": {
                "total": total,
                "enabled": enabled_cnt,
                "disabled": total - enabled_cnt,
                "ok": ok_cnt,
                "error": err_cnt,
                "idle": idle_cnt,
                "written": written_cnt,
                "avg_duration_ms": avg_ms,
                "last_run_at": last_run_at,
                "slow_threshold_ms": slow_thr,
                "slow_formulas": int(perf["summary"]["slow_formulas"]),
                "global_p95_ms": float(perf["summary"]["global_p95_ms"]),
            },
            "formulas": filtered,
        }

    def get_dashboard_snapshot(self) -> dict[str, Any]:
        """为大屏幕主画面聚合全局 KPI、输入源库、目标应用、分类统计、依赖告警与实时流水。"""
        all_formulas = self.store.list_formulas()
        all_types = self.store.list_types()
        all_dbs = self.scan_databases(include_hidden=False)
        deps = self.analyze_dependencies(only_enabled=True)
        recent_logs = self.store.get_recent_logs(limit=8)

        total = len(all_formulas)
        enabled_cnt = sum(1 for f in all_formulas if f["enabled"])
        ok_cnt = sum(1 for f in all_formulas if f["enabled"] and f["runtime"]["status"] == "ok")
        err_cnt = sum(1 for f in all_formulas if f["enabled"] and f["runtime"]["status"] == "error")
        idle_cnt = sum(1 for f in all_formulas if f["enabled"] and f["runtime"]["status"] == "idle")
        written_cnt = sum(1 for f in all_formulas if f["enabled"] and f["runtime"]["write_back"])
        total_runs = sum(int(f["runtime"].get("run_count") or 0) for f in all_formulas)
        durations = [
            float(f["runtime"]["duration_ms"])
            for f in all_formulas
            if f["runtime"]["duration_ms"] is not None
        ]
        avg_ms = round(sum(durations) / len(durations), 2) if durations else 0.0
        last_runs = [f["runtime"]["last_run_at"] for f in all_formulas if f["runtime"]["last_run_at"]]
        last_run_at = max(last_runs) if last_runs else None

        # 健康度：已运行公式中正常占比；若尚无异常且有启用公式则为 100%
        health_pct = 100.0
        if enabled_cnt > 0:
            active_checked = ok_cnt + err_cnt
            health_pct = round((ok_cnt / active_checked) * 100.0, 1) if active_checked > 0 else 100.0
        elif total == 0:
            health_pct = 100.0

        # 1. 按输入 SQLite 源库聚合（优先展示已绑定读取的源库，不足 4 个时用工作区发现库补齐）
        source_map: dict[str, dict[str, Any]] = {}
        for f in all_formulas:
            for op in f.get("operands") or []:
                dbp = str(op.get("db_path") or "").strip()
                if not dbp:
                    continue
                role = normalize_role(op.get("role"), default="read")
                if role not in ("read", "readwrite"):
                    continue
                item = source_map.setdefault(
                    dbp,
                    {
                        "db_path": dbp,
                        "name": Path(dbp).name,
                        "read_vars": 0,
                        "formula_ids": set(),
                        "active": False,
                    },
                )
                item["read_vars"] += 1
                item["formula_ids"].add(f["id"])
                if f["enabled"] and f["runtime"]["status"] == "ok":
                    item["active"] = True

        source_dbs: list[dict[str, Any]] = []
        for item in sorted(
            source_map.values(),
            key=lambda x: (-x["read_vars"], x["name"].lower()),
        )[:4]:
            source_dbs.append(
                {
                    "db_path": item["db_path"],
                    "name": item["name"],
                    "read_vars": item["read_vars"],
                    "formula_count": len(item["formula_ids"]),
                    "active": item["active"],
                }
            )
        if len(source_dbs) < 4:
            seen_paths = {d["db_path"] for d in source_dbs}
            for db_meta in all_dbs:
                if db_meta["path"] in seen_paths:
                    continue
                source_dbs.append(
                    {
                        "db_path": db_meta["path"],
                        "name": db_meta["name"],
                        "read_vars": 0,
                        "formula_count": 0,
                        "active": False,
                    }
                )
                seen_paths.add(db_meta["path"])
                if len(source_dbs) >= 4:
                    break

        # 2. 按目标应用聚合输出与回写态势
        app_map: dict[str, dict[str, Any]] = {}
        for f in all_formulas:
            app = str(f.get("target_app") or "scada").strip() or "scada"
            entry = app_map.setdefault(
                app,
                {
                    "app": app,
                    "total": 0,
                    "enabled": 0,
                    "ok": 0,
                    "error": 0,
                    "written": 0,
                },
            )
            entry["total"] += 1
            if f["enabled"]:
                entry["enabled"] += 1
                st = f["runtime"]["status"]
                if st == "ok":
                    entry["ok"] += 1
                elif st == "error":
                    entry["error"] += 1
                if f["runtime"]["write_back"]:
                    entry["written"] += 1

        target_apps = sorted(
            app_map.values(), key=lambda x: (-x["enabled"], -x["total"], x["app"])
        )[:4]
        for fallback_app in ("scada", "agc", "pas", "fes"):
            if len(target_apps) >= 3:
                break
            if not any(a["app"] == fallback_app for a in target_apps):
                target_apps.append(
                    {
                        "app": fallback_app,
                        "total": 0,
                        "enabled": 0,
                        "ok": 0,
                        "error": 0,
                        "written": 0,
                    }
                )

        # 3. 按公式分类聚合
        categories: list[dict[str, Any]] = []
        for t in all_types:
            tid = t["type_id"]
            fs = [f for f in all_formulas if f["formula_type"] == tid]
            categories.append(
                {
                    "type_id": tid,
                    "name": t["name"],
                    "total": len(fs),
                    "enabled": sum(1 for f in fs if f["enabled"]),
                    "ok": sum(1 for f in fs if f["enabled"] and f["runtime"]["status"] == "ok"),
                    "error": sum(1 for f in fs if f["enabled"] and f["runtime"]["status"] == "error"),
                    "written": sum(1 for f in fs if f["enabled"] and f["runtime"]["write_back"]),
                }
            )

        perf = self.store.get_performance_stats(limit=max(1, total))
        return {
            "revision": self.store.revision,
            "summary": {
                "total": total,
                "enabled": enabled_cnt,
                "disabled": total - enabled_cnt,
                "ok": ok_cnt,
                "error": err_cnt,
                "idle": idle_cnt,
                "written": written_cnt,
                "total_runs": total_runs,
                "health_pct": health_pct,
                "avg_duration_ms": avg_ms,
                "last_run_at": last_run_at,
                "db_total": len(all_dbs),
                "dep_edges": len(deps["edges"]),
                "dep_alerts": int(deps["alert_count"]),
                "slow_threshold_ms": float(perf["summary"]["threshold_ms"]),
                "slow_formulas": int(perf["summary"]["slow_formulas"]),
                "global_p95_ms": float(perf["summary"]["global_p95_ms"]),
            },
            "source_dbs": source_dbs,
            "target_apps": target_apps,
            "categories": categories[:4],
            "recent_logs": recent_logs,
        }

    # -------------------- 版本快照、性能统计与事件触发驱动 --------------------

    def list_formula_versions(self, formula_id: int, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_formula_versions(formula_id, limit=limit)

    def diff_formula_versions(
        self,
        formula_id: int,
        *,
        from_version_id: int,
        to_version_id: int | None = None,
    ) -> dict[str, Any]:
        return self.store.diff_formula_versions(
            formula_id, from_version_id=from_version_id, to_version_id=to_version_id
        )

    def rollback_formula_version(
        self, formula_id: int, version_id: int, *, author: str = "engineer"
    ) -> dict[str, Any]:
        return self.store.rollback_formula_version(formula_id, version_id, author=author)

    def get_performance_stats(
        self,
        *,
        threshold_ms: float | None = None,
        limit: int = 100,
        sort_by: str = "p95_ms",
    ) -> dict[str, Any]:
        return self.store.get_performance_stats(
            threshold_ms=threshold_ms, limit=limit, sort_by=sort_by
        )

    def get_slow_threshold_ms(self) -> float:
        return self.store.get_slow_threshold_ms()

    def set_slow_threshold_ms(self, threshold_ms: float) -> float:
        return self.store.set_slow_threshold_ms(threshold_ms)

    def list_watched_trigger_bindings(self) -> list[dict[str, Any]]:
        """返回所有已启用且处于「触发 (update_type=2)」模式公式所读取的源测点列表。"""
        formulas = self.store.list_formulas(enabled=True)
        bindings: list[dict[str, Any]] = []
        for f in formulas:
            if int(f.get("update_type", 1)) != 2:
                continue
            for op in f.get("operands") or []:
                role = normalize_role(op.get("role"), default="read")
                if role not in ("read", "readwrite"):
                    continue
                dbp = str(op.get("db_path") or "").strip()
                tbl = str(op.get("table_name") or "").strip()
                col = str(op.get("column_name") or "").strip()
                if not (dbp and tbl and col):
                    continue
                bindings.append(
                    {
                        "formula_id": f["id"],
                        "code": f["code"],
                        "name": f["name"],
                        "var_name": op.get("var_name", ""),
                        "db_path": dbp,
                        "table_name": tbl,
                        "pk": op.get("pk") or {},
                        "column_name": col,
                        "default_value": op.get("default_value"),
                    }
                )
        return bindings

    def get_recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        lim = min(max(1, int(limit)), 120)
        with self._event_lock:
            return list(self._event_log)[:lim]

    def _point_matches_operand(self, pt: dict[str, Any], op: dict[str, Any]) -> bool:
        """判断事件上报的测点/表变更是否命中某个公式的读/可读写操作数。"""
        op_db = str(op.get("db_path") or "").strip().replace("\\", "/")
        op_tbl = str(op.get("table_name") or "").strip()
        op_col = str(op.get("column_name") or "").strip()
        if not (op_db and op_tbl):
            return False

        pt_db = str(pt.get("db_path") or "").strip()
        if pt_db:
            try:
                pt_db_norm = normalize_relative_db_path(pt_db, self.workspace_root)
            except ValueError:
                pt_db_norm = pt_db.replace("\\", "/")
            if pt_db_norm != op_db and Path(pt_db_norm).name != Path(op_db).name:
                return False

        pt_tbl = str(pt.get("table_name") or "").strip()
        if pt_tbl and pt_tbl.lower() != op_tbl.lower():
            return False

        pt_col = str(pt.get("column_name") or "").strip()
        if pt_col and pt_col.lower() != op_col.lower():
            return False

        pt_pk = pt.get("pk")
        if isinstance(pt_pk, dict) and pt_pk:
            return self._selectors_overlap(pt_pk, op.get("pk"))
        return True

    def trigger_by_events(
        self,
        *,
        points: list[dict[str, Any]] | None = None,
        formula_codes: list[str] | None = None,
        source: str = "api_event",
        cascade: bool = True,
        write_back: bool = True,
        only_enabled: bool = True,
        only_trigger_type: bool = False,
    ) -> dict[str, Any]:
        """根据外部测点变位消息或 SQLite 监听变更，精准触发关联公式及下游级联计算。"""
        started = time.perf_counter()
        all_formulas = self.store.list_formulas(enabled=True if only_enabled else None)
        by_id = {f["id"]: f for f in all_formulas}
        by_code = {f["code"]: f for f in all_formulas}
        pts = [p for p in (points or []) if isinstance(p, dict)]
        codes = [str(c).strip() for c in (formula_codes or []) if str(c).strip()]

        seed_ids: set[int] = set()
        for c in codes:
            f = by_code.get(c)
            if f is not None:
                seed_ids.add(f["id"])

        if pts:
            for f in all_formulas:
                if only_trigger_type and int(f.get("update_type", 1)) != 2:
                    continue
                for op in f.get("operands") or []:
                    role = normalize_role(op.get("role"), default="read")
                    if role not in ("read", "readwrite"):
                        continue
                    if any(self._point_matches_operand(pt, op) for pt in pts):
                        seed_ids.add(f["id"])
                        break

        target_ids: set[int] = set(seed_ids)
        if cascade and seed_ids:
            deps = self.analyze_dependencies(only_enabled=only_enabled)
            adj: dict[int, list[int]] = {}
            for e in deps["edges"]:
                adj.setdefault(e["from_id"], []).append(e["to_id"])
            queue = list(seed_ids)
            while queue:
                cur = queue.pop(0)
                for nxt in adj.get(cur, []):
                    if nxt in by_id and nxt not in target_ids:
                        target_ids.add(nxt)
                        queue.append(nxt)

        ordered = sorted(
            (by_id[fid] for fid in target_ids if fid in by_id),
            key=lambda x: (int(x["compute_order"]), int(x["id"])),
        )

        results: list[CalcResult] = []
        records_to_save: list[dict[str, Any]] = []
        succeeded = 0
        failed = 0
        written_cnt = 0
        with self._calc_lock:
            io_cache = SQLiteIOCache()
            try:
                for f in ordered:
                    res = self._execute_formula_dict(
                        f, write_back=write_back, record_history=False, io_cache=io_cache
                    )
                    results.append(res)
                    if res.ok:
                        succeeded += 1
                    else:
                        failed += 1
                    if res.written:
                        written_cnt += 1
                    records_to_save.append(
                        {
                            "formula_id": res.formula_id,
                            "status": res.status,
                            "run_at": res.run_at,
                            "epoch_ms": res.epoch_ms,
                            "duration_ms": res.duration_ms,
                            "prev_output": res.prev_output,
                            "output_value": res.output_value,
                            "write_back": res.written,
                            "operand_snapshot": [op.to_dict() for op in res.operands],
                            "error_message": res.error,
                        }
                    )
            finally:
                io_cache.close()

        if records_to_save:
            self.store.record_calc_results_batch(records_to_save)

        dur_ms = round((time.perf_counter() - started) * 1000.0, 3)
        now = _now_iso()
        with self._event_lock:
            self._event_seq += 1
            event_record = {
                "event_id": self._event_seq,
                "triggered_at": now,
                "source": source,
                "points": pts[:10],
                "point_count": len(pts),
                "seed_codes": [by_id[fid]["code"] for fid in sorted(seed_ids) if fid in by_id],
                "matched_codes": [f["code"] for f in ordered],
                "total": len(ordered),
                "succeeded": succeeded,
                "failed": failed,
                "written": written_cnt,
                "duration_ms": dur_ms,
            }
            self._event_log.appendleft(event_record)

        return {
            **event_record,
            "results": [r.to_dict() for r in results],
        }


FormulaCalculator = FormulaEngine
