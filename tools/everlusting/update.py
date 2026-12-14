#!/srv/venv-spine/bin/python
"""Live updater for Everlusting Life (adult-chess.com WebGL bundles)."""

import argparse
import concurrent.futures as cf
import importlib.util
import json
import os
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT_DIR = ROOT / "assets" / "everlusting"
STATE_FILE = ROOT / "data" / "everlusting-state.json"


def _load_extractor():
    spec = importlib.util.spec_from_file_location(
        "extract_everlusting", str(HERE / "extract-everlusting.py")
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Tidak bisa memuat extract-everlusting.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_state() -> dict:
    if not STATE_FILE.exists():
        return {"skipped": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"skipped": []}
    except Exception:
        return {"skipped": []}


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def _item_key(it: dict) -> str:
    return f"{it['category']}/{it['name']}"


def _is_installed(it: dict) -> bool:
    dest = OUT_DIR / it["category"] / it["name"]
    stem = it["name"]
    return (dest / f"{stem}.json").exists() and (dest / f"{stem}.png").exists()


def _dedupe_items(raw_items: list[dict]) -> list[dict]:
    seen = set()
    out = []
    for it in raw_items:
        cat = str(it.get("category") or "").strip()
        name = str(it.get("name") or "").strip()
        if not cat or not name:
            continue
        k = f"{cat}/{name}"
        if k in seen:
            continue
        seen.add(k)
        out.append({**it, "category": cat, "name": name})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Everlusting Life Spine updater")
    ap.add_argument("--check", action="store_true", help="Cek model baru vs aset lokal")
    ap.add_argument("--apply", action="store_true", help="Unduh & ekstrak model yang belum ada")
    ap.add_argument("--version", default="3.0.0", help="Versi katalog Everlusting")
    ap.add_argument("--limit", type=int, default=0, help="Batas jumlah item saat --apply (0 = semua)")
    ap.add_argument("--workers", type=int, default=8, help="Jumlah worker paralel")
    args = ap.parse_args()

    if not args.check and not args.apply:
        args.check = True

    try:
        mod = _load_extractor()
        items = _dedupe_items(mod.fetch_index(args.version))
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1

    state = _load_state()
    skipped = set(state.get("skipped") or [])
    have_keys = {_item_key(it) for it in items if _is_installed(it)}
    skip_keys = {k for k in skipped if k not in have_keys}
    todo = [it for it in items if _item_key(it) not in have_keys and _item_key(it) not in skipped]

    if args.check and not args.apply:
        expected = len(items) - len(skip_keys)
        print(json.dumps({
            "ok": True,
            "version": args.version,
            "changed": len(todo) > 0,
            "expected": expected,
            "have": len(have_keys),
            "new": len(todo),
            "skipped": len(skip_keys),
            "total_bundles": len(items),
            "sample_new": [_item_key(it) for it in todo[:5]],
        }, ensure_ascii=False, indent=2))
        return 0

    work_items = todo[:args.limit] if args.limit > 0 else todo
    lock = threading.Lock()
    added = 0
    new_skipped = 0
    failed = []

    def _work(it: dict):
        nonlocal added, new_skipped
        key = _item_key(it)
        dest = str(OUT_DIR / it["category"] / it["name"])
        try:
            data = mod.http_get(it["url"])
        except Exception as e1:
            backup = it.get("backup")
            if not backup:
                with lock:
                    failed.append({"item": key, "error": f"download:{e1}"})
                return
            try:
                data = mod.http_get(backup)
            except Exception as e2:
                with lock:
                    failed.append({"item": key, "error": f"download:{e2}"})
                return
        try:
            res = mod.extract_bundle(data, it["name"], dest)
        except Exception as e:
            res = f"extract:{e}"
        with lock:
            if res == "ok":
                added += 1
                have_keys.add(key)
            elif isinstance(res, str) and res.startswith("skip"):
                skipped.add(key)
                new_skipped += 1
            else:
                failed.append({"item": key, "error": str(res)})

    total_work = len(work_items)
    if total_work:
        with cf.ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futs = [ex.submit(_work, it) for it in work_items]
            for i, _ in enumerate(cf.as_completed(futs), 1):
                if i % 50 == 0 or i == total_work:
                    with lock:
                        print(
                            f"[everlusting] {i}/{total_work} added={added} skip={new_skipped} fail={len(failed)}",
                            file=sys.stderr,
                            flush=True,
                        )

    skip_keys = {k for k in skipped if k not in have_keys}
    _save_state({
        "version": args.version,
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "skipped": sorted(skipped),
        "lastApply": {
            "requested": total_work,
            "added": added,
            "skipped": new_skipped,
            "failed": len(failed),
        },
    })

    print(json.dumps({
        "ok": (len(failed) == 0 or added > 0 or total_work == 0),
        "version": args.version,
        "added": added,
        "skipped": new_skipped,
        "failed": len(failed),
        "remaining": max(0, len(todo) - added - new_skipped),
        "have": len(have_keys),
        "expected": len(items) - len(skip_keys),
        "sample_failed": failed[:5],
    }, ensure_ascii=False, indent=2))
    return 0 if (len(failed) == 0 or added > 0 or total_work == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
