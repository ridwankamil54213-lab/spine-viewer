#!/usr/bin/env node
// Bake animasi bone Spine 2.1.27 ke JSON 3.8 hasil spine21_to_spine38.py.
//
// Kenapa: 2.1 mewariskan skala induk sebagai worldScale = parent.worldScale *
// scale dan menambah rotasi terpisah (tidak pernah shear). 3.8 mengalikan
// matriks, jadi induk berskala tak seragam + anak berotasi jadi miring.
// Tidak ada transformMode 3.8 yang setara, jadi pemetaan field tidak cukup.
//
// Cara: jalankan runtime 2.1 asli (vendor/spine21/spine.js, tidak diubah),
// sampel world transform tiap bone per frame (IK + flip ikut terhitung),
// lalu urai jadi x/y/rotation/scale/shearY lokal relatif ke induk dengan
// transformMode normal. Hasilnya world transform tiap bone sama dengan 2.1
// di setiap titik sampel. IK dibuang dari output karena sudah ter-bake.
//
// Pemakaian: node bake21.cjs <raw21.json> <conv38.json> <out.json> [fps]
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const [rawFile, convFile, outFile, fpsArg] = process.argv.slice(2);
if (!outFile) {
	console.error("pakai: node bake21.cjs <raw21.json> <conv38.json> <out.json> [fps]");
	process.exit(2);
}
const FPS = Number(fpsArg) || 30;
// Toleransi buang keyframe yang bisa diinterpolasi linear.
const TOL = { rotate: 0.02, translate: 0.02, scale: 0.0002, shear: 0.02 };

function loadSpine21() {
	const ctx = { console, Math, Float32Array, Array, Object, Number, String, JSON, parseFloat, parseInt, isNaN };
	ctx.window = ctx;
	vm.createContext(ctx);
	const src = path.join(__dirname, "..", "..", "vendor", "spine21", "spine.js");
	// Fix upstream Spine 2.1.27 bug: FlipXTimeline/FlipYTimeline reference `boneIndex` instead of `this.boneIndex`.
	const code = fs.readFileSync(src, "utf8").replace(/skeleton\.bones\[boneIndex\]/g, "skeleton.bones[this.boneIndex]");
	vm.runInContext(code, ctx);
	return ctx.spine;
}

// Durasi 2.1 bisa NaN (timeline tak punya frameCount); hitung dari JSON.
function maxTime(node, m = 0) {
	if (Array.isArray(node)) for (const x of node) m = maxTime(x, m);
	else if (node && typeof node === "object") {
		if (typeof node.time === "number" && node.time > m) m = node.time;
		for (const v of Object.values(node)) if (v && typeof v === "object") m = maxTime(v, m);
	}
	return m;
}

const wrap = (a) => a - 360 * Math.round(a / 360);
const deg = (r) => (r * 180) / Math.PI;

// World 2.1 -> lokal 3.8 (transformMode normal). prev dipakai kalau induk singular.
function toLocal(b, prev) {
	const p = b.parent;
	let L00 = b.m00, L01 = b.m01, L10 = b.m10, L11 = b.m11, x = b.worldX, y = b.worldY;
	if (p) {
		const det = p.m00 * p.m11 - p.m01 * p.m10;
		if (Math.abs(det) < 1e-12) return prev; // induk berskala 0: anak tak terlihat
		const ia = p.m11 / det, ib = -p.m01 / det, ic = -p.m10 / det, id = p.m00 / det;
		const dx = b.worldX - p.worldX, dy = b.worldY - p.worldY;
		x = ia * dx + ib * dy;
		y = ic * dx + id * dy;
		L00 = ia * b.m00 + ib * b.m10;
		L10 = ic * b.m00 + id * b.m10;
		L01 = ia * b.m01 + ib * b.m11;
		L11 = ic * b.m01 + id * b.m11;
	}
	const r = deg(Math.atan2(L10, L00));
	return {
		x, y, r,
		sx: Math.hypot(L00, L10),
		sy: Math.hypot(L01, L11),
		shy: wrap(deg(Math.atan2(L11, L01)) - r - 90),
	};
}

// Buat nilai sudut kontinu antar sampel supaya interpolasi linear tidak loncat 360.
function unwrapSeries(vals) {
	for (let i = 1; i < vals.length; i++) vals[i] = vals[i - 1] + wrap(vals[i] - vals[i - 1]);
	return vals;
}

// Pertahankan keyframe minimum: buang yang bisa diinterpolasi linear dalam toleransi.
function simplify(times, series, tol, maxStep) {
	const n = times.length;
	const keep = [0];
	let a = 0;
	for (let j = 2; j < n; j++) {
		let ok = true;
		for (const s of series) if (maxStep && Math.abs(s[j] - s[a]) >= maxStep) ok = false;
		for (let k = a + 1; ok && k < j; k++) {
			const f = (times[k] - times[a]) / (times[j] - times[a]);
			for (const s of series) if (Math.abs(s[a] + (s[j] - s[a]) * f - s[k]) > tol) { ok = false; break; }
		}
		if (!ok) { keep.push(j - 1); a = j - 1; }
	}
	if (n > 1) keep.push(n - 1);
	return keep;
}

const r4 = (v) => Math.round(v * 1e4) / 1e4;

function main() {
	const sp = loadSpine21();
	const raw = JSON.parse(fs.readFileSync(rawFile, "utf8"));
	const out = JSON.parse(fs.readFileSync(convFile, "utf8"));
	const loader = {
		newRegionAttachment: (s, n) => { const a = new sp.RegionAttachment(n); a.setUVs(0, 0, 1, 1, false); return a; },
		newMeshAttachment: (s, n) => new sp.MeshAttachment(n),
		newSkinnedMeshAttachment: (s, n) => new sp.SkinnedMeshAttachment(n),
		newBoundingBoxAttachment: (s, n) => new sp.BoundingBoxAttachment(n),
	};
	// Strip FFD timelines before Spine 2.1 load: bake21 only samples bone transforms,
	// and Spine 2.1 throws if an FFD references a missing/skin-mismatched mesh attachment.
	const rawForBones = {
		...raw,
		animations: Object.fromEntries(
			Object.entries(raw.animations || {}).map(([k, v]) => {
				if (!v || typeof v !== "object" || !v.ffd) return [k, v];
				const { ffd: _drop, ...rest } = v;
				return [k, rest];
			}),
		),
	};
	const data = new sp.SkeletonJson(loader).readSkeletonData(rawForBones);
	const sk = new sp.Skeleton(data);
	const sample = () => {
		sk.updateWorldTransform();
		return sk.bones.map((b, i) => (last[i] = toLocal(b, last[i] || { x: 0, y: 0, r: 0, sx: 1, sy: 1, shy: 0 })));
	};
	let last = [];
	sk.setToSetupPose();
	const setup = sample();

	const byName = new Map(out.bones.map((b) => [b.name, b]));
	sk.bones.forEach((b, i) => {
		const o = byName.get(b.data.name);
		const s = setup[i];
		// Skala setup dipakai sebagai pembagi timeline scale 3.8.
		const guard = (v) => (Math.abs(v) < 1e-3 ? 1e-3 : v);
		s.sx = guard(s.sx);
		s.sy = guard(s.sy);
		delete o.transform;
		delete o.inheritScale;
		delete o.inheritRotation;
		Object.assign(o, { x: r4(s.x), y: r4(s.y), rotation: r4(s.r), scaleX: r4(s.sx), scaleY: r4(s.sy) });
		if (Math.abs(s.shy) > 1e-4) o.shearY = r4(s.shy); else delete o.shearY;
		for (const k of ["x", "y", "rotation"]) if (o[k] === 0) delete o[k];
		for (const k of ["scaleX", "scaleY"]) if (o[k] === 1) delete o[k];
	});
	delete out.ik; // sudah ter-bake ke rotasi bone

	let keys = 0;
	for (const anim of data.animations) {
		const dur = Number.isFinite(anim.duration) ? anim.duration : maxTime(raw.animations[anim.name]);
		anim.duration = dur;
		// Sampel rata + tiap waktu keyframe asli dan sesaat sebelumnya, supaya
		// kurva "stepped" (nilai loncat) tetap loncat, bukan jadi transisi.
		const EPS = 1e-4;
		const set = new Set();
		for (let f = 0; f * (1 / FPS) < dur - 1e-6; f++) set.add(r4(f / FPS));
		set.add(r4(dur));
		const keyTimes = (n) => {
			if (Array.isArray(n)) n.forEach(keyTimes);
			else if (n && typeof n === "object") {
				if (typeof n.time === "number" && n.time <= dur) {
					set.add(r4(n.time));
					if (n.time - EPS > 0) set.add(Math.round((n.time - EPS) * 1e6) / 1e6);
				}
				for (const v of Object.values(n)) if (v && typeof v === "object") keyTimes(v);
			}
		};
		keyTimes(raw.animations[anim.name]);
		const times = [...set].sort((a, b) => a - b);
		const frames = times.map((t) => {
			sk.setBonesToSetupPose();
			anim.apply(sk, t, t, false, []);
			return sample();
		});
		const o = out.animations[anim.name];
		const bones = {};
		sk.bones.forEach((b, i) => {
			const s = setup[i];
			const col = (f) => frames.map((fr) => f(fr[i]));
			const rot = unwrapSeries(col((v) => v.r - s.r));
			const tx = col((v) => v.x - s.x), ty = col((v) => v.y - s.y);
			const scx = col((v) => v.sx / s.sx), scy = col((v) => v.sy / s.sy);
			const shy = unwrapSeries(col((v) => v.shy - s.shy));
			const tl = {};
			const add = (name, series, tol, idle, fmt, maxStep) => {
				if (series.every((v) => v.every((w) => Math.abs(w - idle) <= tol))) return;
				const kept = simplify(times, series, tol, maxStep);
				tl[name] = kept.map((k) => Object.assign(times[k] ? { time: r4(times[k]) } : {}, fmt(k)));
				keys += kept.length;
			};
			add("rotate", [rot], TOL.rotate, 0, (k) => ({ angle: r4(rot[k]) }), 180);
			add("translate", [tx, ty], TOL.translate, 0, (k) => ({ x: r4(tx[k]), y: r4(ty[k]) }));
			add("scale", [scx, scy], TOL.scale, 1, (k) => ({ x: r4(scx[k]), y: r4(scy[k]) }));
			add("shear", [shy], TOL.shear, 0, (k) => ({ x: 0, y: r4(shy[k]) }));
			if (Object.keys(tl).length) bones[b.data.name] = tl;
		});
		o.bones = bones;
		delete o.ik;
	}
	fs.writeFileSync(outFile, JSON.stringify(out));
	console.log(JSON.stringify({ bones: sk.bones.length, animations: data.animations.length, fps: FPS, keys, bytes: fs.statSync(outFile).size }));
}

main();
