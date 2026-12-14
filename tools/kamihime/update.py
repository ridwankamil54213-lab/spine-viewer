#!/usr/bin/env python3
"""Live updater untuk Kamihime PROJECT R (jp.co.dmm.dmmlabo.kamipror_for_a).

Mengunduh aset Spine full-body publik (tanpa login) dari CDN Blowfish ECB:
    - concierge (conc/concierge_XXXX) — Spine 4.2.43
    - vig       (vig/vig_XXXX)        — Spine 3.6.53 & 4.2.43
    - device    (device/device_XXXX)  — Spine 3.6.53 interaktif

Penggunaan:
    /srv/venv-spine/bin/python tools/kamihime/update.py --check
    /srv/venv-spine/bin/python tools/kamihime/update.py --apply [--limit N] [--workers 8]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from Crypto.Cipher import Blowfish
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "assets" / "kamihime"
THUMBS_DIR = ROOT / "public" / "thumbs" / "kamihime"
STATE_FILE = ROOT / "data" / "kamihime-state.json"

BATTLE_ROOT = "https://static-r.kamihimeproject.net/battle-resources/pc/normal"
IMG_ROOT = "https://static-r.kamihimeproject.net/resources/pc/normal"
BF_KEY = b"bLoWfIsH"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

CATEGORIES = (
    {
        "kind": "concierge",
        "folder_fmt": "conc/concierge_{:04d}",
        "remote_stem_fmt": "concierge_{:04d}",
        "mid_fmt": "concierge_{:04d}",
        "stop_miss": 15,
    },
    {
        "kind": "vig",
        "folder_fmt": "vig/vig_{:04d}",
        "remote_stem_fmt": "vig_{:04d}",
        "mid_fmt": "vig_{:04d}",
        "stop_miss": 20,
    },
    {
        "kind": "device",
        "folder_fmt": "device/device_{:04d}",
        "remote_stem_fmt": "device_touch_device",
        "mid_fmt": "device_{:04d}",
        "stop_miss": 10,
    },
)

PAGE_RE = re.compile(r"\.(png|webp|jpg|jpeg)$", re.I)


def bf_hex(s: str) -> str:
    data = s.encode("utf-8")
    pad = 8 - (len(data) & 7)
    data += bytes([pad]) * pad
    return Blowfish.new(BF_KEY, Blowfish.MODE_ECB).encrypt(data).hex()


def dirname_last6(t: str) -> str:
    r = t.rfind(".")
    stem = t[:r] if r > -1 else t
    return f"{stem[-6:-3]}/{stem[-3:]}/{t}"


def battle_url(folder: str, filename: str) -> str:
    return f"{BATTLE_ROOT}/{dirname_last6(bf_hex(folder))}/{filename}"


def img_url(stem: str, ext: str) -> str:
    return f"{IMG_ROOT}/{dirname_last6(bf_hex(stem) + '.' + ext)}"


def http_head(url: str, timeout: int = 12, retries: int = 3) -> dict[str, str] | None:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, method="HEAD", headers={"User-Agent": UA}
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return {k.lower(): v for k, v in r.headers.items()}
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return None
            last_err = e
        except Exception as e:
            last_err = e
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"HEAD {url} gagal: {last_err}")


def http_get(url: str, timeout: int = 45, retries: int = 3) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                raise
            last_err = e
        except Exception as e:
            last_err = e
        time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def parse_atlas_pages(atlas_text: str) -> list[str]:
    pages: list[str] = []
    for raw_line in atlas_text.splitlines():
        line = raw_line.strip()
        if line and PAGE_RE.search(line) and ":" not in line:
            pages.append(line)
    return pages


def model_on_disk(mid: str) -> bool:
    mdir = OUT / mid
    jfile = mdir / f"{mid}.json"
    afile = mdir / f"{mid}.atlas"
    if not (jfile.is_file() and jfile.stat().st_size > 0):
        return False
    if not (afile.is_file() and afile.stat().st_size > 0):
        return False
    try:
        pages = parse_atlas_pages(afile.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return False
    if not pages:
        return False
    for p in pages:
        pfile = mdir / Path(p).name
        if not (pfile.is_file() and pfile.stat().st_size > 0):
            return False
    return True


def thumb_on_disk(mid: str) -> bool:
    tfile = THUMBS_DIR / f"{mid}.webp"
    return tfile.is_file() and tfile.stat().st_size > 0


def known_max_for_kind(state: dict, kind: str) -> int:
    best = 0
    prefix = f"{kind}_"
    for mid in (state.get("models") or {}):
        if mid.startswith(prefix):
            tail = mid[len(prefix) :]
            if tail.isdigit():
                best = max(best, int(tail))
    return best


def discover_catalog(state: dict, workers: int = 8) -> list[dict]:
    entries: list[dict] = []
    batch_size = 16
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for cat in CATEGORIES:
            kind = cat["kind"]
            stop_miss = cat["stop_miss"]
            known_max = known_max_for_kind(state, kind)
            cur = 1
            consec_miss = 0
            while True:
                batch_ids = list(range(cur, cur + batch_size))
                fut_map = {}
                for cid in batch_ids:
                    folder = cat["folder_fmt"].format(cid)
                    remote_stem = cat["remote_stem_fmt"].format(cid)
                    url = battle_url(folder, f"{remote_stem}.json")
                    fut_map[cid] = pool.submit(http_head, url)

                done_scan = False
                for cid in batch_ids:
                    hdrs = fut_map[cid].result()
                    if hdrs is not None:
                        consec_miss = 0
                        etag = (hdrs.get("etag") or "").strip().strip('"')
                        clen = (hdrs.get("content-length") or "").strip()
                        lastmod = (hdrs.get("last-modified") or "").strip()
                        sig = f"{etag or lastmod}|{clen}"
                        entries.append(
                            {
                                "id": cid,
                                "kind": kind,
                                "folder": cat["folder_fmt"].format(cid),
                                "remote_stem": cat["remote_stem_fmt"].format(cid),
                                "mid": cat["mid_fmt"].format(cid),
                                "sig": sig,
                            }
                        )
                    else:
                        consec_miss += 1
                        if cid >= known_max and consec_miss >= stop_miss:
                            done_scan = True
                if done_scan:
                    break
                cur += batch_size
    return entries


def extract_one(entry: dict) -> tuple[str, bool, str | None]:
    mid = entry["mid"]
    folder = entry["folder"]
    remote_stem = entry["remote_stem"]

    json_bytes = http_get(battle_url(folder, f"{remote_stem}.json"))
    atlas_bytes = http_get(battle_url(folder, f"{remote_stem}.atlas"))

    skel = json.loads(json_bytes.decode("utf-8"))
    if not isinstance(skel, dict) or "skeleton" not in skel or "bones" not in skel:
        return mid, False, "bukan skeleton Spine yang valid"

    atlas_text = atlas_bytes.decode("utf-8", errors="replace")
    pages = parse_atlas_pages(atlas_text)
    if not pages:
        return mid, False, "atlas tidak mencantumkan halaman tekstur"

    page_blobs: list[tuple[str, bytes]] = []
    for p in pages:
        safe_name = Path(p).name
        blob = http_get(battle_url(folder, p))
        if not blob:
            return mid, False, f"tekstur kosong: {p}"
        page_blobs.append((safe_name, blob))

    stage = OUT / f".{mid}.stage"
    dest = OUT / mid
    backup = OUT / f".{mid}.old"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)
    try:
        (stage / f"{mid}.json").write_bytes(json_bytes)
        (stage / f"{mid}.atlas").write_bytes(atlas_bytes)
        for safe_name, blob in page_blobs:
            (stage / safe_name).write_bytes(blob)

        if backup.exists():
            shutil.rmtree(backup)
        if dest.exists():
            os.replace(dest, backup)
        try:
            os.replace(stage, dest)
        except Exception:
            if backup.exists() and not dest.exists():
                os.replace(backup, dest)
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)

    return mid, True, None


def _thumb_candidates(entry: dict) -> list[str]:
    cid = entry["id"]
    kind = entry["kind"]
    if kind == "concierge":
        return [
            img_url(f"corecard_concierge_{cid:04d}", "jpg"),
            img_url(f"concierge-thumbnail_concierge_{cid:04d}", "png"),
        ]
    if kind == "vig":
        return [
            img_url(f"mainquest2nd-list-vignette_resource_{cid:04d}", "jpg"),
            img_url(f"mainquest2nd-note-vignette_resource_{cid:04d}", "png"),
        ]
    return []


def _save_webp_fit(im: Image.Image, target: Path, max_dim: int = 320) -> None:
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
    resampling = getattr(Image, "Resampling", Image).LANCZOS
    im.thumbnail((max_dim, max_dim), resampling)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".webp.tmp")
    im.save(tmp, format="WEBP", quality=85)
    os.replace(tmp, target)


def ensure_thumb(entry: dict, force: bool = False) -> tuple[str, bool, str | None]:
    mid = entry["mid"]
    target = THUMBS_DIR / f"{mid}.webp"
    if not force and thumb_on_disk(mid):
        return mid, False, None

    for url in _thumb_candidates(entry):
        try:
            blob = http_get(url, timeout=20, retries=2)
            with Image.open(io.BytesIO(blob)) as im:
                _save_webp_fit(im.copy(), target)
            return mid, True, None
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                continue
        except Exception:
            continue

    # Fallback: preview crop dari halaman atlas pertama di disk
    mdir = OUT / mid
    afile = mdir / f"{mid}.atlas"
    if afile.is_file():
        pages = parse_atlas_pages(afile.read_text(encoding="utf-8", errors="replace"))
        for p in pages:
            pfile = mdir / Path(p).name
            if pfile.is_file():
                try:
                    with Image.open(pfile) as raw_im:
                        im = raw_im.convert("RGBA")
                        bbox = im.getbbox()
                        if bbox:
                            im = im.crop(bbox)
                        _save_webp_fit(im, target)
                    return mid, True, None
                except Exception as exc:
                    return mid, False, f"gagal buat thumb atlas: {exc}"
    return mid, False, "tanpa kandidat thumbnail"


def write_manifest(entries: list[dict]) -> None:
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, str] = {}
    all_mids = sorted(
        {
            p.name
            for p in OUT.iterdir()
            if p.is_dir() and not p.name.startswith(".") and model_on_disk(p.name)
        }
        if OUT.is_dir()
        else {e["mid"] for e in entries if model_on_disk(e["mid"])}
    )
    for mid in all_mids:
        if thumb_on_disk(mid):
            manifest[f"kamihime/{mid}"] = f"{mid}.webp"
    mfile = THUMBS_DIR / "_manifest.json"
    tmp = THUMBS_DIR / "_manifest.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, mfile)


def main() -> int:
    ap = argparse.ArgumentParser(description="Kamihime PROJECT R Spine updater")
    ap.add_argument("--check", action="store_true", help="cek pembaruan tanpa mengunduh")
    ap.add_argument("--apply", action="store_true", help="unduh/perbarui model & thumbnail")
    ap.add_argument("--limit", type=int, default=0, help="batasi jumlah model baru/ubah")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    t0 = time.time()
    state = load_state()
    models_map: dict[str, str] = state.get("models") or {}
    entries = discover_catalog(state, workers=args.workers)

    new_entries: list[dict] = []
    changed_entries: list[dict] = []
    unchanged = 0
    missing_thumbs: list[dict] = []

    for e in entries:
        mid = e["mid"]
        on_disk = model_on_disk(mid)
        prev_sig = models_map.get(mid)
        if not on_disk:
            new_entries.append(e)
        elif prev_sig != e["sig"]:
            changed_entries.append(e)
        else:
            unchanged += 1
            if not thumb_on_disk(mid):
                missing_thumbs.append(e)

    by_kind = {}
    for cat in CATEGORIES:
        k = cat["kind"]
        by_kind[k] = sum(1 for e in entries if e["kind"] == k)

    if not args.apply:
        res = {
            "ok": True,
            "mode": "check",
            "changed": bool(new_entries or changed_entries or missing_thumbs),
            "total": len(entries),
            "new": len(new_entries),
            "updated": len(changed_entries),
            "unchanged": unchanged,
            "missing_thumbs": len(missing_thumbs),
            "models_on_disk": sum(1 for e in entries if model_on_disk(e["mid"])),
            "by_kind": by_kind,
            "seconds": round(time.time() - t0, 1),
        }
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 0

    OUT.mkdir(parents=True, exist_ok=True)
    todo = new_entries + changed_entries
    if args.limit > 0:
        todo = todo[: args.limit]

    print(
        f"[kamihime] total={len(entries)} baru={len(new_entries)} "
        f"ubah={len(changed_entries)} proses={len(todo)}",
        flush=True,
    )

    ok_ids: list[str] = []
    errors: list[str] = []
    ok_set: set[str] = set()
    state_models = state.setdefault("models", {})

    if todo:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futs = {pool.submit(extract_one, e): e for e in todo}
            for fut in concurrent.futures.as_completed(futs):
                e = futs[fut]
                mid = e["mid"]
                try:
                    _, ok, err = fut.result()
                    if ok:
                        ok_ids.append(mid)
                        ok_set.add(mid)
                        state_models[mid] = e["sig"]
                    else:
                        errors.append(f"{mid}: {err}")
                except Exception as exc:
                    errors.append(f"{mid}: {exc}")

    # Pastikan thumbnail untuk semua model yang baru diekstrak atau belum punya thumb
    thumb_jobs: list[tuple[dict, bool]] = []
    for e in entries:
        mid = e["mid"]
        if mid in ok_set:
            thumb_jobs.append((e, True))
        elif model_on_disk(mid) and not thumb_on_disk(mid):
            thumb_jobs.append((e, False))

    thumbs_written = 0
    if thumb_jobs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futs = {pool.submit(ensure_thumb, e, force): e for e, force in thumb_jobs}
            for fut in concurrent.futures.as_completed(futs):
                e = futs[fut]
                try:
                    _, wrote, err = fut.result()
                    if wrote:
                        thumbs_written += 1
                    elif err:
                        errors.append(f"thumb {e['mid']}: {err}")
                except Exception as exc:
                    errors.append(f"thumb {e['mid']}: {exc}")

    write_manifest(entries)
    state["updated_at"] = int(time.time())
    save_state(state)

    on_disk_total = sum(1 for e in entries if model_on_disk(e["mid"]))
    res = {
        "ok": len(errors) == 0 or (len(ok_ids) > 0 and len(todo) > 0) or (not todo and thumbs_written > 0),
        "mode": "apply",
        "total": len(entries),
        "extracted": len(ok_ids),
        "thumbs_written": thumbs_written,
        "failed": len(errors),
        "models_on_disk": on_disk_total,
        "by_kind": by_kind,
        "new_ids": [f"kamihime/{mid}" for mid in sorted(ok_ids)],
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
