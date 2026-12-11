#!/usr/bin/env python3
"""Pembaru Guardian Tales (Global) — Spine 3.8.87 dari CDN publik resmi.

Rantai sumber PUBLIK (tanpa login / tanpa cookie):

  1. Base URL : https://patch.live.guardiantales.com/live/global/0000/master-kakao-v<ver>/AssetBundles/<platform>
                Default v3.55.0 (build publik terakhir sebelum transfer publisher ke Kong Studios),
                otomatis probe v3.56.0..v3.65.0 dan mendukung override `--base-url` / `GT_BASE_URL`.
  2. Manifest : `<base>/<platform>` (UnityFS `AssetBundleManifest`)
                -> daftar bundle `illusts/*` + `ondemand/illusts/*` beserta 16-byte `AssetBundleHash`.
  3. Bundle   : UnityFS terpisah (iOS ASTC 5x5 kualitas penuh 8-bit, fallback Android bila gagal).
                Setiap bundle berisi `illust_<slug>.skel` (3.8.87), `illust_<slug>.atlas`,
                `Texture2D illust_<slug>`, dan opsional `Texture2D bg_<slug>` (bukan halaman atlas).
  4. Thumbs   : `<base>/spritesheets/heroes` (`portraits` JSON + Texture2D 2048x2048,
                koordinat Pillow top-down langsung; abaikan placeholder <=16px; fallback ke
                Texture2D bundle `bg_<slug>` / `illust_<slug>`).

Pemakaian:
    /srv/venv-spine/bin/python tools/guardiantales/update.py --check
    /srv/venv-spine/bin/python tools/guardiantales/update.py --apply
    /srv/venv-spine/bin/python tools/guardiantales/update.py --apply --offline
"""
import argparse
import concurrent.futures as cf
import gc
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import urllib.request
import warnings

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.environ.get("GT_OUT", os.path.join(ROOT, "assets", "guardiantales"))
DATA = os.path.join(ROOT, "data")
THUMBS = os.environ.get("GT_THUMBS", os.path.join(ROOT, "public", "thumbs", "guardiantales"))
CACHE = os.environ.get("GT_CACHE", "/srv/spine-assets/guardiantales")
STATE_FILE = os.path.join(CACHE, "state.json")
NAMES_FILE = os.path.join(DATA, "guardiantales-names.json")
FAMILY_FILE = os.path.join(DATA, "guardiantales-family.json")
MANIFEST_FILE = os.path.join(THUMBS, "_manifest.json")

UNITY_VERSION = "2022.3.62f2"
DEFAULT_VERSION = "3.55.0"
CDN_BASE_TMPL = "https://patch.live.guardiantales.com/live/global/0000/master-kakao-v{ver}/AssetBundles/{platform}"
HEADERS = {
    "User-Agent": f"UnityPlayer/{UNITY_VERSION} (UnityWebRequest/1.0, libcurl/8.5.0-DEV)",
}

EXTRACT_WORKERS = 6
THUMB_WORKERS = 8
PAGE_RE = re.compile(r"\.(png|webp|jpe?g)$", re.I)
TEX_SUFFIX_RE = re.compile(r"\.(rgba4444|rgba32|etc2|astc|png)$", re.I)
ACRONYMS = {
    "ceo": "CEO",
    "vr": "VR",
    "ai": "AI",
    "dj": "DJ",
    "mc": "MC",
    "tv": "TV",
    "s3": "S3",
    "pv": "PV",
    "ex": "EX",
    "mk": "Mk.",
    "mk2": "Mk.2",
    "mk99": "Mk.99",
    "ii": "II",
}


def _log(msg):
    """Tulis log progres ber-timestamp ke stderr agar stdout tetap JSON bersih."""
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, tries=3, timeout=120):
    """Unduh URL dengan retry eksponensial sederhana."""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"GET gagal {url}: {last}")


def http_head_ok(url, timeout=3):
    """Cek cepat ketersediaan URL via HTTP HEAD."""
    try:
        req = urllib.request.Request(url, method="HEAD", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def load_state():
    """Muat state JSON sebelumnya jika ada."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(d):
    """Simpan state JSON secara atomik."""
    os.makedirs(CACHE, exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def write_json_atomic(path, payload):
    """Tulis file JSON secara atomik via berkas .part."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def resolve_base_url(platform, override_url=None, offline=False, saved=None):
    """Tentukan base URL CDN AssetBundles + versi yang aktif."""
    saved = saved or {}
    if override_url:
        base = override_url.rstrip("/")
        m = re.search(r"v(\d+\.\d+\.\d+)", base)
        ver = m.group(1) if m else "custom"
        return base, ver

    if offline:
        base = saved.get("baseUrl") or CDN_BASE_TMPL.format(ver=DEFAULT_VERSION, platform=platform)
        ver = saved.get("version") or DEFAULT_VERSION
        return base.rstrip("/"), ver

    candidates = [f"3.{minor}.0" for minor in range(65, 55, -1)]
    probe_urls = [
        (ver, CDN_BASE_TMPL.format(ver=ver, platform=platform))
        for ver in candidates
    ]
    with cf.ThreadPoolExecutor(max_workers=10) as ex:
        hits = list(ex.map(lambda it: (it[0], it[1], http_head_ok(f"{it[1]}/{platform}")), probe_urls))
    for ver, base, ok in hits:
        if ok:
            return base, ver

    return CDN_BASE_TMPL.format(ver=DEFAULT_VERSION, platform=platform), DEFAULT_VERSION


def make_fallback_base_url(base_url, platform):
    """Bentuk URL fallback platform Android bila bundle iOS gagal."""
    if platform.lower() == "ios" and re.search(r"/iOS/?$", base_url):
        return re.sub(r"/iOS/?$", "/Android", base_url)
    return None


def _hash_bytes_to_hex(hash_dict):
    """Konversi 16 byte AssetBundleHash AssetBundleManifest menjadi hex 32 karakter."""
    if not isinstance(hash_dict, dict):
        return ""
    return bytes(int(hash_dict.get(f"bytes[{i}]", 0)) & 0xFF for i in range(16)).hex()


def fetch_manifest(base_url, platform, offline=False):
    """Unduh (atau baca cache) AssetBundleManifest dan kumpulkan target illust + hash."""
    import UnityPy  # noqa: PLC0415

    warnings.filterwarnings("ignore", category=UserWarning)
    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION

    cache_path = os.path.join(CACHE, f"{platform}.manifest")
    if offline:
        if not os.path.exists(cache_path):
            raise RuntimeError(f"offline: manifest belum ada di cache ({cache_path})")
        with open(cache_path, "rb") as f:
            raw = f.read()
    else:
        raw = http_get(f"{base_url.rstrip('/')}/{platform}", timeout=60)
        os.makedirs(CACHE, exist_ok=True)
        tmp = cache_path + ".part"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, cache_path)

    env = UnityPy.load(io.BytesIO(raw))
    manifest_tree = None
    for obj in env.objects:
        if obj.type.name == "AssetBundleManifest":
            manifest_tree = obj.read_typetree()
            break
    if not manifest_tree:
        raise RuntimeError("AssetBundleManifest tidak ditemukan di dalam berkas manifest")

    names_by_id = {int(idx): name for idx, name in manifest_tree.get("AssetBundleNames", [])}
    hashes_by_id = {
        int(idx): _hash_bytes_to_hex(info.get("AssetBundleHash", {}))
        for idx, info in manifest_tree.get("AssetBundleInfos", [])
    }

    entries = []
    seen_folders = {}
    spritesheet_hash = ""
    for bid, bname in names_by_id.items():
        bhash = hashes_by_id.get(bid, "")
        if bname == "spritesheets/heroes":
            spritesheet_hash = bhash
            continue
        if bname.startswith("illusts/"):
            folder = bname.split("/", 1)[1]
        elif bname.startswith("ondemand/illusts/"):
            folder = bname.split("ondemand/illusts/", 1)[1]
        else:
            continue
        folder = folder.strip("/")
        if not folder or "/" in folder or folder in (".", ".."):
            continue
        if folder in seen_folders:
            raise RuntimeError(f"Tabrakan nama folder illusts: {folder} ({seen_folders[folder]} vs {bname})")
        seen_folders[folder] = bname
        entries.append({
            "folder": folder,
            "bundle": bname,
            "hash": bhash,
        })

    entries.sort(key=lambda e: e["folder"])
    digest_src = "\n".join(f"{e['bundle']}\t{e['hash']}" for e in entries).encode("utf-8")
    catalog_hash = hashlib.sha256(digest_src).hexdigest()
    return entries, catalog_hash, spritesheet_hash, len(names_by_id)


def normalize_atlas_and_pages(atlas_text):
    """Normalkan baris halaman .atlas menjadi basename dan kembalikan daftar halaman."""
    lines = atlas_text.splitlines(True)
    out_lines = []
    pages = []
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not PAGE_RE.search(s) or ln[:1].isspace() or ":" in s:
            out_lines.append(ln)
            continue
        nxt = next(
            (lines[j].strip() for j in range(idx + 1, min(len(lines), idx + 5)) if lines[j].strip()),
            "",
        )
        if not re.match(r"^size:", nxt, re.I):
            out_lines.append(ln)
            continue
        base_page = os.path.basename(s.replace("\\", "/"))
        safe_page = re.sub(r"\s+", "_", base_page)
        out_lines.append(ln.replace(s, safe_page, 1))
        pages.append(safe_page)
    return "".join(out_lines), pages


def folder_is_complete(dest):
    """Cek apakah folder model punya .skel/.json, .atlas, dan seluruh PNG halaman yang valid."""
    if not os.path.isdir(dest):
        return False
    files = os.listdir(dest)
    atlases = [f for f in files if f.lower().endswith(".atlas")]
    skels = [f for f in files if f.lower().endswith((".skel", ".json"))]
    if not atlases or not skels:
        return False
    for f in skels:
        if os.path.getsize(os.path.join(dest, f)) == 0:
            return False
    atlas_p = os.path.join(dest, atlases[0])
    try:
        with open(atlas_p, encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except Exception:  # noqa: BLE001
        return False
    _, pages = normalize_atlas_and_pages(txt)
    if not pages:
        return False
    for pg in pages:
        pp = os.path.join(dest, pg)
        if not os.path.exists(pp) or os.path.getsize(pp) <= 100:
            return False
    return True


def fetch_bundle_bytes(entry, base_url, fallback_base_url, dl_dir, offline=False, cached_hash=None):
    """Ambil byte UnityFS bundle dari cache lokal atau CDN (dengan fallback platform)."""
    folder = entry["folder"]
    bname = entry["bundle"]
    bhash = entry["hash"]
    cp = os.path.join(dl_dir, f"{folder}.ab")

    have_valid_cache = (
        os.path.exists(cp)
        and os.path.getsize(cp) > 0
        and (offline or (bhash and cached_hash == bhash))
    )
    if have_valid_cache:
        with open(cp, "rb") as f:
            return f.read(), True

    if offline:
        raise RuntimeError(f"offline: bundle belum ada di cache ({folder}.ab)")

    url = f"{base_url.rstrip('/')}/{bname}"
    try:
        raw = http_get(url, tries=3, timeout=120)
    except Exception:  # noqa: BLE001
        if fallback_base_url and fallback_base_url != base_url:
            raw = http_get(f"{fallback_base_url.rstrip('/')}/{bname}", tries=3, timeout=120)
        else:
            raise

    os.makedirs(dl_dir, exist_ok=True)
    tmp = cp + ".part"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, cp)
    return raw, False


def _match_texture(page_name, total_pages, tex_list):
    """Cocokkan nama halaman atlas ke Texture2D Unity secara akurat tanpa mengambil bg_*."""
    pg_low = page_name.lower()
    stem_low = os.path.splitext(pg_low)[0]

    for tname, obj in tex_list:
        tl = re.sub(r"\s+", "_", tname).lower()
        if tl == stem_low or tl == pg_low:
            return obj

    for tname, obj in tex_list:
        tl = TEX_SUFFIX_RE.sub("", re.sub(r"\s+", "_", tname)).lower()
        if tl == stem_low:
            return obj

    for tname, obj in tex_list:
        tl = re.sub(r"\s+", "_", tname).lower()
        if tl.startswith(stem_low + "."):
            return obj

    if total_pages == 1:
        non_bg = [obj for tname, obj in tex_list if not tname.lower().startswith("bg_")]
        if len(non_bg) == 1:
            return non_bg[0]

    return None


def _is_spine_binary(raw):
    """Deteksi apakah payload TextAsset adalah Spine biner (mis. 3.8.87)."""
    head = raw[:96]
    return bool(re.search(rb"\b(?:3\.[6-9]|4\.[0-3])\.\d+\b", head))


def extract_model(entry, base_url, fallback_base_url, dl_dir, offline, saved_hashes, cached_hashes):
    """Unduh (jika perlu) + ekstrak satu model Spine ke `assets/guardiantales/<folder>`."""
    import UnityPy  # noqa: PLC0415

    warnings.filterwarnings("ignore", category=UserWarning)
    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION

    folder = entry["folder"]
    bhash = entry["hash"]
    dest = os.path.join(OUT, folder)
    stage = os.path.join(OUT, f"{folder}.part")

    if folder_is_complete(dest) and (offline or (bhash and saved_hashes.get(folder) == bhash)):
        return (folder, "cached", bhash, False, None)

    env = None
    try:
        raw, from_cache = fetch_bundle_bytes(
            entry,
            base_url,
            fallback_base_url,
            dl_dir,
            offline=offline,
            cached_hash=cached_hashes.get(folder),
        )
        env = UnityPy.load(io.BytesIO(raw))
        del raw

        skel_assets = {}
        atlas_assets = {}
        json_assets = {}
        tex_list = []

        for obj in env.objects:
            if obj.type.name == "TextAsset":
                try:
                    d = obj.read()
                    n = getattr(d, "m_Name", "") or ""
                    s = getattr(d, "m_Script", b"")
                    if isinstance(s, str):
                        s = s.encode("utf-8", "surrogateescape")
                    else:
                        s = bytes(s)
                    if not n or not s:
                        continue
                    nl = n.lower()
                    if nl.endswith(".skel.bytes"):
                        skel_assets[n[:-6]] = s
                    elif nl.endswith(".skel"):
                        skel_assets[n] = s
                    elif nl.endswith(".atlas.txt"):
                        atlas_assets[n[:-4]] = s.decode("utf-8", "replace")
                    elif nl.endswith(".atlas"):
                        atlas_assets[n] = s.decode("utf-8", "replace")
                    elif nl.endswith(".json") or (s.lstrip()[:1] == b"{" and b'"spine"' in s[:256]):
                        out_j = n if nl.endswith(".json") else f"{n}.json"
                        json_assets[out_j] = s
                    elif _is_spine_binary(s):
                        skel_assets[f"{n}.skel"] = s
                except Exception:  # noqa: BLE001
                    continue
            elif obj.type.name == "Texture2D":
                try:
                    d = obj.read()
                    n = getattr(d, "m_Name", "") or ""
                    if n:
                        tex_list.append((n, obj))
                except Exception:  # noqa: BLE001
                    continue

        if not atlas_assets or (not skel_assets and not json_assets):
            return (folder, "skipped_static", bhash, not from_cache, None)

        atlas_key = next(iter(atlas_assets))
        norm_atlas, req_pages = normalize_atlas_and_pages(atlas_assets[atlas_key])
        if not req_pages:
            return (folder, None, None, not from_cache, f"{folder}: Atlas {atlas_key} tidak menyebut halaman gambar")

        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage, exist_ok=True)

        missing_pages = []
        for pg in req_pages:
            obj = _match_texture(pg, len(req_pages), tex_list)
            if obj is None:
                missing_pages.append(pg)
                continue
            d = obj.read()
            im = d.image.convert("RGBA")
            out_pg = os.path.join(stage, pg)
            im.save(out_pg, "PNG", compress_level=1)
            im.close()
            del im
            if not os.path.exists(out_pg) or os.path.getsize(out_pg) <= 100:
                missing_pages.append(pg)

        if missing_pages:
            return (folder, None, None, not from_cache, f"{folder}: Texture2D tidak ditemukan/kosong: {missing_pages}")

        for sk_name, sk_bytes in skel_assets.items():
            safe_s = re.sub(r"\s+", "_", sk_name)
            with open(os.path.join(stage, safe_s), "wb") as f:
                f.write(sk_bytes)

        if not skel_assets and json_assets:
            jn, jbytes = next(iter(json_assets.items()))
            safe_j = re.sub(r"\s+", "_", jn)
            with open(os.path.join(stage, safe_j), "wb") as f:
                f.write(jbytes)

        safe_a = re.sub(r"\s+", "_", atlas_key)
        with open(os.path.join(stage, safe_a), "wb") as f:
            f.write(norm_atlas.encode("utf-8"))

        if not folder_is_complete(stage):
            return (folder, None, None, not from_cache, f"{folder}: hasil ekstraksi staging tidak lengkap")

        old_dir = os.path.join(OUT, f"{folder}.old")
        shutil.rmtree(old_dir, ignore_errors=True)
        if os.path.exists(dest):
            os.replace(dest, old_dir)
        os.replace(stage, dest)
        shutil.rmtree(old_dir, ignore_errors=True)
        return (folder, "extracted", bhash, not from_cache, None)
    except Exception as e:  # noqa: BLE001
        return (folder, None, None, False, f"{folder}: {str(e)[:140]}")
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        env = None
        gc.collect()


def format_title(slug):
    """Ubah slug underscore menjadi judul rapi bahasa Inggris."""
    parts = [p for p in slug.split("_") if p]
    return " ".join(ACRONYMS.get(p.lower(), p.capitalize()) for p in parts)


def _resolve_base_and_rem(slug, non_kong_slugs):
    """Petakan slug illust ke `(base_slug, remainder, is_kong)` untuk nama dan family."""
    is_kong = slug.endswith("_kong")
    stem = slug[:-5] if is_kong else slug

    if stem.endswith("_myth") and stem[:-5] in non_kong_slugs:
        return stem[:-5], "myth", is_kong
    if stem.endswith("_ascent") and stem[:-7] in non_kong_slugs:
        return stem[:-7], "ascent", is_kong
    if stem in non_kong_slugs:
        return stem, "", is_kong

    prefixes = [p for p in non_kong_slugs if stem.startswith(p + "_")]
    if prefixes:
        base = max(prefixes, key=len)
        return base, stem[len(base) + 1:], is_kong
    return stem, "", is_kong


def build_names_and_families(installed_slugs, source_label):
    """Susun `guardiantales-names.json` dan `guardiantales-family.json` dari daftar slug."""
    non_kong_slugs = {s for s in installed_slugs if not s.endswith("_kong")}
    names = {}
    fam_buckets = {}

    for slug in sorted(installed_slugs):
        base, rem, is_kong = _resolve_base_and_rem(slug, non_kong_slugs)
        base_title = format_title(base)

        if rem == "":
            label = "Kong Art" if is_kong else "Default"
            order = 1 if is_kong else 0
            display = f"{base_title} (Kong Art)" if is_kong else base_title
        elif rem == "myth":
            label = "Myth (Kong Art)" if is_kong else "Myth"
            order = 2
            display = f"{base_title} ({label})"
        elif rem == "ascent":
            label = "Ascent (Kong Art)" if is_kong else "Ascent"
            order = 2
            display = f"{base_title} ({label})"
        else:
            rem_title = format_title(rem)
            label = f"{rem_title} (Kong Art)" if is_kong else rem_title
            order = 3
            display = f"{base_title} ({label})"

        names[slug] = {
            "name": display,
            "character": base_title,
            "variant": label,
            "source": source_label,
        }
        fam_buckets.setdefault(base, []).append({
            "id": f"guardiantales/{slug}",
            "label": label,
            "order": order,
            "slug": slug,
        })

    families = []
    for base, mem in sorted(fam_buckets.items()):
        if len(mem) < 2:
            continue
        mem.sort(key=lambda x: (x["order"], x["slug"]))
        families.append({
            "root": mem[0]["id"],
            "name": format_title(base),
            "members": [{"id": x["id"], "label": x["label"]} for x in mem],
        })
    return names, families


def _load_portraits_atlas(base_url, fallback_base_url, offline, spritesheet_hash, saved_ss_hash):
    """Unduh/baca bundle `spritesheets/heroes` dan kembalikan `(frames_dict, portraits_img)`."""
    import UnityPy  # noqa: PLC0415

    warnings.filterwarnings("ignore", category=UserWarning)
    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION

    ss_path = os.path.join(CACHE, "heroes_spritesheet.ab")
    have_cache = (
        os.path.exists(ss_path)
        and os.path.getsize(ss_path) > 0
        and (offline or (spritesheet_hash and saved_ss_hash == spritesheet_hash))
    )
    if have_cache:
        with open(ss_path, "rb") as f:
            raw = f.read()
    elif offline:
        return {}, None
    else:
        try:
            raw = http_get(f"{base_url.rstrip('/')}/spritesheets/heroes", tries=3, timeout=120)
        except Exception:  # noqa: BLE001
            if fallback_base_url and fallback_base_url != base_url:
                raw = http_get(f"{fallback_base_url.rstrip('/')}/spritesheets/heroes", tries=3, timeout=120)
            else:
                return {}, None
        tmp = ss_path + ".part"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, ss_path)

    env = UnityPy.load(io.BytesIO(raw))
    frames = {}
    portraits_img = None
    for obj in env.objects:
        if obj.type.name == "TextAsset":
            d = obj.read()
            if getattr(d, "m_Name", "") == "portraits":
                s = d.m_Script if isinstance(d.m_Script, str) else bytes(d.m_Script).decode("utf-8", "ignore")
                frames = json.loads(s).get("frames", {})
        elif obj.type.name == "Texture2D":
            d = obj.read()
            if getattr(d, "m_Name", "") == "portraits":
                portraits_img = d.image.convert("RGBA")
    return frames, portraits_img


def _save_webp_atomic(im, out_path):
    """Simpan gambar PIL sebagai WebP secara atomik."""
    tmp = out_path + ".part"
    im.save(tmp, "WEBP", quality=88, method=4)
    os.replace(tmp, out_path)


def _crop_center_square(im, size=200):
    """Potong kotak di tengah gambar dan ubah ukuran menjadi size x size."""
    from PIL import Image  # noqa: PLC0415

    w, h = im.size
    side = min(w, h)
    left = max(0, (w - side) // 2)
    top = max(0, (h - side) // 2)
    cropped = im.crop((left, top, left + side, top + side))
    return cropped.resize((size, size), Image.Resampling.LANCZOS)


def _build_one_thumb(slug, frames, portraits_img, dl_dir, force_regen):
    """Buat thumbnail WebP untuk satu slug illust (portrait spritesheet -> fallback bundle)."""
    import UnityPy  # noqa: PLC0415

    out = os.path.join(THUMBS, f"{slug}.webp")
    if not force_regen and os.path.exists(out) and os.path.getsize(out) > 0:
        return True

    # 1. Cek portraits.json langsung, lalu fallback base slug bila akhiran _kong
    if portraits_img is not None and frames:
        pw, ph = portraits_img.size
        candidates = [slug]
        if slug.endswith("_kong"):
            candidates.append(slug[:-5])
        for cand in candidates:
            rec = frames.get(cand)
            if not isinstance(rec, dict):
                continue
            fr = rec.get("frame", {})
            x = int(fr.get("x", 0))
            y = int(fr.get("y", 0))
            w = int(fr.get("w", 0))
            h = int(fr.get("h", 0))
            if w >= 16 and h >= 16 and x >= 0 and y >= 0 and x + w <= pw and y + h <= ph:
                crop = portraits_img.crop((x, y, x + w, y + h))
                _save_webp_atomic(crop, out)
                crop.close()
                return True

    # 2. Fallback: baca cache bundle -> prefer bg_* lalu illust_*
    ab_path = os.path.join(dl_dir, f"{slug}.ab")
    if not os.path.exists(ab_path):
        return False

    try:
        warnings.filterwarnings("ignore", category=UserWarning)
        UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION
        with open(ab_path, "rb") as f:
            env = UnityPy.load(io.BytesIO(f.read()))
        bg_obj = None
        illust_obj = None
        any_obj = None
        for obj in env.objects:
            if obj.type.name != "Texture2D":
                continue
            d = obj.read()
            tname = (getattr(d, "m_Name", "") or "").lower()
            if any_obj is None:
                any_obj = obj
            if tname == f"bg_{slug}".lower() or (bg_obj is None and tname.startswith("bg_")):
                bg_obj = obj
            elif tname.startswith("illust_") and illust_obj is None:
                illust_obj = obj
        pick = bg_obj or illust_obj or any_obj
        if pick is None:
            return False
        im = pick.read().image.convert("RGBA")
        thumb = _crop_center_square(im, size=200)
        _save_webp_atomic(thumb, out)
        thumb.close()
        im.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def cleanup_part_files(root_dir):
    """Hapus berkas/folder .part sisa yang mungkin tertinggal dari eksekusi sebelumnya."""
    if not os.path.isdir(root_dir):
        return
    for name in os.listdir(root_dir):
        if name.endswith(".part") or name.endswith(".old"):
            p = os.path.join(root_dir, name)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except OSError:
                    pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--offline", action="store_true", help="pakai manifest/bundle cache lokal")
    ap.add_argument("--platform", default="iOS", choices=["iOS", "Android"], help="platform AssetBundles CDN")
    ap.add_argument("--base-url", default=os.environ.get("GT_BASE_URL", ""), help="override URL AssetBundles/<platform>")
    a = ap.parse_args()
    if not (a.check or a.apply):
        a.check = True

    os.makedirs(CACHE, exist_ok=True)
    cleanup_part_files(OUT)
    cleanup_part_files(THUMBS)

    saved = load_state()
    base_url, app_ver = resolve_base_url(
        a.platform,
        override_url=a.base_url.strip() or None,
        offline=a.offline,
        saved=saved,
    )
    fallback_base_url = make_fallback_base_url(base_url, a.platform)

    entries, catalog_hash, ss_hash, total_manifest_bundles = fetch_manifest(
        base_url,
        a.platform,
        offline=a.offline,
    )

    ver = f"{app_ver}:{a.platform.lower()}:{catalog_hash[:12]}"
    changed = ver != saved.get("version")
    source_desc = f"patch.live.guardiantales.com ({a.platform} ASTC v{app_ver})" if a.platform == "iOS" else f"patch.live.guardiantales.com ({a.platform} v{app_ver})"

    installed_before = set()
    if os.path.isdir(OUT):
        installed_before = {
            n for n in os.listdir(OUT)
            if not n.startswith("_") and not n.endswith((".part", ".old"))
            and folder_is_complete(os.path.join(OUT, n))
        }
    skipped_saved = set(saved.get("skippedStatic", []))
    target_folders = {e["folder"] for e in entries}
    missing_targets = target_folders - installed_before - skipped_saved

    expected = len(entries)
    result = {
        "ok": True,
        "version": ver,
        "previous": saved.get("version") or None,
        "changed": changed,
        "clientVersion": app_ver,
        "platform": a.platform,
        "baseUrl": base_url,
        "catalogHash": catalog_hash,
        "manifestBundles": total_manifest_bundles,
        "expected": expected,
        "have": len(installed_before),
        "new": len(missing_targets),
        "source": source_desc,
    }

    if a.check:
        saved.update({
            "checkedAt": int(time.time()),
            "baseUrl": base_url,
            "clientVersion": app_ver,
            "platform": a.platform,
            "catalogHash": catalog_hash,
            "expected": expected,
        })
        save_state(saved)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0

    _log(f"manifest v{app_ver} ({a.platform}, {catalog_hash[:12]}): {len(entries)} bundle target")

    dl_dir = os.path.join(CACHE, "bundles")
    os.makedirs(dl_dir, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)

    saved_hashes = dict(saved.get("hashes", {}))
    cached_hashes = dict(saved.get("cachedHashes", {}))
    new_hashes = {}
    new_cached_hashes = dict(cached_hashes)

    new_ids = []
    fails = []
    skipped_static = []
    extracted_count = 0
    cached_count = 0

    with cf.ThreadPoolExecutor(max_workers=EXTRACT_WORKERS) as ex:
        futs = [
            ex.submit(
                extract_model,
                ent,
                base_url,
                fallback_base_url,
                dl_dir,
                a.offline,
                saved_hashes,
                cached_hashes,
            )
            for ent in entries
        ]
        done = 0
        for fut in cf.as_completed(futs):
            done += 1
            folder, status, bhash, fetched_now, err = fut.result()
            if fetched_now and bhash:
                new_cached_hashes[folder] = bhash
            if status == "extracted":
                extracted_count += 1
                new_hashes[folder] = bhash
                if folder not in installed_before:
                    new_ids.append(f"guardiantales/{folder}")
            elif status == "cached":
                cached_count += 1
                new_hashes[folder] = saved_hashes.get(folder) or bhash
            elif status == "skipped_static":
                skipped_static.append(folder)
            else:
                fails.append(err)
                _log(f"  GAGAL: {err}")

            if done % 25 == 0 or done == len(entries):
                _log(
                    f"  progres {done}/{len(entries)} "
                    f"(baru={extracted_count}, cache={cached_count}, statis={len(skipped_static)}, gagal={len(fails)})"
                )

    installed_now = sorted(
        n for n in os.listdir(OUT)
        if not n.startswith("_") and not n.endswith((".part", ".old"))
        and folder_is_complete(os.path.join(OUT, n))
    )

    names, fam_list = build_names_and_families(installed_now, f"Guardian Tales CDN ({a.platform} ASTC v{app_ver})")
    write_json_atomic(NAMES_FILE, names)
    write_json_atomic(FAMILY_FILE, {"families": fam_list})

    # --- Thumbnails (official portraits -> bundle fallback) -----------------
    os.makedirs(THUMBS, exist_ok=True)
    saved_ss_hash = saved.get("spritesheetHash", "")
    spritesheet_changed = bool(ss_hash and ss_hash != saved_ss_hash)
    frames, portraits_img = _load_portraits_atlas(
        base_url,
        fallback_base_url,
        a.offline,
        ss_hash,
        saved_ss_hash,
    )

    with cf.ThreadPoolExecutor(max_workers=THUMB_WORKERS) as ex:
        list(ex.map(
            lambda s: _build_one_thumb(s, frames, portraits_img, dl_dir, spritesheet_changed),
            installed_now,
        ))
    if portraits_img is not None:
        portraits_img.close()

    manifest = {}
    for slug in installed_now:
        tname = f"{slug}.webp"
        tp = os.path.join(THUMBS, tname)
        if os.path.exists(tp) and os.path.getsize(tp) > 0:
            manifest[f"guardiantales/{slug}"] = tname
    write_json_atomic(MANIFEST_FILE, manifest)

    cleanup_part_files(OUT)
    cleanup_part_files(THUMBS)

    saved.update({
        "version": ver,
        "clientVersion": app_ver,
        "platform": a.platform,
        "baseUrl": base_url,
        "catalogHash": catalog_hash,
        "spritesheetHash": ss_hash,
        "expected": expected,
        "appliedAt": int(time.time()),
        "hashes": new_hashes,
        "cachedHashes": new_cached_hashes,
        "skippedStatic": sorted(skipped_static),
        "installed": installed_now,
        "models": len(installed_now),
        "families": len(fam_list),
        "thumbs": len(manifest),
    })
    save_state(saved)

    result.update({
        "expected": expected,
        "have": len(installed_now),
        "new": 0,
        "downloaded": extracted_count,
        "cached": cached_count,
        "skippedStatic": len(skipped_static),
        "added": len(new_ids),
        "new_ids": sorted(new_ids),
        "new_models": [x.split("/", 1)[1] for x in sorted(new_ids)],
        "names": len(names),
        "families": len(fam_list),
        "thumbs": len(manifest),
        "failedFiles": len(fails),
    })
    _log(
        f"=== selesai: {len(installed_now)} model ({extracted_count} baru, {cached_count} cache, "
        f"{len(skipped_static)} statis), {len(fam_list)} family, {len(manifest)} thumbnail, gagal={len(fails)} ==="
    )
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
