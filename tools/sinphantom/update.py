#!/usr/bin/env python3
"""Pembaru The S.I.N. Phantom (EROLABS) — Spine 4.1 dari CDN resmi.

Rantai sumbernya PUBLIK (tanpa login / tanpa APK lokal):

  1. Config  : projectsin.future-step.net:12000/ServerConfig/GetConfig
               ?appVersion=1.01&customAppIdentifier=EROLAB_ANDROID_RELEASE
               -> AssetBundlePath (asset.peachhan.com) + MasterDataDownloadPath.
  2. Katalog : <AssetBundlePath>Android/<MD5("Androidversion.json")>.ab
               = 9A188D7BF0BF119DE38B57A44DF3A917.ab. Berkasnya di-XOR
               rolling: plain[i] = cipher[i] ^ (i % 63). Hasilnya JSON
               {version, assetBundleMetadatas:{path:{hash,fileSizeInMB,...}}}.
  3. Bundle  : <AssetBundlePath>Android/<MD5("Android"+path)>.ab
               Prefix "UtS\\0 5.0." (fake header) + "UnityFS" di offset ~1-2 KB.
               Buang prefix, load dengan UnityPy (FALLBACK_UNITY_VERSION
               2022.3.62f2 karena versi Unity disembunyikan).
  4. Nama    : master-data.bytes (AES-256-CBC, KEY/IV sama dengan Zone Nova)
               berisi MasterMemory/MessagePack + LZ4; tabel translation_ds
               memuat ["CHARACTER_NAME_<id>", zh-TW, EN, ja, zh-CN].
  5. Thumbnail: langsung dari bundle ikon karakter di CDN resmi
                (ui/icon/characterbundle/charicon_<id>, fallback avataricon /
                remembrancefull / gachabundle).

Pemakaian:
    /srv/venv-spine/bin/python tools/sinphantom/update.py --check
    /srv/venv-spine/bin/python tools/sinphantom/update.py --apply
    /srv/venv-spine/bin/python tools/sinphantom/update.py --apply --offline
"""
import argparse
import concurrent.futures as cf
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.environ.get("SP_OUT", os.path.join(ROOT, "assets", "sinphantom"))
DATA = os.path.join(ROOT, "data")
THUMBS = os.environ.get("SP_THUMBS", os.path.join(ROOT, "public", "thumbs", "sinphantom"))
CACHE = os.environ.get("SP_CACHE", "/srv/spine-assets/sinphantom")
STATE_FILE = os.path.join(CACHE, "state.json")
NAMES_FILE = os.path.join(DATA, "sinphantom-names.json")
FAMILY_FILE = os.path.join(DATA, "sinphantom-family.json")
MANIFEST_FILE = os.path.join(THUMBS, "_manifest.json")

CONFIG_URL = ("https://projectsin.future-step.net:12000/ServerConfig/GetConfig"
              "?appVersion=1.01&customAppIdentifier=EROLAB_ANDROID_RELEASE")
MASTER_URL = "https://asset.peachhan.com/m5gameasset/Prod/master-data.bytes"
PLATFORM = "Android"
UNITY_VERSION = "2022.3.62f2"
XOR_MOD = 63
AES_KEY = "2c3a1bd0629a269cf539b35d01af6317d5b6302576331a1ad6e7af6414bfc719"
AES_IV = "f539b35d01af6317c19d9f69c7f4d1fc"
UA = "UnityPlayer/2022.3.62f2 (UnityWebRequest/1.0, libcurl/7.80.0-DEV)"
WORKERS = 12
PAGE_RE = re.compile(r"\.(png|webp|jpe?g)$", re.I)
# Tangkap portrait, cg/1..3, dan battle (termasuk typo "charaterspine" di CDN).
SPINE_RE = re.compile(
    r"prefab/charac?terspine/(?P<kind>cg|portrait|battle)/(?:(?P<cg>\d+)/)?(?P<id>\d+)$"
)


def _log(m):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), m))
    sys.stderr.flush()


def http_get(url, tries=3, timeout=120):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"GET gagal {url}: {last}")


def cached(name, raw, offline=False):
    p = os.path.join(CACHE, name)
    if offline:
        with open(p, "rb") as f:
            return f.read()
    tmp = p + ".part"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, p)
    return raw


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


def ab_name(path):
    """Nama berkas AB = MD5(platform + path logis) uppercase."""
    return hashlib.md5((PLATFORM + path).encode("utf-8")).hexdigest().upper() + ".ab"


def ab_url(cfg, path):
    return cfg["AssetBundlePath"].rstrip("/") + "/" + PLATFORM + "/" + ab_name(path)


def xor_stream(raw):
    """Dekrip version.json: plain[i] = cipher[i] ^ (i % 63)."""
    return bytes(c ^ (i % XOR_MOD) for i, c in enumerate(raw))


def get_config(offline=False):
    p = os.path.join(CACHE, "config.json")
    if offline:
        raw = open(p, "rb").read()
    else:
        raw = cached("config.json", http_get(CONFIG_URL, timeout=60), False)
    cfg = json.loads(raw)
    if not cfg.get("AssetBundlePath"):
        raise RuntimeError("AssetBundlePath kosong — config server sedang tidak merilis aset")
    return cfg, raw


def get_catalog(cfg, offline=False):
    if offline:
        return json.load(open(os.path.join(CACHE, "version.json"), encoding="utf-8")), \
            open(os.path.join(CACHE, "version.ab"), "rb").read()
    raw = http_get(ab_url(cfg, "version.json"), timeout=90)
    plain = xor_stream(raw)
    cat = json.loads(plain.decode("utf-8"))
    cached("version.ab", raw, False)
    cached("version.json", plain, False)
    return cat, raw


def aes_decrypt(raw):
    """AES-256-CBC + PKCS7."""
    p = subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-K", AES_KEY,
         "-iv", AES_IV, "-nopad"],
        input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    )
    plain = p.stdout
    pad = plain[-1]
    if not 1 <= pad <= 16 or plain[-pad:] != bytes([pad]) * pad:
        raise ValueError("PKCS7 padding tidak valid (key/IV berubah?)")
    return plain[:-pad]


def master_names(plain):
    """Ambil CHARACTER_NAME_* (kolom EN, fallback ZH) dari tabel translation_ds."""
    import lz4.block  # noqa: PLC0415
    import msgpack  # noqa: PLC0415

    up = msgpack.Unpacker(raw=False, strict_map_key=False)
    up.feed(plain)
    header = next(up)
    base = up.tell()
    off, length = header["translation_ds"]
    region = plain[base + off:base + off + length]
    first = region[0]
    if first == 0xC7:
        elen, etype, pstart = region[1], region[2], 3
    elif first == 0xC8:
        elen, etype, pstart = struct.unpack_from(">H", region, 1)[0], region[3], 4
    else:
        elen, etype, pstart = struct.unpack_from(">I", region, 1)[0], region[5], 6
    payload = region[pstart:pstart + elen]
    if etype == 99:
        if payload[0] == 0xD2:
            size, comp = struct.unpack_from(">i", payload, 1)[0], payload[5:]
        else:
            size, comp = struct.unpack_from("<i", payload, 0)[0], payload[4:]
        rows = msgpack.unpackb(
            lz4.block.decompress(comp, uncompressed_size=size),
            raw=False, strict_map_key=False)
    else:
        rows = msgpack.unpackb(region, raw=False, strict_map_key=False)
    names = {}
    for r in rows:
        if isinstance(r, list) and len(r) >= 4 and str(r[0]).startswith("CHARACTER_NAME_"):
            val = str(r[2] or r[1] or "").strip()
            if val:
                names[str(r[0]).replace("CHARACTER_NAME_", "")] = val
    return names


def spine_entries(cat):
    """[(path_logis, meta, kind, cg_no, char_id, folder)] untuk semua bundle Spine."""
    out = []
    seen = set()
    for path, meta in sorted(cat["assetBundleMetadatas"].items()):
        m = SPINE_RE.search(path)
        if not m:
            continue
        kind, cg, cid = m.group("kind"), m.group("cg"), m.group("id")
        if kind == "cg":
            folder = f"cg{cg}_{cid}"
        elif kind == "battle":
            folder = f"battle_{cid}"
        else:
            folder = f"portrait_{cid}"
        if folder in seen:
            continue
        seen.add(folder)
        out.append((path, meta, kind, cg, cid, folder))
    return out


def extract_ab(raw, dest):
    """Buang fake-header UtS, load UnityPy, tulis .skel/.atlas/.png."""
    import warnings  # noqa: PLC0415
    import UnityPy  # noqa: PLC0415

    warnings.filterwarnings("ignore", category=UserWarning)
    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION
    i = raw.find(b"UnityFS", 0, 16384)
    if i < 0:
        return None
    env = UnityPy.load(io.BytesIO(raw[i:]))
    texts, texes = {}, {}
    for obj in env.objects:
        try:
            d = obj.read()
        except Exception:  # noqa: BLE001
            continue
        n = getattr(d, "m_Name", "") or ""
        if obj.type.name == "TextAsset":
            s = getattr(d, "m_Script", b"")
            if isinstance(s, str):
                s = s.encode("utf-8", "surrogateescape")
            texts[n] = bytes(s or b"")
        elif obj.type.name == "Texture2D":
            try:
                texes[n] = d.image.convert("RGBA")
            except Exception:  # noqa: BLE001
                pass
    skels = [n for n in texts if n.lower().endswith(".skel")]
    atlases = [n for n in texts if n.lower().endswith(".atlas")]
    if not skels or not atlases:
        return None
    os.makedirs(dest, exist_ok=True)
    stem = None
    atlas_txt = texts[atlases[0]].decode("utf-8", "replace")
    lines = atlas_txt.splitlines(True)
    out_lines = []
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not PAGE_RE.search(s) or ln[:1].isspace():
            out_lines.append(ln)
            continue
        nxt = next((lines[j].strip() for j in
                    range(idx + 1, min(len(lines), idx + 4)) if lines[j].strip()), "")
        if not re.match(r"^size:", nxt, re.I):
            out_lines.append(ln)
            continue
        safe_page = re.sub(r"\s+", "_", s)
        out_lines.append(ln.replace(s, safe_page, 1))
        key = re.sub(r"\.(png|webp|jpe?g)$", "", s, flags=re.I)
        img = texes.get(key) or texes.get(s) or next(
            (v for k, v in texes.items() if k.startswith(key)), None)
        if img is None:
            continue
        with open(os.path.join(dest, safe_page), "wb") as f:
            buf = io.BytesIO()
            img.save(buf, "PNG")
            f.write(buf.getvalue())
    for n in skels:
        safe_n = re.sub(r"\s+", "_", n)
        stem = re.sub(r"\.skel$", "", safe_n, flags=re.I)
        with open(os.path.join(dest, safe_n), "wb") as f:
            f.write(texts[n])
    for n in atlases:
        safe_n = re.sub(r"\s+", "_", n)
        body = "".join(out_lines).encode("utf-8") if n == atlases[0] else texts[n]
        with open(os.path.join(dest, safe_n), "wb") as f:
            f.write(body)
    return stem


def extract_icon_ab(raw):
    """Ambil Texture2D terbesar dari bundle ikon karakter di CDN."""
    import warnings  # noqa: PLC0415
    import UnityPy  # noqa: PLC0415

    warnings.filterwarnings("ignore", category=UserWarning)
    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION
    i = raw.find(b"UnityFS", 0, 16384)
    if i < 0:
        return None
    env = UnityPy.load(io.BytesIO(raw[i:]))
    best = None
    best_px = 0
    for obj in env.objects:
        if obj.type.name != "Texture2D":
            continue
        try:
            d = obj.read()
            im = d.image.convert("RGBA")
            px = im.width * im.height
            if px > best_px:
                best = im
                best_px = px
        except Exception:  # noqa: BLE001
            continue
    return best


def icon_bundle_for(cid, metas):
    """Pilih bundle ikon terbaik di CDN resmi untuk karakter `cid`."""
    candidates = [
        f"ui/icon/characterbundle/charicon_{cid}",
        f"ui/icon/avatariconbundle/player_icon_{cid}_a",
        f"ui/icon/remembrancefullbundle/rememfull_{cid}",
        f"ui/icon/gachabundle/gacha_banner_character_{cid}",
    ]
    for p in candidates:
        if p in metas:
            return p
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--offline", action="store_true",
                    help="pakai config/katalog/master/AB yang sudah ada di cache")
    a = ap.parse_args()
    if not (a.check or a.apply):
        a.check = True

    os.makedirs(CACHE, exist_ok=True)
    saved = load_state()
    cfg, cfg_raw = get_config(a.offline)
    cat, cat_raw = get_catalog(cfg, a.offline)
    ver = hashlib.sha1(cfg_raw + cat_raw).hexdigest()[:12]
    entries = spine_entries(cat)
    installed = set(saved.get("installed") or [])
    if not installed and os.path.isdir(OUT):
        installed = {
            n for n in os.listdir(OUT)
            if not n.startswith("_") and os.path.isdir(os.path.join(OUT, n))
        }
    expected = len(installed) if (saved.get("version") == ver and installed) else len(entries)
    result = {
        "ok": True,
        "version": ver,
        "previous": saved.get("version") or None,
        "changed": ver != saved.get("version"),
        "catalogVersion": cat.get("version"),
        "catalogBundles": len(cat["assetBundleMetadatas"]),
        "expected": expected,
        "have": len(installed),
        "new": max(0, expected - len(installed)),
        "source": "projectsin.future-step.net + asset.peachhan.com",
    }
    if a.check:
        saved["checkedAt"] = int(time.time())
        save_state(saved)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0

    _log(f"katalog v{cat.get('version')}: {len(cat['assetBundleMetadatas'])} bundle, "
         f"{len(entries)} kandidat Spine")

    # --- master data (nama karakter Inggris) --------------------------------
    md_path = os.path.join(CACHE, "master-data.bytes")
    if a.offline:
        md_raw = open(md_path, "rb").read()
    else:
        md_raw = cached("master-data.bytes",
                        http_get(cfg.get("MasterDataDownloadPath") or MASTER_URL,
                                 timeout=180), False)
    names_en = master_names(aes_decrypt(md_raw))
    _log(f"nama karakter EN: {len(names_en)}")

    # --- unduh + ekstrak semua bundle Spine ---------------------------------
    jobs = [(path, folder, kind, cg, cid) for path, _meta, kind, cg, cid, folder in entries]
    dl_dir = os.path.join(CACHE, "bundles")
    os.makedirs(dl_dir, exist_ok=True)

    def fetch(job):
        path, folder, kind, cg, cid = job
        p = os.path.join(dl_dir, ab_name(path))
        if os.path.exists(p) and os.path.getsize(p) > 0:
            return (folder, p, None)
        try:
            if a.offline:
                raise RuntimeError("offline: berkas AB belum ada di cache")
            raw = http_get(ab_url(cfg, path), timeout=180)
            tmp = p + ".part"
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, p)
            return (folder, p, None)
        except Exception as e:  # noqa: BLE001
            return (folder, None, f"{path}: {str(e)[:70]}")

    okc = 0
    fails = []
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for i, (folder, p, err) in enumerate(ex.map(fetch, jobs), 1):
            if err:
                fails.append(err)
                continue
            okc += 1
            if i % 30 == 0:
                _log(f"  unduh {i}/{len(jobs)} ok={okc} gagal={len(fails)}")
    _log(f"unduh selesai: {okc}/{len(jobs)}, gagal={len(fails)}")

    names, families, new_ids, model_meta = {}, {}, [], {}
    for path, folder, kind, cg, cid in jobs:
        p = os.path.join(dl_dir, ab_name(path))
        if not os.path.exists(p):
            continue
        dest = os.path.join(OUT, folder)
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        try:
            stem = extract_ab(open(p, "rb").read(), dest)
        except Exception as e:  # noqa: BLE001
            _log(f"  GAGAL ekstrak {folder}: {str(e)[:70]}")
            continue
        if not stem:
            shutil.rmtree(dest, ignore_errors=True)
            continue
        char = names_en.get(cid) or f"Character {cid}"
        if kind == "cg":
            vlabel = f"CG {cg}"
            klabel = "CG"
        elif kind == "battle":
            vlabel = "Battle"
            klabel = "Battle"
        else:
            vlabel = "Portrait"
            klabel = "Portrait"
        names[folder] = {
            "name": f"{char} — {vlabel}", "character": char, "id": cid,
            "kind": klabel, "variant": vlabel,
            "source": "The S.I.N. Phantom master-data translation_ds",
        }
        mid = f"sinphantom/{folder}"
        new_ids.append(mid)
        model_meta[folder] = (char, cid)
        families.setdefault(cid, []).append({
            "id": mid, "label": vlabel,
            "default": kind == "portrait",
            "order": 0 if kind == "portrait" else (1 if kind == "cg" else 2),
            "name": char,
        })

    # --- nama + family ------------------------------------------------------
    os.makedirs(DATA, exist_ok=True)
    fam_list = []
    for cid, mem in sorted(families.items()):
        if len(mem) < 2:
            continue
        mem.sort(key=lambda x: (x["order"], x["id"]))
        fam_list.append({"root": mem[0]["id"], "name": mem[0]["name"],
                         "members": [{"id": x["id"], "label": x["label"]} for x in mem]})
    for p, payload in ((NAMES_FILE, names), (FAMILY_FILE, {"families": fam_list})):
        with open(p + ".part", "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(p + ".part", p)

    # --- thumbnail ikon karakter dari CDN resmi -----------------------------
    os.makedirs(THUMBS, exist_ok=True)
    from PIL import Image  # noqa: PLC0415

    metas = cat["assetBundleMetadatas"]
    cids = sorted({cid for _, cid in model_meta.values()})
    icon_jobs = []
    for cid in cids:
        ip = icon_bundle_for(cid, metas)
        if ip:
            icon_jobs.append((cid, ip))

    def one_icon(item):
        cid, ip = item
        out = os.path.join(THUMBS, f"{cid}.webp")
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return True
        try:
            cp = os.path.join(dl_dir, ab_name(ip))
            if os.path.exists(cp) and os.path.getsize(cp) > 0:
                raw = open(cp, "rb").read()
            elif a.offline:
                return False
            else:
                raw = http_get(ab_url(cfg, ip), timeout=90)
                with open(cp + ".part", "wb") as f:
                    f.write(raw)
                os.replace(cp + ".part", cp)
            im = extract_icon_ab(raw)
            if im is None:
                return False
            im.thumbnail((320, 420), Image.Resampling.LANCZOS)
            tmp = out + ".part"
            im.save(tmp, "WEBP", quality=82, method=4)
            os.replace(tmp, out)
            return True
        except Exception as e:  # noqa: BLE001
            _log(f"  gagal thumbnail {cid}: {str(e)[:60]}")
            return False

    with cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
        list(ex.map(one_icon, icon_jobs))

    manifest = {}
    for folder, (_char, cid) in model_meta.items():
        if os.path.exists(os.path.join(THUMBS, f"{cid}.webp")):
            manifest[f"sinphantom/{folder}"] = f"{cid}.webp"
    with open(MANIFEST_FILE + ".part", "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(MANIFEST_FILE + ".part", MANIFEST_FILE)
    used = set(manifest.values())
    for f in os.listdir(THUMBS):
        if f.endswith(".webp") and f not in used:
            os.remove(os.path.join(THUMBS, f))

    saved.update({
        "version": ver, "catalogVersion": cat.get("version"),
        "appliedAt": int(time.time()), "installed": sorted(names),
        "models": len(new_ids), "names": len(names_en),
        "families": len(fam_list), "thumbs": len(used),
    })
    save_state(saved)
    result.update({
        "expected": len(names), "have": len(names), "new": 0,
        "added": len(new_ids), "new_ids": new_ids,
        "new_models": [x.split("/", 1)[1] for x in new_ids],
        "names": len(names), "families": len(fam_list),
        "thumbJobs": len(icon_jobs), "thumbs": len(used),
        "failedFiles": len(fails),
    })
    _log(f"=== selesai: {len(names)} model, {len(fam_list)} family, "
         f"{len(used)} thumbnail, gagal unduh={len(fails)}")
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
