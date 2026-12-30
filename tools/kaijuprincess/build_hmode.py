#!/usr/bin/env python3
"""
Build interactive H-Mode assets and metadata for
*The Arrogant Kaiju Princess and The Detective Servant*
(`kaijuprincess/H1_Daigneux`, `H2_Daigneux`, `H3_Daigneux`):

  - assets/kaijuprincess-audio/*.mp3     (43 real SFX, moan voices, and bgm28)
  - data/kaijuprincess-hmode.json        (costumes, emotions, fx slots, audio, dialogues)

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess/build_hmode.py [--force]
"""

import sys

# Avoid UnityPyBoost SIGSEGV on Python 3.14 before importing UnityPy.
sys.modules["UnityPy.UnityPyBoost"] = None

import argparse
import csv
import io
import json
import os
import re
import subprocess
from pathlib import Path

import UnityPy

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets" / "kaijuprincess"
AUDIO_DIR = REPO_ROOT / "assets" / "kaijuprincess-audio"
OUT_JSON = REPO_ROOT / "data" / "kaijuprincess-hmode.json"
DEFAULT_SOURCE = (
    "/srv/spine-assets/kaijuprincess/extracted/"
    "[Kimochi] The Arrogant Kaiju Princess and The Detective Servant/"
    "The Detective Servant_Data"
)

AUDIO_CLIPS = (
    [f"se{i}" for i in range(201, 205)] +
    [f"se{i}" for i in range(211, 217)] +
    [f"se{i}" for i in range(221, 225)] +
    ["se231", "se232"] +
    [f"se{i}" for i in range(261, 266)] +
    [f"se{i}" for i in range(291, 301)] +
    ["se801", "se802", "se803", "se807", "se808", "se809",
     "se814", "se815", "se816", "se821", "se822", "bgm28"]
)

POSITIONS = [
    {"id": "kaijuprincess/H1_Daigneux", "folder": "H1_Daigneux", "key": "Cowgirl", "label": "Cowgirl"},
    {"id": "kaijuprincess/H2_Daigneux", "folder": "H2_Daigneux", "key": "Normal", "label": "Missionary"},
    {"id": "kaijuprincess/H3_Daigneux", "folder": "H3_Daigneux", "key": "DoggyStyle", "label": "Doggystyle"},
]

COSTUME_ORDER = [
    ("Kaiju", "Kaiju"),
    ("Ninja", "Ninja"),
    ("Army", "Army"),
    ("Elf", "Elf"),
    ("Cheongsam", "Cheongsam"),
    ("Orc", "Orc"),
    ("Succubus", "Succubus"),
]

HAIRSTYLES = [
    ("B", "Long", "Hair/Hairstyle_B"),
    ("P", "Ponytail", "Hair/Hairstyle_P"),
    ("T", "Twintails", "Hair/Hairstyle_T"),
]

# Emotion labels (from HModeEmotionExcelEntity Chinese annotations, translated cleanly)
EMO_LABELS = {
    1: "Cool",
    2: "Cold",
    3: "Shock",
    4: "Smile",
    5: "Bliss",
    6: "Pant",
    7: "Gasp",
    8: "Heart 1",
    9: "Heart 2",
    10: "Ahegao",
    11: "Smug",
}

DIALOGUE_GROUPS = {
    "idle": ["LHands_Stanby_1", "LHands_Stanby_11", "LHands_Stanby_21"],
    "kiss": ["Tone_Mouth_1", "Tone_Mouth_11", "Tone_Mouth_21"],
    "breast": ["Tone_Lbreast_1", "Tone_Lbreast_11", "Tone_Lbreast_21"],
    "shallow": ["JJ_VaginaShallow_1", "JJ_VaginaShallow_11", "JJ_VaginaShallow_21"],
    "hands": ["LHands_Vagina_1", "LHands_Vagina_11", "LHands_Vagina_21"],
    "femoral": ["JJ_Clitoris_1", "JJ_Clitoris_11", "JJ_Clitoris_21"],
    "hard": ["JJ_VaginaHard_1", "JJ_VaginaHard_11", "JJ_VaginaHard_21"],
    "orgasm": ["11103_1", "11103_2", "12001_1"],
    "cum": ["12001_1", "12001_2", "11103_2"],
    "pause": ["11101_1", "11102_1", "11103_1"],
}


def encode_mp3(wav_bytes: bytes, out_path: Path):
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "wav", "-i", "pipe:0",
        "-c:a", "libmp3lame", "-q:a", "4",
        str(out_path),
    ]
    r = subprocess.run(cmd, input=wav_bytes, capture_output=True, check=False)
    if r.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg failed for {out_path.name}: {r.stderr.decode('utf-8', 'ignore')[:300]}")


def load_text_csv(texts: dict, name: str):
    raw = texts.get(name, "")
    if not raw:
        return []
    return list(csv.reader(io.StringIO(raw)))


def build_dialogues(loc_rows: list, main_rows: list):
    """Pull real EN/JA lines from HModeLocalizeTempExcelEntity."""
    loc = {}
    if loc_rows:
        hdr = loc_rows[0]
        idx_id = hdr.index("ID") if "ID" in hdr else 0
        idx_en = hdr.index("en") if "en" in hdr else 2
        idx_ja = hdr.index("ja") if "ja" in hdr else 3
        for r in loc_rows[2:]:
            if len(r) <= max(idx_id, idx_en):
                continue
            key = r[idx_id].strip()
            if not key:
                continue
            en = r[idx_en].strip() if idx_en < len(r) else ""
            ja = r[idx_ja].strip() if idx_ja < len(r) else ""
            if en or ja:
                loc[key] = {"en": en, "ja": ja}

    # Build map from HModeMain ActionID prefixes -> loc keys
    action_logs = {}
    if main_rows:
        hdr = main_rows[0]
        if "ActionID" in hdr and "LogList" in hdr:
            ia = hdr.index("ActionID")
            il = hdr.index("LogList")
            for r in main_rows[2:]:
                if len(r) <= max(ia, il):
                    continue
                aid = r[ia].strip()
                ll = r[il].strip()
                if not aid or not ll:
                    continue
                keys = []
                for grp in ll.split(";"):
                    for item in grp.split(":"):
                        item = item.strip()
                        if item:
                            keys.append(item)
                if keys:
                    action_logs[aid] = keys

    def pick_lines(candidates):
        out = []
        seen = set()
        for k in candidates:
            if k in loc and k not in seen:
                seen.add(k)
                out.append(loc[k])
        return out

    # Match real keys from HModeLocalizeTempExcelEntity + action LogLists
    all_loc_keys = sorted(loc.keys())
    def find_by_action(substrs):
        cands = []
        for aid, ks in action_logs.items():
            if any(s.lower() in aid.lower() for s in substrs):
                cands.extend(ks)
        return pick_lines(cands)

    def find_by_prefix(prefixes):
        return pick_lines([k for k in all_loc_keys if any(k.startswith(p) for p in prefixes)])

    dialogues = {
        "idle": find_by_prefix(["11101_", "11102_"]) or find_by_action(["Standby"]),
        "kiss": find_by_action(["Tone_Mouth"]) or find_by_prefix(["13001_", "13002_"]),
        "breast": find_by_action(["Lbreast", "Rbreast"]) or find_by_prefix(["14001_", "14002_"]),
        "shallow": find_by_action(["VaginaShallow"]) or find_by_prefix(["15001_", "11102_"]),
        "hands": find_by_action(["Hands_Vagina"]) or find_by_prefix(["16001_", "11102_"]),
        "femoral": find_by_action(["Clitoris"]) or find_by_prefix(["17001_", "11102_"]),
        "hard": find_by_action(["VaginaHard"]) or find_by_prefix(["11103_"]),
        "orgasm": find_by_prefix(["11103_", "12001_"]),
        "cum": find_by_prefix(["12001_", "12002_", "10001_"]),
        "pause": find_by_prefix(["11101_", "11102_", "11103_"]),
    }

    # Ensure every bucket has clean compact lines (at most 10 each)
    fallback_lines = [loc[k] for k in all_loc_keys if k.startswith(("1110", "1200"))][:8]
    for bk, arr in list(dialogues.items()):
        # Deduplicate by en text and cap
        dedup = []
        seen_en = set()
        for item in arr:
            if not item.get("en") or item["en"] in seen_en:
                continue
            seen_en.add(item["en"])
            dedup.append(item)
        if not dedup:
            dedup = fallback_lines
        dialogues[bk] = dedup[:10]

    return dialogues


def voice_tier_from_sound_ids(sound_str: str):
    if not sound_str:
        return None
    if any(x in sound_str for x in ("814", "815", "816")):
        return "high"
    if any(x in sound_str for x in ("807", "808", "809")):
        return "mid"
    if any(x in sound_str for x in ("801", "802", "803")):
        return "low"
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=DEFAULT_SOURCE)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    res_path = Path(args.source) / "resources.assets"
    print(f"Loading {res_path} ...", flush=True)
    env = UnityPy.load(str(res_path))

    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    wanted_set = set(AUDIO_CLIPS)
    extracted_audio = {}
    texts = {}

    for o in env.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            if d.m_Name in ("HModeMainExcelEntity", "HModeSkinExcelEntity", "HModeEmotionExcelEntity",
                            "HModeSoundExcelEntity", "HModeLocalizeTempExcelEntity"):
                raw = d.m_Script
                raw = raw.encode("utf-8", "surrogateescape") if isinstance(raw, str) else bytes(raw)
                texts[d.m_Name] = raw.decode("utf-8", "ignore")
        elif o.type.name == "AudioClip":
            d = o.read()
            name = d.m_Name
            if name not in wanted_set or name in extracted_audio:
                continue
            out_mp3 = AUDIO_DIR / f"{name}.mp3"
            if out_mp3.exists() and out_mp3.stat().st_size > 0 and not args.force:
                extracted_audio[name] = out_mp3.stat().st_size
                continue
            samples = d.samples
            if not samples:
                raise RuntimeError(f"AudioClip {name} returned empty samples")
            wav_bytes = next(iter(samples.values()))
            encode_mp3(wav_bytes, out_mp3)
            extracted_audio[name] = out_mp3.stat().st_size
            print(f"  AUDIO {out_mp3.name:12s} {extracted_audio[name]:8d}B", flush=True)

    missing_audio = [w for w in AUDIO_CLIPS if w not in extracted_audio]
    if missing_audio:
        raise RuntimeError(f"Missing AudioClips: {missing_audio}")
    total_audio_mb = sum(extracted_audio.values()) / (1024 * 1024)
    print(f"Extracted/verified {len(extracted_audio)}/{len(AUDIO_CLIPS)} MP3s ({total_audio_mb:.2f} MiB)", flush=True)

    # Parse CSV tables
    emo_rows = load_text_csv(texts, "HModeEmotionExcelEntity")
    main_rows = load_text_csv(texts, "HModeMainExcelEntity")
    loc_rows = load_text_csv(texts, "HModeLocalizeTempExcelEntity")
    dialogues = build_dialogues(loc_rows, main_rows)
    print("Dialogue counts:", {k: len(v) for k, v in dialogues.items()}, flush=True)

    # Build per-model verified config from actual extracted Spine JSONs
    models_cfg = {}
    for pos in POSITIONS:
        folder = pos["folder"]
        pos_key = pos["key"]
        jp = ASSETS_DIR / folder / f"{folder}.json"
        j = json.loads(jp.read_text(encoding="utf-8"))
        avail_skins = sorted({s["name"] for s in (j.get("skins") or []) if s.get("name")})
        avail_skin_set = set(avail_skins)
        avail_slots = [s["name"] for s in (j.get("slots") or []) if s.get("name")]
        avail_slot_set = set(avail_slots)

        def pick_skin(name):
            return name if name in avail_skin_set else None

        # Costumes verified against actual skeleton skins
        costumes = []
        for ckey, clabel in COSTUME_ORDER:
            entry = {
                "key": ckey,
                "label": clabel,
                "head": pick_skin(f"{ckey}/{ckey}_Head"),
                "cloth": pick_skin(f"{ckey}/{ckey}_Cloth"),
                "skirt": pick_skin(f"{ckey}/{ckey}_Skirt"),
                "bra": pick_skin(f"{ckey}/{ckey}_Bra"),
                "pantsu1": pick_skin(f"{ckey}/{ckey}_Pantsu_Lv1"),
                "pantsu2": pick_skin(f"{ckey}/{ckey}_Pantsu_Lv2"),
                "stocking": pick_skin(f"{ckey}/{ckey}_Stocking"),
            }
            if any(entry[k] for k in ("head", "cloth", "skirt", "bra", "pantsu1", "pantsu2", "stocking")):
                costumes.append(entry)

        hairstyles = [
            {"key": hk, "label": hl, "skin": hs}
            for hk, hl, hs in HAIRSTYLES
            if hs in avail_skin_set
        ]

        # Emotions 1..11 from HModeEmotionExcelEntity
        emotions = []
        emo_slot_union = set()
        if emo_rows:
            hdr = emo_rows[0]
            def col(r, cname):
                if cname not in hdr:
                    return ""
                idx = hdr.index(cname)
                return r[idx].strip() if idx < len(r) else ""
            for r in emo_rows[2:]:
                if not any(r):
                    continue
                eid = col(r, "EmotionID")
                belong = col(r, "BelongFlag")
                eflag = col(r, "EmotionFlag")
                if belong != pos_key or eflag != "Emotion":
                    continue
                m = re.match(rf"^Emo_{re.escape(pos_key)}_(\d+)$", eid)
                if not m:
                    continue
                idx = int(m.group(1))
                if not (1 <= idx <= 11):
                    continue
                raw_slots = [s.strip() for s in col(r, "OpenSlots").split(":") if s.strip()]
                slots = [s for s in raw_slots if s in avail_slot_set]
                emo_slot_union.update(slots)
                lv_min = col(r, "Condi_ClickPlaceLevelOver")
                emotions.append({
                    "idx": idx,
                    "id": eid,
                    "label": EMO_LABELS.get(idx, f"Emo {idx}"),
                    "climax": col(r, "Condi_HasBeenClimax").upper() == "TRUE",
                    "level": int(lv_min) if re.match(r"^-?\d+$", lv_min) else 0,
                    "slots": slots,
                    "voiceTier": voice_tier_from_sound_ids(col(r, "SoundIDs")),
                })
        emotions.sort(key=lambda e: e["idx"])

        # Add ALL face/eye/brow/mouth/blush/pant slots on skeleton to managedEmotionSlots
        for s in avail_slots:
            if re.match(r"^(Face_\d+|Eyes_\d+|Eyes_Heart|Brows_\d+|Mouth_\d+|Blush_\d+|Pant)$", s):
                emo_slot_union.add(s)

        def flt(lst):
            return [s for s in lst if s in avail_slot_set]

        fx_slots = {
            "sweat1": flt(["Head_Sweat_Lv1"]),
            "sweat2": flt(["Head_Sweat_Lv2", "Sweat_UpArm", "Sweat_Thigh", "Sweat_Body"]),
            "wet1": flt(["Pussy_Water_Lv1", "GG_Water_Lv1"]),
            "wet2": flt(["Pussy_Water_Lv2", "GG_Water_Lv2"]),
            "semen": flt(["Pussy_Semen", "Pussy_Semen_Lv2", "Head_Semen", "Man_Semen"]),
            "jet": flt(["GG_Jet"]),
        }

        models_cfg[pos["id"]] = {
            "positionKey": pos_key,
            "label": pos["label"],
            "availableSkins": avail_skins,
            "availableSlots": avail_slots,
            "costumes": costumes,
            "hairstyles": hairstyles,
            "emotions": emotions,
            "managedEmotionSlots": sorted(emo_slot_union),
            "fxSlots": fx_slots,
            "hasPussyLick": "Pussy/Pussy_Lick" in avail_skin_set,
            "hasPussyToys": ("Pussy/Pussy_Egg_L" in avail_skin_set or "Pussy/Pussy_Stick_L" in avail_skin_set),
            "hasPussyLv": "Pussy/Pussy_Lv1" in avail_skin_set,
            "hasOppaiCupShadow": "Oppai/Oppai_Cup_Shadow" in avail_skin_set,
            "hasOppaiShadow": "Oppai/Oppai_Shadow" in avail_skin_set,
            "hasManHands": ("Man/Man_Hand_Insert_L" in avail_skin_set or "Man/Man_Hand_Insert_R" in avail_skin_set),
            "hasGGJetSkin": "Man/GG_Jet" in avail_skin_set,
        }
        print(f"  MODEL {pos['id']}: costumes={len(costumes)} hair={len(hairstyles)} emotions={len(emotions)} managedEmoSlots={len(emo_slot_union)}", flush=True)

    payload = {
        "audioBase": "/kaijuprincess-audio",
        "bgm": "/kaijuprincess-audio/bgm28.mp3",
        "sfx": {
            "Sound_01": [f"se{i}.mp3" for i in range(201, 205)],
            "Sound_02": [f"se{i}.mp3" for i in range(211, 217)],
            "Sound_03": [f"se{i}.mp3" for i in range(221, 225)],
            "egg": "se231.mp3",
            "wand": "se232.mp3",
            "spank": [f"se{i}.mp3" for i in range(261, 266)],
            "kiss": [f"se{i}.mp3" for i in range(291, 301)],
        },
        "voices": {
            "low": ["se801.mp3", "se802.mp3", "se803.mp3"],
            "mid": ["se807.mp3", "se808.mp3", "se809.mp3"],
            "high": ["se814.mp3", "se815.mp3", "se816.mp3"],
            "climax": ["se821.mp3", "se822.mp3"],
        },
        "positions": [
            {"id": p["id"], "key": p["key"], "label": p["label"]}
            for p in POSITIONS
        ],
        "dialogues": dialogues,
        "models": models_cfg,
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"Wrote {OUT_JSON} ({OUT_JSON.stat().st_size}B)", flush=True)


if __name__ == "__main__":
    main()
