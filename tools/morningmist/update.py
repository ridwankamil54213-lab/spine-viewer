#!/usr/bin/env python3
"""Pembaru Live2D '猫语：邂逅晨雾' (Morning Mist).

Sumber: github.com/violet-wdream/GamesArchive, folder
`MorningMist/File/Live2D/` (5 scene Cubism 4: .moc3 + model3.json +
textures + motions). Nama game cocok dengan youdianse.com/game/detail/360.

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
DEST = ROOT / "assets" / "morningmist"
DATA = ROOT / "data"
THUMBS = ROOT / "public" / "thumbs" / "morningmist"

STATE_DIR = Path(os.environ.get("MORNINGMIST_STATE_DIR", "/srv/spine-assets/morningmist-update"))
STATE_FILE = STATE_DIR / "state.json"
CACHE = STATE_DIR / "repo"

REPO = "https://github.com/violet-wdream/GamesArchive.git"
BRANCH = "main"
SPARSE = ["MorningMist/File/Live2D/"]
LABEL = "猫语：邂逅晨雾"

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

def remote_head() -> str:
    out = run(["git", "ls-remote", REPO, "HEAD"], capture=True).stdout
    for line in out.splitlines():
        if "\t" in line:
            return line.split("\t", 1)[0].strip()
    raise RuntimeError("git ls-remote tidak mengembalikan HEAD")

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

def save_state(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.part")
    tmp.write_text(json.dumps(d, indent=1, sort_keys=True, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)

def ensure_clone(head: str) -> None:
    if not (CACHE / ".git").exists():
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        log(f"clone {REPO} -> {CACHE}")
        run(["git", "clone", "--filter=blob:none", "--no-checkout", "--depth", "1",
             "--sparse", "--branch", BRANCH, REPO, str(CACHE)])
    run(["git", "fetch", "--depth", "1", "origin", head], cwd=CACHE)
    run(["git", "checkout", "-f", head], cwd=CACHE)
    run(["git", "sparse-checkout", "set", "--no-cone", *SPARSE], cwd=CACHE)
    run(["git", "checkout", "-f", head], cwd=CACHE)

def slug(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", str(s)).strip("-").lower()
    return s or "scene"

def leaf_for(rel: Path) -> str:
    name = rel.name
    m = re.search(r"(\d+(?:[._-]\d+)*)", name)
    num = m.group(1) if m else name
    return "scene-" + slug(num)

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

def copy_model(src: Path, dst: Path) -> bool:
    dst.mkdir(parents=True, exist_ok=True)
    moc = sorted(src.glob("*.moc3"))
    if not moc:
        return False
    model_json = src / (moc[0].stem + ".model3.json")
    if not model_json.exists():
        return False
    shutil.copy2(moc[0], dst / "model.moc3")
    try:
        doc = json.loads(model_json.read_text(encoding="utf-8"))
    except Exception:
        return False
    refs = doc.setdefault("FileReferences", {})
    refs["Moc"] = "model.moc3"
    textures = []
    src_textures = sorted((src / "textures").glob("*")) + sorted(src.glob("texture_*"))
    for i, tex in enumerate(x for x in src_textures if x.is_file()):
        ext = tex.suffix.lower() or ".png"
        name = f"texture{i}{ext}"
        shutil.copy2(tex, dst / name)
        textures.append(name)
    if textures:
        refs["Textures"] = textures
    (dst / "model.model3.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    for sub in ("motions", "expressions"):
        s = src / sub
        if s.is_dir():
            shutil.copytree(s, dst / sub, dirs_exist_ok=True)
    return True


def apply(head: str) -> int:
    log("siapkan cache sparse MorningMist/File/Live2D")
    ensure_clone(head)
    src_root = CACHE / "MorningMist" / "File" / "Live2D"
    if not src_root.is_dir():
        raise RuntimeError("folder Live2D tidak ada di repo")

    staging = STATE_DIR / "stage"
    if staging.exists():
        shutil.rmtree(staging)
    stage_assets = staging / "assets" / "morningmist"
    stage_thumbs = staging / "thumbs" / "morningmist"
    stage_data = staging / "data"
    stage_assets.mkdir(parents=True)
    stage_thumbs.mkdir(parents=True)
    stage_data.mkdir(parents=True)

    name_map: dict[str, dict] = {}
    manifest: dict[str, str] = {}
    families: list[dict] = []
    members: list[dict] = []
    picked = 0
    for d in sorted(p for p in src_root.iterdir() if p.is_dir()):
        moc = sorted(d.glob("*.moc3"))
        if not moc or not (d / (moc[0].stem + ".model3.json")).exists():
            continue
        leaf = leaf_for(d)
        if not copy_model(d, stage_assets / leaf):
            continue
        mid = f"morningmist/{leaf}"
        label = f"{LABEL} — {d.name}"
        name_map[leaf] = {"name": label, "character": LABEL,
                          "skin": d.name, "source": "violet-wdream/GamesArchive"}
        families.append({"name": LABEL, "root": mid, "members": [{"id": mid, "label": d.name}]})
        members.append({"id": mid, "label": d.name})
        tex = sorted((stage_assets / leaf).glob("texture*.png")) or sorted((stage_assets / leaf).glob("*.png"))
        if tex and thumb_from_texture(tex[0], stage_thumbs / f"{leaf}.png"):
            manifest[mid] = f"morningmist/{leaf}.png"
        picked += 1
    if not picked:
        raise RuntimeError("tidak ada model Live2D yang bisa dipasang")
    # Satu family gabungan supaya model gampang dibandingkan.
    families.append({"name": name_map[members[0]["id"].split("/")[-1]]["name"], "root": members[0]["id"], "members": members})

    (stage_data / "morningmist-names.json").write_text(
        json.dumps(name_map, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    (stage_data / "morningmist-family.json").write_text(
        json.dumps({"families": families}, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    (stage_thumbs / "_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")

    log(f"pasang {picked} model, {len(manifest)} thumbnail")
    for src, dst in ((stage_assets, DEST), (stage_thumbs, THUMBS),
                     (stage_data / "morningmist-names.json", DATA / "morningmist-names.json"),
                     (stage_data / "morningmist-family.json", DATA / "morningmist-family.json")):
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        shutil.move(str(src), str(dst))
    shutil.rmtree(staging, ignore_errors=True)

    save_state({"head": head, "appliedAt": int(time.time()), "models": picked,
                "thumbs": len(manifest)})
    return picked

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    if args.check == args.apply:
        ap.error("pilih salah satu: --check atau --apply")
    state = load_state()
    try:
        head = remote_head()
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    has_update = head != state.get("head") or not DEST.exists()
    result = {"ok": True, "game": "morningmist", "head": head,
              "installedHead": state.get("head"), "hasUpdate": has_update}
    if args.check:
        disk_n = sum(1 for _ in DEST.glob("*/*.moc3")) if DEST.exists() else 0
        have_n = state.get("models") or disk_n
        result.update({"expected": have_n, "have": have_n,
                       "new": 1 if has_update else 0,
                       "message": "Ada pembaruan Morning Mist." if has_update
                                  else "Morning Mist sudah mutakhir."})
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    if not has_update and DEST.exists() and not args.force:
        n = sum(1 for _ in DEST.glob("*/*.moc3")) if DEST.exists() else 0
        result.update({"expected": n, "have": n, "new": 0, "added": 0,
                       "message": "Sudah mutakhir; tidak ada unduhan."})
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    try:
        n = apply(head)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    result.update({"expected": n, "have": n, "added": n, "new": n,
                   "new_models": [d.name for d in sorted(DEST.iterdir()) if d.is_dir()],
                   "message": f"Terpasang {n} model Live2D {LABEL}."})
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0

if __name__ == "__main__":
    sys.exit(main())
