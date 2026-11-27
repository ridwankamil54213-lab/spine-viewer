#!/usr/bin/env python3
"""Unpack Spine atlas pages into individual transparent PNG regions.

Reads a Spine .atlas (text format, any version) plus its page images, crops
every region using bounds/rotate/offsets/orig and writes:

    <out>/<region-name>.png     one PNG per region, transparent background
    <out>.zip                   zip of everything in <out>

Rotation follows the Spine atlas convention:
  rotate:90  -> region stored rotated 90deg CW inside the page; to recover
               the original sprite we rotate the cropped patch 90deg CCW.
  offsets    -> whitespace trimmed from the original sprite. When present,
               the output canvas is padded back to `orig` size so the sprite
               lines up exactly like it does at runtime.
  index      -> non-zero means the region lives on a different page (multi-page
               atlas). Page name is looked up from the atlas page list.
  whitespace -> strip blank lines; BOM tolerant; CRLF tolerant.

Usage:
  python tools/unpack_atlas.py <model-dir> [-o out.zip] [--no-orig]

Exits non-zero with a clear message on bad input; caller (the HTTP endpoint)
turns that into a JSON error. No network, no side effects outside `out`.
"""
import argparse
import io
import os
import re
import sys
import tempfile
import zipfile

from PIL import Image

ATLAS_EXT = (".atlas", ".atlas.txt")
PAGE_EXT = (".png", ".webp", ".jpg", ".jpeg")


def read_lines(path):
    raw = open(path, "rb").read().decode("utf-8-sig", "replace")
    return [ln.strip() for ln in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")]


def parse_atlas(path):
    """Return {pages:[{name,width,height}], regions:[{...}]}."""
    lines = read_lines(path)
    pages, regions = [], []
    i, cur = 0, None

    def kv(line):
        if ":" not in line:
            return None, None
        k, v = line.split(":", 1)
        return k.strip(), v.strip()

    # First page header is the first non-empty line; a region starts as soon as
    # a bare name is followed by `bounds:`.
    while i < len(lines):
        line = lines[i]
        if not line:
            i += 1
            continue
        k, v = kv(line)
        if k == "size" and cur is None:
            w, h = [int(x) for x in v.split(",")[:2]]
            # page image name was the last bare line before `size:`
            pname = ""
            j = i - 1
            while j >= 0 and not lines[j]:
                j -= 1
            if j >= 0 and ":" not in lines[j]:
                pname = lines[j]
            pages.append({"name": pname, "width": w, "height": h})
            i += 1
            continue
        # A region block: bare name, then key:value lines until next bare name.
        if ":" not in line and i + 1 < len(lines) and lines[i + 1].startswith("bounds:"):
            name = line
            rec = {"name": name, "page": len(pages) - 1, "bounds": None,
                   "rotate": 0, "offsets": None, "orig": None, "index": 0}
            i += 1
            while i < len(lines):
                l = lines[i]
                if not l:
                    i += 1
                    break
                k, v = kv(l)
                if k is None:
                    break
                if k == "bounds":
                    rec["bounds"] = [int(x) for x in v.split(",")[:4]]
                elif k == "rotate":
                    rec["rotate"] = int(v) if v.lstrip("-").isdigit() else (90 if v.lower() == "true" else 0)
                elif k == "offsets":
                    rec["offsets"] = [int(x) for x in v.split(",")[:4]]
                elif k == "orig":
                    rec["orig"] = [int(x) for x in v.split(",")[:2]]
                elif k == "index":
                    rec["index"] = int(v)
                i += 1
            regions.append(rec)
            continue
        i += 1
    return pages, regions


def find_page_image(model_dir, page_name):
    if not page_name:
        # Fallback: first image in the model dir.
        for f in sorted(os.listdir(model_dir)):
            if f.lower().endswith(PAGE_EXT):
                return os.path.join(model_dir, f)
        return None
    p = os.path.join(model_dir, page_name)
    if os.path.exists(p):
        return p
    # Some packs store page under a slightly different case / extension.
    base = os.path.splitext(page_name)[0].lower()
    for f in os.listdir(model_dir):
        if f.lower().endswith(PAGE_EXT) and os.path.splitext(f)[0].lower() == base:
            return os.path.join(model_dir, f)
    return None


def safe_name(name):
    # Region names can contain '/' or '\\' (rare); keep zip paths flat and safe.
    return re.sub(r"[^\w.\-]+", "_", str(name)).strip("._") or "region"


def unpack(model_dir, out_zip, keep_orig=True):
    atlases = []
    for f in sorted(os.listdir(model_dir)):
        if f.lower().endswith(ATLAS_EXT):
            atlases.append(os.path.join(model_dir, f))
    if not atlases:
        raise ValueError("no .atlas found in model directory")

    images = {}  # page index -> PIL.Image (RGBA)
    made = 0
    tmp = tempfile.mkdtemp(prefix="ss-unpack-")
    try:
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for atlas in atlases:
                pages, regions = parse_atlas(atlas)
                for pi, pg in enumerate(pages):
                    if pi not in images:
                        img_path = find_page_image(model_dir, pg["name"])
                        if not img_path:
                            raise ValueError("page image not found: " + (pg["name"] or "?"))
                        images[pi] = Image.open(img_path).convert("RGBA")
                for r in regions:
                    if r["bounds"] is None:
                        continue
                    x, y, w, h = r["bounds"]
                    pi = min(r["index"], len(pages) - 1) if pages else 0
                    page = images.get(pi)
                    if page is None:
                        continue
                    crop = page.crop((x, y, x + w, y + h))
                    # Recover the upright sprite.
                    rot = r["rotate"] % 360
                    if rot == 90:
                        crop = crop.rotate(90, expand=True)   # CCW
                    elif rot == 180:
                        crop = crop.rotate(180, expand=True)
                    elif rot == 270:
                        crop = crop.rotate(270, expand=True)

                    if keep_orig and r["orig"]:
                        ow, oh = r["orig"]
                        if ow > 0 and oh > 0:
                            canvas = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
                            ox = oy = 0
                            if r["offsets"]:
                                ox, oy = r["offsets"][0], r["offsets"][1]
                            canvas.paste(crop, (ox, oy))
                            crop = canvas

                    buf = io.BytesIO()
                    crop.save(buf, "PNG", optimize=True)
                    name = safe_name(r["name"]) + ".png"
                    # Disambiguate duplicate names (different skins/pages).
                    final = name
                    n = 2
                    while final in z.namelist():
                        final = f"{safe_name(r['name'])}_{n}.png"
                        n += 1
                    z.writestr(final, buf.getvalue())
                    made += 1
                z.writestr("atlas.txt", open(atlas, "rb").read())
        return made
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model_dir", help="folder with .atlas + page images")
    ap.add_argument("-o", "--out", default="atlas.zip", help="output .zip path")
    ap.add_argument("--no-orig", action="store_true",
                    help="do not pad trimmed regions back to orig size")
    a = ap.parse_args()
    if not os.path.isdir(a.model_dir):
        print("model directory not found: " + a.model_dir, file=sys.stderr)
        return 1
    try:
        n = unpack(a.model_dir, a.out, keep_orig=not a.no_orig)
    except Exception as e:  # noqa: BLE001
        print("unpack failed: " + str(e), file=sys.stderr)
        return 1
    print(f"wrote {n} regions -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
