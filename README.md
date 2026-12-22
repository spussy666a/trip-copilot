# trip-copilot

车票、机票、酒店的定制化攻略与购买攻略项目。

## 做什么

- **定制化行程方案**：根据出发地、目的地、时间、预算和偏好，给出车票 / 机票 / 酒店的组合建议。
- **购买攻略**：整理购票时机、中转 / 联程方案、比价思路、退改签注意事项和常见避坑点。

## v1 核心方案摘要

- **一句话技术路线**：基于 **Python 3.11+（`uv`）Core-First**，全链路采用**纯 CLI / MCP / 直连库**并发获取实时数据（12306 + `fli` + `swoop` 两阶段懒加载 + `RollingGo` / `stays` 酒店双通道，**严禁浏览器自动化或网页爬取**），由**确定性代码完成 CNY 含税总价核算、帕累托筛选与跨交通×酒店避坑**（AI 仅做可选意图解析与只读攻略润色，支持 `--no-llm` 离线运行），最终通过 `window.__TRIP_DATA__` 契约输出**自包含单文件可交互 HTML 决策工作台**。
- **演进路径**：Phase 1 单文件离线可分享 HTML 工作台 → Phase 2 ~50 行 FastAPI 本地可重查微 Web → Phase 3 MCP Apps（`ext-apps` `ui://`）封装（前端零重写）。

## 架构文档索引

- [v1 架构设计文档](docs/architecture.md)：分层架构、纯 CLI/MCP 数据流、Pydantic v2 领域契约、确定性决策避坑引擎、目录结构草案与合规红线。
- [架构决策记录（ADR-001 ~ ADR-005）](docs/adr/0001-v1-architecture-decisions.md)：首期范围、零爬虫策略、单文件 HTML 工作台、直达/常规中转边界与 `--no-llm` 入口决策。
- [分阶段研发路线图与交接清单](docs/roadmap-and-tasks.md)：M0 ~ M4 里程碑交付物、任务清单、量化验收标准与离线快照测试要求。

## 当前状态

v1 架构设计、ADR 架构决策（ADR-001 ~ ADR-005）与 M0~M4 研发交接清单已拍板定稿，即将进入 **M0 工程骨架与工作台原型**开发阶段。

## TODO

- [x] 明确项目形态（Python Core-First + 单文件可交互 HTML 决策工作台，详见 [ADR-003](docs/adr/0001-v1-architecture-decisions.md#adr-003采用-python-core-first--单文件可交互-html-决策工作台)）
- [x] 确定车票、机票、酒店攻略的核心输出模板（`TripReportPayload` 契约与 `window.__TRIP_DATA__` 工作台，详见 [v1 架构设计文档](docs/architecture.md)）
- [x] 梳理第一版目录结构（详见 [目标目录结构草案](docs/architecture.md#3-目标目录结构草案)）
- [ ] **M0**：搭建 `uv` 工程骨架、Pydantic v2 领域契约与单文件 HTML 工作台原型（详见 [M0 任务清单](docs/roadmap-and-tasks.md#m0工程骨架--pydantic-契约--单文件-html-工作台原型12-天)）
- [ ] **M1**：打通 12306 + `fli` + `swoop` 交通纯 CLI/MCP 链路与 SQLite TTL 缓存（详见 [M1 任务清单](docs/roadmap-and-tasks.md#m1交通纯-cli--mcp-链路打通12306--fli--swoop-两阶段懒加载--sqlite-ttl-缓存23-天)）
- [ ] **M2**：打通 `RollingGo` + `stays` 实时酒店房型双通道与自动路由（详见 [M2 任务清单](docs/roadmap-and-tasks.md#m2实时酒店房型纯-cli--mcp-双通道打通stays-免-key--rollinggo-mcp--router23-天)）
- [ ] **M3**：落地确定性隐性成本/帕累托/跨模块避坑引擎、攻略闭环与全量离线单测（详见 [M3 任务清单](docs/roadmap-and-tasks.md#m3确定性引擎--跨模块避坑规则--攻略闭环与离线单测23-天)）
- [ ] **M4**：按需演进空铁联运与过夜中转、FastAPI 本地微 Web 与 MCP Apps 封装（详见 [M4 任务清单](docs/roadmap-and-tasks.md#m4后续演进项v1-闭环后按需迭代)）
