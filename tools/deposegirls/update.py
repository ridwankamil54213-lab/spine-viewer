#!/usr/bin/env python3
"""Live updater untuk Depose Girls (放置少女 / jp.glee.girl).

Alur resmi publik (tanpa login):
  1. GET https://fx-plat-fzsn.c4games.com/common/script/clientVersion
     -> mengembalikan versi asset bundle (`ab`), branch (`br`), dan daftar CDN (`cdn`).
  2. GET {cdn}/{br}/abfiles{ab}
     -> LZ4 frame terkompresi berisi `AssetList.txt` (blok `common`).
  3. Filter entri `spine_*`, bandingkan terhadap state & `assets/deposegirls/`.
  4. Download `{cdn}/common/{hash}{name}`, dekripsi container `8Jdn` (RC4),
     ekstrak TextAsset (.skel/.json/.atlas) + Texture2D (.png) via UnityPy.

Pemakaian:
  python tools/deposegirls/update.py --self-check
  python tools/deposegirls/update.py --check
  python tools/deposegirls/update.py --apply [--workers 12] [--limit N] [--force]
"""
import argparse
import concurrent.futures
import io
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request

import lz4.frame
import UnityPy

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_DIR = os.path.join(ROOT, "assets", "deposegirls")
STATE_FILE = os.path.join(ROOT, "data", "deposegirls-state.json")

CLIENT_VERSION_URL = (
    "https://fx-plat-fzsn.c4games.com/common/script/clientVersion"
    "?deviceId=1234567890abcdef&platform=android&branch=NewGirls_HD2Release"
    "&packageTag=&channel=googleplay&cs=168&deviceInfo=Pixel"
)
UA = "UnityPlayer/2021.3.20f1 (UnityWebRequest/1.0, libcurl/7.84.0-DEV)"

# Dari DecryptAsset.cs — kunci RC4 untuk container 8Jdn
RC4_KEY = bytes([
    0xEB, 0x45, 0x8B, 0xA5, 0x2B, 0x05, 0xCB, 0x65,
    0x6B, 0xC5, 0x0B, 0x25, 0xAB, 0x85, 0x4B, 0xE5,
])
SIGN = b"8Jdn"
TEXT_ASSET = 49
TEXTURE2D = 28
INT_RE = re.compile(r"\d+")

UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.20p1"


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def http_get(url: str, timeout: int = 30, retries: int = 3) -> bytes:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"GET gagal {url}: {last_err}")


def arc4(data: bytes, key: bytes) -> bytes:
    S = list(range(256))
    j = 0
    for i in range(256):
        j = (j + S[i] + key[i % len(key)]) & 0xFF
        S[i], S[j] = S[j], S[i]
    out = bytearray(len(data))
    i = j = 0
    for k in range(len(data)):
        i = (i + 1) & 0xFF
        j = (j + S[i]) & 0xFF
        S[i], S[j] = S[j], S[i]
        out[k] = data[k] ^ S[(S[i] + S[j]) & 0xFF]
    return bytes(out)


def jdn_decrypt(data: bytes) -> bytes:
    if len(data) < 9 or data[:4] != SIGN:
        return data
    size = struct.unpack_from("<i", data, 5)[0]
    if size < 0 or len(data) < 9 + size:
        return data
    return arc4(data[9 : 9 + size], RC4_KEY) + data[9 + size :]


def fetch_client_version() -> dict:
    raw = http_get(CLIENT_VERSION_URL, timeout=20)
    data = json.loads(raw.decode("utf-8"))
    if "ab" not in data or not data.get("cdn"):
        raise RuntimeError(f"Respon clientVersion tidak valid: {data}")
    return data


def get_cdn_bases(ver_info: dict) -> list[str]:
    bases = []
    for u in ver_info.get("cdn") or []:
        u = str(u).rstrip("/")
        if u and u not in bases:
            bases.append(u)
    ftp = (ver_info.get("au") or {}).get("FtpPath__Android", "")
    if ftp:
        ftp = str(ftp).rstrip("/")
        if ftp not in bases:
            bases.append(ftp)
    if not bases:
        raise RuntimeError("Daftar CDN kosong pada clientVersion")
    return bases


def fetch_manifest_entries(ver_info: dict, bases: list[str]) -> list[dict]:
    br = str(ver_info.get("br") or "assets").strip("/")
    ab = ver_info["ab"]
    raw = None
    last_err = None
    for base in bases:
        url = f"{base}/{br}/abfiles{ab}"
        try:
            raw = http_get(url, timeout=60)
            break
        except Exception as e:
            last_err = e
    if raw is None:
        raise RuntimeError(f"Gagal mengambil manifest abfiles{ab}: {last_err}")

    dec = jdn_decrypt(raw)
    text = lz4.frame.decompress(dec).decode("utf-8", "replace")
    lines = text.splitlines()

    blocks = {}
    i = 0
    while i < len(lines) - 2:
        line = lines[i]
        if "|" not in line and INT_RE.fullmatch(lines[i + 1].strip()):
            count = int(lines[i + 1].strip())
            if (
                count > 0
                and i + 2 < len(lines)
                and "|" in lines[i + 2]
                and i + 1 + count < len(lines)
                and "|" in lines[i + 1 + count]
            ):
                blocks[line] = lines[i + 2 : i + 2 + count]
                i = i + 1 + count
                continue
        i += 1

    common = blocks.get("common", [])
    out = []
    for line in common:
        parts = line.split("|")
        if len(parts) < 4:
            continue
        name, _flag, hash16, size_s = parts[0], parts[1], parts[2], parts[3]
        if not name.startswith("spine_"):
            continue
        try:
            size = int(size_s)
        except ValueError:
            size = 0
        out.append({
            "name": name,
            "dir": "common",
            "hash": hash16,
            "size": size,
        })
    return out


def load_state() -> dict:
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"ab": None, "abm": None, "bundles": {}}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def folder_has_valid_model(folder: str) -> bool:
    if not os.path.isdir(folder):
        return False
    files = os.listdir(folder)
    has_skel = any(f.lower().endswith((".skel", ".json")) for f in files)
    has_atlas = any(f.lower().endswith(".atlas") for f in files)
    has_png = any(f.lower().endswith(".png") for f in files)
    return has_skel and has_atlas and has_png


def scan_existing_models() -> dict[str, str]:
    """Map lowercase folder name -> actual folder name untuk folder model valid."""
    out = {}
    if not os.path.isdir(ASSETS_DIR):
        return out
    for d in os.listdir(ASSETS_DIR):
        full = os.path.join(ASSETS_DIR, d)
        if folder_has_valid_model(full):
            out[d.lower()] = d
    return out


def bundle_to_stem(bundle_name: str) -> str:
    if bundle_name.endswith("_prefab"):
        return bundle_name[:-7]
    return bundle_name


def compute_pending(entries: list[dict], state: dict, force: bool = False):
    existing = scan_existing_models()
    state_bundles = state.get("bundles") or {}
    pending = []
    bootstrapped = {}
    have = 0

    for e in entries:
        name = e["name"]
        stem = bundle_to_stem(name)
        prev = state_bundles.get(name)

        if not force and prev and prev.get("hash") == e["hash"]:
            models = prev.get("models") or []
            if not models:
                # Bundle sudah pernah dicek dan memang tidak punya model Spine valid
                have += 1
                continue
            if all(folder_has_valid_model(os.path.join(ASSETS_DIR, m)) for m in models):
                have += 1
                continue

        # Bootstrap dari folder yang sudah ada di disk jika belum ada state
        if not force and prev is None:
            matched_dir = existing.get(stem.lower()) or existing.get(name.lower())
            if matched_dir:
                have += 1
                bootstrapped[name] = {
                    "hash": e["hash"],
                    "size": e["size"],
                    "models": [matched_dir],
                }
                continue

        pending.append(e)

    return pending, have, bootstrapped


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


def safe_name(name: str) -> str:
    return os.path.basename(str(name)).replace("\\", "/").split("/")[-1].strip()


def parse_text_asset(raw: bytes):
    try:
        name_len = struct.unpack_from("<i", raw, 0)[0]
        if not 0 <= name_len < len(raw):
            return None
        off = (4 + name_len + 3) & ~3
        if off + 4 > len(raw):
            return None
        data_len = struct.unpack_from("<i", raw, off)[0]
        off += 4
        if not 0 <= data_len <= len(raw) - off:
            return None
        return raw[off : off + data_len]
    except Exception:
        return None


def atomic_write_bytes(path: str, data: bytes) -> None:
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def atomic_save_png(path: str, img) -> None:
    tmp = path + ".part"
    img.save(tmp, format="PNG")
    os.replace(tmp, path)


def process_bundle(entry: dict, bases: list[str]) -> tuple[str, list[str], bool]:
    """Download, dekripsi, dan ekstrak satu bundle spine_*. Returns (name, model_dirs, had_new)."""
    raw = None
    last_err = None
    for base in bases:
        url = f"{base}/{entry['dir']}/{entry['hash']}{entry['name']}"
        try:
            raw = http_get(url, timeout=60)
            break
        except Exception as e:
            last_err = e
    if raw is None:
        raise RuntimeError(f"Download gagal {entry['name']}: {last_err}")

    payload = jdn_decrypt(raw)
    env = UnityPy.load(io.BytesIO(payload))

    texts = []
    images = []
    for obj in env.objects:
        tid = type_id(obj)
        try:
            if tid == TEXT_ASSET:
                data = obj.read()
                name = safe_name(getattr(data, "m_Name", "") or "")
                if not name:
                    continue
                content = parse_text_asset(obj.get_raw_data())
                if content is not None:
                    texts.append((name, content))
            elif tid == TEXTURE2D:
                data = obj.read()
                name = safe_name(getattr(data, "m_Name", "") or "")
                img = data.image
                if name and img is not None:
                    images.append((name, img))
        except Exception:
            continue

    skels = {n: b for n, b in texts if n.lower().endswith((".skel", ".json"))}
    atlases = {n: b for n, b in texts if n.lower().endswith(".atlas")}
    if not skels or not atlases:
        return entry["name"], [], False

    written_models = []
    any_new = False
    for skel_name, skel_bytes in skels.items():
        stem = os.path.splitext(skel_name)[0]
        atlas_name = stem + ".atlas"
        if atlas_name not in atlases:
            # Fallback case-insensitive match
            atlas_match = next((k for k in atlases if k.lower() == atlas_name.lower()), None)
            if not atlas_match:
                continue
            atlas_name = atlas_match

        model_dir = os.path.join(ASSETS_DIR, stem)
        existed = folder_has_valid_model(model_dir)
        os.makedirs(model_dir, exist_ok=True)

        atomic_write_bytes(os.path.join(model_dir, safe_name(skel_name)), skel_bytes)
        atomic_write_bytes(os.path.join(model_dir, safe_name(atlas_name)), atlases[atlas_name])

        pages = 0
        for img_name, img in images:
            base_img = os.path.splitext(img_name)[0]
            if not base_img.lower().startswith(stem.lower()):
                continue
            atomic_save_png(os.path.join(model_dir, safe_name(base_img) + ".png"), img)
            pages += 1

        if pages == 0 and images:
            # Fallback: simpan semua Texture2D jika hanya 1 model di bundle
            if len(skels) == 1:
                for img_name, img in images:
                    base_img = os.path.splitext(img_name)[0]
                    atomic_save_png(os.path.join(model_dir, safe_name(base_img) + ".png"), img)
                    pages += 1

        written_models.append(stem)
        if not existed:
            any_new = True

    return entry["name"], written_models, any_new


def cmd_self_check() -> int:
    ver = fetch_client_version()
    bases = get_cdn_bases(ver)
    entries = fetch_manifest_entries(ver, bases)
    out = {
        "ok": True,
        "game": "deposegirls",
        "version": str(ver["ab"]),
        "abm": ver.get("abm"),
        "cdn": bases[0],
        "spine_bundles": len(entries),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    ver = fetch_client_version()
    bases = get_cdn_bases(ver)
    entries = fetch_manifest_entries(ver, bases)
    state = load_state()
    pending, have, _boot = compute_pending(entries, state, force=False)
    out = {
        "ok": True,
        "game": "deposegirls",
        "version": str(ver["ab"]),
        "current": str(state.get("ab")) if state.get("ab") is not None else None,
        "changed": len(pending) > 0,
        "expected": len(entries),
        "have": have,
        "new": len(pending),
        "pending_sample": [e["name"] for e in pending[:10]],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, force: bool) -> int:
    ver = fetch_client_version()
    bases = get_cdn_bases(ver)
    entries = fetch_manifest_entries(ver, bases)
    state = load_state()
    pending, have, bootstrapped = compute_pending(entries, state, force=force)

    state_bundles = dict(state.get("bundles") or {})
    if bootstrapped:
        state_bundles.update(bootstrapped)

    total_expected = len(entries)
    if limit > 0:
        pending = pending[:limit]

    log(
        f"Depose Girls ab={ver['ab']}: {len(pending)}/{total_expected} bundle Spine "
        f"untuk diperbarui (sudah ada: {have})"
    )

    os.makedirs(ASSETS_DIR, exist_ok=True)
    written = 0
    new_models = 0
    errors = []

    if pending:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(process_bundle, e, bases): e for e in pending}
            for fut in concurrent.futures.as_completed(futs):
                e = futs[fut]
                done += 1
                try:
                    name, models, is_new = fut.result()
                    state_bundles[name] = {
                        "hash": e["hash"],
                        "size": e["size"],
                        "models": models,
                    }
                    if models:
                        written += len(models)
                    if is_new:
                        new_models += len(models)
                except Exception as err:
                    errors.append(f"{e['name']}: {err}")
                if done % 10 == 0 or done == len(pending):
                    log(
                        f"  progres {done}/{len(pending)} bundle "
                        f"(model ditulis: {written}, baru: {new_models}, gagal: {len(errors)})"
                    )

    if limit == 0:
        state["ab"] = ver["ab"]
        state["abm"] = ver.get("abm")
        state["serverVersion"] = ver.get("serverVersion")
    state["bundles"] = state_bundles
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "deposegirls",
        "version": str(ver["ab"]),
        "expected": total_expected,
        "have": have + len(pending) - len(errors),
        "written": written,
        "new": new_models,
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Depose Girls live Spine updater")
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
