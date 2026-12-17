#!/srv/venv-spine/bin/python
"""Pembaru Live Girls Pact: Connect (com.dragon.gp.solaplay / Solaplay Games).

Sumber resmi LIVE (https://login-2000021250.gamesbean.net/version -> CDN HTTPS):
  1. GET /version?bundleId=com.dragon.gp.solaplay&version=1.1.43&platform=Android
     -> URL CDN aktif (`cdns2022` + `/Android`).
  2. GET PatchManifest.bytes -> Base64 + AES-128-CBC (`longnvhqfylongnv` / `2017111420230317`)
     -> `dll_ver`, `res_ver`, hash MD5 & ukuran seluruh 14.008 bundle.
  3. Bundle startup `Assets/Manifest.asset` -> daftar aset lengkap (`dirs[]`, `assets[]`, `bundles[]`):
     - `Assets/Works/Resource/Model/Live2D`   (~295 model Cubism 4 -> `assets/girlspact-l2d/`)
     - `Assets/Works/Resource/Model/Spine`, `Model/UISpine`, `Tilemap/Spine`
       (~315 model non-stub Spine 3.8.99 PMA -> `assets/girlspact/`)
     - `Assets/Works/Resource/Lua/Code/Config/{CfgCard,CfgModel,CfgLanguageData_eg}.lua`
       (AES-128-CBC + XOR path `Lua/...`) -> nama EN resmi & family varian.
     - `Assets/Works/Resource/Sprite/{PhotoHalf,PhotoLarge}` -> thumbnail potret 160x160 WebP.

Pemakaian:
  /srv/venv-spine/bin/python tools/girlspact/update.py --self-check
  /srv/venv-spine/bin/python tools/girlspact/update.py --check
  /srv/venv-spine/bin/python tools/girlspact/update.py --apply --workers 12
"""
from __future__ import annotations

import argparse
import base64
import binascii
import concurrent.futures
import hashlib
import io
import json
import os
import re
import shutil
import struct
import sys
import threading
import time
from collections import Counter, defaultdict

from Crypto.Cipher import AES
from PIL import Image
import requests
from requests.adapters import HTTPAdapter
import UnityPy

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_SPINE = os.environ.get("GP_OUT_SPINE", os.path.join(ROOT, "assets", "girlspact"))
OUT_L2D = os.environ.get("GP_OUT_L2D", os.path.join(ROOT, "assets", "girlspact-l2d"))
DATA = os.path.join(ROOT, "data")
NAMES_SPINE = os.path.join(DATA, "girlspact-names.json")
FAMILY_SPINE = os.path.join(DATA, "girlspact-family.json")
NAMES_L2D = os.path.join(DATA, "girlspact-l2d-names.json")
FAMILY_L2D = os.path.join(DATA, "girlspact-l2d-family.json")
THUMBS_SPINE = os.environ.get("GP_THUMBS_SPINE", os.path.join(ROOT, "public", "thumbs", "girlspact"))
THUMBS_L2D = os.environ.get("GP_THUMBS_L2D", os.path.join(ROOT, "public", "thumbs", "girlspact-l2d"))
MANIFEST_SPINE = os.path.join(THUMBS_SPINE, "_manifest.json")
MANIFEST_L2D = os.path.join(THUMBS_L2D, "_manifest.json")
CACHE = os.environ.get("GP_CACHE", "/srv/spine-assets/girlspact")
STATE_FILE = os.path.join(CACHE, "state.json")

VERSION_API = os.environ.get(
    "GP_VERSION_API",
    "https://login-2000021250.gamesbean.net/version?bundleId=com.dragon.gp.solaplay&version=1.1.43&platform=Android",
)
AES_KEY = b"longnvhqfylongnv"
AES_IV = b"2017111420230317"
UA = {"User-Agent": "UnityPlayer/2022.3.62f3"}
REF_POSE_EPS = 1e-4

TEX_SKIP = {"uidissolvenoise"}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def sanitize(s: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(s)).strip("._ ")
    return cleaned or "model"


def load_json_file(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json_file(path: str, data: object, indent: int | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def save_bytes_atomic(path: str, raw: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, path)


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


def http_get(url: str, timeout: int = 30) -> bytes:
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            resp = _get_session().get(url, timeout=(15, timeout))
            if resp.status_code == 404:
                resp.raise_for_status()
            resp.raise_for_status()
            return resp.content
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                raise
            last_err = exc
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def dec_aes(b64_bytes: bytes) -> bytes:
    ct = base64.b64decode(b64_bytes)
    pt = AES.new(AES_KEY, AES.MODE_CBC, AES_IV).decrypt(ct)
    pad = pt[-1] if pt else 0
    if 1 <= pad <= 16 and pt[-pad:] == bytes([pad]) * pad:
        return pt[:-pad]
    return pt


def dec_lua(b64_bytes: bytes, lua_rel_path: str) -> str:
    pt = dec_aes(b64_bytes)
    kb = lua_rel_path.encode("utf-8")
    out = bytes(pt[i] ^ kb[i % len(kb)] for i in range(len(pt)))
    return out.decode("utf-8", "replace")


def load_unity_bundle(raw: bytes):
    if not raw.startswith(b"UnityFS"):
        idx_raw = raw.find(b"UnityFS\x00", 1)
        if 0 < idx_raw < 64:
            raw = raw[idx_raw:]
        else:
            raw = dec_aes(raw)
    idx = raw.find(b"UnityFS\x00", 1)
    if 0 < idx < 64:
        raw = raw[idx:]
    # Set path="" supaya UnityPy.find_file tidak pernah os.walk(os.getcwd()) ke ratusan ribu file assets/
    return UnityPy.Environment(io.BytesIO(raw), path="")


def fetch_cdn_base() -> str:
    raw = http_get(VERSION_API, timeout=20)
    data = json.loads(raw.decode("utf-8"))
    content = data.get("content") or {}
    base = str(content.get("cdns2022") or content.get("cdns") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError(f"cdns2022 kosong di respon version API: {data}")
    return base + "/Android"


def _read_7bit_str(buf: bytes, pos: int) -> tuple[str, int]:
    ln = 0
    shift = 0
    while True:
        c = buf[pos]
        pos += 1
        ln |= (c & 0x7F) << shift
        if not (c & 0x80):
            break
        shift += 7
    return buf[pos : pos + ln].decode("utf-8", "replace"), pos + ln


def fetch_patch_manifest(cdn_base: str) -> tuple[int, int, dict[str, dict]]:
    raw = http_get(f"{cdn_base}/PatchManifest.bytes", timeout=45)
    pt = dec_aes(raw)
    dll_ver, res_ver, cnt = struct.unpack_from("<III", pt, 0)
    pos = 12
    patch_map: dict[str, dict] = {}
    for _ in range(cnt):
        nm, pos = _read_7bit_str(pt, pos)
        md5, pos = _read_7bit_str(pt, pos)
        sz_kb, ver = struct.unpack_from("<qI", pt, pos)
        pos += 12
        tag, pos = _read_7bit_str(pt, pos)
        patch_map[nm] = {"md5": md5, "size_kb": sz_kb, "ver": ver, "tag": tag}
    return dll_ver, res_ver, patch_map


def _align4(p: int) -> int:
    return (p + 3) & ~3


def _ru_str(buf: bytes, pos: int) -> tuple[str, int]:
    ln = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    s = buf[pos : pos + ln].decode("utf-8", "replace")
    return s, _align4(pos + ln)


def fetch_res_manifest(cdn_base: str, patch_map: dict[str, dict], res_ver: int, force: bool = False) -> dict:
    # Temukan bundle Manifest startup secara dinamis
    startup_cands = [nm for nm, info in patch_map.items() if info.get("tag") == "startup"]
    if "dac6befe8fa4062f7528480931452560.unity3d" in startup_cands:
        startup_cands.sort(key=lambda x: 0 if x == "dac6befe8fa4062f7528480931452560.unity3d" else 1)

    for bnm in startup_cands:
        bmd5 = patch_map[bnm]["md5"]
        cache_p = os.path.join(CACHE, f"res-manifest.{res_ver}.{bmd5}.json")
        if not force and os.path.isfile(cache_p):
            cached = load_json_file(cache_p)
            if isinstance(cached.get("dirs"), list) and isinstance(cached.get("bundles"), list):
                return cached

    chosen: dict | None = None
    for bnm in startup_cands:
        bmd5 = patch_map[bnm]["md5"]
        raw = http_get(f"{cdn_base}/{bnm}", timeout=45)
        try:
            env = load_unity_bundle(raw)
        except Exception:
            continue
        cont_keys = {k.lower() for k in (env.container or {}).keys()}
        if "assets/manifest.asset" not in cont_keys and len(env.objects) > 10:
            continue
        mb = next((o for o in env.objects if o.type.name == "MonoBehaviour"), None)
        if mb is None:
            continue
        rb = mb.get_raw_data()
        p = 28
        mname, p = _ru_str(rb, p)
        if mname != "Manifest":
            continue
        ndirs = struct.unpack_from("<I", rb, p)[0]
        p += 4
        dirs = []
        for _ in range(ndirs):
            s, p = _ru_str(rb, p)
            dirs.append(s)
        nassets = struct.unpack_from("<I", rb, p)[0]
        p += 4
        assets = []
        for _ in range(nassets):
            nm, p = _ru_str(rb, p)
            bidx, didx = struct.unpack_from("<II", rb, p)
            p += 8
            assets.append([nm, bidx, didx])
        nbundles = struct.unpack_from("<I", rb, p)[0]
        p += 4
        bundles = []
        for _ in range(nbundles):
            bn, p = _ru_str(rb, p)
            nd = struct.unpack_from("<I", rb, p)[0]
            p += 4
            deps = list(struct.unpack_from(f"<{nd}I", rb, p))
            p += 4 * nd
            bh, p = _ru_str(rb, p)
            fl = struct.unpack_from("<I", rb, p)[0]
            p += 4
            bundles.append([bn, deps, bh, fl])

        chosen = {
            "manifest_bundle": bnm,
            "manifest_md5": bmd5,
            "res_ver": res_ver,
            "dirs": dirs,
            "assets": assets,
            "bundles": bundles,
        }
        cache_p = os.path.join(CACHE, f"res-manifest.{res_ver}.{bmd5}.json")
        save_json_file(cache_p, chosen)
        break

    if not chosen:
        raise RuntimeError(f"Assets/Manifest.asset tidak ditemukan dalam startup bundles: {startup_cands}")
    return chosen


def collect_targets(res_manifest: dict, patch_map: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    dirs = res_manifest["dirs"]
    bundles = res_manifest["bundles"]
    by_dir: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for nm, bidx, didx in res_manifest["assets"]:
        by_dir[dirs[didx]].append((nm, bidx))

    # 1. Live2D (295 models)
    l2d_targets: list[dict] = []
    seen_l2d: set[str] = set()
    for nm, bidx in sorted(by_dir.get("Assets/Works/Resource/Model/Live2D", [])):
        folder = sanitize(nm)
        if folder in seen_l2d:
            continue
        seen_l2d.add(folder)
        bnm, _deps, bhash, _fl = bundles[bidx]
        pm = patch_map.get(bnm) or {}
        sig = pm.get("md5") or bhash
        l2d_targets.append(
            {
                "kind": "l2d",
                "name": nm,
                "folder": folder,
                "id": f"girlspact-l2d/{folder}",
                "bundle": bnm,
                "sig": sig,
            }
        )

    # 2. Spine (Model/Spine -> Model/UISpine -> Tilemap/Spine)
    spine_dirs = (
        "Assets/Works/Resource/Model/Spine",
        "Assets/Works/Resource/Model/UISpine",
        "Assets/Works/Resource/Tilemap/Spine",
    )
    dep_counts: Counter = Counter()
    for dn in spine_dirs:
        for _nm, bidx in by_dir.get(dn, []):
            for d in bundles[bidx][1]:
                dep_counts[bundles[d][0]] += 1

    spine_targets: list[dict] = []
    seen_spine: set[str] = set()
    for dn in spine_dirs:
        for nm, bidx in sorted(by_dir.get(dn, [])):
            folder = sanitize(nm)
            if folder in seen_spine:
                continue
            seen_spine.add(folder)
            non_shared = sorted({bundles[d][0] for d in bundles[bidx][1] if dep_counts[bundles[d][0]] < 20})
            if not non_shared:
                continue
            sig_src = "|".join(f"{b}:{(patch_map.get(b) or {}).get('md5') or ''}" for b in non_shared)
            sig = hashlib.md5(sig_src.encode("utf-8")).hexdigest()
            spine_targets.append(
                {
                    "kind": "spine",
                    "dir_source": dn.rsplit("/", 1)[-1],
                    "name": nm,
                    "folder": folder,
                    "id": f"girlspact/{folder}",
                    "dep_bundles": non_shared,
                    "sig": sig,
                }
            )

    return l2d_targets, spine_targets


def l2d_disk_ok(folder_path: str) -> bool:
    if not os.path.isdir(folder_path):
        return False
    try:
        entries = os.listdir(folder_path)
    except OSError:
        return False
    has_moc = False
    has_png = False
    for fn in entries:
        low = fn.lower()
        fp = os.path.join(folder_path, fn)
        try:
            if not os.path.isfile(fp) or os.path.getsize(fp) <= 0:
                continue
        except OSError:
            continue
        if low.endswith(".moc3"):
            has_moc = True
        elif low.endswith((".png", ".webp", ".jpg")):
            has_png = True
    return has_moc and has_png


def spine_disk_ok(folder_path: str) -> bool:
    if not os.path.isdir(folder_path):
        return False
    try:
        entries = os.listdir(folder_path)
    except OSError:
        return False
    has_skel = False
    has_atlas = False
    has_img = False
    for fn in entries:
        low = fn.lower()
        fp = os.path.join(folder_path, fn)
        try:
            if not os.path.isfile(fp) or os.path.getsize(fp) <= 0:
                continue
        except OSError:
            continue
        if low.endswith((".skel", ".json")):
            has_skel = True
        elif low.endswith(".atlas"):
            has_atlas = True
        elif low.endswith((".png", ".webp", ".jpg")):
            has_img = True
    return has_skel and has_atlas and has_img


def model_disk_ok(item: dict) -> bool:
    if item["kind"] == "l2d":
        return l2d_disk_ok(os.path.join(OUT_L2D, item["folder"]))
    return spine_disk_ok(os.path.join(OUT_SPINE, item["folder"]))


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


def _atomic_swap_dir(stage: str, dest: str) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.exists(dest):
        old_bak = f"{dest}.old.{threading.get_ident()}"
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


def extract_live2d(item: dict, cdn_base: str) -> str:
    bname = item["bundle"]
    raw_bundle = http_get(f"{cdn_base}/{bname}", timeout=90)
    env = load_unity_bundle(raw_bundle)

    folder = item["folder"]
    dest = os.path.join(OUT_L2D, folder)
    stage = os.path.join(OUT_L2D, f".{folder}.{threading.get_ident()}.part")

    moc_bytes: bytes | None = None
    go_names: set[str] = set()
    textures: list[tuple[str, Image.Image]] = []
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
            except Exception:
                pass
        elif t == "AnimationClip":
            try:
                clips.append(obj.read())
            except Exception:
                pass

    if not moc_bytes:
        for _nm, im in textures:
            im.close()
        return "skipped_empty"

    all_tex_imgs = [im for _nm, im in textures]
    numbered_tex = [x for x in textures if re.match(r"^texture_\d+$", x[0], re.I)]
    if numbered_tex:
        textures = numbered_tex
    if not textures:
        for im in all_tex_imgs:
            im.close()
        return "skipped_empty"

    lookup: dict[int, tuple[str, str]] = {}
    for nm in go_names:
        lookup[_crc32("Parameters/" + nm)] = ("Parameter", nm)
        lookup[_crc32("Parts/" + nm)] = ("PartOpacity", nm)

    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    try:
        with open(os.path.join(stage, f"{folder}.moc3"), "wb") as f:
            f.write(moc_bytes)

        seen_tex: set[str] = set()
        for nm, img in sorted(textures, key=lambda x: x[0]):
            safe_nm = sanitize(os.path.basename(nm))
            if safe_nm in seen_tex:
                continue
            seen_tex.add(safe_nm)
            img.save(os.path.join(stage, f"{safe_nm}.png"), format="PNG", compress_level=1)

        if clips:
            motions_dir = os.path.join(stage, "motions")
            named_raw_clean = {
                sanitize(str(getattr(c, "m_Name", "") or "").strip()).lower()
                for c in clips
                if str(getattr(c, "m_Name", "") or "").strip()
            }
            used_clip_names: set[str] = set()
            motion_idx = 0
            wrote_motion = False
            for clip in clips:
                raw_nm = str(getattr(clip, "m_Name", "") or "").strip()
                bindings = getattr(getattr(clip, "m_ClipBindingConstant", None), "genericBindings", None) or []
                targets = [lookup.get(b.path & 0xFFFFFFFF) for b in bindings]
                motion = build_motion(clip, targets)
                if not motion:
                    continue
                if raw_nm:
                    base_c = sanitize(raw_nm)
                else:
                    if "idle" not in used_clip_names and "idle" not in named_raw_clean:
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
                if not wrote_motion:
                    os.makedirs(motions_dir, exist_ok=True)
                    wrote_motion = True
                with open(os.path.join(motions_dir, f"{safe_c}.motion3.json"), "wb") as f:
                    f.write(json.dumps(motion, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

        _atomic_swap_dir(stage, dest)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    finally:
        for im in all_tex_imgs:
            im.close()

    return "ok"


def _read_textasset_raw(obj) -> tuple[str, bytes]:
    raw_o = obj.get_raw_data()
    nlen = struct.unpack_from("<I", raw_o, 0)[0]
    nm = raw_o[4 : 4 + nlen].decode("utf-8", "replace")
    off = (4 + nlen + 3) & ~3
    slen = struct.unpack_from("<I", raw_o, off)[0]
    return nm, raw_o[off + 4 : off + 4 + slen]


def extract_spine(item: dict, cdn_base: str) -> str:
    dep_bundles = item["dep_bundles"]
    skels: list[tuple[str, bytes]] = []
    atlases: list[tuple[str, str]] = []
    tex_by_key: dict[str, tuple[str, Image.Image]] = {}
    all_textures: list[tuple[str, Image.Image]] = []

    for bnm in dep_bundles:
        raw_bundle = http_get(f"{cdn_base}/{bnm}", timeout=60)
        env = load_unity_bundle(raw_bundle)
        path_by_pid = {pptr.path_id: ap for ap, pptr in (env.container or {}).items() if getattr(pptr, "path_id", None)}

        for obj in env.objects:
            t = obj.type.name
            if t == "TextAsset":
                try:
                    nm, payload = _read_textasset_raw(obj)
                except Exception:
                    continue
                cpath = str(path_by_pid.get(obj.path_id) or "")
                low_nm = nm.lower()
                low_cp = cpath.lower()
                if low_nm.endswith((".skel", ".skel.bytes")) or low_cp.endswith((".skel", ".skel.bytes")):
                    skels.append(("skel", payload))
                elif low_nm.endswith(".atlas") or low_nm.endswith(".atlas.txt") or low_cp.endswith((".atlas", ".atlas.txt")):
                    atlases.append((nm, payload.decode("utf-8", "replace")))
                elif low_nm.endswith(".json") or low_cp.endswith(".json"):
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
                    if not nm or w <= 0 or h <= 0 or nm.lower() in TEX_SKIP:
                        continue
                    img = d.image
                    if img is None:
                        continue
                    bname_low = os.path.basename(nm).lower()
                    tex_by_key[bname_low] = (nm, img)
                    tex_by_key[os.path.splitext(bname_low)[0]] = (nm, img)
                    all_textures.append((nm, img))
                except Exception:
                    pass

    if not skels or not atlases:
        for _nm, im in all_textures:
            im.close()
        return "skipped_empty"

    skel_ext, skel_bytes = skels[0]
    _atlas_nm, atlas_text = atlases[0]

    # Parse nama halaman tekstur dari .atlas dan normalkan basename jika ada slash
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

    if not matched_imgs and len(pages) == 1 and len(all_textures) >= 1:
        matched_imgs.append((pages[0], all_textures[0][1]))

    if not matched_imgs:
        for _nm, im in all_textures:
            im.close()
        raise RuntimeError(f"Tekstur atlas tidak cocok pada {item['folder']} (pages={pages}, tex={list(tex_by_key.keys())[:6]})")

    folder = item["folder"]
    dest = os.path.join(OUT_SPINE, folder)
    stage = os.path.join(OUT_SPINE, f".{folder}.{threading.get_ident()}.part")
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    try:
        with open(os.path.join(stage, f"{folder}.{skel_ext}"), "wb") as f:
            f.write(skel_bytes)
        with open(os.path.join(stage, f"{folder}.atlas"), "w", encoding="utf-8") as f:
            f.write(clean_atlas)
        for page_fn, img in matched_imgs:
            img.save(os.path.join(stage, page_fn), format="PNG", compress_level=1)
        _atomic_swap_dir(stage, dest)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    finally:
        for _nm, im in all_textures:
            im.close()

    return "ok"


def _parse_lua_value(s: str, i: int):
    n = len(s)
    while i < n and s[i] in " \t\r\n":
        i += 1
    if i >= n:
        return None, i
    c = s[i]
    if c == '"':
        i += 1
        out = []
        while i < n and s[i] != '"':
            if s[i] == "\\" and i + 1 < n:
                nx = s[i + 1]
                out.append({"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}.get(nx, nx))
                i += 2
            else:
                out.append(s[i])
                i += 1
        return "".join(out), i + 1
    if c == "{":
        i += 1
        arr = []
        while i < n:
            while i < n and s[i] in " \t\r\n,":
                i += 1
            if i < n and s[i] == "}":
                return arr, i + 1
            v, i = _parse_lua_value(s, i)
            arr.append(v)
        return arr, i
    m = re.match(r"(-?\d+(?:\.\d+)?|nil|true|false)", s[i:])
    if m:
        tok = m.group(1)
        if tok == "nil":
            return None, i + 3
        if tok == "true":
            return True, i + 4
        if tok == "false":
            return False, i + 5
        return (float(tok) if "." in tok else int(tok)), i + len(tok)
    raise ValueError(f"Token Lua tidak terduga di pos {i}: {s[i:i+20]!r}")


def _parse_cfg_table(txt: str) -> dict[int, dict]:
    m_k = re.search(r"local\s+keys\s*=\s*(\{[^\n]+\})", txt)
    if not m_k:
        raise RuntimeError("Baris `local keys = {...}` tidak ditemukan")
    keys, _ = _parse_lua_value(m_k.group(1), 0)
    rows: dict[int, dict] = {}
    for m in re.finditer(r"\[(-?\d+)\]\s*=\s*C\(K,L,(\{)", txt):
        rid = int(m.group(1))
        vals, _ = _parse_lua_value(txt, m.start(2))
        rows[rid] = dict(zip(keys, vals))
    return rows


def _parse_lang_table(txt: str) -> dict[int, str]:
    out: dict[int, str] = {}
    for m in re.finditer(r'\[(-?\d+)\]\s*=\s*"((?:[^"\\]|\\.)*)"', txt):
        val = m.group(2).replace('\\"', '"').replace("\\\\", "\\").replace("\\n", "\n")
        out[int(m.group(1))] = val
    return out


def _read_lua_config(cdn_base: str, res_manifest: dict, cname: str) -> str:
    dirs = res_manifest["dirs"]
    bundles = res_manifest["bundles"]
    for nm, bidx, didx in res_manifest["assets"]:
        if dirs[didx] == "Assets/Works/Resource/Lua/Code/Config" and nm == cname:
            bnm = bundles[bidx][0]
            env = load_unity_bundle(http_get(f"{cdn_base}/{bnm}", timeout=60))
            for obj in env.objects:
                if obj.type.name == "TextAsset":
                    rnm, payload = _read_textasset_raw(obj)
                    if rnm == cname:
                        return dec_lua(payload, f"Lua/Code/Config/{cname}")
    raise RuntimeError(f"Config Lua tidak ditemukan: {cname}")


def sync_metadata_and_thumbs(
    cdn_base: str,
    res_manifest: dict,
    l2d_installed: set[str],
    spine_installed: set[str],
    workers: int,
    write_meta: bool,
    sync_thumbs: bool,
    force: bool,
) -> dict[str, int]:
    lang_en = _parse_lang_table(_read_lua_config(cdn_base, res_manifest, "CfgLanguageData_eg.lua"))
    cards = _parse_cfg_table(_read_lua_config(cdn_base, res_manifest, "CfgCard.lua"))
    models = _parse_cfg_table(_read_lua_config(cdn_base, res_manifest, "CfgModel.lua"))

    model_to_card: dict[int, dict] = {}
    for c in cards.values():
        for mid in c.get("allModels") or []:
            model_to_card[int(mid)] = c
        if c.get("model"):
            model_to_card.setdefault(int(c["model"]), c)

    l2d_by_name: dict[str, tuple[int, dict, dict | None]] = {}
    spine_by_name: dict[str, tuple[int, dict | None, dict | None]] = {}
    slug_to_card: dict[str, dict] = {}

    def reg_slug(slug: str, card_row: dict | None) -> None:
        s = (slug or "").strip().lower()
        if s and len(s) >= 3 and card_row:
            slug_to_card.setdefault(s, card_row)

    for mid, m in models.items():
        c = model_to_card.get(mid)
        mn = str(m.get("modelName") or "").strip()
        if mn:
            l2d_by_name[mn.lower()] = (mid, m, c)
            mslug = re.match(r"^L2D_[A-Z]+_[A-Z]+_([a-z]+)\d+$", mn, re.I)
            if mslug and c:
                reg_slug(mslug.group(1), c)
        for field in ("cardRes", "extraCardRes"):
            cr = str(m.get(field) or "").strip()
            if cr and cr != "0":
                spine_by_name[cr.lower()] = (mid, m, c)

    for cid, c in cards.items():
        base_mid = int(c.get("model") or 0)
        base_m = models.get(base_mid)
        for field in ("cardRes", "extraCardRes"):
            cr = str(c.get(field) or "").strip()
            if cr and cr != "0":
                spine_by_name.setdefault(cr.lower(), (base_mid, base_m, c))
                # D_UR_keliaopatela -> keliaopatela
                parts = cr.split("_", 2)
                if len(parts) == 3 and parts[2]:
                    reg_slug(parts[2], c)

    # Kumpulkan aset potret dari manifest
    dirs = res_manifest["dirs"]
    bundles = res_manifest["bundles"]
    photo_bundles: dict[str, str] = {}
    for nm, bidx, didx in res_manifest["assets"]:
        d = dirs[didx]
        if d in ("Assets/Works/Resource/Sprite/PhotoHalf", "Assets/Works/Resource/Sprite/PhotoLarge"):
            photo_bundles.setdefault(nm.lower(), bundles[bidx][0])

    # Helper fallback match lewat token slug karakter
    def find_card_by_tokens(folder: str) -> tuple[dict | None, str]:
        low = folder.lower()
        clean = low[4:] if low.startswith("l2d_") else low
        raw_tokens = [t for t in re.split(r"[_-]+", clean) if t]
        # Lewati prefix rarity/class standar
        tokens = [t for t in raw_tokens if t not in {"a", "d", "f", "g", "h", "r", "sr", "ssr", "ur", "sp"}]
        matched_c = None
        matched_tok = ""
        for tok in tokens:
            base_tok = re.sub(r"\d+$", "", tok)
            if base_tok in slug_to_card:
                matched_c = slug_to_card[base_tok]
                matched_tok = tok
                break
        if matched_c is None:
            return None, ""
        # Label tambahan dari sisa token
        rest = [t for t in tokens if t != matched_tok and not t.isdigit()]
        return matched_c, " ".join(w.capitalize() for w in rest)

    def strip_hero_prefix(hero_name: str, full_skin: str) -> str:
        s = (full_skin or "").strip()
        if hero_name and s.lower().startswith(hero_name.lower() + " "):
            s = s[len(hero_name) :].strip()
        return s

    # ---- 1. Metadata Live2D (girlspact-l2d) ----
    l2d_names: dict[str, dict] = {}
    l2d_fam_groups: dict[int, list[tuple[tuple[int, int, str], str, str]]] = defaultdict(list)
    l2d_thumb_cands: dict[str, list[str]] = {}

    for folder in sorted(l2d_installed):
        low = folder.lower()
        rec = l2d_by_name.get(low)
        cands: list[str] = []
        if rec:
            mid, m_row, c_row = rec
            hero_en = str(lang_en.get(c_row["name"], "") if c_row else "").strip()
            skin_raw = str(lang_en.get(m_row["name"], "") if m_row else "").strip()
            if not hero_en:
                hero_en = skin_raw or folder
            skin_short = strip_hero_prefix(hero_en, skin_raw) if skin_raw else ""
            is_init = skin_raw.lower().endswith("(initial)") or skin_raw.lower() == hero_en.lower()
            if is_init:
                l2d_names[folder] = {
                    "name": hero_en,
                    "character": hero_en,
                    "kind": "l2d",
                    "source": "girlspact",
                }
                if c_row:
                    l2d_fam_groups[int(c_row["id"])].append(((0, mid, folder), folder, "Initial"))
            else:
                lbl = skin_short or skin_raw or "Variant"
                l2d_names[folder] = {
                    "name": f"{hero_en} — {lbl}",
                    "character": hero_en,
                    "skin": lbl,
                    "kind": "l2d_skin",
                    "source": "girlspact",
                }
                if c_row:
                    l2d_fam_groups[int(c_row["id"])].append(((1, mid, folder), folder, lbl))
            for f_nm in (m_row.get("photoHalf"), m_row.get("photoLargeName"), c_row.get("photoHalf") if c_row else None):
                if f_nm and str(f_nm).strip() not in ("", "0"):
                    cands.append(str(f_nm).strip().lower())
        else:
            c_row, extra_lbl = find_card_by_tokens(folder)
            if c_row:
                hero_en = str(lang_en.get(c_row["name"], "") or folder).strip()
                lbl = extra_lbl or "Variant"
                l2d_names[folder] = {
                    "name": f"{hero_en} — {lbl}",
                    "character": hero_en,
                    "skin": lbl,
                    "kind": "l2d_variant",
                    "source": "girlspact",
                }
                l2d_fam_groups[int(c_row["id"])].append(((2, 0, folder), folder, lbl))
                for f_nm in (c_row.get("photoHalf"), c_row.get("photoLong")):
                    if f_nm and str(f_nm).strip() not in ("", "0"):
                        cands.append(str(f_nm).strip().lower())

        stem = folder[4:] if folder.lower().startswith("l2d_") else folder
        cands.extend([f"half_{stem}".lower(), f"large_{stem}".lower(), f"half_{stem}01".lower(), f"large_{stem}01".lower()])
        l2d_thumb_cands[folder] = list(dict.fromkeys(cands))

    l2d_families: list[dict] = []
    for _cid, items in sorted(l2d_fam_groups.items()):
        seen_f: set[str] = set()
        members = []
        for _ok, fid, lbl in sorted(items, key=lambda x: x[0]):
            if fid not in l2d_installed or fid in seen_f:
                continue
            seen_f.add(fid)
            members.append({"id": f"girlspact-l2d/{fid}", "label": lbl})
        if len(members) >= 2:
            l2d_families.append({"root": members[0]["id"], "members": members})

    # ---- 2. Metadata Spine (girlspact) ----
    spine_names: dict[str, dict] = {}
    spine_fam_groups: dict[int, list[tuple[tuple[int, int, str], str, str]]] = defaultdict(list)
    spine_thumb_cands: dict[str, list[str]] = {}

    suffix_kind = [
        ("_skin", 1, "Skin"),
        ("_trans", 2, "Transform"),
        ("_bg", 3, "BG"),
        ("03_bg", 3, "BG"),
        ("_pet", 4, "Pet"),
        ("_awaken_effect", 5, "Awaken FX"),
    ]

    for folder in sorted(spine_installed):
        low = folder.lower()
        rec = spine_by_name.get(low)
        cands = []
        if rec:
            mid, m_row, c_row = rec
            hero_en = str(lang_en.get(c_row["name"], "") if c_row else "").strip()
            if hero_en:
                is_extra = c_row and str(c_row.get("extraCardRes") or "").strip().lower() == low
                if is_extra:
                    spine_names[folder] = {
                        "name": f"{hero_en} (Extra)",
                        "character": hero_en,
                        "skin": "Extra",
                        "kind": "variant",
                        "source": "girlspact",
                    }
                    spine_fam_groups[int(c_row["id"])].append(((1, mid, folder), folder, "Extra"))
                else:
                    spine_names[folder] = {
                        "name": hero_en,
                        "character": hero_en,
                        "kind": "hero",
                        "source": "girlspact",
                    }
                    if c_row:
                        spine_fam_groups[int(c_row["id"])].append(((0, mid, folder), folder, "Base"))
                if m_row:
                    for fn in (m_row.get("photoHalf"), m_row.get("photoLargeName")):
                        if fn and str(fn).strip() not in ("", "0"):
                            cands.append(str(fn).strip().lower())
                if c_row and c_row.get("photoHalf"):
                    cands.append(str(c_row["photoHalf"]).strip().lower())
        else:
            # Cek suffix dikenal (_skin, _pet, _bg, _trans, _awaken_effect)
            matched = False
            for sfx, order, lbl in suffix_kind:
                if low.endswith(sfx):
                    base_low = low[: -len(sfx)]
                    brec = spine_by_name.get(base_low)
                    if brec and brec[2]:
                        bmid, bm_row, c_row = brec
                        hero_en = str(lang_en.get(c_row["name"], "") or folder).strip()
                        spine_names[folder] = {
                            "name": f"{hero_en} ({lbl})",
                            "character": hero_en,
                            "skin": lbl,
                            "kind": "variant",
                            "source": "girlspact",
                        }
                        spine_fam_groups[int(c_row["id"])].append(((order, bmid or 0, folder), folder, lbl))
                        if c_row.get("photoHalf"):
                            cands.append(str(c_row["photoHalf"]).strip().lower())
                        matched = True
                        break
            if not matched:
                c_row, extra_lbl = find_card_by_tokens(folder)
                if c_row:
                    hero_en = str(lang_en.get(c_row["name"], "") or folder).strip()
                    lbl = extra_lbl or "Variant"
                    spine_names[folder] = {
                        "name": f"{hero_en} ({lbl})",
                        "character": hero_en,
                        "skin": lbl,
                        "kind": "variant",
                        "source": "girlspact",
                    }
                    spine_fam_groups[int(c_row["id"])].append(((6, 0, folder), folder, lbl))
                    if c_row.get("photoHalf"):
                        cands.append(str(c_row["photoHalf"]).strip().lower())

        cands.extend([f"half_{low}01", f"large_{low}01", f"half_{low}", f"large_{low}"])
        spine_thumb_cands[folder] = list(dict.fromkeys(cands))

    spine_families: list[dict] = []
    for _cid, items in sorted(spine_fam_groups.items()):
        seen_f = set()
        members = []
        for _ok, fid, lbl in sorted(items, key=lambda x: x[0]):
            if fid not in spine_installed or fid in seen_f:
                continue
            seen_f.add(fid)
            members.append({"id": f"girlspact/{fid}", "label": lbl})
        if len(members) >= 2:
            spine_families.append({"root": members[0]["id"], "members": members})

    if write_meta:
        save_json_file(NAMES_L2D, l2d_names, indent=2)
        save_json_file(FAMILY_L2D, {"families": l2d_families}, indent=2)
        save_json_file(NAMES_SPINE, spine_names, indent=2)
        save_json_file(FAMILY_SPINE, {"families": spine_families}, indent=2)

    thumbs_l2d_cnt = 0
    thumbs_spine_cnt = 0
    if sync_thumbs:
        os.makedirs(THUMBS_L2D, exist_ok=True)
        os.makedirs(THUMBS_SPINE, exist_ok=True)
        needed_photos: set[str] = set()
        l2d_manifest: dict[str, str] = {}
        spine_manifest: dict[str, str] = {}

        for folder in sorted(l2d_installed):
            for cand in l2d_thumb_cands.get(folder, []):
                if cand in photo_bundles:
                    fname = f"{cand}.webp"
                    l2d_manifest[f"girlspact-l2d/{folder}"] = fname
                    needed_photos.add(cand)
                    break

        for folder in sorted(spine_installed):
            for cand in spine_thumb_cands.get(folder, []):
                if cand in photo_bundles:
                    fname = f"{cand}.webp"
                    spine_manifest[f"girlspact/{folder}"] = fname
                    needed_photos.add(cand)
                    break

        # Ekstrak tiap potret WebP sekali lalu salin jika perlu ke kedua folder thumb
        cache_thumbs = os.path.join(CACHE, "thumbs")
        os.makedirs(cache_thumbs, exist_ok=True)
        to_fetch = []
        for pk in sorted(needed_photos):
            cp = os.path.join(cache_thumbs, f"{pk}.webp")
            if force or not os.path.isfile(cp) or os.path.getsize(cp) < 100:
                to_fetch.append((pk, photo_bundles[pk], cp))

        def build_thumb(task: tuple[str, str, str]) -> str:
            pk, bnm, cp = task
            env = load_unity_bundle(http_get(f"{cdn_base}/{bnm}", timeout=45))
            img_obj = None
            for obj in env.objects:
                if obj.type.name == "Texture2D":
                    d = obj.read()
                    if int(getattr(d, "m_Width", 0) or 0) > 0:
                        img_obj = d.image
                        break
            if img_obj is None:
                for obj in env.objects:
                    if obj.type.name == "Sprite":
                        img_obj = obj.read().image
                        break
            if img_obj is None:
                raise RuntimeError(f"Gambar potret tidak ditemukan di {bnm} ({pk})")
            im = img_obj.convert("RGBA")
            w, h = im.size
            side = min(w, h)
            x0 = max(0, (w - side) // 2)
            im = im.crop((x0, 0, x0 + side, side))
            if side != 160:
                im = im.resize((160, 160), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="WEBP", quality=88)
            save_bytes_atomic(cp, buf.getvalue())
            return pk

        if to_fetch:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                futs = {ex.submit(build_thumb, t): t[0] for t in to_fetch}
                for fut in concurrent.futures.as_completed(futs):
                    pk = futs[fut]
                    try:
                        fut.result()
                    except Exception as exc:  # noqa: BLE001
                        log(f"  peringatan thumb {pk}: {exc}")

        def _thumb_ready(fn: str) -> bool:
            p = os.path.join(cache_thumbs, fn)
            try:
                return os.path.isfile(p) and os.path.getsize(p) >= 100
            except OSError:
                return False

        l2d_manifest = {k: fn for k, fn in l2d_manifest.items() if _thumb_ready(fn)}
        spine_manifest = {k: fn for k, fn in spine_manifest.items() if _thumb_ready(fn)}

        # Salin WebP yang dibutuhkan ke public/thumbs/girlspact-l2d & girlspact
        needed_l2d = set(l2d_manifest.values())
        needed_sp = set(spine_manifest.values())
        for fn in needed_l2d:
            dst = os.path.join(THUMBS_L2D, fn)
            if force or not os.path.isfile(dst) or os.path.getsize(dst) < 100:
                shutil.copy2(os.path.join(cache_thumbs, fn), dst)
        for fn in needed_sp:
            dst = os.path.join(THUMBS_SPINE, fn)
            if force or not os.path.isfile(dst) or os.path.getsize(dst) < 100:
                shutil.copy2(os.path.join(cache_thumbs, fn), dst)

        save_json_file(MANIFEST_L2D, l2d_manifest, indent=2)
        save_json_file(MANIFEST_SPINE, spine_manifest, indent=2)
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


def cmd_self_check(only: str) -> int:
    cdn_base = fetch_cdn_base()
    dll_ver, res_ver, patch_map = fetch_patch_manifest(cdn_base)
    res_manifest = fetch_res_manifest(cdn_base, patch_map, res_ver, force=False)
    l2d_targets, spine_targets = collect_targets(res_manifest, patch_map)
    if only == "l2d":
        spine_targets = []
    elif only == "spine":
        l2d_targets = []
    print(
        json.dumps(
            {
                "ok": True,
                "game": "girlspact",
                "cdn": cdn_base,
                "dll_ver": dll_ver,
                "version": str(res_ver),
                "manifest_bundle": res_manifest["manifest_bundle"],
                "l2d_targets": len(l2d_targets),
                "spine_targets": len(spine_targets),
                "expected": len(l2d_targets) + len(spine_targets),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_check(only: str, force: bool) -> int:
    saved = load_json_file(STATE_FILE)
    cdn_base = fetch_cdn_base()
    _dll_ver, res_ver, patch_map = fetch_patch_manifest(cdn_base)

    meta_ok = all(
        os.path.isfile(p) for p in (NAMES_L2D, FAMILY_L2D, NAMES_SPINE, FAMILY_SPINE, MANIFEST_L2D, MANIFEST_SPINE)
    )
    if (
        not force
        and only == "all"
        and saved.get("res_ver") == res_ver
        and saved.get("expected")
        and isinstance(saved.get("models"), dict)
        and meta_ok
    ):
        skipped_set = set(saved.get("skipped") or [])
        saved_models = saved["models"]
        active = {k: v for k, v in saved_models.items() if k not in skipped_set}
        have = 0
        for mid, rec in active.items():
            if mid.startswith("girlspact-l2d/"):
                if l2d_disk_ok(os.path.join(OUT_L2D, mid.split("/", 1)[1])):
                    have += 1
            elif mid.startswith("girlspact/"):
                if spine_disk_ok(os.path.join(OUT_SPINE, mid.split("/", 1)[1])):
                    have += 1
        expected = int(saved["expected"])
        if have == expected:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "game": "girlspact",
                        "version": str(res_ver),
                        "changed": False,
                        "expected": expected,
                        "have": have,
                        "missing": 0,
                        "new": 0,
                    },
                    ensure_ascii=False,
                )
            )
            return 0

    res_manifest = fetch_res_manifest(cdn_base, patch_map, res_ver, force=force)
    l2d_targets, spine_targets = collect_targets(res_manifest, patch_map)
    targets = (l2d_targets if only in ("all", "l2d") else []) + (spine_targets if only in ("all", "spine") else [])
    skipped_set = set(saved.get("skipped") or [])
    saved_models = saved.get("models") if isinstance(saved.get("models"), dict) else {}

    have = 0
    pending = 0
    expected = 0
    for t in targets:
        tid = t["id"]
        if tid in skipped_set and not force:
            continue
        expected += 1
        rec = saved_models.get(tid)
        if not force and isinstance(rec, dict) and rec.get("sig") == t["sig"] and model_disk_ok(t):
            have += 1
        else:
            pending += 1

    changed = pending > 0 or saved.get("res_ver") != res_ver or (not meta_ok and only == "all")
    print(
        json.dumps(
            {
                "ok": True,
                "game": "girlspact",
                "version": str(res_ver),
                "changed": changed,
                "expected": expected,
                "have": have,
                "missing": pending,
                "new": pending,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_apply(
    workers: int,
    limit: int,
    only: str,
    skip_thumbs: bool,
    skip_meta: bool,
    force: bool,
) -> int:
    saved = load_json_file(STATE_FILE)
    cdn_base = fetch_cdn_base()
    _dll_ver, res_ver, patch_map = fetch_patch_manifest(cdn_base)
    res_manifest = fetch_res_manifest(cdn_base, patch_map, res_ver, force=force)
    log(f"Girls Pact: Connect res_ver={res_ver} cdn={cdn_base}")

    l2d_targets, spine_targets = collect_targets(res_manifest, patch_map)
    targets = (l2d_targets if only in ("all", "l2d") else []) + (spine_targets if only in ("all", "spine") else [])

    saved_models = dict(saved.get("models") or {}) if isinstance(saved.get("models"), dict) else {}
    skipped_set: set[str] = set() if force else set(saved.get("skipped") or [])

    pending: list[dict] = []
    already_have = 0
    for t in targets:
        tid = t["id"]
        if tid in skipped_set and not force:
            continue
        rec = saved_models.get(tid)
        if not force and isinstance(rec, dict) and rec.get("sig") == t["sig"] and model_disk_ok(t):
            already_have += 1
        elif not force and rec is None and model_disk_ok(t):
            saved_models[tid] = {"sig": t["sig"], "kind": t["kind"]}
            already_have += 1
        else:
            pending.append(t)

    if limit > 0:
        pending = pending[:limit]

    log(f"target={len(targets)} (l2d={len(l2d_targets)}, spine={len(spine_targets)}), terkini={already_have}, antrean={len(pending)}")

    written = 0
    skipped_empty: list[str] = []
    new_ids: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    def checkpoint_state() -> None:
        saved["models"] = dict(saved_models)
        saved["skipped"] = sorted(skipped_set)
        saved["updatedAt"] = int(time.time())
        save_json_file(STATE_FILE, saved, indent=2)

    if already_have > 0:
        checkpoint_state()

    if pending:
        done = 0

        def worker(it: dict) -> str:
            if it["kind"] == "l2d":
                return extract_live2d(it, cdn_base)
            return extract_spine(it, cdn_base)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(worker, it): it for it in pending}
            for fut in concurrent.futures.as_completed(futs):
                it = futs[fut]
                done += 1
                try:
                    status = fut.result()
                    with lock:
                        if status == "skipped_empty":
                            skipped_empty.append(it["id"])
                            skipped_set.add(it["id"])
                            saved_models.pop(it["id"], None)
                        else:
                            written += 1
                            saved_models[it["id"]] = {"sig": it["sig"], "kind": it["kind"]}
                            new_ids.append(it["id"])
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"{it['id']}: {exc}")
                if done % 25 == 0 or done == len(pending):
                    with lock:
                        checkpoint_state()
                    log(f"  progres {done}/{len(pending)} (ok={written}, empty={len(skipped_empty)}, gagal={len(errors)})")

    l2d_installed = (
        {d for d in os.listdir(OUT_L2D) if not d.startswith((".", "_")) and l2d_disk_ok(os.path.join(OUT_L2D, d))}
        if os.path.isdir(OUT_L2D)
        else set()
    )
    spine_installed = (
        {d for d in os.listdir(OUT_SPINE) if not d.startswith((".", "_")) and spine_disk_ok(os.path.join(OUT_SPINE, d))}
        if os.path.isdir(OUT_SPINE)
        else set()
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
        meta_stats = sync_metadata_and_thumbs(
            cdn_base=cdn_base,
            res_manifest=res_manifest,
            l2d_installed=l2d_installed,
            spine_installed=spine_installed,
            workers=workers,
            write_meta=not skip_meta,
            sync_thumbs=not skip_thumbs,
            force=force,
        )
        log(
            f"metadata: L2D {meta_stats['names_l2d']} nama / {meta_stats['families_l2d']} family | "
            f"Spine {meta_stats['names_spine']} nama / {meta_stats['families_spine']} family | "
            f"thumbs L2D={meta_stats['thumbs_l2d']} Spine={meta_stats['thumbs_spine']}"
        )

    all_active_expected = len([t for t in l2d_targets + spine_targets if t["id"] not in skipped_set])
    if only == "all" and limit == 0 and not errors:
        valid_ids = {t["id"] for t in l2d_targets + spine_targets if t["id"] not in skipped_set}
        saved_models = {k: v for k, v in saved_models.items() if k in valid_ids}
        saved["res_ver"] = res_ver
        saved["cdn"] = cdn_base
        saved["expected"] = all_active_expected

    saved["models"] = saved_models
    saved["skipped"] = sorted(skipped_set)
    saved["updatedAt"] = int(time.time())
    save_json_file(STATE_FILE, saved, indent=2)

    have_total = len(l2d_installed) + len(spine_installed)
    out = {
        "ok": len(errors) == 0,
        "game": "girlspact",
        "version": str(res_ver),
        "expected": all_active_expected,
        "have": have_total,
        "missing": max(0, all_active_expected - have_total),
        "written": written,
        "new": len(new_ids),
        "new_ids": sorted(new_ids),
        "failed": len(errors),
        "errors": errors[:20],
        "l2d_have": len(l2d_installed),
        "spine_have": len(spine_installed),
        "skipped_empty": len(skipped_empty),
        **meta_stats,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Girls Pact: Connect live CDN auto-updater (Live2D + Spine)")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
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
