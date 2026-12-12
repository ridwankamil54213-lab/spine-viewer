#!/usr/bin/env python3
"""Live updater untuk Cherry Tale (com.neversoft.rpg.erolabs / 88kongque).

Alur resmi publik (tanpa login):
  1. GET https://api-ct-labs.ecchi.xxx/api/getMd5ByNode_V2.jsp?node=1000
     -> JSON {"client_patch_index_md5": "<md5>", ...}.
  2. GET https://pfdd.88kongque.com/patch/files/index.txt.<md5>
     -> JSON {"<asset_name>": [size, "<md5>"], ...}.
  3. Filter bundle Spine non-gacha (`spine` di nama, bukan `_gacha_`), unduh
     hanya yang baru/berubah dari <BASE>/<asset_name>.<md5>.
  4. Dekripsi resep Cherry Tale (tukar 3 byte cermin 0x3FB/0xD99/0x197C + ganti
     versi header 2018.3.5f1 -> 2020.3.41f1), ekstrak .skel/.atlas/.png terbesar
     per nama ke `assets/cherrytale/<model_dirname>/`.

Pemakaian:
  python tools/cherrytale/update.py --self-check
  python tools/cherrytale/update.py --check
  python tools/cherrytale/update.py --apply [--workers 6] [--limit N] [--force]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import io
import json
import os
import re
import sys
import time
import urllib.request

import UnityPy

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_DIR = os.path.join(ROOT, "assets", "cherrytale")
STATE_FILE = os.path.join(ROOT, "data", "cherrytale-state.json")

API_URL = "https://api-ct-labs.ecchi.xxx/api/getMd5ByNode_V2.jsp?node=1000"
BASE_URL = "https://pfdd.88kongque.com/patch/files/"
UA = "UnityPlayer/2020.3.41f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)"

SWAP_OFFSETS = (0x3FB, 0xD99, 0x197C)
ENC_VER = b"2018.3.5f1\x00"
DEC_VER = b"2020.3.41f1\x00"
TEXT_ASSET = 49
TEXTURE2D = 28


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def http_get(url: str, timeout: int = 60, retries: int = 4) -> bytes:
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


def load_state() -> dict:
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"version": None, "bundles": {}}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(name)).strip("_")


def model_dirname(name: str) -> str:
    stem = name
    if stem.lower().startswith("assets_resources_"):
        stem = stem[len("assets_resources_"):]
    i = stem.lower().find("baseassets_")
    if i >= 0:
        stem = stem[i + len("baseassets_"):]
    for junk in ("uiprefabs_simpleprefab_", "uiprefabs_", "simpleprefab_"):
        if stem.lower().startswith(junk):
            stem = stem[len(junk):]
            break
    return stem or name


def decrypt(data: bytes) -> bytes:
    buf = bytearray(data)
    n = len(buf)
    for idx in SWAP_OFFSETS:
        if idx < n:
            ridx = n - idx
            buf[idx], buf[ridx] = buf[ridx], buf[idx]

    out = bytearray()
    off = 0
    while True:
        i = buf.find(ENC_VER, off)
        if i == -1:
            out += buf[off:]
            break
        out += buf[off:i]
        out += DEC_VER
        off = i + len(ENC_VER) + 1
    return bytes(out)


def fetch_index() -> tuple[str, list[dict]]:
    meta = json.loads(http_get(API_URL, timeout=20).decode("utf-8", "replace"))
    idx_md5 = str(meta.get("client_patch_index_md5") or "").strip()
    if len(idx_md5) != 32:
        raise RuntimeError(f"client_patch_index_md5 tidak valid: {meta!r}")

    raw = http_get(f"{BASE_URL}index.txt.{idx_md5}", timeout=90)
    idx = json.loads(raw.decode("utf-8", "replace"))

    bundles = []
    for name, val in sorted(idx.items()):
        lo = name.lower()
        if "spine" not in lo or "_gacha_" in lo:
            continue
        if not isinstance(val, list) or len(val) < 2:
            continue
        bundles.append({
            "name": name,
            "dir": model_dirname(name),
            "size": int(val[0]),
            "md5": str(val[1]),
        })
    return idx_md5, bundles


def model_installed(dirname: str) -> bool:
    d = os.path.join(ASSETS_DIR, dirname)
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
        elif lo.endswith((".png", ".jpg", ".jpeg", ".webp")):
            has_img = True
    return has_skel and has_atlas and has_img


def extract_bundle(it: dict) -> dict:
    raw = http_get(f"{BASE_URL}{it['name']}.{it['md5']}", timeout=120)
    dec = decrypt(raw)
    env = UnityPy.load(io.BytesIO(dec))

    texts: dict[str, str] = {}
    textures: dict[str, object] = {}
    for obj in env.objects:
        t = str(obj.type)
        if t == str(TEXT_ASSET) or getattr(obj.type, "name", "") == "TextAsset":
            try:
                r = obj.read()
                nm = getattr(r, "m_Name", None)
                s = r.m_Script
                if not nm or s is None:
                    continue
                if isinstance(s, bytes):
                    s = s.decode("latin-1")
                key = safe(nm)
                if key not in texts or len(s) > len(texts[key]):
                    texts[key] = s
            except Exception:
                continue
        elif t == str(TEXTURE2D) or getattr(obj.type, "name", "") == "Texture2D":
            try:
                r = obj.read()
                nm = getattr(r, "m_Name", None)
                if not nm:
                    continue
                key = safe(nm)
                prev = textures.get(key)
                if prev is None or (r.m_Width * r.m_Height) > (prev.m_Width * prev.m_Height):
                    textures[key] = r
            except Exception:
                continue

    if not texts:
        return {"name": it["name"], "dir": it["dir"], "md5": it["md5"], "written": 0, "empty": True}

    atlas_key = next((k for k in texts if k.lower().endswith(".atlas")), None)
    stem = safe(os.path.splitext(atlas_key)[0]) if atlas_key else safe(sorted(texts)[0])
    if not stem:
        return {"name": it["name"], "dir": it["dir"], "md5": it["md5"], "written": 0, "empty": True}

    model_dir = os.path.join(ASSETS_DIR, it["dir"])
    os.makedirs(model_dir, exist_ok=True)
    written = 0

    for key, s in texts.items():
        low = key.lower()
        if low.endswith(".atlas"):
            with open(os.path.join(model_dir, stem + ".atlas"), "w", encoding="utf-8") as f:
                f.write(s)
        elif low.endswith(".skel"):
            with open(os.path.join(model_dir, stem + ".skel"), "wb") as f:
                f.write(s.encode("utf-8", "surrogateescape"))
        elif low.endswith(".json") or s.lstrip().startswith("{"):
            with open(os.path.join(model_dir, stem + ".json"), "w", encoding="utf-8") as f:
                f.write(s)
        else:
            continue
        written += 1

    atlas_txt = texts.get(atlas_key or "", "")
    for line in atlas_txt.splitlines():
        s = line.strip()
        if not s or s.startswith(("size:", "format:", "filter:", "repeat:", "pma:", "scale:")):
            continue
        if re.search(r"\.(png|jpg|jpeg|webp)$", s, re.I):
            page = safe(os.path.splitext(os.path.basename(s))[0])
            tex = textures.get(page)
            if tex is None:
                continue
            tex.image.save(os.path.join(model_dir, page + ".png"), "PNG", compress_level=1)
            written += 1

    return {"name": it["name"], "dir": it["dir"], "md5": it["md5"], "written": written, "empty": written == 0}


def compute_pending(bundles: list[dict], state: dict, force: bool) -> tuple[list[dict], int]:
    state_b = state.get("bundles") or {}
    pending = []
    have = 0
    for it in bundles:
        if force:
            pending.append(it)
            continue
        prev = state_b.get(it["name"])
        if prev is not None:
            if prev.get("md5") == it["md5"] and (prev.get("empty") or model_installed(it["dir"])):
                have += 1
                continue
        elif model_installed(it["dir"]):
            have += 1
            continue
        pending.append(it)
    return pending, have


def cmd_self_check() -> int:
    ver, bundles = fetch_index()
    print(json.dumps({
        "ok": True,
        "game": "cherrytale",
        "version": ver,
        "bundles": len(bundles),
    }, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    ver, bundles = fetch_index()
    state = load_state()
    pending, have = compute_pending(bundles, state, force=False)
    print(json.dumps({
        "ok": True,
        "game": "cherrytale",
        "version": ver,
        "current": state.get("version"),
        "changed": len(pending) > 0,
        "expected": len(bundles),
        "have": have,
        "new": len(pending),
        "ids": [it["dir"] for it in pending[:100]],
    }, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, force: bool) -> int:
    ver, bundles = fetch_index()
    state = load_state()
    pending, have = compute_pending(bundles, state, force=force)
    state_b = dict(state.get("bundles") or {})

    # Seed state for already-installed models so future MD5 changes are detected
    pending_names = {it["name"] for it in pending}
    for it in bundles:
        if it["name"] not in pending_names and it["name"] not in state_b and model_installed(it["dir"]):
            state_b[it["name"]] = {"md5": it["md5"], "dir": it["dir"], "empty": False}

    total_expected = len(bundles)
    if limit > 0:
        pending = pending[:limit]

    log(f"Cherry Tale ({ver[:12]}): {len(pending)}/{total_expected} bundle untuk diunduh (sudah ada: {have})")

    new_ids: list[str] = []
    errors: list[str] = []
    written_models = 0

    if pending:
        done = 0
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(extract_bundle, it): it for it in pending}
            for fut in cf.as_completed(futs):
                it = futs[fut]
                done += 1
                try:
                    res = fut.result()
                    state_b[res["name"]] = {"md5": res["md5"], "dir": res["dir"], "empty": res["empty"]}
                    if not res["empty"]:
                        written_models += 1
                        new_ids.append(f"cherrytale/{res['dir']}")
                    log(f"  [{done}/{len(pending)}] OK {res['dir']} ({res['written']} berkas)")
                except Exception as err:
                    errors.append(f"{it['dir']}: {err}")
                    log(f"  [{done}/{len(pending)}] GAGAL {it['dir']}: {err}")

    if limit == 0 and not errors:
        state["version"] = ver
    state["bundles"] = state_b
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "cherrytale",
        "version": ver,
        "expected": total_expected,
        "have": have + len(pending) - len(errors),
        "written": written_models,
        "new": written_models,
        "new_ids": new_ids[:500],
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Cherry Tale (ERO LABS) live updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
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
