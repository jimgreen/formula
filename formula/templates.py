"""内置常用电力/工业公式模板定义（一键套用与自定义模板沉淀）。"""

from __future__ import annotations

from typing import Any

BUILTIN_FORMULA_TEMPLATES: list[dict[str, Any]] = [
    {
        "template_key": "apparent_power_pf",
        "name": "视在功率 S 与功率因数 PF",
        "category": "遥测计算",
        "target_app": "scada",
        "update_type": 1,
        "update_time": 5,
        "compute_order": 10,
        "sync_qual_time": True,
        "description": "根据有功 P 与无功 Q 联合计算视在功率 S 和功率因数 PF（含零功率保护）。",
        "formula_string": (
            "import math\n"
            "# 单行绑定变量为长度为 1 的 list[float]，用 [0] 取值\n"
            "p, q = p_mw[0], q_mvar[0]\n"
            "s_val = math.sqrt(p**2 + q**2)\n"
            "s_mva = [round(s_val, 3)]\n"
            "pf = [round(p / s_val, 4) if s_val > 1e-6 else 1.0]"
        ),
        "operands": [
            {"slot_index": 1, "var_name": "p_mw", "role": "read", "default_value": 0.0},
            {"slot_index": 2, "var_name": "q_mvar", "role": "read", "default_value": 0.0},
            {"slot_index": 3, "var_name": "s_mva", "role": "write", "default_value": None},
            {"slot_index": 4, "var_name": "pf", "role": "write", "default_value": None},
        ],
    },
    {
        "template_key": "bus_voltage_pu_vector",
        "name": "母线电压标幺值（全表向量）",
        "category": "遥测计算",
        "target_app": "scada",
        "update_type": 1,
        "update_time": 5,
        "compute_order": 20,
        "sync_qual_time": True,
        "description": "整列绑定母线实测电压 u_kv 与基准电压 u_base（全部行 [*]），一条公式算完全站标幺值。",
        "formula_string": (
            "# 将 u_kv、u_base、u_pu 均绑定为「全部行 [*]」整列向量\n"
            "u_pu = [round(u / b, 4) if b > 1e-6 else 0.0 for u, b in zip(u_kv, u_base)]"
        ),
        "operands": [
            {"slot_index": 1, "var_name": "u_kv", "role": "read", "pk": {"mode": "all"}, "default_value": 0.0},
            {"slot_index": 2, "var_name": "u_base", "role": "read", "pk": {"mode": "all"}, "default_value": 220.0},
            {"slot_index": 3, "var_name": "u_pu", "role": "write", "pk": {"mode": "all"}, "default_value": None},
        ],
    },
    {
        "template_key": "first_order_lowpass",
        "name": "一阶低通滤波平滑防抖",
        "category": "遥测计算",
        "target_app": "scada",
        "update_type": 1,
        "update_time": 5,
        "compute_order": 15,
        "sync_qual_time": True,
        "description": "利用可读写变量保存上一轮滤波结果，按权重 alpha 平滑现场遥测毛刺。",
        "formula_string": (
            "# smooth_val 角色为 readwrite（可读写），缺省值设为 0.0\n"
            "alpha = 0.25\n"
            "cur = raw_val[0]\n"
            "prev = smooth_val[0] if smooth_val else 0.0\n"
            "smooth_val = [round(cur, 3) if prev == 0.0 else round(alpha * cur + (1.0 - alpha) * prev, 3)]"
        ),
        "operands": [
            {"slot_index": 1, "var_name": "raw_val", "role": "read", "default_value": 0.0},
            {"slot_index": 2, "var_name": "smooth_val", "role": "readwrite", "default_value": 0.0},
        ],
    },
    {
        "template_key": "energy_accumulator",
        "name": "周期电量 / 积分累加",
        "category": "功率统计",
        "target_app": "ems",
        "update_type": 1,
        "update_time": 60,
        "compute_order": 25,
        "sync_qual_time": True,
        "description": "按计算周期将瞬时功率（MW）积分累加到累计电量（MWh），支持负功率过滤。",
        "formula_string": (
            "# period_sec 需与本公式周期 (s) 一致；kwh_acc 为可读写累加量\n"
            "period_sec = 60.0\n"
            "p = max(0.0, p_mw[0])\n"
            "delta_mwh = p * (period_sec / 3600.0)\n"
            "energy_mwh = [round(energy_mwh[0] + delta_mwh, 4)]"
        ),
        "operands": [
            {"slot_index": 1, "var_name": "p_mw", "role": "read", "default_value": 0.0},
            {"slot_index": 2, "var_name": "energy_mwh", "role": "readwrite", "default_value": 0.0},
        ],
    },
    {
        "template_key": "unit_efficiency_loss",
        "name": "机组效率与损耗批量计算",
        "category": "效率与损耗",
        "target_app": "pas",
        "update_type": 1,
        "update_time": 10,
        "compute_order": 30,
        "sync_qual_time": True,
        "description": "批量计算多台机组效率百分比（含停机除零保护与 [0,100] 钳位）及单机/总损耗。",
        "formula_string": (
            "def calc_eff(pin: float, pout: float) -> float:\n"
            "    if pin <= 1e-3:\n"
            "        return 0.0\n"
            "    return round(max(0.0, min(100.0, (pout / pin) * 100.0)), 2)\n\n"
            "eff_pct = [calc_eff(i, o) for i, o in zip(p_in, p_out)]\n"
            "loss_mw = [round(max(0.0, i - o), 3) for i, o in zip(p_in, p_out)]\n"
            "total_loss = [round(sum(loss_mw), 3)]"
        ),
        "operands": [
            {"slot_index": 1, "var_name": "p_in", "role": "read", "pk": {"mode": "all"}, "default_value": 0.0},
            {"slot_index": 2, "var_name": "p_out", "role": "read", "pk": {"mode": "all"}, "default_value": 0.0},
            {"slot_index": 3, "var_name": "eff_pct", "role": "write", "pk": {"mode": "all"}, "default_value": None},
            {"slot_index": 4, "var_name": "loss_mw", "role": "write", "pk": {"mode": "all"}, "default_value": None},
            {"slot_index": 5, "var_name": "total_loss", "role": "write", "default_value": None},
        ],
    },
    {
        "template_key": "limit_alarm_check",
        "name": "越限与功率因数告警判别",
        "category": "状态与逻辑",
        "target_app": "ems",
        "update_type": 2,
        "update_time": 5,
        "compute_order": 40,
        "sync_qual_time": False,
        "description": "默认事件触发模式：当功率超上限或功率因数低于下限时置告警标志位为 1。",
        "formula_string": (
            "high_limit = 450.0\n"
            "min_pf = 0.92\n"
            "is_alarm = (total_s[0] > high_limit) or (avg_pf[0] < min_pf)\n"
            "alarm_flag = [1.0 if is_alarm else 0.0]"
        ),
        "operands": [
            {"slot_index": 1, "var_name": "total_s", "role": "read", "default_value": 0.0},
            {"slot_index": 2, "var_name": "avg_pf", "role": "read", "default_value": 1.0},
            {"slot_index": 3, "var_name": "alarm_flag", "role": "write", "default_value": None},
        ],
    },
    {
        "template_key": "station_sum_avg",
        "name": "全站整列求和与均值汇总",
        "category": "功率统计",
        "target_app": "ems",
        "update_type": 1,
        "update_time": 10,
        "compute_order": 35,
        "sync_qual_time": True,
        "description": "读取整张表多条设备的测点向量，输出全站合计值与算术平均值。",
        "formula_string": (
            "n = len(vals)\n"
            "total_val = [round(sum(vals), 3)]\n"
            "avg_val = [round(sum(vals) / n, 4) if n > 0 else 0.0]"
        ),
        "operands": [
            {"slot_index": 1, "var_name": "vals", "role": "read", "pk": {"mode": "all"}, "default_value": 0.0},
            {"slot_index": 2, "var_name": "total_val", "role": "write", "default_value": None},
            {"slot_index": 3, "var_name": "avg_val", "role": "write", "default_value": None},
        ],
    },
    {
        "template_key": "diff_deviation_rate",
        "name": "双表偏差与偏差率校核",
        "category": "效率与损耗",
        "target_app": "scada",
        "update_type": 1,
        "update_time": 10,
        "compute_order": 20,
        "sync_qual_time": True,
        "description": "对比主备表或实测/计划值，输出绝对偏差 diff 与百分比偏差率 dev_pct。",
        "formula_string": (
            "a, b = val_a[0], val_b[0]\n"
            "diff = [round(a - b, 3)]\n"
            "dev_pct = [round(abs(a - b) / abs(b) * 100.0, 2) if abs(b) > 1e-6 else 0.0]"
        ),
        "operands": [
            {"slot_index": 1, "var_name": "val_a", "role": "read", "default_value": 0.0},
            {"slot_index": 2, "var_name": "val_b", "role": "read", "default_value": 0.0},
            {"slot_index": 3, "var_name": "diff", "role": "write", "default_value": None},
            {"slot_index": 4, "var_name": "dev_pct", "role": "write", "default_value": None},
        ],
    },
]
