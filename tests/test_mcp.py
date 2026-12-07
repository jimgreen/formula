"""Formula Studio MCP 服务（Streamable HTTP / 工具前缀 / 高危标注 / 只读守卫）端到端测试。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from formula.app import create_app


def _make_mcp_app(
    tmp_path: Path,
    *,
    mcp_read_only: bool = False,
    mcp_tool_prefix: str = "formula_",
):
    ws = tmp_path / "ws"
    db_dir = ws / "sub" / "nested"
    db_dir.mkdir(parents=True, exist_ok=True)
    demo_db = db_dir / "demo.db"
    conn = sqlite3.connect(demo_db)
    conn.execute(
        "CREATE TABLE meter (id INTEGER PRIMARY KEY, name TEXT, a REAL, b REAL, total REAL)"
    )
    conn.execute("INSERT INTO meter VALUES (1, 'M1', 12.5, 7.5, 0.0)")
    conn.commit()
    conn.close()

    return create_app(
        formula_db=tmp_path / "formula.db",
        workspace_root=ws,
        enable_scheduler=False,
        enable_mcp=True,
        mcp_read_only=mcp_read_only,
        mcp_tool_prefix=mcp_tool_prefix,
    )


async def _mcp_rpc(
    client: httpx.AsyncClient,
    endpoint: str,
    method: str,
    params: dict[str, Any] | None = None,
    req_id: int = 1,
) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    resp = await client.post(
        endpoint,
        json=body,
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 200, f"{endpoint} {method} -> {resp.status_code}: {resp.text}"
    return resp.json()


def _parse_tool_result(rpc_resp: dict[str, Any]) -> tuple[bool, Any]:
    result = rpc_resp.get("result") or {}
    is_err = bool(result.get("isError", False))
    if "structuredContent" in result and not is_err:
        sc = result["structuredContent"]
        return False, sc.get("result", sc) if isinstance(sc, dict) and set(sc.keys()) == {"result"} else sc
    content = result.get("content") or []
    text = content[0].get("text", "") if content else ""
    try:
        return is_err, json.loads(text)
    except Exception:
        return is_err, text


def test_mcp_streamable_http_protocol_naming_and_annotations(tmp_path: Path):
    """验证 POST /mcp 与 POST /api/mcp 的标准协议能力、模块前缀命名及高危标注。"""
    app = _make_mcp_app(tmp_path)

    async def _run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 1. /api/meta 暴露 MCP 元信息
                meta = (await client.get("/api/meta")).json()
                assert meta["mcp"]["enabled"] is True
                assert meta["mcp"]["transport"] == "streamable-http"
                assert "/mcp" in meta["mcp"]["endpoints"]
                assert "/api/mcp" in meta["mcp"]["endpoints"]

                # 2. 双路径 POST /mcp 与 POST /api/mcp 均支持 initialize（零 307 重定向）
                for ep in ("/mcp", "/api/mcp"):
                    init_resp = await _mcp_rpc(
                        client,
                        ep,
                        "initialize",
                        {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "pytest-client", "version": "1.0"},
                        },
                    )
                    assert init_resp["result"]["serverInfo"]["name"] == "Formula Studio"
                    assert "tools" in init_resp["result"]["capabilities"]
                    assert "resources" in init_resp["result"]["capabilities"]

                # 3. tools/list：校验全部工具带 formula_ 前缀，且风险标注清晰完整
                tools_resp = await _mcp_rpc(client, "/mcp", "tools/list")
                tools = tools_resp["result"]["tools"]
                assert len(tools) >= 34
                by_name = {t["name"]: t for t in tools}
                assert all(name.startswith("formula_") for name in by_name)

                # 只读工具标注检查
                t_ro = by_name["formula_list_databases"]
                assert t_ro["annotations"]["readOnlyHint"] is True
                assert t_ro["annotations"]["destructiveHint"] is False
                assert "[只读]" in t_ro["description"]

                # 高危写工具标注检查
                t_del = by_name["formula_delete_formula"]
                assert t_del["annotations"]["readOnlyHint"] is False
                assert t_del["annotations"]["destructiveHint"] is True
                assert "[高危写操作]" in t_del["description"]

                # 高危控机工具标注检查
                t_ctrl = by_name["formula_control_scheduler"]
                assert t_ctrl["annotations"]["destructiveHint"] is True
                assert t_ctrl["annotations"]["openWorldHint"] is True
                assert "[高危控机]" in t_ctrl["description"]

                t_bus = by_name["formula_control_message_bus"]
                assert t_bus["annotations"]["destructiveHint"] is True
                assert t_bus["annotations"]["openWorldHint"] is True
                assert "[高危控机]" in t_bus["description"]

                # 4. resources/list 与 resources/read
                res_list = await _mcp_rpc(client, "/api/mcp", "resources/list")
                uris = {r["uri"] for r in res_list["result"]["resources"]}
                assert {"formula://meta", "formula://dashboard", "formula://formulas", "formula://dependencies", "formula://templates"} <= uris

                res_meta = await _mcp_rpc(
                    client, "/api/mcp", "resources/read", {"uri": "formula://meta"}
                )
                meta_payload = json.loads(res_meta["result"]["contents"][0]["text"])
                assert meta_payload["tool_prefix"] == "formula_"
                assert meta_payload["read_only"] is False

                # 5. prompts/list 与 prompts/get
                p_list = await _mcp_rpc(client, "/mcp", "prompts/list")
                p_names = {p["name"] for p in p_list["result"]["prompts"]}
                assert "formula_diagnose_system" in p_names
                p_get = await _mcp_rpc(
                    client, "/mcp", "prompts/get", {"name": "formula_diagnose_system"}
                )
                assert "formula_get_dashboard_snapshot" in p_get["result"]["messages"][0]["content"]["text"]

    asyncio.run(_run())


def test_mcp_full_tools_workflow_and_audit(tmp_path: Path):
    """通过 POST /mcp 执行全链路工具调用：查库->建公式->校核->试算->写回->回滚->总线模拟->删除保护->审计。"""
    app = _make_mcp_app(tmp_path)
    demo_db = app.state.engine.workspace_root / "sub" / "nested" / "demo.db"

    async def _run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:

                async def call_tool(name: str, arguments: dict[str, Any] | None = None):
                    rpc = await _mcp_rpc(
                        client,
                        "/mcp",
                        "tools/call",
                        {"name": name, "arguments": arguments or {}},
                    )
                    return _parse_tool_result(rpc)

                # 1. 查库、查表、查结构、查数据行
                err, dbs = await call_tool("formula_list_databases")
                assert not err and dbs["total"] >= 1
                err, tbls = await call_tool("formula_list_tables", {"db_path": "sub/nested/demo.db"})
                assert not err and any(t["name"] == "meter" for t in tbls["items"])
                err, rows = await call_tool(
                    "formula_query_table_rows",
                    {"db_path": "sub/nested/demo.db", "table_name": "meter"},
                )
                assert not err and rows["total"] == 1

                # 2. 创建公式 -> 校核 -> What-If 试算（不写库）-> 真实写回
                err, created = await call_tool(
                    "formula_create_formula",
                    {
                        "code": "MCP_SUM",
                        "name": "MCP测试求和",
                        "update_type": 2,
                        "formula_string": "total_out = [va[0] + vb[0]]",
                        "operands": [
                            {
                                "var_name": "total_out",
                                "role": "write",
                                "db_path": "sub/nested/demo.db",
                                "table_name": "meter",
                                "pk": {"id": 1},
                                "column_name": "total",
                            },
                            {
                                "var_name": "va",
                                "role": "read",
                                "db_path": "sub/nested/demo.db",
                                "table_name": "meter",
                                "pk": {"id": 1},
                                "column_name": "a",
                            },
                            {
                                "var_name": "vb",
                                "role": "read",
                                "db_path": "sub/nested/demo.db",
                                "table_name": "meter",
                                "pk": {"id": 1},
                                "column_name": "b",
                            },
                        ],
                    },
                )
                assert not err
                fid = created["id"]

                err, chk = await call_tool("formula_validate_formula", {"code": "MCP_SUM"})
                assert not err and chk["valid"] is True

                err, pv = await call_tool(
                    "formula_preview_formula",
                    {"code": "MCP_SUM", "overrides": {"va": 100.0, "vb": 25.0}},
                )
                assert not err and pv["output_value"] == 125.0

                err, calc = await call_tool("formula_calc_formula", {"code": "MCP_SUM", "write_back": True})
                assert not err and calc["ok"] is True and calc["output_value"] == 20.0

                conn = sqlite3.connect(demo_db)
                assert conn.execute("SELECT total FROM meter WHERE id = 1").fetchone()[0] == 20.0
                conn.close()

                # 3. 更新 -> 版本 Diff -> 回滚
                err, _ = await call_tool(
                    "formula_update_formula",
                    {"code": "MCP_SUM", "formula_string": "total_out = [va[0] * 10.0]"},
                )
                assert not err
                err, vers = await call_tool("formula_list_formula_versions", {"code": "MCP_SUM"})
                assert not err and vers["total"] == 2
                v1_id = min(vers["items"], key=lambda x: x["version_no"])["version_id"]

                err, diff = await call_tool(
                    "formula_diff_formula_versions",
                    {"code": "MCP_SUM", "from_version_id": v1_id},
                )
                assert not err and diff["has_changes"] is True

                err, rb = await call_tool(
                    "formula_rollback_formula_version",
                    {"code": "MCP_SUM", "version_id": v1_id},
                )
                assert not err and "va[0] + vb[0]" in rb["formula_string"]

                # 4. 模板浏览 + 消息总线模拟触发 + 依赖诊断 + 性能统计
                err, tpls = await call_tool("formula_list_templates")
                assert not err and tpls["total"] >= 8

                err, sim = await call_tool(
                    "formula_control_message_bus",
                    {
                        "action": "simulate",
                        "protocol": "mqtt",
                        "simulate_payload": {
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "column_name": "a",
                        },
                    },
                )
                assert not err and sim["matched_codes"] == ["MCP_SUM"]

                err, deps = await call_tool("formula_analyze_dependencies")
                assert not err and "nodes" in deps

                # 5. 高危删除保护：confirm=False 必须拒绝，confirm=True 才删除
                err_no_confirm, msg = await call_tool("formula_delete_formula", {"formula_id": fid})
                assert err_no_confirm is True and "confirm=True" in str(msg)

                err_del, del_res = await call_tool(
                    "formula_delete_formula", {"formula_id": fid, "confirm": True}
                )
                assert not err_del and del_res["deleted"] is True

                # 6. 验证全部 MCP 写操作已记录审计日志
                err, audit = await call_tool("formula_query_audit_logs", {"actor": "mcp_ai"})
                assert not err
                acts = {it["action"] for it in audit["items"]}
                assert {"mcp.formula.create", "mcp.formula.calc", "mcp.formula.rollback", "mcp.formula.delete"} <= acts

                # 7. 按天运行日志文件 4 个 MCP 工具端到端验证
                from datetime import datetime, timedelta
                from formula.runtime_log import get_runtime_logger

                rlog = get_runtime_logger()
                assert rlog is not None
                rlog.log("ERROR", "formula", "mcp_test", "MCP端到端日志检索验证")
                old_day = (datetime.now() - timedelta(days=40)).strftime("%Y%m%d")
                old_file = rlog.log_dir / f"formula-runtime-{old_day}.log"
                old_file.write_text("2025-01-01 00:00:00.000 [ERROR] [formula] [old] expired\n", encoding="utf-8")

                err, listed = await call_tool("formula_list_runtime_log_files", {"filename": "runtime"})
                assert not err and len(listed["files"]) >= 1

                err, queried = await call_tool(
                    "formula_query_runtime_log_content",
                    {"keyword": "MCP端到端日志检索验证", "level": "ERROR", "limit": 20},
                )
                assert not err and queried["matched_lines"] >= 1

                err, ret_cfg = await call_tool("formula_get_runtime_log_retention")
                assert not err and ret_cfg["retention_days"] == 90

                err, ret_set = await call_tool("formula_set_runtime_log_retention", {"retention_days": 30})
                assert not err and ret_set["retention_days"] == 30 and ret_set["removed_files"] >= 1
                assert not old_file.exists()

    asyncio.run(_run())


def test_mcp_read_only_mode_and_custom_prefix(tmp_path: Path):
    """验证只读模式拦截所有写/控机工具，以及自定义模块前缀生效。"""
    app = _make_mcp_app(tmp_path, mcp_read_only=True, mcp_tool_prefix="scada_f_")

    async def _run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                tools_resp = await _mcp_rpc(client, "/api/mcp", "tools/list")
                names = {t["name"] for t in tools_resp["result"]["tools"]}
                assert all(n.startswith("scada_f_") for n in names)

                # 只读求值允许执行
                rpc_ok = await _mcp_rpc(
                    client,
                    "/api/mcp",
                    "tools/call",
                    {
                        "name": "scada_f_evaluate_python_formula",
                        "arguments": {"code": "s = a + b", "inputs": {"a": 3.0, "b": 4.0}, "tracked_vars": ["s"]},
                    },
                )
                err, val = _parse_tool_result(rpc_ok)
                assert not err and val["s"] == [7.0]

                # 写操作与控机操作均被只读保护拦截
                rpc_deny = await _mcp_rpc(
                    client,
                    "/api/mcp",
                    "tools/call",
                    {
                        "name": "scada_f_create_formula",
                        "arguments": {"code": "DENY1", "name": "应被拦截", "formula_string": "y = [1.0]"},
                    },
                )
                err_d, msg_d = _parse_tool_result(rpc_deny)
                assert err_d is True and "只读保护模式" in str(msg_d)

                rpc_ctrl = await _mcp_rpc(
                    client,
                    "/api/mcp",
                    "tools/call",
                    {"name": "scada_f_control_scheduler", "arguments": {"action": "stop"}},
                )
                err_c, msg_c = _parse_tool_result(rpc_ctrl)
                assert err_c is True and "只读保护模式" in str(msg_c)

    asyncio.run(_run())


def test_mcp_async_nonblocking_and_large_db_fast_path(tmp_path: Path, monkeypatch):
    """验证 MCP 全部工具已异步卸载、支持并发无阻塞调用，且大库默认跳过全表 COUNT(*)。"""
    from formula import sqlite_io

    app = _make_mcp_app(tmp_path)

    # 1. 确认所有已注册 MCP 工具均为协程包装（不在主事件循环中同步阻塞）
    mcp_obj = app.state.mcp
    registered_tools = mcp_obj._tool_manager.list_tools()
    assert len(registered_tools) >= 36
    assert all(t.is_async for t in registered_tools)

    # 2. 模拟大库阈值（设为 1 字节），验证 list_tables 快速跳过全表 COUNT(*) 且 exact_counts=True 仍可精确计数
    monkeypatch.setattr(sqlite_io, "_LARGE_DB_FAST_THRESHOLD_BYTES", 1)
    sqlite_io._TABLE_LIST_CACHE.clear()

    async def _run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 并发发起 8 路 MCP 工具调用，验证事件循环非阻塞与缓存共享安全
                tasks = [
                    _mcp_rpc(
                        client,
                        "/mcp",
                        "tools/call",
                        {"name": "formula_list_databases", "arguments": {"as_tree": True}},
                        req_id=100 + i,
                    )
                    for i in range(4)
                ] + [
                    _mcp_rpc(
                        client,
                        "/mcp",
                        "tools/call",
                        {
                            "name": "formula_list_tables",
                            "arguments": {"db_path": "sub/nested/demo.db", "exact_counts": False},
                        },
                        req_id=200 + i,
                    )
                    for i in range(2)
                ] + [
                    _mcp_rpc(
                        client,
                        "/mcp",
                        "tools/call",
                        {"name": "formula_get_performance_stats", "arguments": {}},
                        req_id=300 + i,
                    )
                    for i in range(2)
                ]
                results = await asyncio.gather(*tasks)
                for res in results:
                    err, data = _parse_tool_result(res)
                    assert not err, data

                # 验证快速模式在大库无 sqlite_stat1 时返回 -1（跳过全表 COUNT）
                fast_err, fast_tbl = _parse_tool_result(results[4])
                assert not fast_err
                assert fast_tbl["items"][0]["row_count"] == -1

                # 验证 exact_counts=True 时仍能精确返回行数 1
                exact_rpc = await _mcp_rpc(
                    client,
                    "/mcp",
                    "tools/call",
                    {
                        "name": "formula_list_tables",
                        "arguments": {"db_path": "sub/nested/demo.db", "exact_counts": True},
                    },
                    req_id=401,
                )
                exact_err, exact_tbl = _parse_tool_result(exact_rpc)
                assert not exact_err
                assert exact_tbl["items"][0]["row_count"] == 1

    asyncio.run(_run())
