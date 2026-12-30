#!/usr/bin/env python3
"""
Extract Spine 4.3.23 rigs from *Kaiju Princess: Super Survivor Showdown* (KPSSS)
into /root/spine-viewer/assets/kaijuprincess-sss/ (78 models total, NO per-model
thumbnails) plus:
  - public/thumbs/_game/kaijuprincess-sss.png (256x256 game icon)
  - data/kaijuprincess-sss-names.json
  - data/kaijuprincess-sss-family.json

Handles EBX1 repeating-XOR encrypted Addressables bundles and resolves atlas
textures strictly via Material._MainTex path_id (avoids 912x512 CG previews
in r18_assets_all.bundle that share m_Name with 8192x8192 atlas pages).

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess-sss/extract.py
"""

import sys

# Avoid UnityPyBoost SIGSEGV on Python 3.14 before importing UnityPy.
sys.modules["UnityPy.UnityPyBoost"] = None

import io
import json
import os
import re
import shutil
import struct
import urllib.request
from pathlib import Path

from PIL import Image
import UnityPy

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = REPO_ROOT / "assets" / "kaijuprincess-sss"
ICON_PATH = REPO_ROOT / "public" / "thumbs" / "_game" / "kaijuprincess-sss.png"
NAMES_PATH = REPO_ROOT / "data" / "kaijuprincess-sss-names.json"
FAMILY_PATH = REPO_ROOT / "data" / "kaijuprincess-sss-family.json"

DEFAULT_BASE = Path(
    "/srv/spine-assets/kaijuprincess-survivor/extracted/Kaiju Princess SSS"
)
EBX_KEY = b"NeverGonnaGiveYouUp"
STEAM_APP_ID = 4234750

CHAR_NAMES = {
    "PC000": "Xao",
    "PC001": "Daigneux",
    "PC002": "Poochi Q",
    "PC003": "Type-V",
    "PC004": "Nyan",
    "PC005": "Yagi",
    "PC006": "Helena",
}

SPECIAL_NAMES = {
    "MyClone": ("My Clone", "Boss / Special", "special"),
    "CatDrones": ("Cat Drones", "Companion / Drone", "special"),
    "CatShop": ("Cat Shop", "NPC / Shop", "special"),
    "IceCreamMS": ("Ice Cream Monster", "Boss / Special", "special"),
    "MSFactory_MS": ("Monster Factory Boss", "Boss / Special", "special"),
    "Warship": ("Warship", "Boss / Vehicle", "special"),
    "WolfHead": ("Wolf Head", "Boss / Special", "special"),
    "KV_BG": ("Key Visual Background", "Key Visual", "bg"),
}

SUMMON_LABELS = {
    "PC000-A": "Summon A",
    "PC000-B": "Summon B",
    "PC000-C": "Summon C",
    "PC000-D": "Summon D",
    "PC001-A": "Summon A",
    "PC002-A": "Summon A",
    "PC004-A": "Summon A",
    "PC004-B_pic": "Special Art",
}

R18_SKELS = None  # take all 17 in r18_assets_all.bundle
SKELETON_ALLOW = {
    "PC000_Portrait", "PC001_Portrait", "PC002_Portrait", "PC003_Portrait",
    "PC004_Portrait", "PC005_Portrait", "PC006_Portrait",
    "PC000", "PC001", "PC002", "PC005", "PC006",
    "PC004-B_pic",
}
DATAGROUP_ALLOW = {"PC003", "PC004"}
PREFABGROUP_ALLOW = {
    "PC000-A", "PC000-B", "PC000-C", "PC000-D",
    "PC001-A", "PC002-A", "PC004-A",
    "MyClone", "CatDrones", "CatShop", "IceCreamMS",
    "MSFactory_MS", "Warship", "WolfHead",
}
ENEMY_SKIP = {"MSXXX_WIP"}


def xor_fast(data: bytes, key: bytes) -> bytes:
    out = bytearray(len(data))
    rep = key * 4096
    rlen = len(rep)
    k_int = int.from_bytes(rep, "little")
    pos = 0
    n = len(data)
    while pos + rlen <= n:
        chunk = int.from_bytes(data[pos : pos + rlen], "little") ^ k_int
        out[pos : pos + rlen] = chunk.to_bytes(rlen, "little")
        pos += rlen
    if pos < n:
        rem = n - pos
        chunk = int.from_bytes(data[pos:], "little") ^ int.from_bytes(rep[:rem], "little")
        out[pos:] = chunk.to_bytes(rem, "little")
    return bytes(out)


def load_bundle(path: Path):
    raw = path.read_bytes()
    if raw[:4] == b"EBX1":
        orig_len = struct.unpack_from("<Q", raw, 5)[0]
        dec = xor_fast(raw[13 : 13 + orig_len], EBX_KEY)
        return UnityPy.load(dec)
    return UnityPy.load(raw)


def find_bundle(aa_dir: Path, prefix: str) -> Path:
    matches = sorted(p for p in aa_dir.iterdir() if p.name.startswith(prefix) and p.suffix == ".bundle")
    if not matches:
        raise FileNotFoundError(f"Bundle starting with {prefix!r} not found in {aa_dir}")
    return matches[0]


def raw_text_bytes(d) -> bytes:
    s = d.m_Script
    if isinstance(s, str):
        return s.encode("utf-8", errors="surrogateescape")
    return bytes(s)


def parse_atlas_pages(atlas_text: str) -> list[str]:
    pages = []
    lines = atlas_text.splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s:
            continue
        if s.lower().endswith((".png", ".jpg", ".webp")) and ":" not in s:
            # Verify header line (followed by size:)
            for j in range(i + 1, min(i + 4, len(lines))):
                if lines[j].strip().startswith("size:"):
                    pages.append(s)
                    break
    return pages


def save_tex_png(tex_obj, out_path: Path):
    td = tex_obj.read()
    img = td.image
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    img.save(out_path, format="PNG")
    return img.size


def extract_from_bundle(bundle_path: Path, allow: set[str] | None, skip: set[str] | None, extracted: list[str]):
    print(f"Loading {bundle_path.name} ...", flush=True)
    env = load_bundle(bundle_path)
    by_pid = {o.path_id: o for o in env.objects}

    seen_stems = set()
    count = 0
    for o in env.objects:
        if o.type.name != "MonoBehaviour":
            continue
        try:
            t = o.read_typetree()
        except Exception:
            continue
        if "skeletonJSON" not in t or "atlasAssets" not in t:
            continue

        sj_pid = t["skeletonJSON"].get("m_PathID")
        sj_obj = by_pid.get(sj_pid)
        if not sj_obj:
            continue
        sj_data = sj_obj.read()
        skel_name = sj_data.m_Name
        stem = skel_name[:-5] if skel_name.endswith(".skel") else skel_name
        if allow is not None and stem not in allow:
            continue
        if skip is not None and stem in skip:
            continue
        if stem in seen_stems:
            continue
        seen_stems.add(stem)

        atlas_assets = t.get("atlasAssets") or []
        if not atlas_assets:
            raise RuntimeError(f"{bundle_path.name}/{stem}: missing atlasAssets")

        model_dir = OUT_DIR / stem
        if model_dir.exists():
            shutil.rmtree(model_dir)
        model_dir.mkdir(parents=True, exist_ok=True)

        # Write .skel
        skel_bytes = raw_text_bytes(sj_data)
        (model_dir / f"{stem}.skel").write_bytes(skel_bytes)

        # Collect atlas text(s) & resolved Texture2D objects via Material._MainTex path_id
        for a_idx, aa_ref in enumerate(atlas_assets):
            ao = by_pid.get(aa_ref.get("m_PathID"))
            if not ao:
                raise RuntimeError(f"{stem}: missing atlasAsset path_id={aa_ref.get('m_PathID')}")
            at = ao.read_typetree()
            af_obj = by_pid.get(at.get("atlasFile", {}).get("m_PathID"))
            if not af_obj:
                raise RuntimeError(f"{stem}: missing atlasFile")
            af_data = af_obj.read()
            atlas_bytes = raw_text_bytes(af_data)
            atlas_text = atlas_bytes.decode("utf-8", errors="replace")
            page_names = parse_atlas_pages(atlas_text)
            if not page_names:
                raise RuntimeError(f"{stem}: no pages found in atlas {af_data.m_Name}")

            atlas_out_name = af_data.m_Name
            if not atlas_out_name.endswith(".atlas"):
                atlas_out_name = f"{stem}.atlas" if a_idx == 0 else f"{stem}_{a_idx}.atlas"
            (model_dir / atlas_out_name).write_bytes(atlas_bytes)

            resolved_tex = {}
            resolved_order = []
            for mp in at.get("materials") or []:
                mo = by_pid.get(mp.get("m_PathID"))
                if not mo:
                    continue
                md = mo.read()
                for _tn, te in md.m_SavedProperties.m_TexEnvs:
                    tp = te.m_Texture.path_id
                    if tp and tp in by_pid:
                        tobj = by_pid[tp]
                        if tobj.type.name == "Texture2D":
                            tname = tobj.read().m_Name
                            resolved_tex[tname] = tobj
                            if tname not in resolved_order:
                                resolved_order.append(tname)

            if not resolved_order:
                raise RuntimeError(f"{stem}: no Texture2D resolved via Material._MainTex")

            for p_idx, pname in enumerate(page_names):
                pstem = pname.rsplit(".", 1)[0]
                tobj = resolved_tex.get(pstem)
                if tobj is None and len(resolved_order) == len(page_names):
                    tobj = resolved_tex[resolved_order[p_idx]]
                if tobj is None and len(resolved_order) == 1:
                    tobj = resolved_tex[resolved_order[0]]
                if tobj is None:
                    raise RuntimeError(
                        f"{stem}: could not map atlas page {pname!r} in {resolved_order}"
                    )
                sz = save_tex_png(tobj, model_dir / pname)
                if p_idx == 0:
                    first_sz = sz

        extracted.append(stem)
        count += 1
        print(f"  OK {stem:22s} skel={len(skel_bytes):7d}B  tex={first_sz[0]}x{first_sz[1]}", flush=True)
    print(f"  -> extracted {count} models from {bundle_path.name}", flush=True)


def extract_sharedassets0(sa0_path: Path, extracted: list[str]):
    print(f"Loading {sa0_path.name} ...", flush=True)
    env = UnityPy.load(str(sa0_path))
    texts = {}
    texs = {}
    for o in env.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            if d.m_Name.endswith((".skel", ".atlas")):
                texts[d.m_Name] = raw_text_bytes(d)
        elif o.type.name == "Texture2D":
            d = o.read()
            if d.m_Name in ("G00", "KV_BG", "Steam_Library_Logo_English"):
                texs[d.m_Name] = o

    # G00..G06 share G00.atlas + G00.png
    g_targets = [f"G0{i}" for i in range(7)]
    for stem in g_targets:
        sk_name = f"{stem}.skel"
        if sk_name not in texts:
            raise RuntimeError(f"Missing {sk_name} in sharedassets0.assets")
        mdir = OUT_DIR / stem
        if mdir.exists():
            shutil.rmtree(mdir)
        mdir.mkdir(parents=True, exist_ok=True)
        (mdir / sk_name).write_bytes(texts[sk_name])
        (mdir / "G00.atlas").write_bytes(texts["G00.atlas"])
        sz = save_tex_png(texs["G00"], mdir / "G00.png")
        extracted.append(stem)
        print(f"  OK {stem:22s} skel={len(texts[sk_name]):7d}B  tex={sz[0]}x{sz[1]}", flush=True)

    # KV_BG
    mdir = OUT_DIR / "KV_BG"
    if mdir.exists():
        shutil.rmtree(mdir)
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "KV_BG.skel").write_bytes(texts["KV_BG.skel"])
    (mdir / "KV_BG.atlas").write_bytes(texts["KV_BG.atlas"])
    sz = save_tex_png(texs["KV_BG"], mdir / "KV_BG.png")
    extracted.append("KV_BG")
    print(f"  OK {'KV_BG':22s} skel={len(texts['KV_BG.skel']):7d}B  tex={sz[0]}x{sz[1]}", flush=True)

    return texs.get("Steam_Library_Logo_English"), texs.get("G00")


def center_crop_square(img: Image.Image, size: int = 256) -> Image.Image:
    img = img.convert("RGB")
    w, h = img.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    return img.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)


def fetch_game_icon(fallback_logo_obj, fallback_g00_obj):
    ICON_PATH.parent.mkdir(parents=True, exist_ok=True)
    urls = [
        f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{STEAM_APP_ID}/library_600x900.jpg",
        f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{STEAM_APP_ID}/header.jpg",
        f"https://cdn.cloudflare.steamstatic.com/steam/apps/{STEAM_APP_ID}/header.jpg",
    ]
    # Also try Steam store API for exact header_image URL
    try:
        req = urllib.request.Request(
            f"https://store.steampowered.com/api/appdetails?appids={STEAM_APP_ID}",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            info = json.loads(resp.read().decode("utf-8", "ignore"))
            hdr = (((info.get(str(STEAM_APP_ID)) or {}).get("data")) or {}).get("header_image")
            if hdr:
                urls.insert(0, hdr)
    except Exception as e:
        print(f"  [icon] Steam API skipped: {e}", flush=True)

    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read()
            if len(data) < 2000:
                continue
            img = Image.open(io.BytesIO(data))
            out = center_crop_square(img, 256)
            out.save(ICON_PATH, format="PNG")
            print(f"  [icon] Saved {ICON_PATH} from {url} ({ICON_PATH.stat().st_size} B)", flush=True)
            return
        except Exception as e:
            print(f"  [icon] Failed {url}: {e}", flush=True)

    # Fallback to extracted Steam_Library_Logo_English or G00
    for fb_label, fb_obj in (("Steam_Library_Logo_English", fallback_logo_obj), ("G00", fallback_g00_obj)):
        if fb_obj is None:
            continue
        img = fb_obj.read().image
        out = center_crop_square(img, 256)
        out.save(ICON_PATH, format="PNG")
        print(f"  [icon] Saved {ICON_PATH} from fallback {fb_label} ({ICON_PATH.stat().st_size} B)", flush=True)
        return
    raise RuntimeError("Could not create game icon from Steam or fallback textures")


def build_names_and_families(extracted: list[str]):
    ext_set = set(extracted)
    names = {}
    families = []

    for i in range(7):
        pc = f"PC00{i}"
        cname = CHAR_NAMES[pc]
        kv = f"G0{i}"
        members = []

        def add_member(stem: str, label: str, kind: str):
            if stem not in ext_set:
                return
            names[stem] = {
                "name": f"{cname} — {label}",
                "character": cname,
                "skin": label,
                "kind": kind,
                "source": "kaijuprincess-sss",
            }
            members.append({"id": f"kaijuprincess-sss/{stem}", "label": label})

        add_member(f"{pc}_Portrait", "Portrait", "portrait")
        add_member(kv, "Key Visual", "kv")
        add_member(f"{pc}_Broken", "Broken Armor (R18)", "broken")
        add_member(f"{pc}_HCG_A", "HCG 1 (R18)", "hcg")
        add_member(f"{pc}_HCG_B", "HCG 2 (R18)", "hcg")
        add_member(pc, "SD Sprite", "sd")
        for s_stem, s_label in SUMMON_LABELS.items():
            if s_stem.startswith(f"{pc}-"):
                add_member(s_stem, s_label, "summon")

        if members:
            families.append({
                "root": f"kaijuprincess-sss/{pc}_Portrait",
                "members": members,
            })

    # Monsters MS000..MS023
    ms_members = []
    for i in range(24):
        stem = f"MS{i:03d}"
        if stem not in ext_set:
            continue
        label = f"Monster #{i:02d}"
        names[stem] = {
            "name": label,
            "character": "Monsters",
            "skin": label,
            "kind": "enemy",
            "source": "kaijuprincess-sss",
        }
        ms_members.append({"id": f"kaijuprincess-sss/{stem}", "label": f"#{i:02d}"})
    if ms_members:
        families.append({
            "root": ms_members[0]["id"],
            "members": ms_members,
        })

    # Specials & KV_BG
    for stem, (label, group, kind) in SPECIAL_NAMES.items():
        if stem not in ext_set:
            continue
        names[stem] = {
            "name": label,
            "character": group,
            "skin": label,
            "kind": kind,
            "source": "kaijuprincess-sss",
        }

    # Ensure every extracted model has a name entry
    missing = ext_set - set(names.keys())
    assert not missing, f"Unnamed extracted models: {sorted(missing)}"

    NAMES_PATH.write_text(json.dumps(names, ensure_ascii=False, indent=2), encoding="utf-8")
    FAMILY_PATH.write_text(json.dumps({"families": families}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {NAMES_PATH} ({len(names)} entries) and {FAMILY_PATH} ({len(families)} families)", flush=True)


def main():
    aa_dir = DEFAULT_BASE / "KPSSS_Data" / "StreamingAssets" / "aa" / "StandaloneWindows64"
    sa0_path = DEFAULT_BASE / "KPSSS_Data" / "sharedassets0.assets"
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    extracted: list[str] = []
    extract_from_bundle(aa_dir / "r18_assets_all.bundle", R18_SKELS, None, extracted)
    extract_from_bundle(find_bundle(aa_dir, "skeleton_assets_all"), SKELETON_ALLOW, None, extracted)
    extract_from_bundle(find_bundle(aa_dir, "datagroup_assets_all"), DATAGROUP_ALLOW, None, extracted)
    extract_from_bundle(find_bundle(aa_dir, "prefabgroup_assets_all"), PREFABGROUP_ALLOW, None, extracted)
    extract_from_bundle(find_bundle(aa_dir, "enemyspinegroup_assets_all"), None, ENEMY_SKIP, extracted)
    logo_obj, g00_obj = extract_sharedassets0(sa0_path, extracted)

    print(f"\nTotal extracted models: {len(extracted)}", flush=True)
    assert len(extracted) == 78, f"Expected 78 models, got {len(extracted)}: {sorted(extracted)}"
    assert len(set(extracted)) == 78, "Duplicate model stems extracted!"

    fetch_game_icon(logo_obj, g00_obj)
    build_names_and_families(extracted)

    # Confirm NO per-model thumbs dir was created
    bad_thumbs = REPO_ROOT / "public" / "thumbs" / "kaijuprincess-sss"
    assert not bad_thumbs.exists(), f"Unexpected per-model thumbs dir: {bad_thumbs}"
    print("DONE!", flush=True)


if __name__ == "__main__":
    main()
