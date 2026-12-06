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
    for key in (
        "FORMULA_WORKSPACE",
        "FORMULA_WORKSPACE_ROOT",
        "FORMULA_RUNTIME",
        "FORMULA_RUNTIME_NAME",
        "FORMULA_SCENE",
        "FORMULA_SCENE_NAME",
        "FORMULA_HOST",
        "FORMULA_PORT",
        "FORMULA_WEB_PORT",
        "FORMULA_MCP_HOST",
        "FORMULA_MCP_PORT",
        "FORMULA_DB_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    cfg_mod.reset_config(use_env=True)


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


def test_dynamic_getters_and_configure_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """未通过 configure() 锁定覆盖时，所有 getter 动态读取最新模块常量与环境变量。"""
    _clear_formula_env(monkeypatch)
    ws_dyn = tmp_path / "dyn_ws"
    monkeypatch.setattr(cfg_mod, "WORKSPACE", str(ws_dyn))
    monkeypatch.setattr(cfg_mod, "RUNTIME", "simulation")
    monkeypatch.setattr(cfg_mod, "SCENE", "huashan")
    monkeypatch.setattr(cfg_mod, "HOST", "0.0.0.0")
    monkeypatch.setattr(cfg_mod, "PORT", 19879)
    monkeypatch.setattr(cfg_mod, "PORTS", {"web": 19879, "mcp": 19880})

    assert cfg_mod.get_workspace() == ws_dyn.resolve()
    assert cfg_mod.get_runtime() == "simulation"
    assert cfg_mod.get_scene() == "huashan"
    assert cfg_mod.get_host() == "0.0.0.0"
    assert cfg_mod.get_port() == 19879
    assert cfg_mod.get_port("web") == 19879
    assert cfg_mod.get_port("mcp") == 19880
    assert cfg_mod.get_ports() == {"web": 19879, "mcp": 19880}
    assert cfg_mod.get_scene_dir() == (ws_dyn / "simulation" / "huashan").resolve()

    # 环境变量动态覆盖（未锁定 overridden）
    monkeypatch.setenv("FORMULA_HOST", "127.0.0.2")
    monkeypatch.setenv("FORMULA_WEB_PORT", "19901")
    monkeypatch.setenv("FORMULA_MCP_PORT", "19902")
    assert cfg_mod.get_host() == "127.0.0.2"
    assert cfg_mod.get_port("web") == 19901
    assert cfg_mod.get_port("mcp") == 19902

    # configure() 锁定覆盖后保持锁定，reset_config() 后恢复动态读取
    ws_locked = tmp_path / "locked_ws"
    try:
        cfg_mod.configure(
            workspace=ws_locked,
            runtime="locked_rt",
            scene="locked_sc",
            host="10.0.0.8",
            port=28879,
            service="web",
        )
        assert cfg_mod.get_workspace() == ws_locked.resolve()
        assert cfg_mod.get_runtime() == "locked_rt"
        assert cfg_mod.get_scene() == "locked_sc"
        assert cfg_mod.get_host() == "10.0.0.8"
        assert cfg_mod.get_port("web") == 28879
    finally:
        cfg_mod.reset_config(use_env=True)
    assert cfg_mod.get_workspace() == ws_dyn.resolve()
    assert cfg_mod.get_host() == "127.0.0.2"


def test_web_and_mcp_host_port_defaults_cli_override_and_port_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """验证 Web 与 MCP 入口默认从 config.py 获取 host/port/runtime，支持 CLI 覆盖及 port=0 兼容。"""
    _clear_formula_env(monkeypatch)
    monkeypatch.setattr(cfg_mod, "HOST", "0.0.0.0")
    monkeypatch.setattr(cfg_mod, "PORTS", {"web": 18879, "mcp": 18880})
    monkeypatch.setattr(cfg_mod, "PORT", 18879)

    # 1. Web CLI 默认值为 None，解析时动态读取 config.py
    web_args = web_main.build_arg_parser().parse_args([])
    assert web_args.host is None
    assert web_args.port is None
    assert web_args.runtime is None
    assert web_main.resolve_bind_host_port(web_args.host, web_args.port, service="web") == ("0.0.0.0", 18879)

    # Web CLI 显式 port=0 原样保留，不触发 ValueError
    web_zero = web_main.build_arg_parser().parse_args(["--host", "127.0.0.1", "--port", "0", "--runtime", "sim"])
    assert web_zero.port == 0
    assert web_zero.runtime == "sim"
    assert web_main.resolve_bind_host_port(web_zero.host, web_zero.port, service="web") == ("127.0.0.1", 0)

    # 2. MCP CLI 默认值为 None，create_mcp_server 默认读取 config.py 且兼容 port=0
    mcp_args = mcp_main.build_arg_parser().parse_args([])
    assert mcp_args.host is None
    assert mcp_args.port is None
    assert mcp_args.runtime is None
    assert mcp_main.resolve_mcp_host_port(mcp_args.host, mcp_args.port) == ("0.0.0.0", 18880)

    ws = tmp_path / "mcp_ws"
    ws.mkdir(parents=True, exist_ok=True)
    mcp_srv_default = mcp_main.create_mcp_server(workspace=ws, runtime="sim_rt", scene="sim_sc")
    assert mcp_srv_default.settings.host == "0.0.0.0"
    assert mcp_srv_default.settings.port == 18880

    mcp_srv_zero = mcp_main.create_mcp_server(workspace=ws, host="127.0.0.1", port=0)
    assert mcp_srv_zero.settings.host == "127.0.0.1"
    assert mcp_srv_zero.settings.port == 0

    # 3. create_app 透传 runtime 并正确构造公式库路径
    app = create_app(workspace=ws, runtime="sim_rt", scene="sim_sc", enable_scheduler=False, enable_mcp=False)
    assert app.state.engine.runtime == "sim_rt"
    assert app.state.engine.formula_db == (ws / "sim_rt" / "sim_sc" / "sqldb" / "formula" / "formula.db").resolve()
