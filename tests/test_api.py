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

    fdb = ws / "realtime" / "qinling" / "sqldb" / "formula" / "formula.db"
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
            assert len(referenced) >= 35, f"预期至少 35 张截图，实际 {len(referenced)}"
            assets_dir = Path(__file__).resolve().parent.parent / "formula" / "web" / "manual_assets"
            for name in referenced:
                assert (assets_dir / name).is_file(), f"缺少说明书截图资源: {name}"

            # 2. 自包含离线 HTML 下载（所有本地截图已内联为 Base64 Data URI）
            r_html = await client.get("/api/manual/download", params={"format": "html"})
            assert r_html.status_code == 200
            assert "attachment" in r_html.headers.get("content-disposition", "")
            assert "Formula_Studio_Manual.html" in r_html.headers.get("content-disposition", "")
            assert r_html.text.count("data:image/png;base64,") >= 35
            assert "/static/manual_assets/" not in r_html.text

            # 3. 高清矢量 PDF 下载（35 图完整渲染）
            r_pdf = await client.get("/api/manual/download", params={"format": "pdf"})
            assert r_pdf.status_code == 200
            assert r_pdf.headers.get("content-type", "").startswith("application/pdf")
            assert "Formula_Studio_Manual.pdf" in r_pdf.headers.get("content-disposition", "")
            assert r_pdf.content.startswith(b"%PDF-")
            assert len(r_pdf.content) > 500_000

    asyncio.run(_run())
