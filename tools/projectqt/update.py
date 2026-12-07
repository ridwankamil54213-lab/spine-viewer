#!/usr/bin/env python3
"""Live updater untuk Project QT (Nutaku, Spine 2.1.27 -> baked 3.8.99 JSON).

Sumber LIVE:
  - Katalog: https://us.nkrpg.com/api/system/assets?lang=en&asset_v=0
             (header X-QOOKIA-DEVICE-TYPE: web)
  - CDN    : <download_path>/<rel_url> (verifikasi size + MD5)
  - Konversi: UnityPy -> spBinaryReader + spJsonWriter (2.1.27)
              -> spine21_to_spine38 (3.8.99) -> node bake21.cjs (60 fps)

Pakai:
  python tools/projectqt/update.py --check
  python tools/projectqt/update.py --apply [--force] [--skip-publish] [--out DIR] [--limit N]
  python tools/projectqt/update.py --self-check
"""
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_OUT = os.path.join(ROOT, "assets", "projectqt")
STATE_PATH = os.path.join(ROOT, "data", "projectqt-state.json")

API_URL = os.environ.get(
    "PROJECTQT_API_URL",
    "https://us.nkrpg.com/api/system/assets?lang=en&asset_v=0",
)
DEFAULT_CDN = "https://d2mfyxc2xcodjl.cloudfront.net"
HEADERS = {"X-QOOKIA-DEVICE-TYPE": "web", "User-Agent": "Mozilla/5.0"}
NODE_BIN = os.environ.get("NODE_BIN") or shutil.which("node") or "/usr/local/bin/node"
BAKE_JS = os.path.join(HERE, "bake21.cjs")
BAKE_FPS = os.environ.get("PROJECTQT_BAKE_FPS", "60")
SKIP_PATH_PREFIXES = ("/AssetBundles/atlas/", "/AssetBundles/font/")


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, timeout=60, retries=3):
    safe = urllib.parse.quote(url, safe="/:?&=%")
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(safe, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def parse_manifest_doc(doc):
    resp = doc.get("response") or {}
    cdn = (resp.get("download_path") or DEFAULT_CDN).rstrip("/")
    patches = []
    for a in resp.get("asset") or []:
        obj = json.loads(a) if isinstance(a, str) else a
        patches.extend(obj.get("asset_patchs") or [])

    bundles = {}
    for p in patches:
        name = p[0]
        if not name.lower().endswith(".unity3d"):
            continue
        asset_path = p[4] if len(p) > 4 else ""
        if any(asset_path.startswith(pre) for pre in SKIP_PATH_PREFIXES):
            continue
        stem = os.path.splitext(name)[0]
        bundles[stem] = {
            "name": name,
            "url": p[1],
            "md5": p[2],
            "size": int(p[3]),
            "path": asset_path,
        }
    return cdn, bundles


def fetch_live_catalog():
    raw = http_get(API_URL, timeout=45, retries=3)
    doc = json.loads(raw.decode("utf-8"))
    cdn, bundles = parse_manifest_doc(doc)
    sig = hashlib.sha256(
        "\n".join(f"{k}:{v['md5']}" for k, v in sorted(bundles.items())).encode()
    ).hexdigest()[:12]
    return {"cdn": cdn, "bundles": bundles, "sig": sig}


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


def model_on_disk(out_dir, stem):
    jf = os.path.join(out_dir, stem, stem + ".json")
    return os.path.isfile(jf) and os.path.getsize(jf) > 100


def bootstrap_items(bundles, out_dir):
    items = {}
    for stem, info in bundles.items():
        if model_on_disk(out_dir, stem):
            items[stem] = {"md5": info["md5"], "size": info["size"], "status": "ok"}
    return items


def diff_catalog(bundles, state, out_dir):
    prev = state.get("items") or {}
    to_fetch = []
    new_stems = []
    updated_stems = []
    have_ok = 0
    nospine = 0
    for stem, info in sorted(bundles.items()):
        rec = prev.get(stem)
        if rec and rec.get("md5") == info["md5"]:
            st = rec.get("status")
            if st == "ok" and model_on_disk(out_dir, stem):
                have_ok += 1
                continue
            if st == "nospine":
                nospine += 1
                continue
        if rec:
            updated_stems.append(stem)
        else:
            new_stems.append(stem)
        to_fetch.append(stem)
    return {
        "have": have_ok,
        "nospine": nospine,
        "expected": len(bundles) - nospine,
        "new": new_stems,
        "updated": updated_stems,
        "to_fetch": to_fetch,
    }


def parse_text_asset(raw):
    nl = struct.unpack_from("<i", raw, 0)[0]
    off = (4 + nl + 3) & ~3
    dl = struct.unpack_from("<i", raw, off)[0]
    off += 4
    return raw[off : off + dl]


def extract_and_bake(stem, info, cdn, out_dir):
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import UnityPy
    from spBinaryReader import spBinaryReader
    from spJsonWriter import spJsonWriter
    from spine21_to_spine38 import convert_file

    UnityPy.config.FALLBACK_UNITY_VERSION = "2020.3.33f1"

    data = http_get(f"{cdn}/{info['url']}", timeout=120, retries=3)
    if len(data) != info["size"]:
        raise ValueError(f"size {len(data)} != {info['size']}")
    if info["md5"] and hashlib.md5(data).hexdigest() != info["md5"]:
        raise ValueError("md5 mismatch")

    env = UnityPy.load(io.BytesIO(data))
    skel = None
    atlas = None
    texs = []
    for obj in env.objects:
        tname = getattr(getattr(obj, "type", None), "name", "")
        if tname == "TextAsset":
            try:
                d = obj.read()
            except Exception:
                continue
            nm = d.m_Name or ""
            blob = parse_text_asset(obj.get_raw_data())
            if nm.endswith(".skel"):
                skel = blob
            elif nm.endswith(".atlas"):
                atlas = (nm, blob)
        elif tname == "Texture2D":
            try:
                d = obj.read()
                if d.image is not None:
                    texs.append((d.m_Name or "skeleton", d.image))
            except Exception:
                continue

    if not skel or not atlas:
        return "nospine"

    with tempfile.TemporaryDirectory(prefix=f"pqt-{stem}-") as tmp:
        raw_skel = os.path.join(tmp, "_raw.skel")
        raw21 = os.path.join(tmp, "_raw21.json")
        conv38 = os.path.join(tmp, "_conv38.json")
        final_json = os.path.join(tmp, stem + ".json")

        with open(raw_skel, "wb") as fh:
            fh.write(skel)
        sk_data = spBinaryReader().readSkeletonDataFile(raw_skel)
        spJsonWriter().writeSkeletonDataFile(sk_data, raw21)
        convert_file(Path(raw21), Path(conv38), "3.8.99")

        r = subprocess.run(
            [NODE_BIN, BAKE_JS, raw21, conv38, final_json, str(BAKE_FPS)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if r.returncode != 0 or not os.path.isfile(final_json):
            raise RuntimeError("bake21 failed: " + (r.stderr or r.stdout)[-200:])

        dest = os.path.join(out_dir, stem)
        stage = os.path.join(out_dir, f".{stem}.tmp.{os.getpid()}")
        if os.path.isdir(stage):
            shutil.rmtree(stage)
        os.makedirs(stage, exist_ok=True)
        try:
            shutil.copy2(final_json, os.path.join(stage, stem + ".json"))
            with open(os.path.join(stage, stem + ".atlas"), "wb") as fh:
                fh.write(atlas[1])
            for tname, img in texs:
                fn = tname if tname.lower().endswith(".png") else tname + ".png"
                img.save(os.path.join(stage, fn))
            if os.path.isdir(dest):
                shutil.rmtree(dest)
            os.replace(stage, dest)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise
    return "ok"


def self_check():
    doc = {
        "response": {
            "download_path": "https://cdn.example",
            "asset": [
                json.dumps({
                    "asset_patchs": [
                        ["a.unity3d", "web/a.unity3d", "aaa", "10", "/pets/a/"],
                        ["b.unity3d", "web/b.unity3d", "bbb", "20", "/AssetBundles/atlas/"],
                        ["c.png", "web/c.png", "ccc", "30", "/img/"],
                    ]
                })
            ],
        }
    }
    cdn, bundles = parse_manifest_doc(doc)
    assert cdn == "https://cdn.example"
    assert list(bundles.keys()) == ["a"], bundles
    with tempfile.TemporaryDirectory() as td:
        d = diff_catalog(bundles, {"items": {"a": {"md5": "aaa", "status": "nospine"}}}, td)
        assert d["nospine"] == 1 and d["to_fetch"] == []
        d2 = diff_catalog(bundles, {"items": {"a": {"md5": "old", "status": "ok"}}}, td)
        assert d2["updated"] == ["a"] and d2["to_fetch"] == ["a"]
    print("self-check OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-publish", action="store_true")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    cat = fetch_live_catalog()
    bundles = cat["bundles"]
    state = load_state()
    if not state.get("items") and not args.skip_publish:
        items = bootstrap_items(bundles, args.out)
        if items:
            state = {
                "sig": cat["sig"],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "items": items,
            }
            save_state(state)

    d = diff_catalog(bundles, state, args.out)
    ver_label = f"web-{cat['sig']}"

    if args.check or not args.apply:
        print(json.dumps({
            "ok": True,
            "changed": bool(d["to_fetch"]),
            "version": ver_label,
            "expected": d["expected"],
            "have": d["have"],
            "new": len(d["new"]),
            "updated": len(d["updated"]),
            "nospine": d["nospine"],
        }))
        return 0

    targets = sorted(bundles.keys()) if args.force else list(d["to_fetch"])
    if args.limit > 0:
        targets = targets[: args.limit]

    os.makedirs(args.out, exist_ok=True)
    log(f"Project QT ({ver_label}): {len(targets)} bundle untuk diproses")

    items = dict(state.get("items") or {})
    new_ids = []
    written = 0
    nospine = 0
    errors = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(extract_and_bake, st, bundles[st], cat["cdn"], args.out): st
            for st in targets
        }
        done = 0
        for fut in concurrent.futures.as_completed(futs):
            st = futs[fut]
            done += 1
            try:
                status = fut.result()
                is_new = st not in items or items[st].get("status") != "ok"
                items[st] = {
                    "md5": bundles[st]["md5"],
                    "size": bundles[st]["size"],
                    "status": status,
                }
                if status == "ok":
                    written += 1
                    if is_new:
                        new_ids.append("projectqt/" + st)
                else:
                    nospine += 1
                if done % 10 == 0 or done == len(targets):
                    log(f"  progres {done}/{len(targets)} (ok={written}, nospine={nospine}, err={len(errors)})")
            except Exception as e:
                errors.append({"stem": st, "error": str(e)})
                log(f"  ! {st}: {e}")

    if not args.skip_publish:
        save_state({
            "sig": cat["sig"],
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
