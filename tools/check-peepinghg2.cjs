#!/usr/bin/env node
/**
 * Regresi Peeping Office Worker (PeepingHG2 v1.20): paket aset Spine 4.2.36
 * (78 model) + Video MP4 (7), metadata nama/family, thumbnail & ikon game,
 * API /api/models & /api/thumbnails, dan render nyata di browser headless
 * (termasuk verifikasi visual PMA "upload" dan CG_KeyVisual 8192x8192).
 *
 * Usage: node tools/check-peepinghg2.cjs
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const SPINE = path.join(ROOT, "assets", "peepinghg2");
const VIDEO = path.join(ROOT, "assets", "peepinghg2-video");
const THUMBS_SPINE = path.join(ROOT, "public", "thumbs", "peepinghg2");
const THUMBS_VIDEO = path.join(ROOT, "public", "thumbs", "peepinghg2-video");
const THUMBS_GAME = path.join(ROOT, "public", "thumbs", "_game");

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

function readSkelVersion4x(p) {
	const buf = fs.readFileSync(p).subarray(0, 128);
	// Spine 4.x: 8-byte hash + varint length + version string
	let pos = 8;
	let len = 0, shift = 0;
	while (pos < buf.length) {
		const b = buf[pos++];
		len |= (b & 0x7f) << shift;
		if (!(b & 0x80)) break;
		shift += 7;
	}
	if (len > 1 && len < 32 && pos + len - 1 <= buf.length) {
		const s = buf.subarray(pos, pos + len - 1).toString("utf8");
		if (/^4\.\d+\.\d+/.test(s)) return s;
	}
	const m = buf.toString("latin1").match(/(4\.\d+\.\d+(?:-[a-zA-Z0-9.]+)?)/);
	return m ? m[1] : "";
}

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
	const args = [
		"--no-sandbox",
		"--use-gl=angle",
		"--use-angle=swiftshader-webgl",
		"--enable-unsafe-swiftshader",
		"--autoplay-policy=no-user-gesture-required",
	];
	try {
		return await chromium.launch({ args });
	} catch {
		const exe = installedChromium();
		if (!exe) throw new Error("Chromium binary not found");
		return chromium.launch({ args, executablePath: exe });
	}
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
	// ---- paket aset Spine -------------------------------------------------
	const spineDirs = fs.existsSync(SPINE)
		? fs.readdirSync(SPINE, { withFileTypes: true }).filter((d) => d.isDirectory() && !d.name.startsWith(".")).map((d) => d.name).sort()
		: [];
	ok("folder Spine == 78", spineDirs.length === 78, String(spineDirs.length));

	let nonAscii = 0, noPair = 0, badVer = 0, missingPage = 0;
	const verCount = {};
	for (const d of spineDirs) {
		if (!/^[A-Za-z0-9._-]+$/.test(d)) nonAscii++;
		const dir = path.join(SPINE, d);
		const files = fs.readdirSync(dir);
		const skels = files.filter((f) => f.endsWith(".skel"));
		const atlases = files.filter((f) => f.endsWith(".atlas"));
		if (skels.length !== 1 || atlases.length !== 1) {
			noPair++;
			continue;
		}
		const ver = readSkelVersion4x(path.join(dir, skels[0]));
		verCount[ver] = (verCount[ver] || 0) + 1;
		if (!ver.startsWith("4.2.")) badVer++;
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
	ok("tiap folder Spine: 1 skel + 1 atlas", noPair === 0, String(noPair));
	ok("semua skeleton Spine 4.2.x", badVer === 0, JSON.stringify(verCount));
	ok("semua halaman atlas ada di disk", missingPage === 0, String(missingPage));

	// ---- paket aset Video -------------------------------------------------
	const videos = fs.existsSync(VIDEO) ? fs.readdirSync(VIDEO).filter((f) => f.endsWith(".mp4")).sort() : [];
	ok("video MP4 == 7", videos.length === 7, String(videos.length));
	let badVid = 0;
	for (const vf of videos) {
		if (!/^[A-Za-z0-9._-]+$/.test(vf)) badVid++;
		const full = path.join(VIDEO, vf);
		const st = fs.statSync(full);
		const fd = fs.openSync(full, "r");
		const head = Buffer.alloc(12);
		fs.readSync(fd, head, 0, 12, 0);
		fs.closeSync(fd);
		if (st.size < 100000 || head.subarray(4, 8).toString("ascii") !== "ftyp") badVid++;
	}
	ok("semua video ASCII + header ftyp valid", badVid === 0, String(badVid));

	// ---- metadata ---------------------------------------------------------
	const names = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "peepinghg2-names.json"), "utf8"));
	const fam = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "peepinghg2-family.json"), "utf8"));
	const vnames = JSON.parse(fs.readFileSync(path.join(ROOT, "data", "peepinghg2-video-names.json"), "utf8"));
	ok("names Spine == 78", Object.keys(names).length === 78, String(Object.keys(names).length));
	ok("family Spine == 9", Array.isArray(fam.families) && fam.families.length === 9, String(fam.families?.length));
	ok("names Video == 7", Object.keys(vnames).length === 7, String(Object.keys(vnames).length));

	// ---- thumbnail & game icon --------------------------------------------
	const iconMain = path.join(THUMBS_GAME, "peepinghg2.png");
	const iconVid = path.join(THUMBS_GAME, "peepinghg2-video.png");
	ok("ikon game ada", fs.existsSync(iconMain) && fs.existsSync(iconVid) && fs.statSync(iconMain).size > 5000);
	const manS = JSON.parse(fs.readFileSync(path.join(THUMBS_SPINE, "_manifest.json"), "utf8"));
	const manV = JSON.parse(fs.readFileSync(path.join(THUMBS_VIDEO, "_manifest.json"), "utf8"));
	ok("manifest thumb Spine >= 55", Object.keys(manS).length >= 55, String(Object.keys(manS).length));
	ok("semua file thumb Spine ada", Object.values(manS).every((f) => fs.existsSync(path.join(THUMBS_SPINE, f))));
	ok("manifest thumb Video == 7", Object.keys(manV).length === 7, String(Object.keys(manV).length));
	ok("semua file thumb Video ada", Object.values(manV).every((f) => fs.existsSync(path.join(THUMBS_VIDEO, f))));

	// ---- API /api/models & /api/thumbnails -------------------------------
	const models = (await fetch(`${BASE}/api/models`, { headers: AUTH }).then((r) => r.json())).models || [];
	const spModels = models.filter((m) => m.game === "peepinghg2");
	const vdModels = models.filter((m) => m.game === "peepinghg2-video");
	ok("API jumlah model Spine == 78", spModels.length === 78, String(spModels.length));
	ok("API semua model Spine runtime=4.2 pmaDefault=upload anim>0",
		spModels.length === 78 && spModels.every((m) => m.runtime === "4.2" && m.pmaDefault === "upload" && (m.animations?.length || 0) > 0 && (m.bones || 0) > 0),
		String(spModels.filter((m) => !(m.runtime === "4.2" && m.pmaDefault === "upload" && (m.animations?.length || 0) > 0)).length) + " bad");
	ok("API jumlah video == 7", vdModels.length === 7 && vdModels.every((m) => m.format === "video" && !!m.name), String(vdModels.length));
	const iori = spModels.find((m) => m.id === "peepinghg2/Iori_Portrait");
	ok("nama + family Iori Sato terpasang",
		iori?.name === "Iori Sato — Portrait" && (iori?.family?.members?.length || 0) === 16,
		JSON.stringify({ name: iori?.name, fam: iori?.family?.members?.length }));
	const apiThumb = (await fetch(`${BASE}/api/thumbnails`, { headers: AUTH }).then((r) => r.json())).thumbs || {};
	ok("/api/thumbnails memuat >=55 Spine + 7 Video",
		Object.keys(apiThumb).filter((k) => k.startsWith("peepinghg2/")).length >= 55 &&
		Object.keys(apiThumb).filter((k) => k.startsWith("peepinghg2-video/")).length === 7);

	// ---- scenes JSON & audio files ---------------------------------------
	const scenesPath = path.join(ROOT, "data", "peepinghg2-scenes.json");
	const audioRoot = path.join(ROOT, "assets", "peepinghg2-audio");
	ok("data/peepinghg2-scenes.json ada", fs.existsSync(scenesPath));
	const scenes = JSON.parse(fs.readFileSync(scenesPath, "utf8"));
	const sceneKeys = Object.keys(scenes);
	ok("scenes CG/HCG >= 58", sceneKeys.length >= 58, String(sceneKeys.length));

	const audioUrls = new Set();
	let badAudio = 0, badRef = 0, badApiScene = 0;
	const modelById = new Map(spModels.map((m) => [m.id, m]));
	for (const id of sceneKeys) {
		const sc = scenes[id];
		const m = modelById.get(id);
		if (!m) { badRef++; continue; }
		const animSet = new Set(m.animations || []);
		const skinSet = new Set(m.skins || []);
		if (!m.ctScene || m.ctScene.altLang !== "JA" || m.ctScene.censor !== false) badApiScene++;
		if (!m.audio?.tracks?.length) {
			if (sc.audio?.tracks?.length) badApiScene++;
		}
		if (sc.bgm) audioUrls.add(sc.bgm);
		for (const u of sc.touch || []) audioUrls.add(u);
		for (const p of sc.phases || []) {
			if (!animSet.has(p.anim)) badRef++;
			for (const mx of p.mix || []) if (!animSet.has(mx)) badRef++;
			for (const sk of p.skins || []) if (!skinSet.has(sk)) badRef++;
			for (const u of p.sfx || []) audioUrls.add(u);
			for (const l of p.lines || []) if (l.voice) audioUrls.add(l.voice);
		}
	}
	for (const u of audioUrls) {
		if (!u.startsWith("/peepinghg2-audio/") || !u.endsWith(".opus")) { badAudio++; continue; }
		const rel = u.slice("/peepinghg2-audio/".length);
		const fname = path.basename(rel);
		if (!/^[A-Za-z0-9._-]+$/.test(fname)) { badAudio++; continue; }
		const full = path.join(audioRoot, rel);
		if (!fs.existsSync(full) || fs.statSync(full).size < 100) badAudio++;
	}
	ok("semua file .opus ASCII & ada di disk", badAudio === 0, `${audioUrls.size} unik, ${badAudio} rusak`);
	ok("semua anim/mix/skin scene valid di /api/models", badRef === 0, String(badRef));
	ok("API ctScene (altLang=JA, censor=false) + audio terpasang", badApiScene === 0, String(badApiScene));
	const kv = modelById.get("peepinghg2/CG_KeyVisual");
	ok("Iori_Portrait & CG_KeyVisual tanpa ctScene", !iori?.ctScene && !kv?.ctScene);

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
	const audioStatuses = [];
	page.on("pageerror", (e) => errors.push(String(e)));
	page.on("console", (m) => m.type() === "error" && errors.push("console: " + m.text()));
	page.on("response", (r) => {
		if (r.url().includes("/peepinghg2-video/") && r.url().endsWith(".mp4")) {
			videoStatuses.push(r.status());
		}
		if (r.url().includes("/peepinghg2-audio/") && r.url().endsWith(".opus")) {
			audioStatuses.push(r.status());
		}
		if (r.status() >= 400 && /\.(png|webp|skel|atlas|mp4|opus)(\?|$)/.test(r.url())) {
			missing.push(`${r.status()} ${r.url()}`);
		}
	});

	await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
	await page.waitForSelector('#game-list .game[data-key="peepinghg2"]', { state: "visible" });
	await page.locator('#game-list .game[data-key="peepinghg2"]').click();
	await page.waitForSelector("#model-list [data-id^='peepinghg2/']", { state: "visible" });
	await page.locator("#model-list [data-id^='peepinghg2/']").first().click({ timeout: 30000 });
	await page.waitForFunction(() => !!window.spineStage?.spine && !!window.spineStage?.model?.id, null, { timeout: 90000 });

	const targets = [
		{ id: "peepinghg2/Ann_Portrait", shot: "/tmp/peepinghg2-portrait.png", label: "Ann_Portrait" },
		{ id: "peepinghg2/CG_Ann_Hospital", shot: "/tmp/peepinghg2-cg.png", label: "CG_Ann_Hospital" },
		{ id: "peepinghg2/HCG_Himari_BedH", shot: "/tmp/peepinghg2-hcg.png", label: "HCG_Himari_BedH" },
		{ id: "peepinghg2/CG_KeyVisual", shot: "/tmp/peepinghg2-keyvisual.png", label: "CG_KeyVisual" },
	];
	for (const t of targets) {
		await page.evaluate(async (id) => {
			if (window.spineStage.model?.id !== id) await window.spineStage.switchVariant(id);
		}, t.id);
		await page.waitForFunction((id) => window.spineStage?.model?.id === id && !!window.spineStage?.spine,
			t.id, { timeout: 90000 });
		await page.waitForTimeout(1000);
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
			runtime: window.spineStage.runtime,
			maxTex: (() => {
				const c = document.querySelector("#canvas-wrap canvas");
				const gl = c?.getContext("webgl2") || c?.getContext("webgl");
				return gl ? gl.getParameter(gl.MAX_TEXTURE_SIZE) : 0;
			})(),
		}));
		await page.screenshot({ path: t.shot });
		ok(`render UI ${t.label}`, st.id === t.id && st.anims > 0 && st.bones > 0 && nonBlank,
			JSON.stringify({ ...st, nonBlank, shotBytes: fs.statSync(t.shot).size }));
	}

	// ---- Verifikasi scene timeline + audio + subtitle + mix + multi-skin ---
	const himariId = "peepinghg2/HCG_Himari_OfficeH";
	const himariScene = scenes[himariId];
	await page.evaluate(async (id) => {
		await window.spineStage.switchVariant(id);
	}, himariId);
	await page.waitForFunction((id) => window.spineStage?.model?.id === id && !document.getElementById("ct-timeline")?.hidden,
		himariId, { timeout: 90000 });
	await page.waitForTimeout(500);
	const himariDock = await page.evaluate(() => ({
		hidden: document.getElementById("ct-timeline")?.hidden,
		segs: document.querySelectorAll("#ct-timeline .ct-tl-seg").length,
		censorHidden: document.getElementById("ct-censor")?.hidden,
		zhLabel: document.getElementById("ct-zh")?.textContent?.trim(),
	}));
	ok("HCG_Himari_OfficeH dock + tombol JA + tanpa sensor",
		himariDock.hidden === false &&
		himariDock.segs === himariScene.phases.length &&
		himariDock.censorHidden === true &&
		himariDock.zhLabel === "JA",
		JSON.stringify(himariDock));

	await page.click("#ct-play");
	await page.waitForTimeout(800);
	const himariPlay = await page.evaluate(() => ({
		subHidden: document.getElementById("ct-sub")?.hidden,
		spk: document.getElementById("ct-sub-spk")?.textContent,
		en: document.getElementById("ct-sub-en")?.textContent,
		bgm: window.__spineStage.ctBgm,
		sfx: window.__spineStage.ctSfx,
		line: window.__spineStage.ctLine,
	}));
	ok("HCG_Himari_OfficeH Play: subtitle EN + BGM + SFX aktif",
		himariPlay.subHidden === false &&
		(himariPlay.en?.length || 0) > 5 &&
		himariPlay.bgm?.paused === false &&
		!!himariPlay.sfx?.src,
		JSON.stringify(himariPlay));

	await page.click("#ct-zh");
	await page.waitForTimeout(200);
	const jaSub = await page.evaluate(() => ({
		hidden: document.getElementById("ct-sub-zh")?.hidden,
		text: document.getElementById("ct-sub-zh")?.textContent,
	}));
	ok("toggle JA menampilkan subtitle Jepang", jaSub.hidden === false && (jaSub.text?.length || 0) > 0, jaSub.text?.slice(0, 30));

	// Tap kanvas untuk maju ke baris ber-voice & pastikan voice HTTP 200 + bermain
	const beforeTap = await page.evaluate(() => ({ line: window.__spineStage.ctLine, en: document.getElementById("ct-sub-en")?.textContent }));
	const cvBox = await page.locator("#canvas-wrap").boundingBox();
	await page.mouse.click(cvBox.x + cvBox.width / 2, cvBox.y + cvBox.height / 2);
	await page.waitForTimeout(800);
	const afterTap = await page.evaluate(() => ({
		line: window.__spineStage.ctLine,
		en: document.getElementById("ct-sub-en")?.textContent,
		voicePlaying: document.getElementById("audio-btn")?.dataset.playing,
		voiceSrc: window.__spineStage.voiceEl?.src || "",
	}));
	ok("tap kanvas memajukan baris & memutar voice JP",
		afterTap.line === beforeTap.line + 1 &&
		afterTap.en !== beforeTap.en &&
		afterTap.voiceSrc.includes("/peepinghg2-audio/voice/") &&
		afterTap.voicePlaying === "true",
		JSON.stringify({ line: afterTap.line, voicePlaying: afterTap.voicePlaying, voiceSrc: path.basename(afterTap.voiceSrc) }));

	const himariVoiceUrl = himariScene.phases.flatMap((p) => p.lines).find((l) => l.voice)?.voice;
	const himariSfxUrl = himariScene.phases.find((p) => p.sfx?.length)?.sfx[0];
	const [vr, sr, br] = await Promise.all([
		fetch(BASE + himariVoiceUrl, { headers: AUTH }),
		fetch(BASE + himariSfxUrl, { headers: AUTH }),
		fetch(BASE + himariScene.bgm, { headers: AUTH }),
	]);
	ok("endpoint HTTP 200 voice/sfx/bgm .opus",
		vr.status === 200 && sr.status === 200 && br.status === 200,
		`voice=${vr.status} sfx=${sr.status} bgm=${br.status}`);

	// Multi-skin + Mix_* track pada Spine 4.2 (HCG_Iori_FreeFeetH)
	const feetId = "peepinghg2/HCG_Iori_FreeFeetH";
	await page.evaluate(async (id) => {
		await window.spineStage.switchVariant(id);
	}, feetId);
	await page.waitForFunction((id) => window.spineStage?.model?.id === id && !document.getElementById("ct-timeline")?.hidden,
		feetId, { timeout: 90000 });
	await page.waitForTimeout(600);
	const feetState = await page.evaluate(() => ({
		skin: window.__spineStage.skin,
		tracks: window.__spineStage.tracks,
		segs: document.querySelectorAll("#ct-timeline .ct-tl-seg").length,
	}));
	ok("HCG_Iori_FreeFeetH multi-skin + Mix_* track aktif di Spine 4.2",
		feetState.skin === "ct-phase" &&
		feetState.tracks.length >= 2 &&
		feetState.tracks.includes("Mix_HL_Wiggle"),
		JSON.stringify(feetState));

	// Klik segmen loop ber-SFX (A · Slow Loop) lalu Play
	await page.click(".ct-tl-seg:nth-child(2)");
	await page.click("#ct-play");
	await page.waitForTimeout(600);
	const feetSfx = await page.evaluate(() => window.__spineStage.ctSfx);
	ok("HCG_Iori_FreeFeetH SFX loop aktif", !!feetSfx?.src?.includes("/peepinghg2-audio/sfx/"), JSON.stringify(feetSfx));

	// Regresi: skin yang dipilih user tidak reset saat ganti fase / varian serumpun,
	// dan klik fase langsung menyalakan BGM tanpa perlu menekan Play.
	const rinFreeId = "peepinghg2/HCG_Rin_FreeH";
	await page.evaluate(async (id) => {
		await window.spineStage.switchVariant(id);
	}, rinFreeId);
	await page.waitForFunction((id) => window.spineStage?.model?.id === id && !document.getElementById("ct-timeline")?.hidden,
		rinFreeId, { timeout: 90000 });
	await page.waitForTimeout(500);
	await page.selectOption("#skin-select", "Pajamas");
	await page.waitForTimeout(200);
	await page.click(".ct-tl-seg:nth-child(2)");
	await page.waitForTimeout(500);
	const rinPhaseCheck = await page.evaluate(() => ({
		skin: window.__spineStage.skin,
		sel: document.getElementById("skin-select")?.value,
		bgm: window.__spineStage.ctBgm,
	}));
	ok("HCG_Rin_FreeH skin Pajamas bertahan & BGM nyala saat klik fase",
		rinPhaseCheck.skin === "Pajamas" &&
		rinPhaseCheck.sel === "Pajamas" &&
		rinPhaseCheck.bgm?.paused === false &&
		rinPhaseCheck.bgm?.src?.includes("/peepinghg2-audio/bgm/"),
		JSON.stringify(rinPhaseCheck));

	const rinFeetId = "peepinghg2/HCG_Rin_FreeFeetH";
	await page.evaluate(async (id) => {
		await window.spineStage.switchVariant(id);
	}, rinFeetId);
	await page.waitForFunction((id) => window.spineStage?.model?.id === id && !document.getElementById("ct-timeline")?.hidden,
		rinFeetId, { timeout: 90000 });
	await page.waitForTimeout(500);
	const rinVariantCheck = await page.evaluate(() => ({
		skin: window.__spineStage.skin,
		sel: document.getElementById("skin-select")?.value,
	}));
	ok("switchVariant ke HCG_Rin_FreeFeetH mempertahankan skin Pajamas",
		rinVariantCheck.skin === "Pajamas" && rinVariantCheck.sel === "Pajamas",
		JSON.stringify(rinVariantCheck));

	// ---- Mode Free H interaktif (HCG_Iori_FreeFeetH) ---------------------
	await page.evaluate(async (id) => {
		await window.spineStage.switchVariant(id);
	}, feetId);
	await page.waitForFunction((id) => window.spineStage?.model?.id === id && !document.getElementById("fh-toggle")?.hidden,
		feetId, { timeout: 90000 });
	await page.waitForTimeout(400);
	const savedRateBefore = await page.evaluate(() => window.__spineStage.state.rate);
	await page.click("#fh-toggle");
	await page.waitForTimeout(400);
	const fhOn = await page.evaluate(() => ({
		fh: window.__spineStage.freeH,
		barHidden: document.getElementById("fh-bar")?.hidden,
		posCount: document.querySelectorAll("#fh-pos .fh-pos-btn").length,
		posLabels: [...document.querySelectorAll("#fh-pos .fh-pos-btn")].map((b) => b.textContent),
		bgm: window.__spineStage.ctBgm,
		sfx: window.__spineStage.ctSfx,
	}));
	ok("Free H aktif: bar tampil, 3 posisi A/B/C, BGM & SFX nyala",
		fhOn.fh.active === true &&
		fhOn.barHidden === false &&
		fhOn.posCount === 3 &&
		fhOn.posLabels.join(",") === "A,B,C" &&
		fhOn.bgm?.paused === false &&
		!!fhOn.sfx?.src?.includes("/peepinghg2-audio/sfx/"),
		JSON.stringify({ posLabels: fhOn.posLabels, anim: fhOn.fh.stageAnim, rate: fhOn.fh.rate, sfx: path.basename(fhOn.sfx?.src || "") }));

	// Geser slider Slow (25) -> Fast (85)
	await page.evaluate(() => {
		const el = document.getElementById("fh-speed");
		el.value = "25";
		el.dispatchEvent(new Event("input", { bubbles: true }));
	});
	await page.waitForTimeout(250);
	const fhSlow = await page.evaluate(() => window.__spineStage.freeH);
	await page.evaluate(() => {
		const el = document.getElementById("fh-speed");
		el.value = "85";
		el.dispatchEvent(new Event("input", { bubbles: true }));
	});
	await page.waitForTimeout(250);
	const fhFast = await page.evaluate(() => ({
		fh: window.__spineStage.freeH,
		sfx: window.__spineStage.ctSfx?.src || "",
	}));
	ok("Free H slider 25→85 ganti SlowLoop→FastLoop, rate naik, SFX fast",
		/SlowLoop/i.test(fhSlow.stageAnim) &&
		/FastLoop/i.test(fhFast.fh.stageAnim) &&
		fhFast.fh.rate > fhSlow.rate &&
		fhFast.sfx.includes("_fast_"),
		JSON.stringify({ slow: fhSlow.stageAnim, slowRate: fhSlow.rate, fast: fhFast.fh.stageAnim, fastRate: fhFast.fh.rate, sfx: path.basename(fhFast.sfx) }));

	// Klik posisi B
	await page.click("#fh-pos .fh-pos-btn:nth-child(2)");
	await page.waitForTimeout(250);
	const fhPosB = await page.evaluate(() => window.__spineStage.freeH);
	ok("Free H klik posisi B ganti ke anim B_*", fhPosB.stageAnim.startsWith("B_"), fhPosB.stageAnim);

	// Klik Climax
	await page.click("#fh-climax");
	await page.waitForTimeout(300);
	const fhClimax = await page.evaluate(() => ({
		fh: window.__spineStage.freeH,
		sfx: window.__spineStage.ctSfx?.src || "",
	}));
	ok("Free H tombol Climax memicu anim Cum, SFX shoot, & 擬音",
		fhClimax.fh.climaxing === true &&
		/Cum/i.test(fhClimax.fh.stageAnim) &&
		fhClimax.sfx.includes("_shoot") &&
		fhClimax.fh.onoCount > 0,
		JSON.stringify({ anim: fhClimax.fh.stageAnim, ono: fhClimax.fh.onoCount, sfx: path.basename(fhClimax.sfx) }));

	// Matikan Free H
	await page.click("#fh-toggle");
	await page.waitForTimeout(250);
	const fhOff = await page.evaluate(() => ({
		fh: window.__spineStage.freeH,
		barHidden: document.getElementById("fh-bar")?.hidden,
	}));
	ok("Free H dimatikan: bar tersembunyi & rate pulih",
		fhOff.fh.active === false && fhOff.barHidden === true && fhOff.fh.rate === savedRateBefore,
		JSON.stringify({ rate: fhOff.fh.rate, expected: savedRateBefore }));

	// Model non-HCG (CG_Ann_Hospital) tidak menampilkan tombol Free H
	await page.evaluate(async (id) => {
		await window.spineStage.switchVariant(id);
	}, "peepinghg2/CG_Ann_Hospital");
	await page.waitForFunction((id) => window.spineStage?.model?.id === id, "peepinghg2/CG_Ann_Hospital", { timeout: 90000 });
	await page.waitForTimeout(300);
	const cgFhHidden = await page.evaluate(() => document.getElementById("fh-toggle")?.hidden);
	ok("CG_Ann_Hospital menyembunyikan tombol Free H", cgFhHidden === true);

	// Iori_Portrait harus menyembunyikan dock timeline
	await page.evaluate(async (id) => {
		await window.spineStage.switchVariant(id);
	}, "peepinghg2/Iori_Portrait");
	await page.waitForFunction((id) => window.spineStage?.model?.id === id, "peepinghg2/Iori_Portrait", { timeout: 90000 });
	await page.waitForTimeout(500);
	const portraitDockHidden = await page.evaluate(() => document.getElementById("ct-timeline")?.hidden);
	ok("Iori_Portrait menyembunyikan dock timeline", portraitDockHidden === true);

	// Video category UI check
	await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
	await page.waitForSelector('#game-list .game[data-key="peepinghg2-video"]', { state: "visible" });
	await page.locator('#game-list .game[data-key="peepinghg2-video"]').click();
	const vId = "peepinghg2-video/rin_holding_cat";
	await page.locator(`#model-list [data-id="${vId}"]`).first().click({ timeout: 30000 });
	await page.waitForFunction((id) => window.spineStage?.model?.id === id, vId, { timeout: 30000 });
	await page.waitForTimeout(800);
	const vEl = await page.evaluate(() => {
		const v = document.querySelector("video");
		return v ? { src: v.getAttribute("src") || v.currentSrc, readyState: v.readyState } : null;
	});
	const vHttp = await fetch(`${BASE}/peepinghg2-video/rin_holding_cat.mp4`, {
		headers: { ...AUTH, Range: "bytes=0-1023" },
	});
	ok("UI video peepinghg2-video memuat + HTTP 200/206",
		!!vEl && (vHttp.status === 200 || vHttp.status === 206),
		JSON.stringify({ vEl, httpStatus: vHttp.status, browserStatuses: videoStatuses }));

	ok("tidak ada aset 404", missing.length === 0, missing.slice(0, 5).join(" | "));
	ok("tidak ada JS error", errors.length === 0, errors.slice(0, 3).join(" | "));
	await browser.close();

	console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "PeepingHG2 ok"}`);
	process.exit(failed.length ? 1 : 0);
})().catch((e) => {
	console.error(e);
	process.exit(1);
});
