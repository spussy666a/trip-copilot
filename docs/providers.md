# 只读查询与证据

默认仅处理输入文件。通过 `--provider` 显式启用来源，可重复。仅在你对相关服务有查询授权、知晓用量、接受相应城市和时间条件会传给供应商时使用。不要把密钥写入命令行、JSON、HTML 或版本库。不要把离线回放当成真实票价。

## 先用手填与回放

```sh
uv run trip-copilot plan --input tests/fixtures/sha-ctu-weekend.json --offline
uv run trip-copilot plan --input outputs/my-trip.json --provider fliggy --offline
```

后一条仅检查本机对应缓存。无候选时报告会列出原因。建议用不同 `--cache-dir` 分离测试、生产数据，受限账号的限额库必须共用。打开 HTML 不会调用供应商。

## 飞猪往返预计预算

只在得到授权后运行。日期须在未来。下面的例子查询上海往返成都、两位成人、春熙路附近一间两晚。默认去返全天，可分别修改出发时窗。

```sh
uv run trip-copilot plan --provider fliggy --require-key --from 上海 --to 成都 --depart 2027-01-08 --return 2027-01-10 --checkin 2027-01-08 --checkout 2027-01-10 --adults 2 --rooms 1 --hotel-area 春熙路 --out-window 00:00-23:59 --back-window 00:00-23:59 --budget 4000
```

冷缓存依次查询去返直达航班、去返直达高铁或动车、酒店，各取首页一次。铁路保留 G、D、C 字头。上游只接收出发小时，工作台按分钟过滤，两端均包含。比如 18:45-21:30 下发 18 至 21 时，再剔除 18:44、21:31 等班次。酒店按目的地、商圈、入住和离店日期检索。人数、间数和预算在本地计算。每路独立计时，不重试、不扩查详情。授权失败或限流会停止后续调用。个别线路超时或空结果时，其他线路仍可组合。

### 两种预算口径

完整费用优先。若缺税费、同价库存、具体房型或接驳，工作台按每个组合的整分账单比较。主预留和低口径在「比较口径」里切换，均不承诺可订。预算内包括恰好用完预算。若只有低口径在预算内，主预留标为「口径不同可能超预算」。两种口径都高时显示「按现有假设超预算」和最接近的可行方案。仅看已核实会排除含估算或证据不全的组合。缺向、缺正价、掩码、币种不明或过期的报价不参与预计排名。明确售罄、同席不足、容量不足或时间冲突仍不可行。

|项目|主预留|低口径及调整方式|
|---|---|---|
|交通|单程每人价乘成人数。联票按报价单位算一次，整单不乘人数。列车按席计价。|同主预留。默认不另购托运，额外行李费用未覆盖。|
|境内成人直飞|已含不加，明确费用按报价单位计。未知时每人每航段预留民航发展基金 50 元，燃油费 800 公里及以下 80 元，超过 800 公里 150 元。|含税状态未知时假设已含，明确另付的费用仍保留。用 `--flight-km` 指定单程公里数，未填按长航段。可用 `--fund`、`--short-fuel`、`--long-fuel` 修改每段金额。|
|住宿|有明确单位按实，未知按每间每晚参考起价乘间数和晚数。具体房型、税费和库存待核。|单位未知时假设是每间整住价，只乘间数。单独的首晚价不能代表多晚。|
|接驳|优先按对应班次与门店的已给费用计算，套餐已含的段不再加。仅为缺价段分配全团四段预留，默认共 240 元。|同主预留。用 `--transfer-reserve` 修改四段总额，余分按去程到站、到店、返程到站、回家顺序分配。|

金额选项单位为元。燃油参考[国航 2026 年 12 月 5 日起售口径](https://www.airchina.com.cn/zh-CN/content/c/2026-12-01/31021.shtml)，基金参考[财政部民航发展基金资料](https://yss.mof.gov.cn/2025zyjs/202607/t20260715_3993578.htm)。适用于上述国内成人直飞假设，实际以出票当日、承运人、机型和适用减免为准。沪蓉两位成人直飞往返共四个人次航段，默认预留 800 元。调整假设需重新生成报告。离线切换两种情景不发起查询。

散点默认用去返票面在途时间，不含市内接驳和进出站。门到门模式只绘制两向耗时都有依据的组合。核实后可用 `--supplement` 追加独立报价，预留不会写入严格账单或同款比价。

### 飞猪核对入口

工作台只在官方 HTTPS 酒店详情模板的门店编号、城市和入离日期都与本次报价相符时展示商品入口。签名、跳转、参数冲突或无法核对时，点击「复制检索条件 + 打开飞猪」复制班号、方向、日期、成人数或酒店及入离条件，打开官网后自行检索。频道首页不算商品直达。诊断只保存链接是否存在、域名与路径类别、参数名类别、拒绝原因和入口类型，不保存被拒链接或参数值。

## 单向实查

在项目根目录运行。日期换成未来且在售的日期。两个命令独立，按授权只运行需要的一个。默认在 `outputs/` 生成带时间戳的离线 HTML，也可用 `--output` 指定新的 HTML 文件。

单向命令先独占创建实际输出文件，再检查凭据、预占额度并查询。路径非法、文件已存在或同名争用失败时退出码为 2，零调用、零扣额，也不会提示已创建占位文件。报告写入首次打开的文件。

创建文件后中止且未写出报告时，各平台的处理不同。

- Windows 尝试重新取得不共享的句柄。仅在核实文件仍属本次创建且为空后，才通过该句柄删除。无法确认时保留文件。
- 非 Windows 平台保留空占位文件，并在错误输出中提示目标路径。即使路径已被替换或文件已有内容，也不按路径删除。请先核对该路径的当前内容，重试可另选新的 `--output` 文件名。

```sh
uv run trip-copilot probe --provider fliggy --depart 2026-12-30
uv run trip-copilot probe --provider tuniu --depart 2026-12-30
```

固定上海至成都，先航班、再列车，每类最多一次。只查首页，本地仅保留直达航班和 G 字头直达列车。没有 G 车次不代表全天无车。仅在飞猪同时指定入住和离店日期时追加一次酒店首页查询。每次上限 20 秒，遇 401、403、429、超时或其他失败立即停止后续查询。实查不使用输入文件、演示或报价缓存，不重试、不翻页、不查详情、返程、接驳或其它来源，不发起组合预订、下单或支付。返回值 0 表示获得候选，1 表示失败或受限，2 表示参数或目标路径无效，3 表示缺少必需的 Key 或无候选。v2 工作台用离店日或去程次日作返程占位，单向报告没有往返排名。

### 飞猪

飞猪实查预检要求 Node 22.24.0 和 @fly-ai/flyai-cli 1.0.16。显式指定两个现有文件的绝对路径优先。以下 PowerShell 例子假定本地已将可信工具放在对应位置，仅设置当前终端的非敏感路径。

```powershell
$env:FLIGGY_NODE_PATH = (Resolve-Path .cache/live/node.exe).Path
$env:FLIGGY_CLI_PATH = (Resolve-Path .cache/live/node_modules/@fly-ai/flyai-cli/dist/flyai-bundle.cjs).Path
uv run trip-copilot probe --provider fliggy --depart 2026-12-30
```

未指定时先查用户目录下的 `.trip-copilot/tools/node22/node.exe`（非 Windows 用 `node22/bin/node`）与 `.trip-copilot/tools/node_modules/@fly-ai/flyai-cli/dist/flyai-bundle.cjs`。其后尝试受信 PATH 中的 `node22`、`node`，CLI 还查 Windows 用户 npm 目录和 `flyai` 对应的 JS 入口。无需更改全局 PATH。只启动 Node 及本地 JS，不执行 npm、shell 或安装脚本。版本预检不传凭据，业务子进程隔离用户目录及配置，只按需注入飞猪 Key。

仅在已授权查询三项且需要个人 Key 时运行以下命令，日期须在未来，离店晚于入住，入住不早于出发。

```sh
uv run trip-copilot probe --provider fliggy --require-key --depart 2027-01-08 --checkin 2027-01-08 --checkout 2027-01-10
```

每次显式启用飞猪时，按进程非空值、Windows 当前用户注册表、仓库外用户文件的顺序查找 `FLYAI_API_KEY`。仅接受无空白的可打印 ASCII 原值。非法值会停止飞猪查询，不回退到体验模式。缺失时 `--require-key` 在预检前退出，普通查询保留体验模式。规划的在线查询与离线回放均按体验模式或个人 Key 短指纹隔离报价缓存，换 Key 或历史无身份缓存均不会误命中。不要在命令、日志或飞猪配置里填写 Key。

展开「查看单项候选与余量」核对。航班 ticketPrice 和列车方案 price 为每人参考价，航段余量不保证多人同价，列车 quantity 为空时余票未知。单向实查的酒店 price 仅为展示价，房型、计价单位、税费、可订库存和整段含税总价待核实。掩码保留原串，缺价和零值不作为有效报价。上游返回至少十项或明确有后页时，报告提示可能截断。门店编号本身不足以证明城市和日期。链接核验规则见下文。页面离线打开，点击才跳转。

### 途牛

[官方安装与配置](https://open.tuniu.com/mcp/docs/apidoc/cli/install.html)说明强制 Key 模式使用 `TUNIU_AUTH_TYPE=apiKey` 和 `TUNIU_API_KEY`。[CLI 使用指南](https://open.tuniu.com/mcp/docs/apidoc/cli/usage.html)对应 `tuniu call flight searchLowestPriceFlight` 和 `tuniu call train searchLowestPriceTrain`。按[机票](https://open.tuniu.com/mcp/docs/apidoc/mcp/flightMCP.html)和[列车](https://open.tuniu.com/mcp/docs/apidoc/mcp/trainMCP.html)的首次查询契约，仅传 `departureCityName`、`arrivalCityName`、`departureDate`。列车文档没有按车次前缀查询的参数。

直接使用[官方 npm 发布包 tuniu-cli 1.1.4](https://registry.npmjs.org/tuniu-cli/-/tuniu-cli-1.1.4.tgz) 的公开生产契约，可在包内 `dist/index.js` 的 `DEFAULT_CONFIG.profiles.production.servers`、`getHeaders`、`buildRequestHeaders` 和 `sendRequestInternal` 核对。向 `https://openapi.tuniu.cn/hybrid/mcp/flight` 或同主机的 `/hybrid/mcp/train` 发送单个 HTTPS POST，使用 `apiKey` 头、协议版本 `2024-11-05` 和 JSON-RPC `tools/call`。保持 TLS 校验，不跟随重定向，不使用代理环境、动态发现、调试、初始化或会话重试。不安装或执行途牛 CLI，避免 postinstall 注册技能和 CLI 内部补发请求。CLI 的 JSON 成功封装用 `success/result`，失败用 `success/error` 并返回非零退出码（如 105 超时、108 缺 Key、109 鉴权失败）。本项目直接检查 HTTP、RPC、工具错误与业务 `successCode`，不依赖 CLI 退出码。

只有显式 `probe --provider tuniu` 才查找 `TUNIU_API_KEY`。缺失时零请求，填写后无需重启 Orca 即可再次执行该命令。普通 `plan --provider tuniu` 仍使用独立的[OAuth](https://open.tuniu.com/mcp/docs/guide/mcp-auth.html) 进程变量 `TUNIU_ACCESS_TOKEN`。API Key 不作 Bearer，两种模式不混发、不自动回退。不要把 Key 放进命令、URL、仓库、日志、截图或附件。

凭据读取函数只允许 `FLYAI_API_KEY`、`TUNIU_API_KEY`、`TUNIU_ACCESS_TOKEN`、`ROLLINGGO_API_KEY`、`TRIP_AMAP_KEY`。每次只取请求的名称，按当前进程、Windows 当前用户注册表 `HKCU\Environment`、仓库外已有的 `%USERPROFILE%\.trip-copilot\secrets.env` 顺序读取。文件为 UTF-8，每行 `KEY=VALUE`，不加引号，不执行或展开内容。限制文件仅本人可读。已有进程值优先，不缓存值或缺失结果。演示不查询凭据。离线仅在显式启用飞猪时读取其 Key 来匹配缓存，不启动渠道工具。普通规划保留其他渠道的进程环境入口。

实查与普通规划共用下述原子配额。Key 格式无效时不发请求、不扣额。每次发送前单独预占，含失败每 60 秒最多 5 次、24 小时最多 50 次。首次预占航班时在同一事务、同一时点核对两个窗口和暂停状态。启动时仅余一次则本轮只查航班，即使中途有旧记录过窗也不查列车。初始至少剩两次时，列车发送前仍需重新预占，其他进程可能先用掉余量。

请求返回 401、403 或 429 时立即停止，已发请求计入额度。429 按服务端期限暂停。HTTP 和 RPC 状态优先。工具错误正文若为 JSON 对象，先检查 `statusCode`、`errorCode`、`code`、`status`，再检查明确的错误消息字段。请求编号、价格和耗时不参与分类。只记录额度，不保存实查原始响应或报价缓存。首页候选、参考余量和票税均需在渠道核实。

## 启用条件

可只打开一个品类。例 `--provider tuniu.flight` 只查航班，`--provider fliggy.rail` 只查铁路，`--provider rollinggo.hotel` 只查住宿。飞猪和途牛支持 flight、rail、hotel，RollingGo 只支持 hotel。只写来源名会启用该来源所有支持的品类，仍受输入的交通方式限制。途牛先查两向交通，再按余量对每向一条低价航班取舱位，最后才查酒店。多品类可能耗尽一个时间窗的额度，需单独核对时建议只打开目标品类。住宿默认读取搜索首家门店的详情。在线查价没有通过实价验收，不能保证命中。

|来源|启用条件与可查范围|证据限度|
|---|---|---|
|fliggy|预先安装并批准的飞猪 Node CLI，查[航班](https://raw.githubusercontent.com/alibaba-flyai/flyai-skill/main/skills/flyai/references/search-flight.md)、[列车](https://raw.githubusercontent.com/alibaba-flyai/flyai-skill/main/skills/flyai/references/search-train.md)和[酒店](https://raw.githubusercontent.com/alibaba-flyai/flyai-skill/main/skills/flyai/references/search-hotel.md)。程序不自动安装或登录。|成人起价只作线索。缺同价余量不保证两人可买，酒店列表价只用于预计预算，不能证明整住实价。|
|tuniu|预先获得[途牛查询权限](https://open.tuniu.com/mcp/docs/guide/mcp-auth.html)，配置已有的 OAuth 令牌 `TUNIU_ACCESS_TOKEN`。仅查[航班](https://open.tuniu.com/mcp/docs/apidoc/mcp/flightMCP.html)、[列车](https://open.tuniu.com/mcp/docs/apidoc/mcp/trainMCP.html)和[住宿](https://open.tuniu.com/mcp/docs/apidoc/mcp/hotelMCP.html)单品。|只用同舱同席价税与余量。铁路缺币种时仅作参考。明确的 0 代表售罄，未知数量保留为空。绝不创建套餐会话。|
|rollinggo|预先配置 ROLLINGGO_API_KEY，通过[酒店跳转模式](https://docs.rollinggo.store/zh/guides/tools)查门店和具体价计划。|首夜价只作线索，含税间夜均价×间夜只作估算。核对房间容量、含早、取消截止和最晚留房，不能从最早入住推断最后留房。|
|amap|已有[高德驾车路径](https://lbs.amap.com/api/webservice/guide/api/newroute)查询权限和 TRIP_AMAP_KEY，显式使用 `--provider amap --routes outputs/routes.json`。|只读取驾驶时间和出租车预估费，按车算，不知道费用时保留缺项。与手填同一覆盖不允许重复。|

`routes.json` 为 1 至 4 个对象组成的数组，字段为 `slot`、`origin`、`destination`、可选 `cars`、`transport_id` 和 `stay_id`。每个起终点是 [经度, 纬度] 数组，使用 GCJ-02。位置只用于本机查询和向高德请求路线。路线与票房相关时应指定对应 ID，避免误用于其他门店或站点。缺少精确位置时直接使用手填接驳，不估造到家时间。

## 配额和风险

根据[途牛限额](https://open.tuniu.com/mcp/docs/guide/ratelimit.html)按账号预占额度。滚动 60 秒内最多 5 次、24 小时内最多 50 次，失败重试同样计入。计数保存在用户目录的 `.trip-copilot/`，与查询缓存分开。同账号多个凭据共用相同的 `TUNIU_ACCOUNT_ALIAS`，缺省共用 default。不同机器或其它应用也可能占用额度，需遵守服务端返回的限制。不得为绕过限额切换账号别名或清理计数。缓存命中保留原采集时间。只允许查询类工具，关闭支付、订单、锁价、套餐会话和个人账号操作。

没有安装或授权就保留手填。普通规划交通缓存 5 分钟，住宿 10 分钟，更早的供应商截止优先。不要把线上缓存放进版本库。报告的「已知」指输入有明确金额，不保证当前仍可订。离线查看只重排已保存的组合。

## 其它来源的本地兼容入口

首版不启动涉及网页初始化的社区 12306 MCP，也不开启 fli、swoop、stays 或付费的飞常准查询。可用 [铁路 12306](https://www.12306.cn/) 自行核对后输入。若有独立、已获授权的报价，按与主输入相同的 v2 格式和完整查询条件整理，注明真实来源和时间。通过 `--supplement` 显式追加，去掉该参数即可停用。例子如下。

```sh
uv run trip-copilot plan --offline --input outputs/my-trip.json --supplement outputs/rail.json
```

此入口只接受归一化快照，不直接解析原始供应商响应。不同的演示状态、行程条件、重复 ID、来源状态或接驳覆盖都会阻止生成。暂不支持在 HTML 内重查。真实核价需保留渠道、采集时点、价税单位、同价库存、退改与同一时间窗口的人工核对记录。仅看到候选或聚合平台链接不能据此承诺同价可订。
