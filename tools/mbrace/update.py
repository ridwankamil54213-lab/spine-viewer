#!/usr/bin/env python3
"""Pembaru M:Brace (Nutaku WebGL / Qookia / Aeons Studio) — Spine 4.1.19 PMA.

Rantai sumber PUBLIK (tanpa cookie / tanpa login):

  1. Status   : https://tp-en-prod.tpmm.cc/api/server/status?clientVersion=1.16
                (JSON terkompresi Snappy mentah) -> `data.assetUrl` CDN CloudFront.
  2. Katalog  : https://tp-en-prod.tpmm.cc/api/game-assets/hash/latest?platform=web
                + https://tp-en-prod.tpmm.cc/api/game-assets/hash/request/latest?platform=web
                (`platform=web` mencakup seluruh bundle Android + ekstra WebGL).
  3. Arsip    : Setiap `.zip` diekstrak dengan password ZipCrypto `test` (fallback tanpa password).
  4. Dekripsi : Header 8-byte `eeab\\x00\\x00\\x80?` -> unshuffle blok 16-byte dengan tabel
                `V6[b & 3]` -> XOR SHA-1 hex lowercase dari stem nama berkas (40 byte) -> `UnityFS`.
  5. Model    : Ekstrak skeleton utama (`skeleton` atau `.skel` terbesar) Spine 4.1.19 PMA.
  6. Nama/Thumb: `Assets/Data/Localization.csv` (kolom `en`) & `Assets/Image/Hero/Portrait/*`
                (+ fallback tekstur model).

Pemakaian:
    /srv/venv-spine/bin/python tools/mbrace/update.py --check
    /srv/venv-spine/bin/python tools/mbrace/update.py --apply
    /srv/venv-spine/bin/python tools/mbrace/update.py --apply --offline
"""
import argparse
import concurrent.futures as cf
import csv
import gc
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import warnings
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.environ.get("MB_OUT", os.path.join(ROOT, "assets", "mbrace"))
DATA = os.path.join(ROOT, "data")
THUMBS = os.environ.get("MB_THUMBS", os.path.join(ROOT, "public", "thumbs", "mbrace"))
CACHE = os.environ.get("MB_CACHE", "/srv/spine-assets/mbrace")
STATE_FILE = os.path.join(CACHE, "state.json")
NAMES_FILE = os.path.join(DATA, "mbrace-names.json")
FAMILY_FILE = os.path.join(DATA, "mbrace-family.json")
MANIFEST_FILE = os.path.join(THUMBS, "_manifest.json")

UNITY_VERSION = "2022.3.62f2"
STATUS_URL = "https://tp-en-prod.tpmm.cc/api/server/status?clientVersion=1.16"
LATEST_URL = "https://tp-en-prod.tpmm.cc/api/game-assets/hash/latest?platform=web"
REQUEST_URL = "https://tp-en-prod.tpmm.cc/api/game-assets/hash/request/latest?platform=web"
DEFAULT_CDN = "https://dr440pq7xvb3z.cloudfront.net/"
ZIP_PWD = b"test"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

EXTRACT_WORKERS = 6
THUMB_WORKERS = 8
PAGE_RE = re.compile(r"\.(png|webp|jpe?g)$", re.I)
TEX_SUFFIX_RE = re.compile(r"\.(rgba4444|rgba32|etc2|astc|png)$", re.I)

EEAB_MASKS = (
    0x07E15D938AF4C26B,
    0x9DB83F52067E4A1C,
    0x563BF1A9D8C2E704,
    0x1593FA2BE7D40C86,
)
EEAB_PERMS = tuple(tuple((m >> (i * 4)) & 0xF for i in range(16)) for m in EEAB_MASKS)

TARGET_CATS_BASE = ("Character", "AVG", "StreamEvent", "Lobby", "Gacha", "Card")


def _log(msg):
    """Tulis log progres ber-timestamp ke stderr agar stdout tetap JSON valid."""
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, tries=3, timeout=120):
    """Unduh URL dengan retry bertingkat."""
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


def snappy_decompress(data):
    """Dekompaf blok Snappy mentah tanpa dependensi C eksternal."""
    i = 0
    n = len(data)
    shift = 0
    while i < n:
        b = data[i]
        i += 1
        if not (b & 0x80):
            break
        shift += 7
    out = bytearray()
    while i < n:
        tag = data[i]
        i += 1
        ttype = tag & 3
        if ttype == 0:
            llen = tag >> 2
            if llen < 60:
                length = llen + 1
            else:
                nb = llen - 59
                length = int.from_bytes(data[i:i + nb], "little") + 1
                i += nb
            out.extend(data[i:i + length])
            i += length
        elif ttype == 1:
            length = ((tag >> 2) & 7) + 4
            offset = ((tag & 0xE0) << 3) | data[i]
            i += 1
            for _ in range(length):
                out.append(out[-offset])
        elif ttype == 2:
            length = (tag >> 2) + 1
            offset = int.from_bytes(data[i:i + 2], "little")
            i += 2
            for _ in range(length):
                out.append(out[-offset])
        else:
            length = (tag >> 2) + 1
            offset = int.from_bytes(data[i:i + 4], "little")
            i += 4
            for _ in range(length):
                out.append(out[-offset])
    return bytes(out)


def load_state():
    """Muat state JSON dari cache."""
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
    """Tulis file JSON secara atomik melalui berkas `.part`."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def cleanup_part_files(root_dir):
    """Bersihkan berkas/folder `.part` dan `.old` sisa."""
    if not os.path.isdir(root_dir):
        return
    for name in os.listdir(root_dir):
        if name.endswith((".part", ".old")):
            p = os.path.join(root_dir, name)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except OSError:
                    pass


def resolve_cdn_url(offline=False, saved=None):
    """Ambil base CDN `assetUrl` dari API status server (Snappy JSON) dengan fallback."""
    saved = saved or {}
    if offline:
        return (saved.get("cdnUrl") or DEFAULT_CDN).rstrip("/") + "/"
    try:
        raw = http_get(STATUS_URL, tries=2, timeout=15)
        try:
            obj = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            obj = json.loads(snappy_decompress(raw).decode("utf-8", "ignore"))
        cdn = (obj.get("data") or {}).get("assetUrl") or ""
        if cdn.startswith("http"):
            return cdn.rstrip("/") + "/"
    except Exception:  # noqa: BLE001
        pass
    return (saved.get("cdnUrl") or DEFAULT_CDN).rstrip("/") + "/"


def fetch_catalogs(offline=False):
    """Unduh (atau baca cache) daftar aset `latest` + `request` WebGL."""
    os.makedirs(CACHE, exist_ok=True)
    latest_path = os.path.join(CACHE, "latest.json")
    request_path = os.path.join(CACHE, "request.json")

    if offline:
        if not (os.path.exists(latest_path) and os.path.exists(request_path)):
            raise RuntimeError("offline: cache latest.json/request.json belum ada")
        with open(latest_path, encoding="utf-8") as f:
            latest = json.load(f)
        with open(request_path, encoding="utf-8") as f:
            req_list = json.load(f)
        return latest, req_list

    latest_raw = http_get(LATEST_URL, timeout=60)
    req_raw = http_get(REQUEST_URL, timeout=60)
    latest = json.loads(latest_raw.decode("utf-8"))
    req_list = json.loads(req_raw.decode("utf-8"))

    for path, raw in ((latest_path, latest_raw), (request_path, req_raw)):
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, path)

    return latest, req_list


def _to_safe_slug(s):
    """Normalkan teks ke ASCII lowercase `[a-z0-9_]`."""
    return re.sub(r"[^a-z0-9_]+", "_", s.lower()).strip("_")


def _derive_folder(cat, stem):
    """Petakan kategori katalog + stem nama berkas menjadi nama folder model unik."""
    sl = _to_safe_slug(stem)
    if cat == "Character":
        return f"char_{sl}"
    if cat == "AVG":
        return f"avg_{sl}"
    if cat == "StreamEvent":
        return sl if sl.startswith("se_") else f"se_{sl}"
    if cat == "Lobby":
        return f"lobby_{sl}"
    if cat == "Gacha":
        return f"gacha_{sl}"
    if cat == "Card":
        return sl if sl.startswith("card_") else f"card_{sl}"
    if cat == "Skill":
        return f"skill_{sl}"
    if cat == "SE":
        return f"vfx_{sl}"
    return f"{cat.lower()}_{sl}"


def collect_spine_targets(latest, req_list, include_vfx=False, include_2d=False):
    """Kumpulkan dan deduplikasi target bundle `.unity3d` Spine dari katalog."""
    allowed = set(TARGET_CATS_BASE)
    if include_vfx:
        allowed.update(("Skill", "SE"))

    # Assets/ didahulukan daripada OnRequestAssets/ saat deduplikasi
    ordered = [(0, x) for x in latest] + [(1, x) for x in req_list]
    raw_by_folder = {}

    for _src_prio, item in ordered:
        lp = item.get("localPath") or ""
        if not lp.lower().endswith(".unity3d"):
            continue
        m = re.match(r"^(Assets|OnRequestAssets)/Spines/([^/]+)/(.+)\.unity3d$", lp, re.I)
        if not m:
            continue
        root_kind, cat, tail = m.group(1), m.group(2), m.group(3)
        if cat not in allowed:
            continue
        stem = os.path.basename(tail)
        folder = _derive_folder(cat, stem)
        is_assets = root_kind == "Assets"
        existing = raw_by_folder.get(folder)
        if existing is None or (is_assets and not existing["isAssets"]):
            raw_by_folder[folder] = {
                "folder": folder,
                "cat": cat,
                "stem": stem,
                "localPath": lp,
                "url": item.get("url") or "",
                "hash": item.get("hash") or "",
                "size": int(item.get("size") or 0),
                "isAssets": is_assets,
            }

    entries = []
    for folder in sorted(raw_by_folder):
        ent = raw_by_folder[folder]
        if not include_2d and ent["cat"] == "Character" and ent["stem"].lower().endswith("_2d"):
            base_folder = _derive_folder("Character", ent["stem"][:-3])
            if base_folder in raw_by_folder:
                continue
        entries.append(ent)

    digest_src = "\n".join(f"{e['folder']}\t{e['hash']}" for e in entries).encode("utf-8")
    catalog_hash = hashlib.sha256(digest_src).hexdigest()
    return entries, catalog_hash


def unzip_inner(zip_bytes=None, zip_path=None):
    """Ekstrak berkas pertama dari arsip ZipCrypto memakai unzip C (fallback zipfile Python)."""
    if zip_path and os.path.exists(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            info = zf.infolist()[0]
            inner_name = info.filename
            if shutil.which("unzip"):
                try:
                    proc = subprocess.run(
                        ["unzip", "-p", "-P", ZIP_PWD.decode("ascii"), zip_path, inner_name],
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                    if len(proc.stdout) == info.file_size or info.file_size == 0:
                        return inner_name, proc.stdout
                except Exception:  # noqa: BLE001
                    pass
            try:
                return inner_name, zf.read(inner_name, pwd=ZIP_PWD)
            except Exception:  # noqa: BLE001
                return inner_name, zf.read(inner_name)

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        info = zf.infolist()[0]
        try:
            return info.filename, zf.read(info.filename, pwd=ZIP_PWD)
        except Exception:  # noqa: BLE001
            return info.filename, zf.read(info.filename)


def decrypt_eeab(stem, raw):
    """Dekripsi berkas AssetBundle berheader `eeab` menjadi `UnityFS` standar."""
    if not raw.startswith(b"eeab") or len(raw) < 8:
        return raw
    body = memoryview(raw)[8:]
    n = len(body)
    nb = n // 16
    full16 = nb * 16
    full64 = (nb // 4) * 64

    out = bytearray(n)
    if full64 > 0:
        for b in range(4):
            perm = EEAB_PERMS[b]
            boff = b * 16
            for j in range(16):
                out[boff + j : full64 : 64] = body[boff + perm[j] : full64 : 64]

    for b in range((nb // 4) * 4, nb):
        perm = EEAB_PERMS[b & 3]
        off = b * 16
        blk = body[off : off + 16]
        for j in range(16):
            out[off + j] = blk[perm[j]]

    if full16 < n:
        out[full16:] = body[full16:]

    key = hashlib.sha1(stem.encode("ascii")).hexdigest().lower().encode("ascii")
    rep = (key * ((n // len(key)) + 1))[:n]
    x = int.from_bytes(out, "little") ^ int.from_bytes(rep, "little")
    return x.to_bytes(n, "little")


def normalize_atlas_and_pages(atlas_text):
    """Normalkan jalur halaman `.atlas` ke basename dan kembalikan daftar PNG halaman."""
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
    """Pastikan folder model memuat `.skel`/`.json`, `.atlas`, dan semua PNG halaman non-kosong."""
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
    try:
        with open(os.path.join(dest, atlases[0]), encoding="utf-8", errors="ignore") as f:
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


def _match_texture(page_name, total_pages, tex_list):
    """Cocokkan nama halaman atlas ke objek `Texture2D` Unity."""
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


def _select_primary_pair(skel_by_stem, json_by_stem, atlas_by_stem):
    """Pilih satu pasangan skeleton utama + atlas apabila bundle berisi banyak skeleton."""
    if not atlas_by_stem:
        return None, None, None

    common_skel = [st for st in skel_by_stem if st in atlas_by_stem]
    if common_skel:
        if "skeleton" in common_skel:
            pick = "skeleton"
        else:
            pick = max(common_skel, key=lambda st: len(skel_by_stem[st][1]))
        sk_name, sk_bytes = skel_by_stem[pick]
        at_name, at_text = atlas_by_stem[pick]
        return sk_name, sk_bytes, (at_name, at_text)

    common_json = [st for st in json_by_stem if st in atlas_by_stem]
    if common_json:
        pick = "skeleton" if "skeleton" in common_json else max(common_json, key=lambda st: len(json_by_stem[st][1]))
        jn_name, jn_bytes = json_by_stem[pick]
        at_name, at_text = atlas_by_stem[pick]
        return jn_name, jn_bytes, (at_name, at_text)

    if len(skel_by_stem) == 1 and len(atlas_by_stem) == 1:
        sk_name, sk_bytes = next(iter(skel_by_stem.values()))
        at_name, at_text = next(iter(atlas_by_stem.values()))
        return sk_name, sk_bytes, (at_name, at_text)

    if len(json_by_stem) == 1 and len(atlas_by_stem) == 1:
        jn_name, jn_bytes = next(iter(json_by_stem.values()))
        at_name, at_text = next(iter(atlas_by_stem.values()))
        return jn_name, jn_bytes, (at_name, at_text)

    return None, None, None


def extract_model(entry, cdn_url, zip_dir, offline, saved_hashes, cached_hashes):
    """Unduh (jika perlu), dekripsi EEAB, dan ekstrak satu model ke `assets/mbrace/<folder>`."""
    import UnityPy  # noqa: PLC0415

    warnings.filterwarnings("ignore", category=UserWarning)
    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION

    folder = entry["folder"]
    ehash = entry["hash"]
    dest = os.path.join(OUT, folder)
    stage = os.path.join(OUT, f"{folder}.part")

    if folder_is_complete(dest) and (offline or (ehash and saved_hashes.get(folder) == ehash)):
        return (folder, "cached", ehash, False, None)

    zp = os.path.join(zip_dir, f"{folder}.zip")
    fetched_now = False
    try:
        have_zip = (
            os.path.exists(zp)
            and os.path.getsize(zp) > 0
            and (offline or (ehash and cached_hashes.get(folder) == ehash))
        )
        if not have_zip:
            if offline:
                return (folder, None, None, False, f"{folder}: offline dan zip belum ada di cache")
            zraw = http_get(cdn_url + entry["url"].lstrip("/"), tries=3, timeout=120)
            os.makedirs(zip_dir, exist_ok=True)
            tmp = zp + ".part"
            with open(tmp, "wb") as f:
                f.write(zraw)
            os.replace(tmp, zp)
            del zraw
            fetched_now = True

        inner_name, inner_bytes = unzip_inner(zip_path=zp)
        stem = os.path.splitext(os.path.basename(inner_name))[0]
        clean_bytes = decrypt_eeab(stem, inner_bytes)
        del inner_bytes
        if not clean_bytes.startswith(b"UnityFS"):
            return (folder, None, None, fetched_now, f"{folder}: gagal dekripsi EEAB (header={clean_bytes[:12]!r})")

        env = UnityPy.load(io.BytesIO(clean_bytes))
        del clean_bytes

        skel_by_stem = {}
        atlas_by_stem = {}
        json_by_stem = {}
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
                        out_n = n[:-6]
                        skel_by_stem[os.path.splitext(out_n)[0].lower()] = (out_n, s)
                    elif nl.endswith(".skel"):
                        skel_by_stem[os.path.splitext(n)[0].lower()] = (n, s)
                    elif nl.endswith(".atlas.txt"):
                        out_n = n[:-4]
                        atlas_by_stem[os.path.splitext(out_n)[0].lower()] = (out_n, s.decode("utf-8", "replace"))
                    elif nl.endswith(".atlas"):
                        atlas_by_stem[os.path.splitext(n)[0].lower()] = (n, s.decode("utf-8", "replace"))
                    elif s.lstrip()[:1] == b"{" and b'"spine"' in s[:256]:
                        out_n = n if nl.endswith(".json") else f"{n}.json"
                        json_by_stem[os.path.splitext(out_n)[0].lower()] = (out_n, s)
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

        sk_name, sk_bytes, at_pair = _select_primary_pair(skel_by_stem, json_by_stem, atlas_by_stem)
        if not sk_name or not at_pair:
            return (folder, None, None, fetched_now, f"{folder}: tidak ditemukan pasangan .skel + .atlas")

        at_name, at_raw_text = at_pair
        norm_atlas, req_pages = normalize_atlas_and_pages(at_raw_text)
        if not req_pages:
            return (folder, None, None, fetched_now, f"{folder}: atlas {at_name} tanpa halaman gambar")

        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage, exist_ok=True)

        missing = []
        for pg in req_pages:
            obj = _match_texture(pg, len(req_pages), tex_list)
            if obj is None:
                missing.append(pg)
                continue
            im = obj.read().image.convert("RGBA")
            out_pg = os.path.join(stage, pg)
            im.save(out_pg, "PNG", compress_level=1)
            im.close()
            del im
            if not os.path.exists(out_pg) or os.path.getsize(out_pg) <= 100:
                missing.append(pg)

        if missing:
            return (folder, None, None, fetched_now, f"{folder}: Texture2D tidak ditemukan: {missing}")

        safe_s = re.sub(r"\s+", "_", sk_name)
        safe_a = re.sub(r"\s+", "_", at_name)
        with open(os.path.join(stage, safe_s), "wb") as f:
            f.write(sk_bytes)
        with open(os.path.join(stage, safe_a), "wb") as f:
            f.write(norm_atlas.encode("utf-8"))

        if not folder_is_complete(stage):
            return (folder, None, None, fetched_now, f"{folder}: verifikasi staging gagal")

        old_dir = os.path.join(OUT, f"{folder}.old")
        shutil.rmtree(old_dir, ignore_errors=True)
        if os.path.exists(dest):
            os.replace(dest, old_dir)
        os.replace(stage, dest)
        shutil.rmtree(old_dir, ignore_errors=True)
        return (folder, "extracted", ehash, fetched_now, None)
    except Exception as e:  # noqa: BLE001
        return (folder, None, None, fetched_now, f"{folder}: {str(e)[:140]}")
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        gc.collect()


def load_localization(latest, cdn_url, offline=False):
    """Unduh/baca `Assets/Data/Localization.csv` dan kembalikan dict `key -> en`."""
    loc_cache = os.path.join(CACHE, "Localization.csv")
    loc_item = next((x for x in latest if x.get("localPath") == "Assets/Data/Localization.csv"), None)

    csv_text = ""
    if offline or not loc_item:
        if os.path.exists(loc_cache):
            with open(loc_cache, encoding="utf-8-sig", errors="ignore") as f:
                csv_text = f.read()
    else:
        loc_hash = loc_item.get("hash") or ""
        state = load_state()
        if os.path.exists(loc_cache) and state.get("locHash") == loc_hash:
            with open(loc_cache, encoding="utf-8-sig", errors="ignore") as f:
                csv_text = f.read()
        else:
            zraw = http_get(cdn_url + loc_item["url"].lstrip("/"), tries=3, timeout=60)
            loc_zip = loc_cache + ".zip.part"
            with open(loc_zip, "wb") as f:
                f.write(zraw)
            del zraw
            try:
                _, inner = unzip_inner(zip_path=loc_zip)
            finally:
                try:
                    os.remove(loc_zip)
                except OSError:
                    pass
            csv_text = inner.decode("utf-8-sig", "ignore")
            tmp = loc_cache + ".part"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(csv_text)
            os.replace(tmp, loc_cache)

    loc = {}
    if csv_text:
        reader = csv.reader(io.StringIO(csv_text))
        header = next(reader, [])
        en_idx = header.index("en") if "en" in header else 1
        for row in reader:
            if row and row[0] and len(row) > en_idx:
                val = row[en_idx].strip()
                if val:
                    loc[row[0].strip()] = val
    return loc, (loc_item.get("hash") if loc_item else "")


def _strip_avatar_prefix(val):
    """Bersihkan prefiks `Avatar of ` dari entri lokalisasi avatar."""
    return re.sub(r"^Avatar\s+of\s+", "", val.strip(), flags=re.I)


def _resolve_entity_name(uid, loc):
    """Cari nama Inggris hero/goddess/boss/minion dari `Localization.csv`."""
    num = int(uid) if uid.isdigit() else 0
    if 2000 <= num < 3000:
        av = loc.get(f"avatar_name_{uid}", "")
        if av:
            return _strip_avatar_prefix(av)
        gname = loc.get(f"Goddess_name_{uid}", "")
        if gname and not re.fullmatch(r"Goddess\s+\d+", gname, re.I):
            return gname
        return f"Goddess {uid}"

    if 5000 <= num < 5100:
        bname = loc.get(f"ActivityBossName_{uid}", "")
        if bname:
            return bname
        return f"Boss {uid}"

    for key in (f"HeroName_{uid}", f"HERO_{uid}_Name", f"avatar_name_{uid}"):
        val = loc.get(key, "")
        if val:
            return _strip_avatar_prefix(val)

    if 3000 <= num < 4000:
        return f"Minion {uid}"
    if 5100 <= num < 6000:
        return f"Mob {uid}"
    if 1000 <= num < 2000:
        return f"Hero {uid}"
    return f"Unit {uid}"


def _resolve_skin_name(uid, skin_code, char_name, loc):
    """Cari nama kostum Inggris untuk skin `<uid>_S01` dll."""
    sc_low = skin_code.lower()
    sc_up = skin_code.upper()
    snum = str(int(skin_code[1:])) if skin_code[1:].isdigit() else skin_code[1:]

    for key in (
        f"Lobby_GachaBtn_Skin_{uid}_{sc_low}",
        f"SkinName_{uid}_{sc_up}",
        f"SkinName_{uid}_{snum}",
        f"avatar_name_{uid}_S{snum}",
    ):
        val = loc.get(key, "")
        if not val:
            continue
        cleaned = _strip_avatar_prefix(val)
        cleaned = re.sub(rf"^{re.escape(char_name)}\s*:\s*", "", cleaned, flags=re.I).strip()
        if cleaned:
            return cleaned
    return f"Skin {sc_up}"


def build_names_and_families(folders, loc):
    """Susun `mbrace-names.json` dan `mbrace-family.json` dari daftar folder terpasang."""
    names = {}
    fam_buckets = {}

    for folder in sorted(folders):
        char_name = folder
        variant = "Default"
        fam_key = None
        fam_title = None
        order = 9

        # 1. Character / Boss / Goddess / Minion
        m_char = re.match(r"^char_(\d+)(?:_(s\d+))?(?:_lv(\d+))?$", folder)
        m_mob = re.match(r"^char_(\d+)_([a-z0-9_]+)$", folder)
        m_se = re.match(r"^se_(\d+)_([a-z0-9_]+)$", folder)
        m_lobby = re.match(r"^lobby_entry_streamevent_(\d+)_(\d+)$", folder)
        m_avg = re.match(r"^avg_(hcg_(?:main_)?\d+)_spine(\d+)$", folder)
        m_card = re.match(r"^card_(\d+)_([a-z0-9_]+)$", folder)

        if m_char:
            uid, skin_code, lv = m_char.group(1), m_char.group(2), m_char.group(3)
            char_name = _resolve_entity_name(uid, loc)
            fam_key = f"unit_{uid}"
            fam_title = char_name
            if skin_code and lv:
                skin_title = _resolve_skin_name(uid, skin_code, char_name, loc)
                variant = f"{skin_title} · Lv{lv}"
                order = 2
            elif lv:
                variant = f"Standing Lv{lv}"
                order = int(lv) - 1
            elif skin_code:
                skin_title = _resolve_skin_name(uid, skin_code, char_name, loc)
                variant = f"{skin_title} · Battle"
                order = 6
            else:
                variant = "Battle"
                order = 5
            display = char_name if variant == "Standing Lv1" else f"{char_name} — {variant}"
        elif m_mob:
            uid, rest = m_mob.group(1), m_mob.group(2)
            char_name = _resolve_entity_name(uid, loc)
            fam_key = f"unit_{uid}"
            fam_title = char_name
            mm = re.match(r"^([a-z])_mobs$", rest)
            variant = f"Mob {mm.group(1).upper()}" if mm else " ".join(w.capitalize() for w in rest.split("_"))
            order = 7
            display = f"{char_name} — {variant}"
        elif folder == "char_centertower":
            char_name = "Center Tower"
            variant = "Structure"
            display = "Center Tower"
        elif m_se:
            uid = m_se.group(1)
            char_name = _resolve_entity_name(uid, loc)
            fam_key = f"unit_{uid}"
            fam_title = char_name
            tag = loc.get(f"Album_StreamEvent_Tag_SE_{uid}", "")
            variant = f"Stream Event · {tag}" if tag else "Stream Event"
            order = 3
            display = f"{char_name} — {variant}"
        elif m_lobby:
            ev_num, uid = m_lobby.group(1), m_lobby.group(2)
            char_name = _resolve_entity_name(uid, loc)
            fam_key = f"unit_{uid}"
            fam_title = char_name
            variant = f"Lobby Banner #{int(ev_num)}"
            order = 4
            display = f"{char_name} — {variant}"
        elif m_avg:
            base_hcg, part = m_avg.group(1), m_avg.group(2)
            char_name = " ".join("HCG" if p == "hcg" else p.capitalize() for p in base_hcg.split("_"))
            variant = f"Scene {part}"
            fam_key = base_hcg
            fam_title = char_name
            order = int(part)
            display = f"{char_name} — {variant}"
        elif m_card:
            cid, kind = m_card.group(1), m_card.group(2)
            char_name = f"Card {cid}"
            variant = "BG" if kind == "bg" else kind.capitalize()
            fam_key = f"card_{cid}"
            fam_title = char_name
            order = 1 if kind == "bg" else 0
            display = f"{char_name} — {variant}"
        elif folder.startswith("gacha_"):
            char_name = "Gacha Animation"
            variant = "Rare" if "rare" in folder else "Normal"
            fam_key = "gacha_anim"
            fam_title = char_name
            order = 1 if "rare" in folder else 0
            display = f"{char_name} — {variant}"
        else:
            char_name = " ".join(w.capitalize() for w in folder.split("_"))
            display = char_name

        names[folder] = {
            "name": display,
            "character": char_name,
            "variant": variant,
            "source": "M:Brace CDN (Localization.csv)",
        }
        if fam_key:
            fam_buckets.setdefault(fam_key, {"name": fam_title, "members": []})["members"].append({
                "id": f"mbrace/{folder}",
                "label": variant,
                "order": order,
                "folder": folder,
            })

    families = []
    for fam_key in sorted(fam_buckets):
        bucket = fam_buckets[fam_key]
        mem = bucket["members"]
        if len(mem) < 2:
            continue
        mem.sort(key=lambda x: (x["order"], x["folder"]))
        families.append({
            "root": mem[0]["id"],
            "name": bucket["name"],
            "members": [{"id": x["id"], "label": x["label"]} for x in mem],
        })
    return names, families


def _build_image_index(latest, req_list):
    """Petakan nama stem lowercase gambar ke entri katalog resmi."""
    idx = {}
    for _prio, x in [(0, i) for i in latest] + [(1, i) for i in req_list]:
        lp = x.get("localPath") or ""
        if not lp.startswith("Assets/Image/") or not lp.lower().endswith(".png"):
            continue
        stem = os.path.splitext(os.path.basename(lp))[0].lower()
        if stem not in idx:
            idx[stem] = x
    return idx


def _thumb_candidates(folder):
    """Susun daftar kunci gambar potret resmi secara berurutan untuk sebuah folder model."""
    cands = []
    m_cs = re.match(r"^char_(\d+)_(s\d+)_lv(\d+)$", folder)
    m_cl = re.match(r"^char_(\d+)_lv(\d+)$", folder)
    m_cs0 = re.match(r"^char_(\d+)_(s\d+)$", folder)
    m_cb = re.match(r"^char_(\d+)(?:_.*)?$", folder)
    m_se = re.match(r"^se_(\d+)_", folder)
    m_lb = re.match(r"^lobby_entry_streamevent_\d+_(\d+)$", folder)
    m_avg = re.match(r"^avg_(hcg_(?:main_)?\d+)_spine", folder)

    if m_cs:
        uid, sc, lv = m_cs.group(1), m_cs.group(2), m_cs.group(3)
        cands += [f"portrait_{uid}_{sc}_lv{lv}", f"herocard_{uid}_{sc}_lv{lv}", f"portrait_{uid}_{sc}_lv1", f"portrait_{uid}_lv{lv}", f"portrait_{uid}_lv1"]
    elif m_cl:
        uid, lv = m_cl.group(1), m_cl.group(2)
        cands += [f"portrait_{uid}_lv{lv}", f"herocard_{uid}_lv{lv}", f"goddesscard_{uid}_lv{lv}", f"portrait_{uid}_lv1", f"goddesscard_{uid}_lv1"]
    elif m_cs0:
        uid, sc = m_cs0.group(1), m_cs0.group(2)
        cands += [f"portrait_{uid}_{sc}_lv1", f"herocard_{uid}_{sc}_lv1", f"portrait_{uid}_lv1"]
    elif m_cb:
        uid = m_cb.group(1)
        cands += [f"portrait_{uid}_lv1", f"herocard_{uid}_lv1", f"goddesscard_{uid}_lv1", f"eventboss_bossbanner_{uid}"]
    elif m_se:
        uid = m_se.group(1)
        cands += [f"portrait_{uid}_lv1", f"herocard_{uid}_lv1"]
    elif m_lb:
        uid = m_lb.group(1)
        cands += [f"portrait_{uid}_lv1", f"herocard_{uid}_lv1"]
    elif m_avg:
        cands += [f"album_{m_avg.group(1)}"]
    return cands


def _save_webp_atomic(im, out_path):
    """Simpan gambar PIL WebP secara atomik."""
    tmp = out_path + ".part"
    im.save(tmp, "WEBP", quality=85, method=4)
    os.replace(tmp, out_path)


def _generate_one_thumb(folder, img_idx, cdn_url, img_cache_dir, offline, force):
    """Bangun satu thumbnail WebP dari potret resmi atau fallback tekstur model."""
    from PIL import Image  # noqa: PLC0415

    out = os.path.join(THUMBS, f"{folder}.webp")
    if not force and os.path.exists(out) and os.path.getsize(out) > 0:
        return True

    pick_item = next((img_idx[k] for k in _thumb_candidates(folder) if k in img_idx), None)
    if pick_item is not None:
        key_hash = pick_item.get("hash") or "nohash"
        cp = os.path.join(img_cache_dir, f"{pick_item['fileName']}_{key_hash[:8]}.zip")
        try:
            if os.path.exists(cp) and os.path.getsize(cp) > 0:
                have_file = True
            elif not offline:
                zraw = http_get(cdn_url + pick_item["url"].lstrip("/"), tries=3, timeout=60)
                os.makedirs(img_cache_dir, exist_ok=True)
                tmp_z = cp + ".part"
                with open(tmp_z, "wb") as f:
                    f.write(zraw)
                os.replace(tmp_z, cp)
                del zraw
                have_file = True
            else:
                have_file = False

            if have_file:
                with open(cp, "rb") as f:
                    sig = f.read(2)
                if sig == b"PK":
                    _, png_bytes = unzip_inner(zip_path=cp)
                else:
                    with open(cp, "rb") as f:
                        png_bytes = f.read()
                with Image.open(io.BytesIO(png_bytes)) as im:
                    im = im.convert("RGBA")
                    im.thumbnail((320, 420), Image.Resampling.LANCZOS)
                    _save_webp_atomic(im, out)
                return True
        except Exception:  # noqa: BLE001
            pass

    # Fallback: tekstur PNG terbesar di folder aset model
    mdir = os.path.join(OUT, folder)
    pngs = [
        os.path.join(mdir, f) for f in os.listdir(mdir)
        if f.lower().endswith(".png") and os.path.getsize(os.path.join(mdir, f)) > 100
    ]
    if not pngs:
        return False
    best_png = max(pngs, key=os.path.getsize)
    try:
        with Image.open(best_png) as im:
            im = im.convert("RGBA")
            w, h = im.size
            side = min(w, h)
            left = max(0, (w - side) // 2)
            top = max(0, (h - side) // 2)
            crop = im.crop((left, top, left + side, top + side))
            thumb = crop.resize((256, 256), Image.Resampling.LANCZOS)
            _save_webp_atomic(thumb, out)
            crop.close()
            thumb.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--offline", action="store_true", help="pakai katalog dan arsip cache lokal")
    ap.add_argument("--include-vfx", action="store_true", help="ikutkan Spines/Skill dan Spines/SE")
    ap.add_argument("--include-2d", action="store_true", help="ikutkan duplikat *_2D.unity3d")
    a = ap.parse_args()
    if not (a.check or a.apply):
        a.check = True

    os.makedirs(CACHE, exist_ok=True)
    cleanup_part_files(OUT)
    cleanup_part_files(THUMBS)

    saved = load_state()
    cdn_url = resolve_cdn_url(offline=a.offline, saved=saved)
    latest, req_list = fetch_catalogs(offline=a.offline)
    entries, catalog_hash = collect_spine_targets(
        latest,
        req_list,
        include_vfx=a.include_vfx,
        include_2d=a.include_2d,
    )

    ver = f"web:{catalog_hash[:12]}"
    changed = ver != saved.get("version")

    installed_before = set()
    if os.path.isdir(OUT):
        installed_before = {
            n for n in os.listdir(OUT)
            if not n.startswith("_") and not n.endswith((".part", ".old"))
            and folder_is_complete(os.path.join(OUT, n))
        }
    target_folders = {e["folder"] for e in entries}
    missing = target_folders - installed_before

    expected = len(entries)
    result = {
        "ok": True,
        "version": ver,
        "previous": saved.get("version") or None,
        "changed": changed,
        "cdnUrl": cdn_url,
        "catalogHash": catalog_hash,
        "expected": expected,
        "have": len(installed_before),
        "new": len(missing),
        "source": "tp-en-prod.tpmm.cc + CloudFront (ZipCrypto + EEAB)",
    }

    if a.check:
        saved.update({
            "checkedAt": int(time.time()),
            "cdnUrl": cdn_url,
            "catalogHash": catalog_hash,
            "expected": expected,
        })
        save_state(saved)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0

    _log(f"katalog WebGL ({catalog_hash[:12]}): {len(entries)} bundle target")

    zip_dir = os.path.join(CACHE, "zips")
    os.makedirs(zip_dir, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)

    saved_hashes = dict(saved.get("hashes", {}))
    cached_hashes = dict(saved.get("cachedHashes", {}))
    new_hashes = {}
    new_cached_hashes = dict(cached_hashes)

    new_ids = []
    fails = []
    extracted_count = 0
    cached_count = 0

    with cf.ThreadPoolExecutor(max_workers=EXTRACT_WORKERS) as ex:
        futs = [
            ex.submit(
                extract_model,
                ent,
                cdn_url,
                zip_dir,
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
                    new_ids.append(f"mbrace/{folder}")
            elif status == "cached":
                cached_count += 1
                new_hashes[folder] = saved_hashes.get(folder) or bhash
            else:
                fails.append(err)
                _log(f"  GAGAL: {err}")

            if done % 25 == 0 or done == len(entries):
                _log(
                    f"  progres {done}/{len(entries)} "
                    f"(baru={extracted_count}, cache={cached_count}, gagal={len(fails)})"
                )

    installed_now = sorted(
        n for n in os.listdir(OUT)
        if not n.startswith("_") and not n.endswith((".part", ".old"))
        and folder_is_complete(os.path.join(OUT, n))
    )

    loc, loc_hash = load_localization(latest, cdn_url, offline=a.offline)
    names, fam_list = build_names_and_families(installed_now, loc)
    write_json_atomic(NAMES_FILE, names)
    write_json_atomic(FAMILY_FILE, {"families": fam_list})

    os.makedirs(THUMBS, exist_ok=True)
    img_idx = _build_image_index(latest, req_list)
    img_cache_dir = os.path.join(CACHE, "portraits")
    os.makedirs(img_cache_dir, exist_ok=True)

    with cf.ThreadPoolExecutor(max_workers=THUMB_WORKERS) as ex:
        list(ex.map(
            lambda s: _generate_one_thumb(s, img_idx, cdn_url, img_cache_dir, a.offline, False),
            installed_now,
        ))

    manifest = {}
    for folder in installed_now:
        tname = f"{folder}.webp"
        tp = os.path.join(THUMBS, tname)
        if os.path.exists(tp) and os.path.getsize(tp) > 0:
            manifest[f"mbrace/{folder}"] = tname
    write_json_atomic(MANIFEST_FILE, manifest)

    cleanup_part_files(OUT)
    cleanup_part_files(THUMBS)

    saved.update({
        "version": ver,
        "cdnUrl": cdn_url,
        "catalogHash": catalog_hash,
        "locHash": loc_hash,
        "expected": expected,
        "appliedAt": int(time.time()),
        "hashes": new_hashes,
        "cachedHashes": new_cached_hashes,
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
        "added": len(new_ids),
        "new_ids": sorted(new_ids),
        "new_models": [x.split("/", 1)[1] for x in sorted(new_ids)],
        "names": len(names),
        "families": len(fam_list),
        "thumbs": len(manifest),
        "failedFiles": len(fails),
    })
    _log(
        f"=== selesai: {len(installed_now)} model ({extracted_count} baru, {cached_count} cache), "
        f"{len(fam_list)} family, {len(manifest)} thumbnail, gagal={len(fails)} ==="
    )
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
