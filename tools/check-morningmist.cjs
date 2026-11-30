#!/usr/bin/env node
/** Regresi 猫语：邂逅晨雾: updater, API, thumbnail, dan render UI Live2D. */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const ASSETS = path.join(ROOT, "assets", "morningmist");
const THUMBS = path.join(ROOT, "public", "thumbs", "morningmist");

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
    ok("5 folder model Live2D", dirs.length === 5, String(dirs.length));
    ok("satu moc3 + tekstur per folder", dirs.every((d) => {
        const f = fs.readdirSync(path.join(ASSETS, d.name));
        return f.filter((x) => x.endsWith(".moc3")).length === 1 &&
               f.includes("model.model3.json") && f.some((x) => /^texture\d+\.png$/.test(x));
    }));
    const names = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "morningmist-names.json"), "utf8"));
    ok("nama lengkap", Object.keys(names).length === 5 &&
        /シーン/.test(names["scene-1-1"]?.name || ""), JSON.stringify(names["scene-1-1"]));
    const man = JSON.parse(fs.readFileSync(path.join(THUMBS, "_manifest.json"), "utf8"));
    ok("manifest thumbnail 5", Object.keys(man).length === 5 &&
        Object.values(man).every((f) => fs.existsSync(path.join(THUMBS, path.basename(f)))));

    const chk = await fetch(`${BASE}/api/update/morningmist?mode=check`, { headers: AUTH }).then((r) => r.json());
    ok("updater --check ok", chk.ok === true && !!chk.head, String(chk.error || chk.message || ""));
    ok("updater tidak menandai update setelah install", chk.hasUpdate === false, String(chk.hasUpdate));

    const models = (await fetch(`${BASE}/api/models`, { headers: AUTH }).then((r) => r.json())).models || [];
    const mm = models.filter((m) => m.game === "morningmist");
    ok("API 5 model morningmist", mm.length === 5 &&
        mm.every((m) => m.format === "live2d" && m.runtime === "cubism4" && m.textureFiles.length > 0),
        String(mm.length));
    const apiThumb = (await fetch(`${BASE}/api/thumbnails`, { headers: AUTH }).then((r) => r.json())).thumbs || {};
    const nThumb = Object.keys(apiThumb).filter((k) => k.startsWith("morningmist/")).length;
    ok("/api/thumbnails memuat MorningMist", nThumb === 5, String(nThumb));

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
    const wanted = "morningmist/scene-1-1";
    await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
    await page.waitForSelector('#game-list .game[data-key="morningmist"]', { state: "visible" });
    await page.locator('#game-list .game[data-key="morningmist"]').click();
    await page.locator(`#model-list [data-id="${wanted}"]`).first().waitFor({ state: "visible", timeout: 30000 });
    await page.locator(`#model-list [data-id="${wanted}"]`).first().click({ timeout: 60000 });
    await page.waitForFunction((id) => window.spineStage?.model?.id === id, wanted, { timeout: 90000 });
    const st = await page.evaluate(() => ({
        id: window.spineStage.model?.id,
        anims: document.querySelectorAll("#anim-select option").length,
        canvas: !!document.querySelector("#canvas-wrap canvas"),
    }));
    ok("render UI MorningMist Live2D", st.id === wanted && st.anims > 0 && st.canvas, JSON.stringify(st));
    const shot = "/tmp/morningmist-check.png";
    await page.screenshot({ path: shot });
    ok("screenshot UI ada", fs.statSync(shot).size > 10000, `${fs.statSync(shot).size} byte`);
    ok("tidak ada aset 404", missing.length === 0, missing.slice(0, 3).join(" | "));
    ok("tidak ada JS error", errors.length === 0, errors.slice(0, 2).join(" | "));
    await browser.close();
    console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "MorningMist ok"}`);
    process.exit(failed.length ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
