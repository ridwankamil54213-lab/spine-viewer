#!/usr/bin/env python3
"""
Extract Take Me to the Dungeon!! (v1.7.6, Unity 2022.3.62f3 IL2CPP, Steam 1793250):
  - Deduped Spine 4.0 rigs -> /root/spine-viewer/assets/takemedungeon/<RigDir>/
      * Resolves SkeletonDataAsset -> SpineAtlasAsset -> Material -> Texture2D strictly by (assets_file, path_id)
      * Normalizes explicit per-page `pma:true` or `pma:false` in every .atlas header
  - Static CGs & BGs (R18 preferred, WebP q=90) -> /root/spine-viewer/assets/takemedungeon-cg/
      * Emits /root/spine-viewer/data/takemedungeon-cg-names.json (EN-only, 0 CJK)
  - Videos (Ending.webm, water02_dan.webm) -> /root/spine-viewer/assets/takemedungeon-video/
  - Steam 1793250 _game icons (no per-model thumbs) -> /root/spine-viewer/public/thumbs/_game/takemedungeon*.png
"""
import sys
sys.modules["UnityPy.UnityPyBoost"] = None

import hashlib
import io
import json
import re
import shutil
import struct
import subprocess
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import UnityPy
from PIL import Image

DATA_DIR = Path("/srv/spine-assets/takemedungeon/extracted/Take Me To The Dungeon-v1.7.6/Take Me To The Dungeon!!_Data")
VIEWER = Path("/root/spine-viewer")
ASSETS_SPINE = VIEWER / "assets" / "takemedungeon"
ASSETS_CG = VIEWER / "assets" / "takemedungeon-cg"
ASSETS_VIDEO = VIEWER / "assets" / "takemedungeon-video"
THUMBS_GAME = VIEWER / "public" / "thumbs" / "_game"
CG_NAMES_OUT = VIEWER / "data" / "takemedungeon-cg-names.json"

STEAM_ICON_URL = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/1793250/header.jpg"

SKIP_RIG_NAMES = {
    "auto_save",
    "Loading",
    "Studio_logo",
    "win_logo",
    "skeleton",
    "effect_Noah_skill",
    "DBG_0010_floor",
    "ui_heart_effect",
    "boom",
    "mona_chibi_effect01",
    "mona_chibi_weapon",
}

# Explicit overrides for same-name variants / preferred PIDs (resources.assets path_id)
SPECIAL_EXPORT_BY_PID = {
    ("resources.assets", 5070): "Char_Una",              # 37 anims, 6 pages (strict superset of 5207)
    ("resources.assets", 4336): "mimic_clean",           # newest 4.0.64 (83,473B)
    ("resources.assets", 4452): "Nekomata_Black",        # B_* slots
    ("resources.assets", 5244): "Nekomata_White",        # W_* slots
    ("resources.assets", 4881): "Nekomata_Yellow",       # Y_* slots
    ("resources.assets", 4832): "SmallTentacles_clean",  # monster_tentacles2.png
    ("resources.assets", 4878): "SmallTentacles_green",  # monster_tentacles2_green.png
}
SKIP_PIDS = {
    ("resources.assets", 5207),  # older Char_Una (33 anims)
    ("resources.assets", 5150),  # older mimic_clean 4.0.53
    ("resources.assets", 4805),  # older mimic_clean 4.0.64
}

CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")

CHAR_FALLBACK = {
    "00101": "Una (Title Screen)",
    "10100": "First Meeting With Una",
    "10101": "Una — Tentacle Field Defeat",
    "10102": "Una — Tentacle Monster Defeat",
    "10103": "Una — After Tentacle Field",
    "10201": "Una — Vampire Bat Attack",
    "10202": "Una & Vampire Queen",
    "10203": "Vampire Castle",
    "10204": "Una & Vampire Queen (Normal)",
    "10301": "Pamela — Defeat",
    "10302": "Pamela — Bondage",
    "10303": "Pamela (Normal)",
    "10401": "Mona — Introduction",
    "10402": "Mona — Defeat",
    "10403": "Mona — Restraint",
    "10404": "Mona (Normal)",
    "10500": "Una — Wedding (Normal)",
    "10501": "Una — Wedding Night",
    "10502": "Mona — Mistress",
    "10503": "Mona — Wedding (Normal)",
    "10601": "Vampire Queen — Climax",
    "10650": "Vampire Queen (Normal)",
    "10700": "Group Portrait",
    "10701": "Group Finale H-Scene",
    "20103": "Succubus Sisters",
    "20104": "Succubus Queen",
    "30103": "Trap — Slime",
    "30106": "Trap — Spike Pit",
    "40101": "Trap — Mimic Chest",
    "40102": "Hot Spring — Una",
    "40103": "Rest Camp",
}


def resolve_pptr(obj, fid, pid):
    if pid == 0:
        return None
    if fid == 0:
        return (obj.assets_file.name, pid)
    exts = obj.assets_file.externals
    if 1 <= fid <= len(exts):
        return (exts[fid - 1].path.split("/")[-1], pid)
    return None


def safe_stem(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s.strip())
    return s.strip("_") or "item"


def normalize_atlas_pma(atlas_text: str, page_rename_map: dict, is_pma: bool):
    """Rewrite page filenames (if renamed) and enforce explicit pma:true or pma:false on EVERY page header."""
    lines = atlas_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = []
    i = 0
    pages_written = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        # A page header starts with a filename line followed by `size:` line (after optional blank lines)
        is_page = False
        if stripped and ":" not in stripped and i + 1 < len(lines) and lines[i + 1].strip().startswith("size:"):
            is_page = True
        if is_page:
            pages_written += 1
            new_fname = page_rename_map.get(stripped, stripped)
            out.append(new_fname)
            i += 1
            # Collect page header key:value lines until first non-header line (region name or blank)
            header_lines = []
            while i < len(lines):
                s2 = lines[i].strip()
                if s2.startswith(("size:", "format:", "filter:", "repeat:", "pma:", "scale:")):
                    if not s2.startswith("pma:"):
                        header_lines.append(lines[i])
                    i += 1
                else:
                    break
            out.extend(header_lines)
            out.append(f"pma:{'true' if is_pma else 'false'}")
            continue
        out.append(line)
        i += 1
    return "\n".join(out), pages_written


def parse_atlas_pages_and_regions(atlas_text: str):
    lines = atlas_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    pages = []
    regions = set()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s and ":" not in s and i + 1 < len(lines) and lines[i + 1].strip().startswith("size:"):
            sz = lines[i + 1].strip()[5:].strip()
            w, h = [int(x.strip()) for x in sz.split(",")[:2]]
            pages.append((s, w, h))
            i += 2
            while i < len(lines) and lines[i].strip().startswith(("format:", "filter:", "repeat:", "pma:", "scale:")):
                i += 1
            continue
        if s and ":" not in s and not lines[i].startswith((" ", "\t")):
            regions.add(s)
        i += 1
    return pages, regions


def collect_json_region_names(jdata: dict):
    needed = set()
    for sk in jdata.get("skins") or []:
        for slot_name, atts in (sk.get("attachments") or {}).items():
            for att_name, att in (atts or {}).items():
                if not isinstance(att, dict):
                    continue
                t = att.get("type", "region")
                if t in ("region", "mesh", "linkedmesh"):
                    needed.add(att.get("path") or att.get("name") or att_name)
    return needed


def empirical_alpha(img: Image.Image):
    rgba = img.convert("RGBA")
    w, h = rgba.size
    px = rgba.tobytes()
    total = w * h
    step = max(1, total // 50000)
    semi = viol = 0
    for idx in range(0, total, step):
        o = idx * 4
        r, g, b, a = px[o], px[o + 1], px[o + 2], px[o + 3]
        if 16 <= a <= 239:
            semi += 1
            if max(r, g, b) > a + 6:
                viol += 1
    pct = (100.0 * viol / semi) if semi else 0.0
    if semi < 30:
        return "UNKNOWN", semi, pct
    return ("STRAIGHT" if pct >= 5.0 else "PMA"), semi, pct


def main():
    asset_files = [
        str(p) for p in sorted(DATA_DIR.iterdir())
        if p.is_file() and (
            p.name in ("globalgamemanagers", "globalgamemanagers.assets", "resources.assets")
            or re.match(r"^(sharedassets\d+\.assets|level\d+)$", p.name)
        )
    ]
    print(f"Loading {len(asset_files)} serialized files from {DATA_DIR}...")
    env = UnityPy.load(*asset_files)

    rm_paths = {}
    jsons = {}
    atlases = {}
    mats = {}
    tex_objs = {}
    scripts = {}
    mbs = []
    videos = []

    for obj in env.objects:
        t = obj.type.name
        key = (obj.assets_file.name, obj.path_id)
        if t == "ResourceManager":
            for path, pptr in obj.read().m_Container:
                if pptr.path_id:
                    rk = resolve_pptr(obj, pptr.file_id, pptr.path_id)
                    if rk:
                        rm_paths[rk] = path
        elif t == "TextAsset":
            d = obj.read()
            raw = d.m_Script
            b = raw.encode("utf-8", "surrogateescape") if isinstance(raw, str) else bytes(raw)
            if b.lstrip().startswith(b"{") and b'"skeleton"' in b[:500] and b'"bones"' in b[:2000]:
                jsons[key] = (d.m_Name, b)
            elif b"\nsize:" in b[:500] or b"\r\nsize:" in b[:500] or (b"format:" in b[:500] and b"filter:" in b[:500]):
                atlases[key] = (d.m_Name, b)
        elif t == "Material":
            d = obj.read()
            sa = None
            for fk, fv in d.m_SavedProperties.m_Floats:
                if fk == "_StraightAlphaInput":
                    sa = fv
            main_tex = None
            for tk, tv in d.m_SavedProperties.m_TexEnvs:
                if tk == "_MainTex" and tv.m_Texture and tv.m_Texture.path_id:
                    main_tex = resolve_pptr(obj, tv.m_Texture.file_id, tv.m_Texture.path_id)
            mats[key] = (d.m_Name, sa, main_tex)
        elif t == "Texture2D":
            tex_objs[key] = obj
        elif t == "MonoScript":
            scripts[key] = obj.read().m_ClassName
        elif t == "MonoBehaviour":
            mbs.append(obj)
        elif t == "VideoClip":
            videos.append(obj)

    sda_keys = {k for k, v in scripts.items() if v == "SkeletonDataAsset"}
    saa_keys = {k for k, v in scripts.items() if v == "SpineAtlasAsset"}

    saa_map = {}
    sda_list = []
    for obj in mbs:
        raw = obj.get_raw_data()
        if len(raw) < 40:
            continue
        sf, sp = struct.unpack_from("<iq", raw, 16)
        skey = resolve_pptr(obj, sf, sp)
        if skey not in saa_keys:
            continue
        nlen = struct.unpack_from("<i", raw, 28)[0]
        name = raw[32:32 + nlen].decode("utf-8", "replace")
        off = 32 + ((nlen + 3) & ~3)
        af, ap = struct.unpack_from("<iq", raw, off)
        off += 12
        mcnt = struct.unpack_from("<i", raw, off)[0]
        off += 4
        if not (0 <= mcnt <= 64):
            raise RuntimeError(f"Unexpected material count {mcnt} in SAA {name}")
        mkeys = []
        for _ in range(mcnt):
            mf, mp = struct.unpack_from("<iq", raw, off)
            off += 12
            mk = resolve_pptr(obj, mf, mp)
            if mk in mats:
                mkeys.append(mk)
        saa_map[(obj.assets_file.name, obj.path_id)] = (name, resolve_pptr(obj, af, ap), mkeys)

    # Resolve SDAs once all SAAs are populated (exact struct with fallback check)
    for obj in mbs:
        raw = obj.get_raw_data()
        if len(raw) < 40:
            continue
        sf, sp = struct.unpack_from("<iq", raw, 16)
        if resolve_pptr(obj, sf, sp) not in sda_keys:
            continue
        nlen = struct.unpack_from("<i", raw, 28)[0]
        name = raw[32:32 + nlen].decode("utf-8", "replace")
        off = 32 + ((nlen + 3) & ~3)
        # SkeletonDataAsset layout: atlasAssets[] (i32 + PPtr[]), scale (f32), skeletonJSON (PPtr)
        acnt = struct.unpack_from("<i", raw, off)[0]
        off += 4
        akeys = []
        jkey = None
        if 0 <= acnt <= 16 and off + acnt * 12 + 16 <= len(raw):
            cand_as = []
            for _ in range(acnt):
                af, ap = struct.unpack_from("<iq", raw, off)
                off += 12
                cand_as.append(resolve_pptr(obj, af, ap))
            off += 4  # scale float
            jf, jp = struct.unpack_from("<iq", raw, off)
            cand_j = resolve_pptr(obj, jf, jp)
            if cand_j in jsons and all(ak in saa_map for ak in cand_as):
                akeys = cand_as
                jkey = cand_j
        if jkey is None:
            off0 = 32 + ((nlen + 3) & ~3)
            for o2 in range(off0, len(raw) - 12, 4):
                fid, pid = struct.unpack_from("<iq", raw, o2)
                if 0 <= fid <= 8:
                    rk = resolve_pptr(obj, fid, pid)
                    if rk in jsons and jkey is None:
                        jkey = rk
                    elif rk in saa_map and rk not in akeys:
                        akeys.append(rk)
        sda_list.append((name, jkey, akeys))

    # === 1. Extract Spine 4.0 rigs ===
    print("\n=== [1/4] Extracting Spine 4.0 rigs ===")
    if ASSETS_SPINE.exists():
        shutil.rmtree(ASSETS_SPINE)
    ASSETS_SPINE.mkdir(parents=True, exist_ok=True)

    seen_hashes = set()
    exported_rigs = []
    missing_region_warns = []

    for sda_name, jkey, akeys in sorted(sda_list, key=lambda x: x[0].lower()):
        if not jkey or jkey not in jsons:
            continue
        if jkey in SKIP_PIDS:
            continue
        jname, jbytes = jsons[jkey]
        if jname in SKIP_RIG_NAMES:
            continue
        jhash = hashlib.sha1(jbytes).hexdigest()[:10]

        out_dir_name = SPECIAL_EXPORT_BY_PID.get(jkey)
        if out_dir_name is None:
            if jhash in seen_hashes:
                continue
            out_dir_name = jname
        seen_hashes.add(jhash)

        if len(akeys) != 1:
            print(f"  WARN: {out_dir_name} has {len(akeys)} atlases, using first")
        aname, afkey, mkeys = saa_map[akeys[0]]
        atl_name, atl_bytes = atlases[afkey]
        atl_text = atl_bytes.decode("utf-8", "replace")
        pages, regions = parse_atlas_pages_and_regions(atl_text)

        # Determine per-rig PMA flag strictly from original .atlas `pma:` line
        orig_has_pma_true = bool(re.search(r"^\s*pma\s*:\s*true\s*$", atl_text, re.M | re.I))
        orig_has_pma_false = bool(re.search(r"^\s*pma\s*:\s*false\s*$", atl_text, re.M | re.I))
        is_pma = orig_has_pma_true and not orig_has_pma_false

        # Map each atlas page filename -> matching material Texture2D by name or index
        mat_entries = []
        for mk in mkeys:
            if mk in mats:
                mn, sa, mtex = mats[mk]
                if mtex and mtex in tex_objs:
                    td = tex_objs[mtex].read()
                    mat_entries.append((mn, td.m_Name, sa, mtex))

        used_mats = set()
        page_tex_map = {}
        for idx, (pg_file, pw, ph) in enumerate(pages):
            pg_stem = Path(pg_file).stem.lower()
            chosen = None
            # Exact texture name match first
            for mi, (mn, tn, sa, mtex) in enumerate(mat_entries):
                if mi not in used_mats and tn.lower() == pg_stem:
                    chosen = (mi, tn, sa, mtex)
                    break
            # Fallback: material suffix match
            if chosen is None:
                for mi, (mn, tn, sa, mtex) in enumerate(mat_entries):
                    if mi not in used_mats and mn.lower().endswith("_" + pg_stem):
                        chosen = (mi, tn, sa, mtex)
                        break
            # Fallback: positional
            if chosen is None and idx < len(mat_entries) and idx not in used_mats:
                mn, tn, sa, mtex = mat_entries[idx]
                chosen = (idx, tn, sa, mtex)
            if chosen is None:
                raise RuntimeError(f"Could not resolve Texture2D for {out_dir_name} page {pg_file} (mats={mat_entries})")
            used_mats.add(chosen[0])
            page_tex_map[pg_file] = (chosen[1], chosen[2], chosen[3], pw, ph)

        rig_dir = ASSETS_SPINE / out_dir_name
        rig_dir.mkdir(parents=True, exist_ok=True)

        # Write PNGs and track page rename map (keep original page filename if safe)
        page_rename_map = {}
        alpha_summary = []
        for pg_file, (tn, sa, mtex, pw, ph) in page_tex_map.items():
            img = tex_objs[mtex].read().image
            if img.size != (pw, ph):
                # Resize check: Spine Unity sometimes keeps original atlas size while Texture2D is max-capped
                print(f"  NOTE: {out_dir_name}/{pg_file} img={img.size} vs atlas={pw}x{ph}")
            emp, semi, pct = empirical_alpha(img)
            alpha_summary.append((pg_file, emp, pct, sa))
            out_png = rig_dir / pg_file
            out_png.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_png, "PNG")

        # Normalize .atlas with explicit pma:true or pma:false on EVERY page
        norm_atlas, pg_written = normalize_atlas_pma(atl_text, page_rename_map, is_pma)
        if pg_written != len(pages):
            raise RuntimeError(f"{out_dir_name}: atlas page header mismatch {pg_written} != {len(pages)}")

        # Use matching basename for json & atlas
        (rig_dir / f"{out_dir_name}.json").write_bytes(jbytes)
        (rig_dir / f"{out_dir_name}.atlas").write_text(norm_atlas, encoding="utf-8")

        # Verify JSON regions exist in atlas
        jdata = json.loads(jbytes.decode("utf-8", "replace"))
        needed = collect_json_region_names(jdata)
        missing = sorted(r for r in needed if r not in regions)
        if missing:
            missing_region_warns.append((out_dir_name, len(missing), missing[:5]))

        # Flag if a PMA rig has an empirically STRAIGHT page with high confidence
        bad_alpha = [x for x in alpha_summary if (is_pma and x[1] == "STRAIGHT") or (not is_pma and x[1] == "PMA" and x[2] < 2.0 and len(pages) == 1)]
        exported_rigs.append({
            "name": out_dir_name,
            "pid": jkey[1],
            "pma": is_pma,
            "pages": len(pages),
            "anims": len(jdata.get("animations") or {}),
            "skins": [s.get("name") for s in (jdata.get("skins") or [])],
            "alpha_warn": bad_alpha,
        })
        flag_str = "PMA" if is_pma else "STR"
        warn_str = f" WARN_ALPHA={bad_alpha}" if bad_alpha else ""
        miss_str = f" MISS_REG={len(missing)}" if missing else ""
        print(f"  [{flag_str}] {out_dir_name:28s} pg={len(pages)} anim={len(jdata.get('animations') or {}):2d} sk={len(jdata.get('skins') or [])}{warn_str}{miss_str}")

    print(f"Exported {len(exported_rigs)} unique Spine 4.0 rigs (region warnings: {len(missing_region_warns)})")
    for w in missing_region_warns:
        print("  MISS:", w)

    # === 2. Extract static CGs & BGs ===
    print("\n=== [2/4] Extracting static CGs & BGs (WebP q=90) ===")
    if ASSETS_CG.exists():
        shutil.rmtree(ASSETS_CG)
    ASSETS_CG.mkdir(parents=True, exist_ok=True)

    # Prefer _naughtytime/cg over cg when same relative path after stripping prefix
    cg_candidates = {}  # logical_key -> (priority, rm_path, obj_key)
    for obj_key, rmp in sorted(rm_paths.items(), key=lambda x: x[1]):
        if obj_key not in tex_objs:
            continue
        pl = rmp.lower()
        if "/icon/" in pl or pl.startswith("locales/"):
            continue
        if pl.startswith("_naughtytime/cg/"):
            rel = rmp[len("_naughtytime/cg/"):]
            prio = 2
        elif pl.startswith("cg/"):
            rel = rmp[len("cg/"):]
            prio = 1
        elif pl.startswith(("bg/sbg/", "bg/dbg/", "bg/cg_40101/")):
            rel = rmp
            prio = 1
        else:
            continue
        lkey = rel.lower()
        prev = cg_candidates.get(lkey)
        if prev is None or prio > prev[0]:
            cg_candidates[lkey] = (prio, rmp, obj_key)

    # Deduplicate by pixel SHA-1 and filter tiny images (max(w, h) < 512)
    seen_img_hashes = set()
    cg_tasks = []
    cg_names = {}
    skipped_small = skipped_dup = 0
    # Process higher-priority (_naughtytime/cg) first so R18 wins hash dedup
    for lkey, (prio, rmp, obj_key) in sorted(cg_candidates.items(), key=lambda kv: (-kv[1][0], kv[1][1])):
        obj = tex_objs[obj_key]
        d = obj.read()
        w, h = d.m_Width, d.m_Height
        if max(w, h) < 512:
            skipped_small += 1
            continue
        img = d.image
        ihash = hashlib.sha1(img.convert("RGB").resize((64, 36)).tobytes() + f"{w}x{h}".encode()).hexdigest()[:16]
        if ihash in seen_img_hashes:
            skipped_dup += 1
            continue
        seen_img_hashes.add(ihash)

        pl = rmp.lower()
        if pl.startswith("_naughtytime/cg/"):
            sub = rmp[len("_naughtytime/cg/"):]
            parts = [safe_stem(p) for p in sub.split("/")]
            out_rel = Path("cg") / "/".join(parts)
            cg_id = parts[0]
            group_title = CHAR_FALLBACK.get(cg_id, f"CG {cg_id}")
            leaf_title = parts[-1].replace("_", " ")
            en_title = f"{group_title} — {leaf_title}"
        elif pl.startswith("cg/"):
            sub = rmp[len("cg/"):]
            parts = [safe_stem(p) for p in sub.split("/")]
            out_rel = Path("cg") / "/".join(parts)
            cg_id = parts[0]
            group_title = CHAR_FALLBACK.get(cg_id, f"CG {cg_id}")
            leaf_title = parts[-1].replace("_", " ")
            en_title = f"{group_title} — {leaf_title}"
        else:
            parts = [safe_stem(p) for p in rmp.split("/")]
            out_rel = Path("bg") / "_".join(parts[1:])
            bg_name = parts[-1].replace("_", " ").upper() if parts[-1].startswith(("sbg", "dbg")) else parts[-1].replace("_", " ").title()
            en_title = f"Background — {bg_name}"

        # Ensure unique output path
        out_path = ASSETS_CG / f"{out_rel}.webp"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        model_id = f"takemedungeon-cg/{out_rel.as_posix()}"
        if CJK_RE.search(en_title):
            en_title = re.sub(CJK_RE, "", en_title).strip(" —-") or f"CG {out_rel.stem}"
        cg_names[model_id] = {"name": en_title}
        cg_tasks.append((img, out_path))

    def save_webp(item):
        img, out_path = item
        if img.mode in ("RGBA", "LA") and img.getextrema()[-1][0] < 255:
            img.convert("RGBA").save(out_path, "WEBP", quality=90, method=4)
        else:
            img.convert("RGB").save(out_path, "WEBP", quality=90, method=4)
        return out_path.stat().st_size

    cg_bytes = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(save_webp, t) for t in cg_tasks]
        for f in as_completed(futs):
            cg_bytes += f.result()

    CG_NAMES_OUT.write_text(json.dumps(dict(sorted(cg_names.items())), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Exported {len(cg_tasks)} static WebP CGs/BGs ({cg_bytes:,} B), skipped_small={skipped_small}, skipped_dup={skipped_dup}")

    # === 3. Extract Videos ===
    print("\n=== [3/4] Extracting Videos ===")
    if ASSETS_VIDEO.exists():
        shutil.rmtree(ASSETS_VIDEO)
    ASSETS_VIDEO.mkdir(parents=True, exist_ok=True)
    video_targets = {
        "Ending": "Ending_Movie.webm",
        "water02_dan": "Hot_Spring_Loop.webm",
    }
    extracted_videos = []
    for vobj in videos:
        vd = vobj.read()
        if vd.m_Name not in video_targets:
            continue
        res = vd.m_ExternalResources
        src_file = DATA_DIR / res.m_Source
        out_file = ASSETS_VIDEO / video_targets[vd.m_Name]
        with src_file.open("rb") as f:
            f.seek(res.m_Offset)
            data = f.read(res.m_Size)
        out_file.write_bytes(data)
        pr = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration,format_name:stream=codec_name,width,height", "-of", "json", str(out_file)],
            capture_output=True, text=True, check=False,
        )
        extracted_videos.append((out_file.name, len(data), pr.stdout.strip().replace("\n", " ")))
        print(f"  {out_file.name}: {len(data):,} B | ffprobe rc={pr.returncode} | {pr.stdout.strip()[:200]}")

    # === 4. Steam 1793250 _game icons ONLY ===
    print("\n=== [4/4] Fetching Steam 1793250 _game icons ===")
    THUMBS_GAME.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(STEAM_ICON_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        icon_bytes = resp.read()
    icon_img = Image.open(io.BytesIO(icon_bytes)).convert("RGB")
    for icon_name in ("takemedungeon.png", "takemedungeon-cg.png", "takemedungeon-video.png"):
        out_ic = THUMBS_GAME / icon_name
        icon_img.save(out_ic, "PNG")
        print(f"  {out_ic.name}: {icon_img.size} ({out_ic.stat().st_size:,} B)")

    print("\nDONE! Spine rigs:", len(exported_rigs), "| CGs/BGs:", len(cg_tasks), "| Videos:", len(extracted_videos))


if __name__ == "__main__":
    main()
