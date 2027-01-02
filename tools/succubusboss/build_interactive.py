#!/usr/bin/env python3
"""
Build interactive metadata & MP3 audio for Daily Life with My Succubus Boss (Final):
  - /root/spine-viewer/assets/succubusboss-audio/*.mp3     (referenced voices + SFX + BGM, 128k MP3)
  - /root/spine-viewer/data/succubusboss-scenes.json       (8 voiced ctScene HCG timelines, EN-only)
  - /root/spine-viewer/data/succubusboss-interactive.json  (dnmm standing portrait, mtMode kind="front")
  - /root/spine-viewer/data/succubusboss-names.json        (13 clean EN names + defaultSkin/defaultAnim)
  - /root/spine-viewer/data/succubusboss-family.json       (single family rooted at succubusboss/dnmm)

Usage:
  /srv/venv-spine/bin/python tools/succubusboss/build_interactive.py [--force]
"""
import argparse
import csv
import io
import json
import re
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

WWW = Path("/srv/spine-assets/succubusboss/extracted/Succubus/www")
VIEWER = Path("/root/spine-viewer")
ASSETS_SPINE = VIEWER / "assets" / "succubusboss"
AUDIO_DIR = VIEWER / "assets" / "succubusboss-audio"
OUT_SCENES = VIEWER / "data" / "succubusboss-scenes.json"
OUT_INTER = VIEWER / "data" / "succubusboss-interactive.json"
OUT_NAMES = VIEWER / "data" / "succubusboss-names.json"
OUT_FAMILY = VIEWER / "data" / "succubusboss-family.json"
AUDIO_BASE = "/succubusboss-audio"

CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")
WS_RE = re.compile(r"\s+")

RIG_META = {
    "dnmm": ("Sakyuuba (Portrait)", "Sakyuuba", "Portrait", "01", "idle"),
    "dnmmcj": ("Sakyuuba (Story CG)", "Sakyuuba", "CG", None, "animation"),
    "mmxx": ("Sakyuuba — Bed Free-H", "Sakyuuba", "HCG", None, "daiji1"),
    "mmdp_hr": ("Office Doggy H-Scene (Sakyuuba / Peggy)", "Sakyuuba & Peggy", "HCG", "01", "idle1"),
    "dm": ("Vaginal Cross-Section (X-Ray)", "X-Ray", "Overlay", None, "idle2"),
    "dnmm_kj": ("Sakyuuba — Morning Blowjob H-Scene", "Sakyuuba", "HCG", "1", "idle1"),
    "kouxue": ("Oral Cross-Section (X-Ray)", "X-Ray", "Overlay", None, "idle2"),
    "dnmm_rj": ("Sakyuuba — Bath Paizuri H-Scene", "Sakyuuba", "HCG", "1", "idle1"),
    "bijini": ("Sakyuuba — Swimsuit H-Scene", "Sakyuuba", "HCG", "01", "idle1"),
    "mm_wlf": ("Sakyuuba — Evening Dress H-Scene", "Sakyuuba", "HCG", "1", "idle1"),
    "mmydf": ("Sakyuuba — Yoga/Fitness H-Scene", "Sakyuuba", "HCG", "1", "idle1"),
    "mmzj": ("Sakyuuba — Maid Footjob H-Scene", "Sakyuuba", "HCG", "1", "idle1"),
    "220905": ("Sakyuuba — Bonus Hot Spring H-Scene", "Sakyuuba", "HCG", "act1", "act1 3 9"),
}

DNMM_POSE_LABELS = {
    "idle": "Idle",
    "idle_01_1": "Talk A",
    "idle_01_2": "Talk B",
    "idle_02": "Smile",
    "idle_03": "Happy",
    "idle_04": "Tease",
    "idle_05_1": "Shy A",
    "idle_05_2": "Shy B",
    "idle_06": "Angry",
    "idle_07": "Shock",
    "idle_08": "Smug",
    "idle_09": "Erotic",
    "idle_10": "Blush",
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


def clean_rpgm_en(s: str) -> str:
    if not s:
        return ""
    s = s.replace("\\N[16]", ",").replace("\\n[16]", ",")
    s = s.replace("\\n", " ").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = re.sub(r"\\[cCvVnNiIpPgG]\[\d+\]", "", s)
    s = re.sub(r"\\[\.\|\!\^\{\}<>\$]", "", s)
    s = re.sub(r"\\say\[[^\]]+\]", "", s)
    s = s.replace("\u3000", " ").replace("\uff5e", "~").replace("\u2014", "—")
    s = s.replace("\u300c", '"').replace("\u300d", '"').replace("\u300e", '"').replace("\u300f", '"')
    s = s.replace("\u2026", "...")
    s = CJK_RE.sub("", s)
    s = WS_RE.sub(" ", s).strip()
    return s


def split_speaker(text: str, default_speaker: str = "Narrator"):
    m = re.match(r"^(Sakyuuba|Peggy|Boss|Me|Hero|Old Man|Mr\.?\s*Wang|Wang)\s*:\s*(.+)$", text, re.I)
    if m:
        sp = m.group(1).strip()
        if sp.lower() == "sakyuuba":
            sp = "Sakyuuba"
        elif sp.lower() == "peggy":
            sp = "Peggy"
        elif sp.lower() in ("me", "hero"):
            sp = "Me"
        return sp, m.group(2).strip()
    return default_speaker, text


def safe_audio_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("_") or "clip"


def inspect_rig(rig: str):
    jd = json.loads((ASSETS_SPINE / rig / f"{rig}.json").read_text(encoding="utf-8"))
    anims = {}
    for an, ad in (jd.get("animations") or {}).items():
        max_t = 0.0
        for tl_grp in ad.values():
            if isinstance(tl_grp, dict):
                for inner in tl_grp.values():
                    if isinstance(inner, dict):
                        for kfs in inner.values():
                            if isinstance(kfs, list):
                                for kf in kfs:
                                    if isinstance(kf, dict) and "time" in kf:
                                        max_t = max(max_t, float(kf["time"]))
                    elif isinstance(inner, list):
                        for kf in inner:
                            if isinstance(kf, dict) and "time" in kf:
                                max_t = max(max_t, float(kf["time"]))
            elif isinstance(tl_grp, list):
                for kf in tl_grp:
                    if isinstance(kf, dict) and "time" in kf:
                        max_t = max(max_t, float(kf["time"]))
        anims[an] = round(max_t, 2) if max_t > 0 else 1.5
    skins = [s.get("name", "") for s in (jd.get("skins") or [])]
    return anims, skins


def encode_mp3(ogg_bytes: bytes, out_path: Path) -> float:
    tmp = out_path.with_suffix(".mp3.tmp")
    r = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", str(tmp)],
        input=ogg_bytes, capture_output=True, check=False,
    )
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed for {out_path.name}: {r.stderr.decode('utf-8','ignore')[:250]}")
    tmp.replace(out_path)
    return probe_duration(out_path)


def probe_duration(p: Path) -> float:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(p)],
        capture_output=True, text=True, check=False,
    )
    try:
        return round(float(r.stdout.strip()), 2)
    except Exception:
        return 0.0


def assert_no_cjk(obj, path="root"):
    if isinstance(obj, str):
        if CJK_RE.search(obj):
            raise RuntimeError(f"CJK leak at {path}: {obj!r}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            assert_no_cjk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            assert_no_cjk(v, f"{path}[{i}]")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    key_bytes = load_key()

    # Load EN text table from text.csv
    en_text = {}
    with (WWW / "data/text.csv").open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            if len(row) >= 6 and row[0].strip():
                en_text[row[0].strip()] = clean_rpgm_en(row[5])
    print(f"Loaded {len(en_text)} EN text entries")

    # Index all audio files under www/audio/{bgm,bgs,me,se}
    audio_src = {}  # lower_stem -> (orig_stem, Path)
    for sub in ("bgm", "se", "bgs", "me"):
        d = WWW / "audio" / sub
        if not d.is_dir():
            continue
        for f in sorted(d.iterdir()):
            if f.is_file():
                lk = f.stem.lower()
                if lk not in audio_src:
                    audio_src[lk] = (f.stem, f)

    needed_audio = set()
    audio_out_name = {}

    def want_audio(name: str):
        if not name:
            return None
        lk = name.strip().lower()
        if lk not in audio_src:
            return None
        if lk not in audio_out_name:
            audio_out_name[lk] = f"{safe_audio_name(audio_src[lk][0])}.mp3"
            needed_audio.add(lk)
        return f"{AUDIO_BASE}/{audio_out_name[lk]}"

    ces = json.loads((WWW / "data/CommonEvents.json").read_text(encoding="utf-8-sig"))

    # Helper to extract ordered (speaker, en_text, anim_hint, se_name) stream from a CE
    def parse_ce(cid: int, target_rig: str, valid_anims: set, default_anim: str, fixed_speaker: str = None):
        ce = ces[cid]
        if not ce:
            return [], None
        cur_spk = fixed_speaker or "Narrator"
        cur_anim = default_anim
        pending_se = None
        bgm_name = None
        items = []  # (anim, speaker, text, se_name)
        for cmd in ce.get("list") or []:
            cd = cmd["code"]
            p = cmd.get("parameters") or []
            if cd == 117 and p:
                callee = p[0]
                if callee == 39:
                    cur_spk = "Sakyuuba"
                elif callee == 40:
                    cur_spk = "Me"
                elif callee == 41:
                    cur_spk = "Peggy"
            elif cd == 241 and p and isinstance(p[0], dict) and p[0].get("name"):
                bgm_name = p[0]["name"]
            elif cd == 250 and p and isinstance(p[0], dict) and p[0].get("name"):
                se_n = p[0]["name"]
                if not re.match(r"^(Cursor|Decision|Cancel|Buzzer|Equip|Item|Save|Load|z0|z14|z15|z19|z_confirm)", se_n, re.I):
                    pending_se = se_n
            elif cd == 356 and p:
                s = str(p[0])
                if s.startswith("C_SPINE PLAY "):
                    parts = s.split()
                    if len(parts) >= 4 and parts[2] == target_rig and parts[3] in valid_anims:
                        cur_anim = parts[3]
                elif s.startswith("C_POP_MSG Say "):
                    key = s[14:].strip()
                    txt = en_text.get(key, "")
                    if txt:
                        sp, clean_t = split_speaker(txt, cur_spk)
                        items.append((cur_anim, sp, clean_t, pending_se))
                        pending_se = None
            elif cd == 401 and p:
                for key in re.findall(r"\\say\[([^\]]+)\]", str(p[0])):
                    txt = en_text.get(key.strip(), "")
                    if txt:
                        sp, clean_t = split_speaker(txt, cur_spk)
                        items.append((cur_anim, sp, clean_t, pending_se))
                        pending_se = None
        return items, bgm_name

    def group_phases(items, rig_anims: dict, fallback_voices: dict, bgm_url: str):
        """Group consecutive items sharing the same anim into phases, adding ambient voices when unvoiced."""
        phases = []
        voice_cursor = defaultdict(int)
        for anim, sp, txt, se_n in items:
            if anim not in rig_anims:
                continue
            v_url = want_audio(se_n) if se_n else None
            if not v_url and sp in ("Sakyuuba", "Peggy"):
                pool = fallback_voices.get(anim) or fallback_voices.get("_default") or []
                if pool:
                    pick = pool[voice_cursor[anim] % len(pool)]
                    voice_cursor[anim] += 1
                    v_url = want_audio(pick)
            if not phases or phases[-1]["anim"] != anim:
                phases.append({"anim": anim, "label": anim, "speed": 1.0, "lines": []})
            phases[-1]["lines"].append({"speaker": sp, "text": txt, "voice": v_url, "seconds": 0.0})
        return phases

    def label_for_phase(anim: str, idx: int, total: int):
        if anim == "idle1": return "Foreplay"
        if anim == "idle2": return "Slow"
        if anim == "idle2_2": return "Slow Alt"
        if anim == "idle3": return "Fast"
        if anim == "idle3_2": return "Fast Alt"
        if anim == "idle4": return "Climax"
        if anim == "idle5": return "Afterglow"
        if anim == "daiji1": return "Tease"
        if anim == "sx1": return "Rub Slow"
        if anim == "sx2": return "Rub Fast"
        if anim == "sx3": return "Fingering"
        if anim == "sxdaiji2": return "Ready"
        if anim == "sxdaji2sj": return "Edge"
        if anim == "sxsj": return "Tease Climax"
        if anim == "xx1": return "Penetration Slow"
        if anim == "xx2": return "Penetration Fast"
        if anim == "xxgc": return "Climax Surge"
        if anim == "xxsj": return "Creampie"
        if anim == "xxsjdaiji3": return "Afterglow"
        return anim.replace("_", " ").title()

    # Fallback H voice pools (authentic game moan clips from CE#250..254)
    H_POOL = {
        "idle1": ["H01_4", "H02_1", "H02_2", "H02_3", "H02_4"],
        "idle2": ["H01_5", "H03_1", "H03_2", "H05_1"],
        "idle2_2": ["H03_3", "H03_4", "H05_2"],
        "idle3": ["H01_3", "H04_1", "H04_2", "H05_3"],
        "idle3_2": ["H04_3", "H04_4", "H04_5"],
        "idle4": ["jizz6", "jizz2", "jizz3"],
        "idle5": ["H06_1", "H06_2", "H06_3"],
        "daiji1": ["sex-soft01", "H01_4", "H02_1"],
        "sx1": ["H02_2", "H02_3", "H01_5"],
        "sx2": ["H03_1", "H03_2", "H03_3"],
        "sx3": ["H03_4", "H03_5", "H04_1"],
        "xx1": ["H01_5", "H03_1", "H05_1"],
        "xx2": ["H01_3", "H04_1", "H04_2", "H05_3"],
        "xxgc": ["H04_3", "H04_4", "H04_5"],
        "xxsj": ["jizz6", "jizz4", "jizz5"],
        "xxsjdaiji3": ["H06_1", "H06_2", "H06_3"],
        "_default": ["H02_1", "H02_2", "H03_1", "H04_1"],
    }
    BJ_POOL = dict(H_POOL)
    BJ_POOL["idle2"] = [n for n in ("sex-bj01", "sex-bj02", "sex-bj03", "sex-bj04") if n.lower() in audio_src] or H_POOL["idle2"]
    BJ_POOL["idle3"] = [n for n in ("sex-bj-big", "sex-bj-big2", "sex-bj03", "sex-bj04") if n.lower() in audio_src] or H_POOL["idle3"]
    BJ_POOL["idle3_2"] = BJ_POOL["idle3"]

    # === 1. Build 8 voiced ctScene HCG timelines ===
    print("\n=== [1/4] Building 8 ctScene HCG timelines ===")
    scenes = {}
    scene_specs = [
        ("mmdp_hr", [216, 219], "sex", H_POOL, "idle1", "Sakyuuba"),
        ("dnmm_rj", [225], "sex", H_POOL, "idle1", "Sakyuuba"),
        ("dnmm_kj", [227, 303], "sex", BJ_POOL, "idle1", "Sakyuuba"),
        ("mmzj", [273], "sex", H_POOL, "idle1", "Sakyuuba"),
        ("mmydf", [274], "sex", H_POOL, "idle1", "Sakyuuba"),
        ("mm_wlf", [275], "sex", H_POOL, "idle1", "Sakyuuba"),
        ("bijini", [276], "sex", H_POOL, "idle1", "Sakyuuba"),
    ]
    for rig, ce_ids, default_bgm, vpool, start_anim, def_spk in scene_specs:
        rig_anims, _ = inspect_rig(rig)
        valid = set(rig_anims.keys())
        all_items = []
        picked_bgm = default_bgm
        for cid in ce_ids:
            spk_hint = "Peggy" if (rig == "mmdp_hr" and cid == 219) else def_spk
            items, bgm_n = parse_ce(cid, rig, valid, start_anim, fixed_speaker=spk_hint)
            all_items.extend(items)
            if bgm_n and bgm_n.lower() in audio_src:
                picked_bgm = bgm_n
        # If CE never played middle/climax anims on target rig (e.g. mm_wlf CE#275), distribute across idle1..idle5 smoothly
        distinct_anims = {it[0] for it in all_items}
        if len(distinct_anims) <= 2 and len(all_items) >= 8:
            progression = [a for a in ("idle1", "idle2", "idle3", "idle4", "idle5") if a in valid]
            if len(progression) >= 3:
                n = len(all_items)
                all_items = [
                    (progression[min(len(progression) - 1, int(i * len(progression) / n))], sp, txt, se_n)
                    for i, (_, sp, txt, se_n) in enumerate(all_items)
                ]
        bgm_url = want_audio(picked_bgm)
        phases = group_phases(all_items, rig_anims, vpool, bgm_url)
        # Rename phase labels cleanly & deduplicate duplicate labels
        lc = defaultdict(int)
        for idx, p in enumerate(phases):
            p["label"] = label_for_phase(p["anim"], idx, len(phases))
            lc[p["label"]] += 1
        seen_l = defaultdict(int)
        for p in phases:
            if lc[p["label"]] > 1:
                seen_l[p["label"]] += 1
                p["label"] = f"{p['label']} ({seen_l[p['label']]})"
        scenes[f"succubusboss/{rig}"] = {
            "altLang": None,
            "censor": False,
            "bgm": bgm_url,
            "touch": [],
            "phases": phases,
            "audio": {
                "tracks": [{"label": f"BGM — {picked_bgm}", "url": bgm_url, "category": "bgm"}] if bgm_url else [],
            },
        }
        print(f"  {rig:10s}: phases={len(phases):2d} lines={sum(len(p['lines']) for p in phases):2d} bgm={bgm_url}")

    # Build mmxx chronological Bed Free-H progression
    mmxx_anims, _ = inspect_rig("mmxx")
    mmxx_valid = set(mmxx_anims.keys())
    mmxx_raw = []
    for cid in (31, 81, 82, 83, 253, 200):
        its, _ = parse_ce(cid, "mmxx", mmxx_valid, "daiji1", fixed_speaker="Sakyuuba")
        mmxx_raw.extend(its)
    mmxx_bgm = want_audio("OST5_MagicofSex")
    # Bucket lines cleanly across the full animation progression
    mmxx_order = ["daiji1", "sx1", "sx2", "sx3", "sxdaiji2", "xx1", "xx2", "xxgc", "xxsj", "xxsjdaiji3"]
    mmxx_order = [a for a in mmxx_order if a in mmxx_valid]
    mmxx_buckets = {a: [] for a in mmxx_order}
    for anim, sp, txt, se_n in mmxx_raw:
        if anim in mmxx_buckets and len(mmxx_buckets[anim]) < 6:
            mmxx_buckets[anim].append((anim, sp, txt, se_n))
    # Fill any empty bucket from sexadd* / sex* lines in text.csv
    extra_keys = sorted(k for k in en_text if re.match(r"^sexadd\d+$", k) and en_text[k])
    ek_idx = 0
    for a in mmxx_order:
        while len(mmxx_buckets[a]) < 2 and ek_idx < len(extra_keys):
            txt = en_text[extra_keys[ek_idx]]
            ek_idx += 1
            sp, clean_t = split_speaker(txt, "Sakyuuba")
            mmxx_buckets[a].append((a, sp, clean_t, None))
    mmxx_items = [it for a in mmxx_order for it in mmxx_buckets[a]]
    mmxx_phases = group_phases(mmxx_items, mmxx_anims, H_POOL, mmxx_bgm)
    for idx, p in enumerate(mmxx_phases):
        p["label"] = label_for_phase(p["anim"], idx, len(mmxx_phases))
    scenes["succubusboss/mmxx"] = {
        "altLang": None,
        "censor": False,
        "bgm": mmxx_bgm,
        "touch": [],
        "phases": mmxx_phases,
        "audio": {
            "tracks": [{"label": "BGM — OST5_MagicofSex", "url": mmxx_bgm, "category": "bgm"}] if mmxx_bgm else [],
        },
    }
    print(f"  {'mmxx':10s}: phases={len(mmxx_phases):2d} lines={sum(len(p['lines']) for p in mmxx_phases):2d} bgm={mmxx_bgm}")

    # === 2. Build interactive dnmm portrait (mtMode kind="front", autoOverlay=false) ===
    print("\n=== [2/4] Building interactive dnmm portrait ===")
    dnmm_anims, dnmm_skins = inspect_rig("dnmm")
    poses = [
        {"id": an, "label": DNMM_POSE_LABELS.get(an, an.replace("_", " ").title()), "anim": an}
        for an in sorted(dnmm_anims.keys())
    ]
    voice_cands = sorted(
        orig for lk, (orig, _) in audio_src.items()
        if re.match(r"^(chat01_|touch01_|kiss01_|morning0|girl-(?!mayday))", orig, re.I)
    )
    dnmm_voices = [want_audio(v) for v in voice_cands[:16] if want_audio(v)]
    dnmm_bgm = want_audio("bgm01")
    interactive = {
        "succubusboss/dnmm": {
            "kind": "front",
            "autoOverlay": False,
            "speaker": "Sakyuuba",
            "idleAnim": "idle",
            "poses": poses,
            "expressions": [],
            "skins": [s for s in ["01", "02", "03", "04", "05", "06", "07"] if s in dnmm_skins],
            "voices": dnmm_voices,
            "bgm": dnmm_bgm,
        }
    }
    print(f"  dnmm: poses={len(poses)} skins={len(interactive['succubusboss/dnmm']['skins'])} voices={len(dnmm_voices)} bgm={dnmm_bgm}")

    # === 3. Decrypt OGG & encode referenced MP3s ===
    print(f"\n=== [3/4] Encoding {len(needed_audio)} referenced audio clips -> {AUDIO_DIR} ===")
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    dur_map = {}  # url -> seconds
    to_encode = []
    for lk in sorted(needed_audio):
        orig, src_p = audio_src[lk]
        out_p = AUDIO_DIR / audio_out_name[lk]
        url = f"{AUDIO_BASE}/{audio_out_name[lk]}"
        if not args.force and out_p.exists() and out_p.stat().st_size > 0:
            dur_map[url] = probe_duration(out_p)
        else:
            to_encode.append((url, decrypt_rpgm(src_p, key_bytes), out_p))

    print(f"  Encoding {len(to_encode)} new MP3s ({len(needed_audio) - len(to_encode)} cached)...")
    if to_encode:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(encode_mp3, ob, op): u for u, ob, op in to_encode}
            done = 0
            for f in as_completed(futs):
                dur_map[futs[f]] = f.result()
                done += 1
                if done % 25 == 0 or done == len(to_encode):
                    print(f"    {done}/{len(to_encode)} done")

    # Fill exact line & phase durations inside scenes
    for mid, sc in scenes.items():
        for p in sc["phases"]:
            tot = 0.0
            for ln in p["lines"]:
                d = dur_map.get(ln["voice"], 0.0) if ln["voice"] else 0.0
                if d <= 0.0:
                    d = round(max(2.0, min(7.5, len(ln["text"]) * 0.055 + 1.2)), 2)
                ln["seconds"] = round(d, 2)
                tot += ln["seconds"]
            p["seconds"] = round(max(2.0, tot), 2)

    mp3s = list(AUDIO_DIR.glob("*.mp3"))
    print(f"  Audio dir: {len(mp3s)} MP3s, {sum(p.stat().st_size for p in mp3s):,} B")

    # === 4. Build names & family JSONs ===
    print("\n=== [4/4] Writing names, family, scenes, interactive JSONs ===")
    names = {}
    for rig, (disp, char_name, rtype, def_skin, def_anim) in RIG_META.items():
        rec = {
            "name": disp,
            "character": char_name,
            "type": rtype,
            "source": "Daily Life with My Succubus Boss (Final)",
        }
        if def_skin:
            rec["defaultSkin"] = def_skin
        if def_anim:
            rec["defaultAnim"] = def_anim
        names[rig] = rec

    families = {
        "families": [
            {
                "root": "succubusboss/dnmm",
                "members": [
                    {"id": "succubusboss/dnmm", "label": "Portrait"},
                    {"id": "succubusboss/dnmmcj", "label": "Story CG"},
                    {"id": "succubusboss/mmxx", "label": "Bed Free-H"},
                    {"id": "succubusboss/mmdp_hr", "label": "Office Doggy"},
                    {"id": "succubusboss/dm", "label": "X-Ray (Vaginal)"},
                    {"id": "succubusboss/dnmm_kj", "label": "Morning BJ"},
                    {"id": "succubusboss/kouxue", "label": "X-Ray (Oral)"},
                    {"id": "succubusboss/dnmm_rj", "label": "Bath Paizuri"},
                    {"id": "succubusboss/bijini", "label": "Swimsuit"},
                    {"id": "succubusboss/mm_wlf", "label": "Evening Dress"},
                    {"id": "succubusboss/mmydf", "label": "Yoga/Fitness"},
                    {"id": "succubusboss/mmzj", "label": "Maid Footjob"},
                    {"id": "succubusboss/220905", "label": "Bonus Hot Spring"},
                ],
            }
        ]
    }

    assert_no_cjk(scenes, "scenes")
    assert_no_cjk(interactive, "interactive")
    assert_no_cjk(names, "names")
    assert_no_cjk(families, "families")

    OUT_SCENES.write_text(json.dumps(scenes, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    OUT_INTER.write_text(json.dumps(interactive, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    OUT_NAMES.write_text(json.dumps(names, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    OUT_FAMILY.write_text(json.dumps(families, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote scenes ({len(scenes)}), interactive ({len(interactive)}), names ({len(names)}), family (1) — 0 CJK verified!")


if __name__ == "__main__":
    main()
