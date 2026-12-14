#!/usr/bin/env python3
"""Live updater untuk Merge Maid Cafe - Isekai Story (puzzle.merge.maid.cafe).

Sumber: APK terbaru di APKPure via HTTP Range:
    https://d.apkpure.net/b/APK/puzzle.merge.maid.cafe?version=latest
Mengunduh HANYA entri `assets/bin/Data/data.unity3d` (tidak terkompresi) lalu
mengekstrak aset Spine 4.2.43 karakter (LD, loading/cutscene, SD maids, SD customers)
dan melewati ratusan aset furniture/properti dekorasi kafe.

Penggunaan:
    /srv/venv-spine/bin/python tools/mergemaidcafe/update.py --check
    /srv/venv-spine/bin/python tools/mergemaidcafe/update.py --apply [--force] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import UnityPy

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "assets" / "mergemaidcafe"
CACHE_DIR = ROOT / "cache" / "mergemaidcafe"
DATA_CACHE = CACHE_DIR / "data.unity3d"
STATE_FILE = ROOT / "data" / "mergemaidcafe-state.json"

APK_URL = "https://d.apkpure.net/b/APK/puzzle.merge.maid.cafe?version=latest"
TARGET_ENTRY = "assets/bin/Data/data.unity3d"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
)

EXCLUDE_RE = re.compile(
    r"(logo|effect|_icon$|icon_|banner|vending_machine|fishingboat|"
    r"fishing_fishes|gacha_production|maker_01_sd|walldeco|cupcake|"
    r"goldworm|potion|cumulative|silhouette|missionpass2?\.skel)",
    re.I,
)
INCLUDE_RE = re.compile(
    r"(_ld\b|_ld_|_ld2\b|_sd\b|_sd_|customer|_loading|cutscene|"
    r"arcade_kurone|kokomi_bingo|aku_eatingpudding|yuki_matchcard|"
    r"missionpass_summer|event_fishing|villain_|submaid_|^maid\d|^mate\d|"
    r"^mate_|^ch_academy|^ch_maid|^ch_mate|^cos_maid|^cos_mate|^npc_|"
    r"^ahe\.skel|^kori\.skel)",
    re.I,
)


def _log(msg: str) -> None:
    sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


def is_character_skel(name: str) -> bool:
    return bool(INCLUDE_RE.search(name) and not EXCLUDE_RE.search(name))


def _http_open(url: str, headers: dict[str, str] | None = None, method: str = "GET"):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h, method=method)
    return urllib.request.urlopen(req, timeout=60)


class _TailOnlyFile:
    def __init__(self, size: int, tail_start: int, tail: bytes) -> None:
        self.size = size
        self.tail_start = tail_start
        self.tail = tail
        self.pos = 0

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

    def seekable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        if n < 0:
            n = self.size - self.pos
        end = min(self.size, self.pos + n)
        if self.pos < self.tail_start:
            raise RuntimeError("Central directory berada di luar jendela tail")
        chunk = self.tail[self.pos - self.tail_start : end - self.tail_start]
        self.pos += len(chunk)
        return chunk


def probe_latest() -> dict:
    with _http_open(APK_URL, method="HEAD") as r:
        final_url = r.geturl()
        total_size = int(r.headers.get("Content-Length") or 0)
    if total_size <= 0:
        raise RuntimeError("Server tidak mengirim Content-Length untuk APK")

    m = re.search(r"_([0-9]+(?:\.[0-9]+)+)_APKPure", urllib.parse.unquote(final_url))
    version = m.group(1) if m else "unknown"

    tail_len = min(1024 * 1024, total_size)
    tail_start = total_size - tail_len
    with _http_open(final_url, {"Range": f"bytes={tail_start}-{total_size - 1}"}) as r:
        tail = r.read()

    with zipfile.ZipFile(_TailOnlyFile(total_size, tail_start, tail)) as z:
        info = z.getinfo(TARGET_ENTRY)
        if info.compress_type != 0:
            raise RuntimeError(
                f"{TARGET_ENTRY} terkompresi (compress_type={info.compress_type}), "
                "tidak bisa di-stream langsung"
            )
        hdr_off = info.header_offset
        data_size = info.file_size

    with _http_open(final_url, {"Range": f"bytes={hdr_off}-{hdr_off + 29}"}) as r:
        lfh = r.read()
    if len(lfh) != 30:
        raise RuntimeError(f"Local File Header terpotong ({len(lfh)} byte)")
    _, _, _, _, _, _, _, _, _, fname_len, extra_len = struct.unpack("<IHHHHHIIIHH", lfh)
    data_offset = hdr_off + 30 + fname_len + extra_len

    return {
        "final_url": final_url,
        "version": version,
        "apk_size": total_size,
        "data_offset": data_offset,
        "data_size": data_size,
        "sig": f"{version}|{data_size}",
    }


def ensure_data_unity3d(probe: dict, force: bool = False) -> Path:
    data_size = int(probe["data_size"])
    data_offset = int(probe["data_offset"])
    if not force and DATA_CACHE.is_file() and DATA_CACHE.stat().st_size == data_size:
        _log(
            f"Memakai cache data.unity3d ({probe['version']}, "
            f"{data_size / 1048576:.1f} MB)"
        )
        return DATA_CACHE

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_CACHE.with_suffix(".part")
    end = data_offset + data_size - 1
    got = 0
    next_log = 30 * 1048576

    _log(
        f"Mengunduh {TARGET_ENTRY} v{probe['version']} "
        f"({data_size / 1048576:.1f} MB via Range)..."
    )
    try:
        with (
            _http_open(probe["final_url"], {"Range": f"bytes={data_offset}-{end}"}) as r,
            open(tmp, "wb") as fh,
        ):
            while True:
                chunk = r.read(1048576)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                if got >= next_log:
                    _log(f"  {got / 1048576:.0f} / {data_size / 1048576:.0f} MB")
                    next_log += 30 * 1048576
        if got != data_size:
            raise RuntimeError(f"Unduhan tidak lengkap: {got} != {data_size}")
        os.replace(tmp, DATA_CACHE)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise

    _log("Unduhan data.unity3d selesai")
    return DATA_CACHE


def parse_text_asset(raw: bytes) -> tuple[str | None, bytes | None]:
    try:
        n = struct.unpack("<i", raw[0:4])[0]
        if not (0 < n < 512):
            return None, None
        name = raw[4 : 4 + n].decode("utf-8", "replace")
        pos = 4 + n
        pos += (4 - (pos % 4)) % 4
        size = struct.unpack("<i", raw[pos : pos + 4])[0]
        if not (0 <= size <= len(raw) - pos - 4):
            return name, None
        return name, raw[pos + 4 : pos + 4 + size]
    except Exception:
        return None, None


def parse_atlas_pages(blob: bytes) -> list[str]:
    pages: list[str] = []
    text = blob.decode("utf-8", "replace")
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.startswith((" ", "\t")):
            continue
        line = raw_line.strip()
        if ":" in line:
            continue
        if line.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            if line not in pages:
                pages.append(line)
    return pages


def model_on_disk(stem: str) -> bool:
    mdir = OUT / stem
    sfile = mdir / f"{stem}.skel"
    afile = mdir / f"{stem}.atlas"
    if not (sfile.is_file() and sfile.stat().st_size > 0):
        return False
    if not (afile.is_file() and afile.stat().st_size > 0):
        return False
    try:
        pages = parse_atlas_pages(afile.read_bytes())
    except Exception:
        return False
    if not pages:
        return False
    for p in pages:
        pfile = mdir / Path(p).name
        if not (pfile.is_file() and pfile.stat().st_size > 0):
            return False
    return True


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def extract_from_data(
    data_path: Path,
    force_reextract: bool = False,
    limit: int = 0,
) -> tuple[list[str], list[str], list[str]]:
    _log("Memuat UnityPy dari data.unity3d...")
    env = UnityPy.load(str(data_path))

    skels: dict[str, tuple[str, bytes]] = {}
    atlases: dict[str, tuple[str, bytes]] = {}
    tex_objs: dict[str, tuple[int, object]] = {}
    tex_objs_lower: dict[str, tuple[int, object]] = {}

    for obj in env.objects:
        otype = obj.type.name
        if otype == "TextAsset":
            try:
                name, data = parse_text_asset(obj.get_raw_data())
            except Exception:
                continue
            if not name or not data:
                continue
            bname = os.path.basename(str(name).replace("\\", "/")).strip()
            low = bname.lower()
            if low.endswith(".skel"):
                stem = bname[:-5]
                if stem not in skels or len(data) > len(skels[stem][1]):
                    skels[stem] = (bname, data)
            elif low.endswith(".atlas"):
                stem_low = bname[:-6].lower()
                if stem_low not in atlases or len(data) > len(atlases[stem_low][1]):
                    atlases[stem_low] = (bname, data)
        elif otype == "Texture2D":
            px = 0
            nm = ""
            try:
                tree = obj.read_typetree()
                nm = os.path.basename(str(tree.get("m_Name", ""))).strip()
                px = int(tree.get("m_Width", 0) or 0) * int(tree.get("m_Height", 0) or 0)
            except Exception:
                try:
                    d = obj.read()
                    nm = os.path.basename(str(d.m_Name)).strip()
                    px = int(getattr(d, "m_Width", 0) or 0) * int(getattr(d, "m_Height", 0) or 0)
                except Exception:
                    continue
            if not nm:
                continue
            if nm not in tex_objs or px > tex_objs[nm][0]:
                tex_objs[nm] = (px, obj)
            nlow = nm.lower()
            if nlow not in tex_objs_lower or px > tex_objs_lower[nlow][0]:
                tex_objs_lower[nlow] = (px, obj)

    char_stems = sorted(
        stem for stem, (bname, _) in skels.items() if is_character_skel(bname)
    )
    _log(
        f"Scan selesai: {len(char_stems)} model karakter dipilih "
        f"(total skel={len(skels)}, tex={len(tex_objs)})"
    )

    OUT.mkdir(parents=True, exist_ok=True)
    todo = [
        s for s in char_stems if force_reextract or not model_on_disk(s)
    ]
    if limit > 0:
        todo = todo[:limit]

    extracted: list[str] = []
    errors: list[str] = []

    for idx, stem in enumerate(todo, 1):
        _, skel_bytes = skels[stem]
        atlas_entry = atlases.get(stem.lower())
        if not atlas_entry:
            errors.append(f"{stem}: atlas tidak ditemukan")
            continue
        _, atlas_bytes = atlas_entry
        pages = parse_atlas_pages(atlas_bytes)
        if not pages:
            errors.append(f"{stem}: atlas tanpa halaman tekstur")
            continue

        resolved_pages: list[tuple[str, object]] = []
        missing_page = False
        for p in pages:
            pname = Path(p).name
            pstem = Path(pname).stem
            tentry = tex_objs.get(pstem) or tex_objs_lower.get(pstem.lower())
            if not tentry:
                errors.append(f"{stem}: tekstur '{pstem}' tidak ditemukan")
                missing_page = True
                break
            resolved_pages.append((pname, tentry[1]))
        if missing_page:
            continue

        stage = OUT / f".{stem}.stage"
        dest = OUT / stem
        backup = OUT / f".{stem}.old"
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir(parents=True, exist_ok=True)
        try:
            (stage / f"{stem}.skel").write_bytes(skel_bytes)
            (stage / f"{stem}.atlas").write_bytes(atlas_bytes)
            for pname, tobj in resolved_pages:
                img = tobj.read().image
                img.save(stage / pname, format="PNG")

            if backup.exists():
                shutil.rmtree(backup)
            if dest.exists():
                os.replace(dest, backup)
            try:
                os.replace(stage, dest)
            except Exception:
                if backup.exists() and not dest.exists():
                    os.replace(backup, dest)
                raise
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            extracted.append(stem)
        except Exception as exc:
            errors.append(f"{stem}: {exc}")
        finally:
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)

        if idx % 50 == 0 or idx == len(todo):
            _log(f"  ekstrak {idx}/{len(todo)} (ok={len(extracted)}, gagal={len(errors)})")

    del env
    return char_stems, extracted, errors


def main() -> int:
    ap = argparse.ArgumentParser(description="Merge Maid Cafe Spine updater")
    ap.add_argument("--check", action="store_true", help="cek versi terbaru tanpa mengunduh")
    ap.add_argument("--apply", action="store_true", help="unduh dan ekstrak aset karakter")
    ap.add_argument("--force", action="store_true", help="paksa unduh dan ekstrak ulang")
    ap.add_argument("--limit", type=int, default=0, help="batasi jumlah model yang diekstrak")
    args = ap.parse_args()

    t0 = time.time()
    try:
        probe = probe_latest()
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=1, ensure_ascii=False))
        return 1

    state = load_state()
    recorded: list[str] = state.get("models") or []

    if not args.apply:
        on_disk_list = [s for s in recorded if model_on_disk(s)]
        on_disk = len(on_disk_list)
        if state.get("sig") == probe["sig"] and recorded and on_disk == len(recorded) and not args.force:
            res = {
                "ok": True,
                "mode": "check",
                "version": probe["version"],
                "sig": probe["sig"],
                "changed": False,
                "total": len(recorded),
                "new": 0,
                "models_on_disk": on_disk,
                "seconds": round(time.time() - t0, 1),
            }
        else:
            missing = max(0, len(recorded) - on_disk) if recorded else 0
            reason = (
                "belum diekstrak"
                if not recorded
                else ("versi baru tersedia" if state.get("sig") != probe["sig"] else "berkas belum lengkap di disk")
            )
            res = {
                "ok": True,
                "mode": "check",
                "version": probe["version"],
                "sig": probe["sig"],
                "changed": True,
                "total": len(recorded),
                "new": missing,
                "models_on_disk": on_disk,
                "reason": reason,
                "seconds": round(time.time() - t0, 1),
            }
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 0

    data_path = ensure_data_unity3d(probe, force=args.force)
    force_reextract = args.force or (bool(recorded) and state.get("sig") != probe["sig"])
    char_stems, extracted, errors = extract_from_data(
        data_path,
        force_reextract=force_reextract,
        limit=args.limit,
    )

    complete_stems = [s for s in char_stems if model_on_disk(s)]
    if not args.limit and len(complete_stems) == len(char_stems):
        save_state(
            {
                "version": probe["version"],
                "sig": probe["sig"],
                "data_size": probe["data_size"],
                "models": char_stems,
                "updated_at": int(time.time()),
            }
        )
    elif complete_stems:
        save_state(
            {
                "version": state.get("version") or probe["version"],
                "sig": state.get("sig") if args.limit else probe["sig"],
                "data_size": probe["data_size"],
                "models": complete_stems,
                "updated_at": int(time.time()),
            }
        )

    res = {
        "ok": len(errors) == 0 or len(extracted) > 0,
        "mode": "apply",
        "version": probe["version"],
        "sig": probe["sig"],
        "total": len(char_stems),
        "extracted": len(extracted),
        "failed": len(errors),
        "models_on_disk": len(complete_stems),
        "new_ids": [f"mergemaidcafe/{s}" for s in sorted(extracted)],
        "errors": errors[:20],
        "seconds": round(time.time() - t0, 1),
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
