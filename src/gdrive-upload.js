"use strict";

/**
 * Unggah hasil `--apply` ke GDrive, langsung di job yang sama.
 *
 * Tujuannya: sekali klik "Terapkan" di UI, aset baru/berubah ikut ter-backup
 * ke Shared Drive (folder library 1zRly3eeewcrgdIe3bOUQUmyWUXXIwnzo). Dulu
 * ini harus dilakukan manual — itulah yang bikin BD2 kelewat saat diunduh
 * ulang dari repo.
 *
 * Cara kerja:
 *  1. Catat `sinceMs` = waktu apply dimulai.
 *  2. Sesudah apply sukses, cari root (folder tingkat-1 di assets/ atau
 *     public/thumbs/) yang punya berkas lebih baru dari `sinceMs`.
 *  3. Gabungkan dengan STATIC_ROOTS (peta eksplisit per updater) supaya
 *     berkas yang mtime-nya dipreservasi / sudah hilang di remote tetap
 *     terdeteksi rclone.
 *  4. Jalankan `rclone copy <root> <remote>:<tujuan>` per root, berurutan.
 *     `copy` (bukan `sync`) sengaja: TIDAK pernah menghapus berkas di remote.
 *     rclone membandingkan size + mtime, jadi root 9,3 GB tetap murah — cuma
 *     berkas yang benar-benar beda yang diunggah.
 *
 * Layout remote (satu --drive-root-folder-id):
 *   assets/<root>/...        -> gdrive:<root>/...
 *   public/thumbs/<root>/... -> gdrive:thumbs/<root>/...
 *
 * Konfigurasi lewat env (semua punya default yang aman):
 *   GDRIVE_UPLOAD=0                  matikan fitur
 *   GDRIVE_REMOTE=gdrive            nama remote rclone
 *   GDRIVE_ROOT_ID=<id>             folder library di Shared Drive
 *   RCLONE_BIN=/usr/bin/rclone      path absolut (PATH systemd bisa beda)
 *   GDRIVE_UPLOAD_TIMEOUT_MS=<ms>   timeout per root (default 45 menit)
 *   GDRIVE_UPLOAD_GLOBAL_MS=<ms>    pagar total semua root (default 90 menit)
 *
 * Kredensial TIDAK disimpan di sini: rclone memakai config milik user
 * (~/.config/rclone/rclone.conf, 0600) lewat HOME proses.
 */
const { spawn, spawnSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const ROOT = path.resolve(__dirname, "..");
const RCLONE = process.env.RCLONE_BIN || "/usr/bin/rclone";
const REMOTE = process.env.GDRIVE_REMOTE || "gdrive";
const ROOT_ID = process.env.GDRIVE_ROOT_ID || "1zRly3eeewcrgdIe3bOUQUmyWUXXIwnzo";
const ENABLED = process.env.GDRIVE_UPLOAD !== "0";
// Batas per-root. Root berisi ribuan berkas kecil (klip audio) butuh jatah
// sendiri; dulu satu deadline 30 mnt dipakai bareng sehingga root TERAKHIR
// selalu kehabisan waktu. Pagar global tetap ada supaya totalnya terikat.
const TIMEOUT_MS = Number(process.env.GDRIVE_UPLOAD_TIMEOUT_MS) || 45 * 60 * 1000;
const GLOBAL_MS = Number(process.env.GDRIVE_UPLOAD_GLOBAL_MS) || 90 * 60 * 1000;
const MULTI_SA = process.env.GDRIVE_MULTI_SA !== "0";
const SA_CONCURRENCY = Math.max(1, Number(process.env.GDRIVE_SA_CONCURRENCY) || 25);
const SA_MIN_FILES = Math.max(2, Number(process.env.GDRIVE_SA_MIN_FILES) || 20);

const RCLONE_ARGS = [
	"--fast-list",
	"--transfers", "8",
	"--checkers", "16",
	"--drive-chunk-size", "64M",
	"--retries", "5",
	"--low-level-retries", "20",
	"--stats", "15s",
	"--stats-one-line",
	// Tanpa ini stats rclone berada di level INFO dan panel log terasa beku
	// selama upload besar (tidak ada baris baru selama beberapa menit).
	"--log-level", "INFO",
];

const SHARD_RCLONE_ARGS = [
	"--no-traverse",
	"--transfers", "4",
	"--checkers", "8",
	"--drive-chunk-size", "32M",
	"--retries", "5",
	"--low-level-retries", "20",
	"--log-level", "ERROR",
];

/**
 * Root yang DITULIS tiap updater. Ini bukan daftar semua game — cuma folder
 * yang perlu dicek ke remote meski tidak ada berkas yang mtime-nya berubah
 * (mis. unduhan yang mempertahankan timestamp asli). Root yang baru muncul
 * (game yang belum punya aset) tetap terdeteksi lewat changedRoots().
 */
const STATIC_ROOTS = {
	arkrecode: { assets: ["arkrecode", "arkrecode-cg"] },
	shoujoukaisen: { assets: ["shoujoukaisen"] },
	pokerfate: { assets: ["pokerfate"] },
	"mitao-utopia": { assets: ["mitao-utopia"], thumbs: ["mitao-utopia"] },
	crosscore: {
		assets: ["crosscore", "crosscore-cg"],
		// crosscore-render = potret hasil render-tools, bukan unduhan sumber.
		thumbs: ["crosscore", "crosscore-render"],
		// media = folder di bawah public/, tujuannya gdrive:<path> yang sama.
		media: ["audio/crosscore"],
	},
	catshinobi: { assets: ["catshinobi"] },
	peachhan: { assets: ["peachhan"] },
	azuretaboo: { assets: ["azuretaboo"] },
	bd2: { assets: ["bd2", "bd2-char"], thumbs: ["bd2"] },
	azurlane: { assets: ["azurlane"] },
	"azurlane-l2d": { assets: ["azurlane-l2d"] },
	"gfl-live2d": { assets: ["gfl-live2d"], thumbs: ["gfl-live2d"] },
	"morningmist": { assets: ["morningmist"], thumbs: ["morningmist"] },
	nikke: { assets: ["nikke"], thumbs: ["nikke", "nikke-nkas"] },
	alliancesages: { assets: ["alliancesages", "alliancesages-cg"] },
	mcs18: { assets: ["mcs18"] },
	ivntight: { assets: ["ivntight"] },
	arknights: { assets: ["arknights"] },
	stellasora: { assets: ["stellasora", "stellasora-l2d"] },
	zonenova: { assets: ["zonenova"] },
	sinphantom: { assets: ["sinphantom"], thumbs: ["sinphantom"] },
	megahare: { assets: ["megahare"], thumbs: ["megahare"] },
	guardiantales: { assets: ["guardiantales"], thumbs: ["guardiantales"] },
	mbrace: { assets: ["mbrace"], thumbs: ["mbrace"] },
	mla: { assets: ["mla"], thumbs: ["mla"] },
	girlwars: { assets: ["girlwars", "girlwars-l2d"] },
	lostsword: { assets: ["lostsword"], thumbs: ["lostsword", "lostsword-prydwen"] },
	"lostsword-video": { assets: ["lostsword-video"] },
	eroera: { assets: ["eroera"], thumbs: ["eroera"] },
	mercenary: { assets: ["mercenary"] },
	dragontravelers: { assets: ["dragontravelers"] },
	projectqt: { assets: ["projectqt"] },
	sexdriveisekai: { assets: ["sexdriveisekai"] },
	starlust: { assets: ["starlust"], thumbs: ["starlust"] },
	stellaraffinity: { assets: ["stellaraffinity"] },
	goddessparadise: { assets: ["goddessparadise"] },
	deposegirls: { assets: ["deposegirls"] },
	echocalypse: { assets: ["echocalypse"] },
	"dotabyss-l2d": { assets: ["dotabyss-l2d"] },
	siprj: { assets: ["siprj", "siprj-l2d"] },
	soultide: { assets: ["soultide", "soultide-l2d"] },
	ragnador: { assets: ["ragnador"] },
	tenkafuma: { assets: ["tenkafuma"] },
	cherrytale: { assets: ["cherrytale"] },
	koihimetaisen: { assets: ["koihimetaisen"] },
	agentx: { assets: ["agentx", "agentx-video"] },
	legeclo: { assets: ["legeclo", "legeclo-video"] },
	lastorigin: { assets: ["lastorigin"] },
	orisries: { assets: ["orisries"] },
	majsoul: { assets: ["majsoul"] },
	everlusting: { assets: ["everlusting"] },
	kamihime: { assets: ["kamihime"], thumbs: ["kamihime"] },
	mergemaidcafe: { assets: ["mergemaidcafe"] },
	taimaninrpgx: { assets: ["taimaninrpgx", "taimaninrpgx-r18", "taimaninrpgx-l2d"] },
	twinklestarknights: {
		assets: ["twinklestarknights", "twinklestarknights-r18"],
		thumbs: ["twinklestarknights", "twinklestarknights-r18"],
	},
	swordmaster: {
		assets: ["swordmaster"],
		thumbs: ["swordmaster"],
	},
	apexgirls: {
		assets: ["apexgirls"],
		thumbs: ["apexgirls"],
	},
	xingjie: {
		assets: ["xingjie"],
		thumbs: ["xingjie"],
	},
	girlspact: {
		assets: ["girlspact", "girlspact-l2d"],
		thumbs: ["girlspact", "girlspact-l2d"],
	},
	"mad-drama": { assets: ["mad-drama"] },
	muvluv: { assets: ["muvluv"] },
	epic7: {
		assets: ["epic7", "epic7-combat", "epic7-skill", "epic7-wallpaper"],
		thumbs: ["epic7", "epic7-filters"],
	},
	chaoszero: {
		assets: ["chaoszero", "czn-cards"],
		thumbs: ["chaoszero", "czn-ui"],
	},
	talesofangels: { assets: ["talesofangels"] },
	hazereverb: { assets: ["hazereverb"] },
	destinychild: { assets: ["destinychild"] },
	reverse1999: {
		assets: ["reverse1999", "reverse1999-l2d"],
		thumbs: ["reverse1999", "reverse1999-l2d"],
	},
	counterside: {
		assets: ["counterside", "counterside-chibi"],
	},
	codenexia: {
		assets: ["codenexia"],
		thumbs: ["codenexia"],
	},
	isekaislowlife: {
		assets: ["isekaislowlife"],
		thumbs: ["isekaislowlife"],
	},
	asharms: {
		assets: ["asharms", "asharms-l2d"],
		thumbs: ["asharms", "asharms-l2d"],
	},
	kingofkinks: {
		assets: ["kingofkinks", "kingofkinks-r18", "kingofkinks-cg", "kingofkinks-video"],
	},
};

function staticRoots(game) {
	const r = STATIC_ROOTS[game] || {};
	return {
		assets: new Set(r.assets || []),
		thumbs: new Set(r.thumbs || []),
		media: new Set(r.media || []),
	};
}

/** Root dengan berkas yang mtime-nya >= sinceMs (satu proses `find`). */
function changedRoots(sinceMs) {
	const out = { assets: new Set(), thumbs: new Set() };
	const ref = path.join(os.tmpdir(), `spine-upload-ref-${process.pid}.tmp`);
	try {
		fs.writeFileSync(ref, "");
		// Mundur 2 dtk supaya berkas yang ditulis tepat di detik mulai apply
		// tidak terlewat karena pembulatan timestamp.
		const sec = (sinceMs - 2000) / 1000;
		fs.utimesSync(ref, sec, sec);
		const r = spawnSync(
			"find", ["assets", "public/thumbs", "-type", "f", "-newer", ref, "-print"],
			{ cwd: ROOT, encoding: "utf8", maxBuffer: 64 * 1024 * 1024, timeout: 120000 },
		);
		if (r.error) return out;
		for (const line of String(r.stdout || "").split(/\r?\n/)) {
			const p = line.trim().split("/");
			if (p[0] === "assets" && p.length > 2) out.assets.add(p[1]);
			else if (p[0] === "public" && p[1] === "thumbs" && p.length > 3) out.thumbs.add(p[2]);
		}
	} catch {
		/* find gagal -> tetap pakai STATIC_ROOTS */
	} finally {
		try { fs.unlinkSync(ref); } catch { /* abaikan */ }
	}
	return out;
}

function buildJobs(game, sinceMs) {
	const roots = staticRoots(game);
	const dyn = changedRoots(sinceMs);
	for (const r of dyn.assets) roots.assets.add(r);
	for (const r of dyn.thumbs) roots.thumbs.add(r);
	const jobs = [];
	for (const r of [...roots.assets].sort()) {
		const src = path.join(ROOT, "assets", r);
		if (fs.existsSync(src)) jobs.push({ src, dst: `${REMOTE}:${r}`, label: `assets/${r}` });
	}
	for (const r of [...roots.thumbs].sort()) {
		const src = path.join(ROOT, "public", "thumbs", r);
		if (fs.existsSync(src)) {
			jobs.push({ src, dst: `${REMOTE}:thumbs/${r}`, label: `thumbs/${r}` });
		}
	}
	// Klip suara / media lain di bawah public/ (bukan assets/).
	for (const r of [...roots.media].sort()) {
		const src = path.join(ROOT, "public", r);
		if (fs.existsSync(src)) {
			jobs.push({ src, dst: `${REMOTE}:${r}`, label: `public/${r}` });
		}
	}
	return jobs;
}

function runRclone(job, onLine, timeoutMs) {
	const started = Date.now();
	return new Promise((resolve) => {
		const args = [
			"copy", job.src, job.dst,
			"--drive-root-folder-id", ROOT_ID,
			...RCLONE_ARGS,
		];
		let child;
		try {
			child = spawn(RCLONE, args, {
				cwd: ROOT,
				env: { ...process.env, HOME: os.homedir() },
			});
		} catch (err) {
			resolve({ ok: false, code: null, errors: [err.message], lastStats: "" });
			return;
		}
		let buf = "";
		let emitted = 0;
		const errors = [];
		let lastStats = "";
		let timedOut = false;
		let settled = false;
		const feed = (chunk) => {
			buf += String(chunk);
			const lines = buf.split(/\r?\n/);
			buf = lines.pop() ?? "";
			for (const raw of lines) {
				const t = raw.trim();
				if (!t) continue;
				if (/ERROR/i.test(t)) errors.push(t.slice(0, 200));
				if (/Transferred:|Checks:/.test(t)) lastStats = t.slice(0, 200);
				// Batasi kebisingan: 40 baris pertama + semua baris penting.
				if (emitted < 40 || /ERROR|Transferred:|Checks:/i.test(t)) onLine(t);
				emitted += 1;
			}
		};
		child.stdout?.on("data", feed);
		child.stderr?.on("data", feed);
		const timer = setTimeout(() => {
			timedOut = true;
			child.kill("SIGTERM");
		}, timeoutMs);
		const done = (code) => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			if (buf.trim()) onLine(buf.trim().slice(0, 200));
			resolve({
				ok: !timedOut && code === 0 && errors.length === 0,
				code, timedOut, errors: errors.slice(0, 3), lastStats,
				seconds: Math.round((Date.now() - started) / 100) / 10,
			});
		};
		child.on("error", (err) => { errors.push(err.message); done(null); });
		child.on("close", (code) => done(code));
	});
}

/**
 * Temukan semua remote Service Account di rclone.conf yang menunjuk ke
 * team_drive yang sama dengan REMOTE (deduplikasi berdasarkan path JSON SA).
 */
function discoverSaRemotes() {
	const cfgPath = process.env.RCLONE_CONFIG ||
		path.join(os.homedir(), ".config", "rclone", "rclone.conf");
	let raw;
	try {
		raw = fs.readFileSync(cfgPath, "utf8");
	} catch {
		return [];
	}
	const sections = {};
	let cur = null;
	for (const line of raw.split(/\r?\n/)) {
		const s = line.trim();
		if (!s || s.startsWith("#") || s.startsWith(";")) continue;
		const m = s.match(/^\[([^\]]+)\]$/);
		if (m) {
			cur = m[1].trim();
			sections[cur] = {};
			continue;
		}
		if (cur) {
			const eq = s.indexOf("=");
			if (eq > 0) {
				sections[cur][s.slice(0, eq).trim()] = s.slice(eq + 1).trim();
			}
		}
	}
	const base = sections[REMOTE];
	if (!base || base.type !== "drive") return [];
	const targetTd = base.team_drive || "";
	const seenSa = new Set();
	const out = [];
	for (const [name, sec] of Object.entries(sections)) {
		if (sec.type !== "drive") continue;
		if ((sec.team_drive || "") !== targetTd) continue;
		const saFile = sec.service_account_file;
		if (!saFile || seenSa.has(saFile) || !fs.existsSync(saFile)) continue;
		seenSa.add(saFile);
		out.push(name);
	}
	return out;
}

function walkRelFiles(baseDir, relPrefix = "") {
	const out = [];
	const dir = relPrefix ? path.join(baseDir, relPrefix) : baseDir;
	let entries;
	try {
		entries = fs.readdirSync(dir, { withFileTypes: true });
	} catch {
		return out;
	}
	for (const e of entries) {
		const rel = relPrefix ? `${relPrefix}/${e.name}` : e.name;
		if (e.isDirectory()) {
			for (const f of walkRelFiles(baseDir, rel)) out.push(f);
		} else if (e.isFile()) {
			out.push(rel);
		}
	}
	return out;
}

/**
 * Kelompokkan berkas lokal menjadi unit-unit atomik supaya tiap subfolder
 * dimiliki tepat SATU shard SA (mencegah folder duplikat di Google Drive).
 */
function collectShardGroups(srcDir, maxShards) {
	let entries;
	try {
		entries = fs.readdirSync(srcDir, { withFileTypes: true });
	} catch {
		return { preMkdirs: [], units: [], totalFiles: 0 };
	}
	const dirs = entries.filter((e) => e.isDirectory()).map((e) => e.name).sort();
	const files = entries.filter((e) => e.isFile()).map((e) => e.name).sort();
	const preMkdirs = [];
	const units = [];
	let totalFiles = 0;

	if (dirs.length > 0 && dirs.length < maxShards && files.length === 0) {
		// Struktur 2-tingkat (mis. starlust/<kind>/<id>/...): pre-buat folder tingkat-1
		// lalu shard per subfolder tingkat-2 supaya semua SA tetap terpakai.
		for (const d of dirs) {
			preMkdirs.push(d);
			let sub;
			try {
				sub = fs.readdirSync(path.join(srcDir, d), { withFileTypes: true });
			} catch {
				continue;
			}
			for (const se of sub) {
				const rel = `${d}/${se.name}`;
				if (se.isDirectory()) {
					const fsList = walkRelFiles(srcDir, rel);
					if (fsList.length) {
						units.push(fsList);
						totalFiles += fsList.length;
					}
				} else if (se.isFile()) {
					units.push([rel]);
					totalFiles += 1;
				}
			}
		}
	} else {
		for (const d of dirs) {
			const fsList = walkRelFiles(srcDir, d);
			if (fsList.length) {
				units.push(fsList);
				totalFiles += fsList.length;
			}
		}
		for (const f of files) {
			units.push([f]);
			totalFiles += 1;
		}
	}
	return { preMkdirs, units, totalFiles };
}

function runRcloneRaw(args, timeoutMs) {
	return new Promise((resolve) => {
		let child;
		try {
			child = spawn(RCLONE, args, {
				cwd: ROOT,
				env: { ...process.env, HOME: os.homedir() },
			});
		} catch (err) {
			resolve({ ok: false, code: null, timedOut: false, errors: [err.message] });
			return;
		}
		const errors = [];
		let buf = "";
		const feed = (chunk) => {
			buf += String(chunk);
			const lines = buf.split(/\r?\n/);
			buf = lines.pop() ?? "";
			for (const raw of lines) {
				const t = raw.trim();
				if (t && /ERROR|Failed|critical/i.test(t)) errors.push(t.slice(0, 200));
			}
		};
		child.stdout?.on("data", feed);
		child.stderr?.on("data", feed);
		let timedOut = false;
		let settled = false;
		const timer = setTimeout(() => {
			timedOut = true;
			child.kill("SIGTERM");
		}, timeoutMs);
		const done = (code) => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			if (buf.trim() && /ERROR|Failed|critical/i.test(buf)) {
				errors.push(buf.trim().slice(0, 200));
			}
			resolve({
				ok: !timedOut && code === 0 && errors.length === 0,
				code,
				timedOut,
				errors: errors.slice(0, 5),
			});
		};
		child.on("error", (err) => { errors.push(err.message); done(null); });
		child.on("close", (code) => done(code));
	});
}

async function runMultiSaRclone(job, saRemotes, onLine, timeoutMs) {
	const started = Date.now();
	const deadline = started + timeoutMs;
	const { preMkdirs, units, totalFiles } = collectShardGroups(job.src, saRemotes.length);
	if (totalFiles < SA_MIN_FILES || units.length < 2) {
		return runRclone(job, onLine, timeoutMs);
	}

	const dstRel = job.dst.includes(":") ? job.dst.slice(job.dst.indexOf(":") + 1) : job.dst;
	const numShards = Math.min(saRemotes.length, units.length);
	const concurrency = Math.min(SA_CONCURRENCY, numShards);

	onLine(`multi-SA: ${totalFiles} berkas -> ${numShards} shard (${saRemotes.length} SA tersedia, ${concurrency} paralel)`);

	// 1. Pre-buat folder akar + folder tingkat-1 (jika ada) SEKALI dengan 1 SA
	//    supaya shard paralel tidak pernah membuat folder duplikat di Drive.
	const mkdirTargets = [dstRel, ...preMkdirs.map((d) => `${dstRel}/${d}`)];
	for (const rel of mkdirTargets) {
		const rem = deadline - Date.now();
		if (rem <= 0) {
			return {
				ok: false, code: null, timedOut: true,
				errors: ["batas waktu habis saat mkdir"], lastStats: "",
				seconds: Math.round((Date.now() - started) / 100) / 10,
			};
		}
		const mk = await runRcloneRaw(
			["mkdir", `${saRemotes[0]}:${rel}`, "--drive-root-folder-id", ROOT_ID],
			Math.min(rem, 60000),
		);
		if (!mk.ok) {
			return {
				ok: false, code: mk.code, timedOut: mk.timedOut,
				errors: mk.errors.length ? mk.errors : [`mkdir gagal: ${rel}`],
				lastStats: "",
				seconds: Math.round((Date.now() - started) / 100) / 10,
			};
		}
	}

	// 2. Bagi unit secara round-robin ke N shard (1 shard = 1 SA unik).
	const shards = Array.from({ length: numShards }, () => []);
	for (let i = 0; i < units.length; i++) {
		const bucket = shards[i % numShards];
		for (const f of units[i]) bucket.push(f);
	}

	const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "spine-gdrive-shards-"));
	let nextIdx = 0;
	let completed = 0;
	let failedShards = 0;
	let anyTimedOut = false;
	const errors = [];

	async function worker() {
		while (true) {
			const idx = nextIdx++;
			if (idx >= shards.length) return;
			const rem = deadline - Date.now();
			if (rem <= 0) {
				anyTimedOut = true;
				failedShards++;
				return;
			}
			const sa = saRemotes[idx];
			const listPath = path.join(tmpDir, `shard-${idx}.txt`);
			fs.writeFileSync(listPath, shards[idx].join("\n") + "\n", "utf8");
			const args = [
				"copy", job.src, `${sa}:${dstRel}`,
				"--drive-root-folder-id", ROOT_ID,
				"--files-from", listPath,
				...SHARD_RCLONE_ARGS,
			];
			const r = await runRcloneRaw(args, rem);
			completed++;
			if (!r.ok) {
				failedShards++;
				if (r.timedOut) anyTimedOut = true;
				for (const e of r.errors) {
					if (errors.length < 10) errors.push(`[${sa}] ${e}`);
				}
				if (!r.errors.length && errors.length < 10) {
					errors.push(`[${sa}] exit=${r.code}${r.timedOut ? " timeout" : ""}`);
				}
			}
			if (completed % 10 === 0 || completed === shards.length || !r.ok) {
				onLine(`shard ${completed}/${shards.length} selesai (gagal: ${failedShards})`);
			}
		}
	}

	try {
		await Promise.all(Array.from({ length: concurrency }, () => worker()));
	} finally {
		try { fs.rmSync(tmpDir, { recursive: true, force: true }); } catch { /* abaikan */ }
	}

	const seconds = Math.round((Date.now() - started) / 100) / 10;
	return {
		ok: !anyTimedOut && failedShards === 0,
		code: failedShards === 0 ? 0 : 1,
		timedOut: anyTimedOut,
		errors: errors.slice(0, 5),
		lastStats: `${totalFiles} berkas via ${numShards} SA (${concurrency} paralel) dalam ${seconds}s`,
		seconds,
	};
}

/**
 * Dipanggil dari handler /api/update/:game?mode=apply SETELAH apply sukses.
 * `onLine` menerima satu baris teks untuk panel log. Tidak pernah melempar:
 * kegagalan upload tidak boleh membatalkan apply yang sudah berhasil di disk.
 */
async function uploadAfterApply(game, sinceMs, onLine) {
	if (!ENABLED) {
		onLine("[gdrive] dilewati: GDRIVE_UPLOAD=0");
		return { ok: true, skipped: true, reason: "GDRIVE_UPLOAD=0", jobs: [] };
	}
	if (!fs.existsSync(RCLONE)) {
		onLine(`[gdrive] GAGAL: ${RCLONE} tidak ada`);
		return { ok: false, error: `rclone tidak ditemukan: ${RCLONE}`, jobs: [] };
	}
	const jobs = buildJobs(game, sinceMs);
	if (!jobs.length) {
		onLine("[gdrive] tidak ada root yang perlu diunggah, dilewati");
		return { ok: true, jobs: [], roots: 0 };
	}
	const saRemotes = MULTI_SA ? discoverSaRemotes() : [];
	if (saRemotes.length >= 2) {
		onLine(`[gdrive] mode multi-SA aktif: ${saRemotes.length} SA ditemukan (paralel maks ${SA_CONCURRENCY})`);
	}
	const t0 = Date.now();
	// Pagar global mencegah total upload melampaui GDRIVE_UPLOAD_GLOBAL_MS,
	// tapi tiap root tetap dapat jatah TIMEOUT_MS penuh (dipangkas sisa pagar).
	const deadline = Date.now() + GLOBAL_MS;
	const results = [];
	for (const job of jobs) {
		const remaining = deadline - Date.now();
		onLine(`[gdrive] ${job.label} -> ${job.dst} …`);
		if (remaining <= 0) {
			onLine(`[gdrive] ${job.label}: GAGAL (batas waktu upload habis)`);
			results.push({ root: job.label, ok: false, code: null,
				timedOut: true, errors: ["batas waktu global habis"], stats: "", seconds: 0 });
			continue;
		}
		const slice = Math.min(remaining, TIMEOUT_MS);
		const r = saRemotes.length >= 2
			? await runMultiSaRclone(job, saRemotes, (l) => onLine("[gdrive]   " + l), slice)
			: await runRclone(job, (l) => onLine("[gdrive]   " + l), slice);
		results.push({
			root: job.label,
			ok: r.ok,
			code: r.code,
			timedOut: r.timedOut,
			errors: r.errors,
			stats: r.lastStats,
			seconds: r.seconds,
		});
		onLine(`[gdrive] ${job.label}: ${r.ok ? "ok" : "GAGAL"}${r.lastStats ? " | " + r.lastStats : ""}`);
	}
	const ok = results.every((r) => r.ok);
	const summary = {
		ok,
		roots: jobs.length,
		okRoots: results.filter((r) => r.ok).length,
		failed: results.filter((r) => !r.ok).map((r) => r.root),
		seconds: Math.round((Date.now() - t0) / 100) / 10,
		jobs: results,
	};
	onLine(`[gdrive] selesai: ${summary.okRoots}/${summary.roots} root, ` +
		`${summary.seconds} dtk${ok ? "" : " — ADA YANG GAGAL, cek baris di atas."}`);
	return summary;
}

module.exports = { uploadAfterApply, buildJobs, changedRoots, STATIC_ROOTS, discoverSaRemotes };
