#!/usr/bin/env python3
"""
Extract unique Spine 4.0 rigs, static CGs/backgrounds, clean EN metadata,
and Steam AppID 1732180 game icons from *Kaiju Princess* (v2.1, Unity
2020.3.49f1 Mono) into spine-viewer:

  - assets/kaijuprincess1/<folder>/         (20 unique Spine 4.0 rigs; PMA)
  - assets/kaijuprincess1-cg/<cat>/.../     (164 WebP CGs & BGs)
  - data/kaijuprincess1-names.json
  - data/kaijuprincess1-family.json
  - data/kaijuprincess1-cg-names.json
  - public/thumbs/_game/kaijuprincess1.png
  - public/thumbs/_game/kaijuprincess1-cg.png
  - /srv/spine-assets/kaijuprincess1/state.json

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess1/extract.py [--force]
"""
from __future__ import annotations

import sys

# Avoid UnityPyBoost SIGSEGV on Python 3.14 before importing UnityPy.
sys.modules["UnityPy.UnityPyBoost"] = None

import argparse
import collections
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import urllib.request
from pathlib import Path

import UnityPy
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
UNITY3D_PATH = Path(
    "/srv/spine-assets/kaijuprincess1/extracted/KaijuPrincess/KaijuPrincess_Data/data.unity3d"
)
SOURCE_ZIP = Path("/srv/spine-assets/kaijuprincess1/KaijuPrincess-2.1.zip")
OUT_SPINE = REPO_ROOT / "assets" / "kaijuprincess1"
OUT_CG = REPO_ROOT / "assets" / "kaijuprincess1-cg"
DATA_DIR = REPO_ROOT / "data"
ICON_MAIN = REPO_ROOT / "public" / "thumbs" / "_game" / "kaijuprincess1.png"
ICON_CG = REPO_ROOT / "public" / "thumbs" / "_game" / "kaijuprincess1-cg.png"
STATE_PATH = Path("/srv/spine-assets/kaijuprincess1/state.json")

STEAM_APP_ID = 1732180
STEAM_HEADER_URL = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{STEAM_APP_ID}/header.jpg"
EXPECTED_SHA256 = "19dc68426efebdf845b8c102ada77e06ac87d9dadf73c37ec108577c12fd27e0"
CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")

# (folder, rpath_no_or_with_ext, display_name, character, skin_label, kind)
TARGETS = [
    ("HCG_01", "spine/mp_hcg01/hcg_01", "Xao — H-Mode (Bed)", "Xao", "H-Mode (Bed)", "hmode"),
    ("Shower_Normal", "spine/dlc/front/shower_normal.skel", "Xao — Bath Mode (Front)", "Xao", "Bath Mode (Front)", "hmode"),
    ("Shower_Back", "spine/dlc/back/shower_back.skel", "Xao — Bath Mode (Back)", "Xao", "Bath Mode (Back)", "hmode"),
    ("Shower_BackBreast", "spine/dlc/backbreast/shower_backbreast.skel", "Xao — Bath Cut-in (Back Chest)", "Xao", "Bath Cut-in (Back Chest)", "hcg"),
    ("Shower_Spread_Breast", "spine/dlc/spread_breast/shower_spread_breast.skel", "Xao — Bath Cut-in (Paizuri)", "Xao", "Bath Cut-in (Paizuri)", "hcg"),
    ("Shower_Spread_Face", "spine/dlc/spread_face/shower_spread_face.skel", "Xao — Bath Cut-in (Face & Blowjob)", "Xao", "Bath Cut-in (Face & Blowjob)", "hcg"),
    ("Shower_Spread_Foot", "spine/dlc/spread_foot/shower_spread_foot.skel", "Xao — Bath Cut-in (Footjob)", "Xao", "Bath Cut-in (Footjob)", "hcg"),
    ("Shower_Cut_JJ", "spine/dlc/spread_cut_jj/cut_jj.skel", "Xao — Bath Cut-in (Insertion)", "Xao", "Bath Cut-in (Insertion)", "hcg"),
    ("Q_Shower_F", "spine/dlc/wash_front/q_shower_f.skel", "Xao — Bath Chibi (Front)", "Xao", "Bath Chibi (Front)", "sd"),
    ("Q_Shower_B", "spine/dlc/wash_back/q_shower_b.skel", "Xao — Bath Chibi (Back)", "Xao", "Bath Chibi (Back)", "sd"),
    ("Cut_Oppai", "spine/cut_oppai/cut_oppai", "Xao — H-Mode Cut-in (Chest)", "Xao", "H-Mode Cut-in (Chest)", "hcg"),
    ("Cut_Hip", "spine/cut_hip/cut_hip", "Xao — H-Mode Cut-in (Pussy)", "Xao", "H-Mode Cut-in (Pussy)", "hcg"),
    ("Cut_JJ", "spine/cut_jj/cut_jj", "Xao — H-Mode Cut-in (Insertion)", "Xao", "H-Mode Cut-in (Insertion)", "hcg"),
    ("MP_stand", "spine/mp_stand/mp_stand", "Xao — Standing Portrait", "Xao", "Standing Portrait", "portrait"),
    ("MP_IA", "spine/mp_ia/mp_ia", "Xao — Room Interactive", "Xao", "Room Interactive", "interactive"),
    ("MP_main", "spine/mp_main/mp_main", "Xao — Main Lobby", "Xao", "Main Lobby", "portrait"),
    ("Attack_show_1", "spine/attack_show_1s/attack_show_1", "Xao — Kaiju Attack Cut-in 1", "Xao", "Kaiju Attack Cut-in 1", "attack"),
    ("Attack_show_2", "spine/attack_show_2s/attack_show_2", "Xao — Kaiju Attack Cut-in 2", "Xao", "Kaiju Attack Cut-in 2", "attack"),
    ("ED_Xao", "spine/dlc/xao_walk/ed_xao.skel", "Xao — Chibi SD", "Xao", "Chibi SD", "sd"),
    ("ED_me", "spine/ed_me/ed_me", "Protagonist — Chibi SD", "Protagonist", "Chibi SD", "sd"),
]

DEFAULT_OVERRIDES = {
    "MP_stand": {
        "defaultSkin": "101",
        "defaultHideSlots": [f"Face_{i:02d}" for i in range(2, 11)],
    },
    "MP_IA": {
        "defaultSkin": "100",
        "defaultHideSlots": [f"face_{i}" for i in range(2, 9)],
    },
    "Shower_BackBreast": {
        "defaultHideSlots": [
            "Semen_Oppai_R_S_Sd", "Semen_Oppai_R_S", "Semen_Oppai_R_B_Sd", "Semen_Oppai_R_B",
            "Semen_Oppai_L_S_Sd", "Semen_Oppai_L_S", "Semen_Oppai_L_B_Sd", "Semen_Oppai_L_B",
        ],
    },
    "ED_Xao": {
        "defaultHideSlots": ["EyeCloseL", "EyeCloseR", "Mouthopen", "Smile", "Blush"],
    },
}

EVENT_FALLBACK_TITLES = {
    "end": "Ending",
    "badend": "Bad Ending",
    "turn_2": "Story Event (Day 2)",
    "turn_6": "Story Event (Day 6)",
}


def raw_bytes(script) -> bytes:
    if isinstance(script, str):
        return script.encode("utf-8", errors="surrogateescape")
    return bytes(script)


def parse_atlas_pages(atlas_text: str) -> list[str]:
    pages = []
    prev_blank = True
    for raw_line in atlas_text.splitlines():
        s = raw_line.strip()
        if not s:
            prev_blank = True
            continue
        if prev_blank and ":" not in s and re.search(r"\.(png|jpg|jpeg|webp|tga)$", s, re.I):
            pages.append(s)
        prev_blank = False
    return pages


def parse_event_titles_en(text_assets: dict[str, bytes]) -> dict[str, str]:
    xml_raw = text_assets.get("localizationtext", b"")
    if not xml_raw:
        return {}
    xml_txt = xml_raw.decode("utf-16", errors="ignore")
    key_to_en: dict[str, str] = {}
    for m in re.finditer(r'<TextKey\s+name="(EventTitle_\d+)">(.*?)</TextKey>', xml_txt, re.S):
        key = m.group(1)
        body = m.group(2)
        em = re.search(r"<en>(.*?)</en>", body, re.S)
        if em:
            en = re.sub(r"\s+", " ", em.group(1)).strip()
            # Unescape basic XML entities
            en = (
                en.replace("&amp;", "&")
                .replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&quot;", '"')
                .replace("&#39;", "'")
            )
            key_to_en[key] = en

    group_to_title: dict[str, str] = {}
    ev_raw = text_assets.get("eventdatas", b"")
    if ev_raw:
        rows = list(csv.reader(io.StringIO(ev_raw.decode("utf-8-sig", errors="ignore"))))
        for r in rows[1:]:
            if len(r) < 3:
                continue
            prefab = r[0].strip().lower()
            title_key = r[2].strip()
            if prefab and title_key in key_to_en:
                group_to_title[prefab] = key_to_en[title_key]
    return group_to_title


def clean_en(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace("\u2014", "-").replace("\uff5e", "~")
    if CJK_RE.search(s):
        raise ValueError(f"CJK character leaked into EN string: {s!r}")
    return s


def download_steam_icons():
    req = urllib.request.Request(STEAM_HEADER_URL, headers={"User-Agent": "spine-viewer/1.0"})
    raw = urllib.request.urlopen(req, timeout=30).read()
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    w, h = img.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    sq = img.crop((left, top, left + side, top + side)).resize((256, 256), Image.Resampling.LANCZOS)
    for out_path in (ICON_MAIN, ICON_CG):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        sq.save(out_path, "PNG")
        print(f"Saved icon: {out_path} ({sq.size[0]}x{sq.size[1]}, {out_path.stat().st_size:,} B)")


def pretty_cg_title(cat: str, group: str, stem: str, event_titles: dict[str, str]) -> tuple[str, str]:
    num_m = re.search(r"(\d+)$", stem)
    idx_label = f" #{int(num_m.group(1)):02d}" if num_m else ""
    if cat == "hcg":
        base = event_titles.get(group.lower())
        if not base:
            base = group.replace("_", " ").title()
        return f"{base}{idx_label}", "hcg"
    if cat == "event":
        base = EVENT_FALLBACK_TITLES.get(group.lower(), group.replace("_", " ").title())
        return f"{base}{idx_label}" if num_m and group.lower() not in ("badend",) else base, "event-cg"
    # background
    if stem.lower().startswith("bg"):
        suffix = stem[2:].replace("_", "-")
        return f"Background {suffix}", "bg"
    return stem.replace("_", " ").title(), "bg"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-icon", action="store_true")
    args = ap.parse_args()

    print(f"Loading {UNITY3D_PATH} ...", flush=True)
    env = UnityPy.load(str(UNITY3D_PATH))
    by_key = {(o.assets_file.name, o.path_id): o for o in env.objects}

    def resolve_ext(sf, fid, pid):
        if not pid:
            return None
        if fid == 0:
            return by_key.get((sf.name, pid))
        idx = fid - 1
        if 0 <= idx < len(sf.externals):
            return by_key.get((os.path.basename(sf.externals[idx].path), pid))
        return None

    rmap: dict[tuple[str, int], str] = {}
    for o in env.objects:
        if o.type.name == "ResourceManager":
            tt = o.read_typetree()
            for item in tt.get("m_Container", []):
                rpath, pptr = (
                    (item[0], item[1])
                    if isinstance(item, (list, tuple))
                    else (item.get("first", ""), item.get("second", {}))
                )
                if isinstance(pptr, dict) and pptr.get("m_PathID"):
                    tgt = resolve_ext(o.assets_file, pptr.get("m_FileID", 0), pptr["m_PathID"])
                    if tgt:
                        rmap[(tgt.assets_file.name, tgt.path_id)] = rpath

    text_by_rpath: dict[str, tuple[str, bytes]] = {}
    tex_by_dir_name: dict[tuple[str, str], object] = {}
    cg_textures: list[tuple[str, str, object]] = []
    bg_textures: list[tuple[str, str, object]] = []

    for o in env.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            rp = rmap.get((o.assets_file.name, o.path_id), "")
            if rp:
                text_by_rpath[rp.lower()] = (d.m_Name, raw_bytes(d.m_Script))
        elif o.type.name == "Texture2D":
            d = o.read()
            rp = rmap.get((o.assets_file.name, o.path_id), "")
            rp_low = rp.lower()
            if rp_low.startswith("spine/"):
                tex_by_dir_name[(os.path.dirname(rp_low), d.m_Name.lower())] = d
            elif rp_low.startswith("cg/") and not rp_low.startswith("cg/thumbnail/"):
                cg_textures.append((rp, d.m_Name, d))
            elif rp_low.startswith("background/"):
                bg_textures.append((rp, d.m_Name, d))

    # --- 1. Extract 20 Spine 4.0 Rigs ---
    if args.force and OUT_SPINE.exists():
        shutil.rmtree(OUT_SPINE)
    OUT_SPINE.mkdir(parents=True, exist_ok=True)

    names_map = {}
    family_members = []
    total_spine_files = 0
    total_spine_bytes = 0

    for folder, skel_rp, display_name, character, skin_label, kind in TARGETS:
        skel_rp_low = skel_rp.lower()
        if skel_rp_low not in text_by_rpath:
            raise KeyError(f"Missing skeleton TextAsset: {skel_rp}")
        asset_name, skel_bytes = text_by_rpath[skel_rp_low]
        is_skel = skel_rp_low.endswith(".skel")
        dir_rp = os.path.dirname(skel_rp_low)

        # Find exact .atlas inside the same ResourceManager directory
        atlas_candidates = [
            (rp, nm, data)
            for rp, (nm, data) in text_by_rpath.items()
            if os.path.dirname(rp) == dir_rp and rp.endswith(".atlas")
        ]
        if len(atlas_candidates) != 1:
            raise RuntimeError(f"Expected 1 atlas in {dir_rp}, got {[x[0] for x in atlas_candidates]}")
        _atlas_rp, _atlas_name, atlas_bytes = atlas_candidates[0]
        atlas_text = atlas_bytes.decode("utf-8", errors="replace")
        pages = parse_atlas_pages(atlas_text)
        if not pages:
            raise RuntimeError(f"No atlas pages declared for {skel_rp}")

        stem = asset_name[:-5] if is_skel and asset_name.lower().endswith(".skel") else asset_name
        # Keep folder-safe unique stem matching .atlas reference
        dest_dir = OUT_SPINE / folder
        if dest_dir.exists() and args.force:
            shutil.rmtree(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)

        skel_out = dest_dir / f"{stem}.{'skel' if is_skel else 'json'}"
        atlas_out = dest_dir / f"{stem}.atlas"
        skel_out.write_bytes(skel_bytes)
        atlas_out.write_bytes(atlas_text.encode("utf-8"))
        total_spine_files += 2
        total_spine_bytes += skel_out.stat().st_size + atlas_out.stat().st_size

        for page_fn in pages:
            page_stem_low = Path(page_fn).stem.lower()
            tex = tex_by_dir_name.get((dir_rp, page_stem_low))
            if tex is None:
                raise KeyError(f"Missing atlas page {page_fn!r} in dir {dir_rp!r} for {folder}")
            img = tex.image.convert("RGBA")
            page_out = dest_dir / page_fn
            img.save(page_out, "PNG")
            if page_out.stat().st_size == 0:
                raise RuntimeError(f"Empty PNG written: {page_out}")
            total_spine_files += 1
            total_spine_bytes += page_out.stat().st_size

        clean_display = display_name.replace("\u2014", "—")
        if CJK_RE.search(clean_display.replace("—", "")):
            raise ValueError(f"CJK leaked in model name: {clean_display}")
        names_map[folder] = {
            "name": clean_display,
            "character": character,
            "skin": skin_label,
            "kind": kind,
            "source": "kaijuprincess1",
            **DEFAULT_OVERRIDES.get(folder, {}),
        }
        if character == "Xao":
            family_members.append({"id": f"kaijuprincess1/{folder}", "label": skin_label})
        print(
            f"  [spine] {folder:22s} | {skel_out.name:28s} | {len(pages):2d} pages | from {dir_rp}",
            flush=True,
        )

    # Order family with MP_stand first (canonical root)
    family_members.sort(key=lambda m: (0 if m["id"] == "kaijuprincess1/MP_stand" else 1))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "kaijuprincess1-names.json").write_text(
        json.dumps(names_map, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (DATA_DIR / "kaijuprincess1-family.json").write_text(
        json.dumps(
            {"families": [{"root": "kaijuprincess1/MP_stand", "members": family_members}]},
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    # --- 2. Extract 164 Static CGs & Backgrounds (WebP quality=92) ---
    text_raw_map = {rp: data for rp, (_nm, data) in text_by_rpath.items()}
    event_titles = parse_event_titles_en(text_raw_map)
    if args.force and OUT_CG.exists():
        shutil.rmtree(OUT_CG)
    OUT_CG.mkdir(parents=True, exist_ok=True)

    cg_names_map: dict[str, dict] = {}
    used_stems: set[str] = set()
    cg_count = 0
    cg_bytes = 0

    for rp, tex_name, tex_data in sorted(cg_textures, key=lambda x: x[0].lower()):
        parts = rp.split("/")
        group = parts[1] if len(parts) >= 3 else "misc"
        cat = "event" if group.lower() in ("end", "badend", "turn_2", "turn_6") else "hcg"
        stem = tex_name
        if stem.lower() in used_stems:
            stem = f"{group}_{stem}"
        used_stems.add(stem.lower())
        out_dir = OUT_CG / cat / group
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{stem}.webp"
        if args.force or not out_path.exists():
            tex_data.image.convert("RGB").save(out_path, "WEBP", quality=92, method=4)
        title, kind = pretty_cg_title(cat, group, tex_name, event_titles)
        cg_names_map[stem] = {"name": clean_en(title), "kind": kind}
        cg_count += 1
        cg_bytes += out_path.stat().st_size

    for rp, tex_name, tex_data in sorted(bg_textures, key=lambda x: x[0].lower()):
        stem = tex_name
        if stem.lower() in used_stems:
            stem = f"bg_{stem}"
        used_stems.add(stem.lower())
        out_dir = OUT_CG / "bg"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{stem}.webp"
        if args.force or not out_path.exists():
            tex_data.image.convert("RGB").save(out_path, "WEBP", quality=92, method=4)
        title, kind = pretty_cg_title("bg", "bg", tex_name, event_titles)
        cg_names_map[stem] = {"name": clean_en(title), "kind": kind}
        cg_count += 1
        cg_bytes += out_path.stat().st_size

    (DATA_DIR / "kaijuprincess1-cg-names.json").write_text(
        json.dumps(cg_names_map, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"Extracted CG gallery: {cg_count} WebP files ({cg_bytes:,} B)")

    # --- 3. Download Steam 1732180 _game Icons (NO per-model thumbnails) ---
    if not args.skip_icon:
        download_steam_icons()

    # --- 4. Write state.json manifest ---
    sha256 = EXPECTED_SHA256
    if SOURCE_ZIP.exists():
        h = hashlib.sha256()
        with open(SOURCE_ZIP, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        sha256 = h.hexdigest()
    state = {
        "game": "kaijuprincess1",
        "title": "Kaiju Princess",
        "version": "2.1",
        "steamAppId": STEAM_APP_ID,
        "unityVersion": "2020.3.49f1",
        "backend": "Mono",
        "spineRuntime": "4.0",
        "pmaDefault": True,
        "sourceZip": SOURCE_ZIP.name,
        "sourceSha256": sha256,
        "counts": {
            "spine": len(TARGETS),
            "spineFiles": total_spine_files,
            "spineBytes": total_spine_bytes,
            "cg": cg_count,
            "cgBytes": cg_bytes,
            "audio": 0,
        },
        "extractedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    print(f"Done! Spine={len(TARGETS)} ({total_spine_files} files, {total_spine_bytes:,} B), CG={cg_count} ({cg_bytes:,} B)")


if __name__ == "__main__":
    main()
