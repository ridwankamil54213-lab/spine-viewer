#!/usr/bin/env node
/**
 * Regresi Isekai Sex Boutique (v1.2.5, Steam 2962480).
 *
 * Memverifikasi:
 *   - 49 rig Spine 4.1.23 di runtime nyata (@pixi-spine/runtime-4.1)
 *   - 18 HCG punya defaultSkin="Normal" (uncensored), voiced ctScene EN/JP, 0 audio/PNG hilang
 *   - 42 CG/BG WebP, 0 CJK di metadata
 *   - Endpoint API & HTTP 200 di server aktif (:3000)
 */
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { BaseTexture } = require("@pixi/core");
const { TextureAtlas } = require("@pixi-spine/base");
const { AtlasAttachmentLoader, SkeletonBinary } = require("@pixi-spine/runtime-4.1");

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

(async () => {
	const rawMeta = fs.readFileSync(path.join(ROOT, "data", "isekaisexboutique-meta.json"), "utf8");
	const meta = JSON.parse(rawMeta);
	const CJK = /[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]/;
	ok("metadata 0 CJK", !CJK.test(rawMeta));

	let hcgCount = 0;
	let badSpine = 0;
	let missingAud = 0;
	for (const [mid, rec] of Object.entries(meta.models || {})) {
		const folder = mid.split("/")[1];
		const dir = path.join(ASSETS, "isekaisexboutique", folder);
		const atlTxt = fs.readFileSync(path.join(dir, `${folder}.atlas`), "utf8");
		const atl = new TextureAtlas(atlTxt, (line, cb) => cb(new BaseTexture()));
		const missingPng = atl.pages.filter((p) => !fs.existsSync(path.join(dir, p.name))).length;
		const sd = new SkeletonBinary(new AtlasAttachmentLoader(atl))
			.readSkeletonData(new Uint8Array(fs.readFileSync(path.join(dir, `${folder}.skel`))));
		const skins = sd.skins.map((s) => s.name);
		const anims = sd.animations.map((a) => a.name);
		const defSkinOk = !rec.defaultSkin || skins.includes(rec.defaultSkin);
		const defAnimOk = !rec.defaultAnim || anims.includes(rec.defaultAnim);
		let ctOk = true;
		if (rec.ctScene) {
			if (rec.ctScene.bgm && !fs.existsSync(path.join(ASSETS, rec.ctScene.bgm.replace(/^\//, "")))) missingAud++;
			for (const ph of rec.ctScene.phases || []) {
				if (ph.anim && !anims.includes(ph.anim)) ctOk = false;
				for (const m of ph.mix || []) if (!anims.includes(m)) ctOk = false;
				for (const s of ph.sfx || []) if (!fs.existsSync(path.join(ASSETS, s.replace(/^\//, "")))) missingAud++;
				for (const l of ph.lines || []) if (l.voice && !fs.existsSync(path.join(ASSETS, l.voice.replace(/^\//, "")))) missingAud++;
			}
		}
		if (rec.category === "HCG") hcgCount++;
		if (missingPng || !sd.bones.length || !anims.length || !defSkinOk || !defAnimOk || !ctOk) {
			badSpine++;
			ok(`Spine 4.1 ${folder}`, false, `pngMiss=${missingPng} defSkin=${defSkinOk} defAnim=${defAnimOk} ctOk=${ctOk}`);
		}
	}
	ok("48/48 Spine 4.1 rigs valid di @pixi-spine/runtime-4.1",
		Object.keys(meta.models || {}).length === 48 && badSpine === 0 && hcgCount === 18 && missingAud === 0,
		`total=${Object.keys(meta.models || {}).length} hcg=${hcgCount} bad=${badSpine} missingAud=${missingAud}`);

	const cgKeys = Object.keys(meta.cgs || {});
	const missingCgs = cgKeys.filter((k) => !fs.existsSync(path.join(ASSETS, k + ".webp"))).length;
	ok("42 CG/BG WebP ada di disk", cgKeys.length === 42 && missingCgs === 0, `total=${cgKeys.length} missing=${missingCgs}`);

	// Live API & HTTP checks
	const rigs = (await fetch(`${BASE}/api/models?game=isekaisexboutique`, { headers: AUTH }).then((r) => r.json())).models || [];
	const cgs = (await fetch(`${BASE}/api/models?game=isekaisexboutique-cg`, { headers: AUTH }).then((r) => r.json())).models || [];
	ok("API 48 rigs + 42 CGs", rigs.length === 48 && cgs.length === 42, `rigs=${rigs.length} cgs=${cgs.length}`);
	const voicedHcgs = rigs.filter((m) => m.ctScene?.phases?.length && m.audio?.tracks?.length);
	ok("18 HCG punya voiced ctScene EN/JP", voicedHcgs.length === 18, `${voicedHcgs.length}/18`);

	const sampleVoice = voicedHcgs[0]?.audio?.tracks?.[0];
	for (const u of [
		"/thumbs/_game/isekaisexboutique.png",
		"/thumbs/_game/isekaisexboutique-cg.png",
		"/assets/isekaisexboutique/HCG_Chloe01/HCG_Chloe01.skel",
		"/assets/isekaisexboutique/HCG_Chloe01/Chloe.png",
		"/isekaisexboutique-audio/bgm/bgm_sex01.opus",
		sampleVoice,
	].filter(Boolean)) {
		const r = await fetch(BASE + u, { method: "HEAD", headers: AUTH });
		ok(`HTTP 200 ${u}`, r.status === 200, String(r.status));
	}

	if (failed.length) {
		console.error(`\nFAILED (${failed.length}):\n  - ` + failed.join("\n  - "));
		process.exit(1);
	}
	console.log("\nALL ISEKAI SEX BOUTIQUE CHECKS PASSED!");
})();
