#!/usr/bin/env python3
"""Live updater & extractor untuk Dragon Travelers / 龙魂旅人 (com.gametree.lhlr.gp).

Sumber LIVE dari CDN resmi GameTree (tanpa APK/emulator/login):
  1. entry_ver.txt  -> res_url (+ res_url_bak) & versi bundlemap
  2. bundlemap_<ver>.txt (zip_v2: 1024 byte awal zip di-XOR KEY, isi di-XOR KEY)
  3. model/spinepfb + model/spinetex -> download ber-MD5, strip fake header
     (raw.rfind(b"UnityFS")), ekstrak .skel/.atlas + Texture2D ke assets/dragontravelers/.

Pakai:
  python tools/extract-dragontravelers.py --check
  python tools/extract-dragontravelers.py --apply [--force] [--skip-publish] [--out DIR]
  python tools/extract-dragontravelers.py --self-check
"""
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import shutil
import struct
import sys
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "assets", "dragontravelers")
STATE_PATH = os.path.join(ROOT, "data", "dragontravelers-state.json")

ENTRY_VER_URL = os.environ.get(
    "DT_ENTRY_VER_URL",
    "http://globalphoenixclientupdate.dl-game-tree.com/GLOBALPHOENIX/client_entry/android/entry_ver.txt",
)
UA = "UnityPlayer/2021.3"
ZIP_V2_KEY = b"dGhpc2lzYXNlY3JldA=="
VER_RE = re.compile(rb"^(\d+\.\d+)")
IMG_EXTS = (b".png", b".jpg", b".webp", b".jpeg")


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def http_get(url, timeout=30, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def xor_key(buf, key=ZIP_V2_KEY):
    if not buf:
        return b""
    klen = len(key)
    rep = (key * (len(buf) // klen + 1))[:len(buf)]
    return (int.from_bytes(buf, "little") ^ int.from_bytes(rep, "little")).to_bytes(len(buf), "little")


def decode_zip_v2(raw):
    pos = raw.find(b"\r\n")
    if pos < 0:
        raise ValueError("invalid zip_v2 header")
    pos += 2
    cnt = raw[pos]
    pos += 1
    for _ in range(cnt):
        pos += 1 + raw[pos]
    zlen = struct.unpack_from("<I", raw, pos)[0]
    enc = raw[pos + 4 : pos + 4 + zlen]
    # Only the first 1024 bytes of the outer zip are XORed; the inner payload is fully XORed.
    zbuf = xor_key(enc[:1024]) + enc[1024:]
    with zipfile.ZipFile(io.BytesIO(zbuf)) as z:
        inner = z.read(z.namelist()[0])
    return xor_key(inner)


def parse_spine_catalog(bm):
    p = 0
    n = len(bm)

    def ru16():
        nonlocal p
        v = struct.unpack_from("<H", bm, p)[0]
        p += 2
        return v

    def ru32():
        nonlocal p
        v = struct.unpack_from("<I", bm, p)[0]
        p += 4
        return v

    def rstr():
        nonlocal p
        ln = 0
        sh = 0
        while True:
            b = bm[p]
            p += 1
            ln |= (b & 0x7F) << sh
            if not (b & 0x80):
                break
            sh += 7
        s = bm[p : p + ln].decode("utf-8", "replace")
        p += ln
        return s

    _ver = ru16()
    ts = rstr()
    _total = ru32()
    nd = ru16()
    pfb = {}
    tex = {}
    for _ in range(nd):
        if p >= n:
            break
        dn = rstr()
        ng = ru16()
        if dn == "raw":
            break
        for _ in range(ng):
            gn = rstr()
            _gflag = ru32()
            nb = ru16()
            for _ in range(nb):
                lname = rstr()
                sz = ru32()
                hname = rstr()
                md5 = rstr()
                _u16 = ru16()
                if dn == "model" and gn == "spinepfb" and lname.startswith("mod_spine_") and lname.endswith(".b"):
                    key = lname[len("mod_spine_") : -2]
                    pfb[key] = {"hname": hname, "md5": md5, "size": sz}
                elif dn == "model" and gn == "spinetex" and lname.startswith("mod_spine_tex_") and lname.endswith(".b"):
                    key = lname[len("mod_spine_tex_") : -2]
                    tex[key] = {"hname": hname, "md5": md5, "size": sz}
    pairs = {}
    for key in sorted(pfb):
        if key in tex:
            pairs[key] = {"pfb": pfb[key], "tex": tex[key]}
    return ts, pairs


def fetch_live_catalog():
    ev = json.loads(http_get(ENTRY_VER_URL, timeout=20).decode("utf-8"))
    res_roots = [u.rstrip("/") for u in (ev.get("res_url"), ev.get("res_url_bak")) if u]
    if not res_roots:
        raise RuntimeError("entry_ver.txt missing res_url")
    bm_ver = None
    for info_key in ("live_res_info", "review_res_info"):
        bm_name = (ev.get(info_key) or {}).get("bundle_map_name") or ""
        m = re.search(r"(\d+)", bm_name)
        if m:
            bm_ver = m.group(1)
            break
    if not bm_ver:
        raise RuntimeError("cannot determine bundlemap version from entry_ver.txt")

    bm_raw = None
    chosen_res = None
    last_err = None
    for root in res_roots:
        res_base = root + "/android/online-all/res"
        try:
            bm_raw = http_get(f"{res_base}/bundlemap_{bm_ver}.txt", timeout=45)
            chosen_res = res_base
            break
        except Exception as e:
            last_err = e
    if bm_raw is None:
        raise last_err

    ts, pairs = parse_spine_catalog(decode_zip_v2(bm_raw))
    return {
        "ver": bm_ver,
        "build_time": ev.get("build_time") or ts,
        "res_base": chosen_res,
        "res_roots": res_roots,
        "pairs": pairs,
    }


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def diff_catalog(pairs, state, out_dir):
    prev = state.get("items") or {}
    to_fetch = []
    new_keys = []
    updated_keys = []
    have_ok = 0
    for key, info in pairs.items():
        sig = info["pfb"]["md5"] + ":" + info["tex"]["md5"]
        rec = prev.get(key)
        folders = (rec or {}).get("folders") or []
        on_disk = bool(folders) and all(os.path.isdir(os.path.join(out_dir, f)) for f in folders)
        if rec and rec.get("sig") == sig and on_disk:
            have_ok += 1
        elif rec:
            updated_keys.append(key)
            to_fetch.append(key)
        else:
            new_keys.append(key)
            to_fetch.append(key)
    removed = sorted(set(prev) - set(pairs))
    return {
        "have": have_ok,
        "new": new_keys,
        "updated": updated_keys,
        "removed": removed,
        "to_fetch": to_fetch,
    }


def ta_blob(o):
    try:
        raw = o.get_raw_data()
        n = struct.unpack("<i", raw[0:4])[0]
        if not (0 < n < 512):
            return None, b""
        nm = raw[4 : 4 + n].decode("utf-8", "replace")
        p = 4 + n
        p += (4 - (p % 4)) % 4
        sz = struct.unpack("<i", raw[p : p + 4])[0]
        return nm, raw[p + 4 : p + 4 + sz]
    except Exception:
        return None, b""


def kind_of(nm, blob):
    low = (nm or "").lower()
    if low.endswith(".atlas"):
        return "atlas"
    if low.endswith(".skel"):
        return "skel"
    head = blob.lstrip()[:20]
    if head.startswith(b'{"skeleton'):
        return "skel"
    first = blob.split(b"\n", 1)[0].strip().lower()
    if first.endswith(IMG_EXTS) and b"format:" not in blob[:400].lower():
        return "atlas"
    if len(blob) > 12 and VER_RE.match(blob[8:16]):
        return "skel"
    return None


def atlas_pages(atlas_blob):
    out = []
    for line in atlas_blob.decode("utf-8", "replace").splitlines():
        s = line.strip()
        if not s:
            continue
        if line.startswith((" ", "\t")) or ":" in s:
            continue
        if s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            out.append(s)
    return out


def slug(s):
    s = re.sub(r"[^0-9A-Za-z._-]+", "-", str(s)).strip("-")
    return s or "model"


def download_bundle(res_roots, hname, expected_md5):
    last_err = None
    for root in res_roots:
        url = f"{root}/android/online-all/res/model/{hname}"
        try:
            data = http_get(url, timeout=45, retries=3)
            if hashlib.md5(data).hexdigest() != expected_md5:
                raise ValueError(f"md5 mismatch for {hname}")
            return data
        except Exception as e:
            last_err = e
    raise last_err


def extract_pair(key, info, res_roots, out_dir):
    import UnityPy

    UnityPy.config.FALLBACK_UNITY_VERSION = os.environ.get("UNITY_FALLBACK", "2021.3.0f1")

    pfb_raw = download_bundle(res_roots, info["pfb"]["hname"], info["pfb"]["md5"])
    tex_raw = download_bundle(res_roots, info["tex"]["hname"], info["tex"]["md5"])

    skel = {}
    atlas = {}
    tex = {}

    for raw in (pfb_raw, tex_raw):
        off = raw.rfind(b"UnityFS")
        if off < 0:
            continue
        env = UnityPy.load(io.BytesIO(raw[off:]))
        for o in env.objects:
            t = getattr(getattr(o, "type", None), "name", "")
            if t == "TextAsset":
                nm, blob = ta_blob(o)
                if not nm or not blob:
                    continue
                k = kind_of(nm, blob)
                base = nm.rsplit(".", 1)[0]
                if k == "skel":
                    skel[base] = blob
                elif k == "atlas":
                    atlas[base] = blob
            elif t == "Texture2D":
                try:
                    d = o.read()
                    tex[d.m_Name.lower()] = (d.m_Name, d.image)
                except Exception:
                    pass

    folders = []
    only_atlas = next(iter(atlas.values())) if len(atlas) == 1 else None
    for base in sorted(skel):
        ablob = atlas.get(base) or only_atlas
        if not ablob:
            continue
        folder = slug(base)
        dest = os.path.join(out_dir, folder)
        os.makedirs(dest, exist_ok=True)
        ext = ".json" if skel[base].lstrip()[:11].startswith(b'{"skeleton') else ".skel"
        with open(os.path.join(dest, folder + ext), "wb") as fh:
            fh.write(skel[base])
        with open(os.path.join(dest, folder + ".atlas"), "wb") as fh:
            fh.write(ablob)
        pages = atlas_pages(ablob)
        for pg in pages:
            pkey = pg.rsplit(".", 1)[0].lower()
            if pkey in tex:
                _, img = tex[pkey]
                img.save(os.path.join(dest, pg))
        folders.append(folder)
    return key, folders


def self_check():
    # Verify XOR round-trip and zip_v2 decode + catalog parse on synthetic data
    sample = b"hello-dragon-travelers" * 100
    assert xor_key(xor_key(sample)) == sample
    # Build synthetic binary bundlemap with 1 spinepfb + 1 spinetex
    buf = bytearray()
    def w_str(s):
        b = s.encode("utf-8")
        n = len(b)
        while n >= 0x80:
            buf.append((n & 0x7F) | 0x80)
            n >>= 7
        buf.append(n)
        buf.extend(b)
    buf += struct.pack("<H", 4)
    w_str("2026-12-02 00:00:00")
    buf += struct.pack("<IH", 2, 1)
    w_str("model")
    buf += struct.pack("<H", 2)
    for gn, ln, hn, md in [
        ("spinepfb", "mod_spine_hero1.b", "aaa.b", "1" * 32),
        ("spinetex", "mod_spine_tex_hero1.b", "bbb.b", "2" * 32),
    ]:
        w_str(gn)
        buf += struct.pack("<IH", 1, 1)
        w_str(ln)
        buf += struct.pack("<I", 123)
        w_str(hn)
        w_str(md)
        buf += struct.pack("<H", 0)
    zout = io.BytesIO()
    with zipfile.ZipFile(zout, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("bundlemap.txt.tmp", xor_key(bytes(buf)))
    zbytes = zout.getvalue()
    hdr = b"\xef\xbb\xbfzip_v2\r\n\x03\x01a\x01b\x01c" + struct.pack("<I", len(zbytes))
    pkg = hdr + xor_key(zbytes[:1024]) + zbytes[1024:]
    ts, pairs = parse_spine_catalog(decode_zip_v2(pkg))
    assert ts == "2026-12-02 00:00:00"
    assert list(pairs.keys()) == ["hero1"]
    assert pairs["hero1"]["pfb"]["hname"] == "aaa.b"
    assert pairs["hero1"]["tex"]["md5"] == "2" * 32
    # Verify atlas_pages picks multi-page atlases
    ap = atlas_pages(b"a.png\nsize:2048,2048\nfoo\n  bounds:0,0,1,1\n\na_2.png\nsize:2048,2048\n")
    assert ap == ["a.png", "a_2.png"], ap
    print("self-check OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-publish", action="store_true")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    cat = fetch_live_catalog()
    pairs = cat["pairs"]
    state = load_state()
    d = diff_catalog(pairs, state, args.out)
    ver_label = f"{cat['ver']} ({cat['build_time']})"

    if args.check or not args.apply:
        have_n = d["have"]
        if have_n == 0 and not (state.get("items") or {}) and os.path.isdir(args.out):
            have_n = sum(1 for n in os.listdir(args.out)
                         if not n.startswith("_") and os.path.isdir(os.path.join(args.out, n)))
        changed = bool(d["to_fetch"] or d["removed"])
        print(json.dumps({
            "ok": True,
            "changed": changed,
            "version": ver_label,
            "expected": len(pairs),
            "have": have_n,
            "new": len(d["new"]) if d["have"] else max(0, len(pairs) - have_n),
            "updated": len(d["updated"]),
            "removed": len(d["removed"]),
        }))
        return 0

    targets = sorted(pairs.keys()) if args.force else list(d["to_fetch"])
    if args.limit > 0:
        targets = targets[: args.limit]

    os.makedirs(args.out, exist_ok=True)
    log(f"Dragon Travelers v{ver_label}: {len(targets)}/{len(pairs)} model untuk diunduh")

    items = dict(state.get("items") or {})
    new_ids = []
    written = 0
    errors = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(extract_pair, k, pairs[k], cat["res_roots"], args.out): k
            for k in targets
        }
        done = 0
        for fut in concurrent.futures.as_completed(futs):
            k = futs[fut]
            done += 1
            try:
                _, folders = fut.result()
                sig = pairs[k]["pfb"]["md5"] + ":" + pairs[k]["tex"]["md5"]
                is_new = k not in items
                items[k] = {"sig": sig, "folders": folders}
                written += len(folders)
                if is_new:
                    new_ids.extend("dragontravelers/" + f for f in folders)
                if done % 25 == 0 or done == len(targets):
                    log(f"  progres {done}/{len(targets)} (ditulis: {written}, gagal: {len(errors)})")
            except Exception as e:
                errors.append({"key": k, "error": str(e)})
                log(f"  ! {k}: {e}")

    # Prune state entries removed from live catalog
    for k in d["removed"]:
        items.pop(k, None)

    if not args.skip_publish:
        save_state({
            "version": cat["ver"],
            "build_time": cat["build_time"],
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
