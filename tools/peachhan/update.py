#!/usr/bin/env python3
"""Pembaru FREYA 夢姬 / Dream of Freya (peachhan) — CDN terbuka.

Kenapa cuma wrapper tipis: CDN-nya sudah dipakai tools/peachhan/extract-peachhan.py
dan itu masih valid. Yang belum ada cuma tiga hal, dan itu isi skrip ini:

  1. versi  — version.json memuat `version` + hash tiap bundle. Tanpa ini kita
              tidak tahu kapan aset basi.
  2. cache  — extract-peachhan.py hanya mengunduh kalau berkas cache belum ada,
              jadi bundle yang berubah tidak pernah diambil ulang. Di sini hash
              lama dibandingkan dan berkas cache yang basi dihapus.
  3. state  — data/peachhan-update-state.json menyimpan versi + hash terakhir,
              supaya --check murah (1 request, tanpa unduh).

Pakai:
  .../update.py --check     # JSON ringkas: versi, jumlah model, mana yang baru
  .../update.py --apply     # unduh bundle berubah -> ekstrak -> simpan state

Kontrak server: stdout hanya JSON hasil, progres ke stderr.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

BASE = "https://asset.peachhan.com/mgameasset/m1productionasset/Android"
HERE = os.path.dirname(os.path.abspath(__file__))
EXTRACT = os.path.join(HERE, "extract-peachhan.py")
ROOT = os.path.dirname(os.path.dirname(HERE))
OUT = os.path.join(ROOT, "assets", "peachhan")
CACHE = "/opt/peachhan/bundles"
STATE = os.path.join(ROOT, "data", "peachhan-update-state.json")
PREFIXES = ("herospine/", "spineasset/", "battle/effectspine/")
UA = "spine-viewer-peachhan/1.0"


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def fetch(url: str, dest: str | None = None, timeout: int = 300) -> bytes | str:
    cmd = ["curl", "-s", "--max-time", str(timeout), "-A", UA]
    if dest:
        tmp = dest + ".part"
        code = subprocess.run(cmd + ["-o", tmp, "-w", "%{http_code}", url],
                              capture_output=True, text=True).stdout.strip()
        if code == "200":
            os.replace(tmp, dest)
        else:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return code
    return subprocess.run(cmd + [url], capture_output=True).stdout


def wanted(meta: dict) -> list[str]:
    return [k for k in meta if k.startswith(PREFIXES)]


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


def has_folder(key: str) -> bool:
    d = os.path.join(OUT, key.replace("/", "_"))
    try:
        return bool(os.listdir(d))
    except OSError:
        return False


def missing_keys(meta: dict, state: dict) -> list[str]:
    # Bundle yang isinya bukan Spine (mesh/MonoBehaviour saja) dicatat di state
    # sebagai "empty" supaya --check berhenti mengaku ada yang kurang.
    known_empty = set(state.get("empty") or [])
    return [k for k in wanted(meta) if not has_folder(k) and k not in known_empty]


def changed_keys(meta: dict, state: dict) -> list[str]:
    old = state.get("hashes") or {}
    if not old:
        # Belum pernah apply: bandingkan dengan yang ada di disk saja.
        return []
    return [k for k in wanted(meta) if old.get(k) != meta[k].get("hash")]


def cmd_check() -> int:
    raw = fetch(BASE + "/version.json", timeout=60)
    try:
        ver = json.loads(raw)
    except ValueError:
        print(json.dumps({"ok": False, "error": "version.json tidak bisa diparse"}))
        return 0
    meta = ver.get("assetBundleMetadatas", {})
    state = load_state()
    prev = state.get("version")
    changed = changed_keys(meta, state)
    missing = missing_keys(meta, state)
    # Tanpa state kita tidak tahu aset di disk itu versi berapa, jadi jangan
    # mengaku "up to date" — anggap ada yang perlu di-apply.
    print(json.dumps({
        "ok": True,
        "game": "peachhan",
        "version": ver.get("version"),
        "previous": prev,
        "changed": (not state) or bool(changed) or (prev != ver.get("version")) or bool(missing),
        "changed_bundles": changed[:20],
        "changed_count": len(changed),
        "missing_count": len(missing),
        "bundles": len(wanted(meta)),
        "have": installed_models(),
        "asset_dir": OUT,
    }))
    return 0


def cmd_apply() -> int:
    t0 = time.time()
    raw = fetch(BASE + "/version.json", timeout=60)
    ver = json.loads(raw)
    meta = ver.get("assetBundleMetadatas", {})
    state = load_state()
    old = state.get("hashes") or {}
    keys = wanted(meta)
    os.makedirs(CACHE, exist_ok=True)

    todo = [k for k in keys if old.get(k) != meta[k].get("hash")] if old else missing_keys(meta, state)
    log(f"version {ver.get('version')}: {len(keys)} bundle, {len(todo)} berubah/belum ada")
    failed = []
    for i, key in enumerate(todo, 1):
        dest = os.path.join(CACHE, key.replace("/", "_"))
        code = fetch(BASE + "/" + key, dest=dest, timeout=600)
        if code != "200":
            failed.append(f"{key}: http {code}")
            try:
                os.remove(dest)
            except OSError:
                pass
        if i % 20 == 0:
            log(f"  unduh {i}/{len(todo)}")

    log("ekstrak ...")
    proc = subprocess.run([sys.executable, EXTRACT, "--exact", *todo], cwd=ROOT,
                          stdout=sys.stderr, stderr=sys.stderr)
    if proc.returncode != 0:
        print(json.dumps({"ok": False, "error": f"extract-peachhan.py keluar {proc.returncode}"}))
        return 0

    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"version": ver.get("version"), "applied_at": int(time.time()),
                   "hashes": {k: meta[k].get("hash") for k in keys},
                   "empty": [k for k in keys if not has_folder(k)]}, f, indent=1)
    print(json.dumps({
        "ok": True,
        "game": "peachhan",
        "version": ver.get("version"),
        "changed_count": len(todo),
        "failed": failed[:10],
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
