#!/usr/bin/env python3
"""Live updater & extractor untuk Star Lust (Erolabs / Nutaku / Pinkcore, Spine 4.0).

Pipeline LIVE (tanpa login / cookie):
  1. Cek versi APK terbaru: https://gi.nutaku.com/apk-info/star-lusts -> {"version": N}
  2. Jika versi APK berubah (atau belum ada di state): baca `assets/aa/settings.json`
     + `assets/bin/Data/globalgamemanagers` langsung dari APK via HTTP Range untuk
     mendapat `versionName` (mis. `1.41.0`) dan nama `catalog_<ts>.hash`.
  3. Ambil `cdn_domain` dari https://cdn-aussetzen-ls.pinkcore.net/
  4. Probe live patch `Nutaku/Android/prod/<ver>.0.<patch>/catalog_<ts>.hash` sampai
     patch tertinggi, lalu ambil `catalog_<ts>.json` LIVE.
  5. Kumpulkan semua bundle Spine:
       - `characterspine_assets_*` (standing Spine)
       - `cgcharacterspine_assets_*` (animated HCG Spine)
       - `role_assets_*` (battle SD/Chibi Spine)
       - `retinue_assets_*` (battle Retinue Spine)
       - `cg_mob_assets_*` (animated Mob CG Spine)
     Diff terhadap state & disk.
  6. Unduh bundle baru/berubah, ekstrak pasangan primary skeleton (.json/.skel) +
     .atlas + Texture2D (.png) ke `assets/starlust/<kind>/<id>/`.
  7. Segarkan metadata EN (`data/starlust-names.json`, `data/starlust-family.json`)
     dari `languages_assets_all_*.bundle` serta thumbnail WebP resmi
     (`public/thumbs/starlust/_manifest.json`) dari `icon_role_*`, `icon_mob_*`,
     dan `icon_equipent_*`.

Pakai:
  python tools/starlust/update.py --check
  python tools/starlust/update.py --apply [--force] [--skip-publish] [--out DIR] [--limit N]
  python tools/starlust/update.py --refresh-meta
  python tools/starlust/update.py --self-check
"""
import argparse
import collections
import concurrent.futures
import io
import json
import os
import re
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_OUT = os.path.join(ROOT, "assets", "starlust")
STATE_PATH = os.path.join(ROOT, "data", "starlust-state.json")
NAMES_PATH = os.path.join(ROOT, "data", "starlust-names.json")
FAMILY_PATH = os.path.join(ROOT, "data", "starlust-family.json")
THUMBS_DIR = os.path.join(ROOT, "public", "thumbs", "starlust")
THUMBS_MANIFEST = os.path.join(THUMBS_DIR, "_manifest.json")

APK_INFO_URL = os.environ.get("SL_APK_INFO_URL", "https://gi.nutaku.com/apk-info/star-lusts")
APK_REDIRECT_URL = os.environ.get(
    "SL_APK_REDIRECT_URL",
    "https://www.nutaku.net/games/star-lusts/app-update/?type=apk",
)
CDN_DISCOVERY_URL = os.environ.get("SL_CDN_DISCOVERY_URL", "https://cdn-aussetzen-ls.pinkcore.net/")
PLACEHOLDER = "{LSGlobalConfig.AssetLoadPath}/"
UA_WEB = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
UA_UNITY = "UnityPlayer/2021.3.45f2 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)"

SPINE_PREFIXES = (
    "characterspine_assets_",
    "cgcharacterspine_assets_",
    "role_assets_",
    "retinue_assets_",
    "cg_mob_assets_",
)


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, ua=UA_UNITY, timeout=30, retries=3, headers=None):
    hdrs = {"User-Agent": ua}
    if headers:
        hdrs.update(headers)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def atomic_write_bytes(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def atomic_write_json(path, obj):
    raw = json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
    atomic_write_bytes(path, raw)


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(state):
    atomic_write_json(STATE_PATH, state)


def read_apk_metadata():
    """Read versionName & catalog hash filename from latest Nutaku APK over HTTP Range."""
    req = urllib.request.Request(APK_REDIRECT_URL, headers={"User-Agent": UA_WEB}, method="HEAD")
    with urllib.request.urlopen(req, timeout=20) as r:
        apk_url = r.geturl()
        total = int(r.headers["Content-Length"])

    def fetch_range(start, end):
        return http_get(apk_url, ua=UA_WEB, timeout=25, retries=3, headers={"Range": f"bytes={start}-{end}"})

    tail = fetch_range(max(0, total - 131072), total - 1)
    ep = tail.rfind(b"PK\x05\x06")
    if ep < 0:
        raise RuntimeError("EOCD tidak ditemukan di APK Star Lust")
    cd_sz, cd_off = struct.unpack_from("<II", tail, ep + 12)
    cd = fetch_range(cd_off, cd_off + cd_sz - 1)

    want = {"assets/aa/settings.json", "assets/bin/Data/globalgamemanagers"}
    found = {}
    p = 0
    while p < len(cd) and cd[p : p + 4] == b"PK\x01\x02":
        cm, _, _, _, csz, usz, fl, el, cl, _, _, _, loff = struct.unpack_from("<HHHIIIHHHHHII", cd, p + 10)
        fn = cd[p + 46 : p + 46 + fl].decode("utf-8", "replace")
        if fn in want:
            lh = fetch_range(loff, loff + 29)
            lfl, lel = struct.unpack_from("<HH", lh, 26)
            d = fetch_range(loff + 30 + lfl + lel, loff + 30 + lfl + lel + csz - 1)
            found[fn] = zlib.decompress(d, -15) if cm == 8 else d
            if len(found) == len(want):
                break
        p += 46 + fl + el + cl

    settings_txt = found["assets/aa/settings.json"].decode("utf-8", "replace")
    m_cat = re.search(r"catalog_[0-9.]+\.hash", settings_txt)
    if not m_cat:
        raise RuntimeError("catalog_*.hash tidak ditemukan di settings.json")
    hash_fn = m_cat.group(0)

    ggm = found["assets/bin/Data/globalgamemanagers"]
    m_ver = re.search(rb"\b(1\.\d{2,3}\.\d+)\b", ggm)
    if not m_ver:
        raise RuntimeError("versionName tidak ditemukan di globalgamemanagers")
    app_ver = m_ver.group(1).decode("ascii")
    return app_ver, hash_fn


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(str(name))).strip("_")


def model_id(bundle_name):
    stem = bundle_name[:-7] if bundle_name.endswith(".bundle") else bundle_name
    # Preserve compound prefixes like cg_mob
    m = re.match(r"^([a-z0-9_]+?)_(assets_.+?)_[0-9a-f]{32}$", stem)
    if m:
        kind = m.group(1)
        rest = m.group(2)
        return f"{safe(kind)}/{safe(rest) or 'model'}"
    parts = stem.split("_")
    kept = []
    for p in parts:
        if re.fullmatch(r"[0-9a-f]{32}", p):
            break
        kept.append(p)
    kind = kept[0] if kept else (parts[0] if parts else stem)
    rest = "_".join(kept[1:]) if len(kept) > 1 else stem
    return f"{safe(kind)}/{safe(rest) or 'model'}"


def is_spine_bundle(bname):
    low = bname.lower()
    if not low.endswith(".bundle"):
        return False
    return low.startswith(SPINE_PREFIXES)


def fetch_live_catalog(state):
    apk_info = json.loads(http_get(APK_INFO_URL, ua=UA_WEB, timeout=20).decode("utf-8"))
    apk_ver = int(apk_info["version"])

    # Reuse app_ver/hash_fn from state only when live apk_ver matches.
    if state.get("apk_version") == apk_ver and state.get("app_version") and state.get("catalog_hash_file"):
        app_ver = state["app_version"]
        hash_fn = state["catalog_hash_file"]
    else:
        app_ver, hash_fn = read_apk_metadata()

    cdn = json.loads(http_get(CDN_DISCOVERY_URL, ua=UA_WEB, timeout=20).decode("utf-8"))["cdn_domain"].rstrip("/")
    base_prefix = f"{cdn}/Nutaku/Android/prod/{app_ver}.0."

    best_patch = None
    best_hash = None
    for patch in range(0, 40):
        u = f"{base_prefix}{patch}/{hash_fn}"
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA_UNITY})
            with urllib.request.urlopen(req, timeout=10) as r:
                best_hash = r.read().decode("utf-8", "replace").strip()
                best_patch = patch
        except urllib.error.HTTPError:
            if best_patch is not None:
                break
            if patch >= 5:
                break
    if best_patch is None:
        raise RuntimeError(f"tidak menemukan katalog live di {base_prefix}*/{hash_fn}")

    res_ver = f"{app_ver}.0.{best_patch}"
    base_url = f"{cdn}/Nutaku/Android/prod/{res_ver}"
    json_fn = hash_fn[:-5] + ".json"
    doc = json.loads(http_get(f"{base_url}/{json_fn}", ua=UA_UNITY, timeout=45).decode("utf-8"))

    bundles = {}
    lang_bundle = None
    icon_bundles = []
    for x in doc.get("m_InternalIds") or []:
        if not isinstance(x, str) or not x.lower().endswith(".bundle"):
            continue
        bname = x.replace(PLACEHOLDER, "")
        low = bname.lower()
        if is_spine_bundle(bname):
            bundles[model_id(bname)] = bname
        elif low.startswith("languages_assets_all_"):
            lang_bundle = bname
        elif low.startswith(("icon_role_assets_", "icon_mob_assets_", "icon_equipent_assets_")):
            icon_bundles.append(bname)

    return {
        "apk_version": apk_ver,
        "app_version": app_ver,
        "catalog_hash_file": hash_fn,
        "res_version": res_ver,
        "catalog_hash": best_hash,
        "base_url": base_url,
        "bundles": bundles,
        "lang_bundle": lang_bundle,
        "icon_bundles": sorted(icon_bundles),
    }


def model_on_disk(out_dir, mid):
    dp = os.path.join(out_dir, mid)
    if not os.path.isdir(dp):
        return False
    return any(fn.endswith((".json", ".skel")) for fn in os.listdir(dp))


def bootstrap_items(bundles, out_dir):
    return {mid: bname for mid, bname in bundles.items() if model_on_disk(out_dir, mid)}


def diff_catalog(bundles, state, out_dir):
    prev = state.get("items") or {}
    to_fetch = []
    new_ids = []
    updated_ids = []
    have_ok = 0
    for mid, bname in sorted(bundles.items()):
        if prev.get(mid) == bname and model_on_disk(out_dir, mid):
            have_ok += 1
        elif mid in prev:
            updated_ids.append(mid)
            to_fetch.append(mid)
        else:
            new_ids.append(mid)
            to_fetch.append(mid)
    removed = sorted(set(prev) - set(bundles))
    return {
        "have": have_ok,
        "new": new_ids,
        "updated": updated_ids,
        "removed": removed,
        "to_fetch": to_fetch,
    }


def parse_text_asset(raw):
    try:
        n = struct.unpack("<i", raw[0:4])[0]
        if not (0 < n < 512):
            return None, None
        pos = (4 + n + 3) & ~3
        size = struct.unpack("<i", raw[pos : pos + 4])[0]
        pos += 4
        if not (0 <= size <= len(raw) - pos):
            return None, None
        return raw[4 : 4 + n].decode("utf8", "replace"), raw[pos : pos + size]
    except Exception:
        return None, None


def is_spine_json(data):
    return data[:1] == b"{" and b'"skeleton"' in data[:256]


def is_spine_skel(name, data):
    low = name.lower()
    if low.endswith(".skel"):
        return True
    # Spine 4.x binary starts with 8-byte hash + varint string version like "4.0.64"
    if len(data) > 20 and re.search(rb"\b[34]\.\d+\.\d+\b", data[:48]):
        return True
    return False


def choose_primary_spine(texts, mid):
    """Select the primary (atlas_name, atlas_data, skel_name, skel_data, skel_ext) from a bundle."""
    atlases = {}
    skels = {}
    for name, data in texts:
        low = name.lower()
        if low.endswith(".atlas"):
            stem = safe(os.path.splitext(name)[0])
            if stem:
                atlases[stem] = (name, data)
        elif is_spine_json(data):
            stem = safe(os.path.splitext(name)[0]) if low.endswith(".json") else safe(name)
            if stem:
                skels[stem] = (name, data, ".json")
        elif is_spine_skel(name, data):
            stem = safe(os.path.splitext(name)[0]) if low.endswith(".skel") else safe(name)
            if stem:
                skels[stem] = (name, data, ".skel")

    if not atlases or not skels:
        return None

    # Pair matching stems (case-insensitive)
    skels_ci = {k.lower(): (k, v) for k, v in skels.items()}
    pairs = []
    for astem, (aname, adata) in atlases.items():
        hit = skels_ci.get(astem.lower())
        if hit:
            sstem, (sname, sdata, sext) = hit
            pairs.append((astem, adata, sname, sdata, sext))

    if not pairs:
        # Fallback: first atlas + largest skeleton
        astem, (aname, adata) = next(iter(atlases.items()))
        sname, sdata, sext = max(skels.values(), key=lambda x: len(x[1]))
        return astem, adata, sname, sdata, sext

    if len(pairs) == 1:
        return pairs[0]

    # When a role bundle has both SDCharacter_XX and Retinues_SDCharacter_XX, prefer SDCharacter_XX
    def score(pair):
        astem, _, _, sdata, _ = pair
        low = astem.lower()
        pri = 0
        if mid.startswith("role/") and low.startswith("sdcharacter_"):
            pri += 1000
        if low.startswith("retinues_sdcharacter_"):
            pri -= 500
        return (pri, len(sdata))

    return max(pairs, key=score)


def extract_bundle(mid, bname, base_url, out_dir):
    import UnityPy

    raw = http_get(f"{base_url}/{bname}", ua=UA_UNITY, timeout=120, retries=3)
    if not raw.startswith(b"UnityFS"):
        raise ValueError(f"bukan UnityFS: {bname}")
    env = UnityPy.load(io.BytesIO(raw))

    texts = []
    textures = {}
    for obj in env.objects:
        tname = getattr(getattr(obj, "type", None), "name", "")
        if tname == "TextAsset":
            name, data = parse_text_asset(obj.get_raw_data())
            if name and data:
                texts.append((name, data))
        elif tname == "Texture2D":
            try:
                r = obj.read()
                nm = getattr(r, "m_Name", None) or getattr(r, "name", None)
                if nm:
                    textures[safe(nm).lower()] = r
            except Exception:
                continue

    if not texts:
        return 0

    chosen = choose_primary_spine(texts, mid)
    if not chosen:
        return 0
    stem, atlas_data, _, skel_data, skel_ext = chosen

    model_dir = os.path.join(out_dir, mid)
    os.makedirs(model_dir, exist_ok=True)
    written = 0

    lines = atlas_data.decode("utf8", errors="replace").split("\n")
    fixed_lines = []
    for ln in lines:
        s = ln.strip()
        if (
            s
            and not s.startswith(("size:", "format:", "filter:", "repeat:", "pma:", "scale:"))
            and not ln[:1].isspace()
            and re.search(r"\.(png|jpg|jpeg)$", s, re.I)
        ):
            safe_s = safe(s)
            fixed_lines.append(safe_s)
            key = safe(os.path.splitext(s)[0]).lower()
            tex = textures.get(key)
            if tex is not None:
                try:
                    buf = io.BytesIO()
                    tex.image.save(buf, format="PNG")
                    atomic_write_bytes(os.path.join(model_dir, safe_s), buf.getvalue())
                    written += 1
                except Exception:
                    pass
        else:
            fixed_lines.append(ln)
    fixed_atlas = "\n".join(fixed_lines).encode("utf8")
    atomic_write_bytes(os.path.join(model_dir, stem + ".atlas"), fixed_atlas)
    written += 1
    atomic_write_bytes(os.path.join(model_dir, stem + skel_ext), skel_data)
    written += 1
    return written


def mb_name(raw):
    for off in (28, 24, 32):
        if off + 4 <= len(raw):
            n = struct.unpack_from("<i", raw, off)[0]
            if 1 <= n <= 128 and off + 4 + n <= len(raw):
                s = raw[off + 4 : off + 4 + n]
                if all(32 <= b < 127 for b in s):
                    return s.decode("ascii"), off + 4 + ((n + 3) & ~3)
    return "", 0


def parse_en_localization(base_url, lang_bundle):
    import UnityPy

    raw = http_get(f"{base_url}/{lang_bundle}", ua=UA_UNITY, timeout=90, retries=3)
    env = UnityPy.load(io.BytesIO(raw))
    en_dict = {}
    for obj in env.objects:
        if getattr(getattr(obj, "type", None), "name", "") != "MonoBehaviour":
            continue
        d = obj.get_raw_data()
        nm, pos = mb_name(d)
        if nm != "EN":
            continue
        k_mark = b"$\x00k\x00"
        v_mark = b"$\x00v\x00"
        idx = pos
        while True:
            kpos = d.find(k_mark, idx)
            if kpos == -1:
                break
            p = kpos + 4
            is_u16 = d[p]
            klen = struct.unpack_from("<I", d, p + 1)[0]
            p += 5
            kbytes = klen * (2 if is_u16 else 1)
            key = d[p : p + kbytes].decode("utf-16le" if is_u16 else "latin1", "replace")
            p += kbytes
            vpos = d.find(v_mark, p, p + 32)
            if vpos == -1:
                idx = p
                continue
            q = vpos + 4
            v_u16 = d[q]
            vlen = struct.unpack_from("<I", d, q + 1)[0]
            q += 5
            vbytes = vlen * (2 if v_u16 else 1)
            val = d[q : q + vbytes].decode("utf-16le" if v_u16 else "latin1", "replace")
            q += vbytes
            en_dict[key] = val.strip()
            idx = q
        break
    return en_dict


def parse_model_meta(mid):
    """Extract (kind, leaf, code, num) from a model id like 'characterspine/assets_character_000001'."""
    kind, leaf = mid.split("/", 1)
    m = re.search(r"(\d+)$", leaf)
    code = m.group(1) if m else ""
    num = int(code) if code.isdigit() else None
    return kind, leaf, code, num


def base_char_name(role_name):
    if not role_name:
        return None
    # "Mia, the Silver Owl" -> "Mia"
    return role_name.split(",", 1)[0].strip()


def role_epithet(role_name):
    if not role_name or "," not in role_name:
        return ""
    ep = role_name.split(",", 1)[1].strip()
    if ep.lower().startswith("the "):
        ep = ep[4:].strip()
    return ep


def build_names_and_families(bundles, en_dict):
    names = {}
    fam_buckets = collections.defaultdict(list)

    for mid in sorted(bundles.keys()):
        kind, leaf, code, num = parse_model_meta(mid)
        full_id = "starlust/" + mid
        rec = None
        fam_key = None
        fam_label = None
        fam_sort = (9, 0, mid)

        if kind in ("characterspine", "role"):
            if leaf == "assets_character_censor":
                rec = {
                    "name": "Steam Censor Overlay",
                    "character": "Steam Censor Overlay",
                    "kind": "censor",
                    "source": "starlust",
                }
            elif num is not None:
                rname = en_dict.get(f"ROLE_NAME_{num}")
                cname = en_dict.get(f"COSTUME_NAME_{num}")
                if not rname and cname:
                    base_rname = en_dict.get(f"ROLE_NAME_{num // 10}")
                    bchar = base_char_name(base_rname)
                    title = f"{bchar} · {cname}" if bchar else cname
                    disp = f"{title} (SD)" if kind == "role" else title
                    rec = {
                        "name": disp,
                        "character": bchar or cname,
                        "skin": cname,
                        "kind": "sd" if kind == "role" else "costume",
                        "source": "starlust",
                    }
                    if bchar:
                        fam_key = bchar
                        fam_label = f"SD · {cname}" if kind == "role" else f"Costume · {cname}"
                        fam_sort = (2 if kind == "role" else 1, num, mid)
                elif rname:
                    bchar = base_char_name(rname)
                    ep = role_epithet(rname)
                    disp = f"{rname} (SD)" if kind == "role" else rname
                    rec = {
                        "name": disp,
                        "character": bchar,
                        "skin": ep or None,
                        "kind": "sd" if kind == "role" else "standing",
                        "source": "starlust",
                    }
                    fam_key = bchar
                    if kind == "characterspine":
                        fam_label = f"Standing · {ep}" if ep else "Standing"
                        fam_sort = (0, num, mid)
                    else:
                        fam_label = f"SD · {ep}" if ep else "SD"
                        fam_sort = (3, num, mid)
                else:
                    disp = f"SD Character {num}" if kind == "role" else f"Character {num}"
                    rec = {
                        "name": disp,
                        "character": disp,
                        "kind": "sd" if kind == "role" else "standing",
                        "source": "starlust",
                    }

        elif kind == "cgcharacterspine" and num is not None and len(code) > 2:
            role_num = int(code[:-2])
            cg_idx = int(code[-2:])
            rname = en_dict.get(f"ROLE_NAME_{role_num}")
            cname = en_dict.get(f"COSTUME_NAME_{role_num}")
            if not rname and cname:
                base_rname = en_dict.get(f"ROLE_NAME_{role_num // 10}")
                bchar = base_char_name(base_rname)
                rname = f"{bchar} · {cname}" if bchar else cname
            bchar = base_char_name(rname) if rname else f"Role {role_num}"
            hcg = en_dict.get(f"HCG_TITLE_{num}")
            disp = f"{rname or bchar} — {hcg}" if hcg else f"{rname or bchar} CG {cg_idx:02d}"
            rec = {
                "name": disp,
                "character": bchar,
                "skin": hcg or f"CG {cg_idx:02d}",
                "kind": "cg",
                "source": "starlust",
            }
            if rname:
                fam_key = bchar
                fam_label = f"CG · {hcg}" if hcg else f"CG {cg_idx:02d}"
                fam_sort = (2, num, mid)

        elif kind == "retinue" and num is not None:
            ename = en_dict.get(f"EQUIPMENT_NAME_{num}") or f"Retinue {num}"
            rec = {
                "name": f"{ename} (Retinue)",
                "character": ename,
                "kind": "retinue",
                "source": "starlust",
            }

        elif kind == "cg_mob" and code:
            mname = en_dict.get(f"CHARACTER_MOB_{code.zfill(3)}") or f"Mob {code}"
            rec = {
                "name": f"{mname} (CG)",
                "character": mname,
                "kind": "mob",
                "source": "starlust",
            }

        if rec:
            names[leaf] = rec
        if fam_key:
            fam_buckets[fam_key.lower()].append((fam_sort, fam_key, full_id, fam_label))

    families = []
    for _, entries in sorted(fam_buckets.items()):
        if len(entries) < 2:
            continue
        entries.sort(key=lambda x: x[0])
        display_char = entries[0][1]
        root_id = entries[0][2]
        members = [{"id": fid, "label": lbl} for _, _, fid, lbl in entries]
        families.append({
            "name": display_char,
            "root": root_id,
            "members": members,
        })

    return names, {"families": families}


def build_thumbnails(bundles, base_url, icon_bundles):
    import UnityPy

    sprites = {}
    for bname in icon_bundles:
        try:
            raw = http_get(f"{base_url}/{bname}", ua=UA_UNITY, timeout=60, retries=3)
            env = UnityPy.load(io.BytesIO(raw))
            for obj in env.objects:
                if getattr(getattr(obj, "type", None), "name", "") != "Sprite":
                    continue
                sp = obj.read()
                nm = getattr(sp, "m_Name", "") or ""
                if not nm:
                    continue
                # Prefer uncensored sprite over _Censor if both exist
                if nm.endswith("_Censor"):
                    continue
                sprites[nm] = sp
        except Exception as e:
            log(f"  ! icon bundle {bname}: {e}")

    os.makedirs(THUMBS_DIR, exist_ok=True)
    saved_keys = set()
    manifest = {}

    def ensure_webp(key, sprite):
        if key in saved_keys:
            return f"/thumbs/starlust/{key}.webp"
        out_path = os.path.join(THUMBS_DIR, f"{key}.webp")
        try:
            img = sprite.image.convert("RGBA")
            if max(img.size) > 256:
                img.thumbnail((256, 256))
            buf = io.BytesIO()
            img.save(buf, format="WEBP", quality=84, method=4)
            atomic_write_bytes(out_path, buf.getvalue())
            saved_keys.add(key)
            return f"/thumbs/starlust/{key}.webp"
        except Exception:
            return None

    for mid in sorted(bundles.keys()):
        kind, leaf, code, num = parse_model_meta(mid)
        full_id = "starlust/" + mid
        sp = None
        tkey = None

        if kind in ("characterspine", "role") and num is not None:
            for cand_name, cand_key in (
                (f"Icon_Role_{num:04d}", f"role_{num:04d}"),
                (f"Icon_Role_Costume_{num}", f"costume_{num}"),
                (f"Icon_Role_{num // 10:04d}", f"role_{num // 10:04d}"),
            ):
                if cand_name in sprites:
                    sp = sprites[cand_name]
                    tkey = cand_key
                    break
        elif kind == "cgcharacterspine" and num is not None and len(code) > 2:
            rnum = int(code[:-2])
            for cand_name, cand_key in (
                (f"Icon_Role_{rnum:04d}", f"role_{rnum:04d}"),
                (f"Icon_Role_Costume_{rnum}", f"costume_{rnum}"),
                (f"Icon_Role_{rnum // 10:04d}", f"role_{rnum // 10:04d}"),
            ):
                if cand_name in sprites:
                    sp = sprites[cand_name]
                    tkey = cand_key
                    break
        elif kind == "retinue" and num is not None:
            for cand_name, cand_key in (
                (f"Icon_Equipment_{num}1", f"equip_{num}"),
                (f"Icon_Equipment_{num:05d}", f"equip_{num}"),
            ):
                if cand_name in sprites:
                    sp = sprites[cand_name]
                    tkey = cand_key
                    break
        elif kind == "cg_mob" and code:
            cand_name = f"Icon_Mob_{code.zfill(3)}"
            if cand_name in sprites:
                sp = sprites[cand_name]
                tkey = f"mob_{code.zfill(3)}"

        if sp is not None and tkey:
            url = ensure_webp(tkey, sp)
            if url:
                manifest[full_id] = url

    atomic_write_json(THUMBS_MANIFEST, manifest)
    return len(manifest), len(saved_keys)


def refresh_metadata(cat, state, force=False):
    changed_meta = False
    lang_bundle = cat.get("lang_bundle")
    icon_bundles = cat.get("icon_bundles") or []

    need_names = (
        force
        or not os.path.exists(NAMES_PATH)
        or not os.path.exists(FAMILY_PATH)
        or state.get("lang_bundle") != lang_bundle
    )
    if lang_bundle and need_names:
        log(f"Star Lust: memuat kamus EN dari {lang_bundle} ...")
        en_dict = parse_en_localization(cat["base_url"], lang_bundle)
        names, fam = build_names_and_families(cat["bundles"], en_dict)
        atomic_write_json(NAMES_PATH, names)
        atomic_write_json(FAMILY_PATH, fam)
        log(f"  nama EN: {len(names)} model, {len(fam['families'])} family")
        changed_meta = True

    need_thumbs = (
        force
        or not os.path.exists(THUMBS_MANIFEST)
        or state.get("icon_bundles") != icon_bundles
    )
    if icon_bundles and need_thumbs:
        log(f"Star Lust: membangun thumbnail WebP dari {len(icon_bundles)} bundle ikon ...")
        n_mapped, n_files = build_thumbnails(cat["bundles"], cat["base_url"], icon_bundles)
        log(f"  thumbnail: {n_mapped} model dipetakan ({n_files} file WebP unik)")
        changed_meta = True

    return changed_meta


def self_check():
    b1 = "characterspine_assets_character_00000101_e25fb57160695f4cd96b506e4553b285.bundle"
    b2 = "cgcharacterspine_assets_cgcharacter_00003701_826bd2c4ff57972cb041c1520d74e37f.bundle"
    b3 = "role_assets_role_000001_4b13f1c58c966b369c2d7213359742b5.bundle"
    b4 = "retinue_assets_retinue_3001_a992ed45f72ff53a1d2014c6cdfa2d7c.bundle"
    b5 = "cg_mob_assets_cg_mob_048_284df12accd8b6234b60a4dc448fd171.bundle"
    assert model_id(b1) == "characterspine/assets_character_00000101", model_id(b1)
    assert model_id(b2) == "cgcharacterspine/assets_cgcharacter_00003701", model_id(b2)
    assert model_id(b3) == "role/assets_role_000001", model_id(b3)
    assert model_id(b4) == "retinue/assets_retinue_3001", model_id(b4)
    assert model_id(b5) == "cg_mob/assets_cg_mob_048", model_id(b5)
    assert all(is_spine_bundle(b) for b in (b1, b2, b3, b4, b5))
    assert not is_spine_bundle("cg_role_assets_cg_role_000001_4e3a34990df261dcff021b9749de0ad1.bundle")
    print("self-check OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--refresh-meta", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-publish", action="store_true")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    state = load_state()
    cat = fetch_live_catalog(state)
    bundles = cat["bundles"]

    if args.refresh_meta:
        refresh_metadata(cat, state, force=True)
        if not args.skip_publish:
            state["lang_bundle"] = cat["lang_bundle"]
            state["icon_bundles"] = cat["icon_bundles"]
            state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            save_state(state)
        print(json.dumps({"ok": True, "refreshed_meta": True, "expected": len(bundles)}))
        return 0

    if not state.get("items") and not args.skip_publish:
        items = bootstrap_items(bundles, args.out)
        if items:
            state = {
                "apk_version": cat["apk_version"],
                "app_version": cat["app_version"],
                "catalog_hash_file": cat["catalog_hash_file"],
                "res_version": cat["res_version"],
                "catalog_hash": cat["catalog_hash"],
                "lang_bundle": state.get("lang_bundle"),
                "icon_bundles": state.get("icon_bundles"),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "items": items,
            }
            save_state(state)

    d = diff_catalog(bundles, state, args.out)
    ver_label = f"{cat['res_version']} (apk {cat['apk_version']})"

    if args.check or not args.apply:
        meta_missing = (
            not os.path.exists(NAMES_PATH)
            or not os.path.exists(FAMILY_PATH)
            or not os.path.exists(THUMBS_MANIFEST)
        )
        print(json.dumps({
            "ok": True,
            "changed": bool(d["to_fetch"] or d["removed"] or meta_missing),
            "version": ver_label,
            "expected": len(bundles),
            "have": d["have"],
            "new": len(d["new"]),
            "updated": len(d["updated"]),
            "removed": len(d["removed"]),
        }))
        return 0

    targets = sorted(bundles.keys()) if args.force else list(d["to_fetch"])
    if args.limit > 0:
        targets = targets[: args.limit]

    os.makedirs(args.out, exist_ok=True)
    log(f"Star Lust {ver_label}: {len(targets)}/{len(bundles)} bundle untuk diunduh")

    items = dict(state.get("items") or {})
    new_ids = []
    written = 0
    errors = []

    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(extract_bundle, mid, bundles[mid], cat["base_url"], args.out): mid
                for mid in targets
            }
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                mid = futs[fut]
                done += 1
                try:
                    nfiles = fut.result()
                    is_new = mid not in items
                    items[mid] = bundles[mid]
                    if nfiles > 0:
                        written += 1
                        if is_new:
                            new_ids.append("starlust/" + mid)
                    if done % 10 == 0 or done == len(targets):
                        log(f"  progres {done}/{len(targets)} (ditulis: {written}, gagal: {len(errors)})")
                except Exception as e:
                    errors.append({"id": mid, "error": str(e)})
                    log(f"  ! {mid}: {e}")

    for mid in d["removed"]:
        items.pop(mid, None)

    if not args.skip_publish:
        refresh_metadata(cat, state, force=bool(args.force or targets))
        save_state({
            "apk_version": cat["apk_version"],
            "app_version": cat["app_version"],
            "catalog_hash_file": cat["catalog_hash_file"],
            "res_version": cat["res_version"],
            "catalog_hash": cat["catalog_hash"],
            "lang_bundle": cat["lang_bundle"],
            "icon_bundles": cat["icon_bundles"],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "items": items,
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "version": ver_label,
        "written": written,
        "new": len(new_ids),
        "new_ids": new_ids,
        "errors": errors[:20],
        "out": args.out,
    }))
    return 0 if not errors else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        sys.exit(1)
