"""Formula Web / MCP 后台脱离启动集成回归测试。"""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import formula.__main__ as formula_web_main


def _import_formula_mcp_server():
    """导入 formula.mcp_server；当测试环境未安装可选依赖 mcp 时提供最小占位 stub。"""
    try:
        return importlib.import_module("formula.mcp_server"), []
    except ModuleNotFoundError as exc:
        if exc.name != "mcp" and not str(exc.name or "").startswith("mcp."):
            raise
    added: list[str] = []
    stub_names = (
        "mcp",
        "mcp.server",
        "mcp.server.fastmcp",
        "mcp.server.fastmcp.server",
        "mcp.server.transport_security",
        "mcp.types",
    )
    for name in stub_names:
        if name not in sys.modules:
            mod = types.ModuleType(name)
            sys.modules[name] = mod
            added.append(name)
    sys.modules["mcp.server.fastmcp"].FastMCP = object
    sys.modules["mcp.server.fastmcp.server"].StreamableHTTPASGIApp = object
    sys.modules["mcp.server.transport_security"].TransportSecuritySettings = object
    sys.modules["mcp.types"].ToolAnnotations = object
    sys.modules.pop("formula.mcp_server", None)
    return importlib.import_module("formula.mcp_server"), added


class TestFormulaWebDaemonIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.formula_mcp_main, cls._added_stubs = _import_formula_mcp_server()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._added_stubs:
            sys.modules.pop("formula.mcp_server", None)
            for name in cls._added_stubs:
                sys.modules.pop(name, None)

    def test_parsers_accept_daemon_and_foreground(self) -> None:
        web_args = formula_web_main.build_arg_parser().parse_args(["--daemon"])
        self.assertTrue(web_args.daemon)
        self.assertFalse(web_args.foreground)

        mcp_args = self.formula_mcp_main.build_arg_parser().parse_args(["--foreground"])
        self.assertTrue(mcp_args.foreground)
        self.assertFalse(mcp_args.daemon)

    def test_web_main_exits_early_when_daemonized(self) -> None:
        with mock.patch.object(formula_web_main, "_maybe_daemonize_web", return_value=True) as mocked:
            formula_web_main.main(["--host", "127.0.0.1", "--port", "0", "--daemon"])
            mocked.assert_called_once()
            _, kwargs = mocked.call_args
            self.assertEqual(kwargs["module"], "formula")
            self.assertIn("--daemon", kwargs["argv"])

    def test_mcp_stdio_never_daemonizes_even_with_daemon_flag(self) -> None:
        fake_mcp = mock.MagicMock()
        with (
            mock.patch.object(self.formula_mcp_main, "_maybe_daemonize_mcp_http", return_value=True) as daemon_mock,
            mock.patch.object(self.formula_mcp_main, "create_mcp_server", return_value=fake_mcp) as create_mock,
        ):
            self.formula_mcp_main.main(["--transport", "stdio", "--daemon"])
            daemon_mock.assert_not_called()
            create_mock.assert_called_once()
            fake_mcp.run.assert_called_once_with(transport="stdio")

    def test_mcp_http_exits_early_when_daemonized(self) -> None:
        with (
            mock.patch.object(self.formula_mcp_main, "_maybe_daemonize_mcp_http", return_value=True) as daemon_mock,
            mock.patch.object(self.formula_mcp_main, "create_mcp_server") as create_mock,
        ):
            self.formula_mcp_main.main(["--transport", "streamable-http", "--host", "127.0.0.1", "--port", "0", "--daemon"])
            daemon_mock.assert_called_once()
            create_mock.assert_not_called()

    def test_start_ps1_supports_daemon_and_foreground(self) -> None:
        ps1 = (ROOT / "start.ps1").read_text(encoding="utf-8")
        self.assertIn("[switch]$Foreground", ps1)
        self.assertIn("--daemon", ps1)
        self.assertIn("--foreground", ps1)


if __name__ == "__main__":
    unittest.main()
