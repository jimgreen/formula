"""Formula Studio Web 服务 CLI 启动入口。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import uvicorn

from .app import create_app
from .config import DEFAULT_FORMULA_DB, DEFAULT_HOST, DEFAULT_PORT, DEFAULT_WORKSPACE_ROOT


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="启动公式定义与监视 Web 工作台")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"监听地址（默认 {DEFAULT_HOST}）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"监听端口（默认 {DEFAULT_PORT}）")
    parser.add_argument(
        "--workspace-root",
        default=str(DEFAULT_WORKSPACE_ROOT),
        help=f"输入/输出 SQLite 数据库工作根目录（默认 {DEFAULT_WORKSPACE_ROOT}）",
    )
    parser.add_argument(
        "--formula-db",
        default=str(DEFAULT_FORMULA_DB),
        help=f"公式定义 SQLite 数据库路径（默认 {DEFAULT_FORMULA_DB}）",
    )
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
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    app = create_app(
        formula_db=Path(args.formula_db),
        workspace_root=Path(args.workspace_root),
        enable_scheduler=not args.no_scheduler,
        scheduler_tick=args.tick,
        auth_mode=args.auth_mode,
        enable_mcp=not args.no_mcp,
        mcp_read_only=bool(args.mcp_read_only),
        mcp_tool_prefix=args.mcp_tool_prefix,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
