"""基于原生 Python exec() 的向量变量公式编译、静态校核与执行单元测试。"""

from __future__ import annotations

import pytest

from formula.parser import (
    FormulaEvalError,
    FormulaSyntaxError,
    evaluate_expression,
    extract_unbound_vars,
    normalize_role,
    parse_formula,
    rename_identifier_in_code,
    validate_expression,
    validate_var_name,
)


def test_var_name_and_role_validation():
    for good in ("y", "p_total", "_acc1", "功率和", "V_ab2"):
        ok, err = validate_var_name(good)
        assert ok and not err

    for bad in ("", "for", "if", "class", "def", "import", "return", "True", "None", "1abc", "a-b", "a b", "$1"):
        ok, err = validate_var_name(bad)
        assert not ok and err

    assert normalize_role("read") == "read"
    assert normalize_role("write") == "write"
    assert normalize_role("readwrite") == "readwrite"
    assert normalize_role("input") == "read"
    assert normalize_role("output") == "write"
    with pytest.raises(ValueError):
        normalize_role("invalid_role")


def test_native_python_exec_vector_and_stdlib():
    script = """
import math
import statistics

def damp(val, limit):
    return limit if val > limit else val

# 所有输入变量默认是向量 (list)，允许为空 [] 或多个元素
total_p = sum(p_vec)
mean_p = statistics.mean(p_vec) if p_vec else 0.0
empty_len = len(empty_vec)
s_out = [damp(math.sqrt(p**2 + q**2), 100.0) for p, q in zip(p_vec, q_vec)]
acc = [acc[0] + mean_p + empty_len] if acc else [mean_p]
"""
    env = evaluate_expression(
        script,
        {
            "p_vec": [30.0, 20.0, 40.0],
            "q_vec": [40.0, 15.0, 30.0],
            "empty_vec": [],
            "acc": [10.0],
        },
        tracked_vars=["s_out", "acc"],
    )
    assert env["s_out"] == pytest.approx([50.0, 25.0, 50.0])
    assert env["acc"] == pytest.approx([40.0])


def test_validation_and_runtime_errors():
    ok, errs, parsed = validate_expression("y = [sum(x1) + sum(x2)]", writable_vars=["y"])
    assert ok and not errs and parsed is not None
    assert "x1" in parsed.referenced_vars and "y" in parsed.assigned_vars

    ok2, errs2, _ = validate_expression("x1 + x2", writable_vars=["y"])
    assert not ok2 and any("赋值" in e for e in errs2)

    ok3, errs3, _ = validate_expression("tmp = sum(x1)", writable_vars=["y"])
    assert not ok3 and any("y" in e for e in errs3)

    with pytest.raises(FormulaSyntaxError) as exc_info:
        parse_formula("if len(x1) > 0\n    y = [x1[0]]")
    assert "第 1 行" in str(exc_info.value)

    with pytest.raises(FormulaEvalError) as e_zero:
        evaluate_expression("a = 1\ny = x1[0] / x2[0]", {"x1": [10.0], "x2": [0.0]})
    assert e_zero.value.lineno == 2
    assert "第 2 行" in str(e_zero.value)

    with pytest.raises(FormulaEvalError) as e_name:
        evaluate_expression("y = not_defined_var", {})
    assert e_name.value.lineno == 1


def test_rename_identifier_and_extract_unbound_vars():
    src = 'import math\n# x1 注释不应被改\ns = "x1 字符串不应被改"\ny = [math.sqrt(v) + x1[0] for v in x1]\nobj.x1 = 1\n'
    renamed, cnt = rename_identifier_in_code(src, "x1", "p_load")
    assert cnt == 2
    assert "# x1 注释不应被改" in renamed
    assert '"x1 字符串不应被改"' in renamed
    assert "obj.x1 = 1" in renamed
    assert "p_load[0]" in renamed and "for v in p_load" in renamed

    unbound = extract_unbound_vars(
        "import math\nacc = [a + b for a, b in zip(acc, p_in)]\ny_out = [math.sqrt(v) for v in acc]",
        bound_vars=["p_in"],
    )
    by_name = {u["var_name"]: u["role"] for u in unbound}
    assert by_name == {"acc": "readwrite", "y_out": "write"}
