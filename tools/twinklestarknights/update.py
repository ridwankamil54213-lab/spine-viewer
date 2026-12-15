#!/usr/bin/env python3
"""Live auto-updater untuk Twinkle Star Knights X (ティンクルスターナイツX).

Sumber publik CloudFront CDN (tanpa login, Spine 4.0.37 biner straight alpha):
  - Katalog : https://d3mya90gbacu0m.cloudfront.net/prod/StreamingAssets/aa/catalog.bundle

5 kategori HighQuality (otomatis pilih varian `adult` jika tersedia) -> 2 root spine-viewer:
  1. `stills`   -> `assets/twinklestarknights-r18/<st_stem>/`   (Stills/st_*)
  2. `standing` -> `assets/twinklestarknights/standing/<stem>/`  (Characters/HighQuality *_{m1,m0})
  3. `cutin`    -> `assets/twinklestarknights/cutin/<stem>/`     (Cutin/Characters/HighQuality ex_*/bc_*)
  4. `gacha`    -> `assets/twinklestarknights/gacha/<stem>/`     (GachaCharaAnim/HighQuality *_{m1,m0})
  5. `sisters`  -> `assets/twinklestarknights/sisters/<stem>/`   (Sisters/HighQuality sd_*)

Thumbnail potret resmi diekstrak dari `Sprites/Chara/Thumb_005` & `Thumb_007` ke:
  - `public/thumbs/twinklestarknights/_manifest.json`
  - `public/thumbs/twinklestarknights-r18/_manifest.json`

Pemakaian:
  /srv/venv-spine/bin/python tools/twinklestarknights/update.py --self-check
  /srv/venv-spine/bin/python tools/twinklestarknights/update.py --check
  /srv/venv-spine/bin/python tools/twinklestarknights/update.py --apply [--workers 16] [--limit N] [--only CAT] [--skip-thumbs] [--force]
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request

import UnityPy
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_DIR = os.path.join(ROOT, "assets")
DATA_DIR = os.path.join(ROOT, "data")
THUMBS_MAIN = os.path.join(ROOT, "public", "thumbs", "twinklestarknights")
THUMBS_R18 = os.path.join(ROOT, "public", "thumbs", "twinklestarknights-r18")
STATE_FILE = os.path.join(DATA_DIR, "twinklestarknights-state.json")

RUNTIME_PATH = os.environ.get(
    "TSK_RUNTIME_PATH",
    "https://d3mya90gbacu0m.cloudfront.net/prod/StreamingAssets/aa",
)
CATALOG_URL = os.environ.get("TSK_CATALOG_URL", f"{RUNTIME_PATH}/catalog.bundle")
CONVERTER = os.environ.get(
    "SPINE_CONVERTER",
    "/opt/spine-converter/spine-converter-1.1.0-linux-x64/bin/spine-converter",
)

HEADERS = {
    "User-Agent": "UnityPlayer/2022.3.20f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)",
}

CATEGORIES = ("stills", "standing", "cutin", "gacha", "sisters")
THUMB_PREFIX = "Assets/AssetBundles/Sprites/Chara/"
CHAR_ID_RE = re.compile(r"(\d{7})")

UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.20f1"


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def http_request(url: str, method: str = "GET", timeout: int = 45, retries: int = 3) -> tuple[bytes, dict]:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, method=method, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = b"" if method == "HEAD" else resp.read()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return body, hdrs
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"{method} gagal {url}: {last_err}")


def fetch_catalog_head() -> tuple[str, str]:
    _, hdrs = http_request(CATALOG_URL, method="HEAD", timeout=20)
    etag = (hdrs.get("etag") or "").strip().strip('"')
    last_mod = (hdrs.get("last-modified") or "").strip()
    return etag, last_mod


def parse_text_asset(obj) -> tuple[str, bytes]:
    raw = obj.get_raw_data()
    if len(raw) >= 8:
        nlen = struct.unpack_from("<I", raw, 0)[0]
        if nlen <= 1024 and 4 + nlen <= len(raw):
            name = raw[4 : 4 + nlen].decode("utf-8", "replace")
            pos = (4 + nlen + 3) & ~3
            if pos + 4 <= len(raw):
                slen = struct.unpack_from("<I", raw, pos)[0]
                if pos + 4 + slen <= len(raw):
                    return name, raw[pos + 4 : pos + 4 + slen]
    d = obj.read()
    name = str(getattr(d, "m_Name", "") or "")
    s = getattr(d, "m_Script", b"")
    payload = s.encode("utf-8", "surrogateescape") if isinstance(s, str) else bytes(s)
    return name, payload


def parse_catalog() -> tuple[str, str, dict[str, dict], dict[str, tuple[str, str]]]:
    """Unduh & parse catalog.bundle -> (etag, last_mod, bundle_jobs, thumb_jobs)."""
    cat_raw, hdrs = http_request(CATALOG_URL, method="GET", timeout=90)
    etag = (hdrs.get("etag") or "").strip().strip('"')
    last_mod = (hdrs.get("last-modified") or "").strip()

    env = UnityPy.load(io.BytesIO(cat_raw))
    cat_json = None
    for obj in env.objects:
        if obj.type.name == "TextAsset":
            _, pay = parse_text_asset(obj)
            s = pay.lstrip(b"\xef\xbb\xbf").rstrip(b"\x00").strip()
            if s.startswith(b"{"):
                cat_json = json.loads(s.decode("utf-8", "replace"))
                break
    if not cat_json:
        raise RuntimeError("catalog JSON TextAsset tidak ditemukan di catalog.bundle")

    prefixes = cat_json.get("m_InternalIdPrefixes") or []

    def expand(iid: str) -> str:
        m = re.match(r"^(\d+)#/(.*)$", iid)
        if m:
            idx = int(m.group(1))
            if idx < len(prefixes):
                return prefixes[idx] + "/" + m.group(2)
        return iid

    iids = [expand(x) for x in (cat_json.get("m_InternalIds") or [])]
    eb = base64.b64decode(cat_json["m_EntryDataString"])
    bb = base64.b64decode(cat_json["m_BucketDataString"])

    ec = struct.unpack_from("<I", eb, 0)[0]
    entries = [struct.unpack_from("<7i", eb, 4 + i * 28) for i in range(ec)]

    bc = struct.unpack_from("<I", bb, 0)[0]
    buckets = []
    off = 4
    for _ in range(bc):
        doff, cnt = struct.unpack_from("<2i", bb, off)
        off += 8
        b_ents = struct.unpack_from(f"<{cnt}i", bb, off)
        off += cnt * 4
        buckets.append((doff, b_ents))

    # Map path -> first .bundle dependency URL
    asset_bundle_url: dict[str, str] = {}
    for iid_idx, _prov, dep_idx, *_rest in entries:
        path = iids[iid_idx]
        low = path.lower()
        if not (low.endswith((".skel.bytes", ".skel")) or (path.startswith(THUMB_PREFIX) and low.endswith(".png"))):
            continue
        if 0 <= dep_idx < len(buckets):
            for be in buckets[dep_idx][1]:
                bp = iids[entries[be][0]]
                if bp.endswith(".bundle"):
                    asset_bundle_url[path] = bp.replace(
                        "{UnityEngine.AddressableAssets.Addressables.RuntimePath}",
                        RUNTIME_PATH,
                    )
                    break

    # Pilih 5 kategori HighQuality, prefer varian `adult` dan folder pemilik asli (dir ID cocok dengan stem)
    selected: dict[tuple[str, str], tuple[tuple[int, int], str, str, str]] = {}
    # key: (cat, stem_lower) -> (prio, stem, rel_folder, bundle_url)

    def put_dedup(cat: str, stem: str, rel_folder: str, burl: str, prio: tuple[int, int]) -> None:
        k = (cat, stem.lower())
        prev = selected.get(k)
        if prev is None or prio > prev[0]:
            selected[k] = (prio, stem, rel_folder, burl)

    for path, burl in asset_bundle_url.items():
        low = path.lower()
        if not low.endswith((".skel.bytes", ".skel")):
            continue
        fname = path.rsplit("/", 1)[-1]
        stem = re.sub(r"\.skel(?:\.bytes)?$", "", fname, flags=re.I)

        if path.startswith("Assets/AssetBundles/Stills/"):
            put_dedup("stills", stem, f"twinklestarknights-r18/{stem}", burl, (1, 1))

        elif path.startswith("Assets/AssetBundles/Characters/HighQuality/"):
            parts = path.split("/")
            if len(parts) >= 6 and parts[4] in ("adult", "general"):
                tier = parts[4]
                if not re.search(r"_m[01]$", stem, re.I):
                    continue
                prio = (1 if tier == "adult" else 0, 1 if parts[5].lower() in stem.lower() else 0)
                put_dedup("standing", stem, f"twinklestarknights/standing/{stem}", burl, prio)

        elif path.startswith("Assets/AssetBundles/Cutin/Characters/HighQuality/"):
            parts = path.split("/")
            if len(parts) >= 7 and parts[5] in ("adult", "general"):
                tier = parts[5]
                prio = (1 if tier == "adult" else 0, 1 if parts[6].lower() in stem.lower() else 0)
                put_dedup("cutin", stem, f"twinklestarknights/cutin/{stem}", burl, prio)

        elif path.startswith("Assets/AssetBundles/GachaCharaAnim/HighQuality/"):
            parts = path.split("/")
            if len(parts) >= 6 and parts[4] in ("adult", "general"):
                tier = parts[4]
                if not re.search(r"_m[01]$", stem, re.I):
                    continue
                prio = (1 if tier == "adult" else 0, 1 if parts[5].lower() in stem.lower() else 0)
                put_dedup("gacha", stem, f"twinklestarknights/gacha/{stem}", burl, prio)

        elif path.startswith("Assets/AssetBundles/Sisters/HighQuality/"):
            put_dedup("sisters", stem, f"twinklestarknights/sisters/{stem}", burl, (0, 1))

    # Kelompokkan target per bundle_url agar bundle shared cukup diunduh sekali
    bundle_jobs: dict[str, dict] = {}
    for (cat, _skey), (_prio, stem, rel_folder, burl) in sorted(selected.items(), key=lambda x: x[1][2]):
        bname = burl.rsplit("/", 1)[-1]
        job = bundle_jobs.setdefault(
            bname,
            {
                "bundle": bname,
                "url": burl,
                "targets": [],
                "outputs": [],
            },
        )
        job["targets"].append({"category": cat, "stem": stem, "rel_folder": rel_folder})
        job["outputs"].append(rel_folder)

    # Thumbnail potret dari Thumb_005 (standing/cutin/gacha/stills) dan Thumb_007 (sisters)
    best_thumb: dict[str, tuple[tuple[int, int, int], str, str]] = {}
    for path, burl in asset_bundle_url.items():
        if not path.lower().endswith(".png"):
            continue
        is_005 = path.startswith(THUMB_PREFIX + "Thumb_005/")
        is_007 = path.startswith(THUMB_PREFIX + "Thumb_007/")
        if not (is_005 or is_007):
            continue
        fname = path.rsplit("/", 1)[-1]
        m = CHAR_ID_RE.search(fname)
        if not m:
            continue
        cid = m.group(1)
        tkey = f"sd_{cid}" if is_007 else cid
        score = (
            1 if "/adult/" in path.lower() else 0,
            2 if "_2_1" in fname else (1 if "_1_1" in fname else 0),
            -len(fname),
        )
        prev = best_thumb.get(tkey)
        if prev is None or score > prev[0]:
            best_thumb[tkey] = (score, os.path.splitext(fname)[0], burl)

    thumb_jobs = {tkey: (stem, burl) for tkey, (_sc, stem, burl) in sorted(best_thumb.items())}
    return etag, last_mod, bundle_jobs, thumb_jobs


def load_state() -> dict:
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            pass
    return {"catalog_etag": None, "last_modified": None, "bundles": {}, "thumbs": {}}


def save_state(state: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def atomic_write_json(path: str, obj: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def folder_valid_on_disk(rel_folder: str) -> bool:
    d = os.path.join(ASSETS_DIR, rel_folder)
    if not os.path.isdir(d):
        return False
    files = os.listdir(d)
    skels = [f for f in files if f.lower().endswith((".skel", ".json"))]
    atlases = [f for f in files if f.lower().endswith(".atlas")]
    imgs = [f for f in files if f.lower().endswith((".png", ".webp"))]
    if not (skels and atlases and imgs):
        return False
    return all(os.path.getsize(os.path.join(d, f)) > 0 for f in skels)


def job_valid_on_disk(entry: dict) -> bool:
    outputs = entry.get("outputs") or []
    return bool(outputs) and all(folder_valid_on_disk(rel) for rel in outputs)


def parse_atlas_pages(atlas_text: str) -> tuple[str, list[str]]:
    lines = atlas_text.splitlines(keepends=True)
    pages: list[str] = []
    seen: set[str] = set()
    out_lines: list[str] = []
    skip_prefixes = ("size:", "format:", "filter:", "repeat:", "pma:")
    n = len(lines)
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not s:
            out_lines.append(ln)
            continue
        low = s.lower()
        next_s = lines[idx + 1].strip().lower() if idx + 1 < n else ""
        is_page = (
            not low.startswith(skip_prefixes)
            and ":" not in s
            and (next_s.startswith("size:") or low.endswith((".png", ".webp", ".jpg", ".jpeg")))
        )
        if is_page:
            base = os.path.basename(s.replace("\\", "/"))
            out_lines.append(ln.replace(s, base, 1) if base != s else ln)
            if base not in seen:
                seen.add(base)
                pages.append(base)
        else:
            out_lines.append(ln)
    return "".join(out_lines), pages


def swap_dir_atomic(stage: str, dest: str) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.exists(dest):
        old_bak = dest + ".old"
        shutil.rmtree(old_bak, ignore_errors=True)
        os.replace(dest, old_bak)
        try:
            os.replace(stage, dest)
            shutil.rmtree(old_bak, ignore_errors=True)
        except Exception:
            os.replace(old_bak, dest)
            raise
    else:
        os.replace(stage, dest)


def detect_spine_version_bytes(payload: bytes) -> str:
    if payload.lstrip().startswith(b"{"):
        try:
            obj = json.loads(payload.decode("utf-8", "replace"))
            return str((obj.get("skeleton") or {}).get("spine") or "")
        except Exception:  # noqa: BLE001
            return ""
    m = re.search(rb"\b(\d+\.\d+\.\d+)\b", payload[:128])
    return m.group(1).decode("ascii", "ignore") if m else ""


def extract_spine_bundle(job: dict) -> tuple[list[str], int]:
    raw_bundle, _ = http_request(job["url"], timeout=90)
    env = UnityPy.load(io.BytesIO(raw_bundle))

    skels: dict[str, tuple[str, bool, bytes]] = {}  # lower_stem -> (orig_stem, is_bin, payload)
    atlases: dict[str, tuple[str, list[str]]] = {}  # lower_stem -> (fixed_text, pages)
    tex_objs: list = []

    for obj in env.objects:
        t = obj.type.name
        if t == "TextAsset":
            try:
                name, payload = parse_text_asset(obj)
            except Exception:  # noqa: BLE001
                continue
            low = name.lower()
            if low.endswith((".atlas", ".atlas.txt")):
                stem = re.sub(r"\.atlas(?:\.txt)?$", "", name, flags=re.I)
                fixed_txt, pages = parse_atlas_pages(payload.decode("utf-8", "replace"))
                if pages:
                    atlases[stem.lower()] = (fixed_txt, pages)
            elif low.endswith((".skel", ".skel.bytes")):
                stem = re.sub(r"\.skel(?:\.bytes)?$", "", name, flags=re.I)
                if payload:
                    skels[stem.lower()] = (stem, True, payload)
            elif low.endswith(".json") and b'"skeleton"' in payload[:400]:
                stem = name[:-5]
                skels[stem.lower()] = (stem, False, payload)
        elif t == "Texture2D":
            tex_objs.append(obj)

    needed_page_stems = set()
    targets_resolved = []
    for tgt in job["targets"]:
        stem = tgt["stem"]
        skey = stem.lower()
        if skey not in skels:
            raise RuntimeError(f"Skeleton {stem!r} tidak ditemukan di {job['bundle']} (ada: {sorted(skels)})")
        if skey not in atlases:
            # Fallback: cari atlas yang mereferensikan halaman bernama `<stem>.png` (kasus ch_1014004_m0)
            akey = next(
                (ak for ak, (_ft, pgs) in atlases.items() if any(os.path.splitext(p)[0].lower() == skey for p in pgs)),
                None,
            )
            if not akey and len(atlases) == 1:
                akey = next(iter(atlases))
            if not akey:
                raise RuntimeError(f"Atlas {stem!r} tidak ditemukan di {job['bundle']} (ada: {sorted(atlases)})")
        else:
            akey = skey
        fixed_txt, pages = atlases[akey]
        for p in pages:
            needed_page_stems.add(os.path.splitext(p)[0].lower())
        targets_resolved.append((tgt["rel_folder"], skels[skey], fixed_txt, pages))

    decoded_imgs: dict[str, object] = {}
    for obj in tex_objs:
        try:
            tex = obj.read()
            mname = str(getattr(tex, "m_Name", "") or "").strip()
            low_m = mname.lower()
            if not mname or low_m not in needed_page_stems:
                continue
            if int(getattr(tex, "m_Width", 0) or 0) <= 0 or int(getattr(tex, "m_Height", 0) or 0) <= 0:
                continue
            img = tex.image
            if img is not None:
                decoded_imgs[low_m] = img
        except Exception:  # noqa: BLE001
            continue

    written_rels: list[str] = []
    for rel_folder, (orig_stem, is_bin, payload), fixed_txt, pages in targets_resolved:
        dest = os.path.join(ASSETS_DIR, rel_folder)
        parent = os.path.dirname(dest)
        leaf = os.path.basename(dest)
        stage = os.path.join(parent, f".{leaf}.part")
        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage, exist_ok=True)
        try:
            atlas_out = os.path.join(stage, f"{orig_stem}.atlas")
            with open(atlas_out, "w", encoding="utf-8") as f:
                f.write(fixed_txt)

            for page_name in pages:
                p_low = os.path.splitext(page_name)[0].lower()
                img = decoded_imgs.get(p_low)
                if img is None:
                    raise RuntimeError(f"Tekstur {page_name!r} hilang di {job['bundle']} (ada: {sorted(decoded_imgs)})")
                img.save(os.path.join(stage, page_name), format="PNG")

            ver = detect_spine_version_bytes(payload)
            if ver.startswith(("3.5.", "3.6.", "3.7.")) and os.path.isfile(CONVERTER):
                tmp_in = os.path.join(stage, f".src_{orig_stem}{'.skel' if is_bin else '.json'}")
                with open(tmp_in, "wb") as f:
                    f.write(payload)
                out_bin = os.path.join(stage, f"{orig_stem}.skel")
                proc = subprocess.run(
                    [CONVERTER, "convert", tmp_in, out_bin, "--to", "3.8.99", "--binary", "--atlas", atlas_out],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode not in (0, 3) or not os.path.isfile(out_bin) or os.path.getsize(out_bin) == 0:
                    raise RuntimeError(f"spine-converter gagal {orig_stem} (v{ver}): {proc.stderr.strip()}")
                os.remove(tmp_in)
            else:
                out_ext = ".skel" if is_bin else ".json"
                with open(os.path.join(stage, f"{orig_stem}{out_ext}"), "wb") as f:
                    f.write(payload)

            swap_dir_atomic(stage, dest)
            written_rels.append(rel_folder)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    return written_rels, len(written_rels)


def extract_one_thumb(tkey: str, stem: str, burl: str) -> str:
    raw, _ = http_request(burl, timeout=30)
    env = UnityPy.load(io.BytesIO(raw))
    img = None
    low_stem = stem.lower()

    # Prefer Sprite with exact stem name, fallback to matching Texture2D, else single Texture2D
    tex_candidates = []
    for obj in env.objects:
        if obj.type.name == "Sprite":
            try:
                sp = obj.read()
                if str(getattr(sp, "m_Name", "") or "").lower() == low_stem:
                    img = sp.image
                    break
            except Exception:  # noqa: BLE001
                pass
        elif obj.type.name == "Texture2D":
            try:
                tx = obj.read()
                if int(getattr(tx, "m_Width", 0) or 0) > 0:
                    tex_candidates.append((str(getattr(tx, "m_Name", "") or "").lower(), tx))
            except Exception:  # noqa: BLE001
                pass

    if img is None and tex_candidates:
        for nm, tx in tex_candidates:
            if nm == low_stem:
                img = tx.image
                break
        if img is None and len(tex_candidates) == 1:
            img = tex_candidates[0][1].image

    if img is None:
        raise RuntimeError(f"Gambar thumbnail {stem!r} tidak ditemukan di {burl}")

    im = img.convert("RGBA")
    if max(im.size) > 256:
        im.thumbnail((256, 256), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="WEBP", quality=84, method=4)
    os.makedirs(THUMBS_MAIN, exist_ok=True)
    out_p = os.path.join(THUMBS_MAIN, f"{tkey}.webp")
    tmp = out_p + ".part"
    with open(tmp, "wb") as f:
        f.write(buf.getvalue())
    os.replace(tmp, out_p)
    return burl.rsplit("/", 1)[-1]


def rebuild_thumb_manifests(avail_keys: set[str]) -> tuple[int, int]:
    """Bangun _manifest.json polos (<file>.webp) untuk twinklestarknights & twinklestarknights-r18."""
    main_mf: dict[str, str] = {}
    r18_mf: dict[str, str] = {}
    r18_needed_files: set[str] = set()

    # Walk extracted twinklestarknights/{standing,cutin,gacha,sisters}/<folder>
    main_root = os.path.join(ASSETS_DIR, "twinklestarknights")
    for sub in ("standing", "cutin", "gacha", "sisters"):
        sub_dir = os.path.join(main_root, sub)
        if not os.path.isdir(sub_dir):
            continue
        for entry in sorted(os.listdir(sub_dir)):
            if entry.startswith("."):
                continue
            mid = f"twinklestarknights/{sub}/{entry}"
            m = CHAR_ID_RE.search(entry)
            if not m:
                continue
            cid = m.group(1)
            if sub == "sisters" and f"sd_{cid}" in avail_keys:
                main_mf[mid] = f"sd_{cid}.webp"
            elif cid in avail_keys:
                main_mf[mid] = f"{cid}.webp"
            elif f"sd_{cid}" in avail_keys:
                main_mf[mid] = f"sd_{cid}.webp"

    # Walk extracted twinklestarknights-r18/<folder>
    r18_root = os.path.join(ASSETS_DIR, "twinklestarknights-r18")
    if os.path.isdir(r18_root):
        os.makedirs(THUMBS_R18, exist_ok=True)
        for entry in sorted(os.listdir(r18_root)):
            if entry.startswith("."):
                continue
            mid = f"twinklestarknights-r18/{entry}"
            m = CHAR_ID_RE.search(entry)
            if not m:
                continue
            cid = m.group(1)
            if cid in avail_keys:
                fn = f"{cid}.webp"
                r18_mf[mid] = fn
                r18_needed_files.add(fn)
                src = os.path.join(THUMBS_MAIN, fn)
                dst = os.path.join(THUMBS_R18, fn)
                if os.path.isfile(src) and (not os.path.isfile(dst) or os.path.getsize(dst) != os.path.getsize(src)):
                    tmp = dst + ".part"
                    shutil.copyfile(src, tmp)
                    os.replace(tmp, dst)

    atomic_write_json(os.path.join(THUMBS_MAIN, "_manifest.json"), main_mf)
    atomic_write_json(os.path.join(THUMBS_R18, "_manifest.json"), r18_mf)
    return len(main_mf), len(r18_mf)


def filter_jobs_by_cat(bundle_jobs: dict[str, dict], only: str | None) -> dict[str, dict]:
    if not only:
        return bundle_jobs
    filtered: dict[str, dict] = {}
    for bname, job in bundle_jobs.items():
        tgts = [t for t in job["targets"] if t["category"] == only]
        if tgts:
            filtered[bname] = {
                "bundle": bname,
                "url": job["url"],
                "targets": tgts,
                "outputs": [t["rel_folder"] for t in tgts],
            }
    return filtered


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------
def cmd_self_check(only: str | None) -> int:
    etag, last_mod, bundle_jobs, thumb_jobs = parse_catalog()
    jobs = filter_jobs_by_cat(bundle_jobs, only)
    by_cat = {c: 0 for c in CATEGORIES}
    total_models = 0
    for job in jobs.values():
        for t in job["targets"]:
            by_cat[t["category"]] += 1
            total_models += 1
    out = {
        "ok": True,
        "game": "twinklestarknights",
        "version": etag.split("-")[0][:12] if etag else last_mod,
        "catalog_etag": etag,
        "last_modified": last_mod,
        "bundles": len(jobs),
        "models": total_models,
        "by_category": by_cat,
        "thumb_portraits": len(thumb_jobs),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_check(only: str | None, force: bool) -> int:
    etag, last_mod = fetch_catalog_head()
    ver = etag.split("-")[0][:12] if etag else last_mod
    state = load_state()
    state_bundles = state.get("bundles") or {}

    if (
        not force
        and not only
        and etag
        and state.get("catalog_etag") == etag
        and state_bundles
        and os.path.isfile(os.path.join(THUMBS_MAIN, "_manifest.json"))
        and os.path.isfile(os.path.join(THUMBS_R18, "_manifest.json"))
    ):
        if all(job_valid_on_disk(e) for e in state_bundles.values()):
            cnt = len(state_bundles)
            out = {
                "ok": True,
                "game": "twinklestarknights",
                "version": ver,
                "catalog_etag": etag,
                "changed": False,
                "expected": cnt,
                "have": cnt,
                "missing": 0,
                "pending": 0,
                "new": 0,
            }
            print(json.dumps(out, ensure_ascii=False))
            return 0

    etag, last_mod, bundle_jobs, _ = parse_catalog()
    jobs = filter_jobs_by_cat(bundle_jobs, only)
    have = 0
    pending = 0
    for bname, job in jobs.items():
        prev = state_bundles.get(bname)
        if not force and prev and set(prev.get("outputs") or []) >= set(job["outputs"]) and job_valid_on_disk(job):
            have += 1
        else:
            pending += 1

    out = {
        "ok": True,
        "game": "twinklestarknights",
        "version": etag.split("-")[0][:12] if etag else last_mod,
        "catalog_etag": etag,
        "changed": pending > 0,
        "expected": len(jobs),
        "have": have,
        "missing": pending,
        "pending": pending,
        "new": pending,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, only: str | None, skip_thumbs: bool, force: bool) -> int:
    etag, last_mod, bundle_jobs, thumb_jobs = parse_catalog()
    ver = etag.split("-")[0][:12] if etag else last_mod
    jobs = filter_jobs_by_cat(bundle_jobs, only)

    state = load_state()
    state_bundles: dict[str, dict] = dict(state.get("bundles") or {})
    state_thumbs: dict[str, str] = dict(state.get("thumbs") or {})

    pending_jobs: list[dict] = []
    have_bundles = 0
    for bname, job in sorted(jobs.items()):
        prev = state_bundles.get(bname)
        if not force and prev and set(prev.get("outputs") or []) >= set(job["outputs"]) and job_valid_on_disk(job):
            have_bundles += 1
            continue
        pending_jobs.append(job)

    if limit > 0:
        pending_jobs = pending_jobs[:limit]

    log(f"catalog ({ver}): total={len(jobs)} sudah={have_bundles} unduh={len(pending_jobs)} bundles")

    lock = threading.Lock()
    written_bundles = 0
    extracted_models = 0
    new_ids: list[str] = []
    errors: list[str] = []

    if pending_jobs:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(extract_spine_bundle, job): job for job in pending_jobs}
            for fut in concurrent.futures.as_completed(futs):
                job = futs[fut]
                bname = job["bundle"]
                done += 1
                try:
                    outputs, mcount = fut.result()
                    with lock:
                        prev = state_bundles.get(bname)
                        prev_outs = set((prev or {}).get("outputs") or [])
                        state_bundles[bname] = {"outputs": sorted(prev_outs | set(outputs)), "models": len(prev_outs | set(outputs))}
                        written_bundles += 1
                        extracted_models += mcount
                        for rel in outputs:
                            if rel not in prev_outs:
                                new_ids.append(rel)
                        if done % 50 == 0:
                            state["bundles"] = state_bundles
                            save_state(state)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{bname}: {exc}")
                if done % 50 == 0 or done == len(pending_jobs):
                    log(f"  progres {done}/{len(pending_jobs)} (ok={written_bundles}, models={extracted_models}, gagal={len(errors)})")

    thumbs_written = 0
    if not skip_thumbs and thumb_jobs:
        pending_thumbs = []
        for tkey, (stem, burl) in thumb_jobs.items():
            tbname = burl.rsplit("/", 1)[-1]
            tpath = os.path.join(THUMBS_MAIN, f"{tkey}.webp")
            if not force and state_thumbs.get(tkey) == tbname and os.path.isfile(tpath) and os.path.getsize(tpath) > 100:
                continue
            pending_thumbs.append((tkey, stem, burl))

        if pending_thumbs:
            log(f"mengunduh {len(pending_thumbs)}/{len(thumb_jobs)} thumbnail potret...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                futs = {ex.submit(extract_one_thumb, tk, st, u): tk for tk, st, u in pending_thumbs}
                for fut in concurrent.futures.as_completed(futs):
                    tk = futs[fut]
                    try:
                        tbname = fut.result()
                        state_thumbs[tk] = tbname
                        thumbs_written += 1
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"thumb/{tk}: {exc}")

        avail_keys = {
            os.path.splitext(f)[0]
            for f in (os.listdir(THUMBS_MAIN) if os.path.isdir(THUMBS_MAIN) else [])
            if f.endswith(".webp")
        }
        m_cnt, r_cnt = rebuild_thumb_manifests(avail_keys)
        log(f"manifest thumbnail: main={m_cnt}, r18={r_cnt} (unduh baru={thumbs_written})")

    if limit == 0 and not only and not errors:
        state_bundles = {k: v for k, v in state_bundles.items() if k in jobs}
        state["catalog_etag"] = etag
        state["last_modified"] = last_mod

    state["bundles"] = state_bundles
    state["thumbs"] = state_thumbs
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "twinklestarknights",
        "version": ver,
        "catalog_etag": etag,
        "expected": len(jobs),
        "have": have_bundles + written_bundles,
        "written": written_bundles,
        "new": extracted_models,
        "new_ids": sorted(set(new_ids)),
        "downloaded": written_bundles,
        "extracted": extracted_models,
        "already_had": have_bundles,
        "failed": len(errors),
        "errors": errors[:20],
        "error_count": len(errors),
        "thumbs": thumbs_written,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Twinkle Star Knights X live auto-updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", choices=CATEGORIES, default=None)
    ap.add_argument("--skip-thumbs", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check(args.only)
    if args.check:
        return cmd_check(args.only, args.force)
    if args.apply:
        return cmd_apply(args.workers, args.limit, args.only, args.skip_thumbs, args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
