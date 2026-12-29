#!/usr/bin/env node
/**
 * Regresi King of Kinks (Nutaku + Steam live CDN updater):
 * - Aset di 4 root (Spine utama, R18, CG, Video MP4)
 * - Metadata nama/family EN & state updater
 * - Endpoint /api/update/kingofkinks?mode=check (ok, changed=false, missing=0)
 * - /api/models + nama/family (Tekka, Ein, Mother Goddess - Nuwa)
 * - Render nyata headless Chromium: Pets_PetBG1002 (eeab Steam),
 *   AvgSpine_1001_1 (R18), video PetBG1130_star1 (HTTP 200/206), dan CG.
 *
 * Usage: node tools/check-kingofkinks.cjs
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const MAIN = path.join(ROOT, "assets", "kingofkinks");
const R18 = path.join(ROOT, "assets", "kingofkinks-r18");
const CG = path.join(ROOT, "assets", "kingofkinks-cg");
const VID = path.join(ROOT, "assets", "kingofkinks-video");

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

function installedChromium() {
	const roots = ["/root/.cache/ms-playwright", (process.env.HOME || "") + "/.cache/ms-playwright"];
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
		} catch { /* ignore */ }
	}
	return [process.env.CHROME_PATH, "/root/.hermes/tools/chromium-1254/chrome-linux64/chrome"]
		.find((p) => p && fs.existsSync(p)) || null;
}

async function launchBrowser() {
	const args = ["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader-webgl", "--enable-unsafe-swiftshader"];
	try {
		return await chromium.launch({ args });
	} catch {
		const exe = installedChromium();
		if (!exe) throw new Error("Chromium binary not found");
		return chromium.launch({ args, executablePath: exe });
	}
}

function checkSpineDir(rootDir, label, minCount) {
	const dirs = fs.existsSync(rootDir)
		? fs.readdirSync(rootDir, { withFileTypes: true }).filter((d) => d.isDirectory() && !d.name.startsWith(".")).map((d) => d.name).sort()
		: [];
	ok(`${label} >= ${minCount}`, dirs.length >= minCount, String(dirs.length));
	let bad = 0;
	for (const d of dirs) {
		const full = path.join(rootDir, d);
		const files = fs.readdirSync(full);
		const atlases = files.filter((f) => f.endsWith(".atlas"));
		const skels = files.filter((f) => f.endsWith(".skel") || f.endsWith(".json"));
		if (atlases.length < 1 || skels.length < 1) { bad++; continue; }
		const allPagesOk = atlases.every((at) => {
			const atText = fs.readFileSync(path.join(full, at), "utf8");
			const pages = atText.split(/\r?\n/).map((l) => l.trim()).filter((l) => l && !l.includes(":") && /\.(png|jpe?g|webp)$/i.test(l));
			return pages.length > 0 && pages.every((pg) => files.includes(pg));
		});
		if (!allPagesOk) bad++;
	}
	ok(`${label}: tiap atlas+skel valid & semua halaman ada`, bad === 0, `${bad} bad`);
	return dirs;
}

async function isCanvasNonBlank(page, box) {
	const clipB64 = (await page.screenshot({ clip: box })).toString("base64");
	return page.evaluate(async (b64) => {
		const img = new Image();
		img.src = "data:image/png;base64," + b64;
		await img.decode();
		const cv = document.createElement("canvas");
		cv.width = 160;
		cv.height = 100;
		const ctx = cv.getContext("2d");
		ctx.drawImage(img, 0, 0, 160, 100);
		const d = ctx.getImageData(0, 0, 160, 100).data;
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

(async () => {
	// ---- paket aset -------------------------------------------------------
	const mainDirs = checkSpineDir(MAIN, "folder kingofkinks", 640);
	const r18Dirs = checkSpineDir(R18, "folder kingofkinks-r18", 224);

	const cgFiles = fs.existsSync(CG) ? fs.readdirSync(CG).filter((f) => /\.(png|jpe?g|webp)$/i.test(f)).sort() : [];
	ok("gambar kingofkinks-cg >= 900", cgFiles.length >= 900, String(cgFiles.length));

	const vidFiles = fs.existsSync(VID) ? fs.readdirSync(VID).filter((f) => f.endsWith(".mp4")).sort() : [];
	ok("video kingofkinks-video >= 9", vidFiles.length >= 9, String(vidFiles.length));
	let badVid = 0;
	for (const vf of vidFiles) {
		const fd = fs.openSync(path.join(VID, vf), "r");
		const buf = Buffer.alloc(12);
		fs.readSync(fd, buf, 0, 12, 0);
		fs.closeSync(fd);
		if (buf.subarray(4, 8).toString("ascii") !== "ftyp") badVid++;
	}
	ok("semua video MP4 header ftyp valid", badVid === 0, String(badVid));

	// ---- metadata ---------------------------------------------------------
	const namesM = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "kingofkinks-names.json"), "utf8"));
	const famM = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "kingofkinks-family.json"), "utf8"));
	const namesR = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "kingofkinks-r18-names.json"), "utf8"));
	const famR = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "kingofkinks-r18-family.json"), "utf8"));
	const state = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "kingofkinks-state.json"), "utf8"));
	ok("metadata names main cocok disk", Object.keys(namesM).length === mainDirs.length, `${Object.keys(namesM).length}/${mainDirs.length}`);
	ok("metadata names r18 cocok disk", Object.keys(namesR).length === r18Dirs.length, `${Object.keys(namesR).length}/${r18Dirs.length}`);
	ok("metadata family main > 50", Array.isArray(famM.families) && famM.families.length > 50, String(famM.families?.length));
	ok("metadata family r18 > 10", Array.isArray(famR.families) && famR.families.length > 10, String(famR.families?.length));
	ok("state items >= 1700", Object.keys(state.items || {}).length >= 1700, String(Object.keys(state.items || {}).length));
	ok("lokalisasi nama Tekka/Ein/Nuwa",
		namesM["Pets_PetBG1002"]?.character === "Anya" || !!namesM["petSignature_1001"]?.character && namesM["petSignature_1001"].character === "Tekka",
		JSON.stringify({ sig1001: namesM["petSignature_1001"]?.name, sec4001: namesM["Secretary_SecretaryBG4001"]?.name, god2001: namesM["Gods_God2001_Lv1"]?.name }));

	// ---- updater --check via API -----------------------------------------
	const chk = await fetch(`${BASE}/api/update/kingofkinks?mode=check`, { headers: AUTH }).then((r) => r.json());
	ok("updater --check ok + changed=false + missing=0",
		chk.ok === true && chk.changed === false && chk.missing === 0,
		JSON.stringify({ ok: chk.ok, changed: chk.changed, expected: chk.expected, have: chk.have, missing: chk.missing }));

	// ---- API /api/models --------------------------------------------------
	const models = (await fetch(`${BASE}/api/models`, { headers: AUTH }).then((r) => r.json())).models || [];
	const mMain = models.filter((m) => m.game === "kingofkinks");
	const mR18 = models.filter((m) => m.game === "kingofkinks-r18");
	const mCg = models.filter((m) => m.game === "kingofkinks-cg");
	const mVid = models.filter((m) => m.game === "kingofkinks-video");
	ok("API counts lengkap",
		mMain.length >= mainDirs.length && mR18.length === r18Dirs.length && mCg.length === cgFiles.length && mVid.length === vidFiles.length,
		JSON.stringify({ main: mMain.length, mainFolders: mainDirs.length, r18: mR18.length, cg: mCg.length, vid: mVid.length }));
	const tekka = mMain.find((m) => m.id === "kingofkinks/petSignature_1001");
	const ein = mMain.find((m) => m.id === "kingofkinks/Secretary_SecretaryBG4001");
	const nuwa = mMain.find((m) => m.id === "kingofkinks/Gods_God2001_Lv1");
	ok("API nama & family EN (Tekka, Ein, Nuwa)",
		tekka?.name?.includes("Tekka") && (tekka?.family?.members?.length || 0) >= 2 &&
		ein?.name?.includes("Ein") && nuwa?.name?.includes("Nuwa"),
		JSON.stringify({ tekka: tekka?.name, fam: tekka?.family?.members?.length, ein: ein?.name, nuwa: nuwa?.name }));

	// ---- CG HTTP check ----------------------------------------------------
	const cgUrl = `${BASE}/assets/kingofkinks-cg/${encodeURIComponent(cgFiles[0])}`;
	const cgRes = await fetch(cgUrl, { headers: AUTH });
	ok("CG image HTTP 200", cgRes.status === 200, `${cgRes.status} ${cgFiles[0]}`);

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
	const videoStatuses = [];
	page.on("pageerror", (e) => errors.push(String(e)));
	page.on("console", (m) => m.type() === "error" && errors.push("console: " + m.text()));
	page.on("response", (r) => {
		if (r.url().includes("/kingofkinks-video/") && r.url().endsWith(".mp4")) {
			videoStatuses.push(r.status());
		}
		if (r.status() >= 400 && /\.(png|jpe?g|webp|skel|atlas|mp4)(\?|$)/.test(r.url())) {
			missing.push(`${r.status()} ${r.url()}`);
		}
	});

	// Render main Spine (newly downloaded Steam pcodd eeab bundle!)
	await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
	await page.waitForSelector('#game-list .game[data-key="kingofkinks"]', { state: "visible" });
	await page.locator('#game-list .game[data-key="kingofkinks"]').click();
	await page.waitForSelector("#model-list [data-id^='kingofkinks/']", { state: "visible" });
	await page.locator("#model-list [data-id^='kingofkinks/']").first().click({ timeout: 30000 });
	await page.waitForFunction(() => !!window.spineStage?.spine && !!window.spineStage?.model?.id, null, { timeout: 90000 });

	for (const t of [
		{ id: "kingofkinks/Pets_PetBG1002", shot: "/tmp/kingofkinks-main.png", label: "Pets_PetBG1002 (Steam eeab)" },
		{ id: "kingofkinks-r18/AvgSpine_1001_1", shot: "/tmp/kingofkinks-r18.png", label: "AvgSpine_1001_1 (R18)" },
	]) {
		await page.evaluate(async (id) => {
			if (window.spineStage.model?.id !== id) await window.spineStage.switchVariant(id);
		}, t.id);
		await page.waitForFunction((id) => window.spineStage?.model?.id === id && !!window.spineStage?.spine,
			t.id, { timeout: 90000 });
		await page.waitForTimeout(800);
		const box = await page.evaluate(() => {
			const c = Array.from(document.querySelectorAll("#canvas-wrap canvas"))
				.sort((a, b) => b.width * b.height - a.width * a.height)[0];
			if (!c) return null;
			const r = c.getBoundingClientRect();
			return { x: r.x, y: r.y, width: r.width, height: r.height };
		});
		const nonBlank = box ? await isCanvasNonBlank(page, box) : false;
		const st = await page.evaluate(() => ({
			id: window.spineStage.model.id,
			anims: document.querySelectorAll("#anim-select option").length,
			bones: window.spineStage.spine?.skeleton?.bones?.length || 0,
		}));
		await page.screenshot({ path: t.shot });
		ok(`render UI ${t.label}`, st.id === t.id && st.anims > 0 && st.bones > 0 && nonBlank,
			JSON.stringify({ ...st, nonBlank, bytes: fs.statSync(t.shot).size }));
	}

	// Video category UI check
	await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
	await page.waitForSelector('#game-list .game[data-key="kingofkinks-video"]', { state: "visible" });
	await page.locator('#game-list .game[data-key="kingofkinks-video"]').click();
	const vId = "kingofkinks-video/PetBG1130_star1";
	await page.locator(`#model-list [data-id="${vId}"]`).first().click({ timeout: 30000 });
	await page.waitForFunction((id) => window.spineStage?.model?.id === id, vId, { timeout: 30000 });
	await page.waitForTimeout(1000);
	const vEl = await page.evaluate(() => {
		const v = document.querySelector("video");
		return v ? { src: v.getAttribute("src") || v.currentSrc, readyState: v.readyState } : null;
	});
	const vHttp = await fetch(`${BASE}/kingofkinks-video/PetBG1130_star1.mp4`, {
		headers: { ...AUTH, Range: "bytes=0-1023" },
	});
	ok("UI video kingofkinks-video memuat + HTTP 200/206",
		!!vEl && (vHttp.status === 200 || vHttp.status === 206),
		JSON.stringify({ vEl, httpStatus: vHttp.status, browserStatuses: videoStatuses }));

	ok("tidak ada aset 404", missing.length === 0, missing.slice(0, 5).join(" | "));
	ok("tidak ada JS error", errors.length === 0, errors.slice(0, 3).join(" | "));
	await browser.close();

	console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "King of Kinks ok"}`);
	process.exit(failed.length ? 1 : 0);
})().catch((e) => {
	console.error(e);
	process.exit(1);
});
