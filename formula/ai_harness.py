"""Formula Studio DeepSeek + Agent Harness 智能体运行时。

核心组成：
1. DeepSeekClient：基于 httpx 的 OpenAI 兼容流式客户端，支持 deepseek-chat / deepseek-reasoner、
   原生 Function Calling 与 R1 reasoning_content 增量输出。
2. FormulaToolRegistry：封装 Formula Studio 全部读写/诊断/控机工具，带四级风险标注
   （read / write / high_write / high_control）与前端联动刷新提示（refresh_hint）。
3. AgentHarness：工业级智能体执行护栏，负责：
   - 自动注入工作台上下文（当前视图、选中公式、草稿、角色权限、全站异常摘要）；
   - 多步自主 ReAct 工具循环（步数上限、输出截断、重复调用检测、错误自愈回喂）；
   - 分级安全审批门控（只读值班硬拦截、写/高危/控机人工审批暂停与流式续跑）；
   - 会话历史持久化与全量操作审计落库（actor="ai_assistant:<user>"）。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .engine import FormulaEngine
from .message_bus import MessageBusManager
from .parser import evaluate_expression
from .scheduler import FormulaScheduler

SUPPORTED_DEEPSEEK_MODELS = ("deepseek-chat", "deepseek-reasoner")
APPROVAL_MODES = ("write_and_high", "high_only", "auto")

DEFAULT_AI_CONFIG: dict[str, Any] = {
    "api_key": "",
    "base_url": "https://api.deepseek.com",
    "model": "deepseek-chat",
    "temperature": 0.2,
    "max_steps": 8,
    "approval_mode": "write_and_high",
}

MAX_TOOL_OUTPUT_CHARS = 6500
MAX_CONCURRENT_RUNS = 128


def _mask_api_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return f"{k[:4]}****{k[-4:]}"


def _truncate_json(data: Any, max_chars: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    text = json.dumps(data, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"... [已截断，原始长度 {len(text)} 字符]"


def _build_chat_url(base_url: str) -> str:
    base = (base_url or "https://api.deepseek.com").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


@dataclass
class ToolSpec:
    """Harness 注册工具定义。"""

    name: str
    title: str
    description: str
    parameters: dict[str, Any]
    risk_level: str  # read | write | high_write | high_control
    handler: Callable[[dict[str, Any]], Any]
    refresh_hint: str = "none"  # none | definitions | monitor | dashboard | all

    def to_openai_tool(self) -> dict[str, Any]:
        tag_map = {
            "read": "[只读]",
            "write": "[写操作]",
            "high_write": "[高危写操作]",
            "high_control": "[高危控机]",
        }
        tag = tag_map.get(self.risk_level, "")
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": f"{tag} {self.description}".strip(),
                "parameters": self.parameters,
            },
        }


@dataclass
class ActiveRun:
    """单路正在执行的流式对话上下文（按 run_id 独立隔离，支持 10+ 人并发）。"""

    run_id: str
    owner_id: str
    session_id: str
    turn_id: str
    steers: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)


@dataclass
class PendingApproval:
    """挂起等待工程师审批的高危工具调用批次。"""

    approval_id: str
    owner_id: str
    session_id: str
    turn_id: str
    model: str
    temperature: float
    max_steps: int
    current_step: int
    approval_mode: str
    ui_context: dict[str, Any]
    actor: str
    role: str
    can_edit: bool
    llm_messages: list[dict[str, Any]]
    pending_calls: list[dict[str, Any]]
    remaining_calls: list[dict[str, Any]]
    created_at: float = field(default_factory=time.time)


class DeepSeekClient:
    """DeepSeek OpenAI 兼容异步流式客户端（连接池复用，支撑高并发长连接）。"""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._client_loop_id: int | None = None

    def _get_async_client(self, timeout: float = 120.0) -> httpx.AsyncClient:
        loop_id = id(asyncio.get_running_loop())
        if (
            self._client is None
            or self._client.is_closed
            or self._client_loop_id != loop_id
        ):
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(timeout, connect=15.0),
                limits=httpx.Limits(
                    max_connections=160,
                    max_keepalive_connections=80,
                    keepalive_expiry=30.0,
                ),
            )
            self._client_loop_id = loop_id
        return self._client

    async def stream_chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        api_key: str,
        base_url: str,
        model: str,
        temperature: float = 0.2,
        timeout: float = 120.0,
    ) -> AsyncIterator[dict[str, Any]]:
        if not api_key:
            raise ValueError("尚未配置 DeepSeek API Key，请点击右上角「设置」填写或设置环境变量 DEEPSEEK_API_KEY")

        url = _build_chat_url(base_url)
        payload: dict[str, Any] = {
            "model": model or "deepseek-chat",
            "messages": messages,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        # deepseek-reasoner 不建议传 temperature（避免兼容端报错）
        if model != "deepseek-reasoner":
            payload["temperature"] = float(temperature)

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_acc: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}

        client = self._get_async_client(timeout=timeout)
        async with client.stream(
            "POST",
            url,
            headers=headers,
            json=payload,
            timeout=httpx.Timeout(timeout, connect=15.0),
        ) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                raise RuntimeError(f"DeepSeek API 返回 {resp.status_code}: {raw[:400]}")

            async for line in resp.aiter_lines():
                if not line:
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str:
                    continue
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}

                r_piece = delta.get("reasoning_content")
                if r_piece:
                    reasoning_parts.append(r_piece)
                    yield {"type": "reasoning_delta", "delta": r_piece}

                c_piece = delta.get("content")
                if c_piece:
                    content_parts.append(c_piece)
                    yield {"type": "content_delta", "delta": c_piece}

                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index", 0))
                    entry = tc_acc.setdefault(
                        idx,
                        {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if tc.get("id"):
                        entry["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["function"]["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        entry["function"]["arguments"] += str(fn["arguments"])

        tool_calls = [tc_acc[k] for k in sorted(tc_acc.keys())]
        for i, tc in enumerate(tool_calls):
            if not tc["id"]:
                tc["id"] = f"call_{uuid.uuid4().hex[:12]}_{i}"

        yield {
            "type": "turn_complete",
            "content": "".join(content_parts),
            "reasoning": "".join(reasoning_parts),
            "tool_calls": tool_calls,
            "usage": usage,
        }

    async def test_connection(
        self, *, api_key: str, base_url: str, model: str
    ) -> dict[str, Any]:
        if not api_key:
            raise ValueError("请先填写 DeepSeek API Key")
        url = _build_chat_url(base_url)
        payload: dict[str, Any] = {
            "model": model or "deepseek-chat",
            "messages": [{"role": "user", "content": "回复OK"}],
            "max_tokens": 8,
            "stream": False,
        }
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
            )
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            reply = ""
            choices = data.get("choices") or []
            if choices:
                reply = (choices[0].get("message") or {}).get("content") or ""
            return {
                "ok": True,
                "model": data.get("model") or model,
                "latency_ms": ms,
                "reply": reply.strip()[:80],
            }


class FormulaToolRegistry:
    """面向 DeepSeek Function Calling 的 Formula Studio 统一工具注册表。"""

    def __init__(
        self,
        engine: FormulaEngine,
        scheduler: FormulaScheduler | None = None,
        bus: MessageBusManager | None = None,
    ) -> None:
        self.engine = engine
        self.scheduler = scheduler
        self.bus = bus or MessageBusManager(engine)
        self._tools: dict[str, ToolSpec] = {}
        self._register_all()

    def _add(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def openai_tools(self) -> list[dict[str, Any]]:
        return [spec.to_openai_tool() for spec in self._tools.values()]

    def list_specs_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "name": s.name,
                "title": s.title,
                "risk_level": s.risk_level,
                "refresh_hint": s.refresh_hint,
            }
            for s in self._tools.values()
        ]

    def _resolve_formula(self, args: dict[str, Any]) -> dict[str, Any]:
        fid = args.get("formula_id")
        code = args.get("code")
        item = None
        if fid is not None:
            item = self.engine.get_formula(int(fid))
        elif code:
            item = self.engine.get_formula_by_code(str(code).strip())
        else:
            raise ValueError("请提供 formula_id 或 code")
        if item is None:
            raise KeyError(f"公式不存在: formula_id={fid}, code={code}")
        return item

    def _register_all(self) -> None:
        eng = self.engine
        sched = self.scheduler
        bus = self.bus

        # ---- 1. 多级 SQLite 探索（只读） ----
        self._add(
            ToolSpec(
                name="formula_list_databases",
                title="扫描 SQLite 数据库",
                description="扫描工作目录下所有多级 SQLite 数据库清单。",
                parameters={
                    "type": "object",
                    "properties": {
                        "include_hidden": {"type": "boolean", "default": False},
                    },
                },
                risk_level="read",
                handler=lambda a: {
                    "workspace_root": str(eng.workspace_root),
                    "items": eng.scan_databases(include_hidden=bool(a.get("include_hidden", False))),
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_list_tables",
                title="列出数据库业务表",
                description="列出指定 SQLite 数据库中的所有业务表及 RTDB 中文表名与行数。",
                parameters={
                    "type": "object",
                    "properties": {
                        "db_path": {"type": "string", "description": "相对工作根目录的库路径"},
                    },
                    "required": ["db_path"],
                },
                risk_level="read",
                handler=lambda a: {
                    "db_path": a["db_path"],
                    "items": eng.list_db_tables(a["db_path"]),
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_describe_table",
                title="查看表结构与中文列说明",
                description="获取指定表的字段列表、主键列、数值字段标记与中文列说明。",
                parameters={
                    "type": "object",
                    "properties": {
                        "db_path": {"type": "string"},
                        "table_name": {"type": "string"},
                    },
                    "required": ["db_path", "table_name"],
                },
                risk_level="read",
                handler=lambda a: eng.describe_db_table(a["db_path"], a["table_name"]),
            )
        )
        self._add(
            ToolSpec(
                name="formula_query_table_rows",
                title="查询表内真实记录",
                description="分页预览指定 SQLite 表中的真实行数据与主键值。",
                parameters={
                    "type": "object",
                    "properties": {
                        "db_path": {"type": "string"},
                        "table_name": {"type": "string"},
                        "search": {"type": "string", "default": ""},
                        "page": {"type": "integer", "default": 1},
                        "page_size": {"type": "integer", "default": 20},
                    },
                    "required": ["db_path", "table_name"],
                },
                risk_level="read",
                handler=lambda a: eng.query_db_rows(
                    a["db_path"],
                    a["table_name"],
                    search=str(a.get("search") or ""),
                    page=max(1, int(a.get("page") or 1)),
                    page_size=min(max(1, int(a.get("page_size") or 20)), 100),
                ),
            )
        )

        # ---- 2. 公式查询、模板与草稿提案（只读） ----
        self._add(
            ToolSpec(
                name="formula_list_formulas",
                title="查询公式列表",
                description="按目标应用、启停状态或关键词查询已有公式摘要列表。",
                parameters={
                    "type": "object",
                    "properties": {
                        "target_app": {"type": "string"},
                        "enabled": {"type": "boolean"},
                        "search": {"type": "string"},
                    },
                },
                risk_level="read",
                handler=lambda a: {
                    "items": [
                        {
                            "id": f["id"],
                            "code": f["code"],
                            "name": f["name"],
                            "target_app": f["target_app"],
                            "formula_type": f["formula_type"],
                            "update_type": f["update_type"],
                            "update_time": f["update_time"],
                            "compute_order": f["compute_order"],
                            "enabled": f["enabled"],
                            "status": (f.get("runtime") or {}).get("status", "idle"),
                            "error": (f.get("runtime") or {}).get("error_message", ""),
                        }
                        for f in eng.list_formulas(
                            target_app=a.get("target_app") or None,
                            enabled=a.get("enabled"),
                            search=str(a.get("search") or ""),
                        )
                    ]
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_get_formula",
                title="获取公式详情",
                description="按 formula_id 或 code 获取公式完整代码、变量绑定与最新运行态。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                    },
                },
                risk_level="read",
                handler=self._resolve_formula,
            )
        )
        self._add(
            ToolSpec(
                name="formula_list_templates",
                title="浏览公式模板库",
                description="列出 8 套内置电力/工业高频公式模板及自定义模板。",
                parameters={
                    "type": "object",
                    "properties": {
                        "category": {"type": "string", "default": ""},
                        "search": {"type": "string", "default": ""},
                    },
                },
                risk_level="read",
                handler=lambda a: {
                    "items": eng.store.list_templates(
                        category=str(a.get("category") or ""),
                        search=str(a.get("search") or ""),
                    )
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_propose_editor_draft",
                title="生成编辑器草稿提案",
                description="把建议的 Python 代码和变量绑定作为安全草稿返回，前端会显示「一键填入编辑器」按钮，不直接修改数据库。",
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "草稿标题"},
                        "formula_string": {"type": "string", "description": "完整的 Python 公式代码"},
                        "operands": {
                            "type": "array",
                            "items": {"type": "object"},
                            "description": "可选变量绑定列表",
                        },
                    },
                    "required": ["formula_string"],
                },
                risk_level="read",
                handler=lambda a: {
                    "draft_proposal": True,
                    "title": str(a.get("title") or "AI 建议公式草稿"),
                    "formula_string": str(a["formula_string"]),
                    "operands": a.get("operands") or [],
                },
            )
        )

        # ---- 3. 校核、只读试算与纯求值（只读） ----
        self._add(
            ToolSpec(
                name="formula_validate_formula",
                title="静态校核公式",
                description="校核已有公式（传 formula_id/code）或未保存草稿（传 formula 字典）的语法、变量与数据库路径。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "formula": {"type": "object"},
                        "check_databases": {"type": "boolean", "default": True},
                    },
                },
                risk_level="read",
                handler=lambda a: eng.validate_formula(
                    a["formula"] if a.get("formula") is not None else self._resolve_formula(a)["id"],
                    check_databases=bool(a.get("check_databases", True)),
                ).to_dict(),
            )
        )
        self._add(
            ToolSpec(
                name="formula_preview_formula",
                title="只读试算与 What-If 模拟",
                description="只读试算公式（绝不写库），支持 overrides 覆写输入值测试极端工况。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "formula": {"type": "object"},
                        "overrides": {"type": "object"},
                    },
                },
                risk_level="read",
                handler=lambda a: eng.preview_formula(
                    a["formula"] if a.get("formula") is not None else self._resolve_formula(a)["id"],
                    overrides=a.get("overrides"),
                ).to_dict(),
            )
        )
        self._add(
            ToolSpec(
                name="formula_evaluate_python",
                title="无库快速求值",
                description="不连库直接执行一段 Python 公式代码验证数学逻辑。",
                parameters={
                    "type": "object",
                    "properties": {
                        "code": {"type": "string"},
                        "inputs": {"type": "object"},
                        "tracked_vars": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["code"],
                },
                risk_level="read",
                handler=lambda a: evaluate_expression(
                    a["code"], a.get("inputs") or {}, tracked_vars=a.get("tracked_vars")
                ),
            )
        )

        # ---- 4. 监视、诊断、性能、版本与审计查询（只读） ----
        self._add(
            ToolSpec(
                name="formula_get_dashboard",
                title="获取大屏实时态势",
                description="查看在运公式数、健康率、均值耗时、数据源/目标应用统计和调度器状态。",
                parameters={"type": "object", "properties": {}},
                risk_level="read",
                handler=lambda _a: {
                    **eng.get_dashboard_snapshot(),
                    "scheduler": sched.status() if sched is not None else {"running": False},
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_get_monitor",
                title="获取实时监视表",
                description="按状态（all/ok/written/error/idle/disabled）或关键词查询监视表。",
                parameters={
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "default": "all"},
                        "target_app": {"type": "string"},
                        "search": {"type": "string", "default": ""},
                    },
                },
                risk_level="read",
                handler=lambda a: eng.get_monitor_snapshot(
                    target_app=a.get("target_app") or None,
                    status_filter=str(a.get("status") or "all"),
                    search=str(a.get("search") or ""),
                ),
            )
        )
        self._add(
            ToolSpec(
                name="formula_get_history",
                title="查询公式执行历史",
                description="查看单条公式最近的计算日志、耗时与报错明细。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "limit": {"type": "integer", "default": 20},
                    },
                },
                risk_level="read",
                handler=lambda a: {
                    "items": eng.store.get_formula_history(
                        int(self._resolve_formula(a)["id"]),
                        limit=min(max(1, int(a.get("limit") or 20)), 100),
                    )
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_analyze_dependencies",
                title="依赖拓扑与冲突诊断",
                description="分析全站公式读写依赖关系，检出写冲突、优先级倒挂与循环依赖。",
                parameters={
                    "type": "object",
                    "properties": {
                        "only_enabled": {"type": "boolean", "default": True},
                    },
                },
                risk_level="read",
                handler=lambda a: eng.analyze_dependencies(
                    only_enabled=bool(a.get("only_enabled", True))
                ),
            )
        )
        self._add(
            ToolSpec(
                name="formula_get_performance",
                title="慢计算性能排行",
                description="获取公式均值、P95、最大耗时与超阈值慢计算排行榜。",
                parameters={
                    "type": "object",
                    "properties": {
                        "sort_by": {"type": "string", "default": "p95_ms"},
                        "limit": {"type": "integer", "default": 20},
                    },
                },
                risk_level="read",
                handler=lambda a: eng.get_performance_stats(
                    sort_by=str(a.get("sort_by") or "p95_ms"),
                    limit=min(max(1, int(a.get("limit") or 20)), 100),
                ),
            )
        )
        self._add(
            ToolSpec(
                name="formula_list_versions",
                title="查看公式历史版本",
                description="列出指定公式的历史快照列表。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "limit": {"type": "integer", "default": 20},
                    },
                },
                risk_level="read",
                handler=lambda a: {
                    "items": eng.list_formula_versions(
                        int(self._resolve_formula(a)["id"]),
                        limit=min(max(1, int(a.get("limit") or 20)), 50),
                    )
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_diff_versions",
                title="对比历史版本差异",
                description="逐行对比指定历史版本与当前生效版本的代码和属性差异。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "from_version_id": {"type": "integer"},
                        "to_version_id": {"type": "integer"},
                    },
                    "required": ["from_version_id"],
                },
                risk_level="read",
                handler=lambda a: eng.diff_formula_versions(
                    int(self._resolve_formula(a)["id"]),
                    from_version_id=int(a["from_version_id"]),
                    to_version_id=int(a["to_version_id"]) if a.get("to_version_id") is not None else None,
                ),
            )
        )
        self._add(
            ToolSpec(
                name="formula_get_events_and_bus",
                title="查看事件与消息总线状态",
                description="查看近期事件触发流水、监听测点以及 MQTT/Redis/Kafka 消息总线状态。",
                parameters={"type": "object", "properties": {}},
                risk_level="read",
                handler=lambda _a: {
                    "recent_events": eng.get_recent_events(limit=20),
                    "watched_bindings": eng.list_watched_trigger_bindings(),
                    "event_watch": sched.status().get("event_watch", {}) if sched else {},
                    "message_bus": bus.status(),
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_query_audit_logs",
                title="查询操作审计日志",
                description="按动作、操作人或关键词查询近期操作审计流水。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "default": ""},
                        "actor": {"type": "string", "default": ""},
                        "search": {"type": "string", "default": ""},
                        "limit": {"type": "integer", "default": 30},
                    },
                },
                risk_level="read",
                handler=lambda a: eng.store.query_audit_logs(
                    action=str(a.get("action") or ""),
                    actor=str(a.get("actor") or ""),
                    search=str(a.get("search") or ""),
                    limit=min(max(1, int(a.get("limit") or 30)), 200),
                ),
            )
        )

        # ---- 5. 写操作工具（write，默认需人工审批） ----
        self._add(
            ToolSpec(
                name="formula_create_formula",
                title="创建新公式",
                description="创建一条新公式并自动留存 v1 快照。",
                parameters={
                    "type": "object",
                    "properties": {
                        "code": {"type": "string"},
                        "name": {"type": "string"},
                        "formula_string": {"type": "string"},
                        "operands": {"type": "array", "items": {"type": "object"}},
                        "target_app": {"type": "string", "default": "scada"},
                        "formula_type": {"type": "integer", "default": 1},
                        "update_type": {"type": "integer", "default": 1},
                        "update_time": {"type": "integer", "default": 5},
                        "compute_order": {"type": "integer", "default": 100},
                        "enabled": {"type": "boolean", "default": True},
                        "description": {"type": "string", "default": ""},
                    },
                    "required": ["code", "name", "formula_string"],
                },
                risk_level="write",
                refresh_hint="definitions",
                handler=lambda a: eng.create_formula({**a, "_author": "ai_assistant"}),
            )
        )
        self._add(
            ToolSpec(
                name="formula_update_formula",
                title="修改现有公式",
                description="更新指定公式的代码、变量绑定、优先级或启停状态（自动留存历史快照）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "name": {"type": "string"},
                        "formula_string": {"type": "string"},
                        "operands": {"type": "array", "items": {"type": "object"}},
                        "compute_order": {"type": "integer"},
                        "update_type": {"type": "integer"},
                        "update_time": {"type": "integer"},
                        "enabled": {"type": "boolean"},
                        "description": {"type": "string"},
                    },
                },
                risk_level="write",
                refresh_hint="definitions",
                handler=lambda a: eng.update_formula(
                    int(self._resolve_formula(a)["id"]),
                    {k: v for k, v in a.items() if k not in ("formula_id", "code") and v is not None}
                    | {"_author": "ai_assistant"},
                ),
            )
        )
        self._add(
            ToolSpec(
                name="formula_batch_enable",
                title="批量启停公式",
                description="批量启用或禁用多条公式。",
                parameters={
                    "type": "object",
                    "properties": {
                        "ids": {"type": "array", "items": {"type": "integer"}},
                        "enabled": {"type": "boolean"},
                    },
                    "required": ["ids", "enabled"],
                },
                risk_level="write",
                refresh_hint="definitions",
                handler=lambda a: {
                    "updated": eng.store.batch_set_enabled([int(x) for x in a["ids"]], bool(a["enabled"]))
                },
            )
        )
        self._add(
            ToolSpec(
                name="formula_apply_template",
                title="套用模板新建公式",
                description="根据模板 ID 一键创建新公式（默认禁用，待绑定具体库字段后启用）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "template_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "name": {"type": "string"},
                    },
                    "required": ["template_id"],
                },
                risk_level="write",
                refresh_hint="definitions",
                handler=lambda a: eng.store.apply_template_to_new_formula(
                    int(a["template_id"]),
                    overrides={k: v for k, v in a.items() if k in ("code", "name") and v},
                    author="ai_assistant",
                ),
            )
        )
        self._add(
            ToolSpec(
                name="formula_set_slow_threshold",
                title="设置慢计算告警阈值",
                description="调整并持久化慢计算告警阈值（毫秒）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "slow_threshold_ms": {"type": "number"},
                    },
                    "required": ["slow_threshold_ms"],
                },
                risk_level="write",
                refresh_hint="monitor",
                handler=lambda a: {"slow_threshold_ms": eng.set_slow_threshold_ms(float(a["slow_threshold_ms"]))},
            )
        )

        # ---- 6. 高危写操作工具（high_write） ----
        self._add(
            ToolSpec(
                name="formula_calc_formula",
                title="驱动单条公式写回实时库",
                description="计算单条公式并将结果写回目标业务 SQLite 库。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "write_back": {"type": "boolean", "default": True},
                    },
                },
                risk_level="high_write",
                refresh_hint="all",
                handler=lambda a: eng.calc_formula(
                    int(self._resolve_formula(a)["id"]),
                    write_back=bool(a.get("write_back", True)),
                ).to_dict(),
            )
        )
        self._add(
            ToolSpec(
                name="formula_calc_all",
                title="全量按优先级计算写回",
                description="按 compute_order 优先级执行全站公式并写回业务库。",
                parameters={
                    "type": "object",
                    "properties": {
                        "target_app": {"type": "string"},
                        "only_enabled": {"type": "boolean", "default": True},
                        "write_back": {"type": "boolean", "default": True},
                    },
                },
                risk_level="high_write",
                refresh_hint="all",
                handler=lambda a: eng.calc_all(
                    target_app=a.get("target_app") or None,
                    only_enabled=bool(a.get("only_enabled", True)),
                    write_back=bool(a.get("write_back", True)),
                ).to_dict(),
            )
        )
        self._add(
            ToolSpec(
                name="formula_rollback_version",
                title="回滚公式到历史版本",
                description="将指定公式一键回滚到历史版本快照。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                        "version_id": {"type": "integer"},
                    },
                    "required": ["version_id"],
                },
                risk_level="high_write",
                refresh_hint="definitions",
                handler=lambda a: eng.rollback_formula_version(
                    int(self._resolve_formula(a)["id"]),
                    int(a["version_id"]),
                    author="ai_assistant",
                ),
            )
        )
        self._add(
            ToolSpec(
                name="formula_delete_formula",
                title="删除公式（不可逆）",
                description="永久删除指定公式（高危不可逆操作）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "formula_id": {"type": "integer"},
                        "code": {"type": "string"},
                    },
                },
                risk_level="high_write",
                refresh_hint="definitions",
                handler=lambda a: self._do_delete_formula(a),
            )
        )
        self._add(
            ToolSpec(
                name="formula_trigger_events",
                title="触发事件级联计算",
                description="按测点变位或公式编码立即触发关联及下游级联公式计算。",
                parameters={
                    "type": "object",
                    "properties": {
                        "points": {"type": "array", "items": {"type": "object"}},
                        "formula_codes": {"type": "array", "items": {"type": "string"}},
                        "cascade": {"type": "boolean", "default": True},
                        "write_back": {"type": "boolean", "default": True},
                    },
                },
                risk_level="high_write",
                refresh_hint="all",
                handler=lambda a: eng.trigger_by_events(
                    points=a.get("points") or [],
                    formula_codes=a.get("formula_codes") or [],
                    source="ai_event",
                    cascade=bool(a.get("cascade", True)),
                    write_back=bool(a.get("write_back", True)),
                ),
            )
        )

        # ---- 7. 高危控机工具（high_control） ----
        self._add(
            ToolSpec(
                name="formula_control_scheduler",
                title="启停后台调度与变位监听",
                description="控制后台周期调度器（start/stop）或 SQLite 变位监听（watch_start/watch_stop）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["start", "stop", "watch_start", "watch_stop"],
                        },
                    },
                    "required": ["action"],
                },
                risk_level="high_control",
                refresh_hint="all",
                handler=lambda a: self._do_control_scheduler(a["action"]),
            )
        )
        self._add(
            ToolSpec(
                name="formula_control_bus",
                title="控制消息总线与模拟注入",
                description="管理 MQTT/Redis/Kafka 消息总线（start/stop/simulate）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["start", "stop", "simulate"]},
                        "protocol": {"type": "string", "enum": ["mqtt", "redis", "kafka"]},
                        "simulate_payload": {"type": "object"},
                    },
                    "required": ["action"],
                },
                risk_level="high_control",
                refresh_hint="all",
                handler=lambda a: self._do_control_bus(a),
            )
        )

    def _do_delete_formula(self, args: dict[str, Any]) -> dict[str, Any]:
        item = self._resolve_formula(args)
        self.engine.delete_formula(int(item["id"]))
        return {"deleted": True, "formula_id": item["id"], "code": item["code"]}

    def _do_control_scheduler(self, action: str) -> dict[str, Any]:
        if self.scheduler is None:
            raise RuntimeError("当前服务未挂载调度器")
        if action == "start":
            self.scheduler.start()
            return self.scheduler.status()
        if action == "stop":
            self.scheduler.stop()
            return self.scheduler.status()
        if action == "watch_start":
            return self.scheduler.set_event_watch(True)
        if action == "watch_stop":
            return self.scheduler.set_event_watch(False)
        raise ValueError(f"不支持的调度动作: {action}")

    def _do_control_bus(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").lower()
        if action == "start":
            return self.bus.start(protocol=args.get("protocol"))
        if action == "stop":
            return self.bus.stop()
        if action == "simulate":
            payload = args.get("simulate_payload")
            if not payload:
                raise ValueError("simulate 需要提供 simulate_payload")
            evt = self.bus.handle_incoming_message(payload, protocol=args.get("protocol"))
            return {**evt, "bus": self.bus.status()}
        raise ValueError(f"不支持的总线动作: {action}")


class AgentHarness:
    """DeepSeek + Formula Studio 智能体执行护栏编排器。"""

    def __init__(
        self,
        engine: FormulaEngine,
        scheduler: FormulaScheduler | None = None,
        bus: MessageBusManager | None = None,
        llm_client: DeepSeekClient | None = None,
    ) -> None:
        self.engine = engine
        self.scheduler = scheduler
        self.bus = bus or MessageBusManager(engine)
        self.registry = FormulaToolRegistry(engine, scheduler=scheduler, bus=self.bus)
        self.llm = llm_client or DeepSeekClient()
        self._lock = threading.RLock()
        self._pending: dict[str, PendingApproval] = {}
        self._active_runs: dict[str, ActiveRun] = {}
        self._tool_executor = ThreadPoolExecutor(max_workers=64, thread_name_prefix="ai_tool_")
        self._kpi_cache_at: float = 0.0
        self._kpi_cache_val: dict[str, Any] = {}

    def get_runtime_stats(self, *, owner_id: str | None = None) -> dict[str, Any]:
        """返回当前多用户并发运行概况。"""
        with self._lock:
            total_runs = len(self._active_runs)
            own_runs = (
                sum(1 for r in self._active_runs.values() if r.owner_id == owner_id)
                if owner_id
                else total_runs
            )
            own_pending = (
                sum(1 for p in self._pending.values() if p.owner_id == owner_id)
                if owner_id
                else len(self._pending)
            )
            return {
                "active_runs": total_runs,
                "owner_active_runs": own_runs,
                "max_concurrent_runs": MAX_CONCURRENT_RUNS,
                "pending_approvals": own_pending,
            }

    def steer_run(self, run_id: str, text: str, *, owner_id: str = "default") -> dict[str, Any]:
        """向当前用户正在运行的对话流注入补充/修正指令（跨用户严格拒绝）。"""
        clean = (text or "").strip()
        if not clean:
            return {"injected": False, "reason": "empty"}
        with self._lock:
            run = self._active_runs.get(run_id)
            if run is None:
                return {"injected": False, "reason": "not_found"}
            if run.owner_id != owner_id:
                return {"injected": False, "reason": "forbidden"}
            run.steers.append(clean)
            return {
                "injected": True,
                "run_id": run.run_id,
                "session_id": run.session_id,
                "turn_id": run.turn_id,
                "queued": len(run.steers),
            }

    def _pop_run_steers(self, run_id: str) -> list[str]:
        if not run_id:
            return []
        with self._lock:
            run = self._active_runs.get(run_id)
            if run is None or not run.steers:
                return []
            items = list(run.steers)
            run.steers.clear()
            return items

    # -------------------- 配置读写与脱敏 --------------------

    def _load_raw_config(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_AI_CONFIG)
        raw = self.engine.store.get_setting("ai_harness_config")
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    cfg.update(parsed)
            except Exception:
                pass
        if cfg.get("model") not in SUPPORTED_DEEPSEEK_MODELS:
            cfg["model"] = "deepseek-chat"
        if cfg.get("approval_mode") not in APPROVAL_MODES:
            cfg["approval_mode"] = "write_and_high"
        cfg["max_steps"] = min(max(2, int(cfg.get("max_steps") or 8)), 16)
        cfg["temperature"] = min(max(0.0, float(cfg.get("temperature") if cfg.get("temperature") is not None else 0.2)), 1.5)
        return cfg

    def get_effective_runtime_config(self) -> dict[str, Any]:
        cfg = self._load_raw_config()
        saved_key = str(cfg.get("api_key") or "").strip()
        env_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        effective_key = saved_key or env_key
        base_url = str(cfg.get("base_url") or "").strip() or os.environ.get(
            "DEEPSEEK_BASE_URL", "https://api.deepseek.com"
        )
        return {
            **cfg,
            "api_key": effective_key,
            "api_key_source": "saved" if saved_key else ("env" if env_key else "none"),
            "base_url": base_url,
        }

    def get_public_config(self) -> dict[str, Any]:
        eff = self.get_effective_runtime_config()
        return {
            "has_api_key": bool(eff["api_key"]),
            "api_key_masked": _mask_api_key(eff["api_key"]),
            "api_key_source": eff["api_key_source"],
            "base_url": eff["base_url"],
            "model": eff["model"],
            "temperature": eff["temperature"],
            "max_steps": eff["max_steps"],
            "approval_mode": eff["approval_mode"],
            "models": list(SUPPORTED_DEEPSEEK_MODELS),
            "tools_count": len(self.registry.list_specs_summary()),
        }

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cur = self._load_raw_config()
            if "api_key" in patch and patch["api_key"] is not None:
                val = str(patch["api_key"]).strip()
                # 传入空字符串视为清空已保存 Key；传入含 **** 的掩码则忽略防覆盖
                if "****" not in val:
                    cur["api_key"] = val
            if patch.get("base_url"):
                cur["base_url"] = str(patch["base_url"]).strip()
            if patch.get("model") in SUPPORTED_DEEPSEEK_MODELS:
                cur["model"] = patch["model"]
            if patch.get("temperature") is not None:
                cur["temperature"] = min(max(0.0, float(patch["temperature"])), 1.5)
            if patch.get("max_steps") is not None:
                cur["max_steps"] = min(max(2, int(patch["max_steps"])), 16)
            if patch.get("approval_mode") in APPROVAL_MODES:
                cur["approval_mode"] = patch["approval_mode"]
            self.engine.store.set_setting(
                "ai_harness_config", json.dumps(cur, ensure_ascii=False)
            )
            return self.get_public_config()

    async def test_connection(self, override: dict[str, Any] | None = None) -> dict[str, Any]:
        eff = self.get_effective_runtime_config()
        ov = override or {}
        api_key = str(ov.get("api_key") or "").strip()
        if not api_key or "****" in api_key:
            api_key = eff["api_key"]
        base_url = str(ov.get("base_url") or "").strip() or eff["base_url"]
        model = str(ov.get("model") or "").strip() or eff["model"]
        return await self.llm.test_connection(api_key=api_key, base_url=base_url, model=model)

    # -------------------- 上下文与审批策略 --------------------

    def _get_cached_kpi(self) -> dict[str, Any]:
        """2 秒短缓存全站概览指标，防止 50+ 并发提问同时重复全表扫描。"""
        now = time.monotonic()
        with self._lock:
            if self._kpi_cache_val and (now - self._kpi_cache_at) < 2.0:
                return dict(self._kpi_cache_val)
        dash = self.engine.get_dashboard_snapshot()
        kpi = dict(dash.get("kpi") or {})
        with self._lock:
            self._kpi_cache_val = kpi
            self._kpi_cache_at = now
        return kpi

    def _build_system_prompt(
        self, ui_context: dict[str, Any], *, role: str, can_edit: bool
    ) -> str:
        kpi = self._get_cached_kpi()
        lines = [
            "你是 Formula Studio 工业实时公式工作台的内置 AI 工程助手（基于 DeepSeek + Agent Harness）。",
            "你的目标是帮值班员和自动化工程师高效查库、写公式、排错、诊断依赖与性能瓶颈、以及在安全护栏下执行变更。",
            "",
            "【核心技术规则】",
            "1. 所有绑定变量在 Python 公式代码中统一以 list[float] 传入：单行取值务必用 var[0]（如 p_mw[0]），整表绑定（pk={'mode':'all'}）为等长列表。",
            "2. 写公式时必须防除零、防空列表，优先使用简洁原生 Python 与 math 函数。",
            "3. 回答直奔主题、简洁专业（中文回复）；能调工具核实的数据绝不编造路径、表名或数值。",
            "4. 写回/修改公式前，推荐先用 formula_validate_formula 校核、formula_preview_formula 只读试算；若用户仅想先看草稿，可调用 formula_propose_editor_draft 生成一键填入编辑器卡片。",
            "",
            "【当前工作台实时上下文】",
            f"- 工作根目录: {self.engine.workspace_root}",
            f"- 全站公式概况: 总计 {kpi.get('total', 0)} 条，启用 {kpi.get('enabled', 0)} 条，正常 {kpi.get('ok', 0)}，异常 {kpi.get('error', 0)}，慢计算告警 {kpi.get('slow_formulas', 0)}",
            f"- 当前用户角色: {role}（{'可编辑，写/高危操作受 Harness 审批门控保护' if can_edit else '只读值班锁，严禁执行任何写/控机工具，仅可查询、诊断与生成草稿'}）",
        ]
        view = ui_context.get("view")
        if view:
            lines.append(f"- 当前前端视图: {view}")
        sel_id = ui_context.get("selected_formula_id")
        if sel_id:
            f = self.engine.get_formula(int(sel_id))
            if f:
                rt = f.get("runtime") or {}
                lines.append(
                    f"- 当前选中公式: id={f['id']}, code={f['code']}, name={f['name']}, enabled={f['enabled']}, "
                    f"order={f['compute_order']}, status={rt.get('status', 'idle')}, error={rt.get('error_message') or '无'}"
                )
        draft_code = ui_context.get("draft_code")
        if draft_code:
            lines.append(f"- 编辑器当前草稿代码:\n```python\n{str(draft_code)[:1500]}\n```")
        return "\n".join(lines)

    def _needs_approval(self, risk_level: str, approval_mode: str) -> bool:
        if risk_level == "read":
            return False
        if approval_mode == "auto":
            return False
        if approval_mode == "high_only":
            return risk_level in ("high_write", "high_control")
        return risk_level in ("write", "high_write", "high_control")

    def _build_llm_messages_from_session(
        self, session_id: str, system_prompt: str, *, include_reasoning: bool
    ) -> list[dict[str, Any]]:
        msgs: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        history = self.engine.store.list_ai_messages(session_id, limit=60)
        # 仅保留最近 30 条消息防止上下文膨胀
        for m in history[-30:]:
            role = m["role"]
            if role == "user":
                msgs.append({"role": "user", "content": m["content"]})
            elif role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": m["content"] or ""}
                if m.get("tool_calls"):
                    entry["tool_calls"] = m["tool_calls"]
                if include_reasoning and m.get("reasoning"):
                    entry["reasoning_content"] = m["reasoning"]
                msgs.append(entry)
            elif role == "tool":
                msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": m["tool_call_id"],
                        "content": m["content"],
                    }
                )
        return msgs

    def _record_ai_audit(
        self,
        *,
        actor: str,
        role: str,
        tool_name: str,
        args: dict[str, Any],
        status: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        try:
            self.engine.store.record_audit(
                actor=f"ai_assistant:{actor}",
                role=role,
                action=f"ai.{tool_name}",
                target_type="ai_tool",
                target_name=str(args.get("code") or args.get("formula_id") or tool_name),
                detail=detail or {"args": args},
                status=status,
                client_ip="ai_harness",
            )
        except Exception:
            pass

    async def _execute_tool_call(
        self,
        tc: dict[str, Any],
        *,
        session_id: str,
        turn_id: str = "",
        actor: str,
        role: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """在线程池中安全执行单个工具调用并落库 tool 消息与审计。"""
        tc_id = tc["id"]
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "")
        raw_args = fn.get("arguments") or "{}"
        try:
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            if not isinstance(parsed_args, dict):
                parsed_args = {}
        except Exception:
            parsed_args = {}

        spec = self.registry.get(name)
        t0 = time.perf_counter()
        if spec is None:
            err_payload = {"ok": False, "error": f"未知工具: {name}"}
            out_str = _truncate_json(err_payload)
            self.engine.store.append_ai_message(
                session_id,
                role="tool",
                content=out_str,
                tool_call_id=tc_id,
                tool_name=name,
                meta={"status": "error", "risk_level": "read"},
                turn_id=turn_id,
            )
            return (
                {"role": "tool", "tool_call_id": tc_id, "content": out_str},
                {
                    "type": "tool_result",
                    "tool_call_id": tc_id,
                    "name": name,
                    "title": name,
                    "risk_level": "read",
                    "status": "error",
                    "duration_ms": 0.0,
                    "summary": f"未知工具: {name}",
                    "result": err_payload,
                },
            )

        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(self._tool_executor, spec.handler, parsed_args)
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            out_str = _truncate_json(result)
            if spec.risk_level != "read":
                self._record_ai_audit(
                    actor=actor,
                    role=role,
                    tool_name=name,
                    args=parsed_args,
                    status="ok",
                    detail={"args": parsed_args, "duration_ms": ms},
                )
            self.engine.store.append_ai_message(
                session_id,
                role="tool",
                content=out_str,
                tool_call_id=tc_id,
                tool_name=name,
                meta={"status": "ok", "risk_level": spec.risk_level, "duration_ms": ms},
                turn_id=turn_id,
            )
            ev: dict[str, Any] = {
                "type": "tool_result",
                "tool_call_id": tc_id,
                "name": name,
                "title": spec.title,
                "risk_level": spec.risk_level,
                "status": "ok",
                "duration_ms": ms,
                "arguments": parsed_args,
                "refresh_hint": spec.refresh_hint,
                "result": result if len(out_str) < 2500 else {"preview": out_str[:1200]},
            }
            if isinstance(result, dict) and result.get("draft_proposal"):
                ev["draft_proposal"] = result
            return {"role": "tool", "tool_call_id": tc_id, "content": out_str}, ev
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            err_payload = {"ok": False, "error": str(exc)}
            out_str = _truncate_json(err_payload)
            if spec.risk_level != "read":
                self._record_ai_audit(
                    actor=actor,
                    role=role,
                    tool_name=name,
                    args=parsed_args,
                    status="failed",
                    detail={"args": parsed_args, "error": str(exc)},
                )
            self.engine.store.append_ai_message(
                session_id,
                role="tool",
                content=out_str,
                tool_call_id=tc_id,
                tool_name=name,
                meta={"status": "error", "risk_level": spec.risk_level, "duration_ms": ms},
                turn_id=turn_id,
            )
            return (
                {"role": "tool", "tool_call_id": tc_id, "content": out_str},
                {
                    "type": "tool_result",
                    "tool_call_id": tc_id,
                    "name": name,
                    "title": spec.title,
                    "risk_level": spec.risk_level,
                    "status": "error",
                    "duration_ms": ms,
                    "arguments": parsed_args,
                    "summary": str(exc),
                    "result": err_payload,
                },
            )

    # -------------------- ReAct 主循环（流式 SSE 事件产出 + 运行中 Steer 消费） --------------------

    def _consume_steers_into_messages(
        self,
        *,
        run_id: str,
        session_id: str,
        turn_id: str,
        llm_messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """弹出该 run_id 的待处理插入指令，持久化并追加至推理上下文。"""
        steers = self._pop_run_steers(run_id)
        events: list[dict[str, Any]] = []
        for s in steers:
            self.engine.store.append_ai_message(
                session_id,
                role="user",
                content=s,
                meta={"is_steer": True, "run_id": run_id},
                turn_id=turn_id,
            )
            llm_messages.append(
                {
                    "role": "user",
                    "content": f"【用户在当前任务执行中途插入的补充/修正指令，请立刻结合该要求调整后续步骤与最终回复】\n{s}",
                }
            )
            events.append(
                {
                    "type": "steer_applied",
                    "run_id": run_id,
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "text": s,
                }
            )
        return events

    async def _run_react_loop(
        self,
        *,
        run_id: str,
        owner_id: str,
        session_id: str,
        turn_id: str,
        llm_messages: list[dict[str, Any]],
        api_key: str,
        base_url: str,
        model: str,
        temperature: float,
        max_steps: int,
        start_step: int,
        approval_mode: str,
        ui_context: dict[str, Any],
        actor: str,
        role: str,
        can_edit: bool,
    ) -> AsyncIterator[dict[str, Any]]:
        openai_tools = self.registry.openai_tools()
        recent_signatures: list[str] = []

        step = start_step
        effective_limit = max_steps
        while step <= effective_limit:
            # 每步开始前消费可能已排队插入的修正指令
            for sev in self._consume_steers_into_messages(
                run_id=run_id, session_id=session_id, turn_id=turn_id, llm_messages=llm_messages
            ):
                yield sev

            yield {
                "type": "step",
                "run_id": run_id,
                "turn_id": turn_id,
                "step": step,
                "max_steps": effective_limit,
            }
            turn_content = ""
            turn_reasoning = ""
            turn_calls: list[dict[str, Any]] = []

            try:
                async for ev in self.llm.stream_chat(
                    messages=llm_messages,
                    tools=openai_tools,
                    api_key=api_key,
                    base_url=base_url,
                    model=model,
                    temperature=temperature,
                ):
                    if ev["type"] == "reasoning_delta":
                        yield ev
                    elif ev["type"] == "content_delta":
                        yield ev
                    elif ev["type"] == "turn_complete":
                        turn_content = ev["content"]
                        turn_reasoning = ev["reasoning"]
                        turn_calls = ev["tool_calls"]
            except Exception as exc:
                self.engine.store.append_ai_message(
                    session_id,
                    role="assistant",
                    content=str(exc),
                    meta={"step": step, "model": model, "status": "error"},
                    turn_id=turn_id,
                )
                yield {"type": "error", "run_id": run_id, "turn_id": turn_id, "message": str(exc)}
                return

            # 持久化本轮 assistant 回复
            self.engine.store.append_ai_message(
                session_id,
                role="assistant",
                content=turn_content,
                reasoning=turn_reasoning,
                tool_calls=turn_calls,
                meta={"step": step, "model": model},
                turn_id=turn_id,
            )
            assistant_msg: dict[str, Any] = {"role": "assistant", "content": turn_content or ""}
            if turn_calls:
                assistant_msg["tool_calls"] = turn_calls
            if model == "deepseek-reasoner" and turn_reasoning:
                assistant_msg["reasoning_content"] = turn_reasoning
            llm_messages.append(assistant_msg)

            # 无工具调用 -> 先检查流式生成期间是否插入了修正指令
            if not turn_calls:
                late_steers = self._consume_steers_into_messages(
                    run_id=run_id, session_id=session_id, turn_id=turn_id, llm_messages=llm_messages
                )
                if late_steers:
                    for sev in late_steers:
                        yield sev
                    if step >= effective_limit:
                        effective_limit = min(max_steps + 2, step + 1)
                    step += 1
                    continue
                yield {
                    "type": "done",
                    "run_id": run_id,
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "steps_used": step,
                }
                return

            # 逐个校验并执行本轮工具调用
            for idx, tc in enumerate(turn_calls):
                fn = tc.get("function") or {}
                tname = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                spec = self.registry.get(tname)
                sig = f"{tname}:{raw_args}"

                # 1. 循环调用防失控护栏
                if recent_signatures.count(sig) >= 2:
                    msg_txt = json.dumps(
                        {"ok": False, "error": "Harness 防循环护栏：检测到连续重复调用相同参数，请直接综合已有结果回答用户。"},
                        ensure_ascii=False,
                    )
                    self.engine.store.append_ai_message(
                        session_id,
                        role="tool",
                        content=msg_txt,
                        tool_call_id=tc["id"],
                        tool_name=tname,
                        meta={"status": "blocked", "risk_level": spec.risk_level if spec else "read"},
                        turn_id=turn_id,
                    )
                    llm_messages.append({"role": "tool", "tool_call_id": tc["id"], "content": msg_txt})
                    yield {
                        "type": "tool_result",
                        "tool_call_id": tc["id"],
                        "name": tname,
                        "title": spec.title if spec else tname,
                        "risk_level": spec.risk_level if spec else "read",
                        "status": "blocked",
                        "summary": "防重复循环调用已拦截",
                    }
                    continue
                recent_signatures.append(sig)

                # 2. 只读值班锁硬拦截写/控机工具
                if spec is not None and spec.risk_level != "read" and not can_edit:
                    deny_payload = {
                        "ok": False,
                        "denied": True,
                        "error": "当前工作台处于只读值班锁定模式（viewer），禁止执行任何写/控机操作。请改用只读工具或 formula_propose_editor_draft 提供草稿。",
                    }
                    deny_txt = json.dumps(deny_payload, ensure_ascii=False)
                    self.engine.store.append_ai_message(
                        session_id,
                        role="tool",
                        content=deny_txt,
                        tool_call_id=tc["id"],
                        tool_name=tname,
                        meta={"status": "denied_readonly", "risk_level": spec.risk_level},
                        turn_id=turn_id,
                    )
                    llm_messages.append({"role": "tool", "tool_call_id": tc["id"], "content": deny_txt})
                    yield {
                        "type": "tool_result",
                        "tool_call_id": tc["id"],
                        "name": tname,
                        "title": spec.title,
                        "risk_level": spec.risk_level,
                        "status": "denied_readonly",
                        "summary": "只读值班模式已拦截写操作",
                        "result": deny_payload,
                    }
                    continue

                # 3. 人工审批门控：遇到需审批的工具，暂停并向前端下发审批单
                if spec is not None and self._needs_approval(spec.risk_level, approval_mode):
                    approval_id = f"apr_{uuid.uuid4().hex[:12]}"
                    to_approve = [tc]
                    remaining = turn_calls[idx + 1 :]
                    pending_obj = PendingApproval(
                        approval_id=approval_id,
                        owner_id=owner_id,
                        session_id=session_id,
                        turn_id=turn_id,
                        model=model,
                        temperature=temperature,
                        max_steps=max_steps,
                        current_step=step,
                        approval_mode=approval_mode,
                        ui_context=ui_context,
                        actor=actor,
                        role=role,
                        can_edit=can_edit,
                        llm_messages=llm_messages,
                        pending_calls=to_approve,
                        remaining_calls=remaining,
                    )
                    with self._lock:
                        cutoff = time.time() - 1800
                        for k in list(self._pending.keys()):
                            if self._pending[k].created_at < cutoff:
                                del self._pending[k]
                        self._pending[approval_id] = pending_obj

                    try:
                        parsed_preview = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except Exception:
                        parsed_preview = {"raw": str(raw_args)}

                    yield {
                        "type": "approval_required",
                        "approval_id": approval_id,
                        "run_id": run_id,
                        "session_id": session_id,
                        "turn_id": turn_id,
                        "tool": {
                            "tool_call_id": tc["id"],
                            "name": spec.name,
                            "title": spec.title,
                            "risk_level": spec.risk_level,
                            "arguments": parsed_preview,
                        },
                    }
                    return

                # 4. 自动执行工具
                try:
                    args_preview = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except Exception:
                    args_preview = {}
                yield {
                    "type": "tool_start",
                    "tool_call_id": tc["id"],
                    "name": tname,
                    "title": spec.title if spec else tname,
                    "risk_level": spec.risk_level if spec else "read",
                    "arguments": args_preview,
                }
                tool_msg, tool_ev = await self._execute_tool_call(
                    tc, session_id=session_id, turn_id=turn_id, actor=actor, role=role
                )
                llm_messages.append(tool_msg)
                yield tool_ev
                if tool_ev.get("status") == "ok" and tool_ev.get("refresh_hint") not in (None, "none"):
                    yield {"type": "ui_refresh", "scope": tool_ev["refresh_hint"]}

            step += 1

        yield {
            "type": "content_delta",
            "delta": f"\n\n> 已达到单轮最大自主工具步数上限（{effective_limit} 步），以上为当前收集到的阶段结果。",
        }
        yield {
            "type": "done",
            "run_id": run_id,
            "session_id": session_id,
            "turn_id": turn_id,
            "steps_used": effective_limit,
        }

    async def chat_stream(
        self,
        *,
        message: str,
        session_id: str | None = None,
        model_override: str | None = None,
        ui_context: dict[str, Any] | None = None,
        actor: str = "engineer",
        role: str = "engineer",
        can_edit: bool = True,
        owner_id: str = "default",
        turn_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """发起一轮流式 AI 助手对话（按 owner_id + run_id 独立并发隔离）。"""
        user_text = (message or "").strip()
        if not user_text:
            yield {"type": "error", "message": "请输入提问内容"}
            return

        oid = (owner_id or "default").strip()[:96] or "default"
        eff = self.get_effective_runtime_config()
        model = (
            model_override
            if model_override in SUPPORTED_DEEPSEEK_MODELS
            else eff["model"]
        )
        sid = (session_id or "").strip()
        sess = self.engine.store.get_ai_session(sid, owner_id=oid) if sid else None
        if sess is None:
            # 传入的 session_id 不存在或属于其他用户时，自动为当前用户开辟新会话，严防串台
            sid = sid if (sid and self.engine.store.get_ai_session(sid) is None) else f"ai_{uuid.uuid4().hex[:12]}"
            title = user_text.replace("\n", " ").strip()[:28] or "新会话"
            sess = self.engine.store.create_ai_session(sid, title=title, model=model, owner_id=oid)
        else:
            if sess["title"] == "新会话":
                self.engine.store.update_ai_session(
                    sid, title=user_text.replace("\n", " ")[:28], model=model, owner_id=oid
                )
            else:
                self.engine.store.update_ai_session(sid, model=model, owner_id=oid)

        run_id = f"run_{uuid.uuid4().hex[:12]}"
        tid = (turn_id or "").strip()[:64] or f"turn_{uuid.uuid4().hex[:12]}"

        with self._lock:
            if len(self._active_runs) >= MAX_CONCURRENT_RUNS:
                yield {
                    "type": "error",
                    "message": f"当前并发 AI 会话已达上限（{MAX_CONCURRENT_RUNS} 路），请稍后再试。",
                }
                return
            self._active_runs[run_id] = ActiveRun(
                run_id=run_id, owner_id=oid, session_id=sid, turn_id=tid
            )
            active_cnt = len(self._active_runs)

        try:
            ctx = ui_context or {}
            self.engine.store.append_ai_message(
                sid, role="user", content=user_text, meta={"ui_context": ctx, "run_id": run_id}, turn_id=tid
            )
            yield {
                "type": "session",
                "run_id": run_id,
                "turn_id": tid,
                "session_id": sid,
                "owner_id": oid,
                "title": sess["title"],
                "model": model,
                "active_runs": active_cnt,
            }

            system_prompt = self._build_system_prompt(ctx, role=role, can_edit=can_edit)
            llm_messages = self._build_llm_messages_from_session(
                sid, system_prompt, include_reasoning=(model == "deepseek-reasoner")
            )

            async for ev in self._run_react_loop(
                run_id=run_id,
                owner_id=oid,
                session_id=sid,
                turn_id=tid,
                llm_messages=llm_messages,
                api_key=eff["api_key"],
                base_url=eff["base_url"],
                model=model,
                temperature=eff["temperature"],
                max_steps=eff["max_steps"],
                start_step=1,
                approval_mode=eff["approval_mode"],
                ui_context=ctx,
                actor=actor,
                role=role,
                can_edit=can_edit,
            ):
                yield ev
        finally:
            with self._lock:
                self._active_runs.pop(run_id, None)

    async def resolve_approval_stream(
        self,
        *,
        approval_id: str,
        approved: bool,
        actor: str = "engineer",
        role: str = "engineer",
        can_edit: bool = True,
        owner_id: str = "default",
    ) -> AsyncIterator[dict[str, Any]]:
        """工程师批准或拒绝挂起的高危动作后，续跑 Harness ReAct 闭环（强校验 owner_id 归属）。"""
        oid = (owner_id or "default").strip()[:96] or "default"
        with self._lock:
            pending = self._pending.get(approval_id)
            if pending is None:
                yield {"type": "error", "message": "该审批请求不存在或已超时处理"}
                return
            if pending.owner_id != oid:
                yield {"type": "error", "message": "无权审批其他终端发起的挂起请求"}
                return
            self._pending.pop(approval_id, None)

        if approved and not can_edit:
            yield {"type": "error", "message": "当前为只读值班模式，无法批准写/控机操作"}
            return

        eff = self.get_effective_runtime_config()
        llm_messages = pending.llm_messages
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        tid = pending.turn_id

        with self._lock:
            self._active_runs[run_id] = ActiveRun(
                run_id=run_id, owner_id=oid, session_id=pending.session_id, turn_id=tid
            )

        try:
            yield {
                "type": "session",
                "run_id": run_id,
                "turn_id": tid,
                "session_id": pending.session_id,
                "owner_id": oid,
                "model": pending.model,
            }

            # 1. 处理本审批项
            for tc in pending.pending_calls:
                fn = tc.get("function") or {}
                tname = str(fn.get("name") or "")
                spec = self.registry.get(tname)
                if approved:
                    yield {
                        "type": "tool_start",
                        "tool_call_id": tc["id"],
                        "name": tname,
                        "title": spec.title if spec else tname,
                        "risk_level": spec.risk_level if spec else "write",
                        "approved": True,
                    }
                    tool_msg, tool_ev = await self._execute_tool_call(
                        tc, session_id=pending.session_id, turn_id=tid, actor=actor, role=role
                    )
                    llm_messages.append(tool_msg)
                    yield tool_ev
                    if tool_ev.get("status") == "ok" and tool_ev.get("refresh_hint") not in (None, "none"):
                        yield {"type": "ui_refresh", "scope": tool_ev["refresh_hint"]}
                else:
                    rej_payload = {"ok": False, "rejected_by_user": True, "message": "用户拒绝了本次操作，请勿重试相同写入，改用建议方案回复。"}
                    rej_txt = json.dumps(rej_payload, ensure_ascii=False)
                    self.engine.store.append_ai_message(
                        pending.session_id,
                        role="tool",
                        content=rej_txt,
                        tool_call_id=tc["id"],
                        tool_name=tname,
                        meta={"status": "rejected"},
                        turn_id=tid,
                    )
                    llm_messages.append({"role": "tool", "tool_call_id": tc["id"], "content": rej_txt})
                    yield {
                        "type": "tool_result",
                        "tool_call_id": tc["id"],
                        "name": tname,
                        "title": spec.title if spec else tname,
                        "risk_level": spec.risk_level if spec else "write",
                        "status": "rejected",
                        "summary": "工程师已拒绝执行",
                        "result": rej_payload,
                    }

            # 2. 若同轮还有剩余未执行的 tool_calls，依次处理
            for idx, tc in enumerate(pending.remaining_calls):
                fn = tc.get("function") or {}
                tname = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                spec = self.registry.get(tname)
                if spec is not None and self._needs_approval(spec.risk_level, pending.approval_mode):
                    next_aid = f"apr_{uuid.uuid4().hex[:12]}"
                    next_pending = PendingApproval(
                        approval_id=next_aid,
                        owner_id=oid,
                        session_id=pending.session_id,
                        turn_id=tid,
                        model=pending.model,
                        temperature=pending.temperature,
                        max_steps=pending.max_steps,
                        current_step=pending.current_step,
                        approval_mode=pending.approval_mode,
                        ui_context=pending.ui_context,
                        actor=actor,
                        role=role,
                        can_edit=can_edit,
                        llm_messages=llm_messages,
                        pending_calls=[tc],
                        remaining_calls=pending.remaining_calls[idx + 1 :],
                    )
                    with self._lock:
                        self._pending[next_aid] = next_pending
                    try:
                        parsed_preview = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except Exception:
                        parsed_preview = {"raw": str(raw_args)}
                    yield {
                        "type": "approval_required",
                        "approval_id": next_aid,
                        "run_id": run_id,
                        "session_id": pending.session_id,
                        "turn_id": tid,
                        "tool": {
                            "tool_call_id": tc["id"],
                            "name": spec.name,
                            "title": spec.title,
                            "risk_level": spec.risk_level,
                            "arguments": parsed_preview,
                        },
                    }
                    return

                tool_msg, tool_ev = await self._execute_tool_call(
                    tc, session_id=pending.session_id, turn_id=tid, actor=actor, role=role
                )
                llm_messages.append(tool_msg)
                yield tool_ev
                if tool_ev.get("status") == "ok" and tool_ev.get("refresh_hint") not in (None, "none"):
                    yield {"type": "ui_refresh", "scope": tool_ev["refresh_hint"]}

            # 3. 续跑后续 ReAct 推理轮次
            async for ev in self._run_react_loop(
                run_id=run_id,
                owner_id=oid,
                session_id=pending.session_id,
                turn_id=tid,
                llm_messages=llm_messages,
                api_key=eff["api_key"],
                base_url=eff["base_url"],
                model=pending.model,
                temperature=pending.temperature,
                max_steps=pending.max_steps,
                start_step=pending.current_step + 1,
                approval_mode=pending.approval_mode,
                ui_context=pending.ui_context,
                actor=actor,
                role=role,
                can_edit=can_edit,
            ):
                yield ev
        finally:
            with self._lock:
                self._active_runs.pop(run_id, None)
