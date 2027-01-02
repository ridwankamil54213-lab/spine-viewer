#!/usr/bin/env python3
"""
Polish all 8 Live2D Cubism 5.0 H-Scenes of Sugar-Mommied by a Fox Babe (Steam 4424120):
  1. Reads exact canvasinfo & parameter [min, max, def] from each .moc3 via Live2DCubismCore 5.1.0.
  2. Extracts Unity Live2D interactive modules from gamecg01..08 bundles:
       - Live2DPart_Host (partName, conditions)
       - Live2DModule_Drag (dragDirection, parameterX/Y, reverse, sensitivity, clampX/Y)
       - Live2DModule_AutoMotion (autoPattern, autoSpeed, autoAmpX/Y)
       - Live2DModule_Preparation (prepParameters)
       - Live2DModule_DragLock / DragUnlock (clothes/leg state toggles)
       - Live2DModule_Loop (oil/shower/tongue loops)
       - Live2DModule_ScrubAudio (SFX clip keys mapped to /sugarmommyfox-audio/sfx/*.opus)
       - BoxCollider2D / PolygonCollider2D (converted to exact Cubism canvas pixel hitboxes)
       - Live2DStateMachine_ParameterControlModule (Mask, AllCloth, Bra, CSView X-Ray, Oil, Semen)
       - Live2DStateMachine_FeelingPulse + Live2DAudioList + CharacterDialogData (JP voices + EN subtitles)
  3. Synthesizes smooth 30 FPS looping .motion3.json clips (act_*.motion3.json) for every
     interactive H-action, complete with prerequisite pose/clothes params, prep params,
     AutoPattern/Loop waveforms, and merged idle breathing.
  4. Writes /root/spine-viewer/data/sugarmommyfox-live2d-interactive.json for the live stage panel.

Usage:
  /srv/venv-spine/bin/python tools/sugarmommyfox/build_live2d_polish.py
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy

DATA_ROOT = Path(
    "/srv/spine-assets/sugarmommyfox/extracted/"
    "Sugar-Mommied by a Fox Babe-2026-12-14/Suger-Mommied by a FoxBabe_Data"
)
AA = DATA_ROOT / "StreamingAssets/aa/StandaloneWindows64"
VIEWER = Path("/root/spine-viewer")
ASSETS_MODELS = VIEWER / "assets/sugarmommyfox"
ASSETS_AUDIO = VIEWER / "assets/sugarmommyfox-audio"
OUT_JSON = VIEWER / "data/sugarmommyfox-live2d-interactive.json"
AUDIO_BASE = "/sugarmommyfox-audio"

CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")

SCENES = [
    ("gamecg01", "Scene1", "GameCG01_Massage", "hscene_assets_hscene"),
    ("gamecg02", "Scene2", "GameCG02_Bathing", "hscene_assets_hscene"),
    ("gamecg03", "Scene3", "GameCG03_Intercrural", "hscene_assets_hscene"),
    ("gamecg04", "Scene4", "GameCG04_Oral", "hscene_fullonly_assets_hscene"),
    ("gamecg05", "Scene5", "GameCG05_Titjob", "hscene_fullonly_assets_hscene"),
    ("gamecg06", "Scene6", "GameCG06_Anal", "hscene_fullonly_assets_hscene"),
    ("gamecg07", "Scene7", "GameCG07_Footjob", "hscene_fullonly_assets_hscene"),
    ("gamecg08", "Scene8", "GameCG08_Wedding", "hscene_fullonly_assets_hscene"),
]

# Clean human-readable EN labels for Unity partName / controlName
LABEL_MAP = {
    "FuckVagina": "Vaginal Sex",
    "FuckAnal": "Anal Sex",
    "ButtFuck": "Doggy Sex",
    "IntercruralSex": "Intercrural",
    "LegSex": "Thighjob",
    "Fap": "Handjob",
    "SuckDick": "Blowjob",
    "DeepThroat": "Deep Throat",
    "LickDick": "Lick Shaft",
    "LickGlans": "Lick Tip",
    "TitsJob": "Titjob",
    "NippleTitsJob": "Nipple Titjob",
    "HeavyFootJob": "Heavy Footjob",
    "LightFootPlay": "Light Footjob",
    "LickVagina": "Cunnilingus",
    "LickNeck": "Lick Neck",
    "LickNipple": "Lick Nipple",
    "Kiss": "Kiss",
    "LeftBreast": "Left Breast",
    "RightBreast": "Right Breast",
    "TouchBreast": "Fondle Breasts",
    "Breast": "Fondle Breasts",
    "LeftNipple": "Left Nipple",
    "RightNipple": "Right Nipple",
    "TouchLeftNipple": "Pinch Nipples",
    "TouchNipple": "Pinch Nipples",
    "Nipple": "Pinch Nipples",
    "TouchHead": "Headpat",
    "TouchLeftEar": "Left Fox Ear",
    "TouchRightEar": "Right Fox Ear",
    "TouchLeg1": "Massage Legs",
    "TouchLeg2": "Spread Legs Rub",
    "TouchLeg": "Stroke Legs",
    "TouchShouder": "Rub Shoulder",
    "TouchVagina1": "Finger (Closed)",
    "TouchVagina2": "Finger (Spread)",
    "Oil": "Pour Oil",
    "WashBody": "Shower",
    "WashBack": "Wash Back",
    "WashButt": "Wash Butt",
    "WashTailA": "Wash Tail A",
    "WashTailB": "Wash Tail B",
    "WashTailC": "Wash Tail C",
    "MesageButt": "Massage Butt",
    "MessageBack": "Massage Back",
    "MessageShoulder": "Massage Shoulder",
    "MessageTail": "Brush Tail",
    "SlapLeftAss": "Spank Left",
    "SlapRightAss": "Spank Right",
    # Toggles / Controls
    "TowelHalf": "Towel Half Off",
    "TowelAll": "Towel All Off",
    "OpenLeg": "Spread Legs",
    "BarOff": "Bra Off",
    "TakeOffBar": "Bra Off",
    "Bra": "Bra Off",
    "PantyOff": "Panties Off",
    "Half_Apron": "Apron Half Off",
    "All_Apron": "Apron Off",
    "AllCloth": "Dress Off",
    "Mask": "Mask / Blindfold",
    "CSView": "X-Ray View",
    "CSview": "X-Ray View",
    "Tail": "Hide Tail",
    "WhiteSock": "White Stockings",
    "BareFoot": "Barefoot",
    "RightTitsOil": "Right Breast Oil",
    "LeftTitsOil": "Left Breast Oil",
    "ChestOil": "Chest Oil",
    "BellyOil": "Belly Oil",
    "LegOil": "Leg Oil",
    "Semen": "Cum (All)",
    "AllSemen": "Cum (All)",
    "HeadSemen": "Face Cum",
    "FaceSemen": "Face Cum",
    "NeckSemen": "Neck Cum",
    "ChestSemen": "Chest Cum",
    "BellySemen": "Belly Cum",
    "BackSemen": "Back Cum",
    "ButtSemen": "Butt Cum",
    "LegSemen": "Leg Cum",
    "FeetSemen": "Feet Cum",
    "VaginaSemen": "Vagina Cum",
    "AnalSemen": "Anal Cum",
    "DickSemen": "Penis Cum",
    "ToungeSemen": "Tongue Cum",
    "LegAndVaginaSemen": "Leg & Vagina Cum",
}

SFX_KEY_MAP = {
    "Massage1": "SFX_HScene_Massage1",
    "Massage2": "SFX_HScene_Massage2",
    "MassageTail1": "SFX_HScene_MassageTail1",
    "MassageTail2": "SFX_HScene_MassageTail2",
    "BathBody1": "SFX_HScene_BathBody1",
    "BathBody2": "SFX_HScene_BathBody2",
    "BathTail1": "SFX_HScene_BathTail1",
    "BathTail2": "SFX_HScene_BathTail2",
    "Clothes_Off": "SFX_HScene_ClothesOff",
    "TitJob1": "SFX_HScene_Titjob1",
    "TitJob2": "SFX_HScene_Titjob2",
    "BlackStockings1": "SFX_HScene_BlackStockings1",
    "BlackStockings2": "SFX_HScene_BlackStockings2",
    "WhiteStockings1": "SFX_HScene_WhiteStockings1",
    "WhiteStockings2": "SFX_HScene_WhiteStockings2",
    "Barefoot1": "SFX_HScene_Barefoot1",
    "Barefoot2": "SFX_HScene_Barefoot2",
    "Shower": "SFX_HScene_Shower",
}

EXPR_LABEL_MAP = {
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


def clean_en(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", "", str(s))
    s = s.replace("\\n", " ").replace("\r", " ").replace("\n", " ")
    s = CJK_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def sanitize_ascii(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(s).strip()).strip("_.")
    return s or "item"


def nice_label(raw: str) -> str:
    if raw in LABEL_MAP:
        return LABEL_MAP[raw]
    s = re.sub(r"^Param", "", raw)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    s = s.replace("_", " ").strip()
    return clean_en(s) or raw


def read_moc3_metadata() -> dict[str, dict]:
    """Read exact canvasinfo and parameter [min, max, def] for all 8 .moc3 via Live2DCubismCore 5.1.0."""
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
  const base = path.join(process.argv[1], "assets/sugarmommyfox");
  const out = {};
  for (const dir of fs.readdirSync(base).sort()) {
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
    # Strip any SDK version log lines before JSON
    txt = pr.stdout
    jstart = txt.find("{")
    return json.loads(txt[jstart:])


def load_char_dialog() -> dict[str, str]:
    renv = UnityPy.load(str(DATA_ROOT / "resources.assets"))
    for o in renv.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            if d.m_Name == "CharacterDialogData":
                raw = d.m_Script if isinstance(d.m_Script, str) else bytes(d.m_Script).decode("utf-8", "replace")
                return {r["ID"]: clean_en(r.get("Content_en") or "") for r in json.loads(raw)}
    return {}


def clamp_val(pid: str, val: float, pmap: dict[str, list[float]]) -> float:
    if pid in pmap:
        lo, hi, _ = pmap[pid]
        return max(lo, min(hi, float(val)))
    return float(val)


def synth_action_motion(
    action: dict,
    pmap: dict[str, list[float]],
    idle_curves: list[dict],
) -> dict | None:
    """Synthesize a seamless 30 FPS looping .motion3.json for an interactive action."""
    fps = 30.0
    # Determine cycle duration cleanly
    auto = action.get("auto")
    loop = action.get("loop")
    drag = action.get("drag") or {}
    kind = action.get("kind")

    if auto and auto.get("pat", 0) > 0:
        # In Unity Live2DModule_AutoMotion, autoSpeed is angular rad/s (typical 3..8 rad/s -> 0.8..2.1s/cycle)
        spd = max(1.0, float(auto.get("spd") or 4.0))
        period = (2.0 * math.pi) / spd
        # Repeat cycles so clip lasts ~2.4–4.0s cleanly
        reps = max(1, round(3.0 / period))
        dur = round(period * reps, 3)
    elif loop:
        spd = max(0.5, float(loop.get("spd") or 1.0))
        period = max(0.6, 2.0 / spd)
        reps = max(1, round(2.5 / period))
        dur = round(period * reps, 3)
    elif kind == "spank":
        dur = 1.6
    elif drag.get("px") or drag.get("py"):
        dur = 2.4
    else:
        return None

    n_frames = max(12, int(round(dur * fps)))
    dt = dur / n_frames

    # Static state parameters (requires + prep)
    static_params: dict[str, float] = {}
    for pid, val in action.get("requires") or []:
        if pid in pmap:
            static_params[pid] = clamp_val(pid, val, pmap)
    for pid, val in action.get("prep") or []:
        if pid in pmap:
            static_params[pid] = clamp_val(pid, val, pmap)

    # Dynamic curves
    dyn_series: dict[str, list[tuple[float, float]]] = defaultdict(list)
    px = drag.get("px") or ""
    py = drag.get("py") or ""

    if auto and auto.get("pat", 0) > 0:
        pat = int(auto["pat"])
        ax = float(auto.get("ax") or drag.get("cx") or 1.0)
        ay = float(auto.get("ay") or drag.get("cy") or 1.0)
        if px in pmap:
            lo, hi, df = pmap[px]
            ax = min(ax, max(abs(lo), abs(hi)))
        if py in pmap:
            lo, hi, df = pmap[py]
            ay = min(ay, max(abs(lo), abs(hi)))
        reps = max(1, round(dur / ((2.0 * math.pi) / max(1.0, float(auto.get("spd") or 4.0)))))
        for i in range(n_frames + 1):
            t = round(i * dt, 4)
            ph = (2.0 * math.pi * reps * i) / n_frames
            if pat == 1:  # Circle
                vx, vy = math.cos(ph) * ax, math.sin(ph) * ay
            elif pat == 5:  # CircleReverse
                vx, vy = math.cos(-ph) * ax, math.sin(-ph) * ay
            elif pat == 2:  # Horizontal
                vx, vy = math.sin(ph) * ax, 0.0
            elif pat == 3:  # Vertical
                vx, vy = 0.0, math.sin(ph) * ay
            elif pat == 4:  # FigureEight
                vx, vy = math.sin(ph) * ax, math.sin(2.0 * ph) * ay
            else:
                vx, vy = math.sin(ph) * ax, math.cos(ph) * ay

            # For one-sided parameters (min >= 0), remap [-amp, +amp] -> [0, amp]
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
            val = lo + (hi - lo) * u
            dyn_series[lpid].append((t, round(clamp_val(lpid, val, pmap), 4)))
        # Subtle sway on drag X/Y if also present (e.g., Oil bottle / Shower nozzle)
        for axis_p, amp in ((px, drag.get("cx")), (py, drag.get("cy"))):
            if axis_p in pmap and axis_p not in dyn_series:
                lo2, hi2, _ = pmap[axis_p]
                a = min(float(amp or 1.0), max(abs(lo2), abs(hi2))) * 0.65
                for i in range(n_frames + 1):
                    t = round(i * dt, 4)
                    ph = (2.0 * math.pi * i) / n_frames
                    v = (math.sin(ph) if axis_p == px else math.cos(ph)) * a
                    if lo2 >= -1e-4:
                        v = (v / a + 1.0) * 0.5 * min(a, hi2) if a > 0 else 0.0
                    dyn_series[axis_p].append((t, round(clamp_val(axis_p, v, pmap), 4)))

    if kind == "drag" and not auto and not loop:
        # Washing / scrubbing actions without AutoMotion (e.g. WashBack, WashButt, WashTailA/B/C)
        for axis_p, amp, is_y in ((px, drag.get("cx"), False), (py, drag.get("cy"), True)):
            if axis_p in pmap:
                lo, hi, _ = pmap[axis_p]
                a = min(float(amp or 1.0), max(abs(lo), abs(hi))) * 0.85
                for i in range(n_frames + 1):
                    t = round(i * dt, 4)
                    ph = (2.0 * math.pi * 2.0 * i) / n_frames
                    v = (math.sin(ph) if not is_y else math.cos(ph)) * a
                    if lo >= -1e-4:
                        v = (v / a + 1.0) * 0.5 * min(a, hi) if a > 0 else 0.0
                    dyn_series[axis_p].append((t, round(clamp_val(axis_p, v, pmap), 4)))

    if kind == "spank":
        # Quick slap pulse on prep param (e.g., ParamSpankL / ParamSpankR)
        for pid, target in list(static_params.items()):
            if "spank" in pid.lower():
                del static_params[pid]
                for i in range(n_frames + 1):
                    t = round(i * dt, 4)
                    u = i / n_frames
                    # Sharp strike at u=0.25 and u=0.75
                    v = 0.0
                    for peak in (0.25, 0.75):
                        d = abs(u - peak)
                        if d < 0.14:
                            v = max(v, target * math.cos((d / 0.14) * math.pi * 0.5))
                    dyn_series[pid].append((t, round(clamp_val(pid, v, pmap), 4)))

    # Build final curves list
    curves = []
    used_ids = set()
    tot_seg = 0
    tot_pts = 0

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

    # Merge idle breathing curves for non-conflicting parameters so Himari stays alive
    for ic in idle_curves:
        cid = ic.get("Id")
        if ic.get("Target") != "Parameter" or not cid or cid in used_ids:
            continue
        # Only bring natural idle body/breath/hair/eye curves (skip reset/override/cum params)
        if any(k in cid.lower() for k in ("zamen", "cum", "off", "hand", "gg", "oil", "water", "spank")):
            continue
        # Rescale idle curve time to fit [0, dur]
        orig_segs = ic.get("Segments") or []
        if len(orig_segs) < 5:
            continue
        # Extract (t, v) pairs
        pts = [(orig_segs[0], orig_segs[1])]
        k = 2
        while k < len(orig_segs):
            st = orig_segs[k]
            if st == 0 and k + 2 < len(orig_segs):
                pts.append((orig_segs[k + 1], orig_segs[k + 2]))
                k += 3
            elif st == 1 and k + 6 < len(orig_segs):
                pts.append((orig_segs[k + 5], orig_segs[k + 6]))
                k += 7
            elif st in (2, 3) and k + 2 < len(orig_segs):
                pts.append((orig_segs[k + 1], orig_segs[k + 2]))
                k += 3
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
    print("=== Reading .moc3 canvasinfo & parameter ranges via Live2DCubismCore 5.1.0 ===", flush=True)
    moc_meta = read_moc3_metadata()
    char_dlg = load_char_dialog()

    avail_voices = {p.stem for p in (ASSETS_AUDIO / "voice").glob("*.opus")}
    avail_sfx = {p.stem for p in (ASSETS_AUDIO / "sfx").glob("*.opus")}
    avail_bgm = {p.stem for p in (ASSETS_AUDIO / "bgm").glob("*.opus")}

    def vurl(k: str) -> str:
        s = sanitize_ascii(k)
        return f"{AUDIO_BASE}/voice/{s}.opus" if s in avail_voices else ""

    def surl(k: str) -> str:
        if not k:
            return ""
        mapped = SFX_KEY_MAP.get(k, k)
        for cand in (mapped, sanitize_ascii(mapped), f"SFX_HScene_{k}"):
            if cand in avail_sfx:
                return f"{AUDIO_BASE}/sfx/{cand}.opus"
        return ""

    def burl(k: str) -> str:
        for cand in (f"{k}_B", f"{k}_A", k):
            if cand in avail_bgm:
                return f"{AUDIO_BASE}/bgm/{cand}.opus"
        return ""

    out_all: dict[str, dict] = {}
    total_synth = 0

    for sc, scene_key, folder, bdir in SCENES:
        bp = next((AA / bdir).glob(f"{sc}_*.bundle"))
        env = UnityPy.load(str(bp))
        scripts = {o.path_id: o.read().m_Name for o in env.objects if o.type.name == "MonoScript"}
        go_name = {o.path_id: o.read().m_Name for o in env.objects if o.type.name == "GameObject"}
        tr_go, go_tr, tr_parent = {}, {}, {}
        for o in env.objects:
            if o.type.name in ("Transform", "RectTransform"):
                d = o.read()
                gp = d.m_GameObject.path_id
                tr_go[o.path_id] = gp
                go_tr[gp] = o.path_id
                tr_parent[o.path_id] = d.m_Father.path_id

        def in_hscene(gp: int) -> bool:
            t = go_tr.get(gp, 0)
            while t:
                if "_HScene" in go_name.get(tr_go.get(t), ""):
                    return True
                t = tr_parent.get(t, 0)
            return False

        # Collect scene components
        by_gp: dict[int, dict] = defaultdict(dict)
        pools_map: dict[str, list[str]] = {}
        feeling_zones: list[dict] = []
        param_controls: list[dict] = []
        bgm_name = ""

        for o in env.objects:
            if o.type.name == "MonoBehaviour":
                d = o.read()
                sn = scripts.get(d.m_Script.path_id, "")
                if sn == "HSceneBGM":
                    tt = o.read_typetree()
                    if tt.get("bgmName"):
                        bgm_name = str(tt["bgmName"]).strip()
                elif sn == "Live2DAudioList":
                    tt = o.read_typetree()
                    for pl in tt.get("pools") or []:
                        pid_s = str(pl.get("id") or "").strip()
                        if not pid_s:
                            continue
                        clips = [str(c.get("addressKey") or "").strip() for c in (pl.get("clips") or []) if c.get("addressKey")]
                        if clips and pid_s not in pools_map:
                            pools_map[pid_s] = clips
                elif sn in (
                    "Live2DPart_Host", "Live2DModule_Drag", "Live2DModule_AutoMotion",
                    "Live2DModule_DragLock", "Live2DModule_DragUnlock", "Live2DModule_Loop",
                    "Live2DModule_Preparation", "Live2DModule_ScrubAudio",
                ):
                    tt = o.read_typetree()
                    gp = (tt.get("m_GameObject") or {}).get("m_PathID", 0)
                    if in_hscene(gp):
                        by_gp[gp][sn] = tt
                elif sn == "Live2DStateMachine_FeelingPulse":
                    tt = o.read_typetree()
                    gp = (tt.get("m_GameObject") or {}).get("m_PathID", 0)
                    if in_hscene(gp):
                        feeling_zones = tt.get("zones") or []
                elif sn == "Live2DStateMachine_ParameterControlModule":
                    tt = o.read_typetree()
                    gp = (tt.get("m_GameObject") or {}).get("m_PathID", 0)
                    if in_hscene(gp):
                        param_controls = tt.get("parameterControlConfigs") or []
            elif o.type.name in ("BoxCollider2D", "PolygonCollider2D"):
                tt = o.read_typetree()
                gp = (tt.get("m_GameObject") or {}).get("m_PathID", 0)
                if in_hscene(gp):
                    by_gp[gp][o.type.name] = tt

        # Map partName -> voice list & breath URL from FeelingPulse
        part_voices: dict[str, list[dict]] = {}
        part_breath: dict[str, str] = {}
        for z in feeling_zones:
            ap = str(z.get("audioPoolId") or "")
            bp_id = str(z.get("breathPoolId") or "")
            vlist = []
            for ck in pools_map.get(ap) or []:
                u = vurl(ck)
                if u:
                    vlist.append({"url": u, "en": char_dlg.get(ck, "")})
            b_u = ""
            for ck in pools_map.get(bp_id) or []:
                u = vurl(ck)
                if u:
                    b_u = u
                    break
            for p_id in z.get("partIds") or []:
                if vlist:
                    part_voices[p_id] = vlist
                if b_u:
                    part_breath[p_id] = b_u

        canvas = moc_meta[folder]["canvas"]
        pmap = moc_meta[folder]["params"]
        ox, oy, ppu = canvas["ox"], canvas["oy"], canvas["ppu"]

        def collider_box(m: dict) -> list[int] | None:
            if "BoxCollider2D" in m:
                c = m["BoxCollider2D"]
                off = c.get("m_Offset") or {}
                sz = c.get("m_Size") or {}
                w = float(sz.get("x") or 0) * ppu
                h = float(sz.get("y") or 0) * ppu
                if w < 4 or h < 4:
                    return None
                cx = ox + float(off.get("x") or 0) * ppu
                cy = oy - float(off.get("y") or 0) * ppu
                return [round(cx - w / 2), round(cy - h / 2), round(w), round(h)]
            if "PolygonCollider2D" in m:
                c = m["PolygonCollider2D"]
                off = c.get("m_Offset") or {}
                ofx, ofy = float(off.get("x") or 0), float(off.get("y") or 0)
                xs, ys = [], []
                for path_pts in (c.get("m_Points") or {}).get("m_Paths") or []:
                    for pt in path_pts:
                        xs.append(ox + (float(pt.get("x") or 0) + ofx) * ppu)
                        ys.append(oy - (float(pt.get("y") or 0) + ofy) * ppu)
                if len(xs) >= 2:
                    x0, x1 = min(xs), max(xs)
                    y0, y1 = min(ys), max(ys)
                    if x1 - x0 >= 4 and y1 - y0 >= 4:
                        return [round(x0), round(y0), round(x1 - x0), round(y1 - y0)]
            return None

        # First pass: collect DragLock parts & their conditions so we can resolve prerequisites transitively
        lock_parts: dict[str, dict] = {}
        part_by_param: dict[str, str] = {}
        for gp, m in by_gp.items():
            host = m.get("Live2DPart_Host") or {}
            pname = str(host.get("partName") or "").strip()
            dl = m.get("Live2DModule_DragLock")
            if pname and dl:
                lparam = str(dl.get("dragLockParameter") or "").strip()
                lthr = float(dl.get("dragLockThreshold") or 1.0)
                conds = [
                    (str(c.get("ConditionParameter") or ""), float(c.get("ConditionValue") or 0.0))
                    for c in (host.get("conditions") or [])
                    if c.get("ConditionParameter")
                ]
                lock_parts[pname] = {
                    "param": lparam,
                    "val": lthr,
                    "conds": conds,
                    "box": collider_box(m),
                    "sfx": surl((m.get("Live2DModule_ScrubAudio") or {}).get("clipKeyA") or ""),
                }
                if lparam:
                    part_by_param[lparam] = pname

        def resolve_requires(raw_conds: list[tuple[str, float]], prep_ids: set[str]) -> list[list]:
            out_map: dict[str, float] = {}
            stack = list(raw_conds)
            seen = set()
            while stack:
                cp, cv = stack.pop()
                if not cp or cp in seen:
                    continue
                seen.add(cp)
                if cp in pmap and abs(cv) > 1e-4 and cp not in prep_ids:
                    out_map[cp] = round(clamp_val(cp, cv, pmap), 4)
                    # Follow parent lock part conditions (e.g. OpenLeg -> TowelAll -> TowelHalf)
                    parent_pn = part_by_param.get(cp)
                    if parent_pn and parent_pn in lock_parts:
                        for pcp, pcv in lock_parts[parent_pn]["conds"]:
                            if pcp not in seen and abs(pcv) > 1e-4:
                                stack.append((pcp, pcv))
            return [[k, v] for k, v in out_map.items()]

        # Build actions & toggles
        actions: list[dict] = []
        toggles: list[dict] = []
        seen_toggle_ids = set()
        key_params: list[str] = []

        def track_param(pid: str):
            if pid and pid in pmap and pid not in key_params:
                key_params.append(pid)

        # 1) DragLock toggles (TowelHalf, TowelAll, OpenLeg, BarOff, PantyOff, Half_Apron, All_Apron, TakeOffBar)
        for pname, lp in lock_parts.items():
            if not lp["param"] or lp["param"] not in pmap:
                continue
            track_param(lp["param"])
            lo, hi, df = pmap[lp["param"]]
            on_val = round(clamp_val(lp["param"], lp["val"], pmap), 4)
            params_list = [[lp["param"], on_val, round(df, 4)]]
            # Add prerequisite lock params so turning on e.g. TowelAll also enables TowelHalf
            reqs = resolve_requires(lp["conds"], {lp["param"]})
            for rp, rv in reqs:
                if rp != lp["param"]:
                    params_list.insert(0, [rp, rv, None])  # None = leave unchanged when toggling off
            toggles.append({
                "id": pname,
                "label": nice_label(pname),
                "group": "clothes",
                "params": params_list,
                "sfx": lp["sfx"] or surl("Clothes_Off"),
                "voices": part_voices.get(pname) or [],
                "box": lp["box"],
            })
            seen_toggle_ids.add(pname.lower())

        # 2) ParameterControlModule toggles (Mask, AllCloth, Bra, CSView, WhiteSock, BareFoot, Tail, Oil, Semen)
        for pc in param_controls:
            cname = str(pc.get("controlName") or "").strip()
            if not cname or cname.lower() in seen_toggle_ids:
                continue
            plist = []
            for pr in pc.get("parameters") or []:
                pid = str(pr.get("parameterId") or "").strip()
                if not pid or pid not in pmap:
                    continue
                track_param(pid)
                lo, hi, df = pmap[pid]
                tv = float(pr.get("targetValue", hi))
                if abs(tv - df) < 1e-4:
                    tv = hi if abs(hi - df) > 1e-4 else lo
                plist.append([pid, round(clamp_val(pid, tv, pmap), 4), round(df, 4)])
            if not plist:
                continue
            low = cname.lower()
            if "semen" in low:
                grp = "semen"
            elif "oil" in low:
                grp = "oil"
            elif any(k in low for k in ("csview", "mask", "tail")):
                grp = "view"
            else:
                grp = "clothes"
            toggles.append({
                "id": cname,
                "label": nice_label(cname),
                "group": grp,
                "params": plist,
                "sfx": surl("Clothes_Off") if grp == "clothes" else "",
                "voices": [],
                "box": None,
            })
            seen_toggle_ids.add(cname.lower())

        # 3) Interactive actions (AutoMotion / Loop / Drag+Prep / Spank)
        for gp, m in sorted(by_gp.items(), key=lambda kv: str((kv[1].get("Live2DPart_Host") or {}).get("partName") or "zzz")):
            host = m.get("Live2DPart_Host") or {}
            pname = str(host.get("partName") or "").strip()
            if not pname:
                continue
            # Skip pure Lock / Unlock / camera MoveHead/MoveBody/MoveHand parts
            if "Live2DModule_DragLock" in m or "Live2DModule_DragUnlock" in m:
                continue
            if pname in ("MoveHead", "MoveBody", "MoveHand"):
                continue

            dr = m.get("Live2DModule_Drag")
            am = m.get("Live2DModule_AutoMotion")
            lp = m.get("Live2DModule_Loop")
            pr = m.get("Live2DModule_Preparation")
            sa = m.get("Live2DModule_ScrubAudio")

            prep_raw = ((pr or {}).get("preparation") or {}).get("prepParameters") or []
            prep = []
            prep_seen = set()
            for x in prep_raw:
                pid = str(x.get("parameterId") or "").strip()
                if pid and pid in pmap and pid not in prep_seen:
                    prep_seen.add(pid)
                    track_param(pid)
                    prep.append([pid, round(clamp_val(pid, float(x.get("targetValue", 1.0)), pmap), 4)])

            raw_conds = [
                (str(c.get("ConditionParameter") or ""), float(c.get("ConditionValue") or 0.0))
                for c in (host.get("conditions") or [])
                if c.get("ConditionParameter")
            ]
            requires = resolve_requires(raw_conds, prep_seen)
            # Special fix for GameCG06 FuckVagina/FuckAnal: requires apron off visually
            if sc == "gamecg06" and pname in ("FuckVagina", "FuckAnal"):
                req_keys = {r[0] for r in requires}
                for ap_p in ("ParamApronHalfOff", "ParamApronOff"):
                    if ap_p in pmap and ap_p not in req_keys:
                        requires.append([ap_p, 1.0])

            drag_obj = None
            if dr:
                px = str(dr.get("parameterX") or "").strip()
                py = str(dr.get("parameterY") or "").strip()
                if px not in pmap:
                    px = ""
                if py not in pmap:
                    py = ""
                track_param(px)
                track_param(py)
                if px or py:
                    drag_obj = {
                        "dir": int(dr.get("dragDirection") or 0),
                        "px": px,
                        "py": py,
                        "revX": bool(dr.get("isParameterXReverse")),
                        "revY": bool(dr.get("isParameterYReverse")),
                        "sens": round(float(dr.get("dragSensitivity") or 0.5), 3),
                        "cx": round(float(dr.get("clampX") or 1.0), 3),
                        "cy": round(float(dr.get("clampY") or 1.0), 3),
                    }

            auto_obj = None
            if am and int(am.get("autoPattern") or 0) > 0:
                auto_obj = {
                    "pat": int(am.get("autoPattern") or 0),
                    "spd": round(float(am.get("autoSpeed") or 4.0), 2),
                    "ax": round(float(am.get("autoAmpX") or 1.0), 2),
                    "ay": round(float(am.get("autoAmpY") or 1.0), 2),
                }

            loop_obj = None
            if lp and str(lp.get("loopParameter") or "").strip() in pmap:
                lpid = str(lp["loopParameter"]).strip()
                track_param(lpid)
                lo, hi, _ = pmap[lpid]
                loop_obj = {
                    "param": lpid,
                    "spd": round(float(lp.get("loopSpeed") or 1.0), 2),
                    "min": lo,
                    "max": hi,
                }

            if "slap" in pname.lower():
                kind = "spank"
            elif auto_obj:
                kind = "auto"
            elif loop_obj:
                kind = "loop"
            elif drag_obj:
                kind = "drag"
            else:
                continue

            sfx_list = []
            if sa:
                for sk in (sa.get("clipKeyA"), sa.get("clipKeyB")):
                    u = surl(str(sk or "").strip())
                    if u and u not in sfx_list:
                        sfx_list.append(u)
            if kind == "auto" and not sfx_list and any(k in pname.lower() for k in ("fuck", "sex", "suck", "deepthroat")):
                for fallback_sfx in ("SFX_fuckWater1", "SFX_fuckCollide3"):
                    u = surl(fallback_sfx)
                    if u:
                        sfx_list.append(u)

            actions.append({
                "id": pname,
                "label": nice_label(pname),
                "kind": kind,
                "drag": drag_obj,
                "auto": auto_obj,
                "loop": loop_obj,
                "prep": prep,
                "requires": requires,
                "sfx": sfx_list,
                "voices": part_voices.get(pname) or [],
                "breath": part_breath.get(pname) or "",
                "box": collider_box(m),
            })

        # Sort actions: primary H-actions first (Sex/Oral/Titjob/Footjob/Kiss), then breast/nipple/touch/wash/oil
        def act_priority(a: dict) -> tuple[int, str]:
            nm = a["id"].lower()
            if any(k in nm for k in ("fuck", "sex", "suck", "deepthroat", "titsjob", "footjob", "footplay", "fap")):
                return (0, a["label"])
            if any(k in nm for k in ("kiss", "lick", "vagina", "nipple", "breast")):
                return (1, a["label"])
            if any(k in nm for k in ("oil", "wash", "slap")):
                return (2, a["label"])
            return (3, a["label"])

        actions.sort(key=act_priority)

        # Synthesize .motion3.json clips for every action!
        mdir = ASSETS_MODELS / folder / "motions"
        mdir.mkdir(parents=True, exist_ok=True)
        for old_act in mdir.glob("act_*.motion3.json"):
            old_act.unlink()

        # Load idle motion curves to merge natural breathing
        idle_curves = []
        for cand_idle in ("motion1_idle.motion3.json", "motion1_idle1.motion3.json"):
            ip = mdir / cand_idle
            if ip.is_file():
                try:
                    idle_curves = json.loads(ip.read_text(encoding="utf-8")).get("Curves") or []
                except Exception:
                    idle_curves = []
                break

        synth_names = []
        for act in actions:
            mdata = synth_action_motion(act, pmap, idle_curves)
            if not mdata:
                continue
            fname = f"act_{sanitize_ascii(act['id'])}.motion3.json"
            (mdir / fname).write_bytes(json.dumps(mdata, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            act["motion"] = fname[:-13]  # stem without .motion3.json
            synth_names.append(act["motion"])
            total_synth += 1

        # Curated live parameter sliders
        sliders = []
        for pid in key_params:
            lo, hi, df = pmap[pid]
            if abs(hi - lo) < 1e-4:
                continue
            sliders.append({
                "id": pid,
                "label": nice_label(pid),
                "min": lo,
                "max": hi,
                "def": df,
            })

        # Expressions list
        edir = ASSETS_MODELS / folder / "expressions"
        exprs = []
        if edir.is_dir():
            for ef in sorted(edir.glob("*.exp3.json")):
                stem = ef.name[:-10]
                exprs.append({
                    "id": stem,
                    "label": EXPR_LABEL_MAP.get(stem, nice_label(stem)),
                })

        # Default breath URL
        def_breath = ""
        for ck in pools_map.get("Breath") or []:
            u = vurl(ck)
            if u:
                def_breath = u
                break

        out_all[f"sugarmommyfox/{folder}"] = {
            "canvas": canvas,
            "bgm": burl(bgm_name) if bgm_name else "",
            "breath": def_breath,
            "actions": actions,
            "toggles": toggles,
            "sliders": sliders,
            "expressions": exprs,
        }
        print(
            f"  OK {folder:22s}: {len(actions):2d} actions ({len(synth_names):2d} synth .motion3), "
            f"{len(toggles):2d} toggles, {len(sliders):2d} sliders, {len(exprs)} exprs, bgm={bgm_name}",
            flush=True,
        )

    raw_out = json.dumps(out_all, ensure_ascii=False, indent=2)
    if CJK_RE.search(raw_out):
        raise RuntimeError(f"CJK leaked into {OUT_JSON}: {CJK_RE.findall(raw_out)[:10]}")
    OUT_JSON.write_text(raw_out, encoding="utf-8")
    print(f"\nSAVED {OUT_JSON} ({len(raw_out):,}B, 0 CJK) + {total_synth} synthesized .motion3.json loops!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
