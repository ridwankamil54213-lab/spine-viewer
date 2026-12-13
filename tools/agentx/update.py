#!/usr/bin/env python3
"""Live updater untuk Agent X (com.armyentlim.agentx.erolabs.prod, ERO LABS).

Sumber: CDN publik UnityFS (tanpa auth):
    https://ax.ckqyqy.com/axasset/Android/version.json  (XOR i % 63)
    https://ax.ckqyqy.com/axasset/Android/charspine/<N> (UnityFS 2022.3, Spine 4.1.24)

Usage:
    /srv/venv-spine/bin/python tools/agentx/update.py --check
    /srv/venv-spine/bin/python tools/agentx/update.py --apply [--workers 6]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import ssl
import struct
import sys
import time
import urllib.request
from pathlib import Path

import UnityPy

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "assets" / "agentx"
OUT_VIDEO = ROOT / "assets" / "agentx-video"
STATE_FILE = ROOT / "data" / "agentx-state.json"

CDN_BASE = "https://ax.ckqyqy.com/axasset/Android"
UA = "UnityPlayer/2022.3.62f3c1"
# ax.ckqyqy.com melayani rantai sertifikat intermediate yang tidak lengkap.
SSL_CTX = ssl._create_unverified_context()


def http_get(url: str, timeout: int = 90, retries: int = 3) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return r.read()
        except Exception as e:
            last_err = e
            time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def fetch_manifest() -> tuple[int, dict[str, dict]]:
    raw = http_get(f"{CDN_BASE}/version.json", timeout=60)
    try:
        j = json.loads(raw)
    except Exception:
        j = json.loads(bytes(b ^ (i % 63) for i, b in enumerate(raw)))
    ver = int(j.get("version", 0))
    ab = j.get("assetBundleMetadatas") or {}
    bundles = {k: v for k, v in ab.items() if k.startswith(("charspine/", "charvideo/"))}
    return ver, bundles


def parse_text_asset(raw: bytes) -> tuple[str | None, bytes | None]:
    try:
        n = struct.unpack("<i", raw[0:4])[0]
        if not (0 < n < 512):
            return None, None
        name = raw[4 : 4 + n].decode("utf-8", "replace")
        q = 4 + n
        q += (4 - (q % 4)) % 4
        size = struct.unpack("<i", raw[q : q + 4])[0]
        return name, raw[q + 4 : q + 4 + size]
    except Exception:
        return None, None


def atlas_pages(atlas_text: str) -> list[str]:
    pages = []
    for line in atlas_text.splitlines():
        s = line.strip()
        if s.lower().endswith(".png") and ":" not in s:
            pages.append(os.path.basename(s))
    return pages


def extract_video_bundle(bname: str) -> tuple[str, list[str], str]:
    raw = http_get(f"{CDN_BASE}/{bname}", timeout=180)
    env = UnityPy.load(raw)
    OUT_VIDEO.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        try:
            nm, body = parse_text_asset(obj.get_raw_data())
            if not nm or not body or len(body) < 16:
                continue
            # Hanya berkas MP4 valid (ftyp di offset 4), lewati .srt dll.
            if body[4:8] != b"ftyp":
                continue
            stem = re.sub(r"\.(mp4|m4v)$", "", nm, flags=re.I)
            stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_")
            if not stem:
                continue
            (OUT_VIDEO / f"{stem}.mp4").write_bytes(body)
            written.append(stem)
        except Exception:
            pass
    return bname, written, ""


def extract_bundle(bname: str) -> tuple[str, list[str], str]:
    if bname.startswith("charvideo/"):
        return extract_video_bundle(bname)
    raw = http_get(f"{CDN_BASE}/{bname}", timeout=120)
    env = UnityPy.load(raw)

    skels: dict[str, tuple[str, bytes]] = {}
    atlases: dict[str, bytes] = {}
    texs: dict[str, object] = {}

    for obj in env.objects:
        t = obj.type.name
        try:
            if t == "TextAsset":
                nm, body = parse_text_asset(obj.get_raw_data())
                if not nm or body is None:
                    continue
                low = nm.lower()
                if low.endswith(".atlas") or low.endswith(".atlas.txt"):
                    stem = re.sub(r"\.atlas(\.txt)?$", "", nm, flags=re.I)
                    atlases[stem] = body
                elif low.endswith(".skel") or low.endswith(".skel.bytes"):
                    stem = re.sub(r"\.skel(\.bytes)?$", "", nm, flags=re.I)
                    skels[stem] = (".skel", body)
                elif low.endswith(".json"):
                    stem = nm[:-5]
                    if b'"skeleton"' in body[:512]:
                        skels[stem] = (".json", body)
            elif t == "Texture2D":
                r = obj.read()
                texs[r.m_Name] = r
        except Exception:
            pass

    written: list[str] = []
    for stem, (ext, skel_bytes) in skels.items():
        at_bytes = atlases.get(stem)
        if not at_bytes:
            continue
        at_text = at_bytes.decode("utf-8", "replace")
        pages = atlas_pages(at_text)
        dest = OUT / stem
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{stem}{ext}").write_bytes(skel_bytes)
        (dest / f"{stem}.atlas").write_text(at_text.lstrip("\r\n"), encoding="utf-8")

        saved_tex = 0
        for page in pages:
            tstem = os.path.splitext(page)[0]
            r = texs.get(tstem) or texs.get(page)
            if r is not None:
                img = r.image
                if img is not None:
                    img.convert("RGBA").save(dest / page, "PNG")
                    saved_tex += 1
        if saved_tex == 0:
            # fallback: cocokkan prefix stem
            for tname, r in texs.items():
                if tname == stem or tname.startswith(stem + "_"):
                    img = r.image
                    if img is not None:
                        img.convert("RGBA").save(dest / f"{tname}.png", "PNG")
                        saved_tex += 1
        if saved_tex > 0:
            written.append(stem)

    return bname, written, ""


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 0, "bundles": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def models_on_disk() -> int:
    n = 0
    if OUT.is_dir():
        n += sum(
            1
            for d in OUT.iterdir()
            if d.is_dir() and ((d / f"{d.name}.skel").is_file() or (d / f"{d.name}.json").is_file())
        )
    if OUT_VIDEO.is_dir():
        n += sum(1 for f in OUT_VIDEO.iterdir() if f.is_file() and f.suffix.lower() == ".mp4")
    return n


def diff_bundles(bundles: dict[str, dict], state: dict) -> tuple[list[str], list[str], int]:
    prev = state.get("bundles") or {}
    new, changed, same = [], [], 0
    for k in sorted(bundles):
        h = str(bundles[k].get("hash") or "")
        old = prev.get(k)
        if not old:
            new.append(k)
        elif old.get("hash") != h:
            changed.append(k)
        else:
            same += 1
    return new, changed, same


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()

    t0 = time.time()
    ver, bundles = fetch_manifest()
    state = load_state()
    new, changed, same = diff_bundles(bundles, state)

    if not a.apply:
        dl_mb = round(sum(float(bundles[k].get("fileSizeInMB", 0)) for k in new + changed), 1)
        res = {
            "ok": True,
            "mode": "check",
            "version": ver,
            "changed": bool(new or changed),
            "bundles_total": len(bundles),
            "new": len(new),
            "updated": len(changed),
            "unchanged": same,
            "download_mb": dl_mb,
            "models_on_disk": models_on_disk(),
            "seconds": round(time.time() - t0, 1),
        }
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 0

    OUT.mkdir(parents=True, exist_ok=True)
    OUT_VIDEO.mkdir(parents=True, exist_ok=True)
    before_sp = {d.name for d in OUT.iterdir() if d.is_dir()} if OUT.is_dir() else set()
    before_vid = {f.stem for f in OUT_VIDEO.iterdir() if f.is_file() and f.suffix.lower() == ".mp4"} if OUT_VIDEO.is_dir() else set()
    todo = new + changed
    print(f"[agentx] v{ver} bundles={len(bundles)} baru={len(new)} ubah={len(changed)}", flush=True)

    bmap = state.setdefault("bundles", {})
    errors: list[str] = []
    total_written = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        futs = {pool.submit(extract_bundle, k): k for k in todo}
        done = 0
        for fut in concurrent.futures.as_completed(futs):
            k = futs[fut]
            done += 1
            try:
                _, written, err = fut.result()
                if err:
                    errors.append(f"{k}: {err}")
                else:
                    total_written += len(written)
                    bmap[k] = {
                        "hash": str(bundles[k].get("hash") or ""),
                        "models": len(written),
                        "at": int(time.time()),
                    }
                    print(f"  [{done}/{len(todo)}] {k:14s} {len(written):2d} model ({time.time() - t0:.0f}s)", flush=True)
            except Exception as exc:
                errors.append(f"{k}: {exc}")

    # Bersihkan catatan bundle yang sudah hilang dari manifest
    for k in list(bmap):
        if k not in bundles:
            bmap.pop(k, None)

    state["version"] = ver
    state["updated_at"] = int(time.time())
    save_state(state)

    after_sp = {d.name for d in OUT.iterdir() if d.is_dir()} if OUT.is_dir() else set()
    after_vid = {f.stem for f in OUT_VIDEO.iterdir() if f.is_file() and f.suffix.lower() == ".mp4"} if OUT_VIDEO.is_dir() else set()
    new_ids = [f"agentx/{m}" for m in sorted(after_sp - before_sp)] + [f"agentx-video/{m}" for m in sorted(after_vid - before_vid)]
    res = {
        "ok": len(errors) == 0,
        "mode": "apply",
        "version": ver,
        "bundles_total": len(bundles),
        "bundles_processed": len(todo) - len(errors),
        "models_written": total_written,
        "models_on_disk": models_on_disk(),
        "new_ids": new_ids,
        "errors": errors,
        "seconds": round(time.time() - t0, 1),
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
