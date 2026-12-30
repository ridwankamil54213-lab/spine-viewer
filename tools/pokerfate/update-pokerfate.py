#!/usr/bin/env python3
"""Updater aset Spine PokerFate: kontrak --check / --apply untuk panel UI.

Sumber: CDN resource game (AWS CloudFront/S3 resmi; fallback override via POKERFATE_CDN):
    https://aws.poker-fate.com/res/1.0.0_version.json
      -> android.url + android.res  (mis. Android / 1.7.1)
    .../res/<url>/<res>/0filelist.txt   baris "<path>,<size>"
    .../res/<url>/<res>/<path>          bundle Unity (Android: UnityFS polos;
                                        kalau XENC, didekrip dulu)
Hanya bundle `*rolespine*` yang diunduh (73 berkas, ~674 MB), bukan APK 1,7 GB.
Konten baru kadang dikirim di APK dulu dan belum ada di CDN: bundle rolespine
yang hanya ada di APK resmi (APK_URL) diambil satu per satu lewat HTTP Range
dari daftar isi ZIP (masih XENC, didekrip).

Kontrak server (src/server.js runUpdater):
  * stdout HANYA blok JSON hasil; progres ke stderr.
  * --check: version.json + 0filelist.txt (~44 KB), tanpa unduh bundle.
  * --apply: unduh bundle rolespine yang belum ada -> ekspor Spine -> pasang
    atomik (backup pohon lama di STATE_DIR).

Nama bundle memuat hash isi (1001_6_<md5>.bundle), jadi cache bundle di WORK
cukup dicek nama + ukuran dari filelist live; bundle yang sudah tidak ada di
filelist dihapus.

State: data/pokerfate-update-state.json.

Pemakaian:
    /srv/venv-spine/bin/python tools/pokerfate/update-pokerfate.py --check
    /srv/venv-spine/bin/python tools/pokerfate/update-pokerfate.py --apply [--force]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import struct
import time
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
from decrypt import decrypt_bytes, looks_valid  # noqa: E402

CDN = os.environ.get("POKERFATE_CDN", "https://aws.poker-fate.com/res").rstrip("/")
VERSION_URL = CDN + "/1.0.0_version.json"
PLATFORM = os.environ.get("POKERFATE_PLATFORM", "android")
ASSETS = os.environ.get("POKERFATE_OUT", os.path.join(ROOT, "assets", "pokerfate"))
STATE_DIR = os.environ.get("POKERFATE_STATE", "/srv/spine-assets/pokerfate")
STATE_FILE = os.path.join(ROOT, "data", "pokerfate-update-state.json")
WORK = os.environ.get("POKERFATE_WORK", os.path.join(STATE_DIR, "work"))
PY = os.environ.get("PY", "/srv/venv-spine/bin/python")
MIN_MODELS = 100
UA = {"User-Agent": "Mozilla/5.0"}
# Konten baru bisa dikirim DI DALAM APK dulu, belum ada di CDN (mis. 1023_*).
APK_URL = "https://aws.poker-fate.com/dl/PokerFate_Android.apk"

def log(msg: str) -> None:
    """Progres SELALU ke stderr: stdout dikhususkan untuk blok JSON hasil."""
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)

def run(cmd: list, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("stdout", sys.stderr)  # jangan cemari stdout JSON
    kw.setdefault("stderr", sys.stderr)
    return subprocess.run(cmd, check=False, **kw)

def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE, encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}

def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, ensure_ascii=False)

def model_count(root: str | None = None) -> int:
    # Jangan taruh ASSETS sebagai default argumen: nilainya dibekukan saat
    # definisi fungsi, sehingga --assets override tidak pernah terbaca.
    target: str = str(root or ASSETS)
    if not os.path.isdir(target):
        return 0
    return len([d for d in os.listdir(target)
                if os.path.isdir(os.path.join(target, d)) and not d.startswith(".")])

def valid_models(root: str) -> int:
    """Folder model yang benar-benar punya .skel + .atlas + .png."""
    if not os.path.isdir(root):
        return 0
    n = 0
    for d in os.listdir(root):
        p = os.path.join(root, d)
        if not os.path.isdir(p) or d.startswith("."):
            continue
        fs = os.listdir(p)
        if (any(f.lower().endswith(".skel") for f in fs)
                and any(f.lower().endswith(".atlas") for f in fs)
                and any(f.lower().endswith(".png") for f in fs)):
            n += 1
    return n

def http_get(url: str, tries: int = 4, timeout: int = 120) -> bytes:
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                        timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET gagal {url}: {last}")


def apk_range(start: int, end: int) -> bytes:
    req = urllib.request.Request(APK_URL, headers={**UA, "Range": f"bytes={start}-{end}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def apk_entries() -> tuple[dict, str]:
    """Daftar isi ZIP APK live lewat Range (~1 MB). -> ({nama: (method, csize, usize, lho)}, sig)."""
    req = urllib.request.Request(APK_URL, method="HEAD", headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        total = int(r.headers["Content-Length"])
        sig = f"{r.headers.get('ETag', '')}|{r.headers.get('Last-Modified', '')}|{total}"
    n = min(1 << 20, total)
    tail = apk_range(total - n, total - 1)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise RuntimeError("EOCD ZIP APK tidak ditemukan")
    cd_size, cd_off = struct.unpack_from("<II", tail, eocd + 12)
    cd = (tail[cd_off - (total - n):][:cd_size] if cd_off >= total - n
          else apk_range(cd_off, cd_off + cd_size - 1))
    out, p = {}, 0
    while p + 46 <= len(cd) and cd[p:p + 4] == b"PK\x01\x02":
        method = struct.unpack_from("<H", cd, p + 10)[0]
        csize, usize = struct.unpack_from("<II", cd, p + 20)
        nlen, xlen, clen = struct.unpack_from("<HHH", cd, p + 28)
        lho = struct.unpack_from("<I", cd, p + 42)[0]
        out[cd[p + 46:p + 46 + nlen].decode("utf-8", "replace")] = (method, csize, usize, lho)
        p += 46 + nlen + xlen + clen
    return out, sig


def apk_read(entry: tuple) -> bytes:
    """Isi satu berkas ZIP (sebelum dekripsi XENC)."""
    method, csize, usize, lho = entry
    head = apk_range(lho, lho + 29)
    nlen, xlen = struct.unpack_from("<HH", head, 26)
    start = lho + 30 + nlen + xlen
    data = apk_range(start, start + csize - 1)
    raw = data if method == 0 else zlib.decompressobj(-15).decompress(data)
    if len(raw) != usize:
        raise RuntimeError(f"ukuran APK {len(raw)} != {usize}")
    return raw


def remote() -> dict:
    """Versi + daftar bundle rolespine LIVE. Gagal = exception (tanpa fallback)."""
    ver = json.loads(http_get(VERSION_URL, tries=2, timeout=15))
    p = ver.get(PLATFORM) or {}
    if not p.get("url") or not p.get("res"):
        raise RuntimeError(f"version.json tanpa platform {PLATFORM}")
    base = f"{CDN}/{p['url']}/{p['res']}/"
    bundles = {}
    for line in http_get(base + "0filelist.txt", tries=2, timeout=20).decode(
            "utf-8", "replace").splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 2 and "rolespine" in parts[0].lower() and parts[1].isdigit():
            bundles[parts[0]] = int(parts[1])
    if not bundles:
        raise RuntimeError("0filelist.txt tidak memuat bundle rolespine")
    # Bundle rolespine yang hanya ada di APK; kunci "apk:<path zip>".
    entries, apk_sig = apk_entries()
    on_cdn = {os.path.basename(k) for k in bundles}
    apk = {k: v for k, v in entries.items()
           if "rolespine" in k.lower() and k.endswith(".bundle")
           and os.path.basename(k) not in on_cdn}
    # Kunci model sama (1006_5) tapi hash beda = versi APK lebih baru; buang versi CDN.
    key = lambda path: os.path.basename(path).rsplit("_", 1)[0]
    newer = {key(k) for k in apk}
    bundles = {k: v for k, v in bundles.items() if key(k) not in newer}
    for k, v in apk.items():
        bundles["apk:" + k] = v[2]
    sig = hashlib.sha256(json.dumps(sorted(bundles.items())).encode()).hexdigest()[:16]
    return {"version": f"{p['url']}/{p['res']}", "base": base,
            "bundles": bundles, "apk": apk, "apk_sig": apk_sig,
            "sig": f"{p['res']}|{sig}", "bytes": sum(bundles.values())}


def check() -> dict:
    state = load_state()
    have = model_count()
    r = remote()
    prev = state.get("cdn") or {}
    old = prev.get("bundles") or {}
    baru = sorted(k for k, v in r["bundles"].items() if old.get(k) != v)
    # Pohon aset lama berasal dari APK (belum pernah apply dari CDN) -> tawarkan apply.
    changed = (prev.get("sig") != r["sig"]) or have < int(state.get("models") or 0)
    if not prev:
        note = f"Sumber pindah ke CDN {r['version']} — putar Perbarui aset."
    elif changed:
        note = f"CDN {r['version']}: {len(baru)} bundle baru/berubah."
    else:
        note = f"Sudah versi terbaru {r['version']} — {have} model."
    return {
        "ok": True, "mode": "check", "version": r["version"],
        "installed": prev.get("version") or state.get("version"),
        "previous": prev.get("version") or state.get("version"), "changed": changed,
        "new": len(baru), "new_ids": [os.path.basename(b) for b in baru[:20]],
        "have": have, "expected": int(state.get("models") or have),
        "bundles": len(r["bundles"]), "bundle_bytes": r["bytes"],
        "apk_only": sorted(os.path.basename(k) for k in r["apk"]),
        "asset_dir": ASSETS, "note": note,
    }


def sync_bundles(r: dict, plain_dir: str, workers: int = 8) -> tuple[int, int]:
    """Unduh bundle yang belum ada / ukurannya beda; buang yang tak ada di filelist.
    Disimpan sudah polos (XENC didekrip). -> (diunduh, total)."""
    os.makedirs(plain_dir, exist_ok=True)
    want = {os.path.basename(k): (k, v) for k, v in r["bundles"].items()}
    for f in os.listdir(plain_dir):
        if f not in want and not f.startswith("."):  # .sizes.json = catatan ukuran
            os.remove(os.path.join(plain_dir, f))
    sizes_file = os.path.join(plain_dir, ".sizes.json")
    try:
        sizes = json.load(open(sizes_file, encoding="utf-8"))
    except (OSError, ValueError):
        sizes = {}

    def one(name: str) -> bool:
        rel, size = want[name]
        dst = os.path.join(plain_dir, name)
        # ukuran remote dicatat per nama; nama sudah memuat hash isi.
        if os.path.exists(dst) and sizes.get(name) == size:
            return False
        raw = apk_read(r["apk"][rel[4:]]) if rel.startswith("apk:") else http_get(r["base"] + rel)
        if len(raw) != size:
            raise RuntimeError(f"{name}: ukuran {len(raw)} != filelist {size}")
        plain, enc = decrypt_bytes(raw)
        if enc and not looks_valid(plain):
            raise RuntimeError(f"{name}: dekripsi XENC gagal")
        with open(dst + ".part", "wb") as fh:
            fh.write(plain)
        os.replace(dst + ".part", dst)
        sizes[name] = size
        return True

    got = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for i, fresh in enumerate(ex.map(one, sorted(want)), 1):
            got += fresh
            if i % 15 == 0 or i == len(want):
                log(f"  bundle {i}/{len(want)} (baru {got})")
    with open(sizes_file, "w", encoding="utf-8") as fh:
        json.dump({k: v for k, v in sizes.items() if k in want}, fh)
    return got, len(want)


def export_all(plain_dir: str, out_dir: str) -> list:
    log("mengekspor Spine (UnityPy)")
    res = run([PY, os.path.join(HERE, "export_spine.py"), plain_dir, out_dir])
    if res.returncode != 0:
        raise RuntimeError("export_spine.py gagal")
    manifest_path = os.path.join(out_dir, "_manifest.json")
    if not os.path.exists(manifest_path):
        raise RuntimeError("manifest ekspor tidak ada")
    with open(manifest_path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    ok = [m for m in manifest if m.get("status") == "ok"]
    log(f"model diekspor: {len(ok)}")
    return manifest


def publish(out_dir: str, have: int) -> tuple[int, str]:
    """Validasi staging, backup pohon lama, lalu pasang secara atomik."""
    good = valid_models(out_dir)
    need = max(MIN_MODELS, int(have * 0.8))
    if good < need:
        raise RuntimeError(
            f"staging cuma {good} model valid (butuh >= {need}); "
            "pohon aset lama dibiarkan utuh")
    os.makedirs(STATE_DIR, exist_ok=True)
    backup = os.path.join(STATE_DIR,
                          "backup-" + time.strftime("%Y%m%d-%H%M%S"))
    tmp = ASSETS + ".new"
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    os.makedirs(tmp, exist_ok=True)
    copied = 0
    for entry in sorted(os.listdir(out_dir)):
        src = os.path.join(out_dir, entry)
        if not os.path.isdir(src):
            continue
        shutil.copytree(src, os.path.join(tmp, entry), dirs_exist_ok=True)
        copied += 1
    index = {}
    for slug in sorted(os.listdir(tmp)):
        d = os.path.join(tmp, slug)
        if not os.path.isdir(d):
            continue
        fs = os.listdir(d)
        index[slug] = {
            "skel": sorted(f for f in fs if f.lower().endswith(".skel")),
            "atlas": sorted(f for f in fs if f.lower().endswith(".atlas")),
        }
    with open(os.path.join(tmp, "_index.json"), "w", encoding="utf-8") as fh:
        json.dump(index, fh, indent=2, ensure_ascii=False)
    if os.path.isdir(ASSETS):
        shutil.move(ASSETS, backup)
    shutil.move(tmp, ASSETS)
    log(f"{copied} model dipasang; backup lama di {backup}")
    return copied, backup


def apply_update(force: bool = False, skip_publish: bool = False) -> dict:
    t0 = time.time()
    state = load_state()
    have = model_count()
    r = remote()
    prev = state.get("cdn") or {}
    if (not force and prev.get("sig") == r["sig"]
            and have >= int(state.get("models") or 0)):
        return {"ok": True, "mode": "apply", "skipped": True, "version": r["version"],
                "have": have, "downloaded": 0, "published": 0,
                "note": "Versi CDN belum berubah — tidak ada unduhan.",
                "seconds": round(time.time() - t0, 1)}
    plain_dir = os.path.join(WORK, "bundles")
    out_dir = os.path.join(WORK, "out")
    got, total = sync_bundles(r, plain_dir)
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    manifest = export_all(plain_dir, out_dir)
    ok_models = len([m for m in manifest if m.get("status") == "ok"])
    published, backup = 0, None
    if not skip_publish:
        published, backup = publish(out_dir, have)
        state.update({
            "version": r["version"], "models": model_count(),
            "last_update": time.strftime("%Y-%m-%d %H:%M:%S"),
            "cdn": {"sig": r["sig"], "version": r["version"], "bundles": r["bundles"]},
        })
        for k in ("sig", "apk_size"):  # sisa updater APK
            state.pop(k, None)
        save_state(state)
        shutil.rmtree(out_dir, ignore_errors=True)  # --skip-publish: simpan buat diperiksa
    folders = len([d for d in os.listdir(out_dir) if os.path.isdir(os.path.join(out_dir, d))]) \
        if os.path.isdir(out_dir) else model_count()
    return {
        "ok": True, "mode": "apply", "skipped": False, "version": r["version"],
        "downloaded": got, "bundles": total, "exported": ok_models, "folders": folders,
        "published": published, "have": model_count(), "new": max(0, model_count() - have),
        "asset_dir": ASSETS, "backup": backup, "seconds": round(time.time() - t0, 1),
    }


def main() -> int:
    global WORK, ASSETS
    ap = argparse.ArgumentParser(description="Updater aset Spine PokerFate (CDN)")
    ap.add_argument("--check", action="store_true", help="version.json + filelist")
    ap.add_argument("--apply", action="store_true", help="unduh + ekspor + pasang")
    ap.add_argument("--force", action="store_true", help="paksa apply walau versi sama")
    ap.add_argument("--skip-publish", action="store_true")
    ap.add_argument("--work", default=None, help="override direktori kerja")
    ap.add_argument("--assets", default=None, help="override direktori assets")
    args = ap.parse_args()
    WORK = args.work or WORK
    ASSETS = args.assets or ASSETS
    try:
        if args.apply:
            res = apply_update(args.force, args.skip_publish)
        elif args.check:
            res = check()
        else:
            res = {"ok": False, "error": "pilih --check atau --apply"}
    except Exception as exc:  # noqa: BLE001
        log(f"GAGAL: {exc}")
        res = {"ok": False, "mode": "apply" if args.apply else "check",
               "error": str(exc), "asset_dir": ASSETS}
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
