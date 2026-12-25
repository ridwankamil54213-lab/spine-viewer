#!/srv/venv-spine/bin/python
"""Pembaru & ekstraktor aset live CDN Ash Arms (アッシュアームズ-灰燼戦線-, Cydonia).

Sumber resmi LIVE (com.cydonia.asharmdolls, tanpa Redroid / APK):
  1. POST http://gl.prod.asharms.com:7055/AsharmsLogin/getRouteVersion
     (fallback http://47.74.10.0:7055/AsharmsLogin/getRouteVersion)
     Body form `data=<HEX_UPPER>` = DES-CBC(PKCS7, key="HgKeAEzJ", iv="Areyoumy")
     dari plaintext `version=1.0.26&channelid=999`.
     Respons JSON: {"code":"1","resourceurl":"https://jp.asharms.com/prod/","MD5":"<android>,<ios>"}.
  2. GET {resourceurl}android/DownLoadList.txt.{android_md5}
     Daftar `#`-terpisah: `name,rel_path,md5,size`.
     Setiap berkas diunduh dari `{resourceurl}android/{rel_path}.{md5}` (suffix `.{md5}` wajib).
  3. Config JSON (`base64(gzip(utf-8-sig))`):
     CharacterSet, ArmsSet, ArmsDataDetail, ItemSet, EnemyDataSet, ArmBundleInfo, EnemyBundleInfo.
  4. Bundle UnityFS (plain 2017.4 / 2019.4):
     - Live2D Cubism 4 (`l2d_*`) -> `assets/asharms-l2d/<bundle>/` (.moc3 + texture_*.png + motions/*.motion3.json)
     - Spine 3.7 JSON PMA (`dolls*`, `sd_dol*`, `sd_arp*`, `enemy*`) -> `assets/asharms/<stem>/`
     - Portrait thumbs -> `public/thumbs/{asharms,asharms-l2d}/*.webp` + `_manifest.json`.
     (`room_spine` dilewati karena hanya backup lama dari 14 doll yang sudah ada di `sd_dol*`.)

Pemakaian:
  /srv/venv-spine/bin/python tools/asharms/update.py --self-check
  /srv/venv-spine/bin/python tools/asharms/update.py --check
  /srv/venv-spine/bin/python tools/asharms/update.py --apply [--workers 8] [--limit N] [--only all|l2d|spine] [--force]
"""
from __future__ import annotations

import argparse
import base64
import binascii
import concurrent.futures
import gzip
import json
import os
import re
import shutil
import struct
import sys
import threading
import time
import warnings
from collections import Counter, defaultdict
from pathlib import Path

warnings.filterwarnings("ignore", message="No valid Unity version found")

from Crypto.Cipher import DES
from Crypto.Util.Padding import pad
from PIL import Image
import requests
from requests.adapters import HTTPAdapter
import UnityPy

ROOT = Path(__file__).resolve().parents[2]
OUT_SPINE = Path(os.environ.get("AA_OUT_SPINE", str(ROOT / "assets" / "asharms")))
OUT_L2D = Path(os.environ.get("AA_OUT_L2D", str(ROOT / "assets" / "asharms-l2d")))
DATA_DIR = ROOT / "data"
NAMES_SPINE = DATA_DIR / "asharms-names.json"
FAMILY_SPINE = DATA_DIR / "asharms-family.json"
NAMES_L2D = DATA_DIR / "asharms-l2d-names.json"
FAMILY_L2D = DATA_DIR / "asharms-l2d-family.json"
THUMBS_SPINE = Path(os.environ.get("AA_THUMBS_SPINE", str(ROOT / "public" / "thumbs" / "asharms")))
THUMBS_L2D = Path(os.environ.get("AA_THUMBS_L2D", str(ROOT / "public" / "thumbs" / "asharms-l2d")))
MANIFEST_SPINE = THUMBS_SPINE / "_manifest.json"
MANIFEST_L2D = THUMBS_L2D / "_manifest.json"

CACHE_DIR = Path(os.environ.get("AA_CACHE", "/srv/spine-assets/asharms"))
THUMBS_CACHE = CACHE_DIR / "thumbs_cache"
CONFIG_CACHE = CACHE_DIR / "configs"
STATE_FILE = CACHE_DIR / "state.json"

ROUTE_ENDPOINTS = (
    "http://gl.prod.asharms.com:7055/AsharmsLogin/getRouteVersion",
    "http://47.74.10.0:7055/AsharmsLogin/getRouteVersion",
)
DES_KEY = b"HgKeAEzJ"
DES_IV = b"Areyoumy"
ROUTE_PAYLOAD = "version=1.0.26&channelid=999"
UA = {"User-Agent": "UnityPlayer/2022.3.62f2c1"}
REF_POSE_EPS = 1e-4

CONFIG_NAMES = (
    "CharacterSet",
    "ArmsSet",
    "ArmsDataDetail",
    "ItemSet",
    "EnemyDataSet",
    "ArmBundleInfo",
    "EnemyBundleInfo",
)
SPINE_PREFIXES = ("dolls", "sd_dol", "sd_arp", "enemy")
TEX_SKIP = {"uidissolvenoise"}

DOLL_THUMB_RE = re.compile(r"^(ARM\d+)_(Normal|Battle|Get)$", re.I)
EMY_CARD_RE = re.compile(r"^(EMY\d+)_Card$", re.I)
EMY_AVATAR_RE = re.compile(r"^(EMY\d+)$", re.I)
L2D_ID_RE = re.compile(r"^l2d_arm(\d{4})(\d+)_(normal|battle)$", re.I)
ARM_ID_RE = re.compile(r"^ARM(\d{4})(\d+)$", re.I)
SD_DOL_RE = re.compile(r"^SD_DOL(\d{4})(?:_(.+))?$", re.I)
SD_ARP_RE = re.compile(r"^SD_ARP(\d+)(?:_(.+))?$", re.I)
EMY_ID_RE = re.compile(r"^EMY(\d+)$", re.I)
SAFE_ASCII_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SPINE_VER_RE = re.compile(rb'"spine"\s*:\s*"([^"]+)"')

RARITY_LABELS = {
    "1": "★",
    "2": "★★",
    "3": "★★★",
}
CHAR_CLASS_LABELS = {
    "1": "Fighter",
    "2": "Attacker",
    "3": "Bomber",
    "4": "Tank",
    "5": "Tank Destroyer",
    "6": "SPAA",
    "7": "Artillery",
}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def sanitize_ascii(s: str) -> str:
    s = str(s).replace("备用", "alt")
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("._ ")
    return s or "model"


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


def _atomic_swap_dir(stage: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        old_bak = dest.parent / f".{dest.name}.old.{os.getpid()}.{threading.get_ident()}"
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


_TLS = threading.local()


def _get_session() -> requests.Session:
    sess = getattr(_TLS, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        sess.headers.update(UA)
        _TLS.session = sess
    return sess


def http_get(url: str, timeout: int = 90, retries: int = 3) -> bytes:
    last_err: Exception | None = None
    sess = _get_session()
    for attempt in range(retries):
        try:
            r = sess.get(url, timeout=timeout)
            r.raise_for_status()
            return r.content
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"GET failed {url}: {last_err}")


def des_encrypt_hex(plaintext: str) -> str:
    cipher = DES.new(DES_KEY, DES.MODE_CBC, DES_IV)
    return cipher.encrypt(pad(plaintext.encode("utf-8"), 8)).hex().upper()


def fetch_route_and_manifest() -> dict:
    encrypted = des_encrypt_hex(ROUTE_PAYLOAD)
    route_info = None
    last_err: Exception | None = None
    sess = _get_session()
    for endpoint in ROUTE_ENDPOINTS:
        try:
            r = sess.post(
                endpoint,
                data={"data": encrypted},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15,
            )
            r.raise_for_status()
            info = r.json()
            if str(info.get("code")) == "1" and info.get("resourceurl") and info.get("MD5"):
                route_info = info
                break
            last_err = RuntimeError(f"Unexpected response from {endpoint}: {info}")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    if not route_info:
        raise RuntimeError(f"getRouteVersion failed on all endpoints: {last_err}")

    resource_url = str(route_info["resourceurl"])
    if not resource_url.endswith("/"):
        resource_url += "/"
    android_md5 = str(route_info["MD5"]).split(",", 1)[0].strip()
    manifest_url = f"{resource_url}android/DownLoadList.txt.{android_md5}"
    raw_text = http_get(manifest_url, timeout=30).decode("utf-8", errors="ignore")

    entries: dict[str, dict] = {}
    res_ver = ""
    game_ver = ""
    for tok in raw_text.split("#"):
        tok = tok.strip()
        if not tok:
            continue
        parts = tok.split(",")
        if len(parts) < 4:
            continue
        name, rel, md5, sz = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        if name == "Version":
            if "|" in sz:
                game_ver, res_ver = sz.split("|", 1)
            else:
                res_ver = sz
            continue
        entries[name] = {
            "name": name,
            "rel": rel,
            "md5": md5,
            "size": int(sz) if sz.isdigit() else 0,
        }

    if not entries:
        raise RuntimeError(f"Empty DownLoadList.txt from {manifest_url}")

    l2d_bundles = sorted(k for k in entries if k.startswith("l2d_"))
    spine_bundles = sorted(k for k in entries if k.startswith(SPINE_PREFIXES))
    return {
        "cdn": resource_url,
        "app_version": str(route_info.get("APPVersion") or ""),
        "game_version": game_ver,
        "version": res_ver or str(route_info.get("APPVersion") or ""),
        "manifest_md5": android_md5,
        "entries": entries,
        "l2d_bundles": l2d_bundles,
        "spine_bundles": spine_bundles,
    }


def bundle_url(cdn: str, entry: dict) -> str:
    return f"{cdn}android/{entry['rel']}.{entry['md5']}"


# ---------------------------------------------------------------------------
# Disk validation helpers
# ---------------------------------------------------------------------------

def l2d_disk_ok(folder_path: Path) -> bool:
    if not folder_path.is_dir():
        return False
    has_moc = False
    has_tex = False
    for p in folder_path.iterdir():
        if not p.is_file() or p.stat().st_size <= 0:
            continue
        low = p.name.lower()
        if low.endswith(".moc3"):
            has_moc = True
        elif low.endswith(".png"):
            has_tex = True
    motions = folder_path / "motions"
    has_motion = motions.is_dir() and any(
        p.is_file() and p.name.endswith(".motion3.json") and p.stat().st_size > 0
        for p in motions.iterdir()
    )
    return has_moc and has_tex and has_motion


def spine_disk_ok(folder_path: Path) -> bool:
    if not folder_path.is_dir():
        return False
    has_skel = False
    has_atlas = False
    has_img = False
    for p in folder_path.iterdir():
        if not p.is_file() or p.stat().st_size <= 0:
            continue
        low = p.name.lower()
        if low.endswith((".json", ".skel")):
            has_skel = True
        elif low.endswith(".atlas"):
            has_atlas = True
        elif low.endswith((".png", ".webp", ".jpg")):
            has_img = True
    return has_skel and has_atlas and has_img


# ---------------------------------------------------------------------------
# Live2D extraction (Cubism 4 + Unity AnimationClip -> motion3.json)
# ---------------------------------------------------------------------------

def _crc32(s: str) -> int:
    return binascii.crc32(s.encode("utf-8")) & 0xFFFFFFFF


def parse_streamed(streamed_clip) -> list[tuple[float, list[tuple[int, float, float, float]]]]:
    data = getattr(streamed_clip, "data", None) or []
    if not data:
        return []
    buf = b"".join(struct.pack("<I", v & 0xFFFFFFFF) for v in data)
    frames, pos = [], 0
    while pos + 8 <= len(buf):
        t = struct.unpack_from("<f", buf, pos)[0]
        pos += 4
        if t == float("inf"):
            break
        n = struct.unpack_from("<i", buf, pos)[0]
        pos += 4
        if n < 0 or pos + n * 20 > len(buf):
            break
        keys = []
        for _ in range(n):
            idx = struct.unpack_from("<i", buf, pos)[0]
            _c1, in_s, out_s, val = struct.unpack_from("<4f", buf, pos + 4)
            pos += 20
            keys.append((idx, val, in_s, out_s))
        frames.append((t, keys))
    return frames


def build_motion(clip, targets) -> dict | None:
    muscle = getattr(clip, "m_MuscleClip", None)
    if not muscle or not getattr(muscle, "m_Clip", None):
        return None
    cdata = muscle.m_Clip.data
    streamed = getattr(cdata, "m_StreamedClip", None)
    dense = getattr(cdata, "m_DenseClip", None)
    const_clip = getattr(cdata, "m_ConstantClip", None)

    frames = parse_streamed(streamed) if streamed else []
    s_count = int(getattr(streamed, "curveCount", 0) or 0) if streamed else 0
    d_count = int(getattr(dense, "m_CurveCount", 0) or 0) if dense else 0
    c_data = list(getattr(const_clip, "data", None) or []) if const_clip else []

    duration = float(getattr(muscle, "m_StopTime", 0.0) or 0.0) - float(
        getattr(muscle, "m_StartTime", 0.0) or 0.0
    )
    if duration <= 0:
        duration = 1.0
    fps = float(getattr(clip, "m_SampleRate", 30.0) or 30.0)

    series: dict[int, list[tuple[float, float]]] = {}
    for t, keys in frames:
        if t < -REF_POSE_EPS:
            continue
        tt = 0.0 if abs(t) < 1e-6 else float(t)
        for idx, v, _i, _o in keys:
            series.setdefault(idx, []).append((tt, float(v)))

    if d_count > 0:
        d_begin = float(getattr(dense, "m_BeginTime", 0.0) or 0.0)
        d_sr = float(getattr(dense, "m_SampleRate", fps) or fps)
        d_frames = int(getattr(dense, "m_FrameCount", 0) or 0)
        d_samples = list(getattr(dense, "m_SampleArray", None) or [])
        for fi in range(d_frames):
            tt = d_begin + (fi / d_sr)
            base_off = fi * d_count
            if base_off + d_count > len(d_samples):
                break
            for ci in range(d_count):
                series.setdefault(s_count + ci, []).append((float(tt), float(d_samples[base_off + ci])))

    const_offset = s_count + d_count
    for ci, val in enumerate(c_data):
        idx = const_offset + ci
        if idx not in series:
            v = float(val)
            series[idx] = [(0.0, v), (round(duration, 4), v)]

    curves, total_seg, total_pts = [], 0, 0
    for idx in sorted(series.keys()):
        tgt = targets[idx] if idx < len(targets) else None
        if not tgt:
            continue
        target, pid = tgt
        pts = sorted(series[idx], key=lambda x: x[0])
        if not pts:
            continue
        dedup = []
        for t, v in pts:
            if dedup and abs(dedup[-1][0] - t) < 1e-5:
                dedup[-1] = (t, v)
            else:
                dedup.append((t, v))
        if len(dedup) == 1:
            v0 = dedup[0][1]
            dedup = [(0.0, v0), (round(duration, 4), v0)]

        segs = [round(dedup[0][0], 4), round(dedup[0][1], 4)]
        for t, v in dedup[1:]:
            segs.extend([0, round(t, 4), round(v, 4)])
        curves.append({"Target": target, "Id": pid, "Segments": segs})
        total_seg += len(dedup) - 1
        total_pts += len(dedup)

    if not curves:
        return None

    return {
        "Version": 3,
        "Meta": {
            "Duration": round(duration, 3),
            "Fps": fps,
            "Loop": True,
            "AreBeziersRestricted": True,
            "CurveCount": len(curves),
            "TotalSegmentCount": total_seg,
            "TotalPointCount": total_pts,
            "UserDataCount": 0,
            "TotalUserDataSize": 0,
        },
        "Curves": curves,
    }


def extract_l2d_bundle(entry: dict, cdn: str) -> tuple[str, list[str], dict]:
    bname = entry["name"]
    raw_bundle = http_get(bundle_url(cdn, entry), timeout=120)
    env = UnityPy.load(raw_bundle)

    folder = sanitize_ascii(bname)
    dest = OUT_L2D / folder
    stage = OUT_L2D / f".{folder}.{os.getpid()}.{threading.get_ident()}.part"

    moc_bytes: bytes | None = None
    moc_ver: int | None = None
    go_names: set[str] = set()
    textures: list[tuple[str, Image.Image]] = []
    all_imgs: list[Image.Image] = []
    clips = []

    for obj in env.objects:
        t = obj.type.name
        if t == "MonoBehaviour":
            if moc_bytes is not None:
                continue
            try:
                raw = obj.get_raw_data()
                idx = raw.find(b"MOC3")
                if 0 <= idx < 128:
                    if idx >= 4:
                        blen = struct.unpack_from("<i", raw, idx - 4)[0]
                        if 0 < blen <= len(raw) - idx:
                            moc_bytes = raw[idx : idx + blen]
                        else:
                            moc_bytes = raw[idx:]
                    else:
                        moc_bytes = raw[idx:]
                    if len(moc_bytes) >= 8:
                        moc_ver = struct.unpack_from("<I", moc_bytes, 4)[0]
            except Exception:
                continue
        elif t == "GameObject":
            try:
                nm = getattr(obj.read(), "m_Name", "")
                if nm:
                    go_names.add(str(nm))
            except Exception:
                pass
        elif t == "Texture2D":
            try:
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").strip()
                w = int(getattr(d, "m_Width", 0) or 0)
                h = int(getattr(d, "m_Height", 0) or 0)
                if not nm or w <= 0 or h <= 0 or nm.lower() in TEX_SKIP:
                    continue
                img = d.image
                if img is not None:
                    textures.append((nm, img))
                    all_imgs.append(img)
            except Exception:
                pass
        elif t == "AnimationClip":
            try:
                clips.append(obj.read())
            except Exception:
                pass

    if not moc_bytes:
        for im in all_imgs:
            im.close()
        return "skipped_empty", [], {}

    numbered = [x for x in textures if re.match(r"^texture_\d+$", x[0], re.I)]
    if numbered:
        textures = numbered
    if not textures:
        for im in all_imgs:
            im.close()
        return "skipped_empty", [], {}

    lookup: dict[int, tuple[str, str]] = {}
    for nm in go_names:
        lookup[_crc32("Parameters/" + nm)] = ("Parameter", nm)
        lookup[_crc32("Parts/" + nm)] = ("PartOpacity", nm)

    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    motion_count = 0
    try:
        (stage / f"{folder}.moc3").write_bytes(moc_bytes)
        seen_tex: set[str] = set()
        for nm, img in sorted(textures, key=lambda x: x[0]):
            safe_nm = sanitize_ascii(os.path.basename(nm))
            if safe_nm in seen_tex:
                continue
            seen_tex.add(safe_nm)
            img.save(stage / f"{safe_nm}.png", format="PNG", compress_level=1)

        if clips:
            motions_dir = stage / "motions"
            named_raw_clean = {
                sanitize_ascii(str(getattr(c, "m_Name", "") or "").strip()).lower()
                for c in clips
                if str(getattr(c, "m_Name", "") or "").strip()
            }
            used_clip_names: set[str] = set()
            motion_idx = 0
            for clip in clips:
                raw_nm = str(getattr(clip, "m_Name", "") or "").strip()
                bindings = getattr(getattr(clip, "m_ClipBindingConstant", None), "genericBindings", None) or []
                targets = [lookup.get(b.path & 0xFFFFFFFF) for b in bindings]
                motion = build_motion(clip, targets)
                if not motion:
                    continue
                if raw_nm:
                    base_c = sanitize_ascii(raw_nm)
                elif "idle" not in used_clip_names and "idle" not in named_raw_clean:
                    base_c = "idle"
                else:
                    motion_idx += 1
                    base_c = f"motion_{motion_idx}"
                safe_c = base_c
                dup_i = 2
                while safe_c.lower() in used_clip_names:
                    safe_c = f"{base_c}_{dup_i}"
                    dup_i += 1
                used_clip_names.add(safe_c.lower())
                motions_dir.mkdir(parents=True, exist_ok=True)
                (motions_dir / f"{safe_c}.motion3.json").write_bytes(
                    json.dumps(motion, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
                motion_count += 1

        _atomic_swap_dir(stage, dest)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    finally:
        for im in all_imgs:
            im.close()

    return "ok", [folder], {"moc_ver": moc_ver, "motions": motion_count}


# ---------------------------------------------------------------------------
# Spine extraction + portrait thumbnail extraction
# ---------------------------------------------------------------------------

def _read_textasset_raw(obj) -> tuple[str, bytes]:
    raw_o = obj.get_raw_data()
    nlen = struct.unpack_from("<I", raw_o, 0)[0]
    nm = raw_o[4 : 4 + nlen].decode("utf-8", "replace")
    off = (4 + nlen + 3) & ~3
    slen = struct.unpack_from("<I", raw_o, off)[0]
    return nm, raw_o[off + 4 : off + 4 + slen]


def _pptr_id(val) -> int:
    if isinstance(val, dict):
        return int(val.get("m_PathID") or 0)
    return int(getattr(val, "path_id", 0) or 0)


def _extract_main_tex_pid(mat_obj) -> int:
    try:
        d = mat_obj.read()
        tex_envs = d.m_SavedProperties.m_TexEnvs
        items = tex_envs.items() if isinstance(tex_envs, dict) else tex_envs
        first_pid = 0
        for k, v in items:
            pid = _pptr_id(getattr(v, "m_Texture", None))
            if not pid:
                continue
            if not first_pid:
                first_pid = pid
            if str(k) == "_MainTex":
                return pid
        return first_pid
    except Exception:
        return 0


def _parse_atlas_pages(atlas_text: str) -> list[dict]:
    """Parse atlas page blocks (name + optional size: W,H)."""
    lines = atlas_text.splitlines()
    pages: list[dict] = []
    cur: dict | None = None
    for idx, line in enumerate(lines):
        s = line.strip()
        if not s:
            cur = None
            continue
        if ":" not in s and re.search(r"\.(png|webp|jpg|jpeg)$", s, re.I):
            cur = {"line_idx": idx, "raw": s, "stem": Path(s.replace("\\", "/")).stem, "size": None}
            pages.append(cur)
        elif cur is not None and s.lower().startswith("size:") and cur["size"] is None:
            m = re.match(r"size:\s*(\d+)\s*,\s*(\d+)", s, re.I)
            if m:
                cur["size"] = (int(m.group(1)), int(m.group(2)))
    return pages


def _make_thumb_webp(img: Image.Image, out_path: Path, is_card: bool = False) -> bool:
    if out_path.is_file() and out_path.stat().st_size >= 100:
        return False
    rgba = img.convert("RGBA")
    bbox = rgba.getbbox()
    if bbox:
        # Trim empty transparent margins so the portrait fills the thumbnail nicely.
        alpha = rgba.getchannel("A")
        mask = alpha.point(lambda a: 255 if a > 10 else 0)
        tb = mask.getbbox()
        if tb and (tb[2] - tb[0]) >= 32 and (tb[3] - tb[1]) >= 32:
            rgba = rgba.crop(tb)
    w, h = rgba.size
    if w <= 0 or h <= 0:
        return False
    if h > w * 1.15:
        side = min(w, h)
        x0 = (w - side) // 2
        y0 = 0
        crop = rgba.crop((x0, y0, x0 + side, y0 + side))
    elif w > h * 1.15 and is_card:
        side = h
        x0 = (w - side) // 2
        crop = rgba.crop((x0, 0, x0 + side, side))
    elif w > h * 1.15:
        side = h
        x0 = (w - side) // 2
        crop = rgba.crop((x0, 0, x0 + side, side))
    else:
        side = min(w, h)
        x0 = (w - side) // 2
        y0 = (h - side) // 2
        crop = rgba.crop((x0, y0, x0 + side, y0 + side))

    thumb = crop.resize((160, 160), Image.Resampling.LANCZOS)
    THUMBS_CACHE.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    thumb.save(tmp, format="WEBP", quality=82, method=4)
    os.replace(tmp, out_path)
    return True


def extract_spine_bundle(entry: dict, cdn: str, save_thumbs: bool = True) -> tuple[str, list[str], dict]:
    bname = entry["name"]
    raw_bundle = http_get(bundle_url(cdn, entry), timeout=120)
    env = UnityPy.load(raw_bundle)

    is_dolls_bundle = bname.startswith("dolls")
    is_enemy_bundle = bname.startswith("enemy")

    text_assets: dict[int, tuple[str, bytes]] = {}
    tex_by_pid: dict[int, tuple[str, int, int, object]] = {}
    tex_by_name: dict[str, list[tuple[int, int, int, object]]] = defaultdict(list)
    mat_to_tex: dict[int, int] = {}
    atlas_mb_tex: dict[int, list[int]] = {}
    skel_to_atlas_mb: list[tuple[int, list[int]]] = []
    atlas_mb_to_file: dict[int, int] = {}

    for obj in env.objects:
        t = obj.type.name
        if t == "TextAsset":
            try:
                nm, payload = _read_textasset_raw(obj)
                text_assets[obj.path_id] = (nm, payload)
            except Exception:
                continue
        elif t == "Texture2D":
            try:
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").strip()
                w = int(getattr(d, "m_Width", 0) or 0)
                h = int(getattr(d, "m_Height", 0) or 0)
                if not nm or w <= 0 or h <= 0:
                    continue
                rec = (nm, w, h, d)
                tex_by_pid[obj.path_id] = rec
                tex_by_name[nm.lower()].append((obj.path_id, w, h, d))
            except Exception:
                continue
        elif t == "Material":
            tpid = _extract_main_tex_pid(obj)
            if tpid:
                mat_to_tex[obj.path_id] = tpid
        elif t == "MonoBehaviour":
            try:
                tree = obj.read_typetree()
                if "atlasFile" in tree and "materials" in tree:
                    af_pid = _pptr_id(tree.get("atlasFile"))
                    if af_pid:
                        atlas_mb_to_file[obj.path_id] = af_pid
                        tex_pids = []
                        for mp in tree.get("materials") or []:
                            mpid = _pptr_id(mp)
                            if mpid in mat_to_tex:
                                tex_pids.append(mat_to_tex[mpid])
                            elif mpid:
                                # Material might appear later in env.objects; store negative/raw marker?
                                pass
                        # Defer resolution if materials weren't read yet
                        atlas_mb_tex[obj.path_id] = [(_pptr_id(mp)) for mp in (tree.get("materials") or []) if _pptr_id(mp)]
                elif "skeletonJSON" in tree and "atlasAssets" in tree:
                    sj_pid = _pptr_id(tree.get("skeletonJSON"))
                    aa_pids = [_pptr_id(a) for a in (tree.get("atlasAssets") or []) if _pptr_id(a)]
                    if sj_pid and aa_pids:
                        skel_to_atlas_mb.append((sj_pid, aa_pids))
            except Exception:
                continue

    # Resolve AtlasAsset MonoBehaviour -> Material -> _MainTex Texture2D path_ids
    atlas_file_to_tex_pids: dict[int, list[int]] = {}
    for amb_pid, mat_pids in atlas_mb_tex.items():
        af_pid = atlas_mb_to_file.get(amb_pid, 0)
        if not af_pid:
            continue
        tpids = [mat_to_tex[mp] for mp in mat_pids if mp in mat_to_tex]
        if tpids:
            atlas_file_to_tex_pids[af_pid] = tpids

    # Extract portrait thumbnails during the same bundle pass
    thumbs_saved = 0
    if save_thumbs and (is_dolls_bundle or is_enemy_bundle):
        for nm, w, h, d in tex_by_pid.values():
            try:
                if is_dolls_bundle and DOLL_THUMB_RE.match(nm):
                    out_p = THUMBS_CACHE / f"{nm.lower()}.webp"
                    if not (out_p.is_file() and out_p.stat().st_size >= 100):
                        img = d.image
                        if img is not None:
                            try:
                                if _make_thumb_webp(img, out_p, is_card=False):
                                    thumbs_saved += 1
                            finally:
                                img.close()
                elif is_enemy_bundle:
                    if EMY_CARD_RE.match(nm):
                        out_p = THUMBS_CACHE / f"{nm.lower()}.webp"
                        if not (out_p.is_file() and out_p.stat().st_size >= 100):
                            img = d.image
                            if img is not None:
                                try:
                                    if _make_thumb_webp(img, out_p, is_card=True):
                                        thumbs_saved += 1
                                finally:
                                    img.close()
                    elif EMY_AVATAR_RE.match(nm) and w == h and w <= 256:
                        out_p = THUMBS_CACHE / f"{nm.lower()}_avatar.webp"
                        if not (out_p.is_file() and out_p.stat().st_size >= 100):
                            img = d.image
                            if img is not None:
                                try:
                                    if _make_thumb_webp(img, out_p, is_card=False):
                                        thumbs_saved += 1
                                finally:
                                    img.close()
            except Exception as exc:  # noqa: BLE001
                log(f"  peringatan thumb {bname}/{nm}: {exc}")

    # Classify TextAssets into skeletons and atlases
    skels_by_pid: dict[int, tuple[str, bytes]] = {}
    atlases_by_pid: dict[int, tuple[str, str]] = {}
    atlases_by_stem: dict[str, list[int]] = defaultdict(list)

    for pid, (nm, payload) in text_assets.items():
        low_nm = nm.lower()
        if low_nm.endswith((".atlas", ".atlas.txt")):
            text = payload.decode("utf-8", errors="replace")
            atlases_by_pid[pid] = (nm, text)
            stem = re.sub(r"\.atlas(\.txt)?$", "", nm, flags=re.I).lower()
            atlases_by_stem[stem].append(pid)
            continue
        stripped = payload.lstrip()
        if stripped.startswith(b"{") and b'"skeleton"' in stripped[:256]:
            skels_by_pid[pid] = (nm, payload)

    if not skels_by_pid or not atlases_by_pid:
        return "skipped_empty", [], {"thumbs_saved": thumbs_saved}

    # Build skeleton -> atlas pid mapping
    skel_atlas_map: dict[int, int] = {}
    for sj_pid, aa_pids in skel_to_atlas_mb:
        if sj_pid not in skels_by_pid:
            continue
        for aa_pid in aa_pids:
            af_pid = atlas_mb_to_file.get(aa_pid, 0)
            if af_pid in atlases_by_pid:
                skel_atlas_map[sj_pid] = af_pid
                break

    models_out: list[str] = []
    versions: Counter[str] = Counter()
    warnings_list: list[str] = []

    for sj_pid, (skel_name, skel_bytes) in sorted(skels_by_pid.items(), key=lambda kv: kv[1][0]):
        af_pid = skel_atlas_map.get(sj_pid)
        if not af_pid:
            cands = atlases_by_stem.get(re.sub(r"\.json$", "", skel_name, flags=re.I).lower()) or []
            if cands:
                af_pid = cands[0]
        if not af_pid:
            warnings_list.append(f"{bname}: no atlas for {skel_name}")
            continue

        _atlas_name, atlas_text = atlases_by_pid[af_pid]
        pages = _parse_atlas_pages(atlas_text)
        if not pages:
            warnings_list.append(f"{bname}: no pages in atlas for {skel_name}")
            continue

        safe_stem = sanitize_ascii(re.sub(r"\.json$", "", skel_name, flags=re.I))
        linked_tpids = atlas_file_to_tex_pids.get(af_pid) or []
        lines = atlas_text.splitlines()
        page_files: list[tuple[str, object]] = []
        missing_page = False

        for pidx, page in enumerate(pages):
            pstem_low = page["stem"].lower()
            expected_sz = page["size"]
            chosen_tex = None

            # 1) Atlas -> Material -> _MainTex PPtr matching page stem or position
            for tpid in linked_tpids:
                if tpid not in tex_by_pid:
                    continue
                tnm, tw, th, td = tex_by_pid[tpid]
                if tnm.lower() == pstem_low and (expected_sz is None or (tw, th) == expected_sz):
                    chosen_tex = (tnm, tw, th, td)
                    break
            if chosen_tex is None and pidx < len(linked_tpids) and linked_tpids[pidx] in tex_by_pid:
                tnm, tw, th, td = tex_by_pid[linked_tpids[pidx]]
                if tnm.lower() == pstem_low:
                    chosen_tex = (tnm, tw, th, td)

            # 2) Exact (w, h) match in tex_by_name[page_stem_lower]
            cands = tex_by_name.get(pstem_low) or []
            if chosen_tex is None and expected_sz is not None:
                for _tpid, tw, th, td in cands:
                    if (tw, th) == expected_sz:
                        chosen_tex = (page["stem"], tw, th, td)
                        break

            # 3) Fallback: linked PPtr by index if only one page or same count, else largest area
            if chosen_tex is None and len(linked_tpids) == len(pages) and linked_tpids[pidx] in tex_by_pid:
                tnm, tw, th, td = tex_by_pid[linked_tpids[pidx]]
                chosen_tex = (tnm, tw, th, td)
            if chosen_tex is None and cands:
                best = max(cands, key=lambda x: x[1] * x[2])
                chosen_tex = (page["stem"], best[1], best[2], best[3])

            if chosen_tex is None:
                missing_page = True
                warnings_list.append(f"{bname}/{skel_name}: missing page {page['raw']!r}")
                break

            safe_page_stem = sanitize_ascii(page["stem"])
            if len(pages) == 1 and safe_page_stem.lower() == safe_stem.lower():
                png_name = f"{safe_stem}.png"
            else:
                png_name = f"{safe_page_stem}.png"
            # Avoid colliding page filenames inside same folder
            existing_names = {pf[0].lower() for pf in page_files}
            if png_name.lower() in existing_names:
                png_name = f"{safe_page_stem}_{pidx}.png"

            lines[page["line_idx"]] = png_name
            page_files.append((png_name, chosen_tex[3]))

        if missing_page or not page_files:
            continue

        assert SAFE_ASCII_RE.match(safe_stem), f"Non-ASCII stem: {safe_stem}"
        m_ver = SPINE_VER_RE.search(skel_bytes[:512])
        ver_str = m_ver.group(1).decode("ascii", errors="ignore") if m_ver else "unknown"
        versions[ver_str] += 1

        dest = OUT_SPINE / safe_stem
        stage = OUT_SPINE / f".{safe_stem}.{os.getpid()}.{threading.get_ident()}.part"
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        try:
            (stage / f"{safe_stem}.json").write_bytes(skel_bytes)
            rewritten_atlas = "\n".join(lines) + "\n"
            (stage / f"{safe_stem}.atlas").write_text(rewritten_atlas, encoding="utf-8")
            for png_name, tex_data in page_files:
                img = tex_data.image
                if img is None:
                    raise RuntimeError(f"Empty Texture2D image for {bname}/{skel_name}/{png_name}")
                try:
                    img.save(stage / png_name, format="PNG", compress_level=1)
                finally:
                    img.close()
            _atomic_swap_dir(stage, dest)
            models_out.append(safe_stem)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    if not models_out:
        return "skipped_empty", [], {"thumbs_saved": thumbs_saved, "warnings": warnings_list}

    return "ok", sorted(models_out), {
        "versions": dict(versions),
        "thumbs_saved": thumbs_saved,
        "warnings": warnings_list,
    }


# ---------------------------------------------------------------------------
# Metadata & thumbnail manifest builder
# ---------------------------------------------------------------------------

def ensure_configs(manifest: dict, saved_configs: dict, force: bool = False) -> tuple[dict[str, object], dict[str, str]]:
    cdn = manifest["cdn"]
    entries = manifest["entries"]
    CONFIG_CACHE.mkdir(parents=True, exist_ok=True)
    loaded: dict[str, object] = {}
    new_cfg_md5: dict[str, str] = dict(saved_configs)
    for cname in CONFIG_NAMES:
        ent = entries.get(cname)
        if not ent:
            continue
        cache_path = CONFIG_CACHE / f"{cname}.json"
        if not force and saved_configs.get(cname) == ent["md5"] and cache_path.is_file():
            loaded[cname] = json.loads(cache_path.read_text(encoding="utf-8"))
            continue
        raw = http_get(bundle_url(cdn, ent), timeout=30)
        dec = gzip.decompress(base64.b64decode(raw)).decode("utf-8-sig")
        parsed = json.loads(dec)
        save_bytes_atomic(cache_path, json.dumps(parsed, ensure_ascii=False).encode("utf-8"))
        loaded[cname] = parsed
        new_cfg_md5[cname] = ent["md5"]
    return loaded, new_cfg_md5


def _build_lookups(configs: dict[str, object]) -> dict:
    dol_to_char: dict[str, dict] = {}
    for row in configs.get("CharacterSet") or []:
        cid = str(row.get("charid") or "").upper()
        if not cid:
            continue
        rar_raw = str(row.get("charRarity") or "")
        dol_to_char[cid] = {
            "name": str(row.get("charName") or "").strip(),
            "rarity": RARITY_LABELS.get(rar_raw, rar_raw or None),
            "type": None,
        }

    arm6_to_info: dict[str, dict] = {}
    for row in configs.get("ArmsSet") or []:
        aid = str(row.get("armsid") or "").upper()
        cid = str(row.get("charid") or "").upper()
        if not aid:
            continue
        cc = str(row.get("charClass") or "")
        ctype = CHAR_CLASS_LABELS.get(cc, None)
        arm6_to_info[aid] = {
            "charid": cid,
            "armsName": str(row.get("armsName") or "").strip(),
            "alteration": str(row.get("alteration") or "1"),
            "type": ctype,
        }
        if cid in dol_to_char and not dol_to_char[cid]["type"] and ctype:
            dol_to_char[cid]["type"] = ctype

    for row in configs.get("ArmsDataDetail") or []:
        aid = str(row.get("ArmsID") or "").upper()
        cname = str(row.get("CharName") or "").strip()
        atype = str(row.get("ArmsType") or "").strip()
        if aid in arm6_to_info:
            cid = arm6_to_info[aid]["charid"]
            if cid in dol_to_char:
                if cname and not dol_to_char[cid]["name"]:
                    dol_to_char[cid]["name"] = cname
                if atype:
                    dol_to_char[cid]["type"] = atype
            if atype:
                arm6_to_info[aid]["type"] = atype

    # Also build fallback DOL lookup from ArmsSet (for extra bundles not in CharacterSet, e.g. dolls1146)
    for aid, info in sorted(arm6_to_info.items()):
        cid = info["charid"]
        if cid and cid not in dol_to_char and info["armsName"]:
            dol_to_char[cid] = {
                "name": info["armsName"],
                "rarity": None,
                "type": info["type"],
            }

    itemset = configs.get("ItemSet") or {}
    skin_to_name: dict[str, str] = {}
    if isinstance(itemset, dict):
        for row in itemset.get("itemskins") or []:
            iid = str(row.get("itemid") or "").upper()
            nm = str(row.get("name") or "").strip()
            if iid and nm:
                skin_to_name[iid] = nm

    arp_to_name: dict[str, str] = {}
    if isinstance(itemset, dict):
        for row in itemset.get("itemSkinPlaces") or []:
            iid = str(row.get("itemid") or "").upper()
            nm = str(row.get("name") or "").strip()
            if iid and nm:
                arp_to_name[iid] = nm

    emy_to_name: dict[str, str] = {}
    emy_to_type: dict[str, str | None] = {}
    for row in configs.get("EnemyDataSet") or []:
        eid = str(row.get("enemyid") or "").upper()
        enm = re.sub(r"\s*Lv\.\d+$", "", str(row.get("enemyName") or "").strip(), flags=re.I)
        if not eid or not enm:
            continue
        emy_to_name.setdefault(eid, enm)
        cc = str(row.get("charClass") or "")
        ctype = CHAR_CLASS_LABELS.get(cc, None)
        emy_to_type.setdefault(eid, ctype)
        if len(eid) >= 8:
            prefix = eid[:8]
            emy_to_name.setdefault(prefix, enm)
            emy_to_type.setdefault(prefix, ctype)

    return {
        "dol_to_char": dol_to_char,
        "arm6_to_info": arm6_to_info,
        "skin_to_name": skin_to_name,
        "arp_to_name": arp_to_name,
        "emy_to_name": emy_to_name,
        "emy_to_type": emy_to_type,
    }


def _find_thumb_file(available: set[str], candidates: list[str], prefix_fallback: str | None = None) -> str | None:
    for c in candidates:
        low = c.lower()
        if low in available:
            return low
    if prefix_fallback:
        pf = prefix_fallback.lower()
        matches = sorted(fn for fn in available if fn.startswith(pf) and fn.endswith("_normal.webp"))
        if matches:
            return matches[0]
        matches2 = sorted(fn for fn in available if fn.startswith(pf) and fn.endswith("_battle.webp"))
        if matches2:
            return matches2[0]
    return None


def build_metadata_and_thumbs(
    configs: dict[str, object],
    l2d_folders: list[str],
    spine_folders: list[str],
    write_meta: bool = True,
    sync_thumbs: bool = True,
    force: bool = False,
) -> dict:
    lk = _build_lookups(configs)
    dol_to_char = lk["dol_to_char"]
    arm6_to_info = lk["arm6_to_info"]
    skin_to_name = lk["skin_to_name"]
    arp_to_name = lk["arp_to_name"]
    emy_to_name = lk["emy_to_name"]
    emy_to_type = lk["emy_to_type"]

    # --- Live2D names + families ---
    l2d_names: dict[str, dict] = {}
    l2d_groups: dict[str, list[tuple[tuple, str, str]]] = defaultdict(list)
    l2d_group_name: dict[str, str] = {}

    for folder in sorted(l2d_folders):
        m = L2D_ID_RE.match(folder)
        if not m:
            l2d_names[folder] = {
                "name": folder,
                "character": folder,
                "skin": None,
                "rarity": None,
                "type": None,
                "source": "asharms-l2d",
            }
            continue
        dol_digits, skin_digits, mode_raw = m.group(1), m.group(2), m.group(3).lower()
        dol_id = f"DOL{dol_digits}"
        arm_id = f"ARM{dol_digits}{skin_digits}"
        mode = "Normal" if mode_raw == "normal" else "Battle"
        char_rec = dol_to_char.get(dol_id) or {}
        char_name = char_rec.get("name") or dol_id
        skin_name = skin_to_name.get(arm_id) or f"Skin {skin_digits}"
        if skin_name == char_name:
            display = f"{char_name} ({mode})"
            label = f"Base · {mode}"
        else:
            display = f"{char_name} — {skin_name} ({mode})"
            label = f"{skin_name} · {mode}"
        l2d_names[folder] = {
            "name": display,
            "character": char_name,
            "skin": label,
            "rarity": char_rec.get("rarity"),
            "type": char_rec.get("type"),
            "source": "asharms-l2d",
        }
        sort_key = (skin_digits, 0 if mode_raw == "normal" else 1)
        l2d_groups[dol_id].append((sort_key, f"asharms-l2d/{folder}", label))
        l2d_group_name[dol_id] = char_name

    l2d_families: list[dict] = []
    for dol_id in sorted(l2d_groups):
        items = sorted(l2d_groups[dol_id], key=lambda x: x[0])
        if len(items) < 2:
            continue
        root_id = items[0][1]
        l2d_families.append({
            "root": root_id,
            "name": l2d_group_name[dol_id],
            "members": [{"id": mid, "label": lbl} for _k, mid, lbl in items],
        })

    # --- Spine names + families ---
    spine_names: dict[str, dict] = {}
    sp_groups: dict[str, list[tuple[tuple, str, str]]] = defaultdict(list)
    sp_group_name: dict[str, str] = {}

    for folder in sorted(spine_folders):
        m_arm = ARM_ID_RE.match(folder)
        m_dol_sd = SD_DOL_RE.match(folder)
        m_arp_sd = SD_ARP_RE.match(folder)
        m_emy = EMY_ID_RE.match(folder)

        if m_arm:
            dol_digits, tail = m_arm.group(1), m_arm.group(2)
            dol_id = f"DOL{dol_digits}"
            arm_upper = folder.upper()
            char_rec = dol_to_char.get(dol_id) or {}
            char_name = char_rec.get("name") or dol_id
            if len(tail) == 2:
                a_info = arm6_to_info.get(arm_upper) or {}
                arms_name = a_info.get("armsName") or char_name
                is_base = tail == "01"
                label = "Base" if is_base else arms_name
                if is_base and arms_name == char_name:
                    display = char_name
                elif arms_name == char_name:
                    display = f"{char_name} ({tail})"
                else:
                    display = arms_name
                spine_names[folder] = {
                    "name": display,
                    "character": char_name,
                    "skin": label,
                    "rarity": char_rec.get("rarity"),
                    "type": a_info.get("type") or char_rec.get("type"),
                    "source": "asharms",
                }
                sort_key = (0, tail)
            else:
                skin_name = skin_to_name.get(arm_upper) or f"Skin {tail}"
                display = f"{char_name} — {skin_name}" if skin_name != char_name else char_name
                label = skin_name
                spine_names[folder] = {
                    "name": display,
                    "character": char_name,
                    "skin": label,
                    "rarity": char_rec.get("rarity"),
                    "type": char_rec.get("type"),
                    "source": "asharms",
                }
                sort_key = (1, tail)
            sp_groups[dol_id].append((sort_key, f"asharms/{folder}", label))
            sp_group_name[dol_id] = char_name

        elif m_dol_sd:
            dol_digits, sd_idx = m_dol_sd.group(1), (m_dol_sd.group(2) or "0")
            dol_id = f"DOL{dol_digits}"
            char_rec = dol_to_char.get(dol_id) or {}
            char_name = char_rec.get("name") or dol_id
            label = f"Dorm SD {sd_idx}"
            spine_names[folder] = {
                "name": f"{char_name} ({label})",
                "character": char_name,
                "skin": label,
                "rarity": char_rec.get("rarity"),
                "type": "Dorm SD",
                "source": "asharms",
            }
            sp_groups[dol_id].append(((2, sd_idx), f"asharms/{folder}", label))
            sp_group_name[dol_id] = char_name

        elif m_arp_sd:
            arp_num, var = m_arp_sd.group(1), (m_arp_sd.group(2) or "base")
            arp_id = f"ARP{arp_num}"
            arp_name = arp_to_name.get(arp_id) or arp_id
            label = var if var != "base" else "Base"
            spine_names[folder] = {
                "name": f"{arp_name} ({label})",
                "character": arp_name,
                "skin": label,
                "rarity": None,
                "type": "Roomwear SD",
                "source": "asharms",
            }
            sp_groups[arp_id].append(((0 if var == "base" else 1, var), f"asharms/{folder}", label))
            sp_group_name[arp_id] = arp_name

        elif m_emy:
            emy_upper = folder.upper()
            emy_prefix = emy_upper[:8]
            emy_name = emy_to_name.get(emy_upper) or emy_to_name.get(emy_prefix) or emy_upper
            etype = emy_to_type.get(emy_upper) or emy_to_type.get(emy_prefix) or "Enemy"
            series = emy_upper[:6]  # e.g. EMY121
            spine_names[folder] = {
                "name": emy_name,
                "character": emy_name,
                "skin": emy_upper[6:] or None,
                "rarity": None,
                "type": etype,
                "source": "asharms",
            }
            sp_groups[series].append(((0, emy_upper), f"asharms/{folder}", f"{emy_name} ({emy_upper})"))
            sp_group_name.setdefault(series, emy_name)

        else:
            spine_names[folder] = {
                "name": folder,
                "character": folder,
                "skin": None,
                "rarity": None,
                "type": None,
                "source": "asharms",
            }

    spine_families: list[dict] = []
    for gkey in sorted(sp_groups):
        items = sorted(sp_groups[gkey], key=lambda x: x[0])
        if len(items) < 2:
            continue
        root_id = items[0][1]
        if gkey.startswith("DOL"):
            preferred = f"asharms/ARM{gkey[3:]}01"
            for _k, mid, _lbl in items:
                if mid == preferred:
                    root_id = mid
                    break
        spine_families.append({
            "root": root_id,
            "name": sp_group_name[gkey],
            "members": [{"id": mid, "label": lbl} for _k, mid, lbl in items],
        })

    if write_meta:
        save_json(NAMES_L2D, l2d_names, indent=2)
        save_json(FAMILY_L2D, {"families": l2d_families}, indent=2)
        save_json(NAMES_SPINE, spine_names, indent=2)
        save_json(FAMILY_SPINE, {"families": spine_families}, indent=2)

    thumbs_l2d_cnt = 0
    thumbs_spine_cnt = 0
    if sync_thumbs:
        THUMBS_L2D.mkdir(parents=True, exist_ok=True)
        THUMBS_SPINE.mkdir(parents=True, exist_ok=True)
        available = {
            p.name.lower()
            for p in (THUMBS_CACHE.iterdir() if THUMBS_CACHE.is_dir() else [])
            if p.is_file() and p.name.lower().endswith(".webp") and p.stat().st_size >= 100
        }

        l2d_manifest: dict[str, str] = {}
        for folder in sorted(l2d_folders):
            m = L2D_ID_RE.match(folder)
            if not m:
                continue
            dd, ss, mode_raw = m.group(1), m.group(2), m.group(3).lower()
            cands = [
                f"arm{dd}{ss}_{mode_raw}.webp",
                f"arm{dd}{ss}_normal.webp",
                f"arm{dd}{ss}_battle.webp",
                f"arm{dd}0101_normal.webp",
            ]
            fn = _find_thumb_file(available, cands, prefix_fallback=f"arm{dd}")
            if fn:
                l2d_manifest[f"asharms-l2d/{folder}"] = fn

        spine_manifest: dict[str, str] = {}
        for folder in sorted(spine_folders):
            m_arm = ARM_ID_RE.match(folder)
            m_dol_sd = SD_DOL_RE.match(folder)
            m_emy = EMY_ID_RE.match(folder)
            fn = None
            if m_arm:
                dd, tail = m_arm.group(1), m_arm.group(2)
                if len(tail) == 2:
                    cands = [
                        f"arm{dd}{tail}01_normal.webp",
                        f"arm{dd}{tail}01_battle.webp",
                        f"arm{dd}{tail}_get.webp",
                        f"arm{dd}0101_normal.webp",
                    ]
                else:
                    cands = [
                        f"arm{dd}{tail}_normal.webp",
                        f"arm{dd}{tail}_battle.webp",
                        f"arm{dd}0101_normal.webp",
                    ]
                fn = _find_thumb_file(available, cands, prefix_fallback=f"arm{dd}")
            elif m_dol_sd:
                dd = m_dol_sd.group(1)
                fn = _find_thumb_file(available, [f"arm{dd}0101_normal.webp"], prefix_fallback=f"arm{dd}")
            elif m_emy:
                num = m_emy.group(1)
                fn = _find_thumb_file(available, [f"emy{num}_card.webp", f"emy{num}_avatar.webp"])
            if fn:
                spine_manifest[f"asharms/{folder}"] = fn

        for fn in sorted(set(l2d_manifest.values())):
            dst = THUMBS_L2D / fn
            if force or not dst.is_file() or dst.stat().st_size < 100:
                shutil.copy2(THUMBS_CACHE / fn, dst)
        for fn in sorted(set(spine_manifest.values())):
            dst = THUMBS_SPINE / fn
            if force or not dst.is_file() or dst.stat().st_size < 100:
                shutil.copy2(THUMBS_CACHE / fn, dst)

        save_json(MANIFEST_L2D, l2d_manifest, indent=2)
        save_json(MANIFEST_SPINE, spine_manifest, indent=2)
        thumbs_l2d_cnt = len(l2d_manifest)
        thumbs_spine_cnt = len(spine_manifest)

    return {
        "names_l2d": len(l2d_names),
        "families_l2d": len(l2d_families),
        "names_spine": len(spine_names),
        "families_spine": len(spine_families),
        "thumbs_l2d": thumbs_l2d_cnt,
        "thumbs_spine": thumbs_spine_cnt,
    }


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------

def _bundle_disk_ok(bname: str, rec: dict | None) -> bool:
    if not isinstance(rec, dict):
        return False
    models = rec.get("models")
    if not isinstance(models, list) or not models:
        return False
    kind = rec.get("kind")
    if kind == "l2d":
        return all(l2d_disk_ok(OUT_L2D / m) for m in models)
    return all(spine_disk_ok(OUT_SPINE / m) for m in models)


def _select_targets(manifest: dict, only: str) -> list[tuple[str, dict]]:
    entries = manifest["entries"]
    out: list[tuple[str, dict]] = []
    if only in ("all", "l2d"):
        for b in manifest["l2d_bundles"]:
            out.append(("l2d", entries[b]))
    if only in ("all", "spine"):
        for b in manifest["spine_bundles"]:
            out.append(("spine", entries[b]))
    return out


def cmd_self_check(only: str) -> int:
    manifest = fetch_route_and_manifest()
    l2d_cnt = len(manifest["l2d_bundles"]) if only in ("all", "l2d") else 0
    sp_cnt = len(manifest["spine_bundles"]) if only in ("all", "spine") else 0
    ok = l2d_cnt > 0 or sp_cnt > 0
    print(json.dumps({
        "ok": ok,
        "game": "asharms",
        "version": manifest["version"],
        "app_version": manifest["app_version"],
        "cdn": manifest["cdn"],
        "manifest_md5": manifest["manifest_md5"],
        "l2d_bundles": l2d_cnt,
        "spine_bundles": sp_cnt,
        "expected_bundles": l2d_cnt + sp_cnt,
    }, indent=2, ensure_ascii=False))
    return 0 if ok else 1


def cmd_check(only: str, force: bool) -> int:
    manifest = fetch_route_and_manifest()
    saved = load_json(STATE_FILE, {}) or {}
    saved_bundles = saved.get("bundles") if isinstance(saved.get("bundles"), dict) else {}
    skipped = set() if force else set(saved.get("skipped") or [])

    targets = _select_targets(manifest, only)
    expected = 0
    have = 0
    pending = 0
    for _kind, ent in targets:
        bn = ent["name"]
        if bn in skipped:
            continue
        expected += 1
        rec = saved_bundles.get(bn)
        if not force and isinstance(rec, dict) and rec.get("md5") == ent["md5"] and _bundle_disk_ok(bn, rec):
            have += 1
        else:
            pending += 1

    meta_ok = all(p.is_file() for p in (NAMES_SPINE, FAMILY_SPINE, NAMES_L2D, FAMILY_L2D, MANIFEST_SPINE, MANIFEST_L2D))
    changed = pending > 0 or (saved.get("version") != manifest["version"]) or (not meta_ok and only == "all")
    print(json.dumps({
        "ok": True,
        "game": "asharms",
        "version": manifest["version"],
        "changed": changed,
        "expected": expected,
        "have": have,
        "missing": pending,
        "new": pending,
    }, ensure_ascii=False))
    return 0


def cmd_apply(
    workers: int,
    limit: int,
    only: str,
    skip_thumbs: bool,
    skip_meta: bool,
    force: bool,
) -> int:
    manifest = fetch_route_and_manifest()
    cdn = manifest["cdn"]
    saved = load_json(STATE_FILE, {}) or {}
    saved_bundles: dict[str, dict] = dict(saved.get("bundles") or {}) if isinstance(saved.get("bundles"), dict) else {}
    saved_configs: dict[str, str] = dict(saved.get("configs") or {}) if isinstance(saved.get("configs"), dict) else {}
    skipped: set[str] = set() if force else set(saved.get("skipped") or [])

    log(
        f"Ash Arms version={manifest['version']} cdn={cdn} "
        f"l2d_bundles={len(manifest['l2d_bundles'])} spine_bundles={len(manifest['spine_bundles'])}"
    )

    targets = _select_targets(manifest, only)
    pending: list[tuple[str, dict]] = []
    already_have = 0
    for kind, ent in targets:
        bn = ent["name"]
        if bn in skipped and not force:
            continue
        rec = saved_bundles.get(bn)
        if not force and isinstance(rec, dict) and rec.get("md5") == ent["md5"] and _bundle_disk_ok(bn, rec):
            already_have += 1
        else:
            pending.append((kind, ent))

    if limit > 0:
        pending = pending[:limit]

    log(f"target_bundles={len(targets)}, terkini={already_have}, antrean={len(pending)}")

    written_bundles = 0
    skipped_empty: list[str] = []
    new_ids: list[str] = []
    errors: list[str] = []
    warnings_all: list[str] = []
    spine_versions: Counter[str] = Counter()
    moc_versions: Counter[str] = Counter()
    thumbs_extracted = 0
    lock = threading.Lock()

    def checkpoint() -> None:
        saved["version"] = manifest["version"]
        saved["cdn"] = cdn
        saved["manifest_md5"] = manifest["manifest_md5"]
        saved["bundles"] = dict(saved_bundles)
        saved["configs"] = dict(saved_configs)
        saved["skipped"] = sorted(skipped)
        saved["updatedAt"] = int(time.time())
        save_json(STATE_FILE, saved, indent=2)

    if pending:
        done = 0

        def worker(item: tuple[str, dict]) -> tuple[str, list[str], dict]:
            kind, ent = item
            if kind == "l2d":
                return extract_l2d_bundle(ent, cdn)
            return extract_spine_bundle(ent, cdn, save_thumbs=not skip_thumbs)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(worker, it): it for it in pending}
            for fut in concurrent.futures.as_completed(futs):
                kind, ent = futs[fut]
                bn = ent["name"]
                done += 1
                try:
                    status, models, meta = fut.result()
                    with lock:
                        if status == "skipped_empty":
                            skipped_empty.append(bn)
                            skipped.add(bn)
                            saved_bundles.pop(bn, None)
                        else:
                            written_bundles += 1
                            saved_bundles[bn] = {
                                "md5": ent["md5"],
                                "kind": kind,
                                "models": models,
                            }
                            prefix = "asharms-l2d" if kind == "l2d" else "asharms"
                            for m in models:
                                new_ids.append(f"{prefix}/{m}")
                            if kind == "spine":
                                for v, c in (meta.get("versions") or {}).items():
                                    spine_versions[v] += c
                                thumbs_extracted += int(meta.get("thumbs_saved") or 0)
                            else:
                                mv = meta.get("moc_ver")
                                if mv is not None:
                                    moc_versions[str(mv)] += 1
                        if meta.get("warnings"):
                            warnings_all.extend(meta["warnings"])
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"{bn}: {exc}")
                if done % 25 == 0 or done == len(pending):
                    with lock:
                        checkpoint()
                    log(
                        f"  progres {done}/{len(pending)} "
                        f"(ok={written_bundles}, empty={len(skipped_empty)}, gagal={len(errors)}, thumbs+={thumbs_extracted})"
                    )

    configs, saved_configs = ensure_configs(manifest, saved_configs, force=force)

    l2d_folders = (
        sorted(p.name for p in OUT_L2D.iterdir() if p.is_dir() and not p.name.startswith((".", "_")) and l2d_disk_ok(p))
        if OUT_L2D.is_dir()
        else []
    )
    spine_folders = (
        sorted(p.name for p in OUT_SPINE.iterdir() if p.is_dir() and not p.name.startswith((".", "_")) and spine_disk_ok(p))
        if OUT_SPINE.is_dir()
        else []
    )

    meta_stats = {
        "names_l2d": 0,
        "families_l2d": 0,
        "names_spine": 0,
        "families_spine": 0,
        "thumbs_l2d": 0,
        "thumbs_spine": 0,
    }
    if not skip_meta or not skip_thumbs:
        meta_stats = build_metadata_and_thumbs(
            configs=configs,
            l2d_folders=l2d_folders,
            spine_folders=spine_folders,
            write_meta=not skip_meta,
            sync_thumbs=not skip_thumbs,
            force=force,
        )
        log(
            f"metadata: L2D {meta_stats['names_l2d']} nama / {meta_stats['families_l2d']} family | "
            f"Spine {meta_stats['names_spine']} nama / {meta_stats['families_spine']} family | "
            f"thumbs L2D={meta_stats['thumbs_l2d']} Spine={meta_stats['thumbs_spine']}"
        )

    if only == "all" and limit == 0 and not errors:
        valid_bnames = {ent["name"] for _k, ent in targets if ent["name"] not in skipped}
        saved_bundles = {k: v for k, v in saved_bundles.items() if k in valid_bnames}

    checkpoint()

    active_expected_bundles = len([1 for _k, ent in _select_targets(manifest, only) if ent["name"] not in skipped])
    have_bundles = sum(
        1 for _k, ent in _select_targets(manifest, only)
        if ent["name"] not in skipped and ent["name"] in saved_bundles and _bundle_disk_ok(ent["name"], saved_bundles[ent["name"]])
    )

    out = {
        "ok": len(errors) == 0,
        "game": "asharms",
        "version": manifest["version"],
        "expected": active_expected_bundles,
        "have": have_bundles,
        "missing": max(0, active_expected_bundles - have_bundles),
        "written": written_bundles,
        "new": len(new_ids),
        "new_ids": sorted(new_ids),
        "failed": len(errors),
        "errors": errors[:20],
        "warnings_count": len(warnings_all),
        "warnings": warnings_all[:20],
        "skipped_empty": len(skipped_empty),
        "l2d_have": len(l2d_folders),
        "spine_have": len(spine_folders),
        "spine_versions": dict(spine_versions),
        "moc_versions": dict(moc_versions),
        **meta_stats,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Ash Arms JP live CDN auto-updater (Live2D + Spine)")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", choices=("all", "l2d", "spine"), default="all")
    ap.add_argument("--skip-thumbs", action="store_true")
    ap.add_argument("--skip-meta", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check(args.only)
    if args.check:
        return cmd_check(args.only, args.force)
    if args.apply:
        return cmd_apply(args.workers, args.limit, args.only, args.skip_thumbs, args.skip_meta, args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
