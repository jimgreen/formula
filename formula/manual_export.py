"""Formula Studio 软件说明书导出引擎（自包含 HTML 打包与无头浏览器高清 PDF 生成）。"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent / "web"
MANUAL_HTML_PATH = WEB_DIR / "manual.html"
MANUAL_ASSETS_DIR = WEB_DIR / "manual_assets"
PDF_CACHE_DIR = Path(tempfile.gettempdir()) / "formula_studio_manual_cache"

_PDF_LOCK = threading.Lock()
_IMG_SRC_RE = re.compile(r'src=(["\'])/static/manual_assets/([^"\']+)\1')


def _find_headless_browser() -> str | None:
    """按优先级探测本机可用于无头打印 PDF 的 Chromium 内核浏览器。"""
    env_bin = os.environ.get("FORMULA_PDF_BROWSER", "").strip()
    if env_bin and Path(env_bin).exists():
        return env_bin

    for name in ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge"):
        found = shutil.which(name)
        if found:
            return found

    win_candidates = (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        r"/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    )
    for path in win_candidates:
        if Path(path).exists():
            return path
    return None


def _inline_manual_assets(html_text: str) -> str:
    """将说明书中引用的本地 PNG/SVG 截图内联为 Base64 Data URI，确保离线 HTML 与 PDF 零裂图。"""

    def _replace(match: re.Match[str]) -> str:
        quote = match.group(1)
        rel_name = match.group(2).lstrip("/")
        asset_path = (MANUAL_ASSETS_DIR / rel_name).resolve()
        try:
            asset_path.relative_to(MANUAL_ASSETS_DIR.resolve())
        except ValueError:
            return match.group(0)
        if not asset_path.is_file():
            return match.group(0)
        suffix = asset_path.suffix.lower()
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".svg": "image/svg+xml",
        }.get(suffix, "application/octet-stream")
        b64 = base64.b64encode(asset_path.read_bytes()).decode("ascii")
        return f"src={quote}data:{mime};base64,{b64}{quote}"

    return _IMG_SRC_RE.sub(_replace, html_text)


def render_standalone_manual_html(*, for_pdf: bool = False) -> bytes:
    """生成完整自包含离线 HTML 字节流（内置全部样式与截图，零外部依赖）。"""
    if not MANUAL_HTML_PATH.is_file():
        raise FileNotFoundError(f"软件说明书文件不存在: {MANUAL_HTML_PATH}")

    raw_html = MANUAL_HTML_PATH.read_text(encoding="utf-8")
    inlined = _inline_manual_assets(raw_html)
    mode = "pdf" if for_pdf else "standalone"
    # 标记导出模式，供页面 CSS 自动隐藏在线返回按钮与顶部交互操作条
    inlined = inlined.replace("<html ", f'<html data-export="{mode}" ', 1)
    return inlined.encode("utf-8")


def render_manual_pdf() -> bytes:
    """将软件说明书渲染为高清 A4 矢量图文 PDF（按内容 SHA-256 缓存加速）。"""
    html_bytes = render_standalone_manual_html(for_pdf=True)
    digest = hashlib.sha256(html_bytes).hexdigest()[:16]
    PDF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached_pdf = PDF_CACHE_DIR / f"formula_studio_manual_{digest}.pdf"

    if cached_pdf.is_file() and cached_pdf.stat().st_size > 1024:
        return cached_pdf.read_bytes()

    browser = _find_headless_browser()
    if not browser:
        raise RuntimeError(
            "当前运行环境未检测到 Chrome / Edge 无头浏览器，无法直接生成 PDF；"
            "请下载 HTML 版本后通过浏览器打印另存为 PDF，或设置环境变量 FORMULA_PDF_BROWSER。"
        )

    with _PDF_LOCK:
        if cached_pdf.is_file() and cached_pdf.stat().st_size > 1024:
            return cached_pdf.read_bytes()

        with tempfile.TemporaryDirectory(
            prefix="formula_manual_pdf_", ignore_cleanup_errors=True
        ) as tmpdir:
            tmp_root = Path(tmpdir)
            html_file = tmp_root / "manual.html"
            out_pdf = tmp_root / "manual.pdf"
            user_data_dir = tmp_root / "profile"
            html_file.write_bytes(html_bytes)

            cmd = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-extensions",
                "--no-first-run",
                "--disable-background-networking",
                "--no-pdf-header-footer",
                f"--user-data-dir={user_data_dir}",
                f"--print-to-pdf={out_pdf}",
                html_file.as_uri(),
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            if not out_pdf.is_file() or out_pdf.stat().st_size < 1024:
                err_tail = (proc.stderr or proc.stdout or "").strip()[-400:]
                raise RuntimeError(f"无头浏览器渲染 PDF 失败 (code={proc.returncode}): {err_tail}")

            pdf_bytes = out_pdf.read_bytes()
            if not pdf_bytes.startswith(b"%PDF-"):
                raise RuntimeError("生成的 PDF 文件头异常")

            tmp_cache = cached_pdf.with_suffix(".pdf.tmp")
            tmp_cache.write_bytes(pdf_bytes)
            tmp_cache.replace(cached_pdf)
            return pdf_bytes
