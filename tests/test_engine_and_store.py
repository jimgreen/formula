"""多级目录 SQLite 向量读写、空/单/多/全表向量、3 种角色与旧库迁移测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from formula import FormulaEngine, calc_all, calc_by_code, preview_formula
from formula.sqlite_io import MENU_STATE_YC_CALC_MASK, write_vector


def _create_sample_workspace(tmp_path: Path) -> tuple[Path, Path]:
    ws = tmp_path / "workspace"
    scada_db = ws / "realtime" / "qinling" / "sqldb" / "scada" / "scdfe_d.db"
    agc_db = ws / "realtime" / "qinling" / "sqldb" / "agc" / "agc.db"
    formula_db = ws / "realtime" / "qinling" / "sqldb" / "formula" / "formula.db"

    scada_db.parent.mkdir(parents=True, exist_ok=True)
    agc_db.parent.mkdir(parents=True, exist_ok=True)

    conn1 = sqlite3.connect(str(scada_db))
    with conn1:
        conn1.executescript(
            """
            CREATE TABLE rtdb_schema_tables (
                table_name TEXT PRIMARY KEY, chn_name TEXT, ordinal INTEGER, fingerprint TEXT, indexes_json TEXT
            );
            INSERT INTO rtdb_schema_tables VALUES ('ACLoad', '交流负荷', 0, 'fp', NULL);
            CREATE TABLE ACLoad (
                idx INTEGER PRIMARY KEY,
                name TEXT,
                p REAL,
                q REAL,
                s REAL,
                s_qual INTEGER,
                s_time INTEGER,
                energy_acc REAL
            );
            INSERT INTO ACLoad VALUES (1, '负荷1', 30.0, 40.0, NULL, 0, 0, 100.0);
            INSERT INTO ACLoad VALUES (2, '负荷2', 20.0, 15.0, 0.0, 0, 0, 50.0);
            """
        )
    conn1.close()

    conn2 = sqlite3.connect(str(agc_db))
    with conn2:
        conn2.executescript(
            """
            CREATE TABLE agc_device_configs (
                dev_type TEXT NOT NULL,
                dev_name TEXT NOT NULL,
                set_type TEXT NOT NULL,
                p_max REAL,
                p_target REAL,
                PRIMARY KEY (dev_type, dev_name, set_type)
            );
            INSERT INTO agc_device_configs VALUES ('PV', 'PV1', 'P', 100.0, 0.0);
            INSERT INTO agc_device_configs VALUES ('PV', 'PV2', 'P', 80.0, 0.0);
            """
        )
    conn2.close()

    return ws, formula_db


def test_vector_variables_empty_single_multi_all_and_writeback(tmp_path: Path):
    ws, fdb = _create_sample_workspace(tmp_path)
    engine = FormulaEngine(formula_db=fdb, workspace_root=ws)

    # 公式1（优先级 10）：
    # - p_all / q_all: 整表全部行向量 {"mode": "all"} -> [30.0, 20.0], [40.0, 15.0]
    # - empty_in: 空向量 {"mode": "empty"} -> []
    # - s_all: 只写整表全部行向量 -> 写回 [50.0, 25.0] 并联动 _qual/_time
    # - acc_vec: 可读写多行向量 -> 读出 [100.0, 50.0]，累加后写回 [150.0, 75.0]
    f1 = engine.create_formula(
        {
            "code": "LOAD_VEC_CALC",
            "name": "负荷全表向量视在功率与累加",
            "target_app": "scada",
            "formula_type": 2,
            "compute_order": 10,
            "formula_string": (
                "import math\n"
                "assert isinstance(p_all, list) and len(p_all) == 2\n"
                "assert empty_in == []\n"
                "s_all = [math.sqrt(p**2 + q**2) for p, q in zip(p_all, q_all)]\n"
                "acc_vec = [a + s for a, s in zip(acc_vec, s_all)]\n"
                "p_all = [9999.0, 9999.0]  # 只读向量不应写回\n"
            ),
            "sync_qual_time": True,
            "operands": [
                {
                    "var_name": "s_all",
                    "role": "write",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "all"},
                    "column_name": "s",
                },
                {
                    "var_name": "acc_vec",
                    "role": "readwrite",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "rows", "pks": [{"idx": 1}, {"idx": 2}]},
                    "column_name": "energy_acc",
                },
                {
                    "var_name": "p_all",
                    "role": "read",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "all"},
                    "column_name": "p",
                },
                {
                    "var_name": "q_all",
                    "role": "read",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "all"},
                    "column_name": "q",
                },
                {
                    "var_name": "empty_in",
                    "role": "read",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "empty"},
                    "column_name": "p",
                },
            ],
        }
    )

    # 公式2（优先级 20）：汇总跨库全表向量 sum(s_vec) 并广播或按比例写入复合主键多行
    f2 = engine.create_formula(
        {
            "code": "AGC_DIST_PV",
            "name": "光伏多机有功分配",
            "target_app": "agc",
            "formula_type": 2,
            "compute_order": 20,
            "formula_string": (
                "total_s = sum(s_vec)\n"
                "p_targets = [min(total_s * 0.6, lim) for lim in p_limits]\n"
            ),
            "operands": [
                {
                    "var_name": "p_targets",
                    "role": "write",
                    "db_path": "realtime/qinling/sqldb/agc/agc.db",
                    "table_name": "agc_device_configs",
                    "pk": {"mode": "all"},
                    "column_name": "p_target",
                },
                {
                    "var_name": "s_vec",
                    "role": "read",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "all"},
                    "column_name": "s",
                },
                {
                    "var_name": "p_limits",
                    "role": "read",
                    "db_path": "realtime/qinling/sqldb/agc/agc.db",
                    "table_name": "agc_device_configs",
                    "pk": {"mode": "all"},
                    "column_name": "p_max",
                },
            ],
        }
    )

    v1 = engine.validate_formula(f1["id"])
    assert v1.valid and not v1.errors

    pv = preview_formula(f1["id"], formula_db=fdb, workspace_root=ws)
    assert pv.ok and not pv.written
    assert pv.outputs["s_all"] == pytest.approx([50.0, 25.0])
    assert pv.outputs["acc_vec"] == pytest.approx([150.0, 75.0])

    batch = calc_all(formula_db=fdb, workspace_root=ws, write_back=True)
    assert batch.total == 2 and batch.succeeded == 2 and batch.failed == 0

    # 验证 scdfe_d.db 全表两行全部原子写回，且只读 p 不变
    conn1 = sqlite3.connect(str(ws / "realtime/qinling/sqldb/scada/scdfe_d.db"))
    rows1 = conn1.execute(
        "SELECT idx, p, s, s_qual, s_time, energy_acc FROM ACLoad ORDER BY idx"
    ).fetchall()
    conn1.close()
    assert rows1[0][1] == pytest.approx(30.0)
    assert rows1[0][2] == pytest.approx(50.0)
    assert rows1[0][3] == MENU_STATE_YC_CALC_MASK and rows1[0][4] > 0
    assert rows1[0][5] == pytest.approx(150.0)
    assert rows1[1][1] == pytest.approx(20.0)
    assert rows1[1][2] == pytest.approx(25.0)
    assert rows1[1][5] == pytest.approx(75.0)

    # 验证 agc.db 复合主键两行全部写回：total_s = 75, 75 * 0.6 = 45.0
    conn2 = sqlite3.connect(str(ws / "realtime/qinling/sqldb/agc/agc.db"))
    rows2 = conn2.execute(
        "SELECT dev_name, p_target FROM agc_device_configs ORDER BY dev_name"
    ).fetchall()
    conn2.close()
    assert [r[1] for r in rows2] == pytest.approx([45.0, 45.0])

    # 验证单条重算：acc_vec 再次累加为 [200.0, 100.0]
    r_again = calc_by_code("LOAD_VEC_CALC", formula_db=fdb, workspace_root=ws)
    assert r_again.ok and r_again.outputs["acc_vec"] == pytest.approx([200.0, 100.0])


def test_duplicate_and_keyword_var_name_rejected(tmp_path: Path):
    ws, fdb = _create_sample_workspace(tmp_path)
    engine = FormulaEngine(formula_db=fdb, workspace_root=ws)

    with pytest.raises(ValueError, match="关键字"):
        engine.create_formula(
            {
                "code": "BAD_KW",
                "name": "关键字测试",
                "formula_string": "y = [1]",
                "operands": [{"var_name": "class", "role": "write"}],
            }
        )

    with pytest.raises(ValueError, match="重复"):
        engine.create_formula(
            {
                "code": "BAD_DUP",
                "name": "重名测试",
                "formula_string": "x = [1]",
                "operands": [
                    {"var_name": "x", "role": "write"},
                    {"var_name": "x", "role": "read"},
                ],
            }
        )


def test_type_crud_and_import_export(tmp_path: Path):
    ws, fdb = _create_sample_workspace(tmp_path)
    engine = FormulaEngine(formula_db=fdb, workspace_root=ws)

    t = engine.create_type("储能专项")
    f = engine.create_formula({"code": "BESS_1", "name": "储能测试", "formula_type": t["type_id"]})

    with pytest.raises(ValueError):
        engine.delete_type(t["type_id"])

    copied = engine.copy_formula(f["id"])
    assert copied["code"] == "BESS_1_copy" and not copied["enabled"]

    bundle = engine.store.export_bundle()
    assert len(bundle["formulas"]) == 2

    cleared = engine.clear_type_formulas(t["type_id"])
    assert cleared == 2
    engine.delete_type(t["type_id"])

    res = engine.store.import_bundle(bundle)
    assert res["created"] == 2 and res["types_added"] == 1


def test_legacy_operand_table_migration(tmp_path: Path):
    """验证旧版含 output/input 且无 var_name 列的 formula.db 可无损自动迁移。"""
    ws, fdb = _create_sample_workspace(tmp_path)
    fdb.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(fdb))
    with conn:
        conn.executescript(
            """
            CREATE TABLE sys_formula_type (
                type_id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                sort_order INTEGER NOT NULL DEFAULT 0, remark TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            INSERT INTO sys_formula_type VALUES (1, '遥测计算', 10, '', '2026-01-01', '2026-01-01');
            CREATE TABLE sys_formula_define (
                id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                target_app TEXT NOT NULL DEFAULT 'scada', formula_type INTEGER NOT NULL DEFAULT 1,
                update_type INTEGER NOT NULL DEFAULT 1, update_time INTEGER NOT NULL DEFAULT 5,
                trigger_time INTEGER NOT NULL DEFAULT 0, compute_order INTEGER NOT NULL DEFAULT 100,
                formula_string TEXT NOT NULL DEFAULT '$1 = $2', val_num INTEGER NOT NULL DEFAULT 2,
                enabled INTEGER NOT NULL DEFAULT 1, sync_qual_time INTEGER NOT NULL DEFAULT 1,
                operands_json TEXT NOT NULL DEFAULT '[]', description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            INSERT INTO sys_formula_define(id, code, name, formula_string, created_at, updated_at)
            VALUES (1, 'LEGACY_1', '旧公式', '$1 = $2', '2026-01-01', '2026-01-01');
            CREATE TABLE sys_formula_operand (
                formula_id INTEGER NOT NULL, slot_index INTEGER NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('output', 'input')),
                db_path TEXT NOT NULL DEFAULT '', table_name TEXT NOT NULL DEFAULT '',
                pk_json TEXT NOT NULL DEFAULT '{}', column_name TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL DEFAULT '', default_value REAL,
                PRIMARY KEY (formula_id, slot_index)
            );
            INSERT INTO sys_formula_operand VALUES (1, 1, 'output', '', '', '{}', '', '', NULL);
            INSERT INTO sys_formula_operand VALUES (1, 2, 'input', '', '', '{}', '', '', NULL);
            """
        )
    conn.close()

    engine = FormulaEngine(formula_db=fdb, workspace_root=ws)
    f = engine.get_formula(1)
    assert f is not None
    assert f["formula_string"] == "y = x1"
    assert [(o["var_name"], o["role"]) for o in f["operands"]] == [("y", "write"), ("x1", "read")]


def test_writeback_only_when_value_changed_and_per_row_diff(tmp_path: Path):
    """验证仅当 write/readwrite 变量值发生变化时才调用数据库写回接口，且仅更新变化行。"""
    ws, fdb = _create_sample_workspace(tmp_path)
    scada_db = ws / "realtime/qinling/sqldb/scada/scdfe_d.db"

    write_calls: list[dict[str, object]] = []

    def spy_db_writer(*args, **kwargs):
        write_calls.append({"table": args[2], "col": args[4], "values": list(args[5])})
        return write_vector(*args, **kwargs)

    engine = FormulaEngine(formula_db=fdb, workspace_root=ws, db_writer=spy_db_writer)
    f = engine.create_formula(
        {
            "code": "CHANGE_ONLY_WB",
            "name": "仅变化时回写测试",
            "formula_string": (
                "import math\n"
                "s_all = [math.sqrt(p**2 + q**2) for p, q in zip(p_all, q_all)]\n"
                "# 若第 2 行 s > 30 则给 acc_vec[0] 加 10，否则保持不变\n"
                "if s_all[1] > 30:\n"
                "    acc_vec = [acc_vec[0] + 10.0, acc_vec[1]]\n"
                "p_all = [9999.0, 9999.0]  # 只读变量变更绝不应触发写回\n"
            ),
            "sync_qual_time": True,
            "operands": [
                {
                    "var_name": "s_all",
                    "role": "write",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "all"},
                    "column_name": "s",
                },
                {
                    "var_name": "acc_vec",
                    "role": "readwrite",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "all"},
                    "column_name": "energy_acc",
                },
                {
                    "var_name": "p_all",
                    "role": "read",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "all"},
                    "column_name": "p",
                },
                {
                    "var_name": "q_all",
                    "role": "read",
                    "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db",
                    "table_name": "ACLoad",
                    "pk": {"mode": "all"},
                    "column_name": "q",
                },
            ],
        }
    )

    # 第 1 次执行：s_all 原值 [None, 0.0] -> [50.0, 25.0]（变化），acc_vec 无变化
    r1 = engine.calc_formula(f["id"], write_back=True)
    assert r1.ok and r1.written
    assert len(write_calls) == 1
    assert write_calls[0]["col"] == "s"
    snap_map1 = {s.var_name: s for s in r1.operands}
    assert snap_map1["s_all"].changed and snap_map1["s_all"].written
    assert snap_map1["s_all"].updated_rows == 2 and snap_map1["s_all"].unchanged_rows == 0
    assert not snap_map1["acc_vec"].changed and not snap_map1["acc_vec"].written
    assert snap_map1["acc_vec"].unchanged_rows == 2
    assert not snap_map1["p_all"].written

    # 人工固定两行 s_time 作为哨兵，验证无变化时不触发写回也不刷新时间戳
    conn = sqlite3.connect(str(scada_db))
    with conn:
        conn.execute("UPDATE ACLoad SET s_time = 1000 WHERE idx = 1")
        conn.execute("UPDATE ACLoad SET s_time = 2000 WHERE idx = 2")
    conn.close()

    # 第 2 次执行：输入未变 -> s_all 与 acc_vec 均无变化 -> 严禁调用数据库写回接口
    r2 = engine.calc_formula(f["id"], write_back=True)
    assert r2.ok and not r2.written
    assert len(write_calls) == 1  # 调用次数未增加
    snap_map2 = {s.var_name: s for s in r2.operands}
    assert not snap_map2["s_all"].changed and not snap_map2["s_all"].written
    assert snap_map2["s_all"].unchanged_rows == 2
    assert not snap_map2["acc_vec"].changed and not snap_map2["acc_vec"].written

    conn = sqlite3.connect(str(scada_db))
    times_after_r2 = conn.execute("SELECT idx, s_time FROM ACLoad ORDER BY idx").fetchall()
    conn.close()
    assert times_after_r2 == [(1, 1000), (2, 2000)]

    # 第 3 次执行：仅修改第 2 行 p=30, q=40 -> s_all=[50.0, 50.0]（仅第 2 行变化），acc_vec=[110.0, 50.0]（仅第 1 行变化）
    conn = sqlite3.connect(str(scada_db))
    with conn:
        conn.execute("UPDATE ACLoad SET p = 30.0, q = 40.0 WHERE idx = 2")
    conn.close()

    r3 = engine.calc_formula(f["id"], write_back=True)
    assert r3.ok and r3.written
    assert len(write_calls) == 3  # s_all + acc_vec 各调用 1 次，read 变量仍为 0 次
    snap_map3 = {s.var_name: s for s in r3.operands}
    assert snap_map3["s_all"].written and snap_map3["s_all"].updated_rows == 1 and snap_map3["s_all"].unchanged_rows == 1
    assert snap_map3["acc_vec"].written and snap_map3["acc_vec"].updated_rows == 1 and snap_map3["acc_vec"].unchanged_rows == 1

    conn = sqlite3.connect(str(scada_db))
    rows_final = conn.execute("SELECT idx, p, s, s_time, energy_acc FROM ACLoad ORDER BY idx").fetchall()
    conn.close()
    # 第 1 行 s 未变化，故其 s_time 严格保持 1000；第 2 行 s 变为 50.0 且 s_time 已刷新
    assert rows_final[0][1] == pytest.approx(30.0)
    assert rows_final[0][2] == pytest.approx(50.0)
    assert rows_final[0][3] == 1000
    assert rows_final[0][4] == pytest.approx(110.0)
    assert rows_final[1][2] == pytest.approx(50.0)
    assert rows_final[1][3] > 2000
    assert rows_final[1][4] == pytest.approx(50.0)


def test_dependency_analysis_conflicts_order_and_cycles(tmp_path: Path):
    """验证公式读写依赖图能准确检测上游写->下游读、优先级倒挂、写冲突与循环依赖。"""
    ws, fdb = _create_sample_workspace(tmp_path)
    engine = FormulaEngine(formula_db=fdb, workspace_root=ws)

    # F1(优先级 50) 写 s -> F2(优先级 10) 读 s 写 energy_acc（顺序倒挂！）
    engine.create_formula(
        {
            "code": "F1",
            "name": "上游计算",
            "compute_order": 50,
            "formula_string": "s = p",
            "operands": [
                {"var_name": "s", "role": "write", "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db", "table_name": "ACLoad", "pk": {"idx": 1}, "column_name": "s"},
                {"var_name": "p", "role": "read", "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db", "table_name": "ACLoad", "pk": {"idx": 1}, "column_name": "p"},
            ],
        }
    )
    engine.create_formula(
        {
            "code": "F2",
            "name": "下游消费",
            "compute_order": 10,
            "formula_string": "acc = s",
            "operands": [
                {"var_name": "acc", "role": "write", "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db", "table_name": "ACLoad", "pk": {"idx": 1}, "column_name": "energy_acc"},
                {"var_name": "s", "role": "read", "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db", "table_name": "ACLoad", "pk": {"idx": 1}, "column_name": "s"},
            ],
        }
    )
    # F3 也写 s（全表）并读 energy_acc -> 同时触发与 F1 的写冲突 + 与 F1/F2 的循环依赖！
    engine.create_formula(
        {
            "code": "F3",
            "name": "冲突与环路",
            "compute_order": 60,
            "formula_string": "s = acc",
            "operands": [
                {"var_name": "s", "role": "write", "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db", "table_name": "ACLoad", "pk": {"mode": "all"}, "column_name": "s"},
                {"var_name": "acc", "role": "read", "db_path": "realtime/qinling/sqldb/scada/scdfe_d.db", "table_name": "ACLoad", "pk": {"idx": 1}, "column_name": "energy_acc"},
            ],
        }
    )

    deps = engine.analyze_dependencies(only_enabled=True)
    assert len(deps["nodes"]) == 3
    assert len(deps["write_conflicts"]) == 1
    assert len(deps["order_inverted"]) >= 1
    assert len(deps["cycles"]) >= 1
    assert deps["alert_count"] >= 3
