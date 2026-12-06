"""验证 formula/config.py 集中配置、动态推导及全部入口命令行参数覆盖优先级。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

import formula.__main__ as web_main
import formula.config as cfg_mod
import formula.mcp_server as mcp_main
import formula.runner as runner_main
from formula.app import create_app
from formula.config import FormulaConfig, build_formula_db_path
from formula.engine import FormulaEngine


def _clear_formula_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("FORMULA_WORKSPACE", "FORMULA_WORKSPACE_ROOT", "FORMULA_SCENE", "FORMULA_DB_PATH"):
        monkeypatch.delenv(key, raising=False)


def test_default_config_reads_from_config_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """未指定参数与环境变量时，直接读取 config.py 中的 WORKSPACE 与 SCENE，而非写死路径。"""
    _clear_formula_env(monkeypatch)
    custom_ws = tmp_path / "ws_from_cfg"
    monkeypatch.setattr(cfg_mod, "WORKSPACE", str(custom_ws))
    monkeypatch.setattr(cfg_mod, "SCENE", "changcheng")

    cfg = FormulaConfig.from_env()
    assert cfg.workspace_root == custom_ws.resolve()
    assert cfg.workspace == custom_ws.resolve()
    assert cfg.scene == "changcheng"
    assert cfg.formula_db == build_formula_db_path(custom_ws, "changcheng").resolve()
    assert cfg.scene_dir == (custom_ws / "realtime" / "changcheng").resolve()
    assert cfg.sqldb_dir == (custom_ws / "realtime" / "changcheng" / "sqldb").resolve()


def test_explicit_workspace_and_scene_override_config_and_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """显式指定 workspace / scene 时覆盖环境变量与 config.py，且 formula_db 自动联动推导。"""
    monkeypatch.setenv("FORMULA_WORKSPACE", str(tmp_path / "env_ws"))
    monkeypatch.setenv("FORMULA_SCENE", "env_scene")
    monkeypatch.setenv("FORMULA_DB_PATH", str(tmp_path / "env_ws" / "old.db"))

    ws = tmp_path / "cli_ws"
    cfg = FormulaConfig.from_env(workspace=ws, scene="zhongshan")
    assert cfg.workspace_root == ws.resolve()
    assert cfg.scene == "zhongshan"
    assert cfg.formula_db == (ws / "realtime" / "zhongshan" / "sqldb" / "formula" / "formula.db").resolve()

    # 仅显式指定 scene 时，workspace 走环境变量/config，formula_db 按新 scene 推导
    cfg_scene_only = FormulaConfig.from_env(scene="kunlun")
    assert cfg_scene_only.workspace_root == (tmp_path / "env_ws").resolve()
    assert cfg_scene_only.scene == "kunlun"
    assert cfg_scene_only.formula_db == (
        tmp_path / "env_ws" / "realtime" / "kunlun" / "sqldb" / "formula" / "formula.db"
    ).resolve()

    # 显式指定 formula_db 时使用指定值
    custom_db = tmp_path / "explicit" / "custom.db"
    cfg_db = FormulaConfig.from_env(workspace=ws, scene="zhongshan", formula_db=custom_db)
    assert cfg_db.formula_db == custom_db.resolve()


@pytest.mark.parametrize(
    "build_parser",
    [
        web_main.build_arg_parser,
        runner_main.build_arg_parser,
        mcp_main.build_arg_parser,
    ],
)
def test_all_cli_entrypoints_support_workspace_and_scene_args(
    build_parser, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """全部 CLI 入口不传参时默认 None（回退 config.py），传 --workspace / --scene 时精确生效。"""
    _clear_formula_env(monkeypatch)
    parser = build_parser()

    # 1. 不带参数 -> workspace/scene/formula_db 为 None，交由 config.py 决定
    default_args = parser.parse_args([])
    assert default_args.workspace is None
    assert default_args.scene is None
    assert default_args.formula_db is None

    # 2. 传入 --workspace 与 --scene
    ws = tmp_path / "arg_ws"
    custom_args = parser.parse_args(["--workspace", str(ws), "--scene", "taishan"])
    assert custom_args.workspace == str(ws)
    assert custom_args.scene == "taishan"
    cfg = FormulaConfig.from_env(
        workspace=custom_args.workspace,
        scene=custom_args.scene,
        formula_db=custom_args.formula_db,
    )
    assert cfg.workspace_root == ws.resolve()
    assert cfg.scene == "taishan"
    assert cfg.formula_db == (ws / "realtime" / "taishan" / "sqldb" / "formula" / "formula.db").resolve()

    # 3. 兼容旧参数名 --workspace-root
    compat_args = parser.parse_args(["--workspace-root", str(ws), "--scene", "qinling"])
    assert compat_args.workspace == str(ws)
    assert compat_args.scene == "qinling"


def test_engine_app_runner_and_example_demo_integration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """验证 FormulaEngine、create_app、runner 与 examples/python_sdk_demo.py 全部正确生效。"""
    _clear_formula_env(monkeypatch)
    ws = tmp_path / "run_ws"
    ws.mkdir(parents=True, exist_ok=True)

    # Engine + create_app 显式指定 workspace 与 scene
    app = create_app(workspace=ws, scene="demo_scene", enable_scheduler=False, enable_mcp=False)
    eng: FormulaEngine = app.state.engine
    assert eng.workspace_root == ws.resolve()
    assert eng.scene == "demo_scene"
    assert eng.formula_db == (ws / "realtime" / "demo_scene" / "sqldb" / "formula" / "formula.db").resolve()
    assert eng.formula_db.exists()

    # runner CLI 带 --workspace --scene --dry-run 执行成功
    rc = runner_main.main(["--workspace", str(ws), "--scene", "demo_scene", "--dry-run"])
    assert rc == 0

    # examples/python_sdk_demo.py 支持 --workspace --scene 参数运行
    demo_path = Path(__file__).resolve().parent.parent / "examples" / "python_sdk_demo.py"
    spec = importlib.util.spec_from_file_location("python_sdk_demo", demo_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    demo_args = mod.build_arg_parser().parse_args(["--workspace", str(ws), "--scene", "demo_scene"])
    assert demo_args.workspace == str(ws)
    assert demo_args.scene == "demo_scene"
    mod.main(["--workspace", str(ws), "--scene", "demo_scene"])
