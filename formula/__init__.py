"""公式定义、监视与多级 SQLite 计算引擎对外 Python SDK。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_FORMULA_DB,
    DEFAULT_SCENE,
    DEFAULT_WORKSPACE_ROOT,
    RUNTIME,
    SCENE,
    WORKSPACE,
    FormulaConfig,
    add_workspace_scene_args,
    build_formula_db_path,
)
from .engine import (
    BatchCalcResult,
    CalcResult,
    FormulaCalculator,
    FormulaEngine,
    OperandSnapshot,
    ValidationResult,
)
from .parser import (
    VALID_ROLES,
    FormulaEvalError,
    FormulaSyntaxError,
    ParsedFormula,
    evaluate_expression,
    normalize_role,
    parse_formula,
    validate_expression,
    validate_var_name,
)
from .scheduler import FormulaScheduler


def calc_all(
    *,
    formula_db: str | Path | None = None,
    workspace_root: str | Path | None = None,
    workspace: str | Path | None = None,
    runtime: str | None = None,
    scene: str | None = None,
    formula_type: int | None = None,
    target_app: str | None = None,
    only_enabled: bool = True,
    write_back: bool = True,
) -> BatchCalcResult:
    """快捷函数：按优先级批量执行公式计算并写回输出 SQLite 数据库。"""
    engine = FormulaEngine(
        formula_db=formula_db,
        workspace_root=workspace_root,
        workspace=workspace,
        runtime=runtime,
        scene=scene,
    )
    return engine.calc_all(
        formula_type=formula_type,
        target_app=target_app,
        only_enabled=only_enabled,
        write_back=write_back,
    )


def calc_formula(
    formula_id: int,
    *,
    formula_db: str | Path | None = None,
    workspace_root: str | Path | None = None,
    workspace: str | Path | None = None,
    runtime: str | None = None,
    scene: str | None = None,
    write_back: bool = True,
) -> CalcResult:
    """快捷函数：按公式 ID 计算单条公式。"""
    engine = FormulaEngine(
        formula_db=formula_db,
        workspace_root=workspace_root,
        workspace=workspace,
        runtime=runtime,
        scene=scene,
    )
    return engine.calc_formula(formula_id, write_back=write_back)


def calc_by_code(
    code: str,
    *,
    formula_db: str | Path | None = None,
    workspace_root: str | Path | None = None,
    workspace: str | Path | None = None,
    runtime: str | None = None,
    scene: str | None = None,
    write_back: bool = True,
) -> CalcResult:
    """快捷函数：按公式英文标识 code 计算单条公式。"""
    engine = FormulaEngine(
        formula_db=formula_db,
        workspace_root=workspace_root,
        workspace=workspace,
        runtime=runtime,
        scene=scene,
    )
    return engine.calc_by_code(code, write_back=write_back)


def preview_formula(
    target: int | str | dict[str, Any],
    *,
    formula_db: str | Path | None = None,
    workspace_root: str | Path | None = None,
    workspace: str | Path | None = None,
    runtime: str | None = None,
    scene: str | None = None,
    overrides: dict[str, float] | None = None,
) -> CalcResult:
    """快捷函数：试算公式但不写回输出数据库。"""
    engine = FormulaEngine(
        formula_db=formula_db,
        workspace_root=workspace_root,
        workspace=workspace,
        runtime=runtime,
        scene=scene,
    )
    return engine.preview_formula(target, overrides=overrides)


__all__ = [
    "BatchCalcResult",
    "CalcResult",
    "DEFAULT_FORMULA_DB",
    "DEFAULT_SCENE",
    "DEFAULT_WORKSPACE_ROOT",
    "FormulaCalculator",
    "FormulaConfig",
    "FormulaEngine",
    "FormulaEvalError",
    "FormulaScheduler",
    "FormulaSyntaxError",
    "OperandSnapshot",
    "ParsedFormula",
    "RUNTIME",
    "SCENE",
    "VALID_ROLES",
    "ValidationResult",
    "WORKSPACE",
    "add_workspace_scene_args",
    "build_formula_db_path",
    "calc_all",
    "calc_by_code",
    "calc_formula",
    "evaluate_expression",
    "normalize_role",
    "parse_formula",
    "preview_formula",
    "validate_expression",
    "validate_var_name",
]
