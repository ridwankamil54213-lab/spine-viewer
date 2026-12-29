#!/usr/bin/env python3
"""
Extract Peeping Office Worker / PeepingHG2 (Horny Doge, ver1.20, Unity 6000.2.7f2)
assets from an unpacked Windows build into spine-viewer:

  - assets/peepinghg2/<folder>/        (78 unique Spine 4.2.36 models)
  - assets/peepinghg2-video/*.mp4      (7 MP4 VideoClips)
  - data/peepinghg2-names.json
  - data/peepinghg2-family.json
  - data/peepinghg2-video-names.json
  - public/thumbs/peepinghg2/*.webp + _manifest.json
  - public/thumbs/peepinghg2-video/*.webp + _manifest.json
  - public/thumbs/_game/peepinghg2.png + peepinghg2-video.png

Usage:
  /srv/venv-spine/bin/python tools/peepinghg2/extract.py \
      --source "/root/work/peepinghg2/extracted/[Kimochi] PeepingHG2 ver1.20"
"""

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import UnityPy
from UnityPy.helpers import ResourceReader
from PIL import Image, ImageEnhance, ImageFilter

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_SPINE = REPO_ROOT / "assets" / "peepinghg2"
ASSETS_VIDEO = REPO_ROOT / "assets" / "peepinghg2-video"
DATA_DIR = REPO_ROOT / "data"
THUMBS_SPINE = REPO_ROOT / "public" / "thumbs" / "peepinghg2"
THUMBS_VIDEO = REPO_ROOT / "public" / "thumbs" / "peepinghg2-video"
THUMBS_GAME = REPO_ROOT / "public" / "thumbs" / "_game"

# Bundles whose Spine assets are explicitly excluded (duplicates / test leftovers).
SKIP_SPINE_BUNDLES = {
    "scenes_generic_scenes_all_8bfde296dc9362800c533432cb0216a0.bundle",  # dup Iori_Portrait 4.2.35, Rin_Portrait
    "0986684abb30cd626ea67999704066bb.bundle",  # dup CG_Iori_RescuePt1 + test Shiotsuki_HCG04
}

# Specific skeleton stems skipped inside otherwise valid bundles.
SKIP_SPINE_STEMS = {
    ("05ce54cb58b1d51f1921f5118773b202.bundle", "CG_Rin_Shower"),  # LowRes 512x512 dup
}

VIDEO_MAP = {
    "V6": ("v6_church_ventilation", "Iori Sato — Church Ventilation", "Iori Sato"),
    "中野凜抱貓咪": ("rin_holding_cat", "Rin Nakano — Holding Cat", "Rin Nakano"),
    "中野凜出浴_貓咪搶鏡": ("rin_bath_cat_photobomb", "Rin Nakano — Bath (Cat Photobomb)", "Rin Nakano"),
    "中野凜出浴_盆栽視角": ("rin_bath_plant_view", "Rin Nakano — Bath (Plant View)", "Rin Nakano"),
    "貓咪跳窗": ("cat_jump_window", "Cat — Jump Out Window", "Cat"),
    "貓咪跳舞": ("cat_dance", "Cat — Dance", "Cat"),
    "貓咪跳窗上車": ("cat_jump_window_car", "Cat — Jump Window to Car", "Cat"),
}

CHAR_DISPLAY = {
    "Iori": "Iori Sato",
    "Rin": "Rin Nakano",
    "Himari": "Himari Kimura",
    "Ichika": "Ichika Takahashi",
    "Ann": "Ann Shimizu",
    "Ting": "Kato Ting",
    "TingKato": "Kato Ting",
    "Itsuki": "Itsuki Kimura",
    "Tatsuki": "Itsuki Kimura",
    "Taren": "Taren Saikyuu",
    "Yuki": "Yuki Watanabe",
    "DrWang": "Dr. Wang",
    "Griefer": "Griefer Nolife",
    "Bulbman": "Mr. Lightbulb",
    "Tadokoro": "Yajuu Senpai",
    "Player": "Protagonist",
}

FAMILY_ROOTS = [
    ("Iori Sato", "peepinghg2/Iori_Portrait"),
    ("Rin Nakano", "peepinghg2/Rin_Portrait"),
    ("Himari Kimura", "peepinghg2/Himari_Portrait"),
    ("Ann Shimizu", "peepinghg2/Ann_Portrait"),
    ("Ichika Takahashi", "peepinghg2/Ichika_Portrait"),
    ("Kato Ting", "peepinghg2/Ting_Normal_Portrait"),
    ("Itsuki Kimura", "peepinghg2/Itsuki_Portrait"),
    ("Taren Saikyuu", "peepinghg2/Taren_Portrait"),
    ("Yuki Watanabe", "peepinghg2/Yuki_Portrait"),
]

# Explicit mapping for non-exact gallery preview texture names in scenes_generic_scenes_all.
THUMB_ALIASES = {
    "CG_Ann_Hospital": "CG_Ann_Depression_4K",
    "HCG_Ann_FreeH": "HCG_Ann_FreeH_skin_4K",
    "HCG_Ichika_back": "HCG_Ichika_Back_4K",
    "HCG_Ichika_BlowJob": "HCG_Ichika_BlowJob_Dick_4K",
    "CG_Iori_RescuePt2": "CG_Iori_RescuePt2",
    "HCG_Himari_OfficeH": "HCG_Himari_OfficeH_4K",
    "HCG_Himari_OfficeDrunkH": "HCG_Himari_OfficePlayerH_4K",
}

TOKEN_LABELS = {
    "FreeboobsH": "Free Boobs H",
    "FreeFeetH": "Free Feet H",
    "FreeMouthDoubleH": "Free Mouth Double H",
    "FreeH": "Free H",
    "KissScene": "Kiss Scene",
    "RitualDoubleH": "Ritual Double H",
    "ElevatorH": "Elevator H",
    "HospitalH": "Hospital H",
    "OfficeDrunkH": "Office Drunk H",
    "OfficeH": "Office H",
    "BedH": "Bed H",
    "MirrorH": "Mirror H",
    "MasturbateH": "Masturbate H",
    "ShowerH": "Shower H",
    "SleepH": "Sleep H",
    "RoomH": "Room H",
    "OfficeMeetingBlowjob": "Office Meeting Blowjob",
    "BlowJob": "Blowjob",
    "FootJob": "Footjob",
    "LiftSkirt": "Lift Skirt",
    "RubBreast": "Rub Breast",
    "SexWithAnn": "Sex with Ann",
    "RescuePt1": "Rescue Pt. 1",
    "RescuePt2": "Rescue Pt. 2",
    "FirstMeet": "First Meet",
    "CouchSleep": "Couch Sleep",
    "SuShi": "Sushi",
    "Sushi": "Sushi",
    "Bathroom_Cat": "Bathroom (Cat)",
    "back": "From Behind",
    "Normal": "Normal",
    "Ride": "Riding",
    "Double": "Double",
    "Door": "Door",
    "Wet": "Wet",
    "Sit": "Sitting",
    "Rebuke": "Rebuke",
    "Shower": "Shower",
    "Sleep": "Sleep",
    "Bathroom": "Bathroom",
    "Masturbate": "Masturbate",
    "Hospital": "Hospital",
    "Lotion": "Lotion",
    "Ritual": "Ritual",
}


def sanitize_ascii(name: str) -> str:
    s = name.strip()
    s = re.sub(r"\s+", "_", s)
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s


def read_bytes_from_textasset(obj) -> bytes:
    data = obj.read()
    raw = getattr(data, "m_Script", b"")
    if isinstance(raw, str):
        return raw.encode("utf-8", errors="surrogateescape")
    return bytes(raw)


def parse_atlas_pages(atlas_text: str) -> list[str]:
    pages = []
    for line in atlas_text.splitlines():
        st = line.strip()
        if st and ":" not in st and re.search(r"\.(png|jpe?g|webp)$", st, re.I):
            pages.append(st)
    return pages


def rewrite_atlas_pages(atlas_text: str, mapping: dict[str, str]) -> str:
    out = []
    for line in atlas_text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped in mapping:
            nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            out.append(mapping[stripped] + nl)
        else:
            out.append(line)
    return "".join(out)


def read_skel_version_binary(buf: bytes) -> str:
    def read_varint(b, pos):
        result = 0
        shift = 0
        while pos < len(b):
            byte = b[pos]
            pos += 1
            result |= (byte & 0x7F) << shift
            if not (byte & 0x80):
                return result, pos
            shift += 7
        return 0, pos

    def read_str(b, pos):
        n, pos = read_varint(b, pos)
        if n <= 1 or n > 64 or pos + (n - 1) > len(b):
            return "", pos
        try:
            return b[pos : pos + n - 1].decode("utf-8"), pos + n - 1
        except Exception:
            return "", pos

    try:
        v, _ = read_str(buf, 8)
        if re.match(r"^[34]\.\d+\.\d+", v):
            return v
    except Exception:
        pass
    m = re.search(rb"([34]\.\d+\.\d+(?:-[a-zA-Z0-9.]+)?)", buf[:128])
    return m.group(1).decode("ascii", "ignore") if m else ""


def humanize_scene_part(raw: str) -> str:
    if raw in TOKEN_LABELS:
        return TOKEN_LABELS[raw]
    parts = [TOKEN_LABELS.get(p, p) for p in raw.split("_") if p]
    text = " — ".join(parts) if len(parts) > 1 and parts[-1] == "Kiss Scene" else " ".join(parts)
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return text.strip()


def build_meta_entry(folder: str) -> dict:
    if folder == "CG_KeyVisual":
        return {
            "name": "Key Visual",
            "character": "Key Visual",
            "skin": "Key Visual",
            "kind": "keyvisual",
            "source": "peepinghg2",
        }
    if folder.endswith("_Portrait"):
        stem = folder[: -len("_Portrait")]
        if stem == "Ting_Normal":
            return {"name": "Kato Ting — Young Portrait", "character": "Kato Ting", "skin": "Young Portrait", "kind": "portrait", "source": "peepinghg2"}
        if stem == "Ting_Fat":
            return {"name": "Kato Ting — Portrait", "character": "Kato Ting", "skin": "Portrait", "kind": "portrait", "source": "peepinghg2"}
        if stem == "Ting_Frenzy":
            return {"name": "Kato Ting — Frenzy Portrait", "character": "Kato Ting", "skin": "Frenzy Portrait", "kind": "portrait", "source": "peepinghg2"}
        ch = CHAR_DISPLAY.get(stem, stem)
        return {"name": f"{ch} — Portrait", "character": ch, "skin": "Portrait", "kind": "portrait", "source": "peepinghg2"}

    m = re.match(r"^(HCG|CG)_([A-Za-z]+)_(.+)$", folder)
    if m:
        prefix, ckey, rest = m.group(1), m.group(2), m.group(3)
        ch = CHAR_DISPLAY.get(ckey, ckey)
        scene = humanize_scene_part(rest)
        kind = "hcg" if prefix == "HCG" else "cg"
        tag = "HCG" if prefix == "HCG" else "CG"
        return {
            "name": f"{ch} — {scene} ({tag})",
            "character": ch,
            "skin": f"{scene} ({tag})",
            "kind": kind,
            "source": "peepinghg2",
        }

    return {"name": folder.replace("_", " "), "character": folder, "skin": None, "kind": "other", "source": "peepinghg2"}


def save_square_webp(img: Image.Image, out_path: Path, size: int = 160, quality: int = 82):
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")
    w, h = img.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    crop = img.crop((left, top, left + side, top + side))
    # Composite RGBA onto dark viewer-like backdrop for crisp WebP thumbnails
    if crop.mode == "RGBA":
        bg = Image.new("RGB", crop.size, (20, 22, 30))
        bg.paste(crop, mask=crop.split()[3])
        crop = bg
    thumb = crop.resize((size, size), Image.LANCZOS)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    thumb.save(out_path, "WEBP", quality=quality, method=6)


def extract_spine_models(win64: Path) -> list[str]:
    stage = ASSETS_SPINE.parent / ".peepinghg2_stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)

    # Shared bundle holding cross-referenced textures (e.g., CG_Rin_Shower_2 4096x4096)
    shared_bundle_path = win64 / "05ce54cb58b1d51f1921f5118773b202.bundle"
    shared_env = UnityPy.load(str(shared_bundle_path)) if shared_bundle_path.exists() else None
    shared_tex_by_pid = {}
    if shared_env is not None:
        for o in shared_env.objects:
            if o.type.name == "Texture2D":
                shared_tex_by_pid[o.path_id] = o

    extracted = []
    skipped = []
    errors = []
    save_pool = ThreadPoolExecutor(max_workers=4)

    def _save_png(img: Image.Image, dest: Path):
        if img.mode != "RGBA":
            img = img.convert("RGBA")
        img.save(dest, "PNG", compress_level=3)

    save_futures = []

    bundles = sorted(win64.glob("*.bundle"))
    for bp in bundles:
        if bp.name in SKIP_SPINE_BUNDLES:
            continue
        env = UnityPy.load(str(bp))

        by_pid = {o.path_id: o for o in env.objects}
        text_assets = {}
        textures_by_name = {}
        skel_mbs = []
        atlas_mbs = {}

        for o in env.objects:
            tname = o.type.name
            if tname == "TextAsset":
                d = o.read()
                text_assets[o.path_id] = (d.m_Name, o)
            elif tname == "Texture2D":
                d = o.read()
                textures_by_name.setdefault(d.m_Name, []).append((o.path_id, d))
            elif tname == "MonoBehaviour":
                try:
                    t = o.read_typetree()
                except Exception:
                    continue
                if "skeletonJSON" in t and "atlasAssets" in t:
                    skel_mbs.append(t)
                elif "atlasFile" in t and "materials" in t:
                    atlas_mbs[o.path_id] = t

        if not skel_mbs:
            continue

        for sk_mb in skel_mbs:
            sk_ptr = sk_mb.get("skeletonJSON", {})
            sk_pid = sk_ptr.get("m_PathID", 0)
            if sk_ptr.get("m_FileID", 0) != 0 or sk_pid not in text_assets:
                errors.append(f"{bp.name}: missing skeletonJSON for {sk_mb.get('m_Name')}")
                continue
            sk_raw_name, sk_obj = text_assets[sk_pid]
            stem_raw = re.sub(r"\.(skel\.bytes|skel|bytes|json)$", "", sk_raw_name, flags=re.I)

            if (bp.name, stem_raw) in SKIP_SPINE_STEMS:
                skipped.append(f"{bp.name}:{stem_raw}")
                continue

            # Resolve SpineAtlasAsset -> atlasFile + materials
            atlas_objs = []
            mat_textures = {}
            for ap in sk_mb.get("atlasAssets", []):
                if ap.get("m_FileID", 0) != 0:
                    continue
                at_mb = atlas_mbs.get(ap.get("m_PathID", 0))
                if not at_mb:
                    continue
                af_ptr = at_mb.get("atlasFile", {})
                if af_ptr.get("m_FileID", 0) == 0 and af_ptr.get("m_PathID", 0) in text_assets:
                    atlas_objs.append(text_assets[af_ptr["m_PathID"]])
                for mp in at_mb.get("materials", []):
                    if mp.get("m_FileID", 0) == 0 and mp.get("m_PathID", 0) in by_pid:
                        try:
                            mat = by_pid[mp["m_PathID"]].read()
                            for k, v in mat.m_SavedProperties.m_TexEnvs:
                                if k == "_MainTex" and v.m_Texture:
                                    tp = v.m_Texture.path_id
                                    if v.m_Texture.file_id == 0 and tp in by_pid:
                                        td = by_pid[tp].read()
                                        mat_textures[td.m_Name] = td
                                    elif v.m_Texture.file_id != 0 and tp in shared_tex_by_pid:
                                        td = shared_tex_by_pid[tp].read()
                                        mat_textures[td.m_Name] = td
                        except Exception:
                            pass

            if len(atlas_objs) != 1:
                errors.append(f"{bp.name}:{stem_raw}: expected 1 atlasFile, got {len(atlas_objs)}")
                continue

            at_raw_name, at_obj = atlas_objs[0]
            sk_bytes = read_bytes_from_textasset(sk_obj)
            ver = read_skel_version_binary(sk_bytes)
            if not ver.startswith("4.2."):
                errors.append(f"{bp.name}:{stem_raw}: unexpected Spine version {ver!r}")
                continue

            atlas_text = read_bytes_from_textasset(at_obj).decode("utf-8")
            pages = parse_atlas_pages(atlas_text)
            if not pages:
                errors.append(f"{bp.name}:{stem_raw}: no atlas pages found")
                continue

            folder = sanitize_ascii(stem_raw)
            out_dir = stage / folder
            out_dir.mkdir(parents=True, exist_ok=True)

            # Resolve & sanitize page filenames
            page_remap = {}
            missing_pages = []
            for pg in pages:
                base_pg = Path(pg).stem
                san_pg = sanitize_ascii(Path(pg).name)
                if not san_pg.lower().endswith(".png"):
                    san_pg = sanitize_ascii(base_pg) + ".png"
                if san_pg != pg:
                    page_remap[pg] = san_pg

                td = mat_textures.get(base_pg)
                if td is None:
                    # Fallback by exact texture name match in bundle
                    cands = textures_by_name.get(base_pg) or []
                    if not cands:
                        # Fallback case-insensitive
                        for tk, tv in textures_by_name.items():
                            if tk.lower() == base_pg.lower():
                                cands = tv
                                break
                    if cands:
                        # Prefer largest texture if duplicates exist
                        td = max((d for _, d in cands), key=lambda d: d.m_Width * d.m_Height)
                if td is None:
                    missing_pages.append(pg)
                    continue

                img = td.image
                save_futures.append(save_pool.submit(_save_png, img, out_dir / san_pg))

            if missing_pages:
                errors.append(f"{bp.name}:{folder}: missing pages {missing_pages}")
                shutil.rmtree(out_dir, ignore_errors=True)
                continue

            if page_remap:
                atlas_text = rewrite_atlas_pages(atlas_text, page_remap)

            (out_dir / f"{folder}.skel").write_bytes(sk_bytes)
            (out_dir / f"{folder}.atlas").write_text(atlas_text, "utf-8")
            # Drain per model to keep uncompressed 4K RGBA RAM bounded
            for fut in save_futures:
                fut.result()
            save_futures.clear()
            extracted.append(folder)
            print(f"  [{len(extracted):2d}] {folder:38s} v={ver} pages={len(pages)} src={bp.name[:10]}", flush=True)

    for fut in save_futures:
        fut.result()
    save_pool.shutdown(wait=True)

    if errors:
        print("ERRORS during Spine extraction:", file=sys.stderr)
        for e in errors:
            print(" ", e, file=sys.stderr)
        shutil.rmtree(stage, ignore_errors=True)
        sys.exit(1)

    if len(extracted) != len(set(extracted)):
        print("ERROR: duplicate sanitized folder names!", file=sys.stderr)
        shutil.rmtree(stage, ignore_errors=True)
        sys.exit(1)

    # Atomic swap
    backup = ASSETS_SPINE.parent / ".peepinghg2_old"
    if backup.exists():
        shutil.rmtree(backup)
    if ASSETS_SPINE.exists():
        ASSETS_SPINE.rename(backup)
    stage.rename(ASSETS_SPINE)
    if backup.exists():
        shutil.rmtree(backup)

    print(f"Spine extraction complete: {len(extracted)} models extracted, {len(skipped)} skipped ({skipped})")
    return sorted(extracted)


def extract_videos(win64: Path) -> list[str]:
    stage = ASSETS_VIDEO.parent / ".peepinghg2_video_stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)

    target_bundles = [
        win64 / "d16205f33437f7063ba40d9fafa0422a.bundle",
        win64 / "scenes_generic_scenes_all_8bfde296dc9362800c533432cb0216a0.bundle",
    ]
    extracted = []
    for bp in target_bundles:
        env = UnityPy.load(str(bp))
        for o in env.objects:
            if o.type.name != "VideoClip":
                continue
            d = o.read()
            vname = d.m_Name
            if vname not in VIDEO_MAP:
                print(f"  WARN: unmapped VideoClip {vname!r} in {bp.name}", file=sys.stderr)
                continue
            stem, _, _ = VIDEO_MAP[vname]
            er = d.m_ExternalResources
            raw = ResourceReader.get_resource_data(er.m_Source, o.assets_file, er.m_Offset, er.m_Size)
            if len(raw) < 16 or raw[4:8] != b"ftyp":
                raise RuntimeError(f"Invalid MP4 header for {vname}: {raw[:16]!r}")
            out_path = stage / f"{stem}.mp4"
            out_path.write_bytes(raw)
            extracted.append(stem)
            print(f"  [video] {stem}.mp4 ({len(raw) / (1024*1024):.2f} MB) <- {vname}")

    backup = ASSETS_VIDEO.parent / ".peepinghg2_video_old"
    if backup.exists():
        shutil.rmtree(backup)
    if ASSETS_VIDEO.exists():
        ASSETS_VIDEO.rename(backup)
    stage.rename(ASSETS_VIDEO)
    if backup.exists():
        shutil.rmtree(backup)

    print(f"Video extraction complete: {len(extracted)} videos extracted")
    return sorted(extracted)


def generate_metadata(spine_folders: list[str], video_stems: list[str]):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    names = {}
    by_char = defaultdict(list)
    for folder in spine_folders:
        meta = build_meta_entry(folder)
        names[folder] = meta
        by_char[meta["character"]].append((folder, meta))

    (DATA_DIR / "peepinghg2-names.json").write_text(
        json.dumps(names, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )

    families = []
    for ch_name, root_id in FAMILY_ROOTS:
        items = by_char.get(ch_name, [])
        if len(items) < 2:
            continue
        root_leaf = root_id.split("/", 1)[1]
        # Order: root first, then portraits, then CG, then HCG
        kind_order = {"portrait": 0, "cg": 1, "hcg": 2, "keyvisual": 3, "other": 4}
        ordered = sorted(
            items,
            key=lambda it: (0 if it[0] == root_leaf else 1, kind_order.get(it[1]["kind"], 9), it[0]),
        )
        members = []
        for leaf, meta in ordered:
            label = meta["skin"] or meta["name"]
            members.append({"id": f"peepinghg2/{leaf}", "label": label})
        families.append({"root": root_id, "members": members})

    (DATA_DIR / "peepinghg2-family.json").write_text(
        json.dumps({"families": families}, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )

    vnames = {}
    for _, (stem, title, ch) in VIDEO_MAP.items():
        if stem in video_stems:
            vnames[stem] = {
                "name": title,
                "character": ch,
                "skin": title.split(" — ", 1)[1] if " — " in title else "Video",
                "kind": "video",
                "source": "peepinghg2",
            }
    (DATA_DIR / "peepinghg2-video-names.json").write_text(
        json.dumps(vnames, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    print(f"Metadata written: {len(names)} spine names, {len(families)} families, {len(vnames)} video names")


def extract_thumbs_and_icons(win64: Path, spine_folders: list[str], video_stems: list[str]):
    # 1. Spine CG/HCG thumbnails from scenes_generic_scenes_all *_4K textures
    THUMBS_SPINE.mkdir(parents=True, exist_ok=True)
    sc_env = UnityPy.load(str(win64 / "scenes_generic_scenes_all_8bfde296dc9362800c533432cb0216a0.bundle"))
    sc_tex = {}
    for o in sc_env.objects:
        if o.type.name == "Texture2D":
            d = o.read()
            if d.m_Width >= 1024 and d.m_Name.startswith(("CG_", "HCG_")):
                sc_tex[d.m_Name] = d

    manifest = {}
    missing_thumbs = []
    for folder in spine_folders:
        tname = None
        if folder in THUMB_ALIASES and THUMB_ALIASES[folder] in sc_tex:
            tname = THUMB_ALIASES[folder]
        elif f"{folder}_4K" in sc_tex:
            tname = f"{folder}_4K"
        elif folder in sc_tex:
            tname = folder
        if tname:
            save_square_webp(sc_tex[tname].image, THUMBS_SPINE / f"{folder}.webp", size=160, quality=82)
            manifest[f"peepinghg2/{folder}"] = f"{folder}.webp"
        else:
            missing_thumbs.append(folder)

    (THUMBS_SPINE / "_manifest.json").write_text(
        json.dumps(dict(sorted(manifest.items())), ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    print(f"Spine thumbs from game bundle: {len(manifest)}/{len(spine_folders)}; missing ({len(missing_thumbs)}): {missing_thumbs}")

    # 2. Video thumbnails via ffmpeg
    THUMBS_VIDEO.mkdir(parents=True, exist_ok=True)
    vmanifest = {}
    for stem in video_stems:
        mp4 = ASSETS_VIDEO / f"{stem}.mp4"
        tmp_png = Path("/tmp") / f"phg2_vthumb_{stem}.png"
        ok = False
        for ts in ("1", "0"):
            r = subprocess.run(
                ["ffmpeg", "-y", "-ss", ts, "-i", str(mp4), "-frames:v", "1", str(tmp_png)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if r.returncode == 0 and tmp_png.exists() and tmp_png.stat().st_size > 0:
                ok = True
                break
        if ok:
            with Image.open(tmp_png) as im:
                save_square_webp(im, THUMBS_VIDEO / f"{stem}.webp", size=160, quality=82)
            tmp_png.unlink(missing_ok=True)
            vmanifest[f"peepinghg2-video/{stem}"] = f"{stem}.webp"
    (THUMBS_VIDEO / "_manifest.json").write_text(
        json.dumps(dict(sorted(vmanifest.items())), ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    print(f"Video thumbs: {len(vmanifest)}/{len(video_stems)}")

    # 3. Game icon 256x256 RGBA PNG using CGReplayMenu_Background / CG_Rin_Shower_4K + Logo_PeepingHG2_EN
    THUMBS_GAME.mkdir(parents=True, exist_ok=True)
    logo_env = UnityPy.load(str(win64 / "localization-assets-english_assets_all.bundle"))
    logo_img = None
    for o in logo_env.objects:
        if o.type.name == "Texture2D":
            d = o.read()
            if d.m_Name == "Logo_PeepingHG2_EN":
                logo_img = d.image.convert("RGBA")
                break
    bg_img = None
    if "CG_Rin_Shower_4K" in sc_tex:
        bg_img = sc_tex["CG_Rin_Shower_4K"].image.convert("RGBA")
    elif "CG_Himari_FirstMeet_4K" in sc_tex:
        bg_img = sc_tex["CG_Himari_FirstMeet_4K"].image.convert("RGBA")

    if bg_img is not None:
        w, h = bg_img.size
        side = min(w, h)
        left = (w - side) // 2
        top = (h - side) // 2
        canvas = bg_img.crop((left, top, left + side, top + side)).resize((256, 256), Image.LANCZOS)
        # Subtle darkening so logo reads sharply at small tile size
        canvas = ImageEnhance.Brightness(canvas.convert("RGB")).enhance(0.68).convert("RGBA")
    else:
        canvas = Image.new("RGBA", (256, 256), (22, 24, 38, 255))

    if logo_img is not None:
        bbox = logo_img.getbbox()
        if bbox:
            logo_crop = logo_img.crop(bbox)
        else:
            logo_crop = logo_img
        lw, lh = logo_crop.size
        max_w, max_h = 228, 160
        scale = min(max_w / lw, max_h / lh)
        logo_rs = logo_crop.resize((max(1, int(lw * scale)), max(1, int(lh * scale))), Image.LANCZOS)
        # Soft dark drop shadow behind logo
        shadow_alpha = logo_rs.split()[3].filter(ImageFilter.GaussianBlur(radius=4))
        shadow = Image.new("RGBA", logo_rs.size, (0, 0, 0, 220))
        shadow.putalpha(shadow_alpha)
        px = (256 - logo_rs.width) // 2
        py = (256 - logo_rs.height) // 2 + 34
        py = min(py, 256 - logo_rs.height - 12)
        canvas.alpha_composite(shadow, (px, py + 2))
        canvas.alpha_composite(logo_rs, (px, py))

    out_main = THUMBS_GAME / "peepinghg2.png"
    out_vid = THUMBS_GAME / "peepinghg2-video.png"
    canvas.save(out_main, "PNG")
    shutil.copy2(out_main, out_vid)
    print(f"Game icons written: {out_main}, {out_vid}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, help="Unpacked PeepingHG2 root directory (containing PeepingHG2_Data)")
    ap.add_argument("--skip-extract", action="store_true", help="Only regenerate metadata/thumbs/icons from existing assets/")
    args = ap.parse_args()

    src = Path(args.source)
    win64 = src / "PeepingHG2_Data" / "StreamingAssets" / "aa" / "StandaloneWindows64"
    if not win64.is_dir():
        print(f"ERROR: Addressables directory not found: {win64}", file=sys.stderr)
        sys.exit(1)

    if args.skip_extract:
        spine_folders = sorted(d.name for d in ASSETS_SPINE.iterdir() if d.is_dir() and not d.name.startswith("."))
        video_stems = sorted(p.stem for p in ASSETS_VIDEO.glob("*.mp4"))
    else:
        print("=== Extracting Spine 4.2.36 models ===")
        spine_folders = extract_spine_models(win64)
        print("\n=== Extracting MP4 VideoClips ===")
        video_stems = extract_videos(win64)

    print("\n=== Generating metadata ===")
    generate_metadata(spine_folders, video_stems)

    print("\n=== Extracting thumbnails & game icons ===")
    extract_thumbs_and_icons(win64, spine_folders, video_stems)


if __name__ == "__main__":
    main()
