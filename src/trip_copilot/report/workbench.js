(() => {
    "use strict";
    const $ = id => document.getElementById(id);
    const data = window.__TRIP_DATA__ = JSON.parse($("trip-data").textContent);
    for (const c of data.combinations) {
        c.charges = c.charge_ids.map(i => data.charge_catalog[i]);
        delete c.charge_ids;
        if (c.budget) {
            c.budget.lines = c.budget.line_ids.map(i => data.budget_catalog[i]);
            delete c.budget.line_ids;
        }
    }
    delete data.charge_catalog;
    delete data.budget_catalog;
    const query = data.query;
    const {ids, meta, filter, groupOf} = comparisonIndex(data);
    const names = {out: "去程", back: "返程", stay: "住宿", bundle: "整组"};
    const groups = {complete: "完整报价", estimated: "含估算", budget: "预计可比", pending: "待核实",
        excluded: "不可行", expired: "已过期"};
    const modes = {rail: "高铁", flight: "飞机"};
    const status = {ok: "正常", cached: "缓存", cache_miss: "离线未命中", disabled: "未配置或停用", timeout: "超时",
        limited: "限流", empty: "无结果", error: "异常", invalid: "解析失败",
        expired: "已过期", unauthorized: "未授权", partial: "部分返回"};
    const fmt = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2});
    const money = value => value == null ? "待核实" : "¥" + fmt.format(value / 100);
    const minutes = n => n == null ? "待核实" : (n >= 60 ? Math.floor(n / 60) + " 小时 " : "")
        + (n % 60 || !n ? n % 60 + " 分" : "");
    const dates = new Intl.DateTimeFormat("sv-SE", {dateStyle: "short", timeStyle: "medium",
        timeZone: "Asia/Shanghai"});
    function date(ts, full = false) {
        if (!ts) return "待核实";
        const local = dates.format(new Date(ts));
        return full ? local : local.slice(5, 16);
    }
    const journey = t => t && Math.round((Date.parse(t.arrive_at) - Date.parse(t.depart_at)) / 60000);
    const price = c => meta.get(c).price === undefined ? c.total_fen : meta.get(c).price;
    const reserve = c => meta.get(c).reserve;
    const estimate = c => reserve(c) || c.price_display_state === "estimated";
    const partial = c => data.legacy || price(c) == null;
    const low = () => $("scenario").value === "low" && !$("strict").checked;
    const door = () => $("time-basis").value === "door";
    const timingLabel = () => door() ? "门到门" : "往返交通";
    const amount = c => data.legacy && c.known_fen > 0 ? money(c.known_fen)
        : partial(c) ? "价格待核实" : money(price(c));
    const priceLabel = c => data.legacy ? "旧版去程小计（含住宿）"
        : reserve(c) ? (groupOf(c, now) === "expired" ? "已过期 · 历史" : "") +
            (low() ? "低口径预计" : "全团主预留")
        : estimate(c) ? "预计总额" : "全团总价";
    const reference = c => !reserve(c) && c.price_display_state === "reference_only"
        ? "票面参考小计 " + money(c.reference_subtotal_fen) : "";
    const linesFor = c => reserve(c) ? c.budget.lines.map(row => ({
        label: row.label, source: row.source, estimated: true,
        amount_fen: low() ? row.low_fen : row.main_fen,
        included: low() && row.low_fen === 0 && row.main_fen > 0,
        detail: join([row.unit, row.formula, row.assumption,
            row.main_fen !== row.low_fen && "主预留 " + money(row.main_fen) + "，低口径 " +
                (row.low_fen === 0 ? "假设已含" : money(row.low_fen)) + "，相差 " + money(row.main_fen - row.low_fen)])
    })) : c.charges;
    function scenarios(c) {
        if (!reserve(c)) return "";
        const b = c.budget;
        return "主预留 " + money(b.main_fen) + " · 低口径 " + money(b.low_fen) +
            " · 相差 " + money(b.main_fen - b.low_fen);
    }
    const travelRisks = c => [...c.excluded, ...c.warnings].filter(
        text => /最晚到店|最晚到家|留房|周一到家|凌晨到店|往返异|往返机场与车站/.test(text));
    const packageName = b => b.stay_id ? "往返住宿套餐" : "往返联票";
    const yes = (v, positive, negative) => v == null ? "待核实" : v ? positive : negative;
    const join = xs => xs.filter(Boolean).join(" · ");
    const route = t => t ? join([modes[t.mode], t.code, t.seat || "舱席待核实"]) : "缺少班次";
    const station = t => t ? `${date(t.depart_at)} ${t.origin} → ${date(t.arrive_at)} ${t.destination}` : "";
    const room = s => s ? join([s.hotel, s.room || "房型待核实", s.plan || "价计划待核实"]) : "缺少住宿";
    const titleOf = c => {
        const {out,back,stay,bundle} = meta.get(c);
        return join([bundle && packageName(bundle), (out?.code || "缺去程") + " → " +
            (back?.code || "缺返程"), stay?.hotel || "缺住宿", stay?.room, stay?.plan]);
    };
    const publicReasons = c => c.reasons.filter(s => !["省钱","省时","综合推荐"].includes(s)
        && !s.startsWith("同组 "));
    const signed = diff => diff ? (diff > 0 ? "多 " : "少 ") + money(Math.abs(diff)) : "相同";
    const incomparable = new Set(data.comparisons.filter(p => p.delta_fen == null)
        .flatMap(p => [p.left + "|" + p.right, p.right + "|" + p.left]));
    function differentTerms(a, b) {
        if (a.bundle_id !== b.bundle_id) {
            const bundle = meta.get(a).bundle || meta.get(b).bundle;
            if (a.bundle_id && b.bundle_id || !bundle.stay_id && (!bundle.rights?.comparable ||
                a.out_id !== b.out_id || a.back_id !== b.back_id)) return true;
        }
        return incomparable.size && ["out_id", "back_id", "stay_id"]
            .some(k => incomparable.has(a[k] + "|" + b[k]));
    }
    function difference(c, previous) {
        if (!previous || c === previous) return "";
        if (differentTerms(c, previous)) return "权益或口径不同，暂不比较";
        const group = groupOf(c, now);
        return ["complete", "estimated", "budget"].includes(group) && group === groupOf(previous, now)
            ? (estimate(c) ? "预计" : "") + signed(price(c) - price(previous))
            : "口径不同，暂不比较";
    }
    function budget(c) {
        if (query.budget_fen == null) return "未设置预算";
        if (data.legacy) return "缺返程，不计算结余";
        if (partial(c)) return c.known_fen > query.budget_fen
            ? "至少超 " + money(c.known_fen - query.budget_fen) : "费用待补齐";
        const balance = query.budget_fen - price(c);
        const history = groupOf(c, now) === "expired" ? "历史情景 · " : "";
        return history + (estimate(c) ? "预计" : "") + (balance < 0 ? "差 " : "余 ") + money(Math.abs(balance));
    }

    // Text and dynamic attributes are assigned through DOM APIs. No data becomes markup.
    function node(tag, text, cls) {
        const result = document.createElement(tag);
        if (text != null) result.textContent = text;
        if (cls) result.className = cls;
        return result;
    }
    const div = (text, cls) => node("div", text, cls);
    const tag = (text, cls = "") => node("span", text, "tag " + cls);
    function button(text, action, cls) {
        const b = node("button", text, cls);
        b.addEventListener("click", action);
        return b;
    }
    function message(id, text, cls = "alert") {
        const box = $(id);
        box.className = cls;
        box.textContent = text;
        box.hidden = !text;
    }
    function note(box, text, cls) {
        if (text) box.append(div(text, cls || "hint"));
    }
    const generation = Date.parse(data.generated_at);
    const clock = () => Math.max(generation, Date.now());
    let now = clock(), previous = null, locks = {}, result, active, page = 0;
    let budgetMode = "";
    let current = ids.get(data.selected_id) || ids.get(data.recommended_ids[0]) || data.combinations[0];
    const storageKey = "trip-copilot:v2:" + data.generated_at + ":" + data.selected_id;
    try {
        const saved = JSON.parse(localStorage.getItem(storageKey));
        if (ids.has(saved?.id)) {
            current = ids.get(saved.id);
            for (const key of Object.keys(names)) {
                const id = saved.locks?.[key];
                if (id && current[key + "_id"] === id) locks[key] = id;
            }
        }
    } catch { /* File URLs and private windows may not provide storage. */ }

    function quoteInfo(q) {
        const basis = {known: "已知", estimate: "估算", lead: "参考线索"};
        const unit = {person: "每人", group: "全团", room_night: "间夜", first_night: "首晚",
            nightly_average: "每间夜均价", unknown: "单位待核实"};
        return join([q.source, q.id, basis[q.basis], q.reference, unit[q.unit],
            q.raw_price && "渠道掩码价 " + q.raw_price + "，未提供完整价格",
            "税费 " + yes(q.tax_included, "已含税", "未含税"),
            q.reference_quantity != null && "参考余量 " + q.reference_quantity + "（同价库存未核实）",
            q.available == null ? "余量待核实" : q.available === 0 ? "售罄" : "余量 " + q.available,
            "采集 " + date(q.observed_at, true),
            q.expires_at && "有效至 " + date(q.expires_at, true)]);
    }
    function roomInfo(s, bundle) {
        if (bundle?.stay_id) return [
            join([s.checkin, "至 " + s.checkout, "整包住宿", yes(bundle.stay_confirmed, "已确认", "需确认")]),
            join([bundle.quote.terms || "套餐权益待核实", ...bundle.differences]),
            join(["最早入住 " + date(s.earliest), "最晚留房 " + date(s.hold_until)])
        ];
        return [
            join([s.checkin, s.checkout && "至 " + s.checkout, s.bed || "床型待核实", s.window || "窗型待核实",
                s.capacity ? "每间最多 " + s.capacity + " 人" : "容量待核实",
                s.breakfasts == null ? "早餐待核实" : s.breakfasts ? "含早 " + s.breakfasts + " 份" : "无早"]),
            join(["退改 " + yes(s.refundable, "可取消", "不可退"), s.cancel_by && "取消截止 " + date(s.cancel_by),
                yes(s.confirmed, "即时确认", "需申请确认"), "24 小时前台 " + yes(s.desk_24h, "有", "无"),
                s.desk_source && "依据 " + s.desk_source + " " + date(s.quote.observed_at, true)]),
            join(["最早入住 " + date(s.earliest), "最晚留房 " + date(s.hold_until)])
        ];
    }
    function flightInfo(t, bundle) {
        // Covered tickets supply the route, never the independent seller's rights.
        const q = bundle ? bundle.quote : t.quote;
        const rights = bundle ? bundle.rights : t;
        const kg = rights?.included_kg;
        const allowance = kg == null ? "免费额度待核实" : "免费额度 " + kg + " kg";
        const bags = t.mode === "flight" && join([
            q.baggage_included == null ? "托运行李是否包含待核实"
                : yes(q.baggage_included, "含托运行李", "不含托运行李"),
            q.baggage_included !== false && allowance
        ]);
        return join([bundle && q.source, bags,
            rights?.purchase_condition ? "购票条件 " + rights.purchase_condition : t.mode === "flight" && "购票条件待核实",
            bundle && (bundle.stay_id ? q.terms : rights?.terms || "联票退改待核实"),
            "票面 " + minutes(journey(t)), "提前 " + query[t.mode + "_buffer_min"] + " 分",
            "出站 " + query[t.mode + "_exit_min"] + " 分"]);
    }
    function searchButton(item) {
        const t = item.direction;
        const cities = t === "back" ? [query.destination, query.origin] : [query.origin, query.destination];
        const text = join([t ? item.code : item.hotel, t ? cities.join(" → ") : query.destination,
            t ? date(item.depart_at, true) : "入住 " + query.checkin + " 至离店 " + query.checkout,
            t ? item.seat : query.rooms + " 间", query.adults + " 位成人"]);
        const action = button("复制检索条件 + 打开飞猪", async () => {
            try {
                await navigator.clipboard.writeText(text);
                window.open("https://www.fliggy.com/", "_blank", "noopener,noreferrer");
                message("toast", "已复制 " + (item.code || item.hotel) + " 检索条件", "");
                clearTimeout(toastTimer);
                toastTimer = setTimeout(() => $("toast").hidden = true, 2500);
            } catch {
                const field = node("textarea");
                field.readOnly = true;
                field.value = text;
                action.after(field);
                field.select();
                message("toast", "浏览器限制了复制，请手动复制检索条件。", "");
            }
        });
        action.dataset.search = item.quote.id;
        action.title = text;
        return action;
    }
    function verification(item) {
        const q = item.quote;
        if (q.source === "fliggy" && q.entry.tier !== "verified_deep_link" && (item.direction || item.hotel))
            return searchButton(item);
        const link = node("a", q.source + (q.entry.tier === "verified_deep_link" ? " · 商品详情 ↗" : " · 渠道入口 ↗"));
        link.href = q.link;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.dataset.tier = q.entry.tier;
        return link;
    }
    function setup() {
        $("route").textContent = query.origin + (data.one_way || data.legacy ? " → " : " ⇄ ") + query.destination;
        document.title = $("route").textContent + " · Trip Copilot" + (data.demo ? " · 演示" : "");
        $("mode").textContent = "查询诊断";
        if (data.rerun_command) {
            $("rerun-command").value = data.rerun_command;
        } else {
            $("rerun-hint").textContent = "无法完整还原条件或来源，请按说明重新查询。";
            $("rerun-command").value = "请把原查询条件、本地报价和手填接驳保存到 trip.json，使用 --input trip.json 导入，并用 --provider 明确选择来源。";
            $("rerun-command").setAttribute("aria-label", "重查说明");
            $("copy-rerun").textContent = "复制重查说明";
        }
        if (!current) {
            $("rerun").hidden = false;
            $("rerun").querySelector("b").textContent = "本次没有可展示的行程";
        }
        const nights = (Date.parse(query.checkout) - Date.parse(query.checkin)) / 86400000;
        $("trip").textContent = join([data.one_way ? query.depart + " 单向" : query.depart + " 至 " + query.return_date, query.adults + " 位成人",
            query.rooms + " 间 " + nights + " 晚", query.hotel_area]);
        $("generated").textContent = "生成于 " + date(data.generated_at, true);
        $("query-summary").textContent = join(["去程出发 " + query.out_window,
            data.legacy ? "缺返程" : "返程出发 " + query.back_window, "查看全部条件"]);
        $("query").append(...[
            "去程出发 " + query.depart + " " + query.out_window,
            data.legacy || data.one_way ? "返程未导入" : "返程出发 " + query.return_date + " " + query.back_window,
            "最迟到店 " + (query.hotel_by ? date(query.hotel_by) : "不限"),
            "最迟到家 " + (query.arrive_by ? date(query.arrive_by) : "不限，可次日到"),
            "入住 " + query.checkin + " 至 " + query.checkout,
            "逐间入住 " + query.occupancy.join(" / ") + " 人",
            "房型关键词 " + (query.room_type || "不限"),
            "逐人托运需求 " + query.bags_kg.join(" / ") + " kg",
            "交通方式 " + query.modes.map(m => modes[m]).join(" / "),
            query.refundable_only ? "仅限可取消" : "退改不限",
            query.budget_fen == null ? "无预算限制" : (query.hard_budget ? "预算上限 " : "预算偏好 ") + money(query.budget_fen)
        ].map(t => div(t)));
        if (data.one_way) {
            message("diagnosis", "缺返程，请运行 plan 往返查询。当前仅展示单向候选与小计。");
            $("raw-options").open = true;
            $("query-summary").textContent = "仅查去程 · 查看全部条件";
        }
        if (data.legacy) message("diagnosis", "旧版演示仅含去程与住宿，缺返程。去程小计不参与往返排名。");
        if (!current) {
            message("diagnosis", "本次没有可展示的组合。请查看来源状态和单项候选，补齐缺失条件后重新生成报告。");
            for (const id of ["current","controls","comparison","itinerary","bill","share","copy"]) $(id).hidden = true;
        }
        if (data.issues.length) {
            const details = node("details");
            details.append(node("summary", "查询说明 · " + data.issues.length + " 项"));
            for (const issue of data.issues) note(details, issue);
            details.open = !current || data.one_way;
            $("issues").append(details);
        }
        const providers = Object.entries(data.provider_status);
        const enabled = providers.filter(([, p]) => p.status !== "disabled");
        const degraded = enabled.filter(([, p]) => !["ok", "cached"].includes(p.status)).length;
        $("source-link").textContent = join(["已启用 " + enabled.length, "受限 " + degraded,
            "未启用 " + (providers.length - enabled.length)]) + " ↓";
        const details = [];
        const unknown = new Set();
        $("source-time").textContent = "采集时间 · UTC+8";
        const times = [];
        if (providers.some(([, p]) => p.attempts != null))
            note($("provider-status"), "本轮飞猪查询共用一次 Node 版本预检。");
        for (const [name, p] of providers) {
            const row = div(null, "source");
            row.append(node("b", name), tag(status[p.status],
                ["ok","cached"].includes(p.status) ? "" : "warn"));
            const batchTimeout = name === "providers" && p.status === "timeout";
            const fliggy = name.startsWith("fliggy.") ||
                (batchTimeout && data.requested_sources?.some(s => s.startsWith("fliggy.")));
            let count = "";
            if (p.calls == null || batchTimeout) {
                const message = fliggy ? "飞猪 CLI 启动状态未确认" : "调用次数未确认";
                unknown.add(message);
                count = p.attempts == null ? message : "尝试 " + p.attempts + " 次，" + message;
            } else if (p.status !== "disabled" || p.calls) {
                count = p.attempts == null ? "调用 " + p.calls + " 次"
                    : "尝试 " + p.attempts + " 次，实际启动飞猪 CLI " + p.calls + " 次";
            }
            details.push(join([name, status[p.status], count]));
            const hours = !batchTimeout && p.calls != null && p.upstream_window;
            const windowLabel = p.calls ? "已下发出发小时 " : "缓存原请求出发小时 ";
            row.append(div(join([p.reason, hours && windowLabel + hours,
                p.upstream_count != null && "返回 " + p.upstream_count + " 条",
                p.possibly_truncated && fliggy && "渠道列表可能截断，仍按所选分钟筛选",
                p.observed_at && date(p.observed_at, true),
                p.retry_at && "可重试 " + date(p.retry_at, true),
                p.missing_fields.length && "缺少 " + p.missing_fields.join("、"), count]), "hint"));
            $("provider-status").append(row);
            if (p.observed_at) times.push(Date.parse(p.observed_at));
        }
        $("source-link").title = details.join(" / ");
        for (const message of unknown) note($("issues"), message + "。");
        if (!providers.length) note($("provider-status"), "未提供来源状态。");
        for (const item of [...data.transports, ...data.stays, ...data.bundles]) {
            times.push(Date.parse(item.quote.observed_at));
            const box = div(null, "offer");
            box.append(node("b", item.direction ? join([names[item.direction], route(item), station(item)])
                : item.hotel ? room(item) : packageName(item)));
            if (item.hotel) note(box, roomInfo(item).join(" · "));
            note(box, quoteInfo(item.quote));
            note(box, item.quote.terms);
            if (item.quote.source === "fliggy" && item.quote.link) box.append(verification(item));
            $("offers").append(box);
        }
        $("raw-options").hidden = !$("offers").childElementCount;
        if (times.length) $("as-of").textContent = "最近采集 " + date(Math.max(...times), true) + "。";
        $("weight").value = query.time_weight;
        $("budgets").hidden = data.legacy || query.budget_fen == null;
        $("filter-back").disabled = data.legacy;
        for (const a of ["flight","rail"]) for (const b of ["flight","rail"]) {
            const list = data.combinations.filter(c => meta.get(c).out?.mode === a && meta.get(c).back?.mode === b);
            const explanation = list.length ? list.length + " 组" : "没有匹配组合，请查看查询说明及来源状态";
            note($("coverage-lines"), modes[a] + "去 / " + modes[b] + "回 · " + explanation);
        }
    }


    function choose(c) {
        if (!result.visible.has(c) || c === current) return;
        previous = current;
        current = c;
        active = groupOf(c, now);
        page = Math.floor(result.groups[active].indexOf(c) / pageSize);
        update();
    }
    function toggle(key) {
        if (locks[key]) delete locks[key];
        else locks[key] = current[key + "_id"];
        update(true);
    }
    function lockButton(key) {
        const locked = Boolean(locks[key]);
        const b = button(locked ? "解除锁定" : "锁定" + names[key], () => toggle(key), "lock");
        b.id = "lock-" + key;
        b.dataset.lock = key;
        b.setAttribute("aria-pressed", locked);
        return b;
    }
    function productCharges(box, label) {
        for (const ch of linesFor(current)) {
            if (!ch.label.startsWith(label)) continue;
            const row = div(null, "line-price");
            row.append(node("b", join([ch.label, ch.estimated && "估算", ch.included ? "假设已含" : money(ch.amount_fen)])));
            row.append(node("span", ch.detail.split(" · ")[0]));
            box.append(row);
        }
    }
    function segment(key, item, covered, options) {
        const box = div(null, "segment");
        box.dataset.part = key;
        const head = div(null, "heading");
        head.append(node("b", names[key]));
        if (covered) head.append(tag("整组包含"));
        else if (item) head.append(lockButton(key));
        box.append(head);
        if (!item) {
            note(box, "缺" + names[key] + "，请补充报价。", "caution");
            return box;
        }
        const seller = covered ? meta.get(current).bundle : item;
        box.dataset.quoteId = seller.quote.id;
        const select = node("select");
        select.id = key;
        select.setAttribute("aria-label", "选择" + names[key]);
        for (const c of options) {
            const candidate = meta.get(c)[key];
            const diff = difference(c, current);
            const label = key === "stay" ? room(candidate) : join([route(candidate), date(candidate.depart_at)]);
            const q = covered ? seller.quote : candidate.quote;
            const opt = node("option", join([label, q.source, q.id,
                c !== current && groups[groupOf(c, now)], diff]));
            opt.value = candidate.quote.id;
            opt.dataset.id = c.id;
            opt.selected = c === current;
            select.append(opt);
        }
        select.disabled = Boolean(covered || locks[key] || options.length < 2);
        select.addEventListener("change", () => choose(ids.get(select.selectedOptions[0].dataset.id)));
        box.append(select);
        if (key === "stay") {
            for (const info of roomInfo(item, meta.get(current).bundle)) note(box, info);
        } else {
            note(box, station(item), "station");
            note(box, join([flightInfo(item, covered), "门到门 " + minutes(current[key + "_minutes"])]));
        }
        if (!covered) {
            productCharges(box, key === "stay" ? "住宿" : names[key] + "票");
            note(box, quoteInfo(item.quote));
            note(box, "退改条款 · " + (item.quote.terms || "待核实"));
        }
        return box;
    }
    function itinerary() {
        const {out, back, stay, bundle} = meta.get(current);
        const list = $("segments");
        list.replaceChildren();
        $("unlock").disabled = !Object.keys(locks).length;
        const options = {out: [current], back: [current], stay: [current]};
        const packages = new Map();
        const separate = [];
        for (const c of result.visible) {
            if (c.bundle_id) {
                if (!packages.has(c.bundle_id) || c.stay_id === current.stay_id) packages.set(c.bundle_id, c);
            } else separate.push(c);
            if (c === current || c.bundle_id !== current.bundle_id) continue;
            // Change one dimension at a time without silently altering any other choice.
            if (c.stay_id === current.stay_id && c.back_id === current.back_id) options.out.push(c);
            if (c.stay_id === current.stay_id && c.out_id === current.out_id) options.back.push(c);
            if (c.out_id === current.out_id && c.back_id === current.back_id) options.stay.push(c);
        }
        if (data.bundles.length) {
            const area = div(null, "segment");
            const head = div(null, "heading");
            head.append(node("b", bundle ? packageName(bundle) : "独立购买"));
            if (bundle) {
                head.append(lockButton("bundle"));
                packages.set(current.bundle_id, current);
            }
            area.append(head);
            const select = node("select");
            select.id = "bundle";
            select.setAttribute("aria-label", "整体切换套餐或联票");
            if (!bundle) select.append(new Option("独立购买 · 查看整组报价", ""));
            for (const [id, c] of packages) {
                const opt = new Option(join([packageName(meta.get(c).bundle), id, titleOf(c),
                    priceLabel(c) + " " + amount(c)]), id);
                opt.dataset.id = c.id;
                opt.selected = c === current;
                select.append(opt);
            }
            select.disabled = Boolean(locks.bundle || select.options.length < 2);
            select.onchange = () => choose(ids.get(select.selectedOptions[0].dataset.id));
            area.append(select);
            if (bundle) {
                productCharges(area, "往返");
                note(area, join([quoteInfo(bundle.quote), bundle.quote.terms]));
                note(area, bundle.stay_id ? "套餐含往返和住宿，只能整体更换。" : "联票含去返两程。换单程前请先解除整组。");
                const alt = separate.find(c => c.out_id === current.out_id && c.back_id === current.back_id
                    && c.stay_id === current.stay_id) || separate.find(c => c.stay_id === current.stay_id) || separate[0];
                const release = button("解除整组，改用独立报价", () => choose(alt));
                release.id = "release-bundle";
                release.disabled = !alt;
                area.append(release);
                note(area, alt ? "将切换至 " + titleOf(alt) + " · " + amount(alt)
                    : locks.bundle ? "请先解除整组锁定。" : "没有符合筛选的独立报价，无法拆分。");
            }
            list.append(area);
        }
        list.append(segment("out", out, bundle, options.out), segment("back", back, bundle, options.back),
            segment("stay", stay, bundle?.stay_id, options.stay));
    }
    function riskNotes(c) {
        const m = meta.get(c);
        const projection = ["complete", "estimated"].includes(m.original) ? null : c.budget;
        const warnings = [...new Set([...c.excluded, ...projection?.blocked || [], ...projection?.missing || [],
            ...c.missing, ...c.warnings, ...publicReasons(c)])];
        if (m.bundle?.differences.length && !warnings.some(t => t.includes("条件不同"))) {
            warnings.push("套餐差异 · " + m.bundle.differences.join("、"));
        }
        if (m.expiry <= now) warnings.unshift("报价已过期，仅供复盘，请重新查询。");
        if (data.legacy) warnings.unshift("缺返程，仅展示去程和住宿小计。");
        return warnings;
    }
    const inventory = new Map([...data.transports, ...data.stays].map(item => [item.quote.id, item]));
    function compare(sales) {
        const selected = new Set(sales.map(q => q.id));
        const pairs = $("pairs");
        pairs.replaceChildren();
        for (const pair of data.comparisons) {
            if (!selected.has(pair.left) && !selected.has(pair.right)) continue;
            const a = inventory.get(pair.left), b = inventory.get(pair.right);
            const expired = pair.expires_at && Date.parse(pair.expires_at) <= now;
            const block = div(null, "pair");
            const header = div(null, "heading");
            header.append(node("b", a.hotel ? join([a.hotel, a.room]) : join([route(a), station(a)])));
            if (expired) header.append(tag("报价已过期 · 仅供复盘", "warn"));
            else if (pair.delta_fen != null) header.append(tag("同款同权益 · 价差 " + money(pair.delta_fen)));
            else header.append(tag("差异或待核 · " + pair.differences.join("、"), "warn"));
            const sides = div(null, "sides");
            for (const [item, amount] of [[a,pair.left_fen],[b,pair.right_fen]]) {
                const q = item.quote, side = div(null, "vendor");
                const title = div(null, "heading");
                title.append(node("b", q.source), node("strong", amount == null ? "待核价" : money(amount)));
                side.append(title);
                note(side, "采集 " + date(q.observed_at,true));
                const coverage = [q.adults == null ? "人数待核实" : q.adults + " 人"];
                if (item.hotel) coverage.push(q.rooms == null ? "间数待核实" : q.rooms + " 间",
                    q.nights == null ? "晚数待核实" : q.nights + " 晚");
                note(side, "报价覆盖 " + join(coverage));
                if (item.hotel) {
                    note(side, room(item));
                    for (const line of roomInfo(item)) note(side, line);
                } else {
                    note(side, join([route(item), flightInfo(item)]));
                }
                note(side, join([q.terms || "退改待核实", yes(q.tax_included, "已含税", "另计税费"),
                    q.available == null ? "余量未知" : "余量 " + q.available]));
                if (amount == null && q.reference) note(side, "原报价 " + q.reference + " · 请核对范围");
                sides.append(side);
            }
            block.append(header, sides);
            pairs.append(block);
        }
        $("cross").hidden = !pairs.childElementCount;
    }
    function summary() {
        const c = current, m = meta.get(c), group = groupOf(c, now);
        for (const id of ["current", "itinerary", "bill", "share", "plot"]) $(id).dataset.id = c.id;
        $("current").dataset.group = group;
        $("current").dataset.partial = partial(c);
        $("mode").textContent = dataTier(data, c, group);
        $("rerun").hidden = group !== "expired" || data.demo;
        $("evidence").textContent = groups[group] + " · " + priceLabel(c);
        $("total").textContent = amount(c);
        const subtotals = reserve(c) ? scenarios(c) : join([
            partial(c) && c.budget?.subtotal_fen && "参考小计 " + money(c.budget.subtotal_fen),
            reference(c), c.known_fen > 0 && "已知小计 " + money(c.known_fen),
            c.estimated_fen > 0 && "估算 " + money(c.estimated_fen)]);
        $("subtotal").textContent = subtotals;
        $("budget-label").textContent = data.legacy ? "单程与住宿" :
            query.budget_fen == null ? "预算" : "预算 " + money(query.budget_fen);
        $("balance").textContent = budget(c);
        $("balance").className = query.budget_fen != null && price(c) > query.budget_fen ? "over" : "";
        $("delta").textContent = previous ? "较上次选择 " + difference(c, previous)
            : partial(c) ? "待核实费用见账单" : "含交通、住宿及接驳";
        $("duration-label").textContent = data.legacy ? "去程" : timingLabel();
        message("assumptions", reserve(c) ? c.budget.assumptions.join("。") : "", "notice");
        $("duration").textContent = minutes(data.legacy ? c.out_minutes : m.time);
        $("ticket-time").textContent = door() ? "含接驳及进出站" : "不含市内接驳及进出站";
        if (!data.legacy && m.out && m.back && !c.hotel_at && !c.home_at) {
            $("arrival").replaceChildren(div("去程到站 " + date(m.out.arrive_at)), div("返程到站 " + date(m.back.arrive_at)));
        } else
        $("arrival").replaceChildren(div("到店  " + date(c.hotel_at)), div("到家  " + date(c.home_at)));
        $("fresh").textContent = join([titleOf(c), group === "expired" && "已过期，仅供复盘",
            c.excluded[0] || (reserve(c) ? "参考价，非实收" : c.missing[0] || c.warnings[0]),
            isFinite(m.expiry) ? "有效至 " + date(m.expiry, true) : "未提供有效期"]);
        const risk = $("risk");
        risk.replaceChildren();
        const reasons = riskNotes(c);
        risk.className = c.excluded.length ? "alert danger" : reasons.length ? "alert" : "alert ok";
        risk.append(node("b", c.excluded.length ? "行程冲突 · 不可行" : reasons.length
            ? "出行提醒与待核实项" : "未发现已知冲突，出发前请复核"));
        for (const reason of reasons) note(risk, reason, "reason");
        const bill = $("charges");
        bill.replaceChildren();
        if (reference(c)) {
            const fares = div(null, "reference");
            fares.append(node("b", reference(c)));
            for (const line of [...c.reference_covered_items, ...c.reference_assumptions]) note(fares, line);
            bill.append(fares);
        }
        const lines = linesFor(c);
        for (const charge of lines) {
            const row = div(null, "charge");
            const label = div(charge.label);
            if (charge.estimated) label.append(tag("估算","warn"));
            row.append(label, node("b", charge.included ? "假设已含" : money(charge.amount_fen)));
            note(row, join([charge.source, charge.detail]));
            bill.append(row);
        }
        if (!lines.length) note(bill, "暂无已核实费用。");
        for (const missing of c.missing) note(bill, "待核实 · " + missing, "caution");
        for (const risk of travelRisks(c)) note(bill, risk, "caution");
        $("bill-sum").replaceChildren(div(subtotals, "hint"), node("b", priceLabel(c) + " " + amount(c)));
        compare(m.sales);
        checklist(reasons);
    }
    function checklist(reasons) {
        const c = current, m = meta.get(c);
        const lines = [data.one_way ? $("route").textContent + "\n" + $("trip").textContent
            : join([$("route").textContent, data.demo && "演示数据", $("trip").textContent]),
            "北京时间 UTC+8 · " + $("generated").textContent, groups[groupOf(c,now)] + " · " + titleOf(c),
            "逐人托运需求 " + query.bags_kg.join(" / ") + " kg",
            ...["out", "back"].map(key => {
                const t = m[key];
                const q = m.bundle?.quote || t?.quote;
                return names[key] + " " + join([route(t), station(t), !m.bundle && q?.source,
                    q?.id, t && flightInfo(t, m.bundle)]);
            }),
            "入住 " + query.checkin + " 至 " + query.checkout + " · " + room(m.stay),
            ...(m.stay ? roomInfo(m.stay, m.bundle) : []),
            "预计到店 " + date(c.hotel_at) + " · 预计到家 " + date(c.home_at),
            "门到门 · 去程 " + minutes(c.out_minutes) + " · 返程 " + minutes(c.back_minutes),
            priceLabel(c) + " " + amount(c) + " · " + budget(c), $("subtotal").textContent,
            "组合 " + c.id, timingLabel() + " " + minutes(m.time),
            reserve(c) ? c.budget.assumptions.join("。") : "",
            ...linesFor(c).map(ch => join([ch.label, ch.estimated && "估算", ch.included ? "假设已含" : money(ch.amount_fen), ch.detail, ch.source])),
            ...reasons, "请按以下条件重新核对税费、行李、余量、留房和退改条款。"];
        $("links").replaceChildren();
        for (const q of m.sales) {
            const level = {verified_deep_link: "商品详情", channel_entry: "渠道检索",
                manual_checklist: "复制清单手动核对"}[q.entry.tier];
            lines.push(join([quoteInfo(q), q.terms || "退改待核实", level, q.entry.login, q.link]));
            const entry = div(null, "verify");
            entry.dataset.tier = q.entry.tier;
            const label = q.source + " · " + level;
            if (q.link) {
                const item = [m.out, m.back, m.stay, m.bundle].find(x => x?.quote === q);
                entry.append(node("b", item.code || item.hotel || label), verification(item));
            } else entry.append(node("b", label));
            if (q.entry.login) entry.append(tag(q.entry.login, "warn"));
            $("links").append(entry);
        }
        $("checklist").value = lines.join("\n");
        if (!$("links").childElementCount) note($("links"), "没有可用直链，请复制清单后按班次和房型核对。");
    }
    let toastTimer;
    async function copy(field = "checklist") {
        const rerun = field === "rerun-command";
        try {
            await navigator.clipboard.writeText($(field).value);
            message("toast", rerun ? "已" + $("copy-rerun").textContent : "已复制当前行程核对清单", "");
            clearTimeout(toastTimer);
            toastTimer = setTimeout(() => $("toast").hidden = true, 2500);
        } catch {
            if (!rerun) $("check-details").open = true;
            $(field).focus();
            $(field).select();
            const hint = rerun ? $("rerun-hint") : $("check-details").querySelector("summary");
            hint.textContent = "浏览器限制了复制，请按 Ctrl+C 或长按复制";
        }
    }


    const pageSize = 6;
    function card(c, badges) {
        const m = meta.get(c), state = groupOf(c, now);
        const box = div(null, "candidate" + (c === current ? " chosen" : ""));
        box.dataset.id = c.id;
        const head = div(null, "heading");
        const tags = div(null, "badges");
        if (badges) for (const name of badges) {
            tags.append(tag(c.different_terms && name === "省钱" ? "总额最低" : name));
        }
        if (c === current) tags.append(tag("当前选择", "blue"));
        if (!badges && c !== current) tags.append(tag(groups[state], state === "excluded" ? "warn" : ""));
        if (m.bundle) tags.append(tag(packageName(m.bundle), "blue"));
        head.append(tags, node("b", join([priceLabel(c), amount(c)]), "price"));
        box.append(head, node("b", join([m.out && route(m.out), m.back && route(m.back)]) || "缺交通"));
        if (reference(c)) note(box, reference(c), "reference");
        if (!reserve(c) && c.reference_missing_items.length)
            note(box, "待核实 · " + c.reference_missing_items.join("、"), "caution");
        note(box, room(m.stay));
        note(box, m.sales.map(q => q.source + " / " + q.id).join(" · "));
        const timing = join([m.out && "去 " + date(m.out.depart_at), m.back && "返 " + date(m.back.depart_at)]);
        note(box, join([timing, timingLabel() + " " + minutes(m.time)]));
        if (reserve(c)) note(box, scenarios(c));
        const better = result.ranks[state]?.dominated.get(c);
        if (better && !differentTerms(c, better)) note(box, "同组可少花 " + money(price(c) - price(better))
            + "、少用 " + minutes(m.time - meta.get(better).time) + " · " + titleOf(better));
        const reasons = riskNotes(c).filter(r => !c.reference_missing_items.includes(r));
        const travel = travelRisks(c);
        if (travel.length) note(box, travel.join(" · "), "caution");
        note(box, reasons.filter(r => !travel.includes(r)).slice(0,2).join(" · "), "caution");
        const foot = div(null,"heading foot");
        const diff = difference(c, current);
        foot.append(node("span", diff ? "比当前 " + diff : budget(c), "hint"));
        const entire = current.bundle_id !== c.bundle_id && (current.bundle_id || c.bundle_id);
        const relax = result.nearest === c && !result.visible.has(c);
        const action = button(relax ? "取消预算筛选并选用" : c === current ? "已选择" : entire ? "整体换用" :
            (state === "complete" || state === "estimated" ? "选用方案" : "查看详情"), () => {
                if (relax) {
                    budgetMode = "";
                    update(true);
                }
                choose(c);
            });
        action.dataset.select = c.id;
        action.disabled = !relax && c === current;
        foot.append(action);
        box.append(foot);
        return box;
    }
    function recommendations() {
        const panel = $("recommendations");
        panel.replaceChildren();
        const best = result.best;
        $("recommend-label").textContent = best ? groups[groupOf(best.items[0],now)] + " · 同组比较" : "暂无可比方案";
        if (best) {
            if (result.nearest) note(panel, "当前口径没有预算内方案。以下为最接近的一组，" + budget(result.nearest), "caution");
            for (const [c, labels] of best.picks) panel.append(card(c, labels));
        } else {
            const reason = result.groups.excluded[0]?.excluded[0] || result.groups.pending[0]?.missing[0];
            note(panel, reason || (result.groups.expired.length ? "报价已过期，仅供复盘。"
                : "暂无符合条件且可以比较的组合，请核对筛选、缺项与来源状态。"));
        }
    }
    function list() {
        const tabs = $("tabs");
        tabs.replaceChildren();
        for (const [key, items] of Object.entries(result.groups)) {
            const tab = button(groups[key] + " " + items.length, () => {
                active = key; page = 0; list(); plot();
            });
            tab.dataset.group = key;
            tab.disabled = !items.length;
            tab.setAttribute("aria-pressed", key === active);
            tabs.append(tab);
        }
        const items = result.groups[active] || [];
        const pages = Math.ceil(items.length / pageSize);
        page = Math.min(page, Math.max(0, pages - 1));
        $("candidates").replaceChildren(...items.slice(page * pageSize, (page + 1) * pageSize)
            .map(c => card(c)));
        if (!items.length) note($("candidates"), "无匹配方案。请更改筛选或解除锁定。");
        $("page").hidden = pages < 2;
        $("page-number").textContent = (page + 1) + " / " + pages;
        $("prev").disabled = !page;
        $("next").disabled = page + 1 >= pages;
        $("count").textContent = budgetMode ? "此预算分类 " + result.visible.size + " 组"
            : "符合筛选 " + result.visible.size + " / " + ids.size;
    }
    const canvas = $("scatter");
    let points = [];
    function plot() {
        const ranked = result.ranks[active] || (result.visible.size ? result.best : null);
        const items = ranked?.items.filter(c => meta.get(c).time > 0) || [];
        points = [];
        canvas.hidden = $("legend").hidden = !items.length;
        $("plot-label").textContent = items.length ? join([timingLabel(), groups[groupOf(items[0], now)], items.length + " 组",
            !items.includes(current) && "当前选择不在本组"]) : "";
        $("frontier").textContent = items.length ? "绿线为当前筛选下的前沿，共 " + ranked.frontier.length +
            " 组。没有其他方案在费用与时间上都不差且至少一项更优。点击散点可选择整组方案。"
            : "缺少可比总额或双向耗时，暂不绘制散点。";
        canvas.dataset.frontier = ranked?.frontier.length || 0;
        canvas.dataset.count = items.length;
        canvas.dataset.id = items.includes(current) ? current.id : "";
        if (!items.length) return;
        const width = canvas.clientWidth, height = canvas.clientHeight;
        if (!width || !height) return;
        const ratio = Math.min(window.devicePixelRatio || 1, 2);
        canvas.width = width * ratio; canvas.height = height * ratio;
        const ctx = canvas.getContext("2d");
        ctx.scale(ratio, ratio);
        const left = 75, right = width - 24, top = 26, bottom = height - 38;
        const {low, high, fast, slow} = ranked;
        function pos(c) {
            const x = fast === slow ? .5 : (meta.get(c).time - fast) / (slow - fast);
            const y = low === high ? .5 : (price(c) - low) / (high - low);
            return {x: left + x * (right - left), y: bottom - y * (bottom - top), c};
        }
        ctx.font = "11px system-ui";
        ctx.fillStyle = "#506578";
        ctx.strokeStyle = "#dce6eb";
        for (let i = 0; i <= 4; i++) {
            const x = left + i * (right - left) / 4, y = bottom - i * (bottom - top) / 4;
            ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
            ctx.textAlign = "right";
            if (low !== high || i === 2) ctx.fillText(money(Math.round(low + i * (high - low) / 4)), left - 10, y + 4, left - 12);
            ctx.textAlign = "center";
            if (fast !== slow || i === 2) ctx.fillText(Math.round(fast + i * (slow-fast) / 4), x, bottom + 15);
        }
        ctx.fillText((door() ? "门到门" : "往返交通（不含市内接驳）") + " / 分钟", (left + right) / 2, height - 4);
        ctx.beginPath();
        for (const c of ranked.frontier) {
            const {x,y} = pos(c);
            ctx.lineTo(x, y);
        }
        ctx.strokeStyle = "#008269"; ctx.lineWidth = 2; ctx.stroke();
        ctx.fillStyle = "#367b9777";
        for (const c of items) {
            const point = pos(c), {x,y} = point;
            points.push(point);
            const {out,back} = meta.get(c);
            if (out.mode !== back.mode) {
                ctx.beginPath(); ctx.moveTo(x,y-5); ctx.lineTo(x+5,y); ctx.lineTo(x,y+5);
                ctx.lineTo(x-5,y); ctx.fill();
            } else if (out.mode === "rail") ctx.fillRect(x-3,y-3,6,6);
            else { ctx.beginPath(); ctx.arc(x,y,3.6,0,2*Math.PI); ctx.fill(); }
        }
        if (items.includes(current)) {
            const {x,y} = pos(current);
            ctx.beginPath(); ctx.arc(x,y,8,0,2*Math.PI);
            ctx.strokeStyle = "#184cba"; ctx.lineWidth = 3; ctx.stroke();
        }
        const featured = points.find(p => p.c === result.best?.items[0]);
        if (!featured) return;
        const {x,y} = featured;
        ctx.font = "bold 14px system-ui";
        ctx.fillStyle = "#006858"; ctx.fillText("★", x, y-11);
    }
    function nearest(event) {
        let chosen, min = 144;
        for (const point of points) {
            const d = (event.offsetX-point.x)**2 + (event.offsetY-point.y)**2;
            if (d < min) { chosen = point.c; min = d; }
        }
        return chosen;
    }
    canvas.onmousemove = event => {
        const c = nearest(event);
        canvas.title = c ? join([titleOf(c), amount(c), minutes(meta.get(c).time)]) : "";
    };
    canvas.onclick = event => {
        const c = nearest(event);
        if (c) choose(c);
    };
    function update(resetPage = false, weightOnly = false) {
        now = clock();
        const weight = Number($("weight").value);
        $("weight-value").textContent = "省时权重 " + Math.round(weight * 100) + "%";
        result = filter({out: $("filter-out").value, back: $("filter-back").value,
            daytime: $("daytime").checked, budget: budgetMode,
            scenario: $("scenario").value, strict: $("strict").checked, door: door(),
            refundable: $("refundable").checked}, locks, weight, now);
        for (const button of $("budgets").querySelectorAll("button")) {
            const key = button.dataset.budget;
            button.setAttribute("aria-pressed", key === budgetMode);
            if (!key) continue;
            button.querySelector("b").textContent = result.counts[key];
            button.hidden = key === "possible" && (low() || $("strict").checked);
        }
        const strict = $("strict").checked;
        $("scenario").disabled = strict;
        $("within-label").textContent = strict ? "已核实预算内" : low() ? "低口径预算内" : "按预留在预算内";
        $("budget-note").textContent = result.nearest ? "当前口径没有预算内方案，最接近的方案" + budget(result.nearest)
            : "总额等于预算也计入预算内。过期与不可行方案不参与预算比较。";
        const best = result.best?.items[0];
        $("coverage-count").textContent = "预计可比 " + result.comparable + " 组 · 已核实 " + result.verified + " 组";
        $("headline").textContent = best ? (result.nearest ? "最接近预算 · " : "本次推荐 · ") +
            titleOf(best) + " · " + amount(best) : strict ? "暂无已核实方案" : "暂无可比方案";
        const empty = strict && !result.visible.size;
        for (const id of ["itinerary", "bill", "share", "copy"]) $(id).hidden = empty;
        $("current").querySelector(".hero").hidden = $("fresh").parentElement.hidden = empty;
        if (empty) {
            $("mode").textContent = "仅看已核实";
            $("cross").hidden = true;
            $("checklist").value = "";
            $("rerun").hidden = true;
            $("assumptions").hidden = true;
        }
        if (best && result.visible.has(best) && !result.visible.has(current) &&
            (resetPage || groupOf(current, now) === "expired" || strict)) {
            current = best;
            previous = null;
        }
        if (resetPage || !result.groups[active]?.length) {
            const focus = result.visible.has(current) ? current : result.visible.has(best) ? best : null;
            active = focus ? groupOf(focus, now) : Object.keys(groups).find(key => result.groups[key].length);
            page = focus ? Math.floor(result.groups[active].indexOf(focus) / pageSize) : 0;
        }
        if (!weightOnly) {
            const labels = Object.keys(locks).map(key => names[key] + " " + locks[key]);
            let conflict = "";
            if (empty && result.nearest) conflict = "没有预算内的已核实组合，可选用最接近预算的一组。";
            else if (empty) conflict = "当前条件下没有已核实组合。取消「仅看已核实」可查看预计预算。";
            else if (!result.visible.size) conflict = labels.length
                ? "锁定冲突 · " + labels.join("、") + " 与当前筛选无匹配。已保留原选择。"
                : "当前筛选无匹配，已保留原选择。";
            else if (!result.visible.has(current)) conflict = "当前选择不符合筛选，已保留原方案。可主动选用其他匹配方案。";
            message("conflict", conflict);
            if (conflict) {
                for (const key of Object.keys(locks)) {
                    const b = button("解除" + names[key], () => toggle(key));
                    b.dataset.unlock = key;
                    $("conflict").append(b);
                }
                $("conflict").append(button("清除筛选", reset));
            }
            try { localStorage.setItem(storageKey, JSON.stringify({id: current.id, locks})); } catch {}
            if (!empty) {
                summary();
                itinerary();
            }
        }
        recommendations();
        list();
        plot();
    }
    function reset() {
        $("filter-out").value = $("filter-back").value = "";
        budgetMode = "";
        locks = {};
        previous = null;
        $("scenario").value = "main";
        $("time-basis").value = "transport";
        $("weight").value = query.time_weight;
        current = ids.get(data.selected_id) || data.combinations[0];
        for (const id of ["strict","daytime"]) $(id).checked = false;
        $("refundable").checked = !!query.refundable_only;
        update(true);
    }
    let timer;
    function refresh() {
        clearTimeout(timer);
        update();
        let next = Infinity;
        for (const {expiry} of meta.values()) if (expiry > now) next = Math.min(next, expiry);
        for (const stay of data.stays) {
            const expiry = Date.parse(stay.cancel_by);
            if (expiry > now) next = Math.min(next, expiry);
        }
        for (const pair of data.comparisons) {
            const expiry = Date.parse(pair.expires_at);
            if (expiry > now) next = Math.min(next, expiry);
        }
        if (Number.isFinite(next)) timer = setTimeout(refresh, Math.min(2147483647, next - now + 1));
    }
    setup();
    $("refundable").disabled = $("refundable").checked = !!query.refundable_only;
    $("copy-rerun").onclick = () => copy("rerun-command");
    if (!current) return;
    $("copy").onclick = $("copy-again").onclick = () => copy();
    for (const button of $("budgets").querySelectorAll("button")) {
        button.onclick = () => { budgetMode = button.dataset.budget; update(true); };
    }
    for (const id of ["strict", "scenario", "time-basis"]) {
        $(id).onchange = () => {
            budgetMode = "";
            update(true);
        };
    }
    $("prev").onclick = () => { page--; list(); };
    $("next").onclick = () => { page++; list(); };
    $("reset").onclick = reset;
    $("unlock").onclick = () => { locks = {}; update(true); };
    $("weight").oninput = () => update(false, true);
    for (const id of ["filter-out","filter-back","refundable","daytime"]) {
        $(id).onchange = () => update(true);
    }
    window.addEventListener("resize", plot);
    window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
    refresh();
})();
