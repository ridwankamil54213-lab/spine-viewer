#!/usr/bin/env python3
"""Extract Apex Girls hero Spine rigs from the Play Asset Delivery APK.

The bundle tree is uniform: for every `<name>.skel` there is a `<name>.atlas`
and a Texture2D bundle with the same stem, all in one directory under
`assets/assetbundle/rawassets/spine/hero/`. Skeletons are Spine 3.6.52 binary;
the viewer has no 3.6 loader, so each is converted to Spine 3.8 JSON with
`spine-converter` (https://github.com/MindsMaster/spine-converter).
"""
from __future__ import annotations

import argparse
import io
import subprocess
import sys
import zipfile
from pathlib import Path

import UnityPy

ROOT = "assets/assetbundle/rawassets/spine/hero/"
DEFAULT_CONVERTER = "/opt/spine-converter/spine-converter-1.1.0-linux-x64/bin/spine-converter"


def text_asset(data):
    objects = [o for o in UnityPy.load(io.BytesIO(data)).objects if o.type.name == "TextAsset"]
    if not objects:
        return None
    script = objects[0].read().m_Script
    return script.encode("utf-8", "surrogateescape") if isinstance(script, str) else bytes(script)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apk", required=True, help="install_time_asset_pack.apk (or the game's XAPK)")
    ap.add_argument("--out", required=True, help="output assets/<game> directory")
    ap.add_argument("--converter", default=DEFAULT_CONVERTER)
    args = ap.parse_args()

    zf = zipfile.ZipFile(args.apk)
    names = set(zf.namelist())
    stems = sorted(
        {
            n[len(ROOT):].split("/", 1)[-1][:-5]
            for n in names
            if n.startswith(ROOT) and n.endswith(".skel")
        }
    )
    print(f"{len(stems)} hero skeletons", flush=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    done = 0
    for i, stem in enumerate(stems, 1):
        base = f"{ROOT}{stem}/{stem}"
        dst = out / stem
        if (dst / f"{stem}.json").exists() and (dst / f"{stem}.png").exists():
            continue
        dst.mkdir(exist_ok=True)

        skel = text_asset(zf.read(base + ".skel"))
        atlas = text_asset(zf.read(base + ".atlas"))
        if not skel or not atlas:
            print(f"skip {stem}: no TextAsset", flush=True)
            continue

        textures = [o for o in UnityPy.load(io.BytesIO(zf.read(base))).objects if o.type.name == "Texture2D"]
        if not textures:
            print(f"skip {stem}: no Texture2D", flush=True)
            continue

        skel_path = dst / f"{stem}.skel"
        atlas_path = dst / f"{stem}.atlas"
        skel_path.write_bytes(skel)
        atlas_path.write_bytes(atlas)
        textures[0].read().image.save(dst / f"{stem}.png")

        # --atlas keeps the mesh UVs that 3.6 stores in the atlas instead of the rig.
        proc = subprocess.run(
            [args.converter, "convert", str(skel_path), str(dst / f"{stem}.json"),
             "--to", "3.8", "--json", "--atlas", str(atlas_path)],
            capture_output=True, text=True,
        )
        # exit 3 = converted with losses (e.g. 3.6 IK origin pose approximation).
        if proc.returncode not in (0, 3):
            raise RuntimeError(f"convert {stem}: {proc.returncode}: {proc.stderr.strip()}")
        skel_path.unlink()
        done += 1
        if i % 25 == 0:
            print(f"{i}/{len(stems)} ({done} written)", flush=True)

    print(f"done: {done} written, {len(stems) - done} already present", flush=True)


if __name__ == "__main__":
    sys.exit(main())
