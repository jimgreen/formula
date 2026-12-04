"""DeepSeek + Agent Harness AI 助手端到端集成测试。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from formula.ai_harness import DeepSeekClient
from formula.app import create_app


class ScriptedMockDeepSeek(DeepSeekClient):
    """按脚本顺序吐出流式事件的可控 DeepSeek 替身客户端。"""

    def __init__(self, turns: list[list[dict[str, Any]]]) -> None:
        self._turns = list(turns)
        self.received_messages: list[list[dict[str, Any]]] = []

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
        self.received_messages.append(messages)
        events = self._turns.pop(0) if self._turns else [
            {"type": "content_delta", "delta": "已完成。"},
            {"type": "turn_complete", "content": "已完成。", "reasoning": "", "tool_calls": [], "usage": {}},
        ]
        for ev in events:
            yield ev

    async def test_connection(self, *, api_key: str, base_url: str, model: str) -> dict[str, Any]:
        return {"ok": True, "model": model, "latency_ms": 12.3, "reply": "OK"}


def _make_ai_app(tmp_path: Path, mock_llm: ScriptedMockDeepSeek):
    ws = tmp_path / "ws"
    db_dir = ws / "scada"
    db_dir.mkdir(parents=True, exist_ok=True)
    demo_db = db_dir / "analog.db"
    conn = sqlite3.connect(demo_db)
    conn.execute("CREATE TABLE bus (id INTEGER PRIMARY KEY, name TEXT, p REAL, q REAL, s REAL)")
    conn.execute("INSERT INTO bus VALUES (1, 'B1', 30.0, 40.0, 0.0)")
    conn.commit()
    conn.close()

    app = create_app(
        formula_db=tmp_path / "formula.db",
        workspace_root=ws,
        enable_scheduler=False,
        enable_mcp=False,
    )
    app.state.ai_harness.llm = mock_llm
    app.state.ai_harness.update_config({"api_key": "sk-test-1234567890abcdef"})
    return app


def _parse_sse_events(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        data_lines = [
            ln[5:].strip()
            for ln in block.splitlines()
            if ln.startswith("data:")
        ]
        if data_lines:
            out.append(json.loads("\n".join(data_lines)))
    return out


def test_ai_config_masking_and_sessions(tmp_path: Path):
    """验证 AI 配置持久化脱敏、连通测试、会话 CRUD 及只读值班锁保护。"""
    app = _make_ai_app(tmp_path, ScriptedMockDeepSeek([]))

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            cfg = (await client.get("/api/ai/config")).json()
            assert cfg["has_api_key"] is True
            assert "****" in cfg["api_key_masked"]
            assert "1234567890" not in cfg["api_key_masked"]

            # 保存时传入掩码不应覆盖真实 Key
            r_put = await client.put(
                "/api/ai/config",
                json={
                    "api_key": cfg["api_key_masked"],
                    "model": "deepseek-reasoner",
                    "approval_mode": "high_only",
                    "max_steps": 6,
                },
            )
            assert r_put.status_code == 200
            saved = r_put.json()
            assert saved["model"] == "deepseek-reasoner"
            assert saved["approval_mode"] == "high_only"
            assert saved["has_api_key"] is True

            r_test = await client.post("/api/ai/test", json={"model": "deepseek-chat"})
            assert r_test.status_code == 200 and r_test.json()["ok"] is True

            # 会话新建 -> 列出 -> 删除
            s = (await client.post("/api/ai/sessions", json={"title": "巡检会话"})).json()
            sid = s["session_id"]
            listed = (await client.get("/api/ai/sessions")).json()["items"]
            assert any(x["session_id"] == sid for x in listed)
            assert (await client.delete(f"/api/ai/sessions/{sid}")).json()["deleted"] is True

            # 只读值班模式下禁止修改 AI 配置
            await client.post("/api/auth/lock-viewer")
            r_deny = await client.put("/api/ai/config", json={"model": "deepseek-chat"})
            assert r_deny.status_code == 403

    asyncio.run(_run())


def test_ai_harness_react_readonly_tools_and_draft_proposal(tmp_path: Path):
    """验证多步自主 ReAct 只读工具调用、草稿提案卡片与 DeepSeek R1 思考链流式推送。"""
    turns = [
        [
            {"type": "reasoning_delta", "delta": "先扫描数据库，再给出草稿提案。"},
            {
                "type": "turn_complete",
                "content": "",
                "reasoning": "先扫描数据库，再给出草稿提案。",
                "tool_calls": [
                    {
                        "id": "call_db_1",
                        "type": "function",
                        "function": {"name": "formula_list_databases", "arguments": "{}"},
                    },
                    {
                        "id": "call_draft_1",
                        "type": "function",
                        "function": {
                            "name": "formula_propose_editor_draft",
                            "arguments": json.dumps(
                                {
                                    "title": "视在功率草稿",
                                    "formula_string": "import math\ns = [math.hypot(p[0], q[0])]",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                ],
                "usage": {},
            },
        ],
        [
            {"type": "content_delta", "delta": "已扫描到 `scada/analog.db` 并生成视在功率草稿。"},
            {
                "type": "turn_complete",
                "content": "已扫描到 `scada/analog.db` 并生成视在功率草稿。",
                "reasoning": "",
                "tool_calls": [],
                "usage": {},
            },
        ],
    ]
    mock_llm = ScriptedMockDeepSeek(turns)
    app = _make_ai_app(tmp_path, mock_llm)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/ai/chat/stream",
                json={
                    "message": "查一下有哪些库并给我一段视在功率草稿",
                    "model": "deepseek-reasoner",
                    "ui_context": {"view": "definitions"},
                },
            )
            assert resp.status_code == 200
            events = _parse_sse_events(resp.text)
            types = [e["type"] for e in events]
            assert "session" in types
            assert "reasoning_delta" in types
            assert "tool_result" in types
            assert "content_delta" in types
            assert "done" in types

            draft_evs = [e for e in events if e.get("draft_proposal")]
            assert len(draft_evs) == 1
            assert "math.hypot" in draft_evs[0]["draft_proposal"]["formula_string"]

            sid = next(e["session_id"] for e in events if e["type"] == "session")
            msgs = (await client.get(f"/api/ai/sessions/{sid}/messages")).json()["items"]
            assert any(m["role"] == "tool" and m["tool_name"] == "formula_list_databases" for m in msgs)

    asyncio.run(_run())


def test_ai_harness_approval_gate_and_audit(tmp_path: Path):
    """验证写操作人工审批门控（暂停 -> 批准续跑 -> 落库 -> 联动刷新 -> 审计）与拒绝分支。"""
    turns = [
        # 场景 A：AI 请求建公式 -> 触发审批暂停
        [
            {
                "type": "turn_complete",
                "content": "",
                "reasoning": "",
                "tool_calls": [
                    {
                        "id": "call_create_1",
                        "type": "function",
                        "function": {
                            "name": "formula_create_formula",
                            "arguments": json.dumps(
                                {
                                    "code": "AI_BUS_S",
                                    "name": "AI新建视在功率",
                                    "formula_string": "import math\ns = [math.hypot(p[0], q[0])]",
                                },
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
                "usage": {},
            }
        ],
        # 批准后续跑的最终总结
        [
            {"type": "content_delta", "delta": "公式 AI_BUS_S 已成功创建。"},
            {
                "type": "turn_complete",
                "content": "公式 AI_BUS_S 已成功创建。",
                "reasoning": "",
                "tool_calls": [],
                "usage": {},
            },
        ],
        # 场景 B：AI 请求删除公式 -> 触发审批 -> 用户拒绝
        [
            {
                "type": "turn_complete",
                "content": "",
                "reasoning": "",
                "tool_calls": [
                    {
                        "id": "call_del_1",
                        "type": "function",
                        "function": {
                            "name": "formula_delete_formula",
                            "arguments": json.dumps({"code": "AI_BUS_S"}),
                        },
                    }
                ],
                "usage": {},
            }
        ],
        [
            {"type": "content_delta", "delta": "已按您的决定取消删除。"},
            {
                "type": "turn_complete",
                "content": "已按您的决定取消删除。",
                "reasoning": "",
                "tool_calls": [],
                "usage": {},
            },
        ],
    ]
    app = _make_ai_app(tmp_path, ScriptedMockDeepSeek(turns))

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. 触发建公式 -> 暂停等待审批，此时尚未落库
            r1 = await client.post(
                "/api/ai/chat/stream", json={"message": "帮我创建 AI_BUS_S 公式"}
            )
            evs1 = _parse_sse_events(r1.text)
            apr = next(e for e in evs1 if e["type"] == "approval_required")
            assert apr["tool"]["name"] == "formula_create_formula"
            assert apr["tool"]["risk_level"] == "write"
            assert app.state.engine.get_formula_by_code("AI_BUS_S") is None

            # 2. 批准执行 -> 落库 + 推送 ui_refresh + 续跑回复 + 写审计日志
            r2 = await client.post(
                f"/api/ai/approvals/{apr['approval_id']}/resolve",
                json={"approved": True},
            )
            evs2 = _parse_sse_events(r2.text)
            assert any(e["type"] == "ui_refresh" and e["scope"] == "definitions" for e in evs2)
            assert any(e["type"] == "done" for e in evs2)
            assert app.state.engine.get_formula_by_code("AI_BUS_S") is not None

            logs = (await client.get("/api/audit/logs", params={"actor": "ai_assistant:engineer"})).json()["items"]
            assert any(it["action"] == "ai.formula_create_formula" and it["status"] == "ok" for it in logs)

            # 3. 触发删除 -> 拒绝 -> 公式仍存在
            r3 = await client.post("/api/ai/chat/stream", json={"message": "删除 AI_BUS_S"})
            evs3 = _parse_sse_events(r3.text)
            apr_del = next(e for e in evs3 if e["type"] == "approval_required")
            assert apr_del["tool"]["risk_level"] == "high_write"

            r4 = await client.post(
                f"/api/ai/approvals/{apr_del['approval_id']}/resolve",
                json={"approved": False},
            )
            evs4 = _parse_sse_events(r4.text)
            assert any(e["type"] == "tool_result" and e["status"] == "rejected" for e in evs4)
            assert app.state.engine.get_formula_by_code("AI_BUS_S") is not None

    asyncio.run(_run())


def test_ai_harness_readonly_viewer_blocks_writes(tmp_path: Path):
    """验证只读值班锁下 Harness 直接硬拦截所有写/控机工具，不产生审批单也不改库。"""
    turns = [
        [
            {
                "type": "turn_complete",
                "content": "",
                "reasoning": "",
                "tool_calls": [
                    {
                        "id": "call_ro_deny",
                        "type": "function",
                        "function": {
                            "name": "formula_create_formula",
                            "arguments": json.dumps(
                                {"code": "RO_BLOCK", "name": "应被拦截", "formula_string": "y = [1.0]"}
                            ),
                        },
                    }
                ],
                "usage": {},
            }
        ],
        [
            {"type": "content_delta", "delta": "当前为只读值班锁，无法直接建公式。"},
            {
                "type": "turn_complete",
                "content": "当前为只读值班锁，无法直接建公式。",
                "reasoning": "",
                "tool_calls": [],
                "usage": {},
            },
        ],
    ]
    app = _make_ai_app(tmp_path, ScriptedMockDeepSeek(turns))

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post("/api/auth/lock-viewer")
            resp = await client.post("/api/ai/chat/stream", json={"message": "帮我新建一条公式"})
            evs = _parse_sse_events(resp.text)
            assert not any(e["type"] == "approval_required" for e in evs)
            assert any(e["type"] == "tool_result" and e["status"] == "denied_readonly" for e in evs)
            assert app.state.engine.get_formula_by_code("RO_BLOCK") is None

    asyncio.run(_run())
