# trip-copilot v1 分阶段研发路线图与交接任务清单

> **目标受众**：主力 Coding 实施阶段交接清单  
> **预计首期总工期（M0 ~ M3）**：7 ~ 11 人日  
> **前置基线**：严格遵守 [v1 架构设计文档](./architecture.md) 与 [ADR-001 ~ ADR-005](./adr/0001-v1-architecture-decisions.md)

---

## 开发前置约定

1. **运行环境**：Python 3.11+，统一使用 `uv` 管理虚拟环境与依赖（`pyproject.toml` + `uv.lock`）。
2. **代码质量**：使用 `pytest`（+ `pytest-asyncio`）做单测与集成测试，使用 `ruff` 做 lint 与格式化校验。
3. **严格红线**：
   - 全程纯 CLI / MCP / Python 直连库，**严禁引入 Playwright / DrissionPage / Selenium 或任何网页爬取逻辑**。
   - **严禁将 API Key 硬编码或提交入仓库**；仅通过环境变量注入（如 `ROLLINGGO_API_KEY`、`OPENAI_API_KEY` 等）。
4. **离线可复现测试原则**：每个外部 Provider 均需在 `tests/fixtures/` 保存脱敏后的真实返回快照（JSON），所有 CI 与回归测试默认基于快照离线运行，不依赖实时外网。

---

## M0｜工程骨架 + Pydantic 契约 + 单文件 HTML 工作台原型（1~2 天）

### 阶段目标
搭起 `uv` 工程骨架、锁定 L3 全部 Pydantic v2 数据契约，并用 Mock `TripReportPayload` 端到端渲染出可交互的单文件 HTML 工作台原型，确保前后端数据契约（`window.__TRIP_DATA__`）在接入真实数据源前完全冻结。

### 交付文件列表
- `pyproject.toml`（及 `.gitignore` 忽略 `outputs/`、本地缓存与 `.env`）
- `src/trip_copilot/__init__.py`
- `src/trip_copilot/config.py`
- `src/trip_copilot/cli.py`（含 `plan` 子命令与 `--mock` / `--no-llm` / `--open` 参数）
- `src/trip_copilot/models/query.py`（`TripQuery`）
- `src/trip_copilot/models/transport.py`（`BookingLink`、`Segment`、`TransportOption`、`DatePricePoint`）
- `src/trip_copilot/models/hotel.py`（`RoomRate`）
- `src/trip_copilot/models/report.py`（`ConflictWarning`、`RejectedOption`、`TripReportPayload`）
- `src/trip_copilot/renderers/html_workbench.py`
- `src/trip_copilot/renderers/templates/workbench.html`
- `tests/fixtures/mock_report_payload.json`
- `tests/unit/test_models.py`
- `tests/unit/test_html_workbench.py`

### 任务清单
- [ ] 使用 `uv` 初始化 Python 3.11+ 项目骨架，配置 `pydantic>=2`、`typer`、`rich`、`pytest`、`pytest-asyncio`、`ruff` 等核心依赖。
- [ ] 实现 L3 全部 9 个 Pydantic v2 核心模型（`TripQuery`、`BookingLink`、`Segment`、`TransportOption`、`RoomRate`、`ConflictWarning`、`RejectedOption`、`DatePricePoint`、`TripReportPayload`），严格校验 `price_confidence` 枚举与 CNY 非负金额约束。
- [ ] 实现 `Typer + Rich` CLI 骨架（支持结构化参数直跑、`--no-llm`、`--mock`、`--output`、`--open`）。
- [ ] 实现自包含单文件 HTML 工作台模板 `workbench.html` 与渲染器 `html_workbench.py`，通过 `window.__TRIP_DATA__` 注入载荷，完成以下核心交互：
  - [ ] 偏好滑块（预算 / 耗时 / 舒适度）实时前端重排；
  - [ ] 帕累托散点图（总耗时 vs CNY 总价）；
  - [ ] 交通 × 酒店房型双栏「搭积木」实时算全程总价与预算差额；
  - [ ] 选定组合联动高亮 `ConflictWarning` 动态避坑提醒；
  - [ ] 前后 ±3~5 天最低价日期柱状图；
  - [ ] `RejectedOption` 淘汰方案折叠展示；
  - [ ] 一键复制核对清单按钮。
- [ ] 编写 `tests/fixtures/mock_report_payload.json`（覆盖火车、直飞、中转、多家酒店房型、高/中危冲突、淘汰方案与 7 天价格矩阵）。

### 验收标准
- 执行 `uv run trip-copilot plan --from 北京 --to 上海 --depart 2026-05-01 --nights 2 --mock --no-llm` 在 1 秒内生成自包含 HTML 文件，无外部 CDN 强依赖（断网可直接打开且全部交互与图表正常渲染）。
- `TripReportPayload.model_validate_json()` 与 `model_dump_json()` 往返无损通过，字段与 `docs/architecture.md` 定义 100% 一致。
- `uv run pytest` 与 `uv run ruff check .` 全部通过。

### 离线快照测试要求
- `tests/unit/test_models.py` 校验 `mock_report_payload.json` 反序列化、非法币种/负价格/缺失必填字段报错边界。
- `tests/unit/test_html_workbench.py` 校验渲染出的 HTML 正确嵌入 `window.__TRIP_DATA__`、转义 `</script>` 等特殊字符防 XSS 注入、且无遗留未替换模板占位符。

---

## M1｜交通纯 CLI / MCP 链路打通（12306 + fli + swoop 两阶段懒加载 + SQLite TTL 缓存，2~3 天）

### 阶段目标
打通统一 MCP 桥接、本地 SQLite 5~10 分钟 TTL 缓存、国内火车票（12306）与机票两阶段检索（`fli` + `swoop` Top 3~5 懒加载），实现并发检索与单源故障优雅降级。

### 交付文件列表
- `src/trip_copilot/cache/sqlite_cache.py`
- `src/trip_copilot/providers/base.py`
- `src/trip_copilot/providers/mcp_bridge.py`
- `src/trip_copilot/providers/rail/china_12306.py`
- `src/trip_copilot/providers/flight/fli_provider.py`
- `src/trip_copilot/providers/flight/swoop_provider.py`
- `src/trip_copilot/engine/normalizer.py`（货币/含税总价与 `price_confidence` 归一化）
- `tests/fixtures/12306_sample.json`
- `tests/fixtures/fli_flights_sample.json`
- `tests/fixtures/fli_date_matrix_sample.json`
- `tests/fixtures/swoop_booking_sample.json`
- `tests/unit/test_sqlite_cache.py`
- `tests/unit/test_rail_provider.py`
- `tests/unit/test_flight_two_stage.py`

### 任务清单
- [ ] 实现 `sqlite_cache.py`：基于 SQLite 的本地键值缓存，默认 TTL 5~10 分钟可配，支持命名空间、过期清理与 `--no-cache` 旁路。
- [ ] 实现 `providers/mcp_bridge.py`：封装官方 `mcp` Python Client SDK，支持 stdio 与 HTTP 两种 MCP Server 连接方式，内置连接超时、调用超时与异常包装。
- [ ] 实现 `providers/rail/china_12306.py`：对接 `Joooook/12306-mcp`（并兼容 `12306-skill` / `mcp-server-12306`），解析余票、席别票价、经停与常规中转，输出 `TransportOption` + 12306 查票入口与车次一键复制载荷。
- [ ] 实现 `providers/flight/fli_provider.py`（Stage 1）：对接 `punitarani/fli`，并发拉取目标日直达/单次中转航班与前后 ±3~5 天最低价日期矩阵（`DatePricePoint`），生成 Google Flights `tfs` 深链。
- [ ] 实现 `providers/flight/swoop_provider.py`（Stage 2 懒加载）：对接 `saraswatayu/swoop`，严格仅对初筛 Top 3~5 候选航班并发调用 `GetBookingResults`，补齐航司官网/OTA 卖家名、实时含税价与 `booking_url`；单条或全量失败时自动降级回 `fli` 深链并调整 `price_confidence`。
- [ ] 实现 `engine/normalizer.py`：将各来源票价统一归一化为人民币 CNY 含税总价并准确标注 `price_confidence`。
- [ ] 录制真实脱敏快照至 `tests/fixtures/`（`12306_sample.json`、`fli_flights_sample.json`、`fli_date_matrix_sample.json`、`swoop_booking_sample.json`）。

### 验收标准
- 真实在线 smoke test（国内跨城线路如 北京→上海）：并发执行 12306 + `fli` + `swoop`（Top 3~5）全流程耗时控制在 **8~15 秒**内；命中 SQLite 缓存的二次查询 **< 500 ms**。
- `swoop` 调用次数严格 `<= 5`（仅针对初筛 Top 3~5 候选）；模拟 `swoop` 超时/异常时，不报错崩溃且对应航班自动降级为 `fli` 的 `tfs` 深链并标记 `provider_status["swoop"] = "degraded"`。
- 模拟 12306 超时时，机票结果仍完整返回并在 `provider_status["rail_12306"]` 显式标记降级。

### 离线快照测试要求
- `test_sqlite_cache.py` 覆盖命中、过期失效、强制刷新、并发读写。
- `test_rail_provider.py` 与 `test_flight_two_stage.py` 全部注入 `tests/fixtures/` 快照离线运行，验证字段映射、一键复制载荷生成、Top-N 截断逻辑、`swoop` 失败降级及 CNY 归一化精度。

---

## M2｜实时酒店房型纯 CLI / MCP 双通道打通（stays 免 Key + RollingGo MCP + router，2~3 天）

### 阶段目标
在**零浏览器自动化、零网页爬取**前提下，打通 RollingGo 官方免费 MCP 主通道与 `him229/stays` 免 Key 零配置通道，通过 `router.py` 实现按密钥与目的地自动路由及热备降级，输出标准 `RoomRate` 列表。

### 交付文件列表
- `src/trip_copilot/providers/hotel/rollinggo_mcp.py`
- `src/trip_copilot/providers/hotel/stays_provider.py`
- `src/trip_copilot/providers/hotel/router.py`
- `tests/fixtures/rollinggo_hotels_sample.json`
- `tests/fixtures/stays_hotels_sample.json`
- `tests/unit/test_hotel_providers.py`
- `tests/unit/test_hotel_router.py`

### 任务清单
- [ ] 实现 `providers/hotel/stays_provider.py`（免 Key 零配置通道）：对接 `him229/stays`（Python 库 / `stays` CLI / FastMCP），查询实时房型与多 OTA 报价，归一化为 `RoomRate`（含全程多晚含税总价 CNY、早餐/取消标记与 OTA 直达链接）。
- [ ] 实现 `providers/hotel/rollinggo_mcp.py`（主通道）：通过 `mcp_bridge.py` 对接 `RollingGo-AI/rollinggo-hotel-mcp-cn`（读取 `ROLLINGGO_API_KEY`），拉取实时房型、早餐、免费取消截止时间、24h 前台/入住限制信息与实时总价。
- [ ] 实现 `providers/hotel/router.py`：
  - [ ] 有 `ROLLINGGO_API_KEY` 且通道正常时优先路由至 RollingGo；
  - [ ] 无 Key、配额超限或调用超时时自动无缝回退至 `stays`；
  - [ ] 支持按目的地与配置合并多渠道结果并基于酒店名/地址去重，同时在 `provider_status` 清晰记录实际生效渠道与降级原因。
- [ ] 接入 SQLite TTL 缓存（按城市/商圈/入住退房日期/人数缓存 5~10 分钟）。
- [ ] 录制真实脱敏快照至 `tests/fixtures/`（`rollinggo_hotels_sample.json`、`stays_hotels_sample.json`）。

### 验收标准
- **无任何 API Key 的干净环境**下，自动走 `stays` 免 Key 通道成功返回真实房型报价与 OTA 链接，零报错。
- 配置 `ROLLINGGO_API_KEY` 后，自动优先走 RollingGo 主通道返回实时房型与取消政策；人为注入 RollingGo 超时/错误时，自动降级至 `stays` 且整体查询不中断。
- 所有 `RoomRate.total_price_cny` 均为「全部入住晚数 × 含税费服务费」的 CNY 总价，与 `nightly_price_cny` 换算一致。

### 离线快照测试要求
- `test_hotel_providers.py` 基于两个快照离线验证房型解析、取消政策/早餐/24h 前台字段抽取与 CNY 多晚含税总价换算。
- `test_hotel_router.py` 覆盖 4 类路由矩阵：有 Key 正常（走 RollingGo）、无 Key（走 stays）、有 Key 但 RollingGo 失败（自动降级 stays）、双源同时失败（返回空房型列表 + `data_degraded` 告警且不崩溃）。

---

## M3｜确定性引擎 + 跨模块避坑规则 + 攻略闭环与离线单测（2~3 天）

### 阶段目标
完成 L4 确定性决策与避坑引擎（隐性成本、帕累托前沿与量化淘汰、跨交通×酒店冲突校验、量化购票时机）、L5 攻略生成（`--no-llm` 模板兜底 + 可选 LLM 只读润色），以及全链路 CLI → 单文件 HTML 闭环。

### 交付文件列表
- `src/trip_copilot/engine/hidden_cost.py`
- `src/trip_copilot/engine/combiner.py`（首期直达+常规中转，预留 `ComboStrategy` 扩展点）
- `src/trip_copilot/engine/pareto.py`
- `src/trip_copilot/engine/conflict_rules.py`
- `src/trip_copilot/engine/pipeline.py`
- `src/trip_copilot/intent/parser.py`
- `src/trip_copilot/narrative/template_writer.py`
- `src/trip_copilot/narrative/llm_polisher.py`
- `tests/unit/test_hidden_cost.py`
- `tests/unit/test_pareto.py`
- `tests/unit/test_conflict_rules.py`
- `tests/unit/test_narrative.py`
- `tests/integration/test_pipeline_offline.py`

### 任务清单
- [ ] 实现 `engine/hidden_cost.py`：廉航托运行李费显性化、远郊机场夜间/早班打车接驳费显性化，写入 `hidden_cost_breakdown` 并计入 `total_price_cny`。
- [ ] 实现 `engine/combiner.py`：完成首期直达与常规中转的统一整理，定义 `ComboStrategy` 抽象接口为 M4 空铁联运与过夜中转留出扩展点。
- [ ] 实现 `engine/pareto.py`：计算帕累托最优前沿（总价 / 总耗时 / 中转舒适度惩罚），对被支配方案生成 `RejectedOption` 与可读的量化淘汰原因。
- [ ] 实现 `engine/conflict_rules.py`：
  - [ ] 晚班落地 `>23:00` × 酒店非 24h 前台 / 晚到截止冲突（`high` 高危预警）；
  - [ ] 不可取消特惠房 × 未锁死/参考价航班风险提醒（`medium`）；
  - [ ] 紧绷中转时间与无免费托运行李额提醒；
  - [ ] 基于 `DatePricePoint` 日期矩阵生成量化购票时机建议（价差金额与百分比）。
- [ ] 实现 `narrative/template_writer.py`（`--no-llm` 确定性攻略模板）与 `narrative/llm_polisher.py`（可选只读 LLM 润色 + 数值/标识防篡改校验守卫）。
- [ ] 实现 `intent/parser.py`（可选自然语言解析为 `TripQuery`，`--no-llm` 时直接跳过）。
- [ ] 实现 `engine/pipeline.py` 并接入 `cli.py`：串联全并发数据获取、归一化、决策避坑、攻略生成与单文件 HTML 渲染输出。

### 验收标准
- 执行完整 CLI 命令（加 `--no-llm`）：在无任何 LLM Key 条件下完整产出单文件 HTML 决策工作台，所有价格、隐性成本明细、帕累托标记、淘汰原因、冲突告警与日期柱图完全对齐。
- 关键避坑规则 100% 命中：
  - 构造 `23:20` 落地航班 + 非 24h 前台酒店时，准确触发 `high` 级 `late_arrival_checkin` 告警并在 HTML 选中该组合时高亮展示；
  - 构造不可退房 + 降级参考价航班时，准确触发 `medium` 级 `non_refundable_risk` 告警；
  - 构造 ±3 天内存在明显更低票价时，`timing_advice` 给出准确价差金额与百分比。
- LLM 润色守卫验证：若模拟 LLM 返回被篡改的金额或虚构车次，校验守卫拦截并自动回退至 `template_writer.py` 确定性输出。
- 全量离线测试套件（`uv run pytest`）零外网依赖、100% 通过。

### 离线快照测试要求
- `tests/integration/test_pipeline_offline.py` 串联 M1 与 M2 全部 `tests/fixtures/*.json` 快照，在彻底断网/Mock 网络环境下完整跑通 `TripQuery -> Pipeline -> TripReportPayload -> HTML 文件`，断言产物中 `window.__TRIP_DATA__` 结构完整、核心指标精确、无任何运行时异常。

---

## M4｜后续演进项（v1 闭环后按需迭代）

> 本阶段均建立在 M0~M3 已锁定的核心契约与 `window.__TRIP_DATA__` 之上，无需推倒重写核心引擎或工作台前端。

### 交付范围与任务清单
- [ ] **空铁联运与过夜中转扩展（借鉴 `huanchong-99/Go-Home`）**
  - 交付文件：`src/trip_copilot/engine/strategies/air_rail_combo.py`、`src/trip_copilot/engine/strategies/overnight_transfer.py`、`tests/fixtures/air_rail_combo_sample.json`、`tests/unit/test_air_rail_combo.py`
  - 任务：基于 `engine/combiner.py` 预留的 `ComboStrategy` 接口，引入枢纽换乘图谱、跨站衔接耗时约束与中转城过夜房费联算。
  - 验收标准：典型直飞高价冷门线路可产出有效空铁联运方案并纳入帕累托前沿比较；冷查询总耗时仍控制在 20 秒以内；离线快照单测覆盖换乘时间不足自动过滤。
- [ ] **~50 行 FastAPI 本地可重查微 Web（Phase 2）**
  - 交付文件：`src/trip_copilot/web/app.py`、`tests/integration/test_web_api.py`
  - 任务：新增轻量 `trip-copilot serve` 命令，暴露 `GET /`（复用同一 `workbench.html`）与 `POST /api/search`（直调 `engine/pipeline.py` 返回 `TripReportPayload` JSON），支持浏览器内改日期/预算/城市实时重查。
  - 验收标准：后端路由代码保持极简（核心适配约 50 行），基于 `TestClient` + 离线 fixtures 验证接口返回合法 `TripReportPayload`。
- [ ] **MCP Apps（`modelcontextprotocol/ext-apps`）封装（Phase 3）**
  - 交付文件：`src/trip_copilot/mcp_server/server.py`、`tests/integration/test_mcp_app_server.py`
  - 任务：将 `trip-copilot` 封装为标准 MCP Server，注册查询 Tool，并将单文件 HTML 工作台注册为 `ui://trip-copilot/workbench` 资源，按 `ext-apps` 协议注入 `window.__TRIP_DATA__`。
  - 验收标准：前端代码零重写，MCP 客户端调用查询工具即可直接渲染同一套交互式决策工作台；离线协议单测验证 Tool schema 与 `ui://` 资源读取。
