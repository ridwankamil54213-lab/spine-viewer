#!/srv/venv-spine/bin/python
"""Pembaru & ekstraktor aset Counter:Side dari repositori myrhhcaiah/counterside_reader.

Sumber: https://github.com/myrhhcaiah/counterside_reader (branch `main`).
Repo ini menyimpan dump lengkap aset Spine 3.7.93 + katalog karakter resmi:
  - dist/assets/story_l2d/ab_unit_game_*, ui_cutscen_sd_*  -> assets/counterside-chibi/
  - dist/assets/story_l2d/{ab_unit_illust_*,ab_fx_skill_*,ab_ui_nkm_*}
    + dist/assets/login_screen/*                           -> assets/counterside/
  - dist/assets/index-*.js                                 -> peta m_PrefabStr -> m_CharStr_ENG

Repo aslinya ~5.2 GB (berisi 4.000+ chunk story JS, audio, komik, apk), jadi
--apply memakai partial clone (`--filter=blob:none`) + sparse-checkout non-cone
khusus `story_l2d/`, `login_screen/`, dan `index.html`, lalu membaca bundle
`index-*.js` langsung via `git show`.

Pemakaian:
  /srv/venv-spine/bin/python tools/counterside/update.py --self-check
  /srv/venv-spine/bin/python tools/counterside/update.py --check
  /srv/venv-spine/bin/python tools/counterside/update.py --apply
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPO_URL = "https://github.com/myrhhcaiah/counterside_reader.git"
BRANCH = "main"

OUT_MAIN = ROOT / "assets" / "counterside"
OUT_CHIBI = ROOT / "assets" / "counterside-chibi"
DATA_DIR = ROOT / "data"
NAMES_MAIN = DATA_DIR / "counterside-names.json"
FAMILY_MAIN = DATA_DIR / "counterside-family.json"
NAMES_CHIBI = DATA_DIR / "counterside-chibi-names.json"
FAMILY_CHIBI = DATA_DIR / "counterside-chibi-family.json"

CACHE_DIR = Path(os.environ.get("CS_CACHE", "/srv/spine-assets/counterside"))
REPO_DIR = CACHE_DIR / "repo"
STATE_FILE = CACHE_DIR / "state.json"

SPARSE_PATTERNS = [
    "/dist/index.html",
    "/dist/assets/story_l2d/",
    "/dist/assets/login_screen/",
]


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 3600) -> str:
    p = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} -> exit {p.returncode}: {p.stderr.strip()[:400]}")
    return p.stdout


def load_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: object, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remote_head() -> str:
    out = run(["git", "ls-remote", REPO_URL, f"refs/heads/{BRANCH}"], timeout=60).strip()
    if not out:
        raise RuntimeError("git ls-remote tidak mengembalikan commit")
    return out.split()[0]


def ensure_repo(checkout: bool) -> str:
    if not (REPO_DIR / ".git").is_dir():
        REPO_DIR.mkdir(parents=True, exist_ok=True)
        log("clone parsial (blob:none) myrhhcaiah/counterside_reader...")
        run(
            ["git", "clone", "--filter=blob:none", "--no-checkout", "--depth", "1", "-q", REPO_URL, str(REPO_DIR)],
            timeout=600,
        )
        run(["git", "-C", str(REPO_DIR), "sparse-checkout", "init", "--no-cone"], timeout=60)
        run(["git", "-C", str(REPO_DIR), "sparse-checkout", "set", *SPARSE_PATTERNS], timeout=60)
        head = run(["git", "-C", str(REPO_DIR), "rev-parse", "HEAD"], timeout=60).strip()
        if checkout:
            log("checkout dist/assets/story_l2d & login_screen...")
            run(["git", "-C", str(REPO_DIR), "checkout", "-q", "-f", "HEAD"], timeout=3600)
        return head

    run(["git", "-C", str(REPO_DIR), "sparse-checkout", "set", *SPARSE_PATTERNS], timeout=60)
    run(["git", "-C", str(REPO_DIR), "fetch", "--depth", "1", "-q", "origin", BRANCH], timeout=600)
    head = run(["git", "-C", str(REPO_DIR), "rev-parse", "FETCH_HEAD"], timeout=60).strip()
    if checkout:
        log("checkout dist/assets/story_l2d & login_screen...")
        run(["git", "-C", str(REPO_DIR), "checkout", "-q", "-f", "FETCH_HEAD"], timeout=3600)
    return head


def is_chibi_folder(name: str) -> bool:
    low = name.lower()
    return low.startswith(("ab_unit_game_", "ui_cutscen_sd"))


def spine_dir_ok(d: Path) -> bool:
    if not d.is_dir():
        return False
    try:
        fs = [f for f in os.listdir(d) if (d / f).is_file() and (d / f).stat().st_size > 0]
    except OSError:
        return False
    has_json = any(f.lower().endswith(".json") for f in fs)
    has_atlas = any(f.lower().endswith(".atlas") for f in fs)
    has_img = any(f.lower().endswith((".png", ".webp", ".jpg")) for f in fs)
    return has_json and has_atlas and has_img


def is_valid_spine_json(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            head = f.read(512).decode("utf-8", "replace")
        # Tolak Unity Sprite dump JSON (m_AtlasName / m_AtlasRD)
        if '"m_AtlasRD"' in head or '"m_AtlasName"' in head:
            return False
        if '"skeleton"' in head or '"bones"' in head:
            return True
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and ("skeleton" in data or "bones" in data)
    except Exception:
        return False


def parse_atlas_pages(atlas_path: Path) -> list[str]:
    pages: list[str] = []
    try:
        for line in atlas_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s and ":" not in s and s.lower().endswith((".png", ".webp", ".jpg", ".jpeg")):
                pages.append(os.path.basename(s.replace("\\", "/")))
    except Exception:
        pass
    return pages


def sync_one_model(src_dir: Path, dst_dir: Path, force: bool = False) -> str:
    """Salin file Spine valid (JSON + Atlas + PNG halaman atlas) secara atomik."""
    files = sorted(f for f in os.listdir(src_dir) if (src_dir / f).is_file())
    atlases = [f for f in files if f.lower().endswith(".atlas")]
    jsons = [f for f in files if f.lower().endswith(".json") and is_valid_spine_json(src_dir / f)]
    if not atlases or not jsons:
        return "skipped"

    # Pilih atlas & json yang serasi bila ada beberapa
    atlas_stems = {os.path.splitext(a)[0].lower() for a in atlases}
    matched_jsons = [j for j in jsons if os.path.splitext(j)[0].lower() in atlas_stems]
    chosen_jsons = matched_jsons or jsons[:1]

    wanted_files: set[str] = set(chosen_jsons) | set(atlases)
    atlas_pages: set[str] = set()
    for a in atlases:
        atlas_pages.update(p.lower() for p in parse_atlas_pages(src_dir / a))

    pngs = [f for f in files if f.lower().endswith((".png", ".webp", ".jpg", ".jpeg"))]
    if atlas_pages:
        matched_pngs = [p for p in pngs if p.lower() in atlas_pages]
        wanted_files.update(matched_pngs or pngs)
    else:
        wanted_files.update(pngs)

    if not force and spine_dir_ok(dst_dir):
        existing = set(os.listdir(dst_dir))
        if wanted_files.issubset(existing):
            same_size = all(
                (dst_dir / f).stat().st_size == (src_dir / f).stat().st_size
                for f in wanted_files
            )
            if same_size:
                return "cached"

    stage = dst_dir.with_name(f".{dst_dir.name}.{threading.get_ident()}.part")
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    try:
        for fn in sorted(wanted_files):
            shutil.copy2(src_dir / fn, stage / fn)
        if dst_dir.exists():
            old = dst_dir.with_name(f".{dst_dir.name}.old.{threading.get_ident()}")
            shutil.rmtree(old, ignore_errors=True)
            os.replace(dst_dir, old)
            try:
                os.replace(stage, dst_dir)
                shutil.rmtree(old, ignore_errors=True)
            except Exception:
                os.replace(old, dst_dir)
                raise
        else:
            os.replace(stage, dst_dir)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return "written"


def extract_char_catalog(commit_ref: str) -> dict[str, str]:
    """Ambil peta `m_PrefabStr.lower()` -> `m_CharStr_ENG` dari bundle `dist/assets/index-*.js`."""
    idx_path = REPO_DIR / "dist" / "index.html"
    if not idx_path.is_file():
        return {}
    html = idx_path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'src="/assets/(index-[^"]+\.js)"', html)
    if not m:
        return {}
    js_name = m.group(1)
    js_text = run(["git", "-C", str(REPO_DIR), "show", f"{commit_ref}:dist/assets/{js_name}"], timeout=120)
    prefab_to_eng: dict[str, str] = {}
    for pref, eng in re.findall(r'm_PrefabStr:`([^`]+)`[^}]*?m_CharStr_ENG:`([^`]+)`', js_text):
        eng_c = eng.strip()
        if not eng_c or eng_c in ("???", "？？？"):
            continue
        prefab_to_eng.setdefault(pref.strip().lower(), eng_c)
    return prefab_to_eng


def _clean_variant_words(s: str) -> str:
    words = [w for w in re.split(r"[_\-]+", s.strip("_")) if w]
    return " ".join(w.upper() if w in {"x", "sd", "ui", "bg"} else w.capitalize() for w in words)


def build_metadata(
    main_folders: list[str],
    chibi_folders: list[str],
    prefab_to_eng: dict[str, str],
) -> dict[str, int]:
    # Urutkan prefix prefab terpanjang lebih dulu untuk pencocokan skin/varian
    sorted_prefabs = sorted(prefab_to_eng.items(), key=lambda kv: len(kv[0]), reverse=True)

    def resolve_folder(folder: str) -> tuple[str | None, str | None, str]:
        low = folder.lower()
        cat = "illust"
        stem = low
        for pfx, c_lbl in (
            ("ab_unit_illust_", "illust"),
            ("ab_unit_game_spine_", "chibi"),
            ("ab_fx_skill_cutin_", "cutin"),
            ("ab_ui_nkm_", "ui"),
            ("ab_login_screen_", "login"),
        ):
            if low.startswith(pfx):
                stem = low[len(pfx):]
                cat = c_lbl
                break

        # Exact match
        if stem in prefab_to_eng:
            return stem, prefab_to_eng[stem], cat

        # Prefix match dengan sisa suffix (skin/varian seperti _x_mas, _sports, _swim)
        for p_key, eng in sorted_prefabs:
            if len(p_key) >= 8 and stem.startswith(p_key + "_"):
                return p_key, eng, cat

        return None, None, cat

    def make_game_meta(folders: list[str], root_key: str, default_kind: str) -> tuple[dict, list]:
        names: dict[str, dict] = {}
        fam_groups: dict[str, list[tuple[tuple[int, str], str, str]]] = defaultdict(list)

        for folder in sorted(folders):
            base_key, eng_name, cat = resolve_folder(folder)
            if not eng_name or not base_key:
                continue
            low = folder.lower()
            stem = low
            for pfx in (
                "ab_unit_illust_",
                "ab_unit_game_spine_",
                "ab_fx_skill_cutin_",
                "ab_ui_nkm_",
                "ab_login_screen_",
            ):
                if low.startswith(pfx):
                    stem = low[len(pfx):]
                    break

            suffix = stem[len(base_key):].strip("_") if stem.startswith(base_key) else ""
            skin_lbl = _clean_variant_words(suffix) if suffix else ""

            if cat == "cutin":
                lbl = f"{skin_lbl} · Cut-in" if skin_lbl else "Cut-in"
                disp = f"{eng_name} ({lbl})"
                order = (2 if suffix else 1, folder)
                names[folder] = {
                    "name": disp,
                    "character": eng_name,
                    "skin": lbl,
                    "kind": "cutin",
                    "source": "counterside",
                }
                fam_groups[base_key].append((order, folder, lbl))
            elif skin_lbl:
                disp = f"{eng_name} — {skin_lbl}"
                order = (1, folder)
                names[folder] = {
                    "name": disp,
                    "character": eng_name,
                    "skin": skin_lbl,
                    "kind": f"{default_kind}_skin",
                    "source": "counterside",
                }
                fam_groups[base_key].append((order, folder, skin_lbl))
            else:
                names[folder] = {
                    "name": eng_name,
                    "character": eng_name,
                    "kind": default_kind,
                    "source": "counterside",
                }
                fam_groups[base_key].append(((0, folder), folder, "Base"))

        families: list[dict] = []
        for _bk, items in sorted(fam_groups.items()):
            items.sort(key=lambda x: x[0])
            members = [{"id": f"{root_key}/{fid}", "label": lbl} for _ord, fid, lbl in items]
            if len(members) >= 2:
                families.append({"root": members[0]["id"], "members": members})

        return names, families

    main_names, main_fams = make_game_meta(main_folders, "counterside", "hero")
    chibi_names, chibi_fams = make_game_meta(chibi_folders, "counterside-chibi", "chibi")

    save_json(NAMES_MAIN, main_names)
    save_json(FAMILY_MAIN, {"families": main_fams})
    save_json(NAMES_CHIBI, chibi_names)
    save_json(FAMILY_CHIBI, {"families": chibi_fams})

    return {
        "names_main": len(main_names),
        "families_main": len(main_fams),
        "names_chibi": len(chibi_names),
        "families_chibi": len(chibi_fams),
    }


def list_remote_folders(head: str) -> tuple[int, int]:
    out = run(
        ["git", "-C", str(REPO_DIR), "ls-tree", "-r", "--name-only", head, "dist/assets/story_l2d", "dist/assets/login_screen"],
        timeout=120,
    )
    by_dir: dict[str, set[str]] = defaultdict(set)
    for line in out.splitlines():
        parts = line.split("/")
        if len(parts) < 5:
            continue
        folder = parts[3]
        ext = os.path.splitext(parts[-1])[1].lower()
        if ext in (".json", ".atlas", ".png", ".webp"):
            by_dir[folder].add(ext)
    main_c = 0
    chibi_c = 0
    for folder, exts in by_dir.items():
        if {".json", ".atlas"}.issubset(exts):
            if is_chibi_folder(folder):
                chibi_c += 1
            else:
                main_c += 1
    return main_c, chibi_c


def cmd_self_check() -> int:
    head = remote_head()
    print(json.dumps({"ok": True, "game": "counterside", "repo": REPO_URL, "commit": head[:12]}, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    state = load_json(STATE_FILE, {}) or {}
    head = remote_head()
    have_main = sum(1 for d in os.listdir(OUT_MAIN) if not d.startswith((".", "_")) and spine_dir_ok(OUT_MAIN / d)) if OUT_MAIN.is_dir() else 0
    have_chibi = sum(1 for d in os.listdir(OUT_CHIBI) if not d.startswith((".", "_")) and spine_dir_ok(OUT_CHIBI / d)) if OUT_CHIBI.is_dir() else 0
    have = have_main + have_chibi

    meta_ok = all(p.is_file() for p in (NAMES_MAIN, FAMILY_MAIN, NAMES_CHIBI, FAMILY_CHIBI))
    if state.get("commit") == head and state.get("expected") and have >= int(state["expected"]) and meta_ok:
        print(
            json.dumps(
                {
                    "ok": True,
                    "game": "counterside",
                    "version": head[:12],
                    "changed": False,
                    "expected": int(state["expected"]),
                    "have": have,
                    "new": 0,
                    "missing": 0,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if (REPO_DIR / ".git").is_dir():
        ensure_repo(checkout=False)
        exp_main, exp_chibi = list_remote_folders(head)
        expected = exp_main + exp_chibi
    else:
        expected = int(state.get("expected") or 2051)

    missing = max(0, expected - have)
    changed = state.get("commit") != head or missing > 0 or not meta_ok
    print(
        json.dumps(
            {
                "ok": True,
                "game": "counterside",
                "version": head[:12],
                "changed": changed,
                "expected": expected,
                "have": have,
                "new": missing,
                "missing": missing,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_apply(workers: int, force: bool) -> int:
    t0 = time.time()
    head = ensure_repo(checkout=True)
    OUT_MAIN.mkdir(parents=True, exist_ok=True)
    OUT_CHIBI.mkdir(parents=True, exist_ok=True)

    tasks: list[tuple[Path, Path, str]] = []
    for sub in ("story_l2d", "login_screen"):
        base = REPO_DIR / "dist" / "assets" / sub
        if not base.is_dir():
            continue
        for name in sorted(os.listdir(base)):
            src = base / name
            if not src.is_dir() or name.startswith("."):
                continue
            dst = (OUT_CHIBI if is_chibi_folder(name) else OUT_MAIN) / name
            tasks.append((src, dst, "chibi" if is_chibi_folder(name) else "main"))

    log(f"menyalin/memverifikasi {len(tasks)} folder Counter:Side (commit {head[:12]})...")
    written = 0
    cached = 0
    skipped = 0
    errors: list[str] = []
    new_ids: list[str] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(sync_one_model, src, dst, force): (dst, kind) for src, dst, kind in tasks}
        for done, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            dst, kind = futs[fut]
            try:
                st = fut.result()
                if st == "written":
                    written += 1
                    prefix = "counterside-chibi" if kind == "chibi" else "counterside"
                    new_ids.append(f"{prefix}/{dst.name}")
                elif st == "cached":
                    cached += 1
                else:
                    skipped += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{dst.name}: {exc}")
            if done % 250 == 0 or done == len(tasks):
                log(f"  progres {done}/{len(tasks)} (baru={written}, tetap={cached}, skip={skipped}, gagal={len(errors)})")

    main_folders = sorted(d for d in os.listdir(OUT_MAIN) if not d.startswith((".", "_")) and spine_dir_ok(OUT_MAIN / d))
    chibi_folders = sorted(d for d in os.listdir(OUT_CHIBI) if not d.startswith((".", "_")) and spine_dir_ok(OUT_CHIBI / d))

    prefab_to_eng = extract_char_catalog(head)
    meta_stats = build_metadata(main_folders, chibi_folders, prefab_to_eng)
    log(
        f"metadata: main={meta_stats['names_main']} nama / {meta_stats['families_main']} family | "
        f"chibi={meta_stats['names_chibi']} nama / {meta_stats['families_chibi']} family"
    )

    have_total = len(main_folders) + len(chibi_folders)
    if not errors:
        save_json(
            STATE_FILE,
            {
                "commit": head,
                "expected": have_total,
                "main": len(main_folders),
                "chibi": len(chibi_folders),
                "updatedAt": int(time.time()),
            },
        )

    out = {
        "ok": len(errors) == 0,
        "game": "counterside",
        "version": head[:12],
        "expected": have_total,
        "have": have_total,
        "main_have": len(main_folders),
        "chibi_have": len(chibi_folders),
        "written": written,
        "new": written,
        "new_ids": sorted(new_ids)[:100],
        "skipped": skipped,
        "failed": len(errors),
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
        **meta_stats,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Counter:Side Spine updater (myrhhcaiah/counterside_reader)")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check()
    if args.check:
        return cmd_check()
    if args.apply:
        return cmd_apply(args.workers, args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
