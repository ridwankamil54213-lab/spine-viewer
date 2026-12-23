#!/srv/venv-spine/bin/python
"""Pembaru & ekstraktor aset Spine CODE//NEXIA (Doubao Technology / EroLabs, gameId=362).

Sumber:
  1. Manifest & bundle YooAsset `DefaultPackage` terbaru dari Redroid (`redroid11`)
     `/sdcard/Android/data/com.slimegame.codenexia.erolabs/files/DefaultPackage/`.
  2. Base APK resmi via EroLabs API (`https://www.ero-labs.com/api/v2/game/362`
     -> `androidUrl`), di-cache di `/srv/spine-assets/codenexia/apk/`.
  (Server API live `api.codenexia-game.com` timeout dari IP VPS langsung tanpa VPN.)

Isi ekstraksi (169 model Spine 4.2.43 PMA, tanpa enkripsi):
  - `figure_*`      (31): standing karakter & skin
  - `avgcg_*`       (17): animasi H-scene R18
  - `character_*`   (17): battle mecha karakter
  - `monster_*`     (57): enemy & boss
  - `wingman_*`     (40): drone/wingman
  - `uianimation_*` (5) + `common_*` (2)

Metadata & Thumbnail:
  - `assets_gamemain_datatables.bundle`: `I2Languages` (3.920 term EN) + CSV
    `CharacterSkin`, `FigureAsset`, `MonsterDescription`, `WingmanUnit`.
  - `assets_gamemain_uiatlas_hero_headportraitsprites.bundle` (26 potret) +
    `assets_gamemain_uiatlas_hero_friendship_preview_friendshipspine.bundle` (17 H-scene).

Pemakaian:
  /srv/venv-spine/bin/python tools/codenexia/update.py --self-check
  /srv/venv-spine/bin/python tools/codenexia/update.py --check
  /srv/venv-spine/bin/python tools/codenexia/update.py --apply [--workers 8] [--force]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path

from PIL import Image
import UnityPy

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "assets" / "codenexia"
DATA_DIR = ROOT / "data"
NAMES_FILE = DATA_DIR / "codenexia-names.json"
FAMILY_FILE = DATA_DIR / "codenexia-family.json"
THUMBS_DIR = ROOT / "public" / "thumbs" / "codenexia"
MANIFEST_FILE = THUMBS_DIR / "_manifest.json"

CACHE_DIR = Path(os.environ.get("CN_CACHE", "/srv/spine-assets/codenexia"))
APK_CACHE_DIR = CACHE_DIR / "apk"
MANIFEST_CACHE_DIR = CACHE_DIR / "manifests"
STATE_FILE = CACHE_DIR / "state.json"

EROLABS_API = "https://www.ero-labs.com/api/v2/game/362"
REDROID_CONTAINER = os.environ.get("CN_REDROID", "redroid11")
REDROID_PKG_BASE = "/sdcard/Android/data/com.slimegame.codenexia.erolabs/files/DefaultPackage"
UA = {"User-Agent": "Mozilla/5.0"}

SPINE_RE = re.compile(r"^share_assets_arts_spines_([^_]+)_(.+)\.bundle$")
HASH_RE = re.compile(r"_([0-9a-f]{32})\.bundle$")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def sanitize(s: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(s)).strip("._ ")
    return cleaned or "model"


def load_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: object, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def save_bytes_atomic(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, path)


def fetch_erolabs_info() -> dict:
    req = urllib.request.Request(EROLABS_API, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    info = data.get("data") or {}
    android_url = str(info.get("androidUrl") or "").strip()
    apk_name = os.path.basename(android_url.split("?", 1)[0]) if android_url else ""
    return {
        "name": info.get("name") or "CODE//NEXIA",
        "android_url": android_url,
        "apk_name": apk_name,
        "icon_url": str(info.get("indexIcon") or "").strip(),
    }


def ensure_apk(android_url: str, apk_name: str, download_if_missing: bool = True) -> Path | None:
    if not apk_name:
        return None
    APK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    dest = APK_CACHE_DIR / apk_name
    if dest.is_file() and dest.stat().st_size > 10_000_000:
        return dest

    # Manfaatkan APK hasil probe jika sudah tersedia lokal
    probe_apk = Path("/tmp/cn_probe/codenexia.apk")
    if probe_apk.is_file() and probe_apk.stat().st_size > 10_000_000:
        shutil.copy2(probe_apk, dest)
        return dest

    # Gunakan APK cache lama jika tidak mengunduh ulang
    existing = sorted(APK_CACHE_DIR.glob("*.apk"))
    if not download_if_missing:
        return existing[-1] if existing else None

    if not android_url:
        return existing[-1] if existing else None

    log(f"mengunduh APK {apk_name}...")
    tmp = dest.with_suffix(".apk.part")
    req = urllib.request.Request(android_url, headers=UA)
    with urllib.request.urlopen(req, timeout=300) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)
    os.replace(tmp, dest)
    return dest


def redroid_latest_manifest() -> tuple[str | None, str | None]:
    """Kembalikan (path_remote, nama_versi) manifest terbaru di Redroid, atau (None, None)."""
    try:
        out = subprocess.check_output(
            [
                "docker",
                "exec",
                REDROID_CONTAINER,
                "sh",
                "-c",
                f"ls -1t {REDROID_PKG_BASE}/ManifestFiles/DefaultPackage_*.bytes 2>/dev/null | head -n1",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        ).strip()
    except Exception:
        return None, None
    if not out:
        return None, None
    m = re.search(r"DefaultPackage_([^/]+)\.bytes$", out)
    return out, (m.group(1) if m else os.path.basename(out))


def load_manifest_bytes(remote_path: str | None, ver_label: str | None, apk_path: Path | None) -> tuple[bytes, str]:
    MANIFEST_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if remote_path and ver_label:
        try:
            raw = subprocess.check_output(
                ["docker", "exec", REDROID_CONTAINER, "cat", remote_path],
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            if raw.startswith(b"OOY\x00"):
                save_bytes_atomic(MANIFEST_CACHE_DIR / f"DefaultPackage_{ver_label}.bytes", raw)
                return raw, ver_label
        except Exception:
            pass

    cached = sorted(MANIFEST_CACHE_DIR.glob("DefaultPackage_*.bytes"))
    if cached:
        latest = cached[-1]
        m = re.search(r"DefaultPackage_(.+)\.bytes$", latest.name)
        return latest.read_bytes(), (m.group(1) if m else latest.stem)

    if apk_path and apk_path.is_file():
        with zipfile.ZipFile(apk_path) as z:
            cands = sorted(n for n in z.namelist() if n.startswith("assets/DefaultPackage/DefaultPackage_") and n.endswith(".bytes"))
            if cands:
                raw = z.read(cands[-1])
                m = re.search(r"DefaultPackage_(.+)\.bytes$", cands[-1])
                vl = m.group(1) if m else "apk"
                save_bytes_atomic(MANIFEST_CACHE_DIR / f"DefaultPackage_{vl}.bytes", raw)
                return raw, vl

    raise RuntimeError("Manifest YooAsset DefaultPackage tidak ditemukan di Redroid, cache, maupun APK.")


def list_redroid_bundles() -> dict[str, str]:
    try:
        out = subprocess.check_output(
            [
                "docker",
                "exec",
                REDROID_CONTAINER,
                "sh",
                "-c",
                f"find {REDROID_PKG_BASE}/BundleFiles -name __data 2>/dev/null",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=20,
        )
    except Exception:
        return {}
    mapping: dict[str, str] = {}
    for line in out.splitlines():
        p = line.strip()
        parts = p.split("/")
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-f]{32}", parts[-2]):
            mapping[parts[-2]] = p
    return mapping


def parse_yoo_manifest(raw: bytes) -> tuple[str, list[dict]]:
    """Parse binary YooAsset manifest v2025.9.30."""
    pos = 0

    def ru16() -> int:
        nonlocal pos
        v = struct.unpack_from("<H", raw, pos)[0]
        pos += 2
        return v

    def ru32() -> int:
        nonlocal pos
        v = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        return v

    def ri32() -> int:
        nonlocal pos
        v = struct.unpack_from("<i", raw, pos)[0]
        pos += 4
        return v

    def ri64() -> int:
        nonlocal pos
        v = struct.unpack_from("<q", raw, pos)[0]
        pos += 8
        return v

    def rbool() -> bool:
        nonlocal pos
        v = raw[pos] != 0
        pos += 1
        return v

    def rstr() -> str:
        nonlocal pos
        ln = ru16()
        s = raw[pos : pos + ln].decode("utf-8", "replace")
        pos += ln
        return s

    def rstr_arr() -> list[str]:
        return [rstr() for _ in range(ru16())]

    def ri32_arr() -> list[int]:
        nonlocal pos
        n = ru16()
        arr = list(struct.unpack_from(f"<{n}i", raw, pos))
        pos += 4 * n
        return arr

    magic = ru32()
    if magic != 0x594F4F:
        raise RuntimeError(f"Magic YooAsset tidak dikenal: {hex(magic)}")
    _file_ver = rstr()
    for _ in range(5):
        rbool()
    _out_style = ri32()
    _bundle_type = ri32()
    _pipeline = rstr()
    _pkg_name = rstr()
    pkg_ver = rstr()
    _pkg_note = rstr()

    asset_cnt = ri32()
    for _ in range(asset_cnt):
        rstr()
        rstr()
        rstr()
        rstr_arr()
        ri32()
        ri32_arr()

    bundle_cnt = ri32()
    bundles: list[dict] = []
    for _ in range(bundle_cnt):
        bname = rstr()
        ucrc = ru32()
        fhash = rstr()
        fcrc = ru32()
        fsize = ri64()
        enc = rbool()
        tags = rstr_arr()
        deps = ri32_arr()
        bundles.append(
            {
                "name": bname,
                "ucrc": ucrc,
                "hash": fhash,
                "crc": fcrc,
                "size": fsize,
                "enc": enc,
                "tags": tags,
                "deps": deps,
            }
        )
    return pkg_ver, bundles


def _read_textasset_raw(obj) -> tuple[str, bytes]:
    raw_o = obj.get_raw_data()
    nlen = struct.unpack_from("<I", raw_o, 0)[0]
    nm = raw_o[4 : 4 + nlen].decode("utf-8", "replace")
    off = (4 + nlen + 3) & ~3
    slen = struct.unpack_from("<I", raw_o, off)[0]
    return nm, raw_o[off + 4 : off + 4 + slen]


def _ru_str(buf: bytes, p: int) -> tuple[str, int]:
    ln = struct.unpack_from("<I", buf, p)[0]
    p += 4
    s = buf[p : p + ln].decode("utf-8", "replace")
    return s, ((p + ln + 3) & ~3)


def spine_dir_ok(d: Path) -> bool:
    if not d.is_dir():
        return False
    try:
        entries = [f for f in os.listdir(d) if (d / f).is_file() and (d / f).stat().st_size > 0]
    except OSError:
        return False
    has_skel = any(f.lower().endswith((".skel", ".json")) for f in entries)
    has_atlas = any(f.lower().endswith(".atlas") for f in entries)
    has_img = any(f.lower().endswith((".png", ".webp", ".jpg")) for f in entries)
    return has_skel and has_atlas and has_img


def _atomic_swap_dir(stage: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        old_bak = dest.with_name(f".{dest.name}.old.{threading.get_ident()}")
        shutil.rmtree(old_bak, ignore_errors=True)
        os.replace(dest, old_bak)
        try:
            os.replace(stage, dest)
            shutil.rmtree(old_bak, ignore_errors=True)
        except Exception:
            os.replace(old_bak, dest)
            raise
    else:
        os.replace(stage, dest)


def extract_spine_from_bytes(folder: str, raw_bundle: bytes) -> str:
    env = UnityPy.Environment(io.BytesIO(raw_bundle), path="")
    skels: list[tuple[str, bytes]] = []
    atlases: list[tuple[str, str]] = []
    tex_by_key: dict[str, tuple[str, Image.Image]] = {}
    all_textures: list[tuple[str, Image.Image]] = []

    try:
        for obj in env.objects:
            t = obj.type.name
            if t == "TextAsset":
                try:
                    nm, payload = _read_textasset_raw(obj)
                except Exception:
                    continue
                low = nm.lower()
                if low.endswith((".skel", ".skel.bytes")):
                    skels.append(("skel", payload))
                elif low.endswith((".atlas", ".atlas.txt")):
                    atlases.append((nm, payload.decode("utf-8", "replace")))
                elif low.endswith(".json"):
                    try:
                        parsed = json.loads(payload.decode("utf-8"))
                        if isinstance(parsed, dict) and ("bones" in parsed or "skeleton" in parsed):
                            skels.append(("json", payload))
                    except Exception:
                        pass
            elif t == "Texture2D":
                try:
                    d = obj.read()
                    nm = str(getattr(d, "m_Name", "") or "").strip()
                    w = int(getattr(d, "m_Width", 0) or 0)
                    h = int(getattr(d, "m_Height", 0) or 0)
                    if not nm or w <= 0 or h <= 0:
                        continue
                    im = d.image
                    if im is None:
                        continue
                    bn_low = os.path.basename(nm).lower()
                    tex_by_key[bn_low] = (nm, im)
                    tex_by_key[os.path.splitext(bn_low)[0]] = (nm, im)
                    all_textures.append((nm, im))
                except Exception:
                    pass

        if not skels or not atlases:
            raise RuntimeError(f"skel/atlas tidak ditemukan di {folder} (skels={len(skels)}, atlases={len(atlases)})")

        skel_ext, skel_bytes = skels[0]
        _atlas_nm, atlas_text = atlases[0]

        norm_lines: list[str] = []
        pages: list[str] = []
        for line in atlas_text.splitlines():
            s = line.strip()
            if s and ":" not in s and s.lower().endswith((".png", ".webp", ".jpg", ".jpeg")):
                bn = os.path.basename(s.replace("\\", "/"))
                pages.append(bn)
                norm_lines.append(bn)
            else:
                norm_lines.append(line)
        clean_atlas = "\n".join(norm_lines) + "\n"

        matched_imgs: list[tuple[str, Image.Image]] = []
        for page in pages:
            pl = page.lower()
            hit = tex_by_key.get(pl) or tex_by_key.get(os.path.splitext(pl)[0])
            if hit:
                matched_imgs.append((page, hit[1]))
        if not matched_imgs and len(pages) == 1 and all_textures:
            matched_imgs.append((pages[0], all_textures[0][1]))
        if not matched_imgs:
            raise RuntimeError(f"Tekstur atlas tidak cocok di {folder} (pages={pages}, tex={list(tex_by_key.keys())[:6]})")

        dest = OUT_DIR / folder
        stage = OUT_DIR / f".{folder}.{threading.get_ident()}.part"
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        try:
            (stage / f"{folder}.{skel_ext}").write_bytes(skel_bytes)
            (stage / f"{folder}.atlas").write_text(clean_atlas, encoding="utf-8")
            for page_fn, im in matched_imgs:
                im.save(stage / page_fn, format="PNG", compress_level=1)
            _atomic_swap_dir(stage, dest)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise
    finally:
        for _nm, im in all_textures:
            im.close()
    return "ok"


def parse_csv_star(txt: str) -> list[dict[str, str]]:
    lines = [l for l in txt.splitlines() if l.strip()]
    if len(lines) < 6:
        return []
    headers = [h.strip() for h in lines[3].split("*")]
    rows: list[dict[str, str]] = []
    for line in lines[5:]:
        vals = line.split("*")
        row = {headers[i]: (vals[i].strip() if i < len(vals) else "") for i in range(len(headers)) if headers[i]}
        rows.append(row)
    return rows


def parse_i2_en(raw_bundle: bytes) -> dict[str, str]:
    env = UnityPy.Environment(io.BytesIO(raw_bundle), path="")
    i2_en: dict[str, str] = {}
    for o in env.objects:
        if o.type.name == "MonoBehaviour":
            rb = o.get_raw_data()
            if len(rb) < 64:
                continue
            try:
                mname, _ = _ru_str(rb, 28)
            except Exception:
                continue
            if mname != "I2Languages":
                continue
            q = 56
            cnt = struct.unpack_from("<I", rb, q)[0]
            q += 4
            for _ in range(cnt):
                term, q = _ru_str(rb, q)
                _ttype = struct.unpack_from("<i", rb, q)[0]
                q += 4
                nlang = struct.unpack_from("<I", rb, q)[0]
                q += 4
                langs = []
                for _ in range(nlang):
                    ls, q = _ru_str(rb, q)
                    langs.append(ls)
                nflg = struct.unpack_from("<I", rb, q)[0]
                q += 4
                q = (q + nflg + 3) & ~3
                ntouch = struct.unpack_from("<I", rb, q)[0]
                q += 4
                for _ in range(ntouch):
                    _ts, q = _ru_str(rb, q)
                if langs:
                    i2_en[term] = langs[0].strip()
            break
    return i2_en


def parse_datatables(raw_bundle: bytes) -> tuple[dict[str, str], dict[str, str]]:
    i2_en = parse_i2_en(raw_bundle)
    env = UnityPy.Environment(io.BytesIO(raw_bundle), path="")
    skin_by_figure: dict[str, str] = {}
    for o in env.objects:
        if o.type.name == "TextAsset":
            try:
                nm, payload = _read_textasset_raw(o)
            except Exception:
                continue
            if nm == "CharacterSkin":
                for row in parse_csv_star(payload.decode("utf-8", "replace")):
                    fig = row.get("Figure", "").strip()
                    sname = row.get("Name", "").strip()
                    if fig and sname:
                        skin_by_figure[fig] = sname
    return i2_en, skin_by_figure


def build_metadata(
    folders: list[str],
    i2_en: dict[str, str],
    skin_by_figure: dict[str, str],
) -> tuple[dict[str, dict], list[dict]]:
    names: dict[str, dict] = {}
    fam_groups: dict[str, list[tuple[tuple[int, str], str, str]]] = defaultdict(list)

    # Hitung berapa banyak avgcg tanpa nama skin per karakter
    unskinned_avgcg: dict[str, list[str]] = defaultdict(list)
    for folder in sorted(folders):
        if folder.startswith("avgcg_"):
            slug = folder[len("avgcg_") :]
            char_id = slug[:4]
            skin_key = skin_by_figure.get(slug, "")
            skin_en = i2_en.get(skin_key, "").strip()
            if skin_en == "Standard Combat Suit":
                skin_en = ""
            if not skin_en:
                unskinned_avgcg[char_id].append(folder)

    for folder in sorted(folders):
        if "_" not in folder:
            continue
        cat, slug = folder.split("_", 1)

        if cat in ("figure", "avgcg", "character"):
            char_id = slug[:4]
            hero_en = i2_en.get(f"CharacterName{char_id}", "").strip() or f"Character {char_id}"
            skin_key = skin_by_figure.get(slug, "")
            skin_en = i2_en.get(skin_key, "").strip()
            if skin_en == "Standard Combat Suit":
                skin_en = ""

            if cat == "figure":
                if slug == f"{char_id}1" and not skin_en:
                    names[folder] = {"name": hero_en, "character": hero_en, "kind": "hero", "source": "codenexia"}
                    fam_groups[char_id].append(((0, folder), folder, "Standing"))
                elif skin_en:
                    names[folder] = {
                        "name": f"{hero_en} — {skin_en}",
                        "character": hero_en,
                        "skin": skin_en,
                        "kind": "skin",
                        "source": "codenexia",
                    }
                    fam_groups[char_id].append(((2, folder), folder, skin_en))
                else:
                    sub = slug[4:] or "2"
                    lbl = f"Figure {sub}"
                    names[folder] = {
                        "name": f"{hero_en} — {lbl}",
                        "character": hero_en,
                        "skin": lbl,
                        "kind": "figure",
                        "source": "codenexia",
                    }
                    fam_groups[char_id].append(((1, folder), folder, lbl))

            elif cat == "avgcg":
                if skin_en:
                    lbl = f"{skin_en} · H-Scene"
                    names[folder] = {
                        "name": f"{hero_en} — {skin_en} (H-Scene)",
                        "character": hero_en,
                        "skin": lbl,
                        "kind": "hscene",
                        "source": "codenexia",
                    }
                    fam_groups[char_id].append(((4, folder), folder, lbl))
                else:
                    group_u = unskinned_avgcg.get(char_id, [])
                    if len(group_u) > 1:
                        idx = group_u.index(folder) + 1
                        lbl = f"H-Scene {idx}"
                    else:
                        lbl = "H-Scene"
                    names[folder] = {
                        "name": f"{hero_en} — {lbl}",
                        "character": hero_en,
                        "skin": lbl,
                        "kind": "hscene",
                        "source": "codenexia",
                    }
                    fam_groups[char_id].append(((3, folder), folder, lbl))

            elif cat == "character":
                if len(slug) == 4:
                    names[folder] = {
                        "name": f"{hero_en} (Battle)",
                        "character": hero_en,
                        "skin": "Battle",
                        "kind": "battle",
                        "source": "codenexia",
                    }
                    fam_groups[char_id].append(((5, folder), folder, "Battle"))
                else:
                    lbl = f"{skin_en} · Battle" if skin_en else "Battle Variant"
                    disp = f"{hero_en} — {skin_en} (Battle)" if skin_en else f"{hero_en} (Battle Variant)"
                    names[folder] = {
                        "name": disp,
                        "character": hero_en,
                        "skin": lbl,
                        "kind": "battle_skin",
                        "source": "codenexia",
                    }
                    fam_groups[char_id].append(((6, folder), folder, lbl))

        elif cat == "monster":
            parts = slug.split("_")
            m_en = ""
            if len(parts) >= 3 and all(p.isdigit() for p in parts[:3]):
                desc_id = f"{int(parts[0])}{int(parts[1]):02d}{int(parts[2]):02d}"
                m_en = i2_en.get(f"MonsterName{desc_id}", "").strip()
            if m_en:
                disp = f"{m_en} (Part {parts[3]})" if len(parts) >= 4 else m_en
            else:
                disp = f"Monster {slug.replace('_', '-')}"
            names[folder] = {"name": disp, "character": disp, "kind": "monster", "source": "codenexia"}

        elif cat == "wingman":
            parts = slug.split("_")
            w_en = ""
            if len(parts) >= 2 and all(p.isdigit() for p in parts[:2]):
                wid = f"{int(parts[0])}{int(parts[1]):02d}"
                w_en = i2_en.get(f"Wingman{wid}", "").strip()
            disp = w_en or f"Wingman {slug.replace('_', '-')}"
            names[folder] = {"name": disp, "character": disp, "kind": "wingman", "source": "codenexia"}

        elif cat == "uianimation":
            lbl = re.sub(r"[_-]+", " ", slug).strip().capitalize()
            names[folder] = {"name": f"UI — {lbl}", "character": f"UI — {lbl}", "kind": "ui", "source": "codenexia"}

        elif cat == "common":
            lbl = re.sub(r"[_-]+", " ", slug).strip().capitalize()
            names[folder] = {"name": f"FX — {lbl}", "character": f"FX — {lbl}", "kind": "fx", "source": "codenexia"}

    families: list[dict] = []
    for _cid, items in sorted(fam_groups.items()):
        items.sort(key=lambda x: x[0])
        members = [{"id": f"codenexia/{fid}", "label": lbl} for _ord, fid, lbl in items]
        if len(members) >= 2:
            families.append({"root": members[0]["id"], "members": members})

    return names, families


def _save_thumb_webp(im: Image.Image, out_path: Path, top_crop: bool) -> None:
    rgba = im.convert("RGBA")
    try:
        w, h = rgba.size
        side = min(w, h)
        if top_crop and h > w:
            x0, y0 = 0, 0
        else:
            x0 = max(0, (w - side) // 2)
            y0 = max(0, (h - side) // 2)
        cropped = rgba.crop((x0, y0, x0 + side, y0 + side))
        if side != 160:
            cropped = cropped.resize((160, 160), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        cropped.save(buf, format="WEBP", quality=88)
        save_bytes_atomic(out_path, buf.getvalue())
    finally:
        rgba.close()


def extract_thumbs(
    folders: list[str],
    head_bundle: bytes | None,
    avg_bundle: bytes | None,
) -> dict[str, str]:
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    head_files: dict[str, str] = {}
    avg_files: dict[str, str] = {}

    if head_bundle:
        env = UnityPy.Environment(io.BytesIO(head_bundle), path="")
        for o in env.objects:
            if o.type.name == "Sprite":
                try:
                    d = o.read()
                    nm = sanitize(str(getattr(d, "m_Name", "") or "").strip())
                    im = d.image
                    if im is None or im.width <= 0:
                        continue
                    fname = f"head_{nm}.webp"
                    _save_thumb_webp(im, THUMBS_DIR / fname, top_crop=True)
                    im.close()
                    head_files[nm] = fname
                except Exception as exc:  # noqa: BLE001
                    log(f"  peringatan thumb head: {exc}")

    if avg_bundle:
        env = UnityPy.Environment(io.BytesIO(avg_bundle), path="")
        for o in env.objects:
            if o.type.name == "Sprite":
                try:
                    d = o.read()
                    nm = sanitize(str(getattr(d, "m_Name", "") or "").strip())
                    im = d.image
                    if im is None or im.width <= 0:
                        continue
                    fname = f"avgcg_{nm}.webp"
                    _save_thumb_webp(im, THUMBS_DIR / fname, top_crop=False)
                    im.close()
                    avg_files[nm] = fname
                except Exception as exc:  # noqa: BLE001
                    log(f"  peringatan thumb avgcg: {exc}")

    manifest: dict[str, str] = {}
    for folder in sorted(folders):
        if "_" not in folder:
            continue
        cat, slug = folder.split("_", 1)
        char_id = slug[:4]
        chosen = ""
        if cat == "avgcg":
            chosen = avg_files.get(slug) or head_files.get(slug) or head_files.get(f"{char_id}1", "")
        elif cat == "figure":
            chosen = head_files.get(slug) or head_files.get(f"{char_id}1", "")
        elif cat == "character":
            if len(slug) >= 5:
                chosen = head_files.get(slug) or head_files.get(f"{char_id}1", "")
            else:
                chosen = head_files.get(f"{char_id}1", "")
        if chosen and (THUMBS_DIR / chosen).is_file() and (THUMBS_DIR / chosen).stat().st_size >= 100:
            manifest[f"codenexia/{folder}"] = chosen

    save_json(MANIFEST_FILE, manifest, indent=2)
    return manifest


def fetch_redroid_bundles_via_tar(paths: list[str]) -> dict[str, bytes]:
    """Ambil banyak file __data dari Redroid dalam satu stream tar."""
    if not paths:
        return {}
    rel_paths = [p.lstrip("/") for p in paths]
    cmd = ["docker", "exec", REDROID_CONTAINER, "tar", "-cf", "-", "-C", "/", *rel_paths]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    out: dict[str, bytes] = {}
    assert proc.stdout is not None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            for member in tf:
                if not member.isfile():
                    continue
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                parts = member.name.split("/")
                if len(parts) >= 2 and re.fullmatch(r"[0-9a-f]{32}", parts[-2]):
                    out[parts[-2]] = fobj.read()
    finally:
        proc.wait(timeout=60)
    return out


def cmd_self_check() -> int:
    info = fetch_erolabs_info()
    rpath, rver = redroid_latest_manifest()
    print(
        json.dumps(
            {
                "ok": True,
                "game": "codenexia",
                "name": info["name"],
                "apk_name": info["apk_name"],
                "android_url": info["android_url"],
                "redroid_manifest": rver,
                "redroid_path": rpath,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_check() -> int:
    saved = load_json(STATE_FILE, {}) or {}
    try:
        info = fetch_erolabs_info()
        apk_name = info["apk_name"]
    except Exception:
        apk_name = str(saved.get("apk_name") or "")

    _rpath, rver = redroid_latest_manifest()
    cur_ver = rver or str(saved.get("pkg_ver") or "unknown")
    have = (
        sum(1 for d in os.listdir(OUT_DIR) if not d.startswith((".", "_")) and spine_dir_ok(OUT_DIR / d))
        if OUT_DIR.is_dir()
        else 0
    )
    expected = int(saved.get("expected") or 169)
    meta_ok = all(p.is_file() for p in (NAMES_FILE, FAMILY_FILE, MANIFEST_FILE))

    changed = (
        (bool(rver) and rver != saved.get("pkg_ver"))
        or (bool(apk_name) and apk_name != saved.get("apk_name"))
        or have < expected
        or not meta_ok
    )
    missing = max(0, expected - have)
    print(
        json.dumps(
            {
                "ok": True,
                "game": "codenexia",
                "version": cur_ver,
                "apk_name": apk_name,
                "changed": changed,
                "expected": expected,
                "have": have,
                "missing": missing,
                "new": missing,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_apply(workers: int, force: bool) -> int:
    t0 = time.time()
    info = fetch_erolabs_info()
    apk_path = ensure_apk(info["android_url"], info["apk_name"], download_if_missing=True)
    rpath, rver = redroid_latest_manifest()
    man_raw, ver_label = load_manifest_bytes(rpath, rver, apk_path)
    pkg_ver, bundles = parse_yoo_manifest(man_raw)
    log(f"CODE//NEXIA pkg_ver={pkg_ver} bundles={len(bundles)} apk={apk_path.name if apk_path else '-'}")

    redroid_map = list_redroid_bundles()
    apk_map: dict[str, str] = {}
    apk_z: zipfile.ZipFile | None = None
    if apk_path and apk_path.is_file():
        apk_z = zipfile.ZipFile(apk_path)
        for nm in apk_z.namelist():
            if nm.startswith("assets/DefaultPackage/") and nm.endswith(".bundle"):
                m = HASH_RE.search(nm)
                if m:
                    apk_map[m.group(1)] = nm

    try:
        targets: list[dict] = []
        for b in bundles:
            m = SPINE_RE.match(b["name"])
            if not m:
                continue
            cat, slug = m.group(1), m.group(2)
            folder = sanitize(f"{cat}_{slug}")
            targets.append({"folder": folder, "cat": cat, "slug": slug, "bundle": b})
        targets.sort(key=lambda t: t["folder"])

        saved = load_json(STATE_FILE, {}) or {}
        saved_hashes = saved.get("hashes") if isinstance(saved.get("hashes"), dict) else {}

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        pending: list[dict] = []
        cached = 0
        for t in targets:
            f = t["folder"]
            h = t["bundle"]["hash"]
            if not force and saved_hashes.get(f) == h and spine_dir_ok(OUT_DIR / f):
                cached += 1
            else:
                pending.append(t)

        log(f"target={len(targets)}, terkini={cached}, antrean={len(pending)}")

        # Kumpulkan semua hash yang harus dibaca dari Redroid dalam satu tar stream
        meta_bundle_names = {
            "dt": "assets_gamemain_datatables.bundle",
            "head": "assets_gamemain_uiatlas_hero_headportraitsprites.bundle",
            "avg": "assets_gamemain_uiatlas_hero_friendship_preview_friendshipspine.bundle",
        }
        meta_bundles = {k: next((b for b in bundles if b["name"] == bn), None) for k, bn in meta_bundle_names.items()}
        redroid_needed_hashes: set[str] = set()
        for t in pending:
            h = t["bundle"]["hash"]
            if h in redroid_map:
                redroid_needed_hashes.add(h)
        for mb in meta_bundles.values():
            if mb and mb["hash"] in redroid_map:
                redroid_needed_hashes.add(mb["hash"])

        redroid_data: dict[str, bytes] = {}
        if redroid_needed_hashes:
            log(f"menarik {len(redroid_needed_hashes)} bundle dari {REDROID_CONTAINER} via tar stream...")
            redroid_data = fetch_redroid_bundles_via_tar([redroid_map[h] for h in sorted(redroid_needed_hashes)])

        def get_bundle_bytes(h: str) -> bytes:
            if h in redroid_data:
                return redroid_data[h]
            if h in redroid_map:
                return subprocess.check_output(["docker", "exec", REDROID_CONTAINER, "cat", redroid_map[h]], timeout=60)
            if apk_z is not None and h in apk_map:
                return apk_z.read(apk_map[h])
            raise RuntimeError(f"Bundle hash {h} tidak tersedia di Redroid maupun APK")

        written = 0
        new_ids: list[str] = []
        errors: list[str] = []
        new_hashes = dict(saved_hashes)
        lock = threading.Lock()

        # Baca bytes APK di main thread (ZipFile tidak selalu thread-safe)
        work_items: list[tuple[str, str, bytes]] = []
        for t in pending:
            h = t["bundle"]["hash"]
            try:
                work_items.append((t["folder"], h, get_bundle_bytes(h)))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{t['folder']}: {exc}")

        if work_items:
            def _worker(item: tuple[str, str, bytes]) -> tuple[str, str]:
                folder, h, raw_b = item
                extract_spine_from_bytes(folder, raw_b)
                return folder, h

            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                futs = {ex.submit(_worker, it): it[0] for it in work_items}
                for done, fut in enumerate(concurrent.futures.as_completed(futs), 1):
                    fname = futs[fut]
                    try:
                        folder, h = fut.result()
                        with lock:
                            written += 1
                            new_hashes[folder] = h
                            new_ids.append(f"codenexia/{folder}")
                    except Exception as exc:  # noqa: BLE001
                        with lock:
                            errors.append(f"{fname}: {exc}")
                    if done % 25 == 0 or done == len(work_items):
                        log(f"  progres {done}/{len(work_items)} (ok={written}, gagal={len(errors)})")

        installed_folders = sorted(d for d in os.listdir(OUT_DIR) if not d.startswith((".", "_")) and spine_dir_ok(OUT_DIR / d))

        i2_en: dict[str, str] = {}
        skin_by_figure: dict[str, str] = {}
        if meta_bundles["dt"]:
            i2_en, skin_by_figure = parse_datatables(get_bundle_bytes(meta_bundles["dt"]["hash"]))
        names, families = build_metadata(installed_folders, i2_en, skin_by_figure)
        save_json(NAMES_FILE, names, indent=2)
        save_json(FAMILY_FILE, {"families": families}, indent=2)

        head_raw = get_bundle_bytes(meta_bundles["head"]["hash"]) if meta_bundles["head"] else None
        avg_raw = get_bundle_bytes(meta_bundles["avg"]["hash"]) if meta_bundles["avg"] else None
        manifest = extract_thumbs(installed_folders, head_raw, avg_raw)
        log(f"metadata: {len(names)} nama / {len(families)} family / {len(manifest)} thumbs (i2_terms={len(i2_en)})")

        if not errors:
            save_json(
                STATE_FILE,
                {
                    "pkg_ver": pkg_ver,
                    "apk_name": info["apk_name"],
                    "expected": len(targets),
                    "have": len(installed_folders),
                    "hashes": {t["folder"]: new_hashes.get(t["folder"], t["bundle"]["hash"]) for t in targets},
                    "updatedAt": int(time.time()),
                },
                indent=2,
            )

        out = {
            "ok": len(errors) == 0 and len(installed_folders) == len(targets),
            "game": "codenexia",
            "version": pkg_ver,
            "apk_name": info["apk_name"],
            "expected": len(targets),
            "have": len(installed_folders),
            "missing": max(0, len(targets) - len(installed_folders)),
            "written": written,
            "new": len(new_ids),
            "new_ids": sorted(new_ids),
            "failed": len(errors),
            "errors": errors[:20],
            "names": len(names),
            "families": len(families),
            "thumbs": len(manifest),
            "seconds": round(time.time() - t0, 1),
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out["ok"] else 1
    finally:
        if apk_z is not None:
            apk_z.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="CODE//NEXIA Spine 4.2 updater (Redroid + EroLabs APK)")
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
