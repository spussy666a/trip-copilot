# trip-copilot v1 架构设计文档

> **国内首版现行架构**　见 [ADR-007](adr/0007-domestic-comparison.md)。下文是开发前的 v1.1 草案。实际以 `src/trip_copilot/models.py` 为准，金额单位为人民币分，时间含偏移，国内航班默认提前 120 分钟。CLI 校验后交给 pipeline 按需读取缓存或白名单来源，再由 engine 生成组合与账单。report 输出可离线打开的 v2 数据和页面。原草案的浮点金额、强制在线来源、仅一组推荐与单笔交通相加均已替代。

> **版本**：v1.1（已补齐门到门路程估算、实时价格时效契约、地点标准化、酒店必显字段与往返首尾日期联动校验）  
> **更新日期**：2026-12-23  
> **关联文档**：[项目首页 README](../README.md) · [业务需求与交互效果规格书](./product-and-ux.md) · [交互原型预览](./demo/workbench-preview.html) · [架构决策记录（ADR-001 ~ ADR-006）](./adr/0001-v1-architecture-decisions.md) · [分阶段研发路线图与交接清单](./roadmap-and-tasks.md)

---

## 1. 项目定位与设计原则

`trip-copilot` 是一款面向个人与同行人的**车票、机票、实时酒店房型定制化比价与购买攻略工具**。用户输入出发地、目的地、出行日期、预算与偏好后，系统先完成地点标准化解析，再并发获取实时运力、房型报价与门到门接驳估算，完成含税总价与隐性成本核算、跨模块与往返首尾日期避坑检测，最终输出一份可离线分享与交互决策的**单文件 HTML 决策工作台**（及可选文字攻略）。

### 核心设计原则

1. **Python 3.11+（`uv`）Core-First（引擎与界面解耦）**
   - 核心业务逻辑（地点标准化、数据适配、标准化契约、门到门与隐性成本核算、帕累托筛选、避坑规则）全部沉淀在独立的 Python 领域核心包 `trip_copilot` 中。
   - CLI、单文件 HTML、后续本地 FastAPI 微 Web 与 MCP Apps 均只是对同一核心引擎与同一份 `TripReportPayload` JSON 契约的薄壳呈现。
2. **确定性代码算账与避坑，AI 只做可选意图解析与攻略总结**
   - 所有票价加总、汇率与税费归一化、门到门耗时与隐性成本估算、帕累托前沿筛选、淘汰量化解释、交通×酒店冲突与单程/往返首尾日期交叉校验均由确定性 Python 代码执行，100% 可单测、可复现、不产生数值幻觉。
   - LLM 仅在两处作为可选增强：L1 将自然语言解析为结构化 `TripQuery`；L5 只读结构化结果生成人类可读攻略，绝不改写任何数字、车次、航班号或购买链接。内置 `--no-llm` 离线可跑模式。
3. **全链路纯 CLI / MCP / 直连库接入，严禁浏览器自动化或网页爬取**
   - 所有实时数据源一律通过标准 MCP 协议（stdio / HTTP）、Python 直连库或官方/社区 CLI 获取。
   - 严禁引入 Playwright、DrissionPage、Selenium、反爬破解或携程/航司网页 DOM 抓取逻辑，彻底规避验证码、风控封号与脆弱维护成本。

---

## 2. 分层架构与端到端数据流

### 2.1 系统分层架构图

```mermaid
flowchart TD
    User["用户（CLI 参数 / 自然语言）"] --> L1

    subgraph L1["L1 入口与意图层"]
        CLI["Typer + Rich 结构化 CLI<br/>（默认直跑，支持 --no-llm）"]
        NL["可选 LLM 意图解析器<br/>（自然语言 -> TripQuery）"]
        CLI --> Query["TripQuery 标准化查询<br/>（含单程/往返与入离日期推导）"]
        NL --> Query
    end

    Query --> Loc["地点标准化层<br/>providers/location/resolver.py<br/>（城市 -> 12306车站 / 多机场IATA / 商圈坐标）"]
    Loc --> Cache["SQLite 本地缓存<br/>（5~10 分钟 TTL，记录精确 fetched_at）"]
    Cache --> L2

    subgraph L2["L2 可插拔实时数据接入层（asyncio.gather 并发 + 单源降级）"]
        Bridge["providers/mcp_bridge.py<br/>（官方 mcp Python SDK: stdio / HTTP）"]

        subgraph Rail["国内火车票"]
            P12306["Joooook/12306-mcp<br/>或 12306-skill / mcp-server-12306"]
        end

        subgraph Flight["机票两阶段检索（同城多机场并发）"]
            PFli["Stage 1: punitarani/fli<br/>（直达/单次中转 + ±3~5天低价矩阵 + tfs 深链）"]
            PSwoop["Stage 2 懒加载: saraswatayu/swoop<br/>（仅 Top 3~5 调用 GetBookingResults）"]
            PFli -->|初筛 Top 3~5| PSwoop
        end

        subgraph Hotel["实时酒店房型（纯 CLI/MCP 双通道）"]
            HRouter["providers/hotel/router.py<br/>（按 Key 与目的地自动路由）"]
            HRolling["主通道: RollingGo-AI/rollinggo-hotel-mcp-cn<br/>（官方免费 MCP，200万+ 实时房型）"]
            HStays["免 Key 通道: him229/stays<br/>（Python / CLI / FastMCP，Google Hotels RPC）"]
            HRouter --> HRolling
            HRouter --> HStays
        end

        subgraph Transit["门到门接驳估算（预留地图 CLI/MCP 扩展口）"]
            PTransit["providers/location/transit.py<br/>（安检候车冗余 + 远郊夜间打车规则 / 地图 MCP 接口）"]
        end

        Bridge -.-> P12306
        Bridge -.-> HRolling
        Bridge -.-> HStays
        Bridge -.-> PTransit
    end

    P12306 --> L3
    PFli --> L3
    PSwoop --> L3
    HRouter --> L3
    PTransit --> L3

    subgraph L3["L3 标准化领域契约层（Pydantic v2）"]
        Norm["货币、口径与时效归一化<br/>（强制 CNY + 全程含税 + fetched_at + price_confidence）"]
        Models["TransportOption / RoomRate / DatePricePoint / ProviderStatus"]
        Norm --> Models
    end

    Models --> L4

    subgraph L4["L4 确定性决策与避坑引擎"]
        Hidden["hidden_cost.py<br/>隐性成本与门到门耗时显性化（行李/安检冗余/夜间打车）"]
        Combiner["combiner.py<br/>首期直达+常规中转（预留空铁联运/过夜中转扩展点）"]
        Pareto["pareto.py<br/>帕累托前沿筛选 + RejectedOption 量化淘汰原因"]
        Pitfalls["pitfalls.py<br/>跨交通×酒店冲突校验 + 单程/往返首尾日期联动 + 购票时机建议"]
        Hidden --> Combiner --> Pareto --> Pitfalls
    end

    Pitfalls --> Payload["TripReportPayload（权威结构化 JSON）"]

    subgraph L5["L5 AI 攻略润色层（可选）"]
        LLM["LLM 只读润色器<br/>（严禁改写任何数字与链接）"]
        Tmpl["--no-llm 确定性规则模板兜底"]
    end

    Payload --> LLM
    Payload --> Tmpl

    subgraph L6["L6 单文件可交互 HTML 决策工作台 & 演进路径"]
        Contract["window.__TRIP_DATA__ 数据契约"]
        HTML["Phase 1: 自包含单文件 HTML<br/>（滑块重排 / 散点图 / 双栏搭积木 / 避坑联动）"]
        FastAPI["Phase 2: ~50 行 FastAPI 本地微 Web"]
        MCPApp["Phase 3: MCP Apps ui://（ext-apps）"]
        Contract --> HTML
        Contract -.-> FastAPI
        Contract -.-> MCPApp
    end

    Payload --> Contract
    LLM --> Contract
    Tmpl --> Contract
```

### 2.2 分层职责详解

#### L1：入口与意图层
- **主入口**：基于 `Typer + Rich` 提供清晰的结构化 CLI 参数（如 `--from`、`--to`、`--depart`、`--return`、`--checkin`、`--checkout`、`--nights`、`--budget`、`--adults`、`--prefer`、`--no-llm`、`--open`）。结构化参数直跑是默认主路径，保证确定性、可脚本化、零外部 LLM 依赖。
- **单程与往返首尾日期自动推导与校验**：
  - `TripQuery` 显式区分 `trip_type: Literal["oneway", "roundtrip"]`，支持显式传入 `checkin_date` / `checkout_date`，缺省时自动按 `depart_date` 与 `nights` / `return_date` 推导，并在 Pydantic 校验器层提前拦截明显倒挂（如 `return_date < depart_date`、`checkout_date <= checkin_date`）。
- **可选自然语言入口**：用户传入自然语言需求字符串时（例如「下周五晚上海去成都，周日晚回，预算 3200，住春熙路附近」），若未启用 `--no-llm` 且配置了 LLM API Key，则通过严格 JSON Schema 输出将其解析为 `TripQuery`，并在执行查询前在终端回显解析结果供核对。
- **离线兜底**：指定 `--no-llm` 或未配置模型密钥时，系统自动关闭自然语言解析与 LLM 润色，全程无报错、确定性完成检索、算账、避坑与 HTML 渲染。

#### L2：地点标准化与可插拔实时数据接入层
- **地点标准化层（`providers/location/resolver.py`）**：
  - 在发起上游查询前，统一将用户输入的自然语言城市/区域名（如「上海」「成都」「春熙路」）解析为标准 `ResolvedLocation` 结构：
    - **12306 车站列表**：映射到城市下属主要高铁/铁路车站及电报码（如上海 → 上海虹桥/上海站/上海南，成都 → 成都东/成都南/成都西）；
    - **机场 IATA 三字码列表**：天然支持**同城多机场并发查询**（如上海 → `["SHA", "PVG"]`、北京 → `["PEK", "PKX"]`、成都 → `["CTU", "TFU"]`），并附带机场近郊/远郊属性标签供接驳估算使用；
    - **酒店城市与商圈坐标**：标准化为 RollingGo 城市 ID、英文标准城市名（供 `stays` 查询）与目标商圈经纬度坐标。
- **门到门路程与接驳估算模块（`providers/location/transit.py`）**：
  - **v1 确定性规则估算**：基于车站/机场属性（枢纽中心 vs 远郊机场）、出发/到达时段（正常轨交运营时段 vs 深夜 `≥ 23:00` / 早班 `≤ 06:30`）与国内/国际属性，确定性输出：
    - 出发前安检/值机/候车冗余耗时（高铁默认 35~45 分钟，国内航班 80~100 分钟，国际航班 150~180 分钟）；
    - 落地取行李/出站与市内接驳预估耗时（如虹桥/双流较近，浦东/天府/大兴赋予更高接驳时长）；
    - 夜间/早班无轨交时段的预估打车费用。
  - **预留地图 CLI / MCP 扩展口**：`providers/location/transit.py` 定义抽象 `TransitEstimator` 协议接口，后续可通过 `TRIP_COPILOT_MAPS_MCP_URL` 无缝接入高德 / Google Maps CLI 或 MCP Server，获取精确到具体酒店坐标的实时公交/驾车时长与打车估价，而不改变上层契约。
- **并发与缓存策略**：
  - 使用 `asyncio.gather(..., return_exceptions=True)` 并发拉取火车票、机票 Stage 1（含同城多机场）、日期低价矩阵、酒店房型与接驳估算；任意单一数据源超时、限流或未配置凭证时，仅该源降级并在 `provider_status` 中记录精确状态（`ok` / `cached` / `degraded` / `disabled`、`fetched_at`、`latency_ms`、`error_message`），绝不阻断其余数据源输出。
  - 引入本地 SQLite 缓存（默认 **5~10 分钟 TTL**，按查询维度分 Key 存储，支持 `--no-cache` 强制刷新），命中缓存时保留原始采集 `fetched_at` 并在状态标牌中标明缓存命中，避免误导价格新鲜度。
- **统一桥接（`providers/mcp_bridge.py`）**：
  - 基于官方 `mcp` Python Client SDK 封装统一客户端，支持 **stdio**（本地子进程 MCP Server）与 **Streamable HTTP / SSE** 两种传输协议，内置超时控制、重试退避与结构化错误归一化；对提供原生 Python API 的库同时支持直调适配。
- **国内火车票通道**：
  - 优先对接 `Joooook/12306-mcp`（MCP），可选兼容 `Joooook/12306-skill` 或 `drfccv/mcp-server-12306`（Python）。
  - 采集字段：车次、出发/到达站、发到时刻、历时、各席别（二等座/一等座/商务座/卧铺）实时余票与票价、经停信息、12306 常规同站/同城换乘方案及采集时间戳 `fetched_at`。
  - 购票出口：生成 12306 官方查票入口链接，并附带车次/日期/席别**一键复制载荷**（便于用户快速粘贴至 12306 App 核对下单）。
- **机票两阶段通道（搜索 + 购票链接懒加载）**：
  - **Stage 1（广度搜索与购票时机）**：对接 `punitarani/fli`（支持 Python 库 / CLI / `fli-mcp`），按 `Location Resolver` 输出的同城机场三字码并发拉取目标日期的直达与常规单次中转航班、出发日期前后 **±3~5 天最低价日期矩阵**，以及 Google Flights `tfs` 深链。
  - **Stage 2（真实购票链接懒加载）**：对接 `saraswatayu/swoop`，**仅对 Stage 1 经初筛进入 Top 3~5 的候选航班**调用 `GetBookingResults`，补齐航司官网与各 OTA 卖家名、实时含税报价、核价时间 `fetched_at` 及直达 `booking_url`。
  - **自动降级**：若 `swoop` 调用超时、被限流或无返回，自动保留该航班并将购买入口平滑降级为 Stage 1 的 Google Flights `tfs` 深链，同时在 `price_confidence` 标注为估算/参考级。
- **实时酒店房型通道（纯 CLI / MCP 双通道，严禁网页爬取）**：
  - **主通道**：`RollingGo-AI/rollinggo-hotel-mcp-cn`（官方免费 MCP，需免费申请 API Key，覆盖国内外 200 万+ 酒店实时房型、早餐政策、床型/窗型/入住人数、免费取消截止时间、24h 前台信息与实时总价）。
  - **免 Key 零配置通道**：`him229/stays`（Python 库 / `stays` CLI / FastMCP，直接通过 RPC 查询 Google Hotels 实时房型与多 OTA 报价，开箱即用）。
  - **智能路由（`providers/hotel/router.py`）**：
    1. 已配置 RollingGo Key 且服务健康：优先走 RollingGo 主通道（国内酒店覆盖、中文房型描述与取消政策字段更完整），必要时可补充 `stays` 多 OTA 比价；
    2. 未配置 RollingGo Key、Key 配额受限或主通道超时：自动无缝切换至 `him229/stays` 免 Key 通道；
    3. 海外目的地：支持根据目的地与配置择优或合并双通道报价并去重。

#### L3：标准化领域契约层（Pydantic v2）
所有外部数据源在离开 L2 后必须第一时间转换为统一的 Pydantic v2 模型。

- **强制货币、口径与时效归一化**：
  - 所有金额字段统一归一化为 **人民币 CNY（`float` / 保留两位小数）** 与 **全程含税总价**（含机建燃油、酒店税费与服务费、显性化的必选行李/接驳费）。
  - **实时价格时效性契约**：每条 `TransportOption`、`RoomRate`、`BookingLink` 以及顶层 `TripReportPayload` 均强制携带 `fetched_at: datetime`（UTC 或带时区 ISO-8601），`TripReportPayload` 同步携带 `price_disclaimer`（变价免责声明）与结构化 `provider_status: dict[str, ProviderStatus]`。
  - 若原始数据源返回外币或未含税标价，需记录原始币种/原价与换算汇率，并通过 `price_confidence` 明确可信度等级：
    - `verified_live`：实时含税总价且来自真实购票页/官方实时接口（如 12306、RollingGo 实时房型、swoop `GetBookingResults`）。
    - `estimated_tax_included`：实时接口报价经确定性税费/汇率或隐性成本估算补齐。
    - `reference_only`：降级后的参考价（如仅 `fli` 列表价无 `swoop` 实盘校验）。

##### 核心 Pydantic v2 模型字段契约

| 模型名 | 用途 | 核心字段定义 |
| :--- | :--- | :--- |
| **`TripQuery`** | 标准化出行请求 | `origin: str`、`destination: str`、`trip_type: Literal["oneway", "roundtrip"] = "oneway"`、`depart_date: date`、`return_date: date \| None`、`checkin_date: date \| None`、`checkout_date: date \| None`、`nights: int`、`adults: int = 1`、`children: int = 0`、`budget_cny: float \| None`、`modes: list[Literal["rail", "flight"]]`、`hotel_area: str \| None`、`hotel_min_rating: float \| None`、`max_transfers: int = 1`、`luggage_checked_kg: int = 0`、`preference: Literal["balanced", "cheapest", "fastest", "comfort"] = "balanced"`、`no_llm: bool = False`（内置 validator 校验往返/入离日期逻辑一致性） |
| **`ProviderStatus`** | 单一通道精确采集状态 | `provider: str`、`status: Literal["ok", "cached", "degraded", "disabled"]`、`fetched_at: datetime \| None`、`latency_ms: int \| None`、`item_count: int = 0`、`error_message: str \| None = None` |
| **`BookingLink`** | 外部直达购票/预订入口 | `seller_name: str`（如 `12306`、`国航官网`、`RollingGo`、`Google Flights`）、`seller_type: Literal["official", "ota", "aggregator"]`、`url: str`、`price_cny: float \| None`、`is_verified_live: bool`、`copy_payload: str \| None`（如 12306 车次/日期/席别一键复制串）、`fetched_at: datetime` |
| **`Segment`** | 单段行程（车次或航段） | `mode: Literal["rail", "flight"]`、`carrier: str`（航司/铁路局）、`code: str`（航班号/车次号，如 `MU5415`/`G1974`）、`origin_name: str`、`origin_code: str`、`destination_name: str`、`destination_code: str`、`depart_at: datetime`、`arrive_at: datetime`、`duration_minutes: int`、`cabin_or_seat: str`（经济舱/二等座等）、`remaining_tickets: str \| None`、`baggage_included_kg: int \| None`、`is_lcc: bool = False`、`stops: list[str] = []` |
| **`TransportOption`** | 完整单程/往返交通候选方案 | `id: str`、`direction: Literal["outbound", "inbound", "roundtrip"]`、`mode: Literal["rail", "flight"]`、`segments: list[Segment]`、`transfer_count: int`、`transfer_minutes: int \| None`、`total_duration_minutes: int`（票面在途总耗时）、`door_to_door_minutes: int`（门到门预估总耗时）、`transit_breakdown: dict[str, int]`（如 `{"depart_buffer_min": 80, "in_transit_min": 195, "arrival_transfer_min": 35}`）、`base_price_cny: float`、`taxes_and_fees_cny: float`、`hidden_costs_cny: float`、`hidden_cost_breakdown: dict[str, float]`（如 `{"checked_baggage": 160.0, "night_taxi": 180.0}`）、`total_price_cny: float`（CNY 全程含税+隐性成本总价）、`price_confidence: Literal["verified_live", "estimated_tax_included", "reference_only"]`、`booking_links: list[BookingLink]`、`source_provider: str`、`fetched_at: datetime`、`is_pareto_optimal: bool = False`、`tags: list[str] = []` |
| **`RoomRate`** | 酒店具体房型与实时报价（含防失真必显字段） | `id: str`、`hotel_id: str`、`hotel_name: str`、`area: str`、`address: str \| None`、`rating: float \| None`、`review_count: int \| None`、`room_name: str`、`bed_type: str \| None`（必显，如 `1.8m 大床` / `2×1.2m 双床`）、`window_type: str \| None`（必显，如 `有窗` / `内窗` / `无窗`）、`max_guests: int \| None`（必显，可入住人数上限）、`breakfast_included: bool`（必显）、`is_refundable: bool`、`free_cancel_before: datetime \| None`（必显，精确截止时间）、`has_24h_front_desk: bool \| None`（必显）、`checkin_deadline: str \| None`、`nights: int`、`nightly_price_cny: float`、`taxes_and_fees_cny: float`、`total_price_cny: float`（必显，全程多晚含税总价 CNY）、`price_confidence: Literal["verified_live", "estimated_tax_included", "reference_only"]`、`booking_links: list[BookingLink]`、`source_provider: str`、`fetched_at: datetime`（必显）、`tags: list[str] = []` |
| **`ConflictWarning`** | 跨模块确定性避坑/冲突告警 | `id: str`、`severity: Literal["high", "medium", "low"]`、`category: Literal["late_arrival_checkin", "overnight_checkin", "early_return_checkout", "non_refundable_risk", "tight_transfer", "hidden_cost", "timing_advice", "data_degraded"]`、`title: str`、`detail: str`、`suggestion: str`、`related_transport_ids: list[str] = []`、`related_room_ids: list[str] = []`、`quantified_impact_cny: float \| None = None` |
| **`RejectedOption`** | 被淘汰的候选方案及量化原因 | `id: str`、`kind: Literal["transport", "hotel"]`、`summary: str`（如 `吉祥 HO1293 01:55+1 落地`）、`total_price_cny: float`、`total_duration_minutes: int \| None`、`dominated_by_id: str \| None`、`reasons: list[str]`（量化淘汰说明，如 `["加计行李费+天府凌晨打车后实付 ¥1,190，反而比虹桥直飞贵 ¥10 且晚到 3.5h"]`） |
| **`DatePricePoint`** | 前后 ±3~5 天最低价矩阵点 | `date: date`、`mode: Literal["flight", "rail"]`、`min_price_cny: float`、`is_selected_date: bool`、`delta_vs_selected_cny: float`、`delta_percent: float`、`deep_link: str \| None` |
| **`TripReportPayload`** | L4 输出给 L5/L6 的权威总载荷 | `schema_version: str = "1.0"`、`generated_at: datetime`、`fetched_at: datetime`（本批实时数据基准采集时间）、`price_disclaimer: str`（实时变价与外部锁价免责提示）、`query: TripQuery`、`provider_status: dict[str, ProviderStatus]`、`transport_options: list[TransportOption]`、`room_rates: list[RoomRate]`、`rejected_options: list[RejectedOption]`、`date_price_matrix: list[DatePricePoint]`、`conflicts: list[ConflictWarning]`、`timing_advice: str`（基于日期矩阵的量化购票时机建议）、`recommended_pair: dict[str, str] \| None`（默认推荐的 `transport_id` + `room_id`）、`narrative_markdown: str \| None`（L5 润色或规则模板生成的购买攻略） |

#### L4：确定性决策与避坑引擎
- **隐性成本与门到门耗时显性化（`engine/hidden_cost.py`）**：
  - 调用 `providers/location/transit.py` 为每个交通方案填充 `door_to_door_minutes` 与 `transit_breakdown`（出发安检候车冗余 + 票面在途 + 到达取行李与市内接驳）。
  - 廉航（LCC）若用户指定托运行李（`luggage_checked_kg > 0`）且票价不含行李额，按内置规则表自动叠加预估托运费，避免「裸票低价陷阱」。
  - 远郊机场（如大兴/浦东/天府等）若航班落地晚于末班轨道交通时间（默认 `>= 23:00` 或跨夜凌晨）或出发早于首班车（`<= 06:30`），自动叠加夜间打车接驳预估费并计入 `hidden_cost_breakdown`。
- **交通组合与扩展点（`engine/combiner.py`）**：
  - **v1 首期范围**：专注**直达**与**常规单次中转**（12306 常规换乘、`fli` 常规单次中转），严格控制查询耗时与方案复杂度。
  - **预留扩展点**：`combiner.py` 通过标准 `ComboStrategy` 协议接口预留组合扩展能力，后续在 M4 引入借鉴 `huanchong-99/Go-Home` 思路的**空铁联运**与**过夜中转**拼装策略时，无需改动上游数据源与下游筛选/前端契约。
- **帕累托前沿筛选与量化淘汰（`engine/pareto.py`）**：
  - 以「含隐性成本的 CNY 全程含税总价」、「门到门预估总耗时（`door_to_door_minutes`）」、「中转/红眼舒适度惩罚」为核心目标维度计算帕累托前沿，标记 `is_pareto_optimal = True`。
  - 对明显劣势方案不直接静默丢弃，而是产出 `RejectedOption`，附带与支配方案对比的量化淘汰理由（例如「比 MU5415 贵 ¥160 且门到门多 3h40m」），显著提升推荐结果的可解释性与可信度。
- **跨交通×酒店与往返首尾日期确定性避坑规则（`engine/pitfalls.py`）**：
  - **晚班落地 × 前台接待冲突（`late_arrival_checkin`，高危 `high`）**：当候选交通到达时间加上接驳耗时后预计到店时间超过 `23:00`（或晚于 `checkin_deadline`）且候选酒店 `has_24h_front_desk is False` 时，生成精确到 `(transport_id, room_id)` 的高危避坑告警，提示提前致电酒店留房或更换 24 小时前台房型。
  - **单程/往返去程凌晨跨夜落地 × 入住日期联动校验（`overnight_checkin`，高危 `high`）**：当去程为跨午夜凌晨落地（如 `00:00 ~ 05:30` 到达）时，自动交叉比对 `TripQuery.checkin_date`：
    - 若 `checkin_date` 落在落地次日，告警提示凌晨到达无法按常规 14:00 办理入住，需提前加订前一晚或安排钟点房；
    - 若 `checkin_date` 落在出发当日，提醒下单后务必致电酒店预付担保留房，防止被系统按 No-Show 自动取消。
  - **往返返程时间 × 退房日期联动校验（`early_return_checkout`，中危 `medium`）**：当 `trip_type == "roundtrip"` 时，交叉校验返程发车/起飞时间与 `checkout_date`：
    - 若返程出发早于 `08:00`（按提前候机+接驳倒推需 `04:30~05:30` 离店），提醒提前确认退房手续、早餐打包或改住机场周边酒店；
    - 若 `checkout_date` 与 `return_date` 存在错位（如早退留空档或多订浪费），给出明确修正或行李寄存建议。
  - **不可取消特惠房 × 未锁死航班风险（`non_refundable_risk`，中危 `medium`）**：当房型 `is_refundable is False` 时，提醒用户遵循「先锁交通票、再锁不可退特惠房」的下单顺序（若搭配降级参考价航班则加重提醒）。
  - **量化购票时机建议（`timing_advice`）**：基于 `DatePricePoint`（前后 ±3~5 天最低价矩阵）计算当前所选日期相对窗口最低价的溢价绝对值与百分比（如「当前出发日 ¥1,020，比提前 1 天贵 ¥200（+20%），若行程可微调建议前移一天」）。
  - **中转/行李/降级提醒**：紧绷中转时间（高铁 < 30min、航班国内 < 75min / 国际 < 120min）、廉航无免费托运行李额、单源降级状态均以确定性规则生成告警。

#### L5：AI 攻略润色层（可选）
- **严格只读约束**：仅将 `TripReportPayload` 中已算好的结构化数据作为只读上下文输入 LLM，System Prompt 明确禁止修改、重新估算或编造任何金额、时刻、车次、航班号、退改时间及 URL。
- **输出内容**：按固定模板输出「核心推荐结论 / 下单顺序建议 / 购票时机解读 / 关键避坑清单」。
- **`--no-llm` 规则模板兜底**：内置确定性 Jinja2 / Python 字符串模板生成器，基于相同字段直接渲染结构化 Markdown 攻略，确保无网、无 Key 或对输出一致性要求极高时无缝运行。

#### L6：单文件可交互 HTML 决策工作台与三阶段演进路径
- **统一数据契约 `window.__TRIP_DATA__`**：前端页面所有数据均从全局只读对象 `window.__TRIP_DATA__`（即 `TripReportPayload` JSON 序列化结果）读取，前端不耦合具体后端协议。交互效果参考静态原型 [docs/demo/workbench-preview.html](./demo/workbench-preview.html) 与 [业务需求与交互效果规格书](./product-and-ux.md)。
- **Phase 1（v1 主形态）：自包含单文件 HTML 工作台**
  - Python 引擎直接将 `TripReportPayload` 注入内联 HTML/CSS/JS 模板，输出至 `outputs/trip-<origin>-<dest>-<date>.html`，并可通过 `--open` 自动在本地默认浏览器打开。
  - 核心交互涵盖：顶部总账与实时采集时间戳/数据源状态条、偏好滑块实时重排与硬过滤开关、门到门帕累托散点图、交通 × 实时酒店房型（7 大必显字段）双栏搭积木算总价、动态跨模块避坑提醒、前后 ±3~5 天低价柱状图、被淘汰方案折叠面板、购票直达按钮与核对清单一键复制。
- **Phase 2（M4 演进）：~50 行 FastAPI 本地可重查微 Web**
  - 在不改动前端核心逻辑的前提下，增加约 50 行 FastAPI 代码暴露 `POST /api/search`，前端检测到存在 `/api/search` 时启用顶部日期/城市重查表单，动态刷新 `window.__TRIP_DATA__`。
- **Phase 3（M4 演进）：MCP Apps（`modelcontextprotocol/ext-apps`）封装**
  - 将 `trip-copilot` 暴露为标准 MCP Server，核心查询作为 Tool，同一份单文件工作台前端打包为 `ui://trip-copilot/workbench` 资源，遵循 `ext-apps` 规范在支持的 AI 客户端内直接渲染交互工作台，**前端零重写**。

---

## 3. 目标目录结构草案

> 以下为 v1 落地时的规划目录结构。设计上**严禁包含 `ctrip_rpa.py` 或任何基于 Playwright / DrissionPage / Selenium 的网页爬取模块**。

```text
trip-copilot/
├── README.md
├── LICENSE                              # MIT License
├── .gitignore                           # 强屏蔽 .env / outputs/ / 本地缓存 / 虚拟环境
├── .env.example                         # 环境变量与中文注释模板（绝不含真实密钥）
├── pyproject.toml                       # uv / Python 3.11+ 项目配置与依赖声明（M0 创建）
├── docs/
│   ├── product-and-ux.md                # 业务需求与交互效果规格书
│   ├── architecture.md                  # 本文件：v1 完整架构设计文档
│   ├── roadmap-and-tasks.md             # 分阶段研发路线图与交接任务清单
│   ├── demo/
│   │   └── workbench-preview.html       # 离线可双击打开的目标效果交互原型
│   └── adr/
│       └── 0001-v1-architecture-decisions.md  # ADR-001 ~ ADR-006
├── src/
│   └── trip_copilot/
│       ├── __init__.py
│       ├── cli.py                       # L1: Typer + Rich 结构化 CLI 入口
│       ├── config.py                    # 配置加载（环境变量、TTL、隐性成本参数、MCP 配置）
│       ├── intent/
│       │   └── parser.py                # L1: 可选 LLM 自然语言意图解析（--no-llm 时跳过）
│       ├── models/
│       │   ├── query.py                 # L3: TripQuery（含单程/往返与入离日期校验）
│       │   ├── transport.py             # L3: BookingLink, Segment, TransportOption, DatePricePoint
│       │   ├── hotel.py                 # L3: RoomRate（含床型/窗型/入住人数/采集时间必显字段）
│       │   └── report.py                # L3: ProviderStatus, ConflictWarning, RejectedOption, TripReportPayload
│       ├── cache/
│       │   └── sqlite_cache.py          # L2: 本地 SQLite 5~10 分钟 TTL 缓存（保留原始 fetched_at）
│       ├── providers/
│       │   ├── base.py                  # L2: Provider 抽象协议与 ProviderStatus 封装
│       │   ├── mcp_bridge.py            # L2: 官方 mcp Python Client SDK 统一桥接（stdio / HTTP）
│       │   ├── location/
│       │   │   ├── resolver.py          # L2: 地点标准化层（城市 -> 12306车站/多机场IATA/商圈坐标）
│       │   │   └── transit.py           # L2: 门到门接驳路程估算（规则引擎 + 预留地图 CLI/MCP 扩展口）
│       │   ├── rail/
│       │   │   └── china_12306.py       # L2: 12306-mcp / 12306-skill 适配
│       │   ├── flight/
│       │   │   ├── fli_provider.py      # L2: Stage 1 fli 同城多机场检索 + ±3~5天低价矩阵 + tfs 深链
│       │   │   └── swoop_provider.py    # L2: Stage 2 swoop Top 3~5 真实购票链接懒加载
│       │   └── hotel/
│       │       ├── router.py            # L2: RollingGo + stays 双通道自动路由
│       │       ├── rollinggo_mcp.py     # L2: RollingGo 官方免费 MCP 适配
│       │       └── stays_provider.py    # L2: him229/stays 免 Key 零配置通道适配
│       ├── engine/
│       │   ├── normalizer.py            # L3: 汇率换算、CNY 含税总价归一化、fetched_at 与 price_confidence 标注
│       │   ├── hidden_cost.py           # L4: 门到门耗时拆分、廉航行李费、远郊机场夜间打车显性化
│       │   ├── combiner.py              # L4: 首期直达+常规中转；预留空铁联运/过夜中转扩展接口
│       │   ├── pareto.py                # L4: 门到门+含税总价帕累托前沿筛选 + RejectedOption 量化淘汰
│       │   ├── pitfalls.py              # L4: 跨交通×酒店冲突校验 + 单程/往返首尾日期联动 + 购票时机建议
│       │   └── pipeline.py              # 端到端异步编排（地点解析 -> 并发抓取 -> 归一化 -> 决策 -> 产物）
│       ├── narrative/
│       │   ├── template_writer.py       # L5: --no-llm 确定性规则模板攻略生成
│       │   └── llm_polisher.py          # L5: 可选 LLM 只读润色（禁止改写任何数字）
│       └── renderers/
│           ├── html_workbench.py        # L6: 注入 window.__TRIP_DATA__ 生成单文件 HTML
│           └── templates/
│               └── workbench.html       # L6: 自包含单文件可交互决策工作台模板
├── tests/
│   ├── fixtures/                        # 离线录制快照（12306 / fli / swoop / rollinggo / stays）
│   ├── unit/                            # 契约、地点解析、门到门估算、隐性成本、帕累托、避坑、路由单测
│   └── integration/                     # 基于 fixtures 的端到端离线流水线与 HTML 产物测试
└── outputs/                             # 运行产物目录（已在 .gitignore 强屏蔽，存放生成的单文件 HTML）
```

---

## 4. 非功能约束、风险控制与合规红线

### 4.1 性能与时延预算
- **端到端冷查询目标**：**8 ~ 15 秒**。
  - 地点标准化（`resolver.py`）基于本地内置城市/车站/机场字典，耗时 **< 5 ms**。
  - Stage 1（`12306` + `fli` 同城多机场列表与日期矩阵 + 酒店通道）通过 `asyncio.gather` 全并发执行，单源设置独立超时（默认 8~10 秒）。
  - Stage 2（`swoop` `GetBookingResults`）严格限定只对初筛 **Top 3~5** 候选航班并发懒加载（超时 6 秒），避免对全量结果逐条请求拖慢体验或触发限流。
- **热查询目标**：命中本地 SQLite（5~10 分钟 TTL）缓存时 **< 500 ms** 出报告，便于用户微调预算、行李或偏好后瞬时重新算账。

### 4.2 降级与容错策略
- **单源隔离**：任何单一 Provider 超时、抛错、限流或未配置凭证，仅记录于结构化 `provider_status`（含 `status="degraded"` 与错误摘要）并生成 `data_degraded` 提示，其余健康数据源正常渲染。
- **双通道热备**：酒店侧 `RollingGo` 不可用或无 Key 时自动回退 `stays`；机票侧 `swoop` 失败时自动回退 `fli` 的 Google Flights `tfs` 深链；地图接驳 MCP 未配置时自动使用内置确定性规则估算；LLM 不可用或指定 `--no-llm` 时自动回退规则模板。
- **可测性保障**：所有 Provider 适配层支持注入离线 JSON 快照（`tests/fixtures/`），确保核心算账与避坑逻辑在无外网环境下可完整回归。

### 4.3 金额与信息口径一致性
- 全系统强制采用 **「人民币 CNY + 全程含税总价」** 口径展示与排序，彻底避免「裸票价 vs 含税价」「单晚价 vs 总房费」「美元 vs 人民币」混比造成的决策误导。
- 每条价格必须附带 `price_confidence` 与精确 `fetched_at` 时间戳，隐性成本与门到门耗时拆解必须明细可查（`hidden_cost_breakdown` / `transit_breakdown`），酒店房型必须同屏展示床型/窗型/可住人数/含早/免费取消截止点/24h 前台，杜绝黑盒加价与同房不同价失真。

### 4.4 合规与安全红线
1. **严禁浏览器自动化与反爬绕过**：不接入 Playwright / DrissionPage / Selenium，不破解验证码或抓取受保护网页。
2. **仅做信息聚合与外部跳转**：本工具仅提供实时比价聚合、避坑分析与航司/12306/酒店 OTA 外部官方链接直达。
3. **不触碰资金与账号敏感边界**：严禁实现资金代收、自动下单出票、抢票脚本，严禁要求或本地保存用户的 12306 / 航司 / OTA 登录账号、密码、短信验证码或登录态 Cookie。
4. **凭证与隐私最小化管理**：仅通过环境变量（`.env` 已被 `.gitignore` 强屏蔽）读取可选的 RollingGo 免费 API Key 与可选 LLM API Key；`outputs/` 目录已被 `.gitignore` 强屏蔽，防止包含个人行程日期的 HTML 报告误提交至公开仓库。
