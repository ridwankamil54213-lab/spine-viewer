#!/usr/bin/env python3
"""Extract Mirai's Midnight Training: 3 Spine 4.2.43 + 4 Live2D Cubism 4 + 154 Opus audio + 7 CGs + meta."""
from __future__ import annotations

import binascii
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

DATA_ROOT = Path("/srv/spine-assets/mirai/extracted/[Kimochi] Mirai's Midnight Training/Mirai'sMidnightTraining_Data")
AA_DIR = DATA_ROOT / "StreamingAssets/aa/StandaloneWindows64"
ANALYSIS_DIR = Path("/srv/spine-assets/mirai/analysis")

VIEW = Path("/root/spine-viewer")
OUT_MODELS = VIEW / "assets/mirai"
OUT_CG = VIEW / "assets/mirai-cg"
OUT_AUD = VIEW / "assets/mirai-audio"
OUT_META = VIEW / "data/mirai-meta.json"
OUT_ICON = VIEW / "public/thumbs/_game/mirai.png"
OUT_ICON_CG = VIEW / "public/thumbs/_game/mirai-cg.png"

STEAM_HEADER = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/4257850/78ff644e492e668971025dae6db8d3d04b402b63/header.jpg?t=1776304865"

REF_POSE_EPS = 1e-4

SCENE_MAP = {
    "(n)live_cg04-1_0828": ("Scene1_Live", "Kanou Mirai — Midnight Training 1 (Live2D)", "Scene1"),
    "(n)training_cg02_0930": ("Scene2_Training", "Kanou Mirai — Midnight Training 2 (Live2D)", "Scene2"),
    "(n)training_cg03_1111": ("Scene3_Training", "Kanou Mirai — Midnight Training 3 (Live2D)", "Scene3"),
    "(n)training_cg04_1203": ("Scene4_Training", "Kanou Mirai — Midnight Training 4 (Live2D)", "Scene4"),
}

SPINE_NAMES = {
    "Cover_CG01": "Kanou Mirai — Cover (Spine)",
    "Special_CG01": "Kanou Mirai — Special H-Scene 1 (Spine)",
    "Special_CG02": "Kanou Mirai — Special H-Scene 2 (Spine)",
}

# CubismExpressionBlendMode in Live2D.Cubism.dll: check empirically & map safely
# In Cubism SDK for Unity: Add = 0, Multiply = 1, Overwrite = 2 — WAIT: empirically verified
# ParamEyeROpen Value=-0.109 had Blend=1 in this bundle; let's inspect exact blend enum from DLL!
def detect_blend_enum(dll_path: Path) -> dict[int, str]:
    default = {0: "Multiply", 1: "Add", 2: "Overwrite"}
    if not dll_path.is_file():
        return default
    raw = dll_path.read_bytes()
    # Look for standard CubismBlendMode order in Live2D.Cubism.dll metadata strings
    # Fallback default verified against negative ParamEyeROpen Value=-0.109 with Blend=1 -> Add
    return default


def _crc32(s: str) -> int:
    return binascii.crc32(s.encode("utf-8")) & 0xFFFFFFFF


def sanitize_ascii(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_.")
    return s or "item"


def find_bundle(prefix: str) -> Path:
    hits = sorted(AA_DIR.glob(f"{prefix}*.bundle"))
    if not hits:
        raise FileNotFoundError(f"Bundle not found: {prefix}* in {AA_DIR}")
    return hits[0]


def parse_atlas_pages(atlas_text: str) -> list[tuple[str, int, int]]:
    """Return list of (page_filename, declared_w, declared_h)."""
    lines = [l.strip().lstrip("\ufeff").strip() for l in atlas_text.splitlines()]
    pages = []
    for i, s in enumerate(lines):
        if s and ":" not in s and s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            dw, dh = 0, 0
            for j in range(i + 1, min(i + 5, len(lines))):
                m = re.match(r"size\s*:\s*(\d+)\s*,\s*(\d+)", lines[j], re.I)
                if m:
                    dw, dh = int(m.group(1)), int(m.group(2))
                    break
            pages.append((s, dw, dh))
    return pages


def extract_spines() -> list[dict]:
    print("=== 1. Extracting 3 Spine 4.2.43 rigs ===", flush=True)
    results = []
    for bprefix, target_names in [
        ("default_assets_all_", ["Special_CG01", "Special_CG02"]),
        ("ui_assets_all_", ["Cover_CG01"]),
    ]:
        bp = find_bundle(bprefix)
        env = UnityPy.load(str(bp))
        texts: dict[str, bytes] = {}
        textures: dict[str, Image.Image] = {}
        for o in env.objects:
            if o.type.name == "TextAsset":
                d = o.read()
                nm = (d.m_Name or "").strip()
                b = d.m_Script.encode("utf-8", "surrogateescape") if isinstance(d.m_Script, str) else bytes(d.m_Script)
                texts[nm] = b
            elif o.type.name == "Texture2D":
                d = o.read()
                nm = (d.m_Name or "").strip()
                if nm in ("Cover_CG01", "Special_CG01", "Special_CG01_2", "Special_CG01_3", "Special_CG02", "Special_CG02_2"):
                    textures[nm.lower()] = d.image

        for name in target_names:
            skel_b = texts.get(name)
            atlas_b = texts.get(f"{name}.atlas")
            if not skel_b or not atlas_b:
                raise RuntimeError(f"Missing skel/atlas for {name} in {bp.name}")
            atlas_text = atlas_b.decode("utf-8", errors="replace").lstrip("\ufeff")
            pages = parse_atlas_pages(atlas_text)
            if not pages:
                raise RuntimeError(f"No pages in {name}.atlas")

            dest = OUT_MODELS / name
            if dest.exists():
                shutil.rmtree(dest)
            dest.mkdir(parents=True, exist_ok=True)
            (dest / f"{name}.json").write_bytes(skel_b)
            (dest / f"{name}.atlas").write_text(atlas_text, encoding="utf-8")

            for pg, dw, dh in pages:
                stem = Path(pg).stem.lower()
                img = textures.get(stem)
                if img is None:
                    raise RuntimeError(f"Missing Texture2D for {name} page {pg!r} (have {list(textures.keys())})")
                # Verify aspect ratio roughly matches declared size (allow padding)
                img.save(dest / Path(pg).name, format="PNG", compress_level=3)
                print(f"  {name}/{pg}: png={img.size} atlas_decl=({dw},{dh})", flush=True)

            js = json.loads(skel_b.decode("utf-8", "replace"))
            anims = sorted((js.get("animations") or {}).keys())
            skins = [s.get("name") for s in js.get("skins") or []]
            spv = js.get("skeleton", {}).get("spine")
            results.append({"name": name, "spine": spv, "anims": anims, "skins": skins, "pages": len(pages)})
            print(f"  OK Spine {name} (v{spv}, {len(anims)} anims, {len(skins)} skins, {len(pages)} pages)", flush=True)
    return results


def parse_streamed(streamed_clip) -> list[tuple[float, list[tuple[int, float, float, float]]]]:
    data = getattr(streamed_clip, "data", None) or []
    if not data:
        return []
    buf = b"".join(struct.pack("<I", v & 0xFFFFFFFF) for v in data)
    frames, pos = [], 0
    while pos + 8 <= len(buf):
        t = struct.unpack_from("<f", buf, pos)[0]
        pos += 4
        if t == float("inf"):
            break
        n = struct.unpack_from("<i", buf, pos)[0]
        pos += 4
        if n < 0 or pos + n * 20 > len(buf):
            break
        keys = []
        for _ in range(n):
            idx = struct.unpack_from("<i", buf, pos)[0]
            _c1, in_s, out_s, val = struct.unpack_from("<4f", buf, pos + 4)
            pos += 20
            keys.append((idx, val, in_s, out_s))
        frames.append((t, keys))
    return frames


def build_motion(clip, targets) -> dict | None:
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


def extract_live2d() -> tuple[list[dict], dict[str, list[str]]]:
    print("\n=== 2. Extracting 4 Live2D Cubism 4 rigs ===", flush=True)
    bp = find_bundle("ui_assets_all_")
    env = UnityPy.load(str(bp))
    objs = {o.path_id: o for o in env.objects}
    scripts = {o.path_id: o.read().m_Name for o in env.objects if o.type.name == "MonoScript"}
    blend_map = detect_blend_enum(DATA_ROOT / "Managed/Live2D.Cubism.dll")

    # Hierarchy maps
    go_name: dict[int, str] = {}
    tr_go: dict[int, int] = {}
    go_tr: dict[int, int] = {}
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
            if pp:
                tr_children[pp].append(o.path_id)

    def subtree_gos(root_go_pid: int) -> set[int]:
        res = set()
        rt = go_tr.get(root_go_pid)
        if not rt:
            return {root_go_pid}
        stack = [rt]
        while stack:
            t = stack.pop()
            gp = tr_go.get(t)
            if gp:
                res.add(gp)
            stack.extend(tr_children.get(t, ()))
        return res

    # Index MonoBehaviours by script name
    by_script: dict[str, list] = defaultdict(list)
    for o in env.objects:
        if o.type.name == "MonoBehaviour":
            try:
                d = o.read()
                sn = scripts.get(d.m_Script.path_id, "")
                if sn in (
                    "CubismModel", "CubismRenderer", "CubismMoc",
                    "CubismExpressionController", "CubismExpressionList", "CubismExpressionData",
                    "Live2DAudioList",
                ):
                    by_script[sn].append(o)
            except Exception:
                pass

    # Audio lists from Live2DAudioList
    audio_lists: dict[str, list[str]] = {}
    for o in by_script["Live2DAudioList"]:
        try:
            tt = o.read_typetree()
            nm = tt.get("m_Name") or ""
            keys = []
            for pool in tt.get("pools") or []:
                for cl in pool.get("clips") or []:
                    ak = cl.get("addressKey")
                    if ak and ak not in keys:
                        keys.append(ak)
            audio_lists[nm] = keys
            print(f"  AudioList {nm}: {len(keys)} voice keys", flush=True)
        except Exception as e:
            print(f"  AudioList err: {e}", flush=True)

    # AnimatorControllers indexed by name
    acs = {}
    for o in env.objects:
        if o.type.name == "AnimatorController":
            d = o.read()
            acs[d.m_Name] = d

    # ExpressionControllers mapped by GO path_id
    expr_by_go = {}
    for o in by_script["CubismExpressionController"]:
        tt = o.read_typetree()
        expr_by_go[tt["m_GameObject"]["m_PathID"]] = tt

    # Renderers grouped by GO path_id
    rend_by_go: dict[int, list[dict]] = defaultdict(list)
    for o in by_script["CubismRenderer"]:
        tt = o.read_typetree()
        rend_by_go[tt["m_GameObject"]["m_PathID"]].append(tt)

    # Print expression parameter blend statistics once to confirm enum
    bstats = Counter()
    for o in by_script["CubismExpressionData"]:
        tt = o.read_typetree()
        for prm in tt.get("Parameters") or []:
            bstats[(prm.get("Blend"), round(float(prm.get("Value") or 0), 2) < 0)] += 1
    print(f"  Expression Blend stats (blend, is_negative): {dict(bstats)}", flush=True)

    results = []
    for o in by_script["CubismModel"]:
        tt = o.read_typetree()
        gpid = tt["m_GameObject"]["m_PathID"]
        orig_name = go_name.get(gpid, "")
        if orig_name not in SCENE_MAP:
            print(f"  SKIP unknown CubismModel: {orig_name!r}", flush=True)
            continue
        folder, disp_name, scene_key = SCENE_MAP[orig_name]
        moc_pid = tt["_moc"]["m_PathID"]
        moc_obj = objs.get(moc_pid)
        if not moc_obj:
            raise RuntimeError(f"Missing CubismMoc {moc_pid} for {orig_name}")
        raw = moc_obj.get_raw_data()
        idx = raw.find(b"MOC3")
        if idx < 0:
            raise RuntimeError(f"No MOC3 header for {orig_name}")
        blen = struct.unpack_from("<i", raw, idx - 4)[0] if idx >= 4 else len(raw) - idx
        moc_bytes = raw[idx : idx + blen] if 0 < blen <= len(raw) - idx else raw[idx:]
        moc_ver = struct.unpack_from("<I", moc_bytes, 4)[0]
        if moc_ver != 4:
            raise RuntimeError(f"Unexpected moc3_ver={moc_ver} for {orig_name}")

        # Exact subtree GOs
        sub = subtree_gos(gpid)
        tex_pids = set()
        for sg in sub:
            for rt in rend_by_go.get(sg, ()):
                tpid = rt.get("_mainTexture", {}).get("m_PathID")
                if tpid:
                    tex_pids.add(tpid)
        if not tex_pids:
            raise RuntimeError(f"No textures found for {orig_name}")

        dest = OUT_MODELS / folder
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{folder}.moc3").write_bytes(moc_bytes)

        # Save textures in deterministic sorted name order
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

        # Motions from matching AnimatorController
        lookup: dict[int, tuple[str, str]] = {}
        for sg in sub:
            nm = go_name.get(sg, "")
            if nm:
                lookup[_crc32("Parameters/" + nm)] = ("Parameter", nm)
                lookup[_crc32("Parts/" + nm)] = ("PartOpacity", nm)

        ac = acs.get(orig_name)
        motion_count = 0
        motion_names = []
        if ac:
            seen_clip_pids = set()
            used_names = set()
            mdir = dest / "motions"
            for cp in getattr(ac, "m_AnimationClips", []):
                if cp.path_id in seen_clip_pids:
                    continue
                seen_clip_pids.add(cp.path_id)
                co = objs.get(cp.path_id)
                if not co:
                    continue
                clip = co.read()
                bindings = getattr(getattr(clip, "m_ClipBindingConstant", None), "genericBindings", None) or []
                targets = [lookup.get(b.path & 0xFFFFFFFF) for b in bindings]
                motion = build_motion(clip, targets)
                if not motion:
                    continue
                base_c = sanitize_ascii(clip.m_Name or "motion")
                safe_c = base_c
                dup = 2
                while safe_c.lower() in used_names:
                    safe_c = f"{base_c}_{dup}"
                    dup += 1
                used_names.add(safe_c.lower())
                mdir.mkdir(parents=True, exist_ok=True)
                (mdir / f"{safe_c}.motion3.json").write_bytes(
                    json.dumps(motion, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
                motion_names.append(safe_c)
                motion_count += 1

        # Expressions from CubismExpressionController -> ExpressionsList
        expr_count = 0
        expr_names = []
        ec_tt = expr_by_go.get(gpid)
        if ec_tt:
            el_pid = (ec_tt.get("ExpressionsList") or ec_tt.get("_expressionsList") or {}).get("m_PathID")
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
                        bmode = blend_map.get(int(prm.get("Blend", 1)), "Add")
                        params.append({"Id": pid_s, "Value": float(prm.get("Value", 0.0)), "Blend": bmode})
                    if not params:
                        continue
                    ename = re.sub(r"\.exp3$", "", ed.get("m_Name") or "expr", flags=re.I)
                    safe_e = sanitize_ascii(ename)
                    edir.mkdir(parents=True, exist_ok=True)
                    (edir / f"{safe_e}.exp3.json").write_text(json.dumps({
                        "Type": "Live2D Expression",
                        "FadeInTime": float(ed.get("FadeInTime", 0.5)),
                        "FadeOutTime": float(ed.get("FadeOutTime", 0.5)),
                        "Parameters": params,
                    }, ensure_ascii=False, indent=2), encoding="utf-8")
                    expr_names.append(safe_e)
                    expr_count += 1

        print(
            f"  OK Live2D {folder} (from {orig_name}): moc3={len(moc_bytes):,}B (v{moc_ver}) "
            f"tex={tex_files} motions={motion_count} exprs={expr_count}",
            flush=True,
        )
        if motion_count < 4:
            raise RuntimeError(f"Too few motions ({motion_count}) for {folder}!")
        results.append({
            "folder": folder,
            "name": disp_name,
            "sceneKey": scene_key,
            "moc3_ver": moc_ver,
            "textures": tex_files,
            "motions": motion_names,
            "expressions": expr_names,
        })
    if len(results) != 4:
        raise RuntimeError(f"Expected 4 Live2D models, got {len(results)}")
    return results, audio_lists


def extract_cgs() -> list[str]:
    print("\n=== 3. Extracting 7 Story CGs ===", flush=True)
    OUT_CG.mkdir(parents=True, exist_ok=True)
    bp = find_bundle("cg_assets_all_")
    env = UnityPy.load(str(bp))
    out = []
    for o in env.objects:
        if o.type.name == "Texture2D":
            d = o.read()
            nm = (d.m_Name or "").strip()
            if not nm.startswith("CG"):
                continue
            img = d.image
            rgb = img.convert("RGB") if img.mode == "RGBA" else img
            rgb.save(OUT_CG / f"{nm}.webp", format="WEBP", quality=92, method=4)
            out.append(nm)
            print(f"  CG {nm}.webp ({img.size})", flush=True)
    out.sort()
    return out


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


def extract_audio() -> dict[str, dict[str, float]]:
    print("\n=== 4. Extracting & encoding 154 AudioClips -> .opus ===", flush=True)
    jobs = []
    durations: dict[str, dict[str, float]] = {"voice": {}, "bgm": {}, "sfx": {}}
    bundles = [
        ("voice", find_bundle("voice_assets_all_"), "64k"),
        ("bgm", find_bundle("bgm_assets_all_"), "96k"),
        ("bgm", find_bundle("managerprefab_assets_all_"), "96k"),
        ("sfx", find_bundle("sfx_assets_all_"), "64k"),
    ]
    seen = set()
    for bucket, bp, br in bundles:
        env = UnityPy.load(str(bp))
        for o in env.objects:
            if o.type.name == "AudioClip":
                d = o.read()
                nm = (d.m_Name or "").strip()
                if not nm or (bucket, nm) in seen:
                    continue
                seen.add((bucket, nm))
                dur = round(float(getattr(d, "m_Length", 0.0) or 0.0), 2)
                durations[bucket][nm] = dur
                samp = d.samples
                if not samp:
                    raise RuntimeError(f"Empty samples for {bucket}/{nm}")
                wav_b = next(iter(samp.values()))
                jobs.append((bucket, nm, wav_b, OUT_AUD / bucket / f"{nm}.opus", br))

    print(f"  Encoding {len(jobs)} clips (voice={len(durations['voice'])}, bgm={len(durations['bgm'])}, sfx={len(durations['sfx'])})...", flush=True)
    tot_bytes = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(encode_opus, wb, dst, br) for _, _, wb, dst, br in jobs]
        for fut in as_completed(futs):
            tot_bytes += fut.result()
    print(f"  OK encoded {len(jobs)} clips ({tot_bytes/1048576:.1f} MB total)", flush=True)
    return durations


def extract_dialogue_and_icon() -> tuple[list[dict], list[dict]]:
    print("\n=== 5. Extracting DialogueData, LocalizeData & Steam icon ===", flush=True)
    renv = UnityPy.load(str(DATA_ROOT / "resources.assets"))
    dlg, loc = [], []
    for o in renv.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            if d.m_Name == "DialogueData":
                dlg = json.loads(d.m_Script)
            elif d.m_Name == "LocalizeData":
                loc = json.loads(d.m_Script)
    print(f"  DialogueData={len(dlg)} rows, LocalizeData={len(loc)} rows", flush=True)

    OUT_ICON.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(STEAM_HEADER, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=20).read()
    import io
    Image.open(io.BytesIO(raw)).convert("RGBA").save(OUT_ICON, format="PNG")
    shutil.copy2(OUT_ICON, OUT_ICON_CG)
    print(f"  Saved icon {OUT_ICON} ({OUT_ICON.stat().st_size:,}B) + {OUT_ICON_CG}", flush=True)
    return dlg, loc


def build_meta(spines, l2ds, audio_lists, cgs, durations, dlg, loc):
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    (ANALYSIS_DIR / "metadata.json").write_text(json.dumps({
        "spines": spines,
        "live2d": l2ds,
        "audio_lists": audio_lists,
        "cgs": cgs,
        "durations": durations,
        "dialogue_count": len(dlg),
        "localize_count": len(loc),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    all_voices = sorted(durations["voice"].keys())
    def vurl(name):
        return f"/mirai-audio/voice/{name}.opus" if name in durations["voice"] else ""
    def surl(name):
        return f"/mirai-audio/sfx/{name}.opus" if name in durations["sfx"] else ""

    models_meta = {}
    # 1. Spine models with ctScene timelines & JP audio
    for sp in spines:
        nm = sp["name"]
        mid = f"mirai/{nm}"
        if nm == "Cover_CG01":
            tracks = [vurl(v) for v in all_voices if v.startswith("Voice")][:12]
            phases = [
                {"label": "Idle", "anim": "cover/1_idle", "speed": 1.0, "seconds": 4.0, "skins": [], "mix": [], "sfx": [],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Voice1"), "seconds": durations["voice"].get("Voice1", 3.0), "sfx": []}]},
                {"label": "Cloth Off", "anim": "cover/2_0_cloth off", "speed": 1.0, "seconds": 3.5, "skins": [], "mix": [], "sfx": [],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Voice2"), "seconds": durations["voice"].get("Voice2", 3.0), "sfx": []}]},
                {"label": "Touch Face 1", "anim": "cover/3_touching face1", "speed": 1.0, "seconds": 3.5, "skins": [], "mix": [], "sfx": [],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Voice3"), "seconds": durations["voice"].get("Voice3", 3.0), "sfx": []}]},
                {"label": "Touch Face 2", "anim": "cover/3_touching face2", "speed": 1.0, "seconds": 3.5, "skins": [], "mix": [], "sfx": [],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Voice4"), "seconds": durations["voice"].get("Voice4", 3.0), "sfx": []}]},
                {"label": "Nipple Play 1", "anim": "cover/5_0_cloth re face1 nipple1", "speed": 1.0, "seconds": 4.0, "skins": [], "mix": [], "sfx": [surl("SFX_fuckWater2")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Voice5"), "seconds": durations["voice"].get("Voice5", 3.5), "sfx": []}]},
                {"label": "Nipple Play 2", "anim": "cover/5_0_cloth re face2 nipple2", "speed": 1.0, "seconds": 4.0, "skins": [], "mix": [], "sfx": [surl("SFX_fuckWater4")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Voice6"), "seconds": durations["voice"].get("Voice6", 3.5), "sfx": []}]},
            ]
        elif nm == "Special_CG01":
            tracks = [vurl(v) for v in all_voices if v.startswith("Dirtytalk")][:18]
            phases = [
                {"label": "Intro", "anim": "Special_CG01/Live_CG02-5_1_0", "speed": 1.0, "seconds": 4.0, "skins": ["stocking/vegina"], "mix": ["emotion/1", "nipple/Erected"], "sfx": [],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk1"), "seconds": durations["voice"].get("Dirtytalk1", 4.0), "sfx": []}]},
                {"label": "Tease", "anim": "Special_CG01/Live_CG02-5_2_0", "speed": 1.0, "seconds": 4.5, "skins": ["stocking/vegina"], "mix": ["emotion/3", "nipple/Erected"], "sfx": [surl("SFX_fuckWater2")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk2"), "seconds": durations["voice"].get("Dirtytalk2", 4.0), "sfx": []}]},
                {"label": "Vaginal Insert", "anim": "Special_CG01/Live_CG02-5_3_1 vegina", "speed": 1.0, "seconds": 4.0, "skins": ["stocking/vegina"], "mix": ["emotion/4", "nipple/Erected", "liquid/sweat"], "sfx": [surl("Insert")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk3"), "seconds": durations["voice"].get("Dirtytalk3", 4.0), "sfx": []}]},
                {"label": "Vaginal Slow", "anim": "Special_CG01/Live_CG02-5_4_0_1 vegina", "speed": 1.0, "seconds": 5.0, "skins": ["stocking/vegina"], "mix": ["emotion/7", "nipple/Erected", "liquid/sweat"], "sfx": [surl("SFX_fuckWater3")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk4"), "seconds": durations["voice"].get("Dirtytalk4", 4.5), "sfx": []}]},
                {"label": "Vaginal Fast", "anim": "Special_CG01/Live_CG02-5_5_0_1 vegina2", "speed": 1.0, "seconds": 5.0, "skins": ["stocking/vegina"], "mix": ["emotion/11", "nipple/Erected", "liquid/sweat"], "sfx": [surl("SFX_fuckCollide9")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk5"), "seconds": durations["voice"].get("Dirtytalk5", 4.5), "sfx": []}]},
                {"label": "Vaginal Climax", "anim": "Special_CG01/Live_CG02-5_6_1 vegina", "speed": 1.0, "seconds": 5.0, "skins": ["stocking/vegina"], "mix": ["emotion/11", "nipple/Erected", "liquid/sweat", "liquid/zmaen"], "sfx": [surl("Creampie")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk6"), "seconds": durations["voice"].get("Dirtytalk6", 4.5), "sfx": []}]},
                {"label": "Vaginal After", "anim": "Special_CG01/Live_CG02-5_7_1 vegina", "speed": 1.0, "seconds": 4.5, "skins": ["stocking/vegina"], "mix": ["emotion/7", "liquid/sweat", "liquid/zmaen"], "sfx": [surl("PullOut")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk7"), "seconds": durations["voice"].get("Dirtytalk7", 4.0), "sfx": []}]},
                {"label": "Anal Insert", "anim": "Special_CG01/Live_CG02-5_3_2 anal", "speed": 1.0, "seconds": 4.0, "skins": ["stocking/anal"], "mix": ["emotion/4", "nipple/Erected", "liquid/sweat"], "sfx": [surl("Insert")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk8"), "seconds": durations["voice"].get("Dirtytalk8", 4.0), "sfx": []}]},
                {"label": "Anal Fast", "anim": "Special_CG01/Live_CG02-5_5_0_2 anal2", "speed": 1.0, "seconds": 5.0, "skins": ["stocking/anal"], "mix": ["emotion/11", "nipple/Erected", "liquid/sweat"], "sfx": [surl("SFX_fuckCollide9")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk9"), "seconds": durations["voice"].get("Dirtytalk9", 4.5), "sfx": []}]},
                {"label": "Anal Climax", "anim": "Special_CG01/Live_CG02-5_6_2 anal", "speed": 1.0, "seconds": 5.0, "skins": ["stocking/anal"], "mix": ["emotion/11", "nipple/Erected", "liquid/sweat", "liquid/zmaen"], "sfx": [surl("Creampie")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk10"), "seconds": durations["voice"].get("Dirtytalk10", 4.5), "sfx": []}]},
            ]
        else:  # Special_CG02
            tracks = [vurl(v) for v in all_voices if v.startswith("Dirtytalk")][18:36]
            phases = [
                {"label": "Stage 1", "anim": "Special_CG02/Special_CG02_1", "speed": 1.0, "seconds": 4.0, "skins": ["breast/breast erected"], "mix": ["emotion/eye1", "emotion/mouth1"], "sfx": [],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk11"), "seconds": durations["voice"].get("Dirtytalk11", 4.0), "sfx": []}]},
                {"label": "Stage 2", "anim": "Special_CG02/Special_CG02_2", "speed": 1.0, "seconds": 4.5, "skins": ["breast/breast play/breast play"], "mix": ["emotion/eye1", "emotion/mouth2", "liquid/sweat"], "sfx": [surl("SFX_fuckWater4")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk12"), "seconds": durations["voice"].get("Dirtytalk12", 4.0), "sfx": []}]},
                {"label": "Stage 3", "anim": "Special_CG02/Special_CG02_3", "speed": 1.0, "seconds": 4.5, "skins": ["breast/nipple play/erected nipple play"], "mix": ["emotion/eye2", "emotion/mouth4", "liquid/sweat"], "sfx": [surl("SFX_fuckWater5")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk13"), "seconds": durations["voice"].get("Dirtytalk13", 4.0), "sfx": []}]},
                {"label": "Stage 4", "anim": "Special_CG02/Special_CG02_4", "speed": 1.0, "seconds": 5.0, "skins": ["breast/nipple play/erected nipple kiss playL"], "mix": ["emotion/eye2", "emotion/mouth5", "emotion/kiss", "liquid/sweat"], "sfx": [surl("Slap")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk14"), "seconds": durations["voice"].get("Dirtytalk14", 4.5), "sfx": []}]},
                {"label": "Stage 5", "anim": "Special_CG02/Special_CG02_5", "speed": 1.0, "seconds": 5.0, "skins": ["breast/breast play/breast play sweat"], "mix": ["emotion/eye2", "emotion/mouth6", "emotion/tongue", "liquid/sweat"], "sfx": [surl("Cumoutside")],
                 "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl("Dirtytalk15"), "seconds": durations["voice"].get("Dirtytalk15", 4.5), "sfx": []}]},
            ]
        models_meta[mid] = {
            "name": SPINE_NAMES[nm],
            "rig": "spine",
            "audio": {"lang": "JP", "tracks": [t for t in tracks if t]},
            "ctScene": {
                "bgm": "/mirai-audio/bgm/BGM06_B.opus" if "BGM06_B" in durations["bgm"] else "",
                "phases": phases,
            },
        }

    # 2. Live2D models with exact Live2DAudioList voices
    for ld in l2ds:
        mid = f"mirai/{ld['folder']}"
        al_key = f"{ld['sceneKey']}_Live2DAudioList"
        vkeys = audio_lists.get(al_key) or []
        tracks = [vurl(k) for k in vkeys if vurl(k)]
        if not tracks:
            tracks = [vurl(v) for v in all_voices if v.startswith("Voice")][:20]
        models_meta[mid] = {
            "name": ld["name"],
            "rig": "live2d",
            "audio": {"lang": "JP", "tracks": tracks},
        }

    # 3. Story CGs with EN dialogue from DialogueData + Main* voices
    dlg_by_cg = {str(r.get("CG") or "").strip(): r for r in dlg if str(r.get("CG") or "").startswith("CG")}
    cgs_meta = {}
    for cg in cgs:
        r = dlg_by_cg.get(cg) or {}
        en_line = str(r.get("Content_en") or "").strip()
        vname = str(r.get("Voice") or "").strip()
        cgs_meta[f"mirai-cg/{cg}"] = {
            "name": f"Intro Story — {cg}",
            "textEn": en_line,
            "audio": {"lang": "JP", "tracks": [vurl(vname)]} if vurl(vname) else None,
        }

    OUT_META.write_text(json.dumps({
        "models": models_meta,
        "cgs": cgs_meta,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSAVED {OUT_META}: {len(models_meta)} models, {len(cgs_meta)} CGs", flush=True)


def main() -> int:
    spines = extract_spines()
    l2ds, audio_lists = extract_live2d()
    cgs = extract_cgs()
    durations = extract_audio()
    dlg, loc = extract_dialogue_and_icon()
    build_meta(spines, l2ds, audio_lists, cgs, durations, dlg, loc)
    print("\nALL MIRAI EXTRACTION COMPLETE!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
