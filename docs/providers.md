# 只读查询与证据

默认仅处理输入文件。通过 `--provider` 显式启用来源，可重复。仅在你对相关服务有查询授权、知晓用量、接受相应城市和时间条件会传给供应商时使用。不要把密钥写入命令行、JSON、HTML 或版本库。不要把离线回放当成真实票价。

## 先用手填与回放

```sh
uv run trip-copilot plan --input tests/fixtures/sha-ctu-weekend.json --offline
uv run trip-copilot plan --input outputs/my-trip.json --provider fliggy --offline
```

后一条仅检查本机对应缓存。无候选时报告会列出原因。建议用不同 `--cache-dir` 分离测试、生产数据，受限账号的限额库必须共用。打开 HTML 不会调用供应商。

## 启用条件

可只打开一个品类。例 `--provider tuniu.flight` 只查航班，`--provider fliggy.rail` 只查铁路，`--provider rollinggo.hotel` 只查住宿。飞猪和途牛支持 flight、rail、hotel，RollingGo 只支持 hotel。只写来源名会启用该来源所有支持的品类，仍受输入的交通方式限制。途牛先查两向交通，再按余量对每向一条低价航班取舱位，最后才查酒店。多品类可能耗尽一个时间窗的额度，需单独核对时建议只打开目标品类。住宿默认读取搜索首家门店的详情。在线查价没有通过实价验收，不能保证命中。

|来源|启用条件与可查范围|证据限度|
|---|---|---|
|fliggy|预先安装并批准的飞猪 Node CLI，查[航班](https://raw.githubusercontent.com/alibaba-flyai/flyai-skill/main/skills/flyai/references/search-flight.md)、[列车](https://raw.githubusercontent.com/alibaba-flyai/flyai-skill/main/skills/flyai/references/search-train.md)和[酒店](https://raw.githubusercontent.com/alibaba-flyai/flyai-skill/main/skills/flyai/references/search-hotel.md)。程序不自动安装或登录。|成人起价只作线索。缺同价余量不保证两人可买，酒店列表价不能外推两晚。|
|tuniu|预先获得[途牛查询权限](https://open.tuniu.com/mcp/docs/guide/mcp-auth.html)，配置已有的 OAuth 令牌 `TUNIU_ACCESS_TOKEN`。仅查[航班](https://open.tuniu.com/mcp/docs/apidoc/mcp/flightMCP.html)、[列车](https://open.tuniu.com/mcp/docs/apidoc/mcp/trainMCP.html)和[住宿](https://open.tuniu.com/mcp/docs/apidoc/mcp/hotelMCP.html)单品。|只用同舱同席价税与余量。铁路缺币种时仅作参考。明确的 0 代表售罄，未知数量保留为空。绝不创建套餐会话。|
|rollinggo|预先配置 ROLLINGGO_API_KEY，通过[酒店跳转模式](https://docs.rollinggo.store/zh/guides/tools)查门店和具体价计划。|首夜价只作线索，含税间夜均价×间夜只作估算。核对房间容量、含早、取消截止和最晚留房，不能从最早入住推断最后留房。|
|amap|已有[高德驾车路径](https://lbs.amap.com/api/webservice/guide/api/newroute)查询权限和 TRIP_AMAP_KEY，显式使用 `--provider amap --routes outputs/routes.json`。|只读取驾驶时间和出租车预估费，按车算，不知道费用时保留缺项。与手填同一覆盖不允许重复。|

`routes.json` 为 1 至 4 个对象组成的数组，字段为 `slot`、`origin`、`destination`、可选 `cars`、`transport_id` 和 `stay_id`。每个起终点是 [经度, 纬度] 数组，使用 GCJ-02。位置只用于本机查询和向高德请求路线。路线与票房相关时应指定对应 ID，避免误用于其他门店或站点。缺少精确位置时直接使用手填接驳，不估造到家时间。

## 配额和风险

根据[途牛限额](https://open.tuniu.com/mcp/docs/guide/ratelimit.html)按账号预占额度。滚动 60 秒内最多 5 次、24 小时内最多 50 次，失败重试同样计入。计数保存在用户目录的 `.trip-copilot/`，与查询缓存分开。同账号多个凭据共用相同的 `TUNIU_ACCOUNT_ALIAS`，缺省共用 default。不同机器或其它应用也可能占用额度，需遵守服务端返回的限制。不得为绕过限额切换账号别名或清理计数。缓存命中保留原采集时间。只允许查询类工具，关闭支付、订单、锁价、套餐会话和个人账号操作。

飞猪需 Node 及 `flyai` 可执行入口，亦可通过 `FLIGGY_CLI_PATH` 指定已审核的本地 JS 入口。没有安装或授权就保留手填。交通缓存 5 分钟，住宿 10 分钟，更早的供应商截止优先。不要把线上缓存放进版本库。报告的「已知」指输入有明确金额，不保证当前仍可订。离线查看只重排已保存的组合。

## 其它来源的本地兼容入口

首版不启动涉及网页初始化的社区 12306 MCP，也不开启 fli、swoop、stays 或付费的飞常准查询。可用 [铁路 12306](https://www.12306.cn/) 自行核对后输入。若有独立、已获授权的报价，按与主输入相同的 v2 格式和完整查询条件整理，注明真实来源和时间。通过 `--supplement` 显式追加，去掉该参数即可停用。例子如下。

```sh
uv run trip-copilot plan --offline --input outputs/my-trip.json --supplement outputs/rail.json
```

此入口只接受归一化快照，不直接解析原始供应商响应。不同的演示状态、行程条件、重复 ID、来源状态或接驳覆盖都会阻止生成。暂不支持在 HTML 内重查。真实核价需保留渠道、采集时点、价税单位、同价库存、退改与同一时间窗口的人工核对记录。仅看到候选或聚合平台链接不能据此承诺同价可订。
