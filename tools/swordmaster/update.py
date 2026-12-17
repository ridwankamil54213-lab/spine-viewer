#!/srv/venv-spine/bin/python
"""Pembaru Sword Master Story — Spine 4.3 Live CloudFront + APK Asset Pack Importer.

Sumber resmi PUBLIK (tanpa login/enkripsi):
  1. Settings / APK : com.superplanet.swordmaster split_UnityDataAssetPack.apk
                      (`assets/aa/settings.json` -> `catalog_GL_<ver>_<code>`)
  2. Live Probe     : iTunes Lookup (bundleId=com.superplanet.swordmaster) +
                      probing `next/aa2/Android/catalog_GL_<ver>_<code>.hash`
  3. Katalog Biner  : `https://swordmaster-cdn.supermembers.net/next/aa2/Android/<stem>.bin`
                      Diparse via `addressablestools.parse_binary`.
  4. Bundle         : 145 model CDN (Spine JSON 4.3.23-4.3.26) + 7 model lokal APK
                      (di-cache ke `/srv/spine-assets/swordmaster/local-bundles`).
                      Material alpha campuran (`_StraightAlphaInput` 0.0=PMA / 1.0=Straight)
                      dinormalisasi per model lewat baris `pma:true` di `.atlas`.
  5. Thumbnail      : 187 Sprite `ui_skill_ch_*` dari bundle `tutorial-ui` lokal +
                      fallback `CharacterLD` CDN (`ld_*.png` crop wajah 256x256 WebP).

Pemakaian:
  /srv/venv-spine/bin/python tools/swordmaster/update.py --self-check
  /srv/venv-spine/bin/python tools/swordmaster/update.py --check
  /srv/venv-spine/bin/python tools/swordmaster/update.py --apply --workers 12
"""
from __future__ import annotations

import argparse
import concurrent.futures
import glob
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict

import addressablestools
import UnityPy
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.environ.get("SM_OUT", os.path.join(ROOT, "assets", "swordmaster"))
THUMBS = os.environ.get("SM_THUMBS", os.path.join(ROOT, "public", "thumbs", "swordmaster"))
MANIFEST_FILE = os.path.join(THUMBS, "_manifest.json")
CACHE = os.environ.get("SM_CACHE", "/srv/spine-assets/swordmaster")
LOCAL_BUNDLES_DIR = os.path.join(CACHE, "local-bundles")
CATALOG_FILE = os.path.join(CACHE, "catalog.bin")
STATE_FILE = os.path.join(CACHE, "state.json")

CDN_BASE = "https://swordmaster-cdn.supermembers.net/"
AA2_PREFIX = "next/aa2/Android/"
DEFAULT_STEM = "catalog_GL_20.0.11_2001102"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup?bundleId=com.superplanet.swordmaster"
APK_GLOB = "/opt/redroid-data/app/*/com.superplanet.swordmaster*/split_UnityDataAssetPack.apk"
PORTRAIT_BUNDLE_NAME = "tutorial-ui_assets_all_7cb67caee5b0ccdbe3d504e40a8e907b.bundle"

CATEGORIES = ("standing", "story", "cutin", "battle", "battle_fx", "bg")
STUB_BUNDLES = {
    "0580ab6d0f7fb57db0a4ef5d3f23e42b.bundle",
    "7960ba6bc447f0a53ae986434206e3e8.bundle",
}

HEADERS = {"User-Agent": "UnityPlayer/6000.0 (Linux)"}

PORTRAIT_ALIASES = {
    "aiz": ["ais"],
    "athena_s": ["athena_swimsuit", "athena_s", "athena"],
    "athena_summer": ["athena_swimsuit", "athena_s", "athena"],
    "belhes": ["bellhestia", "hestia"],
    "bunnyselene": ["selene_moonlight", "selene"],
    "bunnyselenecut": ["selene_moonlight", "selene"],
    "caints3": ["cain_swordmaster", "cain_efreet", "cain_avenger", "cain"],
    "cloe": ["chloe"],
    "eros2": ["eros2", "eros_swimsuit", "eros"],
    "freia": ["ymir_freya", "freia", "ymir"],
    "hades2": ["hades_bunny", "hades"],
    "hestia_bunny": ["bunnyhestia", "hestia"],
    "kana2": ["kana_bikini", "kana"],
    "lillia": ["lilia"],
    "storylillia": ["lilia"],
    "merry2": ["mary_santa", "mary_bunny", "mary"],
    "metis_shadow": ["metis"],
    "mia2": ["mia_santa", "mia"],
    "mia3": ["mia_swimsuit", "mia"],
    "rena2": ["efreet_swimsuit", "efreet", "lena", "rina"],
    "storyrena2": ["efreet_swimsuit", "efreet", "lena", "rina"],
    "rena4_swim": ["efreet_swimsuit", "efreet", "lena", "rina"],
    "swimrena": ["efreet_swimsuit", "efreet", "lena", "rina"],
    "rena_idol": ["efreet_idol", "efreet", "lena"],
    "rin": ["lyn", "rin"],
    "rosi": ["rosie", "rosie_bunny"],
    "storyrosi": ["rosie", "rosie_bunny"],
    "rugrant": ["lugrant"],
    "rugrant_idol": ["lugrant_idol", "lugrant"],
    "ryu": ["ryulion"],
    "santaluna": ["luna_santa", "luna"],
    "santalunacut": ["luna_santa", "luna"],
    "swimalice": ["warrioralice_bikini", "warrioralice", "alice"],
    "swimmiyu": ["swimmiyu", "miyu_beach", "miyu"],
    "storyswimmiyu": ["swimmiyu", "miyu_beach", "miyu"],
    "vel": ["velje", "bella"],
    "velf": ["belphegor_cat", "belphegor_assassin", "belphegor"],
    "vivian2": ["vivian_bunny", "vivian"],
    "asmodeus": ["asmo", "asmodeus"],
    "yui2": ["yui_christmas", "yui_yunyun", "yui_swimsuit", "yui"],
    "npc_male2": ["npc_male2"],
}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def http_get(url: str, timeout: int = 30) -> bytes:
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404):
                raise
            last_err = exc
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def probe_url(url: str, timeout: int = 8) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return resp.read()
    except Exception:  # noqa: BLE001
        return None
    return None


def parse_stem(stem: str) -> tuple[tuple[int, ...], str, int] | None:
    m = re.match(r"^catalog_GL_([0-9.]+)_(\d+)$", stem)
    if not m:
        return None
    ver_str = m.group(1)
    code = int(m.group(2))
    ver_tuple = tuple(int(x) for x in ver_str.split(".")) + (code,)
    return ver_tuple, ver_str, code


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(state: dict) -> None:
    os.makedirs(CACHE, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def discover_catalog(saved: dict) -> tuple[str, str, str]:
    """Temukan stem catalog aktif, versi, dan MD5 hash dari CDN."""
    candidates = [DEFAULT_STEM]
    if saved.get("catalog_stem"):
        candidates.append(saved["catalog_stem"])

    for apk_path in sorted(glob.glob(APK_GLOB)):
        try:
            with zipfile.ZipFile(apk_path) as z:
                settings = json.loads(z.read("assets/aa/settings.json").decode("utf-8"))
                for loc in settings.get("m_CatalogLocations", []):
                    iid = loc.get("m_InternalId", "")
                    m = re.search(r"(catalog_GL_[0-9.]+_\d+)\.hash", iid)
                    if m:
                        candidates.append(m.group(1))
        except Exception:  # noqa: BLE001
            pass

    best_tuple = (0,)
    best_stem = DEFAULT_STEM
    for c in candidates:
        parsed = parse_stem(c)
        if parsed and parsed[0] > best_tuple:
            best_tuple, best_stem = parsed[0], c

    # Cek iTunes Store API untuk pembaruan versi aplikasi terbaru
    try:
        itunes_raw = probe_url(ITUNES_LOOKUP_URL, timeout=8)
        if itunes_raw:
            j = json.loads(itunes_raw.decode("utf-8"))
            results = j.get("results") or []
            if results:
                store_ver = str(results[0].get("version") or "").strip()
                parts = store_ver.split(".")
                cur_parsed = parse_stem(best_stem)
                if len(parts) == 3 and all(p.isdigit() for p in parts) and cur_parsed:
                    sv_tuple = tuple(int(p) for p in parts)
                    cur_sv = cur_parsed[0][:3]
                    if sv_tuple > cur_sv:
                        major, minor, patch = sv_tuple
                        base_code = major * 100000 + minor * 10000 + patch * 100
                        for b in range(9, -1, -1):
                            test_stem = f"catalog_GL_{store_ver}_{base_code + b}"
                            hb = probe_url(f"{CDN_BASE}{AA2_PREFIX}{test_stem}.hash", timeout=6)
                            if hb and len(hb.strip()) == 32:
                                best_stem = test_stem
                                best_tuple = sv_tuple + (base_code + b,)
                                break
    except Exception:  # noqa: BLE001
        pass

    # Cek apakah ada bump kode hotfix pada versi aktif (+1..+5)
    cur_parsed = parse_stem(best_stem)
    active_hash_bytes = None
    if cur_parsed:
        _, ver_str, code = cur_parsed
        misses = 0
        for delta in range(1, 6):
            cand = f"catalog_GL_{ver_str}_{code + delta}"
            hb = probe_url(f"{CDN_BASE}{AA2_PREFIX}{cand}.hash", timeout=5)
            if hb and len(hb.strip()) == 32:
                best_stem = cand
                active_hash_bytes = hb
                misses = 0
            else:
                misses += 1
                if misses >= 2:
                    break

    if not active_hash_bytes:
        active_hash_bytes = http_get(f"{CDN_BASE}{AA2_PREFIX}{best_stem}.hash", timeout=20)
    cat_hash = active_hash_bytes.decode("utf-8", "replace").strip()
    ver_str = parse_stem(best_stem)[1] if parse_stem(best_stem) else "20.0.11"
    return best_stem, ver_str, cat_hash


def load_catalog_bytes(stem: str, cat_hash: str, saved: dict, force: bool = False) -> bytes:
    if (
        not force
        and os.path.isfile(CATALOG_FILE)
        and os.path.getsize(CATALOG_FILE) > 10000
        and saved.get("catalog_stem") == stem
        and saved.get("catalog_hash") == cat_hash
    ):
        with open(CATALOG_FILE, "rb") as f:
            return f.read()

    raw = http_get(f"{CDN_BASE}{AA2_PREFIX}{stem}.bin", timeout=60)
    os.makedirs(CACHE, exist_ok=True)
    tmp = CATALOG_FILE + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, CATALOG_FILE)
    return raw


def is_ignored_bundle(iid: str) -> bool:
    low = iid.lower()
    base = iid.rsplit("/", 1)[-1].lower()
    return (
        not low.endswith(".bundle")
        or base in STUB_BUNDLES
        or "monoscripts" in low
        or "unitybuiltinassets" in low
    )


def classify_spine_entry(iid: str) -> tuple[str, str]:
    parts = iid.split("/")
    if "/Battle/Spine/" in iid:
        cat = "battle_fx" if ("skill" in iid.lower() or "fx_" in iid.lower()) else "battle"
        folder = parts[4]
    elif "/Spine/Story/" in iid:
        cat = "story"
        folder = parts[4]
    else:
        folder = parts[3]
        low = folder.lower()
        if low.endswith("cut"):
            cat = "cutin"
        elif low.startswith("bg_"):
            cat = "bg"
        else:
            cat = "standing"
    return cat, folder


def parse_catalog(catalog_bytes: bytes) -> tuple[list[dict], dict[str, str]]:
    """Parse catalog.bin -> daftar job Spine unik & peta bundle CharacterLD."""
    cat = addressablestools.parse_binary(catalog_bytes)
    seen_iids = set()
    jobs_by_id: dict[str, dict] = {}
    ld_bundles: dict[str, str] = {}

    for _key, locs in cat.resources.items():
        for loc in locs:
            iid = getattr(loc, "internal_id", "") or ""
            if iid.endswith(".bundle"):
                continue

            deps_raw = [
                getattr(d, "internal_id", "") or ""
                for d in (getattr(loc, "dependencies", None) or [])
            ]
            deps_clean = [d for d in deps_raw if not is_ignored_bundle(d)]

            if "/Texture/UI/CharacterLD/" in iid and iid.lower().endswith(".png"):
                nm = iid.rsplit("/", 1)[-1][:-4].lower()
                if deps_clean and nm not in ld_bundles:
                    ld_bundles[nm] = deps_clean[0].replace("{Sppgame.Control.Setting.CdnUrl}", CDN_BASE)

            if "skeletondata" not in iid.lower() or iid in seen_iids:
                continue
            seen_iids.add(iid)

            category, folder = classify_spine_entry(iid)
            model_rel = f"{category}/{folder}"
            skel_stem = re.sub(r"_SkeletonData\.asset$", "", iid.rsplit("/", 1)[-1], flags=re.I)

            # Narrow dependency untuk shared `skillcutscenespinedata` bundle
            if deps_clean and "skillcutscenespinedata_assets_all_" in deps_clean[0].lower():
                shared_bundle = deps_clean[0]
                target_prefix = f"spine_assets_spine-{folder.lower()}_"
                matched = [d for d in deps_clean[1:] if target_prefix in d.lower()]
                deps_final = [shared_bundle] + matched[:1]
            else:
                deps_final = list(dict.fromkeys(deps_clean))

            bundle_specs = []
            for d in deps_final:
                is_remote = "{Sppgame" in d or d.startswith("http")
                url_or_name = (
                    d.replace("{Sppgame.Control.Setting.CdnUrl}", CDN_BASE)
                    if is_remote
                    else d.rsplit("/", 1)[-1]
                )
                bundle_specs.append((is_remote, url_or_name))

            jobs_by_id[model_rel] = {
                "id": model_rel,
                "category": category,
                "folder": folder,
                "asset_path": iid,
                "skel_stem": skel_stem,
                "bundles": bundle_specs,
                "sig": "|".join(sorted(u.rsplit("/", 1)[-1] for _, u in bundle_specs)),
            }

    jobs = sorted(jobs_by_id.values(), key=lambda x: x["id"])
    return jobs, ld_bundles


def load_bundle_bytes(is_remote: bool, url_or_name: str, shared_cache: dict, lock: threading.Lock) -> bytes:
    if is_remote:
        bname = url_or_name.rsplit("/", 1)[-1]
        if "skillcutscenespinedata_assets_all_" in bname.lower():
            with lock:
                cached = shared_cache.get(bname)
            if cached is not None:
                return cached
            raw = http_get(url_or_name, timeout=45)
            with lock:
                shared_cache[bname] = raw
            return raw
        return http_get(url_or_name, timeout=45)

    local_path = os.path.join(LOCAL_BUNDLES_DIR, url_or_name)
    if os.path.isfile(local_path):
        with open(local_path, "rb") as f:
            return f.read()

    for apk_path in sorted(glob.glob(APK_GLOB)):
        with zipfile.ZipFile(apk_path) as z:
            target = f"assets/aa/Android/{url_or_name}"
            if target in z.namelist():
                raw = z.read(target)
                os.makedirs(LOCAL_BUNDLES_DIR, exist_ok=True)
                with open(local_path, "wb") as f:
                    f.write(raw)
                return raw

    raise FileNotFoundError(f"Bundle lokal tidak ditemukan: {url_or_name}")


def parse_bundle_contents(raw: bytes) -> dict:
    """Ekstrak TextAsset JSON/Atlas, objek Texture2D (lazy decode), dan info Material."""
    env = UnityPy.load(raw)
    jsons: dict[str, bytes] = {}
    atlases: dict[str, str] = {}
    textures: dict[str, object] = {}
    materials: list[tuple[str, float | None]] = []

    for obj in env.objects:
        t = obj.type.name
        if t == "TextAsset":
            d = obj.read()
            name = str(getattr(d, "m_Name", "") or "")
            raw_b = d.m_Script.encode("utf-8", "surrogateescape") if isinstance(d.m_Script, str) else bytes(d.m_Script)
            low = name.lower()
            if ".atlas" in low:
                atlases[name] = raw_b.decode("utf-8", "replace")
            else:
                head = raw_b.lstrip()[:400]
                if head.startswith(b"{") and (b'"skeleton"' in head or b'"bones"' in raw_b[:4096]):
                    jsons[name] = raw_b
        elif t == "Texture2D":
            d = obj.read()
            name = str(getattr(d, "m_Name", "") or "")
            textures[name] = d
        elif t == "Material":
            d = obj.read()
            name = str(getattr(d, "m_Name", "") or "")
            straight = None
            try:
                floats = dict(d.m_SavedProperties.m_Floats)
                if "_StraightAlphaInput" in floats:
                    straight = float(floats["_StraightAlphaInput"])
            except Exception:  # noqa: BLE001
                pass
            materials.append((name, straight))

    return {
        "jsons": jsons,
        "atlases": atlases,
        "textures": textures,
        "materials": materials,
    }


def extract_atlas_pages(atlas_text: str) -> list[str]:
    lines = atlas_text.replace("\r\n", "\n").split("\n")
    pages: list[str] = []
    for idx, line in enumerate(lines):
        s = line.strip()
        if not s or not s.lower().endswith(".png"):
            continue
        # Pastikan baris berikutnya adalah header page ("size:...")
        for nxt in lines[idx + 1 : idx + 4]:
            ns = nxt.strip()
            if not ns:
                continue
            if ns.startswith("size:"):
                pages.append(s)
            break
    return pages


def normalize_atlas_pma(atlas_text: str, straight_alpha: float | None) -> str:
    """Selaraskan flag `pma:true` dengan `_StraightAlphaInput` Material Unity."""
    if straight_alpha is None:
        return atlas_text

    want_pma = straight_alpha < 0.5
    lines = atlas_text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    in_page_header = False
    wrote_pma = False

    for idx, line in enumerate(lines):
        s = line.strip()
        is_page = False
        if s.lower().endswith(".png"):
            for nxt in lines[idx + 1 : idx + 4]:
                ns = nxt.strip()
                if ns:
                    is_page = ns.startswith("size:")
                    break

        if is_page:
            in_page_header = True
            wrote_pma = False
            out.append(line)
            continue

        if in_page_header:
            if s.lower().startswith("pma:"):
                if want_pma and not wrote_pma:
                    out.append("pma:true")
                    wrote_pma = True
                continue
            if want_pma and not wrote_pma and (s.startswith("scale:") or ":" not in s or "bounds:" in s):
                out.append("pma:true")
                wrote_pma = True
            if s.startswith("bounds:") or (":" not in s and not s.startswith("rotate:")):
                in_page_header = False

        out.append(line)

    res = "\n".join(out)
    # Jika header page berada tepat sebelum baris `filter:...` tanpa `scale:`, sisipkan setelah `filter:`
    if want_pma and "pma:true" not in res:
        patched = []
        for line in res.split("\n"):
            patched.append(line)
            if line.strip().startswith("filter:"):
                patched.append("pma:true")
        res = "\n".join(patched)
    return res


def extract_one_model(job: dict, shared_parsed: dict, lock: threading.Lock) -> int:
    merged_jsons: dict[str, bytes] = {}
    merged_atlases: dict[str, str] = {}
    merged_textures: dict[str, object] = {}
    merged_materials: list[tuple[str, float | None]] = []

    for is_remote, url_or_name in job["bundles"]:
        bname = url_or_name.rsplit("/", 1)[-1]
        if is_remote and "skillcutscenespinedata_assets_all_" in bname.lower():
            with lock:
                parsed = shared_parsed.get(bname)
            if parsed is None:
                raw = load_bundle_bytes(is_remote, url_or_name, {}, lock)
                parsed = parse_bundle_contents(raw)
                with lock:
                    shared_parsed[bname] = parsed
        else:
            raw = load_bundle_bytes(is_remote, url_or_name, {}, lock)
            parsed = parse_bundle_contents(raw)

        merged_jsons.update(parsed["jsons"])
        merged_atlases.update(parsed["atlases"])
        merged_textures.update(parsed["textures"])
        merged_materials.extend(parsed["materials"])

    # 1. Pilih TextAsset JSON
    skel_low = job["skel_stem"].lower()
    json_name = None
    json_bytes = None
    if len(merged_jsons) == 1:
        json_name, json_bytes = next(iter(merged_jsons.items()))
    else:
        for k, v in merged_jsons.items():
            kl = k[:-5].lower() if k.lower().endswith(".json") else k.lower()
            if kl == skel_low:
                json_name, json_bytes = k, v
                break
        if json_name is None:
            for k, v in merged_jsons.items():
                if skel_low in k.lower():
                    json_name, json_bytes = k, v
                    break

    if not json_bytes:
        raise RuntimeError(f"JSON Spine tidak ditemukan ({list(merged_jsons.keys())})")

    stem = json_name[:-5] if json_name.lower().endswith(".json") else json_name
    parsed_json = json.loads(json_bytes.decode("utf-8"))
    if not parsed_json.get("bones"):
        raise RuntimeError(f"JSON {stem} tidak punya bones")

    # 2. Pilih Atlas
    stem_low = stem.lower()
    atlas_text = None
    for aname, atxt in merged_atlases.items():
        astem = re.sub(r"\.atlas(\.txt)?$", "", aname, flags=re.I)
        if astem.lower() == stem_low:
            atlas_text = atxt
            break
    if atlas_text is None:
        for aname, atxt in merged_atlases.items():
            astem = re.sub(r"\.atlas(\.txt)?$", "", aname, flags=re.I)
            astem_nov = re.sub(r"_\d+\.\d+$", "", astem).lower()
            if astem_nov == stem_low:
                atlas_text = atxt
                break
    if atlas_text is None and len(merged_atlases) == 1:
        atlas_text = next(iter(merged_atlases.values()))

    if not atlas_text:
        raise RuntimeError(f"Atlas untuk {stem} tidak ditemukan ({list(merged_atlases.keys())})")

    pages = extract_atlas_pages(atlas_text)
    if not pages:
        raise RuntimeError(f"Atlas {stem} tidak mencantumkan halaman .png")

    # 3. Normalisasi flag PMA dari Material
    page_stems_low = {os.path.splitext(os.path.basename(p))[0].lower() for p in pages}
    straight_val = None
    for mname, sval in merged_materials:
        if sval is None:
            continue
        ml = mname.lower()
        if "additive" in ml or "multiply" in ml:
            continue
        if stem_low in ml or any(ps in ml for ps in page_stems_low):
            straight_val = sval
            break
    if straight_val is None:
        for _mname, sval in merged_materials:
            if sval is not None:
                straight_val = sval
                break

    atlas_text = normalize_atlas_pma(atlas_text, straight_val)

    # 4. Cocokkan seluruh Texture2D untuk setiap page
    tex_by_exact = dict(merged_textures)
    tex_by_low = {k.lower(): v for k, v in merged_textures.items()}
    decoded_pages: list[tuple[str, bytes]] = []

    for page_fn in pages:
        pbase = os.path.basename(page_fn)
        pstem = os.path.splitext(pbase)[0]
        tex_obj = tex_by_exact.get(pstem) or tex_by_low.get(pstem.lower())
        if tex_obj is None and len(pages) == 1 and len(merged_textures) == 1:
            tex_obj = next(iter(merged_textures.values()))
        if tex_obj is None:
            raise RuntimeError(f"Texture page {page_fn} hilang (ada: {list(merged_textures.keys())[:8]})")
        img = tex_obj.image.convert("RGBA")
        buf = io.BytesIO()
        img.save(buf, "PNG")
        decoded_pages.append((pbase, buf.getvalue()))

    # 5. Tulis atomik ke OUT/<category>/<folder>/ dan bersihkan berkas usang
    model_dir = os.path.join(OUT, job["category"], job["folder"])
    os.makedirs(model_dir, exist_ok=True)
    expected_files = {f"{stem}.json", f"{stem}.atlas"} | {p for p, _ in decoded_pages}
    for fn in list(os.listdir(model_dir)):
        if fn not in expected_files and fn.lower().endswith((".json", ".skel", ".atlas", ".png", ".txt")):
            try:
                os.remove(os.path.join(model_dir, fn))
            except OSError:
                pass

    def write_atomic(path: str, data: bytes) -> None:
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)

    write_atomic(os.path.join(model_dir, f"{stem}.json"), json_bytes)
    write_atomic(os.path.join(model_dir, f"{stem}.atlas"), atlas_text.encode("utf-8"))
    for pbase, png_bytes in decoded_pages:
        write_atomic(os.path.join(model_dir, pbase), png_bytes)

    return 1 + len(decoded_pages)


def model_disk_ok(job: dict) -> bool:
    model_dir = os.path.join(OUT, job["category"], job["folder"])
    if not os.path.isdir(model_dir):
        return False
    files = os.listdir(model_dir)
    has_json = any(f.endswith(".json") for f in files)
    has_atlas = any(f.endswith(".atlas") for f in files)
    has_png = any(f.endswith(".png") for f in files)
    return has_json and has_atlas and has_png


def load_portrait_sprites() -> dict[str, Image.Image]:
    raw = load_bundle_bytes(False, PORTRAIT_BUNDLE_NAME, {}, threading.Lock())
    env = UnityPy.load(raw)
    sprites: dict[str, Image.Image] = {}
    for obj in env.objects:
        if obj.type.name == "Sprite":
            d = obj.read()
            nm = str(getattr(d, "m_Name", "") or "")
            if nm.lower().startswith("ui_skill_ch_"):
                key = nm[len("ui_skill_ch_") :].lower()
                sprites[key] = d.image.convert("RGBA")
    return sprites


def candidate_portrait_keys(folder: str) -> list[str]:
    low = folder.lower()
    stripped = low
    if stripped.startswith("story") and len(stripped) > 5:
        stripped = stripped[5:]
    stripped = re.sub(r"(_?nobg|cut|_old)$", "", stripped)
    no_ts = re.sub(r"ts\d+$", "", stripped)
    no_num = re.sub(r"\d+$", "", stripped)

    cands: list[str] = []

    def add(k: str) -> None:
        if k and k not in cands:
            cands.append(k)

    for probe in (low, stripped, no_ts, no_num):
        for alias in PORTRAIT_ALIASES.get(probe, []):
            add(alias)
        add(probe)

    # Normalisasi pola kostum umum
    for base_try in (stripped, low):
        if base_try.endswith("_summer"):
            b = base_try[: -len("_summer")]
            add(f"{b}_swimsuit")
            add(f"{b}_bikini")
            add(b)
        if base_try.endswith("_swim"):
            b = base_try[: -len("_swim")]
            add(f"{b}_swimsuit")
            add(f"{b}_bikini")
            add(b)
        if base_try.startswith("swim") and len(base_try) > 4:
            b = base_try[4:].lstrip("_")
            add(f"swim{b}")
            add(f"{b}_swimsuit")
            add(f"{b}_bikini")
            add(b)
        if base_try.startswith("bunny") and len(base_try) > 5:
            b = base_try[5:].lstrip("_")
            add(f"bunny{b}")
            add(f"{b}_bunny")
            add(b)
        if base_try.endswith("_bunny"):
            b = base_try[: -len("_bunny")]
            add(f"{b}_bunny")
            add(f"bunny{b}")
            add(b)
        if base_try.endswith("anniversary"):
            b = base_try[: -len("anniversary")].rstrip("_")
            add(f"{b}_anniversary")
            add(b)
        for pref in ("archer", "warrior", "wizard", "story"):
            if base_try.startswith(pref) and len(base_try) > len(pref):
                add(base_try[len(pref) :].lstrip("_"))

    add(no_num)
    return cands


def sync_thumbnails(jobs: list[dict], ld_bundles: dict[str, str], force: bool = False) -> tuple[int, dict[str, str]]:
    """Ekstrak potret Sprite + fallback CharacterLD -> _manifest.json (bare filenames)."""
    os.makedirs(THUMBS, exist_ok=True)
    sprites = load_portrait_sprites()
    written = 0
    manifest: dict[str, str] = {}
    used_sprite_keys: set[str] = set()
    missing_jobs: list[tuple[dict, list[str]]] = []

    for job in jobs:
        if job["category"] == "bg":
            continue
        cands = candidate_portrait_keys(job["folder"])
        matched = next((k for k in cands if k in sprites), None)
        if matched:
            used_sprite_keys.add(matched)
            fn = f"{matched}.webp"
            out_p = os.path.join(THUMBS, fn)
            if force or not os.path.isfile(out_p) or os.path.getsize(out_p) < 100:
                sprites[matched].save(out_p, "WEBP", quality=88)
                written += 1
            manifest[f"swordmaster/{job['id']}"] = fn
        else:
            missing_jobs.append((job, cands))

    # Fallback CharacterLD untuk karakter cerita/NPC yang tidak punya Sprite ui_skill_ch_*
    needed_ld: dict[str, tuple[str, str]] = {}
    job_to_ld: list[tuple[dict, str]] = []
    for job, cands in missing_jobs:
        ld_cands = []
        for k in cands:
            ld_cands.append(f"ld_{k}")
            ld_cands.append(f"ld_npc_{k}")
            ld_cands.append(f"ld_story_{k}")
        ld_key = next((lk for lk in ld_cands if lk in ld_bundles), None)
        if ld_key:
            out_fn = f"{ld_key}.webp"
            out_p = os.path.join(THUMBS, out_fn)
            if force or not os.path.isfile(out_p) or os.path.getsize(out_p) < 100:
                needed_ld[ld_key] = (ld_bundles[ld_key], out_p)
            job_to_ld.append((job, out_fn))

    # Unduh bundle LD yang dibutuhkan saja (satu bundle per unik URL)
    url_cache: dict[str, dict[str, Image.Image]] = {}
    for ld_key, (burl, out_p) in needed_ld.items():
        if burl not in url_cache:
            raw = http_get(burl, timeout=30)
            env = UnityPy.load(raw)
            texs = {}
            for obj in env.objects:
                if obj.type.name == "Texture2D":
                    d = obj.read()
                    texs[str(d.m_Name).lower()] = d.image.convert("RGBA")
            url_cache[burl] = texs
        im = url_cache[burl].get(ld_key)
        if im:
            w, h = im.size
            side = min(w, h)
            x0 = max(0, (w - side) // 2)
            crop = im.crop((x0, 0, x0 + side, side)).resize((256, 256), Image.Resampling.LANCZOS)
            crop.save(out_p, "WEBP", quality=88)
            written += 1

    for job, out_fn in job_to_ld:
        if os.path.isfile(os.path.join(THUMBS, out_fn)):
            manifest[f"swordmaster/{job['id']}"] = out_fn

    tmp = MANIFEST_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, sort_keys=True, ensure_ascii=False)
    os.replace(tmp, MANIFEST_FILE)
    return written, manifest


def cmd_self_check(only: str | None) -> int:
    saved = load_state()
    stem, ver, cat_hash = discover_catalog(saved)
    raw = load_catalog_bytes(stem, cat_hash, saved)
    jobs, ld_bundles = parse_catalog(raw)
    if only:
        jobs = [j for j in jobs if j["category"] == only]
    by_cat = defaultdict(int)
    for j in jobs:
        by_cat[j["category"]] += 1
    print(
        json.dumps(
            {
                "ok": True,
                "game": "swordmaster",
                "version": ver,
                "catalog_stem": stem,
                "catalog_hash": cat_hash,
                "expected": len(jobs),
                "categories": dict(sorted(by_cat.items())),
                "ld_portraits": len(ld_bundles),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_check(only: str | None, force: bool) -> int:
    saved = load_state()
    stem, ver, cat_hash = discover_catalog(saved)

    if (
        not force
        and not only
        and saved.get("catalog_stem") == stem
        and saved.get("catalog_hash") == cat_hash
        and saved.get("expected")
        and isinstance(saved.get("models"), dict)
    ):
        # Cek cepat keberadaan berkas di disk tanpa mengunduh ulang catalog.bin
        expected = int(saved["expected"])
        have = 0
        for rel in saved["models"]:
            cat, folder = rel.split("/", 1)
            if model_disk_ok({"category": cat, "folder": folder}):
                have += 1
        if have == expected:
            out = {
                "ok": True,
                "game": "swordmaster",
                "version": ver,
                "catalog_stem": stem,
                "catalog_hash": cat_hash,
                "changed": False,
                "expected": expected,
                "have": have,
                "missing": 0,
                "new": 0,
            }
            print(json.dumps(out, ensure_ascii=False))
            return 0

    raw = load_catalog_bytes(stem, cat_hash, saved, force=force)
    jobs, _ = parse_catalog(raw)
    if only:
        jobs = [j for j in jobs if j["category"] == only]

    have = sum(1 for j in jobs if model_disk_ok(j))
    missing = len(jobs) - have
    changed = (saved.get("catalog_hash") != cat_hash) or (missing > 0)
    out = {
        "ok": True,
        "game": "swordmaster",
        "version": ver,
        "catalog_stem": stem,
        "catalog_hash": cat_hash,
        "changed": changed,
        "expected": len(jobs),
        "have": have,
        "missing": missing,
        "new": missing,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, only: str | None, skip_thumbs: bool, force: bool) -> int:
    saved = load_state()
    stem, ver, cat_hash = discover_catalog(saved)
    log(f"catalog: {stem} (hash={cat_hash[:12]}…)")
    raw = load_catalog_bytes(stem, cat_hash, saved, force=force)
    all_jobs, ld_bundles = parse_catalog(raw)
    jobs = [j for j in all_jobs if j["category"] == only] if only else all_jobs

    model_sigs: dict[str, str] = dict(saved.get("models") or {})
    pending: list[dict] = []
    have_cnt = 0
    for j in jobs:
        if not force and model_sigs.get(j["id"]) == j["sig"] and model_disk_ok(j):
            have_cnt += 1
        else:
            pending.append(j)

    if limit > 0:
        pending = pending[:limit]

    log(f"model target={len(jobs)}, sudah ada={have_cnt}, antrean unduh/ekstrak={len(pending)}")

    written = 0
    new_ids: list[str] = []
    errors: list[str] = []
    shared_parsed: dict[str, dict] = {}
    lock = threading.Lock()

    if pending:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(extract_one_model, j, shared_parsed, lock): j for j in pending}
            for fut in concurrent.futures.as_completed(futs):
                j = futs[fut]
                done += 1
                try:
                    fut.result()
                    written += 1
                    model_sigs[j["id"]] = j["sig"]
                    new_ids.append(j["id"])
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{j['id']}: {exc}")
                if done % 25 == 0 or done == len(pending):
                    log(f"  progres {done}/{len(pending)} (ok={written}, gagal={len(errors)})")

    thumbs_written = 0
    thumb_matched = 0
    if not skip_thumbs and not only and limit == 0:
        try:
            thumbs_written, manifest = sync_thumbnails(all_jobs, ld_bundles, force=force)
            thumb_matched = len(manifest)
            log(f"thumbnail potret: {thumb_matched}/{len(all_jobs)} cocok, baru={thumbs_written}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"thumbs: {exc}")

    if limit == 0 and not only and not errors:
        model_sigs = {j["id"]: j["sig"] for j in jobs}
        saved["catalog_stem"] = stem
        saved["catalog_hash"] = cat_hash
        saved["version"] = ver
        saved["expected"] = len(jobs)

    saved["models"] = model_sigs
    saved["updatedAt"] = int(time.time())
    save_state(saved)

    have_total = sum(1 for j in jobs if model_disk_ok(j))
    out = {
        "ok": len(errors) == 0,
        "game": "swordmaster",
        "version": ver,
        "catalog_stem": stem,
        "catalog_hash": cat_hash,
        "expected": len(jobs),
        "have": have_total,
        "missing": len(jobs) - have_total,
        "written": written,
        "new": len(new_ids),
        "new_ids": sorted(f"swordmaster/{x}" for x in new_ids),
        "failed": len(errors),
        "errors": errors[:20],
        "thumbs": thumbs_written,
        "thumb_matched": thumb_matched,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Sword Master Story live CloudFront updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=12)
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
