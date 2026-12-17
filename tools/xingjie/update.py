#!/srv/venv-spine/bin/python
"""Pembaru Live 性界大战 (Xingjie Dazhan / xingjie) — Cocos Creator 2.x H5.

Sumber resmi LIVE (https://h5.spj2web.com/):
  1. GET /                     -> baca nama dynamic `src/settings.<hash>.js`, ETag, Last-Modified.
  2. GET /src/assets/plugin_conf.js -> baca `encriptSign` & `encriptKey` dinamis (tiap build berubah).
  3. GET /src/settings.<hash>.js    -> parse `window._CCSettings` via Node untuk daftar
                                       `sp.SkeletonData`, `cc.Texture2D`, `data.pack`, dan `md5AssetsMap`.
  4. GET /res/import/<xx>/<uuid>.<md5>.json       -> SkeletonData self-contained (`_skeletonJson`, `_atlasText`, `textures`).
  5. GET /res/raw-assets/<xx>/<uuid>.<md5>.png    -> didekode dari wrapper `"assets-encrypt-2022" + sign + b64`.
  6. GET /res/raw-assets/<xx>/<uuid>.<md5>.pack   -> ZIP JSON tabel (`Heros`, `HeroSkins`, `HeroInteractorss`,
                                                     `InteractionShapes`, `HistoryDatas`, `HistoryLists`, `I18ns`)
                                                     -> nama resmi, family varian, dan thumbnail potret `heroCard`/`head`.

Model APK-only yang sudah ada di assets/xingjie/ (`apk_*`) dipertahankan sebagai `disk_only`.

Pemakaian:
  /srv/venv-spine/bin/python tools/xingjie/update.py --self-check
  /srv/venv-spine/bin/python tools/xingjie/update.py --check
  /srv/venv-spine/bin/python tools/xingjie/update.py --apply --workers 12
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import io
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter, defaultdict

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.environ.get("XJ_OUT", os.path.join(ROOT, "assets", "xingjie"))
DATA = os.path.join(ROOT, "data")
NAMES_FILE = os.path.join(DATA, "xingjie-names.json")
FAMILY_FILE = os.path.join(DATA, "xingjie-family.json")
THUMBS = os.environ.get("XJ_THUMBS", os.path.join(ROOT, "public", "thumbs", "xingjie"))
MANIFEST_FILE = os.path.join(THUMBS, "_manifest.json")
CACHE = os.environ.get("XJ_CACHE", "/srv/spine-assets/xingjie")
STATE_FILE = os.path.join(CACHE, "state.json")
SETTINGS_CACHE = os.path.join(CACHE, "settings.js")
MAP_CACHE = os.path.join(CACHE, "map.json")

BASE_URL = os.environ.get("XJ_BASE_URL", "https://h5.spj2web.com").rstrip("/")
DOMAINS_URL = "https://spj2-domains.s3.ap-east-1.amazonaws.com/domains.json"
HEAD_FLAG = b"assets-encrypt-2022"
UA = {"User-Agent": "Mozilla/5.0"}

_B64_UUID = {
    c: i
    for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")
}

_UNVERIFIED_CTX = ssl.create_default_context()
_UNVERIFIED_CTX.check_hostname = False
_UNVERIFIED_CTX.verify_mode = ssl.CERT_NONE


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def load_json_file(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json_file(path: str, data: object, indent: int | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def save_bytes_atomic(path: str, raw: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, path)


def save_text_atomic(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def http_get_response(url: str, timeout: int = 35) -> tuple[bytes, dict[str, str]]:
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=UA)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    hdrs = {k.lower(): v for k, v in resp.headers.items()}
                    return resp.read(), hdrs
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, ssl.SSLCertVerificationError):
                    with urllib.request.urlopen(req, timeout=timeout, context=_UNVERIFIED_CTX) as resp:
                        hdrs = {k.lower(): v for k, v in resp.headers.items()}
                        return resp.read(), hdrs
                raise
        except ssl.SSLCertVerificationError:
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=timeout, context=_UNVERIFIED_CTX) as resp:
                    hdrs = {k.lower(): v for k, v in resp.headers.items()}
                    return resp.read(), hdrs
            except Exception as exc:  # noqa: BLE001
                last_err = exc
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise
            last_err = exc
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} gagal: {last_err}")


def http_get(url: str, timeout: int = 35) -> bytes:
    raw, _ = http_get_response(url, timeout=timeout)
    return raw


def fetch_index_meta(base_url: str) -> dict:
    """Ambil index.html untuk mengekstrak src/settings.<hash>.js dan metadata cache."""
    candidates = [base_url]
    last_err: Exception | None = None

    def try_fetch(burl: str) -> dict:
        raw, hdrs = http_get_response(f"{burl}/", timeout=25)
        html = raw.decode("utf-8", "replace")
        m = re.search(r"src/(settings\.([0-9a-f]+)\.js)", html)
        if not m:
            raise RuntimeError(f"src/settings.<hash>.js tidak ditemukan di {burl}/")
        return {
            "base_url": burl,
            "settings_file": m.group(1),
            "settings_hash": m.group(2),
            "etag": hdrs.get("etag") or "",
            "last_modified": hdrs.get("last-modified") or "",
        }

    for burl in candidates:
        try:
            return try_fetch(burl)
        except Exception as exc:  # noqa: BLE001
            last_err = exc

    # Fallback resmi lewat spj2-domains hanya jika BASE_URL gagal
    try:
        dom_raw = http_get(DOMAINS_URL, timeout=15)
        domains = json.loads(dom_raw.decode("utf-8", "replace"))
        if isinstance(domains, list):
            for d in domains:
                if not isinstance(d, str) or not d.strip():
                    continue
                cand = f"https://h5.{d.strip()}".rstrip("/")
                if cand == base_url:
                    continue
                try:
                    return try_fetch(cand)
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
    except Exception:
        pass

    raise RuntimeError(f"Gagal membaca index.html dari {base_url}: {last_err}")


def fetch_plugin_conf(base_url: str) -> tuple[str, str]:
    raw = http_get(f"{base_url}/src/assets/plugin_conf.js", timeout=20)
    txt = raw.decode("utf-8", "replace")
    m_sign = re.search(r'encriptSign\s*:\s*["\']([^"\']+)["\']', txt)
    m_key = re.search(r'encriptKey\s*:\s*["\']([^"\']+)["\']', txt)
    if not m_sign:
        raise RuntimeError("encriptSign tidak ditemukan di src/assets/plugin_conf.js")
    sign = m_sign.group(1)
    key = m_key.group(1) if m_key else ""
    return sign, key


def decode_asset(raw: bytes, sign: str) -> bytes:
    hdr = HEAD_FLAG + sign.encode("utf-8")
    if not raw.startswith(hdr):
        return raw
    p = raw[len(hdr) :]
    i = p.find(b"=")
    body = p[: i + 1] if i >= 0 else p
    return base64.b64decode(body + b"=" * ((-len(body)) % 4))


def decode_uuid(u: str | None) -> str:
    if not u or len(u) != 22:
        return u or ""
    o = u[0] + u[1]
    for i in range(2, 22, 2):
        left = _B64_UUID[u[i]]
        right = _B64_UUID[u[i + 1]]
        o += "%x%x%x" % (left >> 2, ((left & 3) << 2) | (right >> 4), right & 0xF)
    return "%s-%s-%s-%s-%s" % (o[:8], o[8:12], o[12:16], o[16:20], o[20:32])


_NODE_PARSE_SETTINGS = r"""
global.window = {};
require(process.argv[1]);
const s = window._CCSettings;
if (!s || !s.rawAssets || !s.rawAssets.assets) {
  throw new Error('window._CCSettings invalid');
}
const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
function decodeUuid(u) {
  if (!u || u.length !== 22) return u;
  let o = u[0] + u[1];
  for (let i = 2; i < 22; i += 2) {
    const l = B64.indexOf(u[i]), r = B64.indexOf(u[i + 1]);
    o += ((l >> 2).toString(16)) + ((((l & 3) << 2) | (r >> 4)).toString(16)) + ((r & 0xF).toString(16));
  }
  return o.slice(0,8)+'-'+o.slice(8,12)+'-'+o.slice(12,16)+'-'+o.slice(16,20)+'-'+o.slice(20);
}
const types = s.assetTypes || [];
const A = s.rawAssets.assets;
const skeletons = [];
const textures = [];
const packs = [];
for (const id in A) {
  const e = A[id];
  const p = e[0];
  const t = types[e[1]];
  const u = decodeUuid((s.uuids && s.uuids[id]) || id);
  if (t === 'sp.SkeletonData') {
    skeletons.push({ path: p, uuid: u });
  } else if (t === 'cc.Texture2D' && (p.startsWith('heroCard/') || p.startsWith('head/'))) {
    textures.push({ path: p, uuid: u });
  } else if (p === 'data.pack') {
    packs.push({ path: p, uuid: u });
  }
}
const md5 = {};
for (const mount in (s.md5AssetsMap || {})) {
  const arr = s.md5AssetsMap[mount];
  md5[mount] = {};
  for (let i = 0; i < arr.length; i += 2) {
    md5[mount][arr[i]] = arr[i + 1];
    if (arr[i].length === 22) md5[mount][decodeUuid(arr[i])] = arr[i + 1];
  }
}
process.stdout.write(JSON.stringify({ skeletons, textures, packs, md5 }));
"""


def load_settings_map(base_url: str, settings_file: str, force: bool = False) -> dict:
    if not force:
        cached = load_json_file(MAP_CACHE)
        if cached.get("settings_file") == settings_file and isinstance(cached.get("skeletons"), list):
            return cached

    raw = http_get(f"{base_url}/src/{settings_file}", timeout=60)
    if raw.lstrip().startswith(b"<"):
        raise RuntimeError(f"{settings_file} mengembalikan HTML (404 palsu)")

    save_bytes_atomic(SETTINGS_CACHE, raw)
    proc = subprocess.run(
        ["node", "-e", _NODE_PARSE_SETTINGS, SETTINGS_CACHE],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(proc.stdout)
    parsed["settings_file"] = settings_file
    save_json_file(MAP_CACHE, parsed)
    return parsed


def safe_name(s: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(s)).strip("._ ")
    return cleaned or "m"


def folder_for_path(p: str) -> str:
    stem = p[:-5] if p.endswith(".json") else os.path.splitext(p)[0]
    return safe_name(stem.replace("/", "_"))


def model_disk_ok(model_dir: str) -> bool:
    if not os.path.isdir(model_dir):
        return False
    try:
        entries = os.listdir(model_dir)
    except OSError:
        return False
    has_skel = False
    has_atlas = False
    has_img = False
    for fn in entries:
        low = fn.lower()
        fp = os.path.join(model_dir, fn)
        try:
            sz = os.path.getsize(fp)
        except OSError:
            continue
        if sz <= 0:
            return False
        if low.endswith((".json", ".skel")):
            has_skel = True
        elif low.endswith(".atlas"):
            has_atlas = True
        elif low.endswith((".png", ".webp", ".jpg")):
            has_img = True
    return has_skel and has_atlas and has_img


def validate_image_magic(raw: bytes) -> bool:
    if raw[:4] == b"\x89PNG":
        return True
    if raw[:3] == b"\xff\xd8\xff":
        return True
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return True
    return False


def is_model_up_to_date(target: dict, saved_models: dict, md5_raw: dict) -> bool:
    dest = os.path.join(OUT, target["id"])
    if not model_disk_ok(dest):
        return False
    rec = saved_models.get(target["id"])
    if not isinstance(rec, dict):
        # Migrasi perdana model yang sudah ada di disk: anggap valid tanpa mengunduh ulang
        return True
    if rec.get("import_md5") != target["import_md5"]:
        return False
    tex_map = rec.get("tex") or {}
    if isinstance(tex_map, dict):
        for tu, th in tex_map.items():
            if md5_raw.get(tu) != th:
                return False
    return True


def collect_targets(settings_map: dict, skip_str: str) -> tuple[list[dict], list[str]]:
    skip_terms = [t.strip() for t in (skip_str or "").split(",") if t.strip()]
    md5_import = (settings_map.get("md5") or {}).get("import") or {}

    h5_targets: list[dict] = []
    h5_ids: set[str] = set()
    for sk in settings_map.get("skeletons") or []:
        path = sk.get("path") or ""
        if any(term in path for term in skip_terms):
            continue
        uuid = sk.get("uuid") or ""
        imp_md5 = md5_import.get(uuid) or ""
        if not imp_md5:
            continue
        fid = folder_for_path(path)
        h5_ids.add(fid)
        h5_targets.append(
            {
                "id": fid,
                "path": path,
                "uuid": uuid,
                "import_md5": imp_md5,
                "source": "h5",
            }
        )

    h5_targets.sort(key=lambda x: x["id"])

    disk_only: list[str] = []
    if os.path.isdir(OUT):
        for d in sorted(os.listdir(OUT)):
            if d.startswith((".", "_")) or d in h5_ids:
                continue
            if model_disk_ok(os.path.join(OUT, d)):
                disk_only.append(d)

    return h5_targets, disk_only


def extract_one(item: dict, base_url: str, sign: str, md5: dict) -> dict:
    path = item["path"]
    uuid = item["uuid"]
    imp_md5 = item["import_md5"]
    md5_raw = md5.get("raw-assets") or {}

    jurl = f"{base_url}/res/import/{uuid[:2]}/{uuid}.{imp_md5}.json"
    raw_imp = decode_asset(http_get(jurl, timeout=45), sign)
    if raw_imp.lstrip().startswith(b"<"):
        raise RuntimeError(f"404 palsu (HTML) pada {jurl}")

    data = json.loads(raw_imp.decode("utf-8"))
    if not isinstance(data, dict) or "_skeletonJson" not in data:
        raise RuntimeError(f"Bukan SkeletonData: keys={list(data)[:6] if isinstance(data, dict) else type(data)}")

    stem = os.path.splitext(os.path.basename(path))[0]
    pages = data.get("textureNames") or []
    tuuids = [decode_uuid(t.get("__uuid__")) for t in (data.get("textures") or []) if isinstance(t, dict)]
    if not tuuids:
        raise RuntimeError("textures[] kosong pada SkeletonData")

    tex_payloads: list[tuple[str, bytes]] = []
    tex_sigs: dict[str, str] = {}
    for i, tu in enumerate(tuuids):
        if not tu:
            raise RuntimeError("UUID tekstur kosong")
        rp = pages[i] if i < len(pages) else f"{stem}.png"
        ext = rp.rsplit(".", 1)[-1] if "." in rp else "png"
        th = md5_raw.get(tu)
        if not th:
            raise RuntimeError(f"Hash raw-assets tekstur tidak ditemukan: {tu}")
        turl = f"{base_url}/res/raw-assets/{tu[:2]}/{tu}.{th}.{ext}"
        raw_tex = decode_asset(http_get(turl, timeout=45), sign)
        if not validate_image_magic(raw_tex):
            raise RuntimeError(f"Header gambar tidak valid pada {rp} ({turl})")
        tex_payloads.append((os.path.basename(rp), raw_tex))
        tex_sigs[tu] = th

    if len(tex_payloads) != len(tuuids) or len(tex_payloads) < 1:
        raise RuntimeError("Jumlah tekstur hasil unduh tidak cocok")

    dest = os.path.join(OUT, item["id"])
    os.makedirs(dest, exist_ok=True)
    skel_text = json.dumps(data["_skeletonJson"], ensure_ascii=False)
    atlas_text = str(data.get("_atlasText") or "")
    save_text_atomic(os.path.join(dest, f"{stem}.json"), skel_text)
    save_text_atomic(os.path.join(dest, f"{stem}.atlas"), atlas_text)
    for fname, raw_tex in tex_payloads:
        save_bytes_atomic(os.path.join(dest, fname), raw_tex)

    return {"import_md5": imp_md5, "tex": tex_sigs}


def load_data_pack(base_url: str, sign: str, settings_map: dict) -> tuple[str, dict[str, dict]]:
    packs = settings_map.get("packs") or []
    if not packs:
        raise RuntimeError("data.pack tidak terdaftar di settings.js")
    pack = packs[0]
    u = pack["uuid"]
    md5_raw = ((settings_map.get("md5") or {}).get("raw-assets") or {}).get(u)
    if not md5_raw:
        raise RuntimeError(f"Hash raw-assets data.pack ({u}) tidak ditemukan")

    cache_path = os.path.join(CACHE, f"data.pack.{md5_raw}")
    raw: bytes | None = None
    if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 10000:
        with open(cache_path, "rb") as f:
            raw = f.read()
    if raw is None:
        purl = f"{base_url}/res/raw-assets/{u[:2]}/{u}.{md5_raw}.pack"
        raw = http_get(purl, timeout=60)
        raw = decode_asset(raw, sign)
        if raw.lstrip().startswith(b"<"):
            raise RuntimeError(f"404 palsu (HTML) pada {purl}")
        save_bytes_atomic(cache_path, raw)

    # Raw data.pack berupa string base64 yang membungkus arsip ZIP
    zip_bytes = raw if raw[:2] == b"PK" else base64.b64decode(raw)
    zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    tables: dict[str, dict] = {}
    for tbl in ("Heros", "HeroSkins", "HeroInteractorss", "InteractionShapes", "HistoryDatas", "HistoryLists", "I18ns"):
        tables[tbl] = json.loads(zf.read(tbl).decode("utf-8"))
    return md5_raw, tables


def strip_hero_suffix(skin_desc: str, hero_name: str) -> str:
    s = (skin_desc or "").strip()
    if hero_name and s.endswith(f"·{hero_name}"):
        return s[: -(len(hero_name) + 1)].strip()
    return s


def build_metadata_and_sync_thumbs(
    base_url: str,
    sign: str,
    settings_map: dict,
    tables: dict[str, dict],
    installed_dirs: set[str],
    workers: int,
    write_meta: bool,
    sync_thumbs_flag: bool,
    force: bool,
) -> tuple[int, int, int, int]:
    heros = tables["Heros"]
    skins = tables["HeroSkins"]
    inter = tables["HeroInteractorss"]
    shapes = tables["InteractionShapes"]
    hist = tables["HistoryDatas"]
    hlists = tables["HistoryLists"]
    i18ns = tables["I18ns"]

    draw_to_hero: dict[str, dict] = {}
    for h in heros.values():
        ds = str(h.get("drawSpine") or "").strip()
        if ds:
            draw_to_hero[ds] = h

    show_id_to_hero_id: dict[str, str] = {}
    for it in inter.values():
        sid = str(it.get("show_id") or "").strip()
        hid = str(it.get("hero_id") or "").strip()
        if sid and hid:
            show_id_to_hero_id[sid] = hid
    for sid, sh in shapes.items():
        if str(sid) not in show_id_to_hero_id:
            prev = str(sh.get("preview_anim") or "")
            hcode = prev.split("/")[0] if prev else ""
            if hcode in draw_to_hero:
                show_id_to_hero_id[str(sid)] = str(draw_to_hero[hcode]["id"])

    hero_to_r18_skin: dict[str, dict] = {}
    hero_type3_skins: dict[str, list[dict]] = defaultdict(list)
    for sk in sorted(skins.values(), key=lambda x: int(x.get("id") or 0)):
        st = sk.get("skinType")
        hid_s = str(sk.get("hero") or "")
        if st == 2 and hid_s and hid_s not in hero_to_r18_skin:
            hero_to_r18_skin[hid_s] = sk
        elif st == 3 and hid_s:
            hero_type3_skins[hid_s].append(sk)

    role_name_counts: dict[str, Counter] = defaultdict(Counter)
    cg_pids: dict[str, list[str]] = defaultdict(list)
    for entry in hist.values():
        rid = str(entry.get("role_id") or "").strip()
        rname = str(entry.get("dialog_role_name") or "").strip()
        if rid and rid != "0" and rname and re.match(r"^[MN]\d+$", rid):
            role_name_counts[rid][rname] += 1
        se = str(entry.get("scene_effect") or "").strip()
        if se:
            for m_cg in re.finditer(r"\b([AV]\d+)\b", se):
                pid = str(entry.get("plot_id") or "").strip()
                if pid:
                    cg_pids[m_cg.group(1)].append(pid)

    plot_role_names = {rid: cnt.most_common(1)[0][0] for rid, cnt in role_name_counts.items() if cnt}
    plot_cg_meta: dict[str, tuple[str, str, str]] = {}
    for code, pids in cg_pids.items():
        for pid in sorted(set(pids)):
            hl = hlists.get(pid)
            if hl:
                nm_key = str(hl.get("name") or "")
                ch_name = str((i18ns.get(nm_key) or {}).get("cn") or nm_key)
                banner = str(hl.get("banner") or "")
                h = heros.get(banner)
                hname = str(h.get("name_desc") or "") if h else ""
                plot_cg_meta[code] = (ch_name, banner, hname)
                break

    tex_by_path: dict[str, str] = {t["path"]: t["uuid"] for t in (settings_map.get("textures") or [])}
    md5_raw: dict[str, str] = (settings_map.get("md5") or {}).get("raw-assets") or {}

    def has_tex(rel_path: str) -> bool:
        u = tex_by_path.get(rel_path)
        return bool(u and md5_raw.get(u))

    names_out: dict[str, dict] = {}
    family_groups: dict[str, list[tuple[tuple[int, int, int, str], str, str]]] = defaultdict(list)
    # leaf -> [(kind, rel_path, out_fname), ...]
    thumb_candidates: dict[str, list[tuple[str, str, str]]] = {}

    part_order = {"show": 0, "body": 1, "skill": 2}

    for leaf in sorted(installed_dirs):
        m_norm = re.match(r"^roleSpine_(H\d+)_(show|body|skill)$", leaf)
        if m_norm:
            hcode, part = m_norm.group(1), m_norm.group(2)
            hero = draw_to_hero.get(hcode)
            if not hero:
                continue
            hid = str(hero["id"])
            hname = str(hero.get("name_desc") or hid)
            res_url = str(hero.get("resUrl") or hid)
            lbl = part.capitalize()
            if part == "show":
                names_out[leaf] = {
                    "name": hname,
                    "character": hname,
                    "kind": "hero",
                    "source": "xingjie",
                }
            else:
                names_out[leaf] = {
                    "name": f"{hname} ({lbl})",
                    "character": hname,
                    "skin": lbl,
                    "kind": part,
                    "source": "xingjie",
                }
            family_groups[f"hero:{hid}"].append(((0, part_order[part], 0, leaf), leaf, lbl))
            thumb_candidates[leaf] = [
                ("card", f"heroCard/{res_url}.png", f"card_{res_url}.webp"),
                ("head", f"head/{res_url}.png", f"head_{res_url}.webp"),
            ]
            continue

        m_skin = re.match(r"^roleSpine_skin(\d+)_(H\d+)_(show|body|skill)$", leaf)
        if m_skin:
            k = int(m_skin.group(1))
            hcode, part = m_skin.group(2), m_skin.group(3)
            hero = draw_to_hero.get(hcode)
            if not hero:
                continue
            hid = str(hero["id"])
            hname = str(hero.get("name_desc") or hid)
            res_url = str(hero.get("resUrl") or hid)
            hskins = hero.get("heroSkin") or []
            sk: dict | None = None
            if k < len(hskins) and hskins[k]:
                sk = skins.get(str(hskins[k]))
            if sk is None and k >= 2:
                t3 = hero_type3_skins.get(hid) or []
                idx = k - 2
                if 0 <= idx < len(t3):
                    sk = t3[idx]
            stitle = strip_hero_suffix(str(sk.get("name_desc") or ""), hname) if sk else f"Skin {k}"
            if not stitle:
                stitle = f"Skin {k}"
            scard = str(sk.get("skinCard") or "") if sk else ""
            lbl = part.capitalize()
            names_out[leaf] = {
                "name": f"{hname} — {stitle} ({lbl})",
                "character": hname,
                "skin": stitle,
                "kind": "skin",
                "source": "xingjie",
            }
            family_groups[f"hero:{hid}"].append(((1, k, part_order[part], leaf), leaf, f"{stitle} ({lbl})"))
            cands: list[tuple[str, str, str]] = []
            if scard and scard != "0":
                cands.append(("card", f"heroCard/skinCard/{scard}.png", f"skin_{scard}.webp"))
            cands.append(("card", f"heroCard/{res_url}.png", f"card_{res_url}.webp"))
            cands.append(("head", f"head/{res_url}.png", f"head_{res_url}.webp"))
            thumb_candidates[leaf] = cands
            continue

        m_inter = re.match(r"^r18_interaction_(\d+)_action$", leaf)
        if m_inter:
            show_id = m_inter.group(1)
            hid = show_id_to_hero_id.get(show_id)
            hero = heros.get(hid) if hid else None
            if not hero:
                continue
            hid = str(hero["id"])
            hname = str(hero.get("name_desc") or hid)
            res_url = str(hero.get("resUrl") or hid)
            hskins = hero.get("heroSkin") or []
            sk = None
            if len(hskins) > 1 and hskins[1]:
                sk = skins.get(str(hskins[1]))
            if sk is None:
                sk = hero_to_r18_skin.get(hid)
            stitle = strip_hero_suffix(str(sk.get("name_desc") or ""), hname) if sk else "R18"
            if not stitle:
                stitle = "R18"
            scard = str(sk.get("skinCard") or "") if sk else ""
            names_out[leaf] = {
                "name": f"{hname} — {stitle} (R18)",
                "character": hname,
                "skin": f"{stitle} (R18)",
                "kind": "r18",
                "source": "xingjie",
            }
            family_groups[f"hero:{hid}"].append(((2, 0, 0, leaf), leaf, f"R18 · {stitle}"))
            cands = []
            if scard and scard != "0":
                cands.append(("card", f"heroCard/skinCard/{scard}.png", f"skin_{scard}.webp"))
            cands.append(("card", f"heroCard/{res_url}.png", f"card_{res_url}.webp"))
            cands.append(("head", f"head/{res_url}.png", f"head_{res_url}.webp"))
            thumb_candidates[leaf] = cands
            continue

        m_plot = re.match(r"^r18_plotSpineNew_([A-Za-z]\d+)_(.+)$", leaf)
        if m_plot:
            code, part = m_plot.group(1), m_plot.group(2)
            if code in plot_role_names:
                rname = plot_role_names[code]
                is_body = code.startswith("M") and part == "body"
                disp = f"{rname} (Body)" if is_body else rname
                names_out[leaf] = {
                    "name": disp,
                    "character": rname,
                    "kind": "plot_npc",
                    "source": "xingjie",
                }
                if code.startswith("M"):
                    family_groups[f"npc:{code}"].append(
                        ((0, 1 if is_body else 0, 0, leaf), leaf, "Body" if is_body else "Show")
                    )
            elif code in plot_cg_meta:
                ch_name, banner, hname = plot_cg_meta[code]
                disp = f"{hname} — {ch_name} (Plot CG)" if hname else f"{ch_name} (Plot CG)"
                names_out[leaf] = {
                    "name": disp,
                    "character": hname or ch_name,
                    "skin": ch_name,
                    "kind": "plot_cg",
                    "source": "xingjie",
                }
                if banner and banner != "0":
                    thumb_candidates[leaf] = [
                        ("card", f"heroCard/{banner}.png", f"card_{banner}.webp"),
                        ("head", f"head/{banner}.png", f"head_{banner}.webp"),
                    ]

    families_out: list[dict] = []
    for _gk, items in sorted(family_groups.items()):
        seen_l: set[str] = set()
        members: list[dict] = []
        for _okey, leaf, label in sorted(items, key=lambda x: x[0]):
            if leaf not in installed_dirs or leaf in seen_l:
                continue
            seen_l.add(leaf)
            members.append({"id": f"xingjie/{leaf}", "label": label})
        if len(members) >= 2:
            families_out.append({"root": members[0]["id"], "members": members})

    if write_meta:
        save_json_file(NAMES_FILE, names_out, indent=2)
        save_json_file(FAMILY_FILE, {"families": families_out}, indent=2)

    thumbs_written = 0
    thumb_matched = 0
    if sync_thumbs_flag:
        os.makedirs(THUMBS, exist_ok=True)
        manifest: dict[str, str] = {}
        # out_fname -> (kind, rel_path, uuid)
        to_export: dict[str, tuple[str, str, str]] = {}
        for leaf in sorted(installed_dirs):
            for kind, rel_path, out_fname in thumb_candidates.get(leaf, []):
                if has_tex(rel_path):
                    manifest[f"xingjie/{leaf}"] = out_fname
                    if out_fname not in to_export:
                        to_export[out_fname] = (kind, rel_path, tex_by_path[rel_path])
                    break

        pending_thumbs: list[tuple[str, str, str, str]] = []
        for out_fname, (kind, rel_path, uuid) in sorted(to_export.items()):
            out_p = os.path.join(THUMBS, out_fname)
            if force or not os.path.isfile(out_p) or os.path.getsize(out_p) < 100:
                pending_thumbs.append((out_fname, kind, rel_path, uuid))

        def build_thumb(task: tuple[str, str, str, str]) -> str:
            out_fname, kind, rel_path, uuid = task
            th = md5_raw[uuid]
            turl = f"{base_url}/res/raw-assets/{uuid[:2]}/{uuid}.{th}.png"
            raw_png = decode_asset(http_get(turl, timeout=35), sign)
            if raw_png[:4] != b"\x89PNG":
                raise RuntimeError(f"Thumbnail bukan PNG valid: {rel_path}")
            im = Image.open(io.BytesIO(raw_png)).convert("RGBA")
            if kind == "card":
                w, h = im.size
                side = min(w, h)
                x0 = max(0, (w - side) // 2)
                im = im.crop((x0, 0, x0 + side, side))
                if side != 160:
                    im = im.resize((160, 160), Image.Resampling.LANCZOS)
            out_p = os.path.join(THUMBS, out_fname)
            tmp_p = f"{out_p}.{threading.get_ident()}.tmp"
            im.save(tmp_p, "WEBP", quality=88)
            os.replace(tmp_p, out_p)
            return out_fname

        if pending_thumbs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                futs = {ex.submit(build_thumb, t): t[0] for t in pending_thumbs}
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()
                    thumbs_written += 1

        save_json_file(MANIFEST_FILE, manifest, indent=2)
        thumb_matched = len(manifest)

    return len(names_out), len(families_out), thumbs_written, thumb_matched


def cmd_self_check(skip: str) -> int:
    idx = fetch_index_meta(BASE_URL)
    base_url = idx["base_url"]
    sign, _key = fetch_plugin_conf(base_url)
    smap = load_settings_map(base_url, idx["settings_file"], force=False)
    h5_targets, disk_only = collect_targets(smap, skip)
    packs = smap.get("packs") or []
    pack_uuid = packs[0]["uuid"] if packs else ""
    pack_md5 = ((smap.get("md5") or {}).get("raw-assets") or {}).get(pack_uuid, "")
    print(
        json.dumps(
            {
                "ok": True,
                "game": "xingjie",
                "base_url": base_url,
                "version": idx["settings_hash"],
                "settings_file": idx["settings_file"],
                "sign_len": len(sign),
                "expected": len(h5_targets) + len(disk_only),
                "h5_models": len(h5_targets),
                "disk_only": len(disk_only),
                "data_pack_md5": pack_md5,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_check(skip: str, force: bool) -> int:
    saved = load_json_file(STATE_FILE)
    idx = fetch_index_meta(BASE_URL)
    base_url = idx["base_url"]
    settings_file = idx["settings_file"]
    ver = idx["settings_hash"]

    if (
        not force
        and saved.get("settings_file") == settings_file
        and saved.get("skip") == skip
        and saved.get("expected")
        and isinstance(saved.get("models"), dict)
        and os.path.isfile(NAMES_FILE)
        and os.path.isfile(MANIFEST_FILE)
    ):
        expected = int(saved["expected"])
        have = sum(1 for d in saved["models"] if model_disk_ok(os.path.join(OUT, d)))
        if have == expected:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "game": "xingjie",
                        "version": ver,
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

    smap = load_settings_map(base_url, settings_file, force=force)
    h5_targets, disk_only = collect_targets(smap, skip)
    saved_models = saved.get("models") if isinstance(saved.get("models"), dict) else {}
    md5_raw = (smap.get("md5") or {}).get("raw-assets") or {}

    have = len(disk_only)
    pending = 0
    for t in h5_targets:
        if not force and is_model_up_to_date(t, saved_models, md5_raw):
            have += 1
        else:
            pending += 1

    expected = len(h5_targets) + len(disk_only)
    changed = pending > 0 or saved.get("settings_file") != settings_file or saved.get("skip") != skip
    print(
        json.dumps(
            {
                "ok": True,
                "game": "xingjie",
                "version": ver,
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
    skip: str,
    skip_thumbs: bool,
    skip_meta: bool,
    force: bool,
) -> int:
    saved = load_json_file(STATE_FILE)
    idx = fetch_index_meta(BASE_URL)
    base_url = idx["base_url"]
    settings_file = idx["settings_file"]
    ver = idx["settings_hash"]
    sign, _key = fetch_plugin_conf(base_url)

    log(f"性界大战 H5 build={settings_file} (etag={idx['etag']})")
    smap = load_settings_map(base_url, settings_file, force=force)
    h5_targets, disk_only = collect_targets(smap, skip)
    md5 = smap.get("md5") or {}
    md5_raw = md5.get("raw-assets") or {}

    saved_models = saved.get("models") if isinstance(saved.get("models"), dict) else {}
    model_sigs: dict[str, dict] = {}
    for d in disk_only:
        model_sigs[d] = {"source": "disk_only"}

    pending: list[dict] = []
    already_have = len(disk_only)
    for t in h5_targets:
        tid = t["id"]
        if not force and is_model_up_to_date(t, saved_models, md5_raw):
            already_have += 1
            old_rec = saved_models.get(tid)
            if isinstance(old_rec, dict) and old_rec.get("import_md5") == t["import_md5"]:
                model_sigs[tid] = old_rec
            else:
                model_sigs[tid] = {"import_md5": t["import_md5"], "tex": {}}
        else:
            if isinstance(saved_models.get(tid), dict):
                model_sigs[tid] = saved_models[tid]
            pending.append(t)

    if limit > 0:
        pending = pending[:limit]

    expected = len(h5_targets) + len(disk_only)
    log(
        f"target={expected} model ({len(h5_targets)} H5 + {len(disk_only)} APK), "
        f"terkini={already_have}, antrean unduh={len(pending)}"
    )

    written = 0
    new_ids: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    if pending:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(extract_one, item, base_url, sign, md5): item for item in pending}
            for fut in concurrent.futures.as_completed(futs):
                item = futs[fut]
                done += 1
                try:
                    sig = fut.result()
                    with lock:
                        written += 1
                        model_sigs[item["id"]] = sig
                        new_ids.append(f"xingjie/{item['id']}")
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"{item['id']}: {exc}")
                if done % 20 == 0 or done == len(pending):
                    log(f"  progres {done}/{len(pending)} (ok={written}, gagal={len(errors)})")

    installed_dirs = (
        {d for d in os.listdir(OUT) if not d.startswith((".", "_")) and model_disk_ok(os.path.join(OUT, d))}
        if os.path.isdir(OUT)
        else set()
    )

    names_cnt = 0
    fam_cnt = 0
    thumbs_written = 0
    thumb_matched = 0
    data_pack_md5 = str(saved.get("data_pack_md5") or "")

    if not skip_meta or not skip_thumbs:
        data_pack_md5, tables = load_data_pack(base_url, sign, smap)
        names_cnt, fam_cnt, thumbs_written, thumb_matched = build_metadata_and_sync_thumbs(
            base_url=base_url,
            sign=sign,
            settings_map=smap,
            tables=tables,
            installed_dirs=installed_dirs,
            workers=workers,
            write_meta=not skip_meta,
            sync_thumbs_flag=not skip_thumbs,
            force=force,
        )
        if not skip_meta:
            log(f"metadata: {names_cnt} nama, {fam_cnt} family varian")
        if not skip_thumbs:
            log(f"thumbnail potret: {thumb_matched}/{len(installed_dirs)} cocok (baru={thumbs_written})")

    if limit == 0 and not errors:
        valid_ids = {t["id"] for t in h5_targets} | set(disk_only)
        model_sigs = {k: v for k, v in model_sigs.items() if k in valid_ids}
        saved["settings_file"] = settings_file
        saved["index_etag"] = idx["etag"]
        saved["last_modified"] = idx["last_modified"]
        saved["data_pack_md5"] = data_pack_md5
        saved["skip"] = skip
        saved["expected"] = expected

    saved["models"] = model_sigs
    saved["updatedAt"] = int(time.time())
    save_json_file(STATE_FILE, saved, indent=2)

    out = {
        "ok": len(errors) == 0,
        "game": "xingjie",
        "version": ver,
        "expected": expected,
        "have": len(installed_dirs),
        "missing": max(0, expected - len(installed_dirs)),
        "written": written,
        "new": len(new_ids),
        "new_ids": sorted(new_ids),
        "failed": len(errors),
        "errors": errors[:20],
        "names": names_cnt,
        "families": fam_cnt,
        "thumbs": thumbs_written,
        "thumb_matched": thumb_matched,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not errors else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="性界大战 (Xingjie Dazhan) live H5 auto-updater")
    ap.add_argument("--self-check", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument(
        "--skip",
        default="skillEffect",
        help="Substring path dipisah koma yang dilewati (default: skillEffect)",
    )
    ap.add_argument("--skip-thumbs", action="store_true")
    ap.add_argument("--skip-meta", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        return cmd_self_check(args.skip)
    if args.check:
        return cmd_check(args.skip, args.force)
    if args.apply:
        return cmd_apply(args.workers, args.limit, args.skip, args.skip_thumbs, args.skip_meta, args.force)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
