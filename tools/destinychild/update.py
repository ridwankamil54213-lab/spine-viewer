#!/usr/bin/env python3
"""Live updater Destiny Child — Live2D Cubism 2 (`destinychild`).

Sumber LIVE:
  - Katalog: https://live2d-dcg.github.io/data/models.json (2.516 model:
    child, spa, monster, puppet, cutscene, carta).
  - Berkas model: https://live2d-dcg.github.io/static/{Korean|Global}/<id>/MOC.<id>.json
    (prioritas Uncensored KR, fallback Global jika hanya ada di Global).
  - Menulis:
      assets/destinychild/<id>/MOC.<id>.json + character.dat + texture_*.png + *.exp.json + *.mtn
      data/destinychild-names.json
      data/destinychild-family.json

Pemakaian:
  python3 tools/destinychild/update.py --check
  python3 tools/destinychild/update.py --apply [--force] [--limit N] [--out DIR]
  python3 tools/destinychild/update.py --self-check
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VIEW = Path(__file__).resolve().parents[2]
OUT_DIR = VIEW / "assets" / "destinychild"
NAMES_PATH = VIEW / "data" / "destinychild-names.json"
FAMILY_PATH = VIEW / "data" / "destinychild-family.json"
STATE_PATH = VIEW / "data" / "destinychild-update-state.json"

BASE_URL = os.environ.get("DC_BASE_URL", "https://live2d-dcg.github.io").rstrip("/")
MODELS_URL = f"{BASE_URL}/data/models.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


def log(msg: str) -> None:
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def quote_url(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, urllib.parse.quote(p.path, safe="/%"), p.query, ""))


def http_get(url: str, timeout: int = 30, retries: int = 3) -> bytes:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(quote_url(url), headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"gagal mengambil {url}: {last_err}")


def region_dir(flags: str) -> str:
    return "Korean" if "k" in (flags or "") else "Global"


def referenced_files(cfg: dict) -> list[str]:
    """Kumpulkan semua path file relatif yang direferensikan MOC.<id>.json."""
    out: list[str] = []
    seen: set[str] = set()

    def add(p: str | None) -> None:
        if not p or not isinstance(p, str):
            return
        p = p.strip().lstrip("/")
        if p and ".." not in p.split("/") and p not in seen:
            seen.add(p)
            out.append(p)

    add(cfg.get("model"))
    add(cfg.get("physics"))
    add(cfg.get("pose"))
    for t in cfg.get("textures") or []:
        add(t)
    for e in cfg.get("expressions") or []:
        if isinstance(e, dict):
            add(e.get("file") or e.get("File"))
    motions = cfg.get("motions")
    if isinstance(motions, dict):
        for lst in motions.values():
            if isinstance(lst, list):
                for m in lst:
                    if isinstance(m, dict):
                        add(m.get("file") or m.get("File"))
    return out


def model_on_disk(out_dir: Path, mid: str) -> bool:
    d = out_dir / mid
    return (d / f"MOC.{mid}.json").is_file() and (d / "character.dat").is_file()


def download_model(row: list, out_dir: Path) -> str:
    mid = row[0]
    rdir = region_dir(row[4] if len(row) > 4 else "k")
    mbase = f"{BASE_URL}/static/{rdir}/{mid}"
    cfg_name = f"MOC.{mid}.json"
    cfg_raw = http_get(f"{mbase}/{cfg_name}", timeout=30)
    cfg = json.loads(cfg_raw.decode("utf-8"))

    required = set()
    if isinstance(cfg.get("model"), str):
        required.add(cfg["model"].strip().lstrip("/"))
    for t in cfg.get("textures") or []:
        if isinstance(t, str):
            required.add(t.strip().lstrip("/"))

    dest = out_dir / mid
    dest.mkdir(parents=True, exist_ok=True)
    missing_opt: set[str] = set()
    for rel in referenced_files(cfg):
        fp = dest / rel
        if fp.is_file() and fp.stat().st_size > 0:
            continue
        fp.parent.mkdir(parents=True, exist_ok=True)
        try:
            fp.write_bytes(http_get(f"{mbase}/{rel}", timeout=45))
        except urllib.error.HTTPError as e:
            if e.code == 404 and rel != rel.lower():
                try:
                    fp.write_bytes(http_get(f"{mbase}/{rel.lower()}", timeout=45))
                    continue
                except urllib.error.HTTPError:
                    pass
            if e.code == 404 and rel not in required:
                missing_opt.add(rel)
                continue
            raise

    if missing_opt:
        if isinstance(cfg.get("expressions"), list):
            cfg["expressions"] = [
                e for e in cfg["expressions"]
                if not isinstance(e, dict) or (e.get("file") or e.get("File") or "").strip().lstrip("/") not in missing_opt
            ]
        if isinstance(cfg.get("motions"), dict):
            cfg["motions"] = {
                k: [m for m in v if not isinstance(m, dict) or (m.get("file") or m.get("File") or "").strip().lstrip("/") not in missing_opt]
                for k, v in cfg["motions"].items()
                if isinstance(v, list)
            }
            cfg["motions"] = {k: v for k, v in cfg["motions"].items() if v}
        for k in ("physics", "pose"):
            if isinstance(cfg.get(k), str) and cfg[k].strip().lstrip("/") in missing_opt:
                cfg.pop(k, None)
        cfg_raw = json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")

    # Tulis MOC.<id>.json terakhir supaya model_on_disk hanya True jika lengkap
    (dest / cfg_name).write_bytes(cfg_raw)
    return mid


def build_metadata(rows: list[list], out_dir: Path) -> tuple[dict, dict]:
    """Bangun destinychild-names.json & destinychild-family.json dari models.json."""
    names: dict[str, dict] = {}
    groups: dict[str, list[tuple[str, str, str]]] = {}

    for r in rows:
        mid = str(r[0])
        char_name = (r[1] or mid).strip()
        outfit = (r[2] or "").strip()
        cat = (r[3] or "").strip()
        if not model_on_disk(out_dir, mid):
            continue
        skin = outfit or (mid.split("_", 1)[1] if "_" in mid else "")
        disp = f"{char_name} — {outfit}" if outfit else char_name
        names[mid] = {
            "character": char_name,
            "name": disp,
            "skin": skin or None,
            "category": cat,
            "source": "live2d-dcg",
        }
        base_code = mid.split("_", 1)[0]
        groups.setdefault(base_code, []).append((mid, char_name, skin or mid))

    families = []
    for base_code, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        members.sort(key=lambda x: x[0])
        families.append({
            "name": members[0][1],
            "root": f"destinychild/{members[0][0]}",
            "members": [{"id": f"destinychild/{m[0]}", "label": m[2]} for m in members],
        })
    return names, {"families": families}


def write_json_atomic(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def self_check() -> None:
    assert region_dir("kg") == "Korean" and region_dir("g") == "Global"
    refs = referenced_files({
        "model": "character.dat",
        "textures": ["texture_00.png", "../evil.png"],
        "expressions": [{"name": "idle", "file": "idle.exp.json"}],
        "motions": {"idle": [{"file": "c001_idle.mtn"}]},
    })
    assert refs == ["character.dat", "texture_00.png", "idle.exp.json", "c001_idle.mtn"], refs
    print("self-check OK")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--out", default=str(OUT_DIR))
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    out_dir = Path(args.out)
    raw = http_get(MODELS_URL, timeout=30)
    rows = json.loads(raw.decode("utf-8"))
    sig = hashlib.sha256(raw).hexdigest()[:12]

    have = 0
    missing = []
    for r in rows:
        if model_on_disk(out_dir, r[0]):
            have += 1
        else:
            missing.append(r)

    if args.check or not args.apply:
        print(json.dumps({
            "ok": True,
            "mode": "check",
            "changed": bool(missing),
            "version": f"live2d-dcg:{sig} ({len(rows)} model)",
            "expected": len(rows),
            "have": have,
            "new": len(missing),
            "new_ids": [f"destinychild/{r[0]}" for r in missing[:20]],
        }, ensure_ascii=False, indent=1))
        return 0

    t0 = time.time()
    targets = list(rows) if args.force else list(missing)
    if args.limit > 0:
        targets = targets[: args.limit]

    log(f"Destiny Child ({sig}): mengunduh {len(targets)}/{len(rows)} model Live2D …")
    new_ids: list[str] = []
    errors: list[dict] = []
    done = 0

    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(download_model, r, out_dir): r for r in targets}
            for fut in concurrent.futures.as_completed(futs):
                r = futs[fut]
                done += 1
                try:
                    mid = fut.result()
                    new_ids.append(f"destinychild/{mid}")
                except Exception as err:
                    errors.append({"id": r[0], "error": str(err)})
                    log(f"  ! {r[0]}: {err}")
                if done % 50 == 0 or done == len(targets):
                    log(f"  model {done}/{len(targets)} · sukses: {len(new_ids)} · gagal: {len(errors)} ({time.time()-t0:.0f}s)")

    if out_dir.resolve() == OUT_DIR.resolve():
        names, fam = build_metadata(rows, out_dir)
        write_json_atomic(NAMES_PATH, names)
        write_json_atomic(FAMILY_PATH, fam)
        write_json_atomic(STATE_PATH, {
            "sig": sig,
            "expected": len(rows),
            "have": len(names),
            "updated_at": int(time.time()),
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "mode": "apply",
        "version": f"live2d-dcg:{sig} ({len(rows)} model)",
        "new": len(new_ids),
        "new_ids": sorted(new_ids),
        "extracted": True,
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }, ensure_ascii=False, indent=1))
    return 0 if not errors else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as err:
        print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False))
        sys.exit(1)
