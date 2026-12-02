"""FastAPI Web 服务与 REST API 定义。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .engine import FormulaEngine
from .manual_export import render_manual_pdf, render_standalone_manual_html
from .parser import VALID_ROLES
from .scheduler import FormulaScheduler

WEB_DIR = Path(__file__).resolve().parent / "web"


# -------------------- Pydantic 请求模型 --------------------


class TypeCreateRequest(BaseModel):
    name: str
    sort_order: int | None = None
    remark: str = ""


class TypeUpdateRequest(BaseModel):
    name: str | None = None
    sort_order: int | None = None
    remark: str | None = None


class OperandPayload(BaseModel):
    slot_index: int | None = None
    var_name: str = ""
    role: str = "read"
    db_path: str = ""
    table_name: str = ""
    pk: dict[str, Any] = Field(default_factory=dict)
    column_name: str = ""
    display_name: str = ""
    default_value: float | None = None


class FormulaPayload(BaseModel):
    code: str | None = None
    name: str | None = None
    target_app: str | None = None
    formula_type: int | None = None
    update_type: int | None = None
    update_time: int | None = None
    trigger_time: int | None = None
    compute_order: int | None = None
    formula_string: str | None = None
    val_num: int | None = None
    enabled: bool | None = None
    sync_qual_time: bool | None = None
    description: str | None = None
    operands: list[OperandPayload] | None = None


class BatchEnableRequest(BaseModel):
    ids: list[int]
    enabled: bool


class ValidateRequest(BaseModel):
    formula_id: int | None = None
    formula: dict[str, Any] | None = None
    check_databases: bool = True


class PreviewRequest(BaseModel):
    formula_id: int | None = None
    formula: dict[str, Any] | None = None
    overrides: dict[str, Any] | None = None


class CalcSingleRequest(BaseModel):
    write_back: bool = True


class CalcAllRequest(BaseModel):
    formula_type: int | None = None
    target_app: str | None = None
    only_enabled: bool = True
    write_back: bool = True


class ImportBundleRequest(BaseModel):
    bundle: dict[str, Any]
    overwrite: bool = False


class RenameVarRequest(BaseModel):
    source: str
    old_name: str
    new_name: str


class ExtractVarsRequest(BaseModel):
    source: str
    bound_vars: list[str] = Field(default_factory=list)


def create_app(
    *,
    formula_db: str | Path | None = None,
    workspace_root: str | Path | None = None,
    enable_scheduler: bool = True,
    scheduler_tick: float = 1.0,
) -> FastAPI:
    """构造 FastAPI 应用实例，便于生产部署与 pytest 集成测试复用。"""
    engine = FormulaEngine(formula_db=formula_db, workspace_root=workspace_root)
    scheduler = FormulaScheduler(engine, tick_seconds=scheduler_tick)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_scheduler:
            scheduler.start()
        try:
            yield
        finally:
            scheduler.stop()

    app = FastAPI(
        title="Formula Studio API",
        version="0.1.0",
        description="基于多级 SQLite 数据库的公式定义、实时监视与计算引擎接口",
        lifespan=lifespan,
    )
    app.state.engine = engine
    app.state.scheduler = scheduler

    @app.middleware("http")
    async def disable_web_asset_cache(request, call_next):
        response = await call_next(request)
        if request.url.path in ("/", "/dashboard", "/definitions", "/monitor", "/manual") or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    # -------------------- 前端页面入口 --------------------

    def _serve_index() -> FileResponse:
        index_path = WEB_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="前端页面未找到")
        return FileResponse(str(index_path))

    @app.get("/", include_in_schema=False)
    def root_page():
        return _serve_index()

    @app.get("/dashboard", include_in_schema=False)
    def dashboard_page():
        return _serve_index()

    @app.get("/definitions", include_in_schema=False)
    def definitions_page():
        return _serve_index()

    @app.get("/monitor", include_in_schema=False)
    def monitor_page():
        return _serve_index()

    @app.get("/manual", include_in_schema=False)
    def manual_page():
        manual_path = WEB_DIR / "manual.html"
        if not manual_path.exists():
            raise HTTPException(status_code=404, detail="软件说明书未找到")
        return FileResponse(str(manual_path))

    @app.get("/api/manual/download")
    def api_download_manual(
        format: str = Query(default="html", pattern="^(html|pdf)$"),
    ):
        """导出软件说明书为自包含离线 HTML 或高清 A4 PDF 文件。"""
        try:
            if format == "pdf":
                pdf_bytes = render_manual_pdf()
                return Response(
                    content=pdf_bytes,
                    media_type="application/pdf",
                    headers={
                        "Content-Disposition": 'attachment; filename="Formula_Studio_Manual.pdf"',
                        "Cache-Control": "no-cache",
                    },
                )
            html_bytes = render_standalone_manual_html(for_pdf=False)
            return Response(
                content=html_bytes,
                media_type="text/html; charset=utf-8",
                headers={
                    "Content-Disposition": 'attachment; filename="Formula_Studio_Manual.html"',
                    "Cache-Control": "no-cache",
                },
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    # -------------------- 系统元信息 --------------------

    @app.get("/api/meta")
    def get_meta():
        return {
            "workspace_root": str(engine.workspace_root),
            "formula_db": str(engine.formula_db),
            "target_apps": engine.store.list_target_apps(),
            "roles": list(VALID_ROLES),
            "scheduler": scheduler.status(),
        }

    # -------------------- 分类 CRUD --------------------

    @app.get("/api/types")
    def api_list_types():
        return {"items": engine.list_types()}

    @app.post("/api/types")
    def api_create_type(req: TypeCreateRequest):
        try:
            return engine.create_type(req.name, sort_order=req.sort_order, remark=req.remark)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/types/{type_id}")
    def api_update_type(type_id: int, req: TypeUpdateRequest):
        try:
            return engine.update_type(
                type_id, name=req.name, sort_order=req.sort_order, remark=req.remark
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/types/{type_id}")
    def api_delete_type(type_id: int):
        try:
            engine.delete_type(type_id)
            return {"deleted": True, "type_id": type_id}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/types/{type_id}/clear")
    def api_clear_type(type_id: int):
        removed = engine.clear_type_formulas(type_id)
        return {"cleared": removed, "type_id": type_id}

    # -------------------- 公式定义 CRUD --------------------

    @app.get("/api/formulas")
    def api_list_formulas(
        formula_type: int | None = Query(default=None),
        target_app: str | None = Query(default=None),
        enabled: bool | None = Query(default=None),
        search: str = Query(default=""),
    ):
        items = engine.list_formulas(
            formula_type=formula_type,
            target_app=target_app or None,
            enabled=enabled,
            search=search,
        )
        return {"items": items, "total": len(items)}

    @app.get("/api/formulas/{formula_id}")
    def api_get_formula(formula_id: int):
        item = engine.get_formula(formula_id)
        if item is None:
            raise HTTPException(status_code=404, detail=f"公式不存在: {formula_id}")
        return item

    @app.post("/api/formulas")
    def api_create_formula(req: FormulaPayload):
        try:
            data = req.model_dump(exclude_none=True)
            return engine.create_formula(data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/formulas/{formula_id}")
    def api_update_formula(formula_id: int, req: FormulaPayload):
        try:
            data = req.model_dump(exclude_none=True)
            return engine.update_formula(formula_id, data)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/formulas/{formula_id}/copy")
    def api_copy_formula(formula_id: int):
        try:
            return engine.copy_formula(formula_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/formulas/{formula_id}")
    def api_delete_formula(formula_id: int):
        try:
            engine.delete_formula(formula_id)
            return {"deleted": True, "formula_id": formula_id}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/formulas/batch-enable")
    def api_batch_enable(req: BatchEnableRequest):
        changed = engine.store.batch_set_enabled(req.ids, req.enabled)
        return {"updated": changed}

    @app.get("/api/export")
    def api_export():
        return engine.store.export_bundle()

    @app.post("/api/import")
    def api_import(req: ImportBundleRequest):
        try:
            return engine.store.import_bundle(req.bundle, overwrite=req.overwrite)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------- 校核、试算与驱动计算 --------------------

    @app.post("/api/formulas/validate")
    def api_validate(req: ValidateRequest):
        try:
            target = req.formula if req.formula is not None else req.formula_id
            if target is None:
                raise HTTPException(status_code=400, detail="请提供 formula_id 或 formula 草稿")
            return engine.validate_formula(target, check_databases=req.check_databases).to_dict()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/formulas/preview")
    def api_preview(req: PreviewRequest):
        try:
            target = req.formula if req.formula is not None else req.formula_id
            if target is None:
                raise HTTPException(status_code=400, detail="请提供 formula_id 或 formula 草稿")
            return engine.preview_formula(target, overrides=req.overrides).to_dict()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/formulas/{formula_id}/calc")
    def api_calc_single(formula_id: int, req: CalcSingleRequest | None = None):
        write_back = True if req is None else req.write_back
        try:
            return engine.calc_formula(formula_id, write_back=write_back).to_dict()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/calc/all")
    def api_calc_all(req: CalcAllRequest | None = None):
        r = req or CalcAllRequest()
        batch = engine.calc_all(
            formula_type=r.formula_type,
            target_app=r.target_app or None,
            only_enabled=r.only_enabled,
            write_back=r.write_back,
        )
        return batch.to_dict()

    # -------------------- 监视、历史与调度控制 --------------------

    @app.get("/api/dashboard")
    def api_dashboard():
        """返回大屏幕主画面所需的全部聚合实时态势数据。"""
        snap = engine.get_dashboard_snapshot()
        snap["scheduler"] = scheduler.status()
        return snap

    @app.get("/api/monitor")
    def api_monitor(
        formula_type: int | None = Query(default=None),
        target_app: str | None = Query(default=None),
        status: str = Query(default="all"),
        search: str = Query(default=""),
    ):
        snap = engine.get_monitor_snapshot(
            formula_type=formula_type,
            target_app=target_app or None,
            status_filter=status,
            search=search,
        )
        snap["scheduler"] = scheduler.status()
        return snap

    @app.get("/api/formulas/{formula_id}/history")
    def api_formula_history(formula_id: int, limit: int = Query(default=120, ge=1, le=1000)):
        return {"items": engine.store.get_formula_history(formula_id, limit=limit)}

    @app.get("/api/dependencies")
    def api_dependencies(only_enabled: bool = Query(default=False)):
        """返回公式读写血缘拓扑、写冲突、优先级倒挂与循环依赖诊断。"""
        return engine.analyze_dependencies(only_enabled=only_enabled)

    @app.post("/api/code/rename-var")
    def api_code_rename_var(req: RenameVarRequest):
        """基于 Python tokenize 安全替换代码中的变量标识符。"""
        try:
            return engine.rename_var_in_code(req.source, req.old_name, req.new_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/code/extract-vars")
    def api_code_extract_vars(req: ExtractVarsRequest):
        """从 Python 公式代码中提取尚未绑定的外部/顶层变量及推荐角色。"""
        try:
            items = engine.extract_unbound_vars_from_code(req.source, req.bound_vars)
            return {"items": items}
        except SyntaxError as exc:
            raise HTTPException(status_code=400, detail=f"Python 语法错误: {exc}") from exc

    @app.get("/api/monitor/stream")
    async def api_monitor_stream(request: Request):
        """基于 SSE 的轻量增量状态通知流，仅在版本或调度轮次变化时推送。"""

        async def event_gen():
            last_rev = -1
            last_cycles = -1
            heartbeat = 0
            while True:
                if await request.is_disconnected():
                    break
                rev = engine.store.revision
                sched = scheduler.status()
                cycles = int(sched.get("cycle_count", 0))
                if rev != last_rev or cycles != last_cycles:
                    last_rev = rev
                    last_cycles = cycles
                    payload = json.dumps(
                        {"revision": rev, "scheduler": sched}, ensure_ascii=False
                    )
                    yield f"event: update\ndata: {payload}\n\n"
                    heartbeat = 0
                else:
                    heartbeat += 1
                    if heartbeat >= 15:
                        yield ": ping\n\n"
                        heartbeat = 0
                await asyncio.sleep(0.8)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/logs")
    def api_logs(limit: int = Query(default=100, ge=1, le=500), status: str = Query(default="")):
        return {"items": engine.store.get_recent_logs(limit=limit, status=status)}

    @app.delete("/api/history")
    def api_clear_history(formula_id: int | None = Query(default=None)):
        removed = engine.store.clear_history(formula_id=formula_id)
        return {"cleared": removed}

    @app.get("/api/scheduler/status")
    def api_scheduler_status():
        return scheduler.status()

    @app.post("/api/scheduler/start")
    def api_scheduler_start():
        scheduler.start()
        return scheduler.status()

    @app.post("/api/scheduler/stop")
    def api_scheduler_stop():
        scheduler.stop()
        return scheduler.status()

    # -------------------- 多级目录 SQLite 数据库浏览 --------------------

    @app.get("/api/workspace/tree")
    def api_workspace_tree(include_hidden: bool = Query(default=False)):
        return {
            "workspace_root": str(engine.workspace_root),
            "tree": engine.build_database_tree(include_hidden=include_hidden),
        }

    @app.get("/api/workspace/databases")
    def api_workspace_databases(include_hidden: bool = Query(default=False)):
        return {
            "workspace_root": str(engine.workspace_root),
            "items": engine.scan_databases(include_hidden=include_hidden),
        }

    @app.get("/api/workspace/tables")
    def api_workspace_tables(
        db_path: str = Query(...),
        include_internal: bool = Query(default=False),
    ):
        try:
            items = engine.list_db_tables(db_path, include_internal=include_internal)
            return {"db_path": db_path, "items": items}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/workspace/table-schema")
    def api_workspace_table_schema(db_path: str = Query(...), table_name: str = Query(...)):
        try:
            return engine.describe_db_table(db_path, table_name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/workspace/table-rows")
    def api_workspace_table_rows(
        db_path: str = Query(...),
        table_name: str = Query(...),
        search: str = Query(default=""),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
    ):
        try:
            return engine.query_db_rows(
                db_path, table_name, search=search, page=page, page_size=page_size
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app
