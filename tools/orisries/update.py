#!/usr/bin/env python3
"""Local-sync updater untuk OrisRies / 萬源聖魔錄 (com.erolabs.orisries).

Membaca bundle AES-128-CBC terenkripsi (key: `wiki is transfer`) yang diunduh
oleh game di Redroid (`/opt/redroid-data/media/0/Android/data/com.erolabs.orisries/files/data/`),
mendekripsinya, lalu mengekstrak semua model Spine (.skel/.json + .atlas + PNG)
ke `assets/orisries/<stem>/`.

Usage:
    /srv/venv-spine/bin/python tools/orisries/update.py --check
    /srv/venv-spine/bin/python tools/orisries/update.py --apply [--workers 6]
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
import warnings
from pathlib import Path

from Crypto.Cipher import AES
import UnityPy

warnings.filterwarnings("ignore")
UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.32f1"

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "assets" / "orisries"
STATE_FILE = ROOT / "data" / "orisries-state.json"
REDROID_DATA = Path(
    os.environ.get(
        "ORISRIES_DATA_DIR",
        "/opt/redroid-data/media/0/Android/data/com.erolabs.orisries/files/data",
    )
)
KEY = b"wiki is transfer"
IV_LEN = 16


def decrypt_bytes(data: bytes) -> bytes:
    if data[:7] == b"UnityFS":
        return data
    if len(data) < IV_LEN + 4:
        raise ValueError("berkas terlalu pendek")
    iv_len = struct.unpack("<I", data[-4:])[0]
    if iv_len != IV_LEN:
        raise ValueError(f"panjang IV tak terduga: {iv_len}")
    iv = data[-4 - iv_len : -4]
    ct = data[: -4 - iv_len]
    dec = AES.new(KEY, AES.MODE_CBC, iv).decrypt(ct)
    pad = dec[-1]
    if 1 <= pad <= AES.block_size and dec[-pad:] == bytes([pad]) * pad:
        dec = dec[:-pad]
    return dec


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


def extract_bundle(path: Path) -> tuple[str, list[str], str]:
    raw = path.read_bytes()
    dec = decrypt_bytes(raw)
    if dec[:7] != b"UnityFS":
        return path.name, [], ""
    env = UnityPy.load(dec)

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
            elif t == "Texture2D":
                r = obj.read()
                texs[r.m_Name] = r
        except Exception:
            pass

    if not atlases or not skels:
        return path.name, [], ""

    tex_lower = {k.lower(): v for k, v in texs.items()}
    written: list[str] = []

    for stem, (ext, skel_bytes) in skels.items():
        at_bytes = atlases.get(stem) or next((v for k, v in atlases.items() if k.lower() == stem.lower()), None)
        if not at_bytes and len(atlases) == 1:
            at_bytes = next(iter(atlases.values()))
        if not at_bytes:
            continue
        at_text = at_bytes.decode("utf-8", "replace")
        pages = atlas_pages(at_text)
        if not pages:
            continue

        mid = sanitize(stem)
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
            try:
                dest.rmdir()
            except Exception:
                pass
            continue

        (dest / f"{mid}{ext}").write_bytes(skel_bytes)
        (dest / f"{mid}.atlas").write_text(at_text.lstrip("\r\n"), encoding="utf-8")
        written.append(mid)

    return path.name, written, ""


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"bundles": {}}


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


def scan_local_bundles() -> list[Path]:
    if not REDROID_DATA.is_dir():
        return []
    # Lewati bundle audio murni (bgm/se) agar cepat
    out = []
    for p in sorted(REDROID_DATA.glob("*.bundle")):
        low = p.name.lower()
        if low.startswith(("bgm_", "se", "voice_")):
            continue
        out.append(p)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()

    t0 = time.time()
    bundles = scan_local_bundles()
    state = load_state()
    prev = state.get("bundles") or {}

    todo = []
    unchanged = 0
    for p in bundles:
        st = p.stat()
        sig = f"{st.st_size}:{int(st.st_mtime)}"
        old = prev.get(p.name)
        if old and old.get("sig") == sig:
            unchanged += 1
        else:
            todo.append(p)

    if not a.apply:
        res = {
            "ok": True,
            "mode": "check",
            "source": str(REDROID_DATA),
            "changed": bool(todo),
            "bundles_local": len(bundles),
            "new": len(todo),
            "unchanged": unchanged,
            "models_on_disk": models_on_disk(),
            "seconds": round(time.time() - t0, 1),
        }
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 0

    OUT.mkdir(parents=True, exist_ok=True)
    before = {d.name for d in OUT.iterdir() if d.is_dir()} if OUT.is_dir() else set()
    print(f"[orisries] local_bundles={len(bundles)} proses={len(todo)}", flush=True)

    bmap = state.setdefault("bundles", {})
    errors: list[str] = []
    spine_bundles = 0
    done = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        futs = {pool.submit(extract_bundle, p): p for p in todo}
        for fut in concurrent.futures.as_completed(futs):
            p = futs[fut]
            st = p.stat()
            sig = f"{st.st_size}:{int(st.st_mtime)}"
            done += 1
            try:
                _, written, err = fut.result()
                if err:
                    errors.append(f"{p.name}: {err}")
                else:
                    if written:
                        spine_bundles += 1
                    bmap[p.name] = {"sig": sig, "models": len(written), "at": int(time.time())}
            except Exception as exc:
                errors.append(f"{p.name}: {exc}")
            if done % 50 == 0 or done == len(todo):
                state["updated_at"] = int(time.time())
                save_state(state)
                print(f"  [{done}/{len(todo)}] spine={spine_bundles} err={len(errors)} ({time.time()-t0:.0f}s)", flush=True)

    state["updated_at"] = int(time.time())
    save_state(state)

    after = {d.name for d in OUT.iterdir() if d.is_dir()} if OUT.is_dir() else set()
    new_ids = [f"orisries/{m}" for m in sorted(after - before)]
    res = {
        "ok": len(errors) == 0 or len(new_ids) > 0,
        "mode": "apply",
        "bundles_processed": done,
        "spine_bundles": spine_bundles,
        "models_added": len(new_ids),
        "models_on_disk": models_on_disk(),
        "new_ids": new_ids,
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
