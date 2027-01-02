#!/usr/bin/env python3
"""
Polish all 4 Live2D Cubism 4 H-Scenes of Mirai's Midnight Training (Fox House / Mango Party):
  - Scene1_Live, Scene2_Training, Scene3_Training, Scene4_Training
  1. Reads exact canvasinfo & parameter [min, max, def] from each .moc3 via Live2DCubismCore 5.1.0.
  2. Synthesizes 30 FPS looping act_*.motion3.json action clips (Sex, Anal, Fingering, Anal Beads,
     Thighjob, Breast/Nipple/Ear/Back/Butt/Foot play, Spank, Kiss, Oil pour) merging idle breathing.
  3. Emits /root/spine-viewer/data/mirai-live2d-interactive.json (0 CJK) for the live L2I stage engine
     (hitboxes, drag, Auto-Loop, clothes/toy/oil/sweat/cum toggles, parameter sliders, JP voices, SFX & BGM).

Usage:
  /srv/venv-spine/bin/python tools/mirai/build_live2d_polish.py
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

VIEWER = Path("/root/spine-viewer")
ASSETS_MIRAI = VIEWER / "assets/mirai"
ASSETS_AUDIO = VIEWER / "assets/mirai-audio"
META_IN = VIEWER / "data/mirai-meta.json"
OUT_JSON = VIEWER / "data/mirai-live2d-interactive.json"
AUDIO_BASE = "/mirai-audio"

CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")

SCENES = ["Scene1_Live", "Scene2_Training", "Scene3_Training", "Scene4_Training"]

EXPR_LABELS = {
    "face1_idle": "Idle",
    "face2_excited": "Excited 1",
    "face2_excited2": "Excited 2",
    "face2_excited3": "Excited 3",
    "face2_excited4": "Excited 4",
    "face2_toungue": "Tongue Out",
    "face3_close_eye": "Eyes Closed",
    "face3_exhausted": "Exhausted",
    "face4_orgasm": "Orgasm",
}


def sanitize_ascii(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s).strip()).strip("_.") or "item"


def nice_label(raw: str) -> str:
    s = re.sub(r"^Param", "", raw)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    return s.replace("_", " ").strip() or raw


def read_moc3_metadata() -> dict[str, dict]:
    node_script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const coreCode = fs.readFileSync(path.join(process.argv[1], "public/vendor/live2dcubismcore.min.js"), "utf8");
const ctx = {
  console, Math, Int8Array, Uint8Array, Int16Array, Uint16Array, Int32Array, Uint32Array,
  Float32Array, Float64Array, ArrayBuffer, DataView, WebAssembly, Buffer,
  performance: { now: () => Date.now() }, setTimeout, clearTimeout, TextDecoder, TextEncoder,
  document: {}, location: { href: "" }
};
ctx.window = ctx; ctx.self = ctx;
vm.runInNewContext(coreCode, ctx);
setTimeout(() => {
  const Core = ctx.Live2DCubismCore;
  const base = path.join(process.argv[1], "assets/mirai");
  const out = {};
  for (const dir of ["Scene1_Live", "Scene2_Training", "Scene3_Training", "Scene4_Training"]) {
    const mp = path.join(base, dir, dir + ".moc3");
    if (!fs.existsSync(mp)) continue;
    const buf = fs.readFileSync(mp);
    const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
    const moc = Core.Moc.fromArrayBuffer(ab);
    const model = Core.Model.fromMoc(moc);
    const ci = model.canvasinfo;
    const params = {};
    for (let i = 0; i < model.parameters.count; i++) {
      params[model.parameters.ids[i]] = [
        Number(model.parameters.minimumValues[i].toFixed(4)),
        Number(model.parameters.maximumValues[i].toFixed(4)),
        Number(model.parameters.defaultValues[i].toFixed(4)),
      ];
    }
    out[dir] = {
      canvas: { w: ci.CanvasWidth, h: ci.CanvasHeight, ox: ci.CanvasOriginX, oy: ci.CanvasOriginY, ppu: ci.PixelsPerUnit },
      params,
    };
    model.release(); moc._release();
  }
  process.stdout.write(JSON.stringify(out));
}, 250);
"""
    pr = subprocess.run(["node", "-e", node_script, str(VIEWER)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if pr.returncode != 0:
        raise RuntimeError(f"Node moc3 inspector failed: {pr.stderr[:400]}")
    txt = pr.stdout
    return json.loads(txt[txt.find("{"):])


def clamp_val(pid: str, val: float, pmap: dict[str, list[float]]) -> float:
    if pid in pmap:
        lo, hi, _ = pmap[pid]
        return max(lo, min(hi, float(val)))
    return float(val)


def synth_action_motion(action: dict, pmap: dict[str, list[float]], idle_curves: list[dict]) -> dict | None:
    fps = 30.0
    auto = action.get("auto")
    loop = action.get("loop")
    drag = action.get("drag") or {}
    kind = action.get("kind")

    if auto and auto.get("pat", 0) > 0:
        spd = max(1.0, float(auto.get("spd") or 4.5))
        period = (2.0 * math.pi) / spd
        reps = max(1, round(3.0 / period))
        dur = round(period * reps, 3)
    elif loop:
        spd = max(0.5, float(loop.get("spd") or 1.0))
        period = max(0.6, 2.0 / spd)
        reps = max(1, round(2.5 / period))
        dur = round(period * reps, 3)
    elif kind == "spank":
        dur = 1.6
    else:
        return None

    n_frames = max(12, int(round(dur * fps)))
    dt = dur / n_frames

    static_params: dict[str, float] = {}
    for pid, val in (action.get("requires") or []) + (action.get("prep") or []):
        if pid in pmap:
            static_params[pid] = clamp_val(pid, val, pmap)

    dyn_series: dict[str, list[tuple[float, float]]] = defaultdict(list)
    px = drag.get("px") or ""
    py = drag.get("py") or ""

    if auto and auto.get("pat", 0) > 0:
        pat = int(auto["pat"])
        ax = float(auto.get("ax") or drag.get("cx") or 1.0)
        ay = float(auto.get("ay") or drag.get("cy") or 1.0)
        if px in pmap:
            lo, hi, _ = pmap[px]
            ax = min(ax, max(abs(lo), abs(hi)))
        if py in pmap:
            lo, hi, _ = pmap[py]
            ay = min(ay, max(abs(lo), abs(hi)))
        reps = max(1, round(dur / ((2.0 * math.pi) / max(1.0, float(auto.get("spd") or 4.5)))))
        for i in range(n_frames + 1):
            t = round(i * dt, 4)
            ph = (2.0 * math.pi * reps * i) / n_frames
            if pat == 1:
                vx, vy = math.cos(ph) * ax, math.sin(ph) * ay
            elif pat == 5:
                vx, vy = math.cos(-ph) * ax, math.sin(-ph) * ay
            elif pat == 2:
                vx, vy = math.sin(ph) * ax, 0.0
            elif pat == 3:
                vx, vy = 0.0, math.sin(ph) * ay
            elif pat == 4:
                vx, vy = math.sin(ph) * ax, math.sin(2.0 * ph) * ay
            else:
                vx, vy = math.sin(ph) * ax, math.cos(ph) * ay
            if px in pmap:
                lo, hi, _ = pmap[px]
                val = ((vx / ax + 1.0) * 0.5 * min(ax, hi)) if (lo >= -1e-4 and ax > 0) else vx
                dyn_series[px].append((t, round(clamp_val(px, val, pmap), 4)))
            if py in pmap:
                lo, hi, _ = pmap[py]
                val = ((vy / ay + 1.0) * 0.5 * min(ay, hi)) if (lo >= -1e-4 and ay > 0) else vy
                dyn_series[py].append((t, round(clamp_val(py, val, pmap), 4)))

    if loop and loop.get("param") in pmap:
        lpid = loop["param"]
        lo, hi, _ = pmap[lpid]
        reps = max(1, round(dur / max(0.6, 2.0 / max(0.5, float(loop.get("spd") or 1.0)))))
        for i in range(n_frames + 1):
            t = round(i * dt, 4)
            u = ((i * reps) % n_frames) / n_frames
            dyn_series[lpid].append((t, round(clamp_val(lpid, lo + (hi - lo) * u, pmap), 4)))

    if kind == "spank":
        for pid, target in list(static_params.items()):
            if "spank" in pid.lower():
                del static_params[pid]
                for i in range(n_frames + 1):
                    t = round(i * dt, 4)
                    u = i / n_frames
                    v = 0.0
                    for peak in (0.25, 0.75):
                        d = abs(u - peak)
                        if d < 0.14:
                            v = max(v, target * math.cos((d / 0.14) * math.pi * 0.5))
                    dyn_series[pid].append((t, round(clamp_val(pid, v, pmap), 4)))

    curves, used_ids = [], set()
    tot_seg, tot_pts = 0, 0
    for pid, pts in sorted(dyn_series.items()):
        segs = [pts[0][0], pts[0][1]]
        for t, v in pts[1:]:
            segs.extend([0, t, v])
        curves.append({"Target": "Parameter", "Id": pid, "Segments": segs})
        used_ids.add(pid)
        tot_seg += len(pts) - 1
        tot_pts += len(pts)

    for pid, val in sorted(static_params.items()):
        if pid in used_ids:
            continue
        curves.append({"Target": "Parameter", "Id": pid, "Segments": [0.0, round(val, 4), 0, round(dur, 4), round(val, 4)]})
        used_ids.add(pid)
        tot_seg += 1
        tot_pts += 2

    for ic in idle_curves:
        cid = ic.get("Id")
        if ic.get("Target") != "Parameter" or not cid or cid in used_ids:
            continue
        if any(k in cid.lower() for k in ("zamen", "cum", "off", "hand", "gg", "oil", "spank", "ball")):
            continue
        orig_segs = ic.get("Segments") or []
        if len(orig_segs) < 5:
            continue
        pts = [(orig_segs[0], orig_segs[1])]
        k = 2
        while k < len(orig_segs):
            st = orig_segs[k]
            if st in (0, 2, 3) and k + 2 < len(orig_segs):
                pts.append((orig_segs[k + 1], orig_segs[k + 2]))
                k += 3
            elif st == 1 and k + 6 < len(orig_segs):
                pts.append((orig_segs[k + 5], orig_segs[k + 6]))
                k += 7
            else:
                break
        if len(pts) < 2:
            continue
        max_t = pts[-1][0] or 1.0
        scale = dur / max_t
        segs = [round(pts[0][0] * scale, 4), round(pts[0][1], 4)]
        for pt_t, pt_v in pts[1:]:
            segs.extend([0, round(pt_t * scale, 4), round(pt_v, 4)])
        curves.append({"Target": "Parameter", "Id": cid, "Segments": segs})
        used_ids.add(cid)
        tot_seg += len(pts) - 1
        tot_pts += len(pts)

    if not curves:
        return None
    return {
        "Version": 3,
        "Meta": {
            "Duration": dur,
            "Fps": fps,
            "Loop": True,
            "AreBeziersRestricted": True,
            "CurveCount": len(curves),
            "TotalSegmentCount": tot_seg,
            "TotalPointCount": tot_pts,
            "UserDataCount": 0,
            "TotalUserDataSize": 0,
        },
        "Curves": curves,
    }


def main() -> int:
    moc_meta = read_moc3_metadata()
    mirai_meta = json.loads(META_IN.read_text(encoding="utf-8"))
    avail_sfx = {p.stem for p in (ASSETS_AUDIO / "sfx").glob("*.opus")} if (ASSETS_AUDIO / "sfx").is_dir() else set()
    avail_bgm = {p.stem for p in (ASSETS_AUDIO / "bgm").glob("*.opus")} if (ASSETS_AUDIO / "bgm").is_dir() else set()

    def surl(*cands) -> str:
        for c in cands:
            if c in avail_sfx:
                return f"{AUDIO_BASE}/sfx/{c}.opus"
        return ""

    def burl() -> str:
        for c in ("BGM06_B", "BGM06_A", "BGM03_B", "BGM01_B"):
            if c in avail_bgm:
                return f"{AUDIO_BASE}/bgm/{c}.opus"
        return f"{AUDIO_BASE}/bgm/{sorted(avail_bgm)[0]}.opus" if avail_bgm else ""

    sfx_sex = [u for u in [surl("SFX_fuckWater2", "SFX_fuckWater3"), surl("SFX_fuckCollide9", "SFX_fuckCollide3")] if u]
    sfx_wet = [u for u in [surl("SFX_fuckWater2", "SFX_fuckWater4")] if u]
    sfx_slap = [u for u in [surl("Slap")] if u]

    out_all: dict[str, dict] = {}
    total_synth = 0

    for folder in SCENES:
        mid = f"mirai/{folder}"
        canvas = moc_meta[folder]["canvas"]
        pmap = moc_meta[folder]["params"]
        W, H = canvas["w"], canvas["h"]
        tracks = (mirai_meta.get("models", {}).get(mid, {}).get("audio") or {}).get("tracks") or []
        vlist = [{"url": t, "en": ""} for t in tracks]

        def box(rx, ry, rw, rh):
            return [round(W * rx), round(H * ry), round(W * rw), round(H * rh)]

        def has(*pids):
            return all(p in pmap for p in pids)

        actions = []
        toggles = []
        key_params = []

        def track_p(pid):
            if pid and pid in pmap and pid not in key_params:
                key_params.append(pid)

        def add_act(aid, label, kind, prep, reqs, drag, auto, loop, sfx, bx):
            prep_ok = [[p, clamp_val(p, v, pmap)] for p, v in prep if p in pmap]
            req_ok = [[p, clamp_val(p, v, pmap)] for p, v in reqs if p in pmap]
            for p, _ in prep_ok + req_ok:
                track_p(p)
            if drag:
                if drag.get("px"): track_p(drag["px"])
                if drag.get("py"): track_p(drag["py"])
            if loop and loop.get("param"):
                track_p(loop["param"])
            actions.append({
                "id": aid,
                "label": label,
                "kind": kind,
                "drag": drag,
                "auto": auto,
                "loop": loop,
                "prep": prep_ok,
                "requires": req_ok,
                "sfx": sfx,
                "voices": vlist,
                "breath": "",
                "box": bx,
            })

        def add_toggle(tid, label, grp, plist):
            ok_p = []
            for p, on_v in plist:
                if p in pmap:
                    track_p(p)
                    _, _, df = pmap[p]
                    ok_p.append([p, round(clamp_val(p, on_v, pmap), 4), round(df, 4)])
            if ok_p:
                toggles.append({"id": tid, "label": label, "group": grp, "params": ok_p, "sfx": "", "voices": [], "box": None})

        # --- Actions tailored from verified .moc3 parameters ---
        # 1. Vaginal & Anal Sex
        if has("ParamGGDOn", "ParamGGDIn", "ParamGGDFuck"):
            reqs = [("ParamPantsoff", 2.0)] if has("ParamPantsoff") else []
            add_act("VaginalSex", "Vaginal Sex", "auto", [("ParamGGDOn", 1.0), ("ParamGGDIn", 10.0)], reqs,
                    {"dir": 2, "px": "", "py": "ParamGGDFuck", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 10},
                    {"pat": 3, "spd": 6.5, "ax": 0, "ay": 10}, None, sfx_sex, box(0.36, 0.58, 0.28, 0.22))
            if has("ParamGGEAnalSwtich"):
                add_act("AnalSex", "Anal Sex", "auto", [("ParamGGDOn", 1.0), ("ParamGGDIn", 10.0), ("ParamGGEAnalSwtich", 1.0)], reqs,
                        {"dir": 2, "px": "", "py": "ParamGGDFuck", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 10},
                        {"pat": 3, "spd": 6.5, "ax": 0, "ay": 10}, None, sfx_sex, box(0.38, 0.72, 0.24, 0.14))
        elif has("ParamGGAOn", "ParamGGAIn", "ParamGGFuck"):
            add_act("VaginalSex", "Vaginal Sex", "auto", [("ParamGGAOn", 1.0), ("ParamGGAIn", 10.0)], [],
                    {"dir": 2, "px": "", "py": "ParamGGFuck", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 30},
                    {"pat": 3, "spd": 6.0, "ax": 0, "ay": 30}, None, sfx_sex, box(0.36, 0.56, 0.28, 0.20))
            if has("ParamGGDAnalSwtich"):
                add_act("AnalSex", "Anal Sex", "auto", [("ParamGGAOn", 1.0), ("ParamGGAIn", 10.0), ("ParamGGDAnalSwtich", 1.0)], [],
                        {"dir": 2, "px": "", "py": "ParamGGFuck", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 30},
                        {"pat": 3, "spd": 6.0, "ax": 0, "ay": 30}, None, sfx_sex, box(0.38, 0.70, 0.24, 0.15))
        elif has("ParamGGBOn", "ParamGGBIn", "ParamGGFuck"):
            add_act("VaginalSex", "Vaginal Sex", "auto", [("ParamGGBOn", 1.0), ("ParamGGBIn", 10.0)], [],
                    {"dir": 2, "px": "", "py": "ParamGGFuck", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 30},
                    {"pat": 3, "spd": 6.0, "ax": 0, "ay": 30}, None, sfx_sex, box(0.36, 0.56, 0.28, 0.20))
            if has("ParamGGDAnalSwtich"):
                add_act("AnalSex", "Anal Sex", "auto", [("ParamGGBOn", 1.0), ("ParamGGBIn", 10.0), ("ParamGGDAnalSwtich", 1.0)], [],
                        {"dir": 2, "px": "", "py": "ParamGGFuck", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 30},
                        {"pat": 3, "spd": 6.0, "ax": 0, "ay": 30}, None, sfx_sex, box(0.38, 0.70, 0.24, 0.15))

        # 2. Thighjob (Scene3 / Scene4)
        if has("ParamGGAlegOn", "ParamGGAlegIn", "ParamGGAlegFuck"):
            add_act("Thighjob", "Thighjob", "auto", [("ParamGGAlegOn", 1.0), ("ParamGGAlegIn", 10.0)], [],
                    {"dir": 2, "px": "", "py": "ParamGGAlegFuck", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 30},
                    {"pat": 3, "spd": 5.5, "ax": 0, "ay": 30}, None, sfx_wet, box(0.28, 0.65, 0.44, 0.16))

        # 3. Fingering (Scene1)
        if has("ParamInVeginaHandOn", "ParamInVeginaHand"):
            reqs = [("ParamPantsoff", 2.0)] if has("ParamPantsoff") else []
            add_act("Fingering", "Fingering", "auto", [("ParamInVeginaHandOn", 1.0)], reqs,
                    {"dir": 2, "px": "", "py": "ParamInVeginaHand", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 10},
                    {"pat": 3, "spd": 5.0, "ax": 0, "ay": 10}, None, sfx_wet, box(0.42, 0.62, 0.16, 0.14))

        # 4. Anal Beads (All 4 scenes!)
        ball_p = "ParamInBallX" if has("ParamInBallX") else ("ParamInBallIn" if has("ParamInBallIn") else "")
        if has("ParamInBallOn") and ball_p:
            reqs = [("ParamPantsoff", 2.0)] if has("ParamPantsoff") else []
            add_act("AnalBeads", "Anal Beads", "auto", [("ParamInBallOn", 1.0)], reqs,
                    {"dir": 2, "px": "", "py": ball_p, "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 10},
                    {"pat": 3, "spd": 4.0, "ax": 0, "ay": 10}, None, sfx_wet, box(0.42, 0.74, 0.16, 0.12))

        # 5. Kiss / Foot Lick / Back Lick / Nipple Lick
        if has("ParamKissOn", "ParamTongueMove"):
            add_act("Kiss", "Kiss", "auto", [("ParamKissOn", 1.0), ("ParamTongueOn", 1.0), ("ParamMouthOpenY", 1.0)], [],
                    {"dir": 1, "px": "ParamTongueMove", "py": "", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 1},
                    {"pat": 2, "spd": 4.5, "ax": 1, "ay": 0}, None, sfx_wet, box(0.42, 0.18, 0.16, 0.10))
        if has("ParamFootTongueOn", "ParamFootTongueX", "ParamFootTongueY"):
            add_act("FootLick", "Foot Lick", "auto", [("ParamFootTongueOn", 1.0)], [],
                    {"dir": 0, "px": "ParamFootTongueX", "py": "ParamFootTongueY", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 1},
                    {"pat": 1, "spd": 4.0, "ax": 1, "ay": 1}, None, sfx_wet, box(0.18, 0.75, 0.22, 0.16))
        if has("ParamBackTongueOn", "ParamBackTongueX", "ParamBackTongueY"):
            add_act("BackLick", "Lick Back", "auto", [("ParamBackTongueOn", 1.0)], [],
                    {"dir": 0, "px": "ParamBackTongueX", "py": "ParamBackTongueY", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 1},
                    {"pat": 1, "spd": 3.5, "ax": 1, "ay": 1}, None, sfx_wet, box(0.36, 0.34, 0.28, 0.18))
        if has("ParamNippleTongueOn", "ParamNippleTongueZ"):
            add_act("NippleLick", "Lick Nipple", "auto", [("ParamNippleTongueOn", 1.0)], [],
                    {"dir": 1, "px": "ParamNippleTongueZ", "py": "", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 1},
                    {"pat": 2, "spd": 4.5, "ax": 1, "ay": 0}, None, sfx_wet, box(0.36, 0.40, 0.14, 0.10))

        # 6. Breasts & Nipples
        reqs_bra = [("ParamBraoff", 1.0)] if has("ParamBraoff") else []
        if has("ParamUpHandBreastLOn", "ParamUpHandBreastLX", "ParamUpHandBreastLY"):
            add_act("LeftBreast", "Left Breast", "auto", [("ParamUpHandBreastLOn", 1.2)], reqs_bra,
                    {"dir": 0, "px": "ParamUpHandBreastLX", "py": "ParamUpHandBreastLY", "revX": False, "revY": False, "sens": 0.5, "cx": 30, "cy": 30},
                    {"pat": 5, "spd": 4.0, "ax": 30, "ay": 30}, None, [], box(0.52, 0.36, 0.18, 0.16))
        if has("ParamUpHandBreastROn", "ParamUpHandBreastRX", "ParamUpHandBreastRY"):
            add_act("RightBreast", "Right Breast", "auto", [("ParamUpHandBreastROn", 1.2)], reqs_bra,
                    {"dir": 0, "px": "ParamUpHandBreastRX", "py": "ParamUpHandBreastRY", "revX": False, "revY": False, "sens": 0.5, "cx": 30, "cy": 30},
                    {"pat": 1, "spd": 4.0, "ax": 30, "ay": 30}, None, [], box(0.30, 0.36, 0.18, 0.16))
        if has("ParamNippleHandLOn", "ParamNippleHandLZ"):
            add_act("LeftNipple", "Left Nipple", "auto", [("ParamNippleHandLOn", 1.0)], reqs_bra,
                    {"dir": 1, "px": "ParamNippleHandLZ", "py": "", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 1},
                    {"pat": 2, "spd": 4.5, "ax": 1, "ay": 0}, None, [], box(0.56, 0.41, 0.08, 0.08))
        if has("ParamNippleHandROn", "ParamNippleHandRZ"):
            add_act("RightNipple", "Right Nipple", "auto", [("ParamNippleHandROn", 1.0)], reqs_bra,
                    {"dir": 1, "px": "ParamNippleHandRZ", "py": "", "revX": False, "revY": False, "sens": 0.5, "cx": 1, "cy": 1},
                    {"pat": 2, "spd": 4.5, "ax": 1, "ay": 0}, None, [], box(0.35, 0.41, 0.08, 0.08))

        # 7. Butt Fondle & Spank
        if has("ParamButtHandROn", "ParamButtTouchRX", "ParamButtTouchRY"):
            add_act("FondleButt", "Fondle Butt", "auto", [("ParamButtHandROn", 1.0)], [],
                    {"dir": 0, "px": "ParamButtTouchRX", "py": "ParamButtTouchRY", "revX": False, "revY": False, "sens": 0.5, "cx": 10, "cy": 10},
                    {"pat": 1, "spd": 3.5, "ax": 10, "ay": 10}, None, [], box(0.28, 0.52, 0.20, 0.18))
        if has("ParamSpankL"):
            add_act("SpankLeft", "Spank Left", "spank", [("ParamSpankL", pmap["ParamSpankL"][1])], [], None, None, None, sfx_slap, box(0.54, 0.54, 0.16, 0.16))
        if has("ParamSpankR"):
            add_act("SpankRight", "Spank Right", "spank", [("ParamSpankR", pmap["ParamSpankR"][1])], [], None, None, None, sfx_slap, box(0.28, 0.54, 0.16, 0.16))

        # 8. Fox Ears & Oil Pour
        if has("ParamEarHandLOn", "ParamEarLY"):
            add_act("FoxEars", "Rub Fox Ears", "auto", [("ParamEarHandLOn", 1.0), ("ParamEarHandROn", 1.0)], [],
                    {"dir": 2, "px": "ParamEarRY", "py": "ParamEarLY", "revX": False, "revY": False, "sens": 0.5, "cx": 10, "cy": 10},
                    {"pat": 1, "spd": 4.0, "ax": 10, "ay": 10}, None, [], box(0.32, 0.06, 0.36, 0.12))
        if has("ParamOilloop"):
            oil_prep = [(p, 1.0) for p in ("ParamOilpourOn", "ParamOilpour", "ParamOilopen") if has(p)]
            lo, hi, _ = pmap["ParamOilloop"]
            add_act("PourOil", "Pour Oil", "loop", oil_prep, reqs_bra,
                    {"dir": 0, "px": "ParamOilX" if has("ParamOilX") else "", "py": "ParamOilY" if has("ParamOilY") else "", "revX": False, "revY": False, "sens": 0.5, "cx": 10, "cy": 10},
                    None, {"param": "ParamOilloop", "spd": 1.0, "min": lo, "max": hi}, sfx_wet, box(0.42, 0.48, 0.16, 0.12))

        # --- Toggles (Clothes, View, Oil, Sweat/Wet, Cum) ---
        add_toggle("BraOff", "Bra Off", "clothes", [("ParamBraoff", 1.0)])
        add_toggle("PantiesOff", "Panties Off", "clothes", [("ParamPantsoff", 2.0)])
        add_toggle("SpreadVagina", "Spread Vagina", "clothes", [("ParamOpenVeginaHandOn", 1.0), ("ParamOpenVeginaHandX", 1.0)])
        add_toggle("Mask", "Mask / Blindfold", "view", [("ParamMaskOn", 1.0)])
        add_toggle("Mosaic", "Mosaic", "view", [("ParamMosaicOn", 1.0)])
        add_toggle("Tail", "Show Tail", "view", [("ParamTailOn", 1.0)])
        add_toggle("HeartEyes", "Heart Eyes", "view", [("ParamEyeball2On", 1.0)])
        add_toggle("Tears", "Tears", "view", [("ParamTearsOn", 1.0)])
        add_toggle("Saliva", "Saliva", "view", [("ParamSaliva1On", 1.0), ("ParamSaliva2On", 1.0)])
        add_toggle("SpankRed", "Spank Blush", "view", [("ParamSpankRedL", 1.0), ("ParamSpankRedR", 1.0)])
        oil_tgs = [(p, 1.0) for p in ("Param2OilON", "ParamBreastOilON", "ParamBackOilON", "ParamButtOilOn") if has(p)]
        if oil_tgs:
            add_toggle("OilShine", "Oil Shine", "oil", oil_tgs)
        sweat_tgs = [(p, 1.0) for p in sorted(pmap.keys()) if p.endswith("SweetOn")]
        if sweat_tgs:
            add_toggle("Sweat", "Sweat", "oil", sweat_tgs)
        wet_tgs = [(p, 1.0) for p in sorted(pmap.keys()) if "LiquidOn" in p or p == "ParamPantsWet"]
        if wet_tgs:
            add_toggle("Wet", "Wet / Juices", "oil", wet_tgs)
        cum_tgs = [(p, 1.0) for p in sorted(pmap.keys()) if p.startswith("ParamZamen") and "Anal" not in p and pmap[p][0] >= 0]
        if cum_tgs:
            add_toggle("Cum", "Cum (Body)", "semen", cum_tgs)
        anal_cum_tgs = [(p, 1.0) for p in sorted(pmap.keys()) if p.startswith("ParamZamenAnal") and pmap[p][0] >= 0]
        if anal_cum_tgs:
            add_toggle("AnalCum", "Anal Cum", "semen", anal_cum_tgs)

        # Synthesize .motion3.json action loops
        mdir = ASSETS_MIRAI / folder / "motions"
        mdir.mkdir(parents=True, exist_ok=True)
        for old_f in mdir.glob("act_*.motion3.json"):
            old_f.unlink()
        idle_curves = []
        for cand in ("motion1_idle.motion3.json", "motion1_idle1.motion3.json"):
            ip = mdir / cand
            if ip.is_file():
                try:
                    idle_curves = json.loads(ip.read_text(encoding="utf-8")).get("Curves") or []
                except Exception:
                    idle_curves = []
                break
        synth_cnt = 0
        for act in actions:
            md = synth_action_motion(act, pmap, idle_curves)
            if not md:
                continue
            fn = f"act_{sanitize_ascii(act['id'])}.motion3.json"
            (mdir / fn).write_bytes(json.dumps(md, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            act["motion"] = fn[:-13]
            synth_cnt += 1
            total_synth += 1

        sliders = []
        for pid in key_params:
            lo, hi, df = pmap[pid]
            if abs(hi - lo) >= 1e-4:
                sliders.append({"id": pid, "label": nice_label(pid), "min": lo, "max": hi, "def": df})

        edir = ASSETS_MIRAI / folder / "expressions"
        exprs = []
        if edir.is_dir():
            for ef in sorted(edir.glob("*.exp3.json")):
                stem = ef.name[:-10]
                exprs.append({"id": stem, "label": EXPR_LABELS.get(stem, nice_label(stem))})

        out_all[mid] = {
            "canvas": canvas,
            "bgm": burl(),
            "breath": "",
            "actions": actions,
            "toggles": toggles,
            "sliders": sliders,
            "expressions": exprs,
        }
        print(f"  OK mirai/{folder:16s}: {len(actions):2d} actions ({synth_cnt:2d} synth .motion3), {len(toggles):2d} toggles, {len(sliders):2d} sliders, {len(exprs)} exprs", flush=True)

    raw = json.dumps(out_all, ensure_ascii=False, indent=2)
    if CJK_RE.search(raw):
        raise RuntimeError("CJK found in mirai-live2d-interactive.json")
    OUT_JSON.write_text(raw, encoding="utf-8")
    print(f"\nSAVED {OUT_JSON} ({len(raw):,}B, 0 CJK) + {total_synth} synthesized .motion3.json loops!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
