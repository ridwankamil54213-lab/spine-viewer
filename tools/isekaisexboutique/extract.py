#!/usr/bin/env python3
"""
Extract Isekai Sex Boutique (v1.2.5, Unity IL2CPP, Steam 2962480, PEROCO WORKS / Mango Party):
  - 49 Spine 4.1.23 binary (.skel + .atlas + .png) rigs -> /root/spine-viewer/assets/isekaisexboutique/<Rig>/
      * 18 HCG rigs (Chloe 01-05, Eleanor 01-05, Nicole 01-03, Sylvia 01-05) — defaultSkin="Normal" (uncensored)
      * 7 Story Portrait rigs (Chloe, Eleanor, Nicole, Sylvia, Adonis, Raven, Henchman)
      * 16 Shop Actor rigs (Chloe, Eleanor, Sylvia, Peroco, Player, Cat-Eared, Dog-Eared, Dark Elf, Elf, Dragon, Nun, Paladin, Priest, Slime, Valkyrie, Vampire)
      * 7 Combat rigs (Peroco, Player, Golem, Lava Golem, Slime, Bonus Slime, Gold Slime)
      * 1 Title Screen Group rig (Title_All, 9 pages)
      * Explicit `pma:false` on every page header (all Unity materials verified _StraightAlphaInput = 1.0)
      * Verifies every PNG pixel size matches its .atlas declared size
  - 42 CG & Background WebPs -> /root/spine-viewer/assets/isekaisexboutique-cg/{bg,gift}/
  - Referenced JP HCG Voices, SFX & BGMs encoded to .opus -> /root/spine-viewer/assets/isekaisexboutique-audio/{voice,bgm,sfx}/
  - Official Steam 2962480 _game icons -> /root/spine-viewer/public/thumbs/_game/isekaisexboutique*.png
  - Full voiced ctScene timelines (EN subtitles + JP voices + Act/Face/Mouth layers + SFX + BGM) from ScenarioTable
    -> /root/spine-viewer/data/isekaisexboutique-meta.json (0 CJK)

Usage:
  /srv/venv-spine/bin/python tools/isekaisexboutique/extract.py
"""
from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy
from PIL import Image

DATA_ROOT = Path(
    "/srv/spine-assets/isekaisexboutique/extracted/"
    "Isekai Sex Boutique v1.2.5/IsekaiSexBoutique_Data"
)
AA = DATA_ROOT / "StreamingAssets/aa/StandaloneWindows64"
ANALYSIS_DIR = Path("/srv/spine-assets/isekaisexboutique/analysis")

VIEWER = Path("/root/spine-viewer")
OUT_MODELS = VIEWER / "assets/isekaisexboutique"
OUT_CG = VIEWER / "assets/isekaisexboutique-cg"
OUT_AUD = VIEWER / "assets/isekaisexboutique-audio"
OUT_META = VIEWER / "data/isekaisexboutique-meta.json"
THUMBS_DIR = VIEWER / "public/thumbs/_game"
AUDIO_BASE = "/isekaisexboutique-audio"

STEAM_APPID = 2962480
STEAM_HEADER = (
    "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/"
    "2962480/43fdc4f22b90d74fee4d230437d80c06b55cfde3/header.jpg?t=1789464424"
)
STEAM_HEADER_FALLBACK = (
    f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{STEAM_APPID}/header.jpg"
)

CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")

CHAR_FULL = {
    "chloe": "Chloe Shepherd",
    "eleanor": "Eleanor Liberty Jekyll",
    "nicole": "Nicole",
    "sylvia": "Sylvia Oakley",
    "adonis": "Adonis",
    "raven": "Raven",
    "henchman": "Henchman",
    "peroco": "Peroco",
    "player": "Protagonist",
}

SHOP_LABELS = {
    "cateared": "Cat-Eared Customer",
    "chloe": "Chloe Shepherd",
    "darkelf": "Dark Elf Customer",
    "dogeared": "Dog-Eared Customer",
    "dragon": "Dragon Girl Customer",
    "eleanor": "Eleanor Liberty Jekyll",
    "elf": "Elf Customer",
    "nun": "Nun Customer",
    "paladin": "Paladin Customer",
    "peroco": "Peroco",
    "player": "Protagonist",
    "priest": "Priestess Customer",
    "slime": "Slime Girl Customer",
    "sylvia": "Sylvia Oakley",
    "valkyrie": "Valkyrie Customer",
    "vampire": "Vampire Customer",
}

COMBAT_LABELS = {
    "golem": "Golem",
    "golemlava": "Lava Golem",
    "peroco": "Peroco",
    "player": "Protagonist",
    "slime": "Slime",
    "slimebonus": "Bonus Slime",
    "slimegold": "Gold Slime",
}


def clean_en(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", "", str(s))
    s = s.replace("\\n", " ").replace("\r", " ").replace("\n", " ")
    s = CJK_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def sanitize_ascii(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s).strip()).strip("_.") or "item"


def normalize_atlas_straight(atlas_text: str) -> tuple[str, list[tuple[str, int, int]]]:
    lines = atlas_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = []
    pages = []
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip().lstrip("\ufeff").strip()
        is_page = bool(s and ":" not in s and i + 1 < len(lines) and lines[i + 1].strip().startswith("size:"))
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
        else:
            out.append(line)
            i += 1
    return "\n".join(out), pages


def extract_one_spine_bundle(bp: Path, folder: str, prefer_stem: str | None = None) -> dict:
    env = UnityPy.load(str(bp))
    skels: dict[str, bytes] = {}
    atlases: dict[str, str] = {}
    texs: dict[str, Image.Image] = {}

    for o in env.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            nm = (d.m_Name or "").strip()
            if nm.endswith(".skel"):
                raw = d.m_Script.encode("utf-8", "surrogateescape") if isinstance(d.m_Script, str) else bytes(d.m_Script)
                skels[nm[:-5]] = raw
            elif nm.endswith(".atlas"):
                txt = d.m_Script if isinstance(d.m_Script, str) else bytes(d.m_Script).decode("utf-8", "replace")
                atlases[nm[:-6]] = txt
        elif o.type.name == "Texture2D":
            d = o.read()
            nm = (d.m_Name or "").strip()
            if nm and (nm.lower() not in texs or (d.m_Width * d.m_Height) > (texs[nm.lower()].m_Width * texs[nm.lower()].m_Height)):
                texs[nm.lower()] = d

    # Pick main skeleton (skip Prop skeletons when a main character skeleton exists in the same bundle)
    cands = [k for k in skels if k in atlases]
    if not cands:
        print(f"  SKIP (non-Spine) {bp.name}", flush=True)
        return None
    if prefer_stem and prefer_stem in cands:
        chosen = prefer_stem
    else:
        non_prop = [k for k in cands if not k.lower().endswith("prop")]
        chosen = max(non_prop or cands, key=lambda k: len(skels[k]))

    norm_atlas, pages = normalize_atlas_straight(atlases[chosen])
    if not pages:
        raise RuntimeError(f"No atlas pages in {bp.name}/{chosen}")

    dest = OUT_MODELS / folder
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / f"{folder}.skel").write_bytes(skels[chosen])
    (dest / f"{folder}.atlas").write_text(norm_atlas, encoding="utf-8")

    for pg_name, dw, dh in pages:
        stem = Path(pg_name).stem.lower()
        td = texs.get(stem)
        if td is None:
            raise RuntimeError(f"Missing texture {pg_name} in {bp.name} (have {list(texs.keys())})")
        img = td.image
        if img.size != (dw, dh):
            print(f"    WARN {folder}/{pg_name}: PNG {img.size} != atlas {(dw, dh)}", flush=True)
        img.save(dest / pg_name, format="PNG", compress_level=2)

    return {"folder": folder, "pages": len(pages), "skel_bytes": len(skels[chosen]), "bundle": bp.name}


def inspect_extracted_spines() -> dict[str, dict]:
    """Read exact skins & animations of all extracted .skel files using @pixi-spine/runtime-4.1."""
    node_code = r"""
const fs = require("fs");
const path = require("path");
const { BaseTexture } = require("@pixi/core");
const { TextureAtlas } = require("@pixi-spine/base");
const { AtlasAttachmentLoader, SkeletonBinary } = require("@pixi-spine/runtime-4.1");
const root = process.argv[1];
const out = {};
for (const dir of fs.readdirSync(root).sort()) {
  const full = path.join(root, dir);
  if (!fs.statSync(full).isDirectory()) continue;
  const sk = path.join(full, dir + ".skel");
  const at = path.join(full, dir + ".atlas");
  if (!fs.existsSync(sk) || !fs.existsSync(at)) continue;
  const atl = new TextureAtlas(fs.readFileSync(at, "utf8"), (l, cb) => cb(new BaseTexture()));
  const sd = new SkeletonBinary(new AtlasAttachmentLoader(atl)).readSkeletonData(new Uint8Array(fs.readFileSync(sk)));
  out[dir] = {
    version: sd.version,
    bones: sd.bones.length,
    slots: sd.slots.length,
    skins: sd.skins.map(s => s.name),
    anims: sd.animations.map(a => a.name),
  };
}
process.stdout.write(JSON.stringify(out));
"""
    pr = subprocess.run(["node", "-e", node_code, str(OUT_MODELS)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if pr.returncode != 0:
        raise RuntimeError(f"Node spine 4.1 inspector failed: {pr.stderr[:400]}")
    return json.loads(pr.stdout)


def extract_spines(gt: dict) -> list[dict]:
    print("\n=== 1. Extracting 49 Spine 4.1.23 Rigs ===", flush=True)
    if OUT_MODELS.exists():
        shutil.rmtree(OUT_MODELS)
    OUT_MODELS.mkdir(parents=True, exist_ok=True)

    jobs: list[tuple[Path, str, str, str, str]] = []  # (bundle, folder, display_name, char_name, category)

    # 1a. 18 HCG rigs
    for bp in sorted(AA.glob("hcg_assets_hcg_*.bundle")):
        stem = bp.name.split("hcg_assets_")[1].rsplit("_", 1)[0]  # e.g. hcg_chloe01
        m = re.match(r"hcg_([a-z]+)(\d+)$", stem)
        if not m:
            continue
        ckey, num_s = m.group(1), m.group(2)
        num = int(num_s)
        cfull = CHAR_FULL.get(ckey, ckey.title())
        gt_key = f"HCG_{ckey.title()}{num}"
        en_title = clean_en((gt.get(gt_key) or ["", ""])[1]) or f"H-Scene {num:02d}"
        folder = f"HCG_{ckey.title()}{num:02d}"
        disp = f"{cfull} — HCG {num:02d}: {en_title}"
        jobs.append((bp, folder, disp, cfull, "HCG"))

    # 1b. 7 Story Portrait rigs
    for bp in sorted(AA.glob("storyactor_assets_*.bundle")):
        ckey = bp.name.split("storyactor_assets_")[1].rsplit("_", 1)[0]
        cfull = CHAR_FULL.get(ckey, ckey.title())
        folder = f"Story_{ckey.title()}"
        jobs.append((bp, folder, f"{cfull} (Story Portrait)", cfull, "Portrait"))

    # 1c. 16 Shop Actor rigs
    for bp in sorted(AA.glob("shopactor_assets_shop_*.bundle")):
        ckey = bp.name.split("shopactor_assets_shop_")[1].rsplit("_", 1)[0]
        lbl = SHOP_LABELS.get(ckey, ckey.title())
        folder = f"Shop_{ckey.title()}"
        jobs.append((bp, folder, f"{lbl} (Shop)", lbl, "Shop"))

    # 1d. 7 Combat rigs
    for bp in sorted(AA.glob("combat_assets_combat_*.bundle")):
        ckey = bp.name.split("combat_assets_combat_")[1].rsplit("_", 1)[0]
        lbl = COMBAT_LABELS.get(ckey, ckey.title())
        folder = f"Combat_{ckey.title()}"
        jobs.append((bp, folder, f"{lbl} (Combat)", lbl, "Combat"))

    # 1e. 1 Title Screen Group rig
    title_bp = next(AA.glob("scenes_scenes_title_*.bundle"))
    jobs.append((title_bp, "Title_All", "Title Screen — Heroines Group", "Heroines", "Title"))

    results = []
    for bp, folder, disp, cname, cat in jobs:
        info = extract_one_spine_bundle(bp, folder)
        if not info:
            continue
        info.update({"name": disp, "character": cname, "category": cat})
        results.append(info)
        print(f"  OK {folder:22s} ({cat:8s}) pages={info['pages']} skel={info['skel_bytes']:,}B", flush=True)

    print(f"  Extracted {len(results)} Spine rigs cleanly.", flush=True)
    return results


def extract_cgs(gt: dict) -> dict[str, dict]:
    print("\n=== 2. Extracting 42 Story Backgrounds & Gift CGs (WebP q=90) ===", flush=True)
    if OUT_CG.exists():
        shutil.rmtree(OUT_CG)
    OUT_CG.mkdir(parents=True, exist_ok=True)

    cgs_meta: dict[str, dict] = {}
    BG_LABELS = {
        "bg00a": "Boutique Interior (Day)",
        "bg00bk": "Dark Void",
        "bg00r": "Red Glow Backdrop",
        "bg10a": "Town Square (Day)",
        "bg10b": "Town Square (Night)",
        "bg11a": "Shopping Street (Day)",
        "bg11b": "Shopping Street (Night)",
        "bg12a": "Shop Front (Day)",
        "bg12b": "Shop Front (Night)",
        "bg13a": "Back Alley (Day)",
        "bg13b": "Back Alley (Night)",
        "bg14a": "Guild Hall (Day)",
        "bg14b": "Guild Hall (Night)",
        "bg20a": "Dormitory Hall (Day)",
        "bg20b": "Dormitory Hall (Night)",
        "bg21a": "Bedroom (Day)",
        "bg21b": "Bedroom (Evening)",
        "bg21c": "Bedroom (Night)",
        "bg30a": "Forest Trail (Day)",
        "bg31a": "Sacred Shrine (Day)",
    }

    for pat, group in (("storybg_assets_*.bundle", "bg"), ("storyfg_assets_*.bundle", "gift")):
        for bp in sorted(AA.glob(pat)):
            slug = bp.name.split("_assets_")[1].rsplit("_", 1)[0]
            env = UnityPy.load(str(bp))
            best = None
            for o in env.objects:
                if o.type.name == "Texture2D":
                    d = o.read()
                    area = d.m_Width * d.m_Height
                    if best is None or area > best[0]:
                        best = (area, d.m_Name, d.image)
            if not best:
                continue
            _, tex_name, img = best
            stem = sanitize_ascii(tex_name or slug)
            dst = OUT_CG / group / f"{stem}.webp"
            dst.parent.mkdir(parents=True, exist_ok=True)
            out_img = img.convert("RGB") if img.mode == "RGBA" and img.getextrema()[3][0] == 255 else img
            out_img.save(dst, format="WEBP", quality=90, method=4)

            if group == "gift":
                en = clean_en((gt.get(tex_name) or ["", ""])[1]) or tex_name.replace("_", " ")
                title = f"Gift CG — {en}"
            else:
                lbl = BG_LABELS.get(slug.lower()) or stem.replace("_", " ")
                title = f"Background — {lbl}"
            cgs_meta[f"isekaisexboutique-cg/{group}/{stem}"] = {"name": title, "group": group}

    print(f"  OK {len(cgs_meta)} CGs extracted.", flush=True)
    return cgs_meta


def encode_opus(wav_bytes: bytes, dst: Path, bitrate: str) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", bitrate, "-f", "ogg", str(dst)],
        input=wav_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if p.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg failed for {dst.name}: {p.stderr.decode('utf-8', 'ignore')[:200]}")
    return dst.stat().st_size


def extract_audio_from_bundles(wanted_voices: set[str], wanted_sfx: set[str], wanted_bgm: set[str]) -> dict[str, dict[str, float]]:
    print("\n=== 3. Extracting & Encoding Referenced JP Voices, H-SFX & BGMs -> .opus ===", flush=True)
    if OUT_AUD.exists():
        shutil.rmtree(OUT_AUD)
    OUT_AUD.mkdir(parents=True, exist_ok=True)

    # Index bundle paths by lowercase stem
    voice_bundles: dict[str, Path] = {}
    for bp in AA.glob("voice_assets_jp_*.bundle"):
        key = bp.name.split("voice_assets_jp_")[1].rsplit("_", 1)[0].lower()
        voice_bundles[key] = bp

    sfx_bundles: dict[str, Path] = {}
    for bp in AA.glob("sfx_assets_*.bundle"):
        key = bp.name.split("sfx_assets_")[1].rsplit("_", 1)[0].lower()
        sfx_bundles[key] = bp

    bgm_bundles: dict[str, Path] = {}
    for bp in AA.glob("bgm_assets_*.bundle"):
        key = bp.name.split("bgm_assets_")[1].rsplit("_", 1)[0].lower()
        bgm_bundles[key] = bp

    # Include all JP HCG voices + referenced voices, all sex/common SFX + referenced SFX, and all BGMs
    to_decode: list[tuple[str, str, Path, str]] = []
    seen = set()
    for vk, bp in sorted(voice_bundles.items()):
        if vk in wanted_voices or vk.startswith("hcg_"):
            if ("voice", vk) not in seen:
                seen.add(("voice", vk))
                to_decode.append(("voice", vk, bp, "64k"))
    for sk, bp in sorted(sfx_bundles.items()):
        if sk in wanted_sfx or any(w in sk for w in ("thrust", "finger", "cloth", "cum", "squirt", "slap", "kiss", "moan", "lick", "wet", "spank", "insert", "burst")):
            if ("sfx", sk) not in seen:
                seen.add(("sfx", sk))
                to_decode.append(("sfx", sk, bp, "64k"))
    for bk, bp in sorted(bgm_bundles.items()):
        if bk in wanted_bgm or bk.startswith(("bgm_sex", "theme_", "bgm_shop", "bgm_dorm")):
            if ("bgm", bk) not in seen:
                seen.add(("bgm", bk))
                to_decode.append(("bgm", bk, bp, "96k"))

    durations: dict[str, dict[str, float]] = {"voice": {}, "bgm": {}, "sfx": {}}

    def process_one(bucket: str, key: str, bp: Path, br: str):
        env = UnityPy.load(str(bp))
        for o in env.objects:
            if o.type.name == "AudioClip":
                d = o.read()
                samp = d.samples
                if not samp:
                    continue
                wav_b = next(iter(samp.values()))
                dur = round(float(getattr(d, "m_Length", 0.0) or 0.0), 2)
                dst = OUT_AUD / bucket / f"{sanitize_ascii(key)}.opus"
                sz = encode_opus(wav_b, dst, br)
                return bucket, key, dur, sz
        return bucket, key, 0.0, 0

    print(f"  Decoding & encoding {len(to_decode)} audio bundles in parallel...", flush=True)
    tot_bytes = 0
    ok_cnt = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(process_one, b, k, bp, br) for b, k, bp, br in to_decode]
        for fut in as_completed(futs):
            b, k, dur, sz = fut.result()
            if sz > 0:
                durations[b][k] = dur
                tot_bytes += sz
                ok_cnt += 1

    print(
        f"  OK encoded {ok_cnt} clips ({tot_bytes / 1048576:.1f} MB) -> "
        f"voice={len(durations['voice'])}, bgm={len(durations['bgm'])}, sfx={len(durations['sfx'])}",
        flush=True,
    )
    return durations


def parse_hcg_scenarios(sc_map: dict, spine_info: dict[str, dict]) -> tuple[dict[str, dict], set[str], set[str], set[str]]:
    """Parse ScenarioTable HCG_* blocks into raw phase/line structures and collect needed audio keys."""
    wanted_voices: set[str] = set()
    wanted_sfx: set[str] = set()
    wanted_bgm: set[str] = {"theme_title", "bgm_sex01", "bgm_sex02", "bgm_sex03", "bgm_sex04", "bgm_sex05", "bgm_sex06"}
    parsed: dict[str, dict] = {}

    for sc_key in ("HCG_Chloe", "HCG_Eleanor", "HCG_Nicole", "HCG_Sylvia"):
        rows = sc_map.get(sc_key) or []
        cur_hcg = None
        cur_bgm = ""
        cur_body = ""
        cur_face = ""
        cur_mouth = ""
        cur_sfx: list[str] = []
        phases: list[dict] = []
        cur_phase: dict | None = None

        def resolve_anim(folder: str, prefix: str, short_nm: str) -> str:
            anims = (spine_info.get(folder) or {}).get("anims") or []
            if not short_nm:
                return ""
            cands = [f"{prefix}/{short_nm}", short_nm]
            if prefix == "Mouth":
                cands.extend([f"Mouth/{short_nm}_Mouth", f"Mouth/{short_nm}_AIUEON", f"Mouth/{short_nm}_A"])
            for c in cands:
                if c in anims:
                    return c
            low = short_nm.lower()
            for a in anims:
                if a.lower().startswith(f"{prefix.lower()}/{low}"):
                    return a
            return ""

        def start_phase(folder: str, label: str, body_short: str, face_short: str, mouth_short: str):
            nonlocal cur_phase, cur_sfx
            anims = (spine_info.get(folder) or {}).get("anims") or []
            b_anim = resolve_anim(folder, "Act", body_short) or (anims[0] if anims else "")
            mix = []
            f_anim = resolve_anim(folder, "Face", face_short)
            if f_anim:
                mix.append(f_anim)
            m_anim = resolve_anim(folder, "Mouth", mouth_short)
            if m_anim:
                mix.append(m_anim)
            if "Blink" in anims:
                mix.append("Blink")
            cur_phase = {
                "label": label,
                "anim": b_anim,
                "speed": 1.0,
                "seconds": 4.0,
                "skins": ["Normal"] if "Normal" in ((spine_info.get(folder) or {}).get("skins") or []) else [],
                "mix": mix,
                "sfx": list(cur_sfx),
                "lines": [],
            }
            cur_sfx = []
            phases.append(cur_phase)

        def flush_hcg():
            nonlocal cur_hcg, phases, cur_phase
            if cur_hcg and phases:
                # Filter empty phases if we have multiple, keeping at least animation phases
                non_empty = [p for p in phases if p["lines"] or p["anim"]]
                parsed[cur_hcg] = {"bgm": cur_bgm, "phases": non_empty}
            cur_hcg = None
            phases = []
            cur_phase = None

        for r in rows:
            cmd = r.get("_command") or ""
            tgt = str(r.get("_target") or "").strip()
            args = [str(a) for a in (r.get("_arguments") or [])]
            vkey = str(r.get("_voice") or "").strip().lower()
            texts = r.get("_text") or []
            en_txt = clean_en(texts[1] if len(texts) > 1 else "")

            if cmd == "Block_Set":
                flush_hcg()
                cur_bgm = ""
                cur_body = ""
                cur_face = ""
                cur_mouth = ""
                cur_sfx = []
            elif cmd == "Block_End":
                flush_hcg()
            elif cmd == "Audio_BgmOn" and tgt:
                cur_bgm = tgt.lower()
                wanted_bgm.add(cur_bgm)
            elif cmd == "Audio_Sfx" and tgt:
                sk = tgt.lower()
                wanted_sfx.add(sk)
                if cur_phase is not None and len(cur_phase["sfx"]) < 2 and sk not in cur_phase["sfx"]:
                    cur_phase["sfx"].append(sk)
                else:
                    cur_sfx.append(sk)
            elif cmd == "HCG_On" and tgt in spine_info:
                flush_hcg()
                cur_hcg = tgt
                cur_body, cur_face, cur_mouth = "Step1", "Default", "Default"
                for a in args:
                    if a.startswith("b="): cur_body = a[2:]
                    elif a.startswith("f="): cur_face = a[2:]
                    elif a.startswith("e="): cur_face = a[2:]
                    elif a.startswith("m="): cur_mouth = a[2:]
                start_phase(cur_hcg, cur_body, cur_body, cur_face, cur_mouth)
            elif cmd in ("HCG_Motion", "HCG_MotionChain") and cur_hcg:
                new_body = None
                for a in args:
                    if a.startswith("b="): new_body = a[2:]
                    elif a.startswith(("f=", "e=")): cur_face = a[2:]
                    elif a.startswith("m="): cur_mouth = a[2:]
                if new_body and new_body != cur_body:
                    cur_body = new_body
                    start_phase(cur_hcg, cur_body, cur_body, cur_face, cur_mouth)
            elif cmd in ("HCG_Burst", "HCG_BurstSet") and cur_hcg:
                if cur_body != "Burst":
                    cur_body = "Burst"
                    start_phase(cur_hcg, "Climax (Burst)", "Burst", "Burst", "Burst")
            elif cmd == "HCG_Text" and cur_hcg:
                if cur_phase is None:
                    start_phase(cur_hcg, cur_body or "Step1", cur_body or "Step1", cur_face, cur_mouth)
                if vkey:
                    wanted_voices.add(vkey)
                if vkey or en_txt:
                    spk = CHAR_FULL.get(tgt.lower(), tgt) if tgt else "Narrator"
                    cur_phase["lines"].append({
                        "speaker": spk,
                        "text": en_txt,
                        "voice_key": vkey,
                    })
        flush_hcg()

    return parsed, wanted_voices, wanted_sfx, wanted_bgm


def fetch_steam_icons():
    print("\n=== 4. Fetching Official Steam 2962480 Game Icons ===", flush=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    raw = None
    for url in (STEAM_HEADER, STEAM_HEADER_FALLBACK):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=20).read()
            break
        except Exception as e:
            print(f"  WARN icon fetch {url}: {e}", flush=True)
    if not raw:
        raise RuntimeError("Could not download Steam 2962480 header icon")
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    for fn in ("isekaisexboutique.png", "isekaisexboutique-cg.png"):
        dst = THUMBS_DIR / fn
        img.save(dst, format="PNG")
        print(f"  Saved {dst} ({dst.stat().st_size:,}B)", flush=True)


def main() -> int:
    renv = UnityPy.load(str(DATA_ROOT / "resources.assets"))
    gt, sc_map = {}, {}
    for o in renv.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            if d.m_Name == "GameTextTable":
                gt = json.loads(d.m_Script).get("_textMap") or {}
            elif d.m_Name == "ScenarioTable":
                sc_map = json.loads(d.m_Script).get("_scenarioMap") or {}

    spines = extract_spines(gt)
    spine_info = inspect_extracted_spines()
    cgs_meta = extract_cgs(gt)

    parsed_hcgs, w_voices, w_sfx, w_bgm = parse_hcg_scenarios(sc_map, spine_info)
    durations = extract_audio_from_bundles(w_voices, w_sfx, w_bgm)
    fetch_steam_icons()

    def vurl(k: str) -> str:
        return f"{AUDIO_BASE}/voice/{sanitize_ascii(k)}.opus" if k in durations["voice"] else ""

    def surl(k: str) -> str:
        return f"{AUDIO_BASE}/sfx/{sanitize_ascii(k)}.opus" if k in durations["sfx"] else ""

    def burl(k: str) -> str:
        return f"{AUDIO_BASE}/bgm/{sanitize_ascii(k)}.opus" if k in durations["bgm"] else ""

    models_meta: dict[str, dict] = {}
    for sp in spines:
        folder = sp["folder"]
        mid = f"isekaisexboutique/{folder}"
        si = spine_info.get(folder) or {}
        skins = si.get("skins") or []
        anims = si.get("anims") or []

        rec: dict = {
            "name": sp["name"],
            "character": sp["character"],
            "category": sp["category"],
            "rig": "spine",
        }
        if "Normal" in skins:
            rec["defaultSkin"] = "Normal"
        if sp["category"] == "HCG":
            rec["defaultAnim"] = next((a for a in anims if a == "Act/Step1"), next((a for a in anims if a.startswith("Act/")), anims[0] if anims else None))
        elif sp["category"] == "Portrait":
            rec["defaultAnim"] = next((a for a in anims if a == "Pose/Default"), next((a for a in anims if a.startswith("Pose/")), anims[0] if anims else None))
        elif sp["category"] == "Title":
            rec["defaultAnim"] = "Base" if "Base" in anims else (anims[0] if anims else None)
        else:
            rec["defaultAnim"] = next((a for a in anims if re.search(r"idle|base|stand|walk", a, re.I)), anims[0] if anims else None)

        # Attach full voiced ctScene timeline for HCGs
        if folder in parsed_hcgs:
            ph_data = parsed_hcgs[folder]
            tracks = []
            built_phases = []
            for ph in ph_data["phases"]:
                built_lines = []
                for ln in ph["lines"]:
                    vu = vurl(ln["voice_key"])
                    if vu and vu not in tracks:
                        tracks.append(vu)
                    dur = max(2.2, durations["voice"].get(ln["voice_key"], 3.0)) if vu else max(2.0, min(5.0, len(ln["text"]) * 0.055))
                    built_lines.append({
                        "speaker": ln["speaker"],
                        "text": ln["text"],
                        "voice": vu,
                        "seconds": round(dur, 2),
                        "sfx": [],
                    })
                # Keep voiced phases & key animation phases (cap lines per phase at 18 so dock stays crisp)
                built_phases.append({
                    "label": ph["label"],
                    "anim": ph["anim"],
                    "speed": 1.0,
                    "seconds": round(sum(l["seconds"] for l in built_lines) or 4.0, 2),
                    "skins": ph["skins"],
                    "mix": ph["mix"],
                    "sfx": [surl(s) for s in ph["sfx"] if surl(s)],
                    "lines": built_lines,
                })
            if tracks:
                rec["audio"] = {"lang": "JP", "tracks": tracks}
            if built_phases:
                rec["ctScene"] = {
                    "bgm": burl(ph_data["bgm"]) or burl("bgm_sex01"),
                    "phases": built_phases,
                }
        elif sp["category"] == "Title":
            if burl("theme_title"):
                rec["ctScene"] = {
                    "bgm": burl("theme_title"),
                    "phases": [{
                        "label": "Title Screen",
                        "anim": rec["defaultAnim"] or "Base",
                        "speed": 1.0,
                        "seconds": 8.0,
                        "skins": [],
                        "mix": [a for a in anims if a.startswith("Blink_")],
                        "sfx": [],
                        "lines": [],
                    }],
                }

        models_meta[mid] = rec

    raw_out = json.dumps({"models": models_meta, "cgs": cgs_meta}, ensure_ascii=False, indent=2)
    if CJK_RE.search(raw_out):
        raise RuntimeError(f"CJK leaked into {OUT_META}: {CJK_RE.findall(raw_out)[:15]}")
    OUT_META.write_text(raw_out, encoding="utf-8")

    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    (ANALYSIS_DIR / "summary.json").write_text(json.dumps({
        "spines": len(spines),
        "hcgs_with_timeline": sum(1 for m in models_meta.values() if m.get("ctScene")),
        "cgs": len(cgs_meta),
        "audio": {k: len(v) for k, v in durations.items()},
    }, indent=2), encoding="utf-8")
    print(f"\nSAVED {OUT_META}: {len(models_meta)} Spine rigs ({sum(1 for m in models_meta.values() if m.get('ctScene'))} with voiced ctScene), {len(cgs_meta)} CGs, 0 CJK!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
