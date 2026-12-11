#!/usr/bin/env python3
"""Live updater & extractor untuk Goddess Paradise (女神楽園 ガーデス·パラダイス, com.asikagames.paradise.googleplay).

Pipeline LIVE (tanpa login / cookie / APK lokal):
  1. Cek versi live:
       GET http://p33-jp-prd-main.jedi-games.com:9090/p33/main/checkver
           ?func=checkver&platform=googleplay&channel=googleplay&os=android&ver=1.0.0&original_ver=1.0.0&deviceid=12345
       -> ambil `newver` (mis. `1.28.12`), lalu panggil ulang dengan `ver=<newver>`
       -> dapat `url_hotfix` + `newver` (mis. `http://p33-obt-cdn.jedi-games.com/hot_test/android/1.30.21.45735`).
  2. Unduh `<url_hotfix>/_files.txt` (MD5 tiap `.ress`) dan `<url_hotfix>/AssetBundle/aabaaaaaaaaaaaaa.ress`
     (master manifest `JdResManifest`, 525 KB).
  3. Dari `JdResManifest`, temukan semua prefab Spine (`portrayal/*`, `artifact/*`, `mainidlebg/*`,
     `equipment/*`, `activitybtn/*`) yang memiliki dependensi `aaad*.ress` (.skel/.atlas) + `aaae*.ress` (Texture2D).
  4. Diff signature MD5 dependensi terhadap `data/goddessparadise-state.json` + disk.
  5. Pada `--apply`: unduh hanya bundle `aaad*` & `aaae*` milik prefab baru/berubah, buang prefix
     4-byte decoy sebelum `UnityFS`, lalu ekstrak `<Model>/{<Model>.skel, <Model>.atlas, <page>.png}`
     ke `assets/goddessparadise/<Model>/`.

Pakai:
  /srv/venv-spine/bin/python tools/goddessparadise/update.py --check
  /srv/venv-spine/bin/python tools/goddessparadise/update.py --apply [--force] [--limit N]
  /srv/venv-spine/bin/python tools/goddessparadise/update.py --self-check
"""
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import struct
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_OUT = os.path.join(ROOT, "assets", "goddessparadise")
STATE_PATH = os.path.join(ROOT, "data", "goddessparadise-state.json")

CHECKVER_BASE = os.environ.get(
    "GP_CHECKVER_URL",
    "http://p33-jp-prd-main.jedi-games.com:9090/p33/main/checkver",
)
MANIFEST_RESS = "AssetBundle/aabaaaaaaaaaaaaa.ress"
TARGET_PREFIXES = ("portrayal/", "artifact/", "mainidlebg/", "equipment/", "activitybtn/")
UA = "UnityPlayer/2022.3.62f3 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)"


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
                time.sleep(1.2 * (attempt + 1))
    raise last_err


def atomic_write_bytes(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(state):
    raw = json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
    atomic_write_bytes(STATE_PATH, raw)


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(str(name))).strip("_")


def long_to_ress(val):
    v = val & 0xFFFFFFFFFFFFFFFF
    return "".join(reversed([chr(ord("a") + ((v >> (4 * i)) & 0xF)) for i in range(16)])) + ".ress"


def fetch_checkver(ver):
    u = (
        f"{CHECKVER_BASE}?func=checkver&platform=googleplay&channel=googleplay"
        f"&os=android&ver={ver}&account=&original_ver={ver}&deviceid=12345"
    )
    return json.loads(http_get(u, timeout=20).decode("utf-8"))


def fetch_live_catalog():
    import UnityPy

    # Step 1: discover current base app version (e.g. 1.28.12)
    r1 = fetch_checkver("1.0.0")
    base_ver = r1.get("newver") or "1.28.12"
    # Step 2: query hotfix URL for base_ver -> latest hotfix (e.g. 1.30.21.45735)
    r2 = fetch_checkver(base_ver)
    url_hotfix = (r2.get("url_hotfix") or r1.get("url_hotfix") or "").rstrip("/")
    res_ver = r2.get("newver") or base_ver
    if not url_hotfix:
        raise RuntimeError(f"url_hotfix tidak ditemukan di checkver: {r2}")

    # Step 3: fetch _files.txt for MD5 map
    ft_raw = http_get(f"{url_hotfix}/_files.txt", timeout=30)
    md5_map = {}
    for ln in ft_raw.decode("utf-8", "replace").splitlines():
        parts = ln.strip().split("|")
        if len(parts) >= 3:
            md5_map[parts[0]] = parts[1]

    # Step 4: fetch JdResManifest (aabaaaaaaaaaaaaa.ress)
    man_raw = http_get(f"{url_hotfix}/{MANIFEST_RESS}", timeout=45)
    idx = man_raw.find(b"UnityFS")
    if idx < 0:
        raise RuntimeError("JdResManifest bukan UnityFS")
    env = UnityPy.load(io.BytesIO(man_raw[idx:]))
    tt = next(o.read_typetree() for o in env.objects if o.type.name == "MonoBehaviour")

    bundles = [long_to_ress(x) for x in tt["allBundleLong"]]
    names = tt["loadAssetName"]
    cfg = tt["loadAssetCfg"]
    dep_b = tt["depBundleIndex"]

    prefabs = {}
    for i, nm in enumerate(names):
        if not nm.startswith(TARGET_PREFIXES):
            continue
        c = cfg[i]
        if c["depAssetLength"] <= 0:
            continue
        deps = set()
        for k in range(c["depAssetBegin"], c["depAssetBegin"] + c["depAssetLength"]):
            bi = dep_b[k]
            if 0 <= bi < len(bundles):
                deps.add(bundles[bi])
        aaads = sorted(b for b in deps if b.startswith("aaad"))
        aaaes = sorted(b for b in deps if b.startswith("aaae"))
        if len(aaads) >= 2 and len(aaaes) >= 1:
            dep_files = [f"AssetBundle/{b}" for b in aaads + aaaes]
            sig_src = "|".join(f"{f}:{md5_map.get(f, '')}" for f in dep_files)
            sig = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:16]
            prefabs[nm] = {
                "sig": sig,
                "aaad": [f"AssetBundle/{b}" for b in aaads],
                "aaae": [f"AssetBundle/{b}" for b in aaaes],
            }

    return {
        "version": res_ver,
        "url_hotfix": url_hotfix,
        "manifest_md5": md5_map.get(MANIFEST_RESS, ""),
        "prefabs": prefabs,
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


def extract_prefab(prefab_name, info, url_hotfix, out_dir):
    import UnityPy

    atlases = {}
    skels = {}
    textures = {}

    for rel in info["aaad"]:
        raw = http_get(f"{url_hotfix}/{rel}", timeout=60, retries=3)
        idx = raw.find(b"UnityFS")
        if idx < 0:
            continue
        env = UnityPy.load(io.BytesIO(raw[idx:]))
        for obj in env.objects:
            if getattr(getattr(obj, "type", None), "name", "") != "TextAsset":
                continue
            nm, data = parse_text_asset(obj.get_raw_data())
            if not nm or not data:
                continue
            low = nm.lower()
            if low.endswith(".atlas"):
                stem = safe(os.path.splitext(nm)[0])
                if stem:
                    atlases[stem.lower()] = (stem, data)
            elif low.endswith(".skel"):
                stem = safe(os.path.splitext(nm)[0])
                if stem:
                    skels[stem.lower()] = (stem, data, ".skel")
            elif low.endswith(".json") and data[:1] == b"{" and b'"skeleton"' in data[:256]:
                stem = safe(os.path.splitext(nm)[0])
                if stem:
                    skels[stem.lower()] = (stem, data, ".json")

    if not atlases or not skels:
        return []

    # Collect needed texture basenames from all matched atlases
    needed_tex = set()
    matched_keys = [k for k in atlases if k in skels]
    if not matched_keys:
        return []

    for k in matched_keys:
        _, adata = atlases[k]
        for ln in adata.decode("utf8", errors="replace").split("\n"):
            s = ln.strip()
            if (
                s
                and not s.startswith(("size:", "format:", "filter:", "repeat:", "pma:", "scale:"))
                and not ln[:1].isspace()
                and re.search(r"\.(png|jpg|jpeg)$", s, re.I)
            ):
                needed_tex.add(safe(os.path.splitext(s)[0]).lower())

    for rel in info["aaae"]:
        if needed_tex and needed_tex.issubset(textures.keys()):
            break
        raw = http_get(f"{url_hotfix}/{rel}", timeout=90, retries=3)
        idx = raw.find(b"UnityFS")
        if idx < 0:
            continue
        env = UnityPy.load(io.BytesIO(raw[idx:]))
        for obj in env.objects:
            if getattr(getattr(obj, "type", None), "name", "") != "Texture2D":
                continue
            try:
                r = obj.read()
                nm = getattr(r, "m_Name", None) or getattr(r, "name", None)
                if nm:
                    k = safe(nm).lower()
                    if not needed_tex or k in needed_tex:
                        textures[k] = r
            except Exception:
                continue

    extracted = []
    for k in matched_keys:
        astem, adata = atlases[k]
        sstem, sdata, sext = skels[k]
        model_name = sstem or astem
        model_dir = os.path.join(out_dir, model_name)
        os.makedirs(model_dir, exist_ok=True)

        lines = adata.decode("utf8", errors="replace").split("\n")
        fixed_lines = []
        pages_needed = 0
        pages_ok = 0
        for ln in lines:
            s = ln.strip()
            if (
                s
                and not s.startswith(("size:", "format:", "filter:", "repeat:", "pma:", "scale:"))
                and not ln[:1].isspace()
                and re.search(r"\.(png|jpg|jpeg)$", s, re.I)
            ):
                pages_needed += 1
                safe_s = safe(s)
                fixed_lines.append(safe_s)
                tkey = safe(os.path.splitext(s)[0]).lower()
                tex = textures.get(tkey)
                if tex is not None:
                    buf = io.BytesIO()
                    tex.image.save(buf, format="PNG")
                    atomic_write_bytes(os.path.join(model_dir, safe_s), buf.getvalue())
                    pages_ok += 1
            else:
                fixed_lines.append(ln)

        if pages_needed > 0 and pages_ok == 0:
            continue

        atomic_write_bytes(os.path.join(model_dir, model_name + ".atlas"), "\n".join(fixed_lines).encode("utf8"))
        atomic_write_bytes(os.path.join(model_dir, model_name + sext), sdata)
        extracted.append(model_name)

    return extracted


def count_disk_models(out_dir):
    if not os.path.isdir(out_dir):
        return set()
    found = set()
    for name in os.listdir(out_dir):
        dp = os.path.join(out_dir, name)
        if not os.path.isdir(dp):
            continue
        files = os.listdir(dp)
        if any(f.endswith((".skel", ".json")) for f in files) and any(f.endswith(".atlas") for f in files):
            found.add(name)
    return found


def self_check():
    assert long_to_ress(0x0010000000000000) == "aabaaaaaaaaaaaaa.ress"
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

    state = load_state()
    cat = fetch_live_catalog()
    prefabs = cat["prefabs"]
    prev = state.get("prefabs") or {}
    disk_models = count_disk_models(args.out)

    new_p = []
    upd_p = []
    have_ok = 0
    for nm, info in sorted(prefabs.items()):
        rec = prev.get(nm)
        if rec and rec.get("sig") == info["sig"]:
            models = rec.get("models") or []
            if not models or all(m in disk_models for m in models):
                have_ok += 1
                continue
        if nm in prev:
            upd_p.append(nm)
        else:
            new_p.append(nm)
    removed_p = sorted(set(prev) - set(prefabs))

    if args.check or not args.apply:
        print(json.dumps({
            "ok": True,
            "changed": bool(new_p or upd_p or removed_p),
            "version": cat["version"],
            "expected": len(prefabs),
            "have": have_ok,
            "new": len(new_p),
            "updated": len(upd_p),
            "removed": len(removed_p),
        }))
        return 0

    targets = sorted(prefabs.keys()) if args.force else (new_p + upd_p)
    if args.limit > 0:
        targets = targets[: args.limit]

    os.makedirs(args.out, exist_ok=True)
    log(f"Goddess Paradise {cat['version']}: {len(targets)}/{len(prefabs)} prefab Spine untuk diperbarui")

    prefab_state = dict(prev)
    new_ids = []
    written = 0
    errors = []

    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(extract_prefab, nm, prefabs[nm], cat["url_hotfix"], args.out): nm
                for nm in targets
            }
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                nm = futs[fut]
                done += 1
                try:
                    models = fut.result()
                    prefab_state[nm] = {"sig": prefabs[nm]["sig"], "models": models}
                    for m in models:
                        written += 1
                        if m not in disk_models:
                            new_ids.append("goddessparadise/" + m)
                            disk_models.add(m)
                    if done % 20 == 0 or done == len(targets):
                        log(f"  progres {done}/{len(targets)} prefab (model ditulis: {written}, baru: {len(new_ids)}, gagal: {len(errors)})")
                except Exception as e:
                    errors.append({"id": nm, "error": str(e)})
                    if len(errors) <= 10:
                        log(f"  ! {nm}: {e}")

    for nm in removed_p:
        prefab_state.pop(nm, None)

    if not args.skip_publish:
        save_state({
            "version": cat["version"],
            "url_hotfix": cat["url_hotfix"],
            "manifest_md5": cat["manifest_md5"],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "prefabs": prefab_state,
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "version": cat["version"],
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
