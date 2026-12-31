#!/usr/bin/env python3
"""Extract new Spine rigs (19 standing + 18 pet), 7 MP4 cutscenes, and 187 CGs from Lost Sword v1.632.1 XAPK."""
import io
import json
import os
import re
import shutil
import struct
import sys
import zipfile

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy

UNP = "/srv/spine-assets/lostsword/unpacked"
ASSETS_LS = "/root/spine-viewer/assets/lostsword"
ASSETS_VID = "/root/spine-viewer/assets/lostsword-video/extra-videos"
ASSETS_CG = "/root/spine-viewer/assets/lostsword-cg"
OUT_CG_NAMES = "/root/spine-viewer/data/lostsword-cg-names.json"
OUT_EXTRA_NAMES = "/root/spine-viewer/data/lostsword-extra-names.json"

NEW_STANDING = {
    "caira": "Caira",
    "cantebury": "Cantebury",
    "claris": "Claris_Enemy",
    "edward": "Edward",
    "harman": "Harman",
    "mark": "Mark",
    "npc_arshara_01": "Npc_Arshara_01",
    "npc_bedivere_02": "Npc_Bedivere_02",
    "npc_crassa_01": "Npc_Crassa_01",
    "npc_doctor": "Npc_Doctor",
    "npc_elizabeth_01": "Npc_Elizabeth_01",
    "npc_ethanmom": "Npc_EthanMom",
    "npc_shadow_01": "Npc_Shadow_01",
    "npc_shuri_01": "Npc_Shuri_01",
    "reon": "Reon",
    "scarecrow": "Scarecrow",
    "simon": "Simon",
    "swordman": "SwordMan",
    "talin": "Talin",
}

NEW_PETS = [
    "Pet_Athena_01", "Pet_Cat_01", "Pet_Chicken_01", "Pet_Griffon_01",
    "Pet_Lilia_01", "Pet_Owl_01", "Pet_Phoenix_01", "Pet_Pomeranian_01",
    "Pet_Retriever_01", "Pet_White_01", "Ps_GoldSlime_01", "Ps_Griffon_01",
    "Ps_LDSlime_01", "Ps_Lilia_01", "Ps_Medusa_01", "Ps_Morgana_01",
    "Ps_Siri_01", "Ps_Watcher_01",
]

WANT_VIDEOS = {
    "eb_elizabethtt_01",
    "pc_cain_01",
    "pc_lancelot_01_additional",
    "pc_vortigern_01",
    "prologue",
    "summon_1",
    "summon_3",
}


def parse_text_asset(raw: bytes):
    nl = struct.unpack_from("<i", raw, 0)[0]
    if not (0 <= nl < 512):
        return "", b""
    nm = raw[4:4 + nl].decode("utf-8", errors="replace")
    off = (4 + nl + 3) & ~3
    dl = struct.unpack_from("<i", raw, off)[0]
    return nm, raw[off + 4:off + 4 + dl]


def extract_spine_from_bundle(raw_bundle: bytes, out_dir: str) -> tuple[bool, str]:
    env = UnityPy.load(io.BytesIO(raw_bundle))
    skels, atlases, texs = [], [], []
    for o in env.objects:
        tn = o.type.name
        if tn == "TextAsset":
            try:
                nm, pl = parse_text_asset(o.get_raw_data())
                low = nm.lower()
                if low.endswith(".skel"):
                    skels.append((nm, pl))
                elif low.endswith(".atlas"):
                    atlases.append((nm, pl))
            except Exception:
                pass
        elif tn == "Texture2D":
            try:
                d = o.read()
                if d.image is not None:
                    texs.append((d.m_Name or "texture", d.image))
            except Exception:
                pass
    if not skels or not atlases or not texs:
        return False, f"incomplete (skels={len(skels)}, atl={len(atlases)}, tex={len(texs)})"

    os.makedirs(out_dir, exist_ok=True)
    # Write largest skel/atlas if duplicate names exist
    skel = max(skels, key=lambda kv: len(kv[1]))
    atlas = max(atlases, key=lambda kv: len(kv[1]))
    with open(os.path.join(out_dir, skel[0]), "wb") as fp:
        fp.write(skel[1])
    with open(os.path.join(out_dir, atlas[0]), "wb") as fp:
        fp.write(atlas[1])
    for tname, img in texs:
        img.save(os.path.join(out_dir, f"{tname}.png"))
    return True, skel[0]


def pretty_name(s: str) -> str:
    s = re.sub(r"^(Npc_|Pc_|Eb_|Pet_|Ps_)", "", s, flags=re.I)
    s = re.sub(r"_\d+$", "", s)
    return re.sub(r"[-_]+", " ", s).strip().title()


def main():
    extra_names = {}
    cg_names = {}

    with zipfile.ZipFile(f"{UNP}/UnityStreamingAssetsPack.apk") as z:
        names = z.namelist()

        # 1. 19 new standing/NPC Spine rigs
        print("=== 1. Extracting 19 new standing/NPC rigs ===", flush=True)
        st_ok = st_skip = st_fail = 0
        for slug, dir_name in sorted(NEW_STANDING.items()):
            out_dir = os.path.join(ASSETS_LS, "standing", dir_name)
            if os.path.isdir(out_dir) and any(f.endswith(".skel") for f in os.listdir(out_dir)):
                st_skip += 1
                continue
            bn = next((n for n in names if f"res_dir_prefabs_lobbyunit_{slug}_assets_all_" in n), None)
            if not bn:
                print(f"  MISS standing {slug}", flush=True)
                st_fail += 1
                continue
            ok, msg = extract_spine_from_bundle(z.read(bn), out_dir)
            if ok:
                st_ok += 1
                kind = "NPC" if slug.startswith("npc_") else ("Story" if slug == "claris" else "Standing")
                disp = f"{pretty_name(dir_name)} (NPC)" if slug.startswith("npc_") else (
                    "Claris (Enemy)" if slug == "claris" else pretty_name(dir_name)
                )
                extra_names[f"lostsword/standing/{dir_name}"] = {"name": disp, "kind": kind}
                print(f"  OK   standing/{dir_name} ({msg})", flush=True)
            else:
                st_fail += 1
                print(f"  FAIL standing/{dir_name}: {msg}", flush=True)
        print(f"Standing: ok={st_ok} skip={st_skip} fail={st_fail}", flush=True)

        # 2. 18 new pet Spine rigs
        print("\n=== 2. Extracting 18 new pet rigs ===", flush=True)
        pt_ok = pt_skip = pt_fail = 0
        pet_bundles = {
            os.path.basename(n).split("_assets_all_")[0].replace("res_dir_prefabs_pet_", "").lower(): n
            for n in names if "res_dir_prefabs_pet_" in n and n.endswith(".bundle")
        }
        for stem in NEW_PETS:
            out_dir = os.path.join(ASSETS_LS, "pet", stem)
            if os.path.isdir(out_dir) and any(f.endswith(".skel") for f in os.listdir(out_dir)):
                pt_skip += 1
                continue
            bn = pet_bundles.get(stem.lower())
            if not bn:
                print(f"  MISS pet {stem}", flush=True)
                pt_fail += 1
                continue
            ok, msg = extract_spine_from_bundle(z.read(bn), out_dir)
            if ok:
                pt_ok += 1
                label = pretty_name(stem) + (" (Special Pet)" if stem.startswith("Ps_") else " (Pet)")
                extra_names[f"lostsword/pet/{stem}"] = {"name": label, "kind": "Pet"}
                print(f"  OK   pet/{stem} ({msg})", flush=True)
            else:
                pt_fail += 1
                print(f"  FAIL pet/{stem}: {msg}", flush=True)
        print(f"Pet: ok={pt_ok} skip={pt_skip} fail={pt_fail}", flush=True)

        # 4. 187 CGs (5 MemorialCG + 182 Quest/Event CGs)
        print("\n=== 4. Extracting Memorial & Quest CGs -> WebP ===", flush=True)
        os.makedirs(ASSETS_CG, exist_ok=True)
        cg_count = 0
        for pat, kind in (("res_dir_texture_memorial", "memorial-cg"), ("res_dir_texture_quest", "story-cg")):
            bn = next((n for n in names if pat in n), None)
            if not bn:
                continue
            env = UnityPy.load(io.BytesIO(z.read(bn)))
            seen_names = set()
            for o in env.objects:
                if o.type.name != "Texture2D":
                    continue
                try:
                    d = o.read()
                    nm = (d.m_Name or "").strip()
                    if not nm or nm in seen_names:
                        continue
                    seen_names.add(nm)
                    if kind == "story-cg":
                        if nm.lower() == "black":
                            continue
                        if re.search(r"_(ja|ko|zh|zh_Hant)$", nm):
                            continue
                        if d.m_Width < 400 or d.m_Height < 300:
                            continue
                    safe = re.sub(r"[^\w.-]+", "_", nm)
                    ext = "png" if kind == "memorial-cg" else "webp"
                    out_p = os.path.join(ASSETS_CG, f"{safe}.{ext}")
                    if not os.path.isfile(out_p):
                        img = d.image
                        if img is None:
                            continue
                        if ext == "png":
                            img.save(out_p, "PNG")
                        else:
                            img = img.convert("RGB") if img.mode == "RGBA" and img.getextrema()[3][0] == 255 else img.convert("RGBA")
                            img.save(out_p, "WEBP", quality=90, method=4)
                    cg_names[safe] = {
                        "name": pretty_name(nm) if kind == "story-cg" else f"{pretty_name(nm.replace('MemorialCG_', ''))} (Memorial CG)",
                        "kind": kind,
                    }
                    cg_count += 1
                except Exception as e:
                    print(f"  ERR CG {e}", flush=True)
        print(f"CGs extracted: {cg_count} -> {ASSETS_CG}", flush=True)

    # 3. 7 new MP4 cutscenes from UnityDataAssetPack.apk
    print("\n=== 3. Extracting 7 new MP4 cutscenes ===", flush=True)
    os.makedirs(ASSETS_VID, exist_ok=True)
    best_vids = {}  # lower_stem -> (size, orig_name, res_src, offset)
    with zipfile.ZipFile(f"{UNP}/UnityDataAssetPack.apk") as z:
        all_names = set(z.namelist())
        data_files = [n for n in all_names if n.startswith("assets/bin/Data/") and not n.endswith(".resource")]
        for dn in data_files:
            if dn.endswith(("unity default resources", "boot.config", "data.unity3d")):
                continue
            raw = z.read(dn)
            try:
                env = UnityPy.load(io.BytesIO(raw))
            except Exception:
                continue
            for o in env.objects:
                if o.type.name != "VideoClip":
                    continue
                try:
                    d = o.read()
                    orig = getattr(d, "m_OriginalPath", "") or d.m_Name or ""
                    stem = os.path.splitext(os.path.basename(orig))[0]
                    low = stem.lower()
                    if low not in WANT_VIDEOS:
                        continue
                    er = getattr(d, "m_ExternalResources", None)
                    if not er:
                        continue
                    src = getattr(er, "m_Source", "")
                    off = int(getattr(er, "m_Offset", 0))
                    sz = int(getattr(er, "m_Size", 0))
                    if sz <= 0 or not src:
                        continue
                    prev = best_vids.get(low)
                    # Prefer .mp4 High over .m4v Low, then largest size
                    is_mp4 = orig.lower().endswith(".mp4")
                    if not prev or (is_mp4 and not prev[4]) or (is_mp4 == prev[4] and sz > prev[0]):
                        best_vids[low] = (sz, stem, src, off, is_mp4)
                except Exception:
                    pass

        v_ok = 0
        for low, (sz, stem, src, off, is_mp4) in sorted(best_vids.items()):
            res_entry = f"assets/bin/Data/{src}"
            if res_entry not in all_names:
                print(f"  MISS video resource {res_entry} for {stem}", flush=True)
                continue
            ext = ".mp4" if is_mp4 else ".m4v"
            out_p = os.path.join(ASSETS_VID, f"{stem}{ext}")
            if not os.path.isfile(out_p) or os.path.getsize(out_p) != sz:
                with z.open(res_entry) as rf:
                    rf.seek(off)
                    blob = rf.read(sz)
                with open(out_p, "wb") as fp:
                    fp.write(blob)
            extra_names[f"lostsword-video/extra-videos/{stem}"] = {
                "name": f"{pretty_name(stem)} (Cutscene)",
                "kind": "video",
            }
            v_ok += 1
            print(f"  OK   {stem}{ext} ({sz/1048576:.2f} MB)", flush=True)
        print(f"Videos extracted: {v_ok}/{len(WANT_VIDEOS)}", flush=True)

    # Copy game icon for lostsword-cg
    src_icon = "/root/spine-viewer/public/thumbs/_game/lostsword.png"
    dst_icon = "/root/spine-viewer/public/thumbs/_game/lostsword-cg.png"
    if os.path.isfile(src_icon):
        shutil.copy2(src_icon, dst_icon)
        print(f"Copied {dst_icon}", flush=True)

    with open(OUT_CG_NAMES, "w", encoding="utf-8") as fp:
        json.dump(cg_names, fp, indent=1, ensure_ascii=False)
    with open(OUT_EXTRA_NAMES, "w", encoding="utf-8") as fp:
        json.dump(extra_names, fp, indent=1, ensure_ascii=False)
    print(f"\nDONE! cg_names={len(cg_names)}, extra_names={len(extra_names)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
