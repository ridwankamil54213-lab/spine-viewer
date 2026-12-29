#!/usr/bin/env node
/**
 * Regresi: log pembaruan tidak boleh hilang atau salah tampil "Selesai."
 * sebelum job server benar-benar selesai.
 *
 * Mensimulasikan urutan respons /status:
 *   1) jobId=7 running + log berisi                    -> tampil
 *   2) HTTP 429 JSON tanpa `running`                   -> BUKAN "Selesai."
 *   3) jobId=7 running TANPA field `log`               -> jangan kosongkan log
 *   4) HTTP 502 JSON tanpa `running`                   -> BUKAN "Selesai."
 *   5) jobId=6 running:false (sisa job lama)           -> abaikan, BUKAN "Selesai."
 *   6) body kosong (fetch gagal)                       -> jangan hentikan polling
 *   7) jobId=7 running + log bertambah                 -> harus tetap muncul
 *   8) jobId=7 running:false + log final               -> baru "Selesai."
 *
 * Juga menguji 40 request cepat langsung ke /api/update/arkrecode/status
 * di server nyata untuk memastikan bebas HTTP 429.
 *
 * Usage: node tools/check-update-log.cjs
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { chromium } = require("playwright-core");

const ROOT = path.resolve(__dirname, "..");
const BASE = process.env.SPINE_URL || "http://127.0.0.1:3000";
const ok = (m) => console.log("ok   " + m);
const fail = (m) => { console.error("FAIL " + m); process.exitCode = 1; };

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
	try {
		return await chromium.launch({ args: ["--no-sandbox"] });
	} catch {
		const exe = installedChromium();
		if (!exe) throw new Error("Chromium binary not found");
		return chromium.launch({ args: ["--no-sandbox"], executablePath: exe });
	}
}

(async () => {
	const tok = authToken();
	const authHeader = tok ? { cookie: `spine_auth=${tok}` } : {};

	// 1. Live rate-limit exemption check: 40 rapid GET /status must all be 200.
	const statuses = await Promise.all(
		Array.from({ length: 40 }, () =>
			fetch(`${BASE}/api/update/arkrecode/status`, { headers: authHeader, cache: "no-store" })
				.then((r) => r.status)
		)
	);
	const badStatuses = statuses.filter((s) => s !== 200);
	if (badStatuses.length) {
		return fail(`GET /api/update/arkrecode/status kena status non-200: ${JSON.stringify(badStatuses.slice(0, 10))}`);
	}
	ok("40 request cepat /api/update/arkrecode/status semuanya HTTP 200 (bebas 429)");

	// 2. Browser regression for log & premature "Selesai."
	const browser = await launchBrowser();
	const ctx = await browser.newContext({ viewport: { width: 1400, height: 900 } });
	if (tok) {
		await ctx.addCookies([{ name: "spine_auth", value: tok, domain: "127.0.0.1", path: "/" }]);
	}
	const page = await ctx.newPage();
	const jsErrors = [];
	page.on("pageerror", (e) => jsErrors.push(e.message));
	page.on("dialog", (d) => d.accept());

	await page.addInitScript(() => {
		const orig = window.fetch.bind(window);
		const J = (o, status = 200) => new Response(JSON.stringify(o), {
			status, headers: { "Content-Type": "application/json" },
		});
		window.__statusSeq = 0;
		window.fetch = async (url, opts) => {
			const u = String(url);
			if (u.includes("/api/update/")) {
				if (u.includes("mode=check")) return J({ ok: true, changed: true, new: 1 });
				if (u.includes("mode=apply")) return J({ started: true, jobId: 7 });
				if (u.includes("/status")) {
					const seq = window.__statusSeq++;
					const states = [
						{ status: 200, body: { jobId: 7, running: true, game: "bd2", log: ["baris 1"] } },
						{ status: 429, body: { error: "Terlalu banyak permintaan. Coba lagi sebentar." } },
						{ status: 200, body: { jobId: 7, running: true, game: "bd2" } },
						{ status: 502, body: { error: "Bad Gateway" } },
						{ status: 200, body: { jobId: 6, running: false, game: "bd2", result: { ok: true }, log: ["lama"] } },
						null,
						{ status: 200, body: { jobId: 7, running: true, game: "bd2", log: ["baris 1", "baris 2"] } },
						{ status: 200, body: { jobId: 7, running: false, game: "bd2", result: { ok: true }, log: ["baris 1", "baris 2", "selesai"] } },
					];
					const pick = states[Math.min(seq, states.length - 1)];
					return pick === null ? new Response("", { status: 200 }) : J(pick.body, pick.status);
				}
			}
			return orig(url, opts);
		};
	});

	await page.goto(BASE + "/", { waitUntil: "domcontentloaded", timeout: 60000 });
	await page.waitForSelector('.game[data-key="bd2"]', { timeout: 60000 });
	await page.click('.game[data-key="bd2"]');
	await page.waitForSelector("#update-check:not([hidden])", { timeout: 30000 });
	await page.click("#update-check");

	const samples = [];
	for (let i = 0; i < 60; i++) {
		await page.waitForTimeout(450);
		const s = await page.evaluate(() => ({
			seq: window.__statusSeq || 0,
			text: document.getElementById("update-log-view")?.textContent ?? "",
			status: document.getElementById("update-log-status")?.textContent ?? "",
		}));
		samples.push(s);
		if (s.status.includes("Selesai.") || s.status.includes("Gagal:")) break;
	}
	await browser.close();

	const texts = samples.map((s) => s.text);
	const firstFilled = texts.findIndex((t) => t.trim().length > 0);
	if (firstFilled < 0) return fail("log tidak pernah terisi");
	ok("log terisi pada sample #" + firstFilled + ": " + JSON.stringify(texts[firstFilled]));

	const vanished = texts.findIndex((t, i) => i > firstFilled && t.trim().length === 0);
	if (vanished >= 0) return fail("log menghilang pada sample #" + vanished + " sebelum selesai");
	ok("log tidak pernah kosong lagi setelah terisi (" + texts.length + " sample)");

	const premature = samples.find((s) => s.status.includes("Selesai.") && !s.text.includes("selesai"));
	if (premature) {
		return fail("status tampil 'Selesai.' terlalu cepat (seq=" + premature.seq + "): " + JSON.stringify(premature));
	}
	ok("status TIDAK pernah tampil 'Selesai.' sebelum jobId=7 running:false");

	const last = texts[texts.length - 1] || "";
	if (!last.includes("selesai")) return fail("log akhir tidak memuat hasil: " + JSON.stringify(last.slice(-140)));
	ok("log akhir memuat baris 'selesai'");

	const finalStatus = samples[samples.length - 1].status || "";
	if (!finalStatus.includes("Selesai.")) return fail("status akhir: " + finalStatus);
	ok("status akhir 'Selesai.'");

	if (jsErrors.length) return fail("JS error: " + jsErrors.slice(0, 2).join(" | "));
	ok("0 JS error");
	console.log("\nLog pembaruan ok");
})().catch((e) => { console.error("FATAL " + e.message); process.exit(1); });
