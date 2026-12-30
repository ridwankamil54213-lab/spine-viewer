#!/usr/bin/env python3
"""
Extract Spine 4.1.17 assets from *The Arrogant Kaiju Princess and The Detective Servant*
(Unity 2019.4.13f1, Mono) into spine-viewer:

  - assets/kaijuprincess/<folder>/         (42 character / H-Mode / HCG / SD Spine 4.1.17 models)
  - data/kaijuprincess-names.json
  - data/kaijuprincess-family.json
  - public/thumbs/_game/kaijuprincess.png  (Steam AppID 2291680)

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess/extract.py \
      --source "/srv/spine-assets/kaijuprincess/extracted/[Kimochi] The Arrogant Kaiju Princess and The Detective Servant/The Detective Servant_Data"
"""

import sys

# Work around UnityPyBoost.abi3.so SIGSEGV on Python 3.14 before importing UnityPy.
sys.modules["UnityPy.UnityPyBoost"] = None

import argparse
import collections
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
ASSETS_DIR = REPO_ROOT / "assets" / "kaijuprincess"
DATA_DIR = REPO_ROOT / "data"
GAME_ICON_PATH = REPO_ROOT / "public" / "thumbs" / "_game" / "kaijuprincess.png"

DEFAULT_SOURCE = (
    "/srv/spine-assets/kaijuprincess/extracted/"
    "[Kimochi] The Arrogant Kaiju Princess and The Detective Servant/"
    "The Detective Servant_Data"
)
STEAM_HEADER_URL = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/2291680/header.jpg"

# (folder_name, skel_name, expected_rpath, character, skin_label, kind)
TARGETS = [
    # Daigneux (19)
    ("L_Daigneux", "L_Daigneux", "spine2/test_01/l_daigneux", "Daigneux", "Standing Portrait", "portrait"),
    ("M_Daigneux", "M_Daigneux", "", "Daigneux", "Main Interactive", "interactive"),
    ("Daigneux_Serve", "Daigneux_Serve", "spine2/servespine/daigneux_serve", "Daigneux", "Servant Mode", "serve"),
    ("Footjob", "Footjob", "spine2/serve_footjob/footjob", "Daigneux", "Footjob Serve", "serve"),
    ("Daigneux_s", "Daigneux_s", "spine2/sd_girl/daigneux_s", "Daigneux", "Chibi SD", "sd"),
    ("H1_Daigneux", "H1_Daigneux", "spine2/hmodespine/cowgirl/h1_daigneux", "Daigneux", "H-Mode: Cowgirl", "hmode"),
    ("H2_Daigneux", "H2_Daigneux", "spine2/hmodespine/normal/h2_daigneux", "Daigneux", "H-Mode: Missionary", "hmode"),
    ("H3_Daigneux", "H3_Daigneux", "spine2/hmodespine/doggystyle/h3_daigneux", "Daigneux", "H-Mode: Doggystyle", "hmode"),
    ("B_Cut", "B_Cut", "spine2/hmodespine/spread/cut/b_cut", "Daigneux", "H-Mode Cut-in (Missionary)", "hmode"),
    ("B_Cut_B", "B_Cut_B", "spine2/hmodespine/doggystylespread/b_cut_b", "Daigneux", "H-Mode Cut-in (Doggystyle)", "hmode"),
    ("Kiss_Cut", "Kiss_Cut", "spine2/hmodespine/spread/kiss/kiss_cut", "Daigneux", "H-Mode Cut-in (Kiss)", "hmode"),
    ("Paizuri", "Paizuri", "spine2/hmodespine/spread/nipplejob/paizuri", "Daigneux", "H-Mode Cut-in (Paizuri)", "hmode"),
    ("U_Uterus", "U_Uterus", "spine2/hmodespine/spread/xray/u_uterus", "Daigneux", "H-Mode X-Ray", "hmode"),
    ("Daigneux_Ninja_HCG", "Daigneux_Ninja_HCG", "spine2/hcgspine/hcg_30/daigneux_ninja_hcg", "Daigneux", "Ninja (HCG)", "hcg"),
    ("HCG_Daigneux_Army", "HCG_Daigneux_Army", "spine2/hcgspine/hcg_31/hcg_daigneux_army", "Daigneux", "Army (HCG)", "hcg"),
    ("Daigneux_Elf_HCG", "Daigneux_Elf_HCG", "spine2/hcgspine/hcg_32/daigneux_elf_hcg", "Daigneux", "Elf (HCG)", "hcg"),
    ("HCG_Daigneux_Cheongsam", "HCG_Daigneux_Cheongsam", "spine2/hcgspine/hcg_33/hcg_daigneux_cheongsam", "Daigneux", "Cheongsam (HCG)", "hcg"),
    ("HCG_Daigneux_Orc", "HCG_Daigneux_Orc", "spine2/hcgspine/hcg_34/hcg_daigneux_orc", "Daigneux", "Orc (HCG)", "hcg"),
    ("Daigneux_Sub_HCG", "Daigneux_Sub_HCG", "spine2/hcgspine/hcg_35/daigneux_sub_hcg", "Daigneux", "Succubus (HCG)", "hcg"),
    # Supporting heroines (12)
    ("Hana", "Hana", "spine2/test_02/hana", "Hana", "Portrait", "portrait"),
    ("HCG_Hana", "HCG_Hana", "spine2/hcgspine/hcg_12/hcg_hana", "Hana", "HCG", "hcg"),
    ("HelenaC", "HelenaC", "spine2/test_04/helenac", "Helena", "Portrait", "portrait"),
    ("Helena_HCG", "Helena_HCG", "spine2/hcgspine/hcg_13/helena_hcg", "Helena", "HCG", "hcg"),
    ("ManakaC", "ManakaC", "spine2/test_03/manakac", "Monaka", "Portrait", "portrait"),
    ("Monaka_HCG", "Monaka_HCG", "spine2/hcgspine/hcg_14/monaka_hcg", "Monaka", "HCG", "hcg"),
    ("Aries_C", "Aries_C", "spine2/test_06/aries_c", "Iris", "Portrait", "portrait"),
    ("Iris_HCG_01", "Iris_HCG_01", "spine2/hcgspine/hcg_15/iris_hcg_01", "Iris", "HCG", "hcg"),
    ("Mico", "Mico", "spine2/test_07/mico", "Miko", "Portrait", "portrait"),
    ("Miko_HCG", "Miko_HCG", "spine2/hcgspine/hcg_16/miko_hcg", "Miko", "HCG", "hcg"),
    ("Flora", "Flora", "spine2/test_08/flora", "Flora", "Portrait", "portrait"),
    ("Flora_SpineEXP", "Flora_SpineEXP", "spine2/hcgspine/hcg_17/flora_spineexp", "Flora", "HCG", "hcg"),
    # Detective Servant (2)
    ("ManC", "ManC", "spine2/boycharacter/manc", "Detective Servant", "Portrait", "portrait"),
    ("Man_s", "Man_s", "spine2/sd_boy/man_s", "Detective Servant", "Chibi SD", "sd"),
    # Monster (2)
    ("Monster_s_Create", "Monster_s", "spine2/createspine/monster_s", "Monster", "Create SD", "sd"),
    ("Monster_s", "Monster_s", "", "Monster", "Field SD", "sd"),
    # Standalone SD units (7)
    ("Trader_s_ESP", "Trader_s_ESP", "spine2/shopspine/trader_s_esp", "Shop Trader", "SD", "sd"),
    ("Army_s", "Army_s", "", "Army", "SD", "sd"),
    ("Elf_s", "Elf_s", "", "Elf", "SD", "sd"),
    ("Ninja_s", "Ninja_s", "", "Ninja", "SD", "sd"),
    ("Orc_s", "Orc_s", "", "Orc", "SD", "sd"),
    ("Spear_s", "Spear_s", "", "Spearman", "SD", "sd"),
    ("Succubus_s", "Succubus_s", "", "Succubus", "SD", "sd"),
]

FAMILY_ROOTS = [
    ("Daigneux", "kaijuprincess/L_Daigneux"),
    ("Hana", "kaijuprincess/Hana"),
    ("Helena", "kaijuprincess/HelenaC"),
    ("Monaka", "kaijuprincess/ManakaC"),
    ("Iris", "kaijuprincess/Aries_C"),
    ("Miko", "kaijuprincess/Mico"),
    ("Flora", "kaijuprincess/Flora"),
    ("Detective Servant", "kaijuprincess/ManC"),
    ("Monster", "kaijuprincess/Monster_s_Create"),
]


def parse_atlas_pages_and_regions(text: str):
    """Parse Spine 4.x / 3.x atlas into pages (with declared size) and regions."""
    pages = []
    regions = []
    cur_page = None
    cur_region = None

    def flush_region():
        nonlocal cur_region
        if cur_region and cur_page:
            regions.append(cur_region)
        cur_region = None

    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        s = raw_line.strip()
        i += 1
        if not s:
            flush_region()
            cur_page = None
            continue
        if cur_page is None:
            # Page header line
            if re.search(r"\.(png|jpg|jpeg|webp|tga)$", s, re.I):
                cur_page = {"name": s, "size": None}
                pages.append(cur_page)
            continue
        if ":" in s:
            k, v = s.split(":", 1)
            k = k.strip().lower()
            v = v.strip()
            if cur_region is None:
                if k == "size":
                    parts = [int(p.strip()) for p in v.split(",")]
                    if len(parts) == 2:
                        cur_page["size"] = (parts[0], parts[1])
            else:
                if k == "bounds":
                    parts = [int(p.strip()) for p in v.split(",")]
                    if len(parts) == 4:
                        cur_region["xy"] = (parts[0], parts[1])
                        cur_region["size"] = (parts[2], parts[3])
                elif k == "xy":
                    parts = [int(p.strip()) for p in v.split(",")]
                    if len(parts) == 2:
                        cur_region["xy"] = (parts[0], parts[1])
                elif k == "size":
                    parts = [int(p.strip()) for p in v.split(",")]
                    if len(parts) == 2:
                        cur_region["size"] = (parts[0], parts[1])
                elif k == "rotate":
                    cur_region["rotate"] = v.lower()
        else:
            flush_region()
            cur_region = {"page": cur_page["name"], "name": s, "xy": None, "size": None, "rotate": "false"}
    flush_region()
    return pages, regions


def download_steam_icon(out_path: Path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(STEAM_HEADER_URL, headers={"User-Agent": "spine-viewer/1.0"})
    raw = urllib.request.urlopen(req, timeout=20).read()
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    w, h = img.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    sq = img.crop((left, top, left + side, top + side)).resize((256, 256), Image.Resampling.LANCZOS)
    sq.save(out_path, "PNG")
    print(f"Saved game icon: {out_path} ({sq.size[0]}x{sq.size[1]})", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=DEFAULT_SOURCE)
    ap.add_argument("--skip-icon", action="store_true")
    args = ap.parse_args()

    data_dir = Path(args.source)
    asset_files = [
        str(data_dir / fn)
        for fn in ("globalgamemanagers", "globalgamemanagers.assets", "resources.assets",
                   "sharedassets0.assets", "sharedassets1.assets", "level0", "level1")
        if (data_dir / fn).exists()
    ]
    print(f"Loading {len(asset_files)} Unity assets files from {data_dir} ...", flush=True)
    env = UnityPy.load(*asset_files)

    by_key = {(o.assets_file.name, o.path_id): o for o in env.objects}

    def resolve_ext(src_file, file_id, path_id):
        if not path_id:
            return None
        if file_id == 0:
            return by_key.get((src_file.name, path_id))
        idx = file_id - 1
        if 0 <= idx < len(src_file.externals):
            return by_key.get((os.path.basename(src_file.externals[idx].path), path_id))
        return None

    rmap = {}
    for o in env.objects:
        if o.type.name == "ResourceManager":
            t = o.read_typetree()
            for item in t.get("m_Container", []):
                rpath, pptr = (item[0], item[1]) if isinstance(item, (list, tuple)) else (item.get("first", ""), item.get("second", {}))
                if isinstance(pptr, dict) and pptr.get("m_PathID"):
                    target = resolve_ext(o.assets_file, pptr.get("m_FileID", 0), pptr["m_PathID"])
                    if target:
                        rmap[(target.assets_file.name, target.path_id)] = rpath

    skels = []
    atlases = []
    tex_by_name = collections.defaultdict(list)

    for o in env.objects:
        tname = o.type.name
        if tname == "Texture2D":
            d = o.read()
            key = (o.assets_file.name, o.path_id)
            tex_by_name[d.m_Name].append({
                "obj": o, "data": d, "file": o.assets_file.name, "pid": o.path_id,
                "name": d.m_Name, "w": d.m_Width, "h": d.m_Height, "rpath": rmap.get(key, ""),
            })
        elif tname == "TextAsset":
            d = o.read()
            raw = d.m_Script
            raw = raw.encode("utf-8", "surrogateescape") if isinstance(raw, str) else bytes(raw)
            key = (o.assets_file.name, o.path_id)
            rpath = rmap.get(key, "")
            head = raw.lstrip()[:200]
            if head.startswith(b"{") and b'"skeleton"' in raw[:4096] and (b'"bones"' in raw or b'"slots"' in raw):
                j = json.loads(raw.decode("utf-8", "ignore"))
                regions = set()
                for skin in (j.get("skins") or []):
                    for slot_map in (skin.get("attachments") or {}).values():
                        for aname, att in slot_map.items():
                            if att.get("type", "region") in ("region", "mesh"):
                                regions.add(att.get("path") or att.get("name") or aname)
                skels.append({
                    "file": o.assets_file.name, "pid": o.path_id, "name": d.m_Name,
                    "rpath": rpath, "raw": raw, "regions": regions,
                })
            else:
                txt = raw.decode("utf-8", "ignore")
                if ("size:" in txt[:1500] and "format:" in txt[:1500] and "filter:" in txt[:1500]) or d.m_Name.lower().endswith(".atlas"):
                    pages, regs = parse_atlas_pages_and_regions(txt)
                    atlases.append({
                        "file": o.assets_file.name, "pid": o.path_id, "name": d.m_Name,
                        "rpath": rpath, "text": txt, "pages": pages, "regions": regs,
                        "region_names": {r["name"] for r in regs},
                    })

    # Clean output dir
    if ASSETS_DIR.exists():
        shutil.rmtree(ASSETS_DIR)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    used_atlases = set()
    names_out = {}
    family_members = collections.defaultdict(list)
    missing_pages = 0
    region_mismatches = 0

    for folder, skel_name, expected_rpath, character, skin_label, kind in TARGETS:
        matches = [s for s in skels if s["name"] == skel_name and s["rpath"] == expected_rpath]
        if len(matches) != 1:
            raise RuntimeError(f"Expected 1 skeleton for {(folder, skel_name, expected_rpath)}, found {len(matches)}")
        sk = matches[0]
        sk_dir = os.path.dirname(sk["rpath"]) if sk["rpath"] else ""

        cands = [a for a in atlases if (a["file"], a["pid"]) not in used_atlases]

        def atlas_score(a):
            a_dir = os.path.dirname(a["rpath"]) if a["rpath"] else ""
            same_dir = 1 if (sk_dir and a_dir == sk_dir) else (1 if (not sk_dir and not a_dir) else 0)
            same_stem = 1 if a["name"].removesuffix(".atlas").lower() == skel_name.lower() else 0
            same_file = 1 if a["file"] == sk["file"] else 0
            overlap = len(sk["regions"] & a["region_names"])
            return (same_dir, same_stem, same_file, overlap)

        best_atlas = max(cands, key=atlas_score)
        used_atlases.add((best_atlas["file"], best_atlas["pid"]))

        overlap = len(sk["regions"] & best_atlas["region_names"])
        if overlap < len(sk["regions"]):
            region_mismatches += 1
            print(f"WARN region mismatch for {folder}: {overlap}/{len(sk['regions'])} (atlas={best_atlas['name']} rpath={best_atlas['rpath']})", flush=True)

        # Save skeleton, atlas, and pages
        model_dir = ASSETS_DIR / folder
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / f"{skel_name}.json").write_bytes(sk["raw"])
        atlas_fname = best_atlas["name"] if best_atlas["name"].endswith(".atlas") else f"{best_atlas['name']}.atlas"
        (model_dir / atlas_fname).write_text(best_atlas["text"], encoding="utf-8")

        a_dir = os.path.dirname(best_atlas["rpath"]) if best_atlas["rpath"] else ""
        for page in best_atlas["pages"]:
            pname = page["name"]
            tstem = os.path.splitext(pname)[0]
            psize = page["size"]
            cands_tex = tex_by_name.get(tstem, [])
            if not cands_tex:
                missing_pages += 1
                print(f"ERROR missing texture {pname} for {folder}", flush=True)
                continue

            def tex_score(t):
                t_dir = os.path.dirname(t["rpath"]) if t["rpath"] else ""
                same_dir = 1 if (a_dir and t_dir == a_dir) else (1 if (not a_dir and not t_dir) else 0)
                same_file = 1 if t["file"] == best_atlas["file"] else 0
                exact_size = 1 if (psize and (t["w"], t["h"]) == psize) else 0
                return (same_dir, exact_size, same_file)

            best_tex = max(cands_tex, key=tex_score)
            img = best_tex["data"].image
            img.save(model_dir / pname, "PNG")

        # Metadata
        names_out[folder] = {
            "name": f"{character} — {skin_label}",
            "character": character,
            "skin": skin_label,
            "kind": kind,
            "source": "kaijuprincess",
        }
        family_members[character].append({
            "id": f"kaijuprincess/{folder}",
            "label": skin_label,
        })

        print(f"OK {folder:24s} | reg={overlap}/{len(sk['regions']):3d} | pages={len(best_atlas['pages'])}", flush=True)

    # Write names & family JSON
    with open(DATA_DIR / "kaijuprincess-names.json", "w", encoding="utf-8") as f:
        json.dump(names_out, f, ensure_ascii=False, indent=2)
        f.write("\n")

    families = []
    for char_name, root_id in FAMILY_ROOTS:
        families.append({
            "root": root_id,
            "members": family_members[char_name],
        })
    with open(DATA_DIR / "kaijuprincess-family.json", "w", encoding="utf-8") as f:
        json.dump({"families": families}, f, ensure_ascii=False, indent=2)
        f.write("\n")

    if not args.skip_icon:
        download_steam_icon(GAME_ICON_PATH)

    print(
        f"\nDONE: {len(TARGETS)} models extracted, missing_pages={missing_pages}, "
        f"region_mismatches={region_mismatches}, families={len(families)}",
        flush=True,
    )
    if missing_pages > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
