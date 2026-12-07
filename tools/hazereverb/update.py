#!/usr/bin/env python3
"""Live updater Haze Reverb (`hazereverb`, com.tingzhou.cwcxtw.qooapp).

Alur LIVE (tanpa emulator / tanpa APK):
  1. Tanya `http://cwversiontw.askraste.com:8100/totalServer` -> ambil `resUrl`
     (mis. `http://cwres.feimogames.com/tw_20261204_1`).
  2. Ambil `{resUrl}/android/bundles/PackageManifest_ResPackage.version`
     -> versi manifest (mis. `20261204105306`).
  3. Ambil `{resUrl}/android/bundles/PackageManifest_ResPackage_{ver}.json`
     -> saring hanya bundel YooAsset yang memuat `.skel`/`.skel.bytes`/`.skel.txt`
     (atau `spine` + `.json`), lalu bandingkan stem-nya terhadap folder di
     `assets/hazereverb/`.
  4. `--apply`: unduh HANYA bundel yang punya stem belum ada di disk (atau
     `FileHash` berubah sejak state terakhir) ke berkas sementara, ekstrak
     dengan aturan pairing eksak dari `tools/extract-hazereverb.py`
     (`parse_text_asset` raw bytes, pairing stem persis, tanpa `_alpha` mask),
     lalu hapus berkas sementara segera setelah bundel selesai.

Pemakaian:
  /srv/venv-spine/bin/python tools/hazereverb/update.py --check
  /srv/venv-spine/bin/python tools/hazereverb/update.py --apply [--force] [--limit N] [--out DIR]
  /srv/venv-spine/bin/python tools/hazereverb/update.py --self-check
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gc
import json
import os
import re
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

VIEW = Path(__file__).resolve().parents[2]
OUT_DIR = VIEW / "assets" / "hazereverb"
STATE_PATH = VIEW / "data" / "hazereverb-update-state.json"

TOTAL_SERVER_URL = os.environ.get("HAZE_SERVER_URL", "http://cwversiontw.askraste.com:8100/totalServer")
UA = "UnityPlayer/2022.3"
SKEL_EXT = (".skel", ".json")
ATLAS_EXT = (".atlas", ".atlas.txt")
STEM_STRIP_RE = re.compile(r"\.(skel|json)(\.(bytes|txt))?$", re.I)


def log(msg: str) -> None:
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def quote_url(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, urllib.parse.quote(p.path, safe="/%"), p.query, ""))


def http_get(url: str, timeout: int = 60, retries: int = 3) -> bytes:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(quote_url(url), headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"gagal mengambil {url}: {last_err}")


def http_download(url: str, dest: Path, timeout: int = 300, retries: int = 3) -> None:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(quote_url(url), headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            return
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"gagal mengunduh {url}: {last_err}")


def safe(name: str) -> str:
    out = [ch if (ch.isalnum() or ch in "._-") else "_" for ch in name]
    return "".join(out).strip("._") or "unnamed"


def bundle_remote_name(bundle: dict, style: int) -> str:
    bn = bundle["BundleName"]
    fh = bundle["FileHash"]
    stem, ext = os.path.splitext(bn)
    ext = ext or ".bundle"
    if style == 1:
        return f"{fh}{ext}"
    if style == 2:
        return f"{stem}_{fh}{ext}"
    return bn


def fetch_manifest() -> dict:
    raw = http_get(TOTAL_SERVER_URL, timeout=20)
    srv = json.loads(raw.decode("utf-8", "replace"))
    slist = ((srv.get("data") or {}).get("serverList")) or []
    res_url = ""
    for s in slist:
        u = (s.get("resUrl") or "").strip().rstrip("/")
        if u:
            res_url = u
            break
    if not res_url:
        raise RuntimeError("totalServer tidak mengembalikan resUrl")

    bundles_base = f"{res_url}/android/bundles"
    ver = http_get(f"{bundles_base}/PackageManifest_ResPackage.version", timeout=20).decode("utf-8", "replace").strip()
    if not ver:
        raise RuntimeError("PackageManifest_ResPackage.version kosong")

    man_raw = http_get(f"{bundles_base}/PackageManifest_ResPackage_{ver}.json", timeout=90)
    man = json.loads(man_raw.decode("utf-8"))
    return {
        "res_url": res_url,
        "bundles_base": bundles_base,
        "version": ver,
        "output_style": int(man.get("OutputNameStyle") or 2),
        "assets": man.get("AssetList") or [],
        "bundles": man.get("BundleList") or [],
    }


def collect_spine_plan(assets: list[dict], bundles: list[dict]) -> tuple[dict[str, tuple[str, int]], dict[int, list[str]]]:
    """Kembalikan (stems_low -> (safe_stem, bid), bid -> [safe_stems])."""
    stems: dict[str, tuple[str, int]] = {}
    by_bid: dict[int, list[str]] = {}
    for a in assets:
        ap = a.get("AssetPath") or ""
        low = ap.lower()
        if not (low.endswith((".skel", ".skel.bytes", ".skel.txt")) or ("spine" in low and low.endswith(".json"))):
            continue
        bid = a.get("BundleID")
        if bid is None or not (0 <= bid < len(bundles)):
            continue
        stem = safe(STEM_STRIP_RE.sub("", os.path.basename(ap)))
        stems[stem.lower()] = (stem, bid)
        by_bid.setdefault(bid, []).append(stem)
    return stems, by_bid


def type_id(obj) -> int:
    t = getattr(obj, "type", None)
    return getattr(t, "value", t) if t is not None else -1


def parse_text_asset(raw: bytes) -> tuple[str | None, bytes | None]:
    """Unity TextAsset raw bytes — jangan pakai obj.read().m_Script (merusak .skel biner)."""
    try:
        n = struct.unpack("<i", raw[0:4])[0]
        if not (0 < n < 512):
            return None, None
        name = raw[4:4 + n].decode("utf-8", "replace")
        pos = 4 + n
        pos += (4 - (pos % 4)) % 4
        size = struct.unpack("<i", raw[pos:pos + 4])[0]
        if not (0 <= size <= len(raw) - pos - 4):
            return name, None
        return name, raw[pos + 4:pos + 4 + size]
    except Exception:
        return None, None


def atlas_pages(blob: bytes) -> list[str]:
    text = blob.decode("utf-8", "replace")
    pages = []
    for line in text.splitlines():
        s = line.strip().rstrip("\r")
        if s and line[:1] not in (" ", "\t") and s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            pages.append(s)
    return pages


def pick_texture(stem: str, tex_meta: dict) -> tuple | None:
    if stem in tex_meta:
        return tex_meta[stem]
    low = stem.lower()
    for name, entry in tex_meta.items():
        if name.lower() == low:
            return entry
    return None


def extract_bundle_file(bundle_path: Path, out_dir: Path, lock: threading.Lock) -> list[str]:
    import UnityPy

    env = None
    try:
        e = UnityPy.load(str(bundle_path))
        if len(e.objects) > 0:
            env = e
    except Exception:
        env = None
    if env is None:
        return []

    texts: dict[str, bytes] = {}
    tex_meta: dict[str, tuple] = {}
    for obj in env.objects:
        k = type_id(obj)
        if k == 49:  # TextAsset
            nm, data = parse_text_asset(obj.get_raw_data())
            if nm and data is not None:
                texts[nm] = data
        elif k == 28:  # Texture2D
            try:
                dd = obj.read_typetree()
                nm = str(dd.get("m_Name", "") or "")
                if nm:
                    tex_meta[nm] = (nm, obj)
            except Exception:
                pass

    skeletons = {n: d for n, d in texts.items() if n.lower().endswith(SKEL_EXT)}
    atlases = {n: d for n, d in texts.items() if n.lower().endswith(ATLAS_EXT)}
    if not skeletons or not atlases:
        return []

    pairs = []
    for sname in sorted(skeletons):
        stem = sname.rsplit(".", 1)[0]
        aname = None
        for cand in (stem + ".atlas", stem + ".atlas.txt"):
            if cand in atlases:
                aname = cand
                break
        if aname is None and len(atlases) == 1:
            aname = next(iter(atlases))
        if aname is not None:
            pairs.append((stem, sname, aname))

    extracted = []
    for stem, sname, aname in pairs:
        s_dir = safe(stem)
        dest = out_dir / s_dir
        skel_ext = ".json" if sname.lower().endswith(".json") else ".skel"
        pages = atlas_pages(atlases[aname])
        with lock:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / f"{s_dir}{skel_ext}").write_bytes(skeletons[sname])
            (dest / f"{s_dir}.atlas").write_bytes(atlases[aname])
            for pg in pages:
                t_stem = pg.rsplit(".", 1)[0]
                hit = pick_texture(t_stem, tex_meta)
                if not hit:
                    continue
                try:
                    hit[1].read().image.save(dest / pg)
                except Exception:
                    continue
        extracted.append(s_dir)
    del env, texts, tex_meta, skeletons, atlases
    gc.collect()
    return extracted


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def disk_stems(out_dir: Path) -> set[str]:
    if not out_dir.is_dir():
        return set()
    return {p.name.lower() for p in out_dir.iterdir() if p.is_dir()}


def self_check() -> None:
    assert bundle_remote_name({"BundleName": "foo.bundle", "FileHash": "abc123"}, 2) == "foo_abc123.bundle"
    assert bundle_remote_name({"BundleName": "foo.bundle", "FileHash": "abc123"}, 1) == "abc123.bundle"
    assert atlas_pages(b"\na.png\nsize: 10,10\n  region\n") == ["a.png"]
    assert pick_texture("aertaiya", {"aertaiya_a": ("aertaiya_a", 1)}) is None
    assert pick_texture("aertaiya", {"aertaiya": ("aertaiya", 2)}) == ("aertaiya", 2)
    raw = struct.pack("<i", 6) + b"a.skel\x00\x00" + struct.pack("<i", 3) + b"\x01\x02\x03"
    assert parse_text_asset(raw) == ("a.skel", b"\x01\x02\x03")
    print("self-check OK")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--out", default=str(OUT_DIR))
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    out_dir = Path(args.out)
    man = fetch_manifest()
    stems, by_bid = collect_spine_plan(man["assets"], man["bundles"])
    have_lower = disk_stems(out_dir)
    missing_stems = sorted(stem for low, (stem, _) in stems.items() if low not in have_lower)

    state = load_state()
    prev_hashes: dict[str, str] = dict(state.get("bundle_hashes") or {})

    # Bundel yang perlu diunduh: punya stem belum ada di disk ATAU hash-nya berubah
    # dari hash yang pernah tercatat (jangan anggap belum tercatat = berubah, agar
    # run yang terputus tidak mengunduh ulang bundel lama yang sudah ada di disk).
    target_bids = []
    for bid, b_stems in sorted(by_bid.items()):
        b = man["bundles"][bid]
        has_missing = any(s.lower() not in have_lower for s in b_stems)
        hash_changed = (b["BundleName"] in prev_hashes) and (prev_hashes[b["BundleName"]] != b["FileHash"])
        if args.force or has_missing or hash_changed:
            target_bids.append(bid)

    total_bytes = sum(man["bundles"][bid].get("FileSize", 0) for bid in target_bids)

    if args.check or not args.apply:
        print(json.dumps({
            "ok": True,
            "mode": "check",
            "changed": bool(missing_stems) or (bool(prev_hashes) and bool(target_bids)),
            "version": man["version"],
            "res_url": man["res_url"],
            "expected": len(stems),
            "have": len(have_lower),
            "new": len(missing_stems),
            "new_ids": [f"hazereverb/{s}" for s in missing_stems[:20]],
            "bundles_needed": len(target_bids),
            "download_mb": round(total_bytes / (1024 * 1024), 1),
        }, ensure_ascii=False, indent=1))
        return 0

    t0 = time.time()
    # Urutkan dari kecil ke besar agar progres cepat terlihat
    target_bids.sort(key=lambda bid: man["bundles"][bid].get("FileSize", 0))
    if args.limit > 0:
        target_bids = target_bids[: args.limit]

    log(f"Haze Reverb v{man['version']}: {len(target_bids)} bundel ({round(sum(man['bundles'][b].get('FileSize', 0) for b in target_bids)/1048576, 1)} MB) untuk diunduh & ekstrak")

    write_lock = threading.Lock()
    extract_lock = threading.Lock()
    new_ids: list[str] = []
    errors: list[dict] = []
    done = 0
    is_default_out = out_dir.resolve() == OUT_DIR.resolve()

    def process_bid(bid: int) -> tuple[str, str, list[str]]:
        b = man["bundles"][bid]
        rname = bundle_remote_name(b, man["output_style"])
        url = f"{man['bundles_base']}/{rname}"
        fd, tmp_name = tempfile.mkstemp(prefix="haze_", suffix=".bundle")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            http_download(url, tmp_path)
            # Satu bundel UnityPy aktif per waktu agar bundel besar (>200 MB) tidak OOM
            with extract_lock:
                extracted = extract_bundle_file(tmp_path, out_dir, write_lock)
            return b["BundleName"], b["FileHash"], extracted
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    if target_bids:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(process_bid, bid): bid for bid in target_bids}
            for fut in concurrent.futures.as_completed(futs):
                bid = futs[fut]
                done += 1
                try:
                    bn, fh, extracted = fut.result()
                    prev_hashes[bn] = fh
                    for s in extracted:
                        if s.lower() not in have_lower:
                            have_lower.add(s.lower())
                            new_ids.append(f"hazereverb/{s}")
                except Exception as err:
                    bn = man["bundles"][bid]["BundleName"]
                    errors.append({"bundle": bn, "error": str(err)})
                    log(f"  ! {bn}: {err}")
                if done % 5 == 0 or done == len(target_bids):
                    log(f"  bundel {done}/{len(target_bids)} · model baru: {len(new_ids)} · gagal: {len(errors)} ({time.time()-t0:.0f}s)")
                    if is_default_out and not args.limit:
                        save_state({
                            "version": man["version"],
                            "res_url": man["res_url"],
                            "bundle_hashes": prev_hashes,
                            "updated_at": int(time.time()),
                        })

    if is_default_out and not args.limit:
        # Simpan juga hash bundel spine yang sudah ada di disk agar run berikutnya murni delta
        for bid in by_bid:
            b = man["bundles"][bid]
            prev_hashes.setdefault(b["BundleName"], b["FileHash"])
        save_state({
            "version": man["version"],
            "res_url": man["res_url"],
            "bundle_hashes": prev_hashes,
            "updated_at": int(time.time()),
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "mode": "apply",
        "version": man["version"],
        "bundles_processed": done,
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
