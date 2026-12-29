#!/srv/venv-spine/bin/python
"""
King of Kinks (Nutaku + Steam companion) live CDN updater.

Sources (all public, no login):
  - Nutaku Android odd:  https://ntk-zone-api.kokmm.net/api/system/assets?device_type=androidodd
  - Steam PC odd:        https://steam-zone1.kokmm.net/api/system/assets?device_type=pcodd
  - Steam PC secret R18: https://steam-zone1.kokmm.net/api/system/assets?device_type=pcsecret
  - Nutaku Android cfg:  https://ntk-zone-api.kokmm.net/api/system/assets?device_type=android
                         (Localization.csv, GodSetting.zip, PetSkinSetting.zip)

Outputs:
  - assets/kingofkinks/<top>_<stem>/      (Main Spine 3.8.84)
  - assets/kingofkinks-r18/<top>_<stem>/  (R18 Spine 3.8.84)
  - assets/kingofkinks-cg/<top>_<file>    (CG / PetImage / CommonBg / Secretary)
  - assets/kingofkinks-video/<file>       (MP4 videos)
  - data/kingofkinks-names.json
  - data/kingofkinks-family.json
  - data/kingofkinks-r18-names.json
  - data/kingofkinks-r18-family.json
  - data/kingofkinks-state.json

Usage:
  /srv/venv-spine/bin/python tools/kingofkinks/update.py --self-check
  /srv/venv-spine/bin/python tools/kingofkinks/update.py --check
  /srv/venv-spine/bin/python tools/kingofkinks/update.py --apply --workers 8
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import sys
import threading
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import msgpack
import requests
import UnityPy
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets"
DATA_DIR = REPO_ROOT / "data"

OUT_SPINE = ASSETS_DIR / "kingofkinks"
OUT_R18 = ASSETS_DIR / "kingofkinks-r18"
OUT_CG = ASSETS_DIR / "kingofkinks-cg"
OUT_VIDEO = ASSETS_DIR / "kingofkinks-video"
STATE_FILE = DATA_DIR / "kingofkinks-state.json"

NAMES_MAIN = DATA_DIR / "kingofkinks-names.json"
FAMILY_MAIN = DATA_DIR / "kingofkinks-family.json"
NAMES_R18 = DATA_DIR / "kingofkinks-r18-names.json"
FAMILY_R18 = DATA_DIR / "kingofkinks-r18-family.json"

API_NTK = "https://ntk-zone-api.kokmm.net/api/system/assets"
API_STM = "https://steam-zone1.kokmm.net/api/system/assets"

ZIP_PASSWORD = b"Ky54RycjC7GnUzJK"
EEAB_MASKS = (
    0x189E7AC52BF4063D,
    0x3C97EA058BF264D1,
    0xE86BA20491D5F7C3,
    0x569C8B73D01E2FA4,
)
EEAB_MAPS = tuple(tuple((m >> (i * 4)) & 0xF for i in range(16)) for m in EEAB_MASKS)

SPINE_DIRS = {
    "Pets",
    "petSignature",
    "Gods",
    "PetEventSpine",
    "SexualDatingSpine",
    "Secretary",
    "MultiverseEventSpine",
    "GSpirit",
    "NewYearEventSpine",
    "AvgSpine",
}
CG_DIRS = {"PetImage", "CG", "CommonBg", "Secretary"}
SKIP_TEX_NAMES = {"atlasasset icon", "skeletondataasset icon"}

_THREAD_LOCAL = threading.local()


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def http_session() -> requests.Session:
    s = getattr(_THREAD_LOCAL, "session", None)
    if s is None:
        s = requests.Session()
        s.headers["User-Agent"] = "Mozilla/5.0 (compatible; spine-viewer-updater/1.0)"
        _THREAD_LOCAL.session = s
    return s


def decrypt_kok_bundle(filename: str, data: bytes) -> bytes:
    stem = Path(filename).stem
    h = hashlib.sha1(stem.encode("ascii", "ignore")).hexdigest().lower().encode("ascii")
    if data[:4] == b"euab":
        off = max(8, sum(h) % 16)
        return data[off:]
    if data[:4] == b"eeab":
        body = data[8:]
        n = len(body)
        out = bytearray(n)
        nblk = n // 16
        for b in range(nblk):
            off = b * 16
            mp = EEAB_MAPS[b & 3]
            for i in range(16):
                out[off + i] = body[off + mp[i]]
        rem = nblk * 16
        if rem < n:
            out[rem:] = body[rem:]
        # Fast vectorized XOR using big-int chunks matching repeated SHA1 key (40 bytes)
        hl = len(h)
        key_full = (h * ((n // hl) + 1))[:n]
        xored = int.from_bytes(out, "big") ^ int.from_bytes(key_full, "big")
        return xored.to_bytes(n, "big")
    return data


def _encrypt_eeab_for_test(filename: str, plain: bytes) -> bytes:
    stem = Path(filename).stem
    h = hashlib.sha1(stem.encode("ascii", "ignore")).hexdigest().lower().encode("ascii")
    n = len(plain)
    key_full = (h * ((n // len(h)) + 1))[:n]
    xored = (int.from_bytes(plain, "big") ^ int.from_bytes(key_full, "big")).to_bytes(n, "big")
    out = bytearray(8 + n)
    out[:4] = b"eeab"
    nblk = n // 16
    for b in range(nblk):
        off = b * 16
        mp = EEAB_MAPS[b & 3]
        for i in range(16):
            out[8 + off + mp[i]] = xored[off + i]
    rem = nblk * 16
    if rem < n:
        out[8 + rem :] = xored[rem:]
    return bytes(out)


def fetch_manifest(api_url: str, device_type: str, timeout: int = 30) -> dict:
    r = http_session().get(api_url, params={"device_type": device_type}, timeout=timeout)
    r.raise_for_status()
    payload = r.json()
    resp = payload.get("response") or {}
    assets = resp.get("assets") or {}
    return {
        "device_type": device_type,
        "version": int(assets.get("version") or 0),
        "download_url": str(resp.get("download_url") or "").rstrip("/"),
        "rows": assets.get("asset_patchs") or [],
    }


def fetch_all_manifests() -> dict[str, dict]:
    return {
        "ntk_android": fetch_manifest(API_NTK, "android"),
        "ntk_androidodd": fetch_manifest(API_NTK, "androidodd"),
        "stm_pcodd": fetch_manifest(API_STM, "pcodd"),
        "stm_pcsecret": fetch_manifest(API_STM, "pcsecret"),
    }


def build_plan(manifests: dict[str, dict]) -> tuple[str, dict[str, dict], dict[str, dict]]:
    """
    Return (version_str, targets_by_state_key, cfg_rows_by_name).

    State keys:
      spine:<folder>
      r18:<folder>
      cg:<filename>
      video:<filename>
    """
    ntk_ao = manifests["ntk_androidodd"]
    stm_po = manifests["stm_pcodd"]
    stm_ps = manifests["stm_pcsecret"]
    ntk_a = manifests["ntk_android"]

    version = f"ntk:{ntk_ao['version']}/stm:{stm_po['version']}/r18:{stm_ps['version']}"
    targets: dict[str, dict] = {}

    def add_target(state_key: str, entry: dict) -> None:
        if state_key not in targets:
            targets[state_key] = entry

    # Main Spine & CG: Nutaku androidodd priority, Steam pcodd gap-fill
    for src_name, mf in (("ntk_androidodd", ntk_ao), ("stm_pcodd", stm_po)):
        dl = mf["download_url"]
        for row in mf["rows"]:
            if len(row) < 5 or not row[1]:
                continue
            name, rel_url, md5, sz, ddir = row[0], row[1], row[2], int(row[3] or 0), row[4]
            top = ddir.strip("/").split("/")[0] if ddir else ""
            low = name.lower()
            if low.endswith(".unity3d") and top in SPINE_DIRS:
                folder = f"{top}_{Path(name).stem}"
                add_target(
                    f"spine:{folder}",
                    {
                        "kind": "spine",
                        "key": folder,
                        "name": name,
                        "top": top,
                        "url": dl + rel_url,
                        "md5": md5,
                        "size": sz,
                        "source": src_name,
                        "dest_dir": OUT_SPINE / folder,
                        "id": f"kingofkinks/{folder}",
                    },
                )
            elif low.endswith((".png", ".jpg", ".jpeg")) and top in CG_DIRS:
                out_name = f"{top}_{name}"
                add_target(
                    f"cg:{out_name}",
                    {
                        "kind": "cg",
                        "key": out_name,
                        "name": name,
                        "top": top,
                        "url": dl + rel_url,
                        "md5": md5,
                        "size": sz,
                        "source": src_name,
                        "dest_file": OUT_CG / out_name,
                        "id": f"kingofkinks-cg/{Path(out_name).stem}",
                    },
                )

    # R18 Spine & Videos: Steam pcsecret
    dl_ps = stm_ps["download_url"]
    for row in stm_ps["rows"]:
        if len(row) < 5 or not row[1]:
            continue
        name, rel_url, md5, sz, ddir = row[0], row[1], row[2], int(row[3] or 0), row[4]
        top = ddir.strip("/").split("/")[0] if ddir else ""
        low = name.lower()
        if low.endswith(".unity3d"):
            folder = f"{top}_{Path(name).stem}"
            add_target(
                f"r18:{folder}",
                {
                    "kind": "r18",
                    "key": folder,
                    "name": name,
                    "top": top,
                    "url": dl_ps + rel_url,
                    "md5": md5,
                    "size": sz,
                    "source": "stm_pcsecret",
                    "dest_dir": OUT_R18 / folder,
                    "id": f"kingofkinks-r18/{folder}",
                },
            )
        elif low.endswith(".mp4"):
            add_target(
                f"video:{name}",
                {
                    "kind": "video",
                    "key": name,
                    "name": name,
                    "top": top,
                    "url": dl_ps + rel_url,
                    "md5": md5,
                    "size": sz,
                    "source": "stm_pcsecret",
                    "dest_file": OUT_VIDEO / name,
                    "id": f"kingofkinks-video/{Path(name).stem}",
                },
            )

    # Extra MP4 videos from androidodd (priority) / pcodd
    for src_name, mf in (("ntk_androidodd", ntk_ao), ("stm_pcodd", stm_po)):
        dl = mf["download_url"]
        for row in mf["rows"]:
            if len(row) < 5 or not row[1]:
                continue
            name, rel_url, md5, sz, ddir = row[0], row[1], row[2], int(row[3] or 0), row[4]
            if name.lower().endswith(".mp4"):
                top = ddir.strip("/").split("/")[0] if ddir else ""
                add_target(
                    f"video:{name}",
                    {
                        "kind": "video",
                        "key": name,
                        "name": name,
                        "top": top,
                        "url": dl + rel_url,
                        "md5": md5,
                        "size": sz,
                        "source": src_name,
                        "dest_file": OUT_VIDEO / name,
                        "id": f"kingofkinks-video/{Path(name).stem}",
                    },
                )

    cfg_rows = {}
    dl_a = ntk_a["download_url"]
    wanted_cfgs = {"Localization.csv", "GodSetting.zip", "PetSkinSetting.zip"}
    for row in ntk_a["rows"]:
        if len(row) >= 4 and row[0] in wanted_cfgs and row[1]:
            cfg_rows[row[0]] = {
                "name": row[0],
                "url": dl_a + row[1],
                "md5": row[2],
                "size": int(row[3] or 0),
            }

    return version, targets, cfg_rows


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            d = json.loads(STATE_FILE.read_text("utf-8"))
            if isinstance(d, dict):
                d.setdefault("items", {})
                d.setdefault("skipped", {})
                d.setdefault("configs", {})
                return d
        except Exception:
            pass
    return {"version": "", "items": {}, "skipped": {}, "configs": {}}


def save_state(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n", "utf-8")
    tmp.replace(STATE_FILE)


def parse_atlas_pages(atlas_text: str) -> list[str]:
    pages = []
    for line in atlas_text.splitlines():
        st = line.strip()
        if st and ":" not in st and re.search(r"\.(png|jpe?g|webp)$", st, re.I):
            pages.append(st)
    return pages


def spine_disk_ok(folder: Path) -> bool:
    if not folder.is_dir():
        return False
    try:
        files = {p.name for p in folder.iterdir() if p.is_file() and p.stat().st_size > 0}
    except OSError:
        return False
    atlases = [f for f in files if f.endswith(".atlas")]
    skels = [f for f in files if f.endswith(".skel") or f.endswith(".json")]
    if not atlases or not skels:
        return False
    try:
        at_text = (folder / atlases[0]).read_text("utf-8", errors="ignore")
    except OSError:
        return False
    pages = parse_atlas_pages(at_text)
    if not pages:
        return False
    return all(pg in files for pg in pages)


def target_disk_ok(entry: dict) -> bool:
    kind = entry["kind"]
    if kind in ("spine", "r18"):
        return spine_disk_ok(entry["dest_dir"])
    p: Path = entry["dest_file"]
    if not p.is_file():
        return False
    try:
        st = p.stat()
        if st.st_size == 0:
            return False
        if kind == "video":
            if st.st_size < 16:
                return False
            with open(p, "rb") as fh:
                head = fh.read(12)
            return head[4:8] == b"ftyp"
        return True
    except OSError:
        return False


def download_bytes(url: str, retries: int = 3) -> bytes:
    last_err = None
    for attempt in range(retries):
        try:
            r = http_session().get(url, timeout=60)
            r.raise_for_status()
            return r.content
        except Exception as exc:
            last_err = exc
            if attempt + 1 < retries:
                import time
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Download failed ({url}): {last_err}")


def read_textasset_bytes(obj) -> bytes:
    d = obj.read()
    raw = getattr(d, "m_Script", b"")
    if isinstance(raw, str):
        return raw.encode("utf-8", errors="surrogateescape")
    return bytes(raw)


def read_spine_version_bytes(name: str, buf: bytes) -> str:
    if name.endswith(".json"):
        m = re.search(rb'"spine"\s*:\s*"([^"]+)"', buf[:400])
        return m.group(1).decode("ascii", "ignore") if m else ""
    m = re.search(rb"([234]\.\d+\.\d+(?:-[a-zA-Z0-9.]+)?)", buf[:96])
    return m.group(1).decode("ascii", "ignore") if m else ""


def extract_spine_entry(entry: dict) -> dict:
    raw = download_bytes(entry["url"])
    dec = decrypt_kok_bundle(entry["name"], raw)
    if dec[:7] != b"UnityFS":
        raise RuntimeError(f"Decrypted header is not UnityFS ({dec[:8]!r}, src magic {raw[:4]!r})")

    env = UnityPy.load(dec)
    skels: list[tuple[str, bytes]] = []
    atlases: list[tuple[str, str]] = []
    textures: dict[str, list] = defaultdict(list)

    for obj in env.objects:
        tname = obj.type.name
        if tname == "TextAsset":
            d = obj.read()
            nm = (d.m_Name or "").strip()
            nl = nm.lower()
            b = read_textasset_bytes(obj)
            if nl.endswith((".atlas", ".atlas.txt")):
                base_nm = re.sub(r"\.txt$", "", nm, flags=re.I)
                atlases.append((base_nm, b.decode("utf-8", errors="replace")))
            elif nl.endswith((".skel", ".skel.bytes")):
                base_nm = re.sub(r"\.bytes$", "", nm, flags=re.I)
                skels.append((base_nm, b))
            elif nl.endswith(".json") and re.match(rb'^\s*\{\s*"skeleton"\s*:', b[:256]):
                atlases_dummy = None  # keep clear
                skels.append((nm, b))
            elif b[:2] == b'{"' and b'"skeleton"' in b[:256]:
                skels.append((nm + ("" if nl.endswith(".json") else ".json"), b))
        elif tname == "Texture2D":
            d = obj.read()
            nm = (d.m_Name or "").strip()
            if nm.lower() in SKIP_TEX_NAMES:
                continue
            textures[nm].append(d)

    if not skels or not atlases:
        return {"skipped": True, "reason": f"no spine pair (skels={len(skels)}, atlases={len(atlases)})"}

    # Prefer matching stem pair; otherwise first atlas + first skel
    at_name, at_text = atlases[0]
    at_stem = Path(at_name).stem.lower()
    sk_name, sk_bytes = next(
        ((n, b) for n, b in skels if Path(n).stem.lower() == at_stem),
        skels[0],
    )
    pages = parse_atlas_pages(at_text)
    if not pages:
        return {"skipped": True, "reason": "atlas has no image pages"}

    # Map textures by name (case-insensitive fallback, pick largest if duplicated)
    tex_lower = {k.lower(): max(v, key=lambda td: td.m_Width * td.m_Height) for k, v in textures.items()}
    dest_dir: Path = entry["dest_dir"]
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    stage = dest_dir.parent / f".tmp_{dest_dir.name}_{threading.get_ident()}"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)

    try:
        for pg in pages:
            pg_stem = Path(pg).stem.lower()
            td = tex_lower.get(pg_stem)
            if td is None:
                raise RuntimeError(f"missing texture page {pg!r} (have {sorted(textures.keys())})")
            img = td.image
            if img.mode != "RGBA":
                img = img.convert("RGBA")
            img.save(stage / pg, "PNG", compress_level=3)

        # Normalize exact filenames matching existing convention (skeleton.* or stem.*)
        if not at_name.endswith(".atlas"):
            at_name = f"{Path(at_name).stem}.atlas"
        if not (sk_name.endswith(".skel") or sk_name.endswith(".json")):
            sk_name = f"{sk_name}.skel"
        (stage / at_name).write_text(at_text, "utf-8")
        (stage / sk_name).write_bytes(sk_bytes)

        backup = dest_dir.parent / f".old_{dest_dir.name}_{threading.get_ident()}"
        if backup.exists():
            shutil.rmtree(backup)
        if dest_dir.exists():
            dest_dir.rename(backup)
        stage.rename(dest_dir)
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    ver = read_spine_version_bytes(sk_name, sk_bytes)
    return {"skipped": False, "version": ver, "pages": len(pages)}


def extract_raw_entry(entry: dict) -> dict:
    raw = download_bytes(entry["url"])
    kind = entry["kind"]
    if kind == "video":
        if len(raw) < 16 or raw[4:8] != b"ftyp":
            raise RuntimeError(f"Invalid MP4 header: {raw[:16]!r}")
    elif kind == "cg":
        # Validate PNG or JPEG magic
        if not (raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:3] == b"\xff\xd8\xff"):
            raise RuntimeError(f"Invalid image header: {raw[:8]!r}")

    dest: Path = entry["dest_file"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".tmp_{dest.name}_{threading.get_ident()}")
    tmp.write_bytes(raw)
    tmp.replace(dest)
    return {"skipped": False, "bytes": len(raw)}


def parse_configs(cfg_rows: dict[str, dict]) -> dict:
    """Download Localization.csv, GodSetting.zip, PetSkinSetting.zip and parse name maps."""
    pets: dict[str, str] = {}
    weapons: dict[str, str] = {}
    secretaries: dict[str, str] = {}
    gspirits: dict[str, str] = {}
    gods: dict[str, str] = {}
    skins: dict[str, tuple[str, str]] = {}  # spine_bg_path -> (pet_id, skin_name)

    if "Localization.csv" in cfg_rows:
        raw = download_bytes(cfg_rows["Localization.csv"]["url"])
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig", "replace")))
        next(reader, None)
        for row in reader:
            if len(row) < 2:
                continue
            k, v = row[0].strip(), row[1].strip()
            if not v:
                continue
            if k.startswith("pet_name_"):
                pets[k[len("pet_name_") :]] = v
            elif k.startswith("Signature_WeaponName_"):
                weapons[k[len("Signature_WeaponName_") :]] = v
            elif k.startswith("secretary_name_"):
                secretaries[k[len("secretary_name_") :]] = v
            elif k.startswith("GSpirit_name_"):
                gspirits[k[len("GSpirit_name_") :]] = v

    if "GodSetting.zip" in cfg_rows:
        raw = download_bytes(cfg_rows["GodSetting.zip"]["url"])
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            nm = zf.namelist()[0]
            try:
                blob = zf.read(nm, pwd=ZIP_PASSWORD)
            except RuntimeError:
                blob = zf.read(nm)
        data = msgpack.unpackb(blob, raw=False, strict_map_key=False)
        for info in data.get("god_basic_infos") or []:
            gid = str(info.get("god_id", "")).strip()
            gnm = str(info.get("name", "")).strip()
            if gid and gnm:
                gods[gid] = gnm

    if "PetSkinSetting.zip" in cfg_rows:
        raw = download_bytes(cfg_rows["PetSkinSetting.zip"]["url"])
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            nm = zf.namelist()[0]
            try:
                blob = zf.read(nm, pwd=ZIP_PASSWORD)
            except RuntimeError:
                blob = zf.read(nm)
        data = msgpack.unpackb(blob, raw=False, strict_map_key=False)
        for s in data.get("settings") or []:
            pid = str(s.get("pet_id", "")).strip()
            snm = str(s.get("name", "")).strip()
            if not pid or not snm:
                continue
            bg = str(s.get("spine_bg_path", "")).strip()
            if bg:
                skins[bg] = (pid, snm)
            for item in s.get("spine_bg_data") or []:
                if isinstance(item, dict):
                    sbg = str(item.get("spine_bg_path", "")).strip()
                    if sbg:
                        skins[sbg] = (pid, snm)

    return {
        "pets": pets,
        "weapons": weapons,
        "secretaries": secretaries,
        "gspirits": gspirits,
        "gods": gods,
        "skins": skins,
    }


def build_metadata(cfg_rows: dict[str, dict]) -> dict:
    maps = parse_configs(cfg_rows)
    pets = maps["pets"]
    weapons = maps["weapons"]
    secretaries = maps["secretaries"]
    gspirits = maps["gspirits"]
    gods = maps["gods"]
    skins = maps["skins"]

    def resolve_main(folder: str) -> tuple[dict, str | None, str]:
        # Returns (name_entry, family_key, member_label)
        # 1. Pets_PetBG<id>[_S<n>[_x]]
        m = re.match(r"^Pets_(PetBG(\d+)(?:_(.+))?)$", folder)
        if m:
            bg_key, pid, suf = m.group(1), m.group(2), m.group(3)
            pname = pets.get(pid, f"Pet {pid}")
            if bg_key in skins and skins[bg_key][1]:
                label = skins[bg_key][1]
            elif suf:
                label = f"Skin {suf.replace('_', ' ')}"
            else:
                label = "Default"
            return (
                {"name": f"{pname} — {label}" if label != "Default" else pname, "character": pname, "skin": label, "kind": "pet", "source": "kingofkinks"},
                f"pet:{pid}",
                label,
            )

        # 2. petSignature_<id>
        m = re.match(r"^petSignature_(\d+)$", folder)
        if m:
            pid = m.group(1)
            pname = pets.get(pid, f"Pet {pid}")
            wname = weapons.get(pid, "Signature Weapon")
            label = f"Signature ({wname})"
            return (
                {"name": f"{pname} — {label}", "character": pname, "skin": label, "kind": "signature", "source": "kingofkinks"},
                f"pet:{pid}",
                label,
            )

        # 3. PetEventSpine_PetEvent<id>_Lv<n> or PetEventButton_<id>
        m = re.match(r"^PetEventSpine_PetEvent(\d+)_(.+)$", folder)
        if m:
            pid, rest = m.group(1), m.group(2).replace("_", " ")
            pname = pets.get(pid, f"Pet {pid}")
            label = f"Event {rest}"
            return (
                {"name": f"{pname} — {label}", "character": pname, "skin": label, "kind": "event", "source": "kingofkinks"},
                f"pet:{pid}",
                label,
            )
        m = re.match(r"^PetEventSpine_PetEventButton_(\d+)$", folder)
        if m:
            pid = m.group(1)
            pname = pets.get(pid, f"Pet {pid}")
            label = "Event Button"
            return (
                {"name": f"{pname} — {label}", "character": pname, "skin": label, "kind": "event", "source": "kingofkinks"},
                f"pet:{pid}",
                label,
            )

        # 4. SexualDatingSpine / MultiverseEventSpine / NewYearEventSpine
        m = re.match(r"^(SexualDatingSpine|MultiverseEventSpine|NewYearEventSpine)_.*?(\d{4})(?:_(.+))?$", folder)
        if m:
            cat, pid, rest = m.group(1), m.group(2), (m.group(3) or "").replace("_", " ")
            tag = {"SexualDatingSpine": "Dating", "MultiverseEventSpine": "Multiverse", "NewYearEventSpine": "New Year"}[cat]
            pname = pets.get(pid, f"Pet {pid}")
            label = f"{tag} {rest}".strip()
            return (
                {"name": f"{pname} — {label}", "character": pname, "skin": label, "kind": "event", "source": "kingofkinks"},
                f"pet:{pid}",
                label,
            )

        # 5. Gods_God<id>_Lv<n>
        m = re.match(r"^Gods_God(\d+)_(.+)$", folder)
        if m:
            gid, rest = m.group(1), m.group(2).replace("_", " ")
            gname = gods.get(gid, f"Goddess {gid}")
            return (
                {"name": f"{gname} — {rest}", "character": gname, "skin": rest, "kind": "goddess", "source": "kingofkinks"},
                f"god:{gid}",
                rest,
            )

        # 6. GSpirit_GSpiritBG<id>
        m = re.match(r"^GSpirit_GSpiritBG(\d+)(.*)$", folder)
        if m:
            sid, rest = m.group(1), m.group(2).strip("_").replace("_", " ")
            sname = gspirits.get(sid, f"Spirit {sid}")
            label = rest or "Default"
            return (
                {"name": f"{sname} — {label}" if rest else sname, "character": sname, "skin": label, "kind": "gspirit", "source": "kingofkinks"},
                f"gspirit:{sid}",
                label,
            )

        # 7. Secretary_<id>_... / Secretary_SecretaryBG<id>
        m = re.match(r"^Secretary_(?:SecretaryBG)?(\d+)(?:_(.+))?$", folder)
        if m:
            sid, rest = m.group(1), (m.group(2) or "").replace("_", " ")
            sname = secretaries.get(sid, f"Secretary {sid}")
            label = rest or "Default"
            return (
                {"name": f"{sname} — {label}" if rest else sname, "character": sname, "skin": label, "kind": "secretary", "source": "kingofkinks"},
                f"sec:{sid}",
                label,
            )

        # 8. AvgSpine_<id>_AvgSpine
        m = re.match(r"^AvgSpine_(\d+)_(.+)$", folder)
        if m:
            sid, rest = m.group(1), m.group(2).replace("_", " ")
            sname = secretaries.get(sid) or pets.get(sid) or f"Character {sid}"
            fkey = f"sec:{sid}" if sid in secretaries else (f"pet:{sid}" if sid in pets else None)
            label = "Story Portrait" if rest == "AvgSpine" else rest
            return (
                {"name": f"{sname} — {label}", "character": sname, "skin": label, "kind": "avg", "source": "kingofkinks"},
                fkey,
                label,
            )

        clean = folder.replace("_", " ")
        return (
            {"name": clean, "character": clean, "skin": None, "kind": "other", "source": "kingofkinks"},
            None,
            clean,
        )

    def resolve_r18(folder: str) -> tuple[dict, str | None, str]:
        m = re.match(r"^AvgSpine_(\d+)_(.+)$", folder)
        if m:
            pid, rest = m.group(1), m.group(2).replace("_", " ")
            pname = pets.get(pid) or secretaries.get(pid) or f"Pet {pid}"
            label = f"Scene {rest}"
            return (
                {"name": f"{pname} — {label}", "character": pname, "skin": label, "kind": "r18", "source": "kingofkinks"},
                f"r18:{pid}",
                label,
            )
        m = re.match(r"^Pets_(PetBG(\d+)(?:_(.+))?)$", folder)
        if m:
            bg_key, pid, suf = m.group(1), m.group(2), m.group(3)
            pname = pets.get(pid, f"Pet {pid}")
            if bg_key in skins and skins[bg_key][1]:
                label = f"{skins[bg_key][1]} (R18)"
            else:
                label = f"Skin {(suf or '').replace('_', ' ')} (R18)".strip()
            return (
                {"name": f"{pname} — {label}", "character": pname, "skin": label, "kind": "r18", "source": "kingofkinks"},
                f"r18:{pid}",
                label,
            )
        clean = folder.replace("_", " ")
        return (
            {"name": clean, "character": clean, "skin": None, "kind": "r18", "source": "kingofkinks"},
            None,
            clean,
        )

    def write_pair(root_dir: Path, prefix: str, resolver, names_path: Path, fam_path: Path) -> tuple[int, int]:
        folders = sorted(
            d.name for d in root_dir.iterdir()
            if d.is_dir() and not d.name.startswith((".", "_"))
        ) if root_dir.is_dir() else []
        names = {}
        fam_buckets: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for f in folders:
            meta, fkey, label = resolver(f)
            names[f] = meta
            if fkey:
                fam_buckets[fkey].append((f, label, meta["kind"]))

        families = []
        kind_rank = {"pet": 0, "goddess": 0, "gspirit": 0, "secretary": 0, "avg": 1, "event": 2, "signature": 3, "r18": 0, "other": 9}
        for fkey in sorted(fam_buckets):
            items = fam_buckets[fkey]
            if len(items) < 2:
                continue
            items.sort(key=lambda x: (kind_rank.get(x[2], 9), 0 if x[1] == "Default" else 1, x[0]))
            root_id = f"{prefix}/{items[0][0]}"
            members = [{"id": f"{prefix}/{fn}", "label": lbl} for fn, lbl, _ in items]
            families.append({"root": root_id, "members": members})

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        names_path.write_text(json.dumps(names, ensure_ascii=False, indent=2) + "\n", "utf-8")
        fam_path.write_text(json.dumps({"families": families}, ensure_ascii=False, indent=2) + "\n", "utf-8")
        return len(names), len(families)

    n_main, f_main = write_pair(OUT_SPINE, "kingofkinks", resolve_main, NAMES_MAIN, FAMILY_MAIN)
    n_r18, f_r18 = write_pair(OUT_R18, "kingofkinks-r18", resolve_r18, NAMES_R18, FAMILY_R18)
    return {
        "names_main": n_main,
        "families_main": f_main,
        "names_r18": n_r18,
        "families_r18": f_r18,
        "pets_localized": len(pets),
        "gods_localized": len(gods),
        "skins_localized": len(skins),
    }


def select_targets(targets: dict[str, dict], only: str) -> list[tuple[str, dict]]:
    if only == "all":
        return sorted(targets.items())
    return sorted((k, v) for k, v in targets.items() if v["kind"] == only)


def compute_counts(targets: dict[str, dict]) -> dict[str, int]:
    c = Counter(v["kind"] for v in targets.values())
    return {
        "spine": c.get("spine", 0),
        "r18": c.get("r18", 0),
        "cg": c.get("cg", 0),
        "video": c.get("video", 0),
    }


def cmd_self_check() -> int:
    # 1. Verify euab decryptor
    dummy_name = "PetBG1038_S01.unity3d"
    h = hashlib.sha1(Path(dummy_name).stem.encode("ascii")).hexdigest().lower().encode("ascii")
    euab_off = max(8, sum(h) % 16)
    euab_blob = b"euab" + b"X" * (euab_off - 4) + b"UnityFS_PAYLOAD_OK"
    assert decrypt_kok_bundle(dummy_name, euab_blob) == b"UnityFS_PAYLOAD_OK", "euab decrypt mismatch"

    # 2. Verify eeab round-trip (with tail remainder not divisible by 16)
    plain = b"UnityFS-TEST-BLOCK-1234567890-ABCDEFGHIJKLMNOPQRSTUVWXYZ-TAIL"
    eeab_blob = _encrypt_eeab_for_test("PetBG1002.unity3d", plain)
    assert decrypt_kok_bundle("PetBG1002.unity3d", eeab_blob) == plain, "eeab decrypt mismatch"

    # 3. Verify live manifest endpoints
    manifests = fetch_all_manifests()
    version, targets, cfg_rows = build_plan(manifests)
    out = {
        "ok": True,
        "game": "kingofkinks",
        "version": version,
        "expected": len(targets),
        "counts": compute_counts(targets),
        "configs": sorted(cfg_rows.keys()),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check(only: str, force: bool) -> int:
    manifests = fetch_all_manifests()
    version, targets, cfg_rows = build_plan(manifests)
    state = load_state()
    items = state.get("items", {})
    skipped = state.get("skipped", {})

    selected = select_targets(targets, only)
    active = 0
    have = 0
    missing = 0
    changed_md5 = 0
    for sk, entry in selected:
        if sk in skipped and skipped[sk].get("md5") == entry["md5"] and not force:
            continue
        active += 1
        rec = items.get(sk)
        if not force and rec and rec.get("md5") == entry["md5"] and target_disk_ok(entry):
            have += 1
        elif not force and not rec and target_disk_ok(entry):
            # Existing on-disk asset restored prior to updater state bootstrap
            have += 1
        else:
            missing += 1
            if rec and rec.get("md5") != entry["md5"]:
                changed_md5 += 1

    cfg_changed = any(
        (state.get("configs", {}).get(k) or {}).get("md5") != v["md5"]
        for k, v in cfg_rows.items()
    )
    out = {
        "ok": True,
        "game": "kingofkinks",
        "version": version,
        "changed": missing > 0 or (only == "all" and not items and cfg_changed),
        "expected": active,
        "have": have,
        "missing": missing,
        "new": missing,
        "updated_md5": changed_md5,
        "configs_changed": cfg_changed,
        "counts": compute_counts(targets),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, only: str, force: bool, skip_meta: bool) -> int:
    log("mengambil manifest CDN King of Kinks (Nutaku + Steam)…")
    manifests = fetch_all_manifests()
    version, targets, cfg_rows = build_plan(manifests)
    state = load_state()
    items = state.setdefault("items", {})
    skipped = state.setdefault("skipped", {})
    saved_cfgs = state.setdefault("configs", {})
    lock = threading.Lock()

    selected = select_targets(targets, only)
    pending: list[tuple[str, dict]] = []
    bootstrapped = 0
    already_had = 0

    for sk, entry in selected:
        if not force and sk in skipped and skipped[sk].get("md5") == entry["md5"]:
            continue
        rec = items.get(sk)
        if not force and rec and rec.get("md5") == entry["md5"] and target_disk_ok(entry):
            already_had += 1
            continue
        if not force and not rec and target_disk_ok(entry):
            items[sk] = {
                "md5": entry["md5"],
                "source": entry["source"],
                "size": entry["size"],
                "bootstrapped": True,
            }
            bootstrapped += 1
            already_had += 1
            continue
        pending.append((sk, entry))

    if limit > 0:
        pending = pending[:limit]

    log(f"versi {version}: {len(selected)} target, {already_had} sudah ada (bootstrap={bootstrapped}), {len(pending)} perlu diunduh")

    downloaded = 0
    extracted = 0
    new_ids: list[str] = []
    errors: list[str] = []
    spine_versions: Counter = Counter()
    done = 0

    def process_one(sk: str, entry: dict):
        if entry["kind"] in ("spine", "r18"):
            res = extract_spine_entry(entry)
        else:
            res = extract_raw_entry(entry)
        return sk, entry, res

    if pending:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futs = [pool.submit(process_one, sk, ent) for sk, ent in pending]
            for fut in as_completed(futs):
                done += 1
                try:
                    sk, entry, res = fut.result()
                    with lock:
                        if res.get("skipped"):
                            skipped[sk] = {"md5": entry["md5"], "reason": res.get("reason", "")}
                        else:
                            skipped.pop(sk, None)
                            is_new = sk not in items
                            items[sk] = {
                                "md5": entry["md5"],
                                "source": entry["source"],
                                "size": entry["size"],
                            }
                            downloaded += 1
                            if entry["kind"] in ("spine", "r18"):
                                extracted += 1
                                if res.get("version"):
                                    spine_versions[res["version"]] += 1
                            if is_new:
                                new_ids.append(entry["id"])
                except Exception as exc:
                    with lock:
                        errors.append(f"{exc}")
                if done % 25 == 0 or done == len(pending):
                    with lock:
                        state["version"] = version
                        save_state(state)
                    log(f"  progres {done}/{len(pending)} (ok={downloaded}, skip={len(skipped)}, gagal={len(errors)})")

    meta_stats = {}
    if not skip_meta:
        log("memperbarui metadata nama & family (Localization.csv + GodSetting + PetSkinSetting)…")
        try:
            meta_stats = build_metadata(cfg_rows)
            for k, v in cfg_rows.items():
                saved_cfgs[k] = {"md5": v["md5"], "size": v["size"]}
            log(
                f"metadata: main={meta_stats['names_main']} nama / {meta_stats['families_main']} family | "
                f"r18={meta_stats['names_r18']} nama / {meta_stats['families_r18']} family"
            )
        except Exception as exc:
            errors.append(f"metadata: {exc}")
            log(f"  WARN metadata gagal: {exc}")

    # Prune stale state keys only on full clean run
    if only == "all" and limit == 0 and not errors:
        valid_keys = set(targets.keys())
        state["items"] = {k: v for k, v in items.items() if k in valid_keys}
        state["skipped"] = {k: v for k, v in skipped.items() if k in valid_keys}

    state["version"] = version
    save_state(state)

    # Compute final expected/have/missing
    active = 0
    have = 0
    for sk, entry in select_targets(targets, only):
        if sk in state["skipped"] and state["skipped"][sk].get("md5") == entry["md5"]:
            continue
        active += 1
        rec = state["items"].get(sk)
        if rec and rec.get("md5") == entry["md5"] and target_disk_ok(entry):
            have += 1

    out = {
        "ok": len(errors) == 0,
        "game": "kingofkinks",
        "version": version,
        "expected": active,
        "have": have,
        "missing": max(0, active - have),
        "downloaded": downloaded,
        "extracted": extracted,
        "already_had": already_had,
        "bootstrapped": bootstrapped,
        "new": len(new_ids),
        "new_ids": sorted(new_ids),
        "failed": len(errors),
        "errors": errors[:20],
        "counts": compute_counts(targets),
        "spine_versions": dict(spine_versions),
        "meta": meta_stats,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="King of Kinks live CDN updater (Nutaku + Steam)")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", choices=("all", "spine", "r18", "cg", "video"), default="all")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-meta", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check()
    if args.check:
        return cmd_check(args.only, args.force)
    if args.apply:
        return cmd_apply(args.workers, args.limit, args.only, args.force, args.skip_meta)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
