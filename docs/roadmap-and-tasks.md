# trip-copilot v1 分阶段研发路线图与交接任务清单

> **当前交付顺序**　A 先确定输入与报告契约，B 算价与离线交互、C 只读来源与配额在 A 后并行，D 集成和分级验收。以 [ADR-007](adr/0007-domestic-comparison.md) 和 [验收记录](acceptance.md) 为准。以下历史 M0–M4 清单的工期、免 Key 必得房价和渠道承诺已撤销。

> **目标受众**：主力 Coding 实施阶段交接清单  
> **预计首期总工期（M0 ~ M3）**：7 ~ 11 人日  
> **前置基线**：严格遵守 [业务需求与交互效果规格书](./product-and-ux.md)、[v1 架构设计文档](./architecture.md) 与 [ADR-001 ~ ADR-006](./adr/0001-v1-architecture-decisions.md)，前端视觉与交互基线参照 [docs/demo/workbench-preview.html](./demo/workbench-preview.html)

---

## 开发前置约定

1. **运行环境**：Python 3.11+，统一使用 `uv` 管理虚拟环境与依赖（`pyproject.toml` + `uv.lock`）。
2. **代码质量**：使用 `pytest`（+ `pytest-asyncio`）做单测与集成测试，使用 `ruff` 做 lint 与格式化校验。
3. **严格红线**：
   - 全程纯 CLI / MCP / Python 直连库，**严禁引入 Playwright / DrissionPage / Selenium 或任何网页爬取逻辑**。
   - **严禁将 API Key 或 `outputs/` 下的个人出行 HTML 报告提交入仓库**；仅通过环境变量注入密钥（参考 `.env.example`，`.env` 与 `outputs/` 已由 `.gitignore` 强屏蔽）。
4. **离线可复现测试原则**：每个外部 Provider 均需在 `tests/fixtures/` 保存脱敏后的真实返回快照（JSON），所有 CI 与回归测试默认基于快照离线运行，不依赖实时外网。

---

## M0｜工程骨架 + Pydantic 契约 + 单文件 HTML 工作台原型（1~2 天）

### 阶段目标
搭起 `uv` 工程骨架、锁定 L3 全部 Pydantic v2 数据契约（含 `fetched_at` 时效字段、`ProviderStatus`、门到门耗时字段、酒店 7 大必显字段与单程/往返入离日期字段），并用 Mock `TripReportPayload` 端到端渲染出可交互的单文件 HTML 工作台原型，确保前后端数据契约（`window.__TRIP_DATA__`）在接入真实数据源前完全冻结。

### 交付文件列表
- `pyproject.toml`（复用已建立的 `.gitignore` 与 `.env.example` 基线）
- `src/trip_copilot/__init__.py`
- `src/trip_copilot/config.py`
- `src/trip_copilot/cli.py`（含 `plan` 子命令与 `--mock` / `--no-llm` / `--open` / `--return` / `--checkin` / `--checkout` 参数）
- `src/trip_copilot/models/query.py`（`TripQuery`，含单程/往返与入离日期逻辑校验）
- `src/trip_copilot/models/transport.py`（`BookingLink`、`Segment`、`TransportOption`、`DatePricePoint`）
- `src/trip_copilot/models/hotel.py`（`RoomRate`，含 `bed_type`、`window_type`、`max_guests`、`fetched_at` 等必显字段）
- `src/trip_copilot/models/report.py`（`ProviderStatus`、`ConflictWarning`、`RejectedOption`、`TripReportPayload`）
- `src/trip_copilot/renderers/html_workbench.py`
- `src/trip_copilot/renderers/templates/workbench.html`
- `tests/fixtures/mock_report_payload.json`
- `tests/unit/test_models.py`
- `tests/unit/test_html_workbench.py`

### 任务清单
- [ ] 使用 `uv` 初始化 Python 3.11+ 项目骨架，配置 `pydantic>=2`、`typer`、`rich`、`pytest`、`pytest-asyncio`、`ruff` 等核心依赖。
- [ ] 实现 L3 全部 Pydantic v2 核心模型（`TripQuery`、`ProviderStatus`、`BookingLink`、`Segment`、`TransportOption`、`RoomRate`、`ConflictWarning`、`RejectedOption`、`DatePricePoint`、`TripReportPayload`）：
  - [ ] 严格校验 `price_confidence` 枚举、CNY 非负金额约束，以及 `TransportOption` / `RoomRate` / `TripReportPayload` 的 `fetched_at`、`price_disclaimer` 字段；
  - [ ] 在 `TransportOption` 中内置 `door_to_door_minutes` 与 `transit_breakdown`；
  - [ ] 在 `RoomRate` 中明确 `bed_type`、`window_type`、`max_guests`、`breakfast_included`、`free_cancel_before`、`has_24h_front_desk`、`fetched_at` 等防失真必显字段；
  - [ ] 在 `TripQuery` 中实现 `trip_type`（`oneway` / `roundtrip`）与 `depart_date` / `return_date` / `checkin_date` / `checkout_date` 推导及倒挂拦截校验器。
- [ ] 实现 `Typer + Rich` CLI 骨架（支持结构化参数直跑、`--no-llm`、`--mock`、`--output`、`--open`）。
- [ ] 参照静态预览原型 [docs/demo/workbench-preview.html](./demo/workbench-preview.html) 实现自包含单文件 HTML 工作台模板 `workbench.html` 与渲染器 `html_workbench.py`，通过 `window.__TRIP_DATA__` 注入载荷，完成以下核心交互：
  - [ ] 顶部总账、票面/门到门耗时、精确实时采集时间戳与 `ProviderStatus` 状态标牌；
  - [ ] 偏好滑块（更省钱 ↔ 更省时）实时前端重排与硬过滤开关（过滤红眼/极晚落地、仅看免费取消房型）；
  - [ ] 门到门帕累托散点图（门到门预估耗时 vs CNY 含隐性总价）；
  - [ ] 交通 × 酒店房型（同屏 7 大必显字段）双栏「搭积木」实时算全程总价与预算差额；
  - [ ] 选定组合联动高亮 `ConflictWarning` 动态避坑提醒；
  - [ ] 前后 ±3~5 天最低价日期柱状图；
  - [ ] `RejectedOption` 淘汰方案折叠展示；
  - [ ] 购票直达按钮、变价免责提示与一键复制核对清单按钮。
- [ ] 编写 `tests/fixtures/mock_report_payload.json`（覆盖火车、直飞、红眼跨夜、多家酒店房型、高/中危冲突、淘汰方案与 7 天价格矩阵）。

### 验收标准
- 执行 `uv run trip-copilot plan --from 上海 --to 成都 --depart 2026-05-15 --return 2026-05-17 --nights 2 --mock --no-llm` 在 1 秒内生成自包含 HTML 文件，无外部 CDN 强依赖（断网可直接打开且全部交互与图表正常渲染）。
- `TripReportPayload.model_validate_json()` 与 `model_dump_json()` 往返无损通过，字段与 `docs/architecture.md` 定义 100% 一致。
- `uv run pytest` 与 `uv run ruff check .` 全部通过。

### 离线快照测试要求
- `tests/unit/test_models.py` 校验 `mock_report_payload.json` 反序列化、非法币种/负价格/缺失 `fetched_at`、以及往返/入离日期倒挂报错边界。
- `tests/unit/test_html_workbench.py` 校验渲染出的 HTML 正确嵌入 `window.__TRIP_DATA__`、转义 `</script>` 等特殊字符防 XSS 注入、且无遗留未替换模板占位符。

---

## M1｜交通纯 CLI / MCP 链路打通（12306 + fli + swoop 两阶段懒加载 + SQLite TTL 缓存，2~3 天）

### 阶段目标
打通地点标准化层（`Location Resolver`）、门到门接驳估算（规则引擎 + 预留地图 CLI/MCP 扩展口）、统一 MCP 桥接、本地 SQLite 5~10 分钟 TTL 缓存、国内火车票（12306）与机票两阶段检索（`fli` 同城多机场 + `swoop` Top 3~5 懒加载），实现并发检索、精确 `fetched_at` 记录与单源故障优雅降级。

### 交付文件列表
- `src/trip_copilot/cache/sqlite_cache.py`
- `src/trip_copilot/providers/base.py`
- `src/trip_copilot/providers/mcp_bridge.py`
- `src/trip_copilot/providers/location/resolver.py`（地点标准化层：城市 → 12306 车站 / 同城多机场 IATA / 酒店商圈坐标）
- `src/trip_copilot/providers/location/transit.py`（门到门接驳路程估算 + 预留地图 CLI/MCP 抽象接口）
- `src/trip_copilot/providers/rail/china_12306.py`
- `src/trip_copilot/providers/flight/fli_provider.py`
- `src/trip_copilot/providers/flight/swoop_provider.py`
- `src/trip_copilot/engine/normalizer.py`（货币/含税总价、`fetched_at` 与 `price_confidence` 归一化）
- `tests/fixtures/12306_sample.json`
- `tests/fixtures/fli_flights_sample.json`
- `tests/fixtures/fli_date_matrix_sample.json`
- `tests/fixtures/swoop_booking_sample.json`
- `tests/unit/test_location_and_transit.py`
- `tests/unit/test_sqlite_cache.py`
- `tests/unit/test_rail_provider.py`
- `tests/unit/test_flight_two_stage.py`

### 任务清单
- [ ] 实现 `providers/location/resolver.py`：统一解析城市名 → 12306 车站列表、机场 IATA 三字码列表（支持同城多机场如上海 `SHA`/`PVG`、北京 `PEK`/`PKX`、成都 `CTU`/`TFU` 并发查询）及酒店城市/商圈坐标与近远郊属性。
- [ ] 实现 `providers/location/transit.py`：实现基于安检候车冗余、远郊机场等级与夜间/早班轨交规则的门到门耗时与夜间打车费确定性估算，并定义 `TransitEstimator` 协议接口预留未来地图 CLI/MCP 扩展口。
- [ ] 实现 `sqlite_cache.py`：基于 SQLite 的本地键值缓存，默认 TTL 5~10 分钟可配，支持命名空间、过期清理、`--no-cache` 旁路，并在命中缓存时保留原始 `fetched_at` 时间戳。
- [ ] 实现 `providers/mcp_bridge.py`：封装官方 `mcp` Python Client SDK，支持 stdio 与 HTTP 两种 MCP Server 连接方式，内置连接超时、调用超时与异常包装。
- [ ] 实现 `providers/rail/china_12306.py`：对接 `Joooook/12306-mcp`（并兼容 `12306-skill` / `mcp-server-12306`），解析余票、席别票价、经停与常规中转，输出带 `fetched_at` 的 `TransportOption` + 12306 查票入口与车次一键复制载荷。
- [ ] 实现 `providers/flight/fli_provider.py`（Stage 1）：对接 `punitarani/fli`，结合 `Location Resolver` 并发拉取同城多机场直达/单次中转航班与前后 ±3~5 天最低价日期矩阵（`DatePricePoint`），生成 Google Flights `tfs` 深链并记录 `fetched_at`。
- [ ] 实现 `providers/flight/swoop_provider.py`（Stage 2 懒加载）：对接 `saraswatayu/swoop`，严格仅对初筛 Top 3~5 候选航班并发调用 `GetBookingResults`，补齐航司官网/OTA 卖家名、实时含税价、`fetched_at` 与 `booking_url`；单条或全量失败时自动降级回 `fli` 深链并调整 `price_confidence`。
- [ ] 实现 `engine/normalizer.py`：将各来源票价统一归一化为人民币 CNY 含税总价、填充 `ProviderStatus` 与 `price_confidence`。
- [ ] 录制真实脱敏快照至 `tests/fixtures/`（`12306_sample.json`、`fli_flights_sample.json`、`fli_date_matrix_sample.json`、`swoop_booking_sample.json`）。

### 验收标准
- `Location Resolver` 对「上海」「北京」「成都」等高频多机场城市准确返回全部 IATA 三字码与车站列表，未知城市给出明确可诊断提示或优雅回退。
- 真实在线 smoke test（国内跨城线路如 上海→成都 或 北京→上海）：并发执行 12306 + `fli`（多机场）+ `swoop`（Top 3~5）全流程耗时控制在 **8~15 秒**内；命中 SQLite 缓存的二次查询 **< 500 ms** 且正确保留原始 `fetched_at`。
- `swoop` 调用次数严格 `<= 5`（仅针对初筛 Top 3~5 候选）；模拟 `swoop` 超时/异常时，不报错崩溃且对应航班自动降级为 `fli` 的 `tfs` 深链并在 `provider_status["swoop"]` 标记 `status="degraded"`。
- 模拟 12306 超时时，机票结果仍完整返回并在 `provider_status["rail_12306"]` 显式标记降级。

### 离线快照测试要求
- `test_location_and_transit.py` 覆盖多机场/多车站解析、高铁 vs 国内/国际航班安检冗余及远郊机场夜间打车估算。
- `test_sqlite_cache.py` 覆盖命中、原始 `fetched_at` 保留、过期失效、强制刷新、并发读写。
- `test_rail_provider.py` 与 `test_flight_two_stage.py` 全部注入 `tests/fixtures/` 快照离线运行，验证字段映射、一键复制载荷生成、Top-N 截断逻辑、`swoop` 失败降级及 CNY 归一化精度。

---

## M2｜实时酒店房型纯 CLI / MCP 双通道打通（stays 免 Key + RollingGo MCP + router，2~3 天）

### 阶段目标
在**零浏览器自动化、零网页爬取**前提下，打通 RollingGo 官方免费 MCP 主通道与 `him229/stays` 免 Key 零配置通道，通过 `router.py` 实现按密钥与目的地自动路由及热备降级，输出包含全部防失真必显字段的标准 `RoomRate` 列表。

### 交付文件列表
- `src/trip_copilot/providers/hotel/rollinggo_mcp.py`
- `src/trip_copilot/providers/hotel/stays_provider.py`
- `src/trip_copilot/providers/hotel/router.py`
- `tests/fixtures/rollinggo_hotels_sample.json`
- `tests/fixtures/stays_hotels_sample.json`
- `tests/unit/test_hotel_providers.py`
- `tests/unit/test_hotel_router.py`

### 任务清单
- [ ] 实现 `providers/hotel/stays_provider.py`（免 Key 零配置通道）：对接 `him229/stays`（Python 库 / `stays` CLI / FastMCP），查询实时房型与多 OTA 报价，归一化为 `RoomRate`（含全程多晚含税总价 CNY、早餐、`bed_type`、`window_type`、`max_guests`、取消标记、`fetched_at` 与 OTA 直达链接）。
- [ ] 实现 `providers/hotel/rollinggo_mcp.py`（主通道）：通过 `mcp_bridge.py` 对接 `RollingGo-AI/rollinggo-hotel-mcp-cn`（读取 `ROLLINGGO_API_KEY`），拉取实时房型、早餐、床型/窗型/可住人数、免费取消截止时间、24h 前台/入住限制信息、实时总价与 `fetched_at`。
- [ ] 实现 `providers/hotel/router.py`：
  - [ ] 有 `ROLLINGGO_API_KEY` 且通道正常时优先路由至 RollingGo；
  - [ ] 无 Key、配额超限或调用超时时自动无缝回退至 `stays`；
  - [ ] 结合 `Location Resolver` 输出的城市/商圈参数支持多渠道结果合并与去重，并在结构化 `provider_status` 中清晰记录实际生效渠道、采集时间与降级原因。
- [ ] 接入 SQLite TTL 缓存（按城市/商圈/入住退房日期/人数缓存 5~10 分钟，保留原始 `fetched_at`）。
- [ ] 录制真实脱敏快照至 `tests/fixtures/`（`rollinggo_hotels_sample.json`、`stays_hotels_sample.json`）。

### 验收标准
- **无任何 API Key 的干净环境**下，自动走 `stays` 免 Key 通道成功返回真实房型报价与 OTA 链接，零报错。
- 配置 `ROLLINGGO_API_KEY` 后，自动优先走 RollingGo 主通道返回实时房型与取消政策；人为注入 RollingGo 超时/错误时，自动降级至 `stays` 且整体查询不中断。
- 所有 `RoomRate.total_price_cny` 均为「全部入住晚数 × 含税费服务费」的 CNY 总价，与 `nightly_price_cny` 换算一致，且必显字段（`bed_type`、`window_type`、`max_guests`、`breakfast_included`、`free_cancel_before`、`has_24h_front_desk`、`fetched_at`）映射准确，缺失值显式标注为 `None`（前端展示「待下单页核实」而不猜测）。

### 离线快照测试要求
- `test_hotel_providers.py` 基于两个快照离线验证房型解析、7 大必显字段（含床型/窗型/可住人数/采集时间/取消截止点/24h 前台）抽取与 CNY 多晚含税总价换算。
- `test_hotel_router.py` 覆盖 4 类路由矩阵：有 Key 正常（走 RollingGo）、无 Key（走 stays）、有 Key 但 RollingGo 失败（自动降级 stays）、双源同时失败（返回空房型列表 + `data_degraded` 告警且不崩溃）。

---

## M3｜确定性引擎 + 跨模块避坑规则 + 攻略闭环与离线单测（2~3 天）

### 阶段目标
完成 L4 确定性决策与避坑引擎（门到门耗时与隐性成本显性化、帕累托前沿与量化淘汰、跨交通×酒店冲突与单程/往返首尾日期联动校验 `pitfalls.py`、量化购票时机）、L5 攻略生成（`--no-llm` 模板兜底 + 可选 LLM 只读润色），以及全链路 CLI → 单文件 HTML 闭环。

### 交付文件列表
- `src/trip_copilot/engine/hidden_cost.py`
- `src/trip_copilot/engine/combiner.py`（首期直达+常规中转，预留 `ComboStrategy` 扩展点）
- `src/trip_copilot/engine/pareto.py`
- `src/trip_copilot/engine/pitfalls.py`（跨模块避坑 + 单程/往返首尾日期联动 + 量化购票时机）
- `src/trip_copilot/engine/pipeline.py`
- `src/trip_copilot/intent/parser.py`
- `src/trip_copilot/narrative/template_writer.py`
- `src/trip_copilot/narrative/llm_polisher.py`
- `tests/unit/test_hidden_cost.py`
- `tests/unit/test_pareto.py`
- `tests/unit/test_pitfalls.py`
- `tests/unit/test_narrative.py`
- `tests/integration/test_pipeline_offline.py`

### 任务清单
- [ ] 实现 `engine/hidden_cost.py`：接入 `providers/location/transit.py` 填充门到门总耗时（`door_to_door_minutes`）与拆解明细（`transit_breakdown`），并将廉航托运行李费、远郊机场夜间/早班打车接驳费写入 `hidden_cost_breakdown` 并计入 `total_price_cny`。
- [ ] 实现 `engine/combiner.py`：完成首期直达与常规中转的统一整理，定义 `ComboStrategy` 抽象接口为 M4 空铁联运与过夜中转留出扩展点。
- [ ] 实现 `engine/pareto.py`：以含隐性成本 CNY 总价、门到门预估总耗时（`door_to_door_minutes`）与中转/红眼舒适度惩罚计算帕累托最优前沿，对被支配方案生成 `RejectedOption` 与可读的量化淘汰原因。
- [ ] 实现 `engine/pitfalls.py`：
  - [ ] 晚班落地 + 接驳预计到店 `> 23:00`（或晚于 `checkin_deadline`）× 酒店非 24h 前台冲突（`late_arrival_checkin`，`high` 高危预警）；
  - [ ] 单程/往返去程凌晨跨夜落地（`00:00 ~ 05:30`）× `checkin_date` 联动校验（`overnight_checkin`，`high` 高危预警：次日入住提醒加订前一晚，当日入住提醒致电预付留房）；
  - [ ] 往返返程过早（`< 08:00`）或离店日期与返程日期错位联动校验（`early_return_checkout`，`medium`）；
  - [ ] 不可取消特惠房 × 先锁交通后锁房 / 参考价航班风险提醒（`non_refundable_risk`，`medium`）；
  - [ ] 紧绷中转时间与无免费托运行李额提醒；
  - [ ] 基于 `DatePricePoint` 日期矩阵生成量化购票时机建议（价差金额与百分比）。
- [ ] 实现 `narrative/template_writer.py`（`--no-llm` 确定性攻略模板）与 `narrative/llm_polisher.py`（可选只读 LLM 润色 + 数值/标识防篡改校验守卫）。
- [ ] 实现 `intent/parser.py`（可选自然语言解析为 `TripQuery`，`--no-llm` 时直接跳过）。
- [ ] 实现 `engine/pipeline.py` 并接入 `cli.py`：串联地点标准化、全并发数据获取、归一化、决策避坑、攻略生成与单文件 HTML 渲染输出（含 `price_disclaimer` 与各源 `fetched_at`）。

### 验收标准
- 执行完整 CLI 命令（加 `--no-llm`）：在无任何 LLM Key 条件下完整产出单文件 HTML 决策工作台，所有价格、隐性成本明细、门到门耗时、精确采集时间、帕累托标记、淘汰原因、冲突告警与日期柱图完全对齐。
- 关键避坑规则 100% 命中：
  - 构造 `23:45` 或 `01:10+1` 落地航班 + 非 24h 前台酒店时，准确触发 `high` 级 `late_arrival_checkin` 告警并在 HTML 选中该组合时高亮展示；
  - 构造 `01:10+1` 凌晨跨夜落地航班时，准确触发 `high` 级 `overnight_checkin` 跨夜入住提醒；
  - 构造往返返程 `07:00` 早班机或 `checkout_date` 与 `return_date` 错位时，准确触发 `medium` 级 `early_return_checkout` 告警；
  - 构造不可退房 + 降级参考价航班时，准确触发 `medium` 级 `non_refundable_risk` 告警；
  - 构造 ±3 天内存在明显更低票价时，`timing_advice` 给出准确价差金额与百分比。
- LLM 润色守卫验证：若模拟 LLM 返回被篡改的金额或虚构车次，校验守卫拦截并自动回退至 `template_writer.py` 确定性输出。
- 全量离线测试套件（`uv run pytest`）零外网依赖、100% 通过。

### 离线快照测试要求
- `tests/integration/test_pipeline_offline.py` 串联 M1 与 M2 全部 `tests/fixtures/*.json` 快照，在彻底断网/Mock 网络环境下完整跑通 `TripQuery -> Location Resolver -> Pipeline -> TripReportPayload -> HTML 文件`，断言产物中 `window.__TRIP_DATA__` 结构完整、核心指标精确、无任何运行时异常。

---

## M4｜后续演进项（v1 闭环后按需迭代）

> 本阶段均建立在 M0~M3 已锁定的核心契约与 `window.__TRIP_DATA__` 之上，无需推倒重写核心引擎或工作台前端。

### 交付范围与任务清单
- [ ] **空铁联运与过夜中转扩展（借鉴 `huanchong-99/Go-Home`）**
  - 交付文件：`src/trip_copilot/engine/strategies/air_rail_combo.py`、`src/trip_copilot/engine/strategies/overnight_transfer.py`、`tests/fixtures/air_rail_combo_sample.json`、`tests/unit/test_air_rail_combo.py`
  - 任务：基于 `engine/combiner.py` 预留的 `ComboStrategy` 接口，引入枢纽换乘图谱、跨站衔接耗时约束与中转城过夜房费联算。
  - 验收标准：典型直飞高价冷门线路可产出有效空铁联运方案并纳入帕累托前沿比较；冷查询总耗时仍控制在 20 秒以内；离线快照单测覆盖换乘时间不足自动过滤。
- [ ] **地图 CLI / MCP 精准门到门路程接入（可选增强）**
  - 交付文件：`src/trip_copilot/providers/location/maps_mcp_transit.py`、`tests/unit/test_maps_mcp_transit.py`
  - 任务：实现 `TransitEstimator` 协议的地图 MCP 适配器（读取 `TRIP_COPILOT_MAPS_MCP_URL`），按具体酒店商圈坐标实时计算机场/车站至酒店的轨交/打车耗时与费用；未配置或超时时回退 v1 规则估算。
- [ ] **~50 行 FastAPI 本地可重查微 Web（Phase 2）**
  - 交付文件：`src/trip_copilot/web/app.py`、`tests/integration/test_web_api.py`
  - 任务：新增轻量 `trip-copilot serve` 命令，暴露 `GET /`（复用同一 `workbench.html`）与 `POST /api/search`（直调 `engine/pipeline.py` 返回 `TripReportPayload` JSON），支持浏览器内改日期/预算/城市实时重查。
  - 验收标准：后端路由代码保持极简（核心适配约 50 行），基于 `TestClient` + 离线 fixtures 验证接口返回合法 `TripReportPayload`。
- [ ] **MCP Apps（`modelcontextprotocol/ext-apps`）封装（Phase 3）**
  - 交付文件：`src/trip_copilot/mcp_server/server.py`、`tests/integration/test_mcp_app_server.py`
  - 任务：将 `trip-copilot` 封装为标准 MCP Server，注册查询 Tool，并将单文件 HTML 工作台注册为 `ui://trip-copilot/workbench` 资源，按 `ext-apps` 协议注入 `window.__TRIP_DATA__`。
  - 验收标准：前端代码零重写，MCP 客户端调用查询工具即可直接渲染同一套交互式决策工作台；离线协议单测验证 Tool schema 与 `ui://` 资源读取。
