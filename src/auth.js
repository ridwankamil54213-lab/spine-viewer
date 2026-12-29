"use strict";
/* Auth minimal: satu password bersama, cookie HMAC tanpa dependency.
 * Mendukung ganti password lewat modal dalam app (POST /api/auth/change-password). */

const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

const USER = process.env.SPINE_USER || "admin";
const PASSWORD_FILE = process.env.SPINE_PASSWORD_FILE ||
	path.join(__dirname, "..", "data", "auth-password");
const SECRET_FILE = process.env.SPINE_SECRET_FILE ||
	path.join(__dirname, "..", "data", "auth-secret");

function loadSecret() {
	if (process.env.SPINE_SECRET) return process.env.SPINE_SECRET;
	try { return fs.readFileSync(SECRET_FILE, "utf8").trim(); } catch { return null; }
}

function passwordHash(pw, salt) {
	return crypto.scryptSync(pw, salt, 32).toString("hex");
}

function safeEqual(a, b) {
	const x = Buffer.from(String(a));
	const y = Buffer.from(String(b));
	return x.length === y.length && crypto.timingSafeEqual(x, y);
}

function escapeHtml(s) {
	return String(s || "")
		.replace(/&/g, "&amp;")
		.replace(/</g, "&lt;")
		.replace(/>/g, "&gt;")
		.replace(/"/g, "&quot;")
		.replace(/'/g, "&#39;");
}

function safeNext(next) {
	return typeof next === "string" && (/^\/[^\/]/.test(next) || next === "/") ? next : "/";
}

const SECRET = loadSecret() || crypto.randomBytes(32).toString("hex");
if (!fs.existsSync(SECRET_FILE) && !process.env.SPINE_SECRET) {
	fs.writeFileSync(SECRET_FILE, SECRET + "\n", { mode: 0o600 });
}

const COOKIE = "spine_auth";
const PUBLIC_PATHS = ["/login", "/login.css"];
const HEALTH_PATHS = [];

function sign(value) {
	return crypto.createHmac("sha256", SECRET).update(value).digest("base64url");
}

function makeToken() {
	const payload = Buffer.from(JSON.stringify({ u: USER, t: Date.now() })).toString("base64url");
	return payload + "." + sign(payload);
}

function setCookie(res, token, maxAgeSec = 604800) {
	if (typeof res.cookie === "function") {
		res.cookie(COOKIE, token, {
			httpOnly: true,
			sameSite: "lax",
			secure: process.env.HTTPS === "1",
			maxAge: maxAgeSec * 1000,
			path: "/",
		});
	} else {
		const secure = process.env.HTTPS === "1" ? "; Secure" : "";
		res.setHeader(
			"Set-Cookie",
			`${COOKIE}=${token}; HttpOnly; SameSite=Lax${secure}; Path=/; Max-Age=${maxAgeSec}`
		);
	}
}

function validToken(token) {
	if (!token || typeof token !== "string") return false;
	const [payload, sig] = token.split(".");
	if (!payload || !sig || !safeEqual(sign(payload), sig)) return false;
	try {
		const data = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
		return data.u === USER && Number.isFinite(data.t);
	} catch { return false; }
}

function cookies(req) {
	const out = {};
	for (const part of String(req.headers.cookie || "").split(";")) {
		const i = part.indexOf("=");
		if (i > 0) out[part.slice(0, i).trim()] = part.slice(i + 1).trim();
	}
	return out;
}

function checkPassword(user, password) {
	if (user !== USER || typeof password !== "string") return false;
	let stored;
	try { stored = fs.readFileSync(PASSWORD_FILE, "utf8").trim(); } catch { return false; }
	// Format: salt:hash. Fallback untuk file plain lama (dibaca sekali).
	if (stored.includes(":")) {
		const [salt, hash] = stored.split(":");
		return safeEqual(passwordHash(password, salt), hash);
	}
	return safeEqual(password, stored);
}

function savePassword(newPassword) {
	const salt = crypto.randomBytes(16).toString("hex");
	const hash = passwordHash(newPassword, salt);
	const dir = path.dirname(PASSWORD_FILE);
	fs.mkdirSync(dir, { recursive: true });
	const tmp = `${PASSWORD_FILE}.tmp`;
	fs.writeFileSync(tmp, `${salt}:${hash}\n`, { mode: 0o600 });
	fs.renameSync(tmp, PASSWORD_FILE);
}

function authorize(req, res, next) {
	const p = req.path;
	if (PUBLIC_PATHS.includes(p) || HEALTH_PATHS.includes(p)) return next();
	if (validToken(cookies(req)[COOKIE])) return next();

	// JSON client (fetch/XHR) -> 401, browser -> redirect ke /login
	if (req.xhr || /application\/json/.test(req.headers.accept || "") ||
		req.path.startsWith("/api/")) {
		return res.status(401).json({ error: "Login diperlukan." });
	}
	return res.redirect(302, "/login?next=" + encodeURIComponent(req.originalUrl));
}

function renderLoginPage({ err = false, next = "/" } = {}) {
	const dest = safeNext(next);
	const errHtml = err
		? `<div class="login-error" role="alert">User atau password salah. Silakan coba lagi.</div>`
		: "";
	return `<!doctype html>
<html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Login — Spine Stage</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%238B5CF6'/%3E%3Cstop offset='1' stop-color='%23EC4899'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='32' height='32' rx='8' fill='url(%23g)'/%3E%3Cpath d='M16 7l8 4.5-8 4.5-8-4.5L16 7zm-8 9l8 4.5 8-4.5M8 20.5l8 4.5 8-4.5' stroke='white' stroke-width='2' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E" />
<link rel="stylesheet" href="/login.css"></head>
<body>
<div class="login-glow" aria-hidden="true"></div>
<main class="card">
<div class="brand">
  <span class="brand-badge" aria-hidden="true">
    <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M12 3 4 7.5 12 12l8-4.5L12 3Z"/>
      <path d="m4 12 8 4.5 8-4.5"/>
      <path d="m4 16.5 8 4.5 8-4.5"/>
    </svg>
  </span>
  <div>
    <h1>Spine Stage</h1>
    <p class="sub">Masuk untuk membuka pustaka model.</p>
  </div>
</div>
${errHtml}
<form method="post" action="/login">
<input type="hidden" name="next" value="${escapeHtml(dest)}">
<label>User<input name="user" autocomplete="username" required autofocus value="${escapeHtml(USER)}"></label>
<label>Password<input name="password" type="password" autocomplete="current-password" placeholder="Masukkan password" required></label>
<button type="submit">Masuk</button>
</form>
</main></body></html>`;
}

function mount(app) {
	app.get("/login", (req, res) => {
		if (validToken(cookies(req)[COOKIE])) return res.redirect("/");
		const err = req.query.err === "1";
		const next = safeNext(req.query.next);
		res.type("html").send(renderLoginPage({ err, next }));
	});

	app.post("/login", (req, res) => {
		const { user, password } = req.body || {};
		const dest = safeNext(req.query.next || req.body?.next || "/");
		if (!checkPassword(user, password)) {
			const qs = dest !== "/" ? `?err=1&next=${encodeURIComponent(dest)}` : "?err=1";
			return res.redirect(303, `/login${qs}`);
		}
		setCookie(res, makeToken(), 604800);
		res.redirect(302, dest);
	});

	app.get("/logout", (req, res) => {
		setCookie(res, "", 0);
		res.redirect("/login");
	});

	app.use(authorize);

	app.post("/api/auth/change-password", authorize, (req, res) => {
		const { currentPassword, newPassword, confirmPassword } = req.body || {};
		if (typeof currentPassword !== "string" || currentPassword.length === 0) {
			return res.status(400).json({ error: "Password lama wajib diisi." });
		}
		if (!checkPassword(USER, currentPassword)) {
			return res.status(403).json({ error: "Password lama salah." });
		}
		if (typeof newPassword !== "string" || newPassword.length < 8 || newPassword.length > 128) {
			return res.status(400).json({ error: "Password baru minimal 8 karakter (maksimal 128)." });
		}
		if (confirmPassword !== undefined && confirmPassword !== newPassword) {
			return res.status(400).json({ error: "Konfirmasi password baru tidak cocok." });
		}
		if (newPassword === currentPassword) {
			return res.status(400).json({ error: "Password baru tidak boleh sama dengan password lama." });
		}
		try {
			savePassword(newPassword);
		} catch (err) {
			return res.status(500).json({ error: "Gagal menyimpan password baru." });
		}
		setCookie(res, makeToken(), 604800);
		return res.status(200).json({ ok: true, message: "Password berhasil diperbarui." });
	});
}

module.exports = { mount, authorize, passwordHash, checkPassword, savePassword };
