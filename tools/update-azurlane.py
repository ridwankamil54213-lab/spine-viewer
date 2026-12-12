#!/usr/bin/env python3
"""Pembaru Azur Lane Spine Painting (azurlane) — LIVE CDN resmi Yostar JP.

Sumber  : CDN resmi Azur Lane JP (blhxstatic.yo-star.com), lewat gate TCP game
          (blhxjploginapi.azurlane.jp:80 via `azlassets`, sama seperti
          update-azurlane-l2d.py). Tidak lagi bergantung pada repo GitHub
          komunitas (ww-rm/azurlane_spinepainting).
          Dari hashfile `AZL` ($azhash$), ambil semua entri:
              spinepainting/<skin>_res,<ukuran>,<md5>
          Berkasnya diunduh dari <cdn>/android/resource/<md5> (UnityFS polos).
Layout  : assets/azurlane/<skin>/<stem>.skel (+ .atlas + halaman .png)
Nama    : memperkaya data/azurlane-names.json dari nagami.moe (jika dapat
          dijangkau) untuk skin baru yang belum punya entri nama.

Pemakaian:
  python tools/update-azurlane.py --self-check
  python tools/update-azurlane.py --check
  python tools/update-azurlane.py --apply [--workers 6] [--force]
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures as cf
import io
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.request

import UnityPy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")
DEST = os.path.join(ASSETS, "azurlane")
NAMES = os.path.join(ROOT, "data", "azurlane-names.json")
STATE_FILE = os.path.join(ROOT, "data", "azurlane-spine-state.json")

CLIENT = os.environ.get("AZL_SPINE_CLIENT", "JP")
UA = "Azurlane Asset Manager Bot"
NAGAMI_URLS = (
    "https://data.nagami.moe/spine/index.json",
    "https://r.jina.ai/https://data.nagami.moe/spine/index.json",
)
WORKERS = 6
TEXT_ASSET = 49
TEXTURE2D = 28


def _log(msg: str) -> None:
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"version": None, "hashes": {}}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def http_get(url: str, ua: str = UA, timeout: int = 60, tries: int = 4) -> bytes:
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(1.0 * (i + 1))
    raise RuntimeError(f"GET gagal {url}: {last}")


def fetch_remote_spinepaintings() -> tuple[str, str, dict[str, tuple[str, int]]]:
    """Return (azl_version, cdn_url, {skin_name: (md5, size)})."""
    try:
        from azlassets import config, downloader, protobuf
        from azlassets.classes import Client
        from azlassets.downloadmgr import try_parse_version_string
    except ImportError:
        raise SystemExit(
            "azlassets tidak terpasang. Jalankan: /srv/venv-spine/bin/pip install azlassets"
        )

    cc = config.load_client_config(Client[CLIENT])
    _log(f"gate {cc.gateip}:{cc.gateport} · cdn {cc.cdnurl}")
    vr = protobuf.get_version_response(cc.gateip, cc.gateport)
    if not vr:
        raise SystemExit("gate tidak menjawab permintaan versi")

    azl = None
    for v in vr.pb.version:
        if not v.startswith("$"):
            continue
        r = try_parse_version_string(v.strip(), True)
        if r and r.version_type.name == "AZL":
            azl = r
            break
    if azl is None:
        raise SystemExit("gate tidak mengirim versi AZL")

    _log(f"versi AZL terbaru: {azl.version}")

    async def _get() -> str | None:
        async with downloader.AzurlaneAsyncDownloader(cc.cdnurl, useragent=UA) as dl:
            return await dl.download_hashes(azl)

    txt = asyncio.run(_get())
    if not txt:
        raise SystemExit("hashfile AZL tidak bisa diunduh")

    remote: dict[str, tuple[str, int]] = {}
    for line in txt.splitlines():
        parts = line.strip().split(",")
        if len(parts) != 3:
            continue
        path, size, md5 = parts
        if not path.startswith("spinepainting/") or not path.endswith("_res"):
            continue
        skin = path.split("/", 1)[1][:-4]  # buang "spinepainting/" dan "_res"
        if skin:
            remote[skin] = (md5.strip(), int(size))
    return str(azl.version), cc.cdnurl.rstrip("/"), remote


def skin_installed(skin: str) -> bool:
    d = os.path.join(DEST, skin)
    if not os.path.isdir(d):
        return False
    has_skel = False
    has_atlas = False
    has_img = False
    for fn in os.listdir(d):
        lo = fn.lower()
        if lo.endswith((".skel", ".json")):
            has_skel = True
        elif lo.endswith(".atlas"):
            has_atlas = True
        elif lo.endswith((".png", ".webp", ".jpg")):
            has_img = True
    return has_skel and has_atlas and has_img


def type_id(obj) -> int:
    t = obj.type
    try:
        v = getattr(t, "value", t)
        if isinstance(v, int):
            return v
        s = str(v)
        return int(s) if s.isdigit() else -1
    except Exception:
        return -1


def safe(name: str) -> str:
    return os.path.basename(str(name)).replace("\\", "/").split("/")[-1].strip()


def parse_text_asset(raw: bytes):
    try:
        n = struct.unpack("<i", raw[0:4])[0]
        if not (0 < n < 512):
            return None, None
        name = raw[4 : 4 + n].decode("utf-8", "replace")
        pos = 4 + n
        pos += (4 - (pos % 4)) % 4
        size = struct.unpack("<i", raw[pos : pos + 4])[0]
        if not (0 <= size <= len(raw) - pos - 4):
            return name, None
        return name, raw[pos + 4 : pos + 4 + size]
    except Exception:
        return None, None


def atlas_pages(blob: bytes) -> list[str]:
    out = []
    for line in blob.decode("utf-8", "replace").splitlines():
        if not line.strip() or line.startswith((" ", "\t")):
            continue
        s = line.strip()
        if s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            out.append(s)
    return out


def extract_skin(skin: str, md5: str, cdn_url: str) -> tuple[str, int]:
    url = f"{cdn_url}/android/resource/{md5}"
    raw = http_get(url, timeout=90)
    env = UnityPy.load(io.BytesIO(raw))
    if len(env.objects) == 0:
        raise RuntimeError("UnityPy 0 objek")

    texts: dict[str, bytes] = {}
    tex_by_name: dict[str, object] = {}

    for obj in env.objects:
        kind = type_id(obj)
        if kind == TEXT_ASSET:
            name, data = parse_text_asset(obj.get_raw_data())
            if not name or not data:
                continue
            nm = safe(name)
            lo = nm.lower()
            if lo.endswith((".skel", ".skel.bytes", ".atlas", ".atlas.txt", ".json")):
                # Normalisasi .skel.bytes -> .skel, .atlas.txt -> .atlas
                if lo.endswith(".skel.bytes"):
                    nm = nm[:-6]
                elif lo.endswith(".atlas.txt"):
                    nm = nm[:-4]
                if nm not in texts or len(data) > len(texts[nm]):
                    texts[nm] = data
        elif kind == TEXTURE2D:
            try:
                d = obj.read_typetree()
                nm = safe(str((d or {}).get("m_Name", "")))
                if nm:
                    tex_by_name[nm.lower()] = obj
            except Exception:
                continue

    skels = [n for n in texts if n.lower().endswith((".skel", ".json"))]
    atlases = [n for n in texts if n.lower().endswith(".atlas")]
    if not skels or not atlases:
        raise RuntimeError(f"tidak ada skel/atlas (texts={list(texts.keys())})")

    dest = os.path.join(DEST, skin)
    os.makedirs(dest, exist_ok=True)

    for nm in skels:
        with open(os.path.join(dest, nm), "wb") as f:
            f.write(texts[nm])

    want_pages: dict[str, str] = {}
    for nm in atlases:
        with open(os.path.join(dest, nm), "wb") as f:
            f.write(texts[nm])
        for pg in atlas_pages(texts[nm]):
            want_pages[safe(pg).lower()] = safe(pg)

    saved_imgs = 0
    for _k, pg in want_pages.items():
        stem = pg.rsplit(".", 1)[0].lower() if "." in pg else pg.lower()
        tobj = tex_by_name.get(pg.lower()) or tex_by_name.get(stem)
        if not tobj:
            continue
        img = tobj.read().image
        img.save(os.path.join(dest, pg), "PNG", compress_level=1)
        saved_imgs += 1

    if saved_imgs == 0:
        raise RuntimeError("0 halaman tekstur tersimpan")
    return skin, len(skels)


def enrich_names(new_skins: list[str]) -> int:
    if not new_skins:
        return 0
    try:
        with open(NAMES, "r", encoding="utf-8") as f:
            names = json.load(f)
    except Exception:
        names = {}

    need = [s for s in new_skins if s not in names]
    if not need:
        return 0

    nagami = {}
    for u in NAGAMI_URLS:
        try:
            raw = http_get(u, ua="spine-viewer-azurlane-updater/2.0", timeout=20, tries=2).decode("utf-8", "replace")
            i = raw.find("{")
            if i >= 0:
                nagami = json.loads(raw[i:])
                break
        except Exception:
            continue

    added = 0
    for s in need:
        rec = nagami.get(s)
        if isinstance(rec, dict) and (rec.get("shipName") or rec.get("skinName")):
            names[s] = {
                "shipName": rec.get("shipName", ""),
                "skinName": rec.get("skinName", ""),
            }
            added += 1

    if added:
        os.makedirs(os.path.dirname(NAMES), exist_ok=True)
        tmp = NAMES + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(names, f, ensure_ascii=False, indent=2)
        os.replace(tmp, NAMES)
    return added


def compute_diff(remote: dict[str, tuple[str, int]], state: dict, force: bool) -> tuple[list[str], list[str], int]:
    prev_hashes = state.get("hashes") or {}
    to_new = []
    to_upd = []
    installed = 0
    for skin, (md5, _sz) in sorted(remote.items()):
        on_disk = skin_installed(skin)
        if on_disk:
            installed += 1
        if force:
            to_upd.append(skin)
            continue
        if not on_disk:
            to_new.append(skin)
        elif skin in prev_hashes and prev_hashes[skin] != md5:
            to_upd.append(skin)
    return to_new, to_upd, installed


def cmd_self_check() -> int:
    ver, cdn, remote = fetch_remote_spinepaintings()
    print(json.dumps({
        "ok": True,
        "game": "azurlane",
        "version": ver,
        "cdn": cdn,
        "total": len(remote),
    }, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    ver, _cdn, remote = fetch_remote_spinepaintings()
    state = load_state()
    to_new, to_upd, installed = compute_diff(remote, state, force=False)
    _log(f"server {len(remote)} spinepainting · terpasang {installed} · baru {len(to_new)} · berubah {len(to_upd)}")
    for s in to_new[:20]:
        _log(f"  BARU    {s}")
    for s in to_upd[:20]:
        _log(f"  BERUBAH {s}")
    out = {
        "ok": True,
        "game": "azurlane",
        "version": ver,
        "previous": state.get("version"),
        "changed": bool(to_new or to_upd),
        "total": len(remote),
        "installed": installed,
        "new": len(to_new),
        "changedFiles": len(to_upd),
        "ids": (to_new + to_upd)[:200],
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def cmd_apply(workers: int, force: bool) -> int:
    ver, cdn, remote = fetch_remote_spinepaintings()
    state = load_state()
    to_new, to_upd, installed = compute_diff(remote, state, force=force)
    pending = to_new + to_upd
    hashes = dict(state.get("hashes") or {})

    # Seed hashes for already-installed skins that weren't in state yet
    for skin, (md5, _sz) in remote.items():
        if skin not in pending and skin_installed(skin):
            hashes[skin] = md5

    _log(f"Azur Lane Spine Painting v{ver}: {len(pending)}/{len(remote)} untuk diunduh (baru {len(to_new)}, berubah {len(to_upd)})")

    done_ids: list[str] = []
    errors: list[str] = []
    if pending:
        done = 0
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(extract_skin, s, remote[s][0], cdn): s for s in pending}
            for fut in cf.as_completed(futs):
                s = futs[fut]
                done += 1
                try:
                    skin, _n = fut.result()
                    hashes[skin] = remote[skin][0]
                    done_ids.append(skin)
                    _log(f"  [{done}/{len(pending)}] OK {skin}")
                except Exception as e:
                    errors.append(f"{s}: {e}")
                    _log(f"  [{done}/{len(pending)}] GAGAL {s}: {e}")

    names_added = enrich_names(done_ids)
    if not errors:
        state["version"] = ver
    state["hashes"] = hashes
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "azurlane",
        "version": ver,
        "total": len(remote),
        "installed": installed + len([s for s in to_new if s in done_ids]),
        "new": len(done_ids),
        "new_ids": [f"azurlane/{s}" for s in done_ids],
        "names_added": names_added,
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Azur Lane Spine Painting live updater (official JP CDN)")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check()
    if args.check:
        return cmd_check()
    if args.apply:
        return cmd_apply(workers=args.workers, force=args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
