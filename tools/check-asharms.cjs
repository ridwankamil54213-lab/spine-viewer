#!/usr/bin/env node
/**
 * Regresi Ash Arms (アッシュアームズ-灰燼戦線-): paket aset (Spine 3.7 JSON PMA
 * + Live2D Cubism 4), metadata nama/family, thumbnail, updater --check, API,
 * dan render nyata di browser headless.
 *
 * Usage: node tools/check-asharms.cjs
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const SPINE = path.join(ROOT, "assets", "asharms");
const L2D = path.join(ROOT, "assets", "asharms-l2d");
const THUMBS_SPINE = path.join(ROOT, "public", "thumbs", "asharms");
const THUMBS_L2D = path.join(ROOT, "public", "thumbs", "asharms-l2d");

function authToken() {
	try {
		const secret = fs.readFileSync(path.join(ROOT, "data", "auth-secret"), "utf8").trim();
		const payload = Buffer.from(JSON.stringify({ u: "admin", t: Date.now() })).toString("base64url");
		const sig = crypto.createHmac("sha256", secret).update(payload).digest("base64url");
		return `${payload}.${sig}`;
	} catch {
		return null;
	}
}

const TOK = authToken();
const AUTH = TOK ? { cookie: `spine_auth=${TOK}` } : {};
const failed = [];
const ok = (label, cond, extra = "") => {
	if (!cond) failed.push(label);
	console.log(`${cond ? "ok  " : "FAIL"} ${label}${extra ? "  -> " + extra : ""}`);
};

const listDirs = (p) =>
	fs.existsSync(p)
		? fs.readdirSync(p, { withFileTypes: true }).filter((d) => d.isDirectory() && !d.name.startsWith(".")).map((d) => d.name).sort()
		: [];

function skelVersion(p) {
	const head = Buffer.alloc(256);
	const fd = fs.openSync(p, "r");
	const n = fs.readSync(fd, head, 0, 256, 0);
	fs.closeSync(fd);
	const m = head.subarray(0, n).toString("utf8").match(/"spine"\s*:\s*"([^"]+)"/);
	return m ? m[1] : "";
}

function installedChromium() {
	const roots = ["/root/.cache/ms-playwright", process.env.HOME + "/.cache/ms-playwright"];
	for (const root of roots) {
		try {
			for (const dir of fs.readdirSync(root)) {
				if (!dir.startsWith("chromium")) continue;
				const base = `${root}/${dir}`;
				for (const sub of fs.readdirSync(base)) {
					if (!sub.startsWith("chrome-linux")) continue;
					for (const bin of ["chrome", "headless_shell"]) {
						const full = `${base}/${sub}/${bin}`;
						if (fs.existsSync(full)) return full;
					}
				}
			}
		} catch { /* tidak ada */ }
	}
	const alt = [process.env.CHROME_PATH, "/root/.hermes/tools/chromium-1254/chrome-linux64/chrome"]
		.find((p) => p && fs.existsSync(p));
	return alt || null;
}

async function launchBrowser() {
	try {
		return await chromium.launch({ args: ["--no-sandbox"] });
	} catch (e) {
		const exe = installedChromium();
		if (!exe) throw e;
		return chromium.launch({ args: ["--no-sandbox"], executablePath: exe });
	}
}

(async () => {
	// ---- paket aset Spine -------------------------------------------------
	const spineDirs = listDirs(SPINE);
	ok("folder Spine > 1000", spineDirs.length > 1000, String(spineDirs.length));

	let noPair = 0;
	let missingPage = 0;
	let badVer = 0;
	let nonAscii = 0;
	const verCount = {};
	for (const d of spineDirs) {
		if (!/^[A-Za-z0-9._-]+$/.test(d)) nonAscii++;
		const dir = path.join(SPINE, d);
		const files = fs.readdirSync(dir);
		const jsons = files.filter((f) => f.endsWith(".json"));
		const atlases = files.filter((f) => f.endsWith(".atlas"));
		if (jsons.length !== 1 || atlases.length !== 1) {
			noPair++;
			continue;
		}
		const ver = skelVersion(path.join(dir, jsons[0]));
		verCount[ver] = (verCount[ver] || 0) + 1;
		if (!ver.startsWith("3.7")) badVer++;
		const atlasText = fs.readFileSync(path.join(dir, atlases[0]), "utf8");
		const pages = atlasText
			.split(/\r?\n/)
			.map((l) => l.trim())
			.filter((l) => l && !l.includes(":") && /\.(png|jpe?g|webp)$/i.test(l));
		if (!pages.length) missingPage++;
		for (const pg of pages) {
			if (!files.includes(pg)) missingPage++;
		}
	}
	ok("nama folder Spine ASCII", nonAscii === 0, String(nonAscii));
	ok("tiap folder Spine: 1 json + 1 atlas", noPair === 0, String(noPair));
	ok("semua skeleton Spine 3.7.x", badVer === 0, JSON.stringify(verCount));
	ok("semua halaman atlas ada di disk", missingPage === 0, String(missingPage));

	// ---- paket aset Live2D ------------------------------------------------
	const l2dDirs = listDirs(L2D);
	ok("folder Live2D >= 300", l2dDirs.length >= 300, String(l2dDirs.length));
	const badL2d = l2dDirs.filter((d) => {
		const dir = path.join(L2D, d);
		const files = fs.readdirSync(dir);
		const mdir = path.join(dir, "motions");
		const hasMotions = fs.existsSync(mdir) && fs.readdirSync(mdir).some((f) => f.endsWith(".motion3.json"));
		return (
			files.filter((f) => f.endsWith(".moc3")).length !== 1 ||
			!files.some((f) => /^texture_\d+\.png$/i.test(f)) ||
			!hasMotions
		);
	});
	ok("tiap folder Live2D: 1 moc3 + tekstur + motions/", badL2d.length === 0, badL2d.slice(0, 5).join(","));

	// ---- metadata ---------------------------------------------------------
	const namesS = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "asharms-names.json"), "utf8"));
	const famS = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "asharms-family.json"), "utf8"));
	const namesL = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "asharms-l2d-names.json"), "utf8"));
	const famL = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "asharms-l2d-family.json"), "utf8"));
	ok("names Spine cocok jumlah folder", Object.keys(namesS).length === spineDirs.length, `${Object.keys(namesS).length}/${spineDirs.length}`);
	ok("names Live2D cocok jumlah folder", Object.keys(namesL).length === l2dDirs.length, `${Object.keys(namesL).length}/${l2dDirs.length}`);
	ok("family Spine > 200", Array.isArray(famS.families) && famS.families.length > 200, String(famS.families?.length));
	ok("family Live2D > 50", Array.isArray(famL.families) && famL.families.length > 50, String(famL.families?.length));
	ok("nama KV-1 terpasang", namesS["ARM100101"]?.name === "KV-1" && namesL["l2d_arm10019004_normal"]?.character === "KV-1",
		JSON.stringify({ spine: namesS["ARM100101"]?.name, l2d: namesL["l2d_arm10019004_normal"]?.name }));

	// ---- thumbnail --------------------------------------------------------
	const manS = JSON.parse(fs.readFileSync(path.join(THUMBS_SPINE, "_manifest.json"), "utf8"));
	const manL = JSON.parse(fs.readFileSync(path.join(THUMBS_L2D, "_manifest.json"), "utf8"));
	ok("manifest thumb Spine > 900", Object.keys(manS).length > 900, String(Object.keys(manS).length));
	ok("manifest thumb Live2D >= 300", Object.keys(manL).length >= 300, String(Object.keys(manL).length));
	ok("semua file thumb Spine ada", Object.values(manS).every((f) => fs.existsSync(path.join(THUMBS_SPINE, f))));
	ok("semua file thumb Live2D ada", Object.values(manL).every((f) => fs.existsSync(path.join(THUMBS_L2D, f))));

	// ---- updater --check via API -----------------------------------------
	const chk = await fetch(`${BASE}/api/update/asharms?mode=check`, { headers: AUTH }).then((r) => r.json());
	ok("updater --check ok + changed=false + missing=0",
		chk.ok === true && chk.changed === false && chk.missing === 0,
		JSON.stringify({ ok: chk.ok, changed: chk.changed, expected: chk.expected, have: chk.have, missing: chk.missing }));

	// ---- API /api/models & /api/thumbnails -------------------------------
	const models = (await fetch(`${BASE}/api/models`, { headers: AUTH }).then((r) => r.json())).models || [];
	const spModels = models.filter((m) => m.game === "asharms");
	const l2dModels = models.filter((m) => m.game === "asharms-l2d");
	ok("API jumlah model Spine cocok", spModels.length === spineDirs.length, `${spModels.length}/${spineDirs.length}`);
	ok("API jumlah model Live2D cocok", l2dModels.length === l2dDirs.length, `${l2dModels.length}/${l2dDirs.length}`);
	const kv1 = spModels.find((m) => m.id === "asharms/ARM100101");
	ok("nama + family Spine KV-1 terpasang",
		kv1?.name === "KV-1" && (kv1?.family?.members?.length || 0) >= 2,
		JSON.stringify({ name: kv1?.name, fam: kv1?.family?.members?.length }));
	const l2dTargetId = l2dModels.some((m) => m.id === "asharms-l2d/l2d_arm10019004_normal")
		? "asharms-l2d/l2d_arm10019004_normal"
		: l2dModels[0]?.id;
	const l2dObj = l2dModels.find((m) => m.id === l2dTargetId);
	ok("nama + family Live2D terpasang",
		Boolean(l2dObj?.name) && (l2dObj?.family?.members?.length || 0) >= 2,
		JSON.stringify({ id: l2dObj?.id, name: l2dObj?.name, fam: l2dObj?.family?.members?.length }));
	const apiThumb = (await fetch(`${BASE}/api/thumbnails`, { headers: AUTH }).then((r) => r.json())).thumbs || {};
	ok("/api/thumbnails memuat Ash Arms",
		Object.keys(apiThumb).filter((k) => k.startsWith("asharms/")).length > 900 &&
		Object.keys(apiThumb).filter((k) => k.startsWith("asharms-l2d/")).length >= 300);

	// ---- render nyata di browser -----------------------------------------
	const browser = await launchBrowser();
	const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
	if (TOK) {
		await ctx.addCookies([{ name: "spine_auth", value: TOK, domain: "127.0.0.1", path: "/" }]);
	}
	const page = await ctx.newPage();
	page.setDefaultTimeout(90000);
	const errors = [];
	const missing = [];
	page.on("pageerror", (e) => errors.push(String(e)));
	page.on("console", (m) => m.type() === "error" && errors.push("console: " + m.text()));
	page.on("response", (r) => {
		if (r.status() >= 400 && /\.(png|webp|moc3|motion3\.json|json|skel|atlas)(\?|$)/.test(r.url())) {
			missing.push(`${r.status()} ${r.url()}`);
		}
	});

	await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
	await page.waitForSelector('#game-list .game[data-key="asharms-l2d"]', { state: "visible" });

	// Live2D render
	await page.locator('#game-list .game[data-key="asharms-l2d"]').click();
	await page.fill("#search", "KV-1");
	await page.locator(`#model-list [data-id="${l2dTargetId}"]`).first().click({ timeout: 60000 });
	await page.waitForFunction((id) => window.spineStage?.model?.id === id && !!window.spineStage?.spine,
		l2dTargetId, { timeout: 90000 });
	await page.waitForTimeout(800);
	const l2dShotBuf = await page.locator("#canvas-wrap canvas").evaluateAll(async () => {
		const canvases = Array.from(document.querySelectorAll("#canvas-wrap canvas"));
		const c = canvases.sort((a, b) => b.width * b.height - a.width * a.height)[0];
		if (!c) return null;
		const r = c.getBoundingClientRect();
		return { x: r.x, y: r.y, width: r.width, height: r.height, cw: c.width, ch: c.height };
	});
	const shotL2d = "/tmp/asharms-l2d-check.png";
	await page.screenshot({ path: shotL2d });
	let l2dNonBlank = false;
	if (l2dShotBuf && l2dShotBuf.width > 100 && l2dShotBuf.height > 100) {
		const clipB64 = (await page.screenshot({ clip: { x: l2dShotBuf.x, y: l2dShotBuf.y, width: l2dShotBuf.width, height: l2dShotBuf.height } })).toString("base64");
		l2dNonBlank = await page.evaluate(async (b64) => {
			const img = new Image();
			img.src = "data:image/png;base64," + b64;
			await img.decode();
			const cv = document.createElement("canvas");
			cv.width = 160;
			cv.height = 120;
			const ctx = cv.getContext("2d");
			ctx.drawImage(img, 0, 0, 160, 120);
			const d = ctx.getImageData(0, 0, 160, 120).data;
			const r0 = d[0], g0 = d[1], b0 = d[2];
			let diff = 0;
			for (let i = 0; i < d.length; i += 16) {
				if (Math.abs(d[i] - r0) + Math.abs(d[i + 1] - g0) + Math.abs(d[i + 2] - b0) > 25) {
					if (++diff > 20) return true;
				}
			}
			return false;
		}, clipB64);
	}
	const l2dSt = await page.evaluate((nonBlank) => ({
		id: window.spineStage.model.id,
		anims: document.querySelectorAll("#anim-select option").length,
		canvas: !!document.querySelector("#canvas-wrap canvas"),
		nonBlank,
	}), l2dNonBlank);
	ok("render UI Live2D Ash Arms", l2dSt.id === l2dTargetId && l2dSt.anims > 0 && l2dSt.canvas && l2dSt.nonBlank,
		JSON.stringify(l2dSt));
	ok("screenshot Live2D ada", fs.statSync(shotL2d).size > 10000, `${fs.statSync(shotL2d).size} byte`);

	// Spine 3.7 render
	await page.locator("#back-btn").click();
	await page.waitForSelector('#game-list .game[data-key="asharms"]', { state: "visible" });
	await page.locator('#game-list .game[data-key="asharms"]').click();
	await page.fill("#search", "KV-1");
	const spId = "asharms/ARM100101";
	await page.locator(`#model-list [data-id="${spId}"]`).first().click({ timeout: 60000 });
	await page.waitForFunction((id) => window.spineStage?.model?.id === id && !!window.spineStage?.spine,
		spId, { timeout: 90000 });
	await page.waitForTimeout(800);
	const spSt = await page.evaluate(() => ({
		id: window.spineStage.model.id,
		anims: document.querySelectorAll("#anim-select option").length,
		bones: window.spineStage.spine?.skeleton?.bones?.length || 0,
		canvas: !!document.querySelector("#canvas-wrap canvas"),
	}));
	ok("render UI Spine 3.7 Ash Arms", spSt.id === spId && spSt.anims > 0 && spSt.bones > 0 && spSt.canvas,
		JSON.stringify(spSt));
	const shotSp = "/tmp/asharms-spine-check.png";
	await page.screenshot({ path: shotSp });
	ok("screenshot Spine ada", fs.statSync(shotSp).size > 10000, `${fs.statSync(shotSp).size} byte`);

	ok("tidak ada aset 404", missing.length === 0, missing.slice(0, 5).join(" | "));
	ok("tidak ada JS error", errors.length === 0, errors.slice(0, 3).join(" | "));
	await browser.close();

	console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "Ash Arms ok"}`);
	process.exit(failed.length ? 1 : 0);
})().catch((e) => {
	console.error(e);
	process.exit(1);
});
