#!/srv/venv-spine/bin/python
"""
Build Peeping Office Worker (PeepingHG2) in-game scenes and extract Opus audio.

Reads the unpacked Unity 6 / Addressables game files:
  - Localization SharedTableData + English + Japanese string tables
  - DialogueActorSettings_* (real character names from _name_Keywords)
  - character_cg_settings + gallery_stories_meta (from scenes_generic_scenes_all_*)
  - All 634 NodeCanvas DialogueTrees (d16205f33437f7063ba40d9fafa0422a.bundle)
  - FMOD banks: Voice_ja.bank, SFX.bank, BGM.bank

Outputs:
  - data/peepinghg2-scenes.json
  - assets/peepinghg2-audio/{voice,sfx,bgm}/*.opus (ONLY .opus files)

Note: NEVER uses glob.glob() because "[Kimochi]" contains square brackets.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import fmod_toolkit
import UnityPy

DEFAULT_GAME_DATA = (
    "/root/work/peepinghg2/extracted/[Kimochi] PeepingHG2 ver1.20/PeepingHG2_Data"
)
DEFAULT_REPO_ROOT = "/root/.gemini/antigravity-cli/scratch/spine-viewer"

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
NON_ASCII_RE = re.compile(r"[^A-Za-z0-9._-]+")
MULTI_US_RE = re.compile(r"_+")

SKIP_MAIN_ANIM_PREFIXES = (
    "mix_",
    "add_",
    "switch_",
    "man_on",
    "man_off",
    "on_off/",
    "vfx/",
    "background/",
    "cat/",
    "exp/",
)
SKIP_MAIN_ANIM_SUFFIXES = ("_off", "_on")


def sanitize_filename(name: str, used_map: dict[str, str], reverse_map: dict[str, str]) -> str:
    """Deterministic ASCII filename stem without extension, collision-safe."""
    if name in used_map:
        return used_map[name]
    stem = name.strip()
    stem = NON_ASCII_RE.sub("_", stem)
    stem = MULTI_US_RE.sub("_", stem).strip("._-")
    if not stem:
        stem = "clip_" + hashlib.md5(name.encode("utf-8")).hexdigest()[:10]
    candidate = stem
    if candidate in reverse_map and reverse_map[candidate] != name:
        h = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        candidate = f"{stem}_{h}"
    # Guard against unusually long filenames
    if len(candidate) > 96:
        h = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        candidate = f"{candidate[:87]}_{h}"
    used_map[name] = candidate
    reverse_map[candidate] = name
    return candidate


def clean_text(s: str) -> str:
    if not s:
        return ""
    s = s.replace("{ProtagonistName}", "Protagonist")
    s = TAG_RE.sub("", s)
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = WS_RE.sub(" ", s).strip()
    return s


def load_unity_bundle(path: str) -> Any:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Missing Unity bundle: {path}")
    return UnityPy.load(path)


def extract_fsb5_slices(bank_path: str) -> list[bytes]:
    if not os.path.isfile(bank_path):
        raise FileNotFoundError(f"Missing FMOD bank: {bank_path}")
    raw = Path(bank_path).read_bytes()
    slices: list[bytes] = []
    pos = 0
    while True:
        off = raw.find(b"FSB5", pos)
        if off < 0:
            break
        if off + 60 > len(raw):
            break
        _ver, _num_samples, shdr_size, name_size, data_size = struct.unpack_from(
            "<5I", raw, off + 4
        )
        end = off + 60 + shdr_size + name_size + data_size
        if end <= len(raw) and shdr_size + name_size + data_size > 0:
            slices.append(raw[off:end])
            pos = end
        else:
            pos = off + 4
    if not slices:
        raise RuntimeError(f"No FSB5 chunk found in {bank_path}")
    return slices


def index_fmod_bank(sys_obj: Any, pyfmodex: Any, bank_path: str) -> dict[str, tuple[int, int, int]]:
    """
    Fast indexing pass with MODE.OPENMEMORY | MODE.CREATESTREAM.
    Returns dict: name -> (slice_idx, subsound_idx, length_ms).
    """
    slices = extract_fsb5_slices(bank_path)
    out: dict[str, tuple[int, int, int]] = {}
    mode = pyfmodex.flags.MODE.OPENMEMORY | pyfmodex.flags.MODE.CREATESTREAM
    for s_idx, fsb in enumerate(slices):
        ex = pyfmodex.structures.CREATESOUNDEXINFO(length=len(fsb))
        snd = sys_obj.create_sound(fsb, mode, ex)
        try:
            for i in range(snd.num_subsounds):
                sub = snd.get_subsound(i)
                nm = sub.name
                if isinstance(nm, bytes):
                    nm = nm.decode("utf-8", "replace")
                ms = int(sub.get_length(pyfmodex.enums.TIMEUNIT.MS))
                if nm and nm not in out:
                    out[nm] = (s_idx, i, ms)
        finally:
            snd.release()
    return out


def encode_wav_to_opus(
    wav_bytes: bytes, out_path: Path, bitrate: str, normalize_bgm: bool = False
) -> None:
    tmp_path = out_path.with_suffix(".opus.tmp")
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "wav",
        "-i",
        "pipe:0",
    ]
    if normalize_bgm:
        cmd.extend(["-af", "loudnorm=I=-15:TP=-1.5:LRA=11"])
    cmd.extend([
        "-c:a",
        "libopus",
        "-b:a",
        bitrate,
        "-vbr",
        "on",
        "-f",
        "opus",
        str(tmp_path),
    ])
    proc = subprocess.run(cmd, input=wav_bytes, capture_output=True)
    if proc.returncode != 0:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"ffmpeg failed for {out_path.name}: {err}")
    tmp_path.replace(out_path)


def read_subsound_wav(sub: Any, pyfmodex: Any) -> bytes:
    """Decode one subsound from an OPENONLY FMOD sound into WAV bytes."""
    fmt = sub.format
    channels = int(fmt.channels)
    bits = int(fmt.bits)
    sample_rate = int(sub.default_frequency)
    plen = int(sub.get_length(pyfmodex.enums.TIMEUNIT.PCMBYTES))
    sub.seek_data(0)
    chunks: list[bytes] = []
    remaining = plen
    while remaining > 0:
        to_read = min(remaining, 1024 * 1024)
        buf, nread = sub.read_data(to_read)
        if not nread:
            break
        chunks.append(buf[:nread])
        remaining -= nread
    pcm = b"".join(chunks)
    data_len = len(pcm)
    audio_format = 3 if fmt.format == pyfmodex.enums.SOUND_FORMAT.PCMFLOAT else 1
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        data_len + 36,
        b"WAVE",
        b"fmt ",
        16,
        audio_format,
        channels,
        sample_rate,
        sample_rate * channels * bits // 8,
        channels * bits // 8,
        bits,
        b"data",
        data_len,
    )
    return header + pcm


def extract_fmod_clips(
    sys_obj: Any,
    pyfmodex: Any,
    bank_path: str,
    index: dict[str, tuple[int, int, int]],
    wanted: dict[str, Path],
    bitrate: str,
    label: str,
    max_workers: int = 8,
    normalize_bgm: bool = False,
) -> tuple[int, int]:
    """
    Extract only wanted clip names -> destination .opus paths.
    Uses MODE.OPENMEMORY | MODE.OPENONLY + sub.read_data() on the main thread
    (fast, zero upfront PCM decompression), and encodes Opus in parallel.
    Returns (extracted_count, skipped_existing_count).
    """
    todo: dict[int, list[tuple[int, str, Path]]] = defaultdict(list)
    skipped = 0
    for nm, out_path in wanted.items():
        if out_path.is_file() and out_path.stat().st_size > 0:
            skipped += 1
            continue
        if nm not in index:
            continue
        s_idx, sub_idx, _ms = index[nm]
        todo[s_idx].append((sub_idx, nm, out_path))

    if not todo:
        print(f"  [{label}] nothing to extract ({skipped} already on disk)", flush=True)
        return (0, skipped)

    out_dir = next(iter(wanted.values())).parent
    out_dir.mkdir(parents=True, exist_ok=True)

    slices = extract_fsb5_slices(bank_path)
    total = sum(len(v) for v in todo.values())
    done = 0
    extracted = 0
    errors: list[str] = []
    mode = pyfmodex.flags.MODE.OPENMEMORY | pyfmodex.flags.MODE.OPENONLY

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for s_idx, items in sorted(todo.items()):
            items.sort(key=lambda x: x[0])
            fsb = slices[s_idx]
            ex = pyfmodex.structures.CREATESOUNDEXINFO(length=len(fsb))
            snd = sys_obj.create_sound(fsb, mode, ex)
            try:
                futures = []
                BATCH = 16
                for b_start in range(0, len(items), BATCH):
                    batch = items[b_start : b_start + BATCH]
                    for sub_idx, nm, out_path in batch:
                        sub = snd.get_subsound(sub_idx)
                        wav_bytes = read_subsound_wav(sub, pyfmodex)
                        fut = pool.submit(encode_wav_to_opus, wav_bytes, out_path, bitrate, normalize_bgm)
                        futures.append((nm, fut))
                    for nm, fut in futures:
                        try:
                            fut.result()
                            extracted += 1
                        except Exception as exc:
                            errors.append(f"{nm}: {exc}")
                        done += 1
                    futures.clear()
                    if done % 128 == 0 or done == total:
                        print(f"  [{label}] {done}/{total} encoded...", flush=True)
            finally:
                snd.release()

    if errors:
        print(f"  [{label}] WARNING: {len(errors)} errors; first 5: {errors[:5]}", flush=True)
    return (extracted, skipped)


def human_phase_label(anim: str) -> str:
    """Convert Spine animation name like A_02_SlowLoop to 'A · Slow Loop'."""
    s = anim.strip()
    prefix = ""
    m = re.match(r"^([A-Za-z])_(\d+_)?(.*)$", s)
    if m and m.group(3):
        prefix = m.group(1).upper() + " · "
        s = m.group(3)
    else:
        m2 = re.match(r"^\d+_(.*)$", s)
        if m2 and m2.group(1):
            s = m2.group(1)
    s = s.replace("/", " · ").replace("_", " ")
    # Split camelCase gently (SlowLoop -> Slow Loop, SexFast -> Sex Fast)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    s = WS_RE.sub(" ", s).strip()
    if not s:
        s = anim
    return f"{prefix}{s}"


def normalize_cg_id(cg_id: str, valid_slugs: set[str], lower_map: dict[str, str]) -> str | None:
    if not cg_id:
        return None
    s = cg_id.strip()
    for suf in ("_SkeletonData_LowRes", "_SkeletonData_Double", "_SkeletonData"):
        if s.endswith(suf):
            s = s[: -len(suf)]
            break
    if s in valid_slugs:
        return s
    return lower_map.get(s.lower())


def match_anim(name: str, model_anims: list[str], lower_map: dict[str, str]) -> str | None:
    if not name:
        return None
    if name in model_anims:
        return name
    return lower_map.get(name.lower())


def pick_default_main_anim(model_anims: list[str]) -> str:
    for a in model_anims:
        al = a.lower()
        if al.startswith(SKIP_MAIN_ANIM_PREFIXES) or al.endswith(SKIP_MAIN_ANIM_SUFFIXES):
            continue
        return a
    return model_anims[0] if model_anims else ""


def extract_additional_anims(
    raw_adds: Any, main_anim: str, model_anims: list[str], anim_lower: dict[str, str]
) -> list[str]:
    if not isinstance(raw_adds, list):
        return []
    out: list[str] = []
    seen = {main_anim}
    for item in raw_adds:
        aname = ""
        is_loop = True
        if isinstance(item, dict):
            aname = str(item.get("AnimationName") or item.get("animationName") or "")
            if "IsLoop" in item:
                is_loop = bool(item["IsLoop"])
        elif isinstance(item, str):
            aname = item
        if not is_loop or not aname:
            continue
        matched = match_anim(aname, model_anims, anim_lower)
        if not matched or matched in seen:
            continue
        seen.add(matched)
        out.append(matched)
    return out


def resolve_outfit_skins(
    slug: str,
    outfit: str,
    variant: str,
    cg_settings_by_slug: dict[str, dict[str, Any]],
    model_skins: list[str],
    skin_lower: dict[str, str],
) -> list[str]:
    if len(model_skins) <= 1:
        return []
    cfg = cg_settings_by_slug.get(slug) or {}
    combos = (cfg.get("OutfitSetting") or {}).get("Combos") or []

    def filter_valid(raw_skins: list[str]) -> list[str]:
        res: list[str] = []
        for sk in raw_skins:
            m = sk if sk in model_skins else skin_lower.get(str(sk).lower())
            if m and m != "default" and m not in res:
                res.append(m)
        return res

    if outfit or variant:
        for c in combos:
            co = str(c.get("Outfit") or "")
            cv = str(c.get("Variant") or "")
            if co == outfit and (not variant or cv == variant):
                valid = filter_valid(c.get("Skins") or [])
                if valid:
                    return valid
        for c in combos:
            co = str(c.get("Outfit") or "")
            if outfit and co == outfit:
                valid = filter_valid(c.get("Skins") or [])
                if valid:
                    return valid
        # Try direct skin name match
        valid = filter_valid([s for s in (outfit, variant) if s])
        if valid:
            return valid

    return []


def default_outfit_skins(
    slug: str,
    cg_settings_by_slug: dict[str, dict[str, Any]],
    model_skins: list[str],
    skin_lower: dict[str, str],
) -> list[str]:
    if len(model_skins) <= 1:
        return []
    cfg = cg_settings_by_slug.get(slug) or {}
    combos = (cfg.get("OutfitSetting") or {}).get("Combos") or []
    for c in combos:
        valid: list[str] = []
        for sk in c.get("Skins") or []:
            m = sk if sk in model_skins else skin_lower.get(str(sk).lower())
            if m and m != "default" and m not in valid:
                valid.append(m)
        if valid:
            return valid
    for pref in ("OL", "Sweater", "Ritual", "Pajamas", "Sleep"):
        if pref in model_skins:
            return [pref]
    non_def = [s for s in model_skins if s != "default"]
    return [non_def[0]] if non_def else []


def extract_cg_events_from_node(
    node: dict[str, Any], valid_slugs: set[str], slug_lower: dict[str, str]
) -> list[tuple[str, str, Any, str, str]]:
    """
    Return list of (slug, anim, additional_anims, outfit, variant) triggered by node.
    """
    tp = node.get("$type", "").split(",")[0].split(".")[-1]
    events: list[tuple[str, str, Any, str, str]] = []
    if tp in ("PPNode_PlayCGView", "PPNode_ShowSecondaryCGView"):
        cs = node.get("CGSetting") or {}
        s = normalize_cg_id(cs.get("CGId", ""), valid_slugs, slug_lower)
        if s:
            events.append(
                (
                    s,
                    str(cs.get("Animation") or ""),
                    cs.get("AdditionalAnimations") or [],
                    str(cs.get("Outfit") or ""),
                    str(cs.get("OutfitVariant") or ""),
                )
            )
    elif tp == "PPNode_InitDualCGView":
        for slot_key in ("SlotA", "SlotB"):
            cs = node.get(slot_key) or {}
            s = normalize_cg_id(cs.get("CGId", ""), valid_slugs, slug_lower)
            if s:
                events.append(
                    (
                        s,
                        str(cs.get("Animation") or ""),
                        cs.get("AdditionalAnimations") or [],
                        str(cs.get("Outfit") or ""),
                        str(cs.get("OutfitVariant") or ""),
                    )
                )
    elif tp == "PPNode_SetDualCGAnimation":
        s = normalize_cg_id(node.get("m_FilterCGId", ""), valid_slugs, slug_lower)
        if s:
            events.append(
                (
                    s,
                    str(node.get("Animation") or ""),
                    node.get("AdditionalAnimations") or [],
                    str(node.get("Outfit") or ""),
                    str(node.get("OutfitVariant") or ""),
                )
            )
    return events


def pick_bgm_name(slug: str, bgm_index: dict[str, Any]) -> str | None:
    def exact(nm: str) -> str | None:
        return nm if nm in bgm_index else None

    if slug.startswith("HCG_"):
        return exact("BGM_H_Scene") or exact("06 BGM_TouchingMoment")
    sl = slug.lower()
    if "ritual" in sl:
        return exact("09 BGM_Church")
    if "sushi" in sl:
        return exact("07 BGM_Restaurant")
    if any(k in sl for k in ("shower", "couchsleep", "lotion", "wet")):
        return exact("08 BGM_MyRoom")
    if any(k in sl for k in ("firstmeet", "sit")):
        return exact("01 BGM_OfficeDay")
    return exact("06 BGM_TouchingMoment")


def char_prefix_for_slug(slug: str) -> str:
    sl = slug.lower()
    if "himari" in sl:
        return "himari"
    if "iori" in sl:
        return "iori"
    if "ann" in sl:
        return "Ann"
    if "ichika" in sl:
        return "Ichika"
    if "rin" in sl:
        return "rin"
    if "ting" in sl:
        return "Ting"
    return ""


def build_sfx_lookup(sfx_index: dict[str, tuple[int, int, int]]) -> dict[str, list[str]]:
    """Group SFX clip names by lowercased base name (stripping trailing _01.._05)."""
    by_base: dict[str, list[str]] = defaultdict(list)
    for nm in sorted(sfx_index.keys()):
        low = nm.lower()
        # Strip trailing spaces/numbers like " 2" only if not part of distinct variant
        base = re.sub(r"_\d+$", "", low)
        by_base[base].append(nm)
    return by_base


def get_sfx_group(sfx_by_base: dict[str, list[str]], base: str) -> list[str]:
    return sfx_by_base.get(base.lower(), [])


def resolve_action_family(slug: str, anim: str) -> str:
    cp = char_prefix_for_slug(slug)
    if not cp:
        return ""
    sl = slug.lower()
    al = (anim or "").lower()
    if "freefeeth" in sl or "foot" in sl:
        return f"{cp}_foot"
    if "freeboobsh" in sl:
        if al.startswith("b_"):
            return f"{cp}_breastLick"
        if al.startswith("c_"):
            return f"{cp}_breastBlowjob"
        return f"{cp}_breast"
    if "freemouthdoubleh" in sl:
        if "ann" in al:
            return "Ann_blowjob"
        return "iori_blowjob"
    if "blowjob" in sl or "mouth" in sl:
        if cp == "Ichika" and ("fast" in al or "deep" in al):
            return "Ichika_deepblowjob"
        return f"{cp}_blowjob"
    if "sleep" in sl:
        return f"{cp}_sleepsex"
    if "elevatorh" in sl:
        if cp == "rin":
            return "rin_elevator"
        return f"{cp}_doubleElevator"
    if "masturbate" in sl or "diy" in sl or "bathroom" in sl:
        return f"{cp}_masturbate"
    if "ride" in sl:
        if "lick" in al:
            return "Ichika_ridelick"
        return "Ichika_ridesex"
    if "vibrator" in sl:
        return "Ichika_vibrator"
    if "ring" in sl:
        return "Ichika_ring"
    if "finger" in sl:
        return f"{cp}_finger"
    if "lick" in sl:
        return f"{cp}_lick"
    if "lesbian" in sl or "double" in sl:
        return f"{cp}_lesbian"
    if "door" in sl:
        return "Ting_door"
    if "cult" in sl or "ritual" in sl:
        return f"{cp}_cult"
    if "final" in sl:
        return f"{cp}_finalMoan"
    return f"{cp}_sex"


def pick_phase_sfx(
    slug: str,
    anim: str,
    sfx_by_base: dict[str, list[str]],
    sfx_index: dict[str, tuple[int, int, int]],
) -> list[str]:
    if slug == "CG_Rin_SuShi":
        al = anim.lower()
        if "touch" in al:
            return [n for n in ("rin_sushi_surprise_01", "rin_sushi_shiver_01") if n in sfx_index]
        return []
    if not slug.startswith("HCG_"):
        return []
    cp = char_prefix_for_slug(slug)
    if not cp:
        return []
    family = resolve_action_family(slug, anim)
    al = anim.lower()

    def first_nonempty(*candidates: str) -> list[str]:
        for c in candidates:
            hits = get_sfx_group(sfx_by_base, c)
            if hits:
                # Filter out stray duplicate names ending in " 2" if clean clips exist
                clean = [h for h in hits if not h.endswith(" 2")]
                return clean if clean else hits
        return []

    if re.search(r"cumwait|after|cum_wait|finish", al):
        return first_nonempty(f"{family}_end", f"{cp}_sex_end")
    if re.search(r"cum|shoot|orgasm|climax|squirt", al):
        res = list(first_nonempty(f"{family}_shoot", f"{cp}_sex_shoot"))
        if slug.lower() == "hcg_rin_bathroom" and "SFX-Rin_Bathroom_Squirt" in sfx_index:
            res.append("SFX-Rin_Bathroom_Squirt")
        return res
    if re.search(r"insert|mouthin|pantsoff|pantyoff", al):
        res = first_nonempty(f"{family}_insert", f"{cp}_sex_insert")
        if not res and "SFX-HCG_Insert" in sfx_index:
            return ["SFX-HCG_Insert"]
        return res
    if re.search(r"fast|rapid|hard|deep", al):
        return first_nonempty(f"{family}_fast", f"{cp}_sex_fast", f"{family}_mid", f"{family}_slow")
    if re.search(r"mid|medium", al):
        return first_nonempty(f"{family}_mid", f"{family}_slow", f"{cp}_sex_mid", f"{cp}_sex_slow")
    if re.search(r"normalwait|beforesex|idle|wait|stop", al) or al in ("01_sleep", "01_normalloop"):
        return []
    if re.search(r"slow|sex|loop|pump|lick|mouth|breast|foot|masturbate|rub|stroke|struggle|slap|skirtup", al):
        if "slap" in al and "rin_elevator_slap" in sfx_index:
            return ["rin_elevator_slap"]
        return first_nonempty(f"{family}_slow", f"{cp}_sex_slow", f"{family}_mid", f"{cp}_sex_mid")
    return []


def pick_touch_sfx(
    slug: str,
    sfx_by_base: dict[str, list[str]],
    sfx_index: dict[str, tuple[int, int, int]],
) -> list[str]:
    if slug == "CG_Rin_SuShi":
        return [n for n in ("rin_sushi_shiver_01", "rin_sushi_surprise_01") if n in sfx_index]
    if not slug.startswith("HCG_"):
        return []
    cp = char_prefix_for_slug(slug)
    if not cp:
        return []
    family = resolve_action_family(slug, "")

    def grab(base: str, limit: int) -> list[str]:
        hits = get_sfx_group(sfx_by_base, base)
        clean = [h for h in hits if not h.endswith(" 2")]
        return (clean if clean else hits)[:limit]

    clips: list[str] = []
    for base, lim in (
        (f"{family}_slow", 5),
        (f"{family}_mid", 3),
        (f"{family}_fast", 3),
        (f"{family}_shoot", 1),
    ):
        for c in grab(base, lim):
            if c not in clips:
                clips.append(c)
    if not clips:
        for base, lim in (
            (f"{cp}_sex_slow", 5),
            (f"{cp}_sex_mid", 3),
            (f"{cp}_sex_fast", 3),
            (f"{cp}_sex_shoot", 1),
        ):
            for c in grab(base, lim):
                if c not in clips:
                    clips.append(c)
    return clips[:12]


ONO_ICON_MAP = {
    "icon_heart_01": "♥",
    "icon_heart_02": "💕",
    "icon_heart_03": "♡",
    "icon_heart_04": "💗",
    "icon_zzz": "Zzz",
    "icon_O": "♥",
}


def build_freeh_spec(
    slug: str,
    cfg: dict[str, Any],
    model_anims: list[str],
    anim_lower: dict[str, str],
    dur_map: dict[str, float],
    sfx_by_base: dict[str, list[str]],
    sfx_index: dict[str, tuple[int, int, int]],
    sfx_url: Any,
) -> dict[str, Any] | None:
    """Build Free H interactive spec (positions, speed stages, climax, onomatopoeia)."""
    if not slug.startswith("HCG_"):
        return None

    fh = cfg.get("FreeHSetting") or {}
    cl_cfg = cfg.get("ClimaxSetting") or {}
    cl_rules = cl_cfg.get("Rules") or []
    cl_default = cl_cfg.get("Default") or {}

    def resolve_climax_for_anims(stage_anims: list[str], pos_prefix: str) -> dict[str, Any] | None:
        stage_set = set(stage_anims)
        chosen = None
        for rule in cl_rules:
            cond_anims: set[str] = set()
            for cond in rule.get("Conditions") or []:
                for a in cond.get("Animations") or []:
                    m = match_anim(str(a), model_anims, anim_lower)
                    if m:
                        cond_anims.add(m)
            if cond_anims & stage_set:
                chosen = rule.get("Climax") or {}
                break
        cl_anim = None
        after_anim = None
        if chosen:
            trks = chosen.get("ClimaxTracks") or []
            atrks = chosen.get("AfterglowTracks") or []
            if trks:
                cl_anim = match_anim(str((trks[0] or {}).get("AnimationName") or ""), model_anims, anim_lower)
            if atrks:
                after_anim = match_anim(str((atrks[0] or {}).get("AnimationName") or ""), model_anims, anim_lower)
        if not cl_anim:
            trks = cl_default.get("ClimaxTracks") or []
            atrks = cl_default.get("AfterglowTracks") or []
            if trks:
                cl_anim = match_anim(str((trks[0] or {}).get("AnimationName") or ""), model_anims, anim_lower)
            if atrks:
                after_anim = match_anim(str((atrks[0] or {}).get("AnimationName") or ""), model_anims, anim_lower)
        if not cl_anim:
            cands = [
                a for a in model_anims
                if not a.lower().startswith(SKIP_MAIN_ANIM_PREFIXES)
                and re.search(r"cum|shoot|orgasm", a, re.I)
                and not re.search(r"wait|after|loop", a, re.I)
            ]
            if pos_prefix:
                pref = [a for a in cands if a.upper().startswith(pos_prefix + "_")]
                if pref:
                    cands = pref
            if cands:
                cl_anim = cands[0]
        if not after_anim:
            acands = [
                a for a in model_anims
                if not a.lower().startswith(SKIP_MAIN_ANIM_PREFIXES)
                and re.search(r"cumwait|aftercum|after_cum|aftersex|after", a, re.I)
            ]
            if pos_prefix:
                pref = [a for a in acands if a.upper().startswith(pos_prefix + "_")]
                if pref:
                    acands = pref
            if acands:
                after_anim = acands[0]
        if not cl_anim:
            return None
        raw_dur = float(dur_map.get(cl_anim, dur_map.get(cl_anim.lower(), 4.0)) or 4.0)
        cl_dur = round(max(2.5, min(7.0, raw_dur)), 2)
        cl_sfx = [sfx_url(sn) for sn in pick_phase_sfx(slug, cl_anim, sfx_by_base, sfx_index)]
        after_sfx = (
            [sfx_url(sn) for sn in pick_phase_sfx(slug, after_anim, sfx_by_base, sfx_index)]
            if after_anim
            else []
        )
        return {
            "anim": cl_anim,
            "afterAnim": after_anim or "",
            "duration": cl_dur,
            "sfx": cl_sfx,
            "afterSfx": after_sfx,
        }

    positions: list[dict[str, Any]] = []
    if fh.get("EnableFreeH"):
        for idx, pos in enumerate(fh.get("Positions") or []):
            ts_list = pos.get("TrackSpeeds") or []
            if not ts_list:
                continue
            stages: list[dict[str, Any]] = []
            for st in ts_list[0].get("SpeedStages") or []:
                an = match_anim(str(st.get("AnimationName") or ""), model_anims, anim_lower)
                if not an:
                    continue
                rmin = float(st.get("RangeStart", 0.0))
                rmax = float(st.get("RangeEnd", 100.0))
                smin = float(st.get("MinSpeed", 0.8))
                smax = float(st.get("MaxSpeed", 1.3))
                stages.append(
                    {
                        "min": round(rmin, 1),
                        "max": round(rmax, 1),
                        "anim": an,
                        "minSpeed": round(max(0.4, smin), 2),
                        "maxSpeed": round(max(smin, smax), 2),
                        "sfx": [sfx_url(sn) for sn in pick_phase_sfx(slug, an, sfx_by_base, sfx_index)],
                    }
                )
            if not stages:
                continue
            stages.sort(key=lambda x: (x["min"], x["max"]))
            m_pref = re.match(r"^([A-Za-z])_", stages[0]["anim"])
            pos_prefix = m_pref.group(1).upper() if m_pref else ""
            label = pos_prefix if pos_prefix else str(idx + 1)
            climax = resolve_climax_for_anims([s["anim"] for s in stages], pos_prefix)
            positions.append(
                {
                    "label": label,
                    "stages": stages,
                    "climax": climax,
                }
            )

    # Sort A, B, C naturally (game data sometimes stores B, A, C)
    if len(positions) > 1:
        # Deduplicate identical labels gracefully if needed
        seen_lbls: set[str] = set()
        if all(p["label"] in ("A", "B", "C", "D", "E") for p in positions) and len({p["label"] for p in positions}) == len(positions):
            positions.sort(key=lambda p: p["label"])
        else:
            for i, p in enumerate(positions):
                if p["label"] in seen_lbls:
                    p["label"] = str(i + 1)
                seen_lbls.add(p["label"])

    # Fallback synthesis for story HCGs with EnableFreeH == 0
    if not positions:
        clean_anims = [
            a for a in model_anims
            if not a.lower().startswith(SKIP_MAIN_ANIM_PREFIXES)
            and not a.lower().endswith(SKIP_MAIN_ANIM_SUFFIXES)
        ]
        slow_cands = [
            a for a in clean_anims
            if re.search(r"slow|sex_slow|sexslow", a, re.I)
            and not re.search(r"wait|stop|cum|after", a, re.I)
        ]
        fast_cands = [
            a for a in clean_anims
            if re.search(r"fast|sex_fast|sexfast", a, re.I)
            and not re.search(r"wait|stop|cum|after", a, re.I)
        ]
        stages = []
        if slow_cands and fast_cands:
            sa, fa = slow_cands[0], fast_cands[0]
            stages = [
                {
                    "min": 0.0,
                    "max": 50.0,
                    "anim": sa,
                    "minSpeed": 0.8,
                    "maxSpeed": 1.25,
                    "sfx": [sfx_url(sn) for sn in pick_phase_sfx(slug, sa, sfx_by_base, sfx_index)],
                },
                {
                    "min": 50.0,
                    "max": 100.0,
                    "anim": fa,
                    "minSpeed": 0.9,
                    "maxSpeed": 1.5,
                    "sfx": [sfx_url(sn) for sn in pick_phase_sfx(slug, fa, sfx_by_base, sfx_index)],
                },
            ]
        else:
            loop_cands = [
                a for a in clean_anims
                if re.search(r"loop|sex|masturbate|rub|stroke|pump|lick|mouth|breast|foot", a, re.I)
                and not re.search(r"wait|idle|cum|after|before|insert|stop", a, re.I)
            ]
            if loop_cands:
                la = loop_cands[0]
                stages = [
                    {
                        "min": 0.0,
                        "max": 100.0,
                        "anim": la,
                        "minSpeed": 0.65,
                        "maxSpeed": 1.65,
                        "sfx": [sfx_url(sn) for sn in pick_phase_sfx(slug, la, sfx_by_base, sfx_index)],
                    }
                ]
        if stages:
            climax = resolve_climax_for_anims([s["anim"] for s in stages], "")
            positions.append(
                {
                    "label": "1",
                    "stages": stages,
                    "climax": climax,
                }
            )

    if not positions:
        return None

    # Onomatopoeia pool
    ono_cfg = cfg.get("Onomatopoeia") or {}
    words: list[str] = []
    seen_words: set[str] = set()
    raw_items: list[Any] = list(ono_cfg.get("Pool") or [])
    for rule in ono_cfg.get("Rules") or []:
        raw_items.extend(rule.get("Pool") or [])
    for item in raw_items:
        wid = str((item or {}).get("Id") or "").strip() if isinstance(item, dict) else str(item or "").strip()
        if not wid:
            continue
        if wid in ONO_ICON_MAP:
            wid = ONO_ICON_MAP[wid]
        elif wid.lower().startswith("icon_"):
            continue
        if wid and wid not in seen_words:
            seen_words.add(wid)
            words.append(wid)
    if not words:
        words = ["はぁ〜", "♥", "♡"]

    return {
        "positions": positions,
        "ono": {
            "words": words,
            "fastRate": round(float(ono_cfg.get("FastRateMultiplier") or 2.0), 2),
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game-data", default=DEFAULT_GAME_DATA)
    ap.add_argument("--repo-root", default=DEFAULT_REPO_ROOT)
    ap.add_argument("--skip-extract", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    game_data = args.game_data
    repo_root = Path(args.repo_root)
    bundles_dir = os.path.join(game_data, "StreamingAssets", "aa", "StandaloneWindows64")
    sa_dir = os.path.join(game_data, "StreamingAssets")
    audio_root = repo_root / "assets" / "peepinghg2-audio"
    out_json = repo_root / "data" / "peepinghg2-scenes.json"

    # 1. Load model inventory from models-cache.json
    cache_path = repo_root / "data" / "models-cache.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    peep_models: dict[str, dict[str, Any]] = {}
    for m in cache.get("models", []):
        if m.get("game") == "peepinghg2":
            slug = m["id"].split("/", 1)[1]
            peep_models[slug] = m
    target_slugs = sorted(
        s for s in peep_models if s.startswith(("CG_", "HCG_")) and s != "CG_KeyVisual"
    )
    valid_slugs = set(target_slugs)
    slug_lower = {s.lower(): s for s in target_slugs}
    print(f"Target CG/HCG models: {len(target_slugs)} (total peepinghg2 models: {len(peep_models)})")

    # 2. Load localization tables (Shared + EN + JA)
    print("Loading localization tables...")
    shared_env = load_unity_bundle(
        os.path.join(bundles_dir, "localization-assets-shared_assets_all.bundle")
    )
    guid_to_shared: dict[str, dict[int, str]] = {}
    guid_to_coll: dict[str, str] = {}
    for obj in shared_env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        t = obj.read_typetree()
        if "m_TableCollectionNameGuidString" in t and "m_Entries" in t:
            g = t["m_TableCollectionNameGuidString"]
            guid_to_coll[g] = t.get("m_TableCollectionName", "")
            guid_to_shared[g] = {e["m_Id"]: e["m_Key"] for e in t["m_Entries"]}

    def load_lang_table(bundle_name: str, suf: str) -> dict[str, dict[int, str]]:
        env = load_unity_bundle(os.path.join(bundles_dir, bundle_name))
        out: dict[str, dict[int, str]] = {}
        for obj in env.objects:
            if obj.type.name != "MonoBehaviour":
                continue
            t = obj.read_typetree()
            if "m_TableData" in t:
                nm = t.get("m_Name", "")
                if nm.endswith(suf):
                    nm = nm[: -len(suf)]
                out[nm] = {e["m_Id"]: e["m_Localized"] for e in t["m_TableData"]}
        return out

    en_tables = load_lang_table("localization-string-tables-english_assets_all.bundle", "_en")
    ja_tables = load_lang_table("localization-string-tables-日本語_assets_all.bundle", "_ja")

    def resolve_loc(loc: Any) -> tuple[str, str, str]:
        if not isinstance(loc, dict):
            return ("", "", "")
        tr = loc.get("m_TableReference") or {}
        er = loc.get("m_TableEntryReference") or {}
        tname = str(tr.get("m_TableCollectionName") or "")
        kid = int(er.get("m_KeyId") or 0)
        guid = tname.split("GUID:", 1)[1] if tname.startswith("GUID:") else ""
        coll = guid_to_coll.get(guid, tname)
        key_str = guid_to_shared.get(guid, {}).get(kid, str(er.get("m_Key") or ""))
        en = en_tables.get(coll, {}).get(kid, "")
        ja = ja_tables.get(coll, {}).get(kid, "")
        return (key_str, en, ja)

    # 3. Load ActorSettings
    print("Loading DialogueActorSettings...")
    actor_env = load_unity_bundle(
        os.path.join(bundles_dir, "12226f6cf313a92d74a55209147a2974.bundle")
    )
    actors: dict[str, str] = {}
    for obj in actor_env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        t = obj.read_typetree()
        if "_actor" not in t:
            continue
        aid = str((t["_actor"] or {}).get("Id") or "")
        if not aid:
            continue
        chosen = ""
        for kw in t.get("_name_Keywords") or []:
            if not isinstance(kw, dict):
                continue
            for v in kw.values():
                if isinstance(v, dict) and "m_TableReference" in v:
                    _, en_val, _ = resolve_loc(v)
                    en_val = clean_text(en_val)
                    if en_val and en_val != "???" and "Protagonist" not in en_val and "{ProtagonistName}" not in str(v):
                        chosen = en_val
        if not chosen:
            _, en0, _ = resolve_loc(t.get("_name_NoKeyword"))
            chosen = clean_text(en0)
        actors[aid] = chosen

    # Special case overrides per plan
    actors["Narration"] = ""
    actors["Protagonist"] = "Protagonist"
    if not actors.get("YukiWatanabe") or actors["YukiWatanabe"] == "???":
        actors["YukiWatanabe"] = "Yuki Watanabe"
    if not actors.get("SupremeMatriach") or actors["SupremeMatriach"] == "???":
        actors["SupremeMatriach"] = "Supreme Matriarch"
    print(f"  Loaded {len(actors)} actors")

    def actor_label(aid: str) -> str:
        if not aid:
            return ""
        if aid in actors:
            return actors[aid]
        # Fallback: split CamelCase / underscores cleanly
        s = aid.replace("_", " ")
        s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
        return s.strip()

    # 4. Load character_cg_settings & gallery_stories_meta from scenes_generic_scenes_all_*
    generic_fname = next(
        (f for f in sorted(os.listdir(bundles_dir)) if f.startswith("scenes_generic") and f.endswith(".bundle")),
        None,
    )
    if not generic_fname:
        raise FileNotFoundError("Could not locate scenes_generic_scenes_all_*.bundle")
    print(f"Loading {generic_fname} (CG settings & gallery meta)...")
    generic_env = load_unity_bundle(os.path.join(bundles_dir, generic_fname))
    cg_settings_by_slug: dict[str, dict[str, Any]] = {}
    gallery_story_ids: set[str] = set()
    gallery_story_to_id: dict[str, str] = {}

    for obj in generic_env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        try:
            t = obj.read_typetree()
        except Exception:
            continue
        nm = t.get("m_Name", "")
        if nm == "character_cg_settings":
            for grp in t.get("CharacterCGSettings") or []:
                for cg in grp.get("CGSettings") or []:
                    raw_cid = str(cg.get("CGId") or "")
                    norm = normalize_cg_id(raw_cid, valid_slugs, slug_lower)
                    if norm:
                        cg_settings_by_slug[norm] = cg
                    base_no_sd = re.sub(r"_SkeletonData.*$", "", raw_cid)
                    if base_no_sd and base_no_sd not in cg_settings_by_slug:
                        cg_settings_by_slug[base_no_sd] = cg
        elif nm == "gallery_stories_meta":
            for entry in t.get("Entries") or []:
                sid = str(entry.get("StoryId") or "").strip()
                gid = str(entry.get("Id") or "").strip()
                if sid:
                    gallery_story_ids.add(sid)
                    gallery_story_to_id[sid] = gid
    print(
        f"  CG settings mapped: {sum(1 for s in target_slugs if s in cg_settings_by_slug)}/{len(target_slugs)}; "
        f"gallery StoryIds: {len(gallery_story_ids)}"
    )
    del generic_env, actor_env, shared_env
    gc.collect()

    # 5. Load all DialogueTrees
    print("Loading DialogueTrees...")
    dt_env = load_unity_bundle(os.path.join(bundles_dir, "d16205f33437f7063ba40d9fafa0422a.bundle"))
    ab = next(o.read() for o in dt_env.objects if o.type.name == "AssetBundle")
    path_by_pid = {v.asset.path_id: k for k, v in ab.m_Container}
    trees: dict[int, dict[str, Any]] = {}
    for obj in dt_env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        t = obj.read_typetree()
        s = t.get("_serializedGraph")
        if not s:
            continue
        cpath = path_by_pid.get(obj.path_id, t.get("m_Name", ""))
        base = os.path.splitext(os.path.basename(cpath))[0]
        try:
            graph = json.loads(s)
        except Exception:
            continue
        trees[obj.path_id] = {
            "pid": obj.path_id,
            "path": cpath,
            "name": base,
            "graph": graph,
            "refs": t.get("_objectReferences") or [],
        }
    print(f"  Loaded {len(trees)} DialogueTrees")

    # 6. Index FMOD banks (fast CREATESTREAM pass)
    print("Indexing FMOD banks...")
    pyfmodex = fmod_toolkit.importer.import_pyfmodex()
    sys_obj, _lock = fmod_toolkit.get_pyfmodex_system_instance(32, pyfmodex.flags.INIT_FLAGS.NORMAL)
    voice_bank_path = os.path.join(sa_dir, "Voice_ja.bank")
    sfx_bank_path = os.path.join(sa_dir, "SFX.bank")
    bgm_bank_path = os.path.join(sa_dir, "BGM.bank")

    voice_index = index_fmod_bank(sys_obj, pyfmodex, voice_bank_path)
    voice_lower = {k.lower(): k for k in voice_index}
    sfx_index = index_fmod_bank(sys_obj, pyfmodex, sfx_bank_path)
    sfx_by_base = build_sfx_lookup(sfx_index)
    bgm_index = index_fmod_bank(sys_obj, pyfmodex, bgm_bank_path)
    print(
        f"  Voice_ja: {len(voice_index)}, SFX: {len(sfx_index)}, BGM: {len(bgm_index)}"
    )

    def match_voice_key(m_key: str) -> str | None:
        if not m_key:
            return None
        if m_key in voice_index:
            return m_key
        return voice_lower.get(m_key.lower())

    # Pre-index graph node maps & outgoing edges for every tree
    tree_graphs: dict[int, tuple[dict[str, dict[str, Any]], dict[str, list[str]], list[str]]] = {}
    for pid, info in trees.items():
        g = info["graph"]
        nodes_raw = g.get("nodes") or []
        node_map: dict[str, dict[str, Any]] = {}
        for idx, n in enumerate(nodes_raw):
            nid = str(n.get("$id") if "$id" in n else idx)
            node_map[nid] = n
        edges: dict[str, list[str]] = defaultdict(list)
        for c in g.get("connections") or []:
            src = c.get("_sourceNode") or {}
            tgt = c.get("_targetNode") or {}
            sid = str(src.get("$ref")) if isinstance(src, dict) and "$ref" in src else None
            tid = str(tgt.get("$ref")) if isinstance(tgt, dict) and "$ref" in tgt else None
            if sid is not None and tid is not None and sid in node_map and tid in node_map:
                edges[sid].append(tid)
        roots: list[str] = []
        pn = g.get("primeNode")
        if isinstance(pn, dict) and "$ref" in pn and str(pn["$ref"]) in node_map:
            roots.append(str(pn["$ref"]))
        if "0" in node_map and "0" not in roots:
            roots.append("0")
        elif node_map and not roots:
            roots.append(next(iter(node_map.keys())))
        tree_graphs[pid] = (node_map, edges, roots)

    def reachable_nodes(pid: int, start_id: str, depth: int = 0, seen_trees: set[int] | None = None) -> set[tuple[int, str]]:
        if depth > 4:
            return set()
        if seen_trees is None:
            seen_trees = set()
        if pid in seen_trees:
            return set()
        node_map, edges, _roots = tree_graphs[pid]
        stack = [start_id]
        visited: set[str] = set()
        out: set[tuple[int, str]] = set()
        while stack:
            nid = stack.pop()
            if nid in visited or nid not in node_map:
                continue
            visited.add(nid)
            out.add((pid, nid))
            n = node_map[nid]
            tp = n.get("$type", "").split(",")[0].split(".")[-1]
            if tp == "SubDialogueTree":
                idx_val = ((n.get("_subTree") or {}).get("_value"))
                refs = trees[pid]["refs"]
                if isinstance(idx_val, int) and 0 <= idx_val < len(refs):
                    sub_pid = refs[idx_val].get("m_PathID")
                    if sub_pid in trees:
                        sub_roots = tree_graphs[sub_pid][2]
                        if sub_roots:
                            out.update(reachable_nodes(sub_pid, sub_roots[0], depth + 1, seen_trees | {pid}))
            for nxt in edges.get(nid, []):
                if nxt not in visited:
                    stack.append(nxt)
        return out

    # Find which trees directly (or via SubDialogueTree) reference each target slug
    slug_to_trees: dict[str, set[int]] = defaultdict(set)
    tree_direct_slugs: dict[int, set[str]] = defaultdict(set)
    for pid, info in trees.items():
        node_map, _edges, _roots = tree_graphs[pid]
        for n in node_map.values():
            for s, _a, _adds, _o, _v in extract_cg_events_from_node(n, valid_slugs, slug_lower):
                tree_direct_slugs[pid].add(s)
                slug_to_trees[s].add(pid)
    # Propagate sub-trees to parent trees
    for pid, info in trees.items():
        for r in info["refs"]:
            sub_pid = r.get("m_PathID")
            if sub_pid in tree_direct_slugs:
                for s in tree_direct_slugs[sub_pid]:
                    slug_to_trees[s].add(pid)

    def extract_lines_and_phases_from_tree(
        pid: int,
        slug: str,
        model_anims: list[str],
        anim_lower: dict[str, str],
        model_skins: list[str],
        skin_lower: dict[str, str],
        use_replay_start: bool = True,
    ) -> tuple[list[dict[str, Any]], int, int, bool, bool]:
        """
        Walk a DialogueTree starting from PPNode_GalleryReplayStart (if it reaches slug)
        or primeNode/"0", extracting ordered phases + lines for `slug`.
        Returns (phases, total_lines, voiced_lines, has_freeh, has_climax).
        """
        node_map, edges, roots = tree_graphs[pid]
        start_nodes: list[str] = []
        replay_starts = [
            nid for nid, n in node_map.items()
            if n.get("$type", "").split(",")[0].split(".")[-1] == "PPNode_GalleryReplayStart"
        ]
        found_replay = False
        if use_replay_start and replay_starts:
            for rsid in replay_starts:
                reach = reachable_nodes(pid, rsid)
                hits_slug = False
                for rpid, rnid in reach:
                    rn = tree_graphs[rpid][0][rnid]
                    for ev_s, *_ in extract_cg_events_from_node(rn, valid_slugs, slug_lower):
                        if ev_s == slug:
                            hits_slug = True
                            break
                    if hits_slug:
                        break
                if hits_slug:
                    start_nodes.append(rsid)
                    found_replay = True
                    break
        if not start_nodes:
            start_nodes = roots[:1]

        phases: list[dict[str, Any]] = []
        current_phase: dict[str, Any] | None = None
        active_cg: str | None = None
        active_anim: str = ""
        active_mix: list[str] = []
        active_skins: list[str] = []
        seen_our_cg = False
        has_freeh = False
        has_climax = False
        total_lines = 0
        voiced_lines = 0
        last_line_sig: tuple[str, str, str] | None = None
        visited: set[tuple[int, str]] = set()
        seen_line_keys: set[tuple[str, str, str]] = set()

        def open_phase(anim: str, skins: list[str], mix: list[str], label: str | None = None, is_climax: bool = False) -> dict[str, Any]:
            nonlocal current_phase
            if (
                current_phase is not None
                and current_phase["anim"] == anim
                and current_phase["skins"] == skins
                and current_phase["mix"] == mix
                and len(current_phase["lines"]) == 0
            ):
                return current_phase
            ph = {
                "label": label or human_phase_label(anim),
                "anim": anim,
                "skins": list(skins),
                "mix": list(mix),
                "lines": [],
                "_climax": is_climax,
            }
            phases.append(ph)
            current_phase = ph
            return ph

        def add_freeh_phases() -> None:
            nonlocal active_anim, has_freeh
            has_freeh = True
            cfg = cg_settings_by_slug.get(slug) or {}
            fh = cfg.get("FreeHSetting") or {}
            existing_anims = {p["anim"] for p in phases}
            added_any = False
            for pos in fh.get("Positions") or []:
                ts_list = pos.get("TrackSpeeds") or []
                if not ts_list:
                    continue
                for stage in (ts_list[0].get("SpeedStages") or []):
                    an = match_anim(str(stage.get("AnimationName") or ""), model_anims, anim_lower)
                    if not an or an in existing_anims:
                        continue
                    existing_anims.add(an)
                    active_anim = an
                    open_phase(an, active_skins, active_mix)
                    added_any = True
            if not added_any:
                # Fallback if Positions empty
                for an in model_anims:
                    al = an.lower()
                    if ("slow" in al or "fast" in al) and not al.startswith(SKIP_MAIN_ANIM_PREFIXES):
                        if an not in existing_anims:
                            existing_anims.add(an)
                            open_phase(an, active_skins, active_mix)

        def add_climax_phases() -> None:
            nonlocal active_anim, has_climax
            has_climax = True
            cfg = cg_settings_by_slug.get(slug) or {}
            cs = cfg.get("ClimaxSetting") or {}
            chosen_block = None
            for rule in cs.get("Rules") or []:
                conds = rule.get("Conditions") or []
                matched_cond = not conds
                for cond in conds:
                    anims = cond.get("Animations") or []
                    if active_anim in anims:
                        matched_cond = True
                        break
                if matched_cond:
                    chosen_block = rule.get("Climax") or {}
                    break
            if not chosen_block:
                chosen_block = cs.get("Default") or {}
            existing_anims = {p["anim"] for p in phases}
            for trk_key in ("ClimaxTracks", "AfterglowTracks"):
                tracks = chosen_block.get(trk_key) or []
                if not tracks:
                    continue
                raw_an = str((tracks[0] or {}).get("AnimationName") or "")
                an = match_anim(raw_an, model_anims, anim_lower)
                if an and an not in existing_anims:
                    existing_anims.add(an)
                    active_anim = an
                    open_phase(an, active_skins, active_mix, is_climax=(trk_key == "ClimaxTracks"))

        def walk(cur_pid: int, nid: str, depth: int) -> None:
            nonlocal active_cg, active_anim, active_mix, active_skins, seen_our_cg
            nonlocal current_phase, total_lines, voiced_lines, last_line_sig
            if depth > 4:
                return
            key = (cur_pid, nid)
            if key in visited:
                return
            nmap, edg, _rts = tree_graphs[cur_pid]
            if nid not in nmap:
                return
            visited.add(key)
            node = nmap[nid]
            tp = node.get("$type", "").split(",")[0].split(".")[-1]

            # Stop at GalleryReplayEnd only after we've seen our CG play
            if tp == "PPNode_GalleryReplayEnd" and found_replay and seen_our_cg:
                return

            if tp == "PPNode_HideCGView" and active_cg == slug:
                # Keep active_cg=None only if another CG takes over; wait — some trees hide then show climax/freeh?
                # Safer: stop appending dialogue lines after HideCGView unless our CG is re-shown.
                active_cg = None

            # Check CG view / dual CG events
            cg_events = extract_cg_events_from_node(node, valid_slugs, slug_lower)
            if cg_events:
                for ev_slug, raw_anim, raw_adds, outfit, variant in cg_events:
                    if ev_slug == slug:
                        active_cg = slug
                        seen_our_cg = True
                        m_anim = match_anim(raw_anim, model_anims, anim_lower)
                        if not m_anim:
                            m_anim = active_anim or pick_default_main_anim(model_anims)
                        active_anim = m_anim
                        # Only update mix if AdditionalAnimations provided; preserve empty if explicitly cleared on PlayCGView
                        new_mix = extract_additional_anims(raw_adds, active_anim, model_anims, anim_lower)
                        if tp == "PPNode_PlayCGView" or tp == "PPNode_InitDualCGView" or tp == "PPNode_ShowSecondaryCGView" or new_mix:
                            active_mix = new_mix
                        if outfit or variant:
                            new_skins = resolve_outfit_skins(slug, outfit, variant, cg_settings_by_slug, model_skins, skin_lower)
                            if new_skins:
                                active_skins = new_skins
                        elif not active_skins and len(model_skins) > 1:
                            active_skins = default_outfit_skins(slug, cg_settings_by_slug, model_skins, skin_lower)
                        open_phase(active_anim, active_skins, active_mix)
                        break
                else:
                    # Only switched away if this wasn't a secondary/dual slot keeping our CG active
                    if tp == "PPNode_PlayCGView":
                        active_cg = None

            elif tp == "PPNode_FreeH" and active_cg == slug:
                add_freeh_phases()

            elif tp == "PPNode_PlayCGClimax" and active_cg == slug:
                add_climax_phases()

            elif (
                ("DialogueLine" in tp)
                and active_cg == slug
                and current_phase is not None
            ):
                dl = node.get("DialogueLine") or {}
                loc = dl.get("LocalizedString") if isinstance(dl, dict) else None
                m_key, en_raw, ja_raw = resolve_loc(loc)
                en_t = clean_text(en_raw)
                ja_t = clean_text(ja_raw)
                v_match = match_voice_key(m_key)
                if en_t or ja_t or v_match:
                    # Resolve speaker
                    aid = ""
                    if isinstance(node.get("Actor"), dict):
                        aid = str(node["Actor"].get("Id") or "")
                    if not aid:
                        for pfx in (
                            "PPNode_DialogueNode_DialogueLine_",
                            "PPNode_DialogueLineWithPortrait_",
                        ):
                            if tp.startswith(pfx):
                                cand = tp[len(pfx) :]
                                if cand != "HidePortrait":
                                    aid = cand
                                break
                    spk = actor_label(aid)
                    sig = (spk, en_t, ja_t)
                    # Skip immediate back-to-back duplicate or exact repeated line in branching replay
                    if sig != last_line_sig and (v_match is not None or sig not in seen_line_keys):
                        last_line_sig = sig
                        seen_line_keys.add(sig)
                        if v_match:
                            _si, _subi, v_ms = voice_index[v_match]
                            secs = round(max(1.8, v_ms / 1000.0 + 0.45), 2)
                            voiced_lines += 1
                        else:
                            secs = round(max(2.0, min(6.5, 1.4 + len(en_t) * 0.045)), 2)
                        total_lines += 1
                        current_phase["lines"].append(
                            {
                                "speaker": spk,
                                "text": en_t,
                                "textZh": ja_t,
                                "_voice_raw": v_match or "",
                                "seconds": secs,
                            }
                        )

            elif tp == "SubDialogueTree":
                idx_val = (node.get("_subTree") or {}).get("_value")
                refs = trees[cur_pid]["refs"]
                if isinstance(idx_val, int) and 0 <= idx_val < len(refs):
                    sub_pid = refs[idx_val].get("m_PathID")
                    if sub_pid in trees:
                        sub_roots = tree_graphs[sub_pid][2]
                        if sub_roots:
                            walk(sub_pid, sub_roots[0], depth + 1)

            # Walk outgoing connections in order
            for nxt in edg.get(nid, []):
                walk(cur_pid, nxt, depth)

        walk(pid, start_nodes[0], 0)
        return (phases, total_lines, voiced_lines, has_freeh, has_climax)

    def synthesize_from_cg_settings(
        slug: str,
        model_anims: list[str],
        anim_lower: dict[str, str],
        model_skins: list[str],
        skin_lower: dict[str, str],
    ) -> list[dict[str, Any]]:
        cfg = cg_settings_by_slug.get(slug) or {}
        skins = default_outfit_skins(slug, cg_settings_by_slug, model_skins, skin_lower)
        phases: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_a in cfg.get("MainAnimations") or []:
            an = match_anim(str(raw_a), model_anims, anim_lower)
            if not an or an in seen:
                continue
            al = an.lower()
            if al.startswith(SKIP_MAIN_ANIM_PREFIXES) or al.endswith(SKIP_MAIN_ANIM_SUFFIXES):
                continue
            seen.add(an)
            phases.append(
                {
                    "label": human_phase_label(an),
                    "anim": an,
                    "skins": list(skins),
                    "mix": [],
                    "lines": [],
                    "_climax": bool(re.search(r"cum|shoot|climax", al) and "wait" not in al),
                }
            )
        # Include FreeHSetting positions if any
        fh = cfg.get("FreeHSetting") or {}
        for pos in fh.get("Positions") or []:
            ts_list = pos.get("TrackSpeeds") or []
            if not ts_list:
                continue
            for st in ts_list[0].get("SpeedStages") or []:
                an = match_anim(str(st.get("AnimationName") or ""), model_anims, anim_lower)
                if an and an not in seen:
                    seen.add(an)
                    phases.append(
                        {
                            "label": human_phase_label(an),
                            "anim": an,
                            "skins": list(skins),
                            "mix": [],
                            "lines": [],
                            "_climax": False,
                        }
                    )
        # Include Default ClimaxSetting if any
        cs = cfg.get("ClimaxSetting") or {}
        dflt = cs.get("Default") or {}
        for trk_key in ("ClimaxTracks", "AfterglowTracks"):
            trks = dflt.get(trk_key) or []
            if trks:
                an = match_anim(str((trks[0] or {}).get("AnimationName") or ""), model_anims, anim_lower)
                if an and an not in seen:
                    seen.add(an)
                    phases.append(
                        {
                            "label": human_phase_label(an),
                            "anim": an,
                            "skins": list(skins),
                            "mix": [],
                            "lines": [],
                            "_climax": (trk_key == "ClimaxTracks"),
                        }
                    )
        if not phases:
            an = pick_default_main_anim(model_anims)
            if an:
                phases.append(
                    {
                        "label": human_phase_label(an),
                        "anim": an,
                        "skins": list(skins),
                        "mix": [],
                        "lines": [],
                        "_climax": False,
                    }
                )
        return phases

    # 7. Build scene JSON for all 61 CG/HCG models
    print("Building scene timelines...")
    voice_used_map: dict[str, str] = {}
    voice_rev_map: dict[str, str] = {}
    sfx_used_map: dict[str, str] = {}
    sfx_rev_map: dict[str, str] = {}
    bgm_used_map: dict[str, str] = {}
    bgm_rev_map: dict[str, str] = {}

    wanted_voice: dict[str, Path] = {}
    wanted_sfx: dict[str, Path] = {}
    wanted_bgm: dict[str, Path] = {}

    def voice_url(raw_name: str) -> str:
        stem = sanitize_filename(raw_name, voice_used_map, voice_rev_map)
        wanted_voice[raw_name] = audio_root / "voice" / f"{stem}.opus"
        return f"/peepinghg2-audio/voice/{stem}.opus"

    def sfx_url(raw_name: str) -> str:
        stem = sanitize_filename(raw_name, sfx_used_map, sfx_rev_map)
        wanted_sfx[raw_name] = audio_root / "sfx" / f"{stem}.opus"
        return f"/peepinghg2-audio/sfx/{stem}.opus"

    def bgm_url(raw_name: str) -> str:
        stem = sanitize_filename(raw_name, bgm_used_map, bgm_rev_map)
        wanted_bgm[raw_name] = audio_root / "bgm" / f"{stem}.opus"
        return f"/peepinghg2-audio/bgm/{stem}.opus"

    scenes: dict[str, Any] = {}
    total_phases = 0
    total_lines_all = 0
    total_voiced_all = 0
    dialogue_models = 0
    fallback_models = 0

    for slug in target_slugs:
        m = peep_models[slug]
        model_id = m["id"]
        model_anims = list(m.get("animations") or [])
        anim_lower = {a.lower(): a for a in model_anims}
        model_skins = list(m.get("skins") or [])
        skin_lower = {s.lower(): s for s in model_skins}

        cands = sorted(slug_to_trees.get(slug, set()))
        non_demo = [
            p for p in cands
            if "Stories/Demo/" not in trees[p]["path"]
            and not trees[p]["name"].lower().startswith("story_test")
        ]
        pool_pids = non_demo if non_demo else cands

        best = None
        best_score = None
        for pid in pool_pids:
            info = trees[pid]
            phases, n_lines, n_voiced, has_fh, has_cl = extract_lines_and_phases_from_tree(
                pid, slug, model_anims, anim_lower, model_skins, skin_lower
            )
            if not phases:
                continue
            is_gallery = info["name"] in gallery_story_ids
            has_replay = any(
                n.get("$type", "").split(",")[0].split(".")[-1] == "PPNode_GalleryReplayStart"
                for n in tree_graphs[pid][0].values()
            )
            is_hcg = slug.startswith("HCG_")
            score = (
                1 if (is_gallery or has_replay) else 0,
                n_voiced,
                n_lines,
                1 if (is_hcg and (has_fh or has_cl)) else 0,
                len(phases),
            )
            if best_score is None or score > best_score:
                best_score = score
                best = (info, phases, n_lines, n_voiced, has_fh, has_cl)

        # If winning tree had 0 lines, still keep it for phases; otherwise fallback to cg_settings
        source = "dialogue"
        if best is None:
            phases = synthesize_from_cg_settings(slug, model_anims, anim_lower, model_skins, skin_lower)
            n_lines = 0
            n_voiced = 0
            source = "cg_settings"
            fallback_models += 1
        else:
            info, phases, n_lines, n_voiced, has_fh, has_cl = best
            dialogue_models += 1
            # Ensure FreeH models also include their FreeH loop animations if the tree missed PPNode_FreeH
            cfg = cg_settings_by_slug.get(slug) or {}
            fh = cfg.get("FreeHSetting") or {}
            if fh.get("EnableFreeH") and not has_fh:
                existing_anims = {p["anim"] for p in phases}
                dflt_skins = default_outfit_skins(slug, cg_settings_by_slug, model_skins, skin_lower)
                for pos in fh.get("Positions") or []:
                    ts_list = pos.get("TrackSpeeds") or []
                    if not ts_list:
                        continue
                    for st in ts_list[0].get("SpeedStages") or []:
                        an = match_anim(str(st.get("AnimationName") or ""), model_anims, anim_lower)
                        if an and an not in existing_anims:
                            existing_anims.add(an)
                            phases.append(
                                {
                                    "label": human_phase_label(an),
                                    "anim": an,
                                    "skins": list(dflt_skins),
                                    "mix": [],
                                    "lines": [],
                                    "_climax": False,
                                }
                            )
                # Append default climax + afterglow if not already present
                cs = cfg.get("ClimaxSetting") or {}
                dflt = cs.get("Default") or {}
                for trk_key in ("ClimaxTracks", "AfterglowTracks"):
                    trks = dflt.get(trk_key) or []
                    if trks:
                        an = match_anim(str((trks[0] or {}).get("AnimationName") or ""), model_anims, anim_lower)
                        if an and an not in existing_anims:
                            existing_anims.add(an)
                            phases.append(
                                {
                                    "label": human_phase_label(an),
                                    "anim": an,
                                    "skins": list(dflt_skins),
                                    "mix": [],
                                    "lines": [],
                                    "_climax": (trk_key == "ClimaxTracks"),
                                }
                            )

        # Ensure multi-skin models always have valid skins on every phase
        dflt_skins = default_outfit_skins(slug, cg_settings_by_slug, model_skins, skin_lower)
        cfg = cg_settings_by_slug.get(slug) or {}
        dur_map: dict[str, float] = {}
        ma_list = cfg.get("MainAnimations") or []
        md_list = cfg.get("MainAnimationDurations") or []
        for ma, md in zip(ma_list, md_list):
            if isinstance(ma, str) and isinstance(md, (int, float)):
                dur_map[ma] = float(md)
                dur_map[ma.lower()] = float(md)

        final_phases: list[dict[str, Any]] = []
        voice_tracks_unique: list[str] = []
        voice_tracks_seen: set[str] = set()

        for ph in phases:
            is_climax = bool(ph.pop("_climax", False))
            if not ph["skins"] and dflt_skins:
                ph["skins"] = list(dflt_skins)
            # Build final lines with Opus URLs
            out_lines: list[dict[str, Any]] = []
            for ln in ph["lines"]:
                v_raw = ln.pop("_voice_raw", "")
                v_url = voice_url(v_raw) if v_raw else ""
                if v_url and v_url not in voice_tracks_seen:
                    voice_tracks_seen.add(v_url)
                    voice_tracks_unique.append(v_url)
                out_lines.append(
                    {
                        "speaker": ln["speaker"],
                        "text": ln["text"],
                        "textZh": ln["textZh"],
                        "voice": v_url,
                        "seconds": ln["seconds"],
                    }
                )
            ph["lines"] = out_lines
            # Compute phase duration
            if out_lines:
                ph["seconds"] = round(max(4.0, sum(l["seconds"] for l in out_lines) + 0.5), 2)
            else:
                orig_dur = dur_map.get(ph["anim"], dur_map.get(ph["anim"].lower(), 0.0))
                if is_climax:
                    ph["seconds"] = round(max(4.5, orig_dur), 2)
                else:
                    ph["seconds"] = round(max(6.0, orig_dur), 2)
            # Attach H-scene phase SFX
            raw_sfx_list = pick_phase_sfx(slug, ph["anim"], sfx_by_base, sfx_index)
            ph["sfx"] = [sfx_url(sn) for sn in raw_sfx_list]
            final_phases.append(ph)

        # Touch SFX clips
        raw_touch = pick_touch_sfx(slug, sfx_by_base, sfx_index)
        touch_urls = [sfx_url(sn) for sn in raw_touch]

        # BGM
        raw_bgm = pick_bgm_name(slug, bgm_index)
        bgm_u = bgm_url(raw_bgm) if raw_bgm else None

        # Free H interactive spec
        freeh_spec = build_freeh_spec(
            slug, cfg, model_anims, anim_lower, dur_map, sfx_by_base, sfx_index, sfx_url
        )

        audio_tracks = voice_tracks_unique if voice_tracks_unique else list(touch_urls)
        scene_entry: dict[str, Any] = {
            "phases": final_phases,
            "bgm": bgm_u,
            "touch": touch_urls,
            "altLang": "JA",
            "censor": False,
            "source": source,
            "audio": {
                "lang": "JA",
                "tracks": audio_tracks,
            },
        }
        if freeh_spec:
            scene_entry["freeH"] = freeh_spec
        scenes[model_id] = scene_entry
        total_phases += len(final_phases)
        total_lines_all += n_lines
        total_voiced_all += n_voiced

        tree_lbl = best[0]["name"] if best else "cg_settings"
        print(
            f"  {slug:36s} src={source:11s} phases={len(final_phases):2d} "
            f"lines={n_lines:3d} voiced={n_voiced:3d} sfx_ph={sum(1 for p in final_phases if p['sfx']):2d} "
            f"touch={len(touch_urls):2d} tree={tree_lbl}"
        )

    print(
        f"\nSummary: models={len(scenes)} (dialogue={dialogue_models}, cg_settings={fallback_models}), "
        f"phases={total_phases}, lines={total_lines_all}, voiced={total_voiced_all}"
    )
    print(
        f"Unique audio referenced: voice={len(wanted_voice)}, sfx={len(wanted_sfx)}, bgm={len(wanted_bgm)}",
        flush=True,
    )

    # Free UnityPy bundles and dialogue trees before encoding thousands of Opus clips
    del dt_env, trees, tree_graphs, en_tables, ja_tables, guid_to_shared, guid_to_coll, cg_settings_by_slug, cache, peep_models
    gc.collect()

    # 8. Extract .opus audio files
    if not args.skip_extract:
        print("Extracting Opus audio from FMOD banks...", flush=True)
        ve, vs = extract_fmod_clips(
            sys_obj, pyfmodex, voice_bank_path, voice_index, wanted_voice, "48k", "voice", args.workers
        )
        se, ss = extract_fmod_clips(
            sys_obj, pyfmodex, sfx_bank_path, sfx_index, wanted_sfx, "48k", "sfx", args.workers
        )
        be, bs = extract_fmod_clips(
            sys_obj, pyfmodex, bgm_bank_path, bgm_index, wanted_bgm, "64k", "bgm", min(4, args.workers), normalize_bgm=True
        )
        print(
            f"Audio extracted: voice=+{ve} ({vs} cached), sfx=+{se} ({ss} cached), bgm=+{be} ({bs} cached)",
            flush=True,
        )

    # 9. Write JSON
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(scenes, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {out_json} ({out_json.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
