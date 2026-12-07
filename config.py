"""全平台统一格式运行配置模块（workspace + runtime + scene + host + port/ports）· FORMULA。

结构约定：
1. 【公共标准段】与全平台各模块格式完全一致，管理 ``WORKSPACE``、``RUNTIME``、``SCENE``、
   ``HOST``、``PORT`` 与多服务 ``PORTS``；
2. 【模块专有扩展段】保留 Formula 既有的 ``FormulaConfig``、``build_formula_db_path()``、
   ``normalize_relative_db_path()``、``resolve_db_path()`` 与 ``DEFAULT_*`` 兼容常量。
"""

from __future__ import annotations

import argparse
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Mapping

# ==================== 1. 公共基础配置（统一由上级公共 config.py 下发） ====================
MODULE_NAME: str = "formula"
ENV_PREFIX: str = "FORMULA"

# 本模块仓库根目录（用于解析相对路径形式的 WORKSPACE）
PROJECT_ROOT: Path = Path(__file__).resolve().parent


def _load_platform_defaults(
    module_name: str,
    project_root: Path,
    fallback: Mapping[str, object],
) -> dict[str, object]:
    """优先从上级公共 config.py（如 D:\\codex\\config.py）加载公用字段，缺失时平滑回退。"""
    import importlib.util
    import sys

    shared_path = project_root.parent / "config.py"
    if shared_path.is_file():
        mod_key = "_codex_platform_config"
        shared_mod = sys.modules.get(mod_key)
        cached_file = getattr(shared_mod, "__file__", None) if shared_mod is not None else None
        if shared_mod is None or not cached_file or Path(cached_file).resolve() != shared_path.resolve():
            spec = importlib.util.spec_from_file_location(mod_key, shared_path)
            if spec is not None and spec.loader is not None:
                loaded = importlib.util.module_from_spec(spec)
                sys.modules[mod_key] = loaded
                spec.loader.exec_module(loaded)
                shared_mod = loaded
        getter = getattr(shared_mod, "get_module_config", None)
        if callable(getter):
            return dict(getter(module_name, project_root=project_root, fallback=fallback))
    return {
        "workspace": fallback["workspace"],
        "runtime": fallback["runtime"],
        "scene": fallback["scene"],
        "host": fallback["host"],
        "port": fallback["port"],
        "ports": dict(fallback["ports"]),  # type: ignore[arg-type]
    }


# 默认工作区 / 运行态 / 场景 / 监听地址 / 端口统一从公共 config.py 读取（独立部署无上级文件时使用兜底）
_PLATFORM_DEFAULTS = _load_platform_defaults(
    MODULE_NAME,
    PROJECT_ROOT,
    fallback={
        "workspace": "../workspace",
        "runtime": "realtime",
        "scene": "qinling",
        "host": "127.0.0.1",
        "port": 8879,
        "ports": {"web": 8879, "mcp": 8880},
    },
)
WORKSPACE: str = str(_PLATFORM_DEFAULTS["workspace"])
RUNTIME: str = str(_PLATFORM_DEFAULTS["runtime"])
SCENE: str = str(_PLATFORM_DEFAULTS["scene"])
HOST: str = str(_PLATFORM_DEFAULTS["host"])
PORT: int = int(_PLATFORM_DEFAULTS["port"])  # type: ignore[arg-type]
PORTS: dict[str, int] = {str(k): int(v) for k, v in dict(_PLATFORM_DEFAULTS["ports"]).items()}  # type: ignore[arg-type]


# ==================== 2. 公共标准配置核心（跨模块格式完全一致） ====================
def normalize_subpath(value: str | os.PathLike[str] | None, *, field_name: str = "subpath") -> str:
    """规范化并校验相对子路径（runtime / scene），禁止绝对路径与向上穿越（..）。"""
    if value is None:
        return ""
    raw = os.fspath(value).strip()
    if not raw or raw in (".", "./", ".\\"):
        return ""
    if PureWindowsPath(raw).is_absolute() or PurePosixPath(raw).is_absolute() or raw.startswith(("/", "\\")):
        raise ValueError(f"{field_name} 必须是相对子路径，不能使用绝对路径：{raw!r}")
    parts: list[str] = []
    for part in raw.replace("\\", "/").split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise ValueError(f"{field_name} 不能包含向上穿越路径 '..'：{raw!r}")
        parts.append(part)
    return "/".join(parts)


def normalize_host(value: str | None, *, default: str = HOST) -> str:
    if value is None:
        return str(default).strip() or "127.0.0.1"
    text = str(value).strip()
    return text if text else (str(default).strip() or "127.0.0.1")


def normalize_port(value: int | str | None, *, default: int = PORT) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        port = int(default)
    elif isinstance(value, bool):
        raise ValueError(f"port 必须为 1..65535 的整数，不能为布尔值：{value!r}")
    else:
        try:
            port = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"port 必须为 1..65535 的整数：{value!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"port 超出合法范围（1..65535）：{port}")
    return port


def _normalize_service_key(service: str) -> str:
    key = str(service).strip().lower()
    if not key:
        raise ValueError("service 标识不能为空")
    return key


def _service_env_token(service: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", _normalize_service_key(service)).strip("_").upper()


def _resolve_workspace_path(
    value: str | os.PathLike[str],
    *,
    base_dir: Path | None = None,
) -> Path:
    path = Path(os.fspath(value)).expanduser()
    if not path.is_absolute():
        anchor = base_dir.resolve() if base_dir is not None else PROJECT_ROOT
        path = anchor / path
    return Path(os.path.abspath(path))


@dataclass(frozen=True)
class BaseRuntimeConfig:
    """全平台统一运行配置基类（workspace / runtime / scene / host / port + 多服务 ports）。"""

    workspace: Path
    runtime: str
    scene: str
    host: str
    port: int
    ports: tuple[tuple[str, int], ...] = ()
    overridden: bool = False
    path_overridden: bool = False

    @property
    def ports_dict(self) -> dict[str, int]:
        return dict(self.ports)

    def get_port(self, service: str | None = None) -> int:
        if service is None or not str(service).strip():
            return self.port
        key = _normalize_service_key(service)
        return self.ports_dict.get(key, self.port)

    @property
    def scene_root_dir(self) -> Path:
        """当前场景共享根目录（``<workspace>/<scene>``；``scene`` 为空时等于 ``workspace``）。"""
        target = Path(os.path.abspath(self.workspace / self.scene)) if self.scene else self.workspace
        try:
            target.relative_to(self.workspace)
        except ValueError as exc:
            raise ValueError(f"scene 路径不能超出 workspace 根目录：{self.scene!r}") from exc
        return target

    @property
    def runtime_dir(self) -> Path:
        """当前场景运行态目录（``<workspace>[/<scene>][/<runtime>]``）。"""
        base = self.scene_root_dir
        target = Path(os.path.abspath(base / self.runtime)) if self.runtime else base
        try:
            target.relative_to(self.workspace)
        except ValueError as exc:
            raise ValueError(f"runtime 路径不能超出 workspace 根目录：{self.runtime!r}") from exc
        return target

    @property
    def scene_dir(self) -> Path:
        """当前场景生效根目录（``<workspace>[/<scene>][/<runtime>]``，等同于 ``runtime_dir``）。"""
        return self.runtime_dir

    @property
    def sqldb_dir(self) -> Path:
        return self.scene_dir / "sqldb"

    def to_dict(self) -> dict[str, object]:
        return {
            "module": MODULE_NAME,
            "workspace": str(self.workspace),
            "runtime": self.runtime,
            "scene": self.scene,
            "host": self.host,
            "port": self.port,
            "ports": self.ports_dict,
            "scene_dir": str(self.scene_dir),
            "sqldb_dir": str(self.sqldb_dir),
        }


# ==================== 3. 模块专有配置与路径扩展区（FORMULA 专有配置与兼容） ====================
@dataclass(frozen=True)
class RuntimeConfig(BaseRuntimeConfig):
    """Formula 模块运行配置：扩展公式库路径属性。"""

    @property
    def formula_db_path(self) -> Path:
        """公式定义数据库路径（``<scene_dir>/sqldb/formula/formula.db``）。"""
        return self.sqldb_dir / "formula" / "formula.db"


ALLOWED_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")


def get_default_workspace() -> Path:
    """向后兼容：获取当前 config.py 中配置的默认 workspace 路径。"""
    return _resolve_workspace_path(WORKSPACE)


def get_default_runtime() -> str:
    """获取当前 config.py 中配置的默认 runtime 名称。"""
    return normalize_subpath(RUNTIME, field_name="runtime")


def get_default_scene() -> str:
    """向后兼容：获取当前 config.py 中配置的默认 scene 名称。"""
    val = str(SCENE).strip()
    if not val:
        raise ValueError("config.py 中的 SCENE 不能为空")
    return val


def build_formula_db_path(
    workspace: str | Path | None = None,
    scene: str | None = None,
    *,
    runtime: str | None = None,
) -> Path:
    """根据 workspace、scene 与 runtime 动态推导公式库路径（``<workspace>[/<scene>][/<runtime>]/sqldb/formula/formula.db``）。"""
    ws = _resolve_workspace_path(workspace) if (workspace is not None and str(workspace).strip()) else get_workspace()
    rt = normalize_subpath(runtime, field_name="runtime") if runtime is not None else get_runtime()
    sc = normalize_subpath(scene, field_name="scene") if (scene is not None and str(scene).strip()) else (get_scene() or get_default_scene())
    base = ws / sc if sc else ws
    target = base / rt if rt else base
    return target / "sqldb" / "formula" / "formula.db"


DEFAULT_WORKSPACE_ROOT: Path = get_default_workspace()
DEFAULT_SCENE: str = SCENE
DEFAULT_HOST: str = HOST
DEFAULT_PORT: int = normalize_port(os.environ.get("FORMULA_PORT"), default=PORT)
DEFAULT_FORMULA_DB: Path = build_formula_db_path(WORKSPACE, SCENE, runtime=RUNTIME)


def add_workspace_scene_args(
    parser: argparse.ArgumentParser,
    *,
    include_formula_db: bool = True,
) -> argparse.ArgumentParser:
    """向后兼容：为 Formula 入口程序注册 workspace / runtime / scene 及可选 --formula-db 参数。"""
    add_config_arguments(parser, include_server=False)
    if include_formula_db:
        parser.add_argument(
            "--formula-db",
            dest="formula_db",
            default=None,
            help="公式定义 SQLite 数据库路径（未指定时按 workspace / runtime / scene 自动推导）",
        )
    return parser


@dataclass(frozen=True)
class FormulaConfig:
    """公式服务与计算引擎运行配置（向后兼容数据结构）。"""

    workspace_root: Path = DEFAULT_WORKSPACE_ROOT
    scene: str = DEFAULT_SCENE
    formula_db: Path = DEFAULT_FORMULA_DB
    runtime: str = RUNTIME
    history_limit_per_formula: int = 500
    scheduler_tick_seconds: float = 1.0

    @property
    def workspace(self) -> Path:
        return self.workspace_root

    @property
    def scene_dir(self) -> Path:
        base = self.workspace_root / self.scene if self.scene else self.workspace_root
        return base / self.runtime if self.runtime else base

    @property
    def sqldb_dir(self) -> Path:
        return self.scene_dir / "sqldb"

    @classmethod
    def from_env(
        cls,
        workspace_root: str | Path | None = None,
        formula_db: str | Path | None = None,
        *,
        workspace: str | Path | None = None,
        runtime: str | None = None,
        scene: str | None = None,
    ) -> "FormulaConfig":
        """按「显式参数 > configure 覆盖 / 环境变量 > config.py 默认值」优先级构造配置对象。"""
        explicit_ws = workspace if workspace is not None and str(workspace).strip() else workspace_root
        ws = get_workspace(explicit_ws)
        rt = get_runtime(runtime)

        if scene is not None and str(scene).strip():
            sc = normalize_subpath(scene, field_name="scene")
        else:
            sc = get_scene() or get_default_scene()

        if formula_db is not None and str(formula_db).strip():
            fdb = Path(formula_db)
        else:
            has_explicit = (
                (explicit_ws is not None and str(explicit_ws).strip() != "")
                or (runtime is not None)
                or (scene is not None and str(scene).strip() != "")
                or get_config().path_overridden
            )
            env_fdb = "" if has_explicit else os.environ.get("FORMULA_DB_PATH", "").strip()
            fdb = Path(env_fdb) if env_fdb else build_formula_db_path(ws, sc, runtime=rt)

        return cls(workspace_root=ws.resolve(), scene=sc, formula_db=fdb.resolve(), runtime=rt)


def normalize_relative_db_path(db_path: str | Path, workspace_root: Path) -> str:
    """将数据库路径规范为相对工作根目录的 POSIX 路径，并防止越权路径穿越。"""
    raw = str(db_path).strip().replace("\\", "/")
    if not raw:
        raise ValueError("数据库路径不能为空")
    root = workspace_root.resolve()
    candidate = Path(raw)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (root / raw).resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"数据库路径超出工作根目录范围: {db_path}") from exc
    if resolved.suffix.lower() not in ALLOWED_DB_SUFFIXES:
        raise ValueError(f"仅支持 SQLite 数据库文件 ({', '.join(ALLOWED_DB_SUFFIXES)}): {db_path}")
    return rel.as_posix()


def resolve_db_path(db_path: str | Path, workspace_root: Path) -> Path:
    """将相对或绝对数据库路径解析为工作根目录内的安全绝对路径。"""
    rel = normalize_relative_db_path(db_path, workspace_root)
    return (workspace_root.resolve() / rel).resolve()


# ==================== 4. 公共运行时管理与统一 CLI 参数接口 ====================
ConfigListener = Callable[[RuntimeConfig], None]

_CONFIG_LOCK = threading.RLock()
_LISTENERS: list[ConfigListener] = []


def _read_env(*names: str) -> str | None:
    for name in names:
        if name in os.environ:
            return os.environ[name]
    return None


def _default_ports_map() -> dict[str, int]:
    merged: dict[str, int] = {}
    for key, val in PORTS.items():
        merged[_normalize_service_key(key)] = normalize_port(val, default=PORT)
    if not merged:
        merged["default"] = normalize_port(PORT, default=PORT)
    return merged


def resolve_config(
    workspace: str | os.PathLike[str] | None = None,
    runtime: str | os.PathLike[str] | None = None,
    scene: str | os.PathLike[str] | None = None,
    host: str | None = None,
    port: int | str | None = None,
    *,
    service: str | None = None,
    ports: Mapping[str, int | str] | None = None,
    use_env: bool = True,
    base_dir: Path | None = None,
) -> RuntimeConfig:
    """无副作用地解析生效配置：显式参数 > 环境变量 > 本模块默认常量。"""
    prefix = ENV_PREFIX.strip().upper()
    ws_override = workspace is not None and bool(os.fspath(workspace).strip())
    rt_override = runtime is not None
    sc_override = scene is not None
    host_override = host is not None and bool(str(host).strip())
    port_override = port is not None and (not isinstance(port, str) or bool(port.strip()))
    ports_override = bool(ports)

    if ws_override:
        ws_raw: str | os.PathLike[str] = workspace  # type: ignore[assignment]
    else:
        env_ws = _read_env(f"{prefix}_WORKSPACE", f"{prefix}_WORKSPACE_ROOT") if (use_env and prefix) else None
        ws_raw = env_ws.strip() if (env_ws is not None and env_ws.strip()) else WORKSPACE

    if rt_override:
        rt_raw = runtime
    else:
        env_rt = _read_env(f"{prefix}_RUNTIME", f"{prefix}_RUNTIME_NAME") if (use_env and prefix) else None
        rt_raw = env_rt if env_rt is not None else RUNTIME

    if sc_override:
        sc_raw = scene
    else:
        env_sc = _read_env(f"{prefix}_SCENE", f"{prefix}_SCENE_NAME") if (use_env and prefix) else None
        sc_raw = env_sc if env_sc is not None else SCENE

    if host_override:
        host_raw: str | None = host
    else:
        env_host = _read_env(f"{prefix}_HOST") if (use_env and prefix) else None
        host_raw = env_host if (env_host is not None and env_host.strip()) else HOST

    resolved_ports = _default_ports_map()
    if use_env and prefix:
        for svc_key, default_p in list(resolved_ports.items()):
            env_svc_port = _read_env(f"{prefix}_{_service_env_token(svc_key)}_PORT")
            if env_svc_port is not None and env_svc_port.strip():
                resolved_ports[svc_key] = normalize_port(env_svc_port, default=default_p)
    if ports:
        for svc_key, val in ports.items():
            norm_key = _normalize_service_key(svc_key)
            resolved_ports[norm_key] = normalize_port(val, default=resolved_ports.get(norm_key, PORT))

    svc_key = _normalize_service_key(service) if (service is not None and str(service).strip()) else None
    if svc_key is not None:
        default_svc_port = resolved_ports.get(svc_key, normalize_port(PORT, default=PORT))
        if port_override:
            active_port = normalize_port(port, default=default_svc_port)
        elif use_env and prefix:
            env_specific = _read_env(f"{prefix}_{_service_env_token(svc_key)}_PORT")
            active_port = normalize_port(env_specific, default=default_svc_port) if (env_specific is not None and env_specific.strip()) else default_svc_port
        else:
            active_port = default_svc_port
        resolved_ports[svc_key] = active_port
    else:
        if port_override:
            active_port = normalize_port(port, default=PORT)
        else:
            env_port = _read_env(f"{prefix}_PORT") if (use_env and prefix) else None
            active_port = normalize_port(env_port, default=PORT) if (env_port is not None and env_port.strip()) else normalize_port(PORT, default=PORT)
        if port_override and not ports_override:
            for k, v in PORTS.items():
                if v == PORT:
                    resolved_ports[_normalize_service_key(k)] = active_port
                    break

    path_overridden = ws_override or rt_override or sc_override
    return RuntimeConfig(
        workspace=_resolve_workspace_path(ws_raw, base_dir=base_dir),
        runtime=normalize_subpath(rt_raw, field_name="runtime"),
        scene=normalize_subpath(sc_raw, field_name="scene"),
        host=normalize_host(host_raw, default=HOST),
        port=active_port,
        ports=tuple(resolved_ports.items()),
        overridden=path_overridden or host_override or port_override or ports_override,
        path_overridden=path_overridden,
    )


_ACTIVE_CONFIG: RuntimeConfig = resolve_config()


def get_config() -> RuntimeConfig:
    with _CONFIG_LOCK:
        return _ACTIVE_CONFIG


def get_workspace(override: str | os.PathLike[str] | None = None) -> Path:
    if override is not None and os.fspath(override).strip():
        return _resolve_workspace_path(override)
    return resolve_config().workspace if not get_config().path_overridden else get_config().workspace


def get_runtime(override: str | os.PathLike[str] | None = None) -> str:
    if override is not None:
        return normalize_subpath(override, field_name="runtime")
    return resolve_config().runtime if not get_config().path_overridden else get_config().runtime


def get_scene(override: str | os.PathLike[str] | None = None) -> str:
    if override is not None:
        return normalize_subpath(override, field_name="scene")
    return resolve_config().scene if not get_config().path_overridden else get_config().scene


def get_host(override: str | None = None) -> str:
    if override is not None and str(override).strip():
        return normalize_host(override, default=HOST)
    return resolve_config().host if not get_config().overridden else get_config().host


def get_port(service: str | None = None, *, override: int | str | None = None) -> int:
    base_cfg = resolve_config(service=service) if not get_config().overridden else get_config()
    base_port = base_cfg.get_port(service)
    if override is not None and (not isinstance(override, str) or override.strip()):
        return normalize_port(override, default=base_port)
    return base_port


def get_ports() -> dict[str, int]:
    return resolve_config().ports_dict if not get_config().overridden else get_config().ports_dict


def get_scene_dir(
    workspace: str | os.PathLike[str] | None = None,
    runtime: str | os.PathLike[str] | None = None,
    scene: str | os.PathLike[str] | None = None,
) -> Path:
    current = get_config()
    if workspace is None and runtime is None and scene is None:
        return resolve_config().scene_dir if not current.path_overridden else current.scene_dir
    return RuntimeConfig(
        workspace=get_workspace(workspace),
        runtime=get_runtime(runtime),
        scene=get_scene(scene),
        host=current.host,
        port=current.port,
        ports=current.ports,
        overridden=True,
        path_overridden=True,
    ).scene_dir


def get_sqldb_dir(
    workspace: str | os.PathLike[str] | None = None,
    runtime: str | os.PathLike[str] | None = None,
    scene: str | os.PathLike[str] | None = None,
) -> Path:
    return get_scene_dir(workspace=workspace, runtime=runtime, scene=scene) / "sqldb"


def register_config_listener(listener: ConfigListener) -> None:
    with _CONFIG_LOCK:
        if listener not in _LISTENERS:
            _LISTENERS.append(listener)


def configure(
    workspace: str | os.PathLike[str] | None = None,
    runtime: str | os.PathLike[str] | None = None,
    scene: str | os.PathLike[str] | None = None,
    host: str | None = None,
    port: int | str | None = None,
    *,
    service: str | None = None,
    ports: Mapping[str, int | str] | None = None,
    use_env: bool = True,
) -> RuntimeConfig:
    global _ACTIVE_CONFIG
    cfg = resolve_config(
        workspace=workspace,
        runtime=runtime,
        scene=scene,
        host=host,
        port=port,
        service=service,
        ports=ports,
        use_env=use_env,
    )
    with _CONFIG_LOCK:
        _ACTIVE_CONFIG = cfg
        listeners = tuple(_LISTENERS)
    for listener in listeners:
        listener(cfg)
    return cfg


def reset_config(*, use_env: bool = True) -> RuntimeConfig:
    return configure(workspace=None, runtime=None, scene=None, host=None, port=None, use_env=use_env)


def add_config_arguments(
    parser: argparse.ArgumentParser,
    *,
    service: str | None = None,
    include_server: bool = True,
) -> argparse.ArgumentParser:
    parser.add_argument(
        "--workspace", "--workspace-root", "--workspace-dir",
        dest="workspace", default=None,
        help=f"工作区根目录路径（未指定时默认使用 config.WORKSPACE: {WORKSPACE}）",
    )
    parser.add_argument(
        "--runtime", "--runtime-name",
        dest="runtime", default=None,
        help=f"运行态目录名称，空串表示跳过（默认 config.RUNTIME: {RUNTIME!r}）",
    )
    parser.add_argument(
        "--scene", "--scene-name", "--scenario",
        dest="scene", default=None,
        help=f"场景名称或子路径，空串表示跳过（默认 config.SCENE: {SCENE!r}）",
    )
    if include_server:
        default_port = _default_ports_map().get(_normalize_service_key(service), PORT) if service else PORT
        port_label = f"config.PORTS[{service!r}]: {default_port}" if service else f"config.PORT: {default_port}"
        parser.add_argument("--host", dest="host", default=None, help=f"服务监听主机地址（默认 config.HOST: {HOST}）")
        parser.add_argument("--port", dest="port", type=int, default=None, help=f"服务监听端口（默认 {port_label}）")
    return parser


def apply_cli_config(args: argparse.Namespace, *, service: str | None = None) -> RuntimeConfig:
    return configure(
        workspace=getattr(args, "workspace", None),
        runtime=getattr(args, "runtime", None),
        scene=getattr(args, "scene", None),
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
        service=service,
    )


__all__ = [
    "MODULE_NAME",
    "ENV_PREFIX",
    "PROJECT_ROOT",
    "WORKSPACE",
    "RUNTIME",
    "SCENE",
    "HOST",
    "PORT",
    "PORTS",
    "DEFAULT_WORKSPACE_ROOT",
    "DEFAULT_SCENE",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "DEFAULT_FORMULA_DB",
    "ALLOWED_DB_SUFFIXES",
    "BaseRuntimeConfig",
    "RuntimeConfig",
    "FormulaConfig",
    "normalize_subpath",
    "normalize_host",
    "normalize_port",
    "resolve_config",
    "get_config",
    "get_workspace",
    "get_runtime",
    "get_scene",
    "get_host",
    "get_port",
    "get_ports",
    "get_scene_dir",
    "get_sqldb_dir",
    "get_default_workspace",
    "get_default_runtime",
    "get_default_scene",
    "build_formula_db_path",
    "normalize_relative_db_path",
    "resolve_db_path",
    "configure",
    "reset_config",
    "register_config_listener",
    "add_config_arguments",
    "add_workspace_scene_args",
    "apply_cli_config",
]
