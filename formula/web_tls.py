"""统一 Python Web 服务 HTTPS/TLS 配置辅助模块（支持 --ssl-cert / --ssl-key 与环境变量）。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import ssl


ENV_SSL_CERT = "SCADA_SSL_CERT"
ENV_SSL_KEY = "SCADA_SSL_KEY"


def add_tls_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """为命令行解析器注册统一的 --ssl-cert 与 --ssl-key 参数。"""
    parser.add_argument(
        "--ssl-cert",
        type=Path,
        default=None,
        help=f"HTTPS 证书文件路径（PEM，如 mkcert 生成的 server.pem；未传时读取环境变量 {ENV_SSL_CERT}）",
    )
    parser.add_argument(
        "--ssl-key",
        type=Path,
        default=None,
        help=f"HTTPS 私钥文件路径（PEM，如 mkcert 生成的 server-key.pem；未传时读取环境变量 {ENV_SSL_KEY}）",
    )
    return parser


def resolve_tls_paths(
    ssl_cert: str | Path | None = None,
    ssl_key: str | Path | None = None,
) -> tuple[Path, Path] | None:
    """解析并校验 HTTPS 证书与私钥路径；两者均未指定时返回 None（走 HTTP）。"""
    cert_raw = ssl_cert if ssl_cert not in (None, "") else os.environ.get(ENV_SSL_CERT, "").strip()
    key_raw = ssl_key if ssl_key not in (None, "") else os.environ.get(ENV_SSL_KEY, "").strip()
    if not cert_raw and not key_raw:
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
) -> bool:
    """按需为 HTTPServer 套接字包装 TLS；返回是否成功启用 HTTPS。"""
    resolved = resolve_tls_paths(ssl_cert, ssl_key)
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
