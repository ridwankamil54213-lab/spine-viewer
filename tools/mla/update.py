#!/usr/bin/env python3
"""Pembaru Mobile Legends: Adventure (com.moonton.mobilehero) — Spine 3.8.99.

Sumber: CDN publik resmi Moonton (`akmcdn.mbheroes.com`, fallback `alxcdn` /
`wscdn`) tanpa login, emulator, ataupun Frida.

Rantai ekstraksi:
  1. Probe versi aktif pada `ios_res_version/<ver>/resList.zip` (kelipatan `.0`,
     saat ini 720.0) beserta `res_version/<ver>/resList.zip` untuk tabel DB Lua
     dan fallback tekstur.
  2. Pilih target Spine 3.6.53 kategori karakter:
       - `story/*`       -> `story_<stem>`
       - `skin/*`        -> `skin_<stem>` (kecuali kartu bingkai `hero_blue/gold/purple/red`)
       - `heroSpine/*`   -> `hero_<rel>` (kecuali `*_effect`)
       - `dynamichead/*` -> `head_<stem>`
  3. Dekripsi kontainer `Antm` (flag 2: XOR 128 byte awal dengan `0xEA`; flag 1:
     AES-128-CBC kunci `libagame.so`; lalu `lmF@` LZMA atau gzip).
  4. Dekode tekstur `PKM 20` (ETC2 RGBA/RGB/RGBA1) / `PKM 10` (ETC1 + `_alpha`) /
     PNG menjadi RGBA PNG straight-alpha (`pmaDefault: false`), tulis `.atlas`
     berhalaman `.png`, dan konversi `.skel` 3.6.53 -> 3.8.99 biner dengan
     `spine-converter`.
  5. Dekode tabel Lua 5.1 `.mt` (`TDSoldier`, `HeroSkinMain`, `HeroSkinPaint`,
     `clientDBTextEn`) untuk nama karakter/skin bahasa Inggris, pengelompokan
     family, dan thumbnail potret resmi (`res/HeroSkin/*`, `res/heroIcon/*`).

Pemakaian:
    /srv/venv-spine/bin/python tools/mla/update.py --check
    /srv/venv-spine/bin/python tools/mla/update.py --apply
    /srv/venv-spine/bin/python tools/mla/update.py --apply --offline
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import gc
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.environ.get("MLA_OUT", os.path.join(ROOT, "assets", "mla"))
DATA = os.path.join(ROOT, "data")
THUMBS = os.environ.get("MLA_THUMBS", os.path.join(ROOT, "public", "thumbs", "mla"))
CACHE = os.environ.get("MLA_CACHE", "/srv/spine-assets/mla")
STATE_FILE = os.path.join(DATA, "mla-update-state.json")
NAMES_FILE = os.path.join(DATA, "mla-names.json")
FAMILY_FILE = os.path.join(DATA, "mla-family.json")
MANIFEST_FILE = os.path.join(THUMBS, "_manifest.json")
CONVERTER = os.environ.get(
    "SPINE_CONVERTER",
    "/opt/spine-converter/spine-converter-1.1.0-linux-x64/bin/spine-converter",
)

CDN_HOSTS = [
    "http://akmcdn.mbheroes.com",
    "http://alxcdn.mbheroes.com",
    "http://wscdn.mbheroes.com",
]
HEADERS = {"User-Agent": "Mozilla/5.0"}

DEFAULT_VERSION = "720.0"
EXTRACT_WORKERS = 16
THUMB_WORKERS = 16

ANTM_MAGIC = b"Antm"
ANTM_AES_KEY = bytes.fromhex("f5a193d50ade553e9835595f5cd75ddd")
ANTM_AES_IV = b"\x00" * 16
ANTM_SIZE_XOR = 0xABCDEF
ANTM_XOR_BYTE = 0xEA
ANTM_XOR_LEN = 128

LMF_MAGIC = b"lmF@"
LMF_LEN_XOR = 0x3EA
LMF_HDR_XOR = 0xEC

SKIN_SKIP_STEMS = {"hero_blue", "hero_gold", "hero_purple", "hero_red"}
PAGE_RE = re.compile(r"\.(pkm|png|webp|jpe?g)$", re.I)
RESLIST_ENTRY_RE = re.compile(r'\["([^"]+)"\]=\{md5="([0-9a-f]+)"')

# Alias stem lama / singkatan story & dynamichead yang tidak tertulis di HeroSkinPaint
MANUAL_HERO_STEM_ALIASES = {
    "jiyankalimeita": 7350,   # Helia Karihmet
    "ur_xingmeng": 7390,      # Singularity Lunox
    "feiersi_s": 230,         # Valir
    "orl_a1": 330,            # Aurora
    "tgre": 100,              # Tigreal
    "ydl": 210,               # Eudora
    "akx": 960,               # Akashic
    "akxwl": 960,             # Akashic
    "akexia_female": 960,     # Akashic
    "akexiaxuzhang": 960,     # Akashic
    "annaakx": 7060,          # Anna
    "aisitesi_a2_juqing": 340,  # Estes
    "chaoheleila_null": 7090,   # Mecha Layla
    "hali_yanisi": 220,         # Harley
    "kanbanniang": 320,         # Angela
}

DB_MODULES = {
    "TDSoldier": "lua/common/data/db/TDSoldier",
    "HeroSkinMain": "lua/common/data/db/HeroSkinMain",
    "HeroSkinPaint": "lua/common/data/db/HeroSkinPaint",
    "clientDBTextEn": "lua/common/data/db/language/clientDBTextEn",
}


def _log(msg):
    """Tulis log progres ber-timestamp ke stderr agar stdout tetap JSON bersih."""
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get_cdn(rel_path, tries=3, timeout=60):
    """Unduh path relatif dari host CDN utama dengan fallback ke mirror."""
    rel = rel_path.lstrip("/")
    last = None
    for i in range(tries):
        host = CDN_HOSTS[i % len(CDN_HOSTS)]
        url = f"{host}/{rel}"
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.8 * (i + 1))
    raise RuntimeError(f"GET gagal {rel}: {last}")


def http_head_ok(url, timeout=4):
    """Cek cepat ketersediaan URL via HTTP HEAD."""
    try:
        req = urllib.request.Request(url, method="HEAD", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def write_bytes_atomic(path, data):
    """Tulis berkas biner secara atomik via berkas .part unik per thread."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.part"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def write_json_atomic(path, payload):
    """Tulis berkas JSON secara atomik via berkas .part unik per thread."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.part"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def load_state():
    """Muat state JSON sebelumnya jika ada."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(d):
    """Simpan state JSON secara atomik."""
    write_json_atomic(STATE_FILE, d)


def cleanup_part_files(root_dir):
    """Hapus berkas/folder .part/.old sisa eksekusi sebelumnya."""
    if not os.path.isdir(root_dir):
        return
    for name in os.listdir(root_dir):
        if name.endswith((".part", ".old")):
            p = os.path.join(root_dir, name)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except OSError:
                    pass


# --------------------------------------------------------------------------
# Antm decryption + Lua 5.1 DB table evaluation
# --------------------------------------------------------------------------
def _uncompress_payload(buf):
    """Dekompresi payload `lmF@` (LZMA raw+header) atau gzip bila ada."""
    if len(buf) > 13 and buf[:4] == LMF_MAGIC:
        out_len = struct.unpack_from("<I", buf, 10)[0] ^ LMF_LEN_XOR
        props = bytes([buf[4], buf[5], buf[6], buf[7] ^ 0x05, buf[8]])
        body = bytearray(buf[14:])
        for i in range(min(16, out_len, len(body))):
            body[i] ^= LMF_HDR_XOR
        return lzma.decompress(
            props + struct.pack("<Q", out_len) + bytes(body),
            format=lzma.FORMAT_ALONE,
        )
    if buf[:2] == b"\x1f\x8b":
        return zlib.decompress(buf, 16 + zlib.MAX_WBITS)
    return buf


def decrypt_antm(data):
    """Dekripsi kontainer `Antm` (flag 1 AES-128-CBC / flag 2 XOR 128 byte)."""
    if data[:4] != ANTM_MAGIC or len(data) <= 16:
        return data
    flag = data[4]
    size = struct.unpack_from("<I", data, 8)[0] ^ ANTM_SIZE_XOR
    if flag == 2:
        body = bytearray(data[16 : 16 + size])
        for i in range(min(ANTM_XOR_LEN, len(body))):
            body[i] ^= ANTM_XOR_BYTE
        return _uncompress_payload(bytes(body))
    if flag == 1:
        from Crypto.Cipher import AES  # noqa: PLC0415

        enc = data[16:]
        enc = enc[: (len(enc) // 16) * 16]
        plain = AES.new(ANTM_AES_KEY, AES.MODE_CBC, ANTM_AES_IV).decrypt(enc)[:size]
        return _uncompress_payload(plain)
    raise ValueError(f"flag Antm tidak dikenal: {flag}")


def _parse_lua51(data):
    """Urai chunk bytecode Lua 5.1 root untuk tabel data statis."""
    if data[:5] != b"\x1bLuaQ":
        raise ValueError("bukan bytecode Lua 5.1")
    pos = 12

    def r_int():
        nonlocal pos
        v = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        return v

    def r_num():
        nonlocal pos
        v = struct.unpack_from("<d", data, pos)[0]
        pos += 8
        return v

    def r_str():
        nonlocal pos
        n = r_int()
        if n == 0:
            return None
        s = data[pos : pos + n - 1].decode("utf-8", "replace")
        pos += n
        return s

    def r_func():
        nonlocal pos
        _ = r_str()
        _l1, _l2 = r_int(), r_int()
        pos += 4
        nc = r_int()
        code = struct.unpack_from(f"<{nc}I", data, pos)
        pos += nc * 4
        nk = r_int()
        consts = []
        for _ in range(nk):
            t = data[pos]
            pos += 1
            if t == 0:
                consts.append(None)
            elif t == 1:
                consts.append(bool(data[pos]))
                pos += 1
            elif t == 3:
                consts.append(r_num())
            elif t == 4:
                consts.append(r_str())
            else:
                raise ValueError(f"tipe konstanta Lua tidak dikenal: {t}")
        np = r_int()
        protos = [r_func() for _ in range(np)]
        nl = r_int()
        pos += nl * 4
        nloc = r_int()
        for _ in range(nloc):
            r_str()
            r_int()
            r_int()
        nup = r_int()
        for _ in range(nup):
            r_str()
        return {"code": code, "consts": consts, "protos": protos}

    return r_func()


def eval_lua_db_table(data):
    """Evaluasi bytecode tabel DB Moonton dengan permutasi opcode `libagame.so`."""
    p = _parse_lua51(data)
    code, k_arr = p["code"], p["consts"]
    regs = [None] * 256
    glob = {}

    def rk(v):
        return k_arr[v - 256] if v >= 256 else regs[v]

    pc = 0
    while pc < len(code):
        inst = code[pc]
        pc += 1
        op = inst & 0x3F
        a = (inst >> 6) & 0xFF
        c = (inst >> 14) & 0x1FF
        b = (inst >> 23) & 0x1FF
        bx = (inst >> 14) & 0x3FFFF

        if op == 18:  # LOADK
            regs[a] = k_arr[bx]
        elif op == 32:  # GETGLOBAL
            regs[a] = glob.get(k_arr[bx], k_arr[bx])
        elif op == 30:  # SETGLOBAL
            glob[k_arr[bx]] = regs[a]
        elif op == 35:  # NEWTABLE
            regs[a] = {}
        elif op == 4:  # SETTABLE
            if isinstance(regs[a], dict):
                regs[a][rk(b)] = rk(c)
        elif op == 16:  # SETLIST
            if c == 0:
                c = code[pc]
                pc += 1
            base = (c - 1) * 50
            if isinstance(regs[a], dict):
                for i in range(1, b + 1):
                    regs[a][base + i] = regs[a + i]
        elif op == 14:  # RETURN
            break
    return glob


def unpack_switch_table(tbl):
    """Konversi tabel berindeks kolom `switch` menjadi dict `{row_id: {col: val}}`."""
    sw = tbl.get("switch")
    if not isinstance(sw, dict):
        return tbl
    cols = {int(v): k for k, v in sw.items() if isinstance(v, (int, float))}
    out = {}
    for rid, row in tbl.items():
        if rid == "switch" or not isinstance(row, dict):
            continue
        key = int(rid) if isinstance(rid, float) and rid.is_integer() else rid
        out[key] = {cols.get(idx, idx): val for idx, val in row.items()}
    return out


# --------------------------------------------------------------------------
# Version discovery & catalog
# --------------------------------------------------------------------------
def resolve_latest_version(override_ver=None, offline=False, saved=None):
    """Temukan versi `ios_res_version` terbaru di CDN (`720.0`, `722.0`, ...)."""
    saved = saved or {}
    if override_ver:
        return override_ver.strip()
    if offline:
        return str(saved.get("clientVersion") or DEFAULT_VERSION)

    saved_ver = str(saved.get("clientVersion") or DEFAULT_VERSION)
    try:
        base_maj = max(int(float(saved_ver)), int(float(DEFAULT_VERSION)))
    except ValueError:
        base_maj = int(float(DEFAULT_VERSION))

    cands = [f"{n}.0" for n in range(base_maj + 10, max(700, base_maj - 2) - 1, -1)]
    probe_urls = [
        (ver, f"{CDN_HOSTS[0]}/ios_res_version/{ver}/resList.zip")
        for ver in cands
    ]
    with cf.ThreadPoolExecutor(max_workers=12) as ex:
        hits = list(ex.map(lambda it: (it[0], http_head_ok(it[1], timeout=2.5)), probe_urls))
    for ver, ok in hits:
        if ok:
            return ver

    # Fallback ke mirror kedua bila host utama gagal merespon HEAD
    for ver in (saved_ver, DEFAULT_VERSION):
        for host in CDN_HOSTS[1:]:
            if http_head_ok(f"{host}/ios_res_version/{ver}/resList.zip"):
                return ver
    return saved_ver or DEFAULT_VERSION


def fetch_reslist(kind, ver, offline=False):
    """Unduh/baca cache `resList.zip` untuk `ios_res_version` atau `res_version`."""
    os.makedirs(CACHE, exist_ok=True)
    cache_lua = os.path.join(CACHE, f"resList_{kind}_{ver}.lua")
    if os.path.exists(cache_lua) and os.path.getsize(cache_lua) > 10000:
        with open(cache_lua, encoding="utf-8", errors="replace") as f:
            txt = f.read()
    elif offline:
        raise RuntimeError(f"offline: resList cache belum ada ({cache_lua})")
    else:
        zbytes = http_get_cdn(f"{kind}/{ver}/resList.zip", tries=3, timeout=60)
        zf = zipfile.ZipFile(io.BytesIO(zbytes))
        txt = zf.read(zf.namelist()[0]).decode("utf-8", "replace")
        write_bytes_atomic(cache_lua, txt.encode("utf-8"))

    entries = dict(RESLIST_ENTRY_RE.findall(txt))
    ci_entries = {k.lower(): k for k in entries}
    return entries, ci_entries


def build_target_catalog(ios_entries, and_entries):
    """Kumpulkan seluruh model target (`story`, `skin`, `heroSpine`, `dynamichead`)."""
    targets = []
    seen = set()
    by_dir = {}
    for p, m in sorted(ios_entries.items()):
        by_dir.setdefault(os.path.dirname(p), []).append((os.path.basename(p), m))

    cat_specs = [
        ("story", "story_"),
        ("skin", "skin_"),
        ("heroSpine", "hero_"),
        ("dynamichead", "head_"),
    ]
    for cat, prefix in cat_specs:
        base_dir = f"ios/anim/spine/3.6.x/{cat}/"
        for path, skel_md5 in sorted(ios_entries.items()):
            if not path.startswith(base_dir) or not path.endswith(".skel.bytes"):
                continue
            rel = path[len(base_dir) : -len(".skel.bytes")]
            if cat == "skin" and rel in SKIN_SKIP_STEMS:
                continue
            if cat == "heroSpine" and rel.endswith("_effect"):
                continue

            atlas_path = path[:-len(".skel.bytes")] + ".atlas.txt"
            if atlas_path not in ios_entries:
                continue

            slug = prefix + rel.replace("/", "_")
            if slug in seen:
                continue
            seen.add(slug)

            # Gabungkan MD5 semua berkas terkait di direktori stem (skel, atlas, tekstur)
            stem_dir = os.path.dirname(path)
            stem_base = os.path.basename(rel)
            tex_md5s = [
                f"{fn}:{m}"
                for fn, m in by_dir.get(stem_dir, ())
                if fn.startswith(stem_base) and fn.endswith((".pkm", ".png", ".jpg"))
            ]

            and_base = "android/" + path[len("ios/") : -len(".skel.bytes")]
            comp_src = f"{skel_md5}|{ios_entries[atlas_path]}|" + ",".join(tex_md5s)
            comp_hash = hashlib.sha256(comp_src.encode("utf-8")).hexdigest()[:24]

            targets.append({
                "folder": slug,
                "category": cat,
                "stem": rel,
                "ios_base": path[:-len(".skel.bytes")],
                "and_base": and_base,
                "hash": comp_hash,
            })

    targets.sort(key=lambda e: e["folder"])
    digest_src = "\n".join(f"{e['folder']}\t{e['hash']}" for e in targets).encode("utf-8")
    catalog_hash = hashlib.sha256(digest_src).hexdigest()
    return targets, catalog_hash


# --------------------------------------------------------------------------
# Atlas, texture decoding & Spine 3.6 -> 3.8.99 conversion
# --------------------------------------------------------------------------
def rewrite_atlas_and_pages(atlas_text):
    """Tulis ulang halaman `.pkm` -> `.png` serta format -> `RGBA8888`.

    Mengembalikan `(rewritten_text, [(orig_page_name, out_png_name), ...])`.
    """
    lines = atlas_text.splitlines(True)
    out_lines = []
    pages = []
    seen_pages = set()
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not s or ln[:1].isspace() or ":" in s or not PAGE_RE.search(s):
            if re.match(r"^\s*format:\s*(?:ETC2|ETC1?|RGBA8888)\s*$", s, re.I):
                indent = ln[: len(ln) - len(ln.lstrip())]
                eol = "\n" if ln.endswith("\n") else ""
                out_lines.append(f"{indent}format: RGBA8888{eol}")
            else:
                out_lines.append(ln)
            continue

        nxt = next(
            (lines[j].strip() for j in range(idx + 1, min(len(lines), idx + 5)) if lines[j].strip()),
            "",
        )
        if not re.match(r"^(?:size|format|filter|repeat):", nxt, re.I):
            out_lines.append(ln)
            continue

        orig_base = os.path.basename(s.replace("\\", "/"))
        stem, ext = os.path.splitext(orig_base)
        out_name = f"{stem}.png" if ext.lower() == ".pkm" else orig_base
        out_name = re.sub(r"\s+", "_", out_name)
        out_lines.append(ln.replace(s, out_name, 1))
        if (orig_base, out_name) not in seen_pages:
            seen_pages.add((orig_base, out_name))
            pages.append((orig_base, out_name))

    return "".join(out_lines), pages


def folder_is_complete(dest):
    """Cek apakah folder model punya `.skel`/`.json`, `.atlas`, dan seluruh PNG halaman."""
    if not os.path.isdir(dest):
        return False
    files = os.listdir(dest)
    atlases = [f for f in files if f.lower().endswith(".atlas")]
    skels = [f for f in files if f.lower().endswith((".skel", ".json"))]
    if not atlases or not skels:
        return False
    if all(os.path.getsize(os.path.join(dest, f)) == 0 for f in skels):
        return False
    try:
        with open(os.path.join(dest, atlases[0]), encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except Exception:  # noqa: BLE001
        return False
    _, pages = rewrite_atlas_and_pages(txt)
    if not pages:
        return False
    for _, png_name in pages:
        pp = os.path.join(dest, png_name)
        if not os.path.exists(pp) or os.path.getsize(pp) <= 100:
            return False
    return True


def fetch_cdn_asset(rel_path, ver_prefix, ver, expected_md5=None, offline=False):
    """Ambil byte mentah dari cache lokal (`CACHE/raw/`) atau unduh dari CDN."""
    rel = rel_path.lstrip("/")
    cp = os.path.join(CACHE, "raw", rel)
    if os.path.exists(cp) and os.path.getsize(cp) > 0:
        with open(cp, "rb") as f:
            raw = f.read()
        if offline or not expected_md5 or hashlib.md5(raw).hexdigest() == expected_md5:
            return raw

    if offline:
        raise RuntimeError(f"offline: berkas belum ada di cache ({rel})")

    raw = http_get_cdn(f"{ver_prefix}/{ver}/{rel}", tries=3, timeout=60)
    write_bytes_atomic(cp, raw)
    return raw


def _resolve_entry_path(entries, ci_entries, wanted):
    """Cari path di manifest (persis atau case-insensitive)."""
    if wanted in entries:
        return wanted
    return ci_entries.get(wanted.lower())


def decode_texture_to_png(raw_bytes, out_png, alpha_raw=None):
    """Dekode `PKM 20` (ETC2), `PKM 10` (ETC1 + alpha), atau PNG mentah ke PNG RGBA."""
    import texture2ddecoder  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    if raw_bytes[:4] == b"PKM " and len(raw_bytes) >= 16:
        magic, ver, fmt, ew, eh, w, h = struct.unpack_from(">4s2sHHHHH", raw_bytes, 0)
        payload = raw_bytes[16:]
        if ver == b"20":
            if fmt == 3:
                rgba = texture2ddecoder.decode_etc2a8(payload, ew, eh)
            elif fmt == 1:
                rgba = texture2ddecoder.decode_etc2(payload, ew, eh)
            elif fmt == 4:
                rgba = texture2ddecoder.decode_etc2a1(payload, ew, eh)
            elif fmt == 0:
                rgba = texture2ddecoder.decode_etc1(payload, ew, eh)
            else:
                raise ValueError(f"format PKM 20 tidak didukung: {fmt}")
            im = Image.frombytes("RGBA", (ew, eh), rgba, "raw", "BGRA")
        elif ver == b"10":
            rgba = texture2ddecoder.decode_etc1(payload, ew, eh)
            im = Image.frombytes("RGBA", (ew, eh), rgba, "raw", "BGRA")
            if alpha_raw and alpha_raw[:4] == b"PKM " and len(alpha_raw) >= 16:
                _, _, _, aew, aeh, _, _ = struct.unpack_from(">4s2sHHHHH", alpha_raw, 0)
                araw = texture2ddecoder.decode_etc1(alpha_raw[16:], aew, aeh)
                aim = Image.frombytes("RGBA", (aew, aeh), araw, "raw", "BGRA")
                if aim.size != im.size:
                    aim = aim.resize(im.size, Image.Resampling.BILINEAR)
                r, g, b, _ = im.split()
                a_ch, _, _, _ = aim.split()
                im = Image.merge("RGBA", (r, g, b, a_ch))
                aim.close()
        else:
            raise ValueError(f"versi PKM tidak didukung: {ver!r}")

        if 0 < w <= ew and 0 < h <= eh and (w, h) != (ew, eh):
            im = im.crop((0, 0, w, h))
        im.save(out_png, "PNG", compress_level=2)
        im.close()
        return

    im = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    im.save(out_png, "PNG", compress_level=2)
    im.close()


def extract_model(entry, ver, ios_entries, ios_ci, and_entries, and_ci, offline, saved_hashes, force=False):
    """Unduh, dekripsi, dekode tekstur, dan konversi satu model MLA ke Spine 3.8.99."""
    folder = entry["folder"]
    bhash = entry["hash"]
    dest = os.path.join(OUT, folder)
    stage = os.path.join(OUT, f"{folder}.part")

    if not force and folder_is_complete(dest) and (offline or saved_hashes.get(folder) == bhash):
        return (folder, "cached", bhash, None)

    try:
        ios_skel = entry["ios_base"] + ".skel.bytes"
        ios_atlas = entry["ios_base"] + ".atlas.txt"
        skel_raw = fetch_cdn_asset(ios_skel, "ios_res_version", ver, ios_entries.get(ios_skel), offline=offline)
        atlas_raw = fetch_cdn_asset(ios_atlas, "ios_res_version", ver, ios_entries.get(ios_atlas), offline=offline)
        skel_dec = decrypt_antm(skel_raw)
        atlas_dec = decrypt_antm(atlas_raw).decode("utf-8", "replace")

        fixed_atlas, pages = rewrite_atlas_and_pages(atlas_dec)
        if not pages:
            return (folder, None, None, f"{folder}: atlas tidak memuat halaman gambar")

        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage, exist_ok=True)

        stem_name = os.path.basename(entry["stem"])
        atlas_out = os.path.join(stage, f"{stem_name}.atlas")
        with open(atlas_out, "w", encoding="utf-8") as f:
            f.write(fixed_atlas)

        ios_dir = os.path.dirname(entry["ios_base"])
        and_dir = os.path.dirname(entry["and_base"])

        for orig_page, out_png_name in pages:
            out_png = os.path.join(stage, out_png_name)
            cand_ios = _resolve_entry_path(ios_entries, ios_ci, f"{ios_dir}/{orig_page}")
            if cand_ios:
                tex_raw = fetch_cdn_asset(cand_ios, "ios_res_version", ver, ios_entries.get(cand_ios), offline=offline)
                tex_dec = decrypt_antm(tex_raw)
                decode_texture_to_png(tex_dec, out_png)
                continue

            cand_and = _resolve_entry_path(and_entries, and_ci, f"{and_dir}/{orig_page}")
            if not cand_and:
                return (folder, None, None, f"{folder}: halaman tekstur tidak ditemukan di manifest ({orig_page})")

            tex_raw = fetch_cdn_asset(cand_and, "res_version", ver, and_entries.get(cand_and), offline=offline)
            tex_dec = decrypt_antm(tex_raw)
            alpha_dec = None
            if orig_page.lower().endswith(".pkm"):
                alpha_want = f"{and_dir}/{orig_page[:-4]}_alpha.pkm"
                cand_alpha = _resolve_entry_path(and_entries, and_ci, alpha_want)
                if cand_alpha:
                    araw = fetch_cdn_asset(cand_alpha, "res_version", ver, and_entries.get(cand_alpha), offline=offline)
                    alpha_dec = decrypt_antm(araw)
            decode_texture_to_png(tex_dec, out_png, alpha_raw=alpha_dec)

        raw_skel = os.path.join(stage, f"{stem_name}.36.skel")
        out_skel = os.path.join(stage, f"{stem_name}.skel")
        with open(raw_skel, "wb") as f:
            f.write(skel_dec)

        proc = subprocess.run(
            [CONVERTER, "convert", raw_skel, out_skel, "--to", "3.8.99", "--binary", "--atlas", atlas_out],
            capture_output=True,
            text=True,
        )
        if proc.returncode not in (0, 3) or not os.path.exists(out_skel) or os.path.getsize(out_skel) == 0:
            if os.path.exists(out_skel):
                os.remove(out_skel)
            out_json = os.path.join(stage, f"{stem_name}.json")
            proc_j = subprocess.run(
                [CONVERTER, "convert", raw_skel, out_json, "--to", "3.8.99", "--json", "--atlas", atlas_out],
                capture_output=True,
                text=True,
            )
            if proc_j.returncode not in (0, 3) or not os.path.exists(out_json) or os.path.getsize(out_json) == 0:
                err = (proc.stderr or proc_j.stderr or "").strip().splitlines()[:1]
                return (folder, None, None, f"{folder}: konversi 3.8 gagal ({proc.returncode}): {err}")
        os.remove(raw_skel)

        if not folder_is_complete(stage):
            return (folder, None, None, f"{folder}: hasil staging tidak lengkap")

        old_dir = os.path.join(OUT, f"{folder}.old")
        shutil.rmtree(old_dir, ignore_errors=True)
        if os.path.exists(dest):
            os.replace(dest, old_dir)
        os.replace(stage, dest)
        shutil.rmtree(old_dir, ignore_errors=True)
        return (folder, "extracted", bhash, None)
    except Exception as e:  # noqa: BLE001
        return (folder, None, None, f"{folder}: {str(e)[:160]}")
    finally:
        shutil.rmtree(stage, ignore_errors=True)


# --------------------------------------------------------------------------
# Metadata (EN names, families) & official portrait thumbnails
# --------------------------------------------------------------------------
def load_db_tables(ver, and_entries, offline=False):
    """Unduh/muat cache tabel Lua DB (`TDSoldier`, `HeroSkinMain`, `HeroSkinPaint`, `clientDBTextEn`)."""
    tables = {}
    for name, mod in DB_MODULES.items():
        h = hashlib.md5(mod.encode("utf-8")).hexdigest()
        rel = f"{h[0]}/{h}.mt"
        md5 = and_entries.get(rel)
        if not md5 and not offline:
            raise RuntimeError(f"modul DB tidak ada di resList: {mod} ({rel})")
        cache_luac = os.path.join(CACHE, "db", f"{name}_{md5 or 'cached'}.luac")
        if os.path.exists(cache_luac) and os.path.getsize(cache_luac) > 0:
            with open(cache_luac, "rb") as f:
                dec = f.read()
        else:
            raw = fetch_cdn_asset(rel, "res_version", ver, md5, offline=offline)
            dec = decrypt_antm(raw)
            write_bytes_atomic(cache_luac, dec)
        glob = eval_lua_db_table(dec)
        if name == "clientDBTextEn":
            tables[name] = glob
        else:
            tables[name] = unpack_switch_table(glob[name])
    return tables


def _clean_text(s):
    if not isinstance(s, str):
        return ""
    s = s.strip()
    if not s or s.startswith("STRID_") or s == "Test String":
        return ""
    return s


def _format_fallback_title(slug):
    parts = [p for p in re.split(r"[_\-]+", slug) if p]
    return " ".join(p.upper() if len(p) <= 3 and p.isupper() else p.capitalize() for p in parts) or slug


def _strip_variant_suffix(stem):
    """Strip akhiran varian kostum/pose agar bisa dicocokkan ke hero dasar."""
    s = stem
    for pat in (
        r"_s\d+$",
        r"_a\d+(?:_\d+)?$",
        r"_b\d+(?:_\d+)?$",
        r"_s$",
        r"_left$",
        r"_bianshen(?:_[ab]\d+)?$",
        r"_xyy$",
        r"_hutou(?:_[ab]\d+)?$",
        r"_zhaoohuangwu$",
        r"_chengyingjian$",
        r"_\d+$",
    ):
        s2 = re.sub(pat, "", s, flags=re.I)
        if s2 != s:
            return s2
    return s


def build_metadata_and_names(installed_folders, tables, source_label):
    """Bangun `mla-names.json`, `mla-family.json`, serta petunjuk thumbnail per folder."""
    soldiers = tables["TDSoldier"]
    skins = tables["HeroSkinMain"]
    paints = tables["HeroSkinPaint"]
    en = tables["clientDBTextEn"]

    hero_names = {}
    hero_def_pic = {}
    for hid, rec in sorted(soldiers.items()):
        if not isinstance(hid, int):
            continue
        nm = _clean_text(en.get(rec.get("name", ""), ""))
        if nm:
            hero_names[hid] = nm

    # Cari skin default (iRarity == 1) untuk tiap hero sebagai fallback thumbnail
    for sid, sk in sorted(skins.items()):
        if not isinstance(sid, int):
            continue
        hid = int(sk.get("iHeroBaseID") or 0)
        pic = str(sk.get("sPicture") or "").strip()
        if hid and pic and int(sk.get("iRarity") or 99) == 1 and hid not in hero_def_pic:
            hero_def_pic[hid] = (sid, pic)

    # Peta anim -> (pid, hid, skin_name, is_default, pic) dari HeroSkinPaint
    paint_by_anim_exact = {}
    paint_by_anim = {}
    paint_by_anim_ns = {}
    for pid, rec in sorted(paints.items()):
        if not isinstance(pid, int):
            continue
        hid = int(rec.get("iHeroBaseID") or 0)
        if hid not in hero_names:
            continue
        sk = skins.get(pid) or {}
        bshow = int(sk.get("bShow") or 0)
        rar = int(rec.get("iRarity") or sk.get("iRarity") or 99)
        sn = _clean_text(en.get(sk.get("sName", ""), ""))
        if "Skin - Grade" in sn:
            sn = ""
        pic = str(sk.get("sPicture") or "").strip()
        for k in ("anim", "animBg", "animBgBefore", "animBgBack"):
            v = str(rec.get(k) or "").strip()
            if not v:
                continue
            score = (1 if k == "anim" else 0, 1 if bshow == 1 else 0, 1 if rar == 1 else 0, 1 if sn else 0, -pid)
            info = (score, pid, hid, sn, rar == 1, pic)
            for mp, key in (
                (paint_by_anim_exact, v),
                (paint_by_anim, v.lower()),
                (paint_by_anim_ns, v.lower().replace("_", "")),
            ):
                cur = mp.get(key)
                if cur is None or score > cur[0]:
                    mp[key] = info

    # Peta heroSpine stem -> (hid, sid, skin_name, is_default) dari TDSoldier
    # Urutkan hid numerik kecil lebih dulu agar hero kanonik (<10000) menang atas entri uji/boss.
    hero_spine_map = {}
    hero_spine_ns = {}
    for hid, rec in sorted(
        soldiers.items(),
        key=lambda kv: (
            0 if isinstance(kv[0], int) and kv[0] < 10000 else 1,
            kv[0] if isinstance(kv[0], int) else 10**9,
            str(kv[0]),
        ),
    ):
        if hid not in hero_names:
            continue
        rs = str(rec.get("resourceNameSpine") or "").strip()
        if rs.startswith("heroSpine/") and "xiong_lihui" not in rs:
            rel = rs[len("heroSpine/") :].replace("/", "_").lower()
            base_stem = rs.split("/")[-1].lower()
            info = (hid, 0, "Default", True)
            hero_spine_map.setdefault(rel, info)
            hero_spine_map.setdefault(base_stem, info)
            hero_spine_ns.setdefault(base_stem.replace("_", ""), info)

        srs = str(rec.get("skinResourceNameSpine") or "").strip()
        for part in srs.split(";"):
            if ":" not in part:
                continue
            sid_s, sp = part.split(":", 1)
            if not sid_s.isdigit() or not sp.startswith("heroSpine/"):
                continue
            sid = int(sid_s)
            sk = skins.get(sid) or {}
            sn = _clean_text(en.get(sk.get("sName", ""), ""))
            if "Skin - Grade" in sn or not sn:
                sn = f"Skin {sid}"
            rel = sp[len("heroSpine/") :].replace("/", "_").lower()
            base_stem = sp.split("/")[-1].lower()
            info = (hid, sid, sn, False)
            hero_spine_map.setdefault(rel, info)
            hero_spine_map.setdefault(base_stem, info)
            hero_spine_ns.setdefault(base_stem.replace("_", ""), info)

    # Peta stem hero dasar -> hid untuk fallback suffix/alias
    base_stem_to_hid = {}
    for stem_l, info in hero_spine_map.items():
        if info[3]:  # default
            base_stem_to_hid.setdefault(stem_l, info[0])
            base_stem_to_hid.setdefault(stem_l.replace("_", ""), info[0])
    for anim_l, info in paint_by_anim.items():
        if info[4]:  # rarity 1
            base_stem_to_hid.setdefault(anim_l, info[2])
            base_stem_to_hid.setdefault(anim_l.replace("_", ""), info[2])
    for alias_k, alias_hid in MANUAL_HERO_STEM_ALIASES.items():
        if alias_hid in hero_names:
            base_stem_to_hid[alias_k] = alias_hid

    def lookup_paint(stem):
        sl = stem.lower()
        return paint_by_anim_exact.get(stem) or paint_by_anim.get(sl) or paint_by_anim_ns.get(sl.replace("_", ""))

    def lookup_hero_by_stem(stem):
        sl = stem.lower()
        for cand in (sl, _strip_variant_suffix(sl), _strip_variant_suffix(_strip_variant_suffix(sl))):
            if cand in base_stem_to_hid:
                return base_stem_to_hid[cand]
            ns = cand.replace("_", "")
            if ns in base_stem_to_hid:
                return base_stem_to_hid[ns]
        # Cek prefix longest match bila stem memakai akhiran khusus
        for k in sorted(base_stem_to_hid, key=len, reverse=True):
            if len(k) >= 4 and sl.startswith(k + "_"):
                return base_stem_to_hid[k]
        return None

    names = {}
    fam_buckets = {}
    thumb_hints = {}

    for folder in sorted(installed_folders):
        cat_prefix, stem = folder.split("_", 1)
        sl = stem.lower()

        hid = None
        sid = 0
        char_name = ""
        variant = ""
        pic = ""
        order = 5

        if cat_prefix in ("story", "skin"):
            pm = lookup_paint(stem)
            if pm:
                _, pid, hid, sn, is_def, pic = pm
                sid = pid
                char_name = hero_names[hid]
                if cat_prefix == "story":
                    if is_def:
                        variant = "Default"
                        order = 0
                    else:
                        variant = sn or f"Portrait ({stem})"
                        order = 2
                else:
                    variant = f"{sn} (Showcase)" if sn else f"Showcase ({stem})"
                    order = 1
            else:
                hid = lookup_hero_by_stem(stem)
                if hid:
                    char_name = hero_names[hid]
                    tag = "Showcase" if cat_prefix == "skin" else "Story"
                    variant = f"{tag} ({stem})"
                    order = 1 if cat_prefix == "skin" else 3
                else:
                    char_name = _format_fallback_title(stem)
                    variant = "Showcase" if cat_prefix == "skin" else "Story"
                    order = 3

        elif cat_prefix == "head":
            hm = hero_spine_map.get(sl) or hero_spine_ns.get(sl.replace("_", ""))
            pm_exact = paint_by_anim_exact.get(stem)
            if pm_exact:
                _, pid, hid, sn, is_def, pic = pm_exact
                sid = pid
                char_name = hero_names[hid]
                variant = "Dynamic Avatar" if is_def else f"Dynamic Avatar — {sn or stem}"
                order = 4
            elif hm:
                hid, sid, sn, is_def = hm
                char_name = hero_names[hid]
                if sid and sid in skins:
                    pic = str(skins[sid].get("sPicture") or "").strip()
                variant = "Dynamic Avatar" if is_def else f"Dynamic Avatar — {sn}"
                order = 4
            else:
                pm = lookup_paint(stem)
                if pm:
                    _, pid, hid, sn, is_def, pic = pm
                    sid = pid
                    char_name = hero_names[hid]
                    variant = "Dynamic Avatar" if is_def else f"Dynamic Avatar — {sn or stem}"
                    order = 4
                else:
                    hid = lookup_hero_by_stem(stem)
                    if hid:
                        char_name = hero_names[hid]
                        variant = "Dynamic Avatar"
                        order = 4
                    else:
                        char_name = _format_fallback_title(stem)
                        variant = "Dynamic Avatar"
                        order = 4

        elif cat_prefix == "hero":
            hm = hero_spine_map.get(sl) or hero_spine_ns.get(sl.replace("_", ""))
            if hm:
                hid, sid, sn, is_def = hm
                char_name = hero_names[hid]
                if sid and sid in skins:
                    pic = str(skins[sid].get("sPicture") or "").strip()
                variant = "Battle — Default" if is_def else f"Battle — {sn}"
                order = 5 if is_def else 6
            else:
                hid = lookup_hero_by_stem(stem)
                if hid:
                    char_name = hero_names[hid]
                    # Cek kode varian battle (_a1/_b1/_s1)
                    suf = sl.rsplit("_", 1)[-1] if "_" in sl else ""
                    if suf and re.match(r"^[abs]\d+$", suf):
                        variant = f"Battle ({suf.upper()})"
                    elif sl.startswith("urailisi_summoner"):
                        variant = f"Battle ({stem.replace('urailisi_', '')})"
                    else:
                        variant = f"Battle ({stem})"
                    order = 6
                else:
                    char_name = _format_fallback_title(stem)
                    variant = "Battle"
                    order = 6

        if not pic and hid and hid in hero_def_pic:
            def_sid, pic = hero_def_pic[hid]
            if not sid:
                sid = def_sid

        display = char_name if variant == "Default" else f"{char_name} — {variant}"
        names[folder] = {
            "character": char_name,
            "name": display,
            "variant": variant,
            "source": source_label,
        }
        thumb_hints[folder] = {
            "hid": hid,
            "sid": sid,
            "sPicture": pic,
        }

        if hid:
            fam_key = char_name.lower()
            fam_buckets.setdefault(fam_key, {"name": char_name, "members": []})["members"].append({
                "id": f"mla/{folder}",
                "label": variant,
                "order": order,
                "folder": folder,
            })

    families = []
    for _fkey, data in sorted(fam_buckets.items(), key=lambda kv: (kv[1]["name"].lower(), kv[0])):
        mem = data["members"]
        if len(mem) < 2:
            continue
        mem.sort(key=lambda x: (x["order"], x["folder"]))
        # Pastikan label unik per family
        label_counts = {}
        for m in mem:
            label_counts[m["label"]] = label_counts.get(m["label"], 0) + 1
        seen_labels = {}
        out_members = []
        for m in mem:
            lbl = m["label"]
            if label_counts[lbl] > 1:
                idx = seen_labels.get(lbl, 0) + 1
                seen_labels[lbl] = idx
                lbl = f"{lbl} #{idx}" if idx > 1 else lbl
            out_members.append({"id": m["id"], "label": lbl})
        families.append({
            "root": out_members[0]["id"],
            "name": data["name"],
            "members": out_members,
        })

    return names, families, thumb_hints


def _save_webp_atomic(im, out_path):
    """Simpan gambar PIL sebagai WebP secara atomik."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = f"{out_path}.{os.getpid()}.{threading.get_ident()}.part"
    try:
        im.save(tmp, "WEBP", quality=85, method=4)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _crop_center_square(im, size=200):
    """Potong kotak tengah atas gambar menjadi size x size."""
    from PIL import Image  # noqa: PLC0415

    w, h = im.size
    side = min(w, h)
    left = max(0, (w - side) // 2)
    top = max(0, (h - side) // 4)
    cropped = im.crop((left, top, left + side, top + side))
    return cropped.resize((size, size), Image.Resampling.LANCZOS)


def build_thumbnails(installed_folders, thumb_hints, ver, ios_entries, ios_ci, offline=False):
    """Unduh potret resmi (HeroSkin / heroIcon) dan tulis `_manifest.json`."""
    from PIL import Image  # noqa: PLC0415

    os.makedirs(THUMBS, exist_ok=True)
    # Petakan tiap folder ke sumber gambar kanonik agar art yang sama tidak diunduh berulang
    source_jobs = {}  # thumb_filename -> (cdn_rel_or_none, fallback_folder)
    folder_to_tname = {}

    for folder in installed_folders:
        hint = thumb_hints.get(folder) or {}
        sid = hint.get("sid") or 0
        hid = hint.get("hid") or 0
        pic = hint.get("sPicture") or ""

        cands = []
        if pic:
            cands.append(f"{pic}.png")
        if sid:
            cands.append(f"res/HeroSkin/skin_{sid}.png")
            cands.append(f"res/heroIcon/heroicon_{sid}.png")
        if hid:
            cands.append(f"res/HeroSkin/skin_1611{hid:04d}.png")
            cands.append(f"res/heroIcon/heroicon_1611{hid:04d}.png")

        matched = None
        for c in cands:
            resolved = _resolve_entry_path(ios_entries, ios_ci, c)
            if resolved:
                matched = resolved
                break

        if matched:
            base = os.path.splitext(os.path.basename(matched))[0].lower()
            tname = f"{base}.webp"
            source_jobs.setdefault(tname, (matched, folder))
            folder_to_tname[folder] = tname
        else:
            tname = f"fb_{folder}.webp"
            source_jobs.setdefault(tname, (None, folder))
            folder_to_tname[folder] = tname

    def _make_one(item):
        tname, (cdn_rel, fb_folder) = item
        out_p = os.path.join(THUMBS, tname)
        if os.path.exists(out_p) and os.path.getsize(out_p) > 0:
            return tname, True

        if cdn_rel:
            try:
                raw = fetch_cdn_asset(cdn_rel, "ios_res_version", ver, ios_entries.get(cdn_rel), offline=offline)
                dec = decrypt_antm(raw)
                im = Image.open(io.BytesIO(dec)).convert("RGBA")
                _save_webp_atomic(im, out_p)
                im.close()
                return tname, True
            except Exception:  # noqa: BLE001
                pass

        # Fallback: pakai PNG atlas pertama dari folder model
        mdir = os.path.join(OUT, fb_folder)
        if os.path.isdir(mdir):
            pngs = sorted(f for f in os.listdir(mdir) if f.lower().endswith(".png"))
            if pngs:
                try:
                    im = Image.open(os.path.join(mdir, pngs[0])).convert("RGBA")
                    thumb = _crop_center_square(im, size=200)
                    _save_webp_atomic(thumb, out_p)
                    thumb.close()
                    im.close()
                    return tname, True
                except Exception:  # noqa: BLE001
                    pass
        return tname, False

    ok_thumbs = set()
    with cf.ThreadPoolExecutor(max_workers=THUMB_WORKERS) as ex:
        for tname, ok in ex.map(_make_one, source_jobs.items()):
            if ok:
                ok_thumbs.add(tname)

    manifest = {}
    for folder, tname in sorted(folder_to_tname.items()):
        if tname in ok_thumbs:
            manifest[f"mla/{folder}"] = tname
    write_json_atomic(MANIFEST_FILE, manifest)
    return manifest


# --------------------------------------------------------------------------
# CLI entry
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--offline", action="store_true", help="pakai resList/berkas cache lokal")
    ap.add_argument("--force", action="store_true", help="ekstrak ulang semua model meski hash cocok")
    ap.add_argument("--workers", type=int, default=EXTRACT_WORKERS)
    ap.add_argument("--ver", default="", help="override versi resList (mis. 720.0)")
    a = ap.parse_args()
    if not (a.check or a.apply):
        a.check = True

    os.makedirs(CACHE, exist_ok=True)
    cleanup_part_files(OUT)
    cleanup_part_files(THUMBS)

    saved = load_state()
    app_ver = resolve_latest_version(override_ver=a.ver.strip() or None, offline=a.offline, saved=saved)
    ios_entries, ios_ci = fetch_reslist("ios_res_version", app_ver, offline=a.offline)
    and_entries, and_ci = fetch_reslist("res_version", app_ver, offline=a.offline)

    entries, catalog_hash = build_target_catalog(ios_entries, and_entries)
    ver = f"{app_ver}:{catalog_hash[:12]}"
    changed = ver != saved.get("version")
    source_desc = f"Mobile Legends: Adventure CDN (iOS v{app_ver})"

    installed_before = set()
    if os.path.isdir(OUT):
        installed_before = {
            n
            for n in os.listdir(OUT)
            if not n.startswith("_")
            and not n.endswith((".part", ".old"))
            and folder_is_complete(os.path.join(OUT, n))
        }

    saved_hashes = dict(saved.get("hashes", {}))
    target_folders = {e["folder"] for e in entries}
    missing_or_stale = {
        e["folder"]
        for e in entries
        if e["folder"] not in installed_before or saved_hashes.get(e["folder"]) != e["hash"]
    }

    expected = len(entries)
    result = {
        "ok": True,
        "version": ver,
        "previous": saved.get("version") or None,
        "changed": changed,
        "clientVersion": app_ver,
        "catalogHash": catalog_hash,
        "expected": expected,
        "have": len(installed_before & target_folders),
        "new": len(missing_or_stale),
        "source": source_desc,
    }

    if a.check:
        saved.update({
            "checkedAt": int(time.time()),
            "clientVersion": app_ver,
            "catalogHash": catalog_hash,
            "expected": expected,
        })
        save_state(saved)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0

    if not os.path.isfile(CONVERTER):
        raise RuntimeError(f"spine-converter tidak ditemukan di {CONVERTER}")

    _log(f"resList v{app_ver} ({catalog_hash[:12]}): {len(entries)} model target")
    os.makedirs(OUT, exist_ok=True)

    new_hashes = {}
    new_ids = []
    fails = []
    extracted_count = 0
    cached_count = 0

    with cf.ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        futs = [
            ex.submit(
                extract_model,
                ent,
                app_ver,
                ios_entries,
                ios_ci,
                and_entries,
                and_ci,
                a.offline,
                saved_hashes,
                a.force,
            )
            for ent in entries
        ]
        done = 0
        for fut in cf.as_completed(futs):
            done += 1
            folder, status, bhash, err = fut.result()
            if status == "extracted":
                extracted_count += 1
                new_hashes[folder] = bhash
                if folder not in installed_before:
                    new_ids.append(f"mla/{folder}")
            elif status == "cached":
                cached_count += 1
                new_hashes[folder] = saved_hashes.get(folder) or bhash
            else:
                fails.append(err)
                _log(f"  GAGAL: {err}")

            if done % 100 == 0 or done == len(entries):
                _log(
                    f"  progres {done}/{len(entries)} "
                    f"(baru={extracted_count}, cache={cached_count}, gagal={len(fails)})"
                )
                gc.collect()

    installed_now = sorted(
        n
        for n in os.listdir(OUT)
        if not n.startswith("_")
        and not n.endswith((".part", ".old"))
        and folder_is_complete(os.path.join(OUT, n))
    )

    _log("memuat tabel nama EN & family...")
    tables = load_db_tables(app_ver, and_entries, offline=a.offline)
    names, fam_list, thumb_hints = build_metadata_and_names(installed_now, tables, source_desc)
    write_json_atomic(NAMES_FILE, names)
    write_json_atomic(FAMILY_FILE, {"families": fam_list})

    _log("menyiapkan thumbnail resmi...")
    manifest = build_thumbnails(installed_now, thumb_hints, app_ver, ios_entries, ios_ci, offline=a.offline)

    cleanup_part_files(OUT)
    cleanup_part_files(THUMBS)

    saved.update({
        "version": ver,
        "clientVersion": app_ver,
        "catalogHash": catalog_hash,
        "expected": expected,
        "appliedAt": int(time.time()),
        "hashes": new_hashes,
        "installed": installed_now,
        "models": len(installed_now),
        "families": len(fam_list),
        "thumbs": len(manifest),
    })
    save_state(saved)

    result.update({
        "expected": expected,
        "have": len(installed_now),
        "new": 0,
        "downloaded": extracted_count,
        "cached": cached_count,
        "added": len(new_ids),
        "new_ids": sorted(new_ids),
        "new_models": [x.split("/", 1)[1] for x in sorted(new_ids)],
        "names": len(names),
        "families": len(fam_list),
        "thumbs": len(manifest),
        "failedFiles": len(fails),
    })
    _log(
        f"=== selesai: {len(installed_now)} model ({extracted_count} baru, {cached_count} cache), "
        f"{len(fam_list)} family, {len(manifest)} thumbnail, gagal={len(fails)} ==="
    )
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
