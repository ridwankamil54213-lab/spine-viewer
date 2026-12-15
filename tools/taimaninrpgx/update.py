#!/usr/bin/env python3
"""Live auto-updater untuk 対魔忍RPGX / Taimanin RPGX (jp.co.dmm.infini_2.taimanin_rpgx).

Sumber publik CloudFront CDN (tanpa login):
  - Versi   : https://dntgnyxcho2sk.cloudfront.net/version.json
  - Hash    : https://dntgnyxcho2sk.cloudfront.net/asset_bundles/Android/LIVE/catalog_rpgx.hash
  - Katalog : https://dntgnyxcho2sk.cloudfront.net/asset_bundles/Android/LIVE/catalog_rpgx.bin

Kategori yang diekstrak ke 3 root spine-viewer:
  - r18 (`LIVE/R18/r18_adv_ev_spine_*.bundle`) -> `assets/taimaninrpgx-r18/<folder>/` (Spine 3.6->3.8)
  - l2d (`LIVE/Basic/live2d_assets_live2d_*.bundle`) -> `assets/taimaninrpgx-l2d/<liv_id>/` (Cubism 4)
  - chr (`LIVE/Basic/spine_assets_chr_*.bundle`) -> `assets/taimaninrpgx/{cutin,chr}/<folder>/` (Spine 3.6->3.8)
  - bos (`LIVE/Basic/spine_assets_bos_*.bundle`) -> `assets/taimaninrpgx/bos/<folder>/` (Spine 3.6->3.8)
  - ene (`LIVE/Basic/spine_assets_ene_*.bundle`) -> `assets/taimaninrpgx/ene/<folder>/` (Spine 3.6->3.8)

Pemakaian:
  /srv/venv-spine/bin/python tools/taimaninrpgx/update.py --self-check
  /srv/venv-spine/bin/python tools/taimaninrpgx/update.py --check
  /srv/venv-spine/bin/python tools/taimaninrpgx/update.py --apply [--workers 12] [--limit N] [--only r18|l2d|chr|bos|ene] [--force]
"""
from __future__ import annotations

import argparse
import binascii
import concurrent.futures
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import UnityPy

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_DIR = os.path.join(ROOT, "assets")
STATE_FILE = os.path.join(ROOT, "data", "taimaninrpgx-state.json")

VERSION_URL = "https://dntgnyxcho2sk.cloudfront.net/version.json"
CDN_LIVE = "https://dntgnyxcho2sk.cloudfront.net/asset_bundles/Android/LIVE"
CATALOG_HASH_URL = f"{CDN_LIVE}/catalog_rpgx.hash"
CATALOG_BIN_URL = f"{CDN_LIVE}/catalog_rpgx.bin"

CONVERTER = os.environ.get(
    "SPINE_CONVERTER",
    "/opt/spine-converter/spine-converter-1.1.0-linux-x64/bin/spine-converter",
)

HEADERS = {
    "User-Agent": "UnityPlayer/6000.0.0f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)",
    "X-Unity-Version": "6000.0.0f1",
}

BUNDLE_RE = re.compile(rb"[A-Za-z0-9_/-]+\.bundle")
MD5_SUFFIX_RE = re.compile(r"_[0-9a-f]{32}\.bundle$", re.I)
SHADOW_STEM_RE = re.compile(r"_s$", re.I)

CATEGORIES = ("r18", "l2d", "chr", "bos", "ene")
SUBFOLDER_FOR_CAT = {
    "r18": "R18",
    "l2d": "Basic",
    "chr": "Basic",
    "bos": "Basic",
    "ene": "Basic",
}

TEX_SKIP_L2D = {"grabmask", "globalmasktexture", "font texture"}
REF_POSE_EPS = 1e30

UnityPy.config.FALLBACK_UNITY_VERSION = "6000.0.0f1"


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def http_get(url: str, timeout: int = 45, retries: int = 3) -> bytes:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"GET gagal {url}: {last_err}")


def fetch_version() -> dict:
    raw = http_get(VERSION_URL, timeout=20)
    data = json.loads(raw.decode("utf-8"))
    ver = str(data.get("v_live") or data.get("v_review") or "").strip()
    return {
        "version": ver,
        "v_bundle": data.get("v_bundle"),
        "raw": data,
    }


def fetch_catalog_hash() -> str:
    return http_get(CATALOG_HASH_URL, timeout=20).decode("utf-8", "replace").strip()


def classify_bundle(bname: str) -> str | None:
    if bname.startswith("r18_adv_ev_spine_"):
        return "r18"
    if bname.startswith("live2d_assets_live2d_"):
        return "l2d"
    if bname.startswith("spine_assets_chr_"):
        return "chr"
    if bname.startswith("spine_assets_bos_"):
        return "bos"
    if bname.startswith("spine_assets_ene_"):
        return "ene"
    return None


def fetch_catalog_bundles(only: str | None = None) -> list[dict]:
    cat_bytes = http_get(CATALOG_BIN_URL, timeout=90)
    names = sorted(set(m.decode("ascii", "ignore") for m in BUNDLE_RE.findall(cat_bytes)))
    items = []
    for bname in names:
        cat = classify_bundle(bname)
        if not cat:
            continue
        if only and cat != only:
            continue
        items.append(
            {
                "bundle": bname,
                "category": cat,
                "subfolder": SUBFOLDER_FOR_CAT[cat],
            }
        )
    return items


def load_state() -> dict:
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            pass
    return {"version": None, "catalog_hash": None, "bundles": {}}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def sanitize(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("_.")
    return s or "model"


def atomic_write_bytes(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def parse_text_asset(obj) -> tuple[str, bytes]:
    """Ekstrak (m_Name, raw_bytes) dari TextAsset tanpa korup UTF-8."""
    raw = obj.get_raw_data()
    if len(raw) >= 8:
        nlen = struct.unpack_from("<I", raw, 0)[0]
        if nlen <= 1024 and 4 + nlen <= len(raw):
            name = raw[4 : 4 + nlen].decode("utf-8", "replace")
            pos = (4 + nlen + 3) & ~3
            if pos + 4 <= len(raw):
                slen = struct.unpack_from("<I", raw, pos)[0]
                if pos + 4 + slen <= len(raw):
                    return name, raw[pos + 4 : pos + 4 + slen]
    d = obj.read()
    name = str(getattr(d, "m_Name", "") or "")
    s = getattr(d, "m_Script", b"")
    payload = s.encode("utf-8", "surrogateescape") if isinstance(s, str) else bytes(s)
    return name, payload


def parse_atlas_pages(atlas_text: str) -> tuple[str, list[str]]:
    """Ambil daftar nama file halaman gambar dari .atlas dan rapikan path prefix jika ada."""
    lines = atlas_text.splitlines(keepends=True)
    pages: list[str] = []
    seen: set[str] = set()
    out_lines: list[str] = []

    skip_prefixes = ("size:", "format:", "filter:", "repeat:", "pma:")
    n = len(lines)
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not s:
            out_lines.append(ln)
            continue

        low = s.lower()
        next_s = lines[idx + 1].strip().lower() if idx + 1 < n else ""
        is_page = False
        if not low.startswith(skip_prefixes) and ":" not in s:
            if next_s.startswith("size:") or low.endswith((".png", ".webp", ".jpg", ".jpeg")):
                is_page = True

        if is_page:
            base = os.path.basename(s.replace("\\", "/"))
            if base != s:
                out_lines.append(ln.replace(s, base, 1))
            else:
                out_lines.append(ln)
            if base not in seen:
                seen.add(base)
                pages.append(base)
        else:
            out_lines.append(ln)

    return "".join(out_lines), pages


def folder_valid_on_disk(rel_folder: str, category: str) -> bool:
    d = os.path.join(ASSETS_DIR, rel_folder)
    if not os.path.isdir(d):
        return False
    files = os.listdir(d)
    if category == "l2d":
        return any(f.lower().endswith(".moc3") for f in files) and any(
            f.lower().endswith((".png", ".webp")) for f in files
        )
    has_skel = any(f.lower().endswith((".skel", ".json")) for f in files)
    has_atlas = any(f.lower().endswith(".atlas") for f in files)
    has_png = any(f.lower().endswith((".png", ".webp")) for f in files)
    if not (has_skel and has_atlas and has_png):
        return False
    return all(
        os.path.getsize(os.path.join(d, f)) > 0
        for f in files
        if f.lower().endswith((".skel", ".json"))
    )


def bundle_valid_on_disk(entry: dict) -> bool:
    if entry.get("skipped"):
        return True
    outputs = entry.get("outputs") or []
    if not outputs:
        return False
    cat = entry.get("category") or ""
    return all(folder_valid_on_disk(rel, cat) for rel in outputs)


# ---------------------------------------------------------------------------
# Live2D (Cubism 4) extraction + Unity AnimationClip -> .motion3.json
# ---------------------------------------------------------------------------
def _crc32(s: str) -> int:
    return binascii.crc32(s.encode("utf-8")) & 0xFFFFFFFF


def parse_streamed(streamed_clip):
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


def build_motion(clip, targets):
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


def extract_live2d_bundle(item: dict) -> tuple[list[str], int, bool]:
    bname = item["bundle"]
    url = f"{CDN_LIVE}/{item['subfolder']}/{bname}"
    raw_bundle = http_get(url, timeout=90)
    env = UnityPy.load(io.BytesIO(raw_bundle))

    liv_id = MD5_SUFFIX_RE.sub("", bname[len("live2d_assets_live2d_") :])
    liv_id = sanitize(liv_id)
    rel_folder = f"taimaninrpgx-l2d/{liv_id}"
    dest = os.path.join(ASSETS_DIR, rel_folder)
    stage = os.path.join(ASSETS_DIR, "taimaninrpgx-l2d", f".{liv_id}.part")

    moc_bytes = None
    go_names: set[str] = set()
    textures: list[tuple[str, object]] = []
    clips = []

    for obj in env.objects:
        t = obj.type.name
        if t == "MonoBehaviour":
            # Jangan pernah obj.read() di MonoBehaviour Live2D (bisa >1.100 object / >90 detik per bundle).
            if moc_bytes is not None:
                continue
            try:
                raw = obj.get_raw_data()
                idx = raw.find(b"MOC3")
                if idx >= 4:
                    blen = struct.unpack_from("<i", raw, idx - 4)[0]
                    if 0 < blen <= len(raw) - idx:
                        moc_bytes = raw[idx : idx + blen]
                    else:
                        moc_bytes = raw[idx:]
            except Exception:  # noqa: BLE001
                continue
        elif t == "GameObject":
            try:
                nm = getattr(obj.read(), "m_Name", "")
                if nm:
                    go_names.add(str(nm))
            except Exception:  # noqa: BLE001
                pass
        elif t == "Texture2D":
            try:
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").strip()
                w = int(getattr(d, "m_Width", 0) or 0)
                h = int(getattr(d, "m_Height", 0) or 0)
                if not nm or w <= 0 or h <= 0 or nm.lower() in TEX_SKIP_L2D:
                    continue
                img = d.image
                if img is not None:
                    textures.append((nm, img))
            except Exception:  # noqa: BLE001
                pass
        elif t == "AnimationClip":
            try:
                clips.append(obj.read())
            except Exception:  # noqa: BLE001
                pass

    if not moc_bytes:
        raise RuntimeError(f"MOC3 tidak ditemukan di {bname}")

    numbered_tex = [x for x in textures if re.match(r"^texture_\d+$", x[0], re.I)]
    if numbered_tex:
        textures = numbered_tex
    if not textures:
        raise RuntimeError(f"Texture2D tidak ditemukan di {bname}")

    lookup: dict[int, tuple[str, str]] = {}
    for nm in go_names:
        lookup[_crc32("Parameters/" + nm)] = ("Parameter", nm)
        lookup[_crc32("Parts/" + nm)] = ("PartOpacity", nm)

    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    try:
        with open(os.path.join(stage, f"{liv_id}.moc3"), "wb") as f:
            f.write(moc_bytes)

        seen_tex = set()
        for nm, img in sorted(textures, key=lambda x: x[0]):
            safe_nm = sanitize(os.path.basename(nm))
            if safe_nm in seen_tex:
                continue
            seen_tex.add(safe_nm)
            img.save(os.path.join(stage, f"{safe_nm}.png"), format="PNG")

        if clips:
            motions_dir = os.path.join(stage, "motions")
            wrote_motion = False
            for clip in clips:
                cname = str(getattr(clip, "m_Name", "") or "").strip()
                if not cname:
                    continue
                bindings = getattr(getattr(clip, "m_ClipBindingConstant", None), "genericBindings", None) or []
                targets = [lookup.get(b.path & 0xFFFFFFFF) for b in bindings]
                motion = build_motion(clip, targets)
                if not motion:
                    continue
                if not wrote_motion:
                    os.makedirs(motions_dir, exist_ok=True)
                    wrote_motion = True
                safe_c = sanitize(cname)
                with open(os.path.join(motions_dir, f"{safe_c}.motion3.json"), "wb") as f:
                    f.write(json.dumps(motion, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

        if os.path.exists(dest):
            old_bak = dest + ".old"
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
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    return [rel_folder], 1, False


# ---------------------------------------------------------------------------
# Spine extraction + Spine 3.6 -> 3.8.99 conversion
# ---------------------------------------------------------------------------
def is_spine_json(payload: bytes) -> bool:
    s = payload.lstrip()
    if not s.startswith(b"{"):
        return False
    try:
        obj = json.loads(s.decode("utf-8", "strict"))
        return isinstance(obj, dict) and isinstance(obj.get("skeleton"), dict)
    except Exception:  # noqa: BLE001
        return False


def match_skel_to_atlas(skel_stem: str, atlas_stems: list[str]) -> str | None:
    if not atlas_stems:
        return None
    low = skel_stem.lower()
    # 1. Exact stem match
    for a in atlas_stems:
        if a.lower() == low:
            return a
    # 2. Longest prefix match (e.g. Atsuko_Kirihara_1095_EV_01_03 -> Atsuko_Kirihara_1095_EV_01)
    prefix_hits = [a for a in atlas_stems if low.startswith(a.lower())]
    if prefix_hits:
        return max(prefix_hits, key=len)
    # 3. Single-atlas fallback
    if len(atlas_stems) == 1:
        return atlas_stems[0]
    # 4. Strip trailing _\d+ parts iteratively and prefix match
    trimmed = re.sub(r"_\d+$", "", low)
    if trimmed != low:
        hits2 = [a for a in atlas_stems if trimmed.startswith(a.lower()) or a.lower().startswith(trimmed)]
        if hits2:
            return max(hits2, key=len)
    # 5. Longest shared prefix fallback
    best_a = None
    best_cp = 0
    for a in atlas_stems:
        cp = len(os.path.commonprefix([low, a.lower()]))
        if cp > best_cp:
            best_cp = cp
            best_a = a
    return best_a if best_cp >= 3 else atlas_stems[0]


def detect_spine_version(skel_path: str) -> str:
    proc = subprocess.run([CONVERTER, "detect", skel_path], capture_output=True, text=True)
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    m = re.search(r"\b(\d+\.\d+(?:\.\d+)?)\b", out)
    return m.group(1) if m else ""


def extract_spine_bundle(item: dict) -> tuple[list[str], int, bool]:
    bname = item["bundle"]
    cat = item["category"]
    url = f"{CDN_LIVE}/{item['subfolder']}/{bname}"
    raw_bundle = http_get(url, timeout=90)
    env = UnityPy.load(io.BytesIO(raw_bundle))

    skels: list[tuple[str, str, bool, bytes]] = []  # (stem, ext, is_binary, payload)
    atlases: dict[str, tuple[str, list[str]]] = {}  # stem -> (fixed_text, [page_names])
    tex_objs: list = []

    for obj in env.objects:
        t = obj.type.name
        if t == "TextAsset":
            try:
                name, payload = parse_text_asset(obj)
            except Exception:  # noqa: BLE001
                continue
            low = name.lower()
            if low.endswith(".atlas") or low.endswith(".atlas.txt"):
                stem = re.sub(r"\.atlas(?:\.txt)?$", "", name, flags=re.I)
                if SHADOW_STEM_RE.search(stem):
                    continue
                fixed_txt, pages = parse_atlas_pages(payload.decode("utf-8", "replace"))
                if pages:
                    atlases[stem] = (fixed_txt, pages)
            elif low.endswith(".skel") or low.endswith(".skel.bytes"):
                stem = re.sub(r"\.skel(?:\.bytes)?$", "", name, flags=re.I)
                if SHADOW_STEM_RE.search(stem):
                    continue
                if payload:
                    skels.append((stem, ".skel", True, payload))
            elif low.endswith(".json"):
                stem = name[:-5]
                if SHADOW_STEM_RE.search(stem):
                    continue
                if is_spine_json(payload):
                    skels.append((stem, ".json", False, payload))
            else:
                stem = name
                if stem and not SHADOW_STEM_RE.search(stem) and is_spine_json(payload):
                    skels.append((stem, ".json", False, payload))
        elif t == "Texture2D":
            tex_objs.append(obj)

    # Beberapa bundle seperti spine_assets_bos_parts_*.bundle cuma berisi atlas parts tanpa .skel
    if not skels:
        return [], 0, True
    if not atlases:
        raise RuntimeError(f"Atlas tidak ditemukan pada {bname} (skels={[s[0] for s in skels]})")

    atlas_stems = list(atlases.keys())
    groups: dict[str, list[tuple[str, str, bool, bytes]]] = {}
    for sk in skels:
        a_stem = match_skel_to_atlas(sk[0], atlas_stems)
        if not a_stem:
            raise RuntimeError(f"Skeleton {sk[0]} gagal dipasangkan ke atlas pada {bname}")
        groups.setdefault(a_stem, []).append(sk)

    needed_page_stems = set()
    for a_stem in groups:
        for p in atlases[a_stem][1]:
            needed_page_stems.add(os.path.splitext(p)[0].lower())

    # Dekode HANYA Texture2D yang direferensikan oleh atlas terpilih
    decoded_imgs: dict[str, object] = {}  # lower(m_Name) -> PIL Image
    for obj in tex_objs:
        try:
            tex = obj.read()
            mname = str(getattr(tex, "m_Name", "") or "").strip()
            low_m = mname.lower()
            if (
                not mname
                or low_m.endswith("_mosaic_mask")
                or "liberationsans" in low_m
                or low_m == "font texture"
                or int(getattr(tex, "m_Width", 0) or 0) <= 0
                or int(getattr(tex, "m_Height", 0) or 0) <= 0
            ):
                continue
            if low_m not in needed_page_stems:
                continue
            img = tex.image
            if img is not None:
                decoded_imgs[low_m] = img
        except Exception:  # noqa: BLE001
            continue

    b_slug = ""
    if cat == "r18":
        b_slug = bname
        if b_slug.startswith("r18_adv_ev_spine_assets_ev_spine_"):
            b_slug = b_slug[len("r18_adv_ev_spine_assets_ev_spine_") :]
        elif b_slug.startswith("r18_adv_ev_spine_"):
            b_slug = b_slug[len("r18_adv_ev_spine_") :]
        b_slug = MD5_SUFFIX_RE.sub("", b_slug)

    written_rels: list[str] = []
    model_count = 0

    for a_stem, group_skels in sorted(groups.items()):
        atlas_txt, pages = atlases[a_stem]

        if cat == "r18":
            s_atlas = sanitize(a_stem)
            s_slug = sanitize(b_slug)
            if s_atlas.lower().startswith(s_slug.lower()):
                folder = s_atlas
            else:
                folder = f"{s_slug}_{s_atlas}"
            parent_rel = "taimaninrpgx-r18"
        else:
            if a_stem.lower().startswith("cut_") or all(s[0].lower().startswith("cut_") for s in group_skels):
                subgroup = "cutin"
            else:
                subgroup = cat
            folder = sanitize(a_stem)
            parent_rel = f"taimaninrpgx/{subgroup}"

        rel_folder = f"{parent_rel}/{folder}"
        dest = os.path.join(ASSETS_DIR, rel_folder)
        stage = os.path.join(ASSETS_DIR, parent_rel, f".{folder}.part")

        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage, exist_ok=True)
        try:
            atlas_out = os.path.join(stage, f"{sanitize(a_stem)}.atlas")
            with open(atlas_out, "w", encoding="utf-8") as f:
                f.write(atlas_txt)

            for page_name in pages:
                p_stem_low = os.path.splitext(page_name)[0].lower()
                img = decoded_imgs.get(p_stem_low)
                if img is None:
                    raise RuntimeError(
                        f"Tekstur {page_name!r} tidak ditemukan di {bname} (ada: {sorted(decoded_imgs)})"
                    )
                page_out = os.path.join(stage, page_name)
                img.save(page_out, format="PNG")

            for sk_stem, sk_ext, is_bin, payload in group_skels:
                s_sk = sanitize(sk_stem)
                tmp_in = os.path.join(stage, f".src_{s_sk}{sk_ext}")
                write_data = (
                    json.dumps(
                        json.loads(payload.decode("utf-8", "strict")),
                        ensure_ascii=False,
                    ).encode("utf-8")
                    if not is_bin
                    else payload
                )
                with open(tmp_in, "wb") as f:
                    f.write(write_data)

                ver = detect_spine_version(tmp_in)
                needs_conv = ver.startswith(("3.5.", "3.6.", "3.7."))
                if needs_conv:
                    out_bin = os.path.join(stage, f"{s_sk}.skel")
                    proc = subprocess.run(
                        [
                            CONVERTER,
                            "convert",
                            tmp_in,
                            out_bin,
                            "--to",
                            "3.8.99",
                            "--binary",
                            "--atlas",
                            atlas_out,
                        ],
                        capture_output=True,
                        text=True,
                    )
                    if (
                        proc.returncode not in (0, 3)
                        or not os.path.exists(out_bin)
                        or os.path.getsize(out_bin) == 0
                    ):
                        if os.path.exists(out_bin):
                            os.remove(out_bin)
                        out_json = os.path.join(stage, f"{s_sk}.json")
                        proc_j = subprocess.run(
                            [
                                CONVERTER,
                                "convert",
                                tmp_in,
                                out_json,
                                "--to",
                                "3.8.99",
                                "--json",
                                "--atlas",
                                atlas_out,
                            ],
                            capture_output=True,
                            text=True,
                        )
                        if (
                            proc_j.returncode not in (0, 3)
                            or not os.path.exists(out_json)
                            or os.path.getsize(out_json) == 0
                        ):
                            raise RuntimeError(
                                f"spine-converter gagal untuk {sk_stem} (v{ver}): {proc.stderr.strip()} | {proc_j.stderr.strip()}"
                            )
                    os.remove(tmp_in)
                else:
                    out_final = os.path.join(stage, f"{s_sk}{'.skel' if is_bin else '.json'}")
                    os.replace(tmp_in, out_final)

            if os.path.exists(dest):
                old_bak = dest + ".old"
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

            written_rels.append(rel_folder)
            model_count += len(group_skels)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    return written_rels, model_count, False


def extract_bundle(item: dict) -> tuple[list[str], int, bool]:
    if item["category"] == "l2d":
        return extract_live2d_bundle(item)
    return extract_spine_bundle(item)


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------
def cmd_self_check(only: str | None) -> int:
    ver = fetch_version()
    cat_hash = fetch_catalog_hash()
    items = fetch_catalog_bundles(only=only)
    counts = {c: 0 for c in CATEGORIES}
    for it in items:
        counts[it["category"]] += 1
    out = {
        "ok": True,
        "game": "taimaninrpgx",
        "version": ver["version"],
        "v_bundle": ver["v_bundle"],
        "catalog_hash": cat_hash,
        "converter": os.path.isfile(CONVERTER),
        "bundles": len(items),
        "by_category": counts,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_check(only: str | None, force: bool) -> int:
    ver = fetch_version()
    cat_hash = fetch_catalog_hash()
    state = load_state()
    state_bundles = state.get("bundles") or {}

    # Jalur cepat: hash katalog sama dan seluruh output di disk masih valid
    if not force and not only and state.get("catalog_hash") == cat_hash and state_bundles:
        valid_count = 0
        all_ok = True
        for entry in state_bundles.values():
            if not bundle_valid_on_disk(entry):
                all_ok = False
                break
            if not entry.get("skipped"):
                valid_count += 1
        if all_ok:
            out = {
                "ok": True,
                "game": "taimaninrpgx",
                "version": ver["version"],
                "catalog_hash": cat_hash,
                "changed": False,
                "expected": valid_count,
                "have": valid_count,
                "missing": 0,
                "pending": 0,
                "new": 0,
            }
            print(json.dumps(out, ensure_ascii=False))
            return 0

    items = fetch_catalog_bundles(only=only)
    pending = 0
    have = 0
    expected = 0
    for it in items:
        prev = state_bundles.get(it["bundle"])
        if prev and prev.get("skipped"):
            continue
        expected += 1
        if not force and prev and bundle_valid_on_disk(prev):
            have += 1
        else:
            pending += 1

    out = {
        "ok": True,
        "game": "taimaninrpgx",
        "version": ver["version"],
        "catalog_hash": cat_hash,
        "changed": pending > 0,
        "expected": expected,
        "have": have,
        "missing": pending,
        "pending": pending,
        "new": pending,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, only: str | None, force: bool) -> int:
    if not os.path.isfile(CONVERTER):
        raise RuntimeError(f"spine-converter tidak ditemukan di {CONVERTER}")

    ver = fetch_version()
    cat_hash = fetch_catalog_hash()
    items = fetch_catalog_bundles(only=only)
    state = load_state()
    state_bundles: dict[str, dict] = dict(state.get("bundles") or {})

    pending_items: list[dict] = []
    have_bundles = 0
    skipped_bundles = 0
    for it in items:
        prev = state_bundles.get(it["bundle"])
        if not force and prev:
            if prev.get("skipped"):
                skipped_bundles += 1
                continue
            if bundle_valid_on_disk(prev):
                have_bundles += 1
                continue
        pending_items.append(it)

    if limit > 0:
        pending_items = pending_items[:limit]

    log(
        f"v{ver['version']} ({cat_hash[:12]}): total={len(items)} "
        f"sudah={have_bundles} skip={skipped_bundles} unduh={len(pending_items)}"
    )

    state_lock = threading.Lock()
    new_ids: list[str] = []
    errors: list[str] = []
    written_bundles = 0
    extracted_models = 0
    newly_skipped = 0

    if pending_items:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(extract_bundle, it): it for it in pending_items}
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                bname = it["bundle"]
                done += 1
                try:
                    outputs, mcount, skipped = fut.result()
                    with state_lock:
                        prev_entry = state_bundles.get(bname)
                        was_new_bundle = prev_entry is None or not bundle_valid_on_disk(prev_entry)
                        state_bundles[bname] = {
                            "category": it["category"],
                            "outputs": outputs,
                            "models": mcount,
                            "skipped": skipped,
                        }
                        if skipped:
                            newly_skipped += 1
                        else:
                            written_bundles += 1
                            extracted_models += mcount
                            if was_new_bundle:
                                new_ids.extend(outputs)
                        if done % 50 == 0:
                            state["version"] = ver["version"]
                            state["bundles"] = state_bundles
                            save_state(state)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{bname}: {exc}")
                if done % 50 == 0 or done == len(pending_items):
                    log(
                        f"  progres {done}/{len(pending_items)} "
                        f"(ok={written_bundles}, skip={newly_skipped}, gagal={len(errors)})"
                    )

    # Jika full sync tanpa filter/limit & tanpa error, bersihkan entri katalog lama yang sudah dihapus
    if limit == 0 and not only and not errors:
        current_set = {it["bundle"] for it in items}
        state_bundles = {k: v for k, v in state_bundles.items() if k in current_set}
        state["catalog_hash"] = cat_hash

    state["version"] = ver["version"]
    state["bundles"] = state_bundles
    save_state(state)

    expected = len(items) - skipped_bundles - newly_skipped
    have_final = have_bundles + written_bundles
    out = {
        "ok": len(errors) == 0,
        "game": "taimaninrpgx",
        "version": ver["version"],
        "catalog_hash": cat_hash,
        "expected": expected,
        "have": have_final,
        "written": written_bundles,
        "new": extracted_models,
        "new_ids": sorted(set(new_ids)),
        "downloaded": written_bundles,
        "extracted": extracted_models,
        "already_had": have_bundles,
        "failed": len(errors),
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Taimanin RPGX (対魔忍RPGX) auto-updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", choices=CATEGORIES, default=None)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check(args.only)
    if args.check:
        return cmd_check(args.only, args.force)
    if args.apply:
        return cmd_apply(args.workers, args.limit, args.only, args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
