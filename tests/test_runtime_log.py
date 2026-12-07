"""Formula 按天运行日志文件、90 天清理与检索回归测试。"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from formula.runtime_log import configure_runtime_logger, render_runtime_log_viewer_html


class FormulaRuntimeLogTests(unittest.TestCase):
    def test_daily_log_and_90d_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            rlog = configure_runtime_logger(log_dir)
            self.assertEqual(rlog.get_retention_days(), 90)
            rlog.log("ERROR", "formula", "eval_failed", "公式计算失败")
            rlog.log("ERROR", "message_bus", "worker_error", "MQTT 消费异常")

            old_day = (datetime.now() - timedelta(days=95)).strftime("%Y%m%d")
            old_file = log_dir / f"formula-runtime-{old_day}.log"
            old_file.write_text("2025-01-01 00:00:00.000 [ERROR] [formula] [old] expired\n", encoding="utf-8")

            res = rlog.read_logs(log_type="message_bus", keyword="MQTT")
            self.assertEqual(res["matched_lines"], 1)
            self.assertEqual(res["items"][0]["level"], "ERROR")

            cleaned = rlog.cleanup_expired(force=True)
            self.assertEqual(cleaned["removed_files"], 1)
            self.assertFalse(old_file.exists())

            html_doc = render_runtime_log_viewer_html(module_title="Formula 运行日志", api_prefix="/api/runtime-logs")
            self.assertIn("/api/runtime-logs", html_doc)

    def test_mcp_daily_runtime_log_tools(self) -> None:
        """验证 Formula MCP 4 个按天运行日志文件工具（列表/查询/保留策略/设置并立即清理与只读保护）。"""
        import asyncio
        import importlib
        import sys
        import types

        # 兼容无 mcp 第三方包的离线测试环境：注入轻量 FastMCP 桩捕获所有注册工具
        added_stubs: list[str] = []
        registered: dict[str, dict] = {}
        try:
            import mcp.server.fastmcp  # type: ignore[import-not-found]
            has_real_mcp = True
        except ModuleNotFoundError:
            has_real_mcp = False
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
                    sys.modules[name] = types.ModuleType(name)
                    added_stubs.append(name)

            class _FakeFastMCP:
                def __init__(self, *args, **kwargs):
                    self._tools = {}

                def tool(self, *, name, title="", annotations=None, meta=None):
                    def _dec(fn):
                        entry = {"fn": fn, "title": title, "annotations": annotations, "meta": meta}
                        self._tools[name] = entry
                        registered[name] = entry
                        return fn
                    return _dec

                def resource(self, uri):
                    return lambda fn: fn

                def prompt(self, **kwargs):
                    return lambda fn: fn

            class _FakeAnn:
                def __init__(self, **kwargs):
                    self.__dict__.update(kwargs)

            sys.modules["mcp.server.fastmcp"].FastMCP = _FakeFastMCP
            sys.modules["mcp.server.fastmcp.server"].StreamableHTTPASGIApp = object
            sys.modules["mcp.server.transport_security"].TransportSecuritySettings = lambda **kw: kw
            sys.modules["mcp.types"].ToolAnnotations = _FakeAnn
            sys.modules.pop("formula.mcp_server", None)

        try:
            mcp_mod = importlib.import_module("formula.mcp_server")
            with tempfile.TemporaryDirectory() as tmp:
                tmp_root = Path(tmp)
                ws = tmp_root / "ws"
                ws.mkdir(parents=True, exist_ok=True)
                log_dir = tmp_root / "logs"
                rlog = configure_runtime_logger(log_dir, module="formula", env_prefix="FORMULA")
                rlog.log("INFO", "scheduler", "tick", "周期调度正常运行")
                rlog.log("WARNING", "formula", "slow_eval", "公式执行耗时偏高")
                rlog.log("ERROR", "message_bus", "worker_error", "MQTT 连接断开重试")

                today_iso = datetime.now().strftime("%Y-%m-%d")
                today_file = f"formula-runtime-{datetime.now().strftime('%Y%m%d')}.log"
                old_day = (datetime.now() - timedelta(days=45)).strftime("%Y%m%d")
                old_file = log_dir / f"formula-runtime-{old_day}.log"
                old_file.write_text("2025-01-01 00:00:00.000 [ERROR] [formula] [old] expired\n", encoding="utf-8")

                server = mcp_mod.create_mcp_server(
                    formula_db=tmp_root / "formula.db",
                    workspace_root=ws,
                    read_only=False,
                )
                if has_real_mcp:
                    tools_map = {t.name: t.fn for t in server._tool_manager.list_tools()}
                else:
                    tools_map = {k: v["fn"] for k, v in server._tools.items()}

                expected = {
                    "formula_list_runtime_log_files",
                    "formula_query_runtime_log_content",
                    "formula_get_runtime_log_retention",
                    "formula_set_runtime_log_retention",
                }
                self.assertTrue(expected.issubset(set(tools_map.keys())))

                async def _verify():
                    # 1. 列出日志文件
                    listed = await tools_map["formula_list_runtime_log_files"](date=today_iso, filename="runtime")
                    self.assertEqual(len(listed["files"]), 1)
                    self.assertEqual(listed["files"][0]["name"], today_file)

                    # 2. 查询日志内容
                    queried = await tools_map["formula_query_runtime_log_content"](
                        date=today_iso,
                        filename=today_file,
                        keyword="MQTT",
                        level="ERROR",
                        limit=20,
                    )
                    self.assertEqual(queried["matched_lines"], 1)
                    self.assertEqual(queried["items"][0]["level"], "ERROR")
                    self.assertIn("MQTT 连接断开重试", queried["items"][0]["message"])

                    # 3. 读取保留策略
                    cfg = await tools_map["formula_get_runtime_log_retention"]()
                    self.assertEqual(cfg["retention_days"], 90)

                    # 4. 非法保留天数校验
                    with self.assertRaises(ValueError):
                        await tools_map["formula_set_runtime_log_retention"](retention_days=0)
                    with self.assertRaises(ValueError):
                        await tools_map["formula_set_runtime_log_retention"](retention_days=3651)

                    # 5. 设置保留天数 30 并立即清理 45 天前的过期日志
                    res = await tools_map["formula_set_runtime_log_retention"](retention_days=30)
                    self.assertEqual(res["retention_days"], 30)
                    self.assertEqual(res["removed_files"], 1)
                    self.assertFalse(old_file.exists())

                    # 6. 只读模式禁止修改保留天数
                    ro_server = mcp_mod.create_mcp_server(
                        formula_db=tmp_root / "formula.db",
                        workspace_root=ws,
                        read_only=True,
                    )
                    ro_tools = (
                        {t.name: t.fn for t in ro_server._tool_manager.list_tools()}
                        if has_real_mcp
                        else {k: v["fn"] for k, v in ro_server._tools.items()}
                    )
                    with self.assertRaises(PermissionError):
                        await ro_tools["formula_set_runtime_log_retention"](retention_days=60)

                asyncio.run(_verify())
        finally:
            if added_stubs:
                sys.modules.pop("formula.mcp_server", None)
                for name in added_stubs:
                    sys.modules.pop(name, None)


if __name__ == "__main__":
    unittest.main()
