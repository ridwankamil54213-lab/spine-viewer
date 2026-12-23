#!/srv/venv-spine/bin/python
"""Pembaru & ekstraktor aset Spine Isekai: Slow Life (Mars-Games, com.iskslowtest.mislen).

Sumber (100% live CDN, tanpa perlu Redroid / XAPK penuh):
  1. API versi live:
       http://mislen-account-13200.mars.games/resVersion
       (fallback EU: http://mislen-account-13200-eu.mars.games/resVersion)
     Respons di-XOR dengan 0x2B bila tidak diawali `{`.
     Jika `baseversion` lama mengembalikan err 404, `version_code` terbaru
     diambil dari `manifest.json` (~2 KB) di dalam XAPK APKPure via HTTP Range.
  2. Manifest protobuf `BundleInfo_<ver>.mmc` dari `CdnUrl`
     (`http://mislen-cdn-aws.mars.games/Android`), didekripsi AES-128-CBC + PKCS7.
  3. Bundle aset `MOMC` + `UnityFS` (plain atau AES-128-CBC, Unity 2021.3.57f2):
       - Spine 4.1 PMA: `spine/{hero,wife,npc,pet}/<model>/*_{skel,atlas}_<hash>.mmc`
       - Config EN: `en/translate_v1`, `hero_v1`, `h_v1`, `wife_v1`, `w_v1`, `p_v1`
       - Portrait thumbs: `avatarimg/hero/*` (non-bg) & `avatarimg/wife/*`

Pemakaian:
  /srv/venv-spine/bin/python tools/isekaislowlife/update.py --self-check
  /srv/venv-spine/bin/python tools/isekaislowlife/update.py --check
  /srv/venv-spine/bin/python tools/isekaislowlife/update.py --apply [--workers 8] [--force] [--limit N]
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import io
import json
import os
import random
import re
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import warnings
import zipfile
from collections import defaultdict
from pathlib import Path

warnings.filterwarnings("ignore", message="No valid Unity version found")

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from PIL import Image
import UnityPy

UnityPy.config.FALLBACK_UNITY_VERSION = "2021.3.57f2"

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "assets" / "isekaislowlife"
DATA_DIR = ROOT / "data"
NAMES_FILE = DATA_DIR / "isekaislowlife-names.json"
FAMILY_FILE = DATA_DIR / "isekaislowlife-family.json"
THUMBS_DIR = ROOT / "public" / "thumbs" / "isekaislowlife"
MANIFEST_FILE = THUMBS_DIR / "_manifest.json"

CACHE_DIR = Path(os.environ.get("ISL_CACHE", "/srv/spine-assets/isekaislowlife"))
MANIFEST_CACHE_DIR = CACHE_DIR / "manifests"
CONFIG_CACHE_DIR = CACHE_DIR / "configs"
STATE_FILE = CACHE_DIR / "state.json"

RES_ENDPOINTS = (
    "http://mislen-account-13200.mars.games",
    "http://mislen-account-13200-eu.mars.games",
)
XAPK_URL = "https://d.apkpure.net/b/XAPK/com.iskslowtest.mislen?version=latest"
DEFAULT_BASE_VERSION = "8413"
DEFAULT_CDN = "http://mislen-cdn-aws.mars.games/Android"
CATEGORIES = ("hero", "wife", "npc", "pet")
# Modular crowd-NPC template whose upstream .skel references `body/l_hand_1` missing from its .atlas.
SKIP_MODELS = {"npc/npc_common_01_b"}
UA = {"User-Agent": "Mozilla/5.0"}

AES_KEY = base64.b64decode("suYgJho7RdJy5aVWoH4ncw==")
AES_IV = base64.b64decode("d3vwnW36w9X4Bpf9h2RBug==")
RES_XOR_KEY = 0x2B

RARITY_MAP = {
    "1": "N",
    "2": "R",
    "3": "SR",
    "4": "SSR",
    "5": "UR",
    "6": "UR★",
    "9": "LR",
}

CONFIG_BUNDLES = (
    "config/logic/en/translate_v1",
    "config/logic/hero_v1",
    "config/logic/h_v1",
    "config/logic/wife_v1",
    "config/logic/w_v1",
    "config/logic/p_v1",
)

HERO_RE = re.compile(r"^(?:(cutin|card|small)_)?hero_0*(\d+)(?:([cms]\d+))?$", re.I)
WIFE_RE = re.compile(r"^(?:(cutin|card|small)_)?wife_0*(\d+)(?:([cms]\d+))?$", re.I)
PET_RE = re.compile(r"^(?:(small|npc)_)?pet_0*(\d+)(a{0,2})$", re.I)
NPC_PRE_RE = re.compile(r"^(hero|wife)_0*(\d+)(?:([cms]\d+))?_pre$", re.I)

SLUG_WORDS = {
    "onepunchman": "One-Punch Man",
    "fairytail": "Fairy Tail",
    "dragonmaid": "Dragon Maid",
    "demonslayer": "Demon Slayer",
    "cloudkingdom": "Cloud Kingdom",
    "djdemoncastle": "Demon Castle",
    "gvemagicbook": "Magic Book",
    "gveresortisland": "Resort Island",
    "gveinfernorally": "Inferno Rally",
    "gvegoldenrealm": "Golden Realm",
    "gvekingarthur": "King Arthur",
    "gveveins": "Veins",
    "worldtree": "World Tree",
    "exploremap": "Explore Map",
    "wifegacha": "Family Gacha",
    "towerdefense": "Tower Defense",
    "esceremony": "Ceremony",
    "esc": "Event",
    "simgame1": "Mini-Game 1",
    "simgame2": "Mini-Game 2",
    "simgame3": "Mini-Game 3",
    "simgame4": "Mini-Game 4",
    "simgame5": "Mini-Game 5",
    "simgame6": "Mini-Game 6",
    "dungeon": "Dungeon",
    "sanrio": "Sanrio",
    "overlord": "Overlord",
    "mushoku": "Mushoku Tensei",
    "danmachi": "DanMachi",
    "tensura": "Tensura",
    "konosuba": "KonoSuba",
    "lycoreco": "Lycoris Recoil",
    "spiceandwolf": "Spice and Wolf",
    "common": "Common",
    "scene": "Scene",
    "hero": "Fellow",
    "wife": "Family",
}

_tls_lock = threading.Lock()


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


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


def http_get(url: str, timeout: int = 30, retries: int = 3) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (400, 403, 404):
                raise
        except Exception as exc:
            last_err = exc
        if attempt + 1 < retries:
            time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"Failed GET {url}: {last_err}")


def aes_decrypt(buf: bytes) -> bytes:
    return unpad(AES.new(AES_KEY, AES.MODE_CBC, AES_IV).decrypt(buf), 16)


def parse_textasset_raw(rb: bytes) -> tuple[str, bytes]:
    nlen = struct.unpack_from("<I", rb, 0)[0]
    name = rb[4 : 4 + nlen].decode("utf-8", "replace")
    off = 4 + ((nlen + 3) & ~3)
    dlen = struct.unpack_from("<I", rb, off)[0]
    return name, rb[off + 4 : off + 4 + dlen]


def load_mmc_env(raw: bytes) -> UnityPy.Environment:
    body = raw[32:] if raw[:4] == b"MOMC" else raw
    if body[:7] != b"UnityFS":
        body = aes_decrypt(body)
    if body[:7] != b"UnityFS":
        raise ValueError(f"Unexpected bundle payload header: {body[:16]!r}")
    return UnityPy.Environment(io.BytesIO(body), path="")


class RangeFile:
    """Minimal seekable HTTP Range reader for fetching XAPK manifest.json only."""

    def __init__(self, url: str, timeout: int = 8):
        self.url = url
        self.timeout = timeout
        req = urllib.request.Request(url, headers={**UA, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            cr = resp.headers.get("Content-Range", "")
            self.size = int(cr.split("/")[-1]) if "/" in cr else int(resp.headers["Content-Length"])
        self.pos = 0

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self.pos = offset
        elif whence == 1:
            self.pos += offset
        elif whence == 2:
            self.pos = self.size + offset
        return self.pos

    def tell(self) -> int:
        return self.pos

    def read(self, n: int = -1) -> bytes:
        if n == -1:
            n = self.size - self.pos
        if n <= 0 or self.pos >= self.size:
            return b""
        end = min(self.pos + n - 1, self.size - 1)
        req = urllib.request.Request(
            self.url, headers={**UA, "Range": f"bytes={self.pos}-{end}"}
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = resp.read()
        self.pos += len(data)
        return data


def fetch_apkpure_version_code(timeout: int = 8) -> str | None:
    try:
        rf = RangeFile(XAPK_URL, timeout=timeout)
        with zipfile.ZipFile(rf) as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        vc = str(manifest.get("version_code") or "").strip()
        return vc or None
    except Exception as exc:
        log(f"[isl] APKPure manifest probe skipped: {exc}")
        return None


def query_res_version(base_version: str) -> dict | None:
    rnd = random.randint(100000, 999999)
    qs = f"/resVersion?r={rnd}&baseversion={base_version}&platform=Android&uid=&isEditor=false&serverId=0&code=2"
    last_err: Exception | None = None
    for base in RES_ENDPOINTS:
        try:
            raw = http_get(base + qs, timeout=15, retries=2)
            txt = raw.decode("utf-8") if raw.startswith(b"{") else bytes(b ^ RES_XOR_KEY for b in raw).decode("utf-8")
            info = json.loads(txt)
            if info.get("err") == 404 or not info.get("version"):
                return None
            return {
                "base_version": str(base_version),
                "version": str(info["version"]),
                "cdn_url": str(info.get("CdnUrl") or DEFAULT_CDN).rstrip("/"),
                "endpoint": base,
            }
        except Exception as exc:
            last_err = exc
    if last_err:
        log(f"[isl] resVersion failed for base={base_version}: {last_err}")
    return None


def resolve_live_version(state: dict) -> dict:
    cached_bv = str(state.get("base_version") or DEFAULT_BASE_VERSION)
    info = query_res_version(cached_bv)
    if info:
        return info

    # Known baseversion retired or returned 404 -> discover latest XAPK version_code.
    apk_bv = fetch_apkpure_version_code(timeout=8)
    if apk_bv and apk_bv != cached_bv:
        info = query_res_version(apk_bv)
        if info:
            return info

    # Try DEFAULT_BASE_VERSION if cached_bv differed.
    if cached_bv != DEFAULT_BASE_VERSION:
        info = query_res_version(DEFAULT_BASE_VERSION)
        if info:
            return info

    raise RuntimeError(f"Could not resolve live version (cached_bv={cached_bv}, apk_bv={apk_bv})")


def read_varint(b: bytes, i: int) -> tuple[int, int]:
    val = shift = 0
    while True:
        c = b[i]
        i += 1
        val |= (c & 0x7F) << shift
        if not (c & 0x80):
            return val, i
        shift += 7


def parse_proto_msg(b: bytes) -> dict[int, list]:
    i, n = 0, len(b)
    fields: dict[int, list] = {}
    while i < n:
        tag, i = read_varint(b, i)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = read_varint(b, i)
        elif wt == 2:
            ln, i = read_varint(b, i)
            v = b[i : i + ln]
            i += ln
        elif wt == 5:
            v = struct.unpack_from("<I", b, i)[0]
            i += 4
        elif wt == 1:
            v = struct.unpack_from("<Q", b, i)[0]
            i += 8
        else:
            raise ValueError(f"Unsupported protobuf wire type {wt} at offset {i}")
        fields.setdefault(fn, []).append(v)
    return fields


def parse_bundle_info(pb_bytes: bytes) -> dict[str, dict]:
    top = parse_proto_msg(pb_bytes)
    bundles: dict[str, dict] = {}
    for raw_e in top.get(1, []):
        ef = parse_proto_msg(raw_e)
        name = ef.get(1, [b""])[0].decode("utf-8", "ignore")
        if not name:
            continue
        bundles[name] = {
            "fmt": ef.get(2, [0])[0],
            "sz": ef.get(3, [0])[0],
            "hash": ef.get(4, [b""])[0].hex(),
        }
    return bundles


def load_bundle_info(cdn_url: str, version: str) -> dict[str, dict]:
    pb_path = MANIFEST_CACHE_DIR / f"BundleInfo_{version}.pb"
    if pb_path.exists() and pb_path.stat().st_size > 10000:
        pb_bytes = pb_path.read_bytes()
    else:
        url = f"{cdn_url}/BundleInfo_{version}.mmc"
        log(f"[isl] downloading manifest {url}")
        enc = http_get(url, timeout=60, retries=3)
        pb_bytes = aes_decrypt(enc)
        save_bytes_atomic(pb_path, pb_bytes)
    return parse_bundle_info(pb_bytes)


def collect_target_models(bundles: dict[str, dict]) -> dict[str, list[tuple[str, dict]]]:
    """Return complete spine/{hero,wife,npc,pet}/<model> entries having both _skel and _atlas."""
    grouped: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for bname, info in bundles.items():
        if not bname.startswith("spine/"):
            continue
        parts = bname.split("/")
        if len(parts) < 4:
            continue
        cat, model = parts[1], parts[2]
        if cat not in CATEGORIES:
            continue
        grouped[f"{cat}/{model}"].append((bname, info))

    targets: dict[str, list[tuple[str, dict]]] = {}
    for key, items in sorted(grouped.items()):
        if key in SKIP_MODELS:
            continue
        has_skel = any(nm.endswith("_skel") for nm, _ in items)
        has_atlas = any(nm.endswith("_atlas") for nm, _ in items)
        if has_skel and has_atlas:
            targets[key] = sorted(items, key=lambda x: x[0])
    return targets


def model_sig(items: list[tuple[str, dict]]) -> str:
    return "|".join(f"{nm}:{info['hash']}" for nm, info in sorted(items, key=lambda x: x[0]))


def is_valid_model_dir(mdir: Path) -> bool:
    if not mdir.is_dir():
        return False
    has_skel = has_atlas = has_png = False
    try:
        for entry in os.scandir(mdir):
            if not entry.is_file() or entry.stat().st_size == 0:
                continue
            low = entry.name.lower()
            if low.endswith((".skel", ".json")):
                has_skel = True
            elif low.endswith(".atlas"):
                has_atlas = True
            elif low.endswith(".png"):
                has_png = True
            if has_skel and has_atlas and has_png:
                return True
    except OSError:
        return False
    return False


def plan_model_changes(
    targets: dict[str, list[tuple[str, dict]]],
    state: dict,
    force: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    known = state.get("models") or {}
    new_keys: list[str] = []
    upd_keys: list[str] = []
    unchanged_keys: list[str] = []

    for key, items in targets.items():
        cat, model = key.split("/", 1)
        mdir = OUT_DIR / cat / model
        sig = model_sig(items)
        valid = is_valid_model_dir(mdir)
        if force:
            if valid:
                upd_keys.append(key)
            else:
                new_keys.append(key)
        elif not valid:
            new_keys.append(key)
        elif key in known and known[key] != sig:
            upd_keys.append(key)
        else:
            unchanged_keys.append(key)
    return new_keys, upd_keys, unchanged_keys


def collect_avatar_bundles(bundles: dict[str, dict]) -> dict[str, tuple[str, dict]]:
    """Collect non-bg character portraits under avatarimg/hero/ and avatarimg/wife/."""
    avatars: dict[str, tuple[str, dict]] = {}
    for bname, info in sorted(bundles.items()):
        if not (bname.startswith("avatarimg/hero/") or bname.startswith("avatarimg/wife/")):
            continue
        if "/bg/" in bname:
            continue
        stem = bname.split("/")[-1].lower()
        avatars[stem] = (bname, info)
    return avatars


def plan_pending_thumbs(avatars: dict[str, tuple[str, dict]], state: dict, force: bool = False) -> list[str]:
    known = state.get("thumbs") or {}
    pending: list[str] = []
    for stem, (_bname, info) in avatars.items():
        out_path = THUMBS_DIR / f"{stem}.webp"
        if force or not out_path.exists() or out_path.stat().st_size == 0 or known.get(stem) != info["hash"]:
            pending.append(stem)
    return pending


def parse_atlas_pages(atlas_bytes: bytes) -> list[str]:
    lines = [ln.strip() for ln in atlas_bytes.decode("utf-8", "ignore").splitlines()]
    pages: list[str] = []
    non_empty = [ln for ln in lines if ln]
    for i, ln in enumerate(non_empty):
        if ln.lower().endswith(".png") and i + 1 < len(non_empty) and non_empty[i + 1].lower().startswith("size:"):
            pages.append(os.path.basename(ln))
    return pages


def extract_model(cdn_url: str, key: str, items: list[tuple[str, dict]]) -> tuple[str, str, str | None]:
    cat, model = key.split("/", 1)
    mdir = OUT_DIR / cat / model
    skels: dict[str, tuple[str, bytes]] = {}
    atlases: dict[str, tuple[str, bytes]] = {}
    textures: dict[str, tuple[str, object]] = {}

    try:
        for bname, info in items:
            url = f"{cdn_url}/{bname}_{info['hash']}.mmc"
            raw = http_get(url, timeout=60, retries=3)
            env = load_mmc_env(raw)
            for obj in env.objects:
                tname = obj.type.name
                if tname == "TextAsset":
                    tn, payload = parse_textasset_raw(obj.get_raw_data())
                    low = tn.lower()
                    if low.endswith(".skel"):
                        stem = tn[:-5].lower()
                        skels[stem] = (tn, payload)
                    elif low.endswith(".atlas"):
                        stem = tn[:-6].lower()
                        atlases[stem] = (tn, payload)
                elif tname == "Texture2D":
                    data = obj.read()
                    tex_name = str(getattr(data, "m_Name", "") or "").strip()
                    if tex_name:
                        textures[f"{tex_name}.png".lower()] = (f"{tex_name}.png", data)

        # Match .skel/.atlas pairs by stem and keep only pairs whose atlas PNG pages exist.
        valid_pairs: list[tuple[str, bytes, str, bytes, list[str]]] = []
        for stem, (skel_name, skel_bytes) in skels.items():
            if stem not in atlases:
                continue
            atlas_name, atlas_bytes = atlases[stem]
            pages = parse_atlas_pages(atlas_bytes)
            if not pages:
                continue
            if all(p.lower() in textures for p in pages):
                valid_pairs.append((skel_name, skel_bytes, atlas_name, atlas_bytes, pages))

        if not valid_pairs:
            return key, model_sig(items), f"No complete skel+atlas+png pair (skels={list(skels)}, atlases={list(atlases)}, texs={len(textures)})"

        # Prefer the pair matching the model folder name if multiple valid pairs exist.
        preferred = [p for p in valid_pairs if p[0][:-5].lower() == model.lower()]
        chosen = preferred if preferred else valid_pairs

        mdir.mkdir(parents=True, exist_ok=True)
        written_pngs: set[str] = set()
        for skel_name, skel_bytes, atlas_name, atlas_bytes, pages in chosen:
            save_bytes_atomic(mdir / skel_name, skel_bytes)
            save_bytes_atomic(mdir / atlas_name, atlas_bytes)
            for page in pages:
                pkey = page.lower()
                if pkey in written_pngs:
                    continue
                _orig_name, tex_data = textures[pkey]
                img = tex_data.image
                try:
                    tmp = mdir / f".{page}.{os.getpid()}.{threading.get_ident()}.tmp"
                    img.save(tmp, format="PNG", compress_level=1)
                    os.replace(tmp, mdir / page)
                    written_pngs.add(pkey)
                finally:
                    img.close()

        return key, model_sig(items), None
    except Exception as exc:
        return key, model_sig(items), str(exc)


def fetch_config_texts(cdn_url: str, bundles: dict[str, dict], bname: str) -> dict[str, bytes]:
    info = bundles.get(bname)
    if not info:
        raise KeyError(f"Missing config bundle {bname} in manifest")
    safe_name = bname.replace("/", "__")
    cache_path = CONFIG_CACHE_DIR / f"{safe_name}_{info['hash']}.mmc"
    if cache_path.exists() and cache_path.stat().st_size > 0:
        raw = cache_path.read_bytes()
    else:
        url = f"{cdn_url}/{bname}_{info['hash']}.mmc"
        raw = http_get(url, timeout=60, retries=3)
        save_bytes_atomic(cache_path, raw)
    env = load_mmc_env(raw)
    out: dict[str, bytes] = {}
    for obj in env.objects:
        if obj.type.name == "TextAsset":
            tn, payload = parse_textasset_raw(obj.get_raw_data())
            out[tn] = payload
    return out


def humanize_npc_slug(leaf: str) -> str:
    raw = re.sub(r"^npc_", "", leaf, flags=re.I)
    tokens = [t for t in raw.split("_") if t]
    out: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in SLUG_WORDS:
            out.append(SLUG_WORDS[low])
        elif tok.isdigit():
            out.append(tok)
        elif len(tok) == 1 and tok.isalpha():
            out.append(tok.upper())
        else:
            out.append(tok.capitalize())
    label = " ".join(out).strip()
    if not label:
        return f"NPC {leaf}"
    return f"NPC {label}" if not any(w in label for w in ("NPC", "Fellow", "Family")) else label


def build_metadata(cdn_url: str, bundles: dict[str, dict]) -> tuple[int, int]:
    log("[isl] fetching & parsing EN config tables...")
    tr_txts = fetch_config_texts(cdn_url, bundles, "config/logic/en/translate_v1")
    en_rows = json.loads(next(iter(tr_txts.values())).decode("utf-8")).get("translate", [])
    tr = {row["id"]: str(row.get("en") or "").strip() for row in en_rows if "id" in row}

    hero_rows = json.loads(fetch_config_texts(cdn_url, bundles, "config/logic/hero_v1")["Hero"].decode("utf-8")).get("Hero", [])
    h_txts = fetch_config_texts(cdn_url, bundles, "config/logic/h_v1")
    hc_rows = json.loads(h_txts["HeroClothes"].decode("utf-8")).get("HeroClothes", []) if "HeroClothes" in h_txts else []

    wife_rows = json.loads(fetch_config_texts(cdn_url, bundles, "config/logic/wife_v1")["Wife"].decode("utf-8")).get("Wife", [])
    w_txts = fetch_config_texts(cdn_url, bundles, "config/logic/w_v1")
    wc_rows = json.loads(w_txts["WifeClothes"].decode("utf-8")).get("WifeClothes", []) if "WifeClothes" in w_txts else []

    p_txts = fetch_config_texts(cdn_url, bundles, "config/logic/p_v1")
    pet_rows = json.loads(p_txts["Pet"].decode("utf-8")).get("Pet", []) if "Pet" in p_txts else []

    hero_by_id = {str(r["_id"]): r for r in hero_rows if "_id" in r}
    wife_by_id = {str(r["_id"]): r for r in wife_rows if "_id" in r}
    pet_by_id = {str(r["_id"]): r for r in pet_rows if "_id" in r}

    hero_skin_by_spine: dict[str, tuple[str, str]] = {}
    for hc in hc_rows:
        cid = str(hc.get("_id") or "")
        sp = str(hc.get("spine") or "").lower()
        cname = tr.get(f"HeroClothes:name:{cid}") or tr.get(f"WifeClothes:name:{cid}") or cid
        if sp:
            hero_skin_by_spine[sp] = (str(hc.get("heroId") or ""), cname)

    wife_skin_by_spine: dict[str, tuple[str, str]] = {}
    for wc in wc_rows:
        cid = str(wc.get("_id") or "")
        sp = str(wc.get("spine") or "").lower()
        cname = tr.get(f"WifeClothes:name:{cid}") or tr.get(f"HeroClothes:name:{cid}") or cid
        if sp:
            wife_skin_by_spine[sp] = (str(wc.get("wifeId") or ""), cname)

    def resolve_char(kind: str, num: str, suffix: str | None) -> tuple[str, str | None, str | None]:
        if kind == "hero":
            row = hero_by_id.get(num)
            char_name = tr.get(f"Hero:name:{num}") or f"Hero {num}"
            rarity = RARITY_MAP.get(str(row.get("rarity") if row else ""), None)
            skin = None
            if suffix:
                low_sp = f"hero_{num}{suffix}".lower()
                if low_sp in hero_skin_by_spine:
                    skin = hero_skin_by_spine[low_sp][1]
                else:
                    # Also match zero-padded spines like Hero_01C1
                    pad_sp = f"hero_{num.zfill(2)}{suffix}".lower()
                    if pad_sp in hero_skin_by_spine:
                        skin = hero_skin_by_spine[pad_sp][1]
                    elif suffix.lower().startswith("c"):
                        skin = tr.get(f"HeroClothes:name:H{num}{suffix.upper()}") or f"Outfit {suffix.upper()}"
                    elif suffix.lower().startswith("m"):
                        skin = f"Form {suffix.upper()}"
                    elif suffix.lower().startswith("s"):
                        skin = f"Form {suffix.upper()}"
            return char_name, skin, rarity

        row = wife_by_id.get(num)
        char_name = tr.get(f"Wife:name:{num}") or f"Wife {num}"
        rarity = RARITY_MAP.get(str(row.get("rarity") if row else ""), None)
        skin = None
        if suffix:
            low_sp = f"wife_{num}{suffix}".lower()
            if low_sp in wife_skin_by_spine:
                skin = wife_skin_by_spine[low_sp][1]
            else:
                pad_sp = f"wife_{num.zfill(2)}{suffix}".lower()
                if pad_sp in wife_skin_by_spine:
                    skin = wife_skin_by_spine[pad_sp][1]
                elif suffix.lower().startswith("c"):
                    skin = tr.get(f"WifeClothes:name:W{num}{suffix.upper()}") or f"Outfit {suffix.upper()}"
                elif suffix.lower().startswith("m"):
                    skin = f"Form {suffix.upper()}"
                elif suffix.lower().startswith("s"):
                    skin = f"Form {suffix.upper()}"
        return char_name, skin, rarity

    names: dict[str, dict] = {}
    fam_groups: dict[tuple[str, str], list[tuple[int, str, str, str]]] = defaultdict(list)

    for cat in CATEGORIES:
        cdir = OUT_DIR / cat
        if not cdir.is_dir():
            continue
        for entry in sorted(cdir.iterdir()):
            if not entry.is_dir():
                continue
            leaf = entry.name
            full_id = f"isekaislowlife/{cat}/{leaf}"

            if cat in ("hero", "wife"):
                rx = HERO_RE if cat == "hero" else WIFE_RE
                m = rx.match(leaf)
                if m:
                    prefix = (m.group(1) or "").lower()
                    num = m.group(2)
                    suffix = m.group(3)
                    char_name, skin, rarity = resolve_char(cat, num, suffix)
                    kind_label = "Fellow" if cat == "hero" else "Family"

                    if prefix == "":
                        if not suffix:
                            disp = char_name
                            fam_label = "Base"
                            order = 0
                        else:
                            disp = f"{char_name} · {skin}"
                            fam_label = skin or suffix.upper()
                            order = 1
                    elif prefix == "cutin":
                        if skin:
                            disp = f"{char_name} · {skin} (Cut-In)"
                            fam_label = f"{skin} (Cut-In)"
                        else:
                            disp = f"{char_name} · Cut-In"
                            fam_label = "Cut-In"
                        order = 2
                    elif prefix == "card":
                        if skin:
                            disp = f"{char_name} · {skin} (Card)"
                            fam_label = f"{skin} (Card)"
                        else:
                            disp = f"{char_name} · Card"
                            fam_label = "Card"
                        order = 3
                    else:  # small
                        if skin:
                            disp = f"{char_name} · {skin} (Chibi)"
                            fam_label = f"{skin} (Chibi)"
                        else:
                            disp = f"{char_name} · Chibi"
                            fam_label = "Chibi"
                        order = 4

                    names[leaf] = {
                        "name": disp,
                        "character": char_name,
                        "skin": skin,
                        "rarity": rarity,
                        "type": kind_label,
                        "source": "isekaislowlife",
                    }
                    fam_groups[(cat, num)].append((order, leaf, full_id, fam_label))
                else:
                    names[leaf] = {
                        "name": leaf.replace("_", " ").title(),
                        "character": leaf,
                        "skin": None,
                        "rarity": None,
                        "type": "Fellow" if cat == "hero" else "Family",
                        "source": "isekaislowlife",
                    }

            elif cat == "pet":
                m = PET_RE.match(leaf)
                if m:
                    prefix = (m.group(1) or "").lower()
                    num = m.group(2)
                    awake = (m.group(3) or "").lower()
                    if prefix == "npc":
                        disp = f"NPC Pet {num}"
                        names[leaf] = {
                            "name": disp,
                            "character": disp,
                            "skin": None,
                            "rarity": None,
                            "type": "Familiar",
                            "source": "isekaislowlife",
                        }
                    else:
                        row = pet_by_id.get(num)
                        char_name = tr.get(f"Pet:name:{num}") or f"Familiar {num}"
                        grade = str(row.get("grade") if row else "")
                        rarity = RARITY_MAP.get(grade, None)
                        tags: list[str] = []
                        if awake == "a":
                            tags.append("Awakened")
                        elif awake == "aa":
                            tags.append("Awakened+")
                        if prefix == "small":
                            tags.append("Chibi")
                        skin = " · ".join(tags) if tags else None
                        disp = f"{char_name} · {skin}" if skin else char_name
                        fam_label = skin if skin else "Base"
                        order = (0 if prefix == "" else 10) + len(awake)
                        names[leaf] = {
                            "name": disp,
                            "character": char_name,
                            "skin": skin,
                            "rarity": rarity,
                            "type": "Familiar",
                            "source": "isekaislowlife",
                        }
                        fam_groups[("pet", num)].append((order, leaf, full_id, fam_label))
                else:
                    names[leaf] = {
                        "name": leaf.replace("_", " ").title(),
                        "character": leaf,
                        "skin": None,
                        "rarity": None,
                        "type": "Familiar",
                        "source": "isekaislowlife",
                    }

            else:  # npc
                mp = NPC_PRE_RE.match(leaf)
                if mp:
                    kind, num, suffix = mp.group(1).lower(), mp.group(2), mp.group(3)
                    char_name, skin, rarity = resolve_char(kind, num, suffix)
                    disp = f"{char_name} · {skin} (Preview)" if skin else f"{char_name} (Preview)"
                    names[leaf] = {
                        "name": disp,
                        "character": char_name,
                        "skin": f"{skin} (Preview)" if skin else "Preview",
                        "rarity": rarity,
                        "type": "NPC",
                        "source": "isekaislowlife",
                    }
                else:
                    disp = humanize_npc_slug(leaf)
                    names[leaf] = {
                        "name": disp,
                        "character": disp,
                        "skin": None,
                        "rarity": None,
                        "type": "NPC",
                        "source": "isekaislowlife",
                    }

    families: list[dict] = []
    for (cat, num), members_raw in sorted(fam_groups.items()):
        if len(members_raw) < 2:
            continue
        members_raw.sort(key=lambda x: (x[0], x[1]))
        if cat == "hero":
            row = hero_by_id.get(num)
            pref_leaf = str(row.get("image") or "").lower() if row else ""
            fam_name = tr.get(f"Hero:name:{num}") or f"Hero {num}"
        elif cat == "wife":
            row = wife_by_id.get(num)
            pref_leaf = str(row.get("avatar") or "").lower() if row else ""
            fam_name = tr.get(f"Wife:name:{num}") or f"Wife {num}"
        else:
            pref_leaf = f"pet_{num}".lower()
            fam_name = tr.get(f"Pet:name:{num}") or f"Familiar {num}"

        pref_id = f"isekaislowlife/{cat}/{pref_leaf}" if pref_leaf else ""
        root_id = pref_id if any(x[2] == pref_id for x in members_raw) else members_raw[0][2]
        families.append({
            "name": fam_name,
            "root": root_id,
            "members": [{"id": fid, "label": flbl} for _o, _l, fid, flbl in members_raw],
        })

    save_json(NAMES_FILE, names, indent=2)
    save_json(FAMILY_FILE, {"families": families}, indent=2)
    return len(names), len(families)


def build_portrait_thumb(cdn_url: str, stem: str, bname: str, info: dict) -> tuple[str, str, str | None]:
    img = None
    cropped = None
    sliced = None
    canvas = None
    resized = None
    try:
        raw = http_get(f"{cdn_url}/{bname}_{info['hash']}.mmc", timeout=60, retries=3)
        env = load_mmc_env(raw)
        tex_obj = None
        for obj in env.objects:
            if obj.type.name == "Texture2D":
                tex_obj = obj.read()
                break
        if tex_obj is None:
            return stem, info["hash"], "No Texture2D in avatarimg bundle"

        img = tex_obj.image.convert("RGBA")
        bbox = img.getbbox()
        cropped = img.crop(bbox) if bbox else img.copy()
        bw, bh = cropped.size
        top_h = min(bh, max(1, int(bw * 1.15)))
        sliced = cropped.crop((0, 0, bw, top_h))
        side = max(bw, top_h)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        paste_x = (side - bw) // 2
        canvas.paste(sliced, (paste_x, 0))
        resized = canvas.resize((256, 256), Image.Resampling.LANCZOS)

        THUMBS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = THUMBS_DIR / f"{stem}.webp"
        tmp = THUMBS_DIR / f".{stem}.{os.getpid()}.{threading.get_ident()}.tmp"
        resized.save(tmp, format="WEBP", quality=85)
        os.replace(tmp, out_path)
        return stem, info["hash"], None
    except Exception as exc:
        return stem, info["hash"], str(exc)
    finally:
        for im in (resized, canvas, sliced, cropped, img):
            if im is not None:
                try:
                    im.close()
                except Exception:
                    pass


def sync_thumbs(
    cdn_url: str,
    avatars: dict[str, tuple[str, dict]],
    state: dict,
    workers: int = 8,
    force: bool = False,
) -> tuple[int, int, int]:
    pending = plan_pending_thumbs(avatars, state, force=force)
    known = state.setdefault("thumbs", {})
    ok_dl = 0
    failed = 0
    if pending:
        log(f"[isl] syncing {len(pending)} portrait thumbs...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [
                ex.submit(build_portrait_thumb, cdn_url, stem, avatars[stem][0], avatars[stem][1])
                for stem in pending
            ]
            for idx, fut in enumerate(concurrent.futures.as_completed(futs), 1):
                stem, h, err = fut.result()
                if err:
                    failed += 1
                    log(f"  [thumb FAIL] {stem}: {err}")
                else:
                    known[stem] = h
                    ok_dl += 1
                if idx % 100 == 0 or idx == len(pending):
                    log(f"  [thumbs] {idx}/{len(pending)} (ok={ok_dl}, fail={failed})")

    # Build _manifest.json with bare *.webp filenames (zero '/').
    avail = {p.stem.lower(): p.name for p in THUMBS_DIR.glob("*.webp")} if THUMBS_DIR.is_dir() else {}
    manifest: dict[str, str] = {}

    def lookup_thumb(bare: str) -> str | None:
        if bare in avail:
            return avail[bare]
        base = re.sub(r"[cms]\d+$", "", bare)
        if base in avail:
            return avail[base]
        return None

    for cat in ("hero", "wife", "npc"):
        cdir = OUT_DIR / cat
        if not cdir.is_dir():
            continue
        for entry in sorted(cdir.iterdir()):
            if not entry.is_dir():
                continue
            leaf = entry.name
            low = leaf.lower()
            chosen: str | None = None
            if cat in ("hero", "wife"):
                bare = re.sub(r"^(?:cutin|card|small)_", "", low)
                chosen = lookup_thumb(bare)
            elif cat == "npc" and low.endswith("_pre") and (low.startswith("hero_") or low.startswith("wife_")):
                bare = low[:-4]
                chosen = lookup_thumb(bare)
            if chosen:
                assert "/" not in chosen, f"Invalid manifest value: {chosen}"
                manifest[f"isekaislowlife/{cat}/{leaf}"] = chosen

    save_json(MANIFEST_FILE, manifest, indent=2)
    return ok_dl, failed, len(manifest)


def cmd_self_check() -> int:
    state = load_json(STATE_FILE, {}) or {}
    info = resolve_live_version(state)
    bundles = load_bundle_info(info["cdn_url"], info["version"])
    targets = collect_target_models(bundles)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    probe = OUT_DIR / ".write_probe"
    probe.write_text("ok", encoding="utf-8")
    probe.unlink(missing_ok=True)
    out = {
        "ok": True,
        "version": info["version"],
        "base_version": info["base_version"],
        "cdn": info["cdn_url"],
        "bundles": len(bundles),
        "models": len(targets),
        "unitypy": UnityPy.__version__,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_check() -> int:
    state = load_json(STATE_FILE, {}) or {}
    info = resolve_live_version(state)
    bundles = load_bundle_info(info["cdn_url"], info["version"])
    targets = collect_target_models(bundles)
    avatars = collect_avatar_bundles(bundles)
    new_keys, upd_keys, unchanged_keys = plan_model_changes(targets, state, force=False)
    pending_thumbs = plan_pending_thumbs(avatars, state, force=False)
    new_ids = [f"isekaislowlife/{k}" for k in new_keys]
    out = {
        "game": "isekaislowlife",
        "version": info["version"],
        "base_version": info["base_version"],
        "cdn": info["cdn_url"],
        "changed": bool(new_keys or upd_keys),
        "new": len(new_keys),
        "updated": len(upd_keys),
        "total": len(targets),
        "on_disk": len(unchanged_keys) + len(upd_keys),
        "pending_thumbs": len(pending_thumbs),
        "new_models": [k.split("/", 1)[1] for k in new_keys[:50]],
        "new_ids": new_ids[:50],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_apply(workers: int, force: bool, limit: int | None) -> int:
    state = load_json(STATE_FILE, {}) or {}
    info = resolve_live_version(state)
    cdn_url = info["cdn_url"]
    version = info["version"]
    bundles = load_bundle_info(cdn_url, version)
    targets = collect_target_models(bundles)
    avatars = collect_avatar_bundles(bundles)

    new_keys, upd_keys, unchanged_keys = plan_model_changes(targets, state, force=force)
    todo = new_keys + upd_keys
    if limit is not None:
        todo = todo[:limit]

    log(f"[isl] v{version} (base {info['base_version']}): total={len(targets)} new={len(new_keys)} upd={len(upd_keys)} unchanged={len(unchanged_keys)} todo={len(todo)}")

    models_state = state.setdefault("models", {})
    applied_ids: list[str] = []
    failed: list[dict] = []

    if todo:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(extract_model, cdn_url, key, targets[key]) for key in todo]
            for idx, fut in enumerate(concurrent.futures.as_completed(futs), 1):
                key, sig, err = fut.result()
                if err:
                    failed.append({"id": f"isekaislowlife/{key}", "error": err})
                    log(f"  [FAIL] {key}: {err}")
                else:
                    models_state[key] = sig
                    applied_ids.append(f"isekaislowlife/{key}")
                if idx % 20 == 0 or idx == len(todo):
                    log(f"  [models] {idx}/{len(todo)} (ok={len(applied_ids)}, fail={len(failed)})")

    if limit is None:
        for skip_key in SKIP_MODELS:
            models_state.pop(skip_key, None)
        for key in unchanged_keys:
            models_state[key] = model_sig(targets[key])
        state["base_version"] = info["base_version"]
        state["version"] = version
        state["cdn_url"] = cdn_url
        state["updated_at"] = int(time.time())

        names_count, fam_count = build_metadata(cdn_url, bundles)
        thumbs_dl, thumbs_fail, manifest_count = sync_thumbs(cdn_url, avatars, state, workers=workers, force=force)
        save_json(STATE_FILE, state, indent=2)
    else:
        save_json(STATE_FILE, state, indent=2)
        names_count = fam_count = thumbs_dl = thumbs_fail = manifest_count = 0

    new_set = set(new_keys)
    new_applied = [fid for fid in applied_ids if fid.split("/", 1)[1] in new_set]
    out = {
        "game": "isekaislowlife",
        "version": version,
        "base_version": info["base_version"],
        "changed": bool(applied_ids or thumbs_dl),
        "applied": len(applied_ids),
        "failed": len(failed),
        "failed_items": failed[:20],
        "new_ids": new_applied,
        "new_models": [fid.split("/")[-1] for fid in new_applied],
        "total": len(targets),
        "names": names_count,
        "families": fam_count,
        "thumbs_downloaded": thumbs_dl,
        "thumbs_failed": thumbs_fail,
        "thumbs": manifest_count,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not failed and not thumbs_fail else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Isekai: Slow Life live CDN updater")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--self-check", action="store_true")
    grp.add_argument("--check", action="store_true")
    grp.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check()
    if args.check:
        return cmd_check()
    return cmd_apply(workers=max(1, args.workers), force=args.force, limit=args.limit)


if __name__ == "__main__":
    raise SystemExit(main())
