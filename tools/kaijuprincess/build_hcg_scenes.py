#!/usr/bin/env python3
"""
Build in-game HCG scene timelines (EN/JA dialogue + JP voices + SFX + BGM +
dynamic facial expression/blush slots) for
*The Arrogant Kaiju Princess and The Detective Servant*:
  - 12 HCG models (dma02000..dma02011)
  - Footjob bonus scene (dma05057)

Outputs:
  - assets/kaijuprincess-audio/*.mp3   (extracted & cached, skips existing)
  - data/kaijuprincess-scenes.json     (Spine Stage ctScene format)

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess/build_hcg_scenes.py [--force]
"""

import sys

# Avoid UnityPyBoost SIGSEGV on Python 3.14 before importing UnityPy.
sys.modules["UnityPy.UnityPyBoost"] = None

import argparse
import csv
import io
import json
import re
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import UnityPy

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets" / "kaijuprincess"
AUDIO_DIR = REPO_ROOT / "assets" / "kaijuprincess-audio"
OUT_JSON = REPO_ROOT / "data" / "kaijuprincess-scenes.json"
DEFAULT_SOURCE = (
    "/srv/spine-assets/kaijuprincess/extracted/"
    "[Kimochi] The Arrogant Kaiju Princess and The Detective Servant/"
    "The Detective Servant_Data"
)

AUDIO_BASE = "/kaijuprincess-audio"
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
LEAD_NUM_RE = re.compile(r"^\d+_")

# (dma_name, actor_id, spine_col, model_folder, fallback_bgm)
TARGETS = [
    ("dma02000", 30, "spine0030", "Daigneux_Ninja_HCG", "bgm13"),
    ("dma02001", 32, "spine0032", "Daigneux_Elf_HCG", "bgm11"),
    ("dma02002", 31, "spine0031", "HCG_Daigneux_Army", "bgm14"),
    ("dma02003", 33, "spine0033", "HCG_Daigneux_Cheongsam", "bgm11"),
    ("dma02004", 34, "spine0034", "HCG_Daigneux_Orc", "bgm14"),
    ("dma02005", 35, "spine0035", "Daigneux_Sub_HCG", "bgm14"),
    ("dma02006", 13, "spine0013", "HCG_Hana", "bgm13"),
    ("dma02007", 12, "spine0012", "Helena_HCG", "bgm11"),
    ("dma02008", 14, "spine0014", "Monaka_HCG", "bgm13"),
    ("dma02009", 15, "spine0015", "Iris_HCG_01", "bgm12"),
    ("dma02010", 16, "spine0016", "Miko_HCG", "bgm13"),
    ("dma02011", 17, "spine0017", "Flora_SpineEXP", "bgm14"),
    ("dma05057", 23, None, "Footjob", "bgm13"),
]

H_BGM_IDS = {11, 12, 13, 14}
SHOW_MODES = {1, 3, 5, 7}
HIDE_MODES = {2, 4, 6, 8}


def clean_text(s: str) -> str:
    if not s:
        return ""
    s = TAG_RE.sub("", s)
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = WS_RE.sub(" ", s).strip()
    return s


def raw_bytes(script) -> bytes:
    if isinstance(script, str):
        return script.encode("utf-8", errors="surrogateescape")
    return bytes(script)


def parse_dma(b: bytes):
    ints = struct.unpack(f"<{len(b) // 4}i", b)
    drama_id, _f1, _f2, n_actors = ints[:4]
    i = 4
    actors = list(ints[i : i + n_actors])
    i += n_actors
    n_steps = ints[i]
    i += 1
    steps = []
    for _ in range(n_steps):
        sid, op, np_ = ints[i], ints[i + 1], ints[i + 2]
        i += 3
        params = list(ints[i : i + np_])
        i += np_
        steps.append((sid, op, params))
    return drama_id, actors, steps


def encode_mp3(wav_bytes: bytes, out_path: Path):
    tmp_path = out_path.with_suffix(".mp3.tmp")
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "wav", "-i", "pipe:0",
        "-c:a", "libmp3lame", "-q:a", "4",
        "-f", "mp3",
        str(tmp_path),
    ]
    r = subprocess.run(cmd, input=wav_bytes, capture_output=True, check=False)
    if r.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"ffmpeg failed for {out_path.name}: {r.stderr.decode('utf-8', 'ignore')[:300]}"
        )
    tmp_path.replace(out_path)


def human_label(anim: str, speed: float) -> str:
    base = LEAD_NUM_RE.sub("", anim).replace("_", " ").replace("Vibrator", "Vib")
    base = WS_RE.sub(" ", base).strip() or anim
    low = anim.lower()
    if speed <= 0.35 and ("act" in low or "vibrator" in low or "climax" in low):
        return f"Climax ({speed:g}×)"
    if abs(speed - 1.0) >= 0.01:
        return f"{base} ({speed:g}×)"
    return base


def url_to_clip_name(url: str) -> str:
    name = url.rsplit("/", 1)[-1]
    if name.endswith(".mp3"):
        name = name[:-4]
    return name


def load_tables(text_assets: dict[str, bytes]):
    # TextData
    text_map: dict[int, tuple[str, str]] = {}
    reader = csv.reader(io.StringIO(text_assets["TextData"].decode("utf-8", errors="replace")))
    next(reader, None)
    for row in reader:
        if row and row[0].strip().isdigit():
            tid = int(row[0].strip())
            en = clean_text(row[3]) if len(row) > 3 else ""
            ja = clean_text(row[4]) if len(row) > 4 else ""
            text_map[tid] = (en, ja)

    # CharName
    char_map: dict[int, str] = {}
    reader = csv.reader(io.StringIO(text_assets["CharName"].decode("utf-8", errors="replace")))
    next(reader, None)
    for row in reader:
        if row and row[0].strip().isdigit():
            cid = int(row[0].strip())
            en = clean_text(row[3]) if len(row) > 3 else ""
            char_map[cid] = en

    # HModeSoundExcelEntity
    sound_events: dict[str, list[str]] = {}
    reader = csv.reader(
        io.StringIO(text_assets["HModeSoundExcelEntity"].decode("utf-8", errors="replace"))
    )
    next(reader, None)
    next(reader, None)
    for row in reader:
        if len(row) < 4:
            continue
        ev_name = row[2].strip()
        ids = [tok.strip() for tok in row[3].split(":") if tok.strip().isdigit()]
        if not ev_name or not ids:
            continue
        bucket = sound_events.setdefault(ev_name, [])
        for sid in ids:
            clip = f"se{sid}"
            if clip not in bucket:
                bucket.append(clip)

    # testSpine
    ts_lines = [
        ln.split("\t")
        for ln in text_assets["testSpine"].decode("utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    hdr1 = ts_lines[1]
    col_map = {h1.strip(): ci for ci, h1 in enumerate(hdr1) if h1.strip().startswith("spine")}
    ts_rows = []
    for row in ts_lines[2:]:
        if len(row) >= 3 and row[1].strip().lstrip("-").isdigit() and row[2].strip().isdigit():
            ts_rows.append((int(row[1].strip()), int(row[2].strip()), row))

    return text_map, char_map, sound_events, col_map, ts_rows


def build_slot_rules(spine_col: str | None, col_map: dict[str, int], ts_rows, sk_slots: set[str]):
    if not spine_col:
        return [], {}, []
    ci = col_map[spine_col]
    emo_pool: list[str] = []
    blush_pool: list[str] = []
    op9_map: dict[int, tuple[int, list[str]]] = {}

    for rid, kind, row in ts_rows:
        if ci >= len(row):
            continue
        raw = row[ci].strip()
        slots = [s.strip() for s in raw.split("-") if s.strip() and s.strip() in sk_slots]
        if rid == -11:
            emo_pool = slots
        elif rid == -14:
            blush_pool = slots
        elif rid > 0 and kind in (11, 14):
            op9_map[rid] = (kind, slots)

    slot_pool = sorted(set(emo_pool) | set(blush_pool))
    return slot_pool, op9_map, emo_pool


def build_scene(
    dma_name: str,
    actor_id: int,
    spine_col: str | None,
    model_folder: str,
    fallback_bgm: str,
    dma_bytes: bytes,
    text_map: dict[int, tuple[str, str]],
    char_map: dict[int, str],
    sound_events: dict[str, list[str]],
    col_map: dict[str, int],
    ts_rows,
    audio_len: dict[str, float],
    wanted_audio: set[str],
):
    model_dir = ASSETS_DIR / model_folder
    json_files = sorted(p for p in model_dir.iterdir() if p.suffix == ".json")
    if not json_files:
        raise FileNotFoundError(f"No Spine JSON found in {model_dir}")
    sk = json.loads(json_files[0].read_text(encoding="utf-8"))
    anims = list((sk.get("animations") or {}).keys())
    sk_slots = {s["name"] for s in sk.get("slots") or []}
    model_events = set((sk.get("events") or {}).keys())

    slot_pool, op9_map, _emo_pool = build_slot_rules(spine_col, col_map, ts_rows, sk_slots)

    # Also capture any valid positive op9 slot into slotPool just in case.
    all_op9_slots = set(slot_pool)
    _drama_id, actors, steps = parse_dma(dma_bytes)
    if actor_id not in actors:
        raise ValueError(f"{dma_name}: actor_id {actor_id} not in actors={actors}")
    hcg_slot = 10 + actors.index(actor_id)

    for _sid, op, p in steps:
        if op == 9 and len(p) >= 2 and p[0] == hcg_slot and p[1] in op9_map:
            all_op9_slots.update(op9_map[p[1]][1])
    slot_pool = sorted(all_op9_slots)

    # Locate first_show_i, last_show_i, final_hide_i
    show_indices = [
        idx
        for idx, (_sid, op, p) in enumerate(steps)
        if op == 2 and len(p) >= 2 and p[0] == hcg_slot and p[1] in SHOW_MODES
    ]
    if not show_indices:
        raise ValueError(f"{dma_name}: no op=2 show step found for slot {hcg_slot}")
    first_show_i = show_indices[0]
    last_show_i = show_indices[-1]
    final_hide_i = len(steps)
    for idx in range(last_show_i + 1, len(steps)):
        _sid, op, p = steps[idx]
        if op == 2 and len(p) >= 2 and p[0] == hcg_slot and p[1] in HIDE_MODES:
            final_hide_i = idx
            break

    # Fallback expression: row 1001 if present, else first kind=11 op=9 in scene
    fallback_emo: list[str] = []
    if 1001 in op9_map and op9_map[1001][0] == 11:
        fallback_emo = list(op9_map[1001][1])
    else:
        for _sid, op, p in steps:
            if op == 9 and len(p) >= 2 and p[0] == hcg_slot and p[1] in op9_map:
                kind, slots = op9_map[p[1]]
                if kind == 11:
                    fallback_emo = list(slots)
                    break

    # Pre-scan steps 0..first_show_i
    cur_anim = anims[0]
    cur_speed = 1.0
    cur_emo: list[str] | None = None
    cur_blush: list[str] = []
    cur_ev_sfx = False
    cur_bgm: int | None = None

    for idx in range(0, first_show_i + 1):
        _sid, op, p = steps[idx]
        if op == 8 and len(p) >= 2 and p[0] == hcg_slot:
            aidx = p[1]
            if not (0 <= aidx < len(anims)):
                raise IndexError(f"{dma_name}: anim index {aidx} out of range (len={len(anims)})")
            cur_anim = anims[aidx]
            raw_spd = p[3] if len(p) > 3 and p[3] > 0 else 100
            cur_speed = round(max(0.2, min(2.5, raw_spd / 100.0)), 2)
        elif op == 9 and len(p) >= 2 and p[0] == hcg_slot and p[1] in op9_map:
            kind, slots = op9_map[p[1]]
            if kind == 11:
                cur_emo = list(slots)
            elif kind == 14:
                cur_blush = list(slots)
        elif op == 755 and len(p) >= 2 and p[0] == hcg_slot:
            cur_ev_sfx = bool(p[1])
        elif op == 13 and p and p[0] > 0:
            cur_bgm = p[0]

    if cur_emo is None:
        cur_emo = list(fallback_emo)

    # Pick H-scene BGM near first_show_i
    bgm_clip = None
    win_start = max(0, first_show_i - 12)
    win_end = min(len(steps), first_show_i + 10)
    for idx in range(win_start, win_end):
        _sid, op, p = steps[idx]
        if op == 13 and p and p[0] in H_BGM_IDS and f"bgm{p[0]}" in audio_len:
            bgm_clip = f"bgm{p[0]}"
            break
    if not bgm_clip and cur_bgm in H_BGM_IDS and f"bgm{cur_bgm}" in audio_len:
        bgm_clip = f"bgm{cur_bgm}"
    if not bgm_clip:
        bgm_clip = fallback_bgm
    if bgm_clip not in audio_len:
        raise KeyError(f"{dma_name}: BGM clip {bgm_clip} not found in resources.assets")
    wanted_audio.add(bgm_clip)

    def current_slots() -> list[str]:
        return sorted(set(cur_emo or []) | set(cur_blush))

    def make_phase(anim_name: str, spd: float, ev_sfx_flag: bool):
        return {
            "anim": anim_name,
            "speed": spd,
            "showSlots": current_slots(),
            "eventSfx": ev_sfx_flag,
            "lines": [],
            "wait_ms": 0,
            "enterSfx": [],
            "flash": False,
            "shake": False,
            "_lastSlots": current_slots(),
        }

    phases = []
    cur_phase = None
    pending_sfx: list[str] = []
    pending_flash = False
    pending_shake = False
    pending_ev_sfx: bool | None = None

    for idx in range(first_show_i, final_hide_i):
        _sid, op, p = steps[idx]
        if op == 9 and len(p) >= 2 and p[0] == hcg_slot and p[1] in op9_map:
            kind, slots = op9_map[p[1]]
            if kind == 11:
                cur_emo = list(slots)
            elif kind == 14:
                cur_blush = list(slots)
        elif op == 755 and len(p) >= 2 and p[0] == hcg_slot:
            cur_ev_sfx = bool(p[1])
            if cur_phase is not None and not cur_phase["lines"]:
                cur_phase["eventSfx"] = cur_ev_sfx
            else:
                pending_ev_sfx = cur_ev_sfx
        elif op == 15 and p:
            if p[0] in (11, 19) and len(p) >= 2 and p[1] == 16777215:
                pending_flash = True
            elif p[0] == 4:
                pending_shake = True
        elif op == 14 and p and p[0] > 0:
            clip = f"se{p[0]}"
            if clip in audio_len:
                url = f"{AUDIO_BASE}/{clip}.mp3"
                pending_sfx.append(url)
                wanted_audio.add(clip)
        elif op == 16 and cur_phase is not None and p:
            cur_phase["wait_ms"] += max(0, p[0])
        elif op == 8 and len(p) >= 2 and p[0] == hcg_slot:
            # Flush pending SFX/FX onto previous empty phase before switching away
            if cur_phase is not None and not cur_phase["lines"]:
                if pending_sfx:
                    cur_phase["enterSfx"].extend(pending_sfx)
                    pending_sfx = []
                if pending_flash:
                    cur_phase["flash"] = True
                    pending_flash = False
                if pending_shake:
                    cur_phase["shake"] = True
                    pending_shake = False
            aidx = p[1]
            if not (0 <= aidx < len(anims)):
                raise IndexError(f"{dma_name}: anim index {aidx} out of range (len={len(anims)})")
            cur_anim = anims[aidx]
            raw_spd = p[3] if len(p) > 3 and p[3] > 0 else 100
            cur_speed = round(max(0.2, min(2.5, raw_spd / 100.0)), 2)
            cur_phase = make_phase(cur_anim, cur_speed, cur_ev_sfx)
            phases.append(cur_phase)
        elif op == 1 and len(p) >= 3:
            tid = p[2]
            en, ja = text_map.get(tid, ("", ""))
            if not en and not ja:
                continue
            spk_slot = p[0]
            npc_override = p[4] if len(p) > 4 else 0
            if npc_override > 0:
                speaker = char_map.get(npc_override, "")
            elif spk_slot == 0:
                speaker = ""
            elif 10 <= spk_slot and (spk_slot - 10) < len(actors):
                speaker = char_map.get(actors[spk_slot - 10], "")
            else:
                speaker = ""

            vclip = f"se{tid}_ja"
            if vclip in audio_len:
                wanted_audio.add(vclip)
                voice_url = f"{AUDIO_BASE}/{vclip}.mp3"
                secs = round(max(1.8, audio_len[vclip] + 0.45), 2)
            else:
                voice_url = None
                secs = round(max(2.0, min(6.5, 1.4 + len(en) / 22.0)), 2)

            if cur_phase is None:
                cur_phase = make_phase(cur_anim, cur_speed, cur_ev_sfx)
                phases.append(cur_phase)

            line_obj = {
                "speaker": speaker,
                "text": en,
                "textZh": ja,
                "seconds": secs,
            }
            if voice_url:
                line_obj["voice"] = voice_url
            if pending_sfx:
                line_obj["sfx"] = pending_sfx
                pending_sfx = []
            if pending_flash:
                line_obj["flash"] = True
                pending_flash = False
            if pending_shake:
                line_obj["shake"] = True
                pending_shake = False
            if pending_ev_sfx is not None:
                line_obj["eventSfx"] = pending_ev_sfx
                pending_ev_sfx = None
            now_slots = current_slots()
            if now_slots != cur_phase["_lastSlots"]:
                line_obj["showSlots"] = now_slots
                cur_phase["_lastSlots"] = now_slots

            cur_phase["lines"].append(line_obj)

    # Flush trailing pending SFX/FX onto last phase if empty
    if cur_phase is not None and not cur_phase["lines"]:
        if pending_sfx:
            cur_phase["enterSfx"].extend(pending_sfx)
        if pending_flash:
            cur_phase["flash"] = True
        if pending_shake:
            cur_phase["shake"] = True

    # Post-process phases
    final_phases = []
    audio_tracks: list[str] = []
    seen_tracks: set[str] = set()
    for ph in phases:
        lines = ph["lines"]
        if not lines:
            if not (ph["enterSfx"] or ph["flash"] or ph["shake"] or ph["wait_ms"] >= 400):
                continue
            max_sfx = 0.0
            for su in ph["enterSfx"]:
                cname = url_to_clip_name(su)
                max_sfx = max(max_sfx, audio_len.get(cname, 0.0))
            secs = round(max(1.5, min(7.0, max(ph["wait_ms"] / 1000.0, max_sfx + 0.35))), 2)
        else:
            secs = round(sum(ln["seconds"] for ln in lines), 2)
            for ln in lines:
                v = ln.get("voice")
                if v and v not in seen_tracks:
                    seen_tracks.add(v)
                    audio_tracks.append(v)

        out_ph = {
            "anim": ph["anim"],
            "label": human_label(ph["anim"], ph["speed"]),
            "speed": ph["speed"],
            "seconds": secs,
            "eventSfx": bool(ph["eventSfx"]),
            "lines": lines,
        }
        if slot_pool:
            out_ph["showSlots"] = ph["showSlots"]
        if ph["enterSfx"]:
            out_ph["enterSfx"] = ph["enterSfx"]
        if ph["flash"]:
            out_ph["flash"] = True
        if ph["shake"]:
            out_ph["shake"] = True
        if model_folder == "Flora_SpineEXP" and "vibrator" in ph["anim"].lower():
            if "se232" in audio_len:
                wanted_audio.add("se232")
                out_ph["sfx"] = [f"{AUDIO_BASE}/se232.mp3"]
        final_phases.append(out_ph)

    # Event SFX pools from HModeSoundExcelEntity for events actually present on model
    event_sfx: dict[str, list[str]] = {}
    for ev in sorted(model_events):
        clips = sound_events.get(ev)
        if not clips:
            continue
        urls = []
        for c in clips:
            if c in audio_len:
                wanted_audio.add(c)
                urls.append(f"{AUDIO_BASE}/{c}.mp3")
        if urls:
            event_sfx[ev] = urls

    scene = {
        "drama": dma_name,
        "altLang": "JA",
        "censor": False,
        "bgm": f"{AUDIO_BASE}/{bgm_clip}.mp3",
        "touch": [],
        "slotPool": slot_pool,
        "eventSfx": event_sfx or None,
        "phases": final_phases,
        "audio": {
            "lang": "JA",
            "tracks": audio_tracks,
        },
    }
    return scene, sk_slots, set(anims)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=DEFAULT_SOURCE)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    res_path = Path(args.source) / "resources.assets"
    print(f"Loading {res_path} ...", flush=True)
    env = UnityPy.load(str(res_path))

    wanted_text = {"TextData", "CharName", "testSpine", "HModeSoundExcelEntity"}
    wanted_dmas = {t[0] for t in TARGETS}
    text_assets: dict[str, bytes] = {}
    audio_objs: dict[str, object] = {}
    audio_len: dict[str, float] = {}

    for o in env.objects:
        if o.type.name == "TextAsset":
            d = o.read()
            nm = d.m_Name
            if nm in wanted_text or nm in wanted_dmas:
                text_assets[nm] = raw_bytes(d.m_Script)
        elif o.type.name == "AudioClip":
            d = o.read()
            nm = d.m_Name
            if nm and nm not in audio_objs:
                audio_objs[nm] = o
                audio_len[nm] = float(getattr(d, "m_Length", 0.0) or 0.0)

    missing_txt = (wanted_text | wanted_dmas) - set(text_assets.keys())
    if missing_txt:
        raise RuntimeError(f"Missing TextAssets in resources.assets: {sorted(missing_txt)}")
    print(
        f"Indexed {len(audio_objs)} AudioClips and {len(text_assets)} required TextAssets",
        flush=True,
    )

    text_map, char_map, sound_events, col_map, ts_rows = load_tables(text_assets)

    scenes = {}
    model_meta = {}
    wanted_audio: set[str] = set()

    for dma_name, actor_id, spine_col, model_folder, fallback_bgm in TARGETS:
        model_id = f"kaijuprincess/{model_folder}"
        scene, sk_slots, valid_anims = build_scene(
            dma_name,
            actor_id,
            spine_col,
            model_folder,
            fallback_bgm,
            text_assets[dma_name],
            text_map,
            char_map,
            sound_events,
            col_map,
            ts_rows,
            audio_len,
            wanted_audio,
        )
        scenes[model_id] = scene
        model_meta[model_id] = (sk_slots, valid_anims)

        n_lines = sum(len(p["lines"]) for p in scene["phases"])
        n_voiced = sum(1 for p in scene["phases"] for ln in p["lines"] if ln.get("voice"))
        print(
            f"  {model_folder:24s} {dma_name} bgm={url_to_clip_name(scene['bgm']):5s} "
            f"phases={len(scene['phases']):2d} lines={n_lines:3d} voiced={n_voiced:2d} "
            f"slots={len(scene['slotPool']):2d} ev={sorted((scene['eventSfx'] or {}).keys())}",
            flush=True,
        )

    # Extract all wanted audio clips (main-thread UnityPy read, parallel ffmpeg encode)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    to_extract = []
    skipped = 0
    for clip in sorted(wanted_audio):
        out_mp3 = AUDIO_DIR / f"{clip}.mp3"
        if out_mp3.exists() and out_mp3.stat().st_size > 0 and not args.force:
            skipped += 1
            continue
        if clip not in audio_objs:
            raise RuntimeError(f"Wanted audio clip missing from resources.assets: {clip}")
        to_extract.append((clip, out_mp3))

    print(
        f"\nAudio: {len(wanted_audio)} referenced, {skipped} already cached, {len(to_extract)} to extract",
        flush=True,
    )
    extracted = 0
    if to_extract:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = []
            BATCH = 32
            for start in range(0, len(to_extract), BATCH):
                batch = to_extract[start : start + BATCH]
                for clip, out_mp3 in batch:
                    d = audio_objs[clip].read()
                    samples = d.samples
                    if not samples:
                        raise RuntimeError(f"AudioClip {clip} returned empty samples")
                    wav_bytes = next(iter(samples.values()))
                    futures.append((clip, pool.submit(encode_mp3, wav_bytes, out_mp3)))
                for clip, fut in futures:
                    fut.result()
                    extracted += 1
                futures.clear()
                if extracted % 64 == 0 or extracted == len(to_extract):
                    print(f"  encoded {extracted}/{len(to_extract)} MP3s...", flush=True)

    # Self-validation
    total_voiced = 0
    checked_urls: set[str] = set()
    for model_id, scene in scenes.items():
        sk_slots, valid_anims = model_meta[model_id]
        assert len(scene["phases"]) >= 4, f"{model_id}: too few phases ({len(scene['phases'])})"
        voiced_here = sum(1 for p in scene["phases"] for ln in p["lines"] if ln.get("voice"))
        assert voiced_here >= 10, f"{model_id}: too few voiced lines ({voiced_here})"
        total_voiced += voiced_here

        for sn in scene["slotPool"]:
            assert sn in sk_slots, f"{model_id}: slotPool slot missing: {sn}"

        urls = [scene["bgm"]]
        for ev_urls in (scene.get("eventSfx") or {}).values():
            urls.extend(ev_urls)
        for ph in scene["phases"]:
            assert ph["anim"] in valid_anims, f"{model_id}: invalid anim {ph['anim']}"
            for sn in ph.get("showSlots") or []:
                assert sn in sk_slots, f"{model_id}: phase showSlot missing: {sn}"
            urls.extend(ph.get("sfx") or [])
            urls.extend(ph.get("enterSfx") or [])
            for ln in ph["lines"]:
                for sn in ln.get("showSlots") or []:
                    assert sn in sk_slots, f"{model_id}: line showSlot missing: {sn}"
                if ln.get("voice"):
                    urls.append(ln["voice"])
                urls.extend(ln.get("sfx") or [])

        for u in urls:
            if not u or u in checked_urls:
                continue
            cname = url_to_clip_name(u)
            mp3_path = AUDIO_DIR / f"{cname}.mp3"
            assert mp3_path.is_file() and mp3_path.stat().st_size > 0, (
                f"{model_id}: missing/empty MP3 for {u}"
            )
            checked_urls.add(u)

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(scenes, ensure_ascii=False, indent=2), encoding="utf-8")
    out_kb = OUT_JSON.stat().st_size / 1024
    print(
        f"\nOK: wrote {OUT_JSON} ({out_kb:.1f} KiB) | models={len(scenes)} | "
        f"total_voiced={total_voiced} | verified_mp3s={len(checked_urls)}",
        flush=True,
    )


if __name__ == "__main__":
    main()
