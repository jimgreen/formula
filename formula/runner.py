"""独立的公式计算 CLI 运行器（支持单次执行与常驻周期调度）。"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path

from .config import DEFAULT_FORMULA_DB, DEFAULT_WORKSPACE_ROOT
from .engine import FormulaEngine
from .scheduler import FormulaScheduler


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SQLite 公式计算运行器")
    parser.add_argument(
        "--workspace-root",
        default=str(DEFAULT_WORKSPACE_ROOT),
        help="输入/输出 SQLite 数据库工作根目录（默认 D:\\codex\\workspace）",
    )
    parser.add_argument(
        "--formula-db",
        default=str(DEFAULT_FORMULA_DB),
        help="公式定义 SQLite 数据库路径",
    )
    parser.add_argument("--target-app", default="", help="仅计算指定目标应用下的公式")
    parser.add_argument("--formula-type", type=int, default=None, help="仅计算指定分类号下的公式")
    parser.add_argument("--code", default="", help="仅计算指定英文标识 code 的单条公式")
    parser.add_argument("--dry-run", action="store_true", help="试算模式，不写回输出数据库")
    parser.add_argument("--daemon", action="store_true", help="以周期守护模式持续运行")
    parser.add_argument("--tick", type=float, default=1.0, help="守护模式轮询周期（秒）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出结果")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    engine = FormulaEngine(
        formula_db=Path(args.formula_db),
        workspace_root=Path(args.workspace_root),
    )

    if args.daemon:
        scheduler = FormulaScheduler(engine, tick_seconds=args.tick)
        scheduler.start()
        stop_flag = False

        def _handle_stop(signum, frame):
            nonlocal stop_flag
            stop_flag = True

        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGTERM, _handle_stop)
        print(
            f"[formula.runner] 周期计算守护已启动 | formula_db={engine.formula_db} | workspace={engine.workspace_root}",
            flush=True,
        )
        try:
            while not stop_flag:
                time.sleep(0.5)
        finally:
            scheduler.stop()
            print("[formula.runner] 已停止", flush=True)
        return 0

    if args.code:
        res = engine.calc_by_code(args.code, write_back=not args.dry_run)
        if args.as_json:
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(
                f"[{res.status}] {res.code} ({res.name}): {res.prev_output} -> {res.output_value} "
                f"({res.duration_ms}ms) {res.error}"
            )
        return 0 if res.ok else 1

    batch = engine.calc_all(
        formula_type=args.formula_type,
        target_app=args.target_app or None,
        only_enabled=True,
        write_back=not args.dry_run,
    )
    if args.as_json:
        print(json.dumps(batch.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(
            f"公式批量计算完成: 总计 {batch.total}, 成功 {batch.succeeded}, 失败 {batch.failed}, 耗时 {batch.duration_ms}ms"
        )
        for item in batch.results:
            if not item.ok:
                print(f"  [ERROR] {item.code}: {item.error}")
    return 0 if batch.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
