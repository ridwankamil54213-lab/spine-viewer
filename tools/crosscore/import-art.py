#!/usr/bin/env python3
"""Impor SELURUH katalog CrossCore dari ArtHub (https://arthub.skin/?game=crosscore).

crosscore.art sudah 410 Gone. Sumber sekarang:
  katalog   https://arthub.skin/crosscore/crosscore_chars.json
  override  https://arthub.skin/arthub-cos-config.js (assetOverrides per folder)
  aset      <crosscoreAssetsRoot>/crosscore/<dir><file>
  thumbnail https://arthub.skin/thumbs/index.json -> https://arthub.skin/thumbs/<path>

Satu entri katalog bisa punya beberapa `cutscenes` (mis. CG "阶段 2"); tiap
cutscene jadi satu model. Slug = nama folder `dir` (unik di katalog).

Struktur hasil:
  assets/crosscore/<slug>/<slug>.json|atlas|<slug>[_N].png
  assets/crosscore/_names.json            (id model -> nama/label/grup)
  public/thumbs/crosscore/<slug>.webp + _manifest.json
  data/crosscore-art-state.json           (ETag per URL saat diunduh)

Berkas lokal hanya dilewati kalau ETag LIVE (HEAD) sama dengan ETag saat
diunduh; HEAD gagal atau beda -> unduh ulang.

Usage:
    python3 tools/crosscore/import-art.py [--workers 8] [--limit N]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

VIEW = Path(__file__).resolve().parents[2]
CROSS = VIEW / "assets" / "crosscore"
THUMBS = VIEW / "public" / "thumbs" / "crosscore"
NAMES = CROSS / "_names.json"
MANIFEST = THUMBS / "_manifest.json"
STATE = VIEW / "data" / "crosscore-art-state.json"

SITE = "https://talors1225.github.io/arthub-viewer-web"
CATALOG_URL = SITE + "/crosscore/crosscore_chars.json"
CONFIG_URL = SITE + "/arthub-cos-config.js"
THUMB_INDEX = SITE + "/thumbs/index.json"
ASSET_ROOT = "https://assets-crosscore.arthub.skin"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Referer": SITE + "/",
}
PAGE_RE = re.compile(r"\.(png|webp|jpg|jpeg)$", re.I)


def quote_url(url: str) -> str:
    # dir memuat karakter non-ASCII (角色动态) dan kadang spasi.
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc,
                                    urllib.parse.quote(p.path, safe="/%"), p.query, ""))


def get(url: str, tries: int = 5, timeout: int = 120) -> tuple[bytes, str]:
    """(isi, etag)."""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(quote_url(url), headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), (r.headers.get("ETag") or "")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(min(20, 1.5 * (2 ** i)))
    raise RuntimeError(f"gagal mengambil {url}: {last}")


def head_etag(url: str) -> str:
    try:
        req = urllib.request.Request(quote_url(url), method="HEAD", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.headers.get("ETag") or ""
    except Exception:  # noqa: BLE001
        return ""


def catalog() -> dict:
    """Katalog live ArtHub, diratakan per cutscene. Gagal = exception."""
    raw, _ = get(CATALOG_URL, tries=3)
    data = json.loads(raw)
    cfg_js = get(CONFIG_URL, tries=3)[0].decode("utf-8", "replace")
    cfg, _ = json.JSONDecoder().raw_decode(cfg_js, cfg_js.index("{"))
    root = (cfg.get("crosscoreAssetsRoot") or ASSET_ROOT).rstrip("/")
    overrides = {k: v for k, v in (cfg.get("assetOverrides") or {}).items()
                 if k.startswith("/crosscore/")}
    scenes = []
    for e in data["characters"]:
        for i, c in enumerate(e.get("cutscenes") or []):
            d = c["dir"] if c["dir"].endswith("/") else c["dir"] + "/"
            base = overrides.get("/crosscore/" + d) or f"{root}/crosscore/{d}"
            scenes.append({
                "slug": d.rstrip("/").split("/")[-1],
                "entry": e, "cut": c, "index": i,
                "base": base if base.endswith("/") else base + "/",
            })
    return {
        "characters": scenes,
        "catalogUrl": data.get("catalogRevision") or CATALOG_URL,
        "coverage": {"entries": len(data["characters"]), "scenes": len(scenes)},
        "sig": hashlib.sha256(raw + cfg_js.encode()).hexdigest()[:16],
    }


def slug_of(x: dict) -> str:
    return x["slug"]


def atlas_pages(atlas: str) -> list[str]:
    return [l.strip() for l in atlas.splitlines()
            if l and not l.startswith(" ") and PAGE_RE.search(l.strip())]


def fetch_scene(x: dict, prev: dict) -> tuple[dict, dict]:
    """Unduh satu scene. prev = {url: etag} dari state. -> (hasil, etag baru)."""
    slug = x["slug"]
    out = CROSS / slug
    skel, atlas = out / f"{slug}.json", out / f"{slug}.atlas"
    res = {"slug": slug, "files": 0, "bytes": 0}
    if prev and skel.exists() and atlas.exists() and all(
            tag and head_etag(u) == tag for u, tag in prev.items()):
        return res, prev  # semua URL masih ETag yang sama dengan saat diunduh
    out.mkdir(parents=True, exist_ok=True)
    tags = {}
    skel_url = x["base"] + x["cut"]["skel"]
    atlas_url = x["base"] + x["cut"]["atlas"]
    skel_b, tags[skel_url] = get(skel_url)
    try:
        atlas_b, tags[atlas_url] = get(atlas_url, tries=2)
    except RuntimeError:
        # Katalog ArtHub kadang salah huruf besar (60320_skin_Dainslef03.atlas).
        alt = re.sub(r"_([a-z])([^_]*)\.atlas$", lambda m: "_" + m.group(1).upper() + m.group(2) + ".atlas",
                     x["cut"]["atlas"])
        atlas_url = x["base"] + alt
        atlas_b, tags[atlas_url] = get(atlas_url)
    text = atlas_b.decode("utf-8", "replace")
    total = len(skel_b) + len(atlas_b)
    for i, page in enumerate(atlas_pages(text)):
        local = f"{slug}{'' if i == 0 else '_' + str(i + 1)}{Path(page).suffix}"
        data, tags[x["base"] + page] = get(x["base"] + page)
        (out / local).write_bytes(data)
        text = text.replace(page, local)  # folder = stem, konvensi scanner
        total += len(data)
        res["files"] += 1
    skel.write_bytes(skel_b)
    atlas.write_text(text, encoding="utf-8")
    res["files"] += 2
    res["bytes"] = total
    return res, tags


def char_key(slug: str) -> str:
    """10010_skin_alps03_spine -> 10010 (id karakter); CG -> slug sendiri."""
    m = re.match(r"^(\d{5})_", slug)
    return m.group(1) if m else slug


def build_metadata(cat: dict) -> None:
    """Tulis _names.json, thumbnail, dan _manifest.json."""
    THUMBS.mkdir(parents=True, exist_ok=True)
    try:
        items = json.loads(get(THUMB_INDEX, tries=3)[0]).get("items") or {}
    except Exception as e:  # noqa: BLE001
        print(f"[thumb] index gagal: {e}", file=sys.stderr, flush=True)
        items = {}
    names, manifest = {}, {}
    for x in cat["characters"]:
        e, c, slug = x["entry"], x["cut"], x["slug"]
        mid = f"crosscore/{slug}"
        name = e.get("characterName") or e.get("displayName") or e.get("name") or slug
        variant = c.get("variant") or ""
        names[mid] = {
            "name": name.split(" · ")[0],
            "title": e.get("displayName") or name,
            "category": e.get("category"),
            "group": e.get("category"),
            "game": "crosscore",
            "characterId": char_key(slug) if e.get("category") == "角色动态"
            else e.get("id"),
            "label": " · ".join(p for p in (e.get("displayName"), variant if x["index"] else "")
                                if p) or slug,
            "spineVersion": e.get("spineVersion"),
            "pma": True,
            "static": False,
            "rank": x["index"],
            "source": "arthub.skin",
        }
        rel = items.get(f"crosscore:{e['id']}:{variant}") or items.get(f"crosscore:{e['id']}:默认")
        if not rel:
            continue
        dst = THUMBS / f"{slug}.webp"
        try:
            if not dst.exists():
                dst.write_bytes(get(f"{SITE}/thumbs/{rel}", tries=3)[0])
            manifest[mid] = dst.name
        except Exception as err:  # noqa: BLE001
            print(f"[thumb] {slug}: {err}", file=sys.stderr, flush=True)
    NAMES.parent.mkdir(parents=True, exist_ok=True)
    NAMES.write_text(json.dumps(names, ensure_ascii=False, indent=1, sort_keys=True),
                     encoding="utf-8")
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True),
                        encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0, help="batasi jumlah scene (uji)")
    a = ap.parse_args()
    t0 = time.time()
    try:
        cat = catalog()
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    scenes = cat["characters"][:a.limit] if a.limit else cat["characters"]
    print(f"[katalog] {len(scenes)} scene | {cat['coverage']} | sig {cat['sig']}",
          file=sys.stderr, flush=True)
    try:
        old = json.loads(STATE.read_text(encoding="utf-8")).get("etags") or {}
    except Exception:  # noqa: BLE001
        old = {}
    etags: dict[str, dict] = {}
    failed: list[str] = []
    files = nbytes = done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
        futs = {pool.submit(fetch_scene, x, old.get(x["slug"]) or {}): x for x in scenes}
        for fut in concurrent.futures.as_completed(futs):
            x = futs[fut]
            try:
                r, tags = fut.result()
                etags[x["slug"]] = tags
                files += r["files"]
                nbytes += r["bytes"]
            except Exception as e:  # noqa: BLE001
                failed.append(f"{x['slug']}: {e}")
            done += 1
            if done % 25 == 0 or done == len(scenes):
                print(f"  {done}/{len(scenes)} scene | {nbytes / 1e6:.0f} MB | "
                      f"gagal {len(failed)}", file=sys.stderr, flush=True)

    build_metadata(cat)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({
        "sig": cat["sig"], "catalogUrl": cat["catalogUrl"], "coverage": cat["coverage"],
        "scenes": sorted(x["slug"] for x in cat["characters"]),
        "etags": etags, "updated_at": int(time.time()),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    res = {
        "ok": not failed, "source": "arthub.skin", "sig": cat["sig"],
        "coverage": cat["coverage"], "scenes": len(scenes),
        "downloaded": files, "bytes": nbytes,
        "failed": len(failed), "errors": failed[:8],
        "seconds": round(time.time() - t0, 1),
        "names": len(json.loads(NAMES.read_text(encoding="utf-8"))),
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
