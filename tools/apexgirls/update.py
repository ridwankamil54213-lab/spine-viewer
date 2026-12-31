#!/srv/venv-spine/bin/python
"""Pembaru Live Apex Girls (热战少女 / com.neorigin.apexgirls).

Sumber resmi LIVE (tanpa Redroid / tanpa unduh 7.2 GB full):
  1. HotUpdate API  : https://jp-web.neorigin.com/hotupdate/version?pf=android&zipVersion=100&resVer=1002&appVer=2.1
                      -> daftar ~295 patch ZIP inkremental s.d. zipVersion terbaru di cosnewfmjp.mujoy.sg.
  2. HTTP Range     : Header `User-Agent: UnityPlayer/2022.3.62f2` membuka HTTP 200
                      dengan `Accept-Ranges: bytes` pada tiap ZIP COS.
                      Skrip hanya mengunduh Central Directory (~beberapa KB) lalu menarik
                      tepat entri `.skel`, `.atlas`, Texture2D, `Static/*.json`, `Lang/English/lang.json`,
                      dan bundle potret `heronewcard` / `head`.
  3. Konversi Spine : Skeleton Spine 3.6.52 biner dikonversi ke Spine 3.8 JSON via
                      `spine-converter --to 3.8 --json --atlas <atlas>` (exit 0 atau 3).
  4. Dekripsi Data  : Berkas `Static/*.json` & `Lang/English/lang.json` memakai prefix `\xbf\xbb\xef`
                      + DES-ECB kunci `zenggege` (PKCS#7). Menulis `data/apexgirls-names.json`
                      & `data/apexgirls-family.json`.
  5. Thumbnail      : Potret resmi `heronewcard` (160x280 -> crop atas 160x160 WebP) &
                      fallback `head` (95x95 WebP) -> `public/thumbs/apexgirls/_manifest.json`.

Pemakaian:
  /srv/venv-spine/bin/python tools/apexgirls/update.py --self-check
  /srv/venv-spine/bin/python tools/apexgirls/update.py --check
  /srv/venv-spine/bin/python tools/apexgirls/update.py --apply --workers 12
"""
from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections import defaultdict

from Crypto.Cipher import DES
from PIL import Image
import UnityPy

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.environ.get("AG_OUT", os.path.join(ROOT, "assets", "apexgirls"))
DATA = os.path.join(ROOT, "data")
NAMES_FILE = os.path.join(DATA, "apexgirls-names.json")
FAMILY_FILE = os.path.join(DATA, "apexgirls-family.json")
THUMBS = os.environ.get("AG_THUMBS", os.path.join(ROOT, "public", "thumbs", "apexgirls"))
MANIFEST_FILE = os.path.join(THUMBS, "_manifest.json")
CACHE = os.environ.get("AG_CACHE", "/srv/spine-assets/apexgirls")
STATE_FILE = os.path.join(CACHE, "state.json")
CD_CACHE_FILE = os.path.join(CACHE, "cd-cache.json")

HOTUPDATE_URL = "https://jp-web.neorigin.com/hotupdate/version?pf=android&zipVersion=100&resVer=1002&appVer=2.1"
CONVERTER = os.environ.get(
    "SPINE_CONVERTER",
    "/opt/spine-converter/spine-converter-1.1.0-linux-x64/bin/spine-converter",
)
DES_KEY = b"zenggege"
UA = {"User-Agent": "UnityPlayer/2022.3.62f2"}

HERO_PREFIX = "assetbundle/rawassets/spine/hero/"
STATIC_HERO = "Static/hero.json"
STATIC_SKIN = "Static/hero_skin.json"
LANG_EN = "Lang/English/lang.json"
CARD_BUNDLE = "assetbundle/rawassets/newsprite/head/heronewcard/heronewcard"
HEAD_BUNDLE = "assetbundle/rawassets/newsprite/head/head"
TRACKED_FILES = {STATIC_HERO, STATIC_SKIN, LANG_EN, CARD_BUNDLE, HEAD_BUNDLE}

STITCH_EXT = (".json", ".skel", ".atlas", ".png")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def dec_apex(data: bytes) -> bytes:
    if data[:3] != b"\xbf\xbb\xef":
        return data
    body = data[3:]
    n = (len(body) // 8) * 8
    out = DES.new(DES_KEY, DES.MODE_ECB).decrypt(body[:n])
    if out and 1 <= out[-1] <= 8 and out[-out[-1] :] == bytes([out[-1]]) * out[-1]:
        out = out[:- out[-1]]
    return out + body[n:]


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> bytes:
    req_headers = {**UA, **(headers or {})}
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise
            last_err = exc
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def fetch_hotupdate() -> tuple[int, str, list[dict]]:
    raw = http_get(HOTUPDATE_URL, timeout=20)
    j = json.loads(raw.decode("utf-8"))
    zver = int(j.get("zipVersion") or 0)
    zipdir = str(j.get("zipdir") or "").rstrip("/")
    zlist = sorted(j.get("zipUpdateRes") or [], key=lambda x: int(x["version"]))
    if not zver or not zipdir or not zlist:
        raise RuntimeError(f"Respon hotupdate tidak lengkap: keys={list(j.keys())}")
    return zver, zipdir, zlist


def is_tracked_entry(fn: str) -> bool:
    if fn.endswith("/"):
        return False
    low = fn.lower()
    if low.startswith(HERO_PREFIX):
        return True
    return fn in TRACKED_FILES


def fetch_patch_cd(url: str, fsize: int) -> dict[str, list[int]]:
    """Baca Central Directory ZIP via HTTP Range, simpan hanya entri relevan."""
    tail_len = min(fsize, 262144)
    tail = http_get(url, headers={"Range": f"bytes={fsize - tail_len}-{fsize - 1}"}, timeout=25)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise RuntimeError(f"EOCD tidak ditemukan: {url}")
    cd_size, cd_off = (
        int.from_bytes(tail[eocd + 12 : eocd + 16], "little"),
        int.from_bytes(tail[eocd + 16 : eocd + 20], "little"),
    )
    tstart = fsize - tail_len
    if cd_off >= tstart:
        cd = tail[cd_off - tstart : cd_off - tstart + cd_size]
    else:
        cd = http_get(url, headers={"Range": f"bytes={cd_off}-{cd_off + cd_size - 1}"}, timeout=25)

    entries: dict[str, list[int]] = {}
    p = 0
    end = len(cd)
    while p < end and cd[p : p + 4] == b"PK\x01\x02":
        comp_method = int.from_bytes(cd[p + 10 : p + 12], "little")
        comp_sz = int.from_bytes(cd[p + 20 : p + 24], "little")
        uncomp_sz = int.from_bytes(cd[p + 24 : p + 28], "little")
        fn_len = int.from_bytes(cd[p + 28 : p + 30], "little")
        ex_len = int.from_bytes(cd[p + 30 : p + 32], "little")
        cm_len = int.from_bytes(cd[p + 32 : p + 34], "little")
        lfh_off = int.from_bytes(cd[p + 42 : p + 46], "little")
        fn = cd[p + 46 : p + 46 + fn_len].decode("utf-8", "replace")
        if is_tracked_entry(fn):
            entries[fn] = [comp_method, comp_sz, uncomp_sz, lfh_off]
        p += 46 + fn_len + ex_len + cm_len
    return entries


def fetch_zip_entry(zipdir: str, ver: int, info: list[int]) -> bytes:
    comp_method, comp_sz, _uncomp_sz, lfh_off = info
    url = f"{zipdir}/{ver}.zip"
    need = 30 + 512 + comp_sz
    chunk = http_get(url, headers={"Range": f"bytes={lfh_off}-{lfh_off + need - 1}"}, timeout=40)
    fn_len = int.from_bytes(chunk[26:28], "little")
    ex_len = int.from_bytes(chunk[28:30], "little")
    data_off = 30 + fn_len + ex_len
    comp_data = chunk[data_off : data_off + comp_sz]
    if len(comp_data) < comp_sz:
        start = lfh_off + data_off
        comp_data = http_get(url, headers={"Range": f"bytes={start}-{start + comp_sz - 1}"}, timeout=40)
    if comp_method == 0:
        return comp_data
    if comp_method == 8:
        return zlib.decompress(comp_data, -15)
    raise RuntimeError(f"Metode kompresi ZIP {comp_method} tidak didukung ({url})")


def load_json_file(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_json_file(path: str, data: dict, indent: int | None = 2) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=indent, ensure_ascii=False, sort_keys=(indent is not None))
    os.replace(tmp, path)


def sync_cd_cache(zipdir: str, zlist: list[dict], force: bool = False) -> tuple[dict[str, tuple[int, str, list[int]]], int]:
    """Muat/perbarui cache Central Directory semua patch ZIP, gabung versi terbaru per berkas."""
    cache = {} if force else load_json_file(CD_CACHE_FILE)
    if not isinstance(cache, dict):
        cache = {}

    missing_items = []
    for item in zlist:
        k = f"{item['version']}:{item['md5']}"
        if k not in cache:
            missing_items.append(item)

    if missing_items:
        log(f"mengambil Central Directory {len(missing_items)}/{len(zlist)} patch ZIP via HTTP Range...")
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
            futs = {
                ex.submit(fetch_patch_cd, f"{zipdir}/{it['version']}.zip", int(it["size"])): it
                for it in missing_items
            }
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                done += 1
                entries = fut.result()
                cache[f"{it['version']}:{it['md5']}"] = entries
                if done % 100 == 0 or done == len(missing_items):
                    log(f"  CD terscan {done}/{len(missing_items)}")
        # Simpan hanya entri untuk daftar patch aktif supaya ukuran tetap ramping
        active_keys = {f"{it['version']}:{it['md5']}" for it in zlist}
        cache = {k: v for k, v in cache.items() if k in active_keys}
        save_json_file(CD_CACHE_FILE, cache, indent=None)

    latest: dict[str, tuple[int, str, list[int]]] = {}
    for it in sorted(zlist, key=lambda x: int(x["version"])):
        ver = int(it["version"])
        md5 = str(it["md5"])
        cd = cache.get(f"{ver}:{md5}") or {}
        for fn, info in cd.items():
            latest[fn] = (ver, md5, info)

    return latest, len(missing_items)


def model_disk_ok(dir_path: str) -> bool:
    if not os.path.isdir(dir_path):
        return False
    files = os.listdir(dir_path)
    has_skel = any(f.endswith((".json", ".skel")) for f in files)
    has_atlas = any(f.endswith(".atlas") for f in files)
    has_png = any(f.endswith(".png") for f in files)
    return has_skel and has_atlas and has_png


def collect_targets(latest: dict[str, tuple[int, str, list[int]]]) -> tuple[list[dict], list[str], list[str]]:
    """Kumpulkan model lengkap dari patch + model lokal eksisting yang belum tersentuh patch."""
    by_dir: dict[str, dict[str, tuple[int, str, list[int]]]] = defaultdict(dict)
    for fn, rec in latest.items():
        if not fn.lower().startswith(HERO_PREFIX):
            continue
        rel = fn[len(HERO_PREFIX) :]
        parts = rel.split("/")
        if len(parts) != 2:
            continue
        by_dir[parts[0]][parts[1]] = rec

    disk_dirs = (
        {d for d in os.listdir(OUT) if not d.startswith("_") and os.path.isdir(os.path.join(OUT, d))}
        if os.path.isdir(OUT)
        else set()
    )

    targets: list[dict] = []
    skipped_incomplete: list[str] = []
    seen_dirs: set[str] = set()

    for dir_name in sorted(by_dir):
        fmap = by_dir[dir_name]
        skels = sorted(f for f in fmap if f.lower().endswith(".skel"))
        if not skels:
            continue
        sk = skels[0]
        stem = sk[:-5]
        atlas_name = f"{stem}.atlas"
        tex_name = stem

        skel_rec = fmap.get(sk)
        atlas_rec = fmap.get(atlas_name)
        tex_rec = fmap.get(tex_name)

        disk_dir = os.path.join(OUT, dir_name)
        has_disk_atlas = os.path.isfile(os.path.join(disk_dir, atlas_name))
        has_disk_png = os.path.isdir(disk_dir) and any(f.endswith(".png") for f in os.listdir(disk_dir))

        if not ((atlas_rec or has_disk_atlas) and (tex_rec or has_disk_png)):
            skipped_incomplete.append(dir_name)
            continue

        sig_parts = [f"{skel_rec[0]}:{skel_rec[1]}"]
        if atlas_rec:
            sig_parts.append(f"a:{atlas_rec[0]}:{atlas_rec[1]}")
        if tex_rec:
            sig_parts.append(f"t:{tex_rec[0]}:{tex_rec[1]}")

        targets.append(
            {
                "id": dir_name,
                "stem": stem,
                "skel": skel_rec,
                "atlas": atlas_rec,
                "tex": tex_rec,
                "sig": "|".join(sig_parts),
                "source": "patch",
            }
        )
        seen_dirs.add(dir_name)

    disk_only = sorted(disk_dirs - seen_dirs)
    for d in disk_only:
        dd = os.path.join(OUT, d)
        if model_disk_ok(dd):
            targets.append(
                {
                    "id": d,
                    "stem": d,
                    "skel": None,
                    "atlas": None,
                    "tex": None,
                    "sig": "local-base",
                    "source": "base",
                }
            )

    targets.sort(key=lambda x: x["id"])
    return targets, skipped_incomplete, disk_only


def read_text_asset(bundle_bytes: bytes) -> bytes:
    env = UnityPy.load(io.BytesIO(bundle_bytes))
    for obj in env.objects:
        if obj.type.name == "TextAsset":
            script = obj.read().m_Script
            return script.encode("utf-8", "surrogateescape") if isinstance(script, str) else bytes(script)
    raise RuntimeError("Tidak ada TextAsset di dalam bundle")


def extract_atlas_pages(atlas_text: str) -> list[str]:
    lines = atlas_text.replace("\r\n", "\n").split("\n")
    pages: list[str] = []
    for idx, line in enumerate(lines):
        s = line.strip()
        if not s or not s.lower().endswith(".png"):
            continue
        for nxt in lines[idx + 1 : idx + 4]:
            ns = nxt.strip()
            if ns:
                if ns.startswith("size:"):
                    pages.append(s)
                break
    return pages


def detect_skel_version(skel_bytes: bytes) -> tuple[int, int] | None:
    m = re.search(rb"(\d+)\.(\d+)\.\d+", skel_bytes[:80])
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def extract_one_model(job: dict, zipdir: str, force: bool = False) -> None:
    dir_name = job["id"]
    stem = job["stem"]
    dst = os.path.join(OUT, dir_name)
    os.makedirs(dst, exist_ok=True)

    # 1. Atlas
    atlas_path = os.path.join(dst, f"{stem}.atlas")
    if job["atlas"]:
        ver, _md5, info = job["atlas"]
        atlas_bytes = read_text_asset(fetch_zip_entry(zipdir, ver, info))
        tmp_a = atlas_path + ".tmp"
        with open(tmp_a, "wb") as f:
            f.write(atlas_bytes)
        os.replace(tmp_a, atlas_path)
    elif not os.path.isfile(atlas_path):
        raise RuntimeError(f"Atlas {stem}.atlas tidak tersedia di patch maupun disk")
    else:
        with open(atlas_path, "rb") as f:
            atlas_bytes = f.read()

    atlas_text = atlas_bytes.decode("utf-8", "replace")
    pages = extract_atlas_pages(atlas_text) or [f"{stem}.png"]

    # 2. Textures
    if job["tex"]:
        ver, _md5, info = job["tex"]
        tex_raw = fetch_zip_entry(zipdir, ver, info)
        env = UnityPy.load(io.BytesIO(tex_raw))
        tex_objs = {}
        for obj in env.objects:
            if obj.type.name == "Texture2D":
                d = obj.read()
                tex_objs[str(d.m_Name or "")] = d
        if not tex_objs:
            raise RuntimeError(f"Texture2D tidak ditemukan di bundle {dir_name}")

        tex_low = {k.lower(): v for k, v in tex_objs.items()}
        for page_fn in pages:
            pbase = os.path.basename(page_fn)
            pstem = os.path.splitext(pbase)[0]
            tobj = tex_objs.get(pstem) or tex_low.get(pstem.lower())
            if tobj is None and len(pages) == 1 and len(tex_objs) == 1:
                tobj = next(iter(tex_objs.values()))
            if tobj is None:
                raise RuntimeError(f"Texture page {page_fn} hilang (ada: {list(tex_objs.keys())})")
            out_png = os.path.join(dst, pbase)
            tmp_png = out_png + ".tmp"
            tobj.image.convert("RGBA").save(tmp_png, "PNG")
            os.replace(tmp_png, out_png)

    # 3. Skeleton (.skel -> convert to 3.8 JSON if < 3.8)
    ver, _md5, info = job["skel"]
    skel_bytes = read_text_asset(fetch_zip_entry(zipdir, ver, info))
    sver = detect_skel_version(skel_bytes)
    need_convert = sver is not None and sver < (3, 8)

    if need_convert:
        json_path = os.path.join(dst, f"{stem}.json")
        with tempfile.TemporaryDirectory(prefix="ag_skel_") as tmpdir:
            tmp_skel = os.path.join(tmpdir, f"{stem}.skel")
            tmp_json = os.path.join(tmpdir, f"{stem}.json")
            with open(tmp_skel, "wb") as f:
                f.write(skel_bytes)
            proc = subprocess.run(
                [CONVERTER, "convert", tmp_skel, tmp_json, "--to", "3.8", "--json", "--atlas", atlas_path],
                capture_output=True,
                text=True,
            )
            if proc.returncode not in (0, 3):
                raise RuntimeError(f"spine-converter {dir_name} rc={proc.returncode}: {proc.stderr.strip()}")
            with open(tmp_json, "rb") as f:
                jbytes = f.read()
        jobj = json.loads(jbytes.decode("utf-8"))
        if not jobj.get("bones"):
            raise RuntimeError(f"JSON konversi {dir_name} kosong/tanpa bones")
        tmp_out = json_path + ".tmp"
        with open(tmp_out, "wb") as f:
            f.write(jbytes)
        os.replace(tmp_out, json_path)
        stale_skel = os.path.join(dst, f"{stem}.skel")
        if os.path.exists(stale_skel):
            os.remove(stale_skel)
    else:
        skel_out = os.path.join(dst, f"{stem}.skel")
        tmp_out = skel_out + ".tmp"
        with open(tmp_out, "wb") as f:
            f.write(skel_bytes)
        os.replace(tmp_out, skel_out)
        stale_json = os.path.join(dst, f"{stem}.json")
        if os.path.exists(stale_json):
            os.remove(stale_json)


def load_static_tables(zipdir: str, latest: dict) -> tuple[dict[str, str], list[dict], list[dict]]:
    for fn in (LANG_EN, STATIC_HERO, STATIC_SKIN):
        if fn not in latest:
            raise RuntimeError(f"Berkas tabel {fn} tidak ditemukan di patch CD")

    ver_l, _, info_l = latest[LANG_EN]
    lang_obj = json.loads(dec_apex(fetch_zip_entry(zipdir, ver_l, info_l)).decode("utf-8", "replace"))
    lang = dict(line.split("=", 1) for line in lang_obj.get("lang", []) if "=" in line)

    ver_h, _, info_h = latest[STATIC_HERO]
    heroes = json.loads(dec_apex(fetch_zip_entry(zipdir, ver_h, info_h)).decode("utf-8", "replace")).get("data", [])

    ver_s, _, info_s = latest[STATIC_SKIN]
    skins = json.loads(dec_apex(fetch_zip_entry(zipdir, ver_s, info_s)).decode("utf-8", "replace")).get("data", [])
    return lang, heroes, skins


def sync_names_and_families(
    installed_dirs: set[str],
    lang: dict[str, str],
    heroes: list[dict],
    skins: list[dict],
    write_files: bool = True,
) -> tuple[int, int, dict[str, dict]]:
    """Bangun data/apexgirls-names.json & data/apexgirls-family.json."""
    hero_names: dict[str, str] = {}
    for h in heroes:
        hid = str(h.get("id") or "")
        if not hid:
            continue
        nm = lang.get(str(h.get("name") or ""), "").strip() or lang.get(f"hero{hid}1", "").strip()
        if nm:
            hero_names[hid] = nm

    # Kumpulkan record lengkap per leaf agar bisa membangun names + family + pemetaan thumb
    meta_by_leaf: dict[str, dict] = {}
    family_groups: dict[str, list[tuple[tuple, str, str]]] = defaultdict(list)

    def add_meta(leaf: str, hid: str, name: str, character: str, skin: str | None, kind: str, order_key: tuple, row: dict) -> None:
        if not leaf or leaf == "0":
            return
        if leaf not in meta_by_leaf:
            meta_by_leaf[leaf] = {
                "hid": hid,
                "name": name,
                "character": character,
                "skin": skin,
                "kind": kind,
                "pic": str(row.get("pic") or "").strip().lower(),
                "skin_icon": str(row.get("skin_icon") or "").strip().lower(),
                "care_pic": str(row.get("care_pic") or "").strip().lower(),
                "date_icon": str(row.get("date_icon") or "").strip().lower(),
                "care_date_icon": str(row.get("care_date_icon") or "").strip().lower(),
            }
        if hid:
            family_groups[hid].append((order_key, leaf, skin or ("Base" if kind == "hero" else "Care")))

    for h in heroes:
        hid = str(h.get("id") or "")
        bname = hero_names.get(hid, "")
        if not bname:
            continue
        base_leaf = str(h.get("show_action") or "").strip().lower()
        care_leaf = str(h.get("care_show_action") or "").strip().lower()
        if base_leaf and base_leaf != "0":
            add_meta(base_leaf, hid, bname, bname, None, "hero", (0, 0, 0, 0, base_leaf), h)
        if care_leaf and care_leaf != "0" and care_leaf != base_leaf:
            add_meta(care_leaf, hid, f"{bname} (Care)", bname, "Care", "care", (0, 1, 0, 0, care_leaf), h)

    for s in skins:
        hid = str(s.get("hero") or "")
        bname = hero_names.get(hid, "")
        sname = lang.get(str(s.get("skin_name") or ""), "").strip()
        is_def = int(s.get("default") or 0) == 1
        order_num = int(s.get("order") or 0)
        skin_id = int(s.get("id") or 0)

        if sname and bname and sname.lower() != bname.lower() and not is_def:
            skin_label = sname
            display = f"{bname} — {sname}"
        elif bname:
            skin_label = None if is_def else (sname or None)
            display = bname
        else:
            skin_label = None
            display = sname

        base_leaf = str(s.get("show_action") or "").strip().lower()
        care_leaf = str(s.get("care_show_action") or "").strip().lower()

        if base_leaf and base_leaf != "0" and display:
            add_meta(
                base_leaf,
                hid,
                display,
                bname or display,
                skin_label,
                "hero" if is_def else "skin",
                (0 if is_def else 1, 0, order_num, skin_id, base_leaf),
                s,
            )
        if care_leaf and care_leaf != "0" and care_leaf != base_leaf and display:
            c_label = f"{skin_label} (Care)" if skin_label else "Care"
            add_meta(
                care_leaf,
                hid,
                f"{display} (Care)",
                bname or display,
                c_label,
                "care",
                (0 if is_def else 1, 1, order_num, skin_id, care_leaf),
                s,
            )

    # Fallback untuk sub-varian ekstra (mis. hero_086_01..03, hero_pf01_086_b/f, hero_bg01_039_ca)
    names_out: dict[str, dict] = {}
    for leaf in sorted(installed_dirs):
        rec = meta_by_leaf.get(leaf)
        if rec:
            entry = {
                "name": rec["name"],
                "character": rec["character"],
                "kind": rec["kind"],
                "source": "apexgirls",
            }
            if rec["skin"]:
                entry["skin"] = rec["skin"]
            names_out[leaf] = entry
            continue

        m = re.match(r"^hero_(?:(?:bg|pf)\d+_)?(\d{3})(?:_(.+))?$", leaf)
        if m:
            base_key = f"hero_{m.group(1)}"
            base_rec = meta_by_leaf.get(base_key)
            if base_rec:
                suffix = m.group(2) or ""
                skin_txt = suffix.replace("_", " ").strip().upper() if suffix else "Variant"
                bname = base_rec["character"]
                names_out[leaf] = {
                    "name": f"{bname} — {skin_txt}",
                    "character": bname,
                    "skin": skin_txt,
                    "kind": "variant",
                    "source": "apexgirls",
                }
                if base_rec["hid"]:
                    family_groups[base_rec["hid"]].append(((2, 0, 0, 0, leaf), leaf, skin_txt))

    # Susun apexgirls-family.json untuk karakter dengan >= 2 model terpasang
    families_out = []
    for hid, items in sorted(family_groups.items()):
        seen_l = set()
        members = []
        for _okey, leaf, label in sorted(items, key=lambda x: x[0]):
            if leaf not in installed_dirs or leaf in seen_l:
                continue
            seen_l.add(leaf)
            members.append({"id": f"apexgirls/{leaf}", "label": label})
        if len(members) >= 2:
            families_out.append({"root": members[0]["id"], "members": members})

    if write_files:
        save_json_file(NAMES_FILE, names_out, indent=2)
        save_json_file(FAMILY_FILE, {"families": families_out}, indent=2)
    return len(names_out), len(families_out), meta_by_leaf


def sync_thumbnails(
    zipdir: str,
    latest: dict,
    installed_dirs: set[str],
    meta_by_leaf: dict[str, dict],
    force: bool = False,
) -> tuple[int, int]:
    """Ekstrak potret heronewcard + fallback head -> public/thumbs/apexgirls/_manifest.json."""
    os.makedirs(THUMBS, exist_ok=True)
    card_sprites: dict[str, object] = {}
    head_sprites: dict[str, object] = {}

    if CARD_BUNDLE in latest:
        ver_c, _, info_c = latest[CARD_BUNDLE]
        env_c = UnityPy.load(io.BytesIO(fetch_zip_entry(zipdir, ver_c, info_c)))
        for obj in env_c.objects:
            if obj.type.name == "Sprite":
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").lower()
                if nm:
                    card_sprites[nm] = d

    if HEAD_BUNDLE in latest:
        ver_h, _, info_h = latest[HEAD_BUNDLE]
        env_h = UnityPy.load(io.BytesIO(fetch_zip_entry(zipdir, ver_h, info_h)))
        for obj in env_h.objects:
            if obj.type.name == "Sprite":
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").lower()
                if nm:
                    head_sprites[nm] = d

    written = 0
    manifest: dict[str, str] = {}
    exported_keys: set[str] = set()

    def candidate_keys(leaf: str) -> list[str]:
        cands: list[str] = []

        def add(k: str) -> None:
            k = k.strip().lower()
            if k and k != "0" and k not in cands:
                cands.append(k)

        rec = meta_by_leaf.get(leaf)
        is_ca = leaf.endswith("_ca")
        base_leaf = leaf[:-3] if is_ca else leaf

        # 1. Coba varian care terlebih dahulu untuk *_ca
        if is_ca:
            if rec:
                if rec.get("care_date_icon"):
                    add(rec["care_date_icon"])
                if rec.get("care_pic"):
                    add(f"t{rec['care_pic']}_ca")
                    add(rec["care_pic"])
            add(f"t{leaf}")
            add(leaf)

        # 2. Kunci utama dari hero.json / hero_skin.json
        if rec:
            for field in ("date_icon", "pic", "skin_icon"):
                val = rec.get(field, "")
                if val:
                    add(f"t{val}" if not val.startswith("t") else val)
                    add(val)

        # 3. Kunci langsung dari nama folder + normalisasi pf*/num
        for probe in (leaf, base_leaf):
            add(f"t{probe}")
            add(probe)
            if probe.startswith("hero_jx_"):
                add("herojx_" + probe[len("hero_jx_") :])
            if probe == "charlotte" or probe == "charlotte_ca":
                add("thero_001_ca" if is_ca else "thero_001")
                add("hero_001")
            if probe == "ailin":
                add("thero_011")
                add("thero_001")
            m = re.match(r"^hero_(?:(?:bg|pf)\d+_)?(\d{3})(?:_.*)?$", probe)
            if m:
                add(f"thero_{m.group(1)}")
                add(f"hero_{m.group(1)}")
        return cands

    for leaf in sorted(installed_dirs):
        cands = candidate_keys(leaf)
        chosen_key = None
        is_card = False
        for k in cands:
            if k in card_sprites:
                chosen_key = k
                is_card = True
                break
            if k in head_sprites:
                chosen_key = k
                is_card = False
                break
        if not chosen_key:
            continue

        fname = f"{chosen_key}.webp"
        out_p = os.path.join(THUMBS, fname)
        if chosen_key not in exported_keys and (force or not os.path.isfile(out_p) or os.path.getsize(out_p) < 100):
            sp = card_sprites[chosen_key] if is_card else head_sprites[chosen_key]
            im = sp.image.convert("RGBA")
            if is_card:
                w, h = im.size
                side = min(w, h)
                x0 = max(0, (w - side) // 2)
                im = im.crop((x0, 0, x0 + side, side))
                if side != 160:
                    im = im.resize((160, 160), Image.Resampling.LANCZOS)
            tmp_p = out_p + ".tmp"
            im.save(tmp_p, "WEBP", quality=88)
            os.replace(tmp_p, out_p)
            written += 1
        exported_keys.add(chosen_key)
        manifest[f"apexgirls/{leaf}"] = fname

    save_json_file(MANIFEST_FILE, manifest, indent=2)
    return written, len(manifest)


def cmd_self_check() -> int:
    zver, zipdir, zlist = fetch_hotupdate()
    latest, fetched_cds = sync_cd_cache(zipdir, zlist)
    targets, skipped, disk_only = collect_targets(latest)
    patch_cnt = sum(1 for t in targets if t["source"] == "patch")
    print(
        json.dumps(
            {
                "ok": True,
                "game": "apexgirls",
                "version": str(zver),
                "patches": len(zlist),
                "fetched_cds": fetched_cds,
                "expected": len(targets),
                "patch_models": patch_cnt,
                "disk_only": len(disk_only),
                "skipped_incomplete_new": skipped,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_check(force: bool) -> int:
    saved = load_json_file(STATE_FILE)
    zver, zipdir, zlist = fetch_hotupdate()
    last_md5 = str(zlist[-1]["md5"]) if zlist else ""

    if (
        not force
        and saved.get("zipVersion") == zver
        and saved.get("lastMd5") == last_md5
        and saved.get("expected")
        and isinstance(saved.get("models"), dict)
    ):
        expected = int(saved["expected"])
        have = sum(1 for d in saved["models"] if model_disk_ok(os.path.join(OUT, d)))
        if have == expected:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "game": "apexgirls",
                        "version": str(zver),
                        "changed": False,
                        "expected": expected,
                        "have": have,
                        "missing": 0,
                        "new": 0,
                    },
                    ensure_ascii=False,
                )
            )
            return 0

    latest, _ = sync_cd_cache(zipdir, zlist, force=force)
    targets, skipped, _ = collect_targets(latest)
    model_sigs = saved.get("models") or {}

    have = 0
    pending = 0
    for t in targets:
        if t["source"] == "base":
            if model_disk_ok(os.path.join(OUT, t["id"])):
                have += 1
        elif model_sigs.get(t["id"]) == t["sig"] and model_disk_ok(os.path.join(OUT, t["id"])):
            have += 1
        else:
            pending += 1

    print(
        json.dumps(
            {
                "ok": True,
                "game": "apexgirls",
                "version": str(zver),
                "changed": pending > 0 or saved.get("zipVersion") != zver,
                "expected": len(targets),
                "have": have,
                "missing": pending,
                "new": pending,
                "skipped_incomplete": len(skipped),
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_apply(workers: int, limit: int, skip_thumbs: bool, skip_meta: bool, force: bool) -> int:
    saved = load_json_file(STATE_FILE)
    zver, zipdir, zlist = fetch_hotupdate()
    last_md5 = str(zlist[-1]["md5"]) if zlist else ""
    log(f"Apex Girls zipVersion={zver} ({len(zlist)} patch)")

    latest, _ = sync_cd_cache(zipdir, zlist, force=force)
    targets, skipped, _ = collect_targets(latest)
    if skipped:
        log(f"melewati {len(skipped)} entri patch parsial tanpa atlas/tekstur: {skipped}")

    model_sigs: dict[str, str] = dict(saved.get("models") or {})
    pending = []
    already_have = 0
    for t in targets:
        if t["source"] == "base":
            already_have += 1
            model_sigs[t["id"]] = t["sig"]
            continue
        if not force and model_sigs.get(t["id"]) == t["sig"] and model_disk_ok(os.path.join(OUT, t["id"])):
            already_have += 1
        else:
            pending.append(t)

    if limit > 0:
        pending = pending[:limit]

    if pending and not os.path.isfile(CONVERTER):
        raise RuntimeError(f"spine-converter tidak ditemukan di {CONVERTER}")

    log(f"target={len(targets)} model, sudah terkini={already_have}, antrean unduh/konversi={len(pending)}")

    written = 0
    new_ids: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    if pending:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(extract_one_model, j, zipdir, force): j for j in pending}
            for fut in concurrent.futures.as_completed(futs):
                j = futs[fut]
                done += 1
                try:
                    fut.result()
                    with lock:
                        written += 1
                        model_sigs[j["id"]] = j["sig"]
                        new_ids.append(f"apexgirls/{j['id']}")
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"{j['id']}: {exc}")
                if done % 25 == 0 or done == len(pending):
                    log(f"  progres {done}/{len(pending)} (ok={written}, gagal={len(errors)})")

    installed_dirs = (
        {d for d in os.listdir(OUT) if not d.startswith("_") and model_disk_ok(os.path.join(OUT, d))}
        if os.path.isdir(OUT)
        else set()
    )

    names_cnt = 0
    fam_cnt = 0
    thumbs_written = 0
    thumb_matched = 0
    if not skip_meta or not skip_thumbs:
        lang, heroes, skins = load_static_tables(zipdir, latest)
        names_cnt, fam_cnt, meta_by_leaf = sync_names_and_families(
            installed_dirs, lang, heroes, skins, write_files=not skip_meta
        )
        if not skip_meta:
            log(f"metadata: {names_cnt} nama EN, {fam_cnt} family varian")

        if not skip_thumbs:
            thumbs_written, thumb_matched = sync_thumbnails(zipdir, latest, installed_dirs, meta_by_leaf, force=force)
            log(f"thumbnail potret: {thumb_matched}/{len(installed_dirs)} cocok (baru={thumbs_written})")

    if limit == 0 and not errors:
        valid_ids = {t["id"] for t in targets}
        model_sigs = {k: v for k, v in model_sigs.items() if k in valid_ids}
        saved["zipVersion"] = zver
        saved["lastMd5"] = last_md5
        saved["expected"] = len(targets)

    saved["models"] = model_sigs
    saved["updatedAt"] = int(time.time())
    save_json_file(STATE_FILE, saved, indent=2)

    out = {
        "ok": len(errors) == 0,
        "game": "apexgirls",
        "version": str(zver),
        "expected": len(targets),
        "have": len(installed_dirs),
        "missing": max(0, len(targets) - len(installed_dirs)),
        "written": written,
        "new": len(new_ids),
        "new_ids": sorted(new_ids),
        "failed": len(errors),
        "errors": errors[:20],
        "names": names_cnt,
        "families": fam_cnt,
        "thumbs": thumbs_written,
        "thumb_matched": thumb_matched,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Apex Girls live HotUpdate COS auto-updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--skip-thumbs", action="store_true")
    ap.add_argument("--skip-meta", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check()
    if args.check:
        return cmd_check(args.force)
    if args.apply:
        return cmd_apply(args.workers, args.limit, args.skip_thumbs, args.skip_meta, args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
