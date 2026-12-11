#!/usr/bin/env python3
"""Live updater & extractor untuk Stellar Affinity (com.himefun.stellaraffinity.erolabs, Spine 4.2).

Pipeline LIVE (tanpa login / cookie / APK lokal):
  1. Ambil patch config resmi:
       - http://xjep.pyxnzd.com/H2-EROLABS/patch/h2_erolabs.txt
       - http://dl.himefun.com/H2-EROLABS/patch/h2_erolabs2.txt
       - http://patch.himefun.com/H2-EROLABS/patch/h2_erolabs3.txt
     Parse `default=<base_url>` (mis. `http://xjep.pyxnzd.com/H2-EROLABS/NEWSYSTEM/`).
  2. Unduh `<base_url>Android/Data/bundleinfo.ab` (UnityFS ~25 KB), baca array nama
     bundle dari MonoBehaviour `data_info`, lalu filter semua `*_skeletondata.ab`.
  3. Bandingkan daftar bundle live + hash `bundleinfo.ab` terhadap disk & state
     (`data/stellaraffinity-state.json`).
  4. Unduh bundle baru/berubah dari `<base_url>Android/Data/<bundle>.ab`, ekstrak
     `.skel`, `.atlas`, dan semua halaman Texture2D PNG ke `assets/stellaraffinity/<model>/`.

Pakai:
  /srv/venv-spine/bin/python tools/stellaraffinity/update.py --check
  /srv/venv-spine/bin/python tools/stellaraffinity/update.py --apply [--force] [--limit N]
  /srv/venv-spine/bin/python tools/stellaraffinity/update.py --self-check
"""
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import struct
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_OUT = os.path.join(ROOT, "assets", "stellaraffinity")
STATE_PATH = os.path.join(ROOT, "data", "stellaraffinity-state.json")

PATCH_CFG_URLS = (
    "http://xjep.pyxnzd.com/H2-EROLABS/patch/h2_erolabs.txt",
    "http://dl.himefun.com/H2-EROLABS/patch/h2_erolabs2.txt",
    "http://patch.himefun.com/H2-EROLABS/patch/h2_erolabs3.txt",
)
UA = "UnityPlayer/6000.0.72f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)"


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, timeout=30, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.2 * (attempt + 1))
    raise last_err


def atomic_write_bytes(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(state):
    raw = json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
    atomic_write_bytes(STATE_PATH, raw)


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(str(name))).strip("_")


def model_id_from_bundle(bname):
    stem = bname[:-len("_skeletondata.ab")] if bname.endswith("_skeletondata.ab") else os.path.splitext(bname)[0]
    return safe(stem)


def discover_base_urls():
    urls = []
    for cfg_url in PATCH_CFG_URLS:
        try:
            txt = http_get(cfg_url, timeout=15, retries=2).decode("utf-8", "replace")
            for ln in txt.splitlines():
                ln = ln.strip()
                if ln.startswith("default="):
                    u = ln.split("=", 1)[1].strip()
                    if u and u not in urls:
                        urls.append(u.rstrip("/") + "/")
        except Exception:
            continue
    if not urls:
        urls = [
            "http://xjep.pyxnzd.com/H2-EROLABS/NEWSYSTEM/",
            "http://dl.himefun.com/H2-EROLABS/NEWSYSTEM/",
            "http://patch.himefun.com/H2-EROLABS/NEWSYSTEM/",
        ]
    return urls


def fetch_bundleinfo():
    import UnityPy

    base_urls = discover_base_urls()
    raw = None
    active_base = None
    last_err = None
    for base in base_urls:
        try:
            raw = http_get(base + "Android/Data/bundleinfo.ab", timeout=30, retries=2)
            if raw.startswith(b"UnityFS"):
                active_base = base + "Android/Data/"
                break
        except Exception as e:
            last_err = e
    if raw is None or active_base is None:
        raise RuntimeError(f"gagal mengunduh bundleinfo.ab: {last_err}")

    bi_hash = hashlib.sha256(raw).hexdigest()[:16]
    env = UnityPy.load(io.BytesIO(raw))
    bundles = {}
    for obj in env.objects:
        if getattr(getattr(obj, "type", None), "name", "") != "MonoBehaviour":
            continue
        d = obj.get_raw_data()
        idx = d.find(b"data_info")
        if idx < 0:
            continue
        pos = idx + 12
        cnt = struct.unpack_from("<I", d, pos)[0]
        p = pos + 4
        for _ in range(cnt):
            n = struct.unpack_from("<I", d, p)[0]
            p += 4
            bname = d[p : p + n].decode("utf8", "replace")
            p += (n + 3) & ~3
            if bname.endswith("_skeletondata.ab"):
                bundles[model_id_from_bundle(bname)] = bname
        break

    return {
        "base_url": active_base,
        "fallback_urls": [u + "Android/Data/" for u in base_urls if (u + "Android/Data/") != active_base],
        "bundleinfo_hash": bi_hash,
        "bundles": bundles,
    }


def model_on_disk(out_dir, mid):
    dp = os.path.join(out_dir, mid)
    if not os.path.isdir(dp):
        return False
    files = os.listdir(dp)
    return any(f.endswith((".skel", ".json")) for f in files) and any(f.endswith(".atlas") for f in files)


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


def extract_bundle(mid, bname, base_urls, out_dir):
    import UnityPy

    raw = None
    last_err = None
    for base in base_urls:
        try:
            raw = http_get(base + bname, timeout=120, retries=3)
            if raw.startswith(b"UnityFS"):
                break
        except Exception as e:
            last_err = e
    if raw is None or not raw.startswith(b"UnityFS"):
        raise RuntimeError(f"gagal mengunduh {bname}: {last_err}")

    env = UnityPy.load(io.BytesIO(raw))
    texts = []
    textures = {}
    for obj in env.objects:
        tname = getattr(getattr(obj, "type", None), "name", "")
        if tname == "TextAsset":
            nm, data = parse_text_asset(obj.get_raw_data())
            if nm and data:
                texts.append((nm, data))
        elif tname == "Texture2D":
            try:
                r = obj.read()
                nm = getattr(r, "m_Name", None) or getattr(r, "name", None)
                if nm:
                    textures[safe(nm).lower()] = r
            except Exception:
                continue

    atlas_entry = next(((n, d) for n, d in texts if n.lower().endswith(".atlas")), None)
    skel_entry = next(
        (
            (n, d, ".skel" if n.lower().endswith(".skel") else ".json")
            for n, d in texts
            if n.lower().endswith((".skel", ".json")) or (d[:1] == b"{" and b'"skeleton"' in d[:256])
        ),
        None,
    )
    if not atlas_entry or not skel_entry:
        return 0

    stem = safe(os.path.splitext(atlas_entry[0])[0]) or mid
    model_dir = os.path.join(out_dir, mid)
    os.makedirs(model_dir, exist_ok=True)
    written = 0

    lines = atlas_entry[1].decode("utf8", errors="replace").split("\n")
    fixed_lines = []
    for ln in lines:
        s = ln.strip()
        if (
            s
            and not s.startswith(("size:", "format:", "filter:", "repeat:", "pma:", "scale:"))
            and not ln[:1].isspace()
            and re.search(r"\.(png|jpg|jpeg)$", s, re.I)
        ):
            safe_s = safe(s)
            fixed_lines.append(safe_s)
            key = safe(os.path.splitext(s)[0]).lower()
            tex = textures.get(key)
            if tex is not None:
                buf = io.BytesIO()
                tex.image.save(buf, format="PNG")
                atomic_write_bytes(os.path.join(model_dir, safe_s), buf.getvalue())
                written += 1
        else:
            fixed_lines.append(ln)

    atomic_write_bytes(os.path.join(model_dir, stem + ".atlas"), "\n".join(fixed_lines).encode("utf8"))
    written += 1
    atomic_write_bytes(os.path.join(model_dir, stem + skel_entry[2]), skel_entry[1])
    written += 1
    return written


def self_check():
    assert model_id_from_bundle("a01001_skeletondata.ab") == "a01001"
    assert model_id_from_bundle("c00001_01_skeletondata.ab") == "c00001_01"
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
    cat = fetch_bundleinfo()
    bundles = cat["bundles"]

    prev = state.get("items") or {}
    if not prev and not args.skip_publish:
        prev = {mid: bname for mid, bname in bundles.items() if model_on_disk(args.out, mid)}
        if prev:
            state = {
                "bundleinfo_hash": cat["bundleinfo_hash"],
                "base_url": cat["base_url"],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "items": prev,
            }
            save_state(state)

    to_fetch = []
    new_ids = []
    updated_ids = []
    have_ok = 0
    for mid, bname in sorted(bundles.items()):
        if model_on_disk(args.out, mid) and prev.get(mid) == bname:
            have_ok += 1
        elif mid in prev:
            updated_ids.append(mid)
            to_fetch.append(mid)
        else:
            new_ids.append(mid)
            to_fetch.append(mid)
    removed = sorted(set(prev) - set(bundles))
    ver_label = f"bundleinfo-{cat['bundleinfo_hash']}"

    if args.check or not args.apply:
        print(json.dumps({
            "ok": True,
            "changed": bool(to_fetch or removed),
            "version": ver_label,
            "expected": len(bundles),
            "have": have_ok,
            "new": len(new_ids),
            "updated": len(updated_ids),
            "removed": len(removed),
        }))
        return 0

    targets = sorted(bundles.keys()) if args.force else list(to_fetch)
    if args.limit > 0:
        targets = targets[: args.limit]

    os.makedirs(args.out, exist_ok=True)
    log(f"Stellar Affinity {ver_label}: {len(targets)}/{len(bundles)} bundle untuk diunduh")

    items = dict(prev)
    added_ids = []
    written = 0
    errors = []
    base_urls = [cat["base_url"]] + cat["fallback_urls"]

    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(extract_bundle, mid, bundles[mid], base_urls, args.out): mid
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
                            added_ids.append("stellaraffinity/" + mid)
                    if done % 10 == 0 or done == len(targets):
                        log(f"  progres {done}/{len(targets)} (ditulis: {written}, gagal: {len(errors)})")
                except Exception as e:
                    errors.append({"id": mid, "error": str(e)})
                    log(f"  ! {mid}: {e}")

    for mid in removed:
        items.pop(mid, None)

    if not args.skip_publish:
        save_state({
            "bundleinfo_hash": cat["bundleinfo_hash"],
            "base_url": cat["base_url"],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "items": items,
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "version": ver_label,
        "written": written,
        "new": len(added_ids),
        "new_ids": added_ids,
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
