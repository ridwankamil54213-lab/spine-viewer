#!/usr/bin/env python3
"""Unduh ulang model Nikke dari ArtHub (Talors1225/arthub-viewer-web/nikki).

Repo GitHub itu cuma menyimpan KATALOG + viewer, bukan berkas modelnya.
Aset aslinya ada di bucket R2 yang dipakai `arthub-cos.js`:

    katalog : raw.githubusercontent.com/Talors1225/arthub-viewer-web/main/
             nikki/nikki_chars.json           -> 2104 karakter
             nikki/character-names.json       -> 131 profil nama (opsional)
    aset    : https://pub-bdd986c6ec274f53b01df62ac49e02e2.r2.dev
             /nikki/spine_carved/<folder>/
             (PATH_REWRITES: /nikki/spine/ -> /nikki/spine_carved/)

Tiap karakter = satu cutscene: <nama>.skel (Spine binary 4.1.20) +
<nama>.atlas (`pma:true`) + satu/lebih halaman PNG yang disebut di atlas.

Aturan penulisan (sama seperti tools/mad-drama/refresh.py):
  * skel + atlas di-rename ke <id>.skel / <id>.atlas supaya id model stabil;
  * nama berkas HALAMAN tetap persis seperti baris di atlas — menggantinya
    bikin 404 walaupun filenya ada;
  * `spine_carved` dipakai apa adanya, tidak ada dekripsi/Unity bundle.

Idempoten: folder yang sudah punya skel + atlas + semua halaman dilewati.

Usage: python3 tools/nikke/refresh.py [--limit N] [--workers N]
"""
from __future__ import annotations

import argparse
import hashlib
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

VIEW = Path(__file__).resolve().parents[2]
OUT = Path(os.environ.get("NIKKE_OUT", str(VIEW / "assets" / "nikke")))
CATALOG = ("https://raw.githubusercontent.com/Talors1225/arthub-viewer-web/main/"
           "nikki/nikki_chars.json")
NAMES = ("https://raw.githubusercontent.com/Talors1225/arthub-viewer-web/main/"
         "nikki/character-names.json")
# Sumber nama karakter (diminta user): halaman https://nkas.pages.dev/nikkes/
# memuat /nk_data/nikkegg/characters.json lewat _astro/nikkes.js. Field `img`
# berisi "si_c102_00_s" -> kode c102, dan `name` sudah bahasa Inggris.
NKAS = "https://nkas.pages.dev/nk_data/nikkegg/characters.json"
# Situs saudara NKAS (dipakai /nikkes/ juga lewat new.json). 571 entri
# "c013_00" -> "Marian" menutup NPC/enemy yang tidak ada di 206 entri utama.
NKAS_L2D = "https://nkas-l2d.pages.dev/characters.json"
ASSET_ROOT = "https://pub-bdd986c6ec274f53b01df62ac49e02e2.r2.dev"
GH_RAW = "https://raw.githubusercontent.com/Talors1225/arthub-viewer-web/main"
COS_CONFIG = f"{GH_RAW}/arthub-cos-config.js"
FAV_CATALOG = f"{GH_RAW}/nikki/favorite-wallpapers/catalog.json"
UA = "spine-viewer-nikke-updater/1.0"
PAGE_EXT = (".png", ".webp", ".jpg", ".jpeg")

# Katalog ArtHub memakai label tipe berbahasa Tionghoa (剧情 / 过场, 目录素材,
# …). resourceType sudah berbahasa Inggris, jadi pakai itu untuk tampilan.
TYPE_LABEL = {
    "battle": "Battle", "lobby": "Lobby", "catalog": "Catalog",
    "skill": "Skill", "cutscene": "Cutscene", "other": "Other",
    "store": "Store", "idle": "Idle",
}


def fetch(url: str, timeout: int = 120, retries: int = 3) -> bytes:
    """curl; 404 -> FileNotFoundError, 5xx/timeout -> retry."""
    curl = shutil.which("curl") or "/usr/bin/curl"
    last = None
    for attempt in range(retries):
        # Beberapa objek R2 kena cached 403 walaupun file-nya ada. Cache-buster
        # mengubah URL sehingga CDN mengambil ulang dari origin (terbukti 200).
        fetch_url = url if attempt == 0 else (
            url + ("&" if "?" in url else "?") + f"_cb={int(time.time() * 1000)}")
        fd, tmp = tempfile.mkstemp(prefix="nikkedl-", suffix=".bin")
        os.close(fd)
        try:
            p = subprocess.run(
                [curl, "-sSL", "--max-time", str(timeout), "-A", UA,
                 "-o", tmp, "-w", "%{http_code}", fetch_url],
                capture_output=True, timeout=timeout + 20,
            )
            code = (p.stdout or b"").strip().decode("ascii", "replace")
            if p.returncode == 0 and code.startswith("2"):
                return Path(tmp).read_bytes()
            if code == "404":
                raise FileNotFoundError(url)
            last = f"HTTP {code} rc={p.returncode}"
        except FileNotFoundError:
            raise
        except Exception as e:  # noqa: BLE001
            last = e
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"gagal {url}: {last}")


def same_as_remote(path: Path, url: str) -> bool:
    """md5 berkas lokal == ETag live (HEAD). Gagal/tak ada -> False (unduh ulang)."""
    if not path.is_file():
        return False
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            etag = (r.headers.get("ETag") or "").strip('"')
    except Exception:  # noqa: BLE001
        return False
    return len(etag) == 32 and hashlib.md5(path.read_bytes()).hexdigest() == etag


def load_json(url: str):
    return json.loads(fetch(url, timeout=120).decode("utf-8", "replace"))


def load_overrides() -> dict[str, str]:
    try:
        raw = fetch(COS_CONFIG, timeout=60).decode("utf-8", "replace")
        m = re.search(r"window\.ARTHUB_COS_CONFIG\s*=\s*(\{.*\})\s*;?\s*$", raw, re.S)
        if not m:
            return {}
        cfg = json.loads(m.group(1))
        return cfg.get("assetOverrides") or {}
    except Exception:  # noqa: BLE001
        return {}


def resolve_override(overrides: dict[str, str], path: str) -> str | None:
    for frm, to in overrides.items():
        if path == frm:
            return to
        if frm.endswith("/") and path.startswith(frm):
            return to + urllib.parse.quote(path[len(frm):], safe="/")
    return None


def load_favorite_wallpapers() -> tuple[str, dict[str, dict]]:
    try:
        cat = load_json(FAV_CATALOG)
        prefix = str(cat.get("assetPrefix") or "").strip("/")
        items = {it["id"]: it for it in (cat.get("items") or []) if it.get("id")}
        return prefix, items
    except Exception:  # noqa: BLE001
        return "", {}


def atlas_pages(atlas: bytes) -> list[str]:
    """Nama halaman = baris ber-ekstensi gambar sebelum baris `size:`.

    Beberapa atlas ArtHub diawali BOM UTF-8; kalau tidak dibuang, nama
    halaman pertama jadi `\\ufeffc010_00.png` dan URL-nya 404.
    """
    pages = []
    text = atlas.decode("utf-8-sig", "replace")
    for line in text.splitlines():
        s = line.strip().lstrip("\ufeff").strip()
        if s.lower().endswith(PAGE_EXT) and "/" not in s and "\\" not in s:
            pages.append(s)
    return list(dict.fromkeys(pages))


def grab(ch: dict, workers_state: dict) -> tuple[str, str, str]:
    """(id, status, err). status = ok | skip | fail."""
    cid = ch["id"]
    cut = (ch.get("cutscenes") or [{}])[0]
    overrides = workers_state.get("overrides") or {}
    fav_prefix = workers_state.get("fav_prefix") or ""
    fav_map = workers_state.get("fav_map") or {}
    dest = OUT / cid
    # Entri `bursts/` tidak punya folder spine_carved; aslinya ada di objek
    # hash yang dirujuk nativeBurst. FavoriteItemScene memakai favorite-wallpapers.
    native = cut.get("nativeBurst") or ch.get("nativeBurst")
    wid = cut.get("wallpaperId")
    if native and (native.get("skeleton") or native.get("atlas")):
        skel_url = ASSET_ROOT + "/" + str(native["skeleton"]).lstrip("/")
        atlas_url = ASSET_ROOT + "/" + str(native["atlas"]).lstrip("/")
        page_urls = {k: ASSET_ROOT + "/" + str(v).lstrip("/")
                     for k, v in (native.get("pages") or {}).items()}
        def page_url(p: str) -> str:
            return page_urls.get(p) or f"{ASSET_ROOT}/{urllib.parse.quote(p)}"
    elif wid and wid in fav_map:
        scene = fav_map[wid]
        layer = (scene.get("layers") or [{}])[0]
        resource_root = f"{ASSET_ROOT}/{fav_prefix}/{urllib.parse.quote(wid)}"
        skel_url = f"{resource_root}/" + "/".join(
            urllib.parse.quote(seg) for seg in str(layer.get("skel") or "").lstrip("/").split("/"))
        atlas_url = f"{resource_root}/" + "/".join(
            urllib.parse.quote(seg) for seg in str(layer.get("atlas") or "").lstrip("/").split("/"))
        def page_url(p: str) -> str:
            return f"{resource_root}/textures/{urllib.parse.quote(p)}"
    else:
        raw_dir = (cut.get("dir") or "").strip("/")
        folder = raw_dir.split("/")[-1]
        skel_name = cut.get("skel") or f"{folder}.skel"
        atlas_name = cut.get("atlas") or f"{folder}.atlas"
        ov_base = (
            (resolve_override(overrides, f"/nikki/{raw_dir}/") if raw_dir else None)
            or resolve_override(overrides, f"/nikki/spine_carved/{folder}/")
        )
        base = ov_base.rstrip("/") if ov_base else f"{ASSET_ROOT}/nikki/spine_carved/{urllib.parse.quote(folder)}"
        skel_url = (resolve_override(overrides, f"/nikki/{raw_dir}/{skel_name}") if raw_dir else None) or f"{base}/{urllib.parse.quote(skel_name)}"
        atlas_url = (resolve_override(overrides, f"/nikki/{raw_dir}/{atlas_name}") if raw_dir else None) or f"{base}/{urllib.parse.quote(atlas_name)}"
        def page_url(p: str) -> str:
            return (resolve_override(overrides, f"/nikki/{raw_dir}/{p}") if raw_dir else None) or f"{base}/{urllib.parse.quote(p)}"

    # Lewati hanya kalau md5 SEMUA berkas lokal == ETag R2 live (R2 ETag = md5).
    if (dest / f"{cid}.skel").is_file() and (dest / f"{cid}.atlas").is_file():
        pages = atlas_pages((dest / f"{cid}.atlas").read_bytes())
        files = [(dest / f"{cid}.skel", skel_url), (dest / f"{cid}.atlas", atlas_url)] + [
            (dest / p, page_url(p)) for p in pages]
        if all(same_as_remote(f, u) for f, u in files):
            return cid, "skip", ""

    try:
        skel = fetch(skel_url)
        atlas = fetch(atlas_url)
        pages = atlas_pages(atlas)
        if not pages:
            return cid, "fail", "atlas tanpa halaman gambar"
        blobs = {}
        for p in pages:
            blobs[p] = fetch(page_url(p))
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{cid}.skel").write_bytes(skel)
        (dest / f"{cid}.atlas").write_bytes(atlas)
        for name, data in blobs.items():
            (dest / name).write_bytes(data)
        return cid, "ok", ""
    except FileNotFoundError as e:
        return cid, "fail", f"404 {str(e).split('/')[-1][:60]}"
    except Exception as e:  # noqa: BLE001
        return cid, "fail", str(e)[:110]


def load_nkas() -> tuple[dict, dict, dict]:
    """(kode cNNN -> nama, url -> nama, cNNN_NN -> nama) dari NKAS."""
    try:
        rows = json.loads(fetch(NKAS, timeout=90))
    except Exception:  # noqa: BLE001
        rows = []
    by_code, by_slug = {}, {}
    for x in rows:
        name = str(x.get("name") or "").strip()
        if not name:
            continue
        m = re.search(r"(c\d{3})", str(x.get("img") or ""))
        if m:
            by_code[m.group(1)] = name
        url = str(x.get("url") or "").strip().lower()
        # Url satu huruf ("d", "k") bikin false positive di slug; abaikan.
        if len(url) >= 3:
            by_slug[url] = name
    try:
        by_full = {str(k): str(v).strip() for k, v in
                   json.loads(fetch(NKAS_L2D, timeout=90)).items() if str(v).strip()}
    except Exception:  # noqa: BLE001
        by_full = {}
    return by_code, by_slug, by_full


def slug_name(slug: str, by_slug: dict) -> str | None:
    """Cocokkan url NKAS TERPANJANG yang terkandung dalam id model."""
    s = slug.lower()
    best = None
    for url, name in by_slug.items():
        if url in s and (best is None or len(url) > len(best[0])):
            best = (url, name)
    return best[1] if best else None


def build_names(chars: list, profiles: dict, by_code: dict, by_slug: dict,
                by_full: dict) -> dict:
    """Nama Inggris dari NKAS; label tipe dari resourceType (bukan Tionghoa)."""
    out = {}
    for ch in chars:
        cid = ch["id"]
        code = str(ch.get("characterCode") or "").strip()
        m_code = re.match(r"^c?(\d{3})(?:_|$)", code)
        norm_code = f"c{m_code.group(1)}" if m_code else ("c" + code.lstrip("c").zfill(3))
        nk_code = by_code.get(norm_code) if code else None
        # Slug matching cuma untuk entri yang memang bertanda karakter.
        # Kalau dipakai bebas, "EVE" nyangkut di "EventScene_*", "Ade" di
        # "madeinrush_*", dan "Mica" di "chemical".
        nk_slug = slug_name(cid, by_slug) if str(ch.get("characterName") or "").strip() else None
        m = re.search(r"(c\d{3})_(?:aim_|cover_)?(\d{2})", cid)
        full = by_full.get(f"{m[1]}_{m[2]}") if m else None
        prof = profiles.get(norm_code.lstrip("c")) if code else None
        prof_name = (prof or {}).get("characterNameEn") or ch.get("characterNameEn")
        raw_display = (ch.get("displayName") or ch.get("name") or cid).strip()
        # Bagian sebelum " · " biasanya ASCII ("Chapter4 Glass Back2").
        ascii_part = raw_display.split(" · ")[0].strip() or cid
        name = str(nk_code or full or nk_slug or prof_name or "").strip() or ascii_part
        # Jangkar terakhir: jangan biarkan aksara Tionghoa lolos ke UI.
        if re.search(r"[\u4e00-\u9fff]", name):
            cleaned = re.sub(r"\s+", " ", re.sub(r"[\u4e00-\u9fff]", "", name)).strip()
            # "角色 C013" -> "C013"; jangan biarkan jadi nama polos kalau
            # peta NKAS punya nama aslinya (Marian, Shifty, …).
            cm = re.fullmatch(r"[Cc](\d{3})", cleaned)
            if cm:
                cleaned = (by_full.get(f"c{cm[1]}_00")
                           or by_code.get(f"c{cm[1]}") or cleaned)
            name = cleaned or cid.split("/")[-1]
        # Nama kode polos dari katalog (mis. "C907") juga dapat nama aslinya.
        cm2 = re.fullmatch(r"[Cc](\d{3})", name)
        if cm2:
            name = (by_full.get(f"c{cm2[1]}_00")
                    or by_code.get(f"c{cm2[1]}") or name)
        rtype = ch.get("resourceType") or "other"
        tlabel = TYPE_LABEL.get(rtype, rtype.capitalize())
        out[f"nikke/{cid}"] = {
            "name": name,
            "display": f"{name} · {tlabel}",
            "characterName": name,
            "characterCode": code or None,
            "resourceType": rtype,
            "typeLabel": tlabel,
            "nameSource": ("nkas-code" if nk_code else "nkas-l2d" if full
                           else "nkas-slug" if nk_slug
                           else "arthub-profile" if prof_name else "catalog-ascii"),
            "source": "nkas.pages.dev/nikkes + arthub-viewer-web/nikki",
        }
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--names-only", action="store_true",
                    help="regenerasi _names.json saja, tanpa unduh model")
    a = ap.parse_args()

    print("mengambil katalog ArtHub nikki…", file=sys.stderr, flush=True)
    catalog = load_json(CATALOG)
    chars = catalog["characters"]
    try:
        profiles = (load_json(NAMES).get("entries") or {})
    except Exception:  # noqa: BLE001
        profiles = {}
    by_code, by_slug, by_full = load_nkas()
    print(f"karakter {len(chars)} · profil {len(profiles)} · NKAS {len(by_code)} kode / "
          f"{len(by_full)} entri l2d", file=sys.stderr, flush=True)
    if a.limit:
        chars = chars[: a.limit]

    names = build_names(chars, profiles, by_code, by_slug, by_full)
    # Jangan timpa _names.json yang sudah Inggris kalau kedua sumber NKAS mati.
    names_ok = bool(by_code or by_full)
    if not names_ok:
        print("PERINGATAN: sumber NKAS tidak tersedia — _names.json tidak diubah",
              file=sys.stderr, flush=True)
    if a.names_only:
        if not names_ok:
            raise SystemExit("sumber NKAS tidak tersedia — _names.json tidak diubah")
        (OUT / "_names.json").write_text(
            json.dumps(names, ensure_ascii=False, indent=1, sort_keys=True),
            encoding="utf-8")
        from collections import Counter
        src = Counter(v["nameSource"] for v in names.values())
        print(json.dumps({"mode": "names-only", "names": len(names),
                          "sources": dict(src)}, indent=1, ensure_ascii=False))
        return

    overrides = load_overrides()
    fav_prefix, fav_map = load_favorite_wallpapers()
    workers_state = {"overrides": overrides, "fav_prefix": fav_prefix, "fav_map": fav_map}

    OUT.mkdir(parents=True, exist_ok=True)
    counts, errors, failed_ids = {}, [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
        for i, (cid, status, err) in enumerate(
                pool.map(lambda c: grab(c, workers_state), chars), 1):
            counts[status] = counts.get(status, 0) + 1
            if status == "fail":
                errors.append(f"{cid}: {err}")
                failed_ids.append(cid)
            if i % 200 == 0 or i == len(chars):
                print(f"  {i}/{len(chars)}", file=sys.stderr, flush=True)

    if not a.limit and names_ok:
        (OUT / "_names.json").write_text(
            json.dumps(names, ensure_ascii=False, indent=1, sort_keys=True),
            encoding="utf-8")

    res = {
        "katalog": len(chars),
        "models": counts,
        "names": len(names),
        "errors": errors[:15],
        "failed_ids": sorted(failed_ids),
        "note": "mode uji — _names.json tidak ditulis" if a.limit else "ok",
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
