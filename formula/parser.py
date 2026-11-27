"""基于原生 Python `exec()` 的自定义变量公式编译、静态校核与执行引擎。

支持在公式编辑框中编写任意单行或多行原生 Python 代码并通过 `exec()` 执行：
- 所有 Python 语法、内置函数与标准/第三方库（`import math`、`import numpy as np` 等）均可直接使用；
- 变量名由用户自定义（任意合法 Python 标识符且非 Python 关键字）；
- 变量角色分为 3 种：`read`（只读）、`write`（只写）、`readwrite`（可读写）。
"""

from __future__ import annotations

import ast
import builtins
import io
import keyword
import math
import tokenize
import traceback
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

VALID_ROLES = ("read", "write", "readwrite")
LEGACY_ROLE_MAP = {
    "input": "read",
    "output": "write",
    "read": "read",
    "write": "write",
    "readwrite": "readwrite",
}


class FormulaSyntaxError(ValueError):
    """公式 Python 语法错误。"""

    def __init__(self, message: str, position: int | None = None, lineno: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.position = position
        self.lineno = lineno


class FormulaEvalError(RuntimeError):
    """公式 Python 运行时执行错误（附带精确出错行号与源码片段）。"""

    def __init__(self, message: str, lineno: int | None = None, code_line: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.lineno = lineno
        self.code_line = code_line


def normalize_role(role: str | None, *, default: str = "read") -> str:
    """规范化变量角色（兼容旧版 input/output 自动映射为 read/write）。"""
    raw = str(role or "").strip().lower()
    if not raw:
        return default
    mapped = LEGACY_ROLE_MAP.get(raw)
    if mapped is None:
        raise ValueError(f"无效的变量角色 '{role}'，仅支持 read（只读）、write（只写）、readwrite（可读写）")
    return mapped


def validate_var_name(name: str) -> tuple[bool, str]:
    """校验自定义变量名是否为合法 Python 标识符且非 Python 关键字。"""
    clean = str(name or "").strip()
    if not clean:
        return False, "变量名不能为空"
    if keyword.iskeyword(clean):
        return False, f"变量名 '{clean}' 是 Python 关键字，不能作为变量名"
    if not clean.isidentifier():
        return False, f"变量名 '{clean}' 不是合法的 Python 标识符"
    return True, ""


def _coerce_numeric_item(raw: Any, var_name: str) -> float:
    if isinstance(raw, bool):
        return 1.0 if raw else 0.0
    if isinstance(raw, (int, float)):
        num = float(raw)
    elif hasattr(raw, "item") and callable(raw.item):
        # 兼容 numpy 标量 (np.float64 / np.int64 等)
        return _coerce_numeric_item(raw.item(), var_name)
    else:
        raise FormulaEvalError(f"变量 '{var_name}' 包含非数值元素: {raw!r}")
    if math.isnan(num) or math.isinf(num):
        raise FormulaEvalError(f"变量 '{var_name}' 包含非法数值 ({num})")
    return num


def _coerce_vector_value(raw: Any, var_name: str, *, strict: bool) -> list[float] | None:
    """将 Python 执行结果统一转换为数值向量 list[float]（标量自动包装为单元素列表）。"""
    if raw is None:
        return None
    if hasattr(raw, "tolist") and callable(raw.tolist):
        raw = raw.tolist()
    if isinstance(raw, (list, tuple)):
        out: list[float] = []
        for elt in raw:
            if elt is None:
                if strict:
                    raise FormulaEvalError(f"变量 '{var_name}' 向量中包含 None，无法写回数值字段")
                continue
            out.append(_coerce_numeric_item(elt, var_name))
        return out
    try:
        return [_coerce_numeric_item(raw, var_name)]
    except FormulaEvalError:
        if strict:
            raise
        return None


@dataclass
class ParsedFormula:
    """已编译的原生 Python 公式代码对象，通过 `exec()` 执行。"""

    source: str
    code_obj: Any
    has_assignment: bool
    assigned_vars: list[str] = field(default_factory=list)
    referenced_vars: list[str] = field(default_factory=list)
    used_functions: list[str] = field(default_factory=list)
    uses_vars_map: bool = False

    def _extract_error_location(self, exc: BaseException) -> tuple[int | None, str]:
        """从异常 traceback 提取 <formula> 内的精确行号与对应源码行。"""
        lineno: int | None = None
        if exc.__traceback__ is not None:
            for frame in traceback.extract_tb(exc.__traceback__):
                if frame.filename == "<formula>" and frame.lineno:
                    lineno = int(frame.lineno)
        code_line = ""
        if lineno is not None:
            lines = self.source.splitlines()
            if 1 <= lineno <= len(lines):
                code_line = lines[lineno - 1].strip()
        return lineno, code_line

    def evaluate(
        self,
        variables: dict[str, Any],
        *,
        tracked_vars: list[str] | None = None,
    ) -> dict[str, list[float]]:
        """在纯净原生 Python 命名空间中通过 `exec()` 执行代码，返回各变量的数值向量映射。"""
        ns: dict[str, Any] = {"__builtins__": __builtins__}
        for k, v in variables.items():
            # 浅拷贝列表，避免代码原地 mutate 影响输入快照
            ns[k] = list(v) if isinstance(v, list) else v
        try:
            exec(self.code_obj, ns, ns)
        except FormulaEvalError:
            raise
        except ZeroDivisionError as exc:
            lineno, code_line = self._extract_error_location(exc)
            loc = f" (第 {lineno} 行)" if lineno else ""
            raise FormulaEvalError(f"除数不能为 0{loc}", lineno=lineno, code_line=code_line) from exc
        except NameError as exc:
            lineno, code_line = self._extract_error_location(exc)
            loc = f" (第 {lineno} 行)" if lineno else ""
            raise FormulaEvalError(
                f"未定义变量或未导入模块{loc}: {exc}", lineno=lineno, code_line=code_line
            ) from exc
        except Exception as exc:
            lineno, code_line = self._extract_error_location(exc)
            loc = f" (第 {lineno} 行)" if lineno else ""
            raise FormulaEvalError(
                f"Python 执行错误{loc} ({type(exc).__name__}): {exc}",
                lineno=lineno,
                code_line=code_line,
            ) from exc

        targets: list[str] = []
        for name in (tracked_vars or []) + list(variables.keys()) + list(self.assigned_vars):
            if name not in targets:
                targets.append(name)

        strict_set = set(tracked_vars or [])
        result_env: dict[str, list[float]] = {}
        for name in targets:
            if name not in ns:
                continue
            vec = _coerce_vector_value(ns[name], name, strict=(name in strict_set))
            if vec is not None:
                result_env[name] = vec

        return result_env


def _inspect_ast(tree: ast.AST) -> tuple[list[str], list[str], list[str], bool]:
    """静态分析 Python AST，提取赋值变量、读取变量与调用名。"""
    assigned: list[str] = []
    referenced: list[str] = []
    funcs: list[str] = []
    has_assign = False

    def _add(lst: list[str], val: str) -> None:
        if val not in lst:
            lst.append(val)

    def _collect_target(node: ast.AST) -> None:
        nonlocal has_assign
        if isinstance(node, ast.Name):
            has_assign = True
            _add(assigned, node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                _collect_target(elt)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                _collect_target(tgt)
        elif isinstance(node, ast.AugAssign):
            _collect_target(node.target)
            if isinstance(node.target, ast.Name):
                _add(referenced, node.target.id)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            _collect_target(node.target)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            _add(referenced, node.id)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                _add(funcs, node.func.id)
            elif isinstance(node.func, ast.Attribute):
                _add(funcs, node.func.attr)

    return assigned, referenced, funcs, has_assign


@lru_cache(maxsize=512)
def _parse_formula_cached(text: str, require_assignment: bool) -> ParsedFormula:
    """内部缓存编译实现，避免周期调度重复执行 AST 解析与字节码编译。"""
    try:
        tree = ast.parse(text, filename="<formula>", mode="exec")
        code_obj = compile(tree, filename="<formula>", mode="exec")
    except SyntaxError as exc:
        line_info = f"第 {exc.lineno} 行" if exc.lineno else ""
        col_info = f"第 {exc.offset} 列" if exc.offset else ""
        loc = f" ({line_info}{col_info})" if (line_info or col_info) else ""
        raise FormulaSyntaxError(
            f"Python 语法错误{loc}: {exc.msg or exc}", exc.offset, exc.lineno
        ) from exc

    assigned, referenced, funcs, has_assign = _inspect_ast(tree)
    if require_assignment and not has_assign:
        raise FormulaSyntaxError("缺少赋值语句（请给可写变量赋值，例如: y = x1 + x2）", 0, 1)

    return ParsedFormula(
        source=text,
        code_obj=code_obj,
        has_assignment=has_assign,
        assigned_vars=assigned,
        referenced_vars=referenced,
        used_functions=funcs,
    )


def parse_formula(expression: str, require_assignment: bool = True) -> ParsedFormula:
    """使用原生 Python `ast.parse` 与 `compile(..., 'exec')` 编译公式代码（带 LRU 缓存）。"""
    text = (expression or "").strip()
    if not text:
        raise FormulaSyntaxError("Python 公式代码不能为空", 0, 1)
    return _parse_formula_cached(text, bool(require_assignment))


def rename_identifier_in_code(source: str, old_name: str, new_name: str) -> tuple[str, int]:
    """基于 Python tokenize 安全重命名代码中的变量标识符（不误伤字符串、注释与属性名）。"""
    ok_old, err_old = validate_var_name(old_name)
    if not ok_old:
        raise ValueError(err_old)
    ok_new, err_new = validate_var_name(new_name)
    if not ok_new:
        raise ValueError(err_new)
    if old_name == new_name or not source:
        return source, 0

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except tokenize.TokenError as exc:
        raise ValueError(f"代码词法解析失败: {exc}") from exc

    lines = source.splitlines(keepends=True)
    # 收集待替换范围 (row_0idx, start_col, end_col)
    spans: list[tuple[int, int, int]] = []
    prev_sig_tok: tokenize.TokenInfo | None = None
    for tok in tokens:
        if tok.type in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT, tokenize.ENCODING):
            continue
        if (
            tok.type == tokenize.NAME
            and tok.string == old_name
            and not (prev_sig_tok and prev_sig_tok.type == tokenize.OP and prev_sig_tok.string == ".")
        ):
            spans.append((tok.start[0] - 1, tok.start[1], tok.end[1]))
        prev_sig_tok = tok

    if not spans:
        return source, 0

    # 从后往前替换，保持行列偏移精准
    for row_idx, s_col, e_col in reversed(spans):
        if 0 <= row_idx < len(lines):
            line = lines[row_idx]
            lines[row_idx] = line[:s_col] + new_name + line[e_col:]
    return "".join(lines), len(spans)


def extract_unbound_vars(
    source: str,
    bound_vars: list[str] | set[str] | None = None,
) -> list[dict[str, str]]:
    """基于 AST 从 Python 公式代码中提取尚未绑定的外部/顶层变量，并推荐角色。"""
    text = (source or "").strip()
    if not text:
        return []
    tree = ast.parse(text, filename="<formula>", mode="exec")

    bound_set = {str(v).strip() for v in (bound_vars or []) if str(v).strip()}
    builtin_names = set(dir(builtins)) | {"__builtins__", "__name__", "__doc__"}

    imported_names: set[str] = set()
    local_only: set[str] = set()
    top_assigned: list[str] = []
    loaded: list[str] = []

    def _collect_target_names(node: ast.AST, out: set[str] | list[str]) -> None:
        if isinstance(node, ast.Name):
            if isinstance(out, set):
                out.add(node.id)
            elif node.id not in out:
                out.append(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                _collect_target_names(elt, out)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add((alias.asname or alias.name.split(".")[0]).strip())
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    imported_names.add((alias.asname or alias.name).strip())
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_only.add(node.name)
            for arg in (
                list(node.args.posonlyargs)
                + list(node.args.args)
                + list(node.args.kwonlyargs)
            ):
                local_only.add(arg.arg)
            if node.args.vararg:
                local_only.add(node.args.vararg.arg)
            if node.args.kwarg:
                local_only.add(node.args.kwarg.arg)
        elif isinstance(node, ast.ClassDef):
            local_only.add(node.name)
        elif isinstance(node, ast.Lambda):
            for arg in list(node.args.args) + list(node.args.kwonlyargs):
                local_only.add(arg.arg)
        elif isinstance(node, ast.comprehension):
            _collect_target_names(node.target, local_only)
        elif isinstance(node, ast.For):
            _collect_target_names(node.target, local_only)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            local_only.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in loaded:
                loaded.append(node.id)

    for stmt in getattr(tree, "body", []):
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                _collect_target_names(tgt, top_assigned)
        elif isinstance(stmt, ast.AugAssign):
            _collect_target_names(stmt.target, top_assigned)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            _collect_target_names(stmt.target, top_assigned)

    ignore = bound_set | builtin_names | imported_names | local_only
    candidates: list[dict[str, str]] = []
    seen: set[str] = set()

    # 1. 被读取但未在顶层赋值 -> 强烈推荐为 read 输入变量
    for name in loaded:
        if name in ignore or name in seen or keyword.iskeyword(name) or not name.isidentifier():
            continue
        if name in top_assigned:
            candidates.append({"var_name": name, "role": "readwrite"})
        else:
            candidates.append({"var_name": name, "role": "read"})
        seen.add(name)

    # 2. 顶层赋值但未被绑定 -> 推荐为 write 输出变量
    for name in top_assigned:
        if name in ignore or name in seen or keyword.iskeyword(name) or not name.isidentifier():
            continue
        candidates.append({"var_name": name, "role": "write"})
        seen.add(name)

    return candidates


def evaluate_expression(
    expression: str,
    values: dict[str, Any],
    *,
    require_assignment: bool = False,
    tracked_vars: list[str] | None = None,
) -> dict[str, list[float]]:
    """便捷执行函数：直接通过 Python `exec()` 执行公式代码并返回结果向量映射。"""
    parsed = parse_formula(expression, require_assignment=require_assignment)
    return parsed.evaluate(values, tracked_vars=tracked_vars)


def validate_expression(
    expression: str,
    writable_vars: list[str] | None = None,
    *,
    require_assignment: bool = True,
) -> tuple[bool, list[str], ParsedFormula | None]:
    """校验 Python 公式代码语法以及对可写变量的赋值覆盖情况。"""
    errors: list[str] = []
    try:
        parsed = parse_formula(expression, require_assignment=require_assignment)
    except FormulaSyntaxError as exc:
        return False, [exc.message], None

    if require_assignment and writable_vars is not None:
        if not writable_vars:
            errors.append("至少需要定义一个角色为「只写」或「可读写」的变量")
        elif not any(v in parsed.assigned_vars for v in writable_vars):
            errors.append(f"Python 代码未对任何可写变量 ({', '.join(writable_vars)}) 赋值")

    return len(errors) == 0, errors, parsed
