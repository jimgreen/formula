"""RTDB 统一的工作区安全文件导出后端（目录浏览、新建目录与原子保存）。"""
from __future__ import annotations

import base64
import os
from pathlib import Path, PurePosixPath
import stat
from tempfile import NamedTemporaryFile
from typing import Any


MAX_EXPORT_BYTES = 64 * 1024 * 1024  # 单文件导出上限 64 MiB
MAX_EXPORT_BODY_BYTES = 90_000_000   # 兼容 Base64 编码的 JSON 请求体上限
_INVALID_NAME_CHARS = set('/\\\x00<>:"|?*')
_HIDDEN_SYSTEM_DIRS = frozenset({".git", ".scdfe", ".scada-trends", "node_modules", "__pycache__"})
_PROTECTED_DB_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal", ".lock"})


class ExportError(Exception):
    """导出参数、路径边界或目标文件冲突错误。"""

    def __init__(self, status: int, message: str, *, code: str = "invalid_request") -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.code = str(code)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if os.name == "nt":
            attrs = path.lstat().st_file_attributes
            if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                return True
    except OSError:
        return False
    return False


def _clean_segment(segment: str, label: str) -> str:
    if not isinstance(segment, str):
        raise ExportError(400, f"{label}必须为字符串")
    text = segment.strip()
    if (
        not text
        or text in {".", ".."}
        or text.startswith(".")
        or text.endswith((" ", "."))
        or any(ch in _INVALID_NAME_CHARS for ch in text)
        or any(ord(ch) < 32 for ch in text)
    ):
        raise ExportError(400, f"{label}无效：{segment!r}")
    return text


def _resolve_relative_dir(workspace_root: str | Path, rel_dir: str | None, *, must_exist: bool = False) -> tuple[Path, Path, str]:
    root = Path(workspace_root).resolve()
    if not root.is_dir():
        raise ExportError(400, "工作区根目录不存在")
    raw = "" if rel_dir is None else str(rel_dir).strip().replace("\\", "/")
    if raw in {"", ".", "/"}:
        return root, root, ""
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
        raise ExportError(400, "导出目录必须为工作区内的相对路径")
    parts = [part for part in PurePosixPath(raw).parts if part not in {"", "."}]
    current = root
    cleaned: list[str] = []
    for part in parts:
        safe = _clean_segment(part, "目录名称")
        if safe in _HIDDEN_SYSTEM_DIRS:
            raise ExportError(400, f"不允许访问系统目录：{safe}")
        current = current / safe
        if current.exists() and _is_reparse_or_symlink(current):
            raise ExportError(400, "导出路径不能包含符号链接")
        cleaned.append(safe)
    resolved = current.resolve()
    if not resolved.is_relative_to(root):
        raise ExportError(400, "导出目录超出工作区根目录范围")
    if must_exist and not resolved.is_dir():
        raise ExportError(404, f"目录不存在：{'/'.join(cleaned)}", code="not_found")
    return root, resolved, "/".join(cleaned)


def _clean_filename(filename: str) -> str:
    safe = _clean_segment(filename, "文件名")
    low = safe.lower()
    if any(low.endswith(ext) for ext in _PROTECTED_DB_SUFFIXES):
        raise ExportError(400, "禁止导出或覆盖数据库及锁文件")
    return safe


def list_export_dirs(workspace_root: str | Path, rel_dir: str | None = "") -> dict[str, Any]:
    """列出工作区指定相对目录下的直接子目录列表。"""
    root, target, normalized = _resolve_relative_dir(workspace_root, rel_dir, must_exist=True)
    subdirs: list[str] = []
    try:
        with os.scandir(target) as entries:
            for entry in entries:
                if entry.name.startswith(".") or entry.name in _HIDDEN_SYSTEM_DIRS:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.is_symlink():
                        continue
                    if os.name == "nt":
                        attrs = entry.stat(follow_symlinks=False).st_file_attributes
                        if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                            continue
                    subdirs.append(entry.name)
                except OSError:
                    continue
    except OSError as exc:
        raise ExportError(400, f"无法读取目录：{exc}") from exc
    subdirs.sort(key=str.lower)
    parent = ""
    if normalized:
        parent = "/".join(normalized.split("/")[:-1])
    return {
        "workspace_root": str(root),
        "dir": normalized,
        "parent": parent if normalized else None,
        "dirs": subdirs,
    }


def create_export_dir(workspace_root: str | Path, parent_rel: str | None, name: str) -> dict[str, Any]:
    """在工作区相对目录下新建子目录。"""
    root, parent_path, parent_norm = _resolve_relative_dir(workspace_root, parent_rel, must_exist=True)
    safe_name = _clean_segment(name, "目录名称")
    if safe_name in _HIDDEN_SYSTEM_DIRS:
        raise ExportError(400, f"不允许创建系统目录：{safe_name}")
    target = (parent_path / safe_name).resolve()
    if not target.is_relative_to(root):
        raise ExportError(400, "目标目录超出工作区根目录范围")
    if target.exists():
        if target.is_dir() and not _is_reparse_or_symlink(target):
            rel = f"{parent_norm}/{safe_name}" if parent_norm else safe_name
            return {"dir": rel, "path": str(target), "created": False}
        raise ExportError(409, f"同名文件已存在：{safe_name}", code="file_exists")
    try:
        target.mkdir(parents=False, exist_ok=False)
    except OSError as exc:
        raise ExportError(400, f"创建目录失败：{exc}") from exc
    rel = f"{parent_norm}/{safe_name}" if parent_norm else safe_name
    return {"dir": rel, "path": str(target), "created": True}


def save_export_file(
    workspace_root: str | Path,
    *,
    rel_dir: str | None = "",
    filename: str,
    content: str = "",
    encoding: str = "utf-8",
    overwrite: bool = False,
) -> dict[str, Any]:
    """将导出文件内容原子保存到工作区指定相对目录内。"""
    root, dir_path, dir_norm = _resolve_relative_dir(workspace_root, rel_dir, must_exist=False)
    safe_name = _clean_filename(filename)
    enc = str(encoding or "utf-8").strip().lower()
    if enc == "base64":
        try:
            raw_bytes = base64.b64decode(str(content or ""), validate=True)
        except Exception as exc:
            raise ExportError(400, "Base64 导出内容无效") from exc
    elif enc in {"utf-8", "utf8", "text"}:
        raw_bytes = str(content or "").encode("utf-8")
    else:
        raise ExportError(400, f"不支持的内容编码：{encoding}")
    if len(raw_bytes) > MAX_EXPORT_BYTES:
        raise ExportError(413, f"导出文件超过上限（{MAX_EXPORT_BYTES // (1024 * 1024)} MB）", code="payload_too_large")

    dir_path.mkdir(parents=True, exist_ok=True)
    target = (dir_path / safe_name).resolve()
    if not target.is_relative_to(root):
        raise ExportError(400, "导出文件路径超出工作区根目录范围")
    if target.exists():
        if _is_reparse_or_symlink(target) or target.is_dir():
            raise ExportError(400, "目标路径不可写入")
        if not overwrite:
            rel_existing = f"{dir_norm}/{safe_name}" if dir_norm else safe_name
            raise ExportError(409, f"目标文件已存在：{rel_existing}", code="file_exists")

    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(mode="wb", dir=dir_path, prefix=".export-", suffix=".tmp", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(raw_bytes)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise ExportError(500, f"写入导出文件失败：{exc}", code="io_error") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    rel_saved = f"{dir_norm}/{safe_name}" if dir_norm else safe_name
    return {
        "saved_path": str(target),
        "relative_path": rel_saved,
        "dir": dir_norm,
        "filename": safe_name,
        "size": len(raw_bytes),
    }
