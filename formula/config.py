"""公式模块全局路径配置、场景路径推导与统一 CLI 参数解析。

修改本文件顶部的 ``WORKSPACE`` 与 ``SCENE`` 即可切换全模块默认工作区与场景；
所有入口程序均支持通过命令行参数 ``--workspace`` 与 ``--scene`` 覆盖默认值。
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path

# ==================== 核心默认配置（唯一配置源） ====================
WORKSPACE: str = r"D:\codex\workspace"
SCENE: str = "qinling"

# 兼容既有常量名称（基于 WORKSPACE / SCENE 动态生成）
DEFAULT_WORKSPACE_ROOT = Path(WORKSPACE)
DEFAULT_SCENE = SCENE
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("FORMULA_PORT", "8879"))
ALLOWED_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")


def get_default_workspace() -> Path:
    """获取当前 config.py 中配置的默认 workspace 路径。"""
    return Path(WORKSPACE)


def get_default_scene() -> str:
    """获取当前 config.py 中配置的默认 scene 名称。"""
    val = str(SCENE).strip()
    if not val:
        raise ValueError("config.py 中的 SCENE 不能为空")
    return val


def build_formula_db_path(
    workspace: str | Path | None = None,
    scene: str | None = None,
) -> Path:
    """根据 workspace 与 scene 动态推导公式库路径：<workspace>/realtime/<scene>/sqldb/formula/formula.db。"""
    ws = Path(workspace) if workspace is not None and str(workspace).strip() else get_default_workspace()
    sc = str(scene).strip() if scene is not None and str(scene).strip() else get_default_scene()
    return ws / "realtime" / sc / "sqldb" / "formula" / "formula.db"


DEFAULT_FORMULA_DB = build_formula_db_path(WORKSPACE, SCENE)


def add_workspace_scene_args(
    parser: argparse.ArgumentParser,
    *,
    include_formula_db: bool = True,
) -> argparse.ArgumentParser:
    """为各入口程序统一注册 workspace 与 scene 命令行参数。

    优先级：命令行指定值 > 环境变量 > 本模块 config.py 默认值。
    """
    parser.add_argument(
        "--workspace",
        "--workspace-root",
        dest="workspace",
        default=None,
        help=f"工作区根目录路径（未指定时使用 config.py 中的 WORKSPACE: {WORKSPACE}）",
    )
    parser.add_argument(
        "--scene",
        dest="scene",
        default=None,
        help=f"场景名称（未指定时使用 config.py 中的 SCENE: {SCENE}）",
    )
    if include_formula_db:
        parser.add_argument(
            "--formula-db",
            dest="formula_db",
            default=None,
            help="公式定义 SQLite 数据库路径（未指定时按 workspace 与 scene 自动推导）",
        )
    return parser


@dataclass(frozen=True)
class FormulaConfig:
    """公式服务与计算引擎运行配置。"""

    workspace_root: Path = DEFAULT_WORKSPACE_ROOT
    scene: str = DEFAULT_SCENE
    formula_db: Path = DEFAULT_FORMULA_DB
    history_limit_per_formula: int = 500
    scheduler_tick_seconds: float = 1.0

    @property
    def workspace(self) -> Path:
        """workspace_root 的简洁别名。"""
        return self.workspace_root

    @property
    def scene_dir(self) -> Path:
        """当前场景实时根目录：<workspace>/realtime/<scene>。"""
        return self.workspace_root / "realtime" / self.scene

    @property
    def sqldb_dir(self) -> Path:
        """当前场景 SQLite 数据库目录：<workspace>/realtime/<scene>/sqldb。"""
        return self.scene_dir / "sqldb"

    @classmethod
    def from_env(
        cls,
        workspace_root: str | Path | None = None,
        formula_db: str | Path | None = None,
        *,
        workspace: str | Path | None = None,
        scene: str | None = None,
    ) -> "FormulaConfig":
        """按「显式参数 > 环境变量 > config.py 默认值」优先级构造配置对象。"""
        explicit_ws = workspace if workspace is not None and str(workspace).strip() else workspace_root
        if explicit_ws is not None and str(explicit_ws).strip():
            ws = Path(explicit_ws)
        else:
            env_ws = (
                os.environ.get("FORMULA_WORKSPACE")
                or os.environ.get("FORMULA_WORKSPACE_ROOT")
                or ""
            ).strip()
            ws = Path(env_ws) if env_ws else get_default_workspace()

        if scene is not None and str(scene).strip():
            sc = str(scene).strip()
        else:
            env_sc = os.environ.get("FORMULA_SCENE", "").strip()
            sc = env_sc if env_sc else get_default_scene()

        if formula_db is not None and str(formula_db).strip():
            fdb = Path(formula_db)
        else:
            # 若调用方显式指定了 workspace 或 scene，优先按指定组合推导，避免被旧环境变量误覆盖
            has_explicit_ws_or_sc = (
                (explicit_ws is not None and str(explicit_ws).strip() != "")
                or (scene is not None and str(scene).strip() != "")
            )
            env_fdb = "" if has_explicit_ws_or_sc else os.environ.get("FORMULA_DB_PATH", "").strip()
            fdb = Path(env_fdb) if env_fdb else build_formula_db_path(ws, sc)

        return cls(workspace_root=ws.resolve(), scene=sc, formula_db=fdb.resolve())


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
