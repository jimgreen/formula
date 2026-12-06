"""子包配置入口：单源绑定仓库根目录 ``config.py``，确保全模块唯一配置源。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_ROOT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.py"


def _load_root_config():
    resolved = _ROOT_CONFIG_PATH.resolve()
    for mod_name in ("config", "_formula_root_config"):
        existing = sys.modules.get(mod_name)
        if existing is not None:
            existing_file = getattr(existing, "__file__", None)
            if existing_file and Path(existing_file).resolve() == resolved:
                return existing
    spec = importlib.util.spec_from_file_location("_formula_root_config", resolved)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载根目录配置文件: {resolved}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_root_module = _load_root_config()
globals().update({k: v for k, v in _root_module.__dict__.items() if not k.startswith("__")})
sys.modules[__name__] = _root_module
