#!/srv/venv-spine/bin/python
"""
Extract Mitao Utopia (v1.12.2 iOS) extras from /srv/spine-assets/mitao/all-bundles/:
  1. 5 hidden UI Spine rigs (ui_breed_10000, ui_activity_10000/10043/20000/DFW)
  2. Strip explicit `pma:false` from front_10019/10019.atlas (and any extracted hidden atlases)
  3. 28 HSpineShadow PNGs -> assets/mitao-utopia-extra/shadow/<stem>.png
  4. 34 AddressBook/Album CG PNGs -> assets/mitao-utopia-cg/<id>.png + data/mitao-utopia-cg-names.json
  5. Copy game icon mitao-utopia.png -> mitao-utopia-cg.png
  6. Refresh data/mitao-names.json (preserving existing schema + covering all rigs)
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy

STATE = Path("/srv/spine-assets/mitao")
ALL = STATE / "all-bundles"
CFG_DIR = STATE / "analysis" / "configs" / "assets_res_configs_gen"
REPO = Path("/root/spine-viewer")
ASSETS_MITAO = REPO / "assets" / "mitao-utopia"
SHADOW_OUT = REPO / "assets" / "mitao-utopia-extra" / "shadow"
CG_OUT = REPO / "assets" / "mitao-utopia-cg"
DATA_OUT = REPO / "data"
ICON_SRC = REPO / "public" / "thumbs" / "_game" / "mitao-utopia.png"
ICON_CG = REPO / "public" / "thumbs" / "_game" / "mitao-utopia-cg.png"


def safe_bytes(v) -> bytes:
    if isinstance(v, bytes):
        return v
    if isinstance(v, str):
        return v.encode("utf-8", "surrogateescape")
    return bytes(v or b"")


def strip_pma_lines(atlas_text: str) -> tuple[str, int]:
    lines = atlas_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept = []
    removed = 0
    for ln in lines:
        if re.match(r"^\s*pma\s*:\s*false\s*$", ln, re.I):
            removed += 1
            continue
        kept.append(ln)
    return "\n".join(kept), removed


def extract_hidden_rigs() -> list[str]:
    extracted = []
    specs = [
        ("assets_res_prefabs_ui_breed.bundle", [
            ("ui_breed_10000", "10000.skel", "10000.atlas", "10000", "10000.png"),
        ]),
        ("assets_res_prefabs_ui_activity.bundle", [
            ("ui_activity_10000", "10000.skel", "10000.atlas", "10000", "10000.png"),
            ("ui_activity_10043", "10043.skel", "10043.atlas", "10043", "10043.png"),
            ("ui_activity_20000", "20000.skel", "20000.atlas", "20000", "20000.png"),
            ("ui_activity_DFW", "DFW.skel", "30004.atlas", "30004", "30004.png"),
        ]),
    ]
    for bundle_name, items in specs:
        env = UnityPy.load(str(ALL / bundle_name))
        texts: dict[str, bytes] = {}
        texs: dict[str, object] = {}
        for o in env.objects:
            if o.type.name == "TextAsset":
                d = o.read()
                texts[d.m_Name] = safe_bytes(d.m_Script)
            elif o.type.name == "Texture2D":
                d = o.read()
                texs[d.m_Name] = d
        for folder, skel_key, atlas_key, tex_key, png_name in items:
            if skel_key not in texts:
                raise RuntimeError(f"{bundle_name}: missing {skel_key}")
            if atlas_key not in texts:
                raise RuntimeError(f"{bundle_name}: missing {atlas_key}")
            if tex_key not in texs:
                raise RuntimeError(f"{bundle_name}: missing Texture2D {tex_key}")
            stem = Path(skel_key).stem
            out_dir = ASSETS_MITAO / folder
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{stem}.skel").write_bytes(texts[skel_key])
            atlas_txt, n_rem = strip_pma_lines(texts[atlas_key].decode("utf-8", "replace"))
            (out_dir / f"{stem}.atlas").write_text(atlas_txt, encoding="utf-8")
            img = texs[tex_key].image.convert("RGBA")
            img.save(out_dir / png_name, "PNG")
            extracted.append(folder)
            print(f"  OK hidden rig {folder:22s}: {stem}.skel ({len(texts[skel_key])}B), {stem}.atlas (pma_stripped={n_rem}), {png_name} ({img.size[0]}x{img.size[1]})")
    return extracted


def fix_front_10019_pma() -> None:
    ap = ASSETS_MITAO / "front_10019" / "10019.atlas"
    txt = ap.read_text(encoding="utf-8")
    fixed, n_rem = strip_pma_lines(txt)
    if n_rem:
        ap.write_text(fixed, encoding="utf-8")
    print(f"  front_10019/10019.atlas: removed {n_rem} pma:false line(s)")
    # Double-check all atlases in assets/mitao-utopia for stray pma:false
    stray = []
    for p in sorted(ASSETS_MITAO.rglob("*.atlas")):
        t = p.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^\s*pma\s*:\s*false\s*$", t, re.I | re.M):
            ft, nr = strip_pma_lines(t)
            p.write_text(ft, encoding="utf-8")
            stray.append((str(p.relative_to(ASSETS_MITAO)), nr))
    if stray:
        print(f"  Also stripped stray pma:false from: {stray}")


def extract_shadows() -> list[str]:
    SHADOW_OUT.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((STATE / "manifest.json").read_text(encoding="utf-8"))
    bundles = sorted(
        b["BundleName"] for b in manifest["Bundles"]
        if "hspineshadow" in b["BundleName"].lower()
    )
    saved = []
    for bn in bundles:
        env = UnityPy.load(str(ALL / bn))
        for o in env.objects:
            if o.type.name == "Texture2D":
                d = o.read()
                stem = (d.m_Name or Path(bn).stem.split("_")[-1]).strip().lower()
                out_p = SHADOW_OUT / f"{stem}.png"
                d.image.convert("RGBA").save(out_p, "PNG")
                saved.append(out_p.name)
                break
    print(f"  Extracted {len(saved)} HSpineShadow PNGs -> {SHADOW_OUT}")
    return sorted(saved)


def load_loc_names() -> dict[str, tuple[str, str, str]]:
    """Return {hero_id: (jp, cn, tw)} from HEROINFO_Name_<id>."""
    def load_dict(fn: str) -> dict:
        return json.loads((CFG_DIR / fn).read_text(encoding="utf-8")).get("m_Dict", {})
    jp = load_dict("LocalizeConfig_JP_Category")
    cn = load_dict("LocalizeConfig_CN_Category")
    tw = load_dict("LocalizeConfig_TW_Category")
    out: dict[str, tuple[str, str, str]] = {}
    for k, v in jp.items():
        m = re.match(r"^HEROINFO_Name_(\d+)$", k)
        if not m:
            continue
        hid = m.group(1)
        n_jp = (v.get("text_jp") or "").strip()
        n_cn = (cn.get(k, {}).get("text_cn") or "").strip()
        n_tw = (tw.get(k, {}).get("text_tw") or "").strip()
        name = n_jp or n_tw or n_cn
        if name:
            out[hid] = (name, n_cn, n_tw)
    return out


def extract_album_cgs(hero_names: dict[str, tuple[str, str, str]]) -> int:
    CG_OUT.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((STATE / "manifest.json").read_text(encoding="utf-8"))
    bundles = sorted(
        b["BundleName"] for b in manifest["Bundles"]
        if "addressbook_album" in b["BundleName"].lower()
    )
    cg_meta: dict[str, dict[str, str]] = {}
    for bn in bundles:
        env = UnityPy.load(str(ALL / bn))
        for o in env.objects:
            if o.type.name == "Texture2D":
                d = o.read()
                aid = (d.m_Name or "").strip()
                if not aid:
                    m = re.search(r"album_(\d+)", bn)
                    aid = m.group(1) if m else Path(bn).stem
                out_p = CG_OUT / f"{aid}.png"
                d.image.convert("RGBA").save(out_p, "PNG")
                # Album id format: e.g. 1000101 -> hero 10001, idx 01
                hero_id = aid[:5] if len(aid) >= 7 else aid
                idx = aid[5:] if len(aid) >= 7 else "01"
                hname = hero_names.get(hero_id, (f"Hero {hero_id}", "", ""))[0]
                cg_meta[aid] = {
                    "name": f"{hname} — Album CG {idx}",
                    "character": hname,
                    "skin": f"Album CG {idx}",
                    "kind": "cg",
                    "source": "mitao-utopia-cg",
                }
                break
    cg_names_path = DATA_OUT / "mitao-utopia-cg-names.json"
    cg_names_path.write_text(json.dumps(cg_meta, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    if ICON_SRC.is_file() and not ICON_CG.is_file():
        shutil.copy2(ICON_SRC, ICON_CG)
        print(f"  Copied game icon -> {ICON_CG}")
    elif ICON_SRC.is_file():
        shutil.copy2(ICON_SRC, ICON_CG)
    print(f"  Extracted {len(cg_meta)} Album CG PNGs -> {CG_OUT} & {cg_names_path}")
    return len(cg_meta)


def refresh_names(hero_names: dict[str, tuple[str, str, str]]) -> int:
    names_path = DATA_OUT / "mitao-names.json"
    existing: dict[str, dict] = {}
    if names_path.is_file():
        existing = json.loads(names_path.read_text(encoding="utf-8"))

    special_labels = {
        "ui_breed_10000": ("Breed Hub (UI)", "繁殖大厅", "繁殖大廳", "assets_res_prefabs_ui_breed"),
        "ui_activity_10000": ("Activity UI 10000", "活动UI 10000", "活動UI 10000", "assets_res_prefabs_ui_activity"),
        "ui_activity_20000": ("Activity UI 20000", "活动UI 20000", "活動UI 20000", "assets_res_prefabs_ui_activity"),
        "ui_activity_DFW": ("Activity Monopoly (DFW)", "大富翁活动", "大富翁活動", "assets_res_prefabs_ui_activity"),
        "ass_30001": ("Anal Plug I", "后庭塞 I", "後庭塞 I", "ass_30001"),
        "ass_30002": ("Anal Plug II", "后庭塞 II", "後庭塞 II", "ass_30002"),
        "ass_30003": ("Anal Plug III", "后庭塞 III", "後庭塞 III", "ass_30003"),
        "ass_30004": ("Anal Plug IV", "后庭塞 IV", "後庭塞 IV", "ass_30004"),
        "boob_30001": ("Chest Tattoo I", "胸部淫纹 I", "胸部淫紋 I", "boob_30001"),
        "boob_30002": ("Chest Tattoo II", "胸部淫纹 II", "胸部淫紋 II", "boob_30002"),
        "boob_30003": ("Chest Tattoo III", "胸部淫纹 III", "胸部淫紋 III", "boob_30003"),
        "boob_30004": ("Chest Tattoo IV", "胸部淫纹 IV", "胸部淫紋 IV", "boob_30004"),
        "down_30001": ("Womb Tattoo I", "小腹淫纹 I", "小腹淫紋 I", "down_30001"),
        "down_30002": ("Womb Tattoo II", "小腹淫纹 II", "小腹淫紋 II", "down_30002"),
        "down_30003": ("Womb Tattoo III", "小腹淫纹 III", "小腹淫紋 III", "down_30003"),
        "down_30004": ("Womb Tattoo IV", "小腹淫纹 IV", "小腹淫紋 IV", "down_30004"),
    }

    out = dict(existing)
    for mdir in sorted(ASSETS_MITAO.iterdir()):
        if not mdir.is_dir():
            continue
        slug = mdir.name
        mid = f"mitao-utopia/{slug}"
        if slug in special_labels:
            nm, cn, tw, src = special_labels[slug]
            out[mid] = {"name": nm, "nameCN": cn, "nameTW": tw, "source": src}
            continue
        m = re.search(r"_(\d{4,6})(?:_\d+)?$", slug)
        if m:
            hid = m.group(1)
            if hid in hero_names:
                nm, cn, tw = hero_names[hid]
                out[mid] = {
                    "name": nm,
                    "nameCN": cn or None,
                    "nameTW": tw or None,
                    "source": f"HEROINFO_Name_{hid}",
                }
    # Keep deterministic sorted order
    sorted_out = {k: out[k] for k in sorted(out)}
    names_path.write_text(json.dumps(sorted_out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"  Refreshed {names_path}: {len(sorted_out)} entries (was {len(existing)})")
    return len(sorted_out)


def main() -> None:
    print("=== 1. Extracting 5 hidden UI Spine rigs ===")
    extract_hidden_rigs()
    print("=== 2. Fixing front_10019 (and stray) pma:false headers ===")
    fix_front_10019_pma()
    print("=== 3. Extracting 28 HSpineShadow PNGs ===")
    extract_shadows()
    print("=== 4. Loading HEROINFO_Name_* localization ===")
    hero_names = load_loc_names()
    print(f"  Loaded {len(hero_names)} HEROINFO names")
    print("=== 5. Extracting 34 AddressBook Album CGs ===")
    extract_album_cgs(hero_names)
    print("=== 6. Refreshing data/mitao-names.json ===")
    refresh_names(hero_names)
    print("DONE!")


if __name__ == "__main__":
    main()
