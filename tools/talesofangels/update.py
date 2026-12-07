#!/usr/bin/env python3
"""Live updater Tales of Angels (`talesofangels`).

Alur LIVE:
  1. Tanya endpoint resmi `getupdateinfo.do?id=113` (fallback server cadangan)
     untuk mendapat `resVer` terbaru + `resUrl2` (HTTPS `myres.res.magetale.net`).
  2. Ambil `{resUrl2}/Android/data/data.json` (daftar bundel ber-hash MD5).
  3. `--check` (< 2 dtk): baca `AssetBundleManifest` (`index == 1`, ~770 KB)
     untuk menghitung semua bundel `spine_*.jet` dibanding folder di
     `assets/talesofangels/`, serta jumlah berkas delta terhadap state.
  4. `--apply`: unduh HANYA berkas `data.json` yang hash-nya belum pernah
     dipindai (streaming di RAM, tanpa folder sementara 2+ GiB), cari bundel
     berpenanda Spine (`SkeletonData`/`.skel`/`.atlas`), potong header framing
     sebelum `UnityFS`, lalu ekstrak `.skel`, `.atlas`, dan `Texture2D` ke
     `assets/talesofangels/<stem>/`. State `seen_hashes` disimpan berkala agar
     run berikutnya hanya mengunduh delta patch.

Pemakaian:
  /srv/venv-spine/bin/python tools/talesofangels/update.py --check
  /srv/venv-spine/bin/python tools/talesofangels/update.py --apply [--force] [--limit N] [--out DIR]
  /srv/venv-spine/bin/python tools/talesofangels/update.py --self-check
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path

VIEW = Path(__file__).resolve().parents[2]
OUT_DIR = VIEW / "assets" / "talesofangels"
STATE_PATH = VIEW / "data" / "talesofangels-update-state.json"

UPDATE_URLS = (
    "http://data.lssvr.magetale.net/api/getupdateinfo.do?id=113",
    "http://data-back.lssvr.magetale.net/api/getupdateinfo.do?id=113",
)
UA = "UnityPlayer/2022.3.08f1"
PAGE_RE = re.compile(r"^\S+\.(png|jpg|jpeg|webp)$", re.I)
SKEL_RE = re.compile(r"\.skel$", re.I)
EXT_RE = re.compile(r"\.(png|jpg|jpeg|webp)$", re.I)


def log(msg: str) -> None:
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url: str, timeout: int = 45, retries: int = 3) -> bytes:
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
    raise RuntimeError(f"gagal mengambil {url}: {last_err}")


def fetch_update_info() -> dict:
    last_err = None
    for url in UPDATE_URLS:
        try:
            raw = http_get(url, timeout=20, retries=2)
            obj = json.loads(raw.decode("utf-8", "replace"))
            cfgs = obj.get("updateConfig") or []
            cfg = next((c for c in cfgs if c.get("updateKey") == "default"), cfgs[0] if cfgs else None)
            if not cfg:
                raise RuntimeError("updateConfig kosong")
            res_base = (cfg.get("resUrl2") or cfg.get("resUrl") or "").rstrip("/")
            if not res_base:
                raise RuntimeError("resUrl kosong")
            return {
                "res_ver": str(cfg.get("resVer") or ""),
                "client_ver": str(cfg.get("clientVer") or ""),
                "data_base": f"{res_base}/Android/data",
            }
        except Exception as e:
            last_err = e
    raise RuntimeError(f"semua endpoint getupdateinfo.do gagal: {last_err}")


def fetch_data_json(data_base: str) -> dict:
    raw = http_get(f"{data_base}/data.json", timeout=60)
    return json.loads(raw.decode("utf-8"))


def read_manifest_spine_stems(data_base: str, files: list[dict]) -> list[str]:
    """Baca AssetBundleManifest (index == 1) -> daftar stem `spine_<stem>.jet`."""
    import UnityPy

    mfile = next((f for f in files if f.get("index") == 1), None)
    if not mfile:
        return []
    raw = http_get(f"{data_base}/{mfile['name']}", timeout=60)
    off = raw.find(b"UnityFS")
    if off < 0:
        return []
    env = UnityPy.load(raw[off:])
    for o in env.objects:
        if o.type.name == "AssetBundleManifest":
            man = o.read()
            stems = []
            for _, name in getattr(man, "AssetBundleNames", []):
                low = str(name).lower()
                if low.startswith("spine_") and low.endswith(".jet") and low != "spine_include.jet":
                    stems.append(low[len("spine_"):-len(".jet")])
            return sorted(set(stems))
    return []


def atlas_pages(txt: str) -> list[str]:
    pages, lines = [], txt.splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if PAGE_RE.match(s) and i + 1 < len(lines) and lines[i + 1].strip().lower().startswith("size:"):
            pages.append(s)
    return pages


def extract_bundle_bytes(raw: bytes, out_dir: Path, lock: threading.Lock) -> list[str]:
    """Jika raw adalah bundel Spine, ekstrak ke out_dir/<stem>/ dan kembalikan daftar stem."""
    if not (b"SkeletonData" in raw or b".skel" in raw or b".atlas" in raw):
        return []
    off = raw.find(b"UnityFS")
    if off < 0:
        return []
    import UnityPy

    try:
        env = UnityPy.load(raw[off:])
    except Exception:
        return []

    skels, atlases, texs = [], {}, {}
    for o in env.objects:
        try:
            if o.type.name == "TextAsset":
                d = o.read()
                nm = getattr(d, "m_Name", "") or ""
                data = d.m_Script
                if isinstance(data, str):
                    data = data.encode("utf-8", "surrogateescape")
                low = nm.lower()
                if low.endswith(".skel"):
                    skels.append((SKEL_RE.sub("", nm), data))
                elif low.endswith((".atlas", ".atlas.txt")):
                    key = re.sub(r"\.atlas(\.txt)?$", "", nm, flags=re.I)
                    atlases[key] = data.decode("utf-8", "replace")
            elif o.type.name == "Texture2D":
                d = o.read()
                texs[getattr(d, "m_Name", "") or ""] = d
        except Exception:
            continue

    extracted = []
    for stem, skel_bytes in skels:
        at = atlases.get(stem)
        if at is None:
            same = [v for k, v in atlases.items() if k.lower() == stem.lower()]
            at = same[0] if same else next(iter(atlases.values()), None)
        if at is None:
            continue

        dest = out_dir / stem
        with lock:
            prev = dest / f"{stem}.skel"
            if prev.is_file() and prev.stat().st_size >= len(skel_bytes):
                continue
            dest.mkdir(parents=True, exist_ok=True)
            (dest / f"{stem}.skel").write_bytes(skel_bytes)
            (dest / f"{stem}.atlas").write_text(at, encoding="utf-8")

            for page in (atlas_pages(at) or [f"{stem}.png"]):
                want = EXT_RE.sub("", page).lower()
                src = None
                for tn, tobj in texs.items():
                    if EXT_RE.sub("", tn).lower() == want:
                        src = tobj
                        break
                if src is None and texs:
                    src = next(iter(texs.values()))
                if src is None:
                    continue
                try:
                    src.image.save(dest / page)
                except Exception:
                    continue
        extracted.append(stem)
    return extracted


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def disk_stems(out_dir: Path) -> set[str]:
    if not out_dir.is_dir():
        return set()
    return {p.name.lower() for p in out_dir.iterdir() if p.is_dir()}


def self_check() -> None:
    assert atlas_pages("\nCW_Foo.png\nsize: 512,512\nformat: RGBA8888\n") == ["CW_Foo.png"]
    assert atlas_pages("no_size.png\nother: 1\n") == []
    assert extract_bundle_bytes(b"random non-spine bytes", Path("/tmp"), threading.Lock()) == []
    print("self-check OK")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--out", default=str(OUT_DIR))
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    out_dir = Path(args.out)
    info = fetch_update_info()
    dj = fetch_data_json(info["data_base"])
    files = dj.get("files") or []
    res_ver = str(dj.get("resVer") or info["res_ver"])

    state = load_state()
    seen_hashes: dict[str, str] = dict(state.get("seen_hashes") or {})
    delta = [f for f in files if args.force or seen_hashes.get(f["name"]) != f.get("hash")]

    have_lower = disk_stems(out_dir)
    manifest_stems = read_manifest_spine_stems(info["data_base"], files)
    missing_stems = [s for s in manifest_stems if s not in have_lower]

    if args.check or not args.apply:
        print(json.dumps({
            "ok": True,
            "mode": "check",
            "changed": bool(missing_stems) or (state.get("res_ver") != res_ver and bool(delta)),
            "version": res_ver,
            "data_base": info["data_base"],
            "expected": len(manifest_stems),
            "have": len(have_lower),
            "new": len(missing_stems),
            "new_ids": [f"talesofangels/{s}" for s in missing_stems[:20]],
            "delta_files": len(delta),
            "total_files": len(files),
        }, ensure_ascii=False, indent=1))
        return 0

    t0 = time.time()
    targets = delta[: args.limit] if args.limit > 0 else delta
    # shortcut: tanpa rumus hash ab_name->data.json, run pertama memindai seluruh berkas delta di RAM lalu menyimpan seen_hashes agar patch selanjutnya cuma beberapa puluh berkas.
    log(f"Tales of Angels v{res_ver}: {len(targets)}/{len(files)} berkas delta untuk dipindai (missing spine: {len(missing_stems)})")

    write_lock = threading.Lock()
    new_ids: list[str] = []
    errors: list[dict] = []
    scanned = 0
    is_default_out = out_dir.resolve() == OUT_DIR.resolve()

    def process_one(entry: dict) -> tuple[str, str, list[str]]:
        raw = http_get(f"{info['data_base']}/{entry['name']}", timeout=60, retries=3)
        stems = extract_bundle_bytes(raw, out_dir, write_lock)
        return entry["name"], str(entry.get("hash") or ""), stems

    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(process_one, e): e for e in targets}
            for fut in concurrent.futures.as_completed(futs):
                e = futs[fut]
                scanned += 1
                try:
                    nm, h, stems = fut.result()
                    if h:
                        seen_hashes[nm] = h
                    for s in stems:
                        if s.lower() not in have_lower:
                            have_lower.add(s.lower())
                            new_ids.append(f"talesofangels/{s}")
                except Exception as err:
                    errors.append({"name": e["name"], "error": str(err)})
                if scanned % 500 == 0 or scanned == len(targets):
                    log(f"  pindai {scanned}/{len(targets)} · model baru: {len(new_ids)} · gagal: {len(errors)} ({time.time()-t0:.0f}s)")
                    if is_default_out and not args.limit:
                        save_state({
                            "res_ver": res_ver,
                            "data_base": info["data_base"],
                            "seen_hashes": seen_hashes,
                            "updated_at": int(time.time()),
                        })

    if is_default_out and not args.limit:
        save_state({
            "res_ver": res_ver,
            "data_base": info["data_base"],
            "seen_hashes": seen_hashes,
            "updated_at": int(time.time()),
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "mode": "apply",
        "version": res_ver,
        "scanned": scanned,
        "new": len(new_ids),
        "new_ids": sorted(new_ids),
        "extracted": True,
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }, ensure_ascii=False, indent=1))
    return 0 if not errors else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as err:
        print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False))
        sys.exit(1)
