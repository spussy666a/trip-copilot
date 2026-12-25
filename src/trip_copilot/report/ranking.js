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
        meta.set(c, {out, back, stay, bundle, sales, expiry, time, group,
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
            && (!filters.refundable || (!m.bundle?.stay_id && m.stay?.refundable === true &&
                (!m.stay.cancel_by || Date.parse(m.stay.cancel_by) > now)));
    }
    function budgetGroup(c, group) {
        const limit = data.query.budget_fen;
        if (group === "expired" || data.legacy || limit == null) return null;
        if (c.known_fen > limit) return "over";
        if (group === "complete" && c.price_display_state === "verified" && c.balance_fen != null)
            return c.balance_fen < 0 ? "over" : "within";
        if (c.price_display_state === "reference_only" && c.reference_subtotal_fen != null)
            return c.reference_subtotal_fen < limit ? "reference" : "referenceHigh";
        if (c.price_display_state === "estimated") return "estimated";
        return "unknown";
    }
    function compare(a, b) {
        return a.warnings.length - b.warnings.length || a.total_fen - b.total_fen
            || meta.get(a).time - meta.get(b).time || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
    }
    function rank(items, weight) {
        if (!items.length) return null;
        const costOrder = items.slice().sort((a, b) => a.total_fen - b.total_fen ||
            meta.get(a).time - meta.get(b).time || compare(a,b));
        let cheapest = costOrder[0], quickest = costOrder[0], slow = 0;
        const frontier = [], dominated = new Map();
        for (const c of costOrder) {
            const t = meta.get(c).time;
            slow = Math.max(slow, t);
            if (c.total_fen === cheapest.total_fen && compare(c, cheapest) < 0) cheapest = c;
            if (t < meta.get(quickest).time || (t === meta.get(quickest).time &&
                    compare(c, quickest) < 0)) quickest = c;
            const last = frontier.at(-1);
            if (!last || t < meta.get(last).time ||
                    (t === meta.get(last).time && c.total_fen === last.total_fen)) frontier.push(c);
            else dominated.set(c, last);
        }
        const low = cheapest.total_fen, fast = meta.get(quickest).time;
        const range = costOrder.at(-1).total_fen - low || 1, span = slow - fast || 1;
        const scores = new Map();
        for (const c of items) {
            const score = (1 - weight) * ((c.total_fen - low) / range)
                + weight * ((meta.get(c).time - fast) / span);
            scores.set(c, Math.round(score * 1e12));
        }
        items.sort((a,b) => scores.get(a) - scores.get(b) || compare(a,b));
        const picks = new Map();
        for (const [c, name] of [[items[0], "综合推荐"], [cheapest, "省钱"], [quickest, "省时"]]) {
            if (!picks.has(c)) picks.set(c, []);
            picks.get(c).push(name);
        }
        return {items, frontier, dominated, picks, low, high: costOrder.at(-1).total_fen, fast, slow};
    }
    function filter(filters, locks, weight, now) {
        const groups = {complete: [], estimated: [], pending: [], excluded: [], expired: []};
        const visible = new Set();
        const counts = {within: 0, reference: 0, over: 0, unknown: 0, estimated: 0, referenceHigh: 0};
        const mode = filters.budget || (filters.within ? "within" : "");
        for (const c of data.combinations) {
            if (!allowed(c, filters, locks, now)) continue;
            const group = groupOf(c, now);
            const category = budgetGroup(c, group);
            if (category) counts[category]++;
            if (mode && mode !== category) continue;
            groups[group].push(c);
            visible.add(c);
        }
        const ranks = {complete: rank(groups.complete, weight), estimated: rank(groups.estimated, weight)};
        return {groups, ranks, visible, counts, best: ranks.complete || ranks.estimated};
    }
    return {meta, ids, offers, filter, groupOf};
}
