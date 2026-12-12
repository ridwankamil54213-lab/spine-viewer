#!/usr/bin/env python3
"""Live updater untuk TenkaFuma (com.pinkcore.tkfm.erolabs, ERO LABS / Pinkcore).

Alur resmi publik (tanpa login):
  1. GET https://cdn-aussetzen-tkfm.pinkcore.net/version.json
     -> cdn_domain (https://tkfm-client-assets.pinkcore.net).
  2. GET <cdn_domain>/<bundle_path>/catalog_2020.12.07.07.50.36.hash?v=<ts>
     &  <cdn_domain>/<bundle_path>/catalog_2020.12.07.07.50.36.json?v=<ts>
     (Query `?v=<YYMMDDHHMMSS>` wajib agar CDN mengembalikan 200 OK).
  3. Parse Addressables catalog -> ambil semua `.bundle` yang memuat prefab di:
     - Assets/ResourcesBuild/spinechar/
     - Assets/ResourcesBuild/avgcg/
     - Assets/ResourcesBuild/spcgpic/
     - Assets/ResourcesBuild/spinecharmini/
  4. Unduh hanya bundle yang baru/berubah (berdasarkan nama bundle ber-hash),
     buang 1 byte prefix sebelum magic UnityFS, ekstrak `.skel`, `.atlas`, dan
     kompositkan `<page>` + `<page>_alpha` menjadi RGBA PNG straight-alpha ke
     `assets/tenkafuma/<stem>/`.

Pemakaian:
  python tools/tenkafuma/update.py --self-check
  python tools/tenkafuma/update.py --check
  python tools/tenkafuma/update.py --apply [--workers 8] [--limit N] [--force]
  python tools/tenkafuma/update.py --apply --bundle-path bundle/86/beta/20261208153715/Android
"""
import argparse
import base64
import concurrent.futures
import gc
import io
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.request

from PIL import Image
import UnityPy

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_DIR = os.path.join(ROOT, "assets", "tenkafuma")
STATE_FILE = os.path.join(ROOT, "data", "tenkafuma-state.json")
LOCAL_CACHE_DIR = "/opt/redroid-data/media/0/Android/data/com.pinkcore.tkfm.erolabs/files/data"

VERSION_JSON_URL = "https://cdn-aussetzen-tkfm.pinkcore.net/version.json"
DEFAULT_CDN_DOMAIN = "https://tkfm-client-assets.pinkcore.net"
DEFAULT_BUNDLE_PATH = "bundle/86/beta/20261208153715/Android"
CATALOG_BASE = "catalog_2020.12.07.07.50.36"

UA = "UnityPlayer/2022.3.62f2 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)"
SPINE_PREFAB_PREFIXES = (
    "Assets/ResourcesBuild/spinechar/",
    "Assets/ResourcesBuild/avgcg/",
    "Assets/ResourcesBuild/spcgpic/",
    "Assets/ResourcesBuild/spinecharmini/",
)
SPINE_EXTS = (".skel", ".atlas", ".json")
TEXT_ASSET = 49
TEXTURE2D = 28

UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f2"


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def v_param() -> str:
    return time.strftime("%y%m%d%H%M%S", time.gmtime())


def http_get(url: str, timeout: int = 60, retries: int = 4) -> bytes:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "X-Unity-Version": "2022.3.62f2",
                },
            )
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
    return {"version": None, "bundle_path": DEFAULT_BUNDLE_PATH, "bundles": {}}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def get_cdn_domain() -> str:
    try:
        info = json.loads(http_get(VERSION_JSON_URL, timeout=15).decode("utf-8", "replace"))
        dom = str(info.get("cdn_domain") or "").rstrip("/")
        if dom.startswith("http"):
            return dom
    except Exception:
        pass
    return DEFAULT_CDN_DOMAIN


def fetch_catalog(bundle_path: str) -> tuple[str, str, list[str]]:
    cdn = get_cdn_domain()
    base_url = f"{cdn}/{bundle_path.strip('/')}"
    vp = v_param()

    cat_hash = http_get(f"{base_url}/{CATALOG_BASE}.hash?v={vp}", timeout=20).decode("utf-8", "replace").strip()
    raw_cat = http_get(f"{base_url}/{CATALOG_BASE}.json?v={vp}", timeout=90)
    cat = json.loads(raw_cat.decode("utf-8", "replace"))

    ids = cat.get("m_InternalIds") or []
    ed = base64.b64decode(cat["m_EntryDataString"])
    count = struct.unpack_from("<i", ed, 0)[0]

    bd = base64.b64decode(cat["m_BucketDataString"])
    bcount = struct.unpack_from("<i", bd, 0)[0]
    buckets = []
    off = 4
    for _ in range(bcount):
        _doff, ec = struct.unpack_from("<ii", bd, off)
        off += 8
        entries = struct.unpack_from(f"<{ec}i", bd, off)
        off += 4 * ec
        buckets.append(entries)

    entry_iid = []
    entry_dep = []
    for i in range(count):
        iid, _prov, dep, _dhash, _didx, _pkey, _rtype = struct.unpack_from("<7i", ed, 4 + i * 28)
        entry_iid.append(iid)
        entry_dep.append(dep)

    spine_bundles: set[str] = set()
    for i in range(count):
        iid = entry_iid[i]
        if 0 <= iid < len(ids):
            p = ids[iid]
            if p.endswith(".prefab") and p.startswith(SPINE_PREFAB_PREFIXES):
                dep = entry_dep[i]
                if 0 <= dep < len(buckets):
                    for be in buckets[dep]:
                        biid = entry_iid[be]
                        if 0 <= biid < len(ids):
                            bp = ids[biid]
                            if bp.endswith(".bundle") and not bp.startswith("{"):
                                spine_bundles.add(os.path.basename(bp))

    return cat_hash, base_url, sorted(spine_bundles)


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
    text = blob.decode("utf-8", "replace")
    for line in text.splitlines():
        if not line.strip() or line.startswith((" ", "\t")):
            continue
        low = line.strip().lower()
        if low.endswith((".png", ".jpg", ".jpeg", ".webp")):
            out.append(line.strip())
    return out


def region_count(blob: bytes) -> int:
    txt = blob.decode("utf-8", "replace")
    n = 0
    for line in txt.splitlines():
        if not line or line.startswith((" ", "\t")):
            continue
        s = line.strip()
        if s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")) or ":" in s:
            continue
        n += 1
    return n


def load_bundle_bytes(raw: bytes):
    for skip in (1, 0):
        try:
            env = UnityPy.load(io.BytesIO(raw[skip:]))
            if len(env.objects) > 0:
                return env
        except Exception:
            continue
    return None


def extract_bundle(bundle_name: str, base_url: str) -> dict:
    local_path = os.path.join(LOCAL_CACHE_DIR, bundle_name)
    if os.path.isfile(local_path) and os.path.getsize(local_path) > 0:
        with open(local_path, "rb") as fh:
            raw = fh.read()
    else:
        try:
            raw = http_get(f"{base_url}/{bundle_name}?v={v_param()}", timeout=90)
        except RuntimeError as e:
            if "HTTP Error 403" in str(e) or "HTTP Error 404" in str(e):
                return {"bundle": bundle_name, "models": [], "missing": True}
            raise

    env = load_bundle_bytes(raw)
    if env is None:
        raise RuntimeError("UnityPy gagal membaca bundle (0 objek)")

    texts: dict[str, bytes] = {}
    tex_meta: dict[str, tuple[int, object]] = {}

    for obj in env.objects:
        kind = type_id(obj)
        if kind == TEXT_ASSET:
            try:
                name, data = parse_text_asset(obj.get_raw_data())
            except Exception:
                continue
            if not name or not data or not name.lower().endswith(SPINE_EXTS):
                continue
            nm = safe(name)
            if nm not in texts or len(data) > len(texts[nm]):
                texts[nm] = data
        elif kind == TEXTURE2D:
            try:
                d = obj.read_typetree()
                if not d:
                    continue
                nm = safe(str(d.get("m_Name", "")))
                if not nm:
                    continue
                w = int(d.get("m_Width", 0) or 0)
                h = int(d.get("m_Height", 0) or 0)
            except Exception:
                continue
            px = w * h
            cur = tex_meta.get(nm)
            if cur is None or px > cur[0]:
                tex_meta[nm] = (px, obj)

    skels = [n for n in texts if n.lower().endswith(".skel")]
    atlases = [n for n in texts if n.lower().endswith(".atlas")]
    if not skels or not atlases:
        return {"bundle": bundle_name, "models": []}

    atlas_by_stem: dict[str, list[str]] = {}
    for a in atlases:
        atlas_by_stem.setdefault(a.rsplit(".", 1)[0], []).append(a)
    fallback = max(atlases, key=lambda a: region_count(texts[a]))

    models_written: list[str] = []
    for sk in skels:
        stem = sk.rsplit(".", 1)[0]
        cands = atlas_by_stem.get(stem) or [fallback]

        dest = os.path.join(ASSETS_DIR, stem)
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, sk), "wb") as fh:
            fh.write(texts[sk])

        want: dict[str, str] = {}
        for a in cands:
            with open(os.path.join(dest, a), "wb") as fh:
                fh.write(texts[a])
            for pg in atlas_pages(texts[a]):
                want[safe(pg).lower()] = safe(pg)

        for _k, pg in want.items():
            stem_pg = pg.rsplit(".", 1)[0] if "." in pg else pg
            entry = tex_meta.get(pg) or tex_meta.get(stem_pg)
            if not entry:
                for tn, tv in tex_meta.items():
                    if tn.lower() == stem_pg.lower():
                        entry = tv
                        break
            if not entry:
                continue
            fnm = safe(pg if pg.lower().endswith((".png", ".jpg", ".jpeg", ".webp")) else pg + ".png")
            out_png = os.path.join(dest, fnm)
            rgb = entry[1].read().image.convert("RGBA")
            twin = tex_meta.get(stem_pg + "_alpha") or tex_meta.get(stem_pg + "2_alpha")
            if twin:
                msk = twin[1].read().image.convert("RGBA")
                if msk.size != rgb.size:
                    msk = msk.resize(rgb.size)
                rgb.putalpha(msk.split()[0])
            rgb.save(out_png, "PNG", compress_level=1)

        models_written.append(stem)

    del env, raw, texts, tex_meta
    gc.collect()
    return {"bundle": bundle_name, "models": models_written}


def model_exists(stem: str) -> bool:
    d = os.path.join(ASSETS_DIR, stem)
    if not os.path.isdir(d):
        return False
    has_skel = False
    has_atlas = False
    for fn in os.listdir(d):
        lo = fn.lower()
        if lo.endswith(".skel"):
            has_skel = True
        elif lo.endswith(".atlas"):
            has_atlas = True
    return has_skel and has_atlas


def compute_pending(bundles: list[str], state: dict, force: bool) -> tuple[list[str], int]:
    state_b = state.get("bundles") or {}
    pending = []
    have = 0
    for b in bundles:
        if force:
            pending.append(b)
            continue
        prev = state_b.get(b)
        if prev is not None:
            models = prev.get("models") or []
            if all(model_exists(m) for m in models):
                have += 1
                continue
        pending.append(b)
    return pending, have


def cmd_self_check(bundle_path: str) -> int:
    cat_hash, base_url, bundles = fetch_catalog(bundle_path)
    out = {
        "ok": True,
        "game": "tenkafuma",
        "version": cat_hash,
        "base_url": base_url,
        "bundles": len(bundles),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check(bundle_path: str) -> int:
    state = load_state()
    bp = bundle_path or state.get("bundle_path") or DEFAULT_BUNDLE_PATH
    cat_hash, _base_url, bundles = fetch_catalog(bp)
    pending, have = compute_pending(bundles, state, force=False)
    out = {
        "ok": True,
        "game": "tenkafuma",
        "version": cat_hash,
        "current": state.get("version"),
        "changed": len(pending) > 0,
        "expected": len(bundles),
        "have": have,
        "new": len(pending),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(bundle_path: str, workers: int, limit: int, force: bool) -> int:
    state = load_state()
    bp = bundle_path or state.get("bundle_path") or DEFAULT_BUNDLE_PATH
    cat_hash, base_url, bundles = fetch_catalog(bp)
    pending, have = compute_pending(bundles, state, force=force)
    state_b = dict(state.get("bundles") or {})

    existing_dirs = set(os.listdir(ASSETS_DIR)) if os.path.isdir(ASSETS_DIR) else set()
    total_expected = len(bundles)
    if limit > 0:
        pending = pending[:limit]

    log(
        f"TenkaFuma ({cat_hash[:12]}): {len(pending)}/{total_expected} bundle "
        f"untuk diperiksa/diunduh (sudah terverifikasi di state: {have})"
    )

    written_models = 0
    new_ids: list[str] = []
    errors: list[str] = []

    if pending:
        done = 0
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(extract_bundle, b, base_url): b for b in pending}
            for fut in concurrent.futures.as_completed(futs):
                b = futs[fut]
                done += 1
                try:
                    res = fut.result()
                    state_b[res["bundle"]] = {"models": res["models"]}
                    ms = res["models"]
                    written_models += len(ms)
                    for m in ms:
                        if m not in existing_dirs:
                            new_ids.append(f"tenkafuma/{m}")
                except Exception as err:
                    errors.append(f"{b}: {err}")
                if done % 25 == 0 or done == len(pending):
                    log(
                        f"  progres {done}/{len(pending)} bundle "
                        f"(model ditulis: {written_models}, baru: {len(new_ids)}, gagal: {len(errors)})"
                    )
                    state["bundle_path"] = bp
                    state["bundles"] = state_b
                    save_state(state)

    if limit == 0 and not errors:
        state["version"] = cat_hash
    state["bundle_path"] = bp
    state["bundles"] = state_b
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "tenkafuma",
        "version": cat_hash,
        "expected": total_expected,
        "have": have + len(pending) - len(errors),
        "written": written_models,
        "new": len(new_ids),
        "new_ids": new_ids[:500],
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="TenkaFuma (ERO LABS) live updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--bundle-path", default="")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    bp = args.bundle_path or DEFAULT_BUNDLE_PATH
    if args.self_check:
        return cmd_self_check(bp)
    if args.check:
        return cmd_check(args.bundle_path)
    if args.apply:
        return cmd_apply(args.bundle_path, workers=args.workers, limit=args.limit, force=args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
