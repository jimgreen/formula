# Formula Studio · SQLite 公式定义、监视与 Python 计算引擎

参考平台原版 `D:\platform\source\base\formula`（`formudef` / `formulacalclib`）与 `compatlib/formu`（`CTHFormuParse` / `CTHFormuFunc`）实现的独立 Web 工作台与 Python 计算 SDK。

## 核心特性

- **公式定义库 (`formula.db`)**：默认持久化于 `D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db`（自动建表、启用 WAL 模式并同步维护 `rtdb_schema_*` 结构定义），涵盖公式分类 `sys_formula_type`、公式主表 `sys_formula_define`、操作数映射 `sys_formula_operand`、实时运行态 `formula_runtime_state` 与计算历史 `formula_calc_history`。
- **多级目录 SQLite 定位**：递归扫描工作根目录（默认 `D:\codex\workspace`）下的多级子目录 `*.db`，支持单主键、复合主键及 `rowid` 行定位，前端内置三栏可视化单元格拾取器（多级目录树 → 业务表清单含 RTDB 中文表名 → 分页数据网格点击单元格一键绑定）。
- **Python `exec()` 公式代码引擎**：公式编辑框支持直接编写单行或多行完整 Python 代码（`if/elif/else`、`for`、自定义函数 `def`、`math`/`np` 等），自动将代码中的 `$1..$N`（跳过字符串与注释）映射为操作数变量，同时提供 `v1..vN` / `val1..valN` / `vals` 字典访问，并兼容原 `THFormuFunc` 全量数学函数（`plus`/`minus`/`multiply`/`division`/`cos`/`sin`/`tan`/`ctan`/`acos`/`asin`/`sqrt`/`pow`/`fabs`/`porz`/`norz`/`max`/`min`）及 `clamp`/`avg`/`sum`/`round` 等。
- **质量位与时标自动联动**：写回目标单元格 `$1` 时，若目标表存在 `<col>_qual` 与 `<col>_time` 列，默认同步写入计算质量位 `16384`（`1 << 14`）与毫秒时间戳（对标 `CTHFormulaCalc::ModifyCalcValue`）。
- **实时监视工作台**：高密度 100vh 控制台，支持后台周期调度启停、单条/全量驱动计算、输出值 Canvas 2D 趋势曲线图、操作数实时快照与执行日志；内置 6 套官方主题预设及简体中文 (`zh-CN`) / English (`en-US`) / Русский (`ru-RU`) 实时多语言切换，零外部 CDN 依赖。

## 启动 Web 工作台

```powershell
python -m formula --host 127.0.0.1 --port 8879
```

常用参数：

```powershell
python -m formula `
  --workspace-root D:\codex\workspace `
  --formula-db D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db `
  --host 127.0.0.1 --port 8879
```

- 公式定义工作台：`http://127.0.0.1:8879/definitions`
- 实时监视工作台：`http://127.0.0.1:8879/monitor`
- REST API 文档：`http://127.0.0.1:8879/docs`

### 独立 CLI 批量计算 / 后台周期守护

```powershell
# 单次按优先级批量计算并写回输出库
python -m formula.runner --target-app scada

# 仅试算不写回
python -m formula.runner --dry-run --json

# 作为独立守护进程按周期自动计算
python -m formula.runner --daemon --tick 1.0
```

## Python 调用接口

```python
from formula import FormulaEngine, calc_all, calc_by_code, evaluate_expression

# 1. 面向对象接口（推荐）
engine = FormulaEngine(
    formula_db=r"D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db",
    workspace_root=r"D:\codex\workspace",
)

# 校核与试算（不写回）
check = engine.validate_formula(1)
preview = engine.preview_formula(1)

# 单条公式计算并写回输出库
res = engine.calc_formula(1, write_back=True)
res_by_code = engine.calc_by_code("LOAD1_S", write_back=True)

# 按 compute_order 优先级批量计算（对标 CTHFormulaCalc::Calc）
batch = engine.calc_all(target_app="scada", only_enabled=True, write_back=True)
print(batch.succeeded, batch.failed, batch.duration_ms)

# 2. 顶层快捷函数
calc_all(target_app="scada")
calc_by_code("LOAD1_S")
values = evaluate_expression("import math\ns = math.sqrt(p**2 + q**2)", {"p": 3, "q": 4}, tracked_vars=["s"])
```

## 多语言支持

页面右上角支持实时切换 **中文 (`zh-CN`)**、**English (`en-US`)**、**Русский (`ru-RU`)**；如需新增语言，只需在 `formula/web/i18n.js` 的 `I18N_DICT` 中新增对应语种键表并在 `index.html` 的 `#langSelect` 添加 `<option>` 即可。

## 运行测试

```powershell
python -m pytest -v
```
