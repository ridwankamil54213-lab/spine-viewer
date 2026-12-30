#!/usr/bin/env python3
"""Live updater Chaos Zero Nightmare (`chaoszero`).

Sumber LIVE (tanpa wiki e7bot AES / tanpa Chromium):
  1. Model Spine + thumb rig: https://bennosleep.github.io/czn-animation-viewer/index.json
     - rigs/<slug>/skeleton.json (auto-gunzip jika 1f 8b) + skeleton.atlas + halaman tekstur (.webp/.png)
     - portrait_<x> -> assets/chaoszero/face/portrait/<x>/
     - model_<x>    -> assets/chaoszero/model/<x>/
     - lainnya      -> assets/chaoszero/<kind>/<slug>/
     - Folder disk-only (mis. *_collapse, *_skill_x) tidak pernah dihapus.
  2. Data karakter, kartu, thumbnail: https://czndecksmeta.com/ (scrape URL
     content-hashed `combatants.<hash>.json` + `cards.<hash>.json` di
     https://cdn.czndecksmeta.com/catalog/v2/en/)
     - _names.json di assets/chaoszero/_names.json (merge dengan entri lama)
     - Kartu skill di assets/czn-cards/<charId>/<sctName>.webp + index.json
     - Thumbnail karakter di public/thumbs/chaoszero/<charId>.png + _manifest.json

Pemakaian:
  python3 tools/czn/update.py --check
  python3 tools/czn/update.py --apply [--force] [--skip-publish] [--out DIR] [--limit N]
  python3 tools/czn/update.py --self-check
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VIEW = Path(__file__).resolve().parents[2]
CHAOS_DIR = VIEW / "assets" / "chaoszero"
CARDS_DIR = VIEW / "assets" / "czn-cards"
THUMBS_DIR = VIEW / "public" / "thumbs" / "chaoszero"
STATE_PATH = VIEW / "data" / "chaoszero-update-state.json"

RIG_BASE = os.environ.get("CZN_RIG_BASE", "https://bennosleep.github.io/czn-animation-viewer").rstrip("/")
RIG_INDEX_URL = f"{RIG_BASE}/index.json"
META_SITE = os.environ.get("CZN_META_SITE", "https://czndecksmeta.com").rstrip("/")
META_CDN = os.environ.get("CZN_META_CDN", "https://cdn.czndecksmeta.com").rstrip("/")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"

RARITY_MAP = {"SSR": 5, "SR": 4, "R": 3, "N": 2}
CARD_RARITY_MAP = {
    "RARITY_COMMON": "common",
    "RARITY_RARE": "rare",
    "RARITY_UNIQUE": "unique",
    "RARITY_LEGEND": "legend",
}
PAGE_RE = re.compile(r"\.(png|webp|jpg|jpeg)$", re.I)


def log(msg: str) -> None:
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def quote_url(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, urllib.parse.quote(p.path, safe="/%"), p.query, ""))


def http_get(url: str, timeout: int = 45, retries: int = 3) -> tuple[bytes, str]:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(quote_url(url), headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), (r.headers.get("ETag") or "")
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"gagal mengambil {url}: {last_err}")


def http_head_etag(url: str, timeout: int = 15) -> str:
    try:
        req = urllib.request.Request(quote_url(url), headers={"User-Agent": UA}, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.headers.get("ETag") or ""
    except Exception:
        return ""


def slug_to_rel(slug: str, kind: str = "") -> str:
    if slug.startswith("portrait_"):
        return f"face/portrait/{slug[len('portrait_'):]}"
    if slug.startswith("model_"):
        return f"model/{slug[len('model_'):]}"
    k = re.sub(r"[^a-z0-9_-]+", "", (kind or "extra").lower()) or "extra"
    return f"{k}/{slug}"


def norm_ego(raw: str | None) -> str:
    s = (raw or "").strip().lower()
    if s.startswith("ego_"):
        s = s[4:]
    return s


def norm_rarity(raw) -> int:
    if isinstance(raw, int):
        return raw
    return RARITY_MAP.get(str(raw or "").upper(), 0)


def atlas_pages(atlas_text: str) -> list[str]:
    out = []
    for line in atlas_text.splitlines():
        s = line.strip()
        if not s or line.startswith((" ", "\t")) or ":" in s:
            continue
        if PAGE_RE.search(s):
            out.append(s)
    return out


def discover_czndecksmeta_urls() -> tuple[str, str]:
    """Scrape https://czndecksmeta.com/ untuk URL combatants.<hash>.json & cards.<hash>.json."""
    html_b, _ = http_get(f"{META_SITE}/", timeout=15, retries=2)
    html = html_b.decode("utf-8", "replace")
    urls = sorted(set(re.findall(
        r"https://cdn\.(?:czndecksmeta|cznmetadecks)\.com/catalog/v2/en/[a-zA-Z0-9._-]+\.json", html
    )))
    comb = next((u for u in urls if "/combatants." in u), "")
    cards = next((u for u in urls if "/cards." in u), "")
    if not comb or not cards:
        raise RuntimeError("URL combatants/cards tidak ditemukan di HTML czndecksmeta.com")
    return comb, cards


def local_char_count(out_root: Path) -> int:
    try:
        names = json.loads((out_root / "_names.json").read_text(encoding="utf-8"))
        return len({str(v.get("charId")) for v in names.values() if isinstance(v, dict) and v.get("charId")})
    except Exception:
        return 0


def fetch_live_snapshot() -> dict:
    idx_raw, _ = http_get(RIG_INDEX_URL, timeout=30)
    idx = json.loads(idx_raw.decode("utf-8"))
    rigs = idx.get("rigs") or []
    rigs_sig = hashlib.sha256(idx_raw).hexdigest()[:12]

    comb_url = cards_url = comb_hash = cards_hash = ""
    combatants: list[dict] = []
    cards: list[dict] = []
    meta_blocked = ""
    try:
        comb_url, cards_url = discover_czndecksmeta_urls()
        comb_hash = comb_url.rsplit(".", 2)[-2]
        cards_hash = cards_url.rsplit(".", 2)[-2]
        comb_raw, _ = http_get(comb_url, timeout=15, retries=1)
        cards_raw, _ = http_get(cards_url, timeout=15, retries=1)
        combatants = json.loads(comb_raw.decode("utf-8"))
        cards = json.loads(cards_raw.decode("utf-8"))
        sig = hashlib.sha256(idx_raw + comb_raw + cards_raw).hexdigest()[:16]
    except Exception as exc:
        meta_blocked = str(exc)
        log(f"peringatan: metadata czndecksmeta dilewati ({meta_blocked}); lanjut pakai rig bennosleep + cache lokal")
        sig = hashlib.sha256(idx_raw + comb_hash.encode() + cards_hash.encode()).hexdigest()[:16]

    return {
        "sig": sig,
        "rigs_sig": rigs_sig,
        "comb_url": comb_url,
        "cards_url": cards_url,
        "comb_hash": comb_hash,
        "cards_hash": cards_hash,
        "rigs": rigs,
        "combatants": combatants,
        "cards": cards,
        "meta_blocked": meta_blocked,
    }


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def rig_on_disk(out_root: Path, rel: str) -> bool:
    d = out_root / rel
    if not d.is_dir():
        return False
    return any(f.is_file() and f.name.endswith(".json") and f.name != "_names.json" for f in d.iterdir())


def download_rig(rig: dict, out_root: Path, prev_etag: str) -> tuple[str, str, bool]:
    """Unduh satu rig dari bennosleep. -> (slug, etag, downloaded)."""
    slug = rig["slug"]
    rel = slug_to_rel(slug, rig.get("kind") or "")
    dest = out_root / rel
    skel_url = f"{RIG_BASE}/rigs/{slug}/skeleton.json"

    if prev_etag and rig_on_disk(out_root, rel):
        live_etag = http_head_etag(skel_url)
        if live_etag and live_etag == prev_etag:
            return slug, prev_etag, False

    skel_raw, etag = http_get(skel_url, timeout=60)
    if skel_raw[:2] == b"\x1f\x8b":
        skel_raw = gzip.decompress(skel_raw)
    atlas_raw, _ = http_get(f"{RIG_BASE}/rigs/{slug}/skeleton.atlas", timeout=60)
    atlas_txt = atlas_raw.decode("utf-8", "replace")

    stem = dest.name
    dest.mkdir(parents=True, exist_ok=True)
    (dest / f"{stem}.json").write_bytes(skel_raw)
    (dest / f"{stem}.atlas").write_bytes(atlas_raw)
    for pg in atlas_pages(atlas_txt):
        pg_data, _ = http_get(f"{RIG_BASE}/rigs/{slug}/{pg}", timeout=60)
        (dest / os.path.basename(pg)).write_bytes(pg_data)
    return slug, etag, True


def group_cards_by_combatant(combatants: list[dict], cards: list[dict]) -> dict[str, list[dict]]:
    by_card_id = {c.get("cardId"): c for c in cards if c.get("cardId")}
    by_char_id: dict[str, list[dict]] = {}
    for c in cards:
        cid_raw = str(c.get("cardId") or "")
        m = re.match(r"^c_(\d+)_", cid_raw)
        if m:
            by_char_id.setdefault(m.group(1), []).append(c)
        sct = str(c.get("sctName") or "")
        m2 = re.search(r"_(\d{4,5})_", sct)
        if m2 and (not m or m2.group(1) != m.group(1)):
            by_char_id.setdefault(m2.group(1), []).append(c)

    out: dict[str, list[dict]] = {}
    for cb in combatants:
        cid = str(cb.get("charId") or "").strip()
        if not cid:
            continue
        seen = set()
        clist = []
        for card_id in list(cb.get("startCardIds") or []) + list(cb.get("sparkCardIds") or []):
            c = by_card_id.get(card_id)
            if c and card_id not in seen:
                seen.add(card_id)
                clist.append(c)
        for c in by_char_id.get(cid) or []:
            card_id = c.get("cardId") or c.get("sctName")
            if card_id and card_id not in seen:
                seen.add(card_id)
                clist.append(c)
        if clist:
            out[cid] = clist
    return out


def card_belongs_to_other(filename: str, cid: str, valid_ids: set[str]) -> bool:
    m = re.search(r"_(\d{4,5})_", filename)
    return bool(m and m.group(1) != cid and m.group(1) in valid_ids)


def sync_cards(combatants: list[dict], cards: list[dict], cards_dir: Path, workers: int) -> tuple[int, int]:
    """Unduh gambar kartu baru + perbarui assets/czn-cards/index.json."""
    cards_dir.mkdir(parents=True, exist_ok=True)
    idx_path = cards_dir / "index.json"
    try:
        existing = json.loads(idx_path.read_text(encoding="utf-8"))
    except Exception:
        existing = {}

    grouped = group_cards_by_combatant(combatants, cards)
    cb_map = {str(c.get("charId")): c for c in combatants if c.get("charId")}

    jobs = []
    for cid, clist in grouped.items():
        for c in clist:
            sct = (c.get("sctName") or "").strip()
            if not sct or sct == "none":
                continue
            dest = cards_dir / cid / f"{sct}.webp"
            if not (dest.is_file() and dest.stat().st_size > 100):
                jobs.append((sct, dest))

    def fetch_card_img(sct: str, dest: Path) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("@2x.webp", ".webp"):
            try:
                data, _ = http_get(f"{META_CDN}/thumbnails/{sct}{suffix}", timeout=30, retries=2)
                if len(data) > 100:
                    dest.write_bytes(data)
                    return True
            except Exception:
                continue
        return False

    downloaded = 0
    if jobs:
        log(f"mengunduh {len(jobs)} gambar kartu baru dari czndecksmeta …")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for ok in pool.map(lambda j: fetch_card_img(*j), jobs):
                if ok:
                    downloaded += 1

    # Merge index.json without destroying existing rich `descs`
    valid_ids = set(cb_map.keys()) | set(existing.keys())
    for cid, clist in grouped.items():
        cb = cb_map.get(cid) or {}
        ego = norm_ego(cb.get("egoType"))
        prev_entry = existing.get(cid) or {}
        prev_by_file = {x.get("file"): x for x in (prev_entry.get("cards") or []) if x.get("file")}
        merged_cards = []
        seen_files = set()
        for c in clist:
            sct = (c.get("sctName") or "").strip()
            if not sct or sct == "none":
                continue
            fn = f"{sct}.webp"
            if fn in seen_files:
                continue
            seen_files.add(fn)
            if not (cards_dir / cid / fn).is_file():
                continue
            old = prev_by_file.get(fn) or {}
            kind = sct.split("_", 1)[0] if "_" in sct else "card"
            desc = c.get("description") or old.get("desc") or ""
            merged_cards.append({
                **old,
                "file": fn,
                "kind": old.get("kind") or kind,
                "name": c.get("name") or old.get("name") or sct,
                "cost": c.get("cost") if c.get("cost") is not None else old.get("cost", 0),
                "rarity": CARD_RARITY_MAP.get(c.get("rarity") or "", old.get("rarity") or "common"),
                "sort": c.get("sort") or old.get("sort") or "",
                "ego": ego or old.get("ego") or "",
                "desc": desc,
                "video": (cards_dir / cid / f"{sct}.webm").is_file(),
            })
        # Keep local-only card files for this char, prune any cross-character leaks
        for fn, old in prev_by_file.items():
            if fn in seen_files:
                continue
            fp = cards_dir / cid / fn
            if card_belongs_to_other(fn, cid, valid_ids):
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if fp.is_file():
                merged_cards.append(old)
        if merged_cards:
            existing[cid] = {
                "name": cb.get("name") or prev_entry.get("name") or cid,
                "ego": ego or prev_entry.get("ego") or "",
                "cards": merged_cards,
            }

    tmp = idx_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(existing, ensure_ascii=False, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp, idx_path)
    return len(grouped), downloaded


def extract_char_id(rel: str, valid_ids: set[str]) -> str:
    leaf = rel.split("/")[-1]
    for tok in (leaf, leaf.split("_")[0]):
        if tok in valid_ids:
            return tok
    m = re.search(r"(\d{4,7})", leaf)
    if m and m.group(1) in valid_ids:
        return m.group(1)
    return ""


def sync_names_and_thumbs(
    rigs: list[dict],
    combatants: list[dict],
    out_root: Path,
    thumbs_dir: Path,
    workers: int,
) -> tuple[int, int]:
    """Perbarui assets/chaoszero/_names.json + public/thumbs/chaoszero/*.png + _manifest.json."""
    names_path = out_root / "_names.json"
    try:
        names = json.loads(names_path.read_text(encoding="utf-8"))
    except Exception:
        names = {}

    cb_map = {str(c.get("charId")): c for c in combatants if c.get("charId")}
    valid_ids = set(cb_map.keys())
    rig_by_rel = {slug_to_rel(r["slug"], r.get("kind") or ""): r for r in rigs}

    # Walk all model folders currently on disk (including disk-only + newly downloaded)
    rels = []
    if out_root.is_dir():
        for root, _, files in os.walk(out_root):
            if any(f.endswith(".json") and f != "_names.json" for f in files):
                rels.append(os.path.relpath(root, out_root).replace("\\", "/"))

    thumb_sources: dict[str, str] = {}
    for r in rigs:
        th = (r.get("thumb") or "").strip()
        if th:
            cid = str(r.get("id") or "").split("_")[0]
            if cid and cid not in thumb_sources:
                thumb_sources[cid] = f"{RIG_BASE}/{th.lstrip('/')}"

    for rel in sorted(rels):
        r = rig_by_rel.get(rel) or {}
        old = names.get(rel) or {}
        cid = extract_char_id(rel, valid_ids) or str(old.get("charId") or "")
        cb = cb_map.get(cid)
        if cb:
            names[rel] = {
                "name": cb.get("name") or old.get("name") or r.get("name") or cid,
                "kind": r.get("kind") or old.get("kind") or "",
                "subtype": r.get("subtype") if r.get("subtype") is not None else old.get("subtype"),
                "charId": cid,
                "charType": old.get("charType") or "CHAR_COMBATANT",
                "ego": norm_ego(cb.get("egoType")) or old.get("ego") or "",
                "job": (cb.get("className") or "").lower() or old.get("job") or "",
                "rarity": norm_rarity(cb.get("rarity")) or old.get("rarity") or 0,
                "source": "czndecksmeta",
            }
        elif r and r.get("name") and rel not in names:
            names[rel] = {
                "name": r["name"],
                "kind": r.get("kind") or "",
                "subtype": r.get("subtype"),
                "charId": cid or "",
                "source": "bennosleep",
            }

    tmp_n = names_path.with_suffix(".tmp")
    tmp_n.write_text(json.dumps(names, ensure_ascii=False, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp_n, names_path)

    # Download missing thumbnails (prefer bennosleep PNG, fallback czndecksmeta shortcut webp)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    need_thumbs = []
    for cid in sorted(valid_ids):
        png = thumbs_dir / f"{cid}.png"
        webp = thumbs_dir / f"{cid}.webp"
        if png.is_file() and png.stat().st_size > 100:
            continue
        if webp.is_file() and webp.stat().st_size > 100:
            continue
        need_thumbs.append(cid)

    def fetch_thumb(cid: str) -> bool:
        if cid in thumb_sources:
            try:
                data, _ = http_get(thumb_sources[cid], timeout=25, retries=2)
                if len(data) > 100:
                    ext = ".webp" if thumb_sources[cid].lower().endswith(".webp") else ".png"
                    (thumbs_dir / f"{cid}{ext}").write_bytes(data)
                    return True
            except Exception:
                pass
        try:
            data, _ = http_get(f"{META_CDN}/face/character/shortcut_face_character_{cid}.webp", timeout=25, retries=2)
            if len(data) > 100:
                (thumbs_dir / f"{cid}.webp").write_bytes(data)
                return True
        except Exception:
            pass
        return False

    thumbs_dl = 0
    if need_thumbs:
        log(f"mengunduh {len(need_thumbs)} thumbnail karakter baru …")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for ok in pool.map(fetch_thumb, need_thumbs):
                if ok:
                    thumbs_dl += 1

    # Rebuild _manifest.json
    manifest = {}
    for rel in sorted(rels):
        info = names.get(rel) or {}
        cid = str(info.get("charId") or "")
        if not cid:
            continue
        if (thumbs_dir / f"{cid}.png").is_file():
            manifest[f"chaoszero/{rel}"] = f"{cid}.png"
        elif (thumbs_dir / f"{cid}.webp").is_file():
            manifest[f"chaoszero/{rel}"] = f"{cid}.webp"
    man_path = thumbs_dir / "_manifest.json"
    tmp_m = man_path.with_suffix(".tmp")
    tmp_m.write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp_m, man_path)
    return len(names), thumbs_dl


def self_check() -> None:
    assert slug_to_rel("portrait_1003_front", "portrait") == "face/portrait/1003_front"
    assert slug_to_rel("model_1003", "model") == "model/1003"
    assert slug_to_rel("liveevent_1003", "event") == "event/liveevent_1003"
    assert norm_ego("EGO_INSTINCT") == "instinct"
    assert norm_rarity("SSR") == 5 and norm_rarity("SR") == 4
    assert atlas_pages("\n1003.webp\nsize: 1024,1024\nregion\n  xy: 0,0\n") == ["1003.webp"]
    g = group_cards_by_combatant(
        [
            {"charId": "1003", "cardPack": "shared", "startCardIds": ["c_1003_srt1"], "sparkCardIds": []},
            {"charId": "1040", "cardPack": "shared", "startCardIds": ["c_1040_srt1"], "sparkCardIds": []},
        ],
        [
            {"cardId": "c_1003_srt1", "pack": "shared", "sctName": "start_1003_01"},
            {"cardId": "c_1040_srt1", "pack": "shared", "sctName": "start_1040_01"},
        ],
    )
    assert [c["cardId"] for c in g["1003"]] == ["c_1003_srt1"], g
    assert [c["cardId"] for c in g["1040"]] == ["c_1040_srt1"], g
    assert card_belongs_to_other("start_1040_01.webp", "1003", {"1003", "1040"})
    assert not card_belongs_to_other("start_1003_01.webp", "1003", {"1003", "1040"})
    print("self-check OK")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-publish", action="store_true")
    ap.add_argument("--out", default=str(CHAOS_DIR))
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return 0

    out_root = Path(args.out)
    snap = fetch_live_snapshot()
    state = load_state()
    rigs = snap["rigs"]
    rig_etags = dict(state.get("rig_etags") or {})

    missing_rigs = []
    have_rigs = 0
    for r in rigs:
        rel = slug_to_rel(r["slug"], r.get("kind") or "")
        if rig_on_disk(out_root, rel):
            have_rigs += 1
        else:
            missing_rigs.append(r)

    if snap["meta_blocked"]:
        char_cnt = local_char_count(out_root)
        meta_tag = snap["comb_hash"][:8] if snap["comb_hash"] else "blocked"
        meta_stat = "meta 403" if "403" in snap["meta_blocked"] else "meta unavailable"
        char_part = f" / {char_cnt} char lokal" if char_cnt else ""
        ver_label = f"rigs:{snap['rigs_sig'][:8]} · meta:{meta_tag} ({len(rigs)} rig / {meta_stat}{char_part})"
        meta_changed = state.get("rigs_sig") != snap["rigs_sig"]
    else:
        ver_label = f"rigs:{snap['rigs_sig'][:8]} · meta:{snap['comb_hash'][:8]} ({len(rigs)} rig / {len(snap['combatants'])} char)"
        meta_changed = (
            state.get("comb_hash") != snap["comb_hash"]
            or state.get("cards_hash") != snap["cards_hash"]
            or state.get("rigs_sig") != snap["rigs_sig"]
        )

    if args.check or not args.apply:
        res = {
            "ok": True,
            "mode": "check",
            "changed": bool(missing_rigs) or meta_changed,
            "version": ver_label,
            "expected": len(rigs),
            "have": have_rigs,
            "new": len(missing_rigs),
            "new_ids": [f"chaoszero/{slug_to_rel(r['slug'], r.get('kind') or '')}" for r in missing_rigs[:20]],
            "sources": {
                "bennosleep": snap["rigs_sig"],
                "czndecksmeta_combatants": snap["comb_hash"],
                "czndecksmeta_cards": snap["cards_hash"],
            },
        }
        if snap["meta_blocked"]:
            res["meta_blocked"] = snap["meta_blocked"]
            res["note"] = "Rig live dari bennosleep.github.io OK; metadata cdn.czndecksmeta.com diblokir Cloudflare (403), memakai cache lokal."
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0

    t0 = time.time()
    targets = list(rigs) if args.force else list(missing_rigs)
    if args.limit > 0:
        targets = targets[: args.limit]

    log(f"Chaos Zero Nightmare ({ver_label}): {len(targets)}/{len(rigs)} rig untuk diunduh")
    new_ids = []
    written = 0
    errors = []

    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(download_rig, r, out_root, "" if args.force else rig_etags.get(r["slug"], "")): r
                for r in targets
            }
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                r = futs[fut]
                done += 1
                try:
                    slug, etag, did_dl = fut.result()
                    if etag:
                        rig_etags[slug] = etag
                    if did_dl:
                        written += 1
                        new_ids.append(f"chaoszero/{slug_to_rel(slug, r.get('kind') or '')}")
                    if done % 25 == 0 or done == len(targets):
                        log(f"  rig {done}/{len(targets)} (diunduh: {written}, gagal: {len(errors)})")
                except Exception as e:
                    errors.append({"slug": r["slug"], "error": str(e)})
                    log(f"  ! rig {r['slug']}: {e}")

    cards_chars = cards_dl = names_cnt = thumbs_dl = 0
    if not args.skip_publish:
        if snap["combatants"] and snap["cards"]:
            log("menyegarkan kartu skill dari czndecksmeta …")
            cards_chars, cards_dl = sync_cards(snap["combatants"], snap["cards"], CARDS_DIR, args.workers)
        else:
            log("melewati sinkronisasi kartu (metadata czndecksmeta tidak tersedia; cache lokal dipertahankan)")
        log("menyegarkan _names.json & thumbnail …")
        names_cnt, thumbs_dl = sync_names_and_thumbs(rigs, snap["combatants"], out_root, THUMBS_DIR, args.workers)
        save_state({
            "sig": snap["sig"],
            "rigs_sig": snap["rigs_sig"],
            "comb_hash": state.get("comb_hash", "") if snap["meta_blocked"] else snap["comb_hash"],
            "cards_hash": state.get("cards_hash", "") if snap["meta_blocked"] else snap["cards_hash"],
            "rig_etags": rig_etags,
            "updated_at": int(time.time()),
        })

    print(json.dumps({
        "ok": len(errors) == 0,
        "mode": "apply",
        "version": ver_label,
        "written": written,
        "new": len(new_ids),
        "new_ids": new_ids,
        "cards_chars": cards_chars,
        "cards_downloaded": cards_dl,
        "names_count": names_cnt,
        "thumbs_downloaded": thumbs_dl,
        "extracted": True,
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }, ensure_ascii=False, indent=1))
    return 0 if not errors else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as err:
        print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False))
        sys.exit(1)
