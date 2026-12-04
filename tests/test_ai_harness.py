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


class SlowSteerMockDeepSeek(DeepSeekClient):
    """支持模拟流式同步屏障、检测运行中插入指令（steer）与 60 路同时活跃并发的替身客户端。"""

    def __init__(self, *, hold_event: asyncio.Event | None = None, delay_sec: float = 0.01) -> None:
        super().__init__()
        self.hold_event = hold_event
        self.delay_sec = delay_sec
        self.entered_count = 0
        self.all_entered = asyncio.Event()
        self.expected_parallel = 0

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
        user_msgs = [m["content"] for m in messages if m.get("role") == "user"]
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        first_prompt = user_msgs[0] if user_msgs else ""
        has_steer = any("补充/修正指令" in m for m in user_msgs)

        if not tool_msgs:
            self.entered_count += 1
            if self.expected_parallel > 0 and self.entered_count >= self.expected_parallel:
                self.all_entered.set()
            if self.hold_event is not None:
                await self.hold_event.wait()
            elif self.delay_sec > 0:
                await asyncio.sleep(self.delay_sec)
            yield {
                "type": "turn_complete",
                "content": "",
                "reasoning": "",
                "tool_calls": [
                    {
                        "id": f"call_list_{abs(hash(first_prompt)) % 100000}",
                        "type": "function",
                        "function": {"name": "formula_list_databases", "arguments": "{}"},
                    }
                ],
                "usage": {},
            }
            return

        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        steer_tail = f" | STEER_ACK:{user_msgs[-1].splitlines()[-1]}" if has_steer else ""
        reply = f"REPLY[{first_prompt}]{steer_tail}"
        yield {"type": "content_delta", "delta": reply}
        yield {
            "type": "turn_complete",
            "content": reply,
            "reasoning": "",
            "tool_calls": [],
            "usage": {},
        }


def test_ai_turns_crud_and_steer_mid_run(tmp_path: Path):
    """验证历史指令轮次查询、运行中 Steer 实时插入（含跨用户 403 拦截）以及单条/清空删除。"""

    async def _run():
        hold = asyncio.Event()
        mock = SlowSteerMockDeepSeek(hold_event=hold, delay_sec=0.0)
        mock.expected_parallel = 1
        app = _make_ai_app(tmp_path, mock)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            headers_a = {"X-AI-Client-Id": "cli_alpha"}
            headers_b = {"X-AI-Client-Id": "cli_beta"}

            # 并发启动 A 的流式请求，待进入模型首轮后通过 HTTP 接口触发 Steer
            task_a = asyncio.create_task(
                client.post("/api/ai/chat/stream", headers=headers_a, json={"message": "任务A-巡检公式"})
            )
            await asyncio.wait_for(mock.all_entered.wait(), timeout=5.0)

            with app.state.ai_harness._lock:
                run_ids = list(app.state.ai_harness._active_runs.keys())
            assert len(run_ids) == 1
            rid = run_ids[0]

            # 跨用户 B 试图向 A 插入指令 -> 必须 403 拒绝
            r_forbid = await client.post(
                f"/api/ai/runs/{rid}/steer",
                headers=headers_b,
                json={"text": "越权注入"},
            )
            assert r_forbid.status_code == 403

            # 本人 A 插入修正指令 -> 必须成功注入
            r_ok = await client.post(
                f"/api/ai/runs/{rid}/steer",
                headers=headers_a,
                json={"text": "顺便重点看慢计算"},
            )
            assert r_ok.status_code == 200 and r_ok.json()["injected"] is True

            # 放行屏障，等待完整 SSE 结束
            hold.set()
            resp_a = await task_a
            assert resp_a.status_code == 200
            captured_events = _parse_sse_events(resp_a.text)

            assert any(e.get("type") == "steer_applied" and "慢计算" in e.get("text", "") for e in captured_events)
            full_text = "".join(e.get("delta", "") for e in captured_events if e.get("type") == "content_delta")
            assert "STEER_ACK:顺便重点看慢计算" in full_text

            # 再发第二条指令用于测试单条删除
            r2 = await client.post("/api/ai/chat/stream", headers=headers_a, json={"message": "任务A-第二条"})
            assert r2.status_code == 200

            # 查询 A 与 B 的历史指令：严格隔离
            turns_a = (await client.get("/api/ai/turns", headers=headers_a)).json()["items"]
            turns_b = (await client.get("/api/ai/turns", headers=headers_b)).json()["items"]
            assert len(turns_a) == 2
            assert len(turns_b) == 0
            t_steer = next(t for t in turns_a if t["prompt"] == "任务A-巡检公式")
            assert "顺便重点看慢计算" in t_steer["steers"]

            # B 试图删除 A 的轮次 -> 必须删 0 条
            r_b_del = await client.delete(f"/api/ai/turns/{t_steer['turn_id']}", headers=headers_b)
            assert r_b_del.json()["deleted"] == 0

            # A 删除自己单条轮次 -> 成功剩 1 条
            r_a_del = await client.delete(f"/api/ai/turns/{t_steer['turn_id']}", headers=headers_a)
            assert r_a_del.json()["deleted"] == 1
            turns_a2 = (await client.get("/api/ai/turns", headers=headers_a)).json()["items"]
            assert len(turns_a2) == 1

            # A 清空自身全部历史 -> 归零
            r_clr = await client.post("/api/ai/turns/delete", headers=headers_a, json={"clear_all": True})
            assert r_clr.status_code == 200
            assert len((await client.get("/api/ai/turns", headers=headers_a)).json()["items"]) == 0

    asyncio.run(_run())


def test_ai_60_concurrent_users_isolated_no_conflict(tmp_path: Path):
    """60 人同一时刻真正并发使用 AI 交互压测（远超 ≥50 人指标），验证峰值 60 活跃、零锁冲突、零串台。"""
    user_count = 60

    async def _run():
        hold = asyncio.Event()
        mock = SlowSteerMockDeepSeek(hold_event=hold, delay_sec=0.0)
        mock.expected_parallel = user_count
        app = _make_ai_app(tmp_path, mock)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. 同时发起 60 路独立用户请求，并用同步屏障强制 60 路同一瞬间全部处于运行中
            tasks = [
                asyncio.create_task(
                    client.post(
                        "/api/ai/chat/stream",
                        headers={"X-AI-Client-Id": f"cli_user_{idx:02d}"},
                        json={"message": f"用户{idx:02d}的独立巡检任务"},
                    )
                )
                for idx in range(user_count)
            ]
            await asyncio.wait_for(mock.all_entered.wait(), timeout=15.0)

            # 校验峰值活跃并发数确实达到 60 路且并发上限 ≥ 50
            rt_peak = (await client.get("/api/ai/runtime", headers={"X-AI-Client-Id": "cli_user_00"})).json()
            assert rt_peak["active_runs"] == user_count
            assert rt_peak["max_concurrent_runs"] >= 50

            # 2. 在 60 路同时运行期间，为前 20 位用户并发通过 HTTP 注入各自修正指令（Steer）
            with app.state.ai_harness._lock:
                run_by_owner = {r.owner_id: r.run_id for r in app.state.ai_harness._active_runs.values()}
            assert len(run_by_owner) == user_count

            steer_resps = await asyncio.gather(
                *[
                    client.post(
                        f"/api/ai/runs/{run_by_owner[f'cli_user_{idx:02d}']}/steer",
                        headers={"X-AI-Client-Id": f"cli_user_{idx:02d}"},
                        json={"text": f"用户{idx:02d}补充要求"},
                    )
                    for idx in range(20)
                ]
            )
            for r in steer_resps:
                assert r.status_code == 200 and r.json()["injected"] is True

            # 验证用户 00 试图向用户 01 的运行中流插入指令 -> 403 拒绝
            r_cross = await client.post(
                f"/api/ai/runs/{run_by_owner['cli_user_01']}/steer",
                headers={"X-AI-Client-Id": "cli_user_00"},
                json={"text": "跨用户越权插入"},
            )
            assert r_cross.status_code == 403

            # 3. 放行屏障，60 路并发执行工具、落库 SQLite 并完成各自 SSE 输出
            hold.set()
            resps = await asyncio.gather(*tasks)
            for idx, resp in enumerate(resps):
                assert resp.status_code == 200
                evs = _parse_sse_events(resp.text)
                assert any(e.get("type") == "done" for e in evs), f"user {idx} 未完成: {evs}"
                reply = "".join(e.get("delta", "") for e in evs if e.get("type") == "content_delta")
                prompt = f"用户{idx:02d}的独立巡检任务"
                assert f"REPLY[{prompt}]" in reply
                if idx < 20:
                    assert f"STEER_ACK:用户{idx:02d}补充要求" in reply

            # 4. 校验 60 位用户各自历史完全独立、零串台
            async def _verify_owner(idx: int):
                cid = f"cli_user_{idx:02d}"
                prompt = f"用户{idx:02d}的独立巡检任务"
                turns = (await client.get("/api/ai/turns", headers={"X-AI-Client-Id": cid})).json()["items"]
                assert len(turns) == 1
                assert turns[0]["prompt"] == prompt
                assert f"REPLY[{prompt}]" in turns[0]["reply"]
                if idx < 20:
                    assert f"用户{idx:02d}补充要求" in turns[0]["steers"]

            await asyncio.gather(*[_verify_owner(i) for i in range(user_count)])

            # 5. 前 10 位用户并发清空自己的历史，其余 50 位用户的历史必须 100% 完好无损
            await asyncio.gather(
                *[
                    client.post(
                        "/api/ai/turns/delete",
                        headers={"X-AI-Client-Id": f"cli_user_{i:02d}"},
                        json={"clear_all": True},
                    )
                    for i in range(10)
                ]
            )
            for i in range(10):
                t_cleared = (await client.get("/api/ai/turns", headers={"X-AI-Client-Id": f"cli_user_{i:02d}"})).json()["items"]
                assert len(t_cleared) == 0
            for i in range(10, user_count):
                t_intact = (await client.get("/api/ai/turns", headers={"X-AI-Client-Id": f"cli_user_{i:02d}"})).json()["items"]
                assert len(t_intact) == 1
                assert t_intact[0]["prompt"] == f"用户{i:02d}的独立巡检任务"

            # 6. 全部运行结束后活跃并发计数归零
            rt_end = (await client.get("/api/ai/runtime", headers={"X-AI-Client-Id": "cli_user_10"})).json()
            assert rt_end["active_runs"] == 0

    asyncio.run(_run())
