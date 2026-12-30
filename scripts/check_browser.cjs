// Optional acceptance runner for synthetic reports only. Launch from the project root.
const {chromium} = require("playwright-core");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const {pathToFileURL} = require("node:url");

async function inspect() {
    const folder = path.resolve("outputs/evidence");
    fs.mkdirSync(folder, {recursive: true});
    const browser = await chromium.launch({executablePath: process.env.CHROME_PATH,
        channel: process.env.CHROME_PATH ? undefined : "chrome", headless: true,
        args: ["--disable-background-networking", "--disable-sync"]});
    const viewport = {width: 1440, height: 1000};
    const context = await browser.newContext({viewport, offline: true, timezoneId: "Asia/Shanghai",
        locale: "zh-CN", serviceWorkers: "block"});
    const page = await context.newPage();
    const network = [], errors = [];
    page.setDefaultTimeout(12000);
    page.on("request", r => { if (!r.url().startsWith("file:")) network.push(r.url().split(":")[0]); });
    page.on("pageerror", e => errors.push(e.message));
    page.on("console", m => { if (m.type() === "error") errors.push(m.text().slice(0,200)); });
    const snap = async (name, fullPage = false) =>
        page.screenshot({path: path.join(folder, name + ".png"), fullPage});
    const open = async p => {
        await page.goto(pathToFileURL(path.resolve(p)).href);
        await page.waitForTimeout(100);
    };
    const load = name => open("outputs/review/" + name + ".html");
    const text = selector => page.locator(selector).innerText();
    const state = () => page.evaluate(() => {
        const ids = ["current", "itinerary", "bill", "share", "plot", "scatter"]
            .map(k => document.getElementById(k).dataset.id);
        const {combinations} = window.__TRIP_DATA__;
        return {ids, group: document.getElementById("current").dataset.group,
            selected: combinations.find(c => c.id === ids[0]), count: combinations.length};
    });
    const weight = value => page.locator("#weight").evaluate((el,v) => {
        el.value = v;
        el.dispatchEvent(new Event("input", {bubbles:true}));
    }, value);
    let session, frame = 0;
    async function record() {
        if (!process.env.RECORD) return;
        fs.mkdirSync(path.join(folder,"frames"), {recursive: true});
        session = await context.newCDPSession(page);
        session.on("Page.screencastFrame", ({data, sessionId}) => {
            session.send("Page.screencastFrameAck", {sessionId}).catch(()=>{});
            fs.writeFileSync(path.join(folder,"frames",String(++frame).padStart(5,"0")+".jpg"),
                Buffer.from(data,"base64"));
        });
        await session.send("Page.startScreencast", {format:"jpeg", quality:82, everyNthFrame:1});
    }
    console.log("Chrome", browser.version(), viewport, "offline");
    try {
        await record();
        await open("docs/demo/workbench-preview.html");
        assert.match(await text("#kpi-total-price"), /2,?340/);
        await snap("A-01-old");
        for (const v of [0,100]) {
            await page.locator("#weight-slider").evaluate((el,v) => {
                el.value=v;
                el.dispatchEvent(new Event("input",{bubbles:true}));
            },v);
            const id = await page.locator("[data-transport-id]").first().getAttribute("data-transport-id");
            assert.equal(id, v ? "tr_mu5415" : "tr_g1974");
            await snap("B-01-old-"+v);
        }
        await page.click("#btn-try-trap");
        await page.waitForTimeout(650);
        assert.match(await text("#conflict-count-badge"), /2/);
        await snap("D-01-old");
        await load("legacy");
        assert.equal((await state()).count,20);
        assert.match(await text("#mode"), /缺返程/);
        await snap("A-01");
        for (const w of [0,1]) await weight(w);
        assert.match(await text("#current"), /小计/);
        assert.equal(await text("#total"), "¥2,180");
        assert.match(await text("#evidence"), /旧版去程小计.*含住宿/);
        const legacyPrice = await page.locator(".candidate .price").first().innerText();
        assert.match(legacyPrice, /旧版去程小计.*含住宿.*¥2,180/);
        assert.doesNotMatch(legacyPrice, /往返总价|全团总价|¥0/);
        assert.doesNotMatch(await text("#balance"), /¥/);
        assert.equal(await page.locator("#budgets").isVisible(), false);
        assert.equal(await page.locator("#scatter").getAttribute("data-count"), "0");
        await snap("B-01");
        await page.locator(".candidate").first().scrollIntoViewIfNeeded();
        await snap("B-01-cards");
        for (const [name,code,group,pattern] of [
            ["base","B-02","estimated",/3,520/],["missing","B-03","pending",/2,200/],
            ["over","B-04","estimated",/4,120/],["package","B-05","estimated",/3,220/],
            ["package-diff","B-06","estimated",/3,220/],["late","B-07","excluded",/02:25/],
            ["late-unknown","B-07-unknown","pending"],["stock","C-03-stock","excluded"],
            ["unknown","C-03","pending"],["expired","D-03","expired"],["different","D-04","pending"],
            ["no-train","D-05","excluded"],["no-transfer","D-06","pending"],
            ["monday","D-07","estimated",/01-11/],["deadline","A-06","excluded"],
            ["safe","D-08","estimated"],["timeout","D-09","estimated"]
        ]) {
            await load(name);
            const {ids,group: actual,selected} = await state();
            console.log(name,ids[0],actual, await text("#total"),await text("#balance"));
            assert.equal(actual,group);
            assert.ok(ids.slice(0,5).every(id => id === selected.id));
            if(pattern) assert.match(await text("#current"),pattern);
            if(name === "base") {
                assert.match(await text("#balance"), /480/);
                await page.locator("#query-summary").click();
                await snap("A-02");
                await page.locator("#query-summary").click();
                await snap("D-01");
            }
            if(name === "missing") assert.doesNotMatch(await text("#balance"), /余/);
            if(name === "package-diff") assert.doesNotMatch(await text("#risk"),/同款节省/);
            if(name === "monday") await snap("A-05");
            if(name === "expired") {
                await page.reload();
                assert.equal((await state()).group,"expired");
            }
            await snap(code,true);
        }
        for(const code of ["A-03","A-04","A-07","A-08","A-09","A-10",
            "C-01","C-02","C-04","C-05","C-06","C-07","C-08","C-09"]) {
            await load(code);
            await snap(code,true);
        }
        await interact({page, state, load, weight, snap, text});
        if(session) await session.send("Page.stopScreencast");
        console.log("frames", frame);
        await page.setViewportSize({width:390,height:844});
        await load("weekend");
        await snap("mobile",true);
        assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
        await page.setViewportSize(viewport);
        await open("outputs/perf/4000.html");
        assert.equal((await state()).count,4000);
        const times = await page.evaluate(async () => {
            const el = document.getElementById("weight"), samples = [];
            for(let i=0; i<50; ++i) {
                const t = performance.now();
                el.value = (i*37%101)/100;
                el.dispatchEvent(new Event("input",{bubbles:true}));
                await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
                samples.push(+(performance.now()-t).toFixed(2));
            }
            return samples;
        });
        const p95 = times.slice().sort((a,b)=>a-b)[47];
        console.log("4000 options / 50 updates ms",JSON.stringify(times),"p95",p95);
        await snap("perf");
        assert.ok(p95<=150,"Reorder p95 exceeded 150 ms");
    } finally {
        console.log({network,errors});
        await browser.close();
        assert.deepEqual(network,[]);
        assert.deepEqual(errors,[]);
    }
}
async function interact({page,state,load,weight,snap,text}) {
    await load("weekend");
    const start = await state();
    assert.equal(start.count,31);
    assert.equal(start.selected.bundle_id,null);
    await snap("weekend");
    for(const key of ["back","stay"]) await page.click("#lock-"+key);
    for(const w of [0,1,0.35]) await weight(w);
    assert.equal((await state()).ids[0],start.ids[0]);
    await snap("B-08",true);
    await page.selectOption("#filter-back","rail");
    assert.match(await text("#conflict"),/锁定冲突/);
    assert.equal((await state()).ids[0],start.ids[0]);
    await snap("B-09");
    await page.click('[data-unlock="back"]');
    assert.equal((await state()).ids[0],start.ids[0]);
    await page.click("#reset");
    await page.click("#unlock");
    const change = (key,id) => page.selectOption('[data-part="'+key+'"] select',id);
    await change("back","back2");
    await change("out","out1");
    const mixed = await state();
    console.log("mixed",mixed.ids,mixed.selected.total_fen);
    assert.ok(mixed.ids.every(id=>id==="out1|back2|stay1|"));
    await snap("B-10",true);
    await page.click("#lock-out");
    await page.selectOption("#filter-back","rail");
    await weight(0.1);
    assert.equal((await state()).ids[0],mixed.ids[0]);
    await snap("D-02");
    await page.click("#reset");
    await page.click("#unlock");
    await change("stay","stay2");
    assert.equal((await state()).selected.stay_id,"stay2");
    await weight(1);
    await change("stay","stay1");
    await page.selectOption("#bundle","through");
    await page.click("#lock-bundle");
    assert.equal((await state()).selected.bundle_id,"through");
    assert.equal((await state()).selected.total_fen,352000);
    await snap("B-10-through",true);
    assert.equal(await page.locator("#lock-out,#lock-back").count(),0);
    await page.click("#unlock");
    await page.click("#release-bundle");
    assert.equal((await state()).selected.bundle_id,null);
    await page.selectOption("#bundle","package");
    assert.equal((await state()).selected.total_fen,322000);
    await page.click("#lock-bundle");
    assert.ok(await page.isDisabled("#release-bundle"));
    await page.click("#unlock");
    await page.click("#release-bundle");
    assert.equal((await state()).selected.bundle_id,null);
    await snap("B-05-release",true);
}
inspect().catch(e=>{ console.error(e); process.exitCode=1; });
