#!/usr/bin/env python3
"""Pembaru Girls' Frontline Live2D (gfl-live2d).

Sumber: github.com/steve1316/gfl-archive-assets (diperbarui harian), folder
`live2d/` berisi model Cubism 4 siap pakai (.moc3 + tekstur + motions).
Nama karakter/skin diambil dari repo pendamping `steve1316/gfl-archive`
(`src/data/dolls-*.json`, `fairies.json`, `hocs.json`).

Viewer Spine Stage cuma memuat SATU berkas .moc3 per folder. Karena beberapa
folder fairy/HOC mengirim tiga "form" dalam satu direktori, pembaru ini
memecahnya jadi satu folder per form, menyalin tekstur + motions bersama.

Pemakaian:
    /srv/venv-spine/bin/python tools/gfl-live2d/update.py --check
    /srv/venv-spine/bin/python tools/gfl-live2d/update.py --apply

Output JSON ke stdout (kontrak /api/update/<game>), progres ke stderr.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "assets"
DEST = ASSETS / "gfl-live2d"
DATA = ROOT / "data"
THUMBS = ROOT / "public" / "thumbs" / "gfl-live2d"

STATE_DIR = Path(os.environ.get("GFL_L2D_STATE_DIR", "/srv/spine-assets/gfl-live2d-update"))
STATE_FILE = STATE_DIR / "state.json"
CACHE = STATE_DIR / "assets-repo"
META_CACHE = STATE_DIR / "gfl-archive"

ASSET_REPO = "https://github.com/steve1316/gfl-archive-assets.git"
META_REPO = "https://github.com/steve1316/gfl-archive.git"
BRANCH = "main"

UA = "spine-viewer/gfl-live2d updater"


def log(msg: str) -> None:
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def run(cmd, *, cwd=None, capture=False):
    p = subprocess.run(cmd, cwd=cwd, text=True, check=False,
                       stdout=subprocess.PIPE if capture else None,
                       stderr=subprocess.PIPE if capture else None)
    if p.returncode != 0:
        msg = (p.stderr or "") if capture else ""
        raise RuntimeError(f"perintah gagal ({p.returncode}): {' '.join(cmd)}\n{msg[-500:]}")
    return p


def remote_head(url: str) -> str:
    out = run(["git", "ls-remote", url, "HEAD"], capture=True).stdout
    for line in out.splitlines():
        if "\t" in line:
            return line.split("\t", 1)[0].strip()
    raise RuntimeError("git ls-remote tidak mengembalikan HEAD")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.part")
    tmp.write_text(json.dumps(d, indent=1, sort_keys=True))
    os.replace(tmp, STATE_FILE)


def ensure_clone(path: Path, url: str, sparse: list[str], head: str, branch: str = BRANCH) -> None:
    """Clone/fetch sparse tepat pada commit `head`."""
    if not (path / ".git").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        log(f"clone {url} -> {path}")
        run(["git", "clone", "--filter=blob:none", "--no-checkout", "--depth", "1",
             "--sparse", "--branch", branch, url, str(path)])
    run(["git", "fetch", "--depth", "1", "origin", head], cwd=path)
    run(["git", "checkout", "-f", head], cwd=path)
    run(["git", "sparse-checkout", "set", "--no-cone", *sparse], cwd=path)
    run(["git", "checkout", "-f", head], cwd=path)


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(s)).strip("-") or "x"


def load_names(meta: Path) -> tuple[dict, dict]:
    """Kembalikan name-by-leaf dan family payload."""
    doll_names: dict[int, str] = {}
    skin_names: dict[int, str] = {}
    for f in sorted((meta / "src" / "data").glob("dolls-*.json")):
        try:
            rows = json.loads(f.read_text())
        except Exception:
            continue
        for rec in rows:
            for k in ("normal", "mod"):
                r = rec.get(k) or {}
                if r.get("id") and r.get("name"):
                    doll_names[int(r["id"])] = str(r["name"])
            sk = rec.get("skins") or {}
            ids = sk.get("skin_ids") or []
            names = sk.get("skin_names") or []
            for i, sid in enumerate(ids):
                try:
                    sid_i = int(sid)
                except Exception:
                    continue
                if i < len(names):
                    skin_names[sid_i] = str(names[i]).strip('"')
    fairy_names: dict[int, str] = {}
    try:
        for x in json.loads((meta / "src" / "data" / "fairies.json").read_text()).get("items", []):
            if x.get("id") and x.get("name"):
                fairy_names[int(x["id"])] = str(x["name"])
    except Exception:
        pass
    hoc_names: dict[int, str] = {}
    try:
        for x in json.loads((meta / "src" / "data" / "hocs.json").read_text()).get("items", []):
            if x.get("id") and x.get("name"):
                hoc_names[int(x["id"])] = str(x["name"])
    except Exception:
        pass
    return {"doll": doll_names, "skin": skin_names,
            "fairy": fairy_names, "hoc": hoc_names}


def thumb_from_texture(src: Path, dst: Path) -> bool:
    try:
        from PIL import Image
        with Image.open(src) as im:
            im.seek(0)
            im = im.convert("RGBA")
            alpha = im.getchannel("A")
            bbox = alpha.getbbox()
            if bbox:
                x0, y0, x1, y1 = bbox
                pad = max(2, int(min(x1 - x0, y1 - y0) * 0.03))
                im = im.crop((max(0, x0 - pad), max(0, y0 - pad),
                              min(im.width, x1 + pad), min(im.height, y1 + pad)))
            im.thumbnail((320, 320), Image.LANCZOS)
            dst.parent.mkdir(parents=True, exist_ok=True)
            im.save(dst, "PNG", optimize=True)
            return True
    except Exception as e:
        log(f"thumbnail gagal untuk {src.name}: {e}")
        return False


def collect_models(src_root: Path):
    """Yield (leaf_id, source_dir, chosen_moc3, extra_name, family_key)."""
    for moc in sorted(src_root.rglob("*.moc3")):
        d = moc.parent
        rel = d.relative_to(src_root).as_posix()
        parts = rel.split("/")
        if parts[0] == "tdolls" and len(parts) >= 4:
            doll = parts[1]
            mode = parts[2]           # base | mod
            skin = parts[3]           # base atau skin id
            variant = parts[4] if len(parts) >= 5 else "normal"
            leaf = f"tdoll-{doll}-{mode}-{skin}-{variant}"
            fam = f"tdoll-{doll}"
            extra = f"{mode} · {skin} · {variant}"
        elif parts[0] == "fairies" and len(parts) >= 2:
            fid = parts[1]
            form = re.sub(r"[^A-Za-z0-9]+", "", moc.stem).lower() or "form"
            leaf = f"fairy-{fid}-{form}"
            fam = f"fairy-{fid}"
            extra = form
        elif parts[0] == "hocs" and len(parts) >= 2:
            leaf = f"hoc-{parts[1]}"
            fam = f"hoc-{parts[1]}"
            extra = ""
        else:
            leaf = slug(rel.replace("/", "-"))
            fam = leaf
            extra = ""
        yield slug(leaf), d, moc.name, extra, slug(fam)


def copy_model(d: Path, moc_name: str, out: Path) -> Path | None:
    out.mkdir(parents=True, exist_ok=True)
    # Semua file root (texture, model3.json, physics) ikut, KECUALI moc3 lain
    # supaya scanner viewer tidak melihat beberapa skeleton dalam satu folder.
    for p in sorted(d.iterdir()):
        if p.is_file():
            if p.suffix.lower() == ".moc3" and p.name != moc_name:
                continue
            shutil.copy2(p, out / p.name)
    mdir = d / "motions"
    if mdir.is_dir():
        shutil.copytree(mdir, out / "motions", dirs_exist_ok=True)
    edir = d / "expressions"
    if edir.is_dir():
        shutil.copytree(edir, out / "expressions", dirs_exist_ok=True)
    copied = out / moc_name
    return copied if copied.exists() else None


def apply(asset_head: str, meta_head: str) -> int:
    log("siapkan cache repo aset (sparse live2d/)")
    ensure_clone(CACHE, ASSET_REPO, ["live2d/"], asset_head, BRANCH)
    log("siapkan cache metadata gfl-archive (sparse src/data)")
    ensure_clone(META_CACHE, META_REPO, ["src/data/"], meta_head, "master")
    names = load_names(META_CACHE)

    staging = STATE_DIR / "stage"
    if staging.exists():
        shutil.rmtree(staging)
    stage_assets = staging / "assets" / "gfl-live2d"
    stage_thumbs = staging / "thumbs" / "gfl-live2d"
    stage_data = staging / "data"
    stage_assets.mkdir(parents=True)
    stage_thumbs.mkdir(parents=True)
    stage_data.mkdir(parents=True)

    name_map: dict[str, dict] = {}
    fam_groups: dict[str, list[dict]] = {}
    manifest: dict[str, str] = {}
    picked = 0
    for leaf, srcdir, moc_name, extra, fam in collect_models(CACHE / "live2d"):
        if not copy_model(srcdir, moc_name, stage_assets / leaf):
            continue
        mid = f"gfl-live2d/{leaf}"
        thumb_file = f"{leaf}.png"
        tex = sorted((stage_assets / leaf).glob("*.webp")) or sorted((stage_assets / leaf).glob("*.png"))
        if tex and thumb_from_texture(tex[0], stage_thumbs / thumb_file):
            manifest[mid] = f"gfl-live2d/{thumb_file}"
        # Nama tampilan
        parts = leaf.split("-")
        tdoll_m = re.fullmatch(r"tdoll-([A-Za-z0-9]+)-(base|mod)-([A-Za-z0-9]+)-(normal|damaged)", leaf)
        fairy_m = re.fullmatch(r"fairy-([A-Za-z0-9]+)-([A-Za-z0-9]+)", leaf)
        hoc_m = re.fullmatch(r"hoc-([A-Za-z0-9]+)", leaf)
        if tdoll_m:
            doll, mode, skin, variant = tdoll_m.groups()
            base = names["doll"].get(int(doll) if doll.isdigit() else -1, f"T-Doll {doll}")
            if mode == "mod" and not base.endswith(" MOD"):
                base += " MOD"
            skin_label = names["skin"].get(int(skin) if skin.isdigit() else -1, skin)
            label = f"{base} — {skin_label} · {variant.title()}"
        elif fairy_m:
            fid, form = fairy_m.groups()
            base = names["fairy"].get(int(fid) if fid.isdigit() else -1, f"Fairy {fid}")
            label = f"{base} — {form.upper()}"
        elif hoc_m:
            hid = hoc_m.group(1)
            base = names["hoc"].get(int(hid) if hid.isdigit() else -1, f"HOC {hid}")
            label = base
        else:
            label = extra or leaf
        name_map[leaf] = {"name": label, "character": label.split(" — ")[0],
                          "skin": extra or None, "source": "gfl-archive"}
        fam_groups.setdefault(fam, []).append({"id": mid, "label": extra or label})
        picked += 1

    families = []
    for key, members in fam_groups.items():
        if len(members) < 2:
            continue
        root = members[0]["id"]
        families.append({"name": name_map[root.split("/")[-1]]["character"],
                         "root": root, "members": members})

    (stage_data / "gfl-live2d-names.json").write_text(
        json.dumps(name_map, ensure_ascii=False, indent=1, sort_keys=True))
    (stage_data / "gfl-live2d-family.json").write_text(
        json.dumps({"families": families}, ensure_ascii=False, indent=1, sort_keys=True))
    (stage_thumbs / "_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True))

    log(f"pasang {picked} model, {len(families)} family, {len(manifest)} thumbnail")
    # Swap root satu per satu. Root ini eksklusif pembaru, aman dihapus.
    for src, dst in ((stage_assets, DEST), (stage_thumbs, THUMBS),
                     (stage_data / "gfl-live2d-names.json", DATA / "gfl-live2d-names.json"),
                     (stage_data / "gfl-live2d-family.json", DATA / "gfl-live2d-family.json")):
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        shutil.move(str(src), str(dst))
    shutil.rmtree(staging, ignore_errors=True)

    save_state({"assetHead": asset_head, "metaHead": meta_head,
                "appliedAt": int(time.time()), "models": picked,
                "families": len(families), "thumbs": len(manifest)})
    return picked


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true", help="paksa pasang ulang walau commit sama")
    args = ap.parse_args()
    if args.check == args.apply:
        ap.error("pilih salah satu: --check atau --apply")
    result = {"ok": True, "game": "gfl-live2d"}
    state = load_state()
    try:
        a_head = remote_head(ASSET_REPO)
        m_head = remote_head(META_REPO)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    result.update({"assetHead": a_head, "metaHead": m_head,
                   "installedAssetHead": state.get("assetHead"),
                   "installedMetaHead": state.get("metaHead")})
    has_update = (a_head != state.get("assetHead") or
                  m_head != state.get("metaHead") or not DEST.exists())
    result["hasUpdate"] = has_update
    if args.check:
        disk_n = sum(1 for _ in DEST.rglob("*.moc3")) if DEST.exists() else 0
        have_n = state.get("models") or disk_n
        result["message"] = ("Ada pembaruan Girls' Frontline Live2D." if has_update
                             else "Girls' Frontline Live2D sudah mutakhir.")
        result.setdefault("expected", have_n)
        result.setdefault("have", have_n)
        result.setdefault("new", 1 if has_update else 0)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    if not has_update and DEST.exists() and not args.force:
        n = sum(1 for _ in DEST.rglob("*.moc3")) if DEST.exists() else 0
        result.update({"expected": n, "have": n, "new": 0, "added": 0,
                       "message": "Sudah mutakhir; tidak ada unduhan."})
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    try:
        n = apply(a_head, m_head)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    result.update({"expected": n, "have": n, "added": n, "new": n,
                   "new_models": [d.name for d in sorted(DEST.iterdir()) if d.is_dir()],
                   "message": f"Terpasang {n} model Live2D Girls' Frontline."})
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
