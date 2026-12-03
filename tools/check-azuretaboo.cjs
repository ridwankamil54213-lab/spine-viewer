#!/usr/bin/env node
/**
 * Smoke test pembaru Azure Taboo — tools/azuretaboo/update.py.
 *
 * Yang dikunci:
 *   1. Kontrak skrip: --check JSON ok:true dengan version (angka), have,
 *      changed — 1 request HTTP, tanpa mengunduh APK 247 MB.
 *   2. Sumbernya masih benar: versi dari gi.nutaku.com/apk-info/azure-taboo,
 *      APK dari redirect nutaku.net -> cdn1-dl, diekstrak lewat resdown.
 *   3. Terdaftar di UPDATERS + peta UPDATABLE klien, dan dist sudah dibangun.
 *   4. Endpoint /api/update/azuretaboo?mode=check hidup.
 *   5. Tombol "Perbarui aset" benar-benar tampil di game ini (bukan cuma ada
 *      di server) dan halaman game tidak melempar error JS.
 *
 * Sengaja TIDAK menjalankan --apply (247 MB).
 * Run: node tools/check-azuretaboo.cjs   (server on :3000)
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { execFileSync } = require("child_process");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const SCRIPT = path.join(ROOT, "tools", "azuretaboo", "update.py");
const PY = "/srv/venv-spine/bin/python";

const failed = [];
const ok = (label, cond, extra = "") => {
	if (!cond) failed.push(label);
	console.log(`${cond ? "ok  " : "FAIL"} ${label}${extra ? "  -> " + extra : ""}`);
};

function token() {
	const secret = fs.readFileSync(path.join(ROOT, "data", "auth-secret"), "utf8").trim();
	const payload = Buffer.from(JSON.stringify({ u: "admin", t: Date.now() })).toString("base64url");
	return `${payload}.${crypto.createHmac("sha256", secret).update(payload).digest("base64url")}`;
}

(async () => {
	// --- 1. Kontrak skrip --------------------------------------------------
	let chk = null;
	const t0 = Date.now();
	try {
		chk = JSON.parse(execFileSync(PY, [SCRIPT, "--check"], {
			encoding: "utf8", timeout: 120000, stdio: ["ignore", "pipe", "ignore"],
		}));
	} catch (e) {
		/* chk tetap null */
	}
	const elapsed = (Date.now() - t0) / 1000;
	ok("--check mengembalikan JSON ok:true", !!chk && chk.ok === true,
		chk ? JSON.stringify({ v: chk.version, have: chk.have }) : "gagal jalan");
	ok("--check murah (< 30 dtk, tanpa unduh APK)", elapsed < 30, `${elapsed}s`);
	ok("versi APK berbentuk angka", !!chk && Number.isInteger(chk.version),
		String(chk && chk.version));
	ok("have = jumlah folder model", !!chk &&
		chk.have === fs.readdirSync(chk.asset_dir).filter((d) =>
			fs.statSync(path.join(chk.asset_dir, d)).isDirectory()).length,
		`${chk && chk.have}`);
	ok("changed berupa boolean", !!chk && typeof chk.changed === "boolean", String(chk && chk.changed));

	// --- 2. Sumber ---------------------------------------------------------
	const src = fs.readFileSync(SCRIPT, "utf8");
	ok("versi dari gi.nutaku.com/apk-info", /gi\.nutaku\.com\/apk-info\/azure-taboo/.test(src));
	ok("APK lewat redirect nutaku.net (bukan URL hardcode)",
		/app-update\/\?type=apk/.test(src) && /location/i.test(src));
	ok("hanya mengambil herospines + hotfix/spine dari APK",
		/"assets\/prefab\/hero\/herospines\/"/.test(src) &&
		/"assets\/hotfix\/spine\.unity3d"/.test(src));
	ok("ekstraksi lewat tools/resdown.py", /resdown\.py/.test(src) && /"extract"/.test(src));
	ok("APK di-cache per versi (tidak unduh ulang kalau sama)", /os\.path\.exists\(dest\)/.test(src));
	ok("state disimpan setelah apply", /azuretaboo-update-state\.json/.test(src));

	// --- 3. Registrasi -----------------------------------------------------
	const srv = fs.readFileSync(path.join(ROOT, "src", "server.js"), "utf8");
	const block = srv.slice(srv.indexOf("const UPDATERS"), srv.indexOf("const UPDATERS") + 14000);
	ok("azuretaboo terdaftar di UPDATERS", /azuretaboo:\s*\{/.test(block));
	ok("updater punya rescan:true", /azuretaboo:\s*\{[\s\S]{0,300}?rescan:\s*true/.test(block));
	const viewerSrc = fs.readFileSync(path.join(ROOT, "src", "viewer.js"), "utf8");
	ok("azuretaboo ada di peta UPDATABLE klien",
		/azuretaboo:\s*"\/api\/update\/azuretaboo"/.test(viewerSrc));
	ok("bundle klien sudah dibangun ulang (dist memuat azuretaboo)",
		/\/api\/update\/azuretaboo/.test(
			fs.readFileSync(path.join(ROOT, "public", "dist", "viewer.js"), "utf8")));

	// --- 4. Endpoint -------------------------------------------------------
	let http = null;
	try {
		http = await fetch(`${BASE}/api/update/azuretaboo?mode=check`, {
			headers: { cookie: `spine_auth=${token()}` },
		}).then((r) => r.json());
	} catch (e) {
		/* noop */
	}
	ok("GET /api/update/azuretaboo?mode=check ok:true", !!http && http.ok === true,
		http ? JSON.stringify({ ok: http.ok, v: http.version, error: http.error }) : "fetch gagal");

	// --- 5. Tombol di UI ---------------------------------------------------
	let btn = null;
	const pageErrors = [];
	try {
		const api = await fetch(`${BASE}/api/models`, {
			headers: { cookie: `spine_auth=${token()}` },
		}).then((r) => r.json());
		const model = (api.models || []).find((m) => m.game === "azuretaboo");
		if (model) {
			const { chromium } = require("playwright-core");
			const browser = await chromium.launch({ args: ["--no-sandbox"] }).catch(async (e) => {
				const roots = ["/root/.cache/ms-playwright", process.env.HOME + "/.cache/ms-playwright"];
				for (const root of roots) {
					let dirs = [];
					try { dirs = fs.readdirSync(root).filter((d) => d.startsWith("chromium")); } catch { /* noop */ }
					for (const dir of dirs) {
						const exe = path.join(root, dir, "chrome-linux", "chrome");
						if (fs.existsSync(exe)) return chromium.launch({ executablePath: exe, args: ["--no-sandbox"] });
					}
				}
				throw e;
			});
			const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
			await ctx.addCookies([{ name: "spine_auth", value: token(), url: BASE }]);
			const page = await ctx.newPage();
			page.on("pageerror", (e) => pageErrors.push(String(e).slice(0, 80)));
			const permalink = BASE + "/?v=" +
				Buffer.from(JSON.stringify({ v: 1, g: "azuretaboo", m: model.id })).toString("base64url");
			await page.goto(permalink, { waitUntil: "load" });
			await page.waitForFunction("window.__spineStage && window.__spineStage.spine", null, { timeout: 30000 })
				.catch(() => {});
			btn = await page.evaluate(() => {
				const b = document.getElementById("update-check");
				return b ? { hidden: b.hidden, visible: !!(b.offsetWidth || b.offsetHeight) } : null;
			});
			await browser.close();
		}
	} catch (e) {
		btn = { error: String(e).slice(0, 80) };
	}
	ok("tombol \"Perbarui aset\" tampil di game azuretaboo",
		!!btn && btn.hidden === false && btn.visible === true, JSON.stringify(btn));
	ok("0 error JS di halaman game", pageErrors.length === 0, pageErrors.slice(0, 2).join(" | "));

	console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "Pembaru azuretaboo ok"}`);
	process.exit(failed.length ? 1 : 0);
})().catch((e) => {
	console.error(e);
	process.exit(1);
});
