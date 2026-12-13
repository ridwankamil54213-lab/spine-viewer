#!/usr/bin/env python3
"""Live updater untuk LAST ORIGIN R+ (LAOTW / ERO LABS).

Sumber: CDN publik UnityFS 6000.0.58f2 (tanpa login, tanpa enkripsi):
    1. https://laotw-cdn.pmang.jp/config/tw/config.json  -> daftar versi klien
    2. POST https://whg2w.oqeab.com/serverlist           -> BundleAddress live
    3. <BundleAddress>/assetVersion.json                 -> daftar 2dmodel_* + crc
    4. Ekstrak semua bundle 2dmodel_* / 2dmode_* yang berisi Native Spine
       (.atlas + .json/.skel + Texture2D -> PNG) ke assets/lastorigin/.

Usage:
    /srv/venv-spine/bin/python tools/lastorigin/update.py --check
    /srv/venv-spine/bin/python tools/lastorigin/update.py --apply [--workers 8] [--limit N]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import struct
import sys
import time
import urllib.request
from pathlib import Path

import UnityPy

UnityPy.config.FALLBACK_UNITY_VERSION = "6000.0.58f2"

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "assets" / "lastorigin"
STATE_FILE = ROOT / "data" / "lastorigin-state.json"

CONFIG_URL = "https://laotw-cdn.pmang.jp/config/tw/config.json"
SERVERLIST_URL = "https://whg2w.oqeab.com/serverlist"
UA = "UnityPlayer/6000.0.58f2"


def http_get(url: str, timeout: int = 90, retries: int = 3) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            time.sleep(0.7 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def resolve_bundle_address() -> tuple[str, str]:
    versions = ["1.5.4", "1.5.5"]
    try:
        cfg = json.loads(http_get(CONFIG_URL, timeout=20))
        cand = [str(x.get("version")) for x in (cfg.get("select_server") or []) if x.get("version")]
        if cand:
            # Coba versi dari daftar (terlama->terbaru atau terbaru->terlama)
            versions = list(dict.fromkeys(cand + list(reversed(cand)) + versions))
    except Exception:
        pass

    for ver in versions:
        body = json.dumps({
            "Platform": 1,
            "MarketType": 1,
            "ClientVersionCode": ver,
            "PatchType": "LIVE",
        }).encode("utf-8")
        try:
            req = urllib.request.Request(
                SERVERLIST_URL,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": UA},
            )
            res = json.loads(urllib.request.urlopen(req, timeout=20).read())
            ba = str(res.get("BundleAddress") or "").strip().rstrip("/")
            if ba and ba.startswith("http") and ba != "Not_found_address.":
                return ver, ba
        except Exception:
            pass
    raise RuntimeError("Gagal mendapatkan BundleAddress live dari serverlist")


def fetch_manifest(base_url: str) -> tuple[str, list[dict]]:
    j = json.loads(http_get(f"{base_url}/assetVersion.json", timeout=60))
    ver_str = str(j.get("version") or "")
    lst = j.get("list") or []
    entries = [
        x for x in lst
        if isinstance(x, dict) and str(x.get("fileName") or "").startswith(("2dmodel_", "2dmode_"))
    ]
    entries.sort(key=lambda x: x["fileName"])
    return ver_str, entries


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


def sanitize(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")


def slug_for_bundle(fn: str) -> str:
    s = re.sub(r"^2dmodel?_", "", fn)
    return sanitize(s)


def extract_bundle(base_url: str, entry: dict) -> tuple[str, list[str], str]:
    fn = entry["fileName"]
    raw = http_get(f"{base_url}/{fn}", timeout=120)
    env = UnityPy.load(raw)

    atlases: dict[str, bytes] = {}
    skels: dict[str, tuple[str, bytes]] = {}
    texs: dict[str, object] = {}

    for obj in env.objects:
        t = obj.type.name
        try:
            if t == "TextAsset":
                nm, body = parse_text_asset(obj.get_raw_data())
                if not nm or not body:
                    continue
                low = nm.lower()
                if low.endswith(".atlas") or low.endswith(".atlas.txt"):
                    stem = re.sub(r"\.atlas(\.txt)?$", "", nm, flags=re.I)
                    atlases[stem] = body
                elif low.endswith(".skel") or low.endswith(".skel.bytes"):
                    stem = re.sub(r"\.skel(\.bytes)?$", "", nm, flags=re.I)
                    skels[stem] = (".skel", body)
                elif body.lstrip()[:1] == b"{" and b'"skeleton"' in body[:512]:
                    stem = re.sub(r"\.json$", "", nm, flags=re.I)
                    skels[stem] = (".json", body)
                elif len(body) > 32 and (b"3.8." in body[:64] or b"4.0." in body[:64] or b"4.1." in body[:64] or b"4.2." in body[:64]):
                    skels[nm] = (".skel", body)
            elif t == "Texture2D":
                r = obj.read()
                texs[r.m_Name] = r
        except Exception:
            pass

    if not atlases or not skels:
        return fn, [], ""

    tex_lower = {k.lower(): v for k, v in texs.items()}
    base_slug = slug_for_bundle(fn)
    written: list[str] = []

    for idx, (stem, (ext, skel_bytes)) in enumerate(skels.items()):
        at_bytes = atlases.get(stem)
        if not at_bytes:
            # cocokkan case-insensitive atau satu-satunya atlas
            at_bytes = next((v for k, v in atlases.items() if k.lower() == stem.lower()), None)
            if not at_bytes and len(atlases) == 1:
                at_bytes = next(iter(atlases.values()))
        if not at_bytes:
            continue
        at_text = at_bytes.decode("utf-8", "replace")
        pages = atlas_pages(at_text)
        if not pages:
            continue

        mid = base_slug if len(skels) == 1 else sanitize(f"{base_slug}_{idx + 1}")
        dest = OUT / mid
        dest.mkdir(parents=True, exist_ok=True)
        saved_tex = 0
        for page in pages:
            tstem = os.path.splitext(page)[0]
            r = texs.get(tstem) or texs.get(page) or tex_lower.get(tstem.lower())
            if r is not None:
                img = r.image
                if img is not None:
                    img.convert("RGBA").save(dest / page, "PNG")
                    saved_tex += 1
        if saved_tex == 0:
            # bersihkan folder kosong
            try:
                dest.rmdir()
            except Exception:
                pass
            continue

        (dest / f"{mid}{ext}").write_bytes(skel_bytes)
        (dest / f"{mid}.atlas").write_text(at_text.lstrip("\r\n"), encoding="utf-8")
        written.append(mid)

    return fn, written, ""


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"client_ver": "", "asset_ver": "", "bundle_url": "", "bundles": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def models_on_disk() -> int:
    if not OUT.is_dir():
        return 0
    return sum(
        1
        for d in OUT.iterdir()
        if d.is_dir() and ((d / f"{d.name}.skel").is_file() or (d / f"{d.name}.json").is_file())
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    t0 = time.time()
    client_ver, base_url = resolve_bundle_address()
    asset_ver, entries = fetch_manifest(base_url)
    state = load_state()
    prev = state.get("bundles") or {}

    todo = []
    unchanged = 0
    for e in entries:
        fn = e["fileName"]
        sig = f"{e.get('crc')}:{e.get('size')}"
        old = prev.get(fn)
        if old and old.get("sig") == sig:
            unchanged += 1
        else:
            todo.append(e)

    if not a.apply:
        dl_mb = round(sum(int(e.get("size", 0)) for e in todo) / 1e6, 1)
        res = {
            "ok": True,
            "mode": "check",
            "client_ver": client_ver,
            "asset_ver": asset_ver,
            "changed": bool(todo),
            "bundles_total": len(entries),
            "new": len(todo),
            "unchanged": unchanged,
            "download_mb": dl_mb,
            "models_on_disk": models_on_disk(),
            "seconds": round(time.time() - t0, 1),
        }
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 0

    OUT.mkdir(parents=True, exist_ok=True)
    run_list = todo[: a.limit] if a.limit else todo
    print(f"[lastorigin] ver={client_ver} bundles={len(entries)} proses={len(run_list)}", flush=True)

    bmap = state.setdefault("bundles", {})
    errors: list[str] = []
    new_ids: list[str] = []
    done = spine_bundles = static_bundles = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        futs = {pool.submit(extract_bundle, base_url, e): e for e in run_list}
        for fut in concurrent.futures.as_completed(futs):
            e = futs[fut]
            fn = e["fileName"]
            sig = f"{e.get('crc')}:{e.get('size')}"
            done += 1
            try:
                _, written, err = fut.result()
                if err:
                    errors.append(f"{fn}: {err}")
                else:
                    if written:
                        spine_bundles += 1
                        new_ids.extend(f"lastorigin/{m}" for m in written)
                    else:
                        static_bundles += 1
                    bmap[fn] = {"sig": sig, "models": len(written), "at": int(time.time())}
            except Exception as exc:
                errors.append(f"{fn}: {exc}")
            if done % 100 == 0 or done == len(run_list):
                state["client_ver"] = client_ver
                state["asset_ver"] = asset_ver
                state["bundle_url"] = base_url
                state["updated_at"] = int(time.time())
                save_state(state)
                print(
                    f"  [{done}/{len(run_list)}] spine={spine_bundles} static={static_bundles} err={len(errors)} ({time.time()-t0:.0f}s)",
                    flush=True,
                )

    state["client_ver"] = client_ver
    state["asset_ver"] = asset_ver
    state["bundle_url"] = base_url
    state["updated_at"] = int(time.time())
    save_state(state)

    res = {
        "ok": len(errors) == 0 or len(new_ids) > 0,
        "mode": "apply",
        "client_ver": client_ver,
        "asset_ver": asset_ver,
        "bundles_processed": done,
        "spine_bundles": spine_bundles,
        "static_skipped": static_bundles,
        "models_added": len(new_ids),
        "models_on_disk": models_on_disk(),
        "failed": len(errors),
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
