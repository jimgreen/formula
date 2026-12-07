"""FastAPI Web 服务与 REST API 定义（含版本回滚、角色鉴权、事件触发、性能统计、模板库、操作审计与消息总线）。"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.routing import Route

from .ai_harness import AgentHarness
from .auth import AUTH_COOKIE_NAME, SESSION_TTL_SECONDS, AuthManager
from .engine import FormulaEngine
from .manual_export import render_manual_pdf, render_standalone_manual_html
from .message_bus import MessageBusManager
from .parser import VALID_ROLES
from .scheduler import FormulaScheduler
from .web_export import ExportError, create_export_dir, list_export_dirs, save_export_file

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


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    username: str | None = None
    old_password: str
    new_password: str


class EventPointPayload(BaseModel):
    db_path: str = ""
    table_name: str = ""
    pk: dict[str, Any] = Field(default_factory=dict)
    column_name: str = ""


class EventTriggerRequest(BaseModel):
    points: list[EventPointPayload] = Field(default_factory=list)
    formula_codes: list[str] = Field(default_factory=list)
    source: str = "api_event"
    cascade: bool = True
    write_back: bool = True
    only_enabled: bool = True
    only_trigger_type: bool = False


class PerformanceSettingsRequest(BaseModel):
    slow_threshold_ms: float = Field(ge=0.5, le=60000.0)


class TemplateCreateRequest(BaseModel):
    name: str
    category: str = "自定义模板"
    target_app: str = "scada"
    update_type: int = 1
    update_time: int = 5
    compute_order: int = 50
    sync_qual_time: bool = True
    formula_string: str
    description: str = ""
    operands: list[OperandPayload] = Field(default_factory=list)


class TemplateApplyRequest(BaseModel):
    code: str | None = None
    name: str | None = None
    target_app: str | None = None
    formula_type: int | None = None
    enabled: bool = False


class MessageBusConfigRequest(BaseModel):
    protocol: str | None = None
    auto_start: bool | None = None
    cascade: bool | None = None
    write_back: bool | None = None
    mqtt: dict[str, Any] | None = None
    redis: dict[str, Any] | None = None
    kafka: dict[str, Any] | None = None


class MessageBusStartRequest(BaseModel):
    protocol: str | None = None


class MessageBusSimulateRequest(BaseModel):
    payload: dict[str, Any] | str
    protocol: str | None = None
    write_back: bool | None = None


class AIConfigUpdateRequest(BaseModel):
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=1.5)
    max_steps: int | None = Field(default=None, ge=2, le=16)
    approval_mode: str | None = None


class AITestRequest(BaseModel):
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None


class AISessionCreateRequest(BaseModel):
    title: str = "新会话"
    model: str | None = None


class AIChatRequest(BaseModel):
    message: str
    session_id: str | None = None
    turn_id: str | None = None
    model: str | None = None
    ui_context: dict[str, Any] = Field(default_factory=dict)


class AIApprovalResolveRequest(BaseModel):
    approved: bool


class AISteerRequest(BaseModel):
    text: str


class AITurnsDeleteRequest(BaseModel):
    turn_ids: list[str] = Field(default_factory=list)
    clear_all: bool = False
    keep_turn_ids: list[str] = Field(default_factory=list)


def create_app(
    *,
    formula_db: str | Path | None = None,
    workspace_root: str | Path | None = None,
    workspace: str | Path | None = None,
    runtime: str | None = None,
    scene: str | None = None,
    enable_scheduler: bool = True,
    scheduler_tick: float = 1.0,
    auth_mode: str | None = None,
    enable_mcp: bool = True,
    mcp_read_only: bool = False,
    mcp_tool_prefix: str = "formula_",
) -> FastAPI:
    """构造 FastAPI 应用实例，便于生产部署与 pytest 集成测试复用。"""
    engine = FormulaEngine(
        formula_db=formula_db,
        workspace_root=workspace_root,
        workspace=workspace,
        runtime=runtime,
        scene=scene,
    )
    scheduler = FormulaScheduler(engine, tick_seconds=scheduler_tick)
    bus = MessageBusManager(engine)
    ai_harness = AgentHarness(engine, scheduler=scheduler, bus=bus)
    effective_auth_mode = (
        auth_mode if auth_mode is not None else os.environ.get("FORMULA_AUTH_MODE", "optional")
    )
    auth = AuthManager(engine.store, auth_mode=effective_auth_mode)

    mcp_server = None
    mcp_asgi_handler = None
    if enable_mcp:
        try:
            from .mcp_server import create_mcp_server, create_streamable_http_asgi_handler

            mcp_server = create_mcp_server(
                engine=engine,
                scheduler=scheduler,
                bus=bus,
                read_only=mcp_read_only,
                tool_prefix=mcp_tool_prefix,
                streamable_http_path="/mcp",
                stateless_http=True,
                json_response=True,
                disable_dns_rebinding_protection=True,
            )
            mcp_asgi_handler = create_streamable_http_asgi_handler(mcp_server)
        except ImportError:
            mcp_server = None
            mcp_asgi_handler = None

    from .runtime_log import configure_runtime_logger, render_runtime_log_viewer_html
    formula_log_dir = Path(str(engine.store.db_path)).resolve().parent / "logs"
    runtime_file_logger = configure_runtime_logger(formula_log_dir, module="formula", env_prefix="FORMULA")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_scheduler:
            scheduler.start()
        if bus.get_config().get("auto_start"):
            try:
                bus.start()
            except Exception as exc:
                runtime_file_logger.log("ERROR", "message_bus", "auto_start_failed", "服务启动期消息总线自动启动失败", exc=exc)
        async with AsyncExitStack() as stack:
            if mcp_server is not None:
                await stack.enter_async_context(mcp_server.session_manager.run())
            try:
                yield
            finally:
                bus.stop()
                scheduler.stop()

    app = FastAPI(
        title="Formula Studio API",
        version="0.1.0",
        description="基于多级 SQLite 数据库的公式定义、实时监视与计算引擎接口",
        lifespan=lifespan,
    )
    app.state.engine = engine
    app.state.scheduler = scheduler
    app.state.auth = auth
    app.state.bus = bus
    app.state.mcp = mcp_server
    app.state.ai_harness = ai_harness

    if mcp_asgi_handler is not None:
        # 同时挂载 POST /mcp 与 POST /api/mcp（Streamable HTTP，零 307 重定向）
        app.router.routes.append(
            Route("/mcp", endpoint=mcp_asgi_handler, methods=["GET", "POST", "DELETE"])
        )
        app.router.routes.append(
            Route("/api/mcp", endpoint=mcp_asgi_handler, methods=["GET", "POST", "DELETE"])
        )

    def _extract_token(request: Request) -> str | None:
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            tok = header[7:].strip()
            if tok:
                return tok
        return request.cookies.get(AUTH_COOKIE_NAME)

    def _get_session(request: Request) -> dict[str, Any]:
        return auth.resolve_session(_extract_token(request))

    def _require_engineer(request: Request) -> dict[str, Any]:
        session = _get_session(request)
        if not session["can_edit"]:
            raise HTTPException(
                status_code=403,
                detail="当前为只读值班权限，需要工程师账号登录后才能执行编辑、驱动或配置变更操作",
            )
        return session

    def _audit(
        request: Request,
        session: dict[str, Any] | None,
        action: str,
        *,
        target_type: str = "",
        target_id: str | int = "",
        target_name: str = "",
        detail: dict[str, Any] | None = None,
        status: str = "ok",
        actor_override: str | None = None,
        role_override: str | None = None,
    ) -> None:
        """统一记录关键业务与权限操作审计日志。"""
        sess = session if session is not None else _get_session(request)
        client_ip = request.client.host if request.client else ""
        try:
            engine.store.record_audit(
                actor=actor_override or sess.get("username") or "unknown",
                role=role_override or sess.get("role") or "viewer",
                action=action,
                target_type=target_type,
                target_id=target_id,
                target_name=target_name,
                detail=detail,
                status=status,
                client_ip=client_ip,
            )
        except Exception:
            pass

    @app.middleware("http")
    async def disable_web_asset_cache(request, call_next):
        response = await call_next(request)
        if (
            request.url.path in ("/", "/dashboard", "/definitions", "/monitor", "/manual")
            or request.url.path.startswith("/static/")
        ):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/api/export/dirs")
    def api_export_dirs(dir: str = Query(default="")):
        try:
            return list_export_dirs(engine.workspace_root, dir)
        except ExportError as exc:
            return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.post("/api/export/mkdir")
    def api_export_mkdir(payload: dict[str, Any] = Body(...)):
        try:
            return JSONResponse(
                status_code=201,
                content=create_export_dir(engine.workspace_root, payload.get("dir", ""), payload.get("name", "")),
            )
        except ExportError as exc:
            return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.post("/api/export/save")
    def api_export_save(payload: dict[str, Any] = Body(...)):
        try:
            return save_export_file(
                engine.workspace_root,
                rel_dir=payload.get("dir", ""),
                filename=payload.get("filename", ""),
                content=payload.get("content", ""),
                encoding=payload.get("encoding", "utf-8"),
                overwrite=bool(payload.get("overwrite", False)),
            )
        except ExportError as exc:
            return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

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

    # -------------------- 角色权限与会话认证 --------------------

    @app.get("/api/auth/me")
    def api_auth_me(request: Request):
        return _get_session(request)

    @app.post("/api/auth/login")
    def api_auth_login(req: LoginRequest, request: Request):
        user = auth.authenticate(req.username, req.password)
        if user is None:
            _audit(
                request,
                None,
                "auth.login",
                target_type="user",
                target_name=req.username,
                detail={"reason": "invalid_credentials"},
                status="failed",
                actor_override=req.username or "unknown",
                role_override="viewer",
            )
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        token = auth.issue_token(
            username=user["username"], role=user["role"], display_name=user["display_name"]
        )
        session = auth.resolve_session(token)
        _audit(
            request,
            session,
            "auth.login",
            target_type="user",
            target_name=user["username"],
            detail={"role": user["role"], "display_name": user["display_name"]},
        )
        resp = JSONResponse(content={**session, "token": token})
        resp.set_cookie(
            key=AUTH_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
        )
        return resp

    @app.post("/api/auth/lock-viewer")
    def api_auth_lock_viewer(request: Request):
        """一键进入只读值班锁定状态，防止值班机误改或误删。"""
        prev = _get_session(request)
        token = auth.issue_token(username="viewer", role="viewer", display_name="只读值班员")
        session = auth.resolve_session(token)
        _audit(
            request,
            prev,
            "auth.lock_viewer",
            target_type="session",
            target_name="viewer",
            detail={"from_role": prev.get("role")},
        )
        resp = JSONResponse(content={**session, "token": token})
        resp.set_cookie(
            key=AUTH_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
        )
        return resp

    @app.post("/api/auth/logout")
    def api_auth_logout(request: Request):
        prev = _get_session(request)
        _audit(request, prev, "auth.logout", target_type="session", target_name=prev.get("username", ""))
        session = auth.resolve_session(None)
        resp = JSONResponse(content=session)
        resp.delete_cookie(key=AUTH_COOKIE_NAME)
        return resp

    @app.post("/api/auth/change-password")
    def api_auth_change_password(
        req: ChangePasswordRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        target_user = (req.username or session["username"] or "engineer").strip()
        try:
            auth.change_password(target_user, req.old_password, req.new_password)
            _audit(
                request,
                session,
                "auth.change_password",
                target_type="user",
                target_name=target_user,
            )
            return {"updated": True, "username": target_user}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------- 系统元信息 --------------------

    @app.get("/api/meta")
    def get_meta(request: Request):
        return {
            "workspace_root": str(engine.workspace_root),
            "workspace": str(engine.workspace_root),
            "runtime": engine.runtime,
            "scene": engine.scene,
            "formula_db": str(engine.formula_db),
            "target_apps": engine.store.list_target_apps(),
            "roles": list(VALID_ROLES),
            "scheduler": scheduler.status(),
            "auth": _get_session(request),
            "slow_threshold_ms": engine.get_slow_threshold_ms(),
            "message_bus": bus.status(),
            "mcp": {
                "enabled": mcp_server is not None,
                "transport": "streamable-http",
                "endpoints": ["/mcp", "/api/mcp"] if mcp_server is not None else [],
                "tool_prefix": mcp_tool_prefix,
                "read_only": mcp_read_only,
            },
            "ai": ai_harness.get_public_config(),
        }

    # -------------------- 分类 CRUD --------------------

    @app.get("/api/types")
    def api_list_types():
        return {"items": engine.list_types()}

    @app.post("/api/types")
    def api_create_type(
        req: TypeCreateRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            created = engine.create_type(req.name, sort_order=req.sort_order, remark=req.remark)
            _audit(
                request,
                session,
                "type.create",
                target_type="formula_type",
                target_id=created["type_id"],
                target_name=created["name"],
            )
            return created
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/types/{type_id}")
    def api_update_type(
        type_id: int,
        req: TypeUpdateRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            updated = engine.update_type(
                type_id, name=req.name, sort_order=req.sort_order, remark=req.remark
            )
            _audit(
                request,
                session,
                "type.update",
                target_type="formula_type",
                target_id=type_id,
                target_name=updated["name"],
            )
            return updated
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/types/{type_id}")
    def api_delete_type(
        type_id: int,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            engine.delete_type(type_id)
            _audit(
                request,
                session,
                "type.delete",
                target_type="formula_type",
                target_id=type_id,
            )
            return {"deleted": True, "type_id": type_id}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/types/{type_id}/clear")
    def api_clear_type(
        type_id: int,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        removed = engine.clear_type_formulas(type_id)
        _audit(
            request,
            session,
            "type.clear",
            target_type="formula_type",
            target_id=type_id,
            detail={"cleared": removed},
        )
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
    def api_create_formula(
        req: FormulaPayload,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            data = req.model_dump(exclude_none=True)
            data["_author"] = session["username"]
            created = engine.create_formula(data)
            _audit(
                request,
                session,
                "formula.create",
                target_type="formula",
                target_id=created["id"],
                target_name=f"{created['code']} ({created['name']})",
                detail={"target_app": created["target_app"], "enabled": created["enabled"]},
            )
            return created
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/formulas/{formula_id}")
    def api_update_formula(
        formula_id: int,
        req: FormulaPayload,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            data = req.model_dump(exclude_none=True)
            data["_author"] = session["username"]
            updated = engine.update_formula(formula_id, data)
            _audit(
                request,
                session,
                "formula.update",
                target_type="formula",
                target_id=formula_id,
                target_name=f"{updated['code']} ({updated['name']})",
                detail={"enabled": updated["enabled"], "update_type": updated["update_type"]},
            )
            return updated
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/formulas/{formula_id}/copy")
    def api_copy_formula(
        formula_id: int,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            copied = engine.copy_formula(formula_id)
            _audit(
                request,
                session,
                "formula.copy",
                target_type="formula",
                target_id=copied["id"],
                target_name=f"{copied['code']} ({copied['name']})",
                detail={"source_id": formula_id},
            )
            return copied
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/formulas/{formula_id}")
    def api_delete_formula(
        formula_id: int,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            existing = engine.get_formula(formula_id)
            engine.delete_formula(formula_id)
            _audit(
                request,
                session,
                "formula.delete",
                target_type="formula",
                target_id=formula_id,
                target_name=(
                    f"{existing['code']} ({existing['name']})" if existing else str(formula_id)
                ),
            )
            return {"deleted": True, "formula_id": formula_id}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/formulas/batch-enable")
    def api_batch_enable(
        req: BatchEnableRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        changed = engine.store.batch_set_enabled(req.ids, req.enabled)
        _audit(
            request,
            session,
            "formula.batch_enable",
            target_type="formula",
            target_name=f"{len(req.ids)} 项",
            detail={"ids": req.ids[:50], "enabled": req.enabled, "updated": changed},
        )
        return {"updated": changed}

    @app.get("/api/export")
    def api_export():
        return engine.store.export_bundle()

    @app.post("/api/import")
    def api_import(
        req: ImportBundleRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            res = engine.store.import_bundle(req.bundle, overwrite=req.overwrite)
            _audit(
                request,
                session,
                "bundle.import",
                target_type="bundle",
                detail={**res, "overwrite": req.overwrite},
            )
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------- 公式版本快照、代码对比与回滚 --------------------

    @app.get("/api/formulas/{formula_id}/versions")
    def api_formula_versions(
        formula_id: int, limit: int = Query(default=50, ge=1, le=200)
    ):
        try:
            items = engine.list_formula_versions(formula_id, limit=limit)
            return {"formula_id": formula_id, "items": items}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/formulas/{formula_id}/versions/diff")
    def api_formula_versions_diff(
        formula_id: int,
        from_version_id: int = Query(...),
        to_version_id: int | None = Query(default=None),
    ):
        try:
            return engine.diff_formula_versions(
                formula_id,
                from_version_id=from_version_id,
                to_version_id=to_version_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/formulas/{formula_id}/versions/{version_id}/rollback")
    def api_formula_version_rollback(
        formula_id: int,
        version_id: int,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            restored = engine.rollback_formula_version(
                formula_id, version_id, author=session["username"]
            )
            _audit(
                request,
                session,
                "formula.rollback",
                target_type="formula",
                target_id=formula_id,
                target_name=f"{restored['code']} ({restored['name']})",
                detail={"target_version_id": version_id},
            )
            return restored
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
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
    def api_calc_single(
        formula_id: int,
        req: CalcSingleRequest | None = None,
        _session: dict[str, Any] = Depends(_require_engineer),
    ):
        write_back = True if req is None else req.write_back
        try:
            return engine.calc_formula(formula_id, write_back=write_back).to_dict()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/calc/all")
    def api_calc_all(
        req: CalcAllRequest | None = None,
        _session: dict[str, Any] = Depends(_require_engineer),
    ):
        r = req or CalcAllRequest()
        batch = engine.calc_all(
            formula_type=r.formula_type,
            target_app=r.target_app or None,
            only_enabled=r.only_enabled,
            write_back=r.write_back,
        )
        return batch.to_dict()

    # -------------------- 事件触发驱动、测点变位监听与消息总线直连 --------------------

    @app.get("/api/events/recent")
    def api_events_recent(limit: int = Query(default=50, ge=1, le=120)):
        return {
            "items": engine.get_recent_events(limit=limit),
            "watched_bindings": engine.list_watched_trigger_bindings(),
            "event_watch": scheduler.status().get("event_watch", {}),
            "message_bus": bus.status(),
        }

    @app.post("/api/events/trigger")
    def api_events_trigger(req: EventTriggerRequest, request: Request):
        """接收外部测点变位或指定编码事件，立即驱动关联及下游级联公式计算。"""
        if req.write_back:
            _require_engineer(request)
        pts = [p.model_dump() for p in req.points]
        return engine.trigger_by_events(
            points=pts,
            formula_codes=req.formula_codes,
            source=req.source or "api_event",
            cascade=req.cascade,
            write_back=req.write_back,
            only_enabled=req.only_enabled,
            only_trigger_type=req.only_trigger_type,
        )

    @app.post("/api/events/watch/start")
    def api_event_watch_start(
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        res = scheduler.set_event_watch(True)
        _audit(request, session, "event_watch.start", target_type="event_watch")
        return res

    @app.post("/api/events/watch/stop")
    def api_event_watch_stop(
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        res = scheduler.set_event_watch(False)
        _audit(request, session, "event_watch.stop", target_type="event_watch")
        return res

    @app.get("/api/events/bus/status")
    def api_bus_status():
        return bus.status()

    @app.put("/api/events/bus/config")
    def api_bus_update_config(
        req: MessageBusConfigRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        patch = req.model_dump(exclude_none=True)
        res = bus.update_config(patch)
        _audit(
            request,
            session,
            "bus.config",
            target_type="message_bus",
            target_name=res["config"]["protocol"],
            detail={"protocol": res["config"]["protocol"], "auto_start": res["config"]["auto_start"]},
        )
        return res

    @app.post("/api/events/bus/start")
    def api_bus_start(
        request: Request,
        req: MessageBusStartRequest | None = None,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        proto = req.protocol if req is not None else None
        try:
            res = bus.start(protocol=proto)
            _audit(
                request,
                session,
                "bus.start",
                target_type="message_bus",
                target_name=res["active_protocol"] or res["config"]["protocol"],
            )
            return res
        except (ValueError, RuntimeError) as exc:
            _audit(
                request,
                session,
                "bus.start",
                target_type="message_bus",
                target_name=proto or bus.get_config()["protocol"],
                detail={"error": str(exc)},
                status="failed",
            )
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/events/bus/stop")
    def api_bus_stop(
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        res = bus.stop()
        _audit(request, session, "bus.stop", target_type="message_bus")
        return res

    @app.post("/api/events/bus/simulate")
    def api_bus_simulate(req: MessageBusSimulateRequest, request: Request):
        """离线模拟一条 MQTT/Redis/Kafka 总线消息注入，便于无 Broker 时联调验证。"""
        cfg = bus.get_config()
        effective_write = cfg["write_back"] if req.write_back is None else bool(req.write_back)
        session: dict[str, Any] | None = None
        if effective_write:
            session = _require_engineer(request)
        try:
            evt = bus.handle_incoming_message(
                req.payload,
                protocol=req.protocol or cfg["protocol"],
                write_back_override=req.write_back,
            )
            _audit(
                request,
                session,
                "bus.simulate",
                target_type="message_bus",
                target_name=req.protocol or cfg["protocol"],
                detail={"matched": evt["matched_codes"], "total": evt["total"], "write_back": effective_write},
            )
            return {**evt, "bus": bus.status()}
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"消息 JSON 格式错误: {exc}") from exc

    # -------------------- 常用公式模板库 --------------------

    @app.get("/api/templates")
    def api_list_templates(
        category: str = Query(default=""),
        search: str = Query(default=""),
    ):
        items = engine.store.list_templates(category=category, search=search)
        all_items = engine.store.list_templates() if (category or search) else items
        categories = list(dict.fromkeys(it["category"] for it in all_items))
        return {"items": items, "total": len(items), "categories": categories}

    @app.post("/api/templates")
    def api_create_template(
        req: TemplateCreateRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            created = engine.store.create_template(
                req.model_dump(), author=session["username"]
            )
            _audit(
                request,
                session,
                "template.create",
                target_type="template",
                target_id=created["template_id"],
                target_name=created["name"],
                detail={"category": created["category"]},
            )
            return created
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/templates/{template_id}")
    def api_delete_template(
        template_id: int,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            tpl = engine.store.get_template(template_id)
            engine.store.delete_template(template_id)
            _audit(
                request,
                session,
                "template.delete",
                target_type="template",
                target_id=template_id,
                target_name=tpl["name"] if tpl else str(template_id),
            )
            return {"deleted": True, "template_id": template_id}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/templates/{template_id}/apply")
    def api_apply_template(
        template_id: int,
        request: Request,
        req: TemplateApplyRequest | None = None,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            overrides = req.model_dump(exclude_none=True) if req is not None else {}
            created = engine.store.apply_template_to_new_formula(
                template_id, overrides=overrides, author=session["username"]
            )
            _audit(
                request,
                session,
                "template.apply",
                target_type="formula",
                target_id=created["id"],
                target_name=f"{created['code']} ({created['name']})",
                detail={"template_id": template_id},
            )
            return created
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------- 完整操作审计与报表导出 --------------------

    @app.get("/api/audit/logs")
    def api_audit_logs(
        start_time: str = Query(default=""),
        end_time: str = Query(default=""),
        action: str = Query(default=""),
        actor: str = Query(default=""),
        search: str = Query(default=""),
        limit: int = Query(default=200, ge=1, le=2000),
    ):
        return engine.store.query_audit_logs(
            start_time=start_time,
            end_time=end_time,
            action=action,
            actor=actor,
            search=search,
            limit=limit,
        )

    @app.get("/api/audit/export")
    def api_audit_export(
        format: str = Query(default="csv", pattern="^(csv|json)$"),
        start_time: str = Query(default=""),
        end_time: str = Query(default=""),
        action: str = Query(default=""),
        actor: str = Query(default=""),
        search: str = Query(default=""),
    ):
        """按时间区间与条件导出完整操作审计报表（支持 Excel 友好 CSV 与结构化 JSON）。"""
        filters = {
            "start_time": start_time,
            "end_time": end_time,
            "action": action,
            "actor": actor,
            "search": search,
        }
        if format == "json":
            data = engine.store.query_audit_logs(**filters, limit=5000)
            payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            return Response(
                content=payload,
                media_type="application/json; charset=utf-8",
                headers={
                    "Content-Disposition": 'attachment; filename="Formula_Studio_Audit.json"',
                    "Cache-Control": "no-cache",
                },
            )
        csv_bytes = engine.store.export_audit_csv(**filters)
        return Response(
            content=csv_bytes,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="Formula_Studio_Audit.csv"',
                "Cache-Control": "no-cache",
            },
        )

    # -------------------- 计算性能统计与慢计算阈值 --------------------

    @app.get("/api/performance")
    def api_performance(
        threshold_ms: float | None = Query(default=None, ge=0.5, le=60000.0),
        limit: int = Query(default=100, ge=1, le=500),
        sort_by: str = Query(default="p95_ms"),
    ):
        return engine.get_performance_stats(
            threshold_ms=threshold_ms, limit=limit, sort_by=sort_by
        )

    @app.put("/api/settings/performance")
    def api_update_performance_settings(
        req: PerformanceSettingsRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        saved = engine.set_slow_threshold_ms(req.slow_threshold_ms)
        _audit(
            request,
            session,
            "perf.threshold",
            target_type="setting",
            target_name="slow_threshold_ms",
            detail={"slow_threshold_ms": saved},
        )
        return {"slow_threshold_ms": saved}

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

    @app.get("/runtime-logs", response_class=HTMLResponse)
    def runtime_logs_viewer():
        return HTMLResponse(
            render_runtime_log_viewer_html(
                module_title="Formula 运行日志文件 (.log)",
                api_prefix="/api/runtime-logs",
                back_url="/",
            )
        )

    @app.get("/api/runtime-logs/files")
    def api_runtime_log_files(date: str = "", name: str = ""):
        return runtime_file_logger.list_files(date_str=date, name_filter=name)

    @app.get("/api/runtime-logs/read")
    def api_runtime_log_read(
        file: str = "",
        date: str = "",
        name: str = "",
        level: str = "",
        type: str = "",
        keyword: str = "",
        limit: int = Query(default=500, ge=1, le=5000),
        order: str = "desc",
    ):
        try:
            return runtime_file_logger.read_logs(
                file_name=file,
                date_str=date,
                name_filter=name,
                level=level,
                log_type=type,
                keyword=keyword,
                limit=limit,
                order=order,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/runtime-logs/download")
    def api_runtime_log_download(file: str = ""):
        try:
            fpath = runtime_file_logger.resolve_file_path(file)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(
            content=fpath.read_bytes(),
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fpath.name}"'},
        )

    @app.get("/api/runtime-logs/config")
    def api_runtime_log_config():
        return runtime_file_logger.get_config()

    @app.put("/api/runtime-logs/config")
    def api_runtime_log_set_config(payload: dict[str, Any]):
        if "retention_days" not in payload:
            raise HTTPException(status_code=400, detail="缺少 retention_days 参数")
        try:
            return runtime_file_logger.set_retention_days(payload["retention_days"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/runtime-logs/cleanup")
    def api_runtime_log_cleanup():
        return runtime_file_logger.cleanup_expired(force=True)

    @app.get("/api/logs")
    def api_logs(limit: int = Query(default=100, ge=1, le=500), status: str = Query(default="")):
        return {"items": engine.store.get_recent_logs(limit=limit, status=status)}

    @app.delete("/api/history")
    def api_clear_history(
        request: Request,
        formula_id: int | None = Query(default=None),
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        removed = engine.store.clear_history(formula_id=formula_id)
        _audit(
            request,
            session,
            "history.clear",
            target_type="history",
            target_id=formula_id if formula_id is not None else "all",
            detail={"cleared": removed},
        )
        return {"cleared": removed}

    @app.get("/api/scheduler/status")
    def api_scheduler_status():
        return scheduler.status()

    @app.post("/api/scheduler/start")
    def api_scheduler_start(
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        scheduler.start()
        _audit(request, session, "scheduler.start", target_type="scheduler")
        return scheduler.status()

    @app.post("/api/scheduler/stop")
    def api_scheduler_stop(
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        scheduler.stop()
        _audit(request, session, "scheduler.stop", target_type="scheduler")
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

    # -------------------- DeepSeek + Agent Harness AI 助手 --------------------

    def _sse_pack(event: dict[str, Any]) -> str:
        ev_type = event.get("type", "message")
        return f"event: {ev_type}\ndata: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"

    def _get_ai_owner_id(request: Request) -> str:
        """解析 AI 独立终端隔离命名空间（优先 X-AI-Client-Id，兼容无头旧调用）。"""
        raw = (request.headers.get("x-ai-client-id") or "").strip()
        if not raw:
            return "default"
        cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("_", "-", ".", ":"))[:64]
        return cleaned or "default"

    @app.get("/api/ai/config")
    def api_ai_get_config():
        return ai_harness.get_public_config()

    @app.get("/api/ai/runtime")
    def api_ai_get_runtime(request: Request):
        oid = _get_ai_owner_id(request)
        return {
            "owner_id": oid,
            **ai_harness.get_runtime_stats(owner_id=oid),
        }

    @app.put("/api/ai/config")
    def api_ai_update_config(
        req: AIConfigUpdateRequest,
        request: Request,
        session: dict[str, Any] = Depends(_require_engineer),
    ):
        patch = req.model_dump(exclude_none=True)
        saved = ai_harness.update_config(patch)
        _audit(
            request,
            session,
            "ai.config",
            target_type="ai_harness",
            target_name=saved["model"],
            detail={
                "model": saved["model"],
                "base_url": saved["base_url"],
                "approval_mode": saved["approval_mode"],
                "max_steps": saved["max_steps"],
                "has_api_key": saved["has_api_key"],
            },
        )
        return saved

    @app.post("/api/ai/test")
    async def api_ai_test_connection(
        req: AITestRequest | None = None,
        _session: dict[str, Any] = Depends(_require_engineer),
    ):
        try:
            override = req.model_dump(exclude_none=True) if req is not None else {}
            return await ai_harness.test_connection(override)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/ai/sessions")
    def api_ai_list_sessions(
        request: Request,
        limit: int = Query(default=40, ge=1, le=200),
    ):
        oid = _get_ai_owner_id(request)
        return {"owner_id": oid, "items": engine.store.list_ai_sessions(limit=limit, owner_id=oid)}

    @app.post("/api/ai/sessions")
    def api_ai_create_session(
        request: Request,
        req: AISessionCreateRequest | None = None,
    ):
        oid = _get_ai_owner_id(request)
        sid = f"ai_{uuid.uuid4().hex[:12]}"
        model = (req.model if req and req.model else ai_harness.get_public_config()["model"])
        title = (req.title if req and req.title else "新会话")
        return engine.store.create_ai_session(sid, title=title, model=model, owner_id=oid)

    @app.get("/api/ai/sessions/{session_id}/messages")
    def api_ai_list_messages(
        session_id: str,
        request: Request,
        limit: int = Query(default=200, ge=1, le=500),
    ):
        oid = _get_ai_owner_id(request)
        sess = engine.store.get_ai_session(session_id, owner_id=oid)
        if sess is None:
            raise HTTPException(status_code=404, detail=f"AI 会话不存在: {session_id}")
        return {
            "session": sess,
            "items": engine.store.list_ai_messages(session_id, limit=limit, owner_id=oid),
        }

    @app.delete("/api/ai/sessions/{session_id}")
    def api_ai_delete_session(session_id: str, request: Request):
        oid = _get_ai_owner_id(request)
        deleted = engine.store.delete_ai_session(session_id, owner_id=oid)
        return {"deleted": deleted, "session_id": session_id}

    @app.get("/api/ai/turns")
    def api_ai_list_turns(
        request: Request,
        session_id: str | None = Query(default=None),
        limit: int = Query(default=120, ge=1, le=300),
    ):
        """按指令轮次列出当前终端的历史指令与结果摘要。"""
        oid = _get_ai_owner_id(request)
        return {
            "owner_id": oid,
            "items": engine.store.list_ai_turns(owner_id=oid, session_id=session_id, limit=limit),
        }

    @app.delete("/api/ai/turns/{turn_id}")
    def api_ai_delete_turn(turn_id: str, request: Request):
        """删除当前终端的指定单条历史指令。"""
        oid = _get_ai_owner_id(request)
        deleted = engine.store.delete_ai_turns([turn_id], owner_id=oid)
        return {"deleted": deleted, "turn_id": turn_id}

    @app.post("/api/ai/turns/delete")
    def api_ai_batch_delete_turns(req: AITurnsDeleteRequest, request: Request):
        """批量删除或清空当前终端的历史指令（严禁跨用户影响其他终端）。"""
        oid = _get_ai_owner_id(request)
        if req.clear_all:
            deleted = engine.store.clear_ai_history(owner_id=oid, keep_turn_ids=req.keep_turn_ids)
            return {"deleted": deleted, "clear_all": True}
        deleted = engine.store.delete_ai_turns(req.turn_ids, owner_id=oid)
        return {"deleted": deleted, "clear_all": False}

    @app.post("/api/ai/runs/{run_id}/steer")
    def api_ai_steer_run(run_id: str, req: AISteerRequest, request: Request):
        """向当前终端正在运行的对话流实时插入补充/修正指令。"""
        oid = _get_ai_owner_id(request)
        res = ai_harness.steer_run(run_id, req.text, owner_id=oid)
        if res.get("reason") == "forbidden":
            raise HTTPException(status_code=403, detail="无权向其他终端正在执行的指令插入内容")
        return res

    @app.post("/api/ai/chat/stream")
    async def api_ai_chat_stream(req: AIChatRequest, request: Request):
        """流式 SSE 对话入口（按 X-AI-Client-Id 独立隔离，结合用户角色执行只读拦截或审批门控）。"""
        sess = _get_session(request)
        oid = _get_ai_owner_id(request)

        async def _gen():
            async for ev in ai_harness.chat_stream(
                message=req.message,
                session_id=req.session_id,
                turn_id=req.turn_id,
                model_override=req.model,
                ui_context=req.ui_context,
                actor=sess.get("username") or "engineer",
                role=sess.get("role") or "viewer",
                can_edit=bool(sess.get("can_edit")),
                owner_id=oid,
            ):
                yield _sse_pack(ev)

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/ai/approvals/{approval_id}/resolve")
    async def api_ai_resolve_approval(
        approval_id: str,
        req: AIApprovalResolveRequest,
        request: Request,
    ):
        """工程师批准或拒绝挂起的高危写/控机工具调用，并以 SSE 流式续跑后续推理。"""
        sess = _require_engineer(request) if req.approved else _get_session(request)
        oid = _get_ai_owner_id(request)

        async def _gen():
            async for ev in ai_harness.resolve_approval_stream(
                approval_id=approval_id,
                approved=req.approved,
                actor=sess.get("username") or "engineer",
                role=sess.get("role") or "viewer",
                can_edit=bool(sess.get("can_edit")),
                owner_id=oid,
            ):
                yield _sse_pack(ev)

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app
