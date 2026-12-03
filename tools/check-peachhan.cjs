#!/usr/bin/env node
/**
 * Smoke test pembaru FREYA 夢姬 (peachhan) — tools/peachhan/update.py.
 *
 * Yang dikunci:
 *   1. Kontrak skrip: --check mengembalikan JSON ok:true dengan version,
 *      bundles, have, changed — tanpa mengunduh bundle apa pun.
 *   2. Sumbernya masih benar: BASE = asset.peachhan.com/mgameasset/
 *      m1productionasset/Android + version.json memuat assetBundleMetadatas
 *      berisi hash per bundle (itu yang dipakai untuk deteksi perubahan).
 *   3. Inkremental: cache divalidasi lewat hash, bukan cuma "berkas ada".
 *   4. Terdaftar di UPDATERS dengan rescan:true.
 *   5. Endpoint HTTP /api/update/peachhan?mode=check hidup.
 *
 * Sengaja TIDAK menjalankan --apply (≈936 MB unduhan).
 * Run: node tools/check-peachhan.cjs   (server on :3000)
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { execFileSync } = require("child_process");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.BASE_URL || "http://127.0.0.1:3000";
const SCRIPT = path.join(ROOT, "tools", "peachhan", "update.py");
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
	ok("--check murah (< 30 dtk, tanpa unduh bundle)", elapsed < 30, `${elapsed}s`);
	ok("versi berbentuk angka", !!chk && Number.isInteger(chk.version), String(chk && chk.version));
	ok("jumlah bundle masuk akal (>= 100)", !!chk && chk.bundles >= 100, String(chk && chk.bundles));
	ok("have = jumlah folder model", !!chk &&
		chk.have === fs.readdirSync(chk.asset_dir).filter((d) =>
			fs.statSync(path.join(chk.asset_dir, d)).isDirectory()).length,
		`${chk && chk.have}`);
	ok("changed berupa boolean", !!chk && typeof chk.changed === "boolean", String(chk && chk.changed));
	ok("melaporkan bundle yang belum diekstrak",
		!!chk && Number.isInteger(chk.missing_count) && chk.missing_count >= 0,
		String(chk && chk.missing_count));

	// --- 2. Sumber ---------------------------------------------------------
	const src = fs.readFileSync(SCRIPT, "utf8");
	ok("pakai CDN terbuka peachhan + version.json",
		/asset\.peachhan\.com\/mgameasset\/m1productionasset\/Android/.test(src) &&
		/version\.json/.test(src));
	ok("deteksi perubahan lewat hash bundle, bukan nama berkas",
		/assetBundleMetadatas/.test(src) &&
		/old\.get\(k\) != meta\[k\]\.get\("hash"\)/.test(src));
	ok("cache basi dihapus sebelum ekstrak", /os\.replace\(tmp, dest\)/.test(src));
	ok("state disimpan setelah apply", /peachhan-update-state\.json/.test(src) &&
		/with open\(STATE, "w"/.test(src));
	ok("stdout JSON, progres ke stderr", /print\(msg, file=sys\.stderr/.test(src) &&
		/print\(json\.dumps/.test(src));

	// --- 3. Registrasi -----------------------------------------------------
	const srv = fs.readFileSync(path.join(ROOT, "src", "server.js"), "utf8");
	const block = srv.slice(srv.indexOf("const UPDATERS"), srv.indexOf("const UPDATERS") + 12000);
	ok("peachhan terdaftar di UPDATERS", /peachhan:\s*\{/.test(block));
	ok("updater punya rescan:true", /peachhan:\s*\{[\s\S]{0,300}?rescan:\s*true/.test(block));

	// --- 4. Endpoint -------------------------------------------------------
	let http = null;
	try {
		http = await fetch(`${BASE}/api/update/peachhan?mode=check`, {
			headers: { cookie: `spine_auth=${token()}` },
		}).then((r) => r.json());
	} catch (e) {
		/* noop */
	}
	ok("GET /api/update/peachhan?mode=check ok:true", !!http && http.ok === true,
		http ? JSON.stringify({ ok: http.ok, v: http.version, error: http.error }) : "fetch gagal");

	// --- 5. Tombol di UI ---------------------------------------------------
	// Server bisa punya UPDATERS tapi tombolnya tetap hilang kalau peta
	// UPDATABLE di src/viewer.js (klien) tidak diisi — persis bug yang pernah
	// kejadian — jadi yang diuji di sini yang dilihat pengguna.
	const viewerSrc = fs.readFileSync(path.join(ROOT, "src", "viewer.js"), "utf8");
	ok("peachhan ada di peta UPDATABLE klien",
		/peachhan:\s*"\/api\/update\/peachhan"/.test(viewerSrc));
	ok("bundle klien sudah dibangun ulang (dist memuat peachhan)",
		/\/api\/update\/peachhan/.test(
			fs.readFileSync(path.join(ROOT, "public", "dist", "viewer.js"), "utf8")));

	let btn = null;
	let pageErrors = [];
	try {
		const api = await fetch(`${BASE}/api/models`, {
			headers: { cookie: `spine_auth=${token()}` },
		}).then((r) => r.json());
		const model = (api.models || []).find((m) => m.game === "peachhan");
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
			await ctx.addCookies([{
				name: "spine_auth", value: token(), url: BASE,
			}]);
			const page = await ctx.newPage();
			page.on("pageerror", (e) => pageErrors.push(String(e).slice(0, 80)));
			const permalink = BASE + "/?v=" +
				Buffer.from(JSON.stringify({ v: 1, g: "peachhan", m: model.id })).toString("base64url");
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
	ok("tombol \"Perbarui aset\" tampil di game peachhan",
		!!btn && btn.hidden === false && btn.visible === true, JSON.stringify(btn));
	ok("0 error JS di halaman game", pageErrors.length === 0, pageErrors.slice(0, 2).join(" | "));

	console.log(`\n${failed.length ? "GAGAL: " + failed.join(" | ") : "Pembaru peachhan ok"}`);
	process.exit(failed.length ? 1 : 0);
})().catch((e) => {
	console.error(e);
	process.exit(1);
});
