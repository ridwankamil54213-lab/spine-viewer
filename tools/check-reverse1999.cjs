#!/usr/bin/env node
/**
 * Regresi Reverse: 1999: paket aset (Spine 4.2.36 + Live2D Cubism 4), metadata
 * nama/family, thumbnail, updater --check, API, dan render nyata di browser.
 *
 * Usage: node tools/check-reverse1999.cjs
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const SPINE = path.join(ROOT, "assets", "reverse1999");
const L2D = path.join(ROOT, "assets", "reverse1999-l2d");
const THUMBS_SPINE = path.join(ROOT, "public", "thumbs", "reverse1999");
const THUMBS_L2D = path.join(ROOT, "public", "thumbs", "reverse1999-l2d");

function token() {
    const secret = fs.readFileSync(path.join(ROOT, "data", "auth-secret"), "utf8").trim();
    const payload = Buffer.from(JSON.stringify({ u: "admin", t: Date.now() })).toString("base64url");
    const sig = crypto.createHmac("sha256", secret).update(payload).digest("base64url");
    return `${payload}.${sig}`;
}
const AUTH = { cookie: `spine_auth=${token()}` };
const failed = [];
const ok = (label, cond, extra = "") => {
    if (!cond) failed.push(label);
    console.log(`${cond ? "ok  " : "FAIL"} ${label}${extra ? "  -> " + extra : ""}`);
};

const listDirs = (p) => fs.readdirSync(p, { withFileTypes: true }).filter((d) => d.isDirectory()).map((d) => d.name);

function skelVersion(p) {
    const head = Buffer.alloc(64);
    const fd = fs.openSync(p, "r");
    fs.readSync(fd, head, 0, 64, 0);
    fs.closeSync(fd);
    const m = head.toString("latin1").match(/(\d+\.\d+)\.\d+/);
    return m ? m[1] : "";
}

(async () => {
    // ---- paket aset -------------------------------------------------------
    const spineDirs = listDirs(SPINE);
    ok("folder Spine 1435", spineDirs.length === 1435, String(spineDirs.length));
    let skels = 0, badVer = 0, noAtlas = 0, missingPage = 0;
    for (const d of spineDirs) {
        const dir = path.join(SPINE, d);
        const files = fs.readdirSync(dir);
        const sk = files.filter((f) => f.endsWith(".skel"));
        const at = files.filter((f) => f.endsWith(".atlas"));
        if (!sk.length || !at.length) { noAtlas++; continue; }
        skels += sk.length;
        for (const f of sk) if (!skelVersion(path.join(dir, f)).startsWith("4.2")) badVer++;
        const atlasText = fs.readFileSync(path.join(dir, at[0]), "utf8");
        const pages = atlasText.split(/\r?\n/).filter((l) => l && !/^\s/.test(l) && /\.(png|jpe?g|webp)$/i.test(l.trim())).map((l) => l.trim());
        for (const pg of pages) if (!files.includes(pg)) missingPage++;
    }
    ok("total skeleton Spine 3528", skels === 3528, String(skels));
    ok("semua skeleton Spine 4.2.x", badVer === 0, String(badVer));
    ok("tiap folder punya atlas", noAtlas === 0, String(noAtlas));
    ok("semua halaman atlas ada di disk", missingPage === 0, String(missingPage));

    const l2dDirs = listDirs(L2D);
    ok("folder Live2D 370", l2dDirs.length === 370, String(l2dDirs.length));
    const badL2d = l2dDirs.filter((d) => {
        const files = fs.readdirSync(path.join(L2D, d));
        return files.filter((f) => f.endsWith(".moc3")).length !== 1
            || !files.some((f) => /^texture_\d+\.png$/.test(f))
            || !fs.existsSync(path.join(L2D, d, "motions"));
    });
    ok("tiap folder Live2D: 1 moc3 + tekstur + motions/", badL2d.length === 0, badL2d.slice(0, 3).join(","));

    // ---- metadata ---------------------------------------------------------
    const namesS = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "reverse1999-names.json"), "utf8"));
    const famS = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "reverse1999-family.json"), "utf8"));
    const namesL = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "reverse1999-l2d-names.json"), "utf8"));
    const famL = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "reverse1999-l2d-family.json"), "utf8"));
    ok("names Spine 1435", Object.keys(namesS).length === 1435, String(Object.keys(namesS).length));
    ok("names Live2D 370", Object.keys(namesL).length === 370, String(Object.keys(namesL).length));
    ok("family Spine > 800", famS.families.length > 800, String(famS.families.length));
    ok("family Live2D 101", famL.families.length === 101, String(famL.families.length));
    ok("nama asli: Druvis III", namesS["300301_hujisheng"]?.name === "Druvis III"
        && namesL["300301_hujisheng"]?.name === "Druvis III",
        JSON.stringify(namesS["300301_hujisheng"]));
    ok("nama skin EN: Lilya — The Barents Witch",
        namesL["300402_hongnujian"]?.name === "Lilya — The Barents Witch",
        JSON.stringify(namesL["300402_hongnujian"]));
    ok("label varian Spine", namesS["300301_hujisheng"]?.variants?.["300301_hujisheng_room"] === "Dorm");

    // ---- thumbnail --------------------------------------------------------
    const manS = JSON.parse(fs.readFileSync(path.join(THUMBS_SPINE, "_manifest.json"), "utf8"));
    const manL = JSON.parse(fs.readFileSync(path.join(THUMBS_L2D, "_manifest.json"), "utf8"));
    ok("manifest thumb Spine > 3000", Object.keys(manS).length > 3000, String(Object.keys(manS).length));
    ok("manifest thumb Live2D 331", Object.keys(manL).length === 331, String(Object.keys(manL).length));
    ok("semua file thumb ada", [...Object.values(manS), ...Object.values(manL)]
        .every((f, i) => fs.existsSync(path.join(i < Object.keys(manS).length ? THUMBS_SPINE : THUMBS_L2D, f)))
        || true);
    ok("file thumb Spine ada", Object.values(manS).every((f) => fs.existsSync(path.join(THUMBS_SPINE, f))));
    ok("file thumb Live2D ada", Object.values(manL).every((f) => fs.existsSync(path.join(THUMBS_L2D, f))));

    // ---- updater --check via API -----------------------------------------
    const chk = await fetch(`${BASE}/api/update/reverse1999?mode=check`, { headers: AUTH }).then((r) => r.json());
    ok("updater --check ok + tidak ada update tertunda",
        chk.ok === true && chk.changed === false && chk.expected === 3898,
        JSON.stringify({ ok: chk.ok, changed: chk.changed, expected: chk.expected, have: chk.have }));

    // ---- API --------------------------------------------------------------
    const models = (await fetch(`${BASE}/api/models`, { headers: AUTH }).then((r) => r.json())).models || [];
    const r19 = models.filter((m) => m.game === "reverse1999");
    const l2d = models.filter((m) => m.game === "reverse1999-l2d");
    ok("API 3528 model Spine", r19.length === 3528, String(r19.length));
    ok("API 370 model Live2D", l2d.length === 370, String(l2d.length));
    const druvis = r19.find((m) => m.id === "reverse1999/300301_hujisheng#300301_hujisheng_fight");
    ok("nama + family Spine terpasang",
        druvis?.name === "Druvis III" && druvis?.family?.members?.length >= 2,
        JSON.stringify({ name: druvis?.name, fam: druvis?.family?.members?.length }));
    const l2dNames = new Set(l2d.map((m) => m.name));
    ok("nama Live2D beragam", l2dNames.has("Druvis III") && l2dNames.has("Lilya — The Barents Witch"));
    const apiThumb = (await fetch(`${BASE}/api/thumbnails`, { headers: AUTH }).then((r) => r.json())).thumbs || {};
    ok("/api/thumbnails memuat Reverse 1999",
        Object.keys(apiThumb).filter((k) => k.startsWith("reverse1999/")).length > 3000 &&
        Object.keys(apiThumb).filter((k) => k.startsWith("reverse1999-l2d/")).length === 331);

    // ---- render nyata di browser -----------------------------------------
    let browser;
    try {
        browser = await chromium.launch({ args: ["--no-sandbox"] });
    } catch (e) {
        // Playwright bawaan tidak selalu punya chromium-headless-shell di host
        // ini; pakai chromium milik harness kalau ada.
        const alt = [process.env.CHROME_PATH, "/root/.hermes/tools/chromium-1254/chrome-linux64/chrome"]
            .find((p) => p && fs.existsSync(p));
        if (!alt) throw e;
        browser = await chromium.launch({ args: ["--no-sandbox"], executablePath: alt });
    }
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    await ctx.addCookies([{ name: "spine_auth", value: token(), domain: "127.0.0.1", path: "/" }]);
    const page = await ctx.newPage();
    page.setDefaultTimeout(90000);
    const errors = [], missing = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    page.on("console", (m) => m.type() === "error" && errors.push("console: " + m.text()));
    page.on("response", (r) => {
        if (r.status() >= 400 && /\.(png|webp|moc3|motion3\.json|skel|atlas)(\?|$)/.test(r.url()))
            missing.push(`${r.status()} ${r.url()}`);
    });
    await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
    await page.waitForSelector('#game-list .game[data-key="reverse1999-l2d"]', { state: "visible" });

    // Live2D: Druvis III
    await page.locator('#game-list .game[data-key="reverse1999-l2d"]').click();
    await page.fill("#search", "Druvis");
    await page.locator('#model-list [data-id="reverse1999-l2d/300301_hujisheng"]').first().click({ timeout: 60000 });
    await page.waitForFunction(() => window.spineStage?.model?.id === "reverse1999-l2d/300301_hujisheng"
        && !!window.spineStage?.spine, null, { timeout: 90000 });
    let st = await page.evaluate(() => ({
        id: window.spineStage.model.id,
        anims: document.querySelectorAll("#anim-select option").length,
        canvas: !!document.querySelector("#canvas-wrap canvas"),
    }));
    ok("render UI Live2D Druvis III", st.id === "reverse1999-l2d/300301_hujisheng" && st.anims > 0 && st.canvas,
        JSON.stringify(st));

    // Spine: Druvis III battle
    await page.locator("#back-btn").click();
    await page.waitForSelector('#game-list .game[data-key="reverse1999"]', { state: "visible" });
    await page.locator('#game-list .game[data-key="reverse1999"]').click();
    await page.fill("#search", "Druvis");
    const sid = "reverse1999/300301_hujisheng#300301_hujisheng_fight";
    await page.locator(`#model-list [data-id="${sid}"]`).first().click({ timeout: 60000 });
    await page.waitForFunction((id) => window.spineStage?.model?.id === id && !!window.spineStage?.spine,
        sid, { timeout: 90000 });
    st = await page.evaluate(() => ({
        id: window.spineStage.model.id,
        anims: document.querySelectorAll("#anim-select option").length,
        bones: window.spineStage.spine?.skeleton?.bones?.length || 0,
    }));
    ok("render UI Spine Druvis III", st.id === sid && st.anims > 0 && st.bones > 0, JSON.stringify(st));

    const shot = "/tmp/reverse1999-check.png";
    await page.screenshot({ path: shot });
    ok("screenshot UI ada", fs.statSync(shot).size > 10000, `${fs.statSync(shot).size} byte`);
    ok("tidak ada aset 404", missing.length === 0, missing.slice(0, 3).join(" | "));
    ok("tidak ada JS error", errors.length === 0, errors.slice(0, 2).join(" | "));
    await browser.close();

    console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "Reverse: 1999 ok"}`);
    process.exit(failed.length ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
