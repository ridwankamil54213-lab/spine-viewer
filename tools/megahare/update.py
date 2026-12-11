#!/usr/bin/env python3
"""Pembaru Megaha:Re (Nutaku) — Spine 4.2.43 dari CDN resmi WebGL Addressables.

Rantai sumber PUBLIK (browser headers saja, tanpa cookie):

  1. Settings : cdn.plum-megahare.net/prod/webgl/nutaku/StreamingAssets/aa/settings.json
                -> stem katalog remote (contoh `catalog_1.25.0`).
  2. Hash/Bin : cdn.plum-megahare.net/prod/res/WebGL/<stem>.hash + <stem>.bin
                Katalog biner memakai `EncryptedAssetBundleRequestOptions`;
                diparse via `addressablestools` dengan alias ke
                `AssetBundleRequestOptions`.
  3. CDN Hash : CalcHashName dari `BCUL.Addressables.dll`:
                h128 = Unity Hash128(SpookyHashV2_Short_u32(crc)) lowercase hex
                url_hash = SHA256(f"{fname}+{h128}+ria_gpl_ab")
                {AM.RemoteAssetRootURL} -> prod/res/WebGL/<url_hash>
                {RuntimePath}           -> prod/webgl/nutaku/StreamingAssets/aa/WebGL/<url_hash>
  4. Bundle   : File asli diawali decoy prefix (~100-350 B) lalu header `UnityFS\\0`.
                Buang prefix sebelum `UnityPy.load(...)`. Straight-alpha (`4.2.43`).
  5. Atlas    : Nama halaman di .atlas mengandung subdirektori (mis.
                `unit_anm_00000100.2048/texture_00.png`), dinormalkan menjadi
                basename `texture_00.png`.

Pemakaian:
    /srv/venv-spine/bin/python tools/megahare/update.py --check
    /srv/venv-spine/bin/python tools/megahare/update.py --apply
    /srv/venv-spine/bin/python tools/megahare/update.py --apply --offline
"""
import argparse
import concurrent.futures as cf
import gc
import hashlib
import io
import json
import os
import re
import struct
import sys
import time
import urllib.request
import warnings

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.environ.get("MH_OUT", os.path.join(ROOT, "assets", "megahare"))
DATA = os.path.join(ROOT, "data")
THUMBS = os.environ.get("MH_THUMBS", os.path.join(ROOT, "public", "thumbs", "megahare"))
CACHE = os.environ.get("MH_CACHE", "/srv/spine-assets/megahare")
STATE_FILE = os.path.join(CACHE, "state.json")
CATALOG_FILE = os.path.join(CACHE, "catalog.bin")
NAMES_FILE = os.path.join(DATA, "megahare-names.json")
FAMILY_FILE = os.path.join(DATA, "megahare-family.json")
MANIFEST_FILE = os.path.join(THUMBS, "_manifest.json")

SETTINGS_URL = "https://cdn.plum-megahare.net/prod/webgl/nutaku/StreamingAssets/aa/settings.json"
REMOTE_RES_BASE = "https://cdn.plum-megahare.net/prod/res/WebGL"
RUNTIME_AA_BASE = "https://cdn.plum-megahare.net/prod/webgl/nutaku/StreamingAssets/aa/WebGL"
UNITY_VERSION = "2022.3.62f2"
SALT = "ria_gpl_ab"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Origin": "https://prod.megahare.com",
    "Referer": "https://prod.megahare.com/",
}

EXTRACT_WORKERS = 4
ICON_WORKERS = 8
PAGE_RE = re.compile(r"\.(png|webp|jpe?g)$", re.I)

MASK64 = (1 << 64) - 1
SC_CONST = 0xDEADBEEFDEADBEEF


def _log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, tries=3, timeout=120):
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


def _rot64(x, k):
    return ((x << k) | (x >> (64 - k))) & MASK64


def _short_end(h0, h1, h2, h3):
    h3 ^= h2; h2 = _rot64(h2, 15); h3 = (h3 + h2) & MASK64
    h0 ^= h3; h3 = _rot64(h3, 52); h0 = (h0 + h3) & MASK64
    h1 ^= h0; h0 = _rot64(h0, 26); h1 = (h1 + h0) & MASK64
    h2 ^= h1; h1 = _rot64(h1, 51); h2 = (h2 + h1) & MASK64
    h3 ^= h2; h2 = _rot64(h2, 28); h3 = (h3 + h2) & MASK64
    h0 ^= h3; h3 = _rot64(h3, 9);  h0 = (h0 + h3) & MASK64
    h1 ^= h0; h0 = _rot64(h0, 47); h1 = (h1 + h0) & MASK64
    h2 ^= h1; h1 = _rot64(h1, 54); h2 = (h2 + h1) & MASK64
    h3 ^= h2; h2 = _rot64(h2, 32); h3 = (h3 + h2) & MASK64
    h0 ^= h3; h3 = _rot64(h3, 25); h0 = (h0 + h3) & MASK64
    h1 ^= h0; h0 = _rot64(h0, 63); h1 = (h1 + h0) & MASK64
    return h0, h1, h2, h3


def calc_hash_name(internal_id, crc):
    """Hitung SHA-256 nama berkas CDN dari internal_id bundle + CRC32."""
    fname = internal_id.rsplit("/", 1)[-1]
    a, b, c, d = 0, 0, SC_CONST, SC_CONST
    d = (d + (4 << 56)) & MASK64
    c = (c + (crc & 0xFFFFFFFF)) & MASK64
    a, b, c, d = _short_end(a, b, c, d)
    h128 = struct.pack("<QQ", a, b).hex()
    return hashlib.sha256(f"{fname}+{h128}+{SALT}".encode("utf-8")).hexdigest()


def bundle_url(internal_id, crc):
    h = calc_hash_name(internal_id, crc)
    base = REMOTE_RES_BASE if "{AM.RemoteAssetRootURL}" in internal_id else RUNTIME_AA_BASE
    return h, f"{base}/{h}"


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(d):
    os.makedirs(CACHE, exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def fetch_catalog_meta(offline=False, saved=None):
    saved = saved or {}
    if offline:
        return (
            saved.get("catalogStem") or "catalog_cached",
            saved.get("catalogHash") or "offline",
        )
    settings = json.loads(http_get(SETTINGS_URL, timeout=30).decode("utf-8"))
    stem = "catalog_1.25.0"
    for loc in settings.get("m_CatalogLocations", []):
        iid = loc.get("m_InternalId", "")
        if "RemoteAssetRootURL" in iid and iid.endswith(".hash"):
            stem = iid.rsplit("/", 1)[-1][:-5]
            break
    cat_hash = http_get(f"{REMOTE_RES_BASE}/{stem}.hash", timeout=30).decode("utf-8").strip()
    return stem, cat_hash


def load_catalog_binary(stem, cat_hash, offline=False, saved=None):
    saved = saved or {}
    have_cached = (
        os.path.exists(CATALOG_FILE)
        and os.path.getsize(CATALOG_FILE) > 0
        and saved.get("catalogStem") == stem
        and saved.get("catalogHash") == cat_hash
    )
    if offline or have_cached:
        with open(CATALOG_FILE, "rb") as f:
            raw = f.read()
    else:
        raw = http_get(f"{REMOTE_RES_BASE}/{stem}.bin", timeout=180)
        os.makedirs(CACHE, exist_ok=True)
        tmp = CATALOG_FILE + ".part"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, CATALOG_FILE)

    from addressablestools import DecoderRegistry, parse_binary  # noqa: PLC0415

    reg = DecoderRegistry()
    reg.alias(
        "BCUL.Addressables; BCUL.AddressablesManager.ResourceProviders.EncryptedAssetBundleRequestOptions",
        "Unity.ResourceManager; UnityEngine.ResourceManagement.ResourceProviders.AssetBundleRequestOptions",
    )
    return parse_binary(raw, registry=reg)


def _format_folder_and_name(cat_dir, leaf):
    """Petakan kategori + subfolder asset -> (folder_disk, label_tampil)."""
    if cat_dir in ("UnitSpine", "UnitSpineGeneral", "UnitSpineHide"):
        suffix = re.sub(r"^unit_spine_", "", leaf, flags=re.I)
        prefix = "unit" if cat_dir in ("UnitSpine", "UnitSpineGeneral") else "unithide"
        return f"{prefix}_{suffix}", f"Unit {suffix}"
    if cat_dir in ("UnitStillSpine", "UnitStillSpineHide"):
        suffix = re.sub(r"^event_still_spine_", "", leaf, flags=re.I)
        prefix = "still" if cat_dir == "UnitStillSpine" else "stillhide"
        return f"{prefix}_{suffix}", f"Event Still {suffix}"
    if cat_dir in ("CustomerSpine",):
        suffix = re.sub(r"^customer_spine_", "", leaf, flags=re.I)
        return f"customer_{suffix}", f"Customer {suffix}"
    if cat_dir in ("ForestSpine",):
        suffix = re.sub(r"^forestbeast_spine_", "", leaf, flags=re.I)
        return f"forest_{suffix}", f"Forest Beast {suffix}"
    if cat_dir in ("KeyVisualSpine", "KeyVisualSpineGeneral"):
        suffix = re.sub(r"^keyvisual_spine_", "", leaf, flags=re.I)
        prefix = "keyvisual" if cat_dir == "KeyVisualSpine" else "keyvisualgen"
        return f"{prefix}_{suffix}", f"Key Visual {suffix}"
    if cat_dir in ("GoddessSpine", "GoddessSpineGeneral"):
        suffix = re.sub(r"^goddess_spine_", "", leaf, flags=re.I)
        prefix = "goddess" if cat_dir == "GoddessSpine" else "goddessgen"
        return f"{prefix}_{suffix}", f"Goddess {suffix}"
    return None, None


def collect_spine_entries(cat, include_all=False):
    """Kumpulkan model Spine unik dari catalog.bin."""
    raw_by_cat = {}
    for _key, locs in cat.resources.items():
        for loc in locs:
            iid = getattr(loc, "internal_id", "") or ""
            low = iid.lower()
            parts = iid.split("/")
            if len(parts) < 5 or parts[0] != "Assets" or parts[1] != "AddressableAssets":
                continue
            cat_dir = parts[2]
            leaf = parts[3]
            is_skel = low.endswith(".skel.bytes") or low.endswith(".skel")
            is_goddess_json = cat_dir in ("GoddessSpine", "GoddessSpineGeneral") and low.endswith(".json")
            if not (is_skel or is_goddess_json):
                continue
            deps = []
            for d in (getattr(loc, "dependencies", None) or []):
                biid = getattr(d, "internal_id", "") or ""
                data = getattr(d, "data", None)
                if biid.endswith(".bundle") and data is not None:
                    deps.append((biid, int(data.crc), int(data.bundle_size)))
            if not deps:
                continue
            raw_by_cat.setdefault(cat_dir, {})
            if leaf not in raw_by_cat[cat_dir]:
                raw_by_cat[cat_dir][leaf] = (iid, deps)

    entries = []
    seen_folders = set()

    ordered_cats = ["UnitSpine", "UnitSpineGeneral", "UnitStillSpine", "CustomerSpine", "ForestSpine", "KeyVisualSpine", "GoddessSpine"]
    if include_all:
        ordered_cats += ["UnitSpineHide", "UnitStillSpineHide", "KeyVisualSpineGeneral", "GoddessSpineGeneral"]

    unit_spine_leaves = set(raw_by_cat.get("UnitSpine", {}).keys())

    for cat_dir in ordered_cats:
        items = raw_by_cat.get(cat_dir, {})
        for leaf in sorted(items):
            if not include_all and cat_dir == "UnitSpineGeneral" and leaf in unit_spine_leaves:
                continue
            folder, display_name = _format_folder_and_name(cat_dir, leaf)
            if not folder or folder in seen_folders:
                continue
            seen_folders.add(folder)
            iid, deps = items[leaf]
            entries.append({
                "folder": folder,
                "name": display_name,
                "catDir": cat_dir,
                "leaf": leaf,
                "iid": iid,
                "deps": deps,
            })

    return entries


def collect_unit_icons(cat):
    """Peta unit_<8digit> -> daftar deps ikon untuk thumbnail."""
    icons = {}
    for _key, locs in cat.resources.items():
        for loc in locs:
            iid = getattr(loc, "internal_id", "") or ""
            m = re.match(
                r"^Assets/AddressableAssets/Textures/(Unit|UnitGeneral)/Icon/unit_icon_(\d+)\.png$",
                iid,
                re.I,
            )
            if not m:
                continue
            kind, uid = m.group(1), m.group(2)
            deps = []
            for d in (getattr(loc, "dependencies", None) or []):
                biid = getattr(d, "internal_id", "") or ""
                data = getattr(d, "data", None)
                if biid.endswith(".bundle") and data is not None:
                    deps.append((biid, int(data.crc)))
            if not deps:
                continue
            if uid not in icons or kind == "Unit":
                icons[uid] = (iid, deps[0])
    return icons


def normalize_atlas_and_pages(atlas_text):
    """Normalkan baris halaman di .atlas ke basename dan kembalikan daftar page."""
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
    """Cek apakah folder sudah punya .skel/.json, .atlas, dan semua halaman PNG non-kosong."""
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
        txt = open(atlas_p, "r", encoding="utf-8", errors="ignore").read()
    except Exception:  # noqa: BLE001
        return False
    _, pages = normalize_atlas_and_pages(txt)
    if not pages:
        return False
    for pg in pages:
        pp = os.path.join(dest, pg)
        if not os.path.exists(pp) or os.path.getsize(pp) == 0:
            return False
    return True


def fetch_bundle_bytes(biid, crc, dl_dir, offline=False):
    h, url = bundle_url(biid, crc)
    cp = os.path.join(dl_dir, h)
    if os.path.exists(cp) and os.path.getsize(cp) > 0:
        with open(cp, "rb") as f:
            return f.read()
    if offline:
        raise RuntimeError(f"offline: bundle belum ada di cache ({h})")
    raw = http_get(url, timeout=180)
    tmp = cp + ".part"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, cp)
    return raw


def unwrap_unityfs(raw):
    idx = raw.find(b"UnityFS\x00", 8)
    if idx < 0:
        idx = raw.find(b"UnityFS\x00", 0, 16384)
    return raw[idx:] if idx >= 0 else None


def extract_model(entry, dl_dir, offline=False):
    """Unduh (jika perlu) + ekstrak satu model Megaha:Re ke `assets/megahare/<folder>`."""
    import UnityPy  # noqa: PLC0415

    warnings.filterwarnings("ignore", category=UserWarning)
    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION

    folder = entry["folder"]
    dest = os.path.join(OUT, folder)
    if folder_is_complete(dest):
        return (folder, "cached", None)

    envs = []
    try:
        texts = {}
        tex_objs = {}

        for dep_idx, (biid, crc, _bsz) in enumerate(entry["deps"]):
            # Biasanya semua data ada di deps[0]; deps[1:] hanya diambil kalau atlas/skel/tex masih kurang
            if dep_idx > 0:
                have_atlas = any(n.lower().endswith(".atlas") for n in texts)
                have_skel = any(
                    n.lower().endswith(".skel") or (b'"skeleton"' in v[:128] and b'"spine"' in v[:256])
                    for n, v in texts.items()
                )
                if have_atlas and have_skel:
                    atlas_key = next(n for n in texts if n.lower().endswith(".atlas"))
                    _, req_pages = normalize_atlas_and_pages(texts[atlas_key].decode("utf-8", "replace"))
                    if req_pages and all(
                        os.path.splitext(p)[0].lower() in tex_objs or p.lower() in tex_objs
                        for p in req_pages
                    ):
                        break

            raw = fetch_bundle_bytes(biid, crc, dl_dir, offline=offline)
            clean = unwrap_unityfs(raw)
            del raw
            if clean is None:
                continue
            env = UnityPy.load(io.BytesIO(clean))
            del clean
            envs.append(env)

            for obj in env.objects:
                if obj.type.name == "TextAsset":
                    try:
                        d = obj.read()
                        n = getattr(d, "m_Name", "") or ""
                        s = getattr(d, "m_Script", b"")
                        if isinstance(s, str):
                            s = s.encode("utf-8", "surrogateescape")
                        if n and s:
                            texts[n] = bytes(s)
                    except Exception:  # noqa: BLE001
                        continue
                elif obj.type.name == "Texture2D":
                    try:
                        d = obj.read()
                        n = getattr(d, "m_Name", "") or ""
                        if n:
                            tex_objs[n.lower()] = obj
                    except Exception:  # noqa: BLE001
                        continue

        atlas_names = [n for n in texts if n.lower().endswith(".atlas")]
        skel_names = [n for n in texts if n.lower().endswith(".skel")]
        json_names = [
            n for n, v in texts.items()
            if not n.lower().endswith((".atlas", ".skel"))
            and v.lstrip()[:1] == b"{"
            and b'"spine"' in v[:256]
        ]

        if not atlas_names or (not skel_names and not json_names):
            return (folder, None, "Bundle tidak berisi .skel/.json + .atlas yang lengkap")

        atlas_key = atlas_names[0]
        atlas_raw_str = texts[atlas_key].decode("utf-8", "replace")
        norm_atlas, req_pages = normalize_atlas_and_pages(atlas_raw_str)
        if not req_pages:
            return (folder, None, f"Atlas {atlas_key} tidak menyebut halaman PNG")

        os.makedirs(dest, exist_ok=True)
        missing_pages = []
        for pg in req_pages:
            stem_key = os.path.splitext(pg)[0].lower()
            obj = tex_objs.get(stem_key) or tex_objs.get(pg.lower())
            if obj is None:
                obj = next(
                    (v for k, v in tex_objs.items() if k.startswith(stem_key)),
                    None,
                )
            if obj is None:
                missing_pages.append(pg)
                continue
            d = obj.read()
            im = d.image.convert("RGBA")
            out_pg = os.path.join(dest, pg)
            tmp_pg = out_pg + ".part"
            im.save(tmp_pg, "PNG", compress_level=1)
            os.replace(tmp_pg, out_pg)
            im.close()
            del im

        if missing_pages:
            return (folder, None, f"Texture2D tidak ditemukan: {missing_pages}")

        for n in skel_names:
            safe_n = re.sub(r"\s+", "_", n)
            out_s = os.path.join(dest, safe_n)
            tmp_s = out_s + ".part"
            with open(tmp_s, "wb") as f:
                f.write(texts[n])
            os.replace(tmp_s, out_s)

        if not skel_names and json_names:
            jn = json_names[0]
            safe_j = re.sub(r"\s+", "_", jn)
            if not safe_j.lower().endswith(".json"):
                safe_j += ".json"
            out_j = os.path.join(dest, safe_j)
            tmp_j = out_j + ".part"
            with open(tmp_j, "wb") as f:
                f.write(texts[jn])
            os.replace(tmp_j, out_j)

        safe_a = re.sub(r"\s+", "_", atlas_key)
        out_a = os.path.join(dest, safe_a)
        tmp_a = out_a + ".part"
        with open(tmp_a, "wb") as f:
            f.write(norm_atlas.encode("utf-8"))
        os.replace(tmp_a, out_a)

        return (folder, "extracted", None)
    except Exception as e:  # noqa: BLE001
        return (folder, None, f"{folder}: {str(e)[:120]}")
    finally:
        envs.clear()
        gc.collect()


def extract_unit_icon(job, dl_dir, offline=False):
    import UnityPy  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    uid, icon_iid, (biid, crc) = job
    out = os.path.join(THUMBS, f"unit_{uid}.webp")
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return True
    try:
        raw = fetch_bundle_bytes(biid, crc, dl_dir, offline=offline)
        clean = unwrap_unityfs(raw)
        if clean is None:
            return False
        warnings.filterwarnings("ignore", category=UserWarning)
        UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION
        env = UnityPy.load(io.BytesIO(clean))
        target_name = f"unit_icon_{uid}".lower()
        im = None
        for obj in env.objects:
            if obj.type.name != "Texture2D":
                continue
            d = obj.read()
            if (getattr(d, "m_Name", "") or "").lower() == target_name or im is None:
                im = d.image.convert("RGBA")
                if (getattr(d, "m_Name", "") or "").lower() == target_name:
                    break
        if im is None:
            return False
        im.thumbnail((320, 420), Image.Resampling.LANCZOS)
        tmp = out + ".part"
        im.save(tmp, "WEBP", quality=82, method=4)
        os.replace(tmp, out)
        im.close()
        return True
    except Exception as e:  # noqa: BLE001
        _log(f"  gagal thumbnail unit_{uid}: {str(e)[:60]}")
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--offline", action="store_true", help="pakai catalog/bundle cache")
    ap.add_argument("--all", action="store_true", help="ikutkan varian *Hide & *General duplikat")
    a = ap.parse_args()
    if not (a.check or a.apply):
        a.check = True

    os.makedirs(CACHE, exist_ok=True)
    saved = load_state()
    stem, cat_hash = fetch_catalog_meta(offline=a.offline, saved=saved)
    ver = f"{stem}:{cat_hash[:12]}"

    installed = set()
    if os.path.isdir(OUT):
        installed = {
            n for n in os.listdir(OUT)
            if not n.startswith("_") and os.path.isdir(os.path.join(OUT, n))
        }

    # Fast check: hindari unduh ulang catalog.bin 22 MB kalau hash sama dan sudah ada cache
    changed = ver != saved.get("version")
    if a.check and not changed and saved.get("expected"):
        expected = int(saved["expected"])
        result = {
            "ok": True,
            "version": ver,
            "previous": saved.get("version") or None,
            "changed": False,
            "catalogVersion": stem,
            "catalogHash": cat_hash,
            "expected": expected,
            "have": len(installed),
            "new": max(0, expected - len(installed)),
            "source": "cdn.plum-megahare.net (Nutaku WebGL)",
        }
        saved["checkedAt"] = int(time.time())
        save_state(saved)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0

    cat = load_catalog_binary(stem, cat_hash, offline=a.offline, saved=saved)
    entries = collect_spine_entries(cat, include_all=a.all)
    expected = len(entries)
    result = {
        "ok": True,
        "version": ver,
        "previous": saved.get("version") or None,
        "changed": changed,
        "catalogVersion": stem,
        "catalogHash": cat_hash,
        "catalogKeys": len(cat.resources),
        "expected": expected,
        "have": len(installed),
        "new": max(0, expected - len(installed)),
        "source": "cdn.plum-megahare.net (Nutaku WebGL)",
    }

    if a.check:
        saved.update({
            "checkedAt": int(time.time()),
            "catalogStem": stem,
            "catalogHash": cat_hash,
            "expected": expected,
        })
        save_state(saved)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0

    _log(f"katalog {stem} ({cat_hash[:12]}): {len(entries)} model target")

    dl_dir = os.path.join(CACHE, "bundles")
    os.makedirs(dl_dir, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)

    prev_installed = set(installed)
    new_ids = []
    fails = []
    extracted_count = 0
    cached_count = 0

    with cf.ThreadPoolExecutor(max_workers=EXTRACT_WORKERS) as ex:
        futs = [ex.submit(extract_model, ent, dl_dir, a.offline) for ent in entries]
        done = 0
        for fut in cf.as_completed(futs):
            done += 1
            folder, status, err = fut.result()
            if status == "extracted":
                extracted_count += 1
                if folder not in prev_installed:
                    new_ids.append(f"megahare/{folder}")
            elif status == "cached":
                cached_count += 1
            else:
                fails.append(err)
                _log(f"  GAGAL: {err}")
            if done % 25 == 0 or done == len(entries):
                _log(f"  progres {done}/{len(entries)} (baru={extracted_count}, cache={cached_count}, gagal={len(fails)})")

    # --- names & families ---------------------------------------------------
    os.makedirs(DATA, exist_ok=True)
    names = {}
    fam_buckets = {}
    for ent in entries:
        folder = ent["folder"]
        if not os.path.isdir(os.path.join(OUT, folder)):
            continue
        names[folder] = {"name": ent["name"]}
        m = re.match(r"^unit_(\d{6})(\d{2})$", folder)
        if m:
            base6, var2 = m.group(1), m.group(2)
            fam_buckets.setdefault(base6, []).append({
                "id": folder,
                "label": f"Form {var2}" if var2 != "00" else "Base",
                "order": int(var2),
            })

    fam_list = []
    for base6, mem in sorted(fam_buckets.items()):
        if len(mem) < 2:
            continue
        mem.sort(key=lambda x: (x["order"], x["id"]))
        fam_list.append({
            "root": mem[0]["id"],
            "name": f"Unit {base6}",
            "members": [{"id": x["id"], "label": x["label"]} for x in mem],
        })

    for p, payload in ((NAMES_FILE, names), (FAMILY_FILE, {"families": fam_list})):
        with open(p + ".part", "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(p + ".part", p)

    # --- thumbnails untuk unit_<8digits> ------------------------------------
    os.makedirs(THUMBS, exist_ok=True)
    icon_map = collect_unit_icons(cat)
    icon_jobs = []
    for ent in entries:
        m = re.match(r"^unit_(\d{8})$", ent["folder"])
        if m and m.group(1) in icon_map:
            uid = m.group(1)
            icon_iid, dep0 = icon_map[uid]
            icon_jobs.append((uid, icon_iid, dep0))

    with cf.ThreadPoolExecutor(max_workers=ICON_WORKERS) as ex:
        list(ex.map(lambda j: extract_unit_icon(j, dl_dir, a.offline), icon_jobs))

    manifest = {}
    for ent in entries:
        folder = ent["folder"]
        m = re.match(r"^unit_(\d{8})$", folder)
        if m:
            thumb_name = f"unit_{m.group(1)}.webp"
            if os.path.exists(os.path.join(THUMBS, thumb_name)):
                manifest[f"megahare/{folder}"] = thumb_name

    with open(MANIFEST_FILE + ".part", "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(MANIFEST_FILE + ".part", MANIFEST_FILE)

    saved.update({
        "version": ver,
        "catalogStem": stem,
        "catalogHash": cat_hash,
        "expected": expected,
        "appliedAt": int(time.time()),
        "installed": sorted(names.keys()),
        "models": len(names),
        "families": len(fam_list),
        "thumbs": len(manifest),
    })
    save_state(saved)

    result.update({
        "expected": expected,
        "have": len(names),
        "new": 0,
        "downloaded": extracted_count,
        "cached": cached_count,
        "added": len(new_ids),
        "new_ids": sorted(new_ids),
        "new_models": [x.split("/", 1)[1] for x in sorted(new_ids)],
        "names": len(names),
        "families": len(fam_list),
        "thumbJobs": len(icon_jobs),
        "thumbs": len(manifest),
        "failedFiles": len(fails),
    })
    _log(
        f"=== selesai: {len(names)} model ({extracted_count} baru, {cached_count} cache), "
        f"{len(fam_list)} family, {len(manifest)} thumbnail, gagal={len(fails)} ==="
    )
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
