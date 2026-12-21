#!/usr/bin/env python3
"""Live updater untuk Reverse: 1999 (Reverse1999 / CN dump ``myssal/Reverse-1999-CN-Asset``).

Sumber: repo GitHub komunitas ``myssal/Reverse-1999-CN-Asset`` (master).
Repo itu sudah berisi aset yang sudah diekstrak dari game:

  roles/<role>/<stem>_<variant>.skel + .atlas + .png   -> Spine 4.2.36 (battle)
  live2d/roles/<role>/<role>.moc3 + textures + motions -> Live2D Cubism 4
  mappings/*.json                                       -> nama CN + EN + skin
  singlebg/headicon_middle|headicon_monster/<id>.png    -> thumbnail potret

Repo aslinya ~20 GB, jadi --apply hanya men-checkout folder yang dipakai lewat
``git clone --filter=blob:none --sparse`` (partial clone). --check tidak
mengunduh blob sama sekali: cukup ``git fetch --depth 1`` (tree + commit) lalu
hitung target dari ``git ls-tree``.

Penggunaan:
    /srv/venv-spine/bin/python tools/reverse1999/update.py --check
    /srv/venv-spine/bin/python tools/reverse1999/update.py --apply [--only spine|l2d|all]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPO_URL = "https://github.com/myssal/Reverse-1999-CN-Asset.git"
BRANCH = "master"
OWNER_REPO = "myssal/Reverse-1999-CN-Asset"

OUT_SPINE = ROOT / "assets" / "reverse1999"
OUT_L2D = ROOT / "assets" / "reverse1999-l2d"
THUMBS_SPINE = ROOT / "public" / "thumbs" / "reverse1999"
THUMBS_L2D = ROOT / "public" / "thumbs" / "reverse1999-l2d"
CACHE = ROOT / "cache" / "reverse1999"
REPO_DIR = CACHE / "repo"
STATE_FILE = ROOT / "data" / "reverse1999-state.json"

NAMES_SPINE = ROOT / "data" / "reverse1999-names.json"
FAMILY_SPINE = ROOT / "data" / "reverse1999-family.json"
NAMES_L2D = ROOT / "data" / "reverse1999-l2d-names.json"
FAMILY_L2D = ROOT / "data" / "reverse1999-l2d-family.json"

# Subfolder repo yang dibutuhkan (cone-mode sparse-checkout).
SPARSE_META = ["mappings", "singlebg/headicon_middle", "singlebg/headicon_monster"]
SPARSE_SPINE = ["roles"]
SPARSE_L2D = ["live2d/roles"]

VARIANT_SUFFIXES = [
    ("_fight_special", "Special"),
    ("_fight", "Battle"),
    ("_room", "Dorm"),
    ("_ui", "UI"),
    ("_special", "Special"),
]


def log(msg: str) -> None:
    sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


# --------------------------------------------------------------------------- #
# util
# --------------------------------------------------------------------------- #
def run(cmd: list[str], cwd: str | None = None, timeout: int = 7200) -> str:
    p = subprocess.run(cmd, cwd=cwd, text=True, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} -> exit {p.returncode}: {p.stderr.strip()[:400]}")
    return p.stdout.strip()


def load_json(path: Path, default=None):
    try:
        return json.loads(path.read_text("utf8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", "utf8")
    os.replace(tmp, path)


def atomic_swap_dir(stage: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    old = dest.with_name(f".{dest.name}.old")
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)
    if dest.exists():
        os.replace(dest, old)
    os.replace(stage, dest)
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)


def dir_size(path: Path) -> int:
    total = 0
    for dp, _, fs in os.walk(path):
        for f in fs:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return total


# --------------------------------------------------------------------------- #
# git (partial clone + sparse checkout)
# --------------------------------------------------------------------------- #
def remote_head() -> str:
    out = run(["git", "ls-remote", REPO_URL, f"refs/heads/{BRANCH}"], timeout=60)
    if not out:
        raise RuntimeError("git ls-remote tidak mengembalikan apa-apa")
    return out.split()[0]


def _sparse_set(paths: list[str]) -> None:
    run(["git", "-C", str(REPO_DIR), "sparse-checkout", "set", "--skip-checks"] + paths)


def ensure_repo(sparse_paths: list[str], checkout: bool) -> str | None:
    """Pastikan partial clone ada, fetch master terbaru, (opsional) checkout."""
    if not (REPO_DIR / ".git").is_dir():
        REPO_DIR.parent.mkdir(parents=True, exist_ok=True)
        log("clone parsial (blob:none) repo Reverse-1999-CN-Asset...")
        run(["git", "clone", "--filter=blob:none", "--no-checkout", "--depth", "1",
             "-q", REPO_URL, str(REPO_DIR)])
        run(["git", "-C", str(REPO_DIR), "sparse-checkout", "init", "--cone"])
        _sparse_set(sparse_paths)
        head = run(["git", "-C", str(REPO_DIR), "rev-parse", "HEAD"])
        if checkout:
            run(["git", "-C", str(REPO_DIR), "checkout", "-q", "-f", "HEAD"], timeout=4 * 3600)
        return head

    _sparse_set(sparse_paths)
    run(["git", "-C", str(REPO_DIR), "fetch", "--depth", "1", "-q", "origin", BRANCH], timeout=600)
    head = run(["git", "-C", str(REPO_DIR), "rev-parse", "FETCH_HEAD"])
    if checkout:
        run(["git", "-C", str(REPO_DIR), "checkout", "-q", "-f", "FETCH_HEAD"], timeout=4 * 3600)
    return head


# --------------------------------------------------------------------------- #
# target discovery
# --------------------------------------------------------------------------- #
def model_id_spine(folder: str, stem: str, multi: bool) -> str:
    return f"reverse1999/{folder}#{stem}" if multi else f"reverse1999/{folder}"


def model_id_l2d(folder: str) -> str:
    return f"reverse1999-l2d/{folder}"


def variant_label(stem: str) -> str:
    low = stem.lower()
    for suf, label in VARIANT_SUFFIXES:
        if low.endswith(suf):
            return label
    return stem.split("_", 1)[-1] if "_" in stem else stem


def target_key(kind: str, folder: str) -> str:
    return f"{'reverse1999' if kind == 'spine' else 'reverse1999-l2d'}/{folder}"


def skel_version(path: Path) -> str:
    """Versi Spine dari header biner .skel (mis. '4.2' / '3.8')."""
    try:
        head = path.open("rb").read(64)
    except OSError:
        return ""
    m = re.search(rb"(\d+\.\d+)\.\d+", head)
    return m.group(1).decode() if m else ""


def filter_versions(folder_dir: Path, skels: list[str]) -> list[str]:
    """Buang skeleton yang versi Spine-nya beda dari mayoritas folder.

    Dump ini mencampur Spine 3.8.95 (room/ui/special lama) dengan 4.2.36 di
    folder yang sama, padahal atlasnya cuma satu (format 4.2). Skeleton 3.8
    tidak bisa dibaca atlas 4.2 (dan runtime 3.8 tidak terbaca atlas `bounds:`),
    jadi hanya versi mayoritas folder yang dipakai.
    """
    vers = {}
    for f in skels:
        vers[f] = skel_version(folder_dir / f)
    if not vers:
        return skels
    from collections import Counter
    major = Counter(v for v in vers.values() if v).most_common(1)
    if not major:
        return skels
    top = major[0][0]
    if not top.startswith("4."):
        # folder yang isinya cuma sisa Spine 3.8 (atlasnya format 4.2) dilewati
        return []
    keep = [f for f in skels if vers.get(f) == top]
    return keep or skels


def scan_spine_targets() -> list[dict]:
    base = REPO_DIR / "roles"
    out: list[dict] = []
    if not base.is_dir():
        return out
    for dp, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        skels = sorted(f for f in files if f.lower().endswith(".skel"))
        atlases = sorted(f for f in files if f.lower().endswith(".atlas"))
        if not (skels and atlases):
            continue
        folder = os.path.relpath(dp, base).replace(os.sep, "/")
        skels = filter_skels(folder, skels)
        skels = filter_versions(Path(dp), skels)
        if not skels:
            continue
        stems = [s[:-5] for s in skels]
        multi = len(skels) > 1
        ids = [model_id_spine(folder, st, multi) for st in stems]
        out.append({
            "kind": "spine", "folder": folder, "stems": stems, "ids": ids,
            "skels": skels, "atlases": atlases,
        })
    out.sort(key=lambda t: t["folder"])
    return out


def scan_l2d_targets() -> list[dict]:
    base = REPO_DIR / "live2d" / "roles"
    out: list[dict] = []
    if not base.is_dir():
        return out
    for name in sorted(os.listdir(base)):
        d = base / name
        if not d.is_dir():
            continue
        files = sorted(os.listdir(d))
        if any(f.lower().endswith(".moc3") for f in files):
            out.append({"kind": "l2d", "folder": name, "ids": [model_id_l2d(name)]})
    return out


def remote_targets(sha: str, kind: str) -> list[dict]:
    """Target list langsung dari tree git (tanpa blob) — untuk --check."""
    if kind == "spine":
        names = run(["git", "-C", str(REPO_DIR), "ls-tree", "-r", "--name-only", sha, "--", "roles"]).splitlines()
        groups: dict[str, dict] = {}
        for n in names:
            if not n.startswith("roles/"):
                continue
            parts = n.split("/")
            folder = "/".join(parts[1:-1])
            f = parts[-1]
            g = groups.setdefault(folder, {"skels": [], "atlases": 0})
            if f.lower().endswith(".skel"):
                g["skels"].append(f[:-5])
            elif f.lower().endswith(".atlas"):
                g["atlases"] += 1
        out = []
        for folder, g in groups.items():
            if not g["skels"] or not g["atlases"]:
                continue
            stems = [s + ".skel" for s in filter_skels(folder, [s + ".skel" for s in sorted(g["skels"])])]
            stems = [s[:-5] for s in stems]
            multi = len(stems) > 1
            out.append({
                "kind": "spine", "folder": folder, "stems": stems,
                "ids": [model_id_spine(folder, st, multi) for st in stems],
            })
        return out
    names = run(["git", "-C", str(REPO_DIR), "ls-tree", "-r", "--name-only", sha, "--", "live2d/roles"]).splitlines()
    folders = set()
    for n in names:
        if n.lower().endswith(".moc3") and n.startswith("live2d/roles/"):
            folders.add(n.split("/")[2])
    return [{"kind": "l2d", "folder": f, "ids": [model_id_l2d(f)]} for f in sorted(folders)]


# --------------------------------------------------------------------------- #
# atlas / model3 helpers
# --------------------------------------------------------------------------- #
def parse_atlas_pages(text: str) -> list[str]:
    pages: list[str] = []
    for raw in text.splitlines():
        if not raw.strip() or raw[:1] in (" ", "\t"):
            continue  # properti/region selalu menjorok
        s = raw.strip()
        if s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            if s not in pages:
                pages.append(s)
    return pages


def core_stem(stem: str) -> str:
    """Stem tanpa akhiran varian (mis. 300301_hujisheng_fight -> 300301_hujisheng)."""
    low = stem.lower()
    for suf, _ in VARIANT_SUFFIXES:
        if low.endswith(suf):
            return stem[: -len(suf)]
    return stem


def filter_skels(folder: str, skels: list[str]) -> list[str]:
    """Buang skeleton yang jelas milik model lain di folder yang sama.

    Contoh nyata: roles/v3a1_311303_alf menyimpan 311302_alf_fight.skel sisa
    model 311302; file itu rusak kalau diparse (string table null).
    """
    id6 = folder_id6(folder)
    if not id6:
        return skels
    out = []
    for f in skels:
        ids = re.findall(r"(?<!\d)(\d{6})(?!\d)", f)
        if ids and id6 not in ids:
            continue
        out.append(f)
    return out or skels


def pick_main_atlas(target: dict) -> str:
    """Atlase yang dipakai SEMUA skeleton di folder.

    Dump ini sering menyimpan atlas sisa (mis. 300301_hujisheng_room.atlas
    yang regionnya tidak cocok dengan skeleton apa pun di folder itu). Yang
    benar adalah atlas yang stem-nya = core stem skeleton, atau paling tidak
    stem-nya awalan salah satu skeleton. Server mem-pair skel tanpa stem-atlas
    yang sama ke atlas pertama, jadi cuma atlas ini yang boleh ikut disalin.
    """
    atlases = target["atlases"]
    cores = {core_stem(s) for s in target["stems"]}
    for a in atlases:
        if a[:-6] in cores:
            return a
    for a in atlases:
        st = a[:-6]
        if any(s.startswith(st) for s in target["stems"]):
            return a
    return atlases[0]


def spine_needed(target: dict) -> list[str]:
    """Daftar file (relatif folder) yang benar-benar dipakai viewer."""
    needed = list(target["skels"])
    at = pick_main_atlas(target)
    needed.append(at)
    src = REPO_DIR / "roles" / target["folder"] / at
    try:
        pages = parse_atlas_pages(src.read_text("utf8", errors="ignore"))
    except OSError:
        pages = []
    needed += pages
    # dedupe, buang yang tidak ada di repo
    out = []
    d = REPO_DIR / "roles" / target["folder"]
    for n in dict.fromkeys(needed):
        if (d / n).is_file():
            out.append(n)
    return out


def l2d_model3(target: dict) -> dict:
    d = REPO_DIR / "live2d" / "roles" / target["folder"]
    moc = next((f for f in sorted(os.listdir(d)) if f.lower().endswith(".moc3")), "")
    m3 = load_json(d / (moc[:-5] + ".model3.json")) if moc else None
    return {"dir": d, "moc": moc, "model3": m3 or {}}


def l2d_needed(target: dict) -> list[str]:
    info = l2d_model3(target)
    d, m3 = info["dir"], info["model3"]
    refs = (m3.get("FileReferences") or {})
    needed = [info["moc"]] if info["moc"] else []
    for t in refs.get("Textures") or []:
        if (d / t).is_file():
            needed.append(t)
    phys = refs.get("Physics")
    if phys and (d / phys).is_file():
        needed.append(phys)
    for sub in ("motions", "expressions"):
        sd = d / sub
        if sd.is_dir():
            for f in sorted(os.listdir(sd)):
                needed.append(f"{sub}/{f}")
    return needed


def target_sig(target: dict) -> str:
    d = REPO_DIR / ("roles" if target["kind"] == "spine" else "live2d/roles") / target["folder"]
    files = spine_needed(target) if target["kind"] == "spine" else l2d_needed(target)
    h = hashlib.sha1()
    for f in sorted(files):
        p = d / f
        h.update(f.encode())
        h.update(str(p.stat().st_size if p.is_file() else 0).encode())
    return h.hexdigest()[:16]


# --------------------------------------------------------------------------- #
# extraction
# --------------------------------------------------------------------------- #
def extract_spine(target: dict) -> None:
    folder = target["folder"]
    src = REPO_DIR / "roles" / folder
    dest = OUT_SPINE / folder
    stage = OUT_SPINE / f".{folder.replace('/', '__')}.{threading.get_ident()}.part"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        for name in spine_needed(target):
            sp = src / name
            dp = stage / name
            dp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sp, dp)
        atomic_swap_dir(stage, dest)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def extract_l2d(target: dict) -> None:
    folder = target["folder"]
    info = l2d_model3(target)
    src, m3, moc = info["dir"], info["model3"], info["moc"]
    dest = OUT_L2D / folder
    stage = OUT_L2D / f".{folder}.{threading.get_ident()}.part"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        if not moc:
            raise RuntimeError("moc3 tidak ditemukan")
        shutil.copy2(src / moc, stage / moc)
        # Tekstur diratakan ke root (scan server membaca file datar) dengan
        # nama stabil texture_NN.png seperti game Live2D lain di viewer ini.
        refs = (m3.get("FileReferences") or {})
        for i, t in enumerate(refs.get("Textures") or []):
            sp = src / t
            if sp.is_file():
                ext = sp.suffix.lower() or ".png"
                shutil.copy2(sp, stage / f"texture_{i:02d}{ext}")
        phys = refs.get("Physics")
        if phys and (src / phys).is_file():
            shutil.copy2(src / phys, stage / os.path.basename(phys))
        for sub in ("motions", "expressions"):
            sd = src / sub
            if sd.is_dir():
                (stage / sub).mkdir(exist_ok=True)
                for f in sorted(os.listdir(sd)):
                    shutil.copy2(sd / f, stage / sub / f)
        atomic_swap_dir(stage, dest)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def disk_ok(rec: dict) -> bool:
    kind, folder = rec["kind"], rec["folder"]
    if kind == "spine":
        d = OUT_SPINE / folder
        if not d.is_dir():
            return False
        names = {p.name for p in d.iterdir()}
        if not any(n.lower().endswith(".skel") for n in names):
            return False
        if not any(n.lower().endswith(".atlas") for n in names):
            return False
        return all(n in names for n in rec.get("skels", []))
    d = OUT_L2D / folder
    if not d.is_dir():
        return False
    names = {p.name for p in d.iterdir()}
    if not any(n.lower().endswith(".moc3") for n in names):
        return False
    return (d / "motions").is_dir() and any(n.startswith("texture_") for n in names)


# --------------------------------------------------------------------------- #
# metadata: nama + family + thumbnail
# --------------------------------------------------------------------------- #
def _load_mappings() -> tuple[dict, dict]:
    am = load_json(REPO_DIR / "mappings" / "ArcanistMap.json", []) or []
    gm = load_json(REPO_DIR / "mappings" / "GeneralMap.json", []) or []
    skins: dict[str, dict] = {}
    for a in am:
        arc_en = (a.get("nameEng") or a.get("name") or "").strip()
        arc_cn = (a.get("name") or "").strip()
        for s in a.get("live2d") or []:
            sid = str(s.get("id") or "")
            if not sid:
                continue
            skins[sid] = {
                "arc": arc_en or arc_cn,
                "arc_cn": arc_cn,
                "skin": (s.get("characterSkinNameEng") or "").strip() or (s.get("characterSkin") or "").strip(),
                "skin_cn": (s.get("characterSkin") or "").strip(),
            }
    monsters: dict[str, str] = {}
    for g in gm:
        gid = str(g.get("id") or "")
        if gid:
            monsters[gid] = (g.get("nameEng") or g.get("name") or "").strip()
    return skins, monsters


def folder_id6(folder: str) -> str:
    m = re.search(r"(?<!\d)(\d{6})(?!\d)", folder.split("/")[-1])
    return m.group(1) if m else ""


def fallback_name(folder: str) -> str:
    leaf = folder.split("/")[-1]
    leaf = re.sub(r"^(?:s\d+_|v\d+a\d+_)+", "", leaf)
    parts = [p for p in re.split(r"[_]+", leaf) if p]
    return " ".join(p.capitalize() if not re.search(r"\d", p) else p for p in parts) or leaf


def resolve_name(folder: str, skins: dict, monsters: dict) -> dict:
    id6 = folder_id6(folder)
    info = skins.get(id6)
    if info:
        skin = info["skin"]
        name = f"{info['arc']} — {skin}" if skin else info["arc"]
        return {"name": name, "character": info["arc"], "skin": skin or None, "id": id6, "group": f"arc:{info['arc'] or info['arc_cn']}"}
    if id6 in monsters:
        nm = monsters[id6] or id6
        return {"name": nm, "character": nm, "skin": None, "id": id6, "group": f"mon:{id6}"}
    nm = fallback_name(folder)
    return {"name": nm, "character": nm, "skin": None, "id": id6, "group": f"folder:{folder}"}


def build_metadata(state: dict) -> dict:
    """Tulis nama + family untuk Spine & Live2D dari state + mappings."""
    skins, monsters = _load_mappings()
    targets: dict = state.get("targets") or {}

    names_spine: dict[str, dict] = {}
    names_l2d: dict[str, dict] = {}
    fam_spine: dict[str, dict] = {}
    fam_l2d: dict[str, dict] = {}

    # ---- spine ----
    for key, rec in targets.items():
        if rec.get("kind") != "spine":
            continue
        folder = rec["folder"]
        leaf = folder.split("/")[-1]
        rn = resolve_name(folder, skins, monsters)
        stems = rec.get("stems") or []
        ids = rec.get("ids") or []
        variants = {st: variant_label(st) for st in stems}
        if leaf not in names_spine:
            names_spine[leaf] = {
                "name": rn["name"],
                "character": rn["character"],
                "skin": rn["skin"],
                "variants": variants,
                "source": "Reverse: 1999",
            }
        g = fam_spine.setdefault(rn["group"], {
            "name": rn["character"], "members": [], "root": None,
            "skins": set(),
        })
        for st, mid in zip(stems, ids):
            g["members"].append((mid, folder, rn["skin"], variants.get(st, st), st))
            g["skins"].add(rn["skin"] or "")
        if g["root"] is None and ids:
            # prefer varian battle/fight
            pick = next((mid for st, mid in zip(stems, ids) if st.lower().endswith("_fight")), ids[0])
            g["root"] = pick

    fam_spine_json = []
    for g in fam_spine.values():
        if len(g["members"]) < 2:
            continue
        multi_skin = len({m[2] for m in g["members"] if m[2]}) > 0 and len({m[1] for m in g["members"]}) > 1
        members = []
        for mid, folder, skin, vlabel, st in g["members"]:
            if multi_skin or (skin and len({m[2] for m in g["members"]}) > 1):
                label = f"{skin or 'Default'} · {vlabel}"
            else:
                label = vlabel
            members.append({"id": mid, "label": label})
        fam_spine_json.append({"name": g["name"], "root": g["root"], "members": members})

    # ---- l2d ----
    for key, rec in targets.items():
        if rec.get("kind") != "l2d":
            continue
        folder = rec["folder"]
        leaf = folder.split("/")[-1]
        rn = resolve_name(folder, skins, monsters)
        mid = (rec.get("ids") or [model_id_l2d(folder)])[0]
        names_l2d[leaf] = {
            "name": rn["name"],
            "character": rn["character"],
            "skin": rn["skin"],
            "source": "Reverse: 1999",
        }
        g = fam_l2d.setdefault(rn["group"], {"name": rn["character"], "members": [], "root": None})
        g["members"].append((mid, rn["skin"] or "Default"))
        if g["root"] is None:
            g["root"] = mid

    fam_l2d_json = []
    for g in fam_l2d.values():
        if len(g["members"]) < 2:
            continue
        members = [{"id": mid, "label": lbl} for mid, lbl in g["members"]]
        fam_l2d_json.append({"name": g["name"], "root": g["root"], "members": members})

    save_json(NAMES_SPINE, names_spine)
    save_json(FAMILY_SPINE, {"families": fam_spine_json})
    save_json(NAMES_L2D, names_l2d)
    save_json(FAMILY_L2D, {"families": fam_l2d_json})
    return {
        "names_spine": len(names_spine), "families_spine": len(fam_spine_json),
        "names_l2d": len(names_l2d), "families_l2d": len(fam_l2d_json),
    }


def _thumb_webp(src_png: Path, dst: Path) -> None:
    from PIL import Image
    im = Image.open(src_png).convert("RGBA")
    w, h = im.size
    side = min(w, h)
    x0 = (w - side) // 2
    y0 = (h - side) // 2
    im = im.crop((x0, y0, x0 + side, y0 + side))
    if side != 160:
        im = im.resize((160, 160), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="WEBP", quality=88)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp")
    tmp.write_bytes(buf.getvalue())
    os.replace(tmp, dst)


def build_thumbs(state: dict, force: bool = False) -> dict:
    src_mid = REPO_DIR / "singlebg" / "headicon_middle"
    src_mon = REPO_DIR / "singlebg" / "headicon_monster"
    targets: dict = state.get("targets") or {}
    out = {"spine": 0, "l2d": 0, "missing": 0}
    manifests = {"spine": {}, "l2d": {}}
    dirs = {"spine": THUMBS_SPINE, "l2d": THUMBS_L2D}
    for key, rec in targets.items():
        kind = rec.get("kind")
        folder = rec["folder"]
        id6 = folder_id6(folder)
        if not id6:
            out["missing"] += 1
            continue
        src = next((p for p in (src_mid / f"{id6}.png", src_mon / f"{id6}.png") if p.is_file()), None)
        if src is None:
            out["missing"] += 1
            continue
        fname = folder.replace("/", "__") + ".webp"
        dst = dirs[kind] / fname
        if force or not dst.is_file() or dst.stat().st_size < 100:
            try:
                _thumb_webp(src, dst)
            except Exception as exc:  # noqa: BLE001
                log(f"  thumb gagal {folder}: {exc}")
                out["missing"] += 1
                continue
        for mid in rec.get("ids") or []:
            manifests[kind][mid] = fname
        out[kind] += 1
    for kind in ("spine", "l2d"):
        save_json(dirs[kind] / "_manifest.json", manifests[kind])
        used = set(manifests[kind].values())
        try:
            for f in os.listdir(dirs[kind]):
                if f.endswith(".webp") and f not in used:
                    (dirs[kind] / f).unlink(missing_ok=True)
        except OSError:
            pass
    return out


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def _sparse_for(only: str, with_thumbs: bool) -> list[str]:
    paths = list(SPARSE_META if with_thumbs else ["mappings"])
    if only in ("all", "spine"):
        paths += SPARSE_SPINE
    if only in ("all", "l2d"):
        paths += SPARSE_L2D
    return paths


def cmd_check(only: str) -> int:
    st = load_state()
    try:
        head = remote_head()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "game": "reverse1999", "error": str(exc)}, ensure_ascii=False))
        return 1

    targets_state = st.get("targets") or {}
    expected = sum(len(r.get("ids") or []) for r in targets_state.values()
                   if only == "all" or r.get("kind") == only)

    if st.get("commit") == head and expected:
        # commit sama: cukup cek disk (cepat, tanpa jaringan tambahan)
        have = 0
        missing = 0
        for rec in targets_state.values():
            if only != "all" and rec.get("kind") != only:
                continue
            if disk_ok(rec):
                have += len(rec.get("ids") or [])
            else:
                missing += len(rec.get("ids") or [])
        print(json.dumps({
            "ok": True, "game": "reverse1999", "version": head[:12],
            "changed": missing > 0, "expected": expected, "have": have,
            "missing": missing, "new": missing,
        }, ensure_ascii=False))
        return 0

    # commit berbeda (atau state belum ada): hitung target dari tree remote
    try:
        ensure_repo(_sparse_for(only, with_thumbs=False), checkout=False)
        kinds = ["spine", "l2d"] if only == "all" else [only]
        rem: list[dict] = []
        for k in kinds:
            rem += remote_targets(head, k)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": True, "game": "reverse1999", "version": head[:12],
                          "changed": True, "expected": expected, "have": expected,
                          "missing": 0, "new": 0, "note": f"tree gagal: {exc}"}, ensure_ascii=False))
        return 0

    known = {target_key(r["kind"], r["folder"]) for r in targets_state.values()}
    exp = 0
    new = 0
    have = 0
    for t in rem:
        n = len(t["ids"])
        exp += n
        k = target_key(t["kind"], t["folder"])
        rec = targets_state.get(k)
        if k in known and rec and disk_ok(rec):
            have += n
        else:
            new += n
    changed = new > 0 or st.get("commit") != head
    print(json.dumps({
        "ok": True, "game": "reverse1999", "version": head[:12],
        "changed": changed, "expected": exp, "have": have,
        "missing": max(0, exp - have), "new": new,
    }, ensure_ascii=False))
    return 0


def load_state() -> dict:
    st = load_json(STATE_FILE, {}) or {}
    if not isinstance(st, dict):
        st = {}
    st.setdefault("targets", {})
    return st


def save_state(st: dict) -> None:
    st["updatedAt"] = int(time.time())
    save_json(STATE_FILE, st)


def cmd_apply(only: str, limit: int, force: bool, workers: int,
              skip_thumbs: bool, skip_meta: bool) -> int:
    st = load_state()
    targets_state: dict = st["targets"]
    with_thumbs = not skip_thumbs
    head = ensure_repo(_sparse_for(only, with_thumbs), checkout=True)
    log(f"Reverse: 1999 commit {head[:12]}")

    targets: list[dict] = []
    if only in ("all", "spine"):
        targets += scan_spine_targets()
    if only in ("all", "l2d"):
        targets += scan_l2d_targets()
    log(f"target: {len(targets)} (spine={sum(1 for t in targets if t['kind']=='spine')}, "
        f"l2d={sum(1 for t in targets if t['kind']=='l2d')})")

    # Target yang hilang dari repo (mis. folder 3.8 yang kini dilewati) dibuang
    # dari state + disk supaya model rusak tidak tertinggal di pustaka.
    included = {"spine", "l2d"} if only == "all" else {only}
    present = {target_key(t["kind"], t["folder"]) for t in targets}
    purged: list[str] = []
    for k in list(targets_state):
        rec = targets_state[k]
        if rec.get("kind") in included and k not in present:
            d = (OUT_SPINE if rec.get("kind") == "spine" else OUT_L2D) / rec["folder"]
            shutil.rmtree(d, ignore_errors=True)
            del targets_state[k]
            purged.append(k)
    if purged:
        log(f"dibuang (tidak ada lagi di sumber): {len(purged)}")

    pending: list[dict] = []
    have = 0
    for t in targets:
        key = target_key(t["kind"], t["folder"])
        rec_old = targets_state.get(key)
        seq = t.get("stems") if t["kind"] == "spine" else t.get("ids")
        t["sig"] = target_sig(t)
        if (not force and rec_old and rec_old.get("sig") == t["sig"] and disk_ok(rec_old)):
            have += 1
            continue
        pending.append(t)

    if limit > 0:
        pending = pending[:limit]
    log(f"terkini={have}, antrean={len(pending)}")

    errors: list[str] = []
    written = 0
    new_ids: list[str] = []
    t0 = time.time()

    def work(t: dict) -> str:
        if t["kind"] == "spine":
            extract_spine(t)
        else:
            extract_l2d(t)
        return t["folder"]

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(work, t): t for t in pending}
        for fut in futs:
            t = futs[fut]
            try:
                fut.result()
                key = target_key(t["kind"], t["folder"])
                if key not in targets_state:
                    new_ids += t["ids"]
                targets_state[key] = {
                    "kind": t["kind"], "folder": t["folder"], "sig": t["sig"],
                    "stems": t.get("stems") or [], "ids": t["ids"],
                    "skels": t.get("skels") or [],
                }
                written += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{t['kind']} {t['folder']}: {exc}")
                log(f"  GAGAL {t['folder']}: {exc}")

    if not skip_meta:
        meta = build_metadata(st)
    else:
        meta = {}
    thumbs = {"spine": 0, "l2d": 0, "missing": 0}
    if with_thumbs:
        thumbs = build_thumbs(st, force=force)

    if not errors or written:
        st["commit"] = head
    save_state(st)

    expected = len(targets)
    have_total = int(have) + written
    out = {
        "ok": len(errors) == 0,
        "game": "reverse1999",
        "version": head[:12],
        "expected": expected,
        "have": have_total,
        "missing": max(0, expected - have_total),
        "written": written,
        "new": len(new_ids),
        "new_ids": sorted(new_ids)[:40],
        "failed": len(errors),
        "errors": errors[:20],
        "elapsed": round(time.time() - t0, 1),
        **meta,
        "thumbs": thumbs,
        "expected_spine": sum(1 for t in targets if t["kind"] == "spine"),
        "expected_l2d": sum(1 for t in targets if t["kind"] == "l2d"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Reverse: 1999 updater (Spine battle + Live2D arcanist)")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--only", choices=("all", "spine", "l2d"), default="all")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--skip-thumbs", action="store_true")
    ap.add_argument("--skip-meta", action="store_true")
    args = ap.parse_args()
    if args.check:
        return cmd_check(args.only)
    if args.apply:
        return cmd_apply(args.only, args.limit, args.force, args.workers,
                         args.skip_thumbs, args.skip_meta)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
