#!/usr/bin/env python3
"""
Build in-game voiced HCG scene timelines (EN/JA dialogue + JP voice + SFX + BGM
+ dynamic skins/slots) for all 13 HCG models in
*Kaiju Princess 2: Galactic Gourmet Quest*.

Outputs:
  - assets/kaijuprincess2-audio/*.mp3   (voice, SFX, BGM; skips existing)
  - data/kaijuprincess2-scenes.json     (Spine Stage ctScene schema)

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess2/build_hcg_scenes.py [--force]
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
import wave
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import UnityPy
from UnityPy.export import AudioClipConverter

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets" / "kaijuprincess2"
AUDIO_DIR = REPO_ROOT / "assets" / "kaijuprincess2-audio"
OUT_JSON = REPO_ROOT / "data" / "kaijuprincess2-scenes.json"
RESOURCES_ASSETS = Path("/srv/spine-assets/kaijuprincess2/resources.assets")
RESOURCES_BIN = Path(
    "/srv/spine-assets/kaijuprincess2/extracted/[Kimochi] RJ01497069/"
    "Kaiju Princess 2_Data/resources.resource"
)
AUDIO_BASE = "/kaijuprincess2-audio"

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")

# (folder_id, spine_id, dma_list, fallback_bgm)
TARGETS = [
    ("Type-V_HCG_1", 301, ["dma10001"], "bgm42"),
    ("Neko_HCG", 302, ["dma10002"], "bgm44"),
    ("Aki-1_HCG_Spine", 303, ["dma10003"], "bgm43"),
    ("TypeV-HCG2", 304, ["dma10004"], "bgm42"),
    ("Georgy_spine", 305, ["dma10005"], "bgm44"),
    ("Aki-2_HCG", 306, ["dma10006"], "bgm43"),
    ("TypeV-HCG3", 307, ["dma10007"], "bgm42"),
    ("KPQ_HCG_Nun", 311, ["dma05011", "dma05012"], "bgm39"),
    ("HCG_Demon_Spine", 321, ["dma05021", "dma05022"], "bgm45"),
    ("HCG_Wedding", 331, ["dma05031", "dma05032"], "bgm55"),
    ("HCG_Swimsuit_Spine", 341, ["dma05041", "dma05042"], "bgm45"),
    ("HCG_Magical", 351, ["dma05051", "dma05052"], "bgm39"),
    ("KPQ_HCG_Blowjob", 391, ["dma05091", "dma05092", "dma05093"], "bgm45"),
]


def clean_text(s: str) -> str:
    s = TAG_RE.sub("", s or "")
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return WS_RE.sub(" ", s).strip()


def human_label(anim: str, speed: float) -> str:
    base = re.sub(r"^act_", "", anim, flags=re.I).replace("_", " ")
    base = WS_RE.sub(" ", base).strip() or anim
    if abs(speed - 1.0) >= 0.01:
        return f"{base} ({speed:g}×)"
    return base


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


def wav_duration(wav_bytes: bytes) -> float:
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            fr = wf.getframerate()
            return round(wf.getnframes() / fr, 2) if fr > 0 else 0.0
    except Exception:
        return 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    print("Loading resources.assets...", flush=True)
    env = UnityPy.load(str(RESOURCES_ASSETS))
    texts: dict[str, str] = {}
    audio_objs: dict[str, object] = {}
    audio_lengths: dict[str, float] = {}
    for o in env.objects:
        tn = o.type.name
        if tn == "TextAsset":
            d = o.read()
            raw = d.m_Script.encode("utf-8", "surrogateescape") if isinstance(d.m_Script, str) else bytes(d.m_Script)
            texts[d.m_Name] = raw.decode("utf-8-sig", "replace")
        elif tn == "AudioClip":
            d = o.read()
            audio_objs[d.m_Name] = d
            audio_lengths[d.m_Name] = float(getattr(d, "m_Length", 0.0) or 0.0)

    # TextData: col 0=ID, col 2=zh, col 3=ja, col 4=en
    text_map: dict[int, tuple[str, str]] = {}
    reader = csv.reader(io.StringIO(texts["TextData"]))
    next(reader, None)
    for row in reader:
        if row and row[0].strip().isdigit():
            tid = int(row[0].strip())
            ja = clean_text(row[3]) if len(row) > 3 else ""
            en = clean_text(row[4]) if len(row) > 4 else ""
            text_map[tid] = (en, ja)

    # CharName: col 0=ID, col 3=EN
    char_map: dict[int, str] = {}
    reader = csv.reader(io.StringIO(texts["CharName"]))
    next(reader, None)
    for row in reader:
        if row and row[0].strip().isdigit():
            cid = int(row[0].strip())
            en = clean_text(row[3]) if len(row) > 3 else ""
            if en:
                char_map[cid] = en

    # HCGSoundExcelEntity event SFX pools
    event_sfx_raw: dict[str, list[str]] = {}
    reader = csv.reader(io.StringIO(texts["HCGSoundExcelEntity"]))
    next(reader, None)
    next(reader, None)
    for row in reader:
        if len(row) >= 4 and row[2].strip():
            ev_name = row[2].strip()
            clips = [c.strip() for c in row[3].split(":") if c.strip() and c.strip() in audio_objs]
            if clips:
                event_sfx_raw[ev_name] = clips
    if "se70" in audio_objs:
        event_sfx_raw["se70"] = ["se70"]

    need_audio: set[str] = set()
    for clips in event_sfx_raw.values():
        need_audio.update(clips)

    scenes_out = {}
    total_lines = 0
    total_voiced = 0

    for folder, spine_id, dma_list, fallback_bgm in TARGETS:
        skel_path = ASSETS_DIR / folder / f"{folder}.json"
        if not skel_path.exists():
            raise RuntimeError(f"Missing skeleton JSON for HCG {folder}: {skel_path}")
        skel = json.loads(skel_path.read_text(encoding="utf-8"))
        anim_lookup = {a.lower(): a for a in skel.get("animations", {})}
        skin_lookup = {s["name"].lower(): s["name"] for s in skel.get("skins", [])}
        non_default_skins = [s["name"] for s in skel.get("skins", []) if s["name"] != "default"]
        first_skin = non_default_skins[0] if non_default_skins else None
        slot_lookup = {s["name"].lower(): s["name"] for s in skel.get("slots", [])}
        skel_events = set(skel.get("events", {}).keys())

        # Pre-scan all slots toggled by effID 49/62/63 (ignoring isStreamMode pra[3] == 1)
        slot_pool_set: set[str] = set()
        for dma_name in dma_list:
            if dma_name not in texts:
                continue
            root = ET.fromstring(texts[dma_name])
            rev_scan = False
            for ev in root.findall(".//TDramaEvent"):
                eid = int(ev.findtext("effID") or 0)
                pra = [int(x.text or 0) for x in ev.findall("./praAy/int")]
                pstr = [x.text or "" for x in ev.findall("./praStr/string")]
                if eid == 43 and pra and pra[0] == spine_id:
                    rev_scan = True
                    continue
                if not rev_scan:
                    continue
                if eid == 49 and pstr and pstr[0].strip():
                    if len(pra) >= 4 and pra[3] == 1:
                        continue
                    for sl in pstr[0].split(":"):
                        m = slot_lookup.get(sl.strip().lower())
                        if m:
                            slot_pool_set.add(m)
                elif eid == 62 and pstr and pstr[0].strip():
                    for sl in pstr[0].split(":"):
                        m = slot_lookup.get(sl.strip().lower())
                        if m:
                            slot_pool_set.add(m)
                elif eid == 63 and pstr:
                    for part in pstr[:2]:
                        for sl in (part or "").split(":"):
                            m = slot_lookup.get(sl.strip().lower())
                            if m:
                                slot_pool_set.add(m)
        slot_pool = sorted(slot_pool_set)

        cur_anim = next(iter(skel.get("animations", {}).keys()), "")
        cur_speed = 1.0
        cur_skins: list[str] = []
        visible_slots: set[str] = set(slot_pool)
        pending_sfx: str | None = None
        chosen_bgm: str | None = fallback_bgm if fallback_bgm in audio_objs else None

        phases: list[dict] = []

        def ensure_phase(anim: str, speed: float, skins: list[str]):
            nonlocal phases
            if phases and phases[-1]["anim"] == anim and abs(phases[-1].get("speed", 1.0) - speed) < 0.01:
                return phases[-1]
            ph = {
                "anim": anim,
                "label": human_label(anim, speed),
                "speed": round(speed, 2),
                "seconds": 0.0,
                "skins": list(skins),
                "lines": [],
            }
            phases.append(ph)
            return ph

        revealed = False
        for dma_name in dma_list:
            if dma_name not in texts:
                continue
            root = ET.fromstring(texts[dma_name])
            for ev in root.findall(".//TDramaEvent"):
                eid = int(ev.findtext("effID") or 0)
                pra = [int(x.text or 0) for x in ev.findall("./praAy/int")]
                pstr = [x.text or "" for x in ev.findall("./praStr/string")]

                if eid == 43 and pra and pra[0] == spine_id:
                    revealed = True
                    continue
                if eid == 13 and pra and pra[0] > 0:
                    bc = f"bgm{pra[0]}"
                    if bc in audio_objs and chosen_bgm is None:
                        chosen_bgm = bc
                    continue
                if eid == 14 and pra and pra[0] > 0:
                    sc = f"se{pra[0]}"
                    if sc in audio_objs:
                        pending_sfx = sc
                        need_audio.add(sc)
                    continue
                if not revealed:
                    continue

                if eid == 47 and pstr and pstr[0].strip():
                    an_raw = pstr[0].strip()
                    matched = anim_lookup.get(an_raw.lower())
                    if matched:
                        cur_anim = matched
                        cur_speed = (pra[2] / 100.0) if len(pra) >= 3 and pra[2] > 0 else 1.0
                        ensure_phase(cur_anim, cur_speed, cur_skins)
                elif eid in (48, 61) and pstr and pstr[0].strip():
                    raw_s = pstr[0].strip()
                    picked = []
                    for s in raw_s.split(":"):
                        ms = skin_lookup.get(s.strip().lower())
                        if ms and ms not in picked:
                            picked.append(ms)
                    if picked:
                        cur_skins = picked
                elif eid == 49 and pstr and pstr[0].strip():
                    if len(pra) >= 4 and pra[3] == 1:
                        continue
                    is_on = (pra[1] != 0) if len(pra) >= 2 else False
                    for sl in pstr[0].split(":"):
                        ms = slot_lookup.get(sl.strip().lower())
                        if not ms:
                            continue
                        if is_on:
                            visible_slots.add(ms)
                        else:
                            visible_slots.discard(ms)
                elif eid in (62, 63) and pstr:
                    if eid == 62 and pstr[0].strip():
                        for sl in pstr[0].split(":"):
                            ms = slot_lookup.get(sl.strip().lower())
                            if ms:
                                visible_slots.add(ms)
                    elif eid == 63:
                        if len(pstr) >= 1 and pstr[0].strip():
                            for sl in pstr[0].split(":"):
                                ms = slot_lookup.get(sl.strip().lower())
                                if ms:
                                    visible_slots.add(ms)
                        if len(pstr) >= 2 and pstr[1].strip():
                            for sl in pstr[1].split(":"):
                                ms = slot_lookup.get(sl.strip().lower())
                                if ms:
                                    visible_slots.discard(ms)
                elif eid == 1 and len(pra) >= 3 and pra[2] > 0:
                    spk_id = pra[0]
                    tid = pra[2]
                    vid = pra[3] if len(pra) >= 4 else 0
                    en, ja = text_map.get(tid, ("", ""))
                    if not en and not ja:
                        continue
                    voice_clip = None
                    for cand in (f"se{vid}_ja", f"se{tid}_ja", f"se{vid}", f"se{tid}"):
                        if cand and cand != "se0_ja" and cand != "se0" and cand in audio_objs:
                            voice_clip = cand
                            need_audio.add(cand)
                            break
                    ph = ensure_phase(cur_anim, cur_speed, cur_skins)
                    if voice_clip and audio_lengths.get(voice_clip, 0) > 0:
                        dur = round(max(1.2, audio_lengths[voice_clip] + 0.35), 2)
                    else:
                        dur = round(max(2.0, min(6.5, len(en or ja) * 0.055 + 1.2)), 2)
                    eff_skins = list(cur_skins) if cur_skins else ([first_skin] if first_skin else [])
                    line = {
                        "speaker": char_map.get(spk_id, "") if spk_id > 0 else "",
                        "text": en or ja,
                        "textZh": ja,
                        "seconds": dur,
                    }
                    if voice_clip:
                        line["voice"] = f"{AUDIO_BASE}/{voice_clip}.mp3"
                        total_voiced += 1
                    if eff_skins:
                        line["skins"] = eff_skins
                    if slot_pool:
                        line["showSlots"] = sorted(visible_slots & slot_pool_set)
                    if pending_sfx:
                        line["sfx"] = [f"{AUDIO_BASE}/{pending_sfx}.mp3"]
                        pending_sfx = None
                    ph["lines"].append(line)
                    ph["seconds"] = round(ph["seconds"] + dur, 2)
                    total_lines += 1

        # Remove empty phases and normalize phase skins/showSlots/seconds
        phases = [p for p in phases if p["lines"]]
        if not phases:
            raise RuntimeError(f"No phases built for HCG {folder} (dmas={dma_list})")

        audio_tracks: list[str] = []
        seen_tracks: set[str] = set()
        for p in phases:
            first_ls = next((l["skins"] for l in p["lines"] if l.get("skins")), None)
            if first_ls:
                p["skins"] = list(first_ls)
            elif first_skin:
                p["skins"] = [first_skin]
            if slot_pool:
                first_sl = next((l["showSlots"] for l in p["lines"] if "showSlots" in l), None)
                if first_sl is not None:
                    p["showSlots"] = list(first_sl)
            p["seconds"] = round(sum(l["seconds"] for l in p["lines"]), 2)
            for l in p["lines"]:
                v = l.get("voice")
                if v and v not in seen_tracks:
                    seen_tracks.add(v)
                    audio_tracks.append(v)

        if chosen_bgm:
            need_audio.add(chosen_bgm)

        ev_sfx_out = {}
        for ev_nm, clips in event_sfx_raw.items():
            if ev_nm in skel_events:
                ev_sfx_out[ev_nm] = [f"{AUDIO_BASE}/{c}.mp3" for c in clips]

        scenes_out[f"kaijuprincess2/{folder}"] = {
            "script": "+".join(dma_list),
            "altLang": "JA",
            "censor": False,
            "bgm": f"{AUDIO_BASE}/{chosen_bgm}.mp3" if chosen_bgm else None,
            "slotPool": slot_pool,
            "eventSfx": ev_sfx_out,
            "touch": [],
            "phases": phases,
            "audio": {
                "lang": "JA",
                "tracks": audio_tracks,
            },
        }
        v_cnt = sum(1 for p in phases for l in p["lines"] if l.get("voice"))
        l_cnt = sum(len(p["lines"]) for p in phases)
        print(f"  {folder:20s}: {len(phases):2d} phases, {l_cnt:3d} lines, {v_cnt:3d} voiced, slots={len(slot_pool):2d}, bgm={chosen_bgm}", flush=True)

    # Extract all needed audio clips into assets/kaijuprincess2-audio/
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    todo = []
    for nm in sorted(need_audio):
        dst = AUDIO_DIR / f"{nm}.mp3"
        if not args.force and dst.exists() and dst.stat().st_size > 100:
            continue
        todo.append((nm, audio_objs[nm], dst))

    print(f"Extracting {len(todo)}/{len(need_audio)} audio clips to {AUDIO_DIR}...", flush=True)
    if todo:
        # Decode in batches to keep memory small
        BATCH = 48
        for i in range(0, len(todo), BATCH):
            chunk = todo[i : i + BATCH]
            wavs = []
            for nm, d, dst in chunk:
                with open(RESOURCES_BIN, "rb") as rf:
                    rf.seek(d.m_Resource.m_Offset)
                    d.m_AudioData = rf.read(d.m_Resource.m_Size)
                samples = AudioClipConverter.extract_audioclip_samples(d)
                if not samples:
                    raise RuntimeError(f"Failed decoding audio {nm}")
                wavs.append((next(iter(samples.values())), dst))
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(encode_mp3, w, dst) for w, dst in wavs]
                for fut in futs:
                    fut.result()
            if (i + BATCH) % 144 == 0 or i + BATCH >= len(todo):
                print(f"  audio {min(i + BATCH, len(todo))}/{len(todo)}", flush=True)

    OUT_JSON.write_text(json.dumps(scenes_out, indent=2, ensure_ascii=False), encoding="utf-8")

    # Verify 100% of referenced MP3 files exist on disk
    missing = []
    for mid, sc in scenes_out.items():
        if sc.get("bgm") and not (AUDIO_DIR / Path(sc["bgm"]).name).exists():
            missing.append(sc["bgm"])
        for lst in sc.get("eventSfx", {}).values():
            for u in lst:
                if not (AUDIO_DIR / Path(u).name).exists():
                    missing.append(u)
        for ph in sc["phases"]:
            for l in ph["lines"]:
                if l.get("voice") and not (AUDIO_DIR / Path(l["voice"]).name).exists():
                    missing.append(l["voice"])
                for u in l.get("sfx") or []:
                    if not (AUDIO_DIR / Path(u).name).exists():
                        missing.append(u)

    print(f"\nDONE: {len(scenes_out)} HCG scenes, {total_lines} lines, {total_voiced} voiced, missing_mp3={len(missing)}")
    if missing:
        print("MISSING MP3:", missing[:20])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
