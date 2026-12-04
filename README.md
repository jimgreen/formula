# Formula Studio · SQLite 公式定义、监视与 Python 计算引擎

面向多级目录 SQLite 实时库（SCADA / EMS / PAS）的独立公式定义、Python 向量计算与实时监视工作台，提供 Web 工作台、独立 CLI 守护进程、Python SDK 及 REST API，并内置 12 章 55 幅实机截图的 A4 印刷版软件使用说明书。

## 核心特性

- **公式定义与运维库 (`formula.db`)**：默认持久化于 `D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db`（自动开启 WAL 模式并同步维护 `rtdb_schema_*` 中文表/列元数据），内置 12 张核心表：`sys_formula_type`、`sys_formula_define`、`sys_formula_operand`、`formula_runtime_state`、`formula_calc_history`、`formula_version_history`、`sys_auth_user`、`sys_formula_settings`、`sys_formula_template`、`sys_audit_log`、`sys_ai_session`、`sys_ai_message`。
- **多级目录 SQLite 向量绑定**：递归扫描工作根目录下的所有 `*.db / *.sqlite / *.sqlite3`，支持单主键、复合主键、`rowid`、整表全部行 `[*]` 及空向量 `[]`，前端支持单元格原地分级下拉与三栏可视化数据拾取器。
- **原生 Python 向量引擎**：直接编写单行或多行完整 Python 代码（支持 `if/elif/else`、`for`、`def`、`math`、`numpy` 等），所有绑定变量统一以 `list[float]` 传递并区分 `read` / `write` / `readwrite` 角色；支持静态语法校核、只读试算与 What-If 模拟；写回自动变化检测（无变化记 `NOOP`）并联动更新 `<col>_qual`（`16384`）与 `<col>_time`。
- **版本快照、依赖诊断与慢计算排行**：每次保存自动生成版本快照，支持红绿逐行 Diff 对比与一键回滚；自动绘制全站读写依赖拓扑图并诊断写冲突、优先级倒挂与循环依赖；统计每条公式的均值、P95、最大耗时与慢占比并支持自定义告警阈值。
- **事件触发驱动与消息总线直连**：除周期调度外，支持 HTTP 事件 API（`POST /api/events/trigger`）、SQLite 文件/测点变位后台监听以及 **MQTT / Redis PubSub / Kafka** 消息总线直连消费（附离线 JSON 模拟注入联调），命中后自动级联计算下游依赖公式。
- **常用公式模板库**：内置 8 套高频电力/工业场景模板（视在功率与功率因数、母线电压标幺值、一阶低通滤波、周期电量累加、机组效率与损耗、越限告警、全站汇总、双表偏差率），支持一键套用新建、填入草稿及将现有公式存为自定义模板。
- **角色权限与完整操作审计导出**：支持 `viewer`（只读值班锁）与 `engineer`（工程师登录/改密）两级前后端权限隔离；自动记录全部关键变更与登录审计日志，支持按时间/动作/操作人筛选并导出 Excel 友好 CSV（UTF-8 BOM）与 JSON 报表。
- **AI 公式助手控制台（DeepSeek + Agent Harness · ≥50 人并发）**：顶栏星芒图标或快捷键 `Ctrl+K` 随时唤起，支持 8 向自由拖拽缩放与标题栏移动、100% 跟随主画面 16 套明暗主题（含 HTML 结果沙箱 `iframe` 同步变色）；内置左侧可筛选/删除的历史指令栏、单行「日志 / 结果 / 分屏」视图与独立结果页工具栏、「等候序列」指令排队/重排/「↳ 插入当前（Steer）」实时注入与撤回/删除；后端按 `X-AI-Client-Id` 严格隔离独立终端空间（128 并发上限、160 连接池、64 线程工具池与 SQLite WAL 写锁保护，实测 60 人并发零冲突）。
- **全站图标化、多主题、三语与 A4 说明书**：全站操作按钮统一纯 SVG 图标 + 110ms 全局即时 Tooltip 浮泡，零外部 CDN 依赖；内置 16 套明暗主题与简体中文 (`zh-CN`) / English (`en-US`) / Русский (`ru-RU`) 实时切换；内置 `/manual` 在线阅读与单文件离线 HTML / ISO A4 印刷版 PDF（12 章 · 55 幅实机截图）一键下载。

## 安装依赖（推荐 Python 3.11）

```powershell
# 核心运行依赖（fastapi / uvicorn / pydantic）
py -3.11 -m pip install -e .

# 按需安装消息总线直连驱动（paho-mqtt / redis / kafka-python）
py -3.11 -m pip install -e ".[bus]"

# 按需安装 MCP 服务依赖（供 AI 通过 Streamable HTTP 调用）
py -3.11 -m pip install -e ".[mcp]"

# 测试与开发依赖（pytest / httpx）
py -3.11 -m pip install -e ".[dev]"
```

## 启动 Web 工作台

```powershell
py -3.11 -m formula --host 127.0.0.1 --port 8879
```

常用参数：

```powershell
python -m formula `
  --workspace-root D:\codex\workspace `
  --formula-db D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db `
  --host 127.0.0.1 --port 8879 --tick 1.0 --auth-mode optional
```

- 大屏总览：`http://127.0.0.1:8879/dashboard`
- 公式定义工作台：`http://127.0.0.1:8879/definitions`
- 实时监视工作台：`http://127.0.0.1:8879/monitor`
- 软件使用说明书（A4 版）：`http://127.0.0.1:8879/manual`
- MCP 服务（Streamable HTTP）：`POST http://127.0.0.1:8879/mcp` 或 `POST http://127.0.0.1:8879/api/mcp`
- REST API 文档：`http://127.0.0.1:8879/docs`

### MCP 服务接入（供 AI 调用）

Web 工作台启动时默认自动暴露标准 **Streamable HTTP** MCP 端点（`POST /mcp` 与 `POST /api/mcp`），支持 `initialize`、`tools/list`、`tools/call`、`resources/list`、`resources/read`、`prompts/list`、`prompts/get`。全部 36 个工具统一带 `formula_` 模块前缀，并在 `ToolAnnotations` / `meta.risk_level` / 描述首行明确区分 `[只读]`、`[写操作]`、`[高危写操作]`、`[高危控机]`，高危删除/清空要求显式 `confirm=True`，所有写操作均记录到 `sys_audit_log`（`actor="mcp_ai"`）。

```powershell
# 方式 A：随 Web 工作台共享启动（推荐，支持 --mcp-read-only 只读模式与 --mcp-tool-prefix）
python -m formula --host 127.0.0.1 --port 8879

# 方式 B：独立启动 MCP Streamable HTTP 服务
python -m formula.mcp_server --transport streamable-http --host 127.0.0.1 --port 8880

# 方式 C：兼容本地 stdio 进程模式
python -m formula.mcp_server --transport stdio --read-only
```

AI 客户端 MCP 配置示例：

```json
{
  "mcpServers": {
    "formula-studio": {
      "url": "http://127.0.0.1:8879/mcp"
    }
  }
}
```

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

engine = FormulaEngine(
    formula_db=r"D:\codex\workspace\realtime\qinling\sqldb\formula\formula.db",
    workspace_root=r"D:\codex\workspace",
)

# 校核与试算（不写回）
check = engine.validate_formula(1)
assert check.valid, check.errors
preview = engine.preview_formula(1, overrides={"p_mw": 180.5})

# 按 compute_order 优先级批量计算并写回
batch = engine.calc_all(target_app="scada", only_enabled=True, write_back=True)
print(batch.succeeded, batch.failed, batch.duration_ms)

# 不连库独立表达式求值
values = evaluate_expression("import math\ns = math.sqrt(p**2 + q**2)", {"p": 3, "q": 4}, tracked_vars=["s"])
```

## 运行测试

```powershell
python -m pytest -v
```
