#!/usr/bin/env python3
"""Ambil model Spine 4.2 群姬逐鹿 (youdianse.com/game/detail/806).

Sumber: server aset game apa adanya. Daftar path diambil dari `allfiles.txt`
yang cuma ada di dalam APK (server menolak 403 untuk daftar, tapi berkas
individual terbuka). Semua yang diambil ada di `/res/spine42/`:

  hero/<id>/<id>.{skel,atlas,png}        -> assets/qunjizhulu/<id>/
  skill/<stem>.{json,skel,atlas,png}     -> assets/qunjizhulu/skill-<stem>/
  effect/<nama>/action.{skel,atlas,png}  -> assets/qunjizhulu/effect-<nama>/

Folder `/res/spine/*` sengaja dilewati: isinya `LAYAANIMATION:03 DragonBone`,
bukan Spine, jadi pixi-spine tidak bisa membukanya.

Nama hero datang dari backend game (butuh login game), jadi label = id; kalau
nanti ada tabel nama, cukup isi `data/qunjizhulu-names.json`.

allfiles.txt didapat sekali dengan mengekstrak APK (lihat
/srv/spine-assets/qunjizhulu-update/): `assets/cache/.../allfiles.txt`.
"""
import concurrent.futures as cf
import json
import os
import sys
import urllib.request
from pathlib import Path

BASE = "https://xn--xcr7i593ag60ahsk7zi.com/msg"
PREFIX = "/res/spine42/"
ROOT = Path(__file__).resolve().parents[2]
DEST = ROOT / "assets" / "qunjizhulu"
MANIFEST = Path(os.environ.get("QUNJIZHULU_MANIFEST",
                               "/srv/spine-assets/qunjizhulu-update/allfiles.txt"))
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"}


def get(url: str, timeout: int = 120) -> bytes:
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout).read()


def target(rel: str) -> Path:
    """Path server -> folder model lokal (lihat docstring)."""
    parts = rel[len(PREFIX):].split("/")
    if parts[0] == "hero":
        return DEST / parts[1] / parts[2]
    if parts[0] == "skill":
        return DEST / ("skill-" + parts[1].rsplit(".", 1)[0]) / parts[1]
    return DEST / (parts[0] + "-" + parts[1]) / parts[2]


def main() -> int:
    files = [l.strip() for l in MANIFEST.read_text(encoding="utf-8").splitlines() if l.strip()]
    wanted = [f for f in files if f.startswith(PREFIX)]
    folders = sorted({target(f).parent for f in wanted})
    print(f"{len(folders)} model, {len(wanted)} file", file=sys.stderr)

    def one(rel: str) -> str:
        dst = target(rel)
        if dst.exists() and dst.stat().st_size:
            return "skip"
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = get(BASE + rel)
        tmp = dst.with_suffix(dst.suffix + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, dst)
        return "ok"

    with cf.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(one, wanted))
    print(f"unduh {results.count('ok')}, skip {results.count('skip')} dari {len(wanted)} file",
          file=sys.stderr)
    # Tanpa thumbnail: tekstur Spine 4.2 berupa lembar atlas (potongan badan),
    # bukan satu karakter utuh — game Spine lain (mengqi, ivntight) juga kosong.
    print(json.dumps({"models": len(folders), "files": len(wanted)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
