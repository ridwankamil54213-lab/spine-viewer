#!/usr/bin/env python3
"""Live updater untuk DotAbyss X — Live2D R18 (jp.co.fanzagames.dotabyss_x_a).

Alur resmi publik (tanpa login, tanpa region-lock):
  1. GET https://api.abyss-prod-r18.dotabyss.dmmgames.com/version
     -> dekripsi header `X-Olg-Session` + body AES-CBC -> `AssetVersionAndroidDmmR18`.
  2. GET .../resources/android/r18/aas/{ver}/aa/catalog_1.bin
     -> ekstrak semua pasangan bundle R18 Live2D:
        - `...l2d_<id>.asset_<md5>.bundle` (berisi binary `MOC3`)
        - `...l2d_<id>.prefab_<md5>.bundle` (berisi `Texture2D` + `AnimationClip`)
  3. Unduh hanya model yang baru/berubah, ekstrak ke `assets/dotabyss-l2d/<id>/`:
        - `l2d_<id>.moc3`
        - `texture_00.png`, `texture_01.png`, ...
        - `motions/<clip>.motion3.json` (konversi Unity AnimationClip -> Cubism 4)

Pemakaian:
  python tools/dotabyss-l2d/update.py --self-check
  python tools/dotabyss-l2d/update.py --check
  python tools/dotabyss-l2d/update.py --apply [--workers 12] [--limit N] [--force]
"""
import argparse
import base64
import binascii
import concurrent.futures
import hashlib
import hmac
import io
import json
import os
import re
import struct
import sys
import time
import urllib.parse
import urllib.request

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
import UnityPy

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS_DIR = os.path.join(ROOT, "assets", "dotabyss-l2d")
STATE_FILE = os.path.join(ROOT, "data", "dotabyss-l2d-state.json")

VERSION_URL = "https://api.abyss-prod-r18.dotabyss.dmmgames.com/version"
CDN_BASE = "https://api.abyss-prod-r18.dotabyss.dmmgames.com/resources/android/r18/aas"
APP_KEY = base64.b64decode("b5RHgCQ66Glhlru9WV5Koc5SulPDiWZ44K0+dCeVTn0=")

HEADERS = {
    "User-Agent": "UnityPlayer/6000.0.43f1 (UnityWebRequest/1.0, libcurl/7.84.0-DEV)",
    "X-Unity-Version": "6000.0.43f1",
}

MOC_RE = re.compile(r"l2d_(\d{9,13})\.asset_[0-9a-f]{32}\.bundle$")
PREFAB_RE = re.compile(r"l2d_(\d{9,13})\.prefab_[0-9a-f]{32}\.bundle$")
BUNDLE_RE = re.compile(rb"[a-zA-Z0-9_./-]+\.bundle")
TEX_SKIP = {"grabmask", "globalmasktexture"}
REF_POSE_EPS = 1e30

UnityPy.config.FALLBACK_UNITY_VERSION = "6000.3.8f1"


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def http_get(url: str, timeout: int = 30, retries: int = 3) -> tuple[bytes, dict]:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(), dict(resp.headers)
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"GET gagal {url}: {last_err}")


def fetch_version() -> dict:
    body, hdrs = http_get(VERSION_URL, timeout=20)
    enc_session = hdrs.get("X-Olg-Session") or hdrs.get("x-olg-session")
    if not enc_session:
        raise RuntimeError("Header X-Olg-Session tidak ditemukan")
    payload = json.loads(base64.b64decode(urllib.parse.unquote(enc_session)))
    dec_sess = unpad(
        AES.new(APP_KEY, AES.MODE_CBC, base64.b64decode(payload["iv"])).decrypt(
            base64.b64decode(payload["value"])
        ),
        AES.block_size,
    ).decode("utf-8")
    sess_id = dec_sess.split(':"')[1].split('"')[0] if ':"' in dec_sess else dec_sess
    derived = hmac.new(APP_KEY, sess_id.encode("utf-8"), hashlib.sha256).digest()
    plain = unpad(
        AES.new(derived, AES.MODE_CBC, body[:16]).decrypt(body[16:]), AES.block_size
    )
    data = json.loads(plain.decode("utf-8"))
    versions = data.get("versions") or {}
    r18_ver = versions.get("AssetVersionAndroidDmmR18")
    if isinstance(r18_ver, list) and r18_ver:
        asset_ver = str(r18_ver[0])
    else:
        raise RuntimeError(f"AssetVersionAndroidDmmR18 tidak ada: {versions}")
    client_vers = versions.get("ClientVersionAndroidDmmR18") or []
    client_ver = str(client_vers[-1]) if client_vers else ""
    return {"asset_ver": asset_ver, "client_ver": client_ver}


def fetch_catalog_pairs(asset_ver: str) -> tuple[str, dict[str, dict]]:
    hash_url = f"{CDN_BASE}/{asset_ver}/aa/catalog_1.hash"
    cat_url = f"{CDN_BASE}/{asset_ver}/aa/catalog_1.bin"
    cat_hash = http_get(hash_url, timeout=20)[0].decode("utf-8", "replace").strip()
    cat_bytes = http_get(cat_url, timeout=90)[0]

    bundles = set(m.decode("ascii", "ignore") for m in BUNDLE_RE.findall(cat_bytes))
    mocs = {}
    prefabs = {}
    for b in bundles:
        m1 = MOC_RE.search(b)
        if m1:
            mocs[m1.group(1)] = b
        m2 = PREFAB_RE.search(b)
        if m2:
            prefabs[m2.group(1)] = b

    pairs = {}
    for mid in sorted(set(mocs) & set(prefabs)):
        pairs[mid] = {
            "id": mid,
            "moc_bundle": mocs[mid],
            "prefab_bundle": prefabs[mid],
        }
    return cat_hash, pairs


def load_state() -> dict:
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"asset_ver": None, "catalog_hash": None, "models": {}}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def model_valid_on_disk(mid: str) -> bool:
    mdir = os.path.join(ASSETS_DIR, mid)
    if not os.path.isdir(mdir):
        return False
    files = os.listdir(mdir)
    has_moc = any(f.endswith(".moc3") for f in files)
    has_png = any(f.endswith(".png") for f in files)
    return has_moc and has_png


def compute_pending(pairs: dict[str, dict], state: dict, force: bool = False):
    state_models = state.get("models") or {}
    pending = []
    have = 0
    for mid, item in sorted(pairs.items()):
        prev = state_models.get(mid)
        if (
            not force
            and prev
            and prev.get("moc_bundle") == item["moc_bundle"]
            and prev.get("prefab_bundle") == item["prefab_bundle"]
            and model_valid_on_disk(mid)
        ):
            have += 1
            continue
        pending.append(item)
    return pending, have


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

    base, series = {}, {}
    for t, keys in frames:
        if t < -REF_POSE_EPS:
            for idx, v, _i, _o in keys:
                base.setdefault(idx, v)
            continue
        tt = 0.0 if abs(t) < 1e-6 else float(t)
        for idx, v, _i, _o in keys:
            series.setdefault(idx, []).append((tt, float(v)))

    # Tambahkan constant clip curves (pose statis untuk scene)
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
        # Deduplicate identical timestamps (keep last)
        dedup = []
        for t, v in pts:
            if dedup and abs(dedup[-1][0] - t) < 1e-5:
                dedup[-1] = (t, v)
            else:
                dedup.append((t, v))
        if len(dedup) == 1:
            t0, v0 = dedup[0]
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


def atomic_write_bytes(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def atomic_save_png(path: str, img) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    img.save(tmp, format="PNG")
    os.replace(tmp, path)


def extract_model(item: dict, asset_ver: str) -> dict:
    mid = item["id"]
    base_url = f"{CDN_BASE}/{asset_ver}/aa"
    moc_raw_bundle = http_get(f"{base_url}/{item['moc_bundle']}", timeout=60)[0]
    pre_raw_bundle = http_get(f"{base_url}/{item['prefab_bundle']}", timeout=60)[0]

    # 1. Ekstrak MOC3
    env_moc = UnityPy.load(io.BytesIO(moc_raw_bundle))
    moc_bytes = None
    for obj in env_moc.objects:
        if obj.type.name == "MonoBehaviour":
            raw = obj.get_raw_data()
            idx = raw.find(b"MOC3")
            if idx >= 4:
                blen = struct.unpack_from("<i", raw, idx - 4)[0]
                if 0 < blen <= len(raw) - idx:
                    moc_bytes = raw[idx : idx + blen]
                else:
                    moc_bytes = raw[idx:]
                break
    if not moc_bytes:
        raise RuntimeError(f"MOC3 tidak ditemukan pada {item['moc_bundle']}")

    # 2. Ekstrak Texture2D + AnimationClip dari prefab
    env_pre = UnityPy.load(io.BytesIO(pre_raw_bundle))
    go_names = set()
    textures = []
    clips = []
    for obj in env_pre.objects:
        t = obj.type.name
        try:
            if t == "GameObject":
                nm = getattr(obj.read(), "m_Name", "")
                if nm:
                    go_names.add(nm)
            elif t == "Texture2D":
                d = obj.read()
                nm = str(getattr(d, "m_Name", "") or "").strip()
                if nm and nm.lower() not in TEX_SKIP:
                    img = d.image
                    if img is not None:
                        textures.append((nm, img))
            elif t == "AnimationClip":
                clips.append(obj.read())
        except Exception:
            continue

    # Prioritaskan texture_00, texture_01, ... (buang sprite efek jika ada texture_*)
    numbered_tex = [x for x in textures if re.match(r"^texture_\d+$", x[0], re.I)]
    if numbered_tex:
        textures = numbered_tex
    if not textures:
        raise RuntimeError(f"Tidak ada Texture2D pada {item['prefab_bundle']}")

    lookup = {}
    for nm in go_names:
        lookup[_crc32("Parameters/" + nm)] = ("Parameter", nm)
        lookup[_crc32("Parts/" + nm)] = ("PartOpacity", nm)

    # Prioritaskan scene* clips agar dropdown bersih; fallback semua clip jika tidak ada scene*
    scene_clips = [c for c in clips if str(getattr(c, "m_Name", "")).lower().startswith("scene")]
    chosen_clips = scene_clips if scene_clips else clips

    mdir = os.path.join(ASSETS_DIR, mid)
    os.makedirs(mdir, exist_ok=True)
    atomic_write_bytes(os.path.join(mdir, f"l2d_{mid}.moc3"), moc_bytes)

    tex_names = []
    for nm, img in sorted(textures, key=lambda x: x[0]):
        safe_nm = os.path.basename(nm).replace("/", "_")
        atomic_save_png(os.path.join(mdir, f"{safe_nm}.png"), img)
        tex_names.append(f"{safe_nm}.png")

    motions_dir = os.path.join(mdir, "motions")
    motion_count = 0
    for clip in chosen_clips:
        cname = str(getattr(clip, "m_Name", "") or "").strip()
        if not cname:
            continue
        bindings = getattr(getattr(clip, "m_ClipBindingConstant", None), "genericBindings", None) or []
        targets = [lookup.get(b.path & 0xFFFFFFFF) for b in bindings]
        motion = build_motion(clip, targets)
        if not motion:
            continue
        safe_c = re.sub(r"[^A-Za-z0-9._-]+", "_", cname)
        atomic_write_bytes(
            os.path.join(motions_dir, f"{safe_c}.motion3.json"),
            json.dumps(motion, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )
        motion_count += 1

    return {
        "id": mid,
        "moc_bundle": item["moc_bundle"],
        "prefab_bundle": item["prefab_bundle"],
        "textures": len(tex_names),
        "motions": motion_count,
    }


def cmd_self_check() -> int:
    ver = fetch_version()
    cat_hash, pairs = fetch_catalog_pairs(ver["asset_ver"])
    out = {
        "ok": True,
        "game": "dotabyss-l2d",
        "version": ver["asset_ver"],
        "client_version": ver["client_ver"],
        "catalog_hash": cat_hash,
        "expected": len(pairs),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    ver = fetch_version()
    cat_hash, pairs = fetch_catalog_pairs(ver["asset_ver"])
    state = load_state()
    pending, have = compute_pending(pairs, state, force=False)
    out = {
        "ok": True,
        "game": "dotabyss-l2d",
        "version": ver["asset_ver"],
        "client_version": ver["client_ver"],
        "current": state.get("asset_ver"),
        "changed": len(pending) > 0,
        "expected": len(pairs),
        "have": have,
        "new": len(pending),
        "pending_sample": [x["id"] for x in pending[:10]],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, limit: int, force: bool) -> int:
    ver = fetch_version()
    cat_hash, pairs = fetch_catalog_pairs(ver["asset_ver"])
    state = load_state()
    pending, have = compute_pending(pairs, state, force=force)
    state_models = dict(state.get("models") or {})

    total_expected = len(pairs)
    if limit > 0:
        pending = pending[:limit]

    log(
        f"DotAbyss X Live2D R18 v{ver['asset_ver']} ({ver['client_ver']}): "
        f"{len(pending)}/{total_expected} model untuk diunduh (sudah ada: {have})"
    )

    os.makedirs(ASSETS_DIR, exist_ok=True)
    written = 0
    total_motions = 0
    errors = []

    if pending:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(extract_model, item, ver["asset_ver"]): item for item in pending}
            for fut in concurrent.futures.as_completed(futs):
                item = futs[fut]
                done += 1
                try:
                    res = fut.result()
                    state_models[res["id"]] = {
                        "moc_bundle": res["moc_bundle"],
                        "prefab_bundle": res["prefab_bundle"],
                        "textures": res["textures"],
                        "motions": res["motions"],
                    }
                    written += 1
                    total_motions += res["motions"]
                except Exception as err:
                    errors.append(f"{item['id']}: {err}")
                if done % 15 == 0 or done == len(pending):
                    log(
                        f"  progres {done}/{len(pending)} model "
                        f"(ditulis: {written}, motion: {total_motions}, gagal: {len(errors)})"
                    )

    if limit == 0 and not errors:
        state["asset_ver"] = ver["asset_ver"]
        state["client_ver"] = ver["client_ver"]
        state["catalog_hash"] = cat_hash
    state["models"] = state_models
    save_state(state)

    out = {
        "ok": len(errors) == 0,
        "game": "dotabyss-l2d",
        "version": ver["asset_ver"],
        "client_version": ver["client_ver"],
        "expected": total_expected,
        "have": have + written,
        "written": written,
        "new": written,
        "motions": total_motions,
        "errors": errors[:20],
        "error_count": len(errors),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="DotAbyss X R18 Live2D live updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check()
    if args.check:
        return cmd_check()
    if args.apply:
        return cmd_apply(workers=args.workers, limit=args.limit, force=args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
