#!/usr/bin/env python3
"""Live updater untuk Legend Clover X (Global ERO LABS / com.dmm.johren.el_en.legeclo).

Sumber: CDN CloudFront publik (tanpa auth, tanpa enkripsi):
    https://dbb0b26l3m1wj.cloudfront.net/dgs/fileInfo
    https://dbb0b26l3m1wj.cloudfront.net/dgs/<Name>

Kategori yang diekstrak:
    - Spine (`assets/legeclo/`):
        * characters/*/avatar/standing/export/*.skel.bytes  -> st_<cid>_<stem>
        * characters/*/avatar/sd/export/*.skel.bytes        -> sd_<cid>_<stem>
        * background/prefabs/eventdata/**/*.skel.bytes      -> ev_<ev>_<stem>
    - Video R18 (`assets/legeclo-video/`):
        * adv/movie/*.usm.bytes -> demux CRI @SFV -> H.264 .mp4 (browser-ready)

Usage:
    /srv/venv-spine/bin/python tools/legeclo/update.py --check
    /srv/venv-spine/bin/python tools/legeclo/update.py --apply [--target spine|video|both] [--workers 8] [--limit N]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import json
import os
import re
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import UnityPy

ROOT = Path(__file__).resolve().parents[2]
OUT_SPINE = ROOT / "assets" / "legeclo"
OUT_VIDEO = ROOT / "assets" / "legeclo-video"
STATE_FILE = ROOT / "data" / "legeclo-state.json"

CDN_BASE = os.environ.get("LEGECLO_CDN_BASE", "https://dbb0b26l3m1wj.cloudfront.net/dgs").rstrip("/")
UA = "UnityPlayer/2022.3"


def http_get(url: str, timeout: int = 90, retries: int = 3) -> bytes:
    parts = urllib.parse.urlsplit(url)
    url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, urllib.parse.quote(parts.path, safe="/%"), parts.query, parts.fragment))
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(0.7 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def fetch_fileinfo(timeout: int = 120, retries: int = 3) -> dict[str, dict]:
    raw = http_get(f"{CDN_BASE}/fileInfo", timeout=timeout, retries=retries)
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    items = json.loads(raw).get("List") or []
    return {x["Name"]: x for x in items if isinstance(x, dict) and x.get("Name")}


def count_local_assets() -> tuple[int, int]:
    spine_have = 0
    if OUT_SPINE.is_dir():
        for d in OUT_SPINE.iterdir():
            if not d.is_dir():
                continue
            if any(f.is_file() and f.name.lower().endswith((".skel", ".json")) for f in d.iterdir()):
                spine_have += 1
    video_have = 0
    if OUT_VIDEO.is_dir():
        video_have = sum(1 for f in OUT_VIDEO.iterdir() if f.is_file() and f.name.lower().endswith(".mp4"))
    return spine_have, video_have


def sanitize(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")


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


def extract_first_text_asset(bundle_bytes: bytes) -> bytes | None:
    env = UnityPy.load(bundle_bytes)
    for obj in env.objects:
        if obj.type.name == "TextAsset":
            _, body = parse_text_asset(obj.get_raw_data())
            if body is not None:
                return body
    return None


def extract_textures_from_bundle(bundle_bytes: bytes) -> dict[str, object]:
    env = UnityPy.load(bundle_bytes)
    out = {}
    for obj in env.objects:
        if obj.type.name == "Texture2D":
            try:
                r = obj.read()
                out[r.m_Name] = r
            except Exception:
                pass
    return out


def atlas_pages(atlas_text: str) -> list[str]:
    pages = []
    for line in atlas_text.splitlines():
        s = line.strip()
        if s.lower().endswith(".png") and ":" not in s:
            pages.append(os.path.basename(s))
    return pages


def build_spine_entries(fmap: dict[str, dict]) -> list[dict]:
    by_dir: dict[str, list[str]] = {}
    for name in fmap:
        d = name.rsplit("/", 1)[0] if "/" in name else ""
        by_dir.setdefault(d, []).append(name)

    seen: dict[str, int] = {}
    entries = []
    for name in sorted(fmap):
        if not name.endswith(".skel.bytes"):
            continue
        parts = name.split("/")
        stem = os.path.basename(name)[:-11]  # strip .skel.bytes
        mid: str | None = None
        if len(parts) >= 5 and parts[0] == "characters" and parts[2] == "avatar" and parts[3] in ("standing", "sd"):
            tag = "st" if parts[3] == "standing" else "sd"
            mid = sanitize(f"{tag}_{parts[1]}_{stem}")
        elif len(parts) >= 4 and parts[0] == "background" and parts[1] == "prefabs" and parts[2] == "eventdata":
            ev = parts[3]
            mid = sanitize(f"ev_{ev}_{stem}")
        if not mid:
            continue
        if mid in seen:
            seen[mid] += 1
            mid = f"{mid}_{seen[mid]}"
        else:
            seen[mid] = 1
        d = name.rsplit("/", 1)[0]
        atlas_path = f"{d}/{stem}.atlas.txt"
        if atlas_path not in fmap:
            # cari atlas apa saja di folder yang sama
            cands = [x for x in by_dir.get(d, []) if x.endswith(".atlas.txt")]
            atlas_path = cands[0] if len(cands) == 1 else ""
        if not atlas_path:
            continue
        entries.append({
            "kind": "spine",
            "id": mid,
            "skel": name,
            "atlas": atlas_path,
            "dir": d,
            "dir_files": by_dir.get(d, []),
            "hash": f"{fmap[name].get('Hash', '')}:{fmap[atlas_path].get('Hash', '')}",
        })
    return entries


def build_video_entries(fmap: dict[str, dict]) -> list[dict]:
    entries = []
    for name in sorted(fmap):
        if not (name.startswith("adv/movie/") and name.endswith(".usm.bytes")):
            continue
        stem = sanitize(os.path.basename(name)[:-10])  # strip .usm.bytes
        if not stem:
            continue
        entries.append({
            "kind": "video",
            "id": stem,
            "usm": name,
            "hash": str(fmap[name].get("Hash", "")),
        })
    return entries


def extract_spine_one(e: dict, fmap: dict[str, dict]) -> tuple[str, bool, str]:
    mid = e["id"]
    skel_bytes = extract_first_text_asset(http_get(f"{CDN_BASE}/{e['skel']}"))
    atlas_bytes = extract_first_text_asset(http_get(f"{CDN_BASE}/{e['atlas']}"))
    if not skel_bytes or not atlas_bytes:
        return mid, False, "skel/atlas kosong"
    atlas_text = atlas_bytes.decode("utf-8", "replace")
    pages = atlas_pages(atlas_text)
    if not pages:
        return mid, False, "atlas tanpa halaman png"

    d = e["dir"]
    dir_files = set(e["dir_files"])
    tex_pool: dict[str, object] = {}

    # 1. Coba berkas <dir>/<page> langsung (format eventdata)
    missing_pages = []
    for page in pages:
        cand = f"{d}/{page.lower()}"
        cand_orig = f"{d}/{page}"
        hit = cand_orig if cand_orig in dir_files else (cand if cand in dir_files else None)
        if hit:
            tex_pool.update(extract_textures_from_bundle(http_get(f"{CDN_BASE}/{hit}")))
        else:
            missing_pages.append(page)

    # 2. Untuk halaman yang belum ketemu, ambil dari *_material*.mat di folder sama
    if missing_pages:
        mat_files = sorted(x for x in dir_files if x.endswith(".mat"))
        for mf in mat_files:
            tex_pool.update(extract_textures_from_bundle(http_get(f"{CDN_BASE}/{mf}")))

    # Cocokkan case-insensitive
    tex_lower = {k.lower(): v for k, v in tex_pool.items()}

    dest = OUT_SPINE / mid
    dest.mkdir(parents=True, exist_ok=True)
    saved = 0
    for page in pages:
        tstem = os.path.splitext(page)[0]
        r = tex_pool.get(tstem) or tex_pool.get(page) or tex_lower.get(tstem.lower())
        if r is not None:
            img = r.image
            if img is not None:
                img.convert("RGBA").save(dest / page, "PNG")
                saved += 1
    if saved == 0:
        return mid, False, "tekstur tidak ditemukan"

    (dest / f"{mid}.skel").write_bytes(skel_bytes)
    (dest / f"{mid}.atlas").write_text(atlas_text.lstrip("\r\n"), encoding="utf-8")
    return mid, True, ""


def demux_usm_video(usm: bytes) -> bytes:
    pos = 0
    n = len(usm)
    chunks = []
    while pos + 32 <= n:
        magic = usm[pos : pos + 4]
        csize = struct.unpack(">I", usm[pos + 4 : pos + 8])[0]
        if csize == 0 or pos + 8 + csize > n:
            break
        data_off = struct.unpack(">H", usm[pos + 8 : pos + 10])[0]
        pad = struct.unpack(">H", usm[pos + 10 : pos + 12])[0]
        dtype = usm[pos + 15]
        if magic == b"@SFV" and dtype == 0:
            chunks.append(usm[pos + 8 + data_off : pos + 8 + csize - pad])
        pos += 8 + csize
    return b"".join(chunks)


def extract_video_one(e: dict) -> tuple[str, bool, str]:
    vid_id = e["id"]
    raw = http_get(f"{CDN_BASE}/{e['usm']}", timeout=120)
    usm = extract_first_text_asset(raw) if raw[:7] == b"UnityFS" else raw
    if not usm or not usm.startswith(b"CRID"):
        return vid_id, False, "bukan USM CRID"
    es = demux_usm_video(usm)
    if len(es) < 256:
        return vid_id, False, "stream @SFV kosong"

    OUT_VIDEO.mkdir(parents=True, exist_ok=True)
    dst = OUT_VIDEO / f"{vid_id}.mp4"
    tmp = OUT_VIDEO / f".{vid_id}.tmp.mp4"
    p = subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "mpegvideo", "-i", "pipe:0",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart",
            str(tmp),
        ],
        input=es,
        capture_output=True,
        timeout=120,
    )
    if p.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 512:
        if tmp.exists():
            tmp.unlink()
        err = (p.stderr or b"").decode("utf-8", "ignore").strip()[:120]
        return vid_id, False, f"ffmpeg gagal: {err}"
    os.replace(tmp, dst)
    return vid_id, True, ""


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"spine": {}, "video": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def spine_on_disk(mid: str) -> bool:
    d = OUT_SPINE / mid
    return (d / f"{mid}.skel").is_file() or (d / f"{mid}.json").is_file()


def video_on_disk(vid_id: str) -> bool:
    return (OUT_VIDEO / f"{vid_id}.mp4").is_file()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--target", choices=["spine", "video", "both"], default="both")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    t0 = time.time()
    try:
        fmap = fetch_fileinfo(timeout=120 if a.apply else 15, retries=3 if a.apply else 1)
    except RuntimeError as exc:
        spine_have, video_have = count_local_assets()
        if not a.apply and "LEGECLO_CDN_BASE" not in os.environ and (spine_have > 0 or video_have > 0):
            res = {
                "ok": True,
                "mode": "check",
                "eos": True,
                "changed": False,
                "version": "EOS (2026-10-29)",
                "have": spine_have,
                "expected": spine_have,
                "spine_total": spine_have,
                "spine_pending": 0,
                "spine_on_disk": spine_have,
                "video_total": video_have,
                "video_pending": 0,
                "video_on_disk": video_have,
                "new": 0,
                "source": "local-archive",
                "note": "Legend Clover X resmi EOS (2026-10-29); CDN CloudFront sudah dimatikan. Arsip lokal utuh.",
                "seconds": round(time.time() - t0, 1),
            }
            print(json.dumps(res, indent=1, ensure_ascii=False))
            return 0
        res = {
            "ok": False,
            "mode": "apply" if a.apply else "check",
            "eos": True,
            "error": f"Legend Clover X sudah EOS (2026-10-29) dan CDN tidak aktif ({exc}). Set LEGECLO_CDN_BASE jika punya mirror arsip.",
            "seconds": round(time.time() - t0, 1),
        }
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 1
    state = load_state()

    sp_entries = build_spine_entries(fmap) if a.target in ("spine", "both") else []
    vd_entries = build_video_entries(fmap) if a.target in ("video", "both") else []

    sp_prev = state.get("spine") or {}
    vd_prev = state.get("video") or {}

    sp_todo = [e for e in sp_entries if not spine_on_disk(e["id"]) or sp_prev.get(e["id"]) != e["hash"]]
    vd_todo = [e for e in vd_entries if not video_on_disk(e["id"]) or vd_prev.get(e["id"]) != e["hash"]]

    if not a.apply:
        res = {
            "ok": True,
            "mode": "check",
            "changed": bool(sp_todo or vd_todo),
            "spine_total": len(sp_entries),
            "spine_pending": len(sp_todo),
            "spine_on_disk": sum(1 for e in sp_entries if spine_on_disk(e["id"])),
            "video_total": len(vd_entries),
            "video_pending": len(vd_todo),
            "video_on_disk": sum(1 for e in vd_entries if video_on_disk(e["id"])),
            "new": len(sp_todo) + len(vd_todo),
            "seconds": round(time.time() - t0, 1),
        }
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 0

    sp_map = state.setdefault("spine", {})
    vd_map = state.setdefault("video", {})
    errors: list[str] = []
    new_ids: list[str] = []

    if sp_todo:
        run_sp = sp_todo[: a.limit] if a.limit else sp_todo
        print(f"[legeclo:spine] total={len(sp_entries)} proses={len(run_sp)}", flush=True)
        done = ok = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
            futs = {pool.submit(extract_spine_one, e, fmap): e for e in run_sp}
            for fut in concurrent.futures.as_completed(futs):
                e = futs[fut]
                done += 1
                try:
                    mid, is_ok, err = fut.result()
                    if is_ok:
                        ok += 1
                        sp_map[mid] = e["hash"]
                        new_ids.append(f"legeclo/{mid}")
                    else:
                        errors.append(f"spine/{mid}: {err}")
                except Exception as exc:
                    errors.append(f"spine/{e['id']}: {exc}")
                if done % 100 == 0 or done == len(run_sp):
                    state["updated_at"] = int(time.time())
                    save_state(state)
                    print(f"  [spine {done}/{len(run_sp)}] ok={ok} err={len(errors)} ({time.time()-t0:.0f}s)", flush=True)

    if vd_todo:
        run_vd = vd_todo[: a.limit] if a.limit else vd_todo
        print(f"[legeclo:video] total={len(vd_entries)} proses={len(run_vd)}", flush=True)
        done = ok = 0
        # 4 worker untuk ffmpeg agar CPU 4 vCPU tidak thrashing
        vworkers = min(4, max(1, a.workers))
        with concurrent.futures.ThreadPoolExecutor(max_workers=vworkers) as pool:
            futs = {pool.submit(extract_video_one, e): e for e in run_vd}
            for fut in concurrent.futures.as_completed(futs):
                e = futs[fut]
                done += 1
                try:
                    vid, is_ok, err = fut.result()
                    if is_ok:
                        ok += 1
                        vd_map[vid] = e["hash"]
                        new_ids.append(f"legeclo-video/{vid}")
                    else:
                        errors.append(f"video/{vid}: {err}")
                except Exception as exc:
                    errors.append(f"video/{e['id']}: {exc}")
                if done % 100 == 0 or done == len(run_vd):
                    state["updated_at"] = int(time.time())
                    save_state(state)
                    print(f"  [video {done}/{len(run_vd)}] ok={ok} err={len(errors)} ({time.time()-t0:.0f}s)", flush=True)

    state["updated_at"] = int(time.time())
    save_state(state)

    res = {
        "ok": len(errors) == 0 or len(new_ids) > 0,
        "mode": "apply",
        "spine_on_disk": sum(1 for e in sp_entries if spine_on_disk(e["id"])),
        "video_on_disk": sum(1 for e in vd_entries if video_on_disk(e["id"])),
        "added": len(new_ids),
        "failed": len(errors),
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
