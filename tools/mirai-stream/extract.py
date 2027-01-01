#!/usr/bin/env python3
"""Extract Mirai's Midnight Stream (Deluxe 2026-08-22):
- 47 unique Spine 4.1 JSON rigs (36 spine_assets_spine + 11 ui_assets_ui), straight-alpha
- 19 videos (18 silent 2K WebM loops + transcoded Comic_Prologue_JP_EN.mp4)
- ~660 WebP CGs/Photos/BGs (cg, end_cg, live_cg, photo EN/base/R18, bg)
- 2,621 Opus audio clips (2,400 JP voice + 53 BGM + 168 SFX)
- Official Steam 3241760 _game icons (NO per-model thumbnails)
- data/mirai-stream-meta.json (EN titles + ctScene EN-subtitle/JP-voice timelines)
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy
from PIL import Image

RAW_ROOT = Path("/srv/spine-assets/mirai-stream")
EXTRACTED = RAW_ROOT / "extracted/Demon Fox Midnight Stream Deluxe 2026-08-22"
DATA_ROOT = EXTRACTED / "MiraisMidnightStream_Data"
AA = DATA_ROOT / "StreamingAssets/aa/StandaloneWindows64"
STATE_OUT = RAW_ROOT / "state.json"

VIEW = Path("/root/spine-viewer")
OUT_MODELS = VIEW / "assets/mirai-stream"
OUT_CG = VIEW / "assets/mirai-stream-cg"
OUT_VID = VIEW / "assets/mirai-stream-video"
OUT_AUD = VIEW / "assets/mirai-stream-audio"
OUT_META = VIEW / "data/mirai-stream-meta.json"
OUT_ICON_DIR = VIEW / "public/thumbs/_game"

STEAM_APPID = 3241760
STEAM_HEADER = (
    "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/"
    "3241760/header.jpg?t=1783516340"
)

CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
TAG_RE = re.compile(r"<[^>]+>")

# Exact canonical key mapping for spine_assets_spine bundles (skipping dup live_cg01-4)
SPINE_BUNDLE_OVERRIDES = {
    "bg01_night_spine": "BG01_Night_Spine",
    "cg01-03": "CG01-03",
    "cg01-03ending": "Ending_CG01-3",
    "cg01-04": "CG01-04",
    "end_cg05": "END_CG05",
    "end_cg06": "END_CG06",
    "end_cg09": "END_CG09",
    "end_cg10": "END_CG10",
    "end_cg11": "END_CG11",
    "end_cg12": "END_CG12",
}

SPECIAL_TITLES = {
    "BG01_Night_Spine": "Shrine Night Background",
    "CG01-03": "Story CG 01-03",
    "Ending_CG01-3": "Story CG 01-03 — Ending",
    "CG01-04": "Story CG 01-04",
    "Title_KV": "Kanou Mirai — Title Key Visual",
}

SKIP_PHOTO_SUFFIXES = ("_chs", "_cht", "_ja", "_ko")


def clean_en(s: str | None) -> str:
    if not s:
        return ""
    s = TAG_RE.sub("", str(s))
    s = s.replace("\\n", " ").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    if CJK_RE.search(s):
        # Drop CJK characters and clean leftover punctuation spacing
        s = CJK_RE.sub("", s)
        s = re.sub(r"\s+", " ", s).strip(" -—|:/")
    return s


def parse_atlas_pages(atlas_text: str) -> list[str]:
    lines = [l.strip().lstrip("\ufeff").strip() for l in atlas_text.splitlines()]
    pages = []
    for i, s in enumerate(lines):
        if s and ":" not in s and s.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            pages.append(s)
    return pages


def natural_key(s: str):
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", s)]


def sanitize_stem(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_.")
    return s or "item"


def extract_spines() -> dict[str, dict]:
    print("=== 1. Extracting 47 unique Spine 4.1 rigs ===", flush=True)
    if OUT_MODELS.exists():
        shutil.rmtree(OUT_MODELS)
    OUT_MODELS.mkdir(parents=True, exist_ok=True)

    # Read spinerepository keys for canonical Live_CG* naming
    spine_repo_keys = {}
    sr_bp = next(AA.glob("database_assets_spinerepository_*.bundle"))
    srenv = UnityPy.load(str(sr_bp))
    for o in srenv.objects:
        if o.type.name == "MonoBehaviour":
            tt = o.read_typetree()
            k = tt.get("key")
            if k:
                spine_repo_keys[k.lower()] = k

    jobs: list[tuple[Path, str, str]] = []
    # 36 from spine_assets_spine (skip live_cg01-4 duplicate of cg01-04)
    for bp in sorted((AA / "spine_assets_spine").rglob("*.bundle")):
        bn = bp.name.split(".prefab")[0].lower()
        if bn == "live_cg01-4":
            print("  SKIP duplicate bundle live_cg01-4 (identical to cg01-04)", flush=True)
            continue
        if bn in SPINE_BUNDLE_OVERRIDES:
            key = SPINE_BUNDLE_OVERRIDES[bn]
        elif bn in spine_repo_keys:
            key = spine_repo_keys[bn]
        else:
            key = re.sub(r"^live_cg", "Live_CG", bn)
        jobs.append((bp, key, "spine"))

    # 11 from ui_assets_ui
    ui_dir = AA / "ui_assets_ui"
    for bp in sorted(ui_dir.glob("uititlemenu.prefab*.bundle")):
        jobs.append((bp, "Title_KV", "ui-title"))
    for i in range(1, 11):
        hits = sorted(ui_dir.glob(f"uitraining{i}.prefab*.bundle"))
        if not hits:
            raise FileNotFoundError(f"Missing uitraining{i} bundle!")
        jobs.append((hits[0], f"TRAINING_CG{i:02d}", "ui-training"))

    print(f"  Planned rigs: {len(jobs)} (expected 47)", flush=True)
    if len(jobs) != 47:
        raise RuntimeError(f"Expected 47 Spine jobs, got {len(jobs)}")

    info: dict[str, dict] = {}
    for bp, folder, src_kind in jobs:
        env = UnityPy.load(str(bp))
        texts: dict[str, bytes] = {}
        tex_objs: dict[str, list] = defaultdict(list)
        for o in env.objects:
            if o.type.name == "TextAsset":
                d = o.read()
                nm = (d.m_Name or "").strip()
                raw = (
                    d.m_Script.encode("utf-8", "surrogateescape")
                    if isinstance(d.m_Script, str)
                    else bytes(d.m_Script)
                )
                texts[nm] = raw
            elif o.type.name == "Texture2D":
                d = o.read()
                nm = (d.m_Name or "").strip()
                if nm:
                    tex_objs[nm.lower()].append((nm, d))

        atlas_pairs = [
            (nm, b) for nm, b in texts.items()
            if nm.lower().endswith(".atlas") or nm.lower().endswith(".atlas.txt")
        ]
        skel_pairs = [
            (nm, b) for nm, b in texts.items()
            if not nm.lower().endswith((".atlas", ".atlas.txt")) and b.lstrip().startswith(b"{")
        ]
        if len(atlas_pairs) != 1 or len(skel_pairs) != 1:
            raise RuntimeError(f"Unexpected TextAssets in {bp.name}: {list(texts.keys())}")

        skel_nm, skel_b = skel_pairs[0]
        atlas_nm, atlas_b = atlas_pairs[0]
        atlas_text = atlas_b.decode("utf-8", errors="replace").lstrip("\ufeff")
        pages = parse_atlas_pages(atlas_text)
        if not pages:
            raise RuntimeError(f"No atlas pages in {folder} ({atlas_nm})")

        js = json.loads(skel_b.decode("utf-8", errors="replace"))
        spv = str((js.get("skeleton") or {}).get("spine") or "")
        if not spv.startswith("4.1."):
            raise RuntimeError(f"Unexpected Spine version {spv!r} in {folder}")
        anims = sorted((js.get("animations") or {}).keys(), key=natural_key)
        skins = [s.get("name") for s in (js.get("skins") or []) if isinstance(s, dict)]
        if not anims:
            raise RuntimeError(f"0 animations in {folder}")

        dest = OUT_MODELS / folder
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{folder}.json").write_bytes(skel_b)
        (dest / f"{folder}.atlas").write_text(atlas_text, encoding="utf-8")

        missing_pages = []
        for pg in pages:
            stem_l = Path(pg).stem.lower()
            candidates = tex_objs.get(stem_l)
            if not candidates:
                missing_pages.append(pg)
                continue
            # Prefer largest Texture2D if multiple share name
            _, td = max(candidates, key=lambda x: x[1].m_Width * x[1].m_Height)
            td.image.save(dest / Path(pg).name, format="PNG", compress_level=3)
        if missing_pages:
            raise RuntimeError(f"Missing atlas pages in {folder}: {missing_pages} (have {sorted(tex_objs.keys())[:15]})")

        info[folder] = {
            "folder": folder,
            "source": src_kind,
            "spine": spv,
            "anims": anims,
            "skins": skins,
            "pages": len(pages),
        }
        print(f"  OK {folder:18s} v{spv} | {len(anims):2d}a {len(skins)}sk {len(pages):2d}p (from {skel_nm})", flush=True)
    return info


def stream_external_resource(env, vc_tt: dict, dst: Path) -> int:
    ext = vc_tt.get("m_ExternalResources") or {}
    src = os.path.basename(ext.get("m_Source") or "")
    off = int(ext.get("m_Offset") or 0)
    sz = int(ext.get("m_Size") or 0)
    if sz <= 0:
        raise RuntimeError(f"Empty m_ExternalResources for {dst.name}")
    for fobj in env.files.values():
        if hasattr(fobj, "files"):
            for iname, inner in fobj.files.items():
                if iname == src or src.endswith(iname):
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    inner.Position = off
                    remaining = sz
                    chunk_sz = 8 * 1024 * 1024
                    with dst.open("wb") as out_f:
                        while remaining > 0:
                            buf = inner.read(min(chunk_sz, remaining))
                            if not buf:
                                break
                            out_f.write(buf)
                            remaining -= len(buf)
                    if remaining != 0:
                        raise RuntimeError(f"Short read for {dst.name}: {remaining} bytes left")
                    return sz
    raise FileNotFoundError(f"External resource {src!r} not found in bundle for {dst.name}")


def ffprobe_check(path: Path) -> str:
    pr = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration,size:stream=codec_name,width,height", "-of", "json", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
    )
    if pr.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {pr.stderr.decode('utf-8', 'ignore')[:200]}")
    pj = json.loads(pr.stdout.decode("utf-8", "replace"))
    streams = pj.get("streams") or []
    if not streams:
        raise RuntimeError(f"No streams in {path}")
    fmt = pj.get("format") or {}
    st0 = streams[0]
    return f"{st0.get('codec_name')} {st0.get('width')}x{st0.get('height')} dur={float(fmt.get('duration') or 0):.1f}s"


def extract_videos() -> list[dict]:
    print("\n=== 2. Extracting 19 Videos (18 WebM loops + Comic Prologue MP4) ===", flush=True)
    if OUT_VID.exists():
        shutil.rmtree(OUT_VID)
    OUT_VID.mkdir(parents=True, exist_ok=True)

    meta_list = []
    # 18 silent 2K VP8 WebM loops
    for sub_dir, group_dir in [
        ("live_cg01-3", AA / "video-live_cg01-3_assets_video"),
        ("live_cg01-4", AA / "video-live_cg01-4_assets_video"),
    ]:
        for bp in sorted(group_dir.rglob("*.bundle")):
            env = UnityPy.load(str(bp))
            for o in env.objects:
                if o.type.name == "VideoClip":
                    tt = o.read_typetree()
                    nm = (tt.get("m_Name") or "").strip()
                    dst = OUT_VID / sub_dir / f"{sanitize_stem(nm)}.webm"
                    sz = stream_external_resource(env, tt, dst)
                    meta_list.append({
                        "id": f"mirai-stream-video/{sub_dir}/{sanitize_stem(nm)}",
                        "name": f"Live CG {sub_dir.replace('live_cg', '').upper()} — {nm}",
                        "bytes": sz,
                    })
                    print(f"  OK WebM {sub_dir}/{dst.name} ({sz/1048576:.2f} MB)", flush=True)

    # Probe one WebM
    sample_webm = OUT_VID / "live_cg01-3/Live_CG01-3-1.webm"
    print(f"  ffprobe sample WebM: {ffprobe_check(sample_webm)}", flush=True)

    # Transcode Comic_VoiceJP_en (8m00s 1080p H.264 + AAC)
    comic_bp = next((AA / "video_assets_video").glob("comic_voicejp_en.mp4_*.bundle"))
    tmp_mp4 = RAW_ROOT / "_tmp_comic_src.mp4"
    dst_mp4 = OUT_VID / "comic/Comic_Prologue_JP_EN.mp4"
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    print(f"  Streaming {comic_bp.name} -> temp...", flush=True)
    cenv = UnityPy.load(str(comic_bp))
    found_comic = False
    for o in cenv.objects:
        if o.type.name == "VideoClip":
            tt = o.read_typetree()
            raw_sz = stream_external_resource(cenv, tt, tmp_mp4)
            print(f"  Extracted temp comic ({raw_sz/1048576:.1f} MB), transcoding CRF 24 faststart...", flush=True)
            found_comic = True
            break
    if not found_comic:
        raise RuntimeError("VideoClip not found inside comic_voicejp_en bundle!")

    try:
        pr = subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(tmp_mp4),
                "-c:v", "libx264", "-crf", "24", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                str(dst_mp4),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        if pr.returncode != 0 or not dst_mp4.is_file() or dst_mp4.stat().st_size == 0:
            raise RuntimeError(f"Comic ffmpeg failed: {pr.stderr.decode('utf-8', 'ignore')[:300]}")
    finally:
        tmp_mp4.unlink(missing_ok=True)

    probe_str = ffprobe_check(dst_mp4)
    mp4_sz = dst_mp4.stat().st_size
    print(f"  OK MP4 comic/Comic_Prologue_JP_EN.mp4 ({mp4_sz/1048576:.1f} MB) | {probe_str}", flush=True)
    meta_list.append({
        "id": "mirai-stream-video/comic/Comic_Prologue_JP_EN",
        "name": "Comic Prologue (JP Voice / EN)",
        "bytes": mp4_sz,
    })
    print(f"  Total videos extracted: {len(meta_list)}", flush=True)
    return meta_list


def save_tex_webp(bp_str: str, dst_dir_str: str, skip_suffixes: tuple[str, ...] = ()) -> list[tuple[str, str]]:
    out = []
    env = UnityPy.load(bp_str)
    dst_dir = Path(dst_dir_str)
    dst_dir.mkdir(parents=True, exist_ok=True)
    for o in env.objects:
        if o.type.name == "Texture2D":
            d = o.read()
            nm = (d.m_Name or "").strip()
            if not nm:
                continue
            nl = nm.lower()
            if skip_suffixes and any(nl.endswith(suf) for suf in skip_suffixes):
                continue
            stem = sanitize_stem(nm)
            dst = dst_dir / f"{stem}.webp"
            img = d.image
            if img.mode == "RGBA":
                # Preserve alpha only if actually transparent somewhere
                extrema = img.getextrema()
                if extrema[3][0] < 250:
                    img.save(dst, format="WEBP", quality=90, method=4)
                else:
                    img.convert("RGB").save(dst, format="WEBP", quality=90, method=4)
            else:
                img.convert("RGB").save(dst, format="WEBP", quality=90, method=4)
            out.append((nm, stem))
    return out


def extract_cgs() -> dict[str, list[tuple[str, str]]]:
    print("\n=== 3. Extracting CGs / Photos / BGs -> WebP ===", flush=True)
    if OUT_CG.exists():
        shutil.rmtree(OUT_CG)
    OUT_CG.mkdir(parents=True, exist_ok=True)

    groups = [
        ("cg", AA / "texture-cg_assets_texture", ()),
        ("end_cg", AA / "texture-end_cg_assets_texture", ()),
        ("live_cg", AA / "texture-live_cg_assets_texture", ()),
        ("photo", AA / "photo_assets_photo", SKIP_PHOTO_SUFFIXES),
        ("bg", AA / "texture-bg_assets_texture", ()),
    ]
    extracted: dict[str, list[tuple[str, str]]] = {}
    for sub, src_dir, skip_s in groups:
        bps = sorted(src_dir.rglob("*.bundle"))
        dst_dir = OUT_CG / sub
        items = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(save_tex_webp, str(bp), str(dst_dir), skip_s) for bp in bps]
            for fut in as_completed(futs):
                items.extend(fut.result())
        items.sort(key=lambda x: natural_key(x[1]))
        extracted[sub] = items
        print(f"  OK {sub:8s}: {len(items):4d} WebPs (from {len(bps):4d} bundles)", flush=True)
    tot = sum(len(v) for v in extracted.values())
    print(f"  Total CGs/Photos/BGs extracted: {tot}", flush=True)
    return extracted


def process_audio_bundle(bp_str: str, dst_dir_str: str, bitrate: str) -> list[tuple[str, float, int]]:
    out = []
    env = UnityPy.load(bp_str)
    dst_dir = Path(dst_dir_str)
    dst_dir.mkdir(parents=True, exist_ok=True)
    for o in env.objects:
        if o.type.name == "AudioClip":
            d = o.read()
            nm = (d.m_Name or "").strip()
            if not nm:
                continue
            dur = round(float(getattr(d, "m_Length", 0.0) or 0.0), 2)
            samp = d.samples
            if not samp:
                raise RuntimeError(f"Empty audio samples for {nm} in {bp_str}")
            wav_b = next(iter(samp.values()))
            dst = dst_dir / f"{sanitize_stem(nm)}.opus"
            p = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", "pipe:0", "-c:a", "libopus", "-b:a", bitrate, "-f", "ogg", str(dst),
                ],
                input=wav_b, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            if p.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
                raise RuntimeError(f"ffmpeg failed for {nm}: {p.stderr.decode('utf-8', 'ignore')[:200]}")
            out.append((sanitize_stem(nm), dur, dst.stat().st_size))
    return out


def extract_audio() -> dict[str, dict[str, float]]:
    print("\n=== 4. Extracting & encoding 2,621 AudioClips -> .opus ===", flush=True)
    if OUT_AUD.exists():
        shutil.rmtree(OUT_AUD)
    OUT_AUD.mkdir(parents=True, exist_ok=True)

    durations: dict[str, dict[str, float]] = {"voice": {}, "bgm": {}, "sfx": {}}
    groups = [
        ("voice", AA / "audio-voice_jp_assets_audio", "64k"),
        ("bgm", AA / "audio-bgm_assets_audio", "96k"),
        ("sfx", AA / "audio-sfx_assets_audio", "64k"),
    ]
    total_bytes = 0
    for bucket, src_dir, br in groups:
        bps = sorted(src_dir.rglob("*.bundle"))
        dst_dir = OUT_AUD / bucket
        b_bytes = 0
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(process_audio_bundle, str(bp), str(dst_dir), br) for bp in bps]
            for fut in as_completed(futs):
                for nm, dur, sz in fut.result():
                    durations[bucket][nm] = dur
                    b_bytes += sz
        total_bytes += b_bytes
        print(f"  OK {bucket:6s}: {len(durations[bucket]):4d} clips ({b_bytes/1048576:.1f} MB) from {len(bps)} bundles", flush=True)
    print(f"  Total audio: {sum(len(v) for v in durations.values())} clips ({total_bytes/1048576:.1f} MB)", flush=True)
    return durations


def fetch_steam_icons() -> None:
    print("\n=== 5. Downloading Official Steam 3241760 _game icons ===", flush=True)
    OUT_ICON_DIR.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(STEAM_HEADER, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=20).read()
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    for fn in ("mirai-stream.png", "mirai-stream-cg.png", "mirai-stream-video.png"):
        dst = OUT_ICON_DIR / fn
        img.save(dst, format="PNG")
        print(f"  OK {dst.name} ({img.size}, {dst.stat().st_size:,} B)", flush=True)


def load_repo(repo_name: str) -> dict[str, dict]:
    bp = next(AA.glob(f"database_assets_{repo_name}_*.bundle"))
    env = UnityPy.load(str(bp))
    out = {}
    for o in env.objects:
        if o.type.name == "MonoBehaviour":
            tt = o.read_typetree()
            k = tt.get("key")
            if k:
                out[str(k)] = tt
    return out


def build_meta(
    spine_info: dict[str, dict],
    video_list: list[dict],
    cg_extracted: dict[str, list[tuple[str, str]]],
    durations: dict[str, dict[str, float]],
) -> None:
    print("\n=== 6. Building data/mirai-stream-meta.json & state.json ===", flush=True)
    dlgs = load_repo("dialoguerepository")
    streams = load_repo("streamrepository")
    trainings = load_repo("trainingrepository")
    ends = load_repo("endrepository")

    # Case-insensitive audio lookup maps
    voice_ci = {k.lower(): k for k in durations["voice"]}
    bgm_ci = {k.lower(): k for k in durations["bgm"]}
    sfx_ci = {k.lower(): k for k in durations["sfx"]}

    def resolve_voice(name: str | None) -> tuple[str, float]:
        if not name:
            return "", 0.0
        k = voice_ci.get(sanitize_stem(str(name).strip()).lower())
        if not k:
            return "", 0.0
        return f"/mirai-stream-audio/voice/{k}.opus", durations["voice"].get(k, 3.0)

    def resolve_bgm(name: str | None) -> str:
        if not name:
            return ""
        base = sanitize_stem(str(name).strip()).lower()
        for cand in (base + "_b", base, base + "_a"):
            k = bgm_ci.get(cand)
            if k:
                return f"/mirai-stream-audio/bgm/{k}.opus"
        return ""

    def resolve_sfx(raw) -> str:
        if not raw:
            return ""
        addr = raw.get("address") if isinstance(raw, dict) else str(raw)
        if not addr:
            return ""
        stem = os.path.splitext(os.path.basename(addr))[0]
        k = sfx_ci.get(sanitize_stem(stem).lower())
        if k:
            return f"/mirai-stream-audio/sfx/{k}.opus"
        return ""

    # Group dialogue rows by spineReference m_key
    dlgs_by_spine: dict[str, list[dict]] = defaultdict(list)
    # Also track first dialogue -> voice for CG metadata
    cg_voice_map: dict[str, str] = {}
    for k, tt in dlgs.items():
        if "contentEn" not in tt:
            continue
        for ss in tt.get("spineSettings") or []:
            sr = ((ss.get("spineReference") or {}).get("m_key") or "").strip()
            if sr and sr != "Null":
                dlgs_by_spine[sr].append(tt)
        # Map background/photo keys to voice for CGs
        mv = (tt.get("m_voice") or "").strip()
        if mv:
            bgk = ((tt.get("backgroundReference") or {}).get("m_key") or "").strip()
            if bgk and bgk != "Null" and bgk not in cg_voice_map:
                cg_voice_map[bgk.lower()] = mv
            phk = ((tt.get("photoReference") or {}).get("m_key") or "").strip()
            if phk and phk != "Null" and phk not in cg_voice_map:
                cg_voice_map[phk.lower()] = mv

    def order_rows(rows: list[dict]) -> list[dict]:
        if not rows:
            return []
        row_map = {str(r["key"]): r for r in rows}
        indeg = {k: 0 for k in row_map}
        for r in rows:
            for nd in r.get("nextDialogue") or []:
                nk = str(nd.get("m_key") or "")
                if nk in indeg:
                    indeg[nk] += 1
        starts = sorted([k for k, d in indeg.items() if d == 0], key=natural_key)
        ordered = []
        visited = set()
        for sk in starts + sorted(row_map.keys(), key=natural_key):
            cur = sk
            while cur in row_map and cur not in visited:
                visited.add(cur)
                r = row_map[cur]
                ordered.append(r)
                nxts = [str(nd.get("m_key") or "") for nd in (r.get("nextDialogue") or [])]
                cur = next((n for n in nxts if n in row_map and n not in visited), None)
        return ordered

    def match_anim(raw_name: str, valid_anims: list[str]) -> str:
        if not valid_anims:
            return ""
        if raw_name in valid_anims:
            return raw_name
        rl = raw_name.strip().lower()
        for a in valid_anims:
            if a.lower() == rl:
                return a
        # Try normalizing slashes vs underscores
        rn = re.sub(r"[/_\s]+", " ", rl)
        for a in valid_anims:
            if re.sub(r"[/_\s]+", " ", a.lower()) == rn:
                return a
        # Fallback: first anim containing digit/token or first anim
        return valid_anims[0]

    # Build lookup from thumbnail / spine key -> stream info & end info
    stream_by_thumb = {}
    stream_by_dlg_prefix = {}
    for s in streams.values():
        th = ((s.get("thumbnail") or {}).get("m_key") or "").strip().lower()
        if th:
            stream_by_thumb[th] = s
        dr = ((s.get("dialogueReference") or {}).get("m_key") or "").strip()
        if dr and "." in dr:
            stream_by_dlg_prefix[dr.split(".")[0]] = s

    end_by_thumb = {}
    for e in ends.values():
        th = ((e.get("thumbnail") or {}).get("m_key") or "").strip().lower()
        if th:
            end_by_thumb[th] = e

    # Match dlg spine keys case-insensitively
    dlgs_spine_ci = {k.lower(): k for k in dlgs_by_spine}

    models_meta: dict[str, dict] = {}
    total_phases = 0
    total_lines = 0
    cjk_leaks = 0

    for folder, sinfo in sorted(spine_info.items()):
        mid = f"mirai-stream/{folder}"
        valid_anims = sinfo["anims"]
        skins = sinfo["skins"]
        src_kind = sinfo["source"]

        # Display name
        disp_name = SPECIAL_TITLES.get(folder, folder)
        if folder.startswith("Live_CG"):
            # Find matching stream record by thumbnail prefix or dlg rows
            st = None
            for thk, cand in stream_by_thumb.items():
                if thk.startswith(folder.lower()):
                    st = cand
                    break
            if st is None and folder.lower() in dlgs_spine_ci:
                rows0 = dlgs_by_spine[dlgs_spine_ci[folder.lower()]]
                if rows0:
                    pref = str(rows0[0]["key"]).split(".")[0]
                    st = stream_by_dlg_prefix.get(pref)
            if st:
                ser = clean_en(st.get("seriesEn"))
                tit = clean_en(st.get("titleEn"))
                skey = str(st.get("key") or folder).replace("_", " ")
                disp_name = f"{skey} [{ser}] — {tit}" if ser and tit else f"{skey} — {tit or folder}"
            else:
                disp_name = f"Kanou Mirai — {folder}"
        elif folder.startswith("END_CG"):
            ed = None
            for thk, cand in end_by_thumb.items():
                if thk.startswith(folder.lower()):
                    ed = cand
                    break
            if ed:
                ekey = str(ed.get("key") or folder).replace("End", "Ending ")
                t_en = clean_en(ed.get("titleEn"))
                c_en = clean_en(ed.get("contentEn"))
                disp_name = f"{ekey} — {t_en} ({c_en})" if c_en else f"{ekey} — {t_en}"
            else:
                disp_name = f"Ending — {folder}"
        elif src_kind == "ui-training":
            num = int(folder.replace("TRAINING_CG", ""))
            tr = trainings.get(f"Training{num}") or {}
            t_en = clean_en(tr.get("titleEn"))
            disp_name = f"Kanou Mirai — Training {num:02d}: {t_en}" if t_en else f"Kanou Mirai — Training {num:02d}"

        # Build ctScene
        phases = []
        tracks = []
        seen_tracks = set()
        bgm_url = ""

        dlg_key = dlgs_spine_ci.get(folder.lower())
        if src_kind == "spine" and dlg_key:
            ordered = order_rows(dlgs_by_spine[dlg_key])
            cur_anim = None
            cur_lines = []
            cur_sfx = []
            for r in ordered:
                if not bgm_url:
                    bgm_url = resolve_bgm(r.get("m_BGM"))
                ss_list = r.get("spineSettings") or []
                raw_an = ""
                for ss in ss_list:
                    sr = ((ss.get("spineReference") or {}).get("m_key") or "").strip()
                    if sr.lower() == folder.lower():
                        raw_an = str(ss.get("animationName") or "").strip()
                        break
                anim = match_anim(raw_an, valid_anims) if raw_an else (cur_anim or valid_anims[0])

                vurl, vdur = resolve_voice(r.get("m_voice"))
                if vurl and vurl not in seen_tracks:
                    seen_tracks.add(vurl)
                    tracks.append(vurl)
                sfx_urls = []
                for sx in (r.get("m_beforeSFX") or []) + (r.get("m_afterSFX") or []):
                    su = resolve_sfx(sx)
                    if su and su not in sfx_urls:
                        sfx_urls.append(su)

                spk = clean_en(r.get("titleEn"))
                txt = clean_en(r.get("contentEn"))
                if CJK_RE.search(txt) or CJK_RE.search(spk):
                    cjk_leaks += 1
                sec = max(vdur, round(max(2.6, min(7.0, len(txt) * 0.055)), 2))

                if anim != cur_anim:
                    if cur_anim is not None and cur_lines:
                        phases.append({
                            "label": f"Phase {len(phases) + 1}",
                            "anim": cur_anim,
                            "speed": 1.0,
                            "seconds": round(sum(l["seconds"] for l in cur_lines), 2),
                            "skins": [],
                            "mix": [],
                            "sfx": cur_sfx[:3],
                            "lines": cur_lines,
                        })
                    cur_anim = anim
                    cur_lines = []
                    cur_sfx = []
                cur_sfx.extend(u for u in sfx_urls if u not in cur_sfx)
                cur_lines.append({
                    "speaker": spk,
                    "text": txt,
                    "voice": vurl,
                    "seconds": sec,
                    "sfx": sfx_urls,
                })
            if cur_anim is not None and cur_lines:
                phases.append({
                    "label": f"Phase {len(phases) + 1}",
                    "anim": cur_anim,
                    "speed": 1.0,
                    "seconds": round(sum(l["seconds"] for l in cur_lines), 2),
                    "skins": [],
                    "mix": [],
                    "sfx": cur_sfx[:3],
                    "lines": cur_lines,
                })

        elif src_kind == "ui-training":
            bgm_url = resolve_bgm("BGM06") or resolve_bgm("BGM14")
            all_vo = [k for k in sorted(durations["voice"], key=natural_key) if k.lower().startswith("vo") or k.lower().startswith("voice")]
            num = int(folder.replace("TRAINING_CG", ""))
            # Pick a distinct slice of JP voices per training scene
            vo_slice = all_vo[(num * 6) % max(1, len(all_vo) - 10) : (num * 6) % max(1, len(all_vo) - 10) + 12]
            tracks = [f"/mirai-stream-audio/voice/{k}.opus" for k in vo_slice]
            h_sfx = [k for k in sorted(durations["sfx"], key=natural_key) if "fuck" in k.lower()]
            non_default_skins = [s for s in skins if s != "default"]
            for idx, an in enumerate(valid_anims):
                vurl = tracks[idx % len(tracks)] if tracks else ""
                vdur = durations["voice"].get(vo_slice[idx % len(vo_slice)], 3.0) if vo_slice else 3.5
                slist = []
                if h_sfx and idx >= 2:
                    slist.append(f"/mirai-stream-audio/sfx/{h_sfx[idx % len(h_sfx)]}.opus")
                sk_list = []
                if non_default_skins and idx >= len(valid_anims) // 2:
                    sk_list = [non_default_skins[idx % len(non_default_skins)]]
                phases.append({
                    "label": f"Stage {idx + 1}",
                    "anim": an,
                    "speed": 1.0,
                    "seconds": round(max(3.5, vdur), 2),
                    "skins": sk_list,
                    "mix": [],
                    "sfx": slist,
                    "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl, "seconds": round(max(3.0, vdur), 2), "sfx": []}],
                })

        else:  # Title_KV
            bgm_url = resolve_bgm("MainThemeInstrumental") or resolve_bgm("BGM01")
            vo_keys = [k for k in sorted(durations["voice"], key=natural_key) if k.lower().startswith("voice")][:8]
            tracks = [f"/mirai-stream-audio/voice/{k}.opus" for k in vo_keys]
            kv_anims = [a for a in valid_anims if not a.startswith("_")] or valid_anims
            for idx, an in enumerate(kv_anims):
                vurl = tracks[idx % len(tracks)] if tracks else ""
                vdur = durations["voice"].get(vo_keys[idx % len(vo_keys)], 3.5) if vo_keys else 4.0
                phases.append({
                    "label": f"Pose {idx + 1}",
                    "anim": an,
                    "speed": 1.0,
                    "seconds": round(max(4.0, vdur), 2),
                    "skins": [],
                    "mix": [],
                    "sfx": [],
                    "lines": [{"speaker": "Kanou Mirai", "text": "", "voice": vurl, "seconds": round(max(3.5, vdur), 2), "sfx": []}],
                })

        # Fallback safety: ensure every rig has >= 1 valid phase
        if not phases:
            phases = [{
                "label": "Default",
                "anim": valid_anims[0],
                "speed": 1.0,
                "seconds": 4.0,
                "skins": [],
                "mix": [],
                "sfx": [],
                "lines": [],
            }]

        # Validate every phase.anim exists verbatim in valid_anims
        valid_set = set(valid_anims)
        for ph in phases:
            if ph["anim"] not in valid_set:
                raise RuntimeError(f"Invalid anim {ph['anim']!r} in {folder}!")
        has_text = any(l.get("text") for ph in phases for l in ph.get("lines") or [])
        total_phases += len(phases)
        total_lines += sum(len(ph.get("lines") or []) for ph in phases)

        models_meta[mid] = {
            "name": disp_name,
            "rig": "spine",
            "audio": {"lang": "JP", "tracks": tracks[:30]} if tracks else None,
            "ctScene": {
                "bgm": bgm_url or None,
                "noSubtitle": not has_text,
                "phases": phases,
            },
        }

    # Build CG metadata
    cgs_meta: dict[str, dict] = {}
    for sub, items in cg_extracted.items():
        for orig_nm, stem in items:
            cid = f"mirai-stream-cg/{sub}/{stem}"
            label = orig_nm
            if sub == "live_cg":
                label = f"Live CG — {orig_nm}"
                # Match stream EN title if thumbnail matches
                for thk, st in stream_by_thumb.items():
                    if orig_nm.lower().startswith(thk.rsplit("-", 1)[0]):
                        tit = clean_en(st.get("titleEn"))
                        if tit:
                            label = f"{orig_nm} — {tit}"
                        break
            elif sub == "end_cg":
                label = f"Ending CG — {orig_nm}"
                ed = end_by_thumb.get(orig_nm.lower())
                if ed:
                    t_en = clean_en(ed.get("titleEn"))
                    if t_en:
                        label = f"{orig_nm} — {t_en}"
            elif sub == "photo":
                label = f"Photo — {orig_nm.replace('_', ' ')}"
            elif sub == "bg":
                label = f"Background — {orig_nm.replace('_', ' ')}"
            else:
                label = f"Story CG — {orig_nm}"

            vk = cg_voice_map.get(orig_nm.lower())
            vurl, _ = resolve_voice(vk) if vk else ("", 0.0)
            cgs_meta[cid] = {
                "name": label,
                "group": sub,
                "audio": {"lang": "JP", "tracks": [vurl]} if vurl else None,
            }

    # Build Video metadata
    videos_meta: dict[str, dict] = {
        v["id"]: {"name": v["name"]} for v in video_list
    }

    OUT_META.write_text(
        json.dumps({"models": models_meta, "cgs": cgs_meta, "videos": videos_meta}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    print(
        f"  SAVED {OUT_META} ({OUT_META.stat().st_size:,} B): "
        f"{len(models_meta)} models ({total_phases} phases, {total_lines} lines, cjk_leaks={cjk_leaks}), "
        f"{len(cgs_meta)} CGs, {len(videos_meta)} videos",
        flush=True,
    )
    if cjk_leaks > 0:
        raise RuntimeError(f"Detected {cjk_leaks} CJK subtitle leaks!")

    state = {
        "game": "mirai-stream",
        "title": "Mirai's Midnight Stream",
        "steamAppId": STEAM_APPID,
        "build": "Deluxe 2026-08-22",
        "unityVersion": "2022.3.62f2",
        "counts": {
            "spine": len(models_meta),
            "videos": len(videos_meta),
            "cgs": len(cgs_meta),
            "cgBySub": {k: len(v) for k, v in cg_extracted.items()},
            "audio": {k: len(v) for k, v in durations.items()},
        },
        "ctScene": {
            "phases": total_phases,
            "lines": total_lines,
        },
    }
    STATE_OUT.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  SAVED {STATE_OUT}", flush=True)


def main() -> int:
    spine_info = extract_spines()
    video_list = extract_videos()
    cg_extracted = extract_cgs()
    durations = extract_audio()
    fetch_steam_icons()
    build_meta(spine_info, video_list, cg_extracted, durations)
    print("\nALL MIRAI'S MIDNIGHT STREAM EXTRACTION COMPLETE!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
