#!/usr/bin/env python3
"""Extract Live2D Cubism 4 rigs from Shoujou Kaisen model bundles into assets/shoujoukaisen-l2d/."""
import io
import json
import os
import re
import shutil
import struct
import sys

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy

UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f2"

L2D_STEMS = [
    "caiwenji12",
    "huajia_caiwenji01",
    "huajia_dufu01",
    "huajia_huangyueying01",
    "huajia_libai01",
    "huajia_sunquan01",
    "huajia_tongyuan01",
    "lolichitu4",
    "lolichitu_all_1",
    "lolichitu_all_2",
    "lolichitu_all_3",
    "lolichitu_all_6",
    "lolichitu_all_7",
]

RAW_DIR = "/srv/spine-assets/shoujoukaisen/analysis/raw/model"
OUT_ROOT = "/root/spine-viewer/assets/shoujoukaisen-l2d"


def strip_prefix(data: bytes) -> bytes:
    first = data.find(b"UnityFS\x00")
    if first != 0:
        return data
    second = data.find(b"UnityFS\x00", first + 1)
    return data if second == -1 else data[second:]


def parse_text_asset(raw: bytes) -> tuple[str, bytes]:
    nl = struct.unpack_from("<i", raw, 0)[0]
    name = raw[4:4 + nl].decode("utf-8", errors="replace")
    off = (4 + nl + 3) & ~3
    dl = struct.unpack_from("<i", raw, off)[0]
    return name, raw[off + 4:off + 4 + dl]


def extract_l2d_bundle(main_data: bytes, out_dir: str, stem: str, extra_tex_data=()):
    """Extract a Cubism 4 rig from UnityFS bytes. Returns None on success, else error string."""
    env = UnityPy.load(io.BytesIO(strip_prefix(main_data)))
    moc_bytes = None
    model3 = None
    physics = None
    cdi = None
    motions = []
    expressions = []
    texs = {}

    for obj in env.objects:
        tn = obj.type.name
        if tn == "MonoBehaviour" and moc_bytes is None:
            raw = obj.get_raw_data()
            idx = raw.find(b"MOC3")
            if idx >= 4:
                ln = struct.unpack_from("<i", raw, idx - 4)[0]
                if 64 <= ln <= len(raw) - idx:
                    moc_bytes = raw[idx:idx + ln]
                else:
                    moc_bytes = raw[idx:]
        elif tn == "TextAsset":
            try:
                nm, payload = parse_text_asset(obj.get_raw_data())
            except Exception:
                continue
            low = nm.lower()
            if low.endswith(".model3") or low.endswith(".model3.json"):
                try:
                    model3 = json.loads(payload.decode("utf-8", errors="replace"))
                except Exception:
                    pass
            elif low.endswith(".physics3") or low.endswith(".physics3.json"):
                physics = (nm, payload)
            elif low.endswith(".cdi3") or low.endswith(".cdi3.json"):
                cdi = (nm, payload)
            elif low.endswith(".motion3") or low.endswith(".motion3.json"):
                motions.append((nm, payload))
            elif low.endswith(".exp3") or low.endswith(".exp3.json"):
                expressions.append((nm, payload))
        elif tn == "Texture2D":
            try:
                d = obj.read()
                if d.image is not None:
                    texs[d.m_Name or f"texture_{len(texs):02d}"] = d.image
            except Exception:
                continue

    for blob in extra_tex_data:
        try:
            env2 = UnityPy.load(io.BytesIO(strip_prefix(blob)))
        except Exception:
            continue
        for obj in env2.objects:
            if obj.type.name != "Texture2D":
                continue
            try:
                d = obj.read()
                if d.image is not None:
                    texs[d.m_Name or f"texture_{len(texs):02d}"] = d.image
            except Exception:
                continue

    if not moc_bytes:
        return "no MOC3"
    if not texs:
        return "no texture"

    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    with open(os.path.join(out_dir, f"{stem}.moc3"), "wb") as fp:
        fp.write(moc_bytes)

    if physics is not None:
        with open(os.path.join(out_dir, f"{stem}.physics3.json"), "wb") as fp:
            fp.write(physics[1])
    if cdi is not None:
        with open(os.path.join(out_dir, f"{stem}.cdi3.json"), "wb") as fp:
            fp.write(cdi[1])

    # Order textures cleanly matching model3.json FileReferences.Textures when possible
    ordered_names = []
    if model3 and isinstance(model3.get("FileReferences", {}).get("Textures"), list):
        for tp in model3["FileReferences"]["Textures"]:
            base = os.path.splitext(os.path.basename(tp))[0]
            for tn in list(texs.keys()):
                if tn.lower() == base.lower() and tn not in ordered_names:
                    ordered_names.append(tn)
    for tn in sorted(texs.keys()):
        if tn not in ordered_names:
            ordered_names.append(tn)

    for idx, tn in enumerate(ordered_names):
        texs[tn].save(os.path.join(out_dir, f"texture_{idx:02d}.png"))

    if motions:
        mdir = os.path.join(out_dir, "motions")
        os.makedirs(mdir, exist_ok=True)
        for nm, payload in sorted(motions):
            fname = nm if nm.lower().endswith(".json") else (nm + ".json")
            if not fname.lower().endswith(".motion3.json"):
                fname = re.sub(r"\.json$", "", fname, flags=re.I) + ".motion3.json"
            with open(os.path.join(mdir, fname), "wb") as fp:
                fp.write(payload)

    if expressions:
        edir = os.path.join(out_dir, "expressions")
        os.makedirs(edir, exist_ok=True)
        for nm, payload in sorted(expressions):
            fname = nm if nm.lower().endswith(".json") else (nm + ".json")
            if not fname.lower().endswith(".exp3.json"):
                fname = re.sub(r"\.json$", "", fname, flags=re.I) + ".exp3.json"
            with open(os.path.join(edir, fname), "wb") as fp:
                fp.write(payload)

    return None


def main():
    os.makedirs(OUT_ROOT, exist_ok=True)
    ok = fail = 0
    for stem in L2D_STEMS:
        main_p = os.path.join(RAW_DIR, f"{stem}.asset")
        tex_p = os.path.join(RAW_DIR, f"{stem}_texture.asset")
        if not os.path.isfile(main_p):
            print(f"  MISS {stem}")
            fail += 1
            continue
        extras = [open(tex_p, "rb").read()] if os.path.isfile(tex_p) else []
        out_dir = os.path.join(OUT_ROOT, stem)
        err = extract_l2d_bundle(open(main_p, "rb").read(), out_dir, stem, extras)
        if err:
            print(f"  FAIL {stem}: {err}")
            fail += 1
        else:
            files = os.listdir(out_dir)
            m_cnt = len(os.listdir(os.path.join(out_dir, "motions"))) if os.path.isdir(os.path.join(out_dir, "motions")) else 0
            t_cnt = sum(1 for f in files if f.endswith(".png"))
            moc_sz = os.path.getsize(os.path.join(out_dir, f"{stem}.moc3"))
            print(f"  OK   {stem:22s} moc3={moc_sz/1024:7.1f} KB  tex={t_cnt}  motions={m_cnt}")
            ok += 1

    # Copy game icon for shoujoukaisen-l2d & shoujoukaisen-video
    src_icon = "/root/spine-viewer/public/thumbs/_game/shoujoukaisen.png"
    if os.path.isfile(src_icon):
        for dst_name in ("shoujoukaisen-l2d.png", "shoujoukaisen-video.png"):
            shutil.copy2(src_icon, os.path.join("/root/spine-viewer/public/thumbs/_game", dst_name))
        print("Copied _game icons for shoujoukaisen-l2d.png & shoujoukaisen-video.png")

    print(f"\nDONE Live2D ok={ok}/{len(L2D_STEMS)} fail={fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
