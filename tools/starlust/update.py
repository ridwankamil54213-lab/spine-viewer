#!/usr/bin/env python3
"""Live updater & extractor untuk Star Lust (Erolabs / Nutaku / Pinkcore, Spine 4.0.64).

Pipeline LIVE (tanpa login / cookie):
  1. Cek versi APK terbaru: https://gi.nutaku.com/apk-info/star-lusts -> {"version": N}
  2. Jika versi APK berubah (atau belum ada di state): baca `assets/aa/settings.json`
     + `assets/bin/Data/globalgamemanagers` langsung dari APK via HTTP Range untuk
     mendapat `versionName` (mis. `1.41.0`) dan nama `catalog_<ts>.hash`.
  3. Ambil `cdn_domain` dari https://cdn-aussetzen-ls.pinkcore.net/
  4. Probe live patch `Nutaku/Android/prod/<ver>.0.<patch>/catalog_<ts>.hash` sampai
     patch tertinggi, lalu ambil `catalog_<ts>.json` LIVE.
  5. Diff bundle `*spine*.bundle` (nama sudah memuat hash 32-hex) terhadap state & disk.
  6. Unduh bundle baru/berubah, ekstrak TextAsset (.json/.skel + .atlas) + Texture2D (.png)
     ke `assets/starlust/<kind>/<id>/`.

Pakai:
  python tools/starlust/update.py --check
  python tools/starlust/update.py --apply [--force] [--skip-publish] [--out DIR] [--limit N]
  python tools/starlust/update.py --self-check
"""
import argparse
import concurrent.futures
import io
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_OUT = os.path.join(ROOT, "assets", "starlust")
STATE_PATH = os.path.join(ROOT, "data", "starlust-state.json")

APK_INFO_URL = os.environ.get("SL_APK_INFO_URL", "https://gi.nutaku.com/apk-info/star-lusts")
APK_REDIRECT_URL = os.environ.get(
    "SL_APK_REDIRECT_URL",
    "https://www.nutaku.net/games/star-lusts/app-update/?type=apk",
)
CDN_DISCOVERY_URL = os.environ.get("SL_CDN_DISCOVERY_URL", "https://cdn-aussetzen-ls.pinkcore.net/")
PLACEHOLDER = "{LSGlobalConfig.AssetLoadPath}/"
UA_WEB = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
UA_UNITY = "UnityPlayer/2021.3.45f2 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)"


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, ua=UA_UNITY, timeout=30, retries=3, headers=None):
    hdrs = {"User-Agent": ua}
    if headers:
        hdrs.update(headers)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def read_apk_metadata():
    """Read versionName & catalog hash filename from latest Nutaku APK over HTTP Range."""
    req = urllib.request.Request(APK_REDIRECT_URL, headers={"User-Agent": UA_WEB}, method="HEAD")
    with urllib.request.urlopen(req, timeout=20) as r:
        apk_url = r.geturl()
        total = int(r.headers["Content-Length"])

    def fetch_range(start, end):
        return http_get(apk_url, ua=UA_WEB, timeout=25, retries=3, headers={"Range": f"bytes={start}-{end}"})

    tail = fetch_range(max(0, total - 131072), total - 1)
    ep = tail.rfind(b"PK\x05\x06")
    if ep < 0:
        raise RuntimeError("EOCD tidak ditemukan di APK Star Lust")
    cd_sz, cd_off = struct.unpack_from("<II", tail, ep + 12)
    cd = fetch_range(cd_off, cd_off + cd_sz - 1)

    want = {"assets/aa/settings.json", "assets/bin/Data/globalgamemanagers"}
    found = {}
    p = 0
    while p < len(cd) and cd[p : p + 4] == b"PK\x01\x02":
        cm, _, _, _, csz, usz, fl, el, cl, _, _, _, loff = struct.unpack_from("<HHHIIIHHHHHII", cd, p + 10)
        fn = cd[p + 46 : p + 46 + fl].decode("utf-8", "replace")
        if fn in want:
            lh = fetch_range(loff, loff + 29)
            lfl, lel = struct.unpack_from("<HH", lh, 26)
            d = fetch_range(loff + 30 + lfl + lel, loff + 30 + lfl + lel + csz - 1)
            found[fn] = zlib.decompress(d, -15) if cm == 8 else d
            if len(found) == len(want):
                break
        p += 46 + fl + el + cl

    settings_txt = found["assets/aa/settings.json"].decode("utf-8", "replace")
    m_cat = re.search(r"catalog_[0-9.]+\.hash", settings_txt)
    if not m_cat:
        raise RuntimeError("catalog_*.hash tidak ditemukan di settings.json")
    hash_fn = m_cat.group(0)

    ggm = found["assets/bin/Data/globalgamemanagers"]
    m_ver = re.search(rb"\b(1\.\d{2,3}\.\d+)\b", ggm)
    if not m_ver:
        raise RuntimeError("versionName tidak ditemukan di globalgamemanagers")
    app_ver = m_ver.group(1).decode("ascii")
    return app_ver, hash_fn


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(str(name))).strip("_")


def model_id(bundle_name):
    stem = bundle_name[:-7] if bundle_name.endswith(".bundle") else bundle_name
    parts = stem.split("_")
    kept = []
    for p in parts:
        if re.fullmatch(r"[0-9a-f]{32}", p):
            break
        kept.append(p)
    kind = kept[0] if kept else (parts[0] if parts else stem)
    rest = "_".join(kept[1:]) if len(kept) > 1 else stem
    return f"{safe(kind)}/{safe(rest) or 'model'}"


def fetch_live_catalog(state):
    apk_info = json.loads(http_get(APK_INFO_URL, ua=UA_WEB, timeout=20).decode("utf-8"))
    apk_ver = int(apk_info["version"])

    # Reuse app_ver/hash_fn from state only when live apk_ver matches.
    if state.get("apk_version") == apk_ver and state.get("app_version") and state.get("catalog_hash_file"):
        app_ver = state["app_version"]
        hash_fn = state["catalog_hash_file"]
    else:
        app_ver, hash_fn = read_apk_metadata()

    cdn = json.loads(http_get(CDN_DISCOVERY_URL, ua=UA_WEB, timeout=20).decode("utf-8"))["cdn_domain"].rstrip("/")
    base_prefix = f"{cdn}/Nutaku/Android/prod/{app_ver}.0."

    best_patch = None
    best_hash = None
    for patch in range(0, 40):
        u = f"{base_prefix}{patch}/{hash_fn}"
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA_UNITY})
            with urllib.request.urlopen(req, timeout=10) as r:
                best_hash = r.read().decode("utf-8", "replace").strip()
                best_patch = patch
        except urllib.error.HTTPError:
            if best_patch is not None:
                break
            if patch >= 5:
                break
    if best_patch is None:
        raise RuntimeError(f"tidak menemukan katalog live di {base_prefix}*/{hash_fn}")

    res_ver = f"{app_ver}.0.{best_patch}"
    base_url = f"{cdn}/Nutaku/Android/prod/{res_ver}"
    json_fn = hash_fn[:-5] + ".json"
    doc = json.loads(http_get(f"{base_url}/{json_fn}", ua=UA_UNITY, timeout=45).decode("utf-8"))

    bundles = {}
    for x in doc.get("m_InternalIds") or []:
        if not isinstance(x, str) or "spine" not in x.lower() or not x.lower().endswith(".bundle"):
            continue
        bname = x.replace(PLACEHOLDER, "")
        bundles[model_id(bname)] = bname

    return {
        "apk_version": apk_ver,
        "app_version": app_ver,
        "catalog_hash_file": hash_fn,
        "res_version": res_ver,
        "catalog_hash": best_hash,
        "base_url": base_url,
        "bundles": bundles,
    }


def model_on_disk(out_dir, mid):
    dp = os.path.join(out_dir, mid)
    if not os.path.isdir(dp):
        return False
    return any(fn.endswith((".json", ".skel")) for fn in os.listdir(dp))


def bootstrap_items(bundles, out_dir):
    return {mid: bname for mid, bname in bundles.items() if model_on_disk(out_dir, mid)}


def diff_catalog(bundles, state, out_dir):
    prev = state.get("items") or {}
    to_fetch = []
    new_ids = []
    updated_ids = []
    have_ok = 0
    for mid, bname in sorted(bundles.items()):
        if prev.get(mid) == bname and model_on_disk(out_dir, mid):
            have_ok += 1
        elif mid in prev:
            updated_ids.append(mid)
            to_fetch.append(mid)
        else:
            new_ids.append(mid)
            to_fetch.append(mid)
    removed = sorted(set(prev) - set(bundles))
    return {
        "have": have_ok,
        "new": new_ids,
        "updated": updated_ids,
        "removed": removed,
        "to_fetch": to_fetch,
    }


def parse_text_asset(raw):
    try:
        n = struct.unpack("<i", raw[0:4])[0]
        if not (0 < n < 512):
            return None, None
        pos = (4 + n + 3) & ~3
        size = struct.unpack("<i", raw[pos : pos + 4])[0]
        pos += 4
        if not (0 <= size <= len(raw) - pos):
            return None, None
        return raw[4 : 4 + n].decode("utf8", "replace"), raw[pos : pos + size]
    except Exception:
        return None, None


def extract_bundle(mid, bname, base_url, out_dir):
    import UnityPy

    raw = http_get(f"{base_url}/{bname}", ua=UA_UNITY, timeout=120, retries=3)
    if not raw.startswith(b"UnityFS"):
        raise ValueError(f"bukan UnityFS: {bname}")
    env = UnityPy.load(io.BytesIO(raw))

    texts = []
    textures = {}
    for obj in env.objects:
        tname = getattr(getattr(obj, "type", None), "name", "")
        if tname == "TextAsset":
            name, data = parse_text_asset(obj.get_raw_data())
            if name and data:
                texts.append((name, data))
        elif tname == "Texture2D":
            try:
                r = obj.read()
                nm = getattr(r, "m_Name", None) or getattr(r, "name", None)
                if nm:
                    textures[safe(nm)] = r
            except Exception:
                continue

    if not texts:
        return 0

    atlas_name = next((n for n, _ in texts if n.lower().endswith(".atlas")), None)
    stem = safe(os.path.splitext(atlas_name)[0]) if atlas_name else safe(texts[0][0])
    if not stem:
        return 0

    model_dir = os.path.join(out_dir, mid)
    os.makedirs(model_dir, exist_ok=True)
    written = 0

    for name, data in texts:
        low = name.lower()
        if low.endswith(".atlas"):
            with open(os.path.join(model_dir, stem + ".atlas"), "wb") as f:
                f.write(data)
            written += 1
        elif data[:1] == b"{" and b'"skeleton"' in data[:200]:
            with open(os.path.join(model_dir, stem + ".json"), "wb") as f:
                f.write(data)
            written += 1
        elif low.endswith((".skel", ".json", ".txt")):
            with open(os.path.join(model_dir, safe(name)), "wb") as f:
                f.write(data)
            written += 1

    atlas_path = os.path.join(model_dir, stem + ".atlas")
    if os.path.exists(atlas_path):
        with open(atlas_path, encoding="utf8", errors="replace") as f:
            lines = f.read().split("\n")
        for ln in lines:
            s = ln.strip()
            if s and not s.startswith(("size:", "format:", "filter:", "repeat:", "pma:")) \
                    and not ln[:1].isspace() and re.search(r"\.(png|jpg|jpeg)$", s, re.I):
                key = safe(os.path.splitext(s)[0])
                tex = textures.get(key)
                if tex is not None:
                    try:
                        tex.image.save(os.path.join(model_dir, safe(s)))
                        written += 1
                    except Exception:
                        pass
    return written


def self_check():
    b1 = "characterspine_assets_character_00000101_e25fb57160695f4cd96b506e4553b285.bundle"
    b2 = "cgcharacterspine_assets_cgcharacter_00003701_826bd2c4ff57972cb041c1520d74e37f.bundle"
    assert model_id(b1) == "characterspine/assets_character_00000101", model_id(b1)
    assert model_id(b2) == "cgcharacterspine/assets_cgcharacter_00003701", model_id(b2)
    print("self-check OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-publish", action="store_true")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    state = load_state()
    cat = fetch_live_catalog(state)
    bundles = cat["bundles"]

    if not state.get("items") and not args.skip_publish:
        items = bootstrap_items(bundles, args.out)
        if items:
            state = {
                "apk_version": cat["apk_version"],
                "app_version": cat["app_version"],
                "catalog_hash_file": cat["catalog_hash_file"],
                "res_version": cat["res_version"],
                "catalog_hash": cat["catalog_hash"],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "items": items,
            }
            save_state(state)

    d = diff_catalog(bundles, state, args.out)
    ver_label = f"{cat['res_version']} (apk {cat['apk_version']})"

    if args.check or not args.apply:
        print(json.dumps({
            "ok": True,
            "changed": bool(d["to_fetch"] or d["removed"]),
            "version": ver_label,
            "expected": len(bundles),
            "have": d["have"],
            "new": len(d["new"]),
            "updated": len(d["updated"]),
            "removed": len(d["removed"]),
        }))
        return 0

    targets = sorted(bundles.keys()) if args.force else list(d["to_fetch"])
    if args.limit > 0:
        targets = targets[: args.limit]

    os.makedirs(args.out, exist_ok=True)
    log(f"Star Lust {ver_label}: {len(targets)}/{len(bundles)} bundle untuk diunduh")

    items = dict(state.get("items") or {})
    new_ids = []
    written = 0
    errors = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(extract_bundle, mid, bundles[mid], cat["base_url"], args.out): mid
            for mid in targets
        }
        done = 0
        for fut in concurrent.futures.as_completed(futs):
            mid = futs[fut]
            done += 1
            try:
                nfiles = fut.result()
                is_new = mid not in items
                items[mid] = bundles[mid]
                if nfiles > 0:
                    written += 1
                    if is_new:
                        new_ids.append("starlust/" + mid)
                if done % 10 == 0 or done == len(targets):
                    log(f"  progres {done}/{len(targets)} (ditulis: {written}, gagal: {len(errors)})")
            except Exception as e:
                errors.append({"id": mid, "error": str(e)})
                log(f"  ! {mid}: {e}")

    for mid in d["removed"]:
        items.pop(mid, None)

    if not args.skip_publish:
        save_state({
            "apk_version": cat["apk_version"],
            "app_version": cat["app_version"],
            "catalog_hash_file": cat["catalog_hash_file"],
            "res_version": cat["res_version"],
            "catalog_hash": cat["catalog_hash"],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "items": items,
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "version": ver_label,
        "written": written,
        "new": len(new_ids),
        "new_ids": new_ids,
        "errors": errors[:20],
        "out": args.out,
    }))
    return 0 if not errors else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        sys.exit(1)
