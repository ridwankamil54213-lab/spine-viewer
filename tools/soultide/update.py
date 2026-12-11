#!/usr/bin/env python3
"""Live updater untuk 堕夜魔偶 (Soul Tide R18 / YouDianSe 813).

Alur resmi publik (tanpa login, tanpa enkripsi):
  1. GET https://soul.orixplay.com/Channel/yds/realbuild.txt
     -> CheckVersionUrl & GameUpdateUrl.
  2. GET <CheckVersionUrl Android>
     -> LatestGameVersion (mis. 2.1.0) & InternalResourceVersion (mis. 64).
  3. GET <GameUpdateUrl>/<ver_underscore>_<res_ver>/Android/version.json
     -> daftar AssetBundle (`23_spine/*` untuk Spine 3.8 + `20_live2d/*` untuk Live2D).
  4. Unduh hanya bundle yang baru/berubah (berdasarkan MD5), ekstrak ke:
     - `assets/soultide/<subcat>/<stem>/` (Spine 3.8: .skel + .atlas + .png)
     - `assets/soultide-l2d/<stem>/` (Live2D: .moc3 + .png + motions/*.motion3.json)

Pemakaian:
  python tools/soultide/update.py --self-check
  python tools/soultide/update.py --check
  python tools/soultide/update.py --apply [--workers 12] [--limit N] [--force]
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
import urllib.request

import UnityPy

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_SPINE = os.path.join(ROOT, "assets", "soultide")
ASSETS_L2D = os.path.join(ROOT, "assets", "soultide-l2d")
STATE_FILE = os.path.join(ROOT, "data", "soultide-state.json")

REALBUILD_URL = "https://soul.orixplay.com/Channel/yds/realbuild.txt"
UA = "UnityPlayer/2021.3.45f2 (UnityWebRequest/1.0, libcurl/7.84.0-DEV)"

UnityPy.config.FALLBACK_UNITY_VERSION = "2021.3.45f2"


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


def fetch_manifest() -> tuple[str, str, list[dict]]:
    rb = json.loads(http_get(REALBUILD_URL, timeout=20).decode("utf-8", "replace"))
    cv_tmpl = rb["CheckVersionUrl"].replace("http://", "https://")
    gu_base = rb["GameUpdateUrl"].replace("http://", "https://").rstrip("/")

    ver_info = json.loads(
        http_get(cv_tmpl.replace("{0}", "Android"), timeout=20).decode("utf-8", "replace")
    )
    game_ver = str(ver_info["LatestGameVersion"])
    res_ver = int(ver_info["InternalResourceVersion"])
    ver_tag = f"{game_ver.replace('.', '_')}_{res_ver}"

    base_url = f"{gu_base}/{ver_tag}/Android"
    manifest = json.loads(http_get(f"{base_url}/version.json", timeout=60).decode("utf-8", "replace"))

    bundles = []
    for it in manifest.get("AssetBundleList") or []:
        name = str(it.get("Name") or "")
        if name.startswith("23_spine/"):
            bundles.append({
                "name": name,
                "rel": str(it.get("RelativePath") or name),
                "md5": str(it.get("Md5") or ""),
                "size": int(it.get("Length") or 0),
                "kind": "spine",
            })
        elif name.startswith("20_live2d/"):
            bundles.append({
                "name": name,
                "rel": str(it.get("RelativePath") or name),
                "md5": str(it.get("Md5") or ""),
                "size": int(it.get("Length") or 0),
                "kind": "live2d",
            })
    return f"{game_ver}.{res_ver}", base_url, bundles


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


def safe_fname(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(str(name)).strip())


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


def atlas_pages(atlas_bytes: bytes) -> list[str]:
    pages = []
    for line in atlas_bytes.decode("utf-8", "replace").splitlines():
        s = line.strip()
        if s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            pages.append(os.path.splitext(os.path.basename(s))[0])
    return pages


def spine_subcat(bundle_name: str) -> str:
    parts = bundle_name.split("/")
    if len(parts) >= 3:
        return safe_fname(parts[1])
    return "misc"


def extract_bundle(item: dict, base_url: str) -> dict:
    braw = http_get(f"{base_url}/{item['rel']}", timeout=60)
    env = UnityPy.load(io.BytesIO(braw))

    if item["kind"] == "live2d":
        stem = safe_fname(os.path.splitext(os.path.basename(item["name"]))[0])
        out_dir = os.path.join(ASSETS_L2D, stem)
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
            return {"name": item["name"], "md5": item["md5"], "models": []}
        atomic_write_bytes(os.path.join(out_dir, f"{stem}.moc3"), moc_bytes)
        return {"name": item["name"], "md5": item["md5"], "models": [f"l2d/{stem}"], "motions": motions}

    # Spine 3.8
    texts = {}
    images = {}
    for obj in env.objects:
        t = obj.type.name
        try:
            if t == "TextAsset":
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").strip()
                if nm:
                    texts[nm] = parse_text_asset_bytes(obj)
            elif t == "Texture2D":
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").strip()
                if nm and d.image is not None:
                    images[nm.lower()] = (nm, d.image)
        except Exception:
            continue

    skels = {n: b for n, b in texts.items() if n.lower().endswith((".skel", ".json"))}
    atlases = {n.lower(): (n, b) for n, b in texts.items() if n.lower().endswith((".atlas", ".atlas.txt"))}
    if not skels or not atlases:
        return {"name": item["name"], "md5": item["md5"], "models": []}

    subcat = spine_subcat(item["name"])
    written_models = []
    for skel_name, skel_bytes in skels.items():
        stem = os.path.splitext(skel_name)[0]
        atlas_entry = atlases.get((stem + ".atlas").lower()) or atlases.get((stem + ".atlas.txt").lower())
        if not atlas_entry and len(skels) == 1 and len(atlases) == 1:
            atlas_entry = next(iter(atlases.values()))
        if not atlas_entry:
            continue

        _aname, atlas_bytes = atlas_entry
        req_pages = atlas_pages(atlas_bytes)
        matched_imgs = []
        for p in req_pages:
            hit = images.get(p.lower())
            if hit:
                matched_imgs.append(hit)
        if not matched_imgs:
            for k_low, pair in images.items():
                if k_low.startswith(stem.lower()):
                    matched_imgs.append(pair)
        if not matched_imgs and len(skels) == 1:
            matched_imgs = list(images.values())
        if not matched_imgs:
            continue

        safe_stem = safe_fname(stem)
        out_dir = os.path.join(ASSETS_SPINE, subcat, safe_stem)
        ext = ".json" if skel_name.lower().endswith(".json") else ".skel"
        atomic_write_bytes(os.path.join(out_dir, f"{safe_stem}{ext}"), skel_bytes)
        atomic_write_bytes(os.path.join(out_dir, f"{safe_stem}.atlas"), atlas_bytes)
        for img_name, img in matched_imgs:
            atomic_save_png(os.path.join(out_dir, f"{safe_fname(img_name)}.png"), img)
        written_models.append(f"{subcat}/{safe_stem}")

    return {"name": item["name"], "md5": item["md5"], "models": written_models}


def compute_pending(bundles: list[dict], state: dict, force: bool = False):
    state_b = state.get("bundles") or {}
    pending = []
    have = 0
    for it in bundles:
        prev = state_b.get(it["name"])
        if not force and prev and prev.get("md5") == it["md5"]:
            have += 1
            continue
        pending.append(it)
    return pending, have


def cmd_self_check() -> int:
    ver, base_url, bundles = fetch_manifest()
    out = {
        "ok": True,
        "game": "soultide",
        "version": ver,
        "cdn": base_url,
        "expected": len(bundles),
        "spine_bundles": sum(1 for x in bundles if x["kind"] == "spine"),
        "live2d_bundles": sum(1 for x in bundles if x["kind"] == "live2d"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    ver, _base_url, bundles = fetch_manifest()
    state = load_state()
    pending, have = compute_pending(bundles, state, force=False)
    out = {
        "ok": True,
        "game": "soultide",
        "version": ver,
        "current": state.get("version"),
        "changed": len(pending) > 0,
        "expected": len(bundles),
        "have": have,
        "new": len(pending),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, force: bool) -> int:
    ver, base_url, bundles = fetch_manifest()
    state = load_state()
    pending, have = compute_pending(bundles, state, force=force)
    state_b = dict(state.get("bundles") or {})

    total_expected = len(bundles)
    if limit > 0:
        pending = pending[:limit]

    log(
        f"堕夜魔偶 (Soul Tide R18) v{ver}: {len(pending)}/{total_expected} bundle "
        f"untuk diunduh (sudah ada: {have})"
    )

    written_models = 0
    errors = []
    if pending:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(extract_bundle, it, base_url): it for it in pending}
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                done += 1
                try:
                    res = fut.result()
                    state_b[res["name"]] = res
                    written_models += len(res.get("models") or [])
                except Exception as err:
                    errors.append(f"{it['name']}: {err}")
                if done % 25 == 0 or done == len(pending):
                    log(
                        f"  progres {done}/{len(pending)} bundle "
                        f"(model ditulis: {written_models}, gagal: {len(errors)})"
                    )

    if limit == 0 and not errors:
        state["version"] = ver
    state["bundles"] = state_b
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "soultide",
        "version": ver,
        "expected": total_expected,
        "have": have + len(pending) - len(errors),
        "written": written_models,
        "new": written_models,
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="堕夜魔偶 (Soul Tide R18) live updater")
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
