"""Formula Studio Web 服务 CLI 启动入口。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from . import config as cfg
from .web_tls import add_tls_arguments, resolve_cli_tls


def resolve_bind_host_port(
    host: str | None = None,
    port: int | None = None,
    *,
    service: str = "web",
) -> tuple[str, int]:
    """解析最终监听地址与端口：CLI 显式参数 > 环境变量 > config.py；显式 port=0 原样保留。"""
    bind_host = cfg.get_host(host)
    if port == 0 and not isinstance(port, bool):
        bind_port = 0
    else:
        bind_port = cfg.get_port(service, override=port)
    return bind_host, bind_port


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="启动公式定义与监视 Web 工作台")
    parser.add_argument(
        "--host",
        default=None,
        help="服务监听地址（未指定时读取 config.HOST）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help='服务监听端口（未指定时读取 config.PORTS["web"]）',
    )
    cfg.add_workspace_scene_args(parser)
    parser.add_argument(
        "--no-scheduler",
        action="store_true",
        help="禁用内置后台周期调度（仅提供 Web 定义与手动/外部监视）",
    )
    parser.add_argument(
        "--tick",
        type=float,
        default=1.0,
        help="周期调度轮询间隔（秒，默认 1.0）",
    )
    parser.add_argument(
        "--auth-mode",
        choices=("optional", "required", "off"),
        default=os.environ.get("FORMULA_AUTH_MODE", "optional"),
        help="角色权限模式：optional（默认，支持值班只读锁与工程师登录）/ required（默认只读，写操作需工程师登录）/ off",
    )
    parser.add_argument(
        "--no-mcp",
        action="store_true",
        help="禁用内嵌的 MCP Streamable HTTP 端点（/mcp 与 /api/mcp）",
    )
    parser.add_argument(
        "--mcp-read-only",
        action="store_true",
        default=os.environ.get("FORMULA_MCP_READ_ONLY", "").strip().lower() in ("1", "true", "yes"),
        help="以内嵌只读模式暴露 MCP 服务（禁止 AI 执行任何写库/控机工具）",
    )
    parser.add_argument(
        "--mcp-tool-prefix",
        default=os.environ.get("FORMULA_MCP_TOOL_PREFIX", "formula_"),
        help="MCP 工具名称模块前缀（默认 formula_）",
    )
    add_tls_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    import uvicorn
    from .app import create_app
    bind_host, bind_port = resolve_bind_host_port(args.host, args.port, service="web")
    app = create_app(
        formula_db=Path(args.formula_db) if args.formula_db else None,
        workspace=Path(args.workspace) if args.workspace else None,
        runtime=args.runtime,
        scene=args.scene,
        enable_scheduler=not args.no_scheduler,
        scheduler_tick=args.tick,
        auth_mode=args.auth_mode,
        enable_mcp=not args.no_mcp,
        mcp_read_only=bool(args.mcp_read_only),
        mcp_tool_prefix=args.mcp_tool_prefix,
    )
    tls_paths = resolve_cli_tls(args, project_root=Path(__file__).resolve().parent.parent)
    uvicorn_kwargs: dict = {"host": bind_host, "port": bind_port, "log_level": "info"}
    if tls_paths is not None:
        uvicorn_kwargs["ssl_certfile"] = str(tls_paths[0])
        uvicorn_kwargs["ssl_keyfile"] = str(tls_paths[1])
    uvicorn.run(app, **uvicorn_kwargs)


if __name__ == "__main__":
    main()
