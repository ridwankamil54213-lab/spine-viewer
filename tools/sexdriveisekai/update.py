#!/usr/bin/env python3
"""Live updater & extractor untuk Sex Drive Isekai (Nutaku, Unity WebGL Addressables).

Sumber LIVE (tanpa cookie Nutaku):
  1. Probe build terbaru (mulai dari state/1828) di CloudFront:
     https://d2gdn1jj3buukz.cloudfront.net/nutaku/prod/<build>/StreamingAssets.desktop/aa/settings.json
  2. Baca URL katalog remote (`catalog_<ver>_<build>.hash` / `.bin`) dari settings.json
  3. Ekstrak semua nama `ch_*.bundle` dari `catalog_*.bin` (setiap nama sudah menyertakan hash konten)
  4. Unduh bundle baru/berubah dari CDN, ekstrak Spine 3.8 (.skel + .atlas + Texture2D) ke
     assets/sexdriveisekai/<folder>/.

Pakai:
  python tools/sexdriveisekai/update.py --check
  python tools/sexdriveisekai/update.py --apply [--force] [--skip-publish] [--out DIR] [--limit N]
  python tools/sexdriveisekai/update.py --self-check
"""
import argparse
import concurrent.futures
import io
import json
import os
import re
import shutil
import struct
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_OUT = os.path.join(ROOT, "assets", "sexdriveisekai")
STATE_PATH = os.path.join(ROOT, "data", "sexdriveisekai-state.json")

CF_BASE = os.environ.get("SDI_CF_BASE", "https://d2gdn1jj3buukz.cloudfront.net/nutaku/prod")
DEFAULT_BUILD = int(os.environ.get("SDI_BUILD", "1828"))
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
BUNDLE_HASH_RE = re.compile(r"^[0-9a-f]{32}\.bundle$")


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, timeout=45, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def http_head_ok(url, timeout=8):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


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


def discover_latest_build(start_build):
    # Probe forward in small steps so new releases on CloudFront are picked up without cookies.
    # shortcut: stops after 8 consecutive 403/404s; upgrade if build numbers ever jump by >8.
    cur = start_build
    best = cur if http_head_ok(f"{CF_BASE}/{cur}/StreamingAssets.desktop/aa/settings.json") else None
    misses = 0
    for cand in range(cur + 1, cur + 30):
        if http_head_ok(f"{CF_BASE}/{cand}/StreamingAssets.desktop/aa/settings.json"):
            best = cand
            misses = 0
        else:
            misses += 1
            if misses >= 8 and best is not None:
                break
    if best is None:
        raise RuntimeError(f"tidak menemukan settings.json mulai build {start_build}")
    return best


def extract_ch_bundles(cbin):
    out = {}
    for m in re.finditer(rb"\.bundle", cbin):
        end = m.end()
        for back in range(12, min(220, end - 4)):
            pos = end - back
            if struct.unpack_from("<I", cbin, pos - 4)[0] == back:
                s = cbin[pos:end].decode("utf-8", "replace")
                if s.startswith("ch_") and not BUNDLE_HASH_RE.match(s) and all(32 <= ord(c) < 127 for c in s):
                    # key = bundle name without trailing _<md5>.bundle
                    key = re.sub(r"_[0-9a-f]{32}\.bundle$", "", s)
                    out[key] = s
                break
    return out


def fetch_live_catalog(start_build):
    build = discover_latest_build(start_build)
    settings_url = f"{CF_BASE}/{build}/StreamingAssets.desktop/aa/settings.json"
    settings = json.loads(http_get(settings_url, timeout=20).decode("utf-8"))

    hash_url = None
    for loc in settings.get("m_CatalogLocations") or []:
        iid = loc.get("m_InternalId") or ""
        if iid.startswith("http") and iid.endswith(".hash"):
            hash_url = iid
            break
    if not hash_url:
        raise RuntimeError("settings.json tidak memuat remote catalog hash URL")

    cat_hash = http_get(hash_url, timeout=20).decode("utf-8", "replace").strip()
    cat_bin_url = hash_url[:-5] + ".bin"
    cdn_base = cat_bin_url.rsplit("/", 1)[0]
    cbin = http_get(cat_bin_url, timeout=45)
    bundles = extract_ch_bundles(cbin)
    return {
        "build": build,
        "hash": cat_hash,
        "cdn_base": cdn_base,
        "bundles": bundles,
    }


def diff_catalog(bundles, state, out_dir):
    prev = state.get("items") or {}
    to_fetch = []
    new_keys = []
    updated_keys = []
    have_ok = 0
    nospine = 0
    for key, fname in sorted(bundles.items()):
        rec = prev.get(key)
        if rec and rec.get("bundle") == fname:
            st = rec.get("status")
            folders = rec.get("folders") or []
            if st == "ok" and folders and all(os.path.isdir(os.path.join(out_dir, f)) for f in folders):
                have_ok += 1
                continue
            if st == "nospine":
                nospine += 1
                continue
        if rec:
            updated_keys.append(key)
        else:
            new_keys.append(key)
        to_fetch.append(key)
    removed = sorted(set(prev) - set(bundles))
    return {
        "have": have_ok,
        "nospine": nospine,
        "expected": len(bundles) - nospine,
        "new": new_keys,
        "updated": updated_keys,
        "removed": removed,
        "to_fetch": to_fetch,
    }


def ta_blob(o):
    try:
        raw = o.get_raw_data()
        nl = struct.unpack_from("<i", raw, 0)[0]
        if not (0 < nl < 512):
            return None, b""
        nm = raw[4 : 4 + nl].decode("utf-8", "replace")
        p = (4 + nl + 3) & ~3
        dl = struct.unpack_from("<i", raw, p)[0]
        return nm, raw[p + 4 : p + 4 + dl]
    except Exception:
        return None, b""


def atlas_pages(atlas_blob):
    out = []
    for line in atlas_blob.decode("utf-8", "replace").splitlines():
        s = line.strip()
        if not s or line.startswith((" ", "\t")) or ":" in s:
            continue
        if s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            out.append(s)
    return out


def slug(s):
    s = re.sub(r"[^0-9A-Za-z._-]+", "-", str(s)).strip("-")
    return s or "model"


def extract_bundle(key, fname, cdn_base, out_dir):
    import UnityPy

    UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.0f1"

    raw = http_get(f"{cdn_base}/{fname}", timeout=60, retries=3)
    env = UnityPy.load(io.BytesIO(raw))

    skel = {}
    atlas = {}
    tex = {}
    for o in env.objects:
        t = getattr(getattr(o, "type", None), "name", "")
        if t == "TextAsset":
            nm, blob = ta_blob(o)
            if not nm or not blob:
                continue
            low = nm.lower()
            if low.endswith(".skel"):
                skel[nm[:-5]] = blob
            elif low.endswith(".atlas"):
                atlas[nm[:-6]] = blob
        elif t == "Texture2D":
            try:
                d = o.read()
                if d.image is not None:
                    tex[d.m_Name.lower()] = (d.m_Name, d.image)
            except Exception:
                pass

    only_atlas = next(iter(atlas.values())) if len(atlas) == 1 else None
    folders = []
    for base in sorted(skel):
        ablob = atlas.get(base) or only_atlas
        if not ablob:
            continue
        folder = slug(base)
        dest = os.path.join(out_dir, folder)
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, folder + ".skel"), "wb") as fh:
            fh.write(skel[base])
        with open(os.path.join(dest, folder + ".atlas"), "wb") as fh:
            fh.write(ablob)
        for pg in atlas_pages(ablob):
            pkey = pg.rsplit(".", 1)[0].lower()
            if pkey in tex:
                _, img = tex[pkey]
                img.save(os.path.join(dest, pg))
        folders.append(folder)

    return ("ok" if folders else "nospine"), folders


def self_check():
    s1 = b"ch_oh_charlotte_core_assets_all_10e4fabfa6f4926dcd697be97ce92e1e.bundle"
    s2 = b"vfx_shared_assets_all_10e4fabfa6f4926dcd697be97ce92e1e.bundle"
    blob = b"xxxx" + struct.pack("<I", len(s1)) + s1 + b"yy" + struct.pack("<I", len(s2)) + s2
    found = extract_ch_bundles(blob)
    assert found == {"ch_oh_charlotte_core_assets_all": s1.decode()}, found
    ap = atlas_pages(b"\r\ncore_oh_charlotte.png\r\nsize: 2048,1024\r\n")
    assert ap == ["core_oh_charlotte.png"], ap
    print("self-check OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-publish", action="store_true")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    state = load_state()
    start_build = int(state.get("build") or DEFAULT_BUILD)
    cat = fetch_live_catalog(start_build)
    bundles = cat["bundles"]
    d = diff_catalog(bundles, state, args.out)
    ver_label = f"b{cat['build']}-{cat['hash'][:8]}"

    if args.check or not args.apply:
        have_n = d["have"]
        if have_n == 0 and not (state.get("items") or {}) and os.path.isdir(args.out):
            have_n = sum(1 for n in os.listdir(args.out)
                         if not n.startswith("_") and os.path.isdir(os.path.join(args.out, n)))
        print(json.dumps({
            "ok": True,
            "changed": bool(d["to_fetch"] or d["removed"]),
            "version": ver_label,
            "expected": d["expected"],
            "have": have_n,
            "new": len(d["new"]) if d["have"] else max(0, d["expected"] - have_n),
            "updated": len(d["updated"]),
            "removed": len(d["removed"]),
            "nospine": d["nospine"],
        }))
        return 0

    targets = sorted(bundles.keys()) if args.force else list(d["to_fetch"])
    if args.limit > 0:
        targets = targets[: args.limit]

    os.makedirs(args.out, exist_ok=True)
    log(f"Sex Drive Isekai ({ver_label}): {len(targets)}/{len(bundles)} bundle karakter")

    items = dict(state.get("items") or {})
    new_ids = []
    written = 0
    nospine = 0
    errors = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(extract_bundle, k, bundles[k], cat["cdn_base"], args.out): k
            for k in targets
        }
        done = 0
        for fut in concurrent.futures.as_completed(futs):
            k = futs[fut]
            done += 1
            try:
                status, folders = fut.result()
                is_new = k not in items or items[k].get("status") != "ok"
                items[k] = {"bundle": bundles[k], "status": status, "folders": folders}
                if status == "ok":
                    written += len(folders)
                    if is_new:
                        new_ids.extend("sexdriveisekai/" + f for f in folders)
                else:
                    nospine += 1
                if done % 25 == 0 or done == len(targets):
                    log(f"  progres {done}/{len(targets)} (ditulis: {written}, nospine: {nospine}, gagal: {len(errors)})")
            except Exception as e:
                errors.append({"key": k, "error": str(e)})
                log(f"  ! {k}: {e}")

    for k in d["removed"]:
        items.pop(k, None)

    if not args.skip_publish:
        save_state({
            "build": cat["build"],
            "hash": cat["hash"],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "items": items,
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "version": ver_label,
        "written": written,
        "new": len(new_ids),
        "new_ids": new_ids,
        "nospine": nospine,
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
