#!/usr/bin/env python3
"""Pull missing CrossCore anti-censor Spine rigs & CG gallery from official CDN (curr_1 + curr)."""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import ssl
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy
from PIL import Image

HOST = "cdn.megagamelog.com"
BASE_DIR = Path("/root/spine-viewer")
CC_DIR = BASE_DIR / "assets/crosscore"
CG_DIR = BASE_DIR / "assets/crosscore-cg"
NAMES_FILE = CC_DIR / "_names.json"
EXTRA_NAMES_FILE = BASE_DIR / "data/crosscore-extra-names.json"
CG_NAMES_FILE = BASE_DIR / "data/crosscore-cg-names.json"
GAME_ICON_SRC = BASE_DIR / "public/thumbs/_game/crosscore.png"
GAME_ICON_DST = BASE_DIR / "public/thumbs/_game/crosscore-cg.png"
STATE_DIR = Path("/srv/spine-assets/crosscore")
MANIFEST_FILE = STATE_DIR / "cdn_manifest.json"

# Known prefix/token -> English display name overrides (when _names.json uses CN or is absent)
PREFIX_NAME_MAP = {
    "10330": ("10330", "Kusanagi SP"),
    "10331": ("10330", "Kusanagi SP"),
    "10340": ("10340", "Uluru"),
    "10220": ("10220", "Garnet"),
    "10250": ("10250", "Sphalerite"),
    "20140": ("20140", "Capriccio"),
    "30180": ("30180", "Machairodus"),
    "30300": ("30300", "Bluebuck"),
    "30430": ("30430", "Lepus"),
    "30431": ("30430", "Lepus"),
    "30500": ("30500", "Kunlun SP"),
    "50041": ("50041", "Silver Feather"),
    "60030": ("60030", "Durandal"),
    "60350": ("60350", "Ijen SP"),
    "70430": ("70430", "Harvest"),
    "70440": ("70440", "Sunrise"),
    "70450": ("70450", "Midnight"),
    "40230": ("40230", "Scorching"),
    "60210": ("60210", "Longxian"),
    "60310": ("60310", "Tizona"),
    "70310": ("70310", "Atum"),
    "70400": ("70400", "Lycoris Radiata"),
    "78010": ("78010", "Lobera"),
    "78020": ("78020", "Curtana SP"),
    "78050": ("78050", "Osiris"),
    "10070": ("10070", "Cinnabar"),
    "20030": ("20030", "Pyrock"),
    "30400": ("30400", "Badlands"),
    "30450": ("30450", "Leedsichthys"),
}

_tls_lock = threading.Lock()
_healthy_ips: list[str] = []
_ip_idx = 0


def probe_ip(ip: str) -> tuple[str, float] | None:
    t0 = time.time()
    try:
        ctx = ssl.create_default_context()
        sock = socket.create_connection((ip, 443), timeout=6)
        conn = http.client.HTTPSConnection(ip, 443, timeout=6, context=ctx)
        conn.sock = ctx.wrap_socket(sock, server_hostname=HOST)
        conn.request("HEAD", "/cross/release/android/curr_1/ver.bytes", headers={"Host": HOST, "User-Agent": "Mozilla/5.0"})
        r = conn.getresponse()
        r.read()
        conn.close()
        if r.status == 200:
            return ip, time.time() - t0
    except Exception:
        pass
    return None


def init_healthy_ips() -> list[str]:
    ips = sorted({ai[4][0] for ai in socket.getaddrinfo(HOST, 443, socket.AF_INET)})
    print(f"Probing {len(ips)} IPv4 addresses for {HOST}...", flush=True)
    ok = []
    with ThreadPoolExecutor(max_workers=len(ips) or 1) as ex:
        for res in ex.map(probe_ip, ips):
            if res:
                ok.append(res)
    ok.sort(key=lambda x: x[1])
    if not ok:
        raise RuntimeError(f"All {len(ips)} IPs for {HOST} failed probe!")
    print("Healthy IPs:", [(ip, f"{dt:.2f}s") for ip, dt in ok], flush=True)
    return [ip for ip, _ in ok]


def next_ip() -> str:
    global _ip_idx
    with _tls_lock:
        ip = _healthy_ips[_ip_idx % len(_healthy_ips)]
        _ip_idx += 1
        return ip


def fetch_cdn(path: str, timeout: int = 45, retries: int = 5) -> bytes:
    last = None
    for attempt in range(retries):
        ip = next_ip()
        try:
            ctx = ssl.create_default_context()
            sock = socket.create_connection((ip, 443), timeout=12)
            conn = http.client.HTTPSConnection(ip, 443, timeout=timeout, context=ctx)
            conn.sock = ctx.wrap_socket(sock, server_hostname=HOST)
            conn.request("GET", path, headers={"Host": HOST, "User-Agent": "Mozilla/5.0"})
            r = conn.getresponse()
            data = r.read()
            st = r.status
            conn.close()
            if st == 200 and data:
                return data
            last = RuntimeError(f"HTTP {st} for {path} via {ip}")
        except Exception as e:
            last = e
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"Failed {path}: {last}")


def parse_bf_entries(data: bytes) -> dict[str, dict]:
    i, n = 0, len(data)
    strings = []
    while i < n - 8:
        if data[i] == 0x06:
            oid = int.from_bytes(data[i + 1 : i + 5], "little")
            if 1 <= oid < 2_000_000:
                j, slen, shift, ok = i + 5, 0, 0, True
                while j < n and shift <= 21:
                    b = data[j]
                    j += 1
                    slen |= (b & 0x7F) << shift
                    if not (b & 0x80):
                        break
                    shift += 7
                else:
                    ok = False
                if ok and 1 <= slen <= 300 and j + slen <= n:
                    raw = data[j : j + slen]
                    if all(32 <= c < 127 for c in raw):
                        strings.append((i, raw.decode("ascii")))
                        i = j + slen
                        continue
        i += 1
    entries = {}
    for idx in range(len(strings) - 1):
        pos1, s1 = strings[idx]
        pos2, s2 = strings[idx + 1]
        if len(s2) == 32 and re.fullmatch(r"[0-9A-Fa-f]{32}", s2) and (pos2 - pos1) < 200:
            end_s2 = pos2 + 6 + 32
            fsize = int.from_bytes(data[end_s2 : end_s2 + 8], "little") if end_s2 + 8 <= n else 0
            entries[s1] = {"md5": s2, "size": fsize}
    return entries


def parse_atlas_pages(atlas_text: str) -> list[str]:
    pages = []
    for line in atlas_text.splitlines():
        s = line.strip().lstrip("\ufeff").strip()
        if s and ":" not in s and s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            pages.append(s)
    return pages


def extract_one_spine(bundle_name: str, channel: str, info: dict) -> tuple[str, str, str]:
    slug = bundle_name[len("prefabs_spine_"):]
    out_dir = CC_DIR / slug
    if out_dir.is_dir() and any(out_dir.glob("*.atlas")) and (any(out_dir.glob("*.json")) or any(out_dir.glob("*.skel"))):
        return bundle_name, "skip", slug

    path = f"/cross/release/android/{channel}/Custom/{bundle_name}"
    raw = fetch_cdn(path, timeout=90, retries=5)
    idx = raw.rfind(b"UnityFS")
    if idx < 0:
        return bundle_name, "stub", "no UnityFS magic"

    env = UnityPy.load(io.BytesIO(raw[idx:]))
    skel_bytes = None
    skel_ext = ".json"
    atlas_bytes = None
    textures: dict[str, tuple[str, Image.Image]] = {}

    for o in env.objects:
        t = o.type.name
        if t == "TextAsset":
            d = o.read()
            name = (d.m_Name or "").strip()
            b = d.m_Script.encode("utf-8", "surrogateescape") if isinstance(d.m_Script, str) else bytes(d.m_Script)
            low_name = name.lower()
            if low_name.endswith(".atlas") or (b"size:" in b[:400] and (b"filter:" in b[:600] or b"format:" in b[:600])):
                if atlas_bytes is None or len(b) > len(atlas_bytes):
                    atlas_bytes = b
            elif low_name.endswith(".skel"):
                if skel_bytes is None or len(b) > len(skel_bytes):
                    skel_bytes = b
                    skel_ext = ".skel"
            elif b.lstrip().startswith(b"{") and b'"skeleton"' in b[:500]:
                if skel_bytes is None or len(b) > len(skel_bytes):
                    skel_bytes = b
                    skel_ext = ".json"
        elif t == "Texture2D":
            d = o.read()
            tname = (d.m_Name or "").strip()
            try:
                img = d.image
                if img is not None:
                    textures[tname.lower()] = (tname, img)
            except Exception:
                pass

    if not skel_bytes or len(skel_bytes) < 200 or not atlas_bytes or not textures:
        return bundle_name, "stub", f"skel={len(skel_bytes or b'')} atlas={len(atlas_bytes or b'')} tex={len(textures)}"

    atlas_text = atlas_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
    pages = parse_atlas_pages(atlas_text)
    if not pages:
        return bundle_name, "stub", "no pages in atlas"

    # Match each atlas page header to a Texture2D
    page_writes: list[tuple[str, Image.Image]] = []
    used_keys = set()
    for pg in pages:
        stem_low = Path(pg).stem.lower()
        hit = textures.get(stem_low)
        if not hit:
            # Fuzzy fallback: single texture or matching substring
            if len(pages) == 1 and len(textures) == 1:
                hit = next(iter(textures.values()))
            else:
                for tk, tv in textures.items():
                    if tk in used_keys:
                        continue
                    if tk == stem_low or stem_low.startswith(tk) or tk.startswith(stem_low):
                        hit = tv
                        break
        if not hit:
            return bundle_name, "fail", f"missing texture for atlas page {pg!r} (have {list(textures.keys())})"
        used_keys.add(hit[0].lower())
        page_writes.append((pg, hit[1]))

    # Write atomically via temp dir then rename
    tmp_dir = CC_DIR / f".tmp_{slug}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        (tmp_dir / f"{slug}{skel_ext}").write_bytes(skel_bytes)
        (tmp_dir / f"{slug}.atlas").write_text(atlas_text, encoding="utf-8")
        for pg, img in page_writes:
            out_png = tmp_dir / Path(pg).name
            img.save(out_png, format="PNG", optimize=False)
        if out_dir.exists():
            shutil.rmtree(out_dir)
        tmp_dir.rename(out_dir)
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        raise

    return bundle_name, "ok", f"{slug} ({channel}, {len(pages)}pg, {skel_ext})"


def clean_cg_name(bundle_name: str) -> tuple[str, str, str]:
    """Return (clean_slug, display_name, cg_type)."""
    if bundle_name.startswith("textures_bigs_uis_plot_cg_"):
        rest = bundle_name[len("textures_bigs_uis_plot_cg_"):]
        slug = re.sub(r"[^a-z0-9_]+", "_", rest.lower()).strip("_")
        return f"plot_cg_{slug}", f"Plot CG {rest.upper().replace('_', ' ')}", "plot-cg"
    rest = bundle_name[len("textures_bigs_uis_multiimg_"):]
    slug = re.sub(r"[^a-z0-9_]+", "_", rest.lower()).strip("_")
    return f"multi_{slug}", f"Multi CG {rest.replace('_', ' ').title()}", "multi-cg"


def extract_one_cg(bundle_name: str, channel: str, info: dict) -> tuple[str, str, list[dict]]:
    base_slug, base_name, cg_type = clean_cg_name(bundle_name)
    path = f"/cross/release/android/{channel}/Custom/{bundle_name}"
    raw = fetch_cdn(path, timeout=60, retries=5)
    idx = raw.rfind(b"UnityFS")
    if idx < 0:
        return bundle_name, "stub", []

    env = UnityPy.load(io.BytesIO(raw[idx:]))
    imgs = []
    for o in env.objects:
        if o.type.name == "Texture2D":
            d = o.read()
            try:
                img = d.image
                if img is not None and img.width >= 300 and img.height >= 200:
                    imgs.append((d.m_Name or base_slug, img))
            except Exception:
                pass
    if not imgs:
        return bundle_name, "stub", []

    out_records = []
    for i, (tname, img) in enumerate(imgs):
        slug = base_slug if len(imgs) == 1 else f"{base_slug}_{i+1}"
        name = base_name if len(imgs) == 1 else f"{base_name} #{i+1}"
        rgb = img.convert("RGBA") if img.mode not in ("RGB", "RGBA") else img
        # Hash pixels to deduplicate identical images later
        buf = io.BytesIO()
        rgb.save(buf, format="WEBP", quality=90, method=4)
        wbytes = buf.getvalue()
        h = hashlib.md5(wbytes).hexdigest()
        out_records.append({
            "slug": slug,
            "name": name,
            "type": cg_type,
            "channel": channel,
            "md5": h,
            "w": rgb.width,
            "h": rgb.height,
            "bytes": wbytes,
        })
    return bundle_name, "ok", out_records


def pretty_extra_label(slug: str) -> str:
    s = slug
    for pref in ("cg00", "cg0"):
        if s.lower().startswith(pref):
            return s.replace("_spine", "").replace("_", " ").title()
    m = re.match(r"^\d+_(skin|break|synchro)_(.+?)(?:_spine)?$", s, re.I)
    if m:
        kind, body = m.group(1).lower(), m.group(2)
        if kind == "break":
            return f"Break"
        if kind == "synchro":
            return f"Synchro"
        m2 = re.search(r"(\d+[a-z]*)$", body, re.I)
        if m2:
            return f"Skin {m2.group(1).upper()}"
        return body.replace("_", " ").title()
    return s.replace("_spine", "").replace("_", " ").title()


def build_extra_names(names_existing: dict) -> dict:
    # Map existing characterId -> (name, category)
    cid_info: dict[str, tuple[str, str]] = {}
    for k, v in names_existing.items():
        cid = str(v.get("characterId") or "")
        if cid and cid not in cid_info and v.get("name"):
            cid_info[cid] = (v["name"], v.get("category") or "角色动态")

    extra = {}
    for d in sorted(CC_DIR.iterdir()):
        if not d.is_dir():
            continue
        mid = f"crosscore/{d.name}"
        if mid in names_existing:
            continue
        slug = d.name
        low = slug.lower()
        cid = None
        name = None
        category = "角色动态"
        label = pretty_extra_label(slug)

        m_num = re.match(r"^(\d{4,5})_", slug)
        if m_num:
            raw_id = m_num.group(1)
            if raw_id in PREFIX_NAME_MAP:
                cid, name = PREFIX_NAME_MAP[raw_id]
            elif raw_id in cid_info:
                cid = raw_id
                name, category = cid_info[raw_id]
            elif raw_id[:4] + "0" in cid_info:
                cid = raw_id[:4] + "0"
                name, category = cid_info[cid]
            else:
                cid = raw_id
                m_body = re.match(r"^\d+_(?:skin|break|synchro)_([a-zA-Z]+)", slug)
                name = m_body.group(1).title() if m_body else slug
        elif low.startswith("cg"):
            category = "剧情CG"
            cid = re.match(r"^(cg\d+)", low).group(1) if re.match(r"^(cg\d+)", low) else None
            # Nice name: CG0085 Twinstarattendantsc -> CG0085 Twinstarattendants C
            clean = re.sub(r"_spine$", "", slug, flags=re.I).replace("_", " ")
            name = clean
            label = clean
        else:
            clean = re.sub(r"_spine$", "", slug, flags=re.I).replace("_", " ").title()
            name = clean
            label = clean

        extra[mid] = {
            "category": category,
            "characterId": cid,
            "game": "crosscore",
            "group": category,
            "label": f"{name} · {label}" if cid and not low.startswith("cg") else label,
            "name": name,
            "pma": True,
            "rank": 0,
            "source": "crosscore-cdn",
            "static": False,
            "title": f"{name} · {label}" if cid and not low.startswith("cg") else label,
        }
    return extra


def main() -> int:
    global _healthy_ips
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    CG_DIR.mkdir(parents=True, exist_ok=True)

    _healthy_ips = init_healthy_ips()

    print("Fetching curr/ver.bytes and curr_1/ver.bytes...", flush=True)
    e0 = parse_bf_entries(fetch_cdn("/cross/release/android/curr/ver.bytes"))
    e1 = parse_bf_entries(fetch_cdn("/cross/release/android/curr_1/ver.bytes"))
    print(f"Parsed manifests: curr={len(e0)} entries, curr_1={len(e1)} entries", flush=True)

    merged: dict[str, tuple[str, dict]] = {}
    for k, v in e0.items():
        merged[k] = ("curr", v)
    for k, v in e1.items():
        merged[k] = ("curr_1", v)  # anti-censor overrides curr

    # Save compact manifest summary
    spine_keys = sorted(k for k in merged if k.startswith("prefabs_spine_"))
    cg_keys = sorted(k for k in merged if k.startswith(("textures_bigs_uis_plot_cg_", "textures_bigs_uis_multiimg_")))
    MANIFEST_FILE.write_text(json.dumps({
        "updated_at": int(time.time()),
        "curr_count": len(e0),
        "curr1_count": len(e1),
        "spine_count": len(spine_keys),
        "cg_count": len(cg_keys),
        "curr1_cg_overrides": sum(1 for k in cg_keys if merged[k][0] == "curr_1"),
    }, indent=2))

    # 1. Extract missing Spine rigs
    local_dirs_low = {p.name.lower() for p in CC_DIR.iterdir() if p.is_dir()}
    missing_spines = [k for k in spine_keys if k[len("prefabs_spine_"):].lower() not in local_dirs_low]
    print(f"\n=== Extracting {len(missing_spines)} missing prefabs_spine_* bundles ===", flush=True)
    sp_stats = Counter()
    sp_fails = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(extract_one_spine, k, merged[k][0], merged[k][1]): k for k in missing_spines}
        done = 0
        for fut in as_completed(futs):
            done += 1
            k = futs[fut]
            try:
                bn, st, msg = fut.result()
                sp_stats[st] += 1
                if st == "fail":
                    sp_fails.append((bn, msg))
                if st in ("ok", "fail", "stub") and (done % 15 == 0 or st == "fail" or done == len(missing_spines)):
                    print(f"  [{done}/{len(missing_spines)}] {st}: {bn} -> {msg}", flush=True)
            except Exception as e:
                sp_stats["fail"] += 1
                sp_fails.append((k, str(e)))
                print(f"  [{done}/{len(missing_spines)}] ERR: {k} -> {e}", flush=True)
    print(f"SPINE RESULT: {dict(sp_stats)} (fails={len(sp_fails)})", flush=True)
    if sp_fails:
        print("  sample fails:", sp_fails[:10], flush=True)

    # 2. Extract CG gallery (plot_cg + multiimg)
    print(f"\n=== Extracting {len(cg_keys)} CG bundles (curr_1 overrides active) ===", flush=True)
    cg_stats = Counter()
    seen_md5: set[str] = set()
    cg_names: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(extract_one_cg, k, merged[k][0], merged[k][1]): k for k in cg_keys}
        done = 0
        for fut in as_completed(futs):
            done += 1
            k = futs[fut]
            try:
                bn, st, recs = fut.result()
                if st != "ok":
                    cg_stats[st] += 1
                    continue
                for rec in recs:
                    if rec["md5"] in seen_md5:
                        cg_stats["dedup"] += 1
                        continue
                    seen_md5.add(rec["md5"])
                    out_p = CG_DIR / f"{rec['slug']}.webp"
                    out_p.write_bytes(rec["bytes"])
                    cg_names[f"crosscore-cg/{rec['slug']}"] = {
                        "name": rec["name"],
                        "type": rec["type"],
                        "source": "crosscore-cdn-curr1" if rec["channel"] == "curr_1" else "crosscore-cdn-curr",
                        "antiCensor": rec["channel"] == "curr_1",
                        "w": rec["w"],
                        "h": rec["h"],
                    }
                    cg_stats["ok"] += 1
                if done % 60 == 0 or done == len(cg_keys):
                    print(f"  [{done}/{len(cg_keys)}] saved={cg_stats['ok']} dedup={cg_stats['dedup']} stub={cg_stats['stub']}", flush=True)
            except Exception as e:
                cg_stats["fail"] += 1
                if cg_stats["fail"] <= 10:
                    print(f"  [{done}/{len(cg_keys)}] CG ERR: {k} -> {e}", flush=True)

    CG_NAMES_FILE.write_text(json.dumps(dict(sorted(cg_names.items())), ensure_ascii=False, indent=2), encoding="utf-8")
    if GAME_ICON_SRC.is_file():
        shutil.copy2(GAME_ICON_SRC, GAME_ICON_DST)
    print(f"CG RESULT: {dict(cg_stats)} -> saved {len(cg_names)} entries to {CG_NAMES_FILE}", flush=True)

    # 3. Generate crosscore-extra-names.json
    names_existing = json.loads(NAMES_FILE.read_text(encoding="utf-8")) if NAMES_FILE.is_file() else {}
    extra_names = build_extra_names(names_existing)
    EXTRA_NAMES_FILE.write_text(json.dumps(extra_names, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"EXTRA NAMES: saved {len(extra_names)} entries to {EXTRA_NAMES_FILE}", flush=True)
    print(f"Total local assets/crosscore dirs now: {sum(1 for p in CC_DIR.iterdir() if p.is_dir())}", flush=True)
    print(f"Total local assets/crosscore-cg files now: {sum(1 for p in CG_DIR.iterdir() if p.is_file())}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
