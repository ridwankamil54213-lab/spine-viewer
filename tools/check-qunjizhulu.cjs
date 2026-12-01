#!/usr/bin/env node
/** Regresi 群姬逐鹿 (youdianse.com/game/detail/806): aset, API, dan render UI Spine 4.2. */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const ASSETS = path.join(ROOT, "assets", "qunjizhulu");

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
    ok("98 model (91 hero + 5 skill + 2 effect)", dirs.length === 98, String(dirs.length));
    ok("tiap folder punya skeleton + .atlas + .png", dirs.every((d) => {
        const f = new Set(fs.readdirSync(path.join(ASSETS, d.name)));
        return [".atlas", ".png"].every((e) => [...f].some((x) => x.endsWith(e))) &&
               [...f].some((x) => x.endsWith(".skel") || x.endsWith(".json"));
    }));

    const models = (await fetch(`${BASE}/api/models`, { headers: AUTH }).then((r) => r.json())).models || [];
    const qj = models.filter((m) => m.game === "qunjizhulu");
    ok("API 98 model qunjizhulu", qj.length === 98, String(qj.length));
    ok("semua Spine 4.2 + punya animasi",
        qj.length > 0 && qj.every((m) => /^4\.2\./.test(m.spine || "") && m.animations.length > 0),
        qj.length ? `${qj[0].spine} ${qj[0].animations.length} anim` : "");

    const browser = await chromium.launch({ args: ["--no-sandbox"] });
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    await ctx.addCookies([{ name: "spine_auth", value: token(), domain: "127.0.0.1", path: "/" }]);
    const page = await ctx.newPage();
    page.setDefaultTimeout(90000);
    const errors = [], missing = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    page.on("console", (m) => m.type() === "error" && errors.push("console: " + m.text()));
    page.on("response", (r) => {
        if (r.status() >= 400 && /\.(png|skel|atlas)(\?|$)/.test(r.url())) missing.push(`${r.status()} ${r.url()}`);
    });

    const wanted = "qunjizhulu/105001";
    await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
    await page.waitForSelector('#game-list .game[data-key="qunjizhulu"]', { state: "visible" });
    await page.locator('#game-list .game[data-key="qunjizhulu"]').click();
    await page.locator(`#model-list [data-id="${wanted}"]`).first().waitFor({ state: "visible", timeout: 30000 });
    await page.locator(`#model-list [data-id="${wanted}"]`).first().click({ timeout: 60000 });
    await page.waitForFunction((id) => window.spineStage?.model?.id === id, wanted, { timeout: 90000 });
    const st = await page.evaluate(() => ({
        id: window.spineStage.model?.id,
        anims: document.querySelectorAll("#anim-select option").length,
        canvas: !!document.querySelector("#canvas-wrap canvas"),
    }));
    ok("render UI Spine 4.2", st.id === wanted && st.anims > 0 && st.canvas, JSON.stringify(st));
    const shot = "/tmp/qunjizhulu-check.png";
    await page.screenshot({ path: shot });
    ok("screenshot UI ada", fs.statSync(shot).size > 10000, `${fs.statSync(shot).size} byte`);
    ok("tidak ada aset 404", missing.length === 0, missing.slice(0, 3).join(" | "));
    ok("tidak ada JS error", errors.length === 0, errors.slice(0, 2).join(" | "));
    await browser.close();
    console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "群姬逐鹿 ok"}`);
    process.exit(failed.length ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
