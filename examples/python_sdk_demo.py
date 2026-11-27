"""Formula Studio Python SDK 调用示例。"""

from __future__ import annotations

from formula import FormulaEngine, evaluate_expression


def main() -> None:
    # 1. 纯内存原生 Python 公式执行（支持所有 Python 语法与标准库）
    res = evaluate_expression(
        "import math\ns = math.sqrt(p**2 + q**2)",
        {"p": 30.0, "q": 40.0},
        tracked_vars=["s"],
    )
    print("纯表达式计算结果:", res["s"])

    # 2. 连接公式定义库（默认 D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db）
    engine = FormulaEngine()
    print("公式库:", engine.formula_db)
    print("工作区:", engine.workspace_root)
    print("已发现数据库数量:", len(engine.scan_databases()))

    # 3. 批量按 compute_order 优先级计算并写回输出 SQLite 库
    batch = engine.calc_all(only_enabled=True, write_back=True)
    print(f"批量计算完成: total={batch.total}, ok={batch.succeeded}, err={batch.failed}, {batch.duration_ms}ms")
    for item in batch.results:
        print(f"  [{item.status}] {item.code}: {item.prev_output} -> {item.output_value} ({item.error or 'OK'})")


if __name__ == "__main__":
    main()
