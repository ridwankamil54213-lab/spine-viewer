#!/usr/bin/env node
/**
 * Regresi Sugar-Mommied by a Fox Babe (Steam 4424120).
 *
 * Memverifikasi:
 *   - 17 rig animasi (8 Live2D Cubism 5.0 H-Scenes + 9 Spine 4.3.26 rigs)
 *   - Validasi runtime nyata: Live2DCubismCore 5.1.0 (.moc3 + motions + exprs + physics3)
 *     dan @esotericsoftware/spine-pixi-v7 4.3 (.atlas + .json + composite skins + ctScene)
 *   - 263 CG WebP (events, date, dynamic, qcg, bg), 0 CJK
 *   - 6 video WebM (5 prequel comic EN + ending theme)
 *   - Endpoint HTTP 200 (model, CG, video, audio Opus, ikon _game)
 *   - Render browser Playwright Chromium jika binary Chromium tersedia
 *
 * Run: BASE_URL=http://127.0.0.1:3000 node tools/check-sugarmommyfox.cjs
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const vm = require("vm");
const spine43 = require("@esotericsoftware/spine-pixi-v7");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const ASSETS = path.join(ROOT, "assets");

function token() {
	const secret = fs.readFileSync(path.join(ROOT, "data", "auth-secret"), "utf8").trim();
	const payload = Buffer.from(JSON.stringify({ u: "admin", t: Date.now() })).toString("base64url");
	const sig = crypto.createHmac("sha256", secret).update(payload).digest("base64url");
	return `${payload}.${sig}`;
}
const AUTH = { cookie: `spine_auth=${token()}` };

const failed = [];
const ok = (label, cond, extra = "") => {
	if (!cond) failed.push(`${label}${extra ? " -> " + extra : ""}`);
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

function loadCubismCore() {
	return new Promise((resolve) => {
		const code = fs.readFileSync(path.join(ROOT, "public/vendor/live2dcubismcore.min.js"), "utf8");
		const ctx = {
			console, Math, Int8Array, Uint8Array, Int16Array, Uint16Array, Int32Array, Uint32Array,
			Float32Array, Float64Array, ArrayBuffer, DataView, WebAssembly, Buffer,
			performance: { now: () => Date.now() }, setTimeout, clearTimeout, TextDecoder, TextEncoder,
			document: {}, location: { href: "" },
		};
		ctx.window = ctx;
		ctx.self = ctx;
		vm.runInNewContext(code, ctx);
		setTimeout(() => resolve(ctx.Live2DCubismCore), 250);
	});
}

(async () => {
	const metaPath = path.join(ROOT, "data", "sugarmommyfox-meta.json");
	const rawMeta = fs.readFileSync(metaPath, "utf8");
	const meta = JSON.parse(rawMeta);
	const CJK = /[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]/;
	ok("metadata 0 CJK", !CJK.test(rawMeta));

	const l2iPath = path.join(ROOT, "data", "sugarmommyfox-live2d-interactive.json");
	const rawL2i = fs.readFileSync(l2iPath, "utf8");
	const l2iMap = JSON.parse(rawL2i);
	ok("live2d-interactive 0 CJK & 8 scenes", !CJK.test(rawL2i) && Object.keys(l2iMap).length === 8,
		String(Object.keys(l2iMap).length));

	// 1. Live2DCubismCore 5.1.0 + Spine 4.3 runtime validation
	const Core = await loadCubismCore();
	for (const [mid, rec] of Object.entries(meta.models)) {
		const folder = mid.split("/")[1];
		const dir = path.join(ASSETS, "sugarmommyfox", folder);
		if (rec.rig === "live2d") {
			const buf = fs.readFileSync(path.join(dir, `${folder}.moc3`));
			const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
			const moc = Core.Moc.fromArrayBuffer(ab);
			const ver = moc ? Core.Version.csmGetMocVersion(moc, ab) : -1;
			const model = moc ? Core.Model.fromMoc(moc) : null;
			if (model) model.update();
			const dCount = model ? model.drawables.count : 0;
			const pSet = new Set(model ? model.parameters.ids : []);
			const mfiles = fs.readdirSync(path.join(dir, "motions")).filter((f) => f.endsWith(".motion3.json"));
			const actFiles = mfiles.filter((f) => f.startsWith("act_"));
			let badAct = 0;
			for (const af of actFiles) {
				const mj = JSON.parse(fs.readFileSync(path.join(dir, "motions", af), "utf8"));
				if (!mj.Curves?.length || !(mj.Meta?.Duration > 0)) badAct++;
			}
			const hasPhys = fs.existsSync(path.join(dir, `${folder}.physics3.json`));
			const cfg = l2iMap[mid];
			let badRefs = 0;
			if (cfg) {
				for (const a of cfg.actions || []) {
					for (const [pid] of [...(a.prep || []), ...(a.requires || [])]) if (!pSet.has(pid)) badRefs++;
					if (a.drag?.px && !pSet.has(a.drag.px)) badRefs++;
					if (a.drag?.py && !pSet.has(a.drag.py)) badRefs++;
					for (const s of a.sfx || []) if (!fs.existsSync(path.join(ASSETS, s.replace(/^\//, "")))) badRefs++;
					for (const v of a.voices || []) if (v.url && !fs.existsSync(path.join(ASSETS, v.url.replace(/^\//, "")))) badRefs++;
				}
				for (const t of cfg.toggles || []) {
					for (const [pid] of t.params || []) if (!pSet.has(pid)) badRefs++;
				}
			}
			ok(`Live2D runtime ${folder}`,
				!!moc && ver === 5 && !!model && dCount > 50 && actFiles.length >= 4 && badAct === 0 && hasPhys && !!cfg && badRefs === 0,
				`v${ver} drawables=${dCount} motions=${mfiles.length} (act=${actFiles.length}) toggles=${cfg?.toggles?.length || 0} badRefs=${badRefs}`);
			if (model) model.release();
			if (moc) moc._release();
		} else {
			const atlas = new spine43.TextureAtlas(fs.readFileSync(path.join(dir, `${folder}.atlas`), "utf8"));
			for (const p of atlas.pages) {
				p.setTexture({ getImage: () => ({ width: p.width, height: p.height }), setFilters: () => {}, setWraps: () => {} });
			}
			const sd = new spine43.SkeletonJson(new spine43.AtlasAttachmentLoader(atlas))
				.readSkeletonData(JSON.parse(fs.readFileSync(path.join(dir, `${folder}.json`), "utf8")));
			const skins = sd.skins.map((s) => s.name);
			const anims = sd.animations.map((a) => a.name);
			ok(`Spine 4.3 runtime ${folder}`,
				sd.bones.length > 0 && anims.length > 0 &&
				(!rec.defaultSkin || skins.includes(rec.defaultSkin)) &&
				(!rec.defaultAnim || anims.includes(rec.defaultAnim)),
				`v${sd.version} bones=${sd.bones.length} skins=${skins.length} anims=${anims.length}`);
		}
	}

	// 2. API & HTTP asset checks
	const res = await fetch(`${BASE}/api/models?refresh=1`, { headers: AUTH }).then((r) => r.json());
	const models = res.models || [];
	const rigs = models.filter((m) => m.game === "sugarmommyfox");
	const cgs = models.filter((m) => m.game === "sugarmommyfox-cg");
	const vids = models.filter((m) => m.game === "sugarmommyfox-video");
	ok("API 17 rigs (8 Live2D + 9 Spine)", rigs.length === 17, String(rigs.length));
	const l2dWithInt = rigs.filter((m) => m.format === "live2d" && m.l2dInt?.actions?.length >= 4 && (m.animations || []).some((a) => a.startsWith("act_")));
	ok("API 8 Live2D punya l2dInt + act_* motions", l2dWithInt.length === 8, `${l2dWithInt.length}/8`);
	ok("API 263 CG WebP", cgs.length === 263, String(cgs.length));
	ok("API 6 videos WebM", vids.length === 6, String(vids.length));

	for (const u of [
		"/thumbs/_game/sugarmommyfox.png",
		"/thumbs/_game/sugarmommyfox-cg.png",
		"/thumbs/_game/sugarmommyfox-video.png",
		"/sugarmommyfox-audio/voice/Dirtytalk493.opus",
		"/sugarmommyfox-audio/bgm/BGM03_B.opus",
		"/assets/sugarmommyfox-video/comic/P0106_En.webm",
	]) {
		const r = await fetch(BASE + u, { method: "HEAD", headers: AUTH });
		ok(`HTTP 200 ${u}`, r.status === 200, String(r.status));
	}

	// 3. Optional headless browser check when Chromium is installed
	const exe = installedChromium();
	if (exe) {
		const browser = await chromium.launch({
			executablePath: exe,
			args: ["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader-webgl", "--enable-unsafe-swiftshader"],
		});
		const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
		const u = new URL(BASE);
		await ctx.addCookies([{ name: "spine_auth", value: token(), domain: u.hostname, path: "/" }]);
		const page = await ctx.newPage();
		const errs = [];
		page.on("pageerror", (e) => errs.push(String(e)));
		await page.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
		await page.waitForSelector(`#game-list .game[data-key="sugarmommyfox"]`, { state: "visible" });
		await page.locator(`#game-list .game[data-key="sugarmommyfox"]`).click();
		for (const id of ["sugarmommyfox/GameCG01_Massage", "sugarmommyfox/GameCG09_HotSpring"]) {
			await page.locator(`#model-list [data-id="${id}"]`).first().click();
			await page.waitForFunction((want) => window.spineStage?.model?.id === want && !!window.spineStage?.spine, id, { timeout: 60000 });
		}
		await browser.close();
		ok("browser render 0 pageerror", errs.length === 0, errs.join(" | "));
	} else {
		console.log("skip browser render check (Chromium binary not installed on host)");
	}

	if (failed.length) {
		console.error(`\nFAILED (${failed.length}):\n  - ` + failed.join("\n  - "));
		process.exit(1);
	}
	console.log("\nALL SUGAR-MOMMIED BY A FOX BABE CHECKS PASSED!");
})();
