"""FastAPI REST API 与页面托管集成测试。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx

from formula.app import create_app


def _make_app(tmp_path: Path):
    ws = tmp_path / "ws"
    db_path = ws / "sub" / "nested" / "demo.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            "CREATE TABLE meter (id INTEGER PRIMARY KEY, name TEXT, a REAL, b REAL, total REAL)"
        )
        conn.execute("INSERT INTO meter VALUES (1, 'M1', 12.5, 7.5, 0.0)")
    conn.close()

    fdb = ws / "qinling" / "realtime" / "sqldb" / "formula" / "formula.db"
    return create_app(formula_db=fdb, workspace_root=ws, enable_scheduler=False)


def test_pages_and_full_api_workflow(tmp_path: Path):
    app = _make_app(tmp_path)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. 页面托管与防缓存头
            for route in ("/", "/dashboard", "/definitions", "/monitor"):
                resp = await client.get(route)
                assert resp.status_code == 200
                assert "Formula Studio" in resp.text
                assert "no-cache" in resp.headers.get("cache-control", "")

            assert (await client.get("/static/styles.css")).status_code == 200
            assert (await client.get("/static/i18n.js")).status_code == 200
            assert (await client.get("/static/app.js")).status_code == 200

            # 2. 元信息与多级目录浏览
            meta = (await client.get("/api/meta")).json()
            assert meta["roles"] == ["read", "write", "readwrite"]

            tree = (await client.get("/api/workspace/tree")).json()["tree"]
            assert tree["db_count"] >= 1

            tables = (
                await client.get("/api/workspace/tables", params={"db_path": "sub/nested/demo.db"})
            ).json()["items"]
            assert any(t["name"] == "meter" for t in tables)

            rows = (
                await client.get(
                    "/api/workspace/table-rows",
                    params={"db_path": "sub/nested/demo.db", "table_name": "meter"},
                )
            ).json()
            assert rows["total"] == 1 and rows["rows"][0]["pk"] == {"id": 1}

            # 3. 新建自定义变量公式 -> 校核 -> 试算 -> 驱动写回 -> 监视查询
            created = await client.post(
                "/api/formulas",
                json={
                    "code": "METER_SUM",
                    "name": "电量求和",
                    "target_app": "scada",
                    "formula_type": 1,
                    "formula_string": "total_out = [sum(va) + sum(vb)]",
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
            assert created.status_code == 200
            fid = created.json()["id"]

            # 校验重名/关键字变量在 API 层返回 400
            bad_kw = await client.post(
                "/api/formulas",
                json={
                    "code": "BAD_API_KW",
                    "name": "非法变量",
                    "formula_string": "y = 1",
                    "operands": [{"var_name": "for", "role": "write"}],
                },
            )
            assert bad_kw.status_code == 400

            val_res = (await client.post("/api/formulas/validate", json={"formula_id": fid})).json()
            assert val_res["valid"] is True

            pv_res = (await client.post("/api/formulas/preview", json={"formula_id": fid})).json()
            assert pv_res["ok"] is True and pv_res["output_value"] == 20.0 and pv_res["written"] is False

            calc_res = (
                await client.post(f"/api/formulas/{fid}/calc", json={"write_back": True})
            ).json()
            assert calc_res["ok"] is True and calc_res["output_value"] == 20.0 and calc_res["written"] is True

            mon = (await client.get("/api/monitor")).json()
            assert mon["summary"]["total"] == 1 and mon["summary"]["ok"] == 1
            assert mon["revision"] >= 1

            # 3.4 大屏聚合快照接口校验
            dash = (await client.get("/api/dashboard")).json()
            assert dash["summary"]["total"] == 1
            assert dash["summary"]["ok"] == 1
            assert dash["summary"]["written"] == 1
            assert dash["summary"]["health_pct"] == 100.0
            assert len(dash["source_dbs"]) >= 1
            assert dash["source_dbs"][0]["name"] == "demo.db"
            assert any(a["app"] == "scada" and a["written"] == 1 for a in dash["target_apps"])
            assert len(dash["recent_logs"]) >= 1
            assert dash["recent_logs"][0]["code"] == "METER_SUM"
            assert "scheduler" in dash

            # 3.5 新接口：依赖拓扑、代码重命名与未绑定变量提取
            deps = (await client.get("/api/dependencies")).json()
            assert len(deps["nodes"]) == 1 and deps["alert_count"] == 0

            ren = (
                await client.post(
                    "/api/code/rename-var",
                    json={"source": "y = [x1[0] + 1]", "old_name": "x1", "new_name": "p_in"},
                )
            ).json()
            assert ren["replaced"] == 1 and "p_in[0]" in ren["source"]

            ext = (
                await client.post(
                    "/api/code/extract-vars",
                    json={"source": "y = [a[0] + b[0]]", "bound_vars": ["a"]},
                )
            ).json()["items"]
            assert {i["var_name"] for i in ext} == {"b", "y"}

            hist = (await client.get(f"/api/formulas/{fid}/history")).json()["items"]
            assert len(hist) == 1 and hist[0]["output_value"] == 20.0

            # 4. 调度器启停接口
            assert (await client.post("/api/scheduler/start")).json()["running"] is True
            assert (await client.post("/api/scheduler/stop")).json()["running"] is False

            # 5. 安全校验：拒绝越权路径穿越
            bad = await client.get("/api/workspace/tables", params={"db_path": "../../outside.db"})
            assert bad.status_code == 400

    asyncio.run(_run())


def test_frontend_css_tokens_and_i18n_keys():
    """静态校验前端 CSS 主题变量无未定义引用，且三语 i18n 键完整对齐。"""
    import re

    web_dir = Path(__file__).resolve().parent.parent / "formula" / "web"
    css = (web_dir / "styles.css").read_text(encoding="utf-8")
    defined_vars = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", css))
    used_vars = set(re.findall(r"var\((--[a-zA-Z0-9_-]+)", css))
    assert not (used_vars - defined_vars), f"存在未定义 CSS 变量: {used_vars - defined_vars}"

    html = (web_dir / "index.html").read_text(encoding="utf-8")
    appjs = (web_dir / "app.js").read_text(encoding="utf-8")
    i18njs = (web_dir / "i18n.js").read_text(encoding="utf-8")

    html_keys = set(re.findall(r'data-i18n(?:-[a-z]+)?="([^"]+)"', html))
    js_keys = set(re.findall(r'I18N\.t\("([^"]+)"', appjs))
    used_keys = html_keys | js_keys

    lang_blocks = re.findall(r'"(zh-CN|en-US|ru-RU)":\s*\{(.*?)\n  \},', i18njs, re.S)
    assert len(lang_blocks) == 3
    for lang, body in lang_blocks:
        lang_keys = set(re.findall(r'"([a-zA-Z0-9_.-]+)":', body))
        missing = used_keys - lang_keys
        assert not missing, f"语言 {lang} 缺失 i18n 键: {missing}"


def test_manual_page_and_downloads(tmp_path: Path):
    """验证软件说明书在线阅读页、自包含 HTML 下载及 PDF 导出接口。"""
    import re

    app = _make_app(tmp_path)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. 在线阅读页面（校验 12 章关键标题与全部 35 张实机截图）
            r_page = await client.get("/manual")
            assert r_page.status_code == 200
            assert "Formula Studio" in r_page.text
            assert "项目背景、设计目的与产品特征" in r_page.text
            assert "项目总结" in r_page.text
            referenced = re.findall(r'/static/manual_assets/([^"\']+)', r_page.text)
            assert len(referenced) >= 55, f"预期至少 55 张截图，实际 {len(referenced)}"
            assets_dir = Path(__file__).resolve().parent.parent / "formula" / "web" / "manual_assets"
            for name in referenced:
                assert (assets_dir / name).is_file(), f"缺少说明书截图资源: {name}"

            # 2. 自包含离线 HTML 下载（所有本地截图已内联为 Base64 Data URI）
            r_html = await client.get("/api/manual/download", params={"format": "html"})
            assert r_html.status_code == 200
            assert "attachment" in r_html.headers.get("content-disposition", "")
            assert "Formula_Studio_Manual.html" in r_html.headers.get("content-disposition", "")
            assert r_html.text.count("data:image/png;base64,") >= 55
            assert "/static/manual_assets/" not in r_html.text

            # 3. 高清矢量 PDF 下载（35 图完整渲染）
            r_pdf = await client.get("/api/manual/download", params={"format": "pdf"})
            assert r_pdf.status_code == 200
            assert r_pdf.headers.get("content-type", "").startswith("application/pdf")
            assert "Formula_Studio_Manual.pdf" in r_pdf.headers.get("content-disposition", "")
            assert r_pdf.content.startswith(b"%PDF-")
            assert len(r_pdf.content) > 500_000

    asyncio.run(_run())



def test_formula_versions_diff_and_rollback(tmp_path: Path):
    """验证公式保存自动生成历史快照、逐行代码 Diff 与一键回滚。"""
    app = _make_app(tmp_path)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post(
                "/api/formulas",
                json={
                    "code": "VER_DEMO",
                    "name": "版本测试公式",
                    "compute_order": 10,
                    "formula_string": "y = [x1[0] * 2.0]",
                    "operands": [
                        {
                            "slot_index": 1,
                            "var_name": "y",
                            "role": "write",
                            "db_path": "realtime/scada/analog.db",
                            "table_name": "yc",
                            "pk": {"id": 1},
                            "column_name": "s",
                        },
                        {
                            "slot_index": 2,
                            "var_name": "x1",
                            "role": "read",
                            "db_path": "realtime/scada/analog.db",
                            "table_name": "yc",
                            "pk": {"id": 1},
                            "column_name": "p",
                        },
                    ],
                },
            )
            assert r_create.status_code == 200
            fid = r_create.json()["id"]

            r_upd = await client.put(
                f"/api/formulas/{fid}",
                json={
                    "compute_order": 25,
                    "formula_string": "# 改坏后的逻辑\ny = [x1[0] * 9.9]",
                },
            )
            assert r_upd.status_code == 200

            r_vers = await client.get(f"/api/formulas/{fid}/versions")
            assert r_vers.status_code == 200
            versions = r_vers.json()["items"]
            assert len(versions) == 2
            v1 = versions[-1]
            assert v1["version_no"] == 1
            assert v1["action"] == "create"

            r_diff = await client.get(
                f"/api/formulas/{fid}/versions/diff",
                params={"from_version_id": v1["version_id"]},
            )
            assert r_diff.status_code == 200
            diff = r_diff.json()
            assert diff["has_changes"] is True
            assert diff["added_lines"] >= 2
            assert diff["removed_lines"] >= 1
            assert any(m["field"] == "compute_order" for m in diff["meta_changes"])

            r_rb = await client.post(
                f"/api/formulas/{fid}/versions/{v1['version_id']}/rollback"
            )
            assert r_rb.status_code == 200
            rolled = r_rb.json()
            assert rolled["formula_string"] == "y = [x1[0] * 2.0]"
            assert rolled["compute_order"] == 10

            r_vers2 = await client.get(f"/api/formulas/{fid}/versions")
            assert len(r_vers2.json()["items"]) == 3
            assert r_vers2.json()["items"][0]["action"] == "rollback"

    asyncio.run(_run())


def test_rbac_roles_and_auth_guards(tmp_path: Path):
    """验证只读值班锁拦截写操作、工程师登录解锁与密码修改，以及 required 默认只读模式。"""
    app = _make_app(tmp_path)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. optional 模式默认可编辑
            me0 = (await client.get("/api/auth/me")).json()
            assert me0["can_edit"] is True

            # 2. 一键切为只读值班锁 -> 写接口全部 403，只读查询与试算放行
            r_lock = await client.post("/api/auth/lock-viewer")
            assert r_lock.status_code == 200
            assert r_lock.json()["role"] == "viewer"
            assert r_lock.json()["can_edit"] is False

            assert (await client.post("/api/formulas", json={"code": "BLOCKED"})).status_code == 403
            assert (await client.post("/api/calc/all")).status_code == 403
            assert (await client.put("/api/settings/performance", json={"slow_threshold_ms": 20})).status_code == 403
            assert (await client.get("/api/formulas")).status_code == 200

            # 3. 错误密码拒绝，工程师登录成功解锁并支持改密
            assert (
                await client.post("/api/auth/login", json={"username": "engineer", "password": "wrong"})
            ).status_code == 401
            r_login = await client.post(
                "/api/auth/login", json={"username": "engineer", "password": "engineer123"}
            )
            assert r_login.status_code == 200
            assert r_login.json()["can_edit"] is True

            r_pwd = await client.post(
                "/api/auth/change-password",
                json={"old_password": "engineer123", "new_password": "eng_new_2026"},
            )
            assert r_pwd.status_code == 200
            assert (
                await client.post("/api/auth/login", json={"username": "engineer", "password": "eng_new_2026"})
            ).status_code == 200

    asyncio.run(_run())

    # 4. required 模式未登录默认只读
    app_req = create_app(
        formula_db=tmp_path / "req_formula.db",
        workspace_root=tmp_path,
        enable_scheduler=False,
        auth_mode="required",
    )

    async def _run_req():
        transport = httpx.ASGITransport(app=app_req)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            me = (await client.get("/api/auth/me")).json()
            assert me["role"] == "viewer"
            assert me["can_edit"] is False
            assert (await client.post("/api/formulas", json={"code": "DENIED"})).status_code == 403

    asyncio.run(_run_req())


def test_event_driven_api_and_db_watcher(tmp_path: Path):
    """验证外部测点事件触发级联计算，以及 SQLite 测点变位自动监听触发。"""
    app = _make_app(tmp_path)
    demo_db = tmp_path / "ws" / "sub" / "nested" / "demo.db"

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 上游触发模式公式 (update_type=2)：读 a 算 b = a * 2
            r1 = await client.post(
                "/api/formulas",
                json={
                    "code": "EVT_UP",
                    "name": "事件上游公式",
                    "update_type": 2,
                    "compute_order": 10,
                    "formula_string": "b = [a[0] * 2.0]",
                    "operands": [
                        {
                            "slot_index": 1,
                            "var_name": "a",
                            "role": "read",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "a",
                        },
                        {
                            "slot_index": 2,
                            "var_name": "b",
                            "role": "write",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "b",
                        },
                    ],
                },
            )
            assert r1.status_code == 200

            # 下游级联公式：读 b 算 total = b + 1
            r2 = await client.post(
                "/api/formulas",
                json={
                    "code": "EVT_DOWN",
                    "name": "事件级联下游",
                    "update_type": 1,
                    "compute_order": 20,
                    "formula_string": "total = [b[0] + 1.0]",
                    "operands": [
                        {
                            "slot_index": 1,
                            "var_name": "b",
                            "role": "read",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "b",
                        },
                        {
                            "slot_index": 2,
                            "var_name": "total",
                            "role": "write",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "total",
                        },
                    ],
                },
            )
            assert r2.status_code == 200

            # 1. API 外部事件触发 -> 自动级联算出 EVT_UP 与 EVT_DOWN
            r_trig = await client.post(
                "/api/events/trigger",
                json={
                    "points": [
                        {
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "a",
                        }
                    ],
                    "cascade": True,
                    "write_back": True,
                },
            )
            assert r_trig.status_code == 200
            trig = r_trig.json()
            assert trig["matched_codes"] == ["EVT_UP", "EVT_DOWN"]
            assert trig["succeeded"] == 2

            # 2. SQLite 变位监听器：先建立基线 -> 改库 -> 轮询立刻自动触发
            sched = app.state.scheduler
            assert sched.poll_db_changes(force_read=True) is None  # 首次建基线

            conn = sqlite3.connect(demo_db)
            conn.execute("UPDATE meter SET a = 25.0 WHERE id = 1")
            conn.commit()
            conn.close()

            evt = sched.poll_db_changes(force_read=True)
            assert evt is not None
            assert evt["source"] == "db_change"
            assert evt["matched_codes"] == ["EVT_UP", "EVT_DOWN"]
            assert evt["succeeded"] == 2

            # 确认数据库已按级联结果更新：a=25 -> b=50 -> total=51
            conn = sqlite3.connect(demo_db)
            row = conn.execute("SELECT b, total FROM meter WHERE id = 1").fetchone()
            conn.close()
            assert row[0] == 50.0 and row[1] == 51.0

            r_recent = await client.get("/api/events/recent")
            assert r_recent.status_code == 200
            assert len(r_recent.json()["items"]) >= 2
            assert len(r_recent.json()["watched_bindings"]) >= 1

    asyncio.run(_run())


def test_performance_stats_and_slow_threshold(tmp_path: Path):
    """验证 P95/最大/均值性能聚合统计与慢计算告警阈值持久化联动。"""
    app = _make_app(tmp_path)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post(
                "/api/formulas",
                json={
                    "code": "PERF_SLOW",
                    "name": "性能统计测试",
                    "formula_string": "import time\ntime.sleep(0.015)\ny = [x1[0] + 1.0]",
                    "operands": [
                        {
                            "slot_index": 1,
                            "var_name": "y",
                            "role": "write",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "total",
                        },
                        {
                            "slot_index": 2,
                            "var_name": "x1",
                            "role": "read",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "a",
                        },
                    ],
                },
            )
            fid = r_create.json()["id"]
            for _ in range(3):
                rc = await client.post(f"/api/formulas/{fid}/calc", json={"write_back": True})
                assert rc.status_code == 200
                assert rc.json()["ok"] is True

            # 将慢阈值调为 5ms，应立刻标记为慢计算
            r_set = await client.put("/api/settings/performance", json={"slow_threshold_ms": 5.0})
            assert r_set.status_code == 200
            assert r_set.json()["slow_threshold_ms"] == 5.0

            r_perf = await client.get("/api/performance", params={"sort_by": "p95_ms"})
            assert r_perf.status_code == 200
            perf = r_perf.json()
            assert perf["summary"]["threshold_ms"] == 5.0
            assert perf["summary"]["slow_formulas"] >= 1
            top = perf["items"][0]
            assert top["code"] == "PERF_SLOW"
            assert top["sample_count"] == 3
            assert top["p95_ms"] >= 5.0
            assert top["is_slow"] is True

            r_mon = await client.get("/api/monitor")
            assert r_mon.json()["summary"]["slow_formulas"] >= 1
            assert r_mon.json()["formulas"][0]["runtime"]["is_slow"] is True

    asyncio.run(_run())


def test_formula_templates_crud_and_apply(tmp_path: Path):
    """验证 8 套内置公式模板查询、一键套用新建公式、自定义模板创建与内置保护。"""
    app = _make_app(tmp_path)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_list = await client.get("/api/templates")
            assert r_list.status_code == 200
            data = r_list.json()
            assert data["total"] >= 8
            keys = {it["template_key"] for it in data["items"]}
            assert {"apparent_power_pf", "bus_voltage_pu_vector", "first_order_lowpass", "energy_accumulator"} <= keys

            # 按关键词筛选
            r_search = await client.get("/api/templates", params={"search": "低通滤波"})
            assert r_search.status_code == 200
            assert r_search.json()["total"] >= 1

            # 内置模板禁止删除
            builtin_id = data["items"][0]["template_id"]
            r_del_bi = await client.delete(f"/api/templates/{builtin_id}")
            assert r_del_bi.status_code == 400

            # 一键套用内置模板创建公式（默认禁用等待绑库）
            r_apply = await client.post(
                f"/api/templates/{builtin_id}/apply",
                json={"code": "FROM_TPL_S_PF"},
            )
            assert r_apply.status_code == 200
            created_f = r_apply.json()
            assert created_f["code"] == "FROM_TPL_S_PF"
            assert created_f["enabled"] is False
            assert len(created_f["operands"]) >= 2

            # 保存自定义模板 -> 删除自定义模板
            r_custom = await client.post(
                "/api/templates",
                json={
                    "name": "站内定制温升监测",
                    "category": "自定义模板",
                    "target_app": "scada",
                    "formula_string": "dt = [t_hot[0] - t_amb[0]]",
                    "operands": [
                        {"var_name": "dt", "role": "write", "db_path": "sub/nested/demo.db"},
                        {"var_name": "t_hot", "role": "read"},
                        {"var_name": "t_amb", "role": "read"},
                    ],
                },
            )
            assert r_custom.status_code == 200
            custom_tpl = r_custom.json()
            assert custom_tpl["is_builtin"] is False
            # 确认具体业务库路径已被自动剥离，便于跨库套用
            assert all("db_path" not in op for op in custom_tpl["operands"])

            r_del_c = await client.delete(f"/api/templates/{custom_tpl['template_id']}")
            assert r_del_c.status_code == 200
            assert r_del_c.json()["deleted"] is True

    asyncio.run(_run())


def test_audit_logs_and_report_exports(tmp_path: Path):
    """验证关键操作全量审计入库、多维度筛选及 CSV (UTF-8 BOM) / JSON 报表导出。"""
    app = _make_app(tmp_path)

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 触发多类审计动作：新建 -> 修改 -> 批量启停 -> 回滚 -> 调阈值 -> 值班锁 -> 登录失败与成功
            r_f = await client.post(
                "/api/formulas",
                json={"code": "AUDIT_F1", "name": "审计测试公式", "formula_string": "y = [1.0]"},
            )
            assert r_f.status_code == 200
            fid = r_f.json()["id"]

            r_u = await client.put(
                f"/api/formulas/{fid}",
                json={"formula_string": "y = [2.0]"},
            )
            assert r_u.status_code == 200

            r_be = await client.post(
                "/api/formulas/batch-enable",
                json={"ids": [fid], "enabled": False},
            )
            assert r_be.status_code == 200

            vers = (await client.get(f"/api/formulas/{fid}/versions")).json()["items"]
            v1_id = min(vers, key=lambda x: x["version_no"])["version_id"]
            r_rb = await client.post(f"/api/formulas/{fid}/versions/{v1_id}/rollback")
            assert r_rb.status_code == 200

            r_thr = await client.put("/api/settings/performance", json={"slow_threshold_ms": 25.0})
            assert r_thr.status_code == 200

            r_lock = await client.post("/api/auth/lock-viewer")
            assert r_lock.status_code == 200

            r_bad = await client.post(
                "/api/auth/login", json={"username": "engineer", "password": "wrong"}
            )
            assert r_bad.status_code == 401

            r_ok = await client.post(
                "/api/auth/login", json={"username": "engineer", "password": "engineer123"}
            )
            assert r_ok.status_code == 200

            # 查询全量审计流水
            r_logs = await client.get("/api/audit/logs", params={"limit": 100})
            assert r_logs.status_code == 200
            logs = r_logs.json()
            actions_seen = {it["action"] for it in logs["items"]}
            assert {
                "formula.create",
                "formula.update",
                "formula.batch_enable",
                "formula.rollback",
                "perf.threshold",
                "auth.lock_viewer",
                "auth.login",
            } <= actions_seen
            assert any(it["action"] == "auth.login" and it["status"] == "failed" for it in logs["items"])

            # 按动作筛选
            r_filt = await client.get("/api/audit/logs", params={"action": "formula.rollback"})
            assert r_filt.status_code == 200
            assert r_filt.json()["total"] == 1

            # 导出 CSV (带 UTF-8 BOM)
            r_csv = await client.get("/api/audit/export", params={"format": "csv"})
            assert r_csv.status_code == 200
            assert r_csv.content.startswith(b"\xef\xbb\xbf")
            csv_text = r_csv.content.decode("utf-8-sig")
            assert "formula.rollback" in csv_text and "AUDIT_F1" in csv_text

            # 导出 JSON
            r_json = await client.get(
                "/api/audit/export", params={"format": "json", "action": "perf.threshold"}
            )
            assert r_json.status_code == 200
            exported = r_json.json()
            assert exported["total"] == 1
            assert exported["items"][0]["action"] == "perf.threshold"

    asyncio.run(_run())


def test_message_bus_config_drivers_and_simulate(tmp_path: Path):
    """验证消息总线配置持久化、可选驱动探测及离线模拟 JSON 消息级联触发计算。"""
    app = _make_app(tmp_path)
    demo_db = app.state.engine.workspace_root / "sub" / "nested" / "demo.db"

    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. 状态与驱动探测
            r_st = await client.get("/api/events/bus/status")
            assert r_st.status_code == 200
            st = r_st.json()
            assert set(st["drivers"].keys()) == {"mqtt", "redis", "kafka"}
            assert st["running"] is False

            # 2. 更新配置持久化（MQTT / Redis / Kafka）
            r_cfg = await client.put(
                "/api/events/bus/config",
                json={
                    "protocol": "redis",
                    "cascade": True,
                    "write_back": True,
                    "redis": {"host": "10.0.0.8", "port": 6380, "channel": "scada:points"},
                },
            )
            assert r_cfg.status_code == 200
            cfg = r_cfg.json()["config"]
            assert cfg["protocol"] == "redis"
            assert cfg["redis"]["host"] == "10.0.0.8"
            assert cfg["redis"]["channel"] == "scada:points"

            # 若本机未安装对应驱动，启动应返回清晰 400 安装提示
            if not st["drivers"]["redis"]["installed"]:
                r_start = await client.post("/api/events/bus/start", json={"protocol": "redis"})
                assert r_start.status_code == 400
                assert "pip install redis" in r_start.json()["detail"]

            # 3. 创建上下游级联公式，通过模拟总线消息直接触发整条链路
            await client.post(
                "/api/formulas",
                json={
                    "code": "BUS_UP",
                    "name": "总线触发上游",
                    "update_type": 2,
                    "compute_order": 10,
                    "formula_string": "b = [a[0] + 10.0]",
                    "operands": [
                        {
                            "slot_index": 1,
                            "var_name": "b",
                            "role": "write",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "b",
                        },
                        {
                            "slot_index": 2,
                            "var_name": "a",
                            "role": "read",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "a",
                        },
                    ],
                },
            )
            await client.post(
                "/api/formulas",
                json={
                    "code": "BUS_DOWN",
                    "name": "总线级联下游",
                    "update_type": 2,
                    "compute_order": 20,
                    "formula_string": "tot = [b[0] * 3.0]",
                    "operands": [
                        {
                            "slot_index": 1,
                            "var_name": "tot",
                            "role": "write",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "total",
                        },
                        {
                            "slot_index": 2,
                            "var_name": "b",
                            "role": "read",
                            "db_path": "sub/nested/demo.db",
                            "table_name": "meter",
                            "pk": {"id": 1},
                            "column_name": "b",
                        },
                    ],
                },
            )

            # 模拟 MQTT 收到测点 a 变位 JSON：初始 a=12.5 -> b=22.5 -> total=67.5
            r_sim = await client.post(
                "/api/events/bus/simulate",
                json={
                    "protocol": "mqtt",
                    "payload": {
                        "db_path": "sub/nested/demo.db",
                        "table_name": "meter",
                        "pk": {"id": 1},
                        "column_name": "a",
                    },
                },
            )
            assert r_sim.status_code == 200
            sim = r_sim.json()
            assert sim["source"] == "bus:mqtt"
            assert sim["matched_codes"] == ["BUS_UP", "BUS_DOWN"]
            assert sim["succeeded"] == 2
            assert sim["bus"]["received_count"] == 1
            assert sim["bus"]["triggered_count"] == 1

            conn = sqlite3.connect(demo_db)
            row = conn.execute("SELECT b, total FROM meter WHERE id = 1").fetchone()
            conn.close()
            assert row[0] == 22.5 and row[1] == 67.5

    asyncio.run(_run())
