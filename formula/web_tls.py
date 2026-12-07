"""统一 Python Web 服务 HTTPS/TLS 配置辅助模块（支持零参数自动发现默认证书、--ssl-cert/--ssl-key、--http 与环境变量）。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import ssl


ENV_SSL_CERT = "SCADA_SSL_CERT"
ENV_SSL_KEY = "SCADA_SSL_KEY"
ENV_SSL_DISABLE = "SCADA_SSL_DISABLE"
DEFAULT_CERT_NAME = "server.pem"
DEFAULT_KEY_NAME = "server-key.pem"


def add_tls_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """为命令行解析器注册统一的 --ssl-cert、--ssl-key 与 --http 参数。"""
    parser.add_argument(
        "--ssl-cert",
        type=Path,
        default=None,
        help=f"HTTPS 证书路径（省略时自动读取 {ENV_SSL_CERT} 或探测 certs/{DEFAULT_CERT_NAME}、~/.scada/certs/{DEFAULT_CERT_NAME}）",
    )
    parser.add_argument(
        "--ssl-key",
        type=Path,
        default=None,
        help=f"HTTPS 私钥路径（省略时自动读取 {ENV_SSL_KEY} 或探测 certs/{DEFAULT_KEY_NAME}、~/.scada/certs/{DEFAULT_KEY_NAME}）",
    )
    parser.add_argument(
        "--http",
        dest="force_http",
        action="store_true",
        help=f"强制以明文 HTTP 启动，忽略默认证书目录与环境变量（等价于 {ENV_SSL_DISABLE}=1）",
    )
    return parser


def default_cert_search_dirs(project_root: str | Path | None = None) -> list[Path]:
    """返回默认证书探测目录列表（优先共同上级根目录/certs 供全部服务共享，其次项目目录/certs、~/.scada/certs）。"""
    dirs: list[Path] = []
    if project_root is not None:
        base = Path(project_root).expanduser().resolve()
        if base.parent != base:
            dirs.append(base.parent / "certs")
        dirs.append(base / "certs")
    cwd = Path.cwd().resolve()
    dirs.append(cwd / "certs")
    dirs.append(Path.home() / ".scada" / "certs")
    unique: list[Path] = []
    seen: set[Path] = set()
    for item in dirs:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def discover_default_tls_paths(project_root: str | Path | None = None) -> tuple[Path, Path] | None:
    """按默认目录优先级自动探测成对存在的 server.pem 与 server-key.pem。"""
    for directory in default_cert_search_dirs(project_root):
        cert = directory / DEFAULT_CERT_NAME
        key = directory / DEFAULT_KEY_NAME
        if cert.is_file() and key.is_file():
            return cert.resolve(), key.resolve()
    return None


def resolve_tls_paths(
    ssl_cert: str | Path | None = None,
    ssl_key: str | Path | None = None,
    *,
    auto_discover: bool = False,
    disable_tls: bool = False,
    project_root: str | Path | None = None,
) -> tuple[Path, Path] | None:
    """解析并校验 HTTPS 证书与私钥路径；未启用时返回 None（走 HTTP）。"""
    env_disabled = os.environ.get(ENV_SSL_DISABLE, "").strip().lower() in {"1", "true", "yes"}
    if disable_tls or env_disabled:
        return None
    cert_raw = ssl_cert if ssl_cert not in (None, "") else os.environ.get(ENV_SSL_CERT, "").strip()
    key_raw = ssl_key if ssl_key not in (None, "") else os.environ.get(ENV_SSL_KEY, "").strip()
    if not cert_raw and not key_raw:
        if auto_discover:
            return discover_default_tls_paths(project_root)
        return None
    if not cert_raw or not key_raw:
        raise ValueError("启用 HTTPS 时必须同时提供 --ssl-cert 与 --ssl-key（或同时设置 SCADA_SSL_CERT 与 SCADA_SSL_KEY）")
    cert_path = Path(cert_raw).expanduser().resolve()
    key_path = Path(key_raw).expanduser().resolve()
    if not cert_path.is_file():
        raise FileNotFoundError(f"HTTPS 证书文件不存在：{cert_path}")
    if not key_path.is_file():
        raise FileNotFoundError(f"HTTPS 私钥文件不存在：{key_path}")
    return cert_path, key_path


def resolve_cli_tls(args, *, project_root: str | Path | None = None) -> tuple[Path, Path] | None:
    """CLI 入口专用：支持零参数自动探测默认证书目录，或由 --http 强制关闭。"""
    return resolve_tls_paths(
        getattr(args, "ssl_cert", None),
        getattr(args, "ssl_key", None),
        auto_discover=True,
        disable_tls=bool(getattr(args, "force_http", False)),
        project_root=project_root,
    )


def build_ssl_context(cert_path: str | Path, key_path: str | Path) -> ssl.SSLContext:
    """构建安全 TLS 服务端上下文（最低 TLS 1.2）。"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    if hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx


def wrap_http_server_tls(
    server,
    ssl_cert: str | Path | None = None,
    ssl_key: str | Path | None = None,
    *,
    auto_discover: bool = False,
    disable_tls: bool = False,
    project_root: str | Path | None = None,
) -> bool:
    """按需为 HTTPServer 套接字包装 TLS；返回是否成功启用 HTTPS。"""
    resolved = resolve_tls_paths(
        ssl_cert,
        ssl_key,
        auto_discover=auto_discover,
        disable_tls=disable_tls,
        project_root=project_root,
    )
    if resolved is None:
        server.tls_enabled = False
        return False
    cert_path, key_path = resolved
    ctx = build_ssl_context(cert_path, key_path)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.tls_enabled = True
    server.tls_cert_path = cert_path
    server.tls_key_path = key_path
    return True
