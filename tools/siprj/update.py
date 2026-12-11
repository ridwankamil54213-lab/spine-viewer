#!/usr/bin/env python3
"""Updater untuk STELLAR IDOL PROJECT X (ステラアイドルプロジェクトX / jp.co.fanzagames.siprj_x).

Mengambil katalog Addressables v1 dari CDN resmi `cdn.app.siprj.com` (tanpa login,
tanpa region-lock), lalu mengekstrak:
  - Live2D (387 model -> assets/siprj-l2d/{still,character,cutin}/<id>/):
      * .moc3 (dari MonoBehaviour)
      * texture_00.png, ... (Texture2D)
      * motions/*.motion3.json (TextAsset .motion3)
      * expressions/*.exp3.json (TextAsset .exp3)
      * *.physics3.json (jika ada)
  - Spine 4.2 (112 model -> assets/siprj/<id>/):
      * <stem>.json, <stem>.atlas, <stem>.png

Pemakaian:
  python tools/siprj/update.py --self-check
  python tools/siprj/update.py --check
  python tools/siprj/update.py --apply [--workers 12] [--limit N] [--force]
"""
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import struct
import sys
import time
import urllib.request

import UnityPy

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
from UnityCatalogReader import UnityCatalogReader

ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))
ASSETS_SPINE = os.path.join(ROOT, "assets", "siprj")
ASSETS_L2D = os.path.join(ROOT, "assets", "siprj-l2d")
STATE_FILE = os.path.join(ROOT, "data", "siprj-state.json")

DEFAULT_RES_URL = "v2.13.0_9a557c0332c36fbcd8ae0ab2a6c0fb77"
DEFAULT_CATALOG = "catalog_2.13.0.bin"
AB_HASH_KEY = "4ee2a4fb96258c7a9f4b430d8b2715fe"
UA = "UnityPlayer/2022.3.42f1 (UnityWebRequest/1.0, libcurl/7.84.0-DEV)"

CAT_SUBDIR = {
    "UnitStill": "still",
    "UnitLive2D": "character",
    "UnitCutin": "cutin",
}

UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.42f1"


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def http_get(url: str, timeout: int = 45, retries: int = 3) -> bytes:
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
    return {
        "res_url": DEFAULT_RES_URL,
        "catalog": DEFAULT_CATALOG,
        "catalog_hash": None,
        "items": {},
    }


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def get_cdn_base(res_url: str) -> str:
    return f"https://cdn.app.siprj.com/{res_url.strip('/')}/Addressables/Android"


def fetch_catalog_items(res_url: str, catalog_name: str) -> tuple[str, list[dict]]:
    base = get_cdn_base(res_url)
    hash_name = catalog_name[:-4] + ".hash" if catalog_name.endswith(".bin") else catalog_name + ".hash"
    cat_hash = http_get(f"{base}/{hash_name}", timeout=20).decode("utf-8", "replace").strip()
    cat_bytes = http_get(f"{base}/{catalog_name}", timeout=90)

    # Suppress stdout prints from UnityCatalogReader so JSON stdout stays clean
    old_stdout = sys.stdout
    sys.stdout = io.StringIO()
    try:
        reader = UnityCatalogReader(cat_bytes)
    finally:
        sys.stdout = old_stdout

    items_by_id = {}
    for k, locs in reader.resources.items():
        if not isinstance(k, str) or not locs:
            continue
        kl = k.lower()
        top = k.split("/")[0]
        deps = getattr(locs[0], "dependencies", None) or []
        bundle_dep = next((d for d in deps if getattr(d, "primary_key", "").endswith(".bundle")), None)
        if not bundle_dep:
            continue
        bname = bundle_dep.primary_key
        reshash = hashlib.sha256(f"{bname}+{AB_HASH_KEY}".encode("utf-8")).hexdigest()

        if kl.endswith(".model3.json") and top in CAT_SUBDIR:
            subdir = CAT_SUBDIR[top]
            model_id = k.split("/")[1]
            uid = f"l2d/{subdir}/{model_id}"
            items_by_id[uid] = {
                "uid": uid,
                "kind": "live2d",
                "subdir": subdir,
                "model_id": model_id,
                "bundle": bname,
                "reshash": reshash,
            }
        elif kl.endswith(".atlas.txt") and top == "UnitSpine":
            model_id = k.split("/")[1]
            uid = f"spine/{model_id}"
            items_by_id[uid] = {
                "uid": uid,
                "kind": "spine",
                "subdir": "",
                "model_id": model_id,
                "bundle": bname,
                "reshash": reshash,
            }

    return cat_hash, [items_by_id[u] for u in sorted(items_by_id)]


def target_dir(item: dict) -> str:
    if item["kind"] == "live2d":
        return os.path.join(ASSETS_L2D, item["subdir"], item["model_id"])
    return os.path.join(ASSETS_SPINE, item["model_id"])


def item_valid_on_disk(item: dict) -> bool:
    d = target_dir(item)
    if not os.path.isdir(d):
        return False
    files = os.listdir(d)
    if item["kind"] == "live2d":
        return any(f.endswith(".moc3") for f in files) and any(f.endswith(".png") for f in files)
    return (
        any(f.endswith((".json", ".skel")) for f in files)
        and any(f.endswith(".atlas") for f in files)
        and any(f.endswith(".png") for f in files)
    )


def compute_pending(items: list[dict], state: dict, force: bool = False):
    state_items = state.get("items") or {}
    pending = []
    have = 0
    for it in items:
        prev = state_items.get(it["uid"])
        if not force and prev and prev.get("reshash") == it["reshash"] and item_valid_on_disk(it):
            have += 1
            continue
        pending.append(it)
    return pending, have


def atomic_write_bytes(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def atomic_save_png(path: str, img) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    img.save(tmp, format="PNG")
    os.replace(tmp, path)


def parse_text_asset_bytes(obj) -> bytes:
    raw = obj.get_raw_data()
    try:
        nlen = struct.unpack_from("<i", raw, 0)[0]
        if 0 <= nlen < len(raw):
            off = (4 + nlen + 3) & ~3
            if off + 4 <= len(raw):
                dlen = struct.unpack_from("<i", raw, off)[0]
                off += 4
                if 0 <= dlen <= len(raw) - off:
                    return raw[off : off + dlen]
    except Exception:
        pass
    d = obj.read()
    s = getattr(d, "m_Script", b"")
    return s.encode("utf-8", "surrogateescape") if isinstance(s, str) else bytes(s)


def safe_fname(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(name).strip())


def extract_item(item: dict, base_url: str) -> dict:
    braw = http_get(f"{base_url}/{item['reshash']}", timeout=60)
    off = braw.find(b"UnityFS", 1)
    bdata = braw[off:] if off > 0 else braw
    env = UnityPy.load(io.BytesIO(bdata))

    out_dir = target_dir(item)
    os.makedirs(out_dir, exist_ok=True)

    if item["kind"] == "live2d":
        moc_bytes = None
        textures = 0
        motions = 0
        expressions = 0
        for obj in env.objects:
            t = obj.type.name
            try:
                if t == "MonoBehaviour" and moc_bytes is None:
                    rb = obj.get_raw_data()
                    idx = rb.find(b"MOC3")
                    if 0 <= idx < 256:
                        if idx >= 4:
                            blen = struct.unpack_from("<i", rb, idx - 4)[0]
                            moc_bytes = rb[idx : idx + blen] if 0 < blen <= len(rb) - idx else rb[idx:]
                        else:
                            moc_bytes = rb[idx:]
                elif t == "Texture2D":
                    d = obj.read()
                    nm = safe_fname(getattr(d, "m_Name", "") or "")
                    if nm and d.image is not None:
                        atomic_save_png(os.path.join(out_dir, f"{nm}.png"), d.image)
                        textures += 1
                elif t == "TextAsset":
                    d = obj.read()
                    nm = str(getattr(d, "m_Name", "") or "").strip()
                    nml = nm.lower()
                    if nml.endswith(".motion3") or nml.endswith(".motion3.json"):
                        fn = safe_fname(nm if nml.endswith(".json") else nm + ".json")
                        atomic_write_bytes(os.path.join(out_dir, "motions", fn), parse_text_asset_bytes(obj))
                        motions += 1
                    elif nml.endswith(".exp3") or nml.endswith(".exp3.json"):
                        fn = safe_fname(nm if nml.endswith(".json") else nm + ".json")
                        atomic_write_bytes(os.path.join(out_dir, "expressions", fn), parse_text_asset_bytes(obj))
                        expressions += 1
                    elif nml.endswith(".physics3") or nml.endswith(".physics3.json"):
                        fn = safe_fname(nm if nml.endswith(".json") else nm + ".json")
                        atomic_write_bytes(os.path.join(out_dir, fn), parse_text_asset_bytes(obj))
            except Exception:
                continue

        if not moc_bytes or textures == 0:
            raise RuntimeError(f"Live2D tidak lengkap (moc={bool(moc_bytes)}, tex={textures})")
        atomic_write_bytes(os.path.join(out_dir, f"{item['model_id']}.moc3"), moc_bytes)
        return {"uid": item["uid"], "reshash": item["reshash"], "bundle": item["bundle"], "textures": textures, "motions": motions, "expressions": expressions}

    # Spine 4.2
    texts = []
    images = []
    for obj in env.objects:
        t = obj.type.name
        try:
            if t == "TextAsset":
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").strip()
                if nm:
                    texts.append((nm, parse_text_asset_bytes(obj)))
            elif t == "Texture2D":
                d = obj.read()
                nm = safe_fname(getattr(d, "m_Name", "") or "")
                if nm and d.image is not None:
                    images.append((nm, d.image))
        except Exception:
            continue

    atlas_hit = None
    skel_hit = None
    for nm, content in texts:
        nml = nm.lower()
        if nml.endswith(".atlas") or nml.endswith(".atlas.txt"):
            atlas_hit = (nm, content)
        elif nml.endswith(".skel") or nml.endswith(".json") or content.lstrip().startswith(b'{"skeleton"'):
            skel_hit = (nm, content)

    if not atlas_hit or not skel_hit or not images:
        raise RuntimeError(f"Spine tidak lengkap (atlas={bool(atlas_hit)}, skel={bool(skel_hit)}, img={len(images)})")

    stem = re.sub(r"\.(atlas|txt|json|skel)$", "", atlas_hit[0], flags=re.I)
    stem = safe_fname(stem)
    skel_ext = ".json" if skel_hit[1].lstrip().startswith(b"{") else ".skel"
    atomic_write_bytes(os.path.join(out_dir, f"{stem}{skel_ext}"), skel_hit[1])
    atomic_write_bytes(os.path.join(out_dir, f"{stem}.atlas"), atlas_hit[1])
    for nm, img in images:
        atomic_save_png(os.path.join(out_dir, f"{nm}.png"), img)
    return {"uid": item["uid"], "reshash": item["reshash"], "bundle": item["bundle"], "textures": len(images)}


def cmd_self_check(res_url: str, catalog_name: str) -> int:
    cat_hash, items = fetch_catalog_items(res_url, catalog_name)
    out = {
        "ok": True,
        "game": "siprj",
        "version": res_url,
        "catalog": catalog_name,
        "catalog_hash": cat_hash,
        "expected": len(items),
        "live2d": sum(1 for x in items if x["kind"] == "live2d"),
        "spine": sum(1 for x in items if x["kind"] == "spine"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check(res_url: str, catalog_name: str) -> int:
    cat_hash, items = fetch_catalog_items(res_url, catalog_name)
    state = load_state()
    pending, have = compute_pending(items, state, force=False)
    out = {
        "ok": True,
        "game": "siprj",
        "version": res_url,
        "current": state.get("res_url") if state.get("catalog_hash") else None,
        "changed": len(pending) > 0,
        "expected": len(items),
        "have": have,
        "new": len(pending),
        "live2d_pending": sum(1 for x in pending if x["kind"] == "live2d"),
        "spine_pending": sum(1 for x in pending if x["kind"] == "spine"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(res_url: str, catalog_name: str, workers: int, limit: int, force: bool) -> int:
    cat_hash, items = fetch_catalog_items(res_url, catalog_name)
    state = load_state()
    pending, have = compute_pending(items, state, force=force)
    state_items = dict(state.get("items") or {})

    total_expected = len(items)
    if limit > 0:
        pending = pending[:limit]

    base_url = get_cdn_base(res_url)
    log(
        f"STELLAR IDOL PROJECT X ({res_url}): {len(pending)}/{total_expected} model "
        f"untuk diunduh (Live2D: {sum(1 for x in pending if x['kind']=='live2d')}, "
        f"Spine: {sum(1 for x in pending if x['kind']=='spine')})"
    )

    written = 0
    errors = []
    if pending:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(extract_item, it, base_url): it for it in pending}
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                done += 1
                try:
                    res = fut.result()
                    state_items[res["uid"]] = res
                    written += 1
                except Exception as err:
                    errors.append(f"{it['uid']}: {err}")
                if done % 25 == 0 or done == len(pending):
                    log(
                        f"  progres {done}/{len(pending)} model "
                        f"(ditulis: {written}, gagal: {len(errors)})"
                    )

    state["res_url"] = res_url
    state["catalog"] = catalog_name
    if limit == 0 and not errors:
        state["catalog_hash"] = cat_hash
    state["items"] = state_items
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "siprj",
        "version": res_url,
        "expected": total_expected,
        "have": have + written,
        "written": written,
        "new": written,
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    state = load_state()
    ap = argparse.ArgumentParser(description="STELLAR IDOL PROJECT X Live2D + Spine updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--res-url", default=state.get("res_url") or DEFAULT_RES_URL)
    ap.add_argument("--catalog", default=state.get("catalog") or DEFAULT_CATALOG)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check(args.res_url, args.catalog)
    if args.check:
        return cmd_check(args.res_url, args.catalog)
    if args.apply:
        return cmd_apply(args.res_url, args.catalog, args.workers, args.limit, args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
