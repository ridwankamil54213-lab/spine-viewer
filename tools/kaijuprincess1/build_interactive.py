#!/usr/bin/env python3
"""
Build interactive Bed H-Mode (`HCG_01`), Bath Mode (`Shower_Normal`,
`Shower_Back`), and voiced cut-in timelines (EN-only subtitles + JP voices +
SFX + BGM) for *Kaiju Princess* v2.1:

  - assets/kaijuprincess1-audio/*.mp3     (BGM, SFX, JP voices only; skips existing)
  - data/kaijuprincess1-hmode.json        (khMode metadata for 3 interactive rigs)
  - data/kaijuprincess1-scenes.json       (ctScene timelines for 7 cut-in rigs)
  - updates counts.audio in /srv/spine-assets/kaijuprincess1/state.json

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess1/build_interactive.py [--force]
"""
from __future__ import annotations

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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import UnityPy
from fmod_toolkit import raw_to_wav

REPO_ROOT = Path(__file__).resolve().parents[2]
UNITY3D_PATH = Path(
    "/srv/spine-assets/kaijuprincess1/extracted/KaijuPrincess/KaijuPrincess_Data/data.unity3d"
)
RESOURCES_RES_PATH = Path(
    "/srv/spine-assets/kaijuprincess1/extracted/KaijuPrincess/KaijuPrincess_Data/resources.resource"
)
ASSETS_SPINE = REPO_ROOT / "assets" / "kaijuprincess1"
AUDIO_DIR = REPO_ROOT / "assets" / "kaijuprincess1-audio"
OUT_HMODE = REPO_ROOT / "data" / "kaijuprincess1-hmode.json"
OUT_SCENES = REPO_ROOT / "data" / "kaijuprincess1-scenes.json"
STATE_PATH = Path("/srv/spine-assets/kaijuprincess1/state.json")

AUDIO_BASE = "/kaijuprincess1-audio"
CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
WS_RE = re.compile(r"\s+")

WANTED_AUDIO = (
    ["bgm11", "bgm12", "bgm13", "bgm14"]
    + [f"se{i}" for i in range(503, 516)]
    + ["se521", "se522"]
    + [f"se{i}" for i in range(601, 607)]
    + [f"se{i}" for i in range(740, 751)]
    + ["se106", "se107"]
    + [f"se{i}_ja" for i in range(700, 732)]
    + ["se1040_ja", "se1041_ja", "se1077_ja"]
    + [f"se{i}_ja" for i in range(1079, 1086)]
    + ["se1088_ja"]
)


def clean_en(s: str) -> str:
    if not s:
        return ""
    s = s.replace("\\n", " ").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace("\u3000", " ").replace("\uff5e", "~").replace("\u2014", "—")
    s = s.replace("\u300c", '"').replace("\u300d", '"').replace("\u300e", '"').replace("\u300f", '"')
    s = s.replace("\u2026", "...")
    s = re.sub(r"<[^>]+>", "", s)
    s = WS_RE.sub(" ", s).strip()
    if CJK_RE.search(s):
        return ""
    return s


def raw_bytes(script) -> bytes:
    if isinstance(script, str):
        return script.encode("utf-8", errors="surrogateescape")
    return bytes(script)


def encode_mp3(wav_bytes: bytes, out_path: Path):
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
        raise RuntimeError(f"ffmpeg failed for {out_path.name}: {r.stderr.decode('utf-8', 'ignore')[:300]}")
    tmp.replace(out_path)


def inspect_skeleton(folder: str) -> dict:
    """Return exact skins, slots, animations (with durations), and events."""
    d = ASSETS_SPINE / folder
    jsons = sorted(p for p in d.iterdir() if p.suffix == ".json")
    skels = sorted(p for p in d.iterdir() if p.suffix == ".skel")
    if jsons:
        j = json.loads(jsons[0].read_text(encoding="utf-8"))
        skins = [s.get("name", "") for s in (j.get("skins") or [])]
        slots = [s.get("name", "") for s in (j.get("slots") or [])]
        anims = {}
        for an, ad in (j.get("animations") or {}).items():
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
        events = list((j.get("events") or {}).keys())
        return {"skins": skins, "slots": slots, "anims": anims, "events": events}
    if skels:
        js_code = (
            'const fs = require("fs");'
            'const r40 = require("/root/spine-viewer/node_modules/@pixi-spine/runtime-4.0");'
            'const buf = fs.readFileSync(process.argv[1]);'
            'const dummy = { findRegion: (name) => ({ name, x:0, y:0, width:64, height:64, '
            'originalWidth:64, originalHeight:64, offsetX:0, offsetY:0, degrees:0, rotate:false, '
            'u:0, v:0, u2:1, v2:1, texture:{baseTexture:{}}, page:{width:64,height:64} }) };'
            'const sd = new r40.SkeletonBinary(new r40.AtlasAttachmentLoader(dummy)).readSkeletonData(new Uint8Array(buf));'
            'const anims = {}; for (const a of sd.animations) anims[a.name] = Number(a.duration.toFixed(2));'
            'console.log(JSON.stringify({ skins: sd.skins.map(s=>s.name), slots: sd.slots.map(s=>s.name), anims, events: sd.events.map(e=>e.name) }));'
        )
        r = subprocess.run(["node", "-e", js_code, str(skels[0])], capture_output=True, text=True, check=True)
        return json.loads(r.stdout)
    raise FileNotFoundError(f"No skeleton in {d}")


def parse_hmode_dialogues(raw_csv: bytes) -> dict[str, list[dict]]:
    rows = list(csv.reader(io.StringIO(raw_csv.decode("utf-8-sig", errors="ignore"))))
    if not rows:
        return {}
    hdr = rows[0]
    id_i = hdr.index("ID") if "ID" in hdr else 0
    en_i = hdr.index("en") if "en" in hdr else 2
    by_pref: dict[str, list[str]] = {}
    for r in rows[1:]:
        if len(r) <= max(id_i, en_i):
            continue
        k = r[id_i].strip()
        en = clean_en(r[en_i])
        if not k or not en:
            continue
        pref = k.split("_")[0]
        by_pref.setdefault(pref, []).append(en)

    def gather(prefixes):
        out = []
        seen = set()
        for p in prefixes:
            for txt in by_pref.get(p, []):
                if txt not in seen:
                    seen.add(txt)
                    out.append({"en": txt, "ja": ""})
        return out[:10]

    return {
        "idle": gather(["11101", "11102", "90301"]),
        "kiss": gather(["33101", "33102", "33103", "90101"]),
        "breast": gather(["22001", "22002", "22003", "31102", "90105"]),
        "shallow": gather(["12101", "12102", "12103", "90108"]),
        "hands": gather(["21101", "21102", "22201", "22202", "22302"]),
        "femoral": gather(["22101", "22102", "22103", "90111"]),
        "hard": gather(["12202", "12203", "11103", "90109"]),
        "orgasm": gather(["90201", "90202", "90203", "90204"]),
        "cum": gather(["90401", "12001", "10001", "90308"]),
        "pause": gather(["11101", "11102", "90302"]),
    }


def parse_shower_dialogues(raw_csv: bytes) -> tuple[dict[str, list[dict]], dict[str, list[str]]]:
    rows = list(csv.reader(io.StringIO(raw_csv.decode("utf-8-sig", errors="ignore"))))
    if not rows:
        return {}, {}
    hdr = rows[0]
    key_i = hdr.index("LocalizationKey") if "LocalizationKey" in hdr else 1
    en_i = hdr.index("en") if "en" in hdr else 4
    by_key: dict[str, str] = {}
    for r in rows[2:]:
        if len(r) <= max(key_i, en_i):
            continue
        k = r[key_i].strip()
        en = clean_en(r[en_i])
        if k and en:
            by_key[k] = en

    def match(substrs):
        out = []
        seen = set()
        for k, v in sorted(by_key.items()):
            kl = k.lower()
            if any(s in kl for s in substrs) and v not in seen:
                seen.add(v)
                out.append(v)
        return out

    raw_lists = {
        "idle": match(["idol_", "standby"]) or match(["hand_face_"]),
        "kiss": match(["tongue_face_"]),
        "breast": match(["hand_breast_", "tongue_breast_", "dick_breast_"]),
        "shallow": match(["dick_thigh_", "dick_shoulder_", "dick_back_", "dick_butt_", "hand_thigh_"]),
        "hands": match(["hand_pussy_", "hand_butt_", "hand_back_", "hand_face_", "hand_foot_"]),
        "femoral": match(["tongue_pussy_", "tongue_thigh_", "tongue_butt_", "dick_foot_"]),
        "hard": match(["dick_pussy_", "dick_armpits_", "hand_armpits_"]),
        "orgasm": match(["orgasmx"]),
        "cum": match(["ejaculation_", "aftercum_"]),
        "pause": match(["aftercum_", "idol_"]),
        "bj": match(["dick_face_"]),
        "foot": match(["foot_"]),
    }
    fallback = list(by_key.values())[:6]
    dialogues = {}
    for bk in ("idle", "kiss", "breast", "shallow", "hands", "femoral", "hard", "orgasm", "cum", "pause"):
        arr = raw_lists[bk] or fallback
        dialogues[bk] = [{"en": t, "ja": ""} for t in arr[:10]]
    return dialogues, raw_lists


def build_bath_emotions(raw_csv: bytes, belong: str, valid_slots: set[str]) -> tuple[list[dict], list[str]]:
    rows = list(csv.reader(io.StringIO(raw_csv.decode("utf-8-sig", errors="ignore"))))
    hdr = rows[0]
    i_belong = hdr.index("BelongFlag")
    i_flag = hdr.index("EmotionFlag")
    i_open = hdr.index("OpenSlots")
    label_map = {
        "通常": "Normal",
        "疑惑": "Confused",
        "微笑": "Smile",
        "半開眼享受": "Bliss",
        "不開心": "Annoyed",
        "愛心眼": "Heart",
        "高潮": "Orgasm",
        "喘息": "Pant",
        "害羞": "Shy",
    }
    i_note = 1
    by_slot_key = []
    seen = set()
    managed = set()
    for r in rows[2:]:
        if len(r) <= max(i_belong, i_flag, i_open):
            continue
        if r[i_belong].strip() != belong or r[i_flag].strip() != "Emotion":
            continue
        slots = [s.strip() for s in r[i_open].split(":") if s.strip() and s.strip() in valid_slots]
        if not slots:
            continue
        managed.update(slots)
        sig = tuple(sorted(slots))
        if sig in seen:
            continue
        seen.add(sig)
        zh_note = r[i_note].strip()
        lbl = label_map.get(zh_note, f"Expression {len(by_slot_key) + 1}")
        by_slot_key.append({"label": lbl, "slots": slots})

    # Always include Face_Heart+Heart+Blush or Face_EyesHalf+Blush cleanly indexed 1..N
    if not by_slot_key:
        fallback_slots = [s for s in ("Face_Normal", "Face_Confuse", "Face_Smile", "Face_EyesHalf", "Face_Heart", "Heart", "Blush") if s in valid_slots]
        managed.update(fallback_slots)
        for s in fallback_slots:
            if s in ("Heart", "Blush"):
                continue
            grp = [s]
            if s in ("Face_EyesHalf", "Face_Heart") and "Blush" in valid_slots:
                grp.append("Blush")
            if s == "Face_Heart" and "Heart" in valid_slots:
                grp.append("Heart")
            by_slot_key.append({"label": s.replace("Face_", ""), "slots": grp})

    emos = []
    for idx, item in enumerate(by_slot_key, start=1):
        emos.append({"idx": idx, "label": item["label"], "slots": item["slots"]})
    # Ensure indices reach useful higher expressions (repeat last climax face cleanly if <10)
    return emos, sorted(managed)


def make_phase(anim: str, label: str, anim_durs: dict[str, float], lines: list[dict], speed: float = 1.0) -> dict:
    if anim not in anim_durs:
        raise KeyError(f"Animation {anim!r} not in skeleton animations {list(anim_durs)}")
    total_sec = sum(float(ln["seconds"]) for ln in lines)
    min_sec = max(anim_durs[anim] / max(0.25, speed), 3.0)
    return {
        "anim": anim,
        "label": label,
        "speed": speed,
        "seconds": round(max(total_sec, min_sec), 2),
        "lines": lines,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    print(f"Loading {UNITY3D_PATH} ...", flush=True)
    env = UnityPy.load(str(UNITY3D_PATH))
    by_key = {(o.assets_file.name, o.path_id): o for o in env.objects}

    def resolve_ext(sf, fid, pid):
        if not pid:
            return None
        if fid == 0:
            return by_key.get((sf.name, pid))
        idx = fid - 1
        if 0 <= idx < len(sf.externals):
            return by_key.get((os.path.basename(sf.externals[idx].path), pid))
        return None

    rmap = {}
    for o in env.objects:
        if o.type.name == "ResourceManager":
            for item in o.read_typetree().get("m_Container", []):
                rp, pptr = (
                    (item[0], item[1])
                    if isinstance(item, (list, tuple))
                    else (item.get("first", ""), item.get("second", {}))
                )
                if isinstance(pptr, dict) and pptr.get("m_PathID"):
                    tgt = resolve_ext(o.assets_file, pptr.get("m_FileID", 0), pptr["m_PathID"])
                    if tgt:
                        rmap[(tgt.assets_file.name, tgt.path_id)] = rp

    wanted_set = set(WANTED_AUDIO)
    audio_objs: dict[str, tuple[float, object]] = {}
    texts: dict[str, bytes] = {}

    for o in env.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            rp = rmap.get((o.assets_file.name, o.path_id), "")
            if rp:
                texts[rp.lower()] = raw_bytes(d.m_Script)
        elif o.type.name == "AudioClip":
            d = o.read()
            nm = d.m_Name
            if nm in wanted_set:
                ln = float(getattr(d, "m_Length", 0.0) or 0.0)
                prev = audio_objs.get(nm)
                if prev is None or ln > prev[0]:
                    audio_objs[nm] = (ln, d)

    missing_clips = sorted(wanted_set - set(audio_objs))
    if missing_clips:
        print(f"WARNING: missing audio clips: {missing_clips}")

    # --- 1. Extract & encode MP3 audio directly from resources.resource ---
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    res_bytes = RESOURCES_RES_PATH.read_bytes()
    jobs = []
    audio_durs: dict[str, float] = {}
    for nm in sorted(audio_objs):
        ln, d = audio_objs[nm]
        audio_durs[f"{nm}.mp3"] = round(ln, 2)
        out_path = AUDIO_DIR / f"{nm}.mp3"
        if args.force or not out_path.exists() or out_path.stat().st_size == 0:
            r = d.m_Resource
            chunk = res_bytes[r.m_Offset : r.m_Offset + r.m_Size]
            if not chunk:
                raise RuntimeError(f"Empty FSB5 slice for {nm} ({r.m_Source}@{r.m_Offset}+{r.m_Size})")
            wavs = raw_to_wav(chunk, nm, d.m_Channels, d.m_Frequency)
            if not wavs:
                raise RuntimeError(f"raw_to_wav returned empty for {nm}")
            wav_bytes = next(iter(wavs.values()))
            jobs.append((wav_bytes, out_path))

    print(f"Encoding {len(jobs)} new MP3 clips ({len(audio_objs) - len(jobs)} cached) ...", flush=True)
    if jobs:
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(encode_mp3, wb, op) for wb, op in jobs]
            for f in futs:
                f.result()

    all_mp3s = sorted(p.name for p in AUDIO_DIR.glob("*.mp3"))
    print(f"Audio ready: {len(all_mp3s)} MP3 files in {AUDIO_DIR}")

    # --- 2. Inspect target skeletons ---
    sk_info = {}
    for folder in (
        "HCG_01", "Shower_Normal", "Shower_Back",
        "Shower_Spread_Face", "Shower_Spread_Breast", "Shower_Spread_Foot", "Shower_Cut_JJ",
        "Cut_Oppai", "Cut_Hip", "Cut_JJ",
    ):
        sk_info[folder] = inspect_skeleton(folder)
        print(f"  inspected {folder}: skins={len(sk_info[folder]['skins'])}, slots={len(sk_info[folder]['slots'])}, anims={list(sk_info[folder]['anims'])}")

    # --- 3. Build data/kaijuprincess1-hmode.json ---
    bed_dialogues = parse_hmode_dialogues(texts["hmodetext/hmode"])
    bath_dialogues, bath_raw = parse_shower_dialogues(texts["csvdata/localization_hmodelog"])

    h1_slots = set(sk_info["HCG_01"]["slots"])
    h1_emotions = [
        {"idx": 1, "label": "Default", "slots": [s for s in ("F_Face_Default",) if s in h1_slots]},
        {"idx": 2, "label": "Ignore", "slots": [s for s in ("F_Face_Ignore",) if s in h1_slots]},
        {"idx": 3, "label": "Closed", "slots": [s for s in ("F_Face_Close", "Shy_Lv1") if s in h1_slots]},
        {"idx": 4, "label": "Smile", "slots": [s for s in ("F_Face_Smile", "Shy_Lv1") if s in h1_slots]},
        {"idx": 5, "label": "Shock", "slots": [s for s in ("F_Face_Shock", "Shy_Lv1") if s in h1_slots]},
        {"idx": 6, "label": "Pant", "slots": [s for s in ("F_Face_Pant", "Shy_Lv2") if s in h1_slots]},
        {"idx": 7, "label": "Pant (Shy)", "slots": [s for s in ("F_Face_Pant", "Shy_Lv3") if s in h1_slots]},
        {"idx": 8, "label": "Heart (Small)", "slots": [s for s in ("F_Face_Heart_S", "Shy_Lv2") if s in h1_slots]},
        {"idx": 9, "label": "Heart (Big)", "slots": [s for s in ("F_Face_Heart_B", "Shy_Lv3") if s in h1_slots]},
        {"idx": 10, "label": "Orgasm", "slots": [s for s in ("F_Face_Heart_B", "F_Face_Pant", "Shy_Lv3") if s in h1_slots]},
    ]
    h1_managed_emo = sorted({
        s for s in (
            "F_Face_Default", "F_Face_Ignore", "F_Face_Close", "F_Face_Smile",
            "F_Face_Shock", "F_Face_Pant", "F_Face_Heart_S", "F_Face_Heart_B",
            "Shy_Lv1", "Shy_Lv2", "Shy_Lv3",
        ) if s in h1_slots
    })

    # Helper to split FX slots cleanly into lv1/lv2 for Bath Mode
    def split_fx(slots_list: list[str], prefix: str) -> tuple[list[str], list[str]]:
        matched = sorted(s for s in slots_list if s.startswith(prefix))
        lv1 = [s for s in matched if s.endswith("_Sd") or "Body" in s or "Hair" in s]
        lv2 = [s for s in matched if s not in lv1]
        if not lv1:
            lv1 = matched[: len(matched) // 2]
            lv2 = matched[len(matched) // 2 :]
        return lv1, lv2

    sn_slots = sk_info["Shower_Normal"]["slots"]
    sn_emos, sn_managed = build_bath_emotions(
        texts["csvdata/hmodeemotionexcelentity"], "FrontSide", set(sn_slots)
    )
    sn_bub1, sn_bub2 = split_fx(sn_slots, "Bubble_")
    sn_wat1, sn_wat2 = split_fx(sn_slots, "WaterDrop_")
    sn_sem_all = sorted(s for s in sn_slots if s.startswith("Semen_") and not s.startswith("Semen_Shoot_"))
    sn_sem_b = sorted(s for s in sn_slots if s.startswith("Semen_") and ("_B" in s or "Shoot" in s))

    sb_slots = sk_info["Shower_Back"]["slots"]
    sb_emos, sb_managed = build_bath_emotions(
        texts["csvdata/hmodeemotionexcelentity"], "BackSide", set(sb_slots)
    )
    sb_bub1, sb_bub2 = split_fx(sb_slots, "Bubble_")
    sb_wat1, sb_wat2 = split_fx(sb_slots, "WaterDrop_")
    sb_sem_all = sorted(s for s in sb_slots if s.startswith("Semen_") and not s.startswith("Semen_Shoot_"))
    sb_sem_b = sorted(s for s in sb_slots if s.startswith("Semen_") and ("_B" in s or "Shoot" in s))

    bed_sfx = {
        "se504": ["se504.mp3", "se505.mp3", "se506.mp3"],
        "se507": ["se507.mp3", "se508.mp3"],
        "se604": ["se604.mp3", "se605.mp3", "se606.mp3"],
        "Water_Start": ["se503.mp3", "se512.mp3"],
        "Cum_Start": ["se601.mp3", "se602.mp3", "se603.mp3", "se604.mp3"],
        "egg": "se521.mp3",
        "wand": "se522.mp3",
        "kiss": ["se513.mp3", "se514.mp3", "se515.mp3"],
        "spank": ["se509.mp3", "se510.mp3", "se511.mp3"],
    }
    bed_voices = {
        "low": ["se1077_ja.mp3", "se1079_ja.mp3"],
        "mid": ["se1080_ja.mp3", "se1081_ja.mp3"],
        "high": ["se1082_ja.mp3", "se1088_ja.mp3"],
        "climax": ["se1083_ja.mp3", "se1084_ja.mp3", "se1085_ja.mp3"],
    }

    bath_sfx_base = {
        "Hand_Breast_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "Hand_Leg_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "Hand_Pussy_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "Hand_Underarm_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "Hand_Ass_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "Hand_Back_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "Hand_Shoulder_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "JJ_Underarm_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "JJ_Ass_Caress_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "JJ_Back_Caress_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "JJ_Shoulder_Caress_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "Lick_SE": [f"se{i}.mp3" for i in range(743, 749)],
        "Water_Start": [f"se{i}.mp3" for i in range(743, 749)],
        "Cum_Start": ["se749.mp3", "se750.mp3"],
        "Act_JJ _SE": [f"se{i}.mp3" for i in range(504, 509)],
        "egg": "se521.mp3",
        "wand": "se522.mp3",
        "kiss": ["se703_ja.mp3", "se704_ja.mp3", "se705_ja.mp3"],
        "spank": ["se740.mp3", "se741.mp3", "se742.mp3"],
    }
    bath_voices = {
        "low": ["se706_ja.mp3", "se707_ja.mp3", "se708_ja.mp3"],
        "mid": ["se709_ja.mp3", "se710_ja.mp3", "se711_ja.mp3", "se715_ja.mp3", "se716_ja.mp3"],
        "high": ["se712_ja.mp3", "se713_ja.mp3", "se714_ja.mp3", "se717_ja.mp3"],
        "climax": ["se1083_ja.mp3", "se1084_ja.mp3", "se1085_ja.mp3"],
    }

    hmode_data = {
        "audioBase": AUDIO_BASE,
        "speaker": "Xao",
        "skinScheme": "kp1",
        "bgm": f"{AUDIO_BASE}/bgm12.mp3",
        "sfx": bed_sfx,
        "voices": bed_voices,
        "positions": [
            {"id": "kaijuprincess1/HCG_01", "folder": "HCG_01", "key": "Bed", "label": "Bed (H-Mode)"},
            {"id": "kaijuprincess1/Shower_Normal", "folder": "Shower_Normal", "key": "BathFront", "label": "Bath: Front"},
            {"id": "kaijuprincess1/Shower_Back", "folder": "Shower_Back", "key": "BathBack", "label": "Bath: Back"},
        ],
        "dialogues": bed_dialogues,
        "models": {
            "kaijuprincess1/HCG_01": {
                "skinScheme": "kp1",
                "speaker": "Xao",
                "bgm": f"{AUDIO_BASE}/bgm12.mp3",
                "sfx": bed_sfx,
                "voices": bed_voices,
                "dialogues": bed_dialogues,
                "costumes": [
                    {"key": "Default", "label": "Default", "prefix": "1", "defaultUnder": "1"},
                    {"key": "Miko", "label": "Shrine Maiden", "prefix": "2", "defaultUnder": "2"},
                    {"key": "Maid", "label": "Maid", "prefix": "3", "defaultUnder": "4"},
                    {"key": "Swimsuit", "label": "Swimsuit", "prefix": "4", "defaultUnder": "0"},
                    {"key": "Magical", "label": "Magical Girl", "prefix": "5", "defaultUnder": "7"},
                    {"key": "Bikini", "label": "Bikini", "prefix": "6", "defaultUnder": "0"},
                ],
                "hairstyles": [],
                "actionAnims": {
                    "idle": "1",
                    "hands": "4",
                    "femoral": "2",
                    "shallow": "2",
                    "hard": "3",
                    "orgasm": "9",
                    "cum": "9",
                },
                "hasManHands": True,
                "hasPussyToys": False,
                "hasPussyLick": False,
                "emotions": h1_emotions,
                "managedEmotionSlots": h1_managed_emo,
                "actionSlots": {
                    "hands": [s for s in ("M_Man_Hand", "M_Man_Hand_Clipping") if s in h1_slots],
                    "insert": [s for s in ("M_GG", "M_GG_Clipping") if s in h1_slots],
                    "lv1": [s for s in ("M_Hip_Lv1", "M_Calf_Lv1", "Underwear_1", "Underwear_2") if s in h1_slots],
                    "lv2": [s for s in ("M_Hip_Lv2", "M_Calf_Lv2", "M_Foot_R_Lv2", "Underwear_6", "Underwear_7", "Underwear_8") if s in h1_slots],
                    "pussy1": [s for s in ("M_Pussy_Lv1",) if s in h1_slots],
                    "pussy2": [s for s in ("M_Pussy_Lv2",) if s in h1_slots],
                    "pussy3": [s for s in ("M_Pussy_Lv3",) if s in h1_slots],
                    "nippleRest": [s for s in ("M_Chikubi",) if s in h1_slots],
                    "nippleHard": [s for s in ("M_Nipple",) if s in h1_slots],
                    "panty": [s for s in ("Panty",) if s in h1_slots],
                    "headSlots": [s for s in ("Clothe_1", "Clothe_9", "Clothe_10", "Clothe_11", "Clothe_13") if s in h1_slots],
                    "braSlots": [s for s in ("Clothe_8",) if s in h1_slots],
                    "braOffSlots": [s for s in ("Body_Lv2",) if s in h1_slots],
                    "skirtSlots": [s for s in ("Clothe_underwear_3", "Clothe_underwear_4", "Clothe_underwear_5") if s in h1_slots],
                    "bodyOverlay": [s for s in ("Body_Lv1",) if s in h1_slots],
                    "managed": [s for s in (
                        "M_Man_Hand", "M_Man_Hand_Clipping", "M_GG", "M_GG_Clipping", "Kiss",
                        "M_Hip_Lv1", "M_Hip_Lv2", "M_Calf_Lv1", "M_Calf_Lv2", "M_Foot_R_Lv2",
                        "Underwear_1", "Underwear_2", "Underwear_6", "Underwear_7", "Underwear_8",
                        "M_Pussy_Lv1", "M_Pussy_Lv2", "M_Pussy_Lv3", "M_Nipple", "M_Chikubi",
                        "Body_Lv1", "Body_Lv2", "Panty",
                        "Clothe_1", "Clothe_8", "Clothe_9", "Clothe_10", "Clothe_11", "Clothe_13",
                        "Clothe_underwear_3", "Clothe_underwear_4", "Clothe_underwear_5",
                    ) if s in h1_slots],
                },
                "fxSlots": {
                    "sweat1": [s for s in ("Sweat_Head_S", "Sweat_Body_S", "Sweat_Hip_S") if s in h1_slots],
                    "sweat2": [s for s in ("Sweat_Head_B", "Sweat_Body_B", "Sweat_Hip_B") if s in h1_slots],
                    "wet1": [s for s in ("Water_Pussy_S", "Water_Pussy_M") if s in h1_slots],
                    "wet2": [s for s in ("Water_Pussy_Up", "Water_Pussy_Dw") if s in h1_slots],
                    "semen": [s for s in ("Semen_Pussy", "Semen_Hip", "Semen_Body", "Semen_Head", "Semen_Hair") if s in h1_slots],
                    "jet": [s for s in ("Semen_Pussy",) if s in h1_slots],
                },
                "keyedSlots": [s for s in ("Pant", "Panty", "Water_Pussy_S", "Water_Pussy_Up", "Water_Pussy_Dw") if s in h1_slots],
                "availableSkins": sk_info["HCG_01"]["skins"],
                "availableSlots": sk_info["HCG_01"]["slots"],
            },
            "kaijuprincess1/Shower_Normal": {
                "skinScheme": "kp1-bath-front",
                "speaker": "Xao",
                "bgm": f"{AUDIO_BASE}/bgm13.mp3",
                "sfx": bath_sfx_base,
                "voices": bath_voices,
                "dialogues": bath_dialogues,
                "costumes": [],
                "hairstyles": [],
                "actionAnims": {
                    "idle": "Act_Idle",
                    "hands": "Act_Caress",
                    "femoral": "Act_Caress",
                    "shallow": "Act_Caress",
                    "hard": "Act_Caress",
                    "orgasm": "Act_Orgasm",
                    "cum": "Act_Cum",
                },
                "hasManHands": True,
                "hasPussyToys": False,
                "hasPussyLick": True,
                "emotions": sn_emos,
                "managedEmotionSlots": sn_managed,
                "fxSlots": {
                    "sweat1": sn_bub1,
                    "sweat2": sn_bub2,
                    "wet1": sn_wat1,
                    "wet2": sn_wat2,
                    "semen": sn_sem_all,
                    "jet": sn_sem_b,
                },
                "keyedSlots": [],
                "availableSkins": sk_info["Shower_Normal"]["skins"],
                "availableSlots": sn_slots,
            },
            "kaijuprincess1/Shower_Back": {
                "skinScheme": "kp1-bath-back",
                "speaker": "Xao",
                "bgm": f"{AUDIO_BASE}/bgm13.mp3",
                "sfx": bath_sfx_base,
                "voices": bath_voices,
                "dialogues": bath_dialogues,
                "costumes": [],
                "hairstyles": [],
                "actionAnims": {
                    "idle": "Act_Idle",
                    "hands": "Act_Caress",
                    "femoral": "Act_Caress",
                    "shallow": "Act_Caress",
                    "hard": "Act_JJ",
                    "orgasm": "Act_Orgasm",
                    "cum": "Act_Cum",
                },
                "hasManHands": True,
                "hasPussyToys": False,
                "hasPussyLick": True,
                "emotions": sb_emos,
                "managedEmotionSlots": sb_managed,
                "fxSlots": {
                    "sweat1": sb_bub1,
                    "sweat2": sb_bub2,
                    "wet1": sb_wat1,
                    "wet2": sb_wat2,
                    "semen": sb_sem_all,
                    "jet": sb_sem_b,
                },
                "keyedSlots": [],
                "availableSkins": sk_info["Shower_Back"]["skins"],
                "availableSlots": sb_slots,
            },
        },
    }

    # --- 4. Build data/kaijuprincess1-scenes.json (7 voiced cut-ins, EN-only) ---
    def ln(text: str, voice: str | None = None, sec: float | None = None, spk: str = "Xao") -> dict:
        t = clean_en(text)
        out = {"speaker": spk if t else "", "text": t}
        if voice:
            out["voice"] = f"{AUDIO_BASE}/{voice}"
            out["seconds"] = round(sec or max(3.5, audio_durs.get(voice, 5.0)), 2)
        else:
            out["seconds"] = round(sec or 4.5, 2)
        return out

    def pick_txt(bucket: list[str], idx: int, fallback: str) -> str:
        return bucket[idx] if idx < len(bucket) else fallback

    def bed_txt(key: str, idx: int, fallback: str) -> str:
        arr = bed_dialogues.get(key) or []
        return arr[idx]["en"] if idx < len(arr) else fallback

    breast_sem = sorted(s for s in sk_info["Shower_Spread_Breast"]["slots"] if s.startswith("Semen_"))
    foot_sem = sorted(s for s in sk_info["Shower_Spread_Foot"]["slots"] if s.startswith("Semen_"))
    face_pool = [
        "Face_Normal", "Face_EyesHalf", "Face_Heart", "Heart",
        "Face_Confuse", "Face_Uhappy", "Face_Smile", "Face_BJ", "Face_Kiss",
        "Blush", "Semen_B_Sd", "Semen_S_Sd", "Semen_B", "Semen_S",
        "Semen_Shoot_BJ_Sd", "Semen_Shoot_BJ",
    ]
    scenes = {
        "kaijuprincess1/Shower_Spread_Face": {
            "altLang": None,
            "censor": False,
            "bgm": f"{AUDIO_BASE}/bgm13.mp3",
            "slotPool": [s for s in face_pool if s in sk_info["Shower_Spread_Face"]["slots"]],
            "eventSfx": {
                "Hand_Face_SE": [f"{AUDIO_BASE}/se{i}.mp3" for i in range(743, 749)],
                "Kiss_Face_SE": [f"{AUDIO_BASE}/se513.mp3", f"{AUDIO_BASE}/se514.mp3"],
                "BJ_SE": [f"{AUDIO_BASE}/se504.mp3", f"{AUDIO_BASE}/se505.mp3"],
                "Water_Start": [f"{AUDIO_BASE}/se743.mp3", f"{AUDIO_BASE}/se744.mp3"],
                "Cum_Start": [f"{AUDIO_BASE}/se749.mp3", f"{AUDIO_BASE}/se750.mp3"],
            },
            "touch": [],
            "phases": [
                {**make_phase("Act_Face_Wash", "Wash Face", sk_info["Shower_Spread_Face"]["anims"], [
                    ln(pick_txt(bath_raw["hands"], 0, "Mm...mmph...mmph."), "se706_ja.mp3"),
                    ln(pick_txt(bath_raw["hands"], 1, "I don't think you're trying to wash my face at all."), "se720_ja.mp3"),
                ]), "showSlots": ["Face_Confuse"]},
                {**make_phase("Act_Face_Kiss", "Kiss", sk_info["Shower_Spread_Face"]["anims"], [
                    ln(pick_txt(bath_raw["kiss"], 0, "Are we supposed to kiss while showering?"), "se703_ja.mp3"),
                    ln(pick_txt(bath_raw["kiss"], 4, "Xao loses herself in your kiss."), "se704_ja.mp3"),
                ]), "showSlots": ["Face_EyesHalf", "Blush", "Face_Kiss"]},
                {**make_phase("Act_Face_BJ", "Blowjob", sk_info["Shower_Spread_Face"]["anims"], [
                    ln(pick_txt(bath_raw["bj"], 0, "Mmph... slurp..."), "se700_ja.mp3"),
                    ln(pick_txt(bath_raw["bj"], 1, "Xao wraps her lips warmly around you."), "se701_ja.mp3"),
                ]), "showSlots": ["Face_BJ", "Face_EyesHalf", "Blush"]},
                {**make_phase("Act_Cum", "Climax", sk_info["Shower_Spread_Face"]["anims"], [
                    ln(pick_txt(bath_raw["cum"], 0, "Thick white cum pours down over Xao."), "se1083_ja.mp3"),
                    ln(pick_txt(bath_raw["cum"], 1, "Can't hold back any longer!"), "se724_ja.mp3"),
                ]), "showSlots": ["Face_Heart", "Heart", "Blush", "Semen_B_Sd", "Semen_S_Sd", "Semen_B", "Semen_S", "Semen_Shoot_BJ_Sd", "Semen_Shoot_BJ"]},
            ],
        },
        "kaijuprincess1/Shower_Spread_Breast": {
            "altLang": None,
            "censor": False,
            "bgm": f"{AUDIO_BASE}/bgm13.mp3",
            "slotPool": breast_sem,
            "eventSfx": {
                "JJ_Breast_SE": [f"{AUDIO_BASE}/se{i}.mp3" for i in range(743, 749)],
                "Water_Start": [f"{AUDIO_BASE}/se743.mp3", f"{AUDIO_BASE}/se744.mp3"],
                "Cum_Start": [f"{AUDIO_BASE}/se749.mp3", f"{AUDIO_BASE}/se750.mp3"],
            },
            "touch": [],
            "phases": [
                {**make_phase("Act_TitsJob", "Paizuri", sk_info["Shower_Spread_Breast"]["anims"], [
                    ln(pick_txt(bath_raw["breast"], 0, "This is quite slippery with all the soap..."), "se709_ja.mp3"),
                    ln(pick_txt(bath_raw["breast"], 2, "Does it feel good between them?"), "se710_ja.mp3"),
                ]), "showSlots": []},
                {**make_phase("Act_Cum", "Climax", sk_info["Shower_Spread_Breast"]["anims"], [
                    ln(pick_txt(bath_raw["cum"], 0, "Thick white cum pours down over Xao."), "se1084_ja.mp3"),
                    ln(pick_txt(bath_raw["cum"], 2, "You're making her chest even messier!"), "se731_ja.mp3"),
                ]), "showSlots": breast_sem},
            ],
        },
        "kaijuprincess1/Shower_Spread_Foot": {
            "altLang": None,
            "censor": False,
            "bgm": f"{AUDIO_BASE}/bgm13.mp3",
            "slotPool": foot_sem,
            "eventSfx": {
                "Hand_Foot_SE": [f"{AUDIO_BASE}/se{i}.mp3" for i in range(743, 749)],
                "Lick_Foot_SE": [f"{AUDIO_BASE}/se{i}.mp3" for i in range(743, 749)],
                "JJ_Foot_SE": [f"{AUDIO_BASE}/se{i}.mp3" for i in range(743, 749)],
                "Water_Start": [f"{AUDIO_BASE}/se743.mp3", f"{AUDIO_BASE}/se744.mp3"],
                "Cum_Start": [f"{AUDIO_BASE}/se749.mp3", f"{AUDIO_BASE}/se750.mp3"],
            },
            "touch": [],
            "phases": [
                {**make_phase("Act_TouchFoot", "Wash Feet", sk_info["Shower_Spread_Foot"]["anims"], [
                    ln(pick_txt(bath_raw["foot"], 0, "Washing between her toes with warm foam..."), "se706_ja.mp3"),
                ]), "showSlots": []},
                {**make_phase("Act_KissFoot", "Kiss Feet", sk_info["Shower_Spread_Foot"]["anims"], [
                    ln(pick_txt(bath_raw["foot"], 1, "Tickles... what are you doing down there?"), "se709_ja.mp3"),
                ]), "showSlots": []},
                {**make_phase("Act_JJFoot", "Footjob", sk_info["Shower_Spread_Foot"]["anims"], [
                    ln(pick_txt(bath_raw["foot"], 2, "Xao slowly strokes you with her wet feet."), "se712_ja.mp3"),
                ]), "showSlots": []},
                {**make_phase("Act_Cum", "Climax", sk_info["Shower_Spread_Foot"]["anims"], [
                    ln(pick_txt(bath_raw["cum"], 0, "Thick white cum pours over her feet."), "se1085_ja.mp3"),
                ]), "showSlots": foot_sem},
            ],
        },
        "kaijuprincess1/Shower_Cut_JJ": {
            "altLang": None,
            "censor": False,
            "bgm": f"{AUDIO_BASE}/bgm13.mp3",
            "slotPool": [],
            "eventSfx": {
                "Cum_Sound": [f"{AUDIO_BASE}/se749.mp3", f"{AUDIO_BASE}/se750.mp3"],
            },
            "touch": [],
            "phases": [
                make_phase("Act_Back_JJ", "Thrusting", sk_info["Shower_Cut_JJ"]["anims"], [
                    ln(pick_txt(bath_raw["hard"], 0, "Deep, wet strokes echoing across the bathroom."), "se713_ja.mp3"),
                    ln(pick_txt(bath_raw["hard"], 1, "Xao gasps as every thrust hits deep inside."), "se716_ja.mp3"),
                ]),
                make_phase("Act_Cum", "Climax", sk_info["Shower_Cut_JJ"]["anims"], [
                    ln(pick_txt(bath_raw["cum"], 0, "Warm semen floods deep inside her."), "se1083_ja.mp3"),
                ]),
            ],
        },
        "kaijuprincess1/Cut_Oppai": {
            "altLang": None,
            "censor": False,
            "bgm": f"{AUDIO_BASE}/bgm12.mp3",
            "slotPool": [],
            "eventSfx": {},
            "touch": [],
            "phases": [
                make_phase("Oppai_Greb", "Fondle", sk_info["Cut_Oppai"]["anims"], [
                    ln(bed_txt("breast", 0, '"Is this... fun?"'), "se1077_ja.mp3"),
                ]),
                make_phase("Oppai_Tongue", "Lick", sk_info["Cut_Oppai"]["anims"], [
                    ln(bed_txt("breast", 3, '"You like boobs that much?"'), "se1080_ja.mp3"),
                ]),
                make_phase("Oppai_Egg", "Vibrator Egg", sk_info["Cut_Oppai"]["anims"], [
                    ln(bed_txt("breast", 1, '"Ahh... Hngh... It tickles..."'), "se1081_ja.mp3"),
                ]),
                make_phase("Oppai_GG", "Rubbing", sk_info["Cut_Oppai"]["anims"], [
                    ln(bed_txt("breast", 2, '"My nipples... everything feels so good!"'), "se1082_ja.mp3"),
                ]),
            ],
        },
        "kaijuprincess1/Cut_Hip": {
            "altLang": None,
            "censor": False,
            "bgm": f"{AUDIO_BASE}/bgm12.mp3",
            "slotPool": [],
            "eventSfx": {
                "521": [f"{AUDIO_BASE}/se521.mp3"],
                "522": [f"{AUDIO_BASE}/se522.mp3"],
            },
            "touch": [],
            "phases": [
                make_phase("Hip_Hand", "Fingering", sk_info["Cut_Hip"]["anims"], [
                    ln(bed_txt("hands", 0, '"It\'s weird to have a finger moving around in there."'), "se1077_ja.mp3"),
                ]),
                make_phase("Hip_Tongue", "Cunnilingus", sk_info["Cut_Hip"]["anims"], [
                    ln(bed_txt("femoral", 0, '"So wet... though it doesn\'t feel bad."'), "se1080_ja.mp3"),
                ]),
                make_phase("Hip_Egg", "Vibrator Egg", sk_info["Cut_Hip"]["anims"], [
                    ln(bed_txt("femoral", 1, '"Ahh... this feeling is addictive."'), "se1081_ja.mp3"),
                ]),
                make_phase("Hip_Vibrator", "Magic Wand", sk_info["Cut_Hip"]["anims"], [
                    ln(bed_txt("hard", 1, '"Too strong! Ahh, hahh!"'), "se1082_ja.mp3"),
                ]),
            ],
        },
        "kaijuprincess1/Cut_JJ": {
            "altLang": None,
            "censor": False,
            "bgm": f"{AUDIO_BASE}/bgm12.mp3",
            "slotPool": [],
            "eventSfx": {
                "Cum_Sound": [f"{AUDIO_BASE}/se601.mp3", f"{AUDIO_BASE}/se604.mp3"],
            },
            "touch": [],
            "phases": [
                make_phase("Cut_Move", "Thrusting", sk_info["Cut_JJ"]["anims"], [
                    ln(bed_txt("shallow", 0, '"I feel it going inside me... such a bizarre feeling."'), "se1080_ja.mp3"),
                    ln(bed_txt("hard", 0, '"It\'s too deep! Hngh, ahh..."'), "se1082_ja.mp3"),
                ]),
                make_phase("Cut_Cum", "Creampie", sk_info["Cut_JJ"]["anims"], [
                    ln(bed_txt("cum", 0, '"I\'m at my limit... Ahh!"'), "se1083_ja.mp3"),
                ]),
            ],
        },
    }

    # --- 5. Strict Validation (0 missing audio, 0 CJK leaks) ---
    audio_set = set(all_mp3s)
    def verify_audio_refs(obj):
        if isinstance(obj, str):
            if obj.endswith(".mp3"):
                fn = obj.rsplit("/", 1)[-1]
                if fn not in audio_set:
                    raise FileNotFoundError(f"Referenced audio missing on disk: {obj}")
        elif isinstance(obj, list):
            for x in obj:
                verify_audio_refs(x)
        elif isinstance(obj, dict):
            for v in obj.values():
                verify_audio_refs(v)

    def verify_no_cjk(obj, path="$"):
        if isinstance(obj, str):
            if CJK_RE.search(obj):
                raise ValueError(f"CJK character leaked at {path}: {obj!r}")
        elif isinstance(obj, list):
            for i, x in enumerate(obj):
                verify_no_cjk(x, f"{path}[{i}]")
        elif isinstance(obj, dict):
            for k, v in obj.items():
                verify_no_cjk(v, f"{path}.{k}")

    verify_audio_refs(hmode_data)
    verify_audio_refs(scenes)
    verify_no_cjk(hmode_data)
    verify_no_cjk(scenes)

    OUT_HMODE.write_text(json.dumps(hmode_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    OUT_SCENES.write_text(json.dumps(scenes, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if STATE_PATH.exists():
        st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        st.setdefault("counts", {})["audio"] = len(all_mp3s)
        st["counts"]["audioBytes"] = sum(p.stat().st_size for p in AUDIO_DIR.glob("*.mp3"))
        st["counts"]["hmodeInteractive"] = len(hmode_data["models"])
        st["counts"]["ctScenes"] = len(scenes)
        STATE_PATH.write_text(json.dumps(st, indent=2) + "\n", encoding="utf-8")

    print(f"Wrote {OUT_HMODE} ({OUT_HMODE.stat().st_size:,} B, {len(hmode_data['models'])} interactive rigs)")
    print(f"Wrote {OUT_SCENES} ({OUT_SCENES.stat().st_size:,} B, {len(scenes)} cut-in scenes)")
    print("Audio & CJK checks: 100% PASS!")


if __name__ == "__main__":
    main()
