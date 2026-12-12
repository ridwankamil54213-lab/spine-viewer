#!/usr/bin/env python3
"""Live updater untuk Ragnador (ラグナドール / game.grams.kai).

Alur resmi publik (tanpa login, tanpa enkripsi):
  1. GET https://assets-production.kai.gu3.jp/assetinfo.json
     -> AppVersion & AssetVersion terbaru (mis. 7.0.12 / 11079).
  2. GET https://assets-production.kai.gu3.jp/<AssetVersion>/AssetBalls/Android_Info.json.gz
     -> daftar AssetBundle dengan BeginPosition, ContentSize, Hash.
  3. Filter bundle Spine 4.2:
     - assetbundle/character/job/costume/*.pkg (kecuali thumb.pkg) -> home, summon, onsen, battle
     - assetbundle/graphics/model/adv/*.pkg -> adv
  4. Unduh hanya bundle yang baru/berubah via HTTP Range ke Android.ball, ekstrak ke:
     - assets/ragnador/chara_<subcat>/<id>/
     - assets/ragnador/adv/<id>/

Pemakaian:
  python tools/ragnador/update.py --self-check
  python tools/ragnador/update.py --check
  python tools/ragnador/update.py --apply [--workers 16] [--limit N] [--force]
"""
import argparse
import concurrent.futures
import gzip
import json
import os
import re
import sys
import time
import urllib.request

import UnityPy

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_DIR = os.path.join(ROOT, "assets", "ragnador")
STATE_FILE = os.path.join(ROOT, "data", "ragnador-state.json")

CDN_BASE = "https://assets-production.kai.gu3.jp"
ASSETINFO_URL = f"{CDN_BASE}/assetinfo.json"
UA = "UnityPlayer/6000.0.58f2 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)"

TARGET_PREFIXES = (
    "assetbundle/character/job/costume/",
    "assetbundle/graphics/model/adv/",
)
SKIP_BASENAMES = {"thumb.pkg"}

UnityPy.config.FALLBACK_UNITY_VERSION = "6000.0.58f2"


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def http_get(url: str, headers: dict | None = None, timeout: int = 60, retries: int = 4) -> bytes:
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


def fetch_manifest() -> tuple[str, str, list[dict]]:
    info = json.loads(http_get(ASSETINFO_URL, timeout=20).decode("utf-8", "replace"))
    versions = info.get("Versions") or []
    if not versions:
        raise RuntimeError("assetinfo.json tidak memiliki Versions")
    latest = max(versions, key=lambda v: int(v.get("AssetVersion", 0)))
    app_ver = str(latest.get("AppVersion") or "0.0.0")
    asset_ver = int(latest["AssetVersion"])
    ver_str = f"{app_ver}.{asset_ver}"

    info_url = f"{CDN_BASE}/{asset_ver}/AssetBalls/Android_Info.json.gz"
    ball_url = f"{CDN_BASE}/{asset_ver}/AssetBalls/Android.ball"
    raw_gz = http_get(info_url, timeout=60)
    ball_info = json.loads(gzip.decompress(raw_gz).decode("utf-8", "replace"))

    bundles = []
    for it in ball_info.get("AssetBallFields") or []:
        lp = str(it.get("LocalPath") or "")
        if not lp.endswith(".pkg"):
            continue
        if not lp.startswith(TARGET_PREFIXES):
            continue
        if os.path.basename(lp).lower() in SKIP_BASENAMES:
            continue
        bundles.append({
            "path": lp,
            "begin": int(it["BeginPosition"]),
            "size": int(it["ContentSize"]),
            "hash": str(it.get("Hash") or ""),
        })
    return ver_str, ball_url, bundles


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


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(name).strip())


def parse_atlas_pages(atlas_text: str) -> list[str]:
    pages = []
    for line in atlas_text.splitlines():
        s = line.strip()
        if s.lower().endswith((".png", ".webp", ".jpg", ".jpeg")) and ":" not in s:
            pages.append(s)
    return pages


def get_textasset_bytes(obj) -> bytes:
    d = obj.read()
    sc = d.m_Script
    if isinstance(sc, bytes):
        return sc
    if isinstance(sc, memoryview):
        return bytes(sc)
    # UnityPy decodes binary TextAssets with surrogateescape or utf-8;
    # prefer raw bytes via m_Script.encode('utf-8', 'surrogateescape')
    try:
        return sc.encode("utf-8", "surrogateescape")
    except Exception:
        return sc.encode("latin-1", "ignore")


def get_skel_stem(name: str) -> str:
    base = os.path.basename(name)
    for suf in (".skel.bytes", ".skel.txt", ".json.txt", ".skel", ".json", ".bytes", ".txt"):
        if base.lower().endswith(suf):
            base = base[: -len(suf)]
            break
    return safe_name(base) or "model"


def compute_model_rel_dir(bundle_path: str, container_path: str, skel_stem: str, used_dirs: set[str]) -> str:
    bundle_stem = safe_name(os.path.splitext(os.path.basename(bundle_path))[0])
    cp = (container_path or "").lower()
    if "assets/graphics/model/chara/" in cp:
        parts = cp.split("assets/graphics/model/chara/", 1)[1].split("/")
        subcat = safe_name(parts[0]) if parts else "chara"
        rel = f"chara_{subcat}/{bundle_stem}"
    elif "assets/graphics/model/adv/" in cp or bundle_path.startswith("assetbundle/graphics/model/adv/"):
        if skel_stem and skel_stem.lower() != bundle_stem.lower():
            rel = f"adv/{skel_stem}" if skel_stem.lower().startswith(bundle_stem.lower()) else f"adv/{bundle_stem}_{skel_stem}"
        else:
            rel = f"adv/{bundle_stem}"
    else:
        rel = f"other/{bundle_stem}"

    if rel in used_dirs:
        rel = f"{rel}_{skel_stem}"
    n = 2
    base_rel = rel
    while rel in used_dirs:
        rel = f"{base_rel}_{n}"
        n += 1
    used_dirs.add(rel)
    return rel


def extract_bundle(it: dict, ball_url: str) -> dict:
    b = it["begin"]
    sz = it["size"]
    raw = http_get(ball_url, headers={"Range": f"bytes={b}-{b + sz - 1}"}, timeout=90)
    if len(raw) != sz:
        raise RuntimeError(f"Range size mismatch: got {len(raw)}, expected {sz}")

    env = UnityPy.load(raw)
    by_id = {obj.path_id: obj for obj in env.objects}
    id_to_path: dict[int, str] = {}
    container_skels: list[int] = []
    for obj in env.objects:
        if obj.type.name == "AssetBundle":
            try:
                ab_tree = obj.read_typetree()
                for k, v in ab_tree.get("m_Container") or []:
                    pid = (v.get("asset") or {}).get("m_PathID", 0)
                    if pid:
                        id_to_path[pid] = k
                        if k.lower().endswith("_skeletondata.asset"):
                            container_skels.append(pid)
            except Exception:
                pass

    # Collect SkeletonDataAsset MonoBehaviours (fast path via container, fallback if needed)
    skel_assets = []
    seen_mb: set[int] = set()
    for pid in container_skels:
        mb = by_id.get(pid)
        if not mb or pid in seen_mb:
            continue
        seen_mb.add(pid)
        try:
            tree = mb.read_typetree()
        except Exception:
            continue
        if isinstance(tree, dict) and "skeletonJSON" in tree and "atlasAssets" in tree:
            sk_id = (tree.get("skeletonJSON") or {}).get("m_PathID", 0)
            if sk_id and sk_id in by_id:
                skel_assets.append((mb, tree, sk_id))

    if not skel_assets:
        # Only scan MonoBehaviours if bundle actually contains a TextAsset
        has_text = any(obj.type.name == "TextAsset" for obj in env.objects)
        if has_text:
            for obj in env.objects:
                if obj.type.name != "MonoBehaviour" or obj.path_id in seen_mb:
                    continue
                try:
                    tree = obj.read_typetree()
                except Exception:
                    continue
                if isinstance(tree, dict) and "skeletonJSON" in tree and "atlasAssets" in tree:
                    sk_id = (tree.get("skeletonJSON") or {}).get("m_PathID", 0)
                    if sk_id and sk_id in by_id:
                        skel_assets.append((obj, tree, sk_id))

    models_written = []
    used_dirs: set[str] = set()

    for _mb, tree, sk_id in skel_assets:
        sk_obj = by_id[sk_id]
        sk_d = sk_obj.read()
        sk_name = getattr(sk_d, "m_Name", "") or "model"
        sk_path = id_to_path.get(sk_id, "")
        sk_bytes = get_textasset_bytes(sk_obj)
        if not sk_bytes:
            continue

        is_json = sk_bytes.lstrip()[:1] == b"{"
        skel_stem = get_skel_stem(sk_name)
        rel_dir = compute_model_rel_dir(it["path"], sk_path, skel_stem, used_dirs)
        out_dir = os.path.join(ASSETS_DIR, rel_dir)

        # Gather atlases and their textures
        atlas_entries = []
        textures_to_save: dict[str, object] = {}

        for a_ref in tree.get("atlasAssets") or []:
            aid = (a_ref or {}).get("m_PathID", 0)
            if not aid or aid not in by_id:
                continue
            try:
                at = by_id[aid].read_typetree()
            except Exception:
                continue
            af_id = (at.get("atlasFile") or {}).get("m_PathID", 0)
            if not af_id or af_id not in by_id:
                continue
            af_obj = by_id[af_id]
            af_bytes = get_textasset_bytes(af_obj)
            atlas_text = af_bytes.decode("utf-8", "replace")
            pages = parse_atlas_pages(atlas_text)

            # Extract _MainTex from each material in order
            mat_texs = []
            for m_ref in at.get("materials") or []:
                mid = (m_ref or {}).get("m_PathID", 0)
                if not mid or mid not in by_id:
                    continue
                try:
                    mt = by_id[mid].read_typetree()
                except Exception:
                    continue
                tex_envs = (mt.get("m_SavedProperties") or {}).get("m_TexEnvs") or []
                for k, v in tex_envs:
                    if k == "_MainTex":
                        tid = (v.get("m_Texture") or {}).get("m_PathID", 0)
                        if tid and tid in by_id:
                            mat_texs.append(by_id[tid])
                        break

            # Map pages -> Texture2D
            if len(pages) == len(mat_texs) and pages:
                for pg, tobj in zip(pages, mat_texs):
                    textures_to_save[os.path.basename(pg)] = tobj
            else:
                # Match by texture m_Name stem, fallback to positional
                tex_by_stem = {}
                for tobj in mat_texs:
                    td = tobj.read()
                    tex_by_stem[td.m_Name.lower()] = tobj
                for idx, pg in enumerate(pages):
                    pg_base = os.path.basename(pg)
                    pg_stem = os.path.splitext(pg_base)[0].lower()
                    if pg_stem in tex_by_stem:
                        textures_to_save[pg_base] = tex_by_stem[pg_stem]
                    elif idx < len(mat_texs):
                        textures_to_save[pg_base] = mat_texs[idx]

            atlas_entries.append(atlas_text)

        if not atlas_entries or not textures_to_save:
            continue

        os.makedirs(out_dir, exist_ok=True)

        # Write skeleton
        sk_ext = ".json" if is_json else ".skel"
        with open(os.path.join(out_dir, f"{skel_stem}{sk_ext}"), "wb") as f:
            f.write(sk_bytes)

        # Write combined/single atlas
        combined_atlas = "\n\n".join(a.strip("\r\n") for a in atlas_entries) + "\n"
        with open(os.path.join(out_dir, f"{skel_stem}.atlas"), "w", encoding="utf-8", newline="\n") as f:
            f.write(combined_atlas)

        # Write textures
        for png_name, tobj in textures_to_save.items():
            td = tobj.read()
            img = td.image
            out_png = os.path.join(out_dir, png_name)
            img.save(out_png, "PNG", compress_level=1)

        models_written.append(rel_dir)

    return {
        "path": it["path"],
        "hash": it["hash"],
        "size": it["size"],
        "models": models_written,
    }


def model_exists(rel_dir: str) -> bool:
    d = os.path.join(ASSETS_DIR, rel_dir)
    if not os.path.isdir(d):
        return False
    has_skel = False
    has_atlas = False
    for fn in os.listdir(d):
        lo = fn.lower()
        if lo.endswith((".skel", ".json")):
            has_skel = True
        elif lo.endswith(".atlas"):
            has_atlas = True
    return has_skel and has_atlas


def compute_pending(bundles: list[dict], state: dict, force: bool) -> tuple[list[dict], int]:
    state_b = state.get("bundles") or {}
    pending = []
    have = 0
    for it in bundles:
        if force:
            pending.append(it)
            continue
        prev = state_b.get(it["path"])
        if prev and prev.get("hash") == it["hash"]:
            models = prev.get("models") or []
            if all(model_exists(m) for m in models):
                have += 1
                continue
        pending.append(it)
    return pending, have


def cmd_self_check() -> int:
    ver, ball_url, bundles = fetch_manifest()
    out = {
        "ok": True,
        "game": "ragnador",
        "version": ver,
        "ball_url": ball_url,
        "bundles": len(bundles),
        "total_mb": round(sum(b["size"] for b in bundles) / (1024 * 1024), 1),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    ver, _ball_url, bundles = fetch_manifest()
    state = load_state()
    pending, have = compute_pending(bundles, state, force=False)
    out = {
        "ok": True,
        "game": "ragnador",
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
    ver, ball_url, bundles = fetch_manifest()
    state = load_state()
    pending, have = compute_pending(bundles, state, force=force)
    state_b = dict(state.get("bundles") or {})

    total_expected = len(bundles)
    if limit > 0:
        pending = pending[:limit]

    total_mb = sum(b["size"] for b in pending) / (1024 * 1024)
    log(
        f"Ragnador v{ver}: {len(pending)}/{total_expected} bundle (~{total_mb:.1f} MB) "
        f"untuk diunduh (sudah ada: {have})"
    )

    written_models = 0
    new_ids: list[str] = []
    errors: list[str] = []

    if pending:
        done = 0
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(extract_bundle, it, ball_url): it for it in pending}
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                done += 1
                try:
                    res = fut.result()
                    state_b[res["path"]] = res
                    ms = res.get("models") or []
                    written_models += len(ms)
                    for m in ms:
                        new_ids.append(f"ragnador/{m}")
                except Exception as err:
                    errors.append(f"{it['path']}: {err}")
                if done % 50 == 0 or done == len(pending):
                    log(
                        f"  progres {done}/{len(pending)} bundle "
                        f"(model ditulis: {written_models}, gagal: {len(errors)})"
                    )
                    # Checkpoint state periodically so crashes don't lose progress
                    state["bundles"] = state_b
                    save_state(state)

    if limit == 0 and not errors:
        state["version"] = ver
    state["bundles"] = state_b
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "ragnador",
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
    ap = argparse.ArgumentParser(description="Ragnador (game.grams.kai) live updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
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
