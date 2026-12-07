"""Formula Studio MCP 服务封装（基于官方 mcp.server.fastmcp）。

协议与规范特性：
1. 传输协议：默认统一采用 MCP Streamable HTTP（支持 POST /mcp 与 POST /api/mcp），
   同时兼容独立 CLI 启动（streamable-http / stdio / sse）。
2. 标准能力：完整支持 initialize、tools/list、tools/call、resources/list、resources/read、
   prompts/list、prompts/get。
3. 命名与安全：
   - 全部工具名自动携带模块前缀（默认 ``formula_``，可按适配层需求自定义）；
   - 每个工具均附带标准 MCP ``ToolAnnotations``（readOnlyHint / destructiveHint /
     idempotentHint / openWorldHint）、结构化 ``meta.risk_level`` 与中文风险标签
     （``[只读]`` / ``[写操作]`` / ``[高危写操作]`` / ``[高危控机]``）；
   - 高危删除/清空操作强制要求显式 ``confirm=True``；支持 ``--read-only`` 只读模式；
   - 所有通过 MCP 产生的写/控机操作均统一写入 ``sys_audit_log`` 操作审计表。
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import functools
import importlib.util
import inspect
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from . import config as cfg
from .engine import FormulaEngine
from .message_bus import MessageBusManager
from .parser import VALID_ROLES, evaluate_expression
from .runtime_log import DailyRuntimeLogger, configure_runtime_logger, get_runtime_logger
from .scheduler import FormulaScheduler

DEFAULT_TOOL_PREFIX = "formula_"

# MCP 工具/资源专用异步卸载线程池，防止同步 SQLite/磁盘操作阻塞 FastMCP 主事件循环
_MCP_EXECUTOR = ThreadPoolExecutor(max_workers=32, thread_name_prefix="formula-mcp")


def _offload_sync(fn: Callable[..., Any]) -> Callable[..., Any]:
    """将同步工具或资源函数包装为协程并卸载至线程池执行，完整保留签名与类型标注。"""
    if inspect.iscoroutinefunction(fn):
        return fn

    @functools.wraps(fn)
    async def _async_wrapper(*args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_MCP_EXECUTOR, functools.partial(fn, *args, **kwargs))

    _async_wrapper.__signature__ = inspect.signature(fn)
    return _async_wrapper

MCP_INSTRUCTIONS = (
    "Formula Studio 是面向多级目录 SQLite 实时库（SCADA / EMS / PAS）的公式定义、"
    "Python 向量计算与实时监视平台。本服务全部工具统一以 formula_ 为模块前缀，并已标注风险等级：\n"
    "- [只读]：安全查询、静态校核、只读试算与 What-If 模拟；\n"
    "- [写操作]：新建/修改公式、启停、模板与参数配置变更；\n"
    "- [高危写操作]：写回业务实时库、回滚历史版本、批量导入覆盖、删除公式或分类（删除/清空需显式 confirm=True）；\n"
    "- [高危控机]：启停后台周期调度器、测点变位监听或 MQTT/Redis/Kafka 外部消息总线。\n"
    "调用准则：\n"
    "1. 所有绑定变量在 Python 公式代码中统一以 list[float] 传入（单行取值用 var[0]，整表绑定为等长列表）；"
    "变量角色支持 read（只读）、write（只写）、readwrite（可读写）。\n"
    "2. 创建或修改公式前，推荐先用 formula_list_databases / formula_list_tables / formula_describe_table / "
    "formula_query_table_rows 核实真实表结构与主键，或用 formula_list_templates 复用内置模板。\n"
    "3. 写回业务库前务必先调用 formula_validate_formula 校核与 formula_preview_formula 只读试算。"
)


def _make_annotations(risk_level: str, title: str) -> ToolAnnotations:
    """按风险级别生成符合 MCP 规范的 ToolAnnotations。"""
    if risk_level == "read":
        return ToolAnnotations(
            title=title,
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    if risk_level == "write":
        return ToolAnnotations(
            title=title,
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        )
    if risk_level == "high_write":
        return ToolAnnotations(
            title=title,
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        )
    # high_control: 启停调度线程、变位监听、外部消息总线等控机/外部通道操作
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )


def resolve_mcp_host_port(
    host: str | None = None,
    port: int | None = None,
) -> tuple[str, int]:
    """解析 MCP 服务监听地址与端口：显式参数 > 环境变量 > config.py；显式 port=0 原样保留。"""
    if host is not None and str(host).strip():
        resolved_host = cfg.get_host(host)
    else:
        env_mcp_host = os.environ.get("FORMULA_MCP_HOST", "").strip()
        resolved_host = cfg.normalize_host(env_mcp_host) if env_mcp_host else cfg.get_host()

    if port == 0 and not isinstance(port, bool):
        resolved_port = 0
    else:
        resolved_port = cfg.get_port("mcp", override=port)
    return resolved_host, resolved_port


def create_mcp_server(
    *,
    engine: FormulaEngine | None = None,
    scheduler: FormulaScheduler | None = None,
    bus: MessageBusManager | None = None,
    formula_db: str | Path | None = None,
    workspace_root: str | Path | None = None,
    workspace: str | Path | None = None,
    runtime: str | None = None,
    scene: str | None = None,
    read_only: bool = False,
    tool_prefix: str = DEFAULT_TOOL_PREFIX,
    host: str | None = None,
    port: int | None = None,
    streamable_http_path: str = "/mcp",
    stateless_http: bool = True,
    json_response: bool = True,
    disable_dns_rebinding_protection: bool = True,
) -> FastMCP:
    """构造并注册全部 Formula Studio MCP Tools / Resources / Prompts。"""
    eng = engine or FormulaEngine(
        formula_db=formula_db,
        workspace_root=workspace_root,
        workspace=workspace,
        runtime=runtime,
        scene=scene,
    )
    bus_mgr = bus or MessageBusManager(eng)
    sched = scheduler
    prefix = str(tool_prefix or "")
    resolved_host, resolved_port = resolve_mcp_host_port(host=host, port=port)

    sec_settings = (
        TransportSecuritySettings(enable_dns_rebinding_protection=False)
        if disable_dns_rebinding_protection
        else None
    )

    mcp = FastMCP(
        name="Formula Studio",
        instructions=MCP_INSTRUCTIONS,
        host=resolved_host,
        port=resolved_port,
        streamable_http_path=streamable_http_path,
        stateless_http=stateless_http,
        json_response=json_response,
        transport_security=sec_settings,
    )

    def _tool(
        base_name: str,
        *,
        title: str,
        category: str,
        risk_level: str,
        requires_confirm: bool = False,
    ):
        """统一工具注册装饰器：附加模块前缀、标准 ToolAnnotations、风险元数据与线程池异步卸载。"""
        full_name = f"{prefix}{base_name}"
        reg = mcp.tool(
            name=full_name,
            title=title,
            annotations=_make_annotations(risk_level, title),
            meta={
                "module": "formula",
                "category": category,
                "risk_level": risk_level,
                "requires_confirm": requires_confirm,
            },
        )

        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            reg(_offload_sync(fn))
            return fn

        return _decorator

    def _resource(uri: str):
        """统一资源注册装饰器：将同步资源读取卸载至线程池，避免阻塞主事件循环。"""
        reg = mcp.resource(uri)

        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            reg(_offload_sync(fn))
            return fn

        return _decorator

    def _require_write(action_name: str) -> None:
        if read_only:
            raise PermissionError(
                f"当前 MCP 服务运行在只读保护模式（--read-only），禁止执行写/控机操作: {action_name}"
            )

    def _audit(
        action: str,
        *,
        target_type: str = "",
        target_id: str | int = "",
        target_name: str = "",
        detail: dict[str, Any] | None = None,
        status: str = "ok",
    ) -> None:
        try:
            eng.store.record_audit(
                actor="mcp_ai",
                role="viewer" if read_only else "engineer",
                action=f"mcp.{action}",
                target_type=target_type,
                target_id=target_id,
                target_name=target_name,
                detail=detail,
                status=status,
                client_ip="mcp",
            )
        except Exception:
            pass

    def _resolve_formula(
        formula_id: int | None = None, code: str | None = None
    ) -> dict[str, Any]:
        item = None
        if formula_id is not None:
            item = eng.get_formula(int(formula_id))
        elif code:
            item = eng.get_formula_by_code(code.strip())
        else:
            raise ValueError("请提供 formula_id 或 code 其中之一")
        if item is None:
            raise KeyError(f"公式不存在: formula_id={formula_id}, code={code}")
        return item

    # ==================== 1. 多级 SQLite 数据库探索（只读） ====================

    @_tool("list_databases", title="扫描 SQLite 数据库", category="workspace", risk_level="read")
    def list_databases(
        include_hidden: bool = False,
        as_tree: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """[只读] 扫描工作根目录下的所有多级 SQLite 数据库（*.db / *.sqlite / *.sqlite3，内置短缓存提速）。

        参数：
        - include_hidden: 是否包含隐藏目录或系统库
        - as_tree: 为 True 时同时返回按目录组织的树形结构（复用单次扫描，零重复扫盘）
        - force_refresh: 为 True 时跳过短缓存强制重扫磁盘
        """
        items = eng.scan_databases(include_hidden=include_hidden, force_refresh=force_refresh)
        res: dict[str, Any] = {
            "workspace_root": str(eng.workspace_root),
            "total": len(items),
            "items": items,
        }
        if as_tree:
            res["tree"] = eng.build_database_tree(include_hidden=include_hidden, dbs=items)
        return res

    @_tool("list_tables", title="列出数据库业务表", category="workspace", risk_level="read")
    def list_tables(
        db_path: str,
        include_internal: bool = False,
        exact_counts: bool = False,
    ) -> dict[str, Any]:
        """[只读] 列出指定 SQLite 数据库中的所有表（自动附带 RTDB 中文表名；大库默认秒级返回）。

        参数：
        - db_path: 相对工作根目录的数据库路径（例如 realtime/scada/analog.db）
        - include_internal: 是否包含 sqlite_* / rtdb_schema_* 等内部表
        - exact_counts: 对超过 16MB 的大库是否强制执行全表 COUNT(*)（默认 False，优先用统计表避免卡顿）
        """
        items = eng.list_db_tables(
            db_path, include_internal=include_internal, exact_counts=exact_counts
        )
        return {"db_path": db_path, "total": len(items), "items": items}

    @_tool("describe_table", title="查看表结构与中文列说明", category="workspace", risk_level="read")
    def describe_table(db_path: str, table_name: str) -> dict[str, Any]:
        """[只读] 查看指定 SQLite 表的列结构、主键列、数值列标记及中文列说明。"""
        return eng.describe_db_table(db_path, table_name)

    @_tool("query_table_rows", title="分页查询表内真实记录", category="workspace", risk_level="read")
    def query_table_rows(
        db_path: str,
        table_name: str,
        search: str = "",
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """[只读] 分页查看指定 SQLite 表中的真实记录及主键值，方便确认变量绑定行定位。"""
        safe_size = min(max(1, int(page_size)), 200)
        safe_page = max(1, int(page))
        return eng.query_db_rows(
            db_path, table_name, search=search, page=safe_page, page_size=safe_size
        )

    # ==================== 2. 公式分类与公式定义 CRUD ====================

    @_tool("list_formula_types", title="列出公式分类", category="definition", risk_level="read")
    def list_formula_types() -> dict[str, Any]:
        """[只读] 列出全部公式分类（含排序、备注与分类下公式数量）。"""
        items = eng.list_types()
        return {"total": len(items), "items": items}

    @_tool(
        "manage_formula_type",
        title="管理公式分类（增改删清）",
        category="definition",
        risk_level="high_write",
        requires_confirm=True,
    )
    def manage_formula_type(
        action: str,
        name: str | None = None,
        type_id: int | None = None,
        sort_order: int | None = None,
        remark: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """[高危写操作] 管理公式分类：create（新建）、update（修改）、delete（删除）、clear（清空分类下全部公式）。

        执行 delete / clear 时必须显式传入 confirm=True。
        """
        act = action.strip().lower()
        _require_write(f"type.{act}")
        if act == "create":
            if not name:
                raise ValueError("新建分类时必须提供 name")
            created = eng.create_type(name, sort_order=sort_order, remark=remark or "")
            _audit("type.create", target_type="formula_type", target_id=created["type_id"], target_name=created["name"])
            return created
        if act == "update":
            if type_id is None:
                raise ValueError("修改分类时必须提供 type_id")
            updated = eng.update_type(type_id, name=name, sort_order=sort_order, remark=remark)
            _audit("type.update", target_type="formula_type", target_id=type_id, target_name=updated["name"])
            return updated
        if act == "delete":
            if type_id is None:
                raise ValueError("删除分类时必须提供 type_id")
            if not confirm:
                raise ValueError("删除分类属于高危操作，请显式传入 confirm=True")
            eng.delete_type(type_id)
            _audit("type.delete", target_type="formula_type", target_id=type_id)
            return {"deleted": True, "type_id": type_id}
        if act == "clear":
            if type_id is None:
                raise ValueError("清空分类时必须提供 type_id")
            if not confirm:
                raise ValueError("清空分类下全部公式属于高危操作，请显式传入 confirm=True")
            removed = eng.clear_type_formulas(type_id)
            _audit("type.clear", target_type="formula_type", target_id=type_id, detail={"cleared": removed})
            return {"cleared": removed, "type_id": type_id}
        raise ValueError(f"不支持的 action: {action}（可选 create/update/delete/clear）")

    @_tool("list_formulas", title="查询公式列表", category="definition", risk_level="read")
    def list_formulas(
        formula_type: int | None = None,
        target_app: str | None = None,
        enabled: bool | None = None,
        search: str = "",
    ) -> dict[str, Any]:
        """[只读] 查询公式定义列表，支持按分类、目标应用、启停状态或关键词筛选。"""
        items = eng.list_formulas(
            formula_type=formula_type,
            target_app=target_app or None,
            enabled=enabled,
            search=search,
        )
        return {"total": len(items), "items": items}

    @_tool("get_formula", title="获取公式详情", category="definition", risk_level="read")
    def get_formula(
        formula_id: int | None = None, code: str | None = None
    ) -> dict[str, Any]:
        """[只读] 按 formula_id 或英文标识 code 获取单条公式完整定义、变量绑定明细与运行态。"""
        return _resolve_formula(formula_id=formula_id, code=code)

    @_tool("create_formula", title="创建新公式", category="definition", risk_level="write")
    def create_formula(
        code: str,
        name: str,
        formula_string: str,
        operands: list[dict[str, Any]] | None = None,
        target_app: str = "scada",
        formula_type: int = 1,
        update_type: int = 1,
        update_time: int = 5,
        compute_order: int = 100,
        enabled: bool = True,
        sync_qual_time: bool = True,
        description: str = "",
    ) -> dict[str, Any]:
        """[写操作] 创建一条新公式（自动保存 v1 版本快照与操作审计日志）。

        参数说明：
        - update_type: 0=手动, 1=周期, 2=事件触发
        - operands: 变量绑定数组，每项含 var_name, role(read/write/readwrite), db_path, table_name, pk, column_name, default_value
        """
        _require_write("formula.create")
        payload = {
            "code": code,
            "name": name,
            "target_app": target_app,
            "formula_type": formula_type,
            "update_type": update_type,
            "update_time": update_time,
            "compute_order": compute_order,
            "formula_string": formula_string,
            "enabled": enabled,
            "sync_qual_time": sync_qual_time,
            "description": description,
            "operands": operands or [],
            "_author": "mcp_ai",
        }
        created = eng.create_formula(payload)
        _audit(
            "formula.create",
            target_type="formula",
            target_id=created["id"],
            target_name=f"{created['code']} ({created['name']})",
            detail={"target_app": created["target_app"], "enabled": created["enabled"]},
        )
        return created

    @_tool("update_formula", title="更新公式定义", category="definition", risk_level="write")
    def update_formula(
        formula_id: int | None = None,
        code: str | None = None,
        new_code: str | None = None,
        name: str | None = None,
        formula_string: str | None = None,
        operands: list[dict[str, Any]] | None = None,
        target_app: str | None = None,
        formula_type: int | None = None,
        update_type: int | None = None,
        update_time: int | None = None,
        compute_order: int | None = None,
        enabled: bool | None = None,
        sync_qual_time: bool | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """[写操作] 局部或全量更新现有公式（自动留存历史版本快照与审计日志，便于后续 Diff 与回滚）。"""
        _require_write("formula.update")
        existing = _resolve_formula(formula_id=formula_id, code=code)
        fid = int(existing["id"])
        patch: dict[str, Any] = {"_author": "mcp_ai"}
        if new_code is not None:
            patch["code"] = new_code
        if name is not None:
            patch["name"] = name
        if formula_string is not None:
            patch["formula_string"] = formula_string
        if operands is not None:
            patch["operands"] = operands
        if target_app is not None:
            patch["target_app"] = target_app
        if formula_type is not None:
            patch["formula_type"] = formula_type
        if update_type is not None:
            patch["update_type"] = update_type
        if update_time is not None:
            patch["update_time"] = update_time
        if compute_order is not None:
            patch["compute_order"] = compute_order
        if enabled is not None:
            patch["enabled"] = enabled
        if sync_qual_time is not None:
            patch["sync_qual_time"] = sync_qual_time
        if description is not None:
            patch["description"] = description
        updated = eng.update_formula(fid, patch)
        _audit(
            "formula.update",
            target_type="formula",
            target_id=fid,
            target_name=f"{updated['code']} ({updated['name']})",
            detail={"fields": [k for k in patch if not k.startswith("_")]},
        )
        return updated

    @_tool(
        "delete_formula",
        title="删除公式（不可逆）",
        category="definition",
        risk_level="high_write",
        requires_confirm=True,
    )
    def delete_formula(
        formula_id: int | None = None,
        code: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """[高危写操作] 删除指定公式（不可逆操作，必须显式传入 confirm=True 才会执行）。"""
        _require_write("formula.delete")
        if not confirm:
            raise ValueError("删除公式属于高危不可逆操作，请显式传入 confirm=True 确认删除")
        existing = _resolve_formula(formula_id=formula_id, code=code)
        fid = int(existing["id"])
        eng.delete_formula(fid)
        _audit(
            "formula.delete",
            target_type="formula",
            target_id=fid,
            target_name=f"{existing['code']} ({existing['name']})",
        )
        return {"deleted": True, "formula_id": fid, "code": existing["code"]}

    @_tool(
        "batch_set_formulas_enabled",
        title="批量启停公式",
        category="definition",
        risk_level="write",
    )
    def batch_set_formulas_enabled(ids: list[int], enabled: bool) -> dict[str, Any]:
        """[写操作] 批量启用或禁用多条公式。"""
        _require_write("formula.batch_enable")
        changed = eng.store.batch_set_enabled(ids, enabled)
        _audit(
            "formula.batch_enable",
            target_type="formula",
            target_name=f"{len(ids)} 项",
            detail={"ids": ids[:50], "enabled": enabled, "updated": changed},
        )
        return {"updated": changed, "enabled": enabled}

    # ==================== 3. 代码辅助、校核、试算与计算 ====================

    @_tool("extract_code_vars", title="提取代码未绑定变量", category="compute", risk_level="read")
    def extract_code_vars(
        source: str, bound_vars: list[str] | None = None
    ) -> dict[str, Any]:
        """[只读] 从 Python 公式代码中提取尚未绑定的变量名及其推荐角色（read / write / readwrite）。"""
        items = eng.extract_unbound_vars_from_code(source, bound_vars or [])
        return {"total": len(items), "items": items}

    @_tool("rename_code_var", title="安全重命名代码变量", category="compute", risk_level="read")
    def rename_code_var(source: str, old_name: str, new_name: str) -> dict[str, Any]:
        """[只读] 基于 Python tokenize 安全替换代码中的变量标识符（不误改字符串与注释，仅返回新代码文本）。"""
        return eng.rename_var_in_code(source, old_name, new_name)

    @_tool("validate_formula", title="静态校核公式", category="compute", risk_level="read")
    def validate_formula(
        formula_id: int | None = None,
        code: str | None = None,
        formula: dict[str, Any] | None = None,
        check_databases: bool = True,
    ) -> dict[str, Any]:
        """[只读] 静态校核公式语法、变量名合法性及绑定的 SQLite 库/表/字段/主键是否存在。

        支持传入已保存的 formula_id / code，或直接传入未保存的 formula 草稿字典。
        """
        if formula is not None:
            target: Any = formula
        else:
            target = _resolve_formula(formula_id=formula_id, code=code)["id"]
        return eng.validate_formula(target, check_databases=check_databases).to_dict()

    @_tool("preview_formula", title="只读试算与 What-If 模拟", category="compute", risk_level="read")
    def preview_formula(
        formula_id: int | None = None,
        code: str | None = None,
        formula: dict[str, Any] | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """[只读] 只读试算或 What-If 模拟计算公式（绝不写回目标数据库）。

        参数 overrides 可传入假设的输入值，例如 {"p_mw": 180.5, "q_mvar": [62.0]}。
        """
        if formula is not None:
            target: Any = formula
        else:
            target = _resolve_formula(formula_id=formula_id, code=code)["id"]
        return eng.preview_formula(target, overrides=overrides).to_dict()

    @_tool(
        "calc_formula",
        title="驱动单条公式计算并写回实时库",
        category="compute",
        risk_level="high_write",
    )
    def calc_formula(
        formula_id: int | None = None,
        code: str | None = None,
        write_back: bool = True,
    ) -> dict[str, Any]:
        """[高危写操作] 执行单条公式计算；当 write_back=True 时将有变化的结果直接写回目标业务 SQLite 库。"""
        if write_back:
            _require_write("formula.calc_write")
        item = _resolve_formula(formula_id=formula_id, code=code)
        res = eng.calc_formula(int(item["id"]), write_back=write_back).to_dict()
        if write_back:
            _audit(
                "formula.calc",
                target_type="formula",
                target_id=item["id"],
                target_name=f"{item['code']} ({item['name']})",
                detail={"ok": res["ok"], "written": res["written"], "duration_ms": res["duration_ms"]},
                status="ok" if res["ok"] else "failed",
            )
        return res

    @_tool(
        "calc_all_formulas",
        title="全量按优先级计算并写回实时库",
        category="compute",
        risk_level="high_write",
    )
    def calc_all_formulas(
        formula_type: int | None = None,
        target_app: str | None = None,
        only_enabled: bool = True,
        write_back: bool = True,
    ) -> dict[str, Any]:
        """[高危写操作] 按 compute_order 优先级批量计算公式并写回业务库（write_back=False 时为只读演练）。"""
        if write_back:
            _require_write("calc.all_write")
        batch = eng.calc_all(
            formula_type=formula_type,
            target_app=target_app or None,
            only_enabled=only_enabled,
            write_back=write_back,
        ).to_dict()
        if write_back:
            _audit(
                "calc.all",
                target_type="batch",
                target_name=target_app or "all",
                detail={
                    "total": batch["total"],
                    "succeeded": batch["succeeded"],
                    "failed": batch["failed"],
                    "duration_ms": batch["duration_ms"],
                },
                status="ok" if batch["failed"] == 0 else "failed",
            )
        return batch

    @_tool("evaluate_python_formula", title="无库纯 Python 公式求值", category="compute", risk_level="read")
    def evaluate_python_formula(
        code: str,
        inputs: dict[str, Any] | None = None,
        tracked_vars: list[str] | None = None,
    ) -> dict[str, Any]:
        """[只读] 无库快速求值：使用 Formula Studio 内置数学函数和向量规则直接执行一段 Python 表达式或脚本。"""
        return evaluate_expression(code, inputs or {}, tracked_vars=tracked_vars)

    # ==================== 4. 版本历史、代码对比与一键回滚 ====================

    @_tool("list_formula_versions", title="查询公式历史版本", category="version", risk_level="read")
    def list_formula_versions(
        formula_id: int | None = None,
        code: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """[只读] 查询指定公式的历史版本快照列表（按版本倒序）。"""
        item = _resolve_formula(formula_id=formula_id, code=code)
        versions = eng.list_formula_versions(int(item["id"]), limit=min(max(1, limit), 200))
        return {"formula_id": item["id"], "code": item["code"], "total": len(versions), "items": versions}

    @_tool("diff_formula_versions", title="逐行对比公式版本差异", category="version", risk_level="read")
    def diff_formula_versions(
        from_version_id: int,
        formula_id: int | None = None,
        code: str | None = None,
        to_version_id: int | None = None,
    ) -> dict[str, Any]:
        """[只读] 逐行对比两个历史版本（或某历史版本与当前生效版本）的代码、元属性与变量绑定差异。"""
        item = _resolve_formula(formula_id=formula_id, code=code)
        return eng.diff_formula_versions(
            int(item["id"]),
            from_version_id=from_version_id,
            to_version_id=to_version_id,
        )

    @_tool(
        "rollback_formula_version",
        title="回滚公式到指定历史版本",
        category="version",
        risk_level="high_write",
    )
    def rollback_formula_version(
        version_id: int,
        formula_id: int | None = None,
        code: str | None = None,
    ) -> dict[str, Any]:
        """[高危写操作] 将公式一键回滚到指定历史版本（同时自动保存一条回滚快照并写入操作审计日志）。"""
        _require_write("formula.rollback")
        item = _resolve_formula(formula_id=formula_id, code=code)
        fid = int(item["id"])
        restored = eng.rollback_formula_version(fid, version_id, author="mcp_ai")
        _audit(
            "formula.rollback",
            target_type="formula",
            target_id=fid,
            target_name=f"{restored['code']} ({restored['name']})",
            detail={"target_version_id": version_id},
        )
        return restored

    # ==================== 5. 实时监视、依赖诊断与性能排行 ====================

    @_tool("get_dashboard_snapshot", title="获取大屏实时态势", category="monitor", risk_level="read")
    def get_dashboard_snapshot() -> dict[str, Any]:
        """[只读] 获取大屏总览实时态势快照（在运数、健康率、写回统计、数据源/目标应用流向及调度器状态）。"""
        snap = eng.get_dashboard_snapshot()
        snap["scheduler"] = sched.status() if sched is not None else {"running": False, "attached": False}
        return snap

    @_tool("get_monitor_snapshot", title="获取实时监视快照", category="monitor", risk_level="read")
    def get_monitor_snapshot(
        formula_type: int | None = None,
        target_app: str | None = None,
        status: str = "all",
        search: str = "",
    ) -> dict[str, Any]:
        """[只读] 获取公式实时监视表快照（支持按 status=all|ok|written|error|idle|disabled 筛选）。"""
        snap = eng.get_monitor_snapshot(
            formula_type=formula_type,
            target_app=target_app or None,
            status_filter=status,
            search=search,
        )
        snap["scheduler"] = sched.status() if sched is not None else {"running": False, "attached": False}
        return snap

    @_tool("get_formula_history", title="查询公式执行历史", category="monitor", risk_level="read")
    def get_formula_history(
        formula_id: int | None = None,
        code: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """[只读] 获取指定公式最近的计算历史流水、耗时与报错信息。"""
        item = _resolve_formula(formula_id=formula_id, code=code)
        rows = eng.store.get_formula_history(int(item["id"]), limit=min(max(1, limit), 500))
        return {"formula_id": item["id"], "code": item["code"], "total": len(rows), "items": rows}

    @_tool("analyze_dependencies", title="分析公式依赖与冲突诊断", category="monitor", risk_level="read")
    def analyze_dependencies(only_enabled: bool = False) -> dict[str, Any]:
        """[只读] 分析全站公式读写血缘拓扑，自动检出写冲突、优先级倒挂与循环依赖。"""
        return eng.analyze_dependencies(only_enabled=only_enabled)

    @_tool("get_performance_stats", title="获取慢计算性能排行", category="monitor", risk_level="read")
    def get_performance_stats(
        threshold_ms: float | None = None,
        sort_by: str = "p95_ms",
        limit: int = 50,
    ) -> dict[str, Any]:
        """[只读] 获取公式计算性能统计与慢计算排行榜（均值 / P50 / P95 / 最大耗时 / 慢次数与慢占比）。"""
        return eng.get_performance_stats(
            threshold_ms=threshold_ms,
            limit=min(max(1, limit), 500),
            sort_by=sort_by,
        )

    @_tool("set_slow_threshold", title="设置慢计算告警阈值", category="monitor", risk_level="write")
    def set_slow_threshold(slow_threshold_ms: float) -> dict[str, Any]:
        """[写操作] 设置并持久化慢计算告警阈值（单位 ms，范围 0.5 ~ 60000）。"""
        _require_write("perf.threshold")
        val = float(slow_threshold_ms)
        if val < 0.5 or val > 60000.0:
            raise ValueError("slow_threshold_ms 必须在 0.5 ~ 60000.0 ms 之间")
        saved = eng.set_slow_threshold_ms(val)
        _audit(
            "perf.threshold",
            target_type="setting",
            target_name="slow_threshold_ms",
            detail={"slow_threshold_ms": saved},
        )
        return {"slow_threshold_ms": saved}

    # ==================== 6. 调度控机、事件触发驱动与消息总线直连 ====================

    @_tool(
        "control_scheduler",
        title="控制后台周期调度与变位监听",
        category="control",
        risk_level="high_control",
    )
    def control_scheduler(action: str) -> dict[str, Any]:
        """[高危控机] 控制后台周期调度器与 SQLite 测点变位监听器：
        - action="status": 查询当前调度器与变位监听状态（只读）
        - action="start": 启动后台周期调度线程
        - action="stop": 停止后台周期调度线程
        - action="watch_start": 开启 SQLite 文件/测点变位自动监听
        - action="watch_stop": 关闭 SQLite 文件/测点变位自动监听
        """
        act = action.strip().lower()
        if sched is None:
            return {"attached": False, "running": False, "message": "当前独立 MCP 进程未挂载后台调度器"}
        if act == "status":
            return sched.status()
        _require_write(f"scheduler.{act}")
        if act == "start":
            sched.start()
            _audit("scheduler.start", target_type="scheduler")
            return sched.status()
        if act == "stop":
            sched.stop()
            _audit("scheduler.stop", target_type="scheduler")
            return sched.status()
        if act == "watch_start":
            res = sched.set_event_watch(True)
            _audit("event_watch.start", target_type="event_watch")
            return res
        if act == "watch_stop":
            res = sched.set_event_watch(False)
            _audit("event_watch.stop", target_type="event_watch")
            return res
        raise ValueError(f"不支持的 action: {action}（可选 status/start/stop/watch_start/watch_stop）")

    @_tool(
        "trigger_by_events",
        title="按测点变位触发级联计算",
        category="events",
        risk_level="high_write",
    )
    def trigger_by_events(
        points: list[dict[str, Any]] | None = None,
        formula_codes: list[str] | None = None,
        cascade: bool = True,
        write_back: bool = True,
        only_enabled: bool = True,
        only_trigger_type: bool = False,
    ) -> dict[str, Any]:
        """[高危写操作] 按测点变位列表或公式编码立即触发关联公式及下游级联公式计算（write_back=False 时为只读演练）。"""
        if write_back:
            _require_write("events.trigger_write")
        evt = eng.trigger_by_events(
            points=points or [],
            formula_codes=formula_codes or [],
            source="mcp_event",
            cascade=cascade,
            write_back=write_back,
            only_enabled=only_enabled,
            only_trigger_type=only_trigger_type,
        )
        _audit(
            "events.trigger",
            target_type="event",
            detail={"matched": evt["matched_codes"], "total": evt["total"], "write_back": write_back},
        )
        return evt

    @_tool("get_event_and_bus_status", title="查看事件流水与总线状态", category="events", risk_level="read")
    def get_event_and_bus_status(limit: int = 30) -> dict[str, Any]:
        """[只读] 查询最近事件触发流水、正在监听的触发测点及 MQTT/Redis/Kafka 消息总线状态与驱动探测结果。"""
        return {
            "recent_events": eng.get_recent_events(limit=min(max(1, limit), 120)),
            "watched_bindings": eng.list_watched_trigger_bindings(),
            "event_watch": sched.status().get("event_watch", {}) if sched is not None else {},
            "message_bus": bus_mgr.status(),
        }

    @_tool(
        "control_message_bus",
        title="控制 MQTT/Redis/Kafka 消息总线",
        category="control",
        risk_level="high_control",
    )
    def control_message_bus(
        action: str,
        protocol: str | None = None,
        config_patch: dict[str, Any] | None = None,
        simulate_payload: dict[str, Any] | str | None = None,
        write_back: bool | None = None,
    ) -> dict[str, Any]:
        """[高危控机] 管理 MQTT / Redis PubSub / Kafka 消息总线直连：
        - action="status": 查询配置、驱动安装情况与消费统计（只读）
        - action="config": 保存总线配置（传 config_patch）
        - action="start": 启动直连消费线程（可选 protocol=mqtt|redis|kafka）
        - action="stop": 停止直连消费线程
        - action="simulate": 离线注入一条 JSON 模拟消息触发关联公式（传 simulate_payload）
        """
        act = action.strip().lower()
        if act == "status":
            return bus_mgr.status()
        if act == "config":
            _require_write("bus.config")
            res = bus_mgr.update_config(config_patch or {})
            _audit("bus.config", target_type="message_bus", target_name=res["config"]["protocol"])
            return res
        if act == "start":
            _require_write("bus.start")
            res = bus_mgr.start(protocol=protocol)
            _audit("bus.start", target_type="message_bus", target_name=res["active_protocol"] or "")
            return res
        if act == "stop":
            _require_write("bus.stop")
            res = bus_mgr.stop()
            _audit("bus.stop", target_type="message_bus")
            return res
        if act == "simulate":
            if simulate_payload is None:
                raise ValueError("模拟消息注入必须提供 simulate_payload")
            cfg = bus_mgr.get_config()
            eff_wb = cfg["write_back"] if write_back is None else bool(write_back)
            if eff_wb:
                _require_write("bus.simulate_write")
            evt = bus_mgr.handle_incoming_message(
                simulate_payload,
                protocol=protocol or cfg["protocol"],
                write_back_override=eff_wb,
            )
            _audit(
                "bus.simulate",
                target_type="message_bus",
                target_name=protocol or cfg["protocol"],
                detail={"matched": evt["matched_codes"], "total": evt["total"], "write_back": eff_wb},
            )
            return {**evt, "bus": bus_mgr.status()}
        raise ValueError(f"不支持的 action: {action}（可选 status/config/start/stop/simulate）")

    # ==================== 7. 公式模板库、配置备份与操作审计 ====================

    @_tool("list_templates", title="浏览公式模板库", category="template", risk_level="read")
    def list_templates(category: str = "", search: str = "") -> dict[str, Any]:
        """[只读] 浏览内置 8 套电力/工业高频公式模板及站内自定义模板。"""
        items = eng.store.list_templates(category=category, search=search)
        categories = list(dict.fromkeys(it["category"] for it in items))
        return {"total": len(items), "categories": categories, "items": items}

    @_tool(
        "apply_or_manage_template",
        title="套用或管理公式模板",
        category="template",
        risk_level="write",
    )
    def apply_or_manage_template(
        action: str,
        template_id: int | None = None,
        name: str | None = None,
        category: str = "自定义模板",
        target_app: str = "scada",
        formula_string: str | None = None,
        operands: list[dict[str, Any]] | None = None,
        description: str = "",
        overrides: dict[str, Any] | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """[写操作] 公式模板管理与一键套用：
        - action="apply": 根据 template_id 一键新建公式（默认禁用，可通过 overrides 指定 code/name/enabled 等）
        - action="create": 保存自定义模板（自动剥离业务库路径）
        - action="delete": 删除自定义模板（高危，内置模板受保护不可删，需 confirm=True）
        """
        act = action.strip().lower()
        _require_write(f"template.{act}")
        if act == "apply":
            if template_id is None:
                raise ValueError("套用模板时必须提供 template_id")
            created = eng.store.apply_template_to_new_formula(
                template_id, overrides=overrides, author="mcp_ai"
            )
            _audit(
                "template.apply",
                target_type="formula",
                target_id=created["id"],
                target_name=f"{created['code']} ({created['name']})",
                detail={"template_id": template_id},
            )
            return created
        if act == "create":
            if not name or not formula_string:
                raise ValueError("创建自定义模板时必须提供 name 与 formula_string")
            tpl = eng.store.create_template(
                {
                    "name": name,
                    "category": category,
                    "target_app": target_app,
                    "formula_string": formula_string,
                    "operands": operands or [],
                    "description": description,
                },
                author="mcp_ai",
            )
            _audit("template.create", target_type="template", target_id=tpl["template_id"], target_name=tpl["name"])
            return tpl
        if act == "delete":
            if template_id is None:
                raise ValueError("删除模板时必须提供 template_id")
            if not confirm:
                raise ValueError("删除模板属于高危操作，请显式传入 confirm=True")
            eng.store.delete_template(template_id)
            _audit("template.delete", target_type="template", target_id=template_id)
            return {"deleted": True, "template_id": template_id}
        raise ValueError(f"不支持的 action: {action}（可选 apply/create/delete）")

    @_tool(
        "export_or_import_bundle",
        title="导出或导入公式配置包",
        category="backup",
        risk_level="high_write",
    )
    def export_or_import_bundle(
        action: str,
        bundle: dict[str, Any] | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """[高危写操作] 导出全部公式与分类 JSON 备份包（action="export" 只读）或批量导入还原（action="import"）。"""
        act = action.strip().lower()
        if act == "export":
            return eng.store.export_bundle()
        if act == "import":
            _require_write("bundle.import")
            if not isinstance(bundle, dict):
                raise ValueError("导入时必须提供 bundle 字典")
            res = eng.store.import_bundle(bundle, overwrite=overwrite)
            _audit("bundle.import", target_type="bundle", detail={**res, "overwrite": overwrite})
            return res
        raise ValueError(f"不支持的 action: {action}（可选 export/import）")

    @_tool("query_audit_logs", title="查询操作审计日志", category="audit", risk_level="read")
    def query_audit_logs(
        start_time: str = "",
        end_time: str = "",
        action: str = "",
        actor: str = "",
        search: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        """[只读] 查询系统完整操作审计日志（包含用户 Web 操作与 AI 通过 MCP 执行的全部变更记录）。"""
        return eng.store.query_audit_logs(
            start_time=start_time,
            end_time=end_time,
            action=action,
            actor=actor,
            search=search,
            limit=min(max(1, limit), 1000),
        )

    # ==================== 7.1 按天运行日志文件（.log）治理 ====================

    def _get_file_logger() -> DailyRuntimeLogger:
        """获取按天运行日志文件引擎；在独立 MCP 进程中未初始化时自动按 formula.db 同级 logs/ 初始化。"""
        rlog = get_runtime_logger()
        if rlog is not None:
            return rlog
        formula_log_dir = Path(str(eng.store.db_path)).resolve().parent / "logs"
        return configure_runtime_logger(formula_log_dir, module="formula", env_prefix="FORMULA")

    @_tool("list_runtime_log_files", title="列出按天运行日志文件", category="logs", risk_level="read")
    def list_runtime_log_files(
        date: str = "",
        filename: str = "",
    ) -> dict[str, Any]:
        """[只读] 列出按天滚动存储的运行日志文件（.log），支持按日期（YYYY-MM-DD）与文件名关键词过滤。"""
        return _get_file_logger().list_files(date_str=date, name_filter=filename)

    @_tool("query_runtime_log_content", title="查询按天运行日志内容", category="logs", risk_level="read")
    def query_runtime_log_content(
        date: str = "",
        filename: str = "",
        keyword: str = "",
        level: str = "",
        log_type: str = "",
        limit: int = 200,
        order: str = "desc",
    ) -> dict[str, Any]:
        """[只读] 查询按天运行日志文件（.log）内容，支持按日期、文件名、关键字、级别（INFO/WARNING/ERROR/DEBUG）、日志类型与条数上限过滤。"""
        raw_filename = str(filename or "").strip()
        is_exact_file = raw_filename.lower().endswith(".log")
        safe_limit = min(max(1, int(limit or 200)), 5000)
        return _get_file_logger().read_logs(
            file_name=raw_filename if is_exact_file else "",
            date_str=date,
            name_filter="" if is_exact_file else raw_filename,
            level=level,
            log_type=log_type,
            keyword=keyword,
            limit=safe_limit,
            order=order,
        )

    @_tool("get_runtime_log_retention", title="获取运行日志保留策略", category="logs", risk_level="read")
    def get_runtime_log_retention() -> dict[str, Any]:
        """[只读] 获取按天运行日志文件的当前保留天数策略与日志目录路径。"""
        return _get_file_logger().get_config()

    @_tool("set_runtime_log_retention", title="设置运行日志保留天数并清理", category="logs", risk_level="write")
    def set_runtime_log_retention(retention_days: int) -> dict[str, Any]:
        """[写操作] 设置按天运行日志文件的保留天数（1..3650），并立即清理过期日志文件。"""
        _require_write("runtime_log.set_retention")
        rlog = _get_file_logger()
        saved = rlog.set_retention_days(retention_days)
        cleanup = rlog.cleanup_expired(force=True)
        _audit(
            "runtime_log.set_retention",
            target_type="runtime_log",
            target_name="retention_days",
            detail={
                "retention_days": saved["retention_days"],
                "removed_files": cleanup.get("removed_files", 0),
                "freed_bytes": cleanup.get("freed_bytes", 0),
            },
        )
        return {
            **saved,
            "removed_files": cleanup.get("removed_files", 0),
            "freed_bytes": cleanup.get("freed_bytes", 0),
            "cleanup": cleanup,
        }

    # ==================== 8. MCP 只读上下文资源 (Resources) ====================

    @_resource("formula://meta")
    def resource_meta() -> str:
        """当前 Formula Studio 工作区路径、场景、公式库位置、工具前缀、只读模式与消息总线状态。"""
        data = {
            "workspace_root": str(eng.workspace_root),
            "workspace": str(eng.workspace_root),
            "runtime": eng.runtime,
            "scene": eng.scene,
            "formula_db": str(eng.formula_db),
            "tool_prefix": prefix,
            "read_only": read_only,
            "roles": list(VALID_ROLES),
            "target_apps": eng.store.list_target_apps(),
            "slow_threshold_ms": eng.get_slow_threshold_ms(),
            "scheduler": sched.status() if sched is not None else {"running": False, "attached": False},
            "message_bus": bus_mgr.status(),
        }
        return json.dumps(data, ensure_ascii=False, indent=2)

    @_resource("formula://dashboard")
    def resource_dashboard() -> str:
        """大屏总览聚合实时态势快照 JSON。"""
        return json.dumps(get_dashboard_snapshot(), ensure_ascii=False, indent=2)

    @_resource("formula://formulas")
    def resource_formulas() -> str:
        """当前全部公式摘要清单 JSON。"""
        items = [
            {
                "id": f["id"],
                "code": f["code"],
                "name": f["name"],
                "target_app": f["target_app"],
                "formula_type_name": f["formula_type_name"],
                "update_type": f["update_type"],
                "update_time": f["update_time"],
                "compute_order": f["compute_order"],
                "enabled": f["enabled"],
                "status": (f.get("runtime") or {}).get("status", "idle"),
            }
            for f in eng.list_formulas()
        ]
        return json.dumps({"total": len(items), "items": items}, ensure_ascii=False, indent=2)

    @_resource("formula://dependencies")
    def resource_dependencies() -> str:
        """全站公式读写血缘拓扑与写冲突/优先级倒挂/循环依赖诊断报告 JSON。"""
        return json.dumps(eng.analyze_dependencies(only_enabled=False), ensure_ascii=False, indent=2)

    @_resource("formula://templates")
    def resource_templates() -> str:
        """公式模板库目录 JSON（内置 8 套高频模板及自定义模板）。"""
        return json.dumps(list_templates(), ensure_ascii=False, indent=2)

    # ==================== 9. MCP 场景工作流提示词 (Prompts) ====================

    @mcp.prompt(name=f"{prefix}diagnose_system")
    def diagnose_formula_system() -> str:
        """全站公式系统巡检与排错工作流提示词。"""
        return (
            "请作为电力/工业自动化公式运维工程师，按顺序执行以下巡检并给出简明可落地报告：\n"
            f"1. 调用 {prefix}get_dashboard_snapshot 查看在运公式数、健康率与均值耗时；\n"
            f"2. 调用 {prefix}get_monitor_snapshot(status='error') 列出所有报错公式，并对报错公式调用 {prefix}get_formula_history 查看具体异常行；\n"
            f"3. 调用 {prefix}analyze_dependencies(only_enabled=True) 排查写冲突、优先级倒挂与循环依赖；\n"
            f"4. 调用 {prefix}get_performance_stats 找出超过阈值的慢计算公式；\n"
            "5. 汇总问题按严重程度排序，并给出具体修复建议（修改优先级/修复脚本/优化向量绑定）。"
        )

    @mcp.prompt(name=f"{prefix}create_from_requirement")
    def create_formula_from_requirement(requirement: str) -> str:
        """根据自然语言需求安全创建并验证新公式的标准流程提示词。"""
        return (
            f"请按以下安全规范完成公式需求：{requirement}\n"
            f"1. 先调用 {prefix}list_templates 检查是否有可直接复用的内置模板；\n"
            f"2. 调用 {prefix}list_databases -> {prefix}list_tables -> {prefix}describe_table -> {prefix}query_table_rows 核实真实库路径、表名、字段与主键，禁止臆造路径；\n"
            "3. 遵循 Formula Studio 向量规则（所有绑定变量皆为 list[float]，单行用 [0]，整表绑定 pk={'mode':'all'}），编写简洁安全的 Python 代码（带防除零保护）；\n"
            f"4. 先以草稿字典调用 {prefix}validate_formula 校核，再用 {prefix}preview_formula 进行只读试算与极端值 What-If 验证；\n"
            f"5. 验证通过后再调用 {prefix}create_formula 落库，最后向用户汇报公式编码、变量绑定明细与试算结果。"
        )

    @mcp.prompt(name=f"{prefix}review_changes")
    def review_formula_changes(formula_code: str = "") -> str:
        """结合版本 Diff 与操作审计日志复核近期公式变更的提示词。"""
        scope = f"针对公式 {formula_code}" if formula_code else "针对近期全部变更"
        return (
            f"请{scope}执行变更安全复核：\n"
            f"1. 调用 {prefix}query_audit_logs 查看近期增删改、回滚与启停记录；\n"
            f"2. 若指定了公式，调用 {prefix}list_formula_versions 与 {prefix}diff_formula_versions 逐行核查最新改动是否引入除零、越界或优先级倒挂风险；\n"
            f"3. 如发现逻辑缺陷，建议是否使用 {prefix}rollback_formula_version 回退到稳定版本。"
        )

    return mcp


def create_streamable_http_asgi_handler(mcp: FastMCP) -> StreamableHTTPASGIApp:
    """初始化 FastMCP 的 StreamableHTTP 会话管理器并返回可直接挂载到 FastAPI Route 的 ASGI 处理器。"""
    # 调用 streamable_http_app() 以触发内部 _session_manager 惰性初始化
    mcp.streamable_http_app()
    return StreamableHTTPASGIApp(mcp.session_manager)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="启动 Formula Studio MCP 服务（推荐默认 Streamable HTTP，兼容 stdio / sse）"
    )
    parser.add_argument(
        "--transport",
        choices=("streamable-http", "stdio", "sse"),
        default=os.environ.get("FORMULA_MCP_TRANSPORT", "streamable-http"),
        help="MCP 传输协议：streamable-http（默认，POST /mcp）/ stdio / sse",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP/SSE 模式监听地址（未指定时读取 config.HOST）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help='HTTP/SSE 模式监听端口（未指定时读取 config.PORTS["mcp"]）',
    )
    parser.add_argument(
        "--path",
        default=os.environ.get("FORMULA_MCP_PATH", "/mcp"),
        help="Streamable HTTP 端点路径（默认 /mcp）",
    )
    parser.add_argument(
        "--tool-prefix",
        default=os.environ.get("FORMULA_MCP_TOOL_PREFIX", DEFAULT_TOOL_PREFIX),
        help=f"工具名称模块前缀（默认 {DEFAULT_TOOL_PREFIX}）",
    )
    cfg.add_workspace_scene_args(parser)
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=os.environ.get("FORMULA_MCP_READ_ONLY", "").strip().lower() in ("1", "true", "yes"),
        help="启用只读保护模式（仅允许查询、校核、只读试算与诊断，禁止任何写/控机操作）",
    )
    parser.add_argument(
        "--daemon",
        "--background",
        dest="daemon",
        action="store_true",
        help="HTTP/SSE 模式下强制转入脱离终端窗口的后台守护运行（stdio 模式绝不转后台）",
    )
    parser.add_argument(
        "--foreground",
        action="store_true",
        help="HTTP/SSE 模式下强制留在当前终端前台运行",
    )
    return parser


def _load_web_daemon():
    """动态加载公共后台脱离助手 D:\\codex\\web_daemon.py，缺失时安全降级。"""
    candidates = [
        Path(__file__).resolve().parents[2] / "web_daemon.py",
        Path(r"D:\codex\web_daemon.py"),
    ]
    for candidate in candidates:
        try:
            if candidate.is_file():
                resolved = candidate.resolve()
                existing = sys.modules.get("_codex_web_daemon")
                if existing is not None and getattr(existing, "__file__", None):
                    if Path(existing.__file__).resolve() == resolved:
                        return existing
                spec = importlib.util.spec_from_file_location("_codex_web_daemon", resolved)
                if spec is not None and spec.loader is not None:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[spec.name] = mod
                    spec.loader.exec_module(mod)
                    return mod
        except Exception:
            continue
    return None


def _maybe_daemonize_mcp_http(
    argv: list[str] | None,
    *,
    host: str,
    port: int,
    path: str,
) -> bool:
    """仅对 HTTP/SSE MCP 模式按需后台脱离启动（stdio 模式绝不调用）。"""
    mod = _load_web_daemon()
    if mod is None or not hasattr(mod, "maybe_daemonize"):
        return False
    project_root = Path(__file__).resolve().parent.parent
    hint_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    norm_path = path if str(path).startswith("/") else f"/{path}"
    daemonized, _ = mod.maybe_daemonize(
        "formula-mcp",
        module="formula.mcp_server",
        argv=list(sys.argv[1:] if argv is None else argv),
        cwd=project_root,
        log_dir=project_root / "logs",
        url_hint=f"http://{hint_host}:{port}{norm_path}",
    )
    return bool(daemonized)


def main(argv: list[str] | None = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_arg_parser().parse_args(raw_argv)
    # Stdio MCP 依赖父进程标准输入输出管道，绝不可转入后台！
    if args.transport != "stdio":
        resolved_host, resolved_port = resolve_mcp_host_port(host=args.host, port=args.port)
        if _maybe_daemonize_mcp_http(
            raw_argv,
            host=resolved_host,
            port=resolved_port,
            path=args.path,
        ):
            return

    mcp = create_mcp_server(
        formula_db=Path(args.formula_db) if args.formula_db else None,
        workspace=Path(args.workspace) if args.workspace else None,
        runtime=args.runtime,
        scene=args.scene,
        read_only=bool(args.read_only),
        tool_prefix=args.tool_prefix,
        host=args.host,
        port=args.port,
        streamable_http_path=args.path,
        stateless_http=True,
        json_response=True,
        disable_dns_rebinding_protection=True,
    )
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
