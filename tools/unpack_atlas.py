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

Modes:
  default   unpack all regions -> zip
  --list    print JSON [{name,w,h,uri}, ...] of small previews for the picker
  --only    comma-separated region names to include in the zip (with --list
            preview names, duplicates disambiguated as name__2, name__3, ...)

Usage:
  python tools/unpack_atlas.py <model-dir> [-o out.zip] [--no-orig]
  python tools/unpack_atlas.py <model-dir> --list [--no-orig]
  python tools/unpack_atlas.py <model-dir> -o out.zip --only arrow,car

Exits non-zero with a clear message on bad input; caller (the HTTP endpoint)
turns that into a JSON error. No network, no side effects outside `out`.
"""
import argparse
import base64
import io
import json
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
    i = 0

    def kv(line):
        if ":" not in line:
            return None, None
        k, v = line.split(":", 1)
        return k.strip(), v.strip()

    while i < len(lines):
        line = lines[i]
        if not line:
            i += 1
            continue
        k, v = kv(line)
        if k == "size" and v:
            w, h = [int(x) for x in v.split(",")[:2]]
            pname = ""
            j = i - 1
            while j >= 0 and not lines[j]:
                j -= 1
            if j >= 0 and ":" not in lines[j]:
                pname = lines[j]
            pages.append({"name": pname, "width": w, "height": h})
            i += 1
            continue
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
        for f in sorted(os.listdir(model_dir)):
            if f.lower().endswith(PAGE_EXT):
                return os.path.join(model_dir, f)
        return None
    p = os.path.join(model_dir, page_name)
    if os.path.exists(p):
        return p
    base = os.path.splitext(page_name)[0].lower()
    for f in os.listdir(model_dir):
        if f.lower().endswith(PAGE_EXT) and os.path.splitext(f)[0].lower() == base:
            return os.path.join(model_dir, f)
    return None


def safe_name(name):
    return re.sub(r"[^\w.\-]+", "_", str(name)).strip("._") or "region"


def crop_region(page, r, keep_orig=True):
    """Return the upright (and optionally orig-padded) RGBA crop."""
    x, y, w, h = r["bounds"]
    crop = page.crop((x, y, x + w, y + h))
    rot = r["rotate"] % 360
    if rot == 90:
        crop = crop.rotate(90, expand=True)   # CCW: undo stored 90 CW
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
    return crop


def iter_regions(model_dir, keep_orig=True):
    """Yield (unique_filename, PIL.Image) for every region of every atlas."""
    atlases = [os.path.join(model_dir, f) for f in sorted(os.listdir(model_dir))
               if f.lower().endswith(ATLAS_EXT)]
    if not atlases:
        raise ValueError("no .atlas found in model directory")
    used = {}
    for atlas in atlases:
        pages, regions = parse_atlas(atlas)
        images = {}  # page index -> PIL.Image (RGBA)
        for pi, pg in enumerate(pages):
            if pi not in images:
                img_path = find_page_image(model_dir, pg["name"])
                if not img_path:
                    raise ValueError("page image not found: " + (pg["name"] or "?"))
                images[pi] = Image.open(img_path).convert("RGBA")
        for r in regions:
            if r["bounds"] is None:
                continue
            pi = min(r["index"], len(pages) - 1) if pages else 0
            page = images.get(pi)
            if page is None:
                continue
            base = safe_name(r["name"])
            n = used.get(base, 0) + 1
            used[base] = n
            filename = base + ".png" if n == 1 else f"{base}__{n}.png"
            yield filename, crop_region(page, r, keep_orig), atlas


def unpack(model_dir, out_zip, keep_orig=True, only=None):
    """Write selected (or all) regions to a zip. Returns region count."""
    # Accept both 'arrow' and 'arrow.png' in the --only list.
    only = {s if s.endswith(".png") else s + ".png" for s in only} if only else None
    made = 0
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        atlas_written = set()
        for filename, img, atlas in iter_regions(model_dir, keep_orig):
            if only is not None and filename not in only:
                continue
            buf = io.BytesIO()
            img.save(buf, "PNG", optimize=True)
            z.writestr(filename, buf.getvalue())
            made += 1
            if atlas not in atlas_written:
                z.writestr("atlas.txt", open(atlas, "rb").read())
                atlas_written.add(atlas)
    return made


def list_regions(model_dir, keep_orig=True, thumb=128):
    """Return JSON-ready list of regions with small data-URI previews."""
    out = []
    for filename, img, _ in iter_regions(model_dir, keep_orig):
        w, h = img.size
        prev = img.copy()
        prev.thumbnail((thumb, thumb), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        prev.save(buf, "PNG", optimize=True)
        uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        out.append({"name": filename, "w": w, "h": h, "uri": uri})
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model_dir", help="folder with .atlas + page images")
    ap.add_argument("-o", "--out", default="atlas.zip", help="output .zip path")
    ap.add_argument("--no-orig", action="store_true",
                    help="do not pad trimmed regions back to orig size")
    ap.add_argument("--list", action="store_true",
                    help="print JSON previews for the region picker")
    ap.add_argument("--only", default="",
                    help="comma-separated region filenames to include in zip")
    a = ap.parse_args()
    if not os.path.isdir(a.model_dir):
        print("model directory not found: " + a.model_dir, file=sys.stderr)
        return 1
    try:
        if a.list:
            print(json.dumps(list_regions(a.model_dir, keep_orig=not a.no_orig),
                             ensure_ascii=False))
            return 0
        only = [s.strip() for s in a.only.split(",") if s.strip()] or None
        n = unpack(a.model_dir, a.out, keep_orig=not a.no_orig, only=only)
    except Exception as e:  # noqa: BLE001
        print("unpack failed: " + str(e), file=sys.stderr)
        return 1
    print(f"wrote {n} regions -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
