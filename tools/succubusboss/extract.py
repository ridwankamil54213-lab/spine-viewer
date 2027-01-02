#!/usr/bin/env python3
"""
Extract Daily Life with My Succubus Boss (Final, RPG Maker MV, Steam 2059310):
  - 13 decrypted Spine rigs (12x 3.8.99 + 1x 4.1.19) -> /root/spine-viewer/assets/succubusboss/<rig>/
      * Normalizes explicit `pma:false` on every page header (all textures are straight alpha)
      * Verifies PNG dimensions match .atlas size and all JSON regions exist in .atlas
  - Static CGs & Backgrounds (WebP q=90) -> /root/spine-viewer/assets/succubusboss-cg/{cg,bg}/
      * Emits /root/spine-viewer/data/succubusboss-cg-names.json (EN-only, 0 CJK)
  - Steam 2059310 _game icons (no per-model thumbs) -> /root/spine-viewer/public/thumbs/_game/succubusboss*.png
"""
import hashlib
import io
import json
import re
import shutil
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image, ImageStat

WWW = Path("/srv/spine-assets/succubusboss/extracted/Succubus/www")
VIEWER = Path("/root/spine-viewer")
ASSETS_SPINE = VIEWER / "assets" / "succubusboss"
ASSETS_CG = VIEWER / "assets" / "succubusboss-cg"
THUMBS_GAME = VIEWER / "public" / "thumbs" / "_game"
CG_NAMES_OUT = VIEWER / "data" / "succubusboss-cg-names.json"

STEAM_ICON_URL = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/2059310/header.jpg"

RIG_ORDER = [
    "dnmm", "dnmmcj", "mmxx", "mmdp_hr", "dm", "dnmm_kj", "kouxue",
    "dnmm_rj", "bijini", "mm_wlf", "mmydf", "mmzj", "220905",
]

UI_SKIP_RE = re.compile(
    r"^(teach|shoptip|addpurchase|phone|album_bk|fadeout|empty|ui_|centralbar|"
    r"burnout|game\d+_play|day\d+|store|talk_|chat_|cloth_|holiday_|"
    r"home$|home_en$|drink|clothstore|gamestore|sex\d+_bk|sex0\d*$|sex0\d*_en|"
    r"sex\d+$|sex\d+_en|hgame|eye\d|buttom|name|mood|AP|setting_bk|system_bk2|"
    r"warrning|test$|sex_speed$)",
    re.I,
)

CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")

CG_LABEL_MAP = {
    "CG1": "CG — Sakyuuba Summoning",
    "CG2": "CG — Boss Office",
    "hcg": "HCG — Preview",
    "hcg01": "HCG — Scene 01",
    "hcg02": "HCG — Scene 02",
    "hcg3": "HCG — Scene 03",
    "hcg04": "HCG — Scene 04",
    "end": "Ending — True End",
    "end2": "Ending — Epilogue",
    "badfood": "Story — Burnt Dinner",
    "breakfast": "Story — Breakfast",
    "car": "Story — Commute Train",
    "computer": "Story — PC Desk",
    "dresstv": "Story — Dressing & TV",
    "foodsloth": "Story — Sloth Delivery",
    "home_midnight": "Room — Midnight",
    "home_night": "Room — Night",
    "office_night": "Office — Night",
    "office_noon": "Office — Day",
    "photo": "Story — Phone Photo",
    "sex4-6": "HCG — Intimate Still",
    "stock": "Story — Stock Market",
    "story_pic": "Story — Snapshot",
    "stream": "Story — Livestream",
    "trunk": "Story — Suitcase",
}


def load_key() -> bytes:
    sys_d = json.loads((WWW / "data/System.json").read_text(encoding="utf-8-sig"))
    return bytes.fromhex(sys_d["encryptionKey"])


def decrypt_rpgm(p: Path, key_bytes: bytes) -> bytes:
    b = p.read_bytes()
    if len(b) >= 32 and b[:4] == b"RPGM":
        dec = bytearray(b[16:])
        for i in range(16):
            dec[i] ^= key_bytes[i]
        return bytes(dec)
    return b


def normalize_atlas_straight(atlas_text: str):
    """Ensure every page header explicitly declares pma:false (straight alpha)."""
    lines = atlas_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = []
    pages = []
    regions = set()
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        is_page = False
        if s and ":" not in s and i + 1 < len(lines) and lines[i + 1].strip().startswith("size:"):
            is_page = True
        if is_page:
            sz = lines[i + 1].strip()[5:].strip()
            pw, ph = [int(x.strip()) for x in sz.split(",")[:2]]
            pages.append((s, pw, ph))
            out.append(s)
            i += 1
            header = []
            while i < len(lines):
                s2 = lines[i].strip()
                if s2.startswith(("size:", "format:", "filter:", "repeat:", "pma:", "scale:")):
                    if not s2.startswith("pma:"):
                        header.append(lines[i])
                    i += 1
                else:
                    break
            out.extend(header)
            out.append("pma:false")
            continue
        if s and ":" not in s and not line.startswith((" ", "\t")):
            regions.add(s)
        out.append(line)
        i += 1
    return "\n".join(out), pages, regions


def collect_json_regions(jdata: dict):
    needed = set()
    for sk in jdata.get("skins") or []:
        for slot_name, atts in (sk.get("attachments") or {}).items():
            for att_name, att in (atts or {}).items():
                if not isinstance(att, dict):
                    continue
                if att.get("type", "region") in ("region", "mesh", "linkedmesh"):
                    needed.add(att.get("path") or att.get("name") or att_name)
    return needed


def pretty_cg_title(kind: str, stem: str) -> str:
    if kind == "cg":
        if stem in CG_LABEL_MAP:
            return CG_LABEL_MAP[stem]
        if stem.lower().startswith("tv"):
            clean = re.sub(r"^tv(\d+)_?", r"TV #\1 — ", stem, flags=re.I)
            clean = clean.replace("_", " ").strip(" —").title()
            return clean
        return "CG — " + stem.replace("_", " ").title()
    clean = stem.replace("_", " ").strip()
    if clean.isdigit():
        clean = f"Scene {clean}"
    else:
        clean = clean.title()
    return f"Background — {clean}"


def main():
    key_bytes = load_key()

    # === 1. Extract 13 Spine rigs ===
    print("=== [1/3] Extracting 13 Spine rigs ===")
    if ASSETS_SPINE.exists():
        shutil.rmtree(ASSETS_SPINE)
    ASSETS_SPINE.mkdir(parents=True, exist_ok=True)

    for rig in RIG_ORDER:
        src = WWW / "img/spine" / rig
        if not src.is_dir():
            raise RuntimeError(f"Missing Spine dir: {src}")
        dst = ASSETS_SPINE / rig
        dst.mkdir(parents=True, exist_ok=True)

        jbytes = (src / f"{rig}.json").read_bytes()
        jdata = json.loads(jbytes.decode("utf-8-sig"))
        at_raw = (src / f"{rig}.atlas").read_text(encoding="utf-8", errors="replace")
        at_norm, pages, regions = normalize_atlas_straight(at_raw)

        (dst / f"{rig}.json").write_bytes(jbytes)
        (dst / f"{rig}.atlas").write_text(at_norm, encoding="utf-8")

        # Decrypt every page PNG matching .atlas
        for pg_file, pw, ph in pages:
            enc = src / (Path(pg_file).stem + ".rpgmvp")
            if not enc.exists():
                enc = src / pg_file
            if not enc.exists():
                raise RuntimeError(f"Missing PNG/RPGMVP for {rig}/{pg_file}")
            raw_png = decrypt_rpgm(enc, key_bytes)
            im = Image.open(io.BytesIO(raw_png))
            if im.size != (pw, ph):
                raise RuntimeError(f"Size mismatch {rig}/{pg_file}: png={im.size} atlas={pw}x{ph}")
            (dst / pg_file).write_bytes(raw_png)

        needed = collect_json_regions(jdata)
        missing = sorted(r for r in needed if r not in regions)
        if missing:
            raise RuntimeError(f"{rig}: missing atlas regions: {missing[:10]}")
        ver = jdata.get("skeleton", {}).get("spine", "?")
        print(f"  [STR v={ver}] {rig:10s} pg={len(pages)} anim={len(jdata.get('animations') or {}):2d} sk={len(jdata.get('skins') or []):2d} reg=OK")

    # === 2. Extract static CGs & Backgrounds (WebP q=90) ===
    print("\n=== [2/3] Extracting static CGs & BGs (WebP q=90) ===")
    if ASSETS_CG.exists():
        shutil.rmtree(ASSETS_CG)
    (ASSETS_CG / "cg").mkdir(parents=True, exist_ok=True)
    (ASSETS_CG / "bg").mkdir(parents=True, exist_ok=True)

    seen_hashes = set()
    cg_tasks = []
    cg_names = {}
    skipped_black = skipped_dup = 0

    def queue_dir(src_dir: Path, kind: str):
        nonlocal skipped_black, skipped_dup
        for f in sorted(src_dir.iterdir()):
            if not f.is_file():
                continue
            stem = f.stem
            if kind == "cg":
                if re.search(r"_(tw|cn|jp|kr|pl)$", stem, re.I):
                    continue
                if UI_SKIP_RE.search(stem):
                    continue
            raw = decrypt_rpgm(f, key_bytes)
            try:
                im = Image.open(io.BytesIO(raw))
                w, h = im.size
            except Exception:
                continue
            if w < 700 or h < 500:
                continue
            rgb = im.convert("RGB")
            # Skip solid/near-solid black frames
            st = ImageStat.Stat(rgb.resize((64, 36)))
            if max(st.stddev) < 2.0 and max(st.mean) < 8.0:
                skipped_black += 1
                continue
            ih = hashlib.sha1(rgb.resize((64, 36)).tobytes() + f"{w}x{h}".encode()).hexdigest()[:16]
            if ih in seen_hashes:
                skipped_dup += 1
                continue
            seen_hashes.add(ih)
            safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or "img"
            out_path = ASSETS_CG / kind / f"{safe_stem}.webp"
            model_id = f"succubusboss-cg/{kind}/{safe_stem}"
            title = pretty_cg_title(kind, stem)
            if CJK_RE.search(title):
                raise RuntimeError(f"CJK leak in CG title: {title!r}")
            cg_names[model_id] = {"name": title}
            cg_tasks.append((im, out_path))

    queue_dir(WWW / "img/pictures", "cg")
    queue_dir(WWW / "img/parallaxes", "bg")

    def save_webp(item):
        im, out_path = item
        if im.mode in ("RGBA", "LA") and im.getextrema()[-1][0] < 255:
            im.convert("RGBA").save(out_path, "WEBP", quality=90, method=4)
        else:
            im.convert("RGB").save(out_path, "WEBP", quality=90, method=4)
        return out_path.stat().st_size

    cg_bytes = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(save_webp, t) for t in cg_tasks]
        for f in as_completed(futs):
            cg_bytes += f.result()

    CG_NAMES_OUT.write_text(json.dumps(dict(sorted(cg_names.items())), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    n_cg = sum(1 for k in cg_names if "/cg/" in k)
    n_bg = sum(1 for k in cg_names if "/bg/" in k)
    print(f"  Exported {len(cg_tasks)} WebPs (cg={n_cg}, bg={n_bg}, {cg_bytes:,} B), skipped_black={skipped_black}, skipped_dup={skipped_dup}")

    # === 3. Steam 2059310 _game icons ONLY ===
    print("\n=== [3/3] Fetching Steam 2059310 _game icons ===")
    THUMBS_GAME.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(STEAM_ICON_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        icon_bytes = resp.read()
    icon_img = Image.open(io.BytesIO(icon_bytes)).convert("RGB")
    for icon_name in ("succubusboss.png", "succubusboss-cg.png"):
        out_ic = THUMBS_GAME / icon_name
        icon_img.save(out_ic, "PNG")
        print(f"  {out_ic.name}: {icon_img.size} ({out_ic.stat().st_size:,} B)")

    print("\nDONE! Spine rigs: 13 | CGs+BGs:", len(cg_tasks))


if __name__ == "__main__":
    main()
