#!/usr/bin/env python3
"""
Build interactive H-Mode audio and metadata for
*Kaiju Princess 2: Galactic Gourmet Quest*
(`kaijuprincess2/KPQ_HMode_Normal`, `KPQ_HMode_Cowgirl`, `KPQ_HMode_DoggyStyle`):

  - assets/kaijuprincess2-audio/*.mp3     (real SFX, JP voices, and bgm42)
  - data/kaijuprincess2-hmode.json        (costumes, emotions, fx slots, audio, dialogues)

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess2/build_hmode.py [--force]
"""
from __future__ import annotations

import sys

# Avoid UnityPyBoost SIGSEGV on Python 3.14 before importing UnityPy.
sys.modules["UnityPy.UnityPyBoost"] = None

import argparse
import csv
import io
import json
import re
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import UnityPy
from UnityPy.export import AudioClipConverter

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets" / "kaijuprincess2"
AUDIO_DIR = REPO_ROOT / "assets" / "kaijuprincess2-audio"
OUT_JSON = REPO_ROOT / "data" / "kaijuprincess2-hmode.json"
RESOURCES_ASSETS = Path("/srv/spine-assets/kaijuprincess2/resources.assets")
RESOURCES_BIN = Path(
    "/srv/spine-assets/kaijuprincess2/extracted/[Kimochi] RJ01497069/"
    "Kaiju Princess 2_Data/resources.resource"
)

POSITIONS = [
    {"id": "kaijuprincess2/KPQ_HMode_Normal", "folder": "KPQ_HMode_Normal", "key": "Normal", "label": "Missionary"},
    {"id": "kaijuprincess2/KPQ_HMode_Cowgirl", "folder": "KPQ_HMode_Cowgirl", "key": "Cowgirl", "label": "Cowgirl"},
    {"id": "kaijuprincess2/KPQ_HMode_DoggyStyle", "folder": "KPQ_HMode_DoggyStyle", "key": "DoggyStyle", "label": "Doggystyle"},
]

ACTION_ANIMS = {
    "idle": "Act_Idle",
    "hands": "Act_HandVagina",
    "femoral": "Act_Caress",
    "shallow": "Act_JJIdle",
    "hard": "Act_JJHard",
    "orgasm": "Act_Orgasm",
    "cum": "Act_Cum",
}

COSTUME_ORDER = [
    ("Kaiju", "Kaiju"),
    ("Nun", "Nun"),
    ("Devil", "Devil"),
    ("Wedding", "Wedding"),
    ("Swimwear", "Swimwear"),
    ("Magical", "Magical"),
]

EMO_LABELS = {
    1: "Smile",
    2: "Curious",
    3: "Shock",
    4: "Normal",
    5: "Enjoy",
    6: "Close 1",
    7: "Close 2",
    8: "Heart 1",
    9: "Heart 2",
    10: "Ahegao",
}

# Candidate AudioClips to extract for H-Mode
HMODE_AUDIO_CLIPS = (
    [f"se{i}" for i in range(70, 86)]
    + [f"se{i}" for i in range(91, 97)]
    + ["se100", "se107", "se261", "se267", "se268", "se504", "se505", "se506", "se507", "se508", "se509"]
    + [f"se{i}_ja" for i in range(901, 919)]
    + [f"se{i}_ja" for i in range(992, 998)]
    + ["se1001_ja", "se1011_ja", "se1012_ja"]
    + ["bgm42"]
)

DIALOGUE_PREFIXES = {
    "idle": ["Hands_Standby_"],
    "kiss": ["Tone_Mouth_"],
    "breast": ["Tone_Breast_", "Hands_Breast_"],
    "shallow": ["JJShallow_Vagina_"],
    "hands": ["Hands_Vagina_"],
    "femoral": ["JJ_Panty_", "Tone_Clitoris_"],
    "hard": ["JJHard_Vagina_"],
    "orgasm": ["11103_"],
    "cum": ["12001_"],
    "pause": ["11101_", "11102_"],
}

TAG_RE = re.compile(r"<[^>]+>")


def clean(s: str) -> str:
    s = TAG_RE.sub("", s or "")
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return re.sub(r"\s+", " ", s).strip()


def encode_mp3(wav_bytes: bytes, out_path: Path) -> None:
    tmp = out_path.with_suffix(".mp3.tmp")
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "wav", "-i", "pipe:0",
        "-c:a", "libmp3lame", "-q:a", "4",
        "-f", "mp3", str(tmp),
    ]
    r = subprocess.run(cmd, input=wav_bytes, capture_output=True, check=False)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed for {out_path.name}: {r.stderr.decode('utf-8', 'ignore')[:200]}")
    tmp.replace(out_path)


def extract_clips(audio_objs: dict[str, object], names: list[str], force: bool = False) -> tuple[int, int]:
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    todo = []
    for nm in sorted(set(names)):
        if nm not in audio_objs:
            continue
        dst = AUDIO_DIR / f"{nm}.mp3"
        if not force and dst.exists() and dst.stat().st_size > 100:
            continue
        todo.append((nm, audio_objs[nm], dst))

    if not todo:
        return 0, len(set(names) & set(audio_objs))

    def decode_one(item):
        nm, d, dst = item
        with open(RESOURCES_BIN, "rb") as rf:
            rf.seek(d.m_Resource.m_Offset)
            d.m_AudioData = rf.read(d.m_Resource.m_Size)
        samples = AudioClipConverter.extract_audioclip_samples(d)
        if not samples:
            raise RuntimeError(f"No decoded WAV samples for {nm}")
        wav = next(iter(samples.values()))
        encode_mp3(wav, dst)
        return nm

    # Decode FSB5 sequentially (fmod global state safety) or encode parallel
    wavs = []
    for nm, d, dst in todo:
        with open(RESOURCES_BIN, "rb") as rf:
            rf.seek(d.m_Resource.m_Offset)
            d.m_AudioData = rf.read(d.m_Resource.m_Size)
        samples = AudioClipConverter.extract_audioclip_samples(d)
        if not samples:
            raise RuntimeError(f"No decoded WAV samples for {nm}")
        wavs.append((next(iter(samples.values())), dst))

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(encode_mp3, w, dst) for w, dst in wavs]
        for fut in futs:
            fut.result()

    return len(todo), len(set(names) & set(audio_objs))


def build_costumes(avail_skins: set[str]) -> list[dict]:
    def first(*cands):
        for c in cands:
            if c in avail_skins:
                return c
        return ""

    costumes = []
    for key, label in COSTUME_ORDER:
        p = f"{key}/{key}"
        c = {
            "key": key,
            "label": label,
            "head": first(f"{p}_Head"),
            "cloth": first(f"{p}_Clothe", f"{p}_Clothe_Lv1"),
            "clothLv2": first(f"{p}_Clothe_Lv2"),
            "skirt": first(f"{p}_Skirt", f"{p}_Skirt_Lv1"),
            "skirtLv2": first(f"{p}_Skirt_Lv2"),
            "bra": first(f"{p}_Bra"),
            "braInside": first(f"{p}_Bra_Inside"),
            "pantyOn": first(f"{p}_Panty_ON", f"{p}_Panty_ON_Lv1"),
            "pantyOnInside": first(f"{p}_Panty_ON_Inside", f"{p}_Panty_ON_Inside_S"),
            "pantyOff": first(f"{p}_Panty_OFF", f"{p}_Panty_OFF_Lv1"),
            "pantyOffLv2": first(f"{p}_Panty_OFF_Lv2"),
            "pantyOffInside": first(f"{p}_Panty_OFF_Inside", f"{p}_Panty_OFF_Inside_S"),
            "stockingLv1": first(f"{p}_Stocking_Lv1", f"{p}_Stocking_2_Lv1"),
            "stockingLv2": first(f"{p}_Stocking_Lv2", f"{p}_Stocking_2_Lv2"),
        }
        if any(c[k] for k in ("head", "cloth", "skirt", "bra", "pantyOn", "stockingLv1")):
            costumes.append(c)
    return costumes


def build_hairstyles(avail_skins: set[str]) -> list[dict]:
    styles = []
    if any(s in avail_skins for s in ("HairStyle/Hair_B_Long", "HairStyle/Hair_Normal_F")):
        styles.append({
            "key": "Long",
            "label": "Long",
            "skins": [s for s in ("HairStyle/Hair_B_Long", "HairStyle/Hair_Normal_F") if s in avail_skins],
            "hatSkins": [s for s in ("HairStyle/Hair_B_Hat", "HairStyle/Hair_Hat_F") if s in avail_skins],
        })
    if any(s in avail_skins for s in ("HairStyle/Hair_B_Short", "HairStyle/Hair_H_Short")):
        styles.append({
            "key": "Short",
            "label": "Short",
            "skins": [s for s in ("HairStyle/Hair_B_Short", "HairStyle/Hair_H_Short", "HairStyle/Hair_Normal_F") if s in avail_skins],
            "hatSkins": [s for s in ("HairStyle/Hair_B_Hat", "HairStyle/Hair_Hat_F") if s in avail_skins],
        })
    return styles


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    print("Loading resources.assets...", flush=True)
    env = UnityPy.load(str(RESOURCES_ASSETS))
    texts: dict[str, str] = {}
    audio_objs: dict[str, object] = {}
    for o in env.objects:
        tn = o.type.name
        if tn == "TextAsset":
            d = o.read()
            raw = d.m_Script.encode("utf-8", "surrogateescape") if isinstance(d.m_Script, str) else bytes(d.m_Script)
            texts[d.m_Name] = raw.decode("utf-8-sig", "replace")
        elif tn == "AudioClip":
            d = o.read()
            if d.m_Name in HMODE_AUDIO_CLIPS:
                audio_objs[d.m_Name] = d

    extracted_cnt, avail_cnt = extract_clips(audio_objs, HMODE_AUDIO_CLIPS, force=args.force)
    print(f"Audio extracted: {extracted_cnt} new ({avail_cnt} available in resources.assets)", flush=True)

    present_mp3 = {p.stem for p in AUDIO_DIR.glob("*.mp3")}

    def pick_files(*names):
        return [f"{n}.mp3" for n in names if n in present_mp3]

    # Parse HModeEmotionExcelEntity
    erows = list(csv.reader(io.StringIO(texts["HModeEmotionExcelEntity"])))
    ehdr = erows[0]
    i_id = ehdr.index("EmotionID")
    i_note = ehdr.index("註解")
    i_bel = ehdr.index("BelongFlag")
    i_flg = ehdr.index("EmotionFlag")
    i_slots = ehdr.index("OpenSlots")

    emo_by_pos: dict[str, list[dict]] = defaultdict(list)
    fx_by_pos: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for r in erows[2:]:
        if len(r) <= max(i_id, i_bel, i_flg, i_slots):
            continue
        eid, note, bel, flg, slots_raw = r[i_id].strip(), r[i_note].strip(), r[i_bel].strip(), r[i_flg].strip(), r[i_slots].strip()
        if not bel or not slots_raw:
            continue
        slots = [s.strip() for s in slots_raw.split(":") if s.strip()]
        if flg == "Emotion":
            m = re.search(r"_(\d+)$", eid)
            if m:
                idx = int(m.group(1))
                emo_by_pos[bel].append({
                    "idx": idx,
                    "label": EMO_LABELS.get(idx, f"Emo {idx}"),
                    "slots": slots,
                })
        elif flg == "Special":
            if "汗液" in note:
                bucket = "sweat1" if any(k in note for k in ("臉", "身體", "一般胸")) else "sweat2"
                fx_by_pos[bel][bucket].extend(slots)
            elif "濕" in note or "液體" in note:
                bucket = "wet1" if any(k in note for k in ("小塊", "少", "手指")) else "wet2"
                fx_by_pos[bel][bucket].extend(slots)
            elif "精液" in note or "射精" in note:
                fx_by_pos[bel]["semen"].extend(slots)
        elif flg == "Cum":
            fx_by_pos[bel]["jet"].extend(slots)

    # Parse dialogues from Localization_HModeLog + hmode
    lrows = list(csv.reader(io.StringIO(texts["Localization_HModeLog"])))
    lhdr = lrows[0]
    lk_i, len_i, lja_i = lhdr.index("LocalizationKey"), lhdr.index("en"), lhdr.index("ja")
    log_entries = []
    for r in lrows[2:]:
        if len(r) > max(lk_i, len_i, lja_i) and r[lk_i].strip():
            log_entries.append((r[lk_i].strip(), clean(r[len_i]), clean(r[lja_i])))

    hrows = list(csv.reader(io.StringIO(texts["hmode"])))
    hhdr = hrows[0]
    hk_i, hen_i, hja_i = hhdr.index("ID"), hhdr.index("en"), hhdr.index("ja")
    for r in hrows[2:]:
        if len(r) > max(hk_i, hen_i, hja_i) and r[hk_i].strip():
            log_entries.append((r[hk_i].strip(), clean(r[hen_i]), clean(r[hja_i])))

    dialogues: dict[str, list[dict]] = {}
    for bucket, prefixes in DIALOGUE_PREFIXES.items():
        lines = []
        seen = set()
        for k, en, ja in log_entries:
            if any(k.startswith(p) for p in prefixes) and (en or ja) and en not in seen:
                seen.add(en)
                lines.append({"en": en, "ja": ja})
                if len(lines) >= 12:
                    break
        dialogues[bucket] = lines

    # Build per-model configs intersected with actual skeleton skins/slots
    models_cfg = {}
    for pos in POSITIONS:
        folder = pos["folder"]
        key = pos["key"]
        jpath = ASSETS_DIR / folder / f"{folder}.json"
        if not jpath.exists():
            raise RuntimeError(f"Missing skeleton JSON: {jpath}")
        skel = json.loads(jpath.read_text(encoding="utf-8"))
        avail_skins = sorted(s["name"] for s in skel.get("skins", []))
        avail_skin_set = set(avail_skins)
        avail_slots = sorted(s["name"] for s in skel.get("slots", []))
        avail_slot_set = set(avail_slots)

        emos = []
        managed = set()
        for em in sorted(emo_by_pos.get(key, []), key=lambda x: x["idx"]):
            valid_s = [s for s in em["slots"] if s in avail_slot_set]
            if valid_s:
                emos.append({"idx": em["idx"], "label": em["label"], "slots": valid_s})
                managed.update(valid_s)

        fx_out = {}
        raw_fx = fx_by_pos.get(key, {})
        for k in ("sweat1", "sweat2", "wet1", "wet2", "semen", "jet"):
            vals = sorted({s for s in raw_fx.get(k, []) if s in avail_slot_set})
            fx_out[k] = vals

        keyed_candidates = [s for s in avail_slots if any(t in s for t in ("Semen_Shoot_", "Water_Vagina", "Water_Ass", "Gasp"))]
        models_cfg[pos["id"]] = {
            "positionKey": key,
            "actionAnims": ACTION_ANIMS,
            "costumes": build_costumes(avail_skin_set),
            "hairstyles": build_hairstyles(avail_skin_set),
            "emotions": emos,
            "managedEmotionSlots": sorted(managed),
            "fxSlots": fx_out,
            "availableSkins": avail_skins,
            "availableSlots": avail_slots,
            "keyedSlots": sorted(set(keyed_candidates)),
            "hasPussyToys": ("Pussy/Pussy_Egg" in avail_skin_set or "Pussy/Pussy_Vibrator" in avail_skin_set),
            "hasPussyLick": ("Pussy/Pussy_Lick" in avail_skin_set),
        }

    sfx = {
        "JJNormal_Sound": pick_files("se70", "se71", "se72", "se73"),
        "se70": pick_files("se70", "se71", "se72", "se73"),
        "JJHard_Sound": pick_files("se74", "se75", "se76", "se78", "se79"),
        "se74": pick_files("se74", "se75", "se76", "se78", "se79"),
        "Hand_Ass_Sound": pick_files("se91", "se92", "se93"),
        "Sound_03": pick_files("se94", "se95", "se96"),
        "Water_Start": pick_files("se82", "se83"),
        "Cum_Start": pick_files("se82", "se83", "se84", "se85"),
        "Orgasm_Start": pick_files("se84", "se85"),
        "egg": (pick_files("se107") or [""])[0],
        "wand": (pick_files("se80") or [""])[0],
        "kiss": pick_files("se911_ja", "se912_ja", "se913_ja"),
        "spank": pick_files("se261", "se267", "se268"),
    }

    voices = {
        "low": pick_files("se910_ja", "se902_ja", "se992_ja", "se995_ja", "se901_ja"),
        "mid": pick_files("se903_ja", "se993_ja", "se996_ja", "se914_ja", "se915_ja"),
        "high": pick_files("se904_ja", "se994_ja", "se997_ja", "se916_ja", "se917_ja", "se918_ja"),
        "climax": pick_files("se905_ja", "se906_ja", "se907_ja", "se908_ja", "se909_ja"),
    }

    out = {
        "audioBase": "/kaijuprincess2-audio",
        "speaker": "Poochi Q",
        "skinScheme": "kp2",
        "bgm": "/kaijuprincess2-audio/bgm42.mp3" if "bgm42" in present_mp3 else None,
        "sfx": sfx,
        "voices": voices,
        "positions": POSITIONS,
        "dialogues": dialogues,
        "models": models_cfg,
    }
    OUT_JSON.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")

    # Sanity verify all referenced files exist
    missing = []
    if out["bgm"] and not (AUDIO_DIR / Path(out["bgm"]).name).exists():
        missing.append(out["bgm"])
    for pool in list(sfx.values()) + list(voices.values()):
        items = pool if isinstance(pool, list) else ([pool] if pool else [])
        for fn in items:
            if not (AUDIO_DIR / fn).exists():
                missing.append(fn)
    print(f"Wrote {OUT_JSON}: {len(models_cfg)} models, dialogues={sum(len(v) for v in dialogues.values())} lines, voices={ {k: len(v) for k, v in voices.items()} }, missing_audio={len(missing)}")
    if missing:
        print("MISSING AUDIO:", missing)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
