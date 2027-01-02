#!/usr/bin/env python3
"""
Extract Sugar-Mommied by a Fox Babe (2026-12-14, Fox House / Mango Party, Unity Mono, Steam 4424120):
  - 8 Live2D Cubism 5.0 H-Scenes (GameCG01..08) with motions, expressions & physics3.json
  - 9 Spine 4.3.26 JSON rigs (GameCG09/10 + Close-Up inserts, CG00 Title, Dynamic_CG01/03, Events_CG04-6/08-6)
      * Synthesizes composite preset skins for multi-layer Spine rigs so every rig renders complete on open
      * Explicit per-page `pma:false` / `pma:true` from Unity material `_StraightAlphaInput`
  - ~263 Static CGs, Date CGs, Q-CGs & Backgrounds (WebP q=90, EN-only, 0 CJK)
  - 6 Videos (5 EN Prequel Comic WebMs + Ending Theme WebM)
  - Referenced JP Voices, H-SFX & BGMs encoded to .opus (64k/96k)
  - Official Steam 4424120 _game icons (no per-model thumbs)
  - data/sugarmommyfox-meta.json (EN titles, defaultSkin/defaultAnim, JP audio tracks & voiced ctScene timelines)

Usage:
  /srv/venv-spine/bin/python tools/sugarmommyfox/extract.py [--assets /root/spine-viewer/assets] [--repo .]
"""
from __future__ import annotations

import argparse
import binascii
import copy
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy
from PIL import Image

DATA_ROOT = Path(
    "/srv/spine-assets/sugarmommyfox/extracted/"
    "Sugar-Mommied by a Fox Babe-2026-12-14/Suger-Mommied by a FoxBabe_Data"
)
AA = DATA_ROOT / "StreamingAssets/aa/StandaloneWindows64"
ANALYSIS_DIR = Path("/srv/spine-assets/sugarmommyfox/analysis")

STEAM_APPID = 4424120
STEAM_HEADER = (
    "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/"
    "4424120/23523c5bf1340f2beb4d7dc9d1b5cf249013d7a4/header.jpg?t=1796954875"
)
STEAM_HEADER_FALLBACK = (
    f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{STEAM_APPID}/header.jpg"
)

REF_POSE_EPS = 1e-4
BLEND_MAP = {0: "Multiply", 1: "Add", 2: "Overwrite"}
PHYS_COMP = {0: "X", 1: "Y", 2: "Angle"}
CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")
TUT_RE = re.compile(r"^0[1-8]_")

# 8 Live2D H-Scene bundles (Scene1..Scene8)
LIVE2D_SCENES = [
    ("gamecg01", "Scene1", "GameCG01_Massage", "Himari — Late Night Game 01: Massage (Live2D)", "hscene_assets_hscene"),
    ("gamecg02", "Scene2", "GameCG02_Bathing", "Himari — Late Night Game 02: Bathing (Live2D)", "hscene_assets_hscene"),
    ("gamecg03", "Scene3", "GameCG03_Intercrural", "Himari — Late Night Game 03: Intercrural (Live2D)", "hscene_assets_hscene"),
    ("gamecg04", "Scene4", "GameCG04_Oral", "Himari — Late Night Game 04: Oral (Live2D)", "hscene_fullonly_assets_hscene"),
    ("gamecg05", "Scene5", "GameCG05_Titjob", "Himari — Late Night Game 05: Titjob (Live2D)", "hscene_fullonly_assets_hscene"),
    ("gamecg06", "Scene6", "GameCG06_Anal", "Himari — Late Night Game 06: Anal (Live2D)", "hscene_fullonly_assets_hscene"),
    ("gamecg07", "Scene7", "GameCG07_Footjob", "Himari — Late Night Game 07: Footjob (Live2D)", "hscene_fullonly_assets_hscene"),
    ("gamecg08", "Scene8", "GameCG08_Wedding", "Himari — Late Night Game 08: Wedding Dress (Live2D)", "hscene_fullonly_assets_hscene"),
]

# 9 Spine 4.3.26 rigs
SPINE_TARGETS = [
    # (bundle_glob, skel_name, out_folder, display_name, default_skin, default_anim)
    ("ui_assets_all_*.bundle", "CG00", "CG00_Title", "Himari — Title Screen (Spine)", "mouth1", "CG00/idle"),
    ("spine_assets_all_*.bundle", "Dynamic_CG01", "Dynamic_CG01", "Himari — Dynamic Story CG 01 (Spine)", "Original", "Dynamic_CG01/Dynamic_CG01"),
    ("spine_assets_all_*.bundle", "Dynamic_CG03", "Dynamic_CG03", "Himari — Dynamic Story CG 03 (Spine)", None, "Dynamic_CG03/Dynamic_CG03_01"),
    ("spine_fullonly_assets_all_*.bundle", "Events_CG04-6", "Events_CG04-6", "Himari — Event CG 04-6 (Spine)", "head1", "Events_CG04-6/Events_CG04-6"),
    ("spine_fullonly_assets_all_*.bundle", "Events_CG08-6", "Events_CG08-6", "Himari — Event CG 08-6 (Spine)", None, "Events_CG08-6/_01"),
    (
        "hscene_fullonly_assets_hscene/gamecg09_*.bundle",
        "GAME_CG09",
        "GameCG09_HotSpring",
        "Himari — Late Night Game 09: Hot Spring (Spine)",
        "Normal (Pool)",
        "GAME_CG09/GAME_CG09_1_idle & after idle",
    ),
    (
        "hscene_fullonly_assets_hscene/gamecg09_*.bundle",
        "Shot_CG01",
        "GameCG09_HotSpring_Insert",
        "Himari — Late Night Game 09: Hot Spring (Close-Up)",
        "idle & insert",
        "shot_CG01/GAME_CG09_1_idle & after idle",
    ),
    (
        "hscene_fullonly_assets_hscene/gamecg10_*.bundle",
        "Game_CG10",
        "GameCG10_Beach",
        "Himari — Late Night Game 10: Beach (Spine)",
        "Normal Eyes",
        "Game_CG10/1_Idle",
    ),
    (
        "hscene_fullonly_assets_hscene/gamecg10_*.bundle",
        "Shot_CG02",
        "GameCG10_Beach_Insert",
        "Himari — Late Night Game 10: Beach (Close-Up)",
        "zamen",
        "Shot_CG02/1_Idle",
    ),
]

# Composite skin presets prepended to multi-layer Spine JSON rigs (keeping all original skins too)
COMPOSITE_SKINS: dict[str, list[tuple[str, list[str]]]] = {
    "Dynamic_CG01": [
        ("Original", ["origin(ear main mesh)", "emo/emo origin/2_eye", "emo/emo origin/2_mouth", "tail/origin tail"]),
        ("Original (Smile)", ["origin(ear main mesh)", "emo/emo origin/3", "tail/origin tail"]),
        ("Original (Surprised)", ["origin(ear main mesh)", "emo/emo origin/4", "tail/origin tail"]),
        ("Dating", ["dating", "emo/emo dating/2_eye", "emo/emo dating/2_mouth", "tail/dating tail"]),
        ("Dating (Smile)", ["dating", "emo/emo dating/3", "tail/dating tail"]),
        ("Office Lady", ["OL", "emo/emo OL/2_eye", "emo/emo OL/2_mouth", "tail/OL tail"]),
        ("Office Lady (Smile)", ["OL", "emo/emo OL/3", "tail/OL tail"]),
        ("Undercover", ["under(main mesh)", "emo/emo under cover(main mesh)/2_eye", "emo/emo under cover(main mesh)/2_mouth", "tail/undercover tail"]),
        ("Undercover (Mask)", ["under(main mesh)", "emo/emo under cover(main mesh)/0_mask", "emo/emo under cover(main mesh)/2_eye", "emo/emo under cover(main mesh)/2_mouth", "tail/undercover tail"]),
    ],
    "GAME_CG09": [
        ("Normal (Pool)", ["breast/normal breast", "emotion/eye", "emotion/eyebrow1", "emotion/mouth1", "fog&pool/pool90%", "fog&pool/fog100%"]),
        ("Normal (Clear Water)", ["breast/normal breast", "emotion/eye", "emotion/eyebrow1", "emotion/mouth1", "fog&pool/pool50%", "fog&pool/fog30%"]),
        ("Breast Play", ["breast/breast play", "emotion/eye", "emotion/eyebrow2", "emotion/mouth2", "fog&pool/pool50%", "fog&pool/fog60%"]),
        ("Back & Butt Play", ["breast/normal breast", "play/back play", "play/butt play", "emotion/eye", "emotion/eyebrow2", "emotion/mouth2", "fog&pool/pool50%", "fog&pool/fog30%"]),
        ("Fuck Play", ["breast/normal breast", "play/fuck play & after idle", "emotion/eye", "emotion/eyebrow2", "emotion/mouth2", "fog&pool/pool50%", "fog&pool/fog30%"]),
        ("Fuck Play (Climax)", ["breast/normal breast", "play/fuck play & after idle", "emotion/eye close", "emotion/eyebrow2", "emotion/mouth3", "fog&pool/pool50%", "fog&pool/fog30%"]),
    ],
    "Shot_CG01": [
        ("Fuck Play (Cum)", ["fuck play/fuck play & after idle", "fuck play/fuck play_zamen"]),
        ("Fuck Play (Creampie)", ["fuck play/fuck play & after idle", "fuck play/fuck play_zamen inside"]),
    ],
    "Game_CG10": [
        ("Normal Eyes", ["eyes/normal eyes", "mouth/mouth"]),
        ("Heart Eyes", ["eyes/normal eyes", "eyes/normal eyes_heart", "mouth/mouth2"]),
        ("Heart Eyes (Tongue)", ["eyes/normal eyes", "eyes/normal eyes_heart", "mouth/mouth2", "mouth/mouth2_tongue"]),
        ("Eyes Closed", ["eyes/close eyes", "mouth/mouth2"]),
        ("Eyes Closed (Tongue)", ["eyes/close eyes", "mouth/mouth2", "mouth/mouth2_tongue"]),
    ],
}

# Clean ASCII filename & English title mapping for all Backgrounds (0 CJK)
BG_MAP: dict[str, tuple[str, str]] = {
    "BG04居酒屋": ("BG04_Izakaya", "Background — Izakaya"),
    "BG06-休息室＆直播間-白天": ("BG06_Lounge_StreamRoom_Day", "Background — Lounge & Stream Room (Day)"),
    "BG07露天溫泉-夜晚": ("BG07_OpenAir_HotSpring_Night", "Background — Open-Air Hot Spring (Night)"),
    "BG08-黑心公司大門-白天": ("BG08_BlackCompany_Entrance_Day", "Background — Black Company Entrance (Day)"),
    "BG10-商店街-白天": ("BG10_ShoppingStreet_Day", "Background — Shopping Street (Day)"),
    "BG10-商店街-傍晚": ("BG10_ShoppingStreet_Evening", "Background — Shopping Street (Evening)"),
    "BG10-商店街-夜晚": ("BG10_ShoppingStreet_Night", "Background — Shopping Street (Night)"),
    "BG13-攝影棚": ("BG13_PhotoStudio", "Background — Photo Studio"),
    "Beach_daytime": ("Beach_Daytime", "Background — Beach (Day)"),
    "Beach_sunset": ("Beach_Sunset", "Background — Beach (Sunset)"),
    "Beach_night": ("Beach_Night", "Background — Beach (Night)"),
    "ShrineAfter_daytime": ("Shrine_Rebuilt_Daytime", "Background — Rebuilt Shrine (Day)"),
    "alley3_night4": ("Alley_Night", "Background — Dark Alley (Night)"),
    "park_daytime": ("Park_Daytime", "Background — Park (Day)"),
    "park_night": ("Park_Night", "Background — Park (Night)"),
    "冗談社總部大廳-白天": ("BG05_AgencyLobby_Day", "Background — Agency HQ Lobby (Day)"),
    "冗談社總部大廳-黃昏": ("BG05_AgencyLobby_Sunset", "Background — Agency HQ Lobby (Sunset)"),
    "清晨": ("BG01_HimariHome_Morning", "Background — Himari's Home (Morning)"),
    "正午": ("BG01_HimariHome_Noon", "Background — Himari's Home (Noon)"),
    "晚上": ("BG01_HimariHome_Night", "Background — Himari's Home (Night)"),
    "晚上-電視": ("BG01_HimariHome_Night_TV", "Background — Himari's Home (Night, TV On)"),
    "清晨拉開窗簾": ("BG02_Bedroom_Morning_Curtains", "Background — Bedroom (Morning, Curtains Open)"),
    "晚上-月光": ("BG02_Bedroom_Night_Moonlight", "Background — Bedroom (Night, Moonlight)"),
    "晚上-開燈": ("BG02_Bedroom_Night_LightsOn", "Background — Bedroom (Night, Lights On)"),
    "浴室_無水蒸氣_清晨": ("BG03_Bathroom_Morning_Clear", "Background — Bathroom (Morning, Clear)"),
    "浴室_水蒸氣_夜晚": ("BG03_Bathroom_Night_Steam", "Background — Bathroom (Night, Steam)"),
    "水族館": ("BG11_Aquarium", "Background — Aquarium"),
    "髮廊-白天": ("BG12_HairSalon_Day", "Background — Hair Salon (Day)"),
    "髮廊-傍晚": ("BG12_HairSalon_Evening", "Background — Hair Salon (Evening)"),
    "髮廊-夜晚": ("BG12_HairSalon_Night", "Background — Hair Salon (Night)"),
}

VIDEO_TITLES = {
    "P0106_En": "Prequel Comic 01 — Pages 01–06 (EN)",
    "P0713_En": "Prequel Comic 02 — Pages 07–13 (EN)",
    "P1421_En": "Prequel Comic 03 — Pages 14–21 (EN)",
    "P2239_En": "Prequel Comic 04 — Pages 22–39 (EN)",
    "P4046_En": "Prequel Comic 05 — Pages 40–46 (EN)",
    "1110_youko": "Ending Theme — Youko",
}


def _crc32(s: str) -> int:
    return binascii.crc32(s.encode("utf-8")) & 0xFFFFFFFF


def sanitize_ascii(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(s).strip()).strip("_.")
    return s or "item"


def clean_en(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", "", str(s))
    s = s.replace("\\n", " ").replace("\r", " ").replace("\n", " ")
    s = CJK_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def find_bundle(glob_pat: str) -> Path:
    hits = sorted(AA.glob(glob_pat))
    if not hits:
        raise FileNotFoundError(f"Bundle not found: {glob_pat} in {AA}")
    return hits[0]


# ---------------------------------------------------------------------------
# Live2D AnimationClip -> .motion3.json + CubismPhysicsController -> .physics3.json
# ---------------------------------------------------------------------------
def parse_streamed(streamed) -> list[tuple[float, list[tuple[int, float, float, float]]]]:
    raw_ints = getattr(streamed, "data", None) or []
    if not raw_ints:
        return []
    raw = b"".join(struct.pack("<I", x & 0xFFFFFFFF) for x in raw_ints)
    pos, n = 0, len(raw)
    frames = []
    while pos + 8 <= n:
        t, cnt = struct.unpack_from("<fI", raw, pos)
        pos += 8
        if cnt > 20000 or pos + cnt * 20 > n:
            break
        keys = []
        for _ in range(cnt):
            idx = struct.unpack_from("<I", raw, pos)[0]
            c3, c2, c1, c0 = struct.unpack_from("<4f", raw, pos + 4)
            pos += 20
            keys.append((idx, c0, c1, c2))
        frames.append((t, keys))
    return frames


def build_motion(clip, targets: list) -> dict | None:
    muscle = getattr(clip, "m_MuscleClip", None)
    if not muscle or not getattr(muscle, "m_Clip", None):
        return None
    cdata = muscle.m_Clip.data
    streamed = getattr(cdata, "m_StreamedClip", None)
    dense = getattr(cdata, "m_DenseClip", None)
    const_clip = getattr(cdata, "m_ConstantClip", None)

    frames = parse_streamed(streamed) if streamed else []
    s_count = int(getattr(streamed, "curveCount", 0) or 0) if streamed else 0
    d_count = int(getattr(dense, "m_CurveCount", 0) or 0) if dense else 0
    c_data = list(getattr(const_clip, "data", None) or []) if const_clip else []

    duration = float(getattr(muscle, "m_StopTime", 0.0) or 0.0) - float(getattr(muscle, "m_StartTime", 0.0) or 0.0)
    if duration <= 0:
        duration = 1.0
    fps = float(getattr(clip, "m_SampleRate", 30.0) or 30.0)

    series: dict[int, list[tuple[float, float]]] = {}
    for t, keys in frames:
        if t < -REF_POSE_EPS:
            continue
        tt = 0.0 if abs(t) < 1e-6 else float(t)
        for idx, v, _i, _o in keys:
            series.setdefault(idx, []).append((tt, float(v)))

    if d_count > 0:
        d_begin = float(getattr(dense, "m_BeginTime", 0.0) or 0.0)
        d_sr = float(getattr(dense, "m_SampleRate", fps) or fps)
        d_frames = int(getattr(dense, "m_FrameCount", 0) or 0)
        d_samples = list(getattr(dense, "m_SampleArray", None) or [])
        for fi in range(d_frames):
            tt = d_begin + (fi / d_sr)
            base_off = fi * d_count
            if base_off + d_count > len(d_samples):
                break
            for ci in range(d_count):
                series.setdefault(s_count + ci, []).append((float(tt), float(d_samples[base_off + ci])))

    const_offset = s_count + d_count
    for ci, val in enumerate(c_data):
        idx = const_offset + ci
        if idx not in series:
            v = float(val)
            series[idx] = [(0.0, v), (round(duration, 4), v)]

    curves, total_seg, total_pts = [], 0, 0
    for idx in sorted(series.keys()):
        tgt = targets[idx] if idx < len(targets) else None
        if not tgt:
            continue
        target, pid = tgt
        pts = sorted(series[idx], key=lambda x: x[0])
        if not pts:
            continue
        dedup = []
        for t, v in pts:
            if dedup and abs(dedup[-1][0] - t) < 1e-5:
                dedup[-1] = (t, v)
            else:
                dedup.append((t, v))
        if len(dedup) == 1:
            v0 = dedup[0][1]
            dedup = [(0.0, v0), (round(duration, 4), v0)]
        segs = [round(dedup[0][0], 4), round(dedup[0][1], 4)]
        for t, v in dedup[1:]:
            segs.extend([0, round(t, 4), round(v, 4)])
        curves.append({"Target": target, "Id": pid, "Segments": segs})
        total_seg += len(dedup) - 1
        total_pts += len(dedup)

    if not curves:
        return None

    return {
        "Version": 3,
        "Meta": {
            "Duration": round(duration, 3),
            "Fps": fps,
            "Loop": True,
            "AreBeziersRestricted": True,
            "CurveCount": len(curves),
            "TotalSegmentCount": total_seg,
            "TotalPointCount": total_pts,
            "UserDataCount": 0,
            "TotalUserDataSize": 0,
        },
        "Curves": curves,
    }


def build_physics3(rig: dict) -> dict | None:
    subrigs = rig.get("SubRigs") or []
    if not subrigs:
        return None
    grav = rig.get("Gravity") or {"x": 0.0, "y": -1.0}
    wind = rig.get("Wind") or {"x": 0.0, "y": 0.0}
    fps = float(rig.get("Fps") or 60.0)

    settings = []
    dictionary = []
    tot_in = 0
    tot_out = 0
    tot_vtx = 0

    for idx, sr in enumerate(subrigs, start=1):
        sid = f"PhysicsSetting{idx}"
        sname = clean_en(sr.get("Name") or "") or f"Setting{idx}"
        dictionary.append({"Id": sid, "Name": sname})

        inputs = []
        for inp in sr.get("Input") or []:
            comp = PHYS_COMP.get(int(inp.get("SourceComponent", 0)), "X")
            inputs.append({
                "Source": {"Target": "Parameter", "Id": str(inp.get("SourceId") or "")},
                "Weight": float(inp.get("Weight", 0.0)),
                "Type": comp,
                "Reflect": bool(inp.get("IsInverted", 0)),
            })
        outputs = []
        for out in sr.get("Output") or []:
            comp_id = int(out.get("SourceComponent", 2))
            comp = PHYS_COMP.get(comp_id, "Angle")
            if comp_id == 2:
                scale = float(out.get("AngleScale", 1.0))
            elif comp_id == 0:
                scale = float((out.get("TranslationScale") or {}).get("x", 1.0))
            else:
                scale = float((out.get("TranslationScale") or {}).get("y", 1.0))
            outputs.append({
                "Destination": {"Target": "Parameter", "Id": str(out.get("DestinationId") or "")},
                "VertexIndex": int(out.get("ParticleIndex", 1)),
                "Scale": scale,
                "Weight": float(out.get("Weight", 100.0)),
                "Type": comp,
                "Reflect": bool(out.get("IsInverted", 0)),
            })
        verts = []
        for pt in sr.get("Particles") or []:
            ip = pt.get("InitialPosition") or {}
            verts.append({
                "Position": {"X": float(ip.get("x", 0.0)), "Y": float(ip.get("y", 0.0))},
                "Mobility": float(pt.get("Mobility", 1.0)),
                "Delay": float(pt.get("Delay", 1.0)),
                "Acceleration": float(pt.get("Acceleration", 1.0)),
                "Radius": float(pt.get("Radius", 0.0)),
            })
        norm = sr.get("Normalization") or {}
        npos = norm.get("Position") or {}
        nang = norm.get("Angle") or {}
        settings.append({
            "Id": sid,
            "Input": inputs,
            "Output": outputs,
            "Vertices": verts,
            "Normalization": {
                "Position": {
                    "Minimum": float(npos.get("Minimum", -10.0)),
                    "Default": float(npos.get("Default", 0.0)),
                    "Maximum": float(npos.get("Maximum", 10.0)),
                },
                "Angle": {
                    "Minimum": float(nang.get("Minimum", -10.0)),
                    "Default": float(nang.get("Default", 0.0)),
                    "Maximum": float(nang.get("Maximum", 10.0)),
                },
            },
        })
        tot_in += len(inputs)
        tot_out += len(outputs)
        tot_vtx += len(verts)

    return {
        "Version": 3,
        "Meta": {
            "PhysicsSettingCount": len(settings),
            "TotalInputCount": tot_in,
            "TotalOutputCount": tot_out,
            "VertexCount": tot_vtx,
            "Fps": fps,
            "EffectiveForces": {
                "Gravity": {"X": float(grav.get("x", 0.0)), "Y": float(grav.get("y", -1.0))},
                "Wind": {"X": float(wind.get("x", 0.0)), "Y": float(wind.get("y", 0.0))},
            },
            "PhysicsDictionary": dictionary,
        },
        "PhysicsSettings": settings,
    }


def extract_live2d(out_models: Path) -> tuple[list[dict], dict[str, dict]]:
    print("\n=== 1. Extracting 8 Live2D Cubism 5.0 H-Scenes ===", flush=True)
    results = []
    scene_audio: dict[str, dict] = {}

    for bprefix, scene_key, folder, disp_name, bdir in LIVE2D_SCENES:
        bp = find_bundle(f"{bdir}/{bprefix}_*.bundle")
        env = UnityPy.load(str(bp))
        objs = {o.path_id: o for o in env.objects}
        scripts = {o.path_id: o.read().m_Name for o in env.objects if o.type.name == "MonoScript"}

        go_name: dict[int, str] = {}
        tr_go: dict[int, int] = {}
        go_tr: dict[int, int] = {}
        tr_parent: dict[int, int] = {}
        tr_children: dict[int, list[int]] = defaultdict(list)
        for o in env.objects:
            if o.type.name == "GameObject":
                go_name[o.path_id] = o.read().m_Name
            elif o.type.name in ("Transform", "RectTransform"):
                d = o.read()
                gp = d.m_GameObject.path_id
                tr_go[o.path_id] = gp
                go_tr[gp] = o.path_id
                pp = d.m_Father.path_id
                tr_parent[o.path_id] = pp
                if pp:
                    tr_children[pp].append(o.path_id)

        def subtree_gos(root_gp: int) -> set[int]:
            res = set()
            rt = go_tr.get(root_gp)
            if not rt:
                return {root_gp}
            stack = [rt]
            while stack:
                t = stack.pop()
                gp = tr_go.get(t)
                if gp:
                    res.add(gp)
                stack.extend(tr_children.get(t, ()))
            return res

        def go_depth(gp: int) -> int:
            d = 0
            t = go_tr.get(gp, 0)
            while t and d < 32:
                t = tr_parent.get(t, 0)
                d += 1
            return d

        by_script: dict[str, list] = defaultdict(list)
        for o in env.objects:
            if o.type.name == "MonoBehaviour":
                try:
                    d = o.read()
                    sn = scripts.get(d.m_Script.path_id, "")
                    if sn in (
                        "CubismModel", "CubismRenderer", "CubismMoc",
                        "CubismExpressionController", "CubismPhysicsController",
                        "Live2DAudioList", "HSceneBGM",
                    ):
                        by_script[sn].append(o)
                except Exception:
                    pass

        # Collect Scene audio & BGM
        bgm_name = ""
        for o in by_script["HSceneBGM"]:
            tt = o.read_typetree()
            if tt.get("bgmName"):
                bgm_name = str(tt["bgmName"]).strip()
        pools_by_list: dict[str, list[dict]] = {}
        for o in by_script["Live2DAudioList"]:
            tt = o.read_typetree()
            nm = str(tt.get("m_Name") or "").strip()
            pools_by_list[nm] = tt.get("pools") or []
        scene_pools = pools_by_list.get(f"{scene_key}_Live2DAudioList") or []
        gen_pools = pools_by_list.get("General_Live2DAudioList") or []
        scene_keys = []
        for pl in scene_pools:
            for cl in pl.get("clips") or []:
                ak = str(cl.get("addressKey") or "").strip()
                if ak and ak not in scene_keys:
                    scene_keys.append(ak)
        gen_keys = []
        for pl in gen_pools:
            for cl in pl.get("clips") or []:
                ak = str(cl.get("addressKey") or "").strip()
                if ak and ak not in gen_keys:
                    gen_keys.append(ak)
        scene_audio[folder] = {
            "bgm": bgm_name,
            "scene_keys": scene_keys,
            "general_keys": gen_keys,
            "pools": scene_pools,
        }

        # Pick the primary nested CubismModel (prefer deepest path under HScene/Live2DRoot)
        cmodels = []
        for o in by_script["CubismModel"]:
            tt = o.read_typetree()
            gp = tt["m_GameObject"]["m_PathID"]
            cmodels.append((go_depth(gp), gp, tt))
        if not cmodels:
            raise RuntimeError(f"No CubismModel in {bp.name}")
        cmodels.sort(key=lambda x: -x[0])
        _, gpid, cm_tt = cmodels[0]
        orig_name = go_name.get(gpid, folder)

        moc_pid = cm_tt["_moc"]["m_PathID"]
        moc_obj = objs.get(moc_pid)
        if not moc_obj:
            raise RuntimeError(f"Missing CubismMoc {moc_pid} for {folder}")
        raw = moc_obj.get_raw_data()
        idx = raw.find(b"MOC3")
        if idx < 0:
            raise RuntimeError(f"No MOC3 header for {folder}")
        blen = struct.unpack_from("<i", raw, idx - 4)[0] if idx >= 4 else len(raw) - idx
        moc_bytes = raw[idx : idx + blen] if 0 < blen <= len(raw) - idx else raw[idx:]
        moc_ver = struct.unpack_from("<I", moc_bytes, 4)[0]
        if moc_ver not in (3, 4, 5):
            raise RuntimeError(f"Unexpected moc3_ver={moc_ver} for {folder}")

        sub = subtree_gos(gpid)
        rend_by_go: dict[int, list[dict]] = defaultdict(list)
        for o in by_script["CubismRenderer"]:
            tt = o.read_typetree()
            rend_by_go[tt["m_GameObject"]["m_PathID"]].append(tt)

        tex_pids = set()
        for sg in sub:
            for rt in rend_by_go.get(sg, ()):
                tpid = rt.get("_mainTexture", {}).get("m_PathID")
                if tpid:
                    tex_pids.add(tpid)
        if not tex_pids:
            raise RuntimeError(f"No textures found for {folder}")

        dest = out_models / folder
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{folder}.moc3").write_bytes(moc_bytes)

        tex_items = []
        for tpid in tex_pids:
            to = objs.get(tpid)
            if to and to.type.name == "Texture2D":
                td = to.read()
                tex_items.append((td.m_Name, td.image))
        tex_items.sort(key=lambda x: x[0])
        tex_files = []
        for tnm, timg in tex_items:
            fn = f"{sanitize_ascii(tnm)}.png"
            timg.save(dest / fn, format="PNG", compress_level=2)
            tex_files.append(fn)

        # Physics3
        has_physics = False
        for o in by_script["CubismPhysicsController"]:
            tt = o.read_typetree()
            if tt["m_GameObject"]["m_PathID"] == gpid:
                p3 = build_physics3(tt.get("_rig") or {})
                if p3:
                    (dest / f"{folder}.physics3.json").write_text(
                        json.dumps(p3, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8",
                    )
                    has_physics = True
                break

        # Parameter/Part lookup for AnimationClip -> .motion3.json
        lookup: dict[int, tuple[str, str]] = {}
        for sg in sub:
            nm = go_name.get(sg, "")
            if nm:
                lookup[_crc32("Parameters/" + nm)] = ("Parameter", nm)
                lookup[_crc32("Parts/" + nm)] = ("PartOpacity", nm)

        # Collect ALL motion AnimationClips (from AnimatorController + standalone motion* clips)
        clip_objs = []
        seen_clip_pids = set()
        for o in env.objects:
            if o.type.name == "AnimatorController":
                ac = o.read()
                if ac.m_Name == orig_name:
                    for cp in getattr(ac, "m_AnimationClips", []):
                        if cp.path_id in objs and cp.path_id not in seen_clip_pids:
                            seen_clip_pids.add(cp.path_id)
                            clip_objs.append(objs[cp.path_id])
        for o in env.objects:
            if o.type.name == "AnimationClip" and o.path_id not in seen_clip_pids:
                c = o.read()
                if (c.m_Name or "").lower().startswith("motion"):
                    seen_clip_pids.add(o.path_id)
                    clip_objs.append(o)

        motion_names = []
        used_mnames = set()
        mdir = dest / "motions"
        for co in clip_objs:
            clip = co.read()
            bindings = getattr(getattr(clip, "m_ClipBindingConstant", None), "genericBindings", None) or []
            targets = [lookup.get(b.path & 0xFFFFFFFF) for b in bindings]
            motion = build_motion(clip, targets)
            if not motion:
                continue
            base_c = sanitize_ascii(clip.m_Name or "motion")
            safe_c = base_c
            dup = 2
            while safe_c.lower() in used_mnames:
                safe_c = f"{base_c}_{dup}"
                dup += 1
            used_mnames.add(safe_c.lower())
            mdir.mkdir(parents=True, exist_ok=True)
            (mdir / f"{safe_c}.motion3.json").write_bytes(
                json.dumps(motion, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
            motion_names.append(safe_c)
        motion_names.sort()

        # Expressions
        expr_names = []
        for o in by_script["CubismExpressionController"]:
            tt = o.read_typetree()
            if tt["m_GameObject"]["m_PathID"] != gpid:
                continue
            el_pid = (tt.get("ExpressionsList") or tt.get("_expressionsList") or {}).get("m_PathID")
            el_obj = objs.get(el_pid) if el_pid else None
            if el_obj:
                el_tt = el_obj.read_typetree()
                edir = dest / "expressions"
                for eo_ref in el_tt.get("CubismExpressionObjects") or []:
                    eo = objs.get(eo_ref.get("m_PathID"))
                    if not eo:
                        continue
                    ed = eo.read_typetree()
                    params = []
                    for prm in ed.get("Parameters") or []:
                        pid_s = prm.get("Id")
                        if not pid_s or pid_s.lower().startswith("divider"):
                            continue
                        bmode = BLEND_MAP.get(int(prm.get("Blend", 1)), "Add")
                        params.append({"Id": pid_s, "Value": float(prm.get("Value", 0.0)), "Blend": bmode})
                    if not params:
                        continue
                    ename = re.sub(r"\.exp3$", "", ed.get("m_Name") or "expr", flags=re.I)
                    safe_e = sanitize_ascii(ename)
                    edir.mkdir(parents=True, exist_ok=True)
                    (edir / f"{safe_e}.exp3.json").write_text(
                        json.dumps({
                            "Type": "Live2D Expression",
                            "FadeInTime": float(ed.get("FadeInTime", 0.5)),
                            "FadeOutTime": float(ed.get("FadeOutTime", 0.5)),
                            "Parameters": params,
                        }, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    expr_names.append(safe_e)
            break

        print(
            f"  OK Live2D {folder}: moc3={len(moc_bytes):,}B (v{moc_ver}) "
            f"tex={tex_files} motions={len(motion_names)} exprs={len(expr_names)} "
            f"physics={'yes' if has_physics else 'no'} voices={len(scene_keys)} bgm={bgm_name}",
            flush=True,
        )
        results.append({
            "folder": folder,
            "name": disp_name,
            "sceneKey": scene_key,
            "moc3_ver": moc_ver,
            "textures": tex_files,
            "motions": motion_names,
            "expressions": sorted(expr_names),
            "physics": has_physics,
            "bgm": bgm_name,
        })
    return results, scene_audio


# ---------------------------------------------------------------------------
# Spine 4.3.26 extraction + atlas PMA normalization + composite skins
# ---------------------------------------------------------------------------
def normalize_atlas_pma(atlas_text: str, page_pma: dict[str, bool]) -> tuple[str, list[tuple[str, int, int]]]:
    lines = atlas_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = []
    pages = []
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip().lstrip("\ufeff").strip()
        is_page = False
        if s and ":" not in s and i + 1 < len(lines) and lines[i + 1].strip().startswith("size:"):
            is_page = True
        if is_page:
            sz = lines[i + 1].strip()[5:].strip()
            pw, ph = [int(x.strip()) for x in sz.split(",")[:2]]
            pages.append((s, pw, ph))
            out.append(s)
            i += 1
            header = []
            while i < len(lines):
                s2 = lines[i].strip()
                if s2.startswith(("size:", "format:", "filter:", "repeat:", "pma:", "scale:")):
                    if not s2.startswith("pma:"):
                        header.append(lines[i])
                    i += 1
                else:
                    break
            out.extend(header)
            is_pma = page_pma.get(s.lower(), page_pma.get(Path(s).stem.lower(), False))
            out.append(f"pma:{'true' if is_pma else 'false'}")
        else:
            out.append(line)
            i += 1
    return "\n".join(out), pages


def inject_composite_skins(skel_json: dict, skel_name: str) -> list[str]:
    presets = COMPOSITE_SKINS.get(skel_name)
    if not presets:
        return [s.get("name") for s in skel_json.get("skins", []) if isinstance(s, dict)]
    orig_skins = skel_json.get("skins", [])
    by_name = {s["name"]: s for s in orig_skins if isinstance(s, dict) and "name" in s}

    new_skins = []
    if "default" in by_name:
        new_skins.append(by_name["default"])

    for preset_name, parts in presets:
        merged_att: dict = {}
        merged_bones = []
        merged_ik = []
        merged_tr = []
        merged_path = []
        for p in parts:
            src = by_name.get(p)
            if not src:
                continue
            for slot_nm, slot_map in (src.get("attachments") or {}).items():
                dst_slot = merged_att.setdefault(slot_nm, {})
                for att_nm, att_val in slot_map.items():
                    dst_slot[att_nm] = copy.deepcopy(att_val)
            for k, arr in (("bones", merged_bones), ("ik", merged_ik), ("transform", merged_tr), ("path", merged_path)):
                for item in src.get(k) or []:
                    if item not in arr:
                        arr.append(item)
        entry = {"name": preset_name, "attachments": merged_att}
        if merged_bones:
            entry["bones"] = merged_bones
        if merged_ik:
            entry["ik"] = merged_ik
        if merged_tr:
            entry["transform"] = merged_tr
        if merged_path:
            entry["path"] = merged_path
        new_skins.append(entry)

    # Keep original non-default skins right after presets so ctScene mix & manual skin inspection still work
    for s in orig_skins:
        if isinstance(s, dict) and s.get("name") != "default":
            new_skins.append(s)

    skel_json["skins"] = new_skins
    return [s["name"] for s in new_skins]


def extract_spines(out_models: Path) -> tuple[list[dict], dict[str, dict]]:
    print("\n=== 2. Extracting 9 Spine 4.3.26 Rigs ===", flush=True)
    results = []
    spine_audio: dict[str, dict] = {}
    bundle_cache: dict[Path, tuple] = {}

    def load_bundle(bp: Path):
        if bp not in bundle_cache:
            env = UnityPy.load(str(bp))
            objs = {o.path_id: o for o in env.objects}
            scripts = {o.path_id: o.read().m_Name for o in env.objects if o.type.name == "MonoScript"}
            bundle_cache[bp] = (env, objs, scripts)
        return bundle_cache[bp]

    for bglob, skel_name, folder, disp_name, def_skin, def_anim in SPINE_TARGETS:
        bp = find_bundle(bglob)
        env, objs, scripts = load_bundle(bp)

        # Grab HScene audio list & BGM if present in bundle
        if folder in ("GameCG09_HotSpring", "GameCG10_Beach"):
            bgm_name = ""
            pools = []
            keys = []
            for o in env.objects:
                if o.type.name == "MonoBehaviour":
                    d = o.read()
                    sn = scripts.get(d.m_Script.path_id, "")
                    if sn == "HSceneBGM":
                        bgm_name = str(o.read_typetree().get("bgmName") or "").strip()
                    elif sn == "SpineAudioList":
                        tt = o.read_typetree()
                        pools = tt.get("pools") or []
                        for pl in pools:
                            for cl in pl.get("clips") or []:
                                ak = str(cl.get("addressKey") or "").strip()
                                if ak and ak not in keys:
                                    keys.append(ak)
            spine_audio[folder] = {"bgm": bgm_name, "keys": keys, "pools": pools}

        # Find matching SkeletonDataAsset
        found_sda = None
        for o in env.objects:
            if o.type.name == "MonoBehaviour":
                d = o.read()
                if scripts.get(d.m_Script.path_id, "") == "SkeletonDataAsset":
                    tt = o.read_typetree()
                    sk_obj = objs.get((tt.get("skeletonJSON") or {}).get("m_PathID"))
                    if sk_obj and sk_obj.read().m_Name == skel_name:
                        found_sda = tt
                        break
        if not found_sda:
            raise RuntimeError(f"SkeletonDataAsset for {skel_name} not found in {bp.name}")

        sk_obj = objs[found_sda["skeletonJSON"]["m_PathID"]]
        sk_raw = sk_obj.read().m_Script
        sk_text = sk_raw if isinstance(sk_raw, str) else bytes(sk_raw).decode("utf-8", "replace")
        sk_json = json.loads(sk_text)
        sp_ver = str((sk_json.get("skeleton") or {}).get("spine") or "?")

        # Inject clean composite skins for multi-layer rigs
        skins = inject_composite_skins(sk_json, skel_name)
        anims = list((sk_json.get("animations") or {}).keys())

        # Resolve atlas & textures strictly by path_id
        atl_obj = objs[found_sda["atlasAssets"][0]["m_PathID"]]
        atl_tt = atl_obj.read_typetree()
        af_obj = objs[atl_tt["atlasFile"]["m_PathID"]]
        af_raw = af_obj.read().m_Script
        af_text = af_raw if isinstance(af_raw, str) else bytes(af_raw).decode("utf-8", "replace")

        tex_by_stem: dict[str, tuple[Image.Image, bool]] = {}
        page_pma: dict[str, bool] = {}
        for mref in atl_tt.get("materials") or []:
            mo = objs.get(mref.get("m_PathID"))
            if not mo:
                continue
            mtt = mo.read_typetree()
            floats = dict((mtt.get("m_SavedProperties") or {}).get("m_Floats") or [])
            straight = float(floats.get("_StraightAlphaInput", 1.0)) >= 0.5
            is_pma = not straight
            for k, v in (mtt.get("m_SavedProperties") or {}).get("m_TexEnvs") or []:
                if k != "_MainTex":
                    continue
                to = objs.get((v.get("m_Texture") or {}).get("m_PathID"))
                if to and to.type.name == "Texture2D":
                    td = to.read()
                    tex_by_stem[td.m_Name.lower()] = (td.image, is_pma)
                    page_pma[td.m_Name.lower()] = is_pma

        norm_atlas, pages = normalize_atlas_pma(af_text, page_pma)
        if not pages:
            raise RuntimeError(f"No atlas pages parsed for {skel_name}")

        dest = out_models / folder
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{folder}.json").write_text(
            json.dumps(sk_json, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        (dest / f"{folder}.atlas").write_text(norm_atlas, encoding="utf-8")

        pma_flags = []
        for pg_name, dw, dh in pages:
            stem = Path(pg_name).stem.lower()
            hit = tex_by_stem.get(stem)
            if not hit:
                raise RuntimeError(f"Missing texture {pg_name} for {skel_name} (have {list(tex_by_stem.keys())})")
            img, is_pma = hit
            if img.size != (dw, dh):
                print(f"    WARN {skel_name}/{pg_name}: PNG {img.size} != atlas {(dw, dh)}", flush=True)
            img.save(dest / pg_name, format="PNG", compress_level=2)
            pma_flags.append(is_pma)

        print(
            f"  OK Spine {folder}: ver={sp_ver} pages={len(pages)} pma={pma_flags} "
            f"skins={len(skins)} anims={len(anims)} defSkin={def_skin}",
            flush=True,
        )
        results.append({
            "folder": folder,
            "skel_name": skel_name,
            "name": disp_name,
            "version": sp_ver,
            "pages": len(pages),
            "pma": any(pma_flags),
            "skins": skins,
            "anims": anims,
            "defaultSkin": def_skin,
            "defaultAnim": def_anim,
        })
    return results, spine_audio


# ---------------------------------------------------------------------------
# CG Gallery (~263 WebP q=90, EN-only, 0 CJK)
# ---------------------------------------------------------------------------
def extract_cgs(out_cg: Path, loc: dict, cg_rev: list[dict], qcg_rev: list[dict]) -> dict[str, dict]:
    print("\n=== 3. Extracting CG Gallery (Events, Date, Dynamic, Q-CG & Backgrounds) ===", flush=True)
    if out_cg.exists():
        shutil.rmtree(out_cg)
    out_cg.mkdir(parents=True, exist_ok=True)

    # Map Events/Dynamic image names to official EN chapter titles from CGReviewData
    img_chapter: dict[str, str] = {}
    for row in cg_rev:
        en_ch = clean_en(loc.get(row.get("NameLocalizeId", ""), {}).get("en") or row.get("ID", ""))
        for img_nm in (row.get("Images") or "").split(";"):
            img_nm = img_nm.strip()
            if img_nm and img_nm not in img_chapter:
                img_chapter[img_nm] = en_ch

    # Map QCG main_1..20 -> EN title
    qcg_titles: dict[int, str] = {}
    for row in qcg_rev:
        ik = str(row.get("ImageKey") or "")
        m = re.match(r"main_(\d+)$", ik)
        if m:
            num = int(m.group(1))
            qcg_titles[num] = clean_en(loc.get(row.get("NameLocalizeId", ""), {}).get("en") or row.get("ID", ""))

    # Deduplicate across cg_assets_all and cg_fullonly_assets_all by highest pixel area
    best: dict[str, tuple[int, Image.Image]] = {}
    for pat in ("cg_assets_all_*.bundle", "cg_fullonly_assets_all_*.bundle"):
        bp = find_bundle(pat)
        env = UnityPy.load(str(bp))
        for o in env.objects:
            if o.type.name == "Texture2D":
                d = o.read()
                nm = (d.m_Name or "").strip()
                if not nm or TUT_RE.match(nm) or nm.startswith("Game_CG"):
                    continue
                area = d.m_Width * d.m_Height
                if nm not in best or area > best[nm][0]:
                    best[nm] = (area, d.image)

    jobs = []
    cgs_meta: dict[str, dict] = {}
    for nm in sorted(best.keys()):
        _, img = best[nm]
        if nm.startswith("Events_"):
            group = "events"
            stem = sanitize_ascii(nm)
            ch = img_chapter.get(nm) or img_chapter.get(nm.replace("-", "_"))
            pretty = nm.replace("_", " ")
            title = f"{ch} — {pretty}" if ch else f"Event — {pretty}"
        elif nm.startswith("Dynamic_"):
            group = "dynamic"
            stem = sanitize_ascii(nm)
            ch = img_chapter.get(nm)
            pretty = nm.replace("_", " ")
            title = f"{ch} — {pretty}" if ch else f"Dynamic — {pretty}"
        elif nm.startswith("Date_"):
            group = "date"
            stem = sanitize_ascii(nm)
            pretty = nm.replace("Date_CG", "Date CG").replace("_", " ")
            title = f"Date — {pretty}"
        elif nm.startswith("main_"):
            group = "qcg"
            m = re.match(r"main_(\d+)$", nm)
            num = int(m.group(1)) if m else 0
            stem = f"QCG_{num:02d}_Chibi"
            qtitle = qcg_titles.get(num) or f"Chibi {num:02d}"
            title = f"Chibi Q-CG {num:02d} — {qtitle}"
        elif nm.startswith("3-tail_"):
            group = "qcg"
            m = re.match(r"3-tail_\d+_(\d+)$", nm)
            num = int(m.group(1)) if m else 0
            stem = f"QCG_{num:02d}_ThreeTail"
            qtitle = qcg_titles.get(num) or f"Chibi {num:02d}"
            title = f"Chibi Q-CG {num:02d} (3-Tail) — {qtitle}"
        elif nm in BG_MAP:
            group = "bg"
            stem, title = BG_MAP[nm]
        else:
            group = "bg"
            stem = sanitize_ascii(nm)
            title = f"Background — {clean_en(nm) or stem}"

        dst = out_cg / group / f"{stem}.webp"
        jobs.append((img, dst))
        cgs_meta[f"sugarmommyfox-cg/{group}/{stem}"] = {
            "name": title,
            "group": group,
        }

    def save_webp(img: Image.Image, dst: Path) -> int:
        dst.parent.mkdir(parents=True, exist_ok=True)
        out_img = img.convert("RGB") if img.mode == "RGBA" and img.getextrema()[3][0] == 255 else img
        out_img.save(dst, format="WEBP", quality=90, method=4)
        return dst.stat().st_size

    tot = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(save_webp, im, d) for im, d in jobs]
        for f in as_completed(futs):
            tot += f.result()

    by_grp = Counter(v["group"] for v in cgs_meta.values())
    print(f"  OK {len(cgs_meta)} CGs ({tot / 1048576:.1f} MB) -> {dict(by_grp)}", flush=True)
    return cgs_meta


# ---------------------------------------------------------------------------
# Videos (6 WebMs: 5 EN Prequel Comics + Ending Theme)
# ---------------------------------------------------------------------------
def stream_external_resource(env, vc_tt: dict, dst: Path) -> int:
    ext = vc_tt.get("m_ExternalResources") or {}
    src = os.path.basename(ext.get("m_Source") or "")
    off = int(ext.get("m_Offset") or 0)
    sz = int(ext.get("m_Size") or 0)
    if sz <= 0:
        raise RuntimeError(f"Empty m_ExternalResources for {dst.name}")
    for fobj in env.files.values():
        if hasattr(fobj, "files"):
            for iname, inner in fobj.files.items():
                if iname == src or src.endswith(iname):
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    inner.Position = off
                    remaining = sz
                    chunk = 8 * 1024 * 1024
                    with dst.open("wb") as out_f:
                        while remaining > 0:
                            buf = inner.read(min(chunk, remaining))
                            if not buf:
                                break
                            out_f.write(buf)
                            remaining -= len(buf)
                    if remaining != 0:
                        raise RuntimeError(f"Short read for {dst.name}: {remaining} bytes left")
                    return sz
    raise FileNotFoundError(f"External resource {src!r} not found for {dst.name}")


def ffprobe_check(path: Path) -> str:
    pr = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration,size:stream=codec_name,width,height", "-of", "json", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
    )
    if pr.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {pr.stderr.decode('utf-8', 'ignore')[:200]}")
    pj = json.loads(pr.stdout.decode("utf-8", "replace"))
    streams = pj.get("streams") or []
    fmt = pj.get("format") or {}
    v0 = next((s for s in streams if s.get("width")), streams[0] if streams else {})
    return f"{v0.get('codec_name')} {v0.get('width')}x{v0.get('height')} dur={float(fmt.get('duration') or 0):.1f}s"


def extract_videos(out_vid: Path) -> dict[str, dict]:
    print("\n=== 4. Extracting 6 Videos (5 EN Prequel Comics + Ending Theme) ===", flush=True)
    if out_vid.exists():
        shutil.rmtree(out_vid)
    out_vid.mkdir(parents=True, exist_ok=True)

    vid_meta: dict[str, dict] = {}
    for pat in ("video_assets_all_*.bundle", "video_fullonly_assets_all_*.bundle"):
        bp = find_bundle(pat)
        env = UnityPy.load(str(bp))
        for o in env.objects:
            if o.type.name == "VideoClip":
                tt = o.read_typetree()
                nm = str(tt.get("m_Name") or "").strip()
                if nm not in VIDEO_TITLES:
                    continue
                sub = "ending" if nm == "1110_youko" else "comic"
                stem = sanitize_ascii(nm)
                dst = out_vid / sub / f"{stem}.webm"
                sz = stream_external_resource(env, tt, dst)
                probe = ffprobe_check(dst)
                print(f"  OK {sub}/{dst.name} ({sz / 1048576:.1f} MB) | {probe}", flush=True)
                vid_meta[f"sugarmommyfox-video/{sub}/{stem}"] = {
                    "name": VIDEO_TITLES[nm],
                    "bytes": sz,
                }
    if len(vid_meta) != len(VIDEO_TITLES):
        raise RuntimeError(f"Expected {len(VIDEO_TITLES)} videos, got {len(vid_meta)}")
    return vid_meta


# ---------------------------------------------------------------------------
# Audio (referenced JP voices + HScene/Title voices + BGMs + H-SFX -> .opus)
# ---------------------------------------------------------------------------
def encode_opus(wav_bytes: bytes, dst: Path, bitrate: str) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", bitrate, "-f", "ogg", str(dst)],
        input=wav_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if p.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg failed for {dst.name}: {p.stderr.decode('utf-8', 'ignore')[:200]}")
    return dst.stat().st_size


def extract_audio(out_aud: Path, needed_voices: set[str]) -> dict[str, dict[str, float]]:
    print("\n=== 5. Extracting & Encoding Referenced Voices, BGMs & H-SFX -> .opus ===", flush=True)
    if out_aud.exists():
        shutil.rmtree(out_aud)
    out_aud.mkdir(parents=True, exist_ok=True)

    durations: dict[str, dict[str, float]] = {"voice": {}, "bgm": {}, "sfx": {}}
    jobs = []
    seen = set()

    def want_voice(nm: str) -> bool:
        return (
            nm in needed_voices
            or nm.startswith(("Title", "Dirtytalk", "Voice", "HScene", "LickDick", "SuckDick"))
        )

    def want_sfx(nm: str) -> bool:
        return nm.startswith(("SFX_HScene", "SFX_fuck", "FuckSound", "SFX_insert", "Insert", "Creampie")) or nm in (
            "PullOut", "Cumoutside", "Slap", "LickDick", "SuckDick",
        )

    bundles = [
        ("voice", find_bundle("voice_assets_all_*.bundle"), "64k", want_voice),
        ("voice", find_bundle("voice_fullonly_assets_all_*.bundle"), "64k", want_voice),
        ("bgm", find_bundle("managerprefab_assets_all_*.bundle"), "96k", lambda n: n.startswith("BGM")),
        ("sfx", find_bundle("sfx_assets_all_*.bundle"), "64k", want_sfx),
    ]
    for bucket, bp, br, pred in bundles:
        env = UnityPy.load(str(bp))
        for o in env.objects:
            if o.type.name == "AudioClip":
                d = o.read()
                nm = (d.m_Name or "").strip()
                if not nm or not pred(nm) or (bucket, nm) in seen:
                    continue
                seen.add((bucket, nm))
                samp = d.samples
                if not samp:
                    continue
                wav_b = next(iter(samp.values()))
                dur = round(float(getattr(d, "m_Length", 0.0) or 0.0), 2)
                safe_nm = sanitize_ascii(nm)
                durations[bucket][nm] = dur
                jobs.append((bucket, nm, wav_b, out_aud / bucket / f"{safe_nm}.opus", br))

    print(
        f"  Encoding {len(jobs)} clips (voice={len(durations['voice'])}, "
        f"bgm={len(durations['bgm'])}, sfx={len(durations['sfx'])})...",
        flush=True,
    )
    tot = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(encode_opus, wb, dst, br) for _, _, wb, dst, br in jobs]
        for fut in as_completed(futs):
            tot += fut.result()
    print(f"  OK encoded {len(jobs)} clips ({tot / 1048576:.1f} MB total)", flush=True)
    return durations


# ---------------------------------------------------------------------------
# StaticData + Steam 4424120 Game Icons
# ---------------------------------------------------------------------------
def load_static_data() -> tuple[dict, list, list, dict]:
    renv = UnityPy.load(str(DATA_ROOT / "resources.assets"))
    ta = {}
    for o in renv.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            if d.m_Name in ("LocalizeData", "CGReviewData", "QCGReviewData", "CharacterDialogData"):
                ta[d.m_Name] = d.m_Script if isinstance(d.m_Script, str) else bytes(d.m_Script).decode("utf-8", "replace")
    loc = {r["ID"]: r for r in json.loads(ta["LocalizeData"])}
    cg_rev = json.loads(ta["CGReviewData"])
    qcg_rev = json.loads(ta["QCGReviewData"])
    char_dlg = {r["ID"]: clean_en(r.get("Content_en") or "") for r in json.loads(ta["CharacterDialogData"])}
    return loc, cg_rev, qcg_rev, char_dlg


def fetch_steam_icons(thumbs_dir: Path):
    print("\n=== 6. Fetching Official Steam 4424120 Game Icons ===", flush=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    raw = None
    for url in (STEAM_HEADER, STEAM_HEADER_FALLBACK):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=20).read()
            break
        except Exception as e:
            print(f"  WARN icon fetch {url}: {e}", flush=True)
    if not raw:
        raise RuntimeError("Could not download Steam 4424120 header icon")
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    for fn in ("sugarmommyfox.png", "sugarmommyfox-cg.png", "sugarmommyfox-video.png"):
        dst = thumbs_dir / fn
        img.save(dst, format="PNG")
        print(f"  Saved {dst} ({dst.stat().st_size:,}B)", flush=True)


# ---------------------------------------------------------------------------
# Metadata JSON builder
# ---------------------------------------------------------------------------
def build_meta(
    out_meta: Path,
    l2ds: list[dict],
    l2d_audio: dict[str, dict],
    spines: list[dict],
    spine_audio: dict[str, dict],
    cgs_meta: dict[str, dict],
    vid_meta: dict[str, dict],
    durations: dict[str, dict[str, float]],
    char_dlg: dict[str, str],
):
    AUDIO_BASE = "/sugarmommyfox-audio"

    def vurl(nm: str) -> str:
        return f"{AUDIO_BASE}/voice/{sanitize_ascii(nm)}.opus" if nm in durations["voice"] else ""

    def surl(nm: str) -> str:
        return f"{AUDIO_BASE}/sfx/{sanitize_ascii(nm)}.opus" if nm in durations["sfx"] else ""

    def burl(nm: str) -> str:
        for cand in (f"{nm}_B", f"{nm}_A", nm):
            if cand in durations["bgm"]:
                return f"{AUDIO_BASE}/bgm/{sanitize_ascii(cand)}.opus"
        return ""

    def pool_lines(pools: list[dict], pool_id: str, limit: int = 3) -> list[dict]:
        for pl in pools:
            if pl.get("id") == pool_id:
                out = []
                for cl in (pl.get("clips") or [])[:limit]:
                    ak = str(cl.get("addressKey") or "").strip()
                    u = vurl(ak)
                    if not u:
                        continue
                    out.append({
                        "speaker": "Himari",
                        "text": char_dlg.get(ak, ""),
                        "voice": u,
                        "seconds": max(2.5, durations["voice"].get(ak, 3.5)),
                        "sfx": [],
                    })
                return out
        return []

    models_meta: dict[str, dict] = {}

    # 1. Live2D H-Scenes
    for ld in l2ds:
        folder = ld["folder"]
        mid = f"sugarmommyfox/{folder}"
        ainfo = l2d_audio.get(folder) or {}
        tracks = [vurl(k) for k in ainfo.get("scene_keys", []) if vurl(k)]
        models_meta[mid] = {
            "name": ld["name"],
            "rig": "live2d",
            "audio": {"lang": "JP", "tracks": tracks},
        }

    # 2. Spine 4.3.26 Rigs
    title_voices = sorted([k for k in durations["voice"] if k.startswith("Title")])
    for sp in spines:
        folder = sp["folder"]
        mid = f"sugarmommyfox/{folder}"
        rec: dict = {
            "name": sp["name"],
            "rig": "spine",
        }
        if sp.get("defaultSkin"):
            rec["defaultSkin"] = sp["defaultSkin"]
        if sp.get("defaultAnim"):
            rec["defaultAnim"] = sp["defaultAnim"]

        if folder == "CG00_Title":
            tracks = [vurl(k) for k in title_voices if vurl(k)]
            if tracks:
                rec["audio"] = {"lang": "JP", "tracks": tracks}
                rec["ctScene"] = {
                    "bgm": burl("BGM01"),
                    "phases": [
                        {
                            "label": "Title Idle",
                            "anim": "CG00/idle",
                            "speed": 1.0,
                            "seconds": 5.0,
                            "skins": ["mouth1"],
                            "mix": [],
                            "sfx": [],
                            "lines": [
                                {"speaker": "Himari", "text": "", "voice": vurl(title_voices[0]), "seconds": max(2.5, durations["voice"].get(title_voices[0], 3.0)), "sfx": []}
                            ],
                        },
                        {
                            "label": "Title Smile",
                            "anim": "CG00/idle2",
                            "speed": 1.0,
                            "seconds": 5.0,
                            "skins": ["mouth2"],
                            "mix": [],
                            "sfx": [],
                            "lines": [
                                {"speaker": "Himari", "text": "", "voice": vurl(title_voices[min(1, len(title_voices) - 1)]), "seconds": 3.0, "sfx": []}
                            ],
                        },
                    ],
                }
        elif folder == "GameCG09_HotSpring":
            ainfo = spine_audio.get(folder) or {}
            pools = ainfo.get("pools") or []
            tracks = [vurl(k) for k in ainfo.get("keys", []) if vurl(k)]
            rec["audio"] = {"lang": "JP", "tracks": tracks}
            # Build voiced timeline with real HScene09AudioList lines & EN subtitles
            p_map = {pl.get("id"): pl for pl in pools}
            def first_pool(*names):
                for n in names:
                    if n in p_map:
                        ls = pool_lines(pools, n, 2)
                        if ls:
                            return ls
                return []

            rec["ctScene"] = {
                "bgm": burl(ainfo.get("bgm") or "BGM03"),
                "phases": [
                    {
                        "label": "Idle (Hot Spring)",
                        "anim": "GAME_CG09/GAME_CG09_1_idle & after idle",
                        "speed": 1.0,
                        "seconds": 5.0,
                        "skins": ["Normal (Pool)"],
                        "mix": ["GAME_CG09/GAME_CG09_10_fog"],
                        "sfx": [],
                        "lines": first_pool("BreastMoan", "Breath"),
                    },
                    {
                        "label": "Breast Play",
                        "anim": "GAME_CG09/GAME_CG09_1_idle & after idle",
                        "speed": 1.0,
                        "seconds": 5.0,
                        "skins": ["Breast Play"],
                        "mix": ["GAME_CG09/GAME_CG09_10_fog"],
                        "sfx": [u for u in [surl("SFX_HScene_Water")] if u],
                        "lines": first_pool("BreastMoan"),
                    },
                    {
                        "label": "Butt Play",
                        "anim": "GAME_CG09/GAME_CG09_9_0_butt turn red",
                        "speed": 1.0,
                        "seconds": 4.5,
                        "skins": ["Back & Butt Play"],
                        "mix": ["GAME_CG09/GAME_CG09_10_fog"],
                        "sfx": [u for u in [surl("SFX_HScene_BathBody1")] if u],
                        "lines": first_pool("SlapButtMoan", "ButtMoan", "BackMoan"),
                    },
                    {
                        "label": "Insert",
                        "anim": "GAME_CG09/GAME_CG09_2_insert",
                        "speed": 1.0,
                        "seconds": 4.5,
                        "skins": ["Fuck Play"],
                        "mix": ["GAME_CG09/GAME_CG09_10_fog"],
                        "sfx": [u for u in [surl("InsertVagina") or surl("SFX_insert1")] if u],
                        "lines": first_pool("InsideDickMoan", "BackMoan"),
                    },
                    {
                        "label": "Sex (Hot Spring)",
                        "anim": "GAME_CG09/GAME_CG09_3_fucking",
                        "speed": 1.0,
                        "seconds": 6.0,
                        "skins": ["Fuck Play"],
                        "mix": ["GAME_CG09/GAME_CG09_10_fog"],
                        "sfx": [u for u in [surl("SFX_fuckCollide3")] if u],
                        "lines": first_pool("FuckMoan"),
                    },
                    {
                        "label": "Climax",
                        "anim": "GAME_CG09/GAME_CG09_4_finished",
                        "speed": 1.0,
                        "seconds": 5.5,
                        "skins": ["Fuck Play (Climax)"],
                        "mix": ["GAME_CG09/GAME_CG09_10_fog"],
                        "sfx": [u for u in [surl("Creampie1") or surl("SFX_fuckCollide1")] if u],
                        "lines": first_pool("CumInsideMoan"),
                    },
                ],
            }
        elif folder == "GameCG10_Beach":
            ainfo = spine_audio.get(folder) or {}
            pools = ainfo.get("pools") or []
            tracks = [vurl(k) for k in ainfo.get("keys", []) if vurl(k)]
            rec["audio"] = {"lang": "JP", "tracks": tracks}
            p_map = {pl.get("id"): pl for pl in pools}
            def first_pool10(*names):
                for n in names:
                    if n in p_map:
                        ls = pool_lines(pools, n, 2)
                        if ls:
                            return ls
                return []

            rec["ctScene"] = {
                "bgm": burl(ainfo.get("bgm") or "BGM17"),
                "phases": [
                    {
                        "label": "Idle (Beach)",
                        "anim": "Game_CG10/1_Idle",
                        "speed": 1.0,
                        "seconds": 5.0,
                        "skins": ["Normal Eyes"],
                        "mix": [],
                        "sfx": [],
                        "lines": first_pool10("InsideDickMoan", "Breath"),
                    },
                    {
                        "label": "Sex (Heart Eyes)",
                        "anim": "Game_CG10/2_fucking",
                        "speed": 1.0,
                        "seconds": 6.0,
                        "skins": ["Heart Eyes"],
                        "mix": [],
                        "sfx": [u for u in [surl("SFX_fuckWater2")] if u],
                        "lines": first_pool10("FuckMoan", "FuckFastMoan", "HighMoan"),
                    },
                    {
                        "label": "Sex (Tongue Out)",
                        "anim": "Game_CG10/2_fucking",
                        "speed": 1.25,
                        "seconds": 5.5,
                        "skins": ["Heart Eyes (Tongue)"],
                        "mix": [],
                        "sfx": [u for u in [surl("SFX_fuckCollide4")] if u],
                        "lines": pool_lines(pools, "FuckMoan", 4)[2:] or first_pool10("FuckMoan"),
                    },
                    {
                        "label": "Climax",
                        "anim": "Game_CG10/3_finished",
                        "speed": 1.0,
                        "seconds": 5.5,
                        "skins": ["Eyes Closed (Tongue)"],
                        "mix": [],
                        "sfx": [u for u in [surl("Creampie1") or surl("SFX_fuckCollide8")] if u],
                        "lines": first_pool10("CumInsideMoan"),
                    },
                ],
            }

        models_meta[mid] = rec

    out_meta.parent.mkdir(parents=True, exist_ok=True)
    out_meta.write_text(
        json.dumps({"models": models_meta, "cgs": cgs_meta, "videos": vid_meta}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    (ANALYSIS_DIR / "summary.json").write_text(
        json.dumps({
            "live2d": l2ds,
            "spines": spines,
            "cg_count": len(cgs_meta),
            "video_count": len(vid_meta),
            "audio_counts": {k: len(v) for k, v in durations.items()},
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\nSAVED {out_meta}: {len(models_meta)} models, {len(cgs_meta)} CGs, {len(vid_meta)} videos", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--assets", type=Path, default=Path("/root/spine-viewer/assets"))
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    args = ap.parse_args()

    out_models = args.assets / "sugarmommyfox"
    out_cg = args.assets / "sugarmommyfox-cg"
    out_vid = args.assets / "sugarmommyfox-video"
    out_aud = args.assets / "sugarmommyfox-audio"
    out_meta = args.repo / "data" / "sugarmommyfox-meta.json"
    thumbs_dir = args.repo / "public" / "thumbs" / "_game"

    loc, cg_rev, qcg_rev, char_dlg = load_static_data()
    l2ds, l2d_audio = extract_live2d(out_models)
    spines, spine_audio = extract_spines(out_models)
    cgs_meta = extract_cgs(out_cg, loc, cg_rev, qcg_rev)
    vid_meta = extract_videos(out_vid)

    needed_voices: set[str] = set()
    for info in l2d_audio.values():
        needed_voices.update(info.get("scene_keys", []))
        needed_voices.update(info.get("general_keys", []))
    for info in spine_audio.values():
        needed_voices.update(info.get("keys", []))

    durations = extract_audio(out_aud, needed_voices)
    fetch_steam_icons(thumbs_dir)
    build_meta(out_meta, l2ds, l2d_audio, spines, spine_audio, cgs_meta, vid_meta, durations, char_dlg)
    print("\nALL SUGAR-MOMMIED BY A FOX BABE EXTRACTION COMPLETE!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
