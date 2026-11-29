#!/usr/bin/env node
/** Regresi Girls' Frontline Live2D: packages, updater, API, dan render UI. */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const ASSETS = path.join(ROOT, "assets", "gfl-live2d");
const THUMBS = path.join(ROOT, "public", "thumbs", "gfl-live2d");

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

(async () => {
    const dirs = fs.readdirSync(ASSETS, { withFileTypes: true }).filter((d) => d.isDirectory());
    ok("506 folder model Live2D", dirs.length === 506, String(dirs.length));
    ok("satu moc3 per folder", dirs.every((d) =>
        fs.readdirSync(path.join(ASSETS, d.name)).filter((f) => f.endsWith(".moc3")).length === 1));
    const names = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "gfl-live2d-names.json"), "utf8"));
    const fam = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "gfl-live2d-family.json"), "utf8"));
    ok("nama + family lengkap", Object.keys(names).length === 506 &&
        fam.families.length >= 100, `${Object.keys(names).length} nama, ${fam.families.length} family`);
    ok("contoh nama asli", /UMP9/.test(names["tdoll-101-base-2106-damaged"]?.name || "") &&
        /Warrior Fairy/.test(names["fairy-1-form1"]?.name || ""));

    const man = JSON.parse(fs.readFileSync(path.join(THUMBS, "_manifest.json"), "utf8"));
    ok("manifest thumbnail 506", Object.keys(man).length === 506 &&
        Object.values(man).every((f) => fs.existsSync(path.join(THUMBS, path.basename(f)))));

    const chk = await fetch(`${BASE}/api/update/gfl-live2d?mode=check`, { headers: AUTH }).then((r) => r.json());
    ok("updater --check ok", chk.ok === true && !!chk.assetHead && !!chk.metaHead,
        String(chk.error || chk.message || ""));
    ok("updater tidak menandai update setelah install", chk.hasUpdate === false,
        String(chk.hasUpdate));

    const models = (await fetch(`${BASE}/api/models`, { headers: AUTH }).then((r) => r.json())).models || [];
    const gfl = models.filter((m) => m.game === "gfl-live2d");
    ok("API 506 model gfl-live2d", gfl.length === 506 &&
        gfl.every((m) => m.format === "live2d" && !!m.skeletonFile), String(gfl.length));
    const apiThumb = (await fetch(`${BASE}/api/thumbnails`, { headers: AUTH }).then((r) => r.json())).thumbs || {};
    ok("/api/thumbnails memuat GFL", Object.keys(apiThumb).filter((k) => k.startsWith("gfl-live2d/")).length === 506,
        String(Object.keys(apiThumb).filter((k) => k.startsWith("gfl-live2d/")).length));

    // --- UI nyata ----------------------------------------------------------
    const browser = await chromium.launch({ args: ["--no-sandbox"] });
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    await ctx.addCookies([{ name: "spine_auth", value: token(), domain: "127.0.0.1", path: "/" }]);
    const page = await ctx.newPage();
    page.setDefaultTimeout(90000);
    const errors = [], missing = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    page.on("console", (m) => m.type() === "error" && errors.push("console: " + m.text()));
    page.on("response", (r) => {
        if (r.status() >= 400 && /\.(png|webp|moc3|motion3\.json)(\?|$)/.test(r.url()))
            missing.push(`${r.status()} ${r.url()}`);
    });
    // family UMP9 root yang benar-benar tampil sebagai kartu di grid.
    const wanted = "gfl-live2d/tdoll-101-base-2106-damaged";
    await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
    await page.waitForSelector('#game-list .game[data-key="gfl-live2d"]', { state: "visible" });
    await page.locator('#game-list .game[data-key="gfl-live2d"]').click();
    await page.waitForSelector("#model-list li > button:not(.model-fav), #model-list .gcard", { state: "visible" });
    await page.fill("#search", "UMP9 MOD");
    await page.locator(`#model-list [data-id="${wanted}"]`).first().waitFor({ state: "visible", timeout: 30000 });
    await page.locator(`#model-list [data-id="${wanted}"]`).first().click({ timeout: 60000 });
    await page.waitForFunction((id) =>
        window.spineStage?.model?.id === id && !!window.spineStage?.spine,
        wanted, { timeout: 90000 });
    const st = await page.evaluate(() => ({
        id: window.spineStage.model?.id,
        anims: document.querySelectorAll("#anim-select option").length,
        canvas: !!document.querySelector("#canvas-wrap canvas"),
    }));
    ok("render UI GFL Live2D", st.id === wanted && st.anims > 0 && st.canvas, JSON.stringify(st));
    const shot = "/tmp/gfl-live2d-check.png";
    await page.screenshot({ path: shot });
    ok("screenshot UI ada", fs.statSync(shot).size > 10000,
        `${fs.statSync(shot).size} byte`);
    ok("tidak ada aset 404", missing.length === 0, missing.slice(0, 3).join(" | "));
    ok("tidak ada JS error", errors.length === 0, errors.slice(0, 2).join(" | "));
    await browser.close();
    console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "GFL Live2D ok"}`);
    process.exit(failed.length ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
