# Trip Copilot · 国内自由行比价

选好去程、返程和具体房价计划，核对全团账单、到店时间和返程到家时间。支持两张独立票混搭，联票与套餐只能整组选择。报告可离线转发，锁定仅保留当前选择。工具不提供代订、支付或库存锁定。

**先看样例**　下载 [合成往返工作台](docs/demo/domestic-weekend.html) 并用浏览器打开。页面里的票价、车次、酒店和余量均为虚构。首版只比较境内人民币、成人、一个目的地、连续住宿、每方向直达。真实双人同价库存和两晚房型尚未完成供应商验收。详见[验收记录](docs/acceptance.md)。

## 从项目根目录运行

准备 Python 3.11 以上和 uv，首次安装依赖需联网。后续离线复现可给 uv 加 `--offline`。程序不请求大模型，`--no-llm` 保留兼容。

```sh
uv sync --locked
uv run trip-copilot plan --mock --no-llm --open
uv run trip-copilot plan --input examples/weekend.json --mock --open
uv run trip-copilot plan --input tests/fixtures/sha-ctu-weekend.json --adults 2 --rooms 1 --hotel-area 春熙路 --budget 4000 --mock --no-llm
uv run trip-copilot plan --input docs/demo/workbench-preview.html --offline
```

第一条样本是上海往返成都，周五晚出发、周日晚从成都返回，两人一间两晚。两人含税票 2 × (650 + 600)，两晚房 2 × 400，另付行李 100，已知 3,400 元。四段接驳合乘估算 120 元，预计 3,520 元，预计余 480 元。预算不包含餐饮、景点和购物。第二条样本能切换机铁、晚到、超支及套餐。旧[单程预览](docs/demo/workbench-preview.html)仍可独立打开，导入时不补造返程。

也可直接下载[单文件交互样例](docs/demo/domestic-weekend.html)，用浏览器本地打开。丰富样例含 31 个组合，初始选择是综合排序结果，与上面的单一基准不同。试着锁定返程，改筛选方式，再按提示解锁。点选具体方案后，核对行李、接驳和到店时间。

## 填自己的行程

复制 [输入模板](tests/fixtures/sha-ctu-weekend.json) 到本地 `outputs/`，替换行程及全部报价，删除 `provider_status` 的演示数据，手填时设置 `demo: false`。不要把个人凭据放进文件。仅查候选时只保留 `schema_version` 和 `query`。运行示例中的日期、价格不能用于实际购买。

```sh
uv run trip-copilot plan --input outputs/my-trip.json --offline --open
uv run trip-copilot plan --input outputs/my-trip.json --out-window 18:00-23:59 --back-window 18:00-23:59 --arrive-by 2027-01-10T23:59:00+08:00 --budget 4000
```

- 显式参数覆盖 JSON，再补默认值。时区为 Asia/Shanghai，出发时窗只管当地发车或起飞。返程跨到周一仍可选，只有另设周日到家截止才会按到家时间排除。住宿日期可独立指定。多间房用 `occupancy` 逐间分配，人数总和须等于 `adults`。`bags_kg` 按人填，0 表示不托运。
- 每项 `quote.id` 唯一。`observed_at` 和可选 `expires_at` 带时区。手填 `amount_fen` 用非负整分，或提供人民币元字符串 `raw_price` 和 `currency: CNY`。明确免费才填 0。每人、全团、每间每晚、含税间夜均价、首夜分别为 `person`、`group`、`room_night`、`nightly_average`、`first_night`。逐晚价用 `nightly_fen`。均价只估算，首夜不能乘晚数。`tax_fen` 和报价同单位，`baggage_fen` 为该票所覆盖全团另付的行李金额。
- `basis` 取 known、estimate 或 lead，分别表示有依据、估算或仅线索。缺价、库存未知、待确认、过期分开处理。缺返程价时示例只有已知 2,200 元和接驳估算，不能拿去程当往返。票房库存 `available` 只填写相同价计划可用座位或房间数量。不同渠道不能互补同一笔报价。
- 接驳四段按 out_start、out_end、back_start、back_end 填，单位 car 按车、person 按人。指定 transport_id 或 stay_id 时仅适用相应选择。不具备具体起终点时保留未知。国内航班默认提前 120 分钟，火车 40 分钟。时间估算需结合实际站点核对。
- `--mock` 专用于演示，`--offline` 只用本地资料，两者互斥。未指定 `--open` 不启动浏览器。默认按时间生成 `outputs/*.html`，可用 `--output` 指定新文件，拒绝覆盖。退出码 0 有候选（可能缺项），1 写出失败，2 输入错误，3 已写诊断但无候选。
- 费用、时间和风险按同一个组合 ID 展示。先看完整与预计报价，再核对待确认、排除原因和时效。滑块只改变排序。锁定后若筛选排除了锁定项，解除锁定或撤回筛选再比较。更换联票、套餐必须整组操作。

- 联票和套餐通过 `bundles` 指向对应班次及可选房型，使用总价 `unit: group`，注明覆盖人数、间数、晚数，已含接驳填 `includes_transfers`。套餐酒店由整包卖家确认时填 `stay_confirmed: true`。不单卖的行程元素设 `separate: false`。单订的确认、票价和库存不作套餐证据。差异填入 `differences`，权益不一致时不能称为同款节省。

若只接受指定房型，可用 `--room-type 双床` 按房型名称中的文字筛选。名称缺失的候选待确认。可通过 `--supplement` 合并相同行程的独立 v2 快照。

## 只读接口与回退

默认关闭外部通道。仅在已有查询授权且知晓用量后显式启用。接口清单见[只读接入说明](docs/providers.md)。报告打开不自动联网。不要分享原始输入、缓存或命令行日志。分享前复核酒店名、备注和链接是否含个人信息。过期后手工重查，保留旧快照，最终价格与规则以供应商页面为准。

## 开发和验收

见[验收记录和离线复现步骤](docs/acceptance.md)。

```sh
uv run pytest
uv run ruff check .
uv run python scripts/benchmark.py
```

参见 [ADR-007](docs/adr/0007-domestic-comparison.md)、[产品范围](docs/product-and-ux.md)、[架构](docs/architecture.md)、[路线图](docs/roadmap-and-tasks.md)。历史文档里的海外、多币种和自动日历属于后续规划。
