#!/usr/bin/env python3
"""Live updater untuk Echocalypse (Scarlet Covenant / Yoozoo Cocos2d-x).

Alur resmi publik (tanpa login):
  1. GET https://cdn-wx-studio.gtarcade.com/product-2013005/cdn1/version.cfg
     -> mengambil `version_no` terbaru dan URL `android_upgrade_config`.
  2. GET `<android_upgrade_config>` (JSON)
     -> daftar patch ZIP (`versions`) + CDN utama/cadangan (`upgrade_url`, `upgrade_url2`).
  3. Scan Central Directory tiap ZIP via HTTP Range (tanpa unduh penuh ~7 GB),
     ambil file `res/common/knight_spine/<folder>/*.{skel,atlas,png,jpg,webp}`
     dengan urutan kronologis (patch terbaru menang).
  4. Unduh hanya entri yang baru/berubah via HTTP Range, dekripsi container `UF`
     (XOR 33-byte) + `CCZ!` (zlib + PVR ETC2A8 -> straight-alpha RGBA PNG).

Pemakaian:
  python tools/echocalypse/update.py --self-check
  python tools/echocalypse/update.py --check
  python tools/echocalypse/update.py --apply [--workers 12] [--limit N] [--force]
"""
import argparse
import concurrent.futures
import json
import os
import re
import struct
import sys
import time
import urllib.request
import zlib

from PIL import Image
from texture2ddecoder import decode_etc2a8

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_DIR = os.path.join(ROOT, "assets", "echocalypse")
STATE_FILE = os.path.join(ROOT, "data", "echocalypse-state.json")

VERSION_CFG_URL = "https://cdn-wx-studio.gtarcade.com/product-2013005/cdn1/version.cfg"
UA = "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36"
PREFIX = "res/common/knight_spine/"
KEEP_EXTS = (".skel", ".atlas", ".png", ".jpg", ".jpeg", ".webp")
ZIP_VER_RE = re.compile(r"(\d+)_(\d+)_(\d+)\.zip$")

# 33-byte XOR key table dari libcocos2dlua.so (byte_1703BE0)
UF_KEY = bytes([
    0x13, 0x5B, 0x0C, 0x0D, 0x66, 0x16, 0x22, 0x2B,
    0x11, 0x19, 0x58, 0x40, 0x24, 0x10, 0x0E, 0x42,
    0x31, 0x57, 0x38, 0x2C, 0x35, 0x1C, 0x0B, 0x05,
    0x74, 0x25, 0x3A, 0x69, 0x14, 0x0F, 0x4D, 0x07,
    0x1D,
])


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def http_get(url: str, headers: dict | None = None, timeout: int = 30, retries: int = 3) -> bytes:
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"GET gagal {url}: {last_err}")


def http_range(bases: list[str], rel_url: str, start: int, end: int, timeout: int = 30) -> bytes:
    last_err = None
    for base in bases:
        url = f"{base}/{rel_url.lstrip('/')}"
        try:
            return http_get(url, headers={"Range": f"bytes={start}-{end}"}, timeout=timeout)
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Range gagal {rel_url} ({start}-{end}): {last_err}")


def uf_decrypt(data: bytes) -> bytes:
    if len(data) < 7 or not data.startswith(b"UF"):
        return data
    a1 = bytearray(data)
    a2 = len(a1)
    if a1[2] == 0x4F:
        v8, v9, v6, v7 = 1, 4, 5, 6
    else:
        v8, v9, v6, v7 = 0, 2, 3, 4
    v10 = a1[v6]
    if v10 == 1:
        v22 = v9 + 3
        v13 = a2 - v22
        if v13 <= 0:
            return b""
        v18 = a1[v7] - v22
        dec = bytearray(v13)
        for i in range(v13):
            index = v22 + i
            dec[i] = a1[index] ^ UF_KEY[(v18 + index) % 33]
        return bytes(dec)
    if v10 == 2:
        v22 = v9 + 3
        v13 = a2 - v22
        if v13 <= 0:
            return b""
        v21 = a1[v7]
        a1_c = bytearray(data)
        for i in range(7 if v9 == 4 else 5):
            index = v13 + i
            if index >= a2:
                break
            a1_c[i] = a1[index] ^ UF_KEY[(v21 + i) % 33]
        b = min(95, v13 - v22)
        if b > 0:
            k = v21 + v22
            for i in range(b):
                a1_c[v22 + i] ^= UF_KEY[(k + i) % 33]
        return bytes(a1_c[:v13])
    v22 = 7 if v8 else 5
    return data[v22:] if a2 > v22 else b""


def pvr_ccz_to_image(ccz_data: bytes) -> Image.Image:
    pvr_data = zlib.decompress(ccz_data[16:])
    h = struct.unpack("<IQIIIIIIIII", pvr_data[4:52])
    flags, height, width, metadata_size = h[0], h[4], h[5], h[10]
    raw = decode_etc2a8(pvr_data[52 + metadata_size :], width, height)
    img = Image.frombytes("RGBA", (width, height), raw, "raw", "BGRA")
    if (flags & 0x02) != 0:
        r, g, b, a = img.split()
        img = Image.merge("RGBa", (r, g, b, a)).convert("RGBA")
    return img


def fetch_upgrade_config() -> tuple[str, int, list[str], list[dict]]:
    ver_cfg = json.loads(http_get(VERSION_CFG_URL, timeout=20).decode("utf-8"))
    cfg = ver_cfg.get("config") or {}
    up_url = cfg.get("android_upgrade_config")
    if not up_url:
        raise RuntimeError(f"android_upgrade_config tidak ditemukan di version.cfg")
    up_cfg = json.loads(http_get(up_url, timeout=30).decode("utf-8"))

    version_no = int(up_cfg.get("version_no") or cfg.get("version_no") or 0)
    # Ambil versi string dari URL config (mis. 4.2.50.24)
    m = re.search(r"/(\d+\.\d+\.\d+\.\d+)/", up_url)
    version_str = m.group(1) if m else str(version_no)

    bases = []
    for k in ("upgrade_url", "upgrade_url2"):
        u = str(up_cfg.get(k) or "").rstrip("/")
        if u and u not in bases:
            bases.append(u)
    if not bases:
        raise RuntimeError("upgrade_url kosong di upgrade.config")

    zips_by_url = {}
    for _from_ver, lst in (up_cfg.get("versions") or {}).items():
        for item in lst:
            zips_by_url[item["url"]] = item

    def sort_key(it):
        mm = ZIP_VER_RE.search(it["url"])
        if mm:
            return (int(mm.group(1)), int(mm.group(2)), int(mm.group(3)))
        return (0, 0, 0)

    zips = sorted(zips_by_url.values(), key=sort_key)
    return version_str, version_no, bases, zips


def scan_zip_cd(item: dict, bases: list[str]) -> tuple[dict, list[dict]]:
    zsize = int(item.get("size") or 0)
    if zsize < 22:
        return item, []
    tail_len = min(65536, zsize)
    tail = http_range(bases, item["url"], zsize - tail_len, zsize - 1, timeout=30)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        return item, []
    cd_size, cd_off = struct.unpack_from("<II", tail, eocd + 12)
    if cd_off == 0xFFFFFFFF or cd_size == 0xFFFFFFFF or cd_size == 0:
        return item, []
    cd = http_range(bases, item["url"], cd_off, cd_off + cd_size - 1, timeout=30)

    pos = 0
    found = []
    while pos + 46 <= len(cd):
        if cd[pos : pos + 4] != b"PK\x01\x02":
            break
        cm, _, _, crc, cs, us, nlen, elen, clen, _, _, _, lfh_off = struct.unpack_from(
            "<HHHIIIHHHHHII", cd, pos + 10
        )
        name = cd[pos + 46 : pos + 46 + nlen].decode("utf-8", "replace")
        pos += 46 + nlen + elen + clen
        if not name.startswith(PREFIX) or name.endswith("/"):
            continue
        rel = name[len(PREFIX) :]
        parts = rel.split("/")
        if len(parts) != 2:
            continue
        folder, fname = parts[0].strip(), parts[1].strip()
        if not folder or not fname or not fname.lower().endswith(KEEP_EXTS):
            continue
        found.append({
            "rel": f"{folder}/{fname}",
            "folder": folder,
            "fname": fname,
            "zip_url": item["url"],
            "zip_md5": item.get("md5", ""),
            "crc32": crc,
            "cm": cm,
            "cs": cs,
            "us": us,
            "nlen": nlen,
            "lfh_off": lfh_off,
        })
    return item, found


def build_remote_index(bases: list[str], zips: list[dict], workers: int = 8) -> dict[str, dict]:
    """Scan semua patch zip secara paralel, lalu merge kronologis (patch terbaru menang)."""
    per_zip = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(scan_zip_cd, it, bases): it["url"] for it in zips}
        for fut in concurrent.futures.as_completed(futs):
            it, found = fut.result()
            per_zip[it["url"]] = found

    merged = {}
    for it in zips:
        for entry in per_zip.get(it["url"], []):
            merged[entry["rel"]] = entry
    return merged


def load_state() -> dict:
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"version_no": None, "version_str": None, "files": {}}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def compute_pending(index: dict[str, dict], state: dict, force: bool = False):
    state_files = state.get("files") or {}
    pending = []
    bootstrapped = {}
    existing_folders = set()
    if os.path.isdir(ASSETS_DIR):
        existing_folders = {
            d for d in os.listdir(ASSETS_DIR) if os.path.isdir(os.path.join(ASSETS_DIR, d))
        }

    for rel, e in sorted(index.items()):
        dst = os.path.join(ASSETS_DIR, e["folder"], e["fname"])
        on_disk = os.path.isfile(dst) and os.path.getsize(dst) > 0
        prev = state_files.get(rel)

        if not force and prev and prev.get("crc32") == e["crc32"] and on_disk:
            continue

        if not force and prev is None and on_disk:
            bootstrapped[rel] = {
                "crc32": e["crc32"],
                "zip_md5": e["zip_md5"],
            }
            continue

        pending.append(e)

    remote_folders = sorted({e["folder"] for e in index.values()})
    pending_folders = sorted({e["folder"] for e in pending})
    new_folders = [f for f in pending_folders if f not in existing_folders]
    return pending, bootstrapped, remote_folders, pending_folders, new_folders


def atomic_write_bytes(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def atomic_save_png(path: str, img: Image.Image) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    img.save(tmp, format="PNG")
    os.replace(tmp, path)


def extract_entry(e: dict, bases: list[str]) -> str:
    # Ambil Local File Header + compressed payload dalam 1 HTTP Range
    end_byte = e["lfh_off"] + 30 + e["nlen"] + 256 + e["cs"] - 1
    raw = http_range(bases, e["zip_url"], e["lfh_off"], end_byte, timeout=60)
    if raw[:4] != b"PK\x03\x04":
        raise RuntimeError(f"LFH tidak valid pada {e['rel']}")
    nlen, elen = struct.unpack_from("<HH", raw, 26)
    data_start = 30 + nlen + elen
    comp = raw[data_start : data_start + e["cs"]]
    if len(comp) < e["cs"]:
        # Extra field lebih besar dari 256 byte — ambil ulang rentang tepat
        comp = http_range(
            bases,
            e["zip_url"],
            e["lfh_off"] + data_start,
            e["lfh_off"] + data_start + e["cs"] - 1,
            timeout=60,
        )
    data = zlib.decompress(comp, -15) if e["cm"] == 8 else comp

    dst = os.path.join(ASSETS_DIR, e["folder"], e["fname"])
    if data.startswith(b"UF"):
        dec = uf_decrypt(data)
        if dec.startswith(b"CCZ!"):
            img = pvr_ccz_to_image(dec)
            atomic_save_png(dst, img)
        else:
            atomic_write_bytes(dst, dec)
    elif data.startswith(b"CCZ!"):
        img = pvr_ccz_to_image(data)
        atomic_save_png(dst, img)
    else:
        atomic_write_bytes(dst, data)
    return e["rel"]


def cmd_self_check() -> int:
    ver_str, ver_no, bases, zips = fetch_upgrade_config()
    out = {
        "ok": True,
        "game": "echocalypse",
        "version": ver_str,
        "version_no": ver_no,
        "cdn": bases[0],
        "patch_zips": len(zips),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    ver_str, ver_no, bases, zips = fetch_upgrade_config()
    index = build_remote_index(bases, zips)
    state = load_state()
    pending, _boot, remote_folders, pending_folders, new_folders = compute_pending(
        index, state, force=False
    )
    out = {
        "ok": True,
        "game": "echocalypse",
        "version": ver_str,
        "version_no": ver_no,
        "current": state.get("version_str"),
        "changed": len(pending) > 0,
        "expected": len(remote_folders),
        "have": len(remote_folders) - len(pending_folders),
        "new": len(new_folders) if new_folders else len(pending_folders),
        "pending_files": len(pending),
        "new_folders_sample": new_folders[:15],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, force: bool) -> int:
    ver_str, ver_no, bases, zips = fetch_upgrade_config()
    index = build_remote_index(bases, zips)
    state = load_state()
    pending, bootstrapped, remote_folders, pending_folders, new_folders = compute_pending(
        index, state, force=force
    )

    state_files = dict(state.get("files") or {})
    if bootstrapped:
        state_files.update(bootstrapped)

    if limit > 0:
        pending = pending[:limit]

    log(
        f"Echocalypse {ver_str} ({ver_no}): {len(pending)} berkas dari "
        f"{len(pending_folders)} folder ({len(new_folders)} karakter/skin baru) untuk diperbarui"
    )

    os.makedirs(ASSETS_DIR, exist_ok=True)
    written = 0
    errors = []

    if pending:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(extract_entry, e, bases): e for e in pending}
            for fut in concurrent.futures.as_completed(futs):
                e = futs[fut]
                done += 1
                try:
                    fut.result()
                    state_files[e["rel"]] = {
                        "crc32": e["crc32"],
                        "zip_md5": e["zip_md5"],
                    }
                    written += 1
                except Exception as err:
                    errors.append(f"{e['rel']}: {err}")
                if done % 25 == 0 or done == len(pending):
                    log(
                        f"  progres {done}/{len(pending)} berkas "
                        f"(ditulis: {written}, gagal: {len(errors)})"
                    )

    if limit == 0 and not errors:
        state["version_no"] = ver_no
        state["version_str"] = ver_str
    state["files"] = state_files
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "echocalypse",
        "version": ver_str,
        "version_no": ver_no,
        "expected": len(remote_folders),
        "written_files": written,
        "new": len(new_folders),
        "new_ids": [f"echocalypse/{f}" for f in new_folders[:50]],
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Echocalypse live Spine updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check()
    if args.check:
        return cmd_check()
    if args.apply:
        return cmd_apply(workers=args.workers, limit=args.limit, force=args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
