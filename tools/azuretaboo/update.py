#!/usr/bin/env python3
"""Pembaru Azure Taboo (EroLabs / pinkcore, NuTaku).

Kenapa lewat APK: katalog live-nya (`bb-download.pinkcore.net`) itu S3 privat
yang butuh signed URL dari sesi game — di luar jangkauan tanpa login. Yang
publik cuma APK NuTaku, dan APK-nya sudah memuat 18 model Spine 4.3
(15 hero + 3 chouka). Jadi pembaru ini memantau versi APK, bukan CDN aset.

  --check : 1 request ke gi.nutaku.com/apk-info/azure-taboo -> {"version":N}
  --apply : kalau versi berubah -> unduh APK (247 MB, cache per versi) ->
            ambil assets/prefab/hero/herospines/** + assets/hotfix/spine.unity3d
            -> tools/resdown.py extract -> assets/azuretaboo

Kontrak server: stdout hanya JSON hasil, progres ke stderr.

Pakai:
  .../update.py --check
  .../update.py --apply
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import zipfile

INFO = "https://gi.nutaku.com/apk-info/azure-taboo"
REDIRECT = "https://www.nutaku.net/games/azure-taboo/app-update/?type=apk"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(ROOT, "assets", "azuretaboo")
RESDOWN = os.path.join(ROOT, "tools", "resdown.py")
CACHE = "/opt/azuretaboo/apk"
STATE = os.path.join(ROOT, "data", "azuretaboo-update-state.json")
UA = "spine-viewer-azuretaboo/1.0"
# Yang perlu saja: 15 hero + 3 chouka. Bundle lain (assets/art, 425 buah) cuma
# tekstur/CG dan bikin APK tetap 247 MB kalau ikut diekstrak.
MEMBERS = ("assets/prefab/hero/herospines/", "assets/hotfix/spine.unity3d")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def http(url: str, extra: list[str] | None = None, timeout: int = 60) -> str:
    cmd = ["curl", "-s", "--max-time", str(timeout), "-A", UA] + (extra or []) + [url]
    return subprocess.run(cmd, capture_output=True, text=True).stdout


def apk_version() -> tuple[int | None, str | None]:
    try:
        info = json.loads(http(INFO, timeout=30))
    except ValueError:
        return None, "apk-info tidak bisa diparse"
    return info.get("version"), None


def apk_url() -> str | None:
    head = http(REDIRECT, ["-I", "-L"], timeout=30)
    locs = re.findall(r"(?im)^location:\s*(\S+)", head)
    return locs[-1].strip() if locs else None


def load_state() -> dict:
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def installed_models() -> int:
    try:
        return sum(1 for d in os.listdir(OUT) if os.path.isdir(os.path.join(OUT, d)))
    except OSError:
        return 0


def download(url: str, dest: str) -> bool:
    if os.path.exists(dest) and os.path.getsize(dest) > 50 * 1024 * 1024:
        log(f"pakai APK cache {os.path.basename(dest)}")
        return True
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    log(f"unduh {url}")
    code = subprocess.run(
        ["curl", "-sL", "--max-time", "1800", "-A", UA, "-o", dest + ".part",
         "-w", "%{http_code}", url],
        capture_output=True, text=True).stdout.strip()
    if code != "200":
        try:
            os.remove(dest + ".part")
        except OSError:
            pass
        log(f"unduhan gagal: http {code}")
        return False
    os.replace(dest + ".part", dest)
    return True


def cmd_check() -> int:
    version, err = apk_version()
    if err:
        print(json.dumps({"ok": False, "error": err}))
        return 0
    state = load_state()
    prev = state.get("version")
    print(json.dumps({
        "ok": True,
        "game": "azuretaboo",
        "version": version,
        "previous": prev,
        "changed": (not state) or prev != version,
        "have": installed_models(),
        "asset_dir": OUT,
        # APK membawa set starter; katalog live tetap butuh sesi game.
        "note": "APK-only: 18 model, katalog live butuh login",
    }))
    return 0


def cmd_apply() -> int:
    t0 = time.time()
    version, err = apk_version()
    if err or version is None:
        print(json.dumps({"ok": False, "error": err or "versi tidak terbaca"}))
        return 0
    url = apk_url()
    if not url:
        print(json.dumps({"ok": False, "error": "URL APK tidak ketemu"}))
        return 0

    apk = os.path.join(CACHE, os.path.basename(url) or f"azure-taboo_{version}.apk")
    state = load_state()
    if state.get("version") == version and os.path.exists(apk):
        log(f"versi {version} sudah terpasang, tidak ada unduhan")
    elif not download(url, apk):
        print(json.dumps({"ok": False, "error": "unduh APK gagal"}))
        return 0

    staging = os.path.join(CACHE, "staging")
    os.makedirs(staging, exist_ok=True)
    picked = 0
    with zipfile.ZipFile(apk) as z:
        for info in z.infolist():
            if not any(info.filename.startswith(m) for m in MEMBERS):
                continue
            target = os.path.join(staging, info.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as dst:
                dst.write(src.read())
            picked += 1
    log(f"{picked} bundle diambil dari APK")

    proc = subprocess.run(
        [sys.executable, RESDOWN, "extract", "--dir", staging, "--out", OUT],
        cwd=ROOT, stdout=sys.stderr, stderr=sys.stderr)
    if proc.returncode != 0:
        print(json.dumps({"ok": False, "error": f"resdown extract keluar {proc.returncode}"}))
        return 0
    # resdown menaruh bundle hasil unzip di <out>/_bundles; itu bukan model dan
    # bikin scanner/daftar aset kotor.
    staging_out = os.path.join(OUT, "_bundles")
    if os.path.isdir(staging_out):
        import shutil
        shutil.rmtree(staging_out, ignore_errors=True)

    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"version": version, "applied_at": int(time.time()),
                   "apk": os.path.basename(apk), "bundles": picked}, f, indent=1)
    print(json.dumps({
        "ok": True,
        "game": "azuretaboo",
        "version": version,
        "bundles": picked,
        "have": installed_models(),
        "elapsed_s": round(time.time() - t0, 1),
    }))
    return 0


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else "--check"
    if arg == "--check":
        sys.exit(cmd_check())
    if arg == "--apply":
        sys.exit(cmd_apply())
    print(json.dumps({"ok": False, "error": f"argumen tidak dikenal: {arg}"}))
