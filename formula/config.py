"""公式模块全局路径配置与安全路径解析。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_WORKSPACE_ROOT = Path(r"D:\codex\workspace")
DEFAULT_FORMULA_DB = Path(r"D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("FORMULA_PORT", "8879"))
ALLOWED_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")


@dataclass(frozen=True)
class FormulaConfig:
    """公式服务与计算引擎运行配置。"""

    workspace_root: Path = DEFAULT_WORKSPACE_ROOT
    formula_db: Path = DEFAULT_FORMULA_DB
    history_limit_per_formula: int = 500
    scheduler_tick_seconds: float = 1.0

    @classmethod
    def from_env(
        cls,
        workspace_root: str | Path | None = None,
        formula_db: str | Path | None = None,
    ) -> "FormulaConfig":
        """结合显式参数与环境变量构造配置对象。"""
        ws = (
            Path(workspace_root)
            if workspace_root is not None
            else Path(os.environ.get("FORMULA_WORKSPACE_ROOT", str(DEFAULT_WORKSPACE_ROOT)))
        )
        fdb = (
            Path(formula_db)
            if formula_db is not None
            else Path(os.environ.get("FORMULA_DB_PATH", str(DEFAULT_FORMULA_DB)))
        )
        return cls(workspace_root=ws.resolve(), formula_db=fdb.resolve())


def normalize_relative_db_path(db_path: str | Path, workspace_root: Path) -> str:
    """将数据库路径规范为相对工作根目录的 POSIX 路径，并防止越权路径穿越。"""
    raw = str(db_path).strip().replace("\\", "/")
    if not raw:
        raise ValueError("数据库路径不能为空")
    root = workspace_root.resolve()
    candidate = Path(raw)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (root / raw).resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"数据库路径超出工作根目录范围: {db_path}") from exc
    if resolved.suffix.lower() not in ALLOWED_DB_SUFFIXES:
        raise ValueError(f"仅支持 SQLite 数据库文件 ({', '.join(ALLOWED_DB_SUFFIXES)}): {db_path}")
    return rel.as_posix()


def resolve_db_path(db_path: str | Path, workspace_root: Path) -> Path:
    """将相对或绝对数据库路径解析为工作根目录内的安全绝对路径。"""
    rel = normalize_relative_db_path(db_path, workspace_root)
    return (workspace_root.resolve() / rel).resolve()
