#!/usr/bin/env python3
"""Live updater untuk Koihime Taisen X (恋姫†大戦 X / jp.co.fanzagames.koihimetaisen_x).

Sumber: CDN Cocos Creator 3.x publik (tanpa auth):
    https://prod-cdn-dmm.koihimetaisen.com/androidR/remote/remoteAssets/cc.config.<ver>.json

Kategori Spine yang diekstrak:
    - characters/*/homeSpine/*      -> home_<char>[_<name>]
    - adv/spine/*                   -> adv_<scene>_<name>
    - characters/*/battleSpine*/*   -> battle_<char>_<name>
    - characters/*/battleSprite/*   -> battle_<char>_<name>
    - characters/*/sd*/*            -> sd_<char>[_<name>]

Tekstur ASTC didekode langsung ke PNG via texture2ddecoder + Pillow.

Usage:
    /srv/venv-spine/bin/python tools/koihimetaisen/update.py --check
    /srv/venv-spine/bin/python tools/koihimetaisen/update.py --apply [--limit N] [--workers 8]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import glob
import io
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from PIL import Image
import texture2ddecoder

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "assets" / "koihimetaisen"
STATE_FILE = ROOT / "data" / "koihimetaisen-state.json"

CDN_BASE = "https://prod-cdn-dmm.koihimetaisen.com/androidR/remote/remoteAssets"
DEFAULT_REMOTE_VER = "a2c81"
UA = "Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36"
B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def detect_remote_ver() -> str:
    env_v = os.environ.get("KOIHIME_REMOTE_VER", "").strip()
    if env_v:
        return env_v
    # Coba baca dari APK Redroid kalau tersedia agar ikut terupdate otomatis.
    for apk in sorted(glob.glob("/opt/redroid-data/app/*/jp.co.fanzagames.koihimetaisen_x*/base.apk")):
        try:
            with zipfile.ZipFile(apk) as z:
                for n in z.namelist():
                    if n.startswith("assets/src/settings.") and n.endswith(".json"):
                        s = json.loads(z.read(n))
                        v = (s.get("assets") or {}).get("bundleVers", {}).get("remoteAssets")
                        if v:
                            return str(v)
        except Exception:
            pass
    return DEFAULT_REMOTE_VER


def http_get(url: str, timeout: int = 60, retries: int = 3) -> bytes:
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
        time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def decode_uuid(u: str) -> str:
    if len(u) != 22:
        return u
    hx = u[:2]
    for i in range(2, 22, 2):
        lhs = B64.index(u[i])
        rhs = B64.index(u[i + 1])
        hx += f"{(lhs >> 2):x}{(((lhs & 3) << 2) | (rhs >> 4)):x}{(rhs & 15):x}"
    return f"{hx[:8]}-{hx[8:12]}-{hx[12:16]}-{hx[16:20]}-{hx[20:]}"


def sanitize(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")


def model_id_for(asset_path: str) -> str | None:
    parts = asset_path.split("/")
    if len(parts) >= 3 and parts[0] == "characters":
        ch = parts[1]
        sub = parts[2]
        rest = "_".join(parts[3:])
        if sub == "homeSpine":
            return sanitize(f"home_{ch}" if rest in ("", "home") else f"home_{ch}_{rest}")
        if sub.startswith(("battleSpine", "battleSprite")):
            tag = "battle" if sub in ("battleSpine", "battleSprite") else f"battle_{sub.split('-', 1)[-1]}"
            return sanitize(f"{tag}_{ch}_{rest}" if rest else f"{tag}_{ch}")
        if sub == "sd" or sub.startswith("sd-"):
            tag = "sd" if sub == "sd" else f"sd_{sub.split('-', 1)[-1]}"
            return sanitize(f"{tag}_{ch}" if rest in ("", "chara") else f"{tag}_{ch}_{rest}")
    elif len(parts) >= 3 and parts[0] == "adv" and parts[1] == "spine":
        return sanitize("adv_" + "_".join(parts[2:]))
    return None


def load_catalog(ver: str) -> tuple[dict, list[dict]]:
    cfg = json.loads(http_get(f"{CDN_BASE}/cc.config.{ver}.json", timeout=120))
    types = cfg["types"]
    skel_idx = types.index("sp.SkeletonData")
    uuids = cfg["uuids"]
    paths = cfg["paths"]
    vers_imp = dict(zip(cfg["versions"]["import"][0::2], cfg["versions"]["import"][1::2]))
    vers_nat = dict(zip(cfg["versions"]["native"][0::2], cfg["versions"]["native"][1::2]))
    uuid_to_idx = {u: i for i, u in enumerate(uuids)}

    seen_ids: dict[str, int] = {}
    entries = []
    for k, v in paths.items():
        if v[1] != skel_idx:
            continue
        asset_path = v[0]
        mid = model_id_for(asset_path)
        if not mid:
            continue
        if mid in seen_ids:
            seen_ids[mid] += 1
            mid = f"{mid}_{seen_ids[mid]}"
        else:
            seen_ids[mid] = 1
        idx = int(k)
        entries.append({
            "id": mid,
            "path": asset_path,
            "idx": idx,
            "uuid": decode_uuid(uuids[idx]),
            "imp_ver": vers_imp.get(idx, ""),
            "nat_ver": vers_nat.get(idx, ""),
        })
    entries.sort(key=lambda e: e["id"])
    meta = {
        "importBase": cfg.get("importBase", "import"),
        "nativeBase": cfg.get("nativeBase", "native"),
        "uuids": uuids,
        "uuid_to_idx": uuid_to_idx,
        "vers_imp": vers_imp,
        "vers_nat": vers_nat,
        "ext_map": cfg.get("extensionMap", {}),
    }
    return meta, entries


def decode_astc_to_png(raw: bytes) -> bytes:
    if len(raw) < 16 or raw[:4] != b"\x13\xab\xa1\\":
        raise ValueError("bukan berkas ASTC valid")
    bx, by = raw[4], raw[5]
    w = raw[7] | (raw[8] << 8) | (raw[9] << 16)
    h = raw[10] | (raw[11] << 8) | (raw[12] << 16)
    bgra = texture2ddecoder.decode_astc(raw[16:], w, h, bx, by)
    img = Image.frombytes("RGBA", (w, h), bgra, "raw", "BGRA")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def fetch_texture_png(u_short: str, meta: dict) -> bytes:
    idx = meta["uuid_to_idx"].get(u_short)
    if idx is None:
        raise FileNotFoundError(f"texture uuid tidak ditemukan: {u_short}")
    u = decode_uuid(u_short)
    nv = meta["vers_nat"].get(idx, "")
    nat_base = meta["nativeBase"]
    prefix = f"{CDN_BASE}/{nat_base}/{u[:2]}/{u}"
    suffix = f".{nv}" if nv else ""
    for ext in (".astc", ".png", ".webp", ".jpg"):
        try:
            raw = http_get(f"{prefix}{suffix}{ext}", timeout=60, retries=2)
            if ext == ".astc" or raw[:4] == b"\x13\xab\xa1\\":
                return decode_astc_to_png(raw)
            if ext == ".png" and raw[:8] == b"\x89PNG\r\n\x1a\n":
                return raw
            img = Image.open(io.BytesIO(raw)).convert("RGBA")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                continue
            raise
    raise FileNotFoundError(f"tekstur tidak ditemukan untuk {u}")


def extract_one(entry: dict, meta: dict) -> tuple[str, bool, str]:
    mid = entry["id"]
    u = entry["uuid"]
    iv = entry["imp_ver"]
    nv = entry["nat_ver"]
    imp_base = meta["importBase"]
    nat_base = meta["nativeBase"]
    imp_url = f"{CDN_BASE}/{imp_base}/{u[:2]}/{u}.{iv}.json" if iv else f"{CDN_BASE}/{imp_base}/{u[:2]}/{u}.json"
    j = json.loads(http_get(imp_url, timeout=60))

    # Cocos Creator 3.x serialized SkeletonData:
    # j[1] = dep uuids (textures), j[3][0][1] = field names, j[5][0] = [0, field0, field1, ...]
    dep_uuids = j[1] if isinstance(j[1], list) else []
    fields = j[3][0][1]
    vals = j[5][0][1:]
    obj = dict(zip(fields, vals))

    atlas_text = obj.get("_atlasText") or ""
    if not atlas_text.strip():
        return mid, False, "atlas kosong"

    tex_names = obj.get("textureNames") or []
    native_ext = obj.get("_native") or ""
    skel_json = obj.get("_skeletonJson")

    if native_ext:
        nat_url = f"{CDN_BASE}/{nat_base}/{u[:2]}/{u}.{nv}{native_ext}" if nv else f"{CDN_BASE}/{nat_base}/{u[:2]}/{u}{native_ext}"
        skel_bytes = http_get(nat_url, timeout=60)
        skel_out_ext = ".skel" if native_ext == ".bin" else native_ext
    elif skel_json is not None:
        skel_bytes = json.dumps(skel_json, separators=(",", ":")).encode("utf-8")
        skel_out_ext = ".json"
    else:
        return mid, False, "skeleton kosong"

    # Ambil halaman tekstur sesuai urutan dep_uuids <-> textureNames
    tex_blobs: list[tuple[str, bytes]] = []
    # Cocos menaruh index ke dep_uuids pada obj['textures'] atau langsung sejajar dep_uuids
    for i, dep in enumerate(dep_uuids):
        if not isinstance(dep, str):
            continue
        u_short = dep.split("@", 1)[0]
        tname = tex_names[i] if i < len(tex_names) else f"page_{i}.png"
        tname = os.path.basename(tname)
        png = fetch_texture_png(u_short, meta)
        tex_blobs.append((tname, png))

    if not tex_blobs:
        return mid, False, "tanpa tekstur"

    dest = OUT / mid
    dest.mkdir(parents=True, exist_ok=True)
    (dest / f"{mid}{skel_out_ext}").write_bytes(skel_bytes)
    (dest / f"{mid}.atlas").write_text(atlas_text.lstrip("\r\n"), encoding="utf-8")
    for tname, png in tex_blobs:
        (dest / tname).write_bytes(png)
    return mid, True, ""


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"remote_ver": "", "models": {}, "skipped": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def model_on_disk(mid: str) -> bool:
    d = OUT / mid
    return (d / f"{mid}.skel").is_file() or (d / f"{mid}.json").is_file()


def diff_entries(entries: list[dict], state: dict) -> tuple[list[dict], list[dict], int]:
    prev_models = state.get("models") or {}
    prev_skipped = state.get("skipped") or {}
    new, changed, same = [], [], 0
    for e in entries:
        mid = e["id"]
        sig = f"{e['imp_ver']}:{e['nat_ver']}"
        if prev_skipped.get(mid) == sig:
            same += 1
        elif not model_on_disk(mid):
            new.append(e)
        elif prev_models.get(mid) != sig:
            changed.append(e)
        else:
            same += 1
    return new, changed, same


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()

    t0 = time.time()
    ver = detect_remote_ver()
    state = load_state()
    meta, entries = load_catalog(ver)
    new, changed, same = diff_entries(entries, state)

    if not a.apply:
        res = {
            "ok": True,
            "mode": "check",
            "remote_ver": ver,
            "changed": bool(new or changed),
            "total": len(entries),
            "new": len(new),
            "updated": len(changed),
            "unchanged": same,
            "models_on_disk": sum(1 for e in entries if model_on_disk(e["id"])),
            "seconds": round(time.time() - t0, 1),
        }
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 0

    OUT.mkdir(parents=True, exist_ok=True)
    todo = new + changed
    if a.limit:
        todo = todo[: a.limit]

    print(f"[koihimetaisen] remote={ver} total={len(entries)} baru={len(new)} ubah={len(changed)} proses={len(todo)}", flush=True)
    ok_ids: list[str] = []
    errors: list[str] = []
    models_map = state.setdefault("models", {})
    skipped_map = state.setdefault("skipped", {})
    done = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        futs = {pool.submit(extract_one, e, meta): e for e in todo}
        for fut in concurrent.futures.as_completed(futs):
            e = futs[fut]
            done += 1
            sig = f"{e['imp_ver']}:{e['nat_ver']}"
            try:
                mid, ok, err = fut.result()
                if ok:
                    ok_ids.append(mid)
                    models_map[mid] = sig
                    skipped_map.pop(mid, None)
                else:
                    if err in ("tanpa tekstur", "atlas kosong", "skeleton kosong"):
                        skipped_map[mid] = sig
                    else:
                        errors.append(f"{mid}: {err}")
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 404):
                    skipped_map[e["id"]] = sig
                else:
                    errors.append(f"{e['id']}: {exc}")
            except Exception as exc:
                errors.append(f"{e['id']}: {exc}")
            if done % 50 == 0 or done == len(todo):
                state["remote_ver"] = ver
                state["updated_at"] = int(time.time())
                save_state(state)
                print(f"  [{done}/{len(todo)}] ok={len(ok_ids)} err={len(errors)} ({time.time() - t0:.0f}s)", flush=True)

    state["remote_ver"] = ver
    state["updated_at"] = int(time.time())
    save_state(state)

    res = {
        "ok": len(errors) == 0 or len(ok_ids) > 0,
        "mode": "apply",
        "remote_ver": ver,
        "total": len(entries),
        "extracted": len(ok_ids),
        "failed": len(errors),
        "models_on_disk": sum(1 for e in entries if model_on_disk(e["id"])),
        "new_ids": [f"koihimetaisen/{mid}" for mid in sorted(ok_ids)],
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
