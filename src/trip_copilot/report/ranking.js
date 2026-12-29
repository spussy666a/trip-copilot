"use strict";

function dataTier(data, c, group) {
    if (data.legacy) return "演示样例 · 缺返程";
    if (data.demo) return "演示样例";
    if (group === "expired") return "历史过期";
    return group === "complete" && c.price_display_state === "verified" ? "已核实报价" : "候选参考";
}

// The browser reorders existing combinations only. No itinerary or charge is built here.
function comparisonIndex(data) {
    const offers = new Map([...data.transports, ...data.stays, ...data.bundles]
        .map(item => [item.quote.id, item]));
    const ids = new Map(data.combinations.map(c => [c.id, c]));
    const meta = new Map();

    function isLate(t) {
        if (!t) return false;
        const local = ts => new Date(Date.parse(ts) + 8 * 3600000).toISOString();
        const arrival = local(t.arrive_at);
        const hour = Number(arrival.slice(11, 13));
        return hour >= 23 || hour < 6 || arrival.slice(0, 10) !== local(t.depart_at).slice(0, 10);
    }
    const late = new Set(data.transports.filter(isLate).map(t => t.quote.id));
    for (const c of data.combinations) {
        const out = offers.get(c.out_id), back = offers.get(c.back_id);
        const stay = offers.get(c.stay_id), bundle = offers.get(c.bundle_id);
        // A bundle has its own quote and expiry. Its covered components are descriptive.
        const sales = (bundle ? [bundle, bundle.stay_id ? null : stay] : [out, back, stay])
            .filter(Boolean).map(item => item.quote);
        const expiry = Math.min(Infinity, ...[c.expires_at, ...sales.map(q => q.expires_at)]
            .filter(Boolean).map(Date.parse));
        const time = c.out_minutes == null || c.back_minutes == null ? null
            : c.out_minutes + c.back_minutes;
        let group = c.group;
        if (c.excluded.length) group = "excluded";
        else if (group !== "excluded" && (data.legacy || time == null || c.total_fen == null ||
                    c.missing.length || !out || !back || !stay)) group = "pending";
        meta.set(c, {out, back, stay, bundle, sales, expiry, time, door: time, group, original: group, price: c.total_fen,
            late: late.has(c.out_id) || late.has(c.back_id)});
    }
    function groupOf(c, now) {
        const m = meta.get(c);
        return m.expiry <= now ? "expired" : m.group;
    }
    function allowed(c, filters, locks, now) {
        const m = meta.get(c);
        // A locked independent ticket is not interchangeable with its bundled equivalent.
        return (!locks.out || (!m.bundle && c.out_id === locks.out))
            && (!locks.back || (!m.bundle && c.back_id === locks.back))
            && (!locks.stay || (!m.bundle?.stay_id && c.stay_id === locks.stay))
            && (!locks.bundle || c.bundle_id === locks.bundle)
            && (!filters.out || m.out?.mode === filters.out)
            && (!filters.back || m.back?.mode === filters.back)
            && (!filters.daytime || !m.late)
            && (!(data.query.refundable_only || filters.refundable) ||
                (!m.bundle?.stay_id && m.stay?.refundable === true && !m.stay.cancellation_conflict &&
                 (!m.stay.cancel_by || Date.parse(m.stay.cancel_by) > now)));
    }
    function budgetGroup(c, group) {
        const limit = data.query.budget_fen;
        if (group === "expired" || data.legacy || limit == null) return null;
        if (c.known_fen > limit) return "over";
        if (c.price_display_state === "verified" && c.balance_fen != null)
            return c.balance_fen < 0 ? "over" : "within";
        if (c.price_display_state === "reference_only" && c.reference_subtotal_fen != null)
            return c.reference_subtotal_fen < limit ? "reference" : "referenceHigh";
        if (c.price_display_state === "estimated") return "estimated";
        return "unknown";
    }
    const price = c => meta.get(c).price;
    const duration = c => meta.get(c).time ?? Infinity;
    function compare(a, b) {
        return a.warnings.length - b.warnings.length || price(a) - price(b)
            || duration(a) - duration(b) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
    }
    function rank(items, weight) {
        if (!items.length) return null;
        const ordered = items.slice().sort((a,b) => price(a) - price(b) || duration(a) - duration(b) || compare(a,b));
        const timed = ordered.filter(c => Number.isFinite(duration(c)));
        const cheapest = items.reduce((a,b) => (price(a) - price(b) || compare(a,b)) <= 0 ? a : b);
        const quickest = timed.reduce((a,b) => !a || (duration(b) - duration(a) || compare(b,a)) < 0 ? b : a, null);
        const frontier = [], dominated = new Map();
        let slow = 0;
        for (const c of timed) {
            slow = Math.max(slow, duration(c));
            const last = frontier.at(-1);
            if (!last || duration(c) < duration(last) ||
                    (duration(c) === duration(last) && price(c) === price(last))) frontier.push(c);
            else dominated.set(c, last);
        }
        const low = price(cheapest), high = price(ordered.at(-1)), fast = quickest ? duration(quickest) : null;
        const scores = new Map();
        for (const c of items) {
            const cost = (price(c) - low) / (high - low || 1);
            const score = timed.length !== items.length ? cost :
                (1 - weight) * cost + weight * ((duration(c) - fast) / (slow - fast || 1));
            scores.set(c, Math.round(score * 1e12));
        }
        items.sort((a,b) => scores.get(a) - scores.get(b) || compare(a,b));
        const picks = new Map();
        for (const [c, name] of [[items[0], "综合推荐"], [cheapest, "省钱"], [quickest, "省时"]]) {
            if (!c) continue;
            if (!picks.has(c)) picks.set(c, []);
            picks.get(c).push(name);
        }
        return {items, frontier, dominated, picks, low, high, fast, slow};
    }
    function filter(filters, locks, weight, now) {
        const groups = {complete: [], estimated: [], budget: [], pending: [], excluded: [], expired: []};
        const visible = new Set();
        const counts = {within: 0, possible: 0, reference: 0, over: 0, unknown: 0, estimated: 0, referenceHigh: 0};
        const mode = filters.budget || (filters.within ? "within" : "");
        const limit = data.query.budget_fen;
        let comparable = 0, verified = 0, closest;
        const scenario = filters.scenario;
        for (const c of data.combinations) {
            const m = meta.get(c), b = c.budget;
            m.group = m.original;
            m.time = scenario && !filters.door && b ? b.transport_minutes : m.door;
            m.price = c.total_fen;
            m.reserve = false;
            // A verified total never depends on reserve pricing. Preserve the historical
            // projection on expiry; groupOf excludes it from picks, filters and charts.
            if (scenario && !data.legacy && b && m.original !== "complete") {
                if (b.main_fen != null && !c.excluded.length && m.out && m.back && m.stay) {
                    if (m.group === "pending") m.group = "budget";
                    if (c.total_fen == null) {
                        m.reserve = true;
                        m.price = scenario === "low" ? b.low_fen : b.main_fen;
                    }
                } else if (m.group !== "excluded") {
                    m.group = "pending";
                    m.price = null;
                }
            }
            if (!allowed(c, filters, locks, now)) continue;
            const group = groupOf(c, now);
            const eligible = ["complete", "estimated", "budget"].includes(group) && price(c) != null;
            if (eligible) comparable++;
            if (group === "complete") verified++;
            if (filters.strict && group !== "complete") continue;
            let category = budgetGroup(c, group);
            if (scenario && !data.legacy && limit != null) {
                category = !eligible ? (group === "pending" ? "unknown" : null)
                    : price(c) <= limit ? "within" : m.reserve && b.low_fen <= limit ? "possible" : "over";
                if (eligible && price(c) > limit && (!closest ||
                    (price(c) - price(closest) || compare(c, closest)) < 0)) closest = c;
            }
            if (category) counts[category]++;
            if (mode && mode !== category) continue;
            groups[group].push(c);
            visible.add(c);
        }
        const rankedGroups = ["complete", "estimated", "budget"];
        const ranks = Object.fromEntries(rankedGroups.map(k => [k, rank(groups[k], weight)]));
        let best = ranks.complete || ranks.estimated || ranks.budget;
        let nearest = null;
        if (scenario && limit != null && (!mode || mode === "within")) {
            const within = rankedGroups.map(k => groups[k].filter(c => price(c) <= limit)).find(g => g.length);
            if (within) best = rank(within, weight);
            else if (closest) {
                nearest = closest;
                best = rank([closest], weight);
                best.picks.set(closest, ["最接近预算"]);
            }
        }
        return {groups, ranks, visible, counts, best, comparable, verified, nearest};
    }
    return {meta, ids, offers, filter, groupOf, price};
}
