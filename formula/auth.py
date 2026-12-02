"""轻量级角色权限认证模块（只读值班 viewer / 工程师 engineer，纯 Python 标准库实现）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

AUTH_COOKIE_NAME = "formula_studio_session"
VALID_AUTH_MODES = ("optional", "required", "off")
VALID_USER_ROLES = ("viewer", "engineer")
SESSION_TTL_SECONDS = 7 * 24 * 3600


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    """使用 scrypt 对密码进行加盐不可逆哈希。"""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """校验明文密码是否匹配存储的 scrypt 哈希。"""
    parts = (stored_hash or "").split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    _, salt_hex, expected_hex = parts
    try:
        candidate = hash_password(password, salt_hex=salt_hex).split("$")[2]
    except Exception:
        return False
    return hmac.compare_digest(candidate, expected_hex)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


class AuthManager:
    """基于 formula.db 的轻量账号管理与 HMAC 会话签名器。"""

    def __init__(self, store: Any, *, auth_mode: str = "optional") -> None:
        mode = str(auth_mode or "optional").strip().lower()
        if mode not in VALID_AUTH_MODES:
            mode = "optional"
        self.store = store
        self.auth_mode = mode
        self._secret = self._ensure_secret()
        self.ensure_default_users()

    def _ensure_secret(self) -> bytes:
        env_secret = os.environ.get("FORMULA_AUTH_SECRET", "").strip()
        if env_secret:
            return env_secret.encode("utf-8")
        saved = self.store.get_setting("auth_secret")
        if saved:
            return str(saved).encode("utf-8")
        generated = secrets.token_hex(32)
        self.store.set_setting("auth_secret", generated)
        return generated.encode("utf-8")

    def ensure_default_users(self) -> None:
        """若账号表为空，自动初始化默认只读值班账号与工程师账号。"""
        viewer_pwd = os.environ.get("FORMULA_VIEWER_PASSWORD", "viewer123")
        engineer_pwd = os.environ.get("FORMULA_ENGINEER_PASSWORD", "engineer123")
        now = _now_iso()
        conn = self.store._connect()
        try:
            with conn:
                for username, role, display_name, pwd in (
                    ("viewer", "viewer", "只读值班员", viewer_pwd),
                    ("engineer", "engineer", "系统工程师", engineer_pwd),
                ):
                    exists = conn.execute(
                        "SELECT 1 FROM sys_auth_user WHERE username = ?", (username,)
                    ).fetchone()
                    if exists is None:
                        conn.execute(
                            """
                            INSERT INTO sys_auth_user(
                                username, role, display_name, password_hash, enabled, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, 1, ?, ?)
                            """,
                            (username, role, display_name, hash_password(pwd), now, now),
                        )
        finally:
            conn.close()

    def issue_token(self, *, username: str, role: str, display_name: str = "") -> str:
        """签发带过期时间的 HMAC-SHA256 会话令牌。"""
        payload = {
            "u": username,
            "r": role,
            "d": display_name or username,
            "exp": int(time.time()) + SESSION_TTL_SECONDS,
        }
        body = _b64url_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        sig = _b64url_encode(hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def verify_token(self, token: str | None) -> dict[str, Any] | None:
        """校验会话令牌合法性与过期时间，无效返回 None。"""
        if not token or "." not in token:
            return None
        body, sig = token.split(".", 1)
        expected = _b64url_encode(hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
        except Exception:
            return None
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        role = str(payload.get("r") or "")
        if role not in VALID_USER_ROLES:
            return None
        return {
            "username": str(payload.get("u") or ""),
            "role": role,
            "display_name": str(payload.get("d") or payload.get("u") or ""),
        }

    def authenticate(self, username: str, password: str) -> dict[str, Any] | None:
        """验证账号密码，通过则返回用户信息字典。"""
        uname = str(username or "").strip()
        if not uname:
            return None
        conn = self.store._connect()
        try:
            row = conn.execute(
                "SELECT username, role, display_name, password_hash, enabled FROM sys_auth_user WHERE username = ?",
                (uname,),
            ).fetchone()
            if row is None or not row["enabled"]:
                return None
            if not verify_password(password, row["password_hash"]):
                return None
            return {
                "username": row["username"],
                "role": row["role"],
                "display_name": row["display_name"],
            }
        finally:
            conn.close()

    def change_password(self, username: str, old_password: str, new_password: str) -> None:
        """修改指定账号密码。"""
        if len(new_password or "") < 4:
            raise ValueError("新密码长度不能少于 4 位")
        user = self.authenticate(username, old_password)
        if user is None:
            raise ValueError("原密码错误或账号不可用")
        conn = self.store._connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE sys_auth_user SET password_hash = ?, updated_at = ? WHERE username = ?",
                    (hash_password(new_password), _now_iso(), username),
                )
        finally:
            conn.close()

    def list_users(self) -> list[dict[str, Any]]:
        """列出系统已配置的账号（不含密码哈希）。"""
        conn = self.store._connect()
        try:
            rows = conn.execute(
                "SELECT username, role, display_name, enabled, updated_at FROM sys_auth_user ORDER BY role, username"
            ).fetchall()
            return [
                {
                    "username": r["username"],
                    "role": r["role"],
                    "display_name": r["display_name"],
                    "enabled": bool(r["enabled"]),
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]
        finally:
            conn.close()

    def resolve_session(self, token: str | None) -> dict[str, Any]:
        """根据 auth_mode 与会话令牌解析当前请求的有效身份。"""
        if self.auth_mode == "off":
            return {
                "authenticated": True,
                "username": "engineer",
                "role": "engineer",
                "display_name": "系统工程师",
                "can_edit": True,
                "auth_mode": self.auth_mode,
                "locked": False,
            }

        parsed = self.verify_token(token)
        if parsed is not None:
            role = parsed["role"]
            return {
                "authenticated": True,
                "username": parsed["username"],
                "role": role,
                "display_name": parsed["display_name"],
                "can_edit": role == "engineer",
                "auth_mode": self.auth_mode,
                "locked": role != "engineer",
            }

        # 未携带有效令牌时：optional 模式默认工程师（方便单机直开，可一键锁为只读）；required 模式默认只读值班
        if self.auth_mode == "optional":
            return {
                "authenticated": False,
                "username": "engineer",
                "role": "engineer",
                "display_name": "本地工程师",
                "can_edit": True,
                "auth_mode": self.auth_mode,
                "locked": False,
            }
        return {
            "authenticated": False,
            "username": "viewer",
            "role": "viewer",
            "display_name": "只读值班员",
            "can_edit": False,
            "auth_mode": self.auth_mode,
            "locked": True,
        }
