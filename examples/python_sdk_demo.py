"""Formula Studio Python SDK 调用示例（支持通过 --workspace / --scene 覆盖 config.py 默认值）。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from formula import FormulaEngine, add_workspace_scene_args, evaluate_expression


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Formula Studio Python SDK 示例程序")
    add_workspace_scene_args(parser)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)

    # 1. 纯内存原生 Python 公式执行（支持所有 Python 语法与标准库）
    res = evaluate_expression(
        "import math\ns = math.sqrt(p**2 + q**2)",
        {"p": 30.0, "q": 40.0},
        tracked_vars=["s"],
    )
    print("纯表达式计算结果:", res["s"])

    # 2. 连接公式定义库（未指定参数时自动读取 config.py 中的 WORKSPACE、RUNTIME 与 SCENE）
    engine = FormulaEngine(
        formula_db=Path(args.formula_db) if args.formula_db else None,
        workspace=Path(args.workspace) if args.workspace else None,
        runtime=args.runtime,
        scene=args.scene,
    )
    print("工作区:", engine.workspace_root)
    print("运行态:", engine.runtime)
    print("场景:", engine.scene)
    print("公式库:", engine.formula_db)
    print("已发现数据库数量:", len(engine.scan_databases()))

    # 3. 批量按 compute_order 优先级计算并写回输出 SQLite 库
    batch = engine.calc_all(only_enabled=True, write_back=True)
    print(f"批量计算完成: total={batch.total}, ok={batch.succeeded}, err={batch.failed}, {batch.duration_ms}ms")
    for item in batch.results:
        print(f"  [{item.status}] {item.code}: {item.prev_output} -> {item.output_value} ({item.error or 'OK'})")


if __name__ == "__main__":
    main()
