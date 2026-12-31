#!/srv/venv-spine/bin/python
"""
Extract all 49 Spine 4.1 rigs from Peeping Dorm Manager (Unity 2021.3.45f2 IL2CPP)
into /root/spine-viewer/assets/peepingdm/<slug>/, write names & family metadata,
and fetch the official Steam AppID 2273420 game icon (no per-model thumbnails).

Note: NEVER uses glob.glob() because "[Kimochi]" contains square brackets.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy
from PIL import Image, ImageOps

DEFAULT_DATA_DIR = (
    "/srv/spine-assets/peepingdm/extracted/"
    "[Kimochi] Peeping Dorm Manager/Peeping Dorm Manager_Data"
)
DEFAULT_REPO_ROOT = "/root/spine-viewer"

STEAM_ICON_URLS = [
    "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/2273420/8d10b25dc3b5f75598e47087c2dda935d0f2c7f5/header.jpg?t=1769048992",
    "https://shared.fastly.steamstatic.com/community_assets/images/apps/2273420/3a96430e39407fc287d35b25558548376feee4b2.ico",
    "https://shared.fastly.steamstatic.com/community_assets/images/apps/2273420/d8e7d5712cf3d2aaed378bccd4f118ed73231ec5.jpg",
]

# Verified via RGBA sampling + material _StraightAlphaInput inspection:
# - CG_A_01 (both pages) is genuinely straight alpha (_StraightAlphaInput=1.0).
# - CG_A_02_2.png is straight alpha while CG_A_02.png is PMA -> premultiply CG_A_02_2.png
#   on extraction so both pages of CG_A_02 are consistent PMA.
# - All other 47 rigs are pure PMA.
STRAIGHT_ALPHA_MODELS = {"CG_A_01"}
PREMULTIPLY_PAGES = {("CG_A_02", "CG_A_02_2.png")}

DISPLAY_META: dict[str, tuple[str, str, str, str]] = {
    # slug -> (full_name, character, label_in_family, kind)
    # Akizuki Misaki (Well-Behaved Girl / Girl A)
    "Tachie_GirlA": ("Akizuki Misaki — Portrait", "Akizuki Misaki", "Portrait", "portrait"),
    "CG_A_01": ("Akizuki Misaki — Peeping Welfare", "Akizuki Misaki", "Peeping Welfare (CG)", "hcg"),
    "CG_A_02": ("Akizuki Misaki — Stairwell", "Akizuki Misaki", "Stairwell (CG)", "hcg"),
    "CG_A_03": ("Akizuki Misaki — Lounge Blowjob", "Akizuki Misaki", "Lounge Blowjob (CG)", "hcg"),
    "CG_A_04": ("Akizuki Misaki — Hallway Fall", "Akizuki Misaki", "Hallway Fall (CG)", "hcg"),
    "CG_A_05": ("Akizuki Misaki — Washing Machine", "Akizuki Misaki", "Washing Machine (CG)", "hcg"),
    "CG_A_05_Face": ("Akizuki Misaki — Washing Machine (Face)", "Akizuki Misaki", "Washing Machine — Face (CG)", "hcg"),
    "CG_A_06": ("Akizuki Misaki — Movie Day", "Akizuki Misaki", "Movie Day (CG)", "hcg"),
    "CG_A_09": ("Akizuki Misaki — Sleep", "Akizuki Misaki", "Sleep (CG)", "hcg"),
    "CG_A_10": ("Akizuki Misaki — Bathroom", "Akizuki Misaki", "Bathroom (CG)", "hcg"),
    "CG_A_11": ("Akizuki Misaki — Sink Repair", "Akizuki Misaki", "Sink Repair (CG)", "hcg"),
    "CG_A_12": ("Akizuki Misaki — Free H", "Akizuki Misaki", "Free H (CG)", "hcg"),
    "CG_A_13": ("Akizuki Misaki — NTR (Before)", "Akizuki Misaki", "NTR — Before (CG)", "hcg"),
    "CG_A_14": ("Akizuki Misaki — NTR (Caught)", "Akizuki Misaki", "NTR — Caught (CG)", "hcg"),
    "CG_A_15": ("Akizuki Misaki — Epilogue", "Akizuki Misaki", "Epilogue (CG)", "hcg"),
    # Uehara Mirai (Livestream Girl / Girl B)
    "Tachie_GirlB": ("Uehara Mirai — Portrait", "Uehara Mirai", "Portrait", "portrait"),
    "CG_B_02": ("Uehara Mirai — Stairwell", "Uehara Mirai", "Stairwell (CG)", "hcg"),
    "CG_B_03": ("Uehara Mirai — Lounge", "Uehara Mirai", "Lounge (CG)", "hcg"),
    "CG_B_04": ("Uehara Mirai — Hallway Fall", "Uehara Mirai", "Hallway Fall (CG)", "hcg"),
    "CG_B_05": ("Uehara Mirai — Washing Machine", "Uehara Mirai", "Washing Machine (CG)", "hcg"),
    "CG_B_05_Face": ("Uehara Mirai — Washing Machine (Face)", "Uehara Mirai", "Washing Machine — Face (CG)", "hcg"),
    "CG_B_06": ("Uehara Mirai — Shower", "Uehara Mirai", "Shower (CG)", "hcg"),
    "CG_B_08": ("Uehara Mirai — Teddy Bear Masturbation", "Uehara Mirai", "Teddy Bear Masturbation (CG)", "hcg"),
    "CG_B_09": ("Uehara Mirai — Sleep", "Uehara Mirai", "Sleep (CG)", "hcg"),
    "CG_B_11": ("Uehara Mirai — Sink Blowjob", "Uehara Mirai", "Sink Blowjob (CG)", "hcg"),
    "CG_B_12": ("Uehara Mirai — Supermarket", "Uehara Mirai", "Supermarket (CG)", "hcg"),
    "CG_B_13": ("Uehara Mirai — Teddy Bear H", "Uehara Mirai", "Teddy Bear H (CG)", "hcg"),
    "CG_B_14_Angry": ("Uehara Mirai — Webcam (Angry)", "Uehara Mirai", "Webcam — Angry (CG)", "cg"),
    "CG_B_14_Live": ("Uehara Mirai — Livestream", "Uehara Mirai", "Livestream (CG)", "cg"),
    "CG_B_14_Sex": ("Uehara Mirai — Secret Livestream H", "Uehara Mirai", "Secret Livestream H (CG)", "hcg"),
    "CG_B_15": ("Uehara Mirai — Max Horny Livestream H", "Uehara Mirai", "Max Horny Livestream H (CG)", "hcg"),
    "CG_B_16": ("Uehara Mirai — Free H", "Uehara Mirai", "Free H (CG)", "hcg"),
    "CG_B_17": ("Uehara Mirai — Epilogue", "Uehara Mirai", "Epilogue (CG)", "hcg"),
    # Threesome (Misaki & Mirai)
    "CG_AB_01": ("Misaki & Mirai — Threesome I", "Misaki & Mirai", "Threesome I (CG)", "hcg"),
    "CG_AB_02": ("Misaki & Mirai — Threesome II", "Misaki & Mirai", "Threesome II (CG)", "hcg"),
    # Ms. Mango (Supermarket Gyaru / Girl C)
    "Tachie_Clerk": ("Ms. Mango — Portrait", "Ms. Mango", "Portrait", "portrait"),
    "CG_C_02": ("Ms. Mango — Supermarket Counter", "Ms. Mango", "Supermarket Counter (CG)", "hcg"),
    # Takanashi Otohime (Drama Club Girl / Girl D)
    "Tachie_Junior": ("Takanashi Otohime — Portrait", "Takanashi Otohime", "Portrait", "portrait"),
    "CG_D_01": ("Takanashi Otohime — Wooden Horse", "Takanashi Otohime", "Wooden Horse (CG)", "hcg"),
    # Kinoshita Yuri (Exhibitionist Girl / Girl E)
    "Tachie_Sport": ("Kinoshita Yuri — Portrait", "Kinoshita Yuri", "Portrait", "portrait"),
    "CG_E_01": ("Kinoshita Yuri — Park Outdoor", "Kinoshita Yuri", "Park Outdoor (CG)", "hcg"),
    # X-Ray cut-ins
    "VaginalInside": ("X-Ray — Vaginal", "X-Ray", "Vaginal", "xray"),
    "MouthInside": ("X-Ray — Oral", "X-Ray", "Oral", "xray"),
    # Supporting portraits
    "Tachie_Boyfriend": ("Inoue Akira — Portrait", "Inoue Akira", "Portrait", "portrait"),
    "Tachie_Dog": ("Kuro — Portrait", "Kuro", "Portrait", "portrait"),
    "Tachie_ExManager": ("Meshu Dan — Portrait", "Meshu Dan", "Portrait", "portrait"),
    "Tachie_Manager_Nightclub": ("Meshu Kenmo — Portrait", "Meshu Kenmo", "Portrait", "portrait"),
    "Tachie_Manager_Supermarket": ("Inui Masahiro — Portrait", "Inui Masahiro", "Portrait", "portrait"),
    "Tachie_Teacher": ("TakaKazu — Portrait", "TakaKazu", "Portrait", "portrait"),
}

FAMILY_DEFS = [
    ("Tachie_GirlA", [
        "Tachie_GirlA", "CG_A_01", "CG_A_02", "CG_A_03", "CG_A_04",
        "CG_A_05", "CG_A_05_Face", "CG_A_06", "CG_A_09", "CG_A_10",
        "CG_A_11", "CG_A_12", "CG_A_13", "CG_A_14", "CG_A_15",
    ]),
    ("Tachie_GirlB", [
        "Tachie_GirlB", "CG_B_02", "CG_B_03", "CG_B_04",
        "CG_B_05", "CG_B_05_Face", "CG_B_06", "CG_B_08", "CG_B_09",
        "CG_B_11", "CG_B_12", "CG_B_13",
        "CG_B_14_Angry", "CG_B_14_Live", "CG_B_14_Sex",
        "CG_B_15", "CG_B_16", "CG_B_17",
    ]),
    ("CG_AB_01", ["CG_AB_01", "CG_AB_02"]),
    ("Tachie_Clerk", ["Tachie_Clerk", "CG_C_02"]),
    ("Tachie_Junior", ["Tachie_Junior", "CG_D_01"]),
    ("Tachie_Sport", ["Tachie_Sport", "CG_E_01"]),
    ("VaginalInside", ["VaginalInside", "MouthInside"]),
]


def norm_name(s: str) -> str:
    return s.strip()


def norm_png_name(s: str) -> str:
    s = s.strip()
    if s.lower().endswith(".png"):
        stem = s[:-4].strip()
        return stem + ".png"
    return s


def premultiply_image(img: Image.Image) -> Image.Image:
    rgba = img.convert("RGBA")
    try:
        import numpy as np  # type: ignore

        arr = np.asarray(rgba, dtype=np.uint16)
        a = arr[:, :, 3:4]
        arr[:, :, :3] = (arr[:, :, :3] * a + 127) // 255
        return Image.fromarray(arr.astype("uint8"), mode="RGBA")
    except Exception:
        data = rgba.tobytes()
        out = bytearray(len(data))
        for i in range(0, len(data), 4):
            a = data[i + 3]
            out[i] = (data[i] * a + 127) // 255
            out[i + 1] = (data[i + 1] * a + 127) // 255
            out[i + 2] = (data[i + 2] * a + 127) // 255
            out[i + 3] = a
        return Image.frombytes("RGBA", rgba.size, bytes(out))


def patch_atlas(atlas_text: str, pma_flag: bool) -> tuple[str, list[str]]:
    """
    Normalize page PNG names (e.g. 'CG_B_04 .png' -> 'CG_B_04.png') and
    ensure every atlas page explicitly declares `pma: true` or `pma: false`.
    """
    raw_lines = atlas_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    pages: list[str] = []
    page_header_keys = ("size:", "format:", "filter:", "repeat:", "scale:", "pma:")
    in_header = False
    wrote_pma = False

    def flush_pma() -> None:
        nonlocal wrote_pma
        if in_header and not wrote_pma:
            out.append(f"pma: {'true' if pma_flag else 'false'}")
            wrote_pma = True

    for line in raw_lines:
        stripped = line.strip()
        if stripped == "":
            flush_pma()
            in_header = False
            wrote_pma = False
            out.append("")
            continue
        if stripped.lower().endswith(".png") and not line.startswith((" ", "\t")):
            flush_pma()
            fixed_png = norm_png_name(stripped)
            pages.append(fixed_png)
            out.append(fixed_png)
            in_header = True
            wrote_pma = False
            continue
        if in_header:
            if stripped.lower().startswith("pma:"):
                out.append(f"pma: {'true' if pma_flag else 'false'}")
                wrote_pma = True
                continue
            if any(stripped.lower().startswith(k) for k in page_header_keys):
                out.append(line)
                continue
            # First region line after header
            flush_pma()
            in_header = False
        out.append(line)

    flush_pma()
    return "\n".join(out), pages


def fetch_steam_icon(dest_png: Path) -> None:
    dest_png.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for url in STEAM_ICON_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            img = Image.open(io.BytesIO(data))
            # For multi-frame ICO, select the largest frame.
            if getattr(img, "n_frames", 1) > 1:
                best_frame = None
                best_area = -1
                for i in range(img.n_frames):
                    img.seek(i)
                    area = img.size[0] * img.size[1]
                    if area > best_area:
                        best_area = area
                        best_frame = img.copy().convert("RGBA")
                img = best_frame
            else:
                img = img.convert("RGBA")
            if img.size != (256, 256):
                img = ImageOps.fit(
                    img, (256, 256), method=Image.Resampling.LANCZOS, centering=(0.46, 0.5)
                )
            img.save(dest_png, "PNG")
            print(f"Saved game icon {dest_png} ({dest_png.stat().st_size} bytes) from {url}")
            return
        except Exception as e:
            last_err = e
            print(f"  WARN: failed to fetch {url}: {e}")
    raise RuntimeError(f"Failed to download Steam icon for AppID 2273420: {last_err}")


def main() -> None:
    data_dir = Path(DEFAULT_DATA_DIR)
    repo_root = Path(DEFAULT_REPO_ROOT)
    assets_out = repo_root / "assets" / "peepingdm"
    data_out = repo_root / "data"
    icon_out = repo_root / "public" / "thumbs" / "_game" / "peepingdm.png"

    if not data_dir.is_dir():
        raise FileNotFoundError(f"Game data directory not found: {data_dir}")

    assets_out.mkdir(parents=True, exist_ok=True)
    data_out.mkdir(parents=True, exist_ok=True)

    asset_files = sorted(
        [p for p in data_dir.iterdir() if p.is_file() and re.match(r"^sharedassets\d+\.assets$", p.name)],
        key=lambda p: int(re.search(r"\d+", p.name).group()),
    )

    extracted: dict[str, dict[str, Any]] = {}
    missing_pages: list[str] = []

    for ap in asset_files:
        env = UnityPy.load(str(ap))
        skels: dict[str, bytes] = {}
        atlases: dict[str, str] = {}
        tex_objs: dict[str, Any] = {}

        for obj in env.objects:
            tname = obj.type.name
            if tname == "TextAsset":
                try:
                    d = obj.read()
                    raw_name = d.m_Name
                    raw = (
                        d.m_Script.encode("utf-8", "surrogateescape")
                        if isinstance(d.m_Script, str)
                        else bytes(d.m_Script)
                    )
                except Exception:
                    continue
                if raw_name.endswith(".atlas") or (
                    len(raw) < 5_000_000 and b"\nsize:" in raw[:512] and b"\nformat:" in raw[:512]
                ):
                    base = raw_name[:-6] if raw_name.endswith(".atlas") else raw_name
                    atlases[norm_name(base)] = raw.decode("utf-8", "replace")
                elif raw.lstrip().startswith(b"{") and b'"skeleton"' in raw[:1024]:
                    try:
                        js = json.loads(raw.decode("utf-8"))
                        if isinstance(js, dict) and "skeleton" in js:
                            skels[norm_name(raw_name)] = raw
                    except Exception:
                        pass
            elif tname == "Texture2D":
                try:
                    d = obj.read()
                    tex_objs[norm_name(d.m_Name)] = obj
                except Exception:
                    pass

        if not skels:
            continue

        for slug, skel_bytes in sorted(skels.items()):
            if slug in extracted:
                print(f"  SKIP duplicate {slug} in {ap.name} (already from {extracted[slug]['source']})")
                continue
            if slug not in atlases:
                raise RuntimeError(f"Missing atlas for skeleton {slug} in {ap.name}")

            pma_flag = slug not in STRAIGHT_ALPHA_MODELS
            patched_atlas, pages = patch_atlas(atlases[slug], pma_flag)
            if not pages:
                raise RuntimeError(f"Atlas for {slug} in {ap.name} lists no PNG pages")

            model_dir = assets_out / slug
            model_dir.mkdir(parents=True, exist_ok=True)
            (model_dir / f"{slug}.json").write_bytes(skel_bytes)
            (model_dir / f"{slug}.atlas").write_text(patched_atlas, encoding="utf-8")

            total_bytes = len(skel_bytes) + len(patched_atlas.encode("utf-8"))
            page_info: list[str] = []
            for pg in pages:
                stem = pg[:-4].strip()
                tobj = tex_objs.get(stem)
                if tobj is None:
                    missing_pages.append(f"{slug}:{pg} (in {ap.name})")
                    continue
                td = tobj.read()
                img = td.image.convert("RGBA")
                premul = False
                if (slug, pg) in PREMULTIPLY_PAGES:
                    img = premultiply_image(img)
                    premul = True
                out_png = model_dir / pg
                img.save(out_png, "PNG", compress_level=6)
                total_bytes += out_png.stat().st_size
                tag = f"{img.size[0]}x{img.size[1]}" + (" PREMUL" if premul else "")
                page_info.append(f"{pg}({tag})")

            extracted[slug] = {
                "source": ap.name,
                "pma": pma_flag,
                "pages": page_info,
                "bytes": total_bytes,
            }
            print(
                f"  OK {slug:28s} src={ap.name:20s} pma={str(pma_flag):5s} "
                f"bytes={total_bytes/1024/1024:6.2f}MB pages={page_info}"
            )

    if missing_pages:
        raise RuntimeError(f"Missing atlas texture pages: {missing_pages}")

    if len(extracted) != 49:
        print(f"  WARN: expected 49 models, extracted {len(extracted)}")

    # Double-check all extracted folders have matching json + atlas + pngs
    for slug in sorted(extracted):
        mdir = assets_out / slug
        assert (mdir / f"{slug}.json").is_file()
        assert (mdir / f"{slug}.atlas").is_file()
        atlas_txt = (mdir / f"{slug}.atlas").read_text(encoding="utf-8")
        for line in atlas_txt.splitlines():
            st = line.strip()
            if st.lower().endswith(".png") and not line.startswith((" ", "\t")):
                assert (mdir / st).is_file(), f"Missing PNG {mdir / st}"

    # Write data/peepingdm-names.json
    names_json: dict[str, dict[str, str]] = {}
    for slug in sorted(extracted):
        if slug in DISPLAY_META:
            full_name, char_name, label, kind = DISPLAY_META[slug]
        else:
            full_name, char_name, label, kind = (slug, "Peeping Dorm Manager", slug, "cg")
        names_json[slug] = {
            "name": full_name,
            "character": char_name,
            "skin": label,
            "kind": kind,
            "source": "peepingdm",
        }
    names_path = data_out / "peepingdm-names.json"
    names_path.write_text(json.dumps(names_json, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Write data/peepingdm-family.json (matching peepinghg2-family.json schema)
    families: list[dict[str, Any]] = []
    for root_slug, member_slugs in FAMILY_DEFS:
        present = [s for s in member_slugs if s in extracted]
        if not present or root_slug not in extracted:
            continue
        members = []
        for s in present:
            lbl = DISPLAY_META[s][2] if s in DISPLAY_META else s
            members.append({"id": f"peepingdm/{s}", "label": lbl})
        families.append({"root": f"peepingdm/{root_slug}", "members": members})
    fam_path = data_out / "peepingdm-family.json"
    fam_path.write_text(json.dumps({"families": families}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Remove stale CG_B_04  (with trailing space) if somehow created
    stale = assets_out / "CG_B_04 "
    if stale.exists():
        shutil.rmtree(stale)

    # Fetch official Steam icon (no per-model thumbnails)
    fetch_steam_icon(icon_out)

    total_mb = sum(v["bytes"] for v in extracted.values()) / 1024 / 1024
    print(f"\nDONE: {len(extracted)} rigs extracted, {total_mb:.1f} MB total")
    print(f"  names : {names_path} ({len(names_json)} entries)")
    print(f"  family: {fam_path} ({len(families)} families)")
    print(f"  icon  : {icon_out}")


if __name__ == "__main__":
    main()
