#!/srv/venv-spine/bin/python
"""
Build Peeping Dorm Manager (peepingdm) interactive ctScene + freeH timelines
and extract referenced FMOD audio (JP voice, SFX, BGM) as Opus files.

Reads:
  - Localization bundles (StoryTable_WBG/LSG/SG/DCG/EG/Tutorial, UITable)
  - DialougeDatabase_PeepingHG (sharedassets2.assets, path_id 252)
  - FMOD banks in audio_demo_assets_all_*.bundle & audio_release_assets_all_*.bundle
  - Extracted Spine 4.1 JSON skeletons in assets/peepingdm/<slug>/<slug>.json

Outputs:
  - data/peepingdm-scenes.json
  - assets/peepingdm-audio/{voice,sfx,bgm}/*.opus

Note: NEVER uses glob.glob() because "[Kimochi]" contains square brackets.
"""
from __future__ import annotations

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

sys.modules["UnityPy.UnityPyBoost"] = None
import fmod_toolkit  # MUST be imported before pyfmodex so libfmod.so loads
import pyfmodex
import UnityPy

DEFAULT_DATA_DIR = (
    "/srv/spine-assets/peepingdm/extracted/"
    "[Kimochi] Peeping Dorm Manager/Peeping Dorm Manager_Data"
)
DEFAULT_REPO_ROOT = "/root/spine-viewer"

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
NON_ASCII_RE = re.compile(r"[^A-Za-z0-9._-]+")
MULTI_US_RE = re.compile(r"_+")
GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
PROTAG_RE = re.compile(r"\{Global-Player\.ProtagonistName(?::[^}]*)?\}")

# Clean ASCII aliases for CJK SFX names inside FMOD banks.
SFX_ALIASES: dict[str, str] = {
    "02_射精": "sfx_cum",
    "03_高潮": "sfx_orgasm",
    "04_換衣服": "sfx_clothes",
    "05_撞擊聲": "sfx_impact",
    "06_口交聲": "sfx_bj",
    "17_拍照聲": "sfx_photo",
    "32_打電話給男友電話撥話以及接通": "sfx_phone_pickup",
    "35_男友被打後倒地": "sfx_punch_fall",
    "47_衣服摩擦聲": "sfx_cloth_rustle",
    "48_收銀機打開的聲音": "sfx_checkout",
    "57_巴掌打在屁股上的聲音": "sfx_slap_butt",
    "78_躲在衣櫃，撞到衣架的聲音": "sfx_coat_hanger",
    **{f"28_自慰的水聲_{i}": f"sfx_wet_{i:02d}" for i in range(1, 13)},
}

# SetTrigger("Main"/"MainCG", name) -> Spine mix animation name for B_14 rigs
B14_TRIGGER_MAP: dict[str, str] = {
    "Eye_Angry": "Eye/Angry",
    "Eye_Close": "Eye/Close",
    "Eye_Common": "Eye/Common",
    "Eye_Nervous": "Eye/Nervous",
    "Eye_Serious": "Eye/Serious",
    "Eyebrow_Angry": "Eyebrow/Angry",
    "Eyebrow_Awkward": "Eyebrow/Awkward",
    "Eyebrow_Common": "Eyebrow/Common",
    "Eyebrow_Serious": "Eyebrow/Serious",
    "Eyebrow_Shy": "Eyebrow/Shy",
    "Mouth_Awkward": "Mouth/Awkward",
    "Mouth_Close_Angry": "Mouth/Close_Angry",
    "Mouth_Close_Serious": "Mouth/Close_Serious",
    "Mouth_Close_Smile": "Mouth/Close_Smile",
    "Mouth_Common": "Mouth/Common",
    "Mouth_Shy": "Mouth/Shy",
    "Mouth_TalkAngry": "Mouth/Talk_Angry",
    "Mouth_Talk_Angry": "Mouth/Talk_Angry",
    "Mouth_Talk_Serious": "Mouth/Talk_Serious",
    "Mouth_Talk_Smile": "Mouth/Talk_smile",
    "Shaking": "Shaking/Shaking",
}

ACTOR_FALLBACK_NAMES: dict[str, str] = {
    "Protagonist": "Protagonist",
    "WellBehavedGirl": "Akizuki Misaki",
    "LiveStreamGirl": "Uehara Mirai",
    "WellBehavedGirlBoyfriend": "Inoue Akira",
    "SupermarketGyaru": "Ms. Mango",
    "DramaClubGirl": "Takanashi Otohime",
    "ExhibitionistGirl": "Kinoshita Yuri",
    "HentaiClubKeeper": "Meshu Kenmo",
    "HentaiClubInfoProvider": "Inui Masahiro",
    "HentaiClubMentor": "TakaKazu",
    "FormerTenant": "Mitsui Aya",
    "FormerDormitoryAttendant": "Meshu Dan",
    "Unknown": "???",
    "Television": "TV",
    "System": "System",
    "ExhibitionistGirlDog": "Kuro",
    "Kuro": "Kuro",
}

BGM_BY_MODEL: dict[str, str] = {
    "CG_B_14_Live": "BGM_LiveStream_Normal",
    "CG_B_14_Sex": "BGM_LiveStream_Adult",
    "CG_B_15": "BGM_LiveStream_Adult",
    "CG_B_16": "BGM_LiveStream_Adult",
    "CG_B_12": "BGM_Market",
    "CG_C_02": "BGM_Market",
    "CG_D_01": "BGM_School",
    "CG_E_01": "BGM_Park_Night",
    "CG_A_13": "BGM_Conflict",
    "CG_A_14": "BGM_Conflict",
    "CG_B_14_Angry": "BGM_Conflict",
    "CG_AB_01": "BGM_Bar",
    "CG_AB_02": "BGM_Bar",
}

# Standard story CG configurations: (conversation_ids, options)
STANDARD_CGS: dict[str, dict[str, Any]] = {
    "CG_A_01": {"convs": [6, 7], "prefix": "CG_A_01_", "girl": "Misaki", "mix": ["Glass/Show"]},
    "CG_A_02": {
        "convs": [91, 92, 93], "prefix": "CG_A_02_Sex_", "girl": "Misaki",
        "mix": ["Man/Show"], "skins": ["Underwear_1"],
    },
    "CG_A_03": {
        "convs": [138, 139, 140], "prefix": "CG_A_03_Blowjob_", "girl": "Misaki",
        "mix": ["glasses/glasses_show", "man/man_show"], "oral": True,
    },
    "CG_A_04": {
        "convs": [96, 97, 98], "prefix": "CG_A_04_", "girl": "Misaki",
        "mix": ["Man/Show"],
    },
    "CG_A_05": {
        "convs": [102, 103, 104], "prefix": "CG_A_05_Sex_", "girl": "Misaki",
        "mix": ["Man/Show"],
    },
    "CG_A_05_Face": {
        "convs": [102, 103, 104], "prefix": "CG_A_05_Sex_", "girl": "Misaki",
        "mix": ["Face/Face_Sweat", "Sweat/Act", "Glass/Show", "Shock_Spike/Spike_Hide"],
        "climax_mix": ["Face/Face_Shock", "Sweat/Act", "Glass/Show", "Shock_Spike/Spike_Shaking"],
    },
    "CG_A_06": {"convs": [24, 80], "prefix": "CG_A_06_", "girl": "Misaki", "mix": []},
    "CG_A_09": {
        "convs": [107, 108, 109], "prefix": "CG_A_09_", "girl": "Misaki",
        "mix": ["BoyFriendDisplay/Show"],
    },
    "CG_A_13": {
        "convs": [119, 120, 121, 122, 130], "prefix": "CG_A_13_", "girl": "Misaki",
        "mix": ["Glass/Show"],
    },
    "CG_A_14": {
        "convs": [124, 125, 126, 128, 129], "prefix": "CG_A_14_", "girl": "Misaki",
        "mix": ["BF_Face/BF_Shock", "BF_Loop/BF_Trembling"],
        "climax_mix": ["BF_Face/BF_Cry", "BF_Loop/BF_Trembling", "BF_Loop/BF_Snot"],
    },
    "CG_A_15": {"convs": [145, 146, 148], "prefix": "CG_A_15_", "girl": "Misaki", "mix": []},
    "CG_B_02": {
        "convs": [166, 167, 168], "prefix": "CG_B_02_Sex_", "girl": "Mirai",
        "mix": [], "skins": ["Underwear_1"],
    },
    "CG_B_03": {"convs": [190, 191, 192], "prefix": "CG_B_03_Sex_", "girl": "Mirai", "mix": []},
    "CG_B_04": {
        "convs": [172, 173, 174], "prefix": "CG_B_04_", "girl": "Mirai",
        "mix": ["Man/Show"],
    },
    "CG_B_05": {
        "convs": [178, 179, 180], "prefix": "CG_B_05_Sex_", "girl": "Mirai",
        "anim_slow": "0_Fuckloop-emo1", "anim_fast": "0_Fuckloop-emo2",
        "anim_cum": "1_Cum", "anim_after": "2_AfterCum",
        "mix": ["Man/Show"],
    },
    "CG_B_05_Face": {
        "convs": [178, 179, 180], "prefix": "CG_B_05_Sex_", "girl": "Mirai",
        "anim_slow": "0_Fuckloop-emo1", "anim_fast": "0_Fuckloop-emo2",
        "anim_cum": "1_Cum", "anim_after": "2_AfterCum",
        "mix": [],
    },
    "CG_B_06": {
        "convs": [252, 253, 254, 255], "prefix": "CG_B_06_Sex_", "girl": "Mirai",
        "mix": ["WaterAni/WaterAni", "Face/FaceA_FuckLoop"],
        "fast_mix": ["WaterAni/WaterAni", "Face/FaceB_FuckBeforeCum"],
        "climax_mix": ["WaterAni/WaterAni", "Face/FaceB_Cum"],
        "after_mix": ["WaterAni/WaterAni", "Face/FaceA_AfterCum"],
    },
    "CG_B_09": {
        "convs": [184, 186, 187], "prefix": "CG_B_09_", "girl": "Mirai",
        "mix": ["Man/Show"],
    },
    "CG_B_11": {"convs": [234, 235, 236], "prefix": "CG_B_11_", "girl": "Mirai", "mix": [], "oral": True},
    "CG_B_12": {"convs": [240, 242, 243, 244], "prefix": "CG_B_12_", "girl": "Mirai", "mix": []},
    "CG_B_13": {"convs": [260, 241, 261, 262], "prefix": "CG_B_13_", "girl": "Mirai", "mix": []},
    "CG_B_17": {"convs": [256, 257, 258], "prefix": "CG_B_17_", "girl": "Mirai", "mix": []},
    "CG_E_01": {"convs": [284, 285, 286, 287], "prefix": "CG_E_01_", "girl": "Yuri", "mix": []},
}


def clean_text(s: str) -> str:
    if not s:
        return ""
    s = PROTAG_RE.sub("Protagonist", s)
    s = TAG_RE.sub("", s)
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = WS_RE.sub(" ", s).strip()
    return s


def ascii_stem(name: str, is_sfx: bool = False) -> str:
    if is_sfx and name in SFX_ALIASES:
        return SFX_ALIASES[name]
    s = NON_ASCII_RE.sub("_", name.strip())
    s = MULTI_US_RE.sub("_", s).strip("._-")
    if not s or any(ord(c) > 127 for c in name):
        h = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        s = (s[:64] + "_" if s else "clip_") + h
    return s


def load_localization(aa_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    def load_bundle_tables(prefix: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for fn in sorted(os.listdir(aa_dir)):
            if fn.startswith(prefix) and fn.endswith(".bundle"):
                env = UnityPy.load(str(aa_dir / fn))
                for obj in env.objects:
                    if obj.type.name == "MonoBehaviour":
                        try:
                            t = obj.read_typetree()
                            nm = t.get("m_Name", "")
                            if nm:
                                out[nm] = t
                        except Exception:
                            pass
        return out

    shared = load_bundle_tables("localization-assets-shared")
    en_tabs = load_bundle_tables("localization-string-tables-english")
    ja_tabs = load_bundle_tables("localization-string-tables-日本語")

    en_map: dict[str, str] = {}
    ja_map: dict[str, str] = {}
    for sname, st in shared.items():
        base = sname.replace(" Shared Data", "")
        id_to_key = {e["m_Id"]: e["m_Key"] for e in st.get("m_Entries", [])}
        en_t = en_tabs.get(f"{base}_en", {})
        ja_t = ja_tabs.get(f"{base}_ja", {})
        for e in en_t.get("m_TableData", []):
            k = id_to_key.get(e["m_Id"])
            if k:
                en_map[k] = clean_text(e.get("m_Localized", ""))
        for e in ja_t.get("m_TableData", []):
            k = id_to_key.get(e["m_Id"])
            if k:
                ja_map[k] = clean_text(e.get("m_Localized", ""))
    return en_map, ja_map


class BinReader:
    def __init__(self, b: bytes):
        self.b = b
        self.o = 0

    def align(self) -> None:
        if self.o % 4:
            self.o += 4 - (self.o % 4)

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.b, self.o)[0]
        self.o += 4
        return v

    def string(self) -> str:
        n = self.i32()
        if n < 0 or self.o + n > len(self.b):
            raise ValueError(f"Bad string length {n} at offset {self.o - 4}")
        s = self.b[self.o : self.o + n].decode("utf-8", "replace")
        self.o += n
        self.align()
        return s

    def skip(self, n: int) -> None:
        self.o += n

    def fields(self) -> dict[str, str]:
        out: dict[str, str] = {}
        cnt = self.i32()
        for _ in range(cnt):
            t = self.string()
            v = self.string()
            self.i32()  # FieldType
            self.string()  # typeString
            out[t] = v
        return out


def parse_dialogue_db(data_dir: Path, en_map: dict[str, str]) -> tuple[dict[int, str], dict[int, dict[str, Any]]]:
    env = UnityPy.load(str(data_dir / "sharedassets2.assets"))
    raw = None
    for obj in env.objects:
        if obj.path_id == 252 and obj.type.name == "MonoBehaviour":
            raw = obj.get_raw_data()
            break
    if raw is None:
        raise RuntimeError("DialougeDatabase_PeepingHG (sharedassets2.assets pid=252) not found")

    r = BinReader(raw)
    r.skip(28)
    for _ in range(5):
        r.string()
    r.skip(r.i32() * 28)
    r.i32()  # baseID

    actors: dict[int, str] = {}
    for _ in range(r.i32()):
        aid = r.i32()
        f = r.fields()
        r.skip(12)
        r.skip(r.i32() * 12)
        r.skip(12)
        r.skip(r.i32() * 12)
        loc_key = f.get("LocalizationGuid", "")
        raw_name = f.get("Name", "")
        disp = en_map.get(loc_key) or ACTOR_FALLBACK_NAMES.get(raw_name) or raw_name or "???"
        if loc_key == "CharacterName_Unkown" or disp == "CharacterName_Unkown":
            disp = "???"
        actors[aid] = disp

    # Items, Locations, Variables
    for _ in range(3):
        for _ in range(r.i32()):
            r.i32()
            r.fields()

    convs: dict[int, dict[str, Any]] = {}
    n_conv = r.i32()
    for _ in range(n_conv):
        cid = r.i32()
        cf = r.fields()
        r.skip(40)
        r.string()
        r.string()
        r.string()
        r.skip(40)
        r.string()
        entries: dict[int, dict[str, Any]] = {}
        for _ in range(r.i32()):
            eid = r.i32()
            ef = r.fields()
            r.i32()  # conversationID
            r.skip(4)  # isRoot, isGroup
            r.string()  # nodeColor
            r.skip(4)
            r.i32()
            r.string()  # falseConditionAction
            r.i32()  # conditionPriority
            nl = r.i32()
            links: list[tuple[int, int]] = []
            for _ in range(nl):
                _oc, _od, dc, dd, _isc, _pr = (
                    r.i32(), r.i32(), r.i32(), r.i32(), r.i32(), r.i32()
                )
                links.append((dc, dd))
            cond = r.string()
            script = r.string()
            nc = r.i32()
            if nc != 0:
                raise RuntimeError(f"Unexpected UnityEvent calls={nc} in conv {cid} entry {eid}")
            r.skip(16)
            entries[eid] = {
                "id": eid,
                "fields": ef,
                "links": links,
                "cond": cond,
                "script": script,
            }
        for _ in range(r.i32()):
            r.string()
            r.skip(32)
        r.skip(12)
        convs[cid] = {"id": cid, "title": cf.get("Title", ""), "entries": entries}

    if r.o > len(raw):
        raise RuntimeError(f"Parser overran DialogueDatabase buffer: {r.o} > {len(raw)}")
    print(f"Parsed DialogueDatabase: {len(actors)} actors, {len(convs)} conversations (off={r.o}/{len(raw)})")
    return actors, convs


def walk_conversation(conv: dict[str, Any]) -> list[dict[str, Any]]:
    """Follow main outgoingLinks inside one conversation in narrative order."""
    entries = conv["entries"]
    if not entries:
        return []
    cid = conv["id"]
    visited: set[int] = set()
    ordered: list[dict[str, Any]] = []

    def dfs(eid: int) -> None:
        if eid in visited or eid not in entries:
            return
        visited.add(eid)
        e = entries[eid]
        ordered.append(e)
        local_links = [dd for dc, dd in e["links"] if dc == cid and dd in entries and dd not in visited]
        if local_links:
            # Follow first branch deeply first (linear scenes have 1 link; choices stay ordered)
            for dd in local_links:
                dfs(dd)

    start_id = 0 if 0 in entries else min(entries)
    dfs(start_id)
    # Include any disconnected entries carrying LocalizationGuids in ascending ID order
    for eid in sorted(entries):
        if eid not in visited:
            loc = entries[eid]["fields"].get("LocalizationGuid", "")
            if loc and not GUID_RE.match(loc):
                ordered.append(entries[eid])
    return ordered


def extract_fsb5_slices(raw: bytes) -> list[bytes]:
    slices: list[bytes] = []
    pos = 0
    while True:
        off = raw.find(b"FSB5", pos)
        if off < 0 or off + 60 > len(raw):
            break
        _ver, _ns, shdr_size, name_size, data_size = struct.unpack_from("<5I", raw, off + 4)
        end = off + 60 + shdr_size + name_size + data_size
        if end <= len(raw) and shdr_size + name_size + data_size > 0:
            slices.append(raw[off:end])
            pos = end
        else:
            pos = off + 4
    return slices


def read_subsound_wav(sub: Any) -> bytes:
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


def encode_wav_to_opus(wav_bytes: bytes, out_path: Path, bitrate: str, normalize: bool = False) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".opus.tmp")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "wav", "-i", "pipe:0"]
    if normalize:
        cmd.extend(["-af", "loudnorm=I=-15:TP=-1.5:LRA=11"])
    cmd.extend(["-c:a", "libopus", "-b:a", bitrate, "-vbr", "on", "-f", "opus", str(tmp_path)])
    proc = subprocess.run(cmd, input=wav_bytes, capture_output=True)
    if proc.returncode != 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed for {out_path.name}: {proc.stderr.decode('utf-8', 'replace')}")
    tmp_path.replace(out_path)


class FmodLibrary:
    """In-memory index of all FSB5 slices across both demo & release FMOD bank bundles."""

    def __init__(self, aa_dir: Path):
        self.sys_obj = pyfmodex.System()
        self.sys_obj.init(maxchannels=32, flags=pyfmodex.flags.INIT_FLAGS.NORMAL)
        self.slices: list[bytes] = []
        self.clips: dict[str, tuple[int, int, int, str]] = {}  # name -> (slice_i, sub_i, ms, bank)

        mode = pyfmodex.flags.MODE.OPENMEMORY | pyfmodex.flags.MODE.CREATESTREAM
        for fn in sorted(os.listdir(aa_dir)):
            if not (fn.startswith("audio_") and fn.endswith(".bundle")):
                continue
            env = UnityPy.load(str(aa_dir / fn))
            for obj in env.objects:
                if obj.type.name != "TextAsset":
                    continue
                d = obj.read()
                bname = d.m_Name
                raw = (
                    d.m_Script.encode("utf-8", "surrogateescape")
                    if isinstance(d.m_Script, str)
                    else bytes(d.m_Script)
                )
                for fsb in extract_fsb5_slices(raw):
                    s_idx = len(self.slices)
                    self.slices.append(fsb)
                    ex = pyfmodex.structures.CREATESOUNDEXINFO(length=len(fsb))
                    snd = self.sys_obj.create_sound(fsb, mode, ex)
                    try:
                        for i in range(snd.num_subsounds):
                            sub = snd.get_subsound(i)
                            nm = sub.name.decode("utf-8", "replace") if isinstance(sub.name, bytes) else sub.name
                            ms = int(sub.get_length(pyfmodex.enums.TIMEUNIT.MS))
                            if nm and nm not in self.clips:
                                self.clips[nm] = (s_idx, i, ms, bname)
                    finally:
                        snd.release()

        self.clips_lower = {k.lower(): k for k in self.clips}
        print(f"Indexed FMOD library: {len(self.slices)} FSB5 chunks, {len(self.clips)} unique clips")

    def resolve_ja_voice(self, *keys: str) -> str | None:
        for raw_k in keys:
            if not raw_k:
                continue
            k = raw_k.strip()
            cands = [k]
            if not k.startswith("JA_"):
                cands.append("JA_" + k)
            # Zero-pad / unpad trailing numeric segment
            m = re.match(r"^(.*_)(\d+)$", k)
            if m:
                pref, num = m.group(1), m.group(2)
                n_int = int(num)
                for alt_n in (str(n_int), f"{n_int:02d}"):
                    cands.append(f"JA_{pref}{alt_n}")
            # Known typos in game FMOD banks
            for c in list(cands):
                if "Horny" in c:
                    cands.append(c.replace("Horny", "Homy"))
                if "Talk_Smile" in c:
                    cands.append(c.replace("Talk_Smile", "Talk_smile"))
            for c in cands:
                if c in self.clips:
                    return c
                lc = c.lower()
                if lc in self.clips_lower:
                    return self.clips_lower[lc]
        return None

    def duration_sec(self, name: str | None) -> float:
        if not name or name not in self.clips:
            return 0.0
        return self.clips[name][2] / 1000.0

    def extract_clips(self, targets: dict[str, tuple[Path, str, bool]], max_workers: int = 8) -> tuple[int, int]:
        """targets: clip_name -> (out_opus_path, bitrate, normalize)."""
        by_slice: dict[int, list[tuple[int, str, Path, str, bool]]] = defaultdict(list)
        skipped = 0
        for clip_name, (out_path, bitrate, norm) in sorted(targets.items()):
            if out_path.is_file() and out_path.stat().st_size > 0:
                skipped += 1
                continue
            if clip_name not in self.clips:
                continue
            s_idx, sub_idx, _ms, _bn = self.clips[clip_name]
            by_slice[s_idx].append((sub_idx, clip_name, out_path, bitrate, norm))

        if not by_slice:
            return (0, skipped)

        mode = pyfmodex.flags.MODE.OPENMEMORY | pyfmodex.flags.MODE.OPENONLY
        extracted = 0
        jobs = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for s_idx, items in sorted(by_slice.items()):
                fsb = self.slices[s_idx]
                ex = pyfmodex.structures.CREATESOUNDEXINFO(length=len(fsb))
                snd = self.sys_obj.create_sound(fsb, mode, ex)
                try:
                    for sub_idx, clip_name, out_path, bitrate, norm in items:
                        sub = snd.get_subsound(sub_idx)
                        wav = read_subsound_wav(sub)
                        jobs.append(pool.submit(encode_wav_to_opus, wav, out_path, bitrate, norm))
                finally:
                    snd.release()
            for fut in as_completed(jobs):
                fut.result()
                extracted += 1
        return (extracted, skipped)

    def close(self) -> None:
        self.sys_obj.release()


def load_skeleton_meta(repo_root: Path, slug: str) -> dict[str, Any]:
    js = json.loads((repo_root / "assets" / "peepingdm" / slug / f"{slug}.json").read_text(encoding="utf-8"))
    anims_raw = js.get("animations") or {}
    anims = list(anims_raw.keys())
    skins_raw = js.get("skins") or []
    skins = [s.get("name", "") for s in skins_raw] if isinstance(skins_raw, list) else list(skins_raw.keys())
    return {
        "anims": anims,
        "anim_set": set(anims),
        "anim_lower": {a.lower(): a for a in anims},
        "skins": skins,
        "skin_set": set(skins),
    }


def pick_anim(meta: dict[str, Any], *cands: str) -> str:
    for c in cands:
        if c in meta["anim_set"]:
            return c
        lc = c.lower()
        if lc in meta["anim_lower"]:
            return meta["anim_lower"][lc]
    return ""


def filter_mix(meta: dict[str, Any], items: list[str]) -> list[str]:
    out: list[str] = []
    for it in items:
        m = pick_anim(meta, it)
        if m and m not in out:
            out.append(m)
    return out


def filter_skins(meta: dict[str, Any], items: list[str]) -> list[str]:
    return [s for s in items if s in meta["skin_set"]]


def estimate_seconds(en_text: str, voice_sec: float) -> float:
    if voice_sec > 0.1:
        return round(max(1.8, voice_sec + 0.35), 2)
    return round(max(2.0, min(6.5, 1.4 + len(en_text) * 0.045)), 2)


def main() -> None:
    data_dir = Path(DEFAULT_DATA_DIR)
    aa_dir = data_dir / "StreamingAssets" / "aa" / "StandaloneWindows64"
    repo_root = Path(DEFAULT_REPO_ROOT)
    audio_root = repo_root / "assets" / "peepingdm-audio"
    (audio_root / "voice").mkdir(parents=True, exist_ok=True)
    (audio_root / "sfx").mkdir(parents=True, exist_ok=True)
    (audio_root / "bgm").mkdir(parents=True, exist_ok=True)

    en_map, ja_map = load_localization(aa_dir)
    actors, convs = parse_dialogue_db(data_dir, en_map)
    fmod = FmodLibrary(aa_dir)

    # Track audio clips to extract: clip_name -> (out_path, bitrate, normalize)
    audio_jobs: dict[str, tuple[Path, str, bool]] = {}
    clip_url_cache: dict[tuple[str, str], str] = {}

    def use_audio(kind: str, clip_name: str | None) -> str:
        if not clip_name or clip_name not in fmod.clips:
            return ""
        ck = (kind, clip_name)
        if ck in clip_url_cache:
            return clip_url_cache[ck]
        stem = ascii_stem(clip_name, is_sfx=(kind == "sfx"))
        out_path = audio_root / kind / f"{stem}.opus"
        bitrate = "96k" if kind == "bgm" else "64k"
        audio_jobs[clip_name] = (out_path, bitrate, kind == "bgm")
        url = f"/peepingdm-audio/{kind}/{stem}.opus"
        clip_url_cache[ck] = url
        return url

    def entry_voice_key(entry: dict[str, Any]) -> str | None:
        seq = entry["fields"].get("Sequence", "")
        m = re.search(r"Voice_PlayCharacterAudio\(([^)]+)\)", seq)
        if m:
            v = fmod.resolve_ja_voice(m.group(1).strip().strip('"'))
            if v:
                return v
        sc = entry["script"] + ";" + entry["fields"].get("ScriptOnConversationLineEnd", "")
        m2 = re.search(r'PlayVoice\("([^"]+)"\)', sc)
        if m2:
            v = fmod.resolve_ja_voice(m2.group(1).strip())
            if v:
                return v
        loc = entry["fields"].get("LocalizationGuid", "")
        if loc and not GUID_RE.match(loc):
            return fmod.resolve_ja_voice(loc)
        return None

    def entry_sfx_urls(entry: dict[str, Any]) -> list[str]:
        sc = entry["script"] + ";" + entry["fields"].get("ScriptOnConversationLineEnd", "")
        out: list[str] = []
        mapping = {
            "HitCoatHanger": "78_躲在衣櫃，撞到衣架的聲音",
            "PhoneCall_PickUp": "32_打電話給男友電話撥話以及接通",
            "Step": "35_男友被打後倒地",
            "PunchAndFallDown": "35_男友被打後倒地",
            "Checkout": "48_收銀機打開的聲音",
            "TakeAPhoto": "17_拍照聲",
        }
        for key, clip in mapping.items():
            if key in sc:
                u = use_audio("sfx", clip)
                if u and u not in out:
                    out.append(u)
        return out

    def make_line(
        speaker: str,
        en_text: str,
        ja_text: str,
        voice_clip: str | None,
        sfx_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        v_url = use_audio("voice", voice_clip) if voice_clip else ""
        dur = estimate_seconds(en_text, fmod.duration_sec(voice_clip))
        return {
            "speaker": speaker,
            "text": en_text,
            "textZh": ja_text,
            "voice": v_url,
            "seconds": dur,
            "sfx": list(sfx_urls) if sfx_urls else [],
        }

    def lines_from_convs(
        conv_ids: list[int],
        loc_prefix: str | None = None,
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Return [(raw_entry, line_dict), ...] from ordered conversations."""
        out: list[tuple[dict[str, Any], dict[str, Any]]] = []
        seen_locs: set[str] = set()
        for cid in conv_ids:
            conv = convs.get(cid)
            if not conv:
                continue
            for e in walk_conversation(conv):
                loc = e["fields"].get("LocalizationGuid", "").strip()
                if not loc or GUID_RE.match(loc):
                    continue
                if loc_prefix and not loc.startswith(loc_prefix):
                    continue
                if loc in seen_locs:
                    continue
                en_t = en_map.get(loc, "")
                ja_t = ja_map.get(loc, "")
                if not en_t and not ja_t:
                    continue
                seen_locs.add(loc)
                aid = int(e["fields"].get("Actor", "0") or 0)
                speaker = actors.get(aid, "???")
                vc = entry_voice_key(e)
                s_urls = entry_sfx_urls(e)
                out.append((e, make_line(speaker, en_t, ja_t, vc, s_urls)))
        return out

    def split_standard_phases(
        pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Split lines into (slow, fast, climax, afterglow) using SetFloat(CG_ThrustingSpeed)."""
        slow: list[dict[str, Any]] = []
        fast: list[dict[str, Any]] = []
        climax: list[dict[str, Any]] = []
        after: list[dict[str, Any]] = []
        stage = 0  # 0=slow, 1=fast, 2=climax, 3=after
        for e, ln in pairs:
            sc = e["script"] + ";" + e["fields"].get("ScriptOnConversationLineEnd", "")
            m_sp = re.search(r'SetFloat\("MainCG",\s*"CG_ThrustingSpeed",\s*([0-9.]+)\)', sc)
            if m_sp:
                sp = float(m_sp.group(1))
                if sp >= 2.0 and stage < 2:
                    stage = 2
                elif sp >= 1.25 and stage < 1:
                    stage = 1
            elif stage == 2 and len(climax) >= 2:
                stage = 3
            if stage == 0:
                slow.append(ln)
            elif stage == 1:
                fast.append(ln)
            elif stage == 2:
                climax.append(ln)
            else:
                after.append(ln)
        # Ensure climax & afterglow feel balanced if no speed=2 trigger existed
        if not fast and not climax and len(slow) >= 6:
            cut1 = max(1, int(len(slow) * 0.45))
            cut2 = max(cut1 + 1, int(len(slow) * 0.78))
            cut3 = max(cut2 + 1, int(len(slow) * 0.90))
            slow, fast, climax, after = slow[:cut1], slow[cut1:cut2], slow[cut2:cut3], slow[cut3:]
        elif not climax and len(fast) >= 3:
            climax = fast[-2:]
            fast = fast[:-2]
        elif not after and len(climax) >= 4:
            after = climax[2:]
            climax = climax[:2]
        return slow, fast, climax, after

    def make_phase(
        label: str,
        anim: str,
        speed: float,
        lines: list[dict[str, Any]],
        sfx_urls: list[str],
        skins: list[str] | None = None,
        mix: list[str] | None = None,
        fallback_sec: float = 6.0,
    ) -> dict[str, Any]:
        sec = round(max(fallback_sec, sum(l["seconds"] for l in lines) + 0.5), 2) if lines else fallback_sec
        return {
            "label": label,
            "anim": anim,
            "speed": speed,
            "seconds": sec,
            "skins": list(skins) if skins else [],
            "mix": list(mix) if mix else [],
            "lines": lines,
            "sfx": list(sfx_urls),
        }

    # Pre-register core H-SFX clips
    sfx_impact = use_audio("sfx", "05_撞擊聲")
    sfx_bj = use_audio("sfx", "06_口交聲")
    sfx_cum = use_audio("sfx", "02_射精")
    sfx_orgasm = use_audio("sfx", "03_高潮")
    sfx_clothes = use_audio("sfx", "04_換衣服")
    sfx_slap = use_audio("sfx", "57_巴掌打在屁股上的聲音")
    sfx_wet_clips = [use_audio("sfx", f"28_自慰的水聲_{i}") for i in range(1, 5)]
    sfx_wet_clips = [u for u in sfx_wet_clips if u]

    ono_words = [
        en_map.get(f"GenericMoan_{i}", "") for i in range(1, 6) if en_map.get(f"GenericMoan_{i}", "")
    ] or ["Ahh~❤", "Mmn~❤", "Ngh~❤", "Haa...❤"]

    def std_freeh(
        positions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {"positions": positions, "ono": {"words": ono_words}}

    def simple_pos(
        label: str,
        loop_anim: str,
        cum_anim: str,
        after_anim: str,
        loop_sfx: list[str],
        cum_sfx: list[str],
        after_sfx: list[str] | None = None,
        fast_anim: str | None = None,
    ) -> dict[str, Any]:
        stages = [
            {"min": 0, "max": 49, "anim": loop_anim, "minSpeed": 0.7, "maxSpeed": 1.25, "sfx": loop_sfx},
            {"min": 50, "max": 100, "anim": fast_anim or loop_anim, "minSpeed": 1.35, "maxSpeed": 2.2, "sfx": loop_sfx},
        ]
        climax = {
            "anim": cum_anim,
            "afterAnim": after_anim,
            "duration": 4.2,
            "sfx": cum_sfx,
            "afterSfx": after_sfx or [],
        } if cum_anim else None
        return {"label": label, "stages": stages, "climax": climax}

    scenes: dict[str, Any] = {}

    def finalize_scene(
        slug: str,
        phases: list[dict[str, Any]],
        touch_sfx: list[str],
        freeh: dict[str, Any] | None = None,
        source: str = "dialogue",
    ) -> None:
        meta = load_skeleton_meta(repo_root, slug)
        # Strict validation against real skeleton JSON
        clean_phases: list[dict[str, Any]] = []
        voice_tracks: list[str] = []
        seen_v: set[str] = set()
        for ph in phases:
            if ph["anim"] not in meta["anim_set"]:
                raise RuntimeError(f"{slug}: invalid phase anim {ph['anim']!r} (valid: {meta['anims']})")
            ph["mix"] = [m for m in ph["mix"] if m in meta["anim_set"]]
            ph["skins"] = [s for s in ph["skins"] if s in meta["skin_set"]]
            for ln in ph["lines"]:
                if ln.get("voice") and ln["voice"] not in seen_v:
                    seen_v.add(ln["voice"])
                    voice_tracks.append(ln["voice"])
            clean_phases.append(ph)
        if not clean_phases:
            raise RuntimeError(f"{slug}: produced 0 phases")
        if freeh:
            for pos in freeh.get("positions", []):
                for st in pos.get("stages", []):
                    if st["anim"] not in meta["anim_set"]:
                        raise RuntimeError(f"{slug}: invalid freeH stage anim {st['anim']!r}")
                cl = pos.get("climax")
                if cl:
                    if cl.get("anim") and cl["anim"] not in meta["anim_set"]:
                        raise RuntimeError(f"{slug}: invalid freeH climax anim {cl['anim']!r}")
                    if cl.get("afterAnim") and cl["afterAnim"] not in meta["anim_set"]:
                        cl["afterAnim"] = ""

        bgm_clip = BGM_BY_MODEL.get(slug, "BGM_Dormitory")
        bgm_u = use_audio("bgm", bgm_clip)
        tracks = voice_tracks if voice_tracks else [u for u in touch_sfx if u]
        entry: dict[str, Any] = {
            "phases": clean_phases,
            "bgm": bgm_u,
            "touch": [u for u in touch_sfx if u],
            "altLang": "JA",
            "censor": False,
            "source": source,
            "audio": {"lang": "JA", "tracks": tracks},
        }
        if freeh:
            entry["freeH"] = freeh
        scenes[f"peepingdm/{slug}"] = entry

    # --- 1. Standard CGs ---
    for slug, cfg in STANDARD_CGS.items():
        meta = load_skeleton_meta(repo_root, slug)
        a_slow = cfg.get("anim_slow") or pick_anim(meta, "FuckLoop", "Fuck_Loop", "MasturbateLoop")
        a_fast = cfg.get("anim_fast") or a_slow
        a_cum = cfg.get("anim_cum") or pick_anim(meta, "Cum", "Orgasm")
        a_after = cfg.get("anim_after") or pick_anim(meta, "AfterCum", "AfterCum_Loop")
        mix0 = filter_mix(meta, cfg.get("mix", []))
        mix_fast = filter_mix(meta, cfg.get("fast_mix", cfg.get("mix", [])))
        mix_cum = filter_mix(meta, cfg.get("climax_mix", cfg.get("mix", [])))
        mix_after = filter_mix(meta, cfg.get("after_mix", cfg.get("mix", [])))
        skins = filter_skins(meta, cfg.get("skins", []))
        is_oral = bool(cfg.get("oral"))
        loop_sfx = [sfx_bj] if is_oral else [sfx_impact]
        cum_sfx = [sfx_cum, sfx_orgasm]

        pairs = lines_from_convs(cfg["convs"], cfg.get("prefix"))
        slow_l, fast_l, cum_l, after_l = split_standard_phases(pairs)
        phases = [
            make_phase("Slow", a_slow, 1.0, slow_l, loop_sfx, skins=skins, mix=mix0),
            make_phase("Fast", a_fast, 1.5, fast_l, loop_sfx, skins=skins, mix=mix_fast),
            make_phase("Climax", a_cum, 1.0, cum_l, cum_sfx, skins=skins, mix=mix_cum, fallback_sec=4.5),
            make_phase("Afterglow", a_after, 1.0, after_l, [], skins=skins, mix=mix_after),
        ]
        freeh = std_freeh([simple_pos(cfg["girl"], a_slow, a_cum, a_after, loop_sfx, cum_sfx, fast_anim=a_fast)])
        finalize_scene(slug, phases, [u for u in loop_sfx + cum_sfx if u], freeh=freeh)

    # --- 2. CG_A_10 (Act 1 Masturbate + Act 2 Toilet Sex) ---
    m_a10 = load_skeleton_meta(repo_root, "CG_A_10")
    p_m = lines_from_convs([71, 72], "CG_A_10_")
    p_m = [(e, l) for e, l in p_m if not e["fields"].get("LocalizationGuid", "").startswith("CG_A_10_Sex_")]
    m_slow, m_fast, m_cum, m_after = split_standard_phases(p_m)
    p_s = lines_from_convs([132, 133, 134], "CG_A_10_Sex_")
    s_slow, s_fast, s_cum, s_after = split_standard_phases(p_s)
    phases_a10 = [
        make_phase("Solo — Slow", "MasturbateLoop", 1.0, m_slow, sfx_wet_clips[:2],
                   mix=filter_mix(m_a10, ["Pose/Pose_Masturbate", "Face/Face_Masturbate", "Man/Hide", "Glasses/Show"])),
        make_phase("Solo — Fast", "MasturbateLoop", 1.5, m_fast, sfx_wet_clips[:2],
                   mix=filter_mix(m_a10, ["Pose/Pose_Masturbate", "Face/Face_Masturbate", "Man/Hide", "Glasses/Show"])),
        make_phase("Solo — Orgasm", "Orgasm/Orgasm", 1.0, m_cum, [sfx_orgasm],
                   mix=filter_mix(m_a10, ["Pose/Pose_Masturbate", "Face/Face_Masturbate", "Man/Hide", "Glasses/Show"]), fallback_sec=4.5),
        make_phase("Sex — Slow", "MasturbateLoop", 1.0, s_slow, [sfx_impact],
                   mix=filter_mix(m_a10, ["Pose/Pose_Sex", "Face/Face_Sex", "Man/Show", "Glasses/Show", "CumFX/CumFX_BeforeCum"])),
        make_phase("Sex — Fast", "MasturbateLoop", 1.6, s_fast, [sfx_impact],
                   mix=filter_mix(m_a10, ["Pose/Pose_Sex", "Face/Face_Sex", "Man/Show", "Glasses/Show", "CumFX/CumFX_BeforeCum"])),
        make_phase("Sex — Climax", "Cum", 1.0, s_cum, [sfx_cum, sfx_orgasm],
                   mix=filter_mix(m_a10, ["Pose/Pose_Sex", "Face/Face_Sex", "Man/Show", "Glasses/Show", "CumFX/CumFX_Cum"]), fallback_sec=4.5),
        make_phase("Afterglow", "AfterOrgasm/AfterOrgasm", 1.0, m_after + s_after, [],
                   mix=filter_mix(m_a10, ["Pose/Pose_Sex", "Face/Face_Sex", "Man/Show", "Glasses/Show", "CumFX/CumFX_AfterCum"])),
    ]
    fh_a10 = std_freeh([
        simple_pos("Masturbate", "MasturbateLoop", "Orgasm/Orgasm", "AfterOrgasm/AfterOrgasm", sfx_wet_clips[:2], [sfx_orgasm]),
        simple_pos("Sex", "MasturbateLoop", "Cum", "AfterOrgasm/AfterOrgasm", [sfx_impact], [sfx_cum, sfx_orgasm]),
    ])
    finalize_scene("CG_A_10", phases_a10, sfx_wet_clips[:2] + [sfx_impact, sfx_cum, sfx_orgasm], freeh=fh_a10)

    # --- 3. CG_A_11 (Sink Repair + Max Horny Phone Call) ---
    m_a11 = load_skeleton_meta(repo_root, "CG_A_11")
    r_pairs = lines_from_convs([34, 84, 85], "CG_A_11_")
    r_pairs = [(e, l) for e, l in r_pairs if "MaxHornyValue" not in e["fields"].get("LocalizationGuid", "")]
    r_slow, r_fast, r_cum, r_after = split_standard_phases(r_pairs)
    h_pairs = lines_from_convs([112, 113, 114, 115, 116], "CG_A_11_MaxHornyValue_")
    h_slow, h_fast, h_cum, h_after = split_standard_phases(h_pairs)
    phases_a11 = [
        make_phase("Sink — Slow", "Fuck_Loop", 1.0, r_slow, [sfx_impact], mix=filter_mix(m_a11, ["Glass/Glass_Show", "Hand/Down"])),
        make_phase("Sink — Fast", "Fuck_Loop", 1.5, r_fast, [sfx_impact], mix=filter_mix(m_a11, ["Glass/Glass_Show", "Hand/Down"])),
        make_phase("Sink — Climax", "Cum", 1.0, r_cum + r_after, [sfx_cum, sfx_orgasm], mix=filter_mix(m_a11, ["Glass/Glass_Show", "Hand/Down"])),
        make_phase("Phone Call — Slow", "Fuck_Loop", 1.0, h_slow, [sfx_impact], mix=filter_mix(m_a11, ["Glass/Glass_Show", "Hand/OnThePhone"])),
        make_phase("Phone Call — Fast", "Fuck_Loop", 1.6, h_fast, [sfx_impact], mix=filter_mix(m_a11, ["Glass/Glass_Show", "Hand/OnThePhone"])),
        make_phase("Phone Call — Climax", "Cum", 1.0, h_cum, [sfx_cum, sfx_orgasm], mix=filter_mix(m_a11, ["Glass/Glass_Show", "Hand/OnThePhone_After"])),
        make_phase("Afterglow", "AfterCum", 1.0, h_after, [], mix=filter_mix(m_a11, ["Glass/Glass_Show", "Hand/Down"])),
    ]
    finalize_scene("CG_A_11", phases_a11, [sfx_impact, sfx_cum, sfx_orgasm],
                   freeh=std_freeh([simple_pos("Misaki", "Fuck_Loop", "Cum", "AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm])]))

    # --- 4. CG_A_12 (Free H — Misaki; default skin has NO body!) ---
    m_a12 = load_skeleton_meta(repo_root, "CG_A_12")
    wbg_slow = [fmod.resolve_ja_voice(f"WBG_FSlow_0{i}") for i in (1, 2, 3)]
    wbg_mid = [fmod.resolve_ja_voice(f"WBG_FMid_0{i}") for i in (1, 2, 3)]
    wbg_fast = [fmod.resolve_ja_voice(f"WBG_FQuick_0{i}") for i in (1, 2, 3)]
    wbg_org = [fmod.resolve_ja_voice(f"WBG_Orgasm_{i}") for i in (1, 2, 3)]
    phases_a12 = [
        make_phase("Dark Sweater", "FuckLoop", 1.0,
                   [make_line("Akizuki Misaki", en_map.get("GenericMoan_1", "Ah~❤"), ja_map.get("GenericMoan_1", "うぅ～～"), wbg_slow[0])],
                   [sfx_impact, sfx_clothes], skins=["DarkSweater"], mix=filter_mix(m_a12, ["Glass/Show", "SkinsDrawOrder/DarkSweater"])),
        make_phase("White Sweater", "FuckLoop", 1.25,
                   [make_line("Akizuki Misaki", en_map.get("GenericMoan_2", "Nn~❤"), ja_map.get("GenericMoan_2", "んぁあ～～"), wbg_mid[0])],
                   [sfx_impact, sfx_clothes], skins=["WhiteSweater"], mix=filter_mix(m_a12, ["Glass/Show", "SkinsDrawOrder/WhiteSweater"])),
        make_phase("Shirt", "FuckLoop", 1.5,
                   [make_line("Akizuki Misaki", en_map.get("GenericMoan_3", "Ahh~❤"), ja_map.get("GenericMoan_3", "ああぁあ～～"), wbg_mid[1])],
                   [sfx_impact, sfx_clothes], skins=["Shirt"], mix=filter_mix(m_a12, ["Glass/Show", "SkinsDrawOrder/Shirt"])),
        make_phase("Nude — Fast", "FuckLoop", 1.8,
                   [make_line("Akizuki Misaki", en_map.get("GenericMoan_5", "Ah~ Ah~❤"), ja_map.get("GenericMoan_5", "ンはぁぁ～～"), wbg_fast[0])],
                   [sfx_impact], skins=["Nude"], mix=filter_mix(m_a12, ["Glass/Show", "SkinsDrawOrder/Nude"])),
        make_phase("Climax", "Cum", 1.0,
                   [make_line("Akizuki Misaki", en_map.get("GenericMoan_3", "I'm cumming~❤"), ja_map.get("GenericMoan_3", "ああぁあ～～"), wbg_org[0])],
                   [sfx_cum, sfx_orgasm], skins=["Nude"], mix=filter_mix(m_a12, ["Glass/Show", "SkinsDrawOrder/Nude"]), fallback_sec=4.5),
        make_phase("Afterglow", "AfterCum", 1.0,
                   [make_line("Akizuki Misaki", en_map.get("GenericMoan_4", "Hah...❤"), ja_map.get("GenericMoan_4", "はあぁ..."), wbg_org[2])],
                   [], skins=["Nude"], mix=filter_mix(m_a12, ["Glass/Show", "SkinsDrawOrder/Nude"])),
    ]
    finalize_scene("CG_A_12", phases_a12, [sfx_impact, sfx_cum, sfx_orgasm, sfx_clothes],
                   freeh=std_freeh([simple_pos("Misaki", "FuckLoop", "Cum", "AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm])]),
                   source="freeH")

    # --- 5. CG_B_08 (Teddy Bear Masturbation) ---
    m_b08 = load_skeleton_meta(repo_root, "CG_B_08")
    b08_pairs = lines_from_convs([195, 196], "CG_B_08_")
    b08_slow, b08_fast, b08_cum, b08_after = split_standard_phases(b08_pairs)
    phases_b08 = [
        make_phase("Slow", "MasturbateLoop", 1.0, b08_slow, sfx_wet_clips[:2],
                   mix=filter_mix(m_b08, ["BearEyeFX/Show", "Eye/Eye_Open", "Mouth/Mouth_Common"])),
        make_phase("Fast", "MasturbateLoop", 1.5, b08_fast, sfx_wet_clips[:3],
                   mix=filter_mix(m_b08, ["BearEyeFX/Show", "Eye/Eye_Close", "Mouth/Mouth_Smile"])),
        make_phase("Orgasm", "Orgasm", 1.0, b08_cum, [sfx_orgasm],
                   mix=filter_mix(m_b08, ["BearEyeFX/Show", "Eye/Eye_Close", "Mouth/Mouth_Smile"]), fallback_sec=4.5),
        make_phase("Afterglow", "AfterOrgasm/AfterOrgasm_MixA", 1.0, b08_after, [],
                   mix=filter_mix(m_b08, ["BearEyeFX/Show", "Eye/Eye_Open", "Mouth/Mouth_Common"])),
    ]
    finalize_scene("CG_B_08", phases_b08, sfx_wet_clips[:3] + [sfx_orgasm],
                   freeh=std_freeh([simple_pos("Mirai", "MasturbateLoop", "Orgasm", "AfterOrgasm/AfterOrgasm_MixA", sfx_wet_clips[:2], [sfx_orgasm])]))

    # --- 6. CG_B_14_Angry (Webcam Angry) ---
    m_b14a = load_skeleton_meta(repo_root, "CG_B_14_Angry")
    b14a_pairs = lines_from_convs([229], "CG_B_14_Angry_")
    p1_a = [l for i, (_e, l) in enumerate(b14a_pairs) if i < 3]
    p2_a = [l for i, (_e, l) in enumerate(b14a_pairs) if i >= 3]
    phases_b14a = [
        make_phase("Serious", "BodyMove", 1.0, p1_a, [],
                   mix=filter_mix(m_b14a, ["Blink/DoBlink", "Eye/Nervous", "Eyebrow/Angry", "Mouth/Talk_Serious"])),
        make_phase("Angry", "BodyMove", 1.0, p2_a, [],
                   mix=filter_mix(m_b14a, ["Blink/DoBlink", "Eye/Angry", "Eyebrow/Angry", "Mouth/Talk_Angry", "Sweat/On"])),
    ]
    finalize_scene("CG_B_14_Angry", phases_b14a, [])

    # --- 7. CG_B_14_Live (Livestream Bark 1..6) ---
    m_b14l = load_skeleton_meta(repo_root, "CG_B_14_Live")
    phases_b14l: list[dict[str, Any]] = []
    bark_titles = ["Intro", "New Neighbor", "Measurements", "Ex-Boyfriend", "Hometown", "City Life"]
    for bi in range(1, 7):
        blines: list[dict[str, Any]] = []
        for li in range(1, 15):
            k = f"LiveStreamerBark_{bi}_{li}"
            if k not in en_map and k not in ja_map:
                continue
            vc = fmod.resolve_ja_voice(k)
            blines.append(make_line("Uehara Mirai", en_map.get(k, ""), ja_map.get(k, ""), vc))
        if blines:
            phases_b14l.append(
                make_phase(bark_titles[bi - 1], "BodyMove", 1.0, blines, [],
                           mix=filter_mix(m_b14l, ["Blink/DoBlink", "Eye/Common", "Eyebrow/Common", "Mouth/Talk_smile"]))
            )
    finalize_scene("CG_B_14_Live", phases_b14l, [])

    # --- 8. CG_B_14_Sex (Secret Livestream H, conv 144) ---
    m_b14s = load_skeleton_meta(repo_root, "CG_B_14_Sex")
    b14s_pairs = lines_from_convs([144], "LiveStreamerDialogue_7_")
    # Partition into 4 segments so expression mix updates naturally through the stream
    chunks = [b14s_pairs[i : i + 15] for i in range(0, len(b14s_pairs), 15)]
    b14s_labels = ["Act 1 — Smile", "Act 2 — Holding Back", "Act 3 — Getting Caught", "Act 4 — Climax"]
    phases_b14s: list[dict[str, Any]] = []
    cur_eye, cur_brow, cur_mouth, cur_shake = "Eye/Common", "Eyebrow/Shy", "Mouth/Talk_smile", False
    for idx, ch in enumerate(chunks):
        for e, _ln in ch:
            for mt in re.finditer(r'SetTrigger\("MainCG",\s*"([^"]+)"\)', e["script"]):
                tr = B14_TRIGGER_MAP.get(mt.group(1), "")
                if tr.startswith("Eye/"):
                    cur_eye = tr
                elif tr.startswith("Eyebrow/"):
                    cur_brow = tr
                elif tr.startswith("Mouth/"):
                    cur_mouth = tr
                elif tr == "Shaking/Shaking":
                    cur_shake = True
        mix_l = ["Blink/DoBlink", cur_eye, cur_brow, cur_mouth]
        if idx >= 1:
            mix_l.append("Sweat/On")
        if cur_shake or idx >= 2:
            mix_l.append("Shaking/Shaking")
        spd = round(1.0 + idx * 0.25, 2)
        phases_b14s.append(
            make_phase(b14s_labels[idx] if idx < len(b14s_labels) else f"Act {idx + 1}",
                       "FuckLoop", spd, [ln for _e, ln in ch], [sfx_impact], mix=filter_mix(m_b14s, mix_l))
        )
    finalize_scene("CG_B_14_Sex", phases_b14s, [sfx_impact, sfx_orgasm],
                   freeh=std_freeh([simple_pos("Mirai", "FuckLoop", "", "", [sfx_impact], [])]))

    # --- 9. CG_B_15 (Max Horny Livestream H — convs 247, 250, 248, 249!) ---
    m_b15 = load_skeleton_meta(repo_root, "CG_B_15")
    b15_s, b15_f, _, _ = split_standard_phases(lines_from_convs([247], "CG_B_15_"))
    b15_org = [l for _e, l in lines_from_convs([250], "CG_B_15_")]
    b15_cum = [l for _e, l in lines_from_convs([248], "CG_B_15_")]
    b15_aft = [l for _e, l in lines_from_convs([249], "CG_B_15_")]
    phases_b15 = [
        make_phase("Slow", "FuckLoop", 1.0, b15_s, [sfx_impact], mix=filter_mix(m_b15, ["Face/FaceA"])),
        make_phase("Fast", "FuckLoop", 1.5, b15_f, [sfx_impact], mix=filter_mix(m_b15, ["Face/FaceB"])),
        make_phase("Orgasm", "Orgasm_1_Dur", 1.0, b15_org, [sfx_orgasm], mix=filter_mix(m_b15, ["Face/FaceB"])),
        make_phase("Climax", "Cum", 1.0, b15_cum, [sfx_cum, sfx_orgasm], mix=filter_mix(m_b15, ["Face/FaceC"]), fallback_sec=4.5),
        make_phase("Afterglow", "AfterCum", 1.0, b15_aft, [], mix=filter_mix(m_b15, ["Face/FaceC"])),
    ]
    finalize_scene("CG_B_15", phases_b15, [sfx_impact, sfx_cum, sfx_orgasm],
                   freeh=std_freeh([simple_pos("Mirai", "FuckLoop", "Cum", "AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm])]))

    # --- 10. CG_B_16 (Free H — Mirai; default skin has NO body!) ---
    m_b16 = load_skeleton_meta(repo_root, "CG_B_16")
    lsg_slow = [fmod.resolve_ja_voice(f"LSG_FSlow_0{i}") for i in (1, 2, 3)]
    lsg_mid = [fmod.resolve_ja_voice(f"LSG_FMid_0{i}") for i in (1, 2, 3)]
    lsg_fast = [fmod.resolve_ja_voice(f"LSG_FQuick_0{i}") for i in (1, 2, 3)]
    cmt_keys = [f"LiveAudienceCmt_CG_B_16_{i}" for i in range(1, 14) if f"LiveAudienceCmt_CG_B_16_{i}" in en_map]
    cmt_lines = [make_line("Chat", en_map[k], ja_map.get(k, ""), None) for k in cmt_keys]
    phases_b16 = [
        make_phase("Common", "FuckLoop", 1.0,
                   [make_line("Uehara Mirai", en_map.get("GenericMoan_1", "Ah~❤"), ja_map.get("GenericMoan_1", "うぅ～～"), lsg_slow[0])] + cmt_lines[:3],
                   [sfx_impact, sfx_clothes], skins=["Common"], mix=filter_mix(m_b16, ["SkinsDrawOrder/Common"])),
        make_phase("Bear", "FuckLoop", 1.25,
                   [make_line("Uehara Mirai", en_map.get("GenericMoan_2", "Nn~❤"), ja_map.get("GenericMoan_2", "んぁあ～～"), lsg_mid[0])] + cmt_lines[3:6],
                   [sfx_impact, sfx_clothes], skins=["Bear"], mix=filter_mix(m_b16, ["SkinsDrawOrder/Bear"])),
        make_phase("Devil", "FuckLoop", 1.5,
                   [make_line("Uehara Mirai", en_map.get("GenericMoan_3", "Ahh~❤"), ja_map.get("GenericMoan_3", "ああぁあ～～"), lsg_mid[1])] + cmt_lines[6:9],
                   [sfx_impact, sfx_clothes], skins=["Devil"], mix=filter_mix(m_b16, ["SkinsDrawOrder/Devil"])),
        make_phase("Nude — Fast", "FuckLoop", 1.8,
                   [make_line("Uehara Mirai", en_map.get("GenericMoan_5", "Ah~ Ah~❤"), ja_map.get("GenericMoan_5", "ンはぁぁ～～"), lsg_fast[0])] + cmt_lines[9:],
                   [sfx_impact], skins=["Nude"], mix=filter_mix(m_b16, ["SkinsDrawOrder/Nude"])),
        make_phase("Climax", "Cum", 1.0,
                   [make_line("Uehara Mirai", en_map.get("GenericMoan_3", "Ah~❤"), ja_map.get("GenericMoan_3", "ああぁあ～～"), fmod.resolve_ja_voice("CG_B_06_Sex_44"))],
                   [sfx_cum, sfx_orgasm], skins=["Nude"], mix=filter_mix(m_b16, ["SkinsDrawOrder/Nude"]), fallback_sec=4.5),
        make_phase("Afterglow", "AfterCum", 1.0,
                   [make_line("Uehara Mirai", en_map.get("GenericMoan_4", "Hah...❤"), ja_map.get("GenericMoan_4", "はあぁ..."), fmod.resolve_ja_voice("CG_B_13_46"))],
                   [], skins=["Nude"], mix=filter_mix(m_b16, ["SkinsDrawOrder/Nude"])),
    ]
    finalize_scene("CG_B_16", phases_b16, [sfx_impact, sfx_cum, sfx_orgasm, sfx_clothes],
                   freeh=std_freeh([simple_pos("Mirai", "FuckLoop", "Cum", "AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm])]),
                   source="freeH")

    # --- 11. CG_C_02 (Ms. Mango — Act 1 Lick + Act 2 Fuck) ---
    m_c02 = load_skeleton_meta(repo_root, "CG_C_02")
    l_s, l_f, l_c, l_a = split_standard_phases(lines_from_convs([271, 272, 273], "CG_C_02_Lick_"))
    f_s, f_f, f_c, f_a = split_standard_phases(lines_from_convs([275, 276, 277], "CG_C_02_Fuck_"))
    phases_c02 = [
        make_phase("Lick — Slow", "Lick/LickLoop", 1.0, l_s, [sfx_bj], mix=filter_mix(m_c02, ["Pose/Pose_Lick", "ReoReo/DoReoReo"])),
        make_phase("Lick — Fast", "Lick/LickLoop", 1.5, l_f, [sfx_bj], mix=filter_mix(m_c02, ["Pose/Pose_Lick", "ReoReo/DoReoReo"])),
        make_phase("Lick — Orgasm", "Lick/Orgasm", 1.0, l_c + l_a, [sfx_orgasm], mix=filter_mix(m_c02, ["Pose/Pose_Lick", "ReoReo/StopReoReo"])),
        make_phase("Fuck — Slow", "Fuck/FuckLoop", 1.0, f_s, [sfx_impact], mix=filter_mix(m_c02, ["Pose/Pose_Fuck"])),
        make_phase("Fuck — Fast", "Fuck/FuckLoop", 1.5, f_f, [sfx_impact], mix=filter_mix(m_c02, ["Pose/Pose_Fuck"])),
        make_phase("Fuck — Climax", "Fuck/Cum", 1.0, f_c, [sfx_cum, sfx_orgasm], mix=filter_mix(m_c02, ["Pose/Pose_Fuck"])),
        make_phase("Afterglow", "Fuck/AfterCum", 1.0, f_a, [], mix=filter_mix(m_c02, ["Pose/Pose_Fuck"])),
    ]
    fh_c02 = std_freeh([
        simple_pos("Lick", "Lick/LickLoop", "Lick/Orgasm", "Lick/AfterOrgasm", [sfx_bj], [sfx_orgasm]),
        simple_pos("Fuck", "Fuck/FuckLoop", "Fuck/Cum", "Fuck/AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm]),
    ])
    finalize_scene("CG_C_02", phases_c02, [sfx_bj, sfx_impact, sfx_cum, sfx_orgasm], freeh=fh_c02)

    # --- 12. CG_D_01 (Takanashi Otohime — Wooden Horse) ---
    m_d01 = load_skeleton_meta(repo_root, "CG_D_01")
    d_ride = [l for _e, l in lines_from_convs([264], "CG_D_01_")]
    d_trophy = [l for _e, l in lines_from_convs([265], "CG_D_01_")]
    d_sex_pairs = lines_from_convs([266, 267, 268], "CG_D_01_")
    d_s, d_f, d_c, d_a = split_standard_phases(d_sex_pairs)
    phases_d01 = [
        make_phase("Ride Horse", "RideHorse", 1.0, d_ride, [sfx_impact], mix=filter_mix(m_d01, ["PalmPrint/0_NoPalmPrint"])),
        make_phase("Trophy", "FuckLoop_Trophy", 1.25, d_trophy, [sfx_impact], mix=filter_mix(m_d01, ["Trophy_Shine", "PalmPrint/0_NoPalmPrint"])),
        make_phase("Sex — Slow", "FuckLoop_Dick", 1.0, d_s, [sfx_impact, sfx_slap], mix=filter_mix(m_d01, ["PalmPrint/1_NoPalmPrintToPalmPrint"])),
        make_phase("Sex — Fast", "FuckLoop_Dick", 1.6, d_f, [sfx_impact, sfx_slap], mix=filter_mix(m_d01, ["PalmPrint/2_PalmPrint"])),
        make_phase("Climax", "Cum", 1.0, d_c, [sfx_cum, sfx_orgasm], mix=filter_mix(m_d01, ["PalmPrint/2_PalmPrint"]), fallback_sec=4.5),
        make_phase("Afterglow", "AfterCum", 1.0, d_a, [], mix=filter_mix(m_d01, ["PalmPrint/2_PalmPrint"])),
    ]
    fh_d01 = std_freeh([
        simple_pos("Ride Horse", "RideHorse", "Cum", "AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm]),
        simple_pos("Trophy", "FuckLoop_Trophy", "Cum", "AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm]),
        simple_pos("Sex", "FuckLoop_Dick", "Cum", "AfterCum", [sfx_impact, sfx_slap], [sfx_cum, sfx_orgasm]),
    ])
    finalize_scene("CG_D_01", phases_d01, [sfx_impact, sfx_slap, sfx_cum, sfx_orgasm], freeh=fh_d01)

    # --- 13. CG_AB_01 & CG_AB_02 (Threesome Epilogues) ---
    for slug in ("CG_AB_01", "CG_AB_02"):
        m_ab = load_skeleton_meta(repo_root, slug)
        has_expr = "A/Shy" in m_ab["anim_set"]
        base_mix = filter_mix(m_ab, ["Glass_Show"])
        a_shy = filter_mix(m_ab, ["Glass_Show", "A/Shy"]) if has_expr else base_mix
        a_clm = filter_mix(m_ab, ["Glass_Show", "A/Climax"]) if has_expr else base_mix
        b_shy = filter_mix(m_ab, ["Glass_Show", "B/Shy"]) if has_expr else base_mix
        b_clm = filter_mix(m_ab, ["Glass_Show", "B/Climax"]) if has_expr else base_mix
        phases_ab = [
            make_phase("Misaki — Slow", "A_FuckLoop", 1.0,
                       [make_line("Akizuki Misaki", en_map.get("GenericMoan_1", "Ah~❤"), ja_map.get("GenericMoan_1", "うぅ～～"), fmod.resolve_ja_voice("WBG_FSlow_02"))],
                       [sfx_impact], mix=a_shy),
            make_phase("Misaki — Fast", "A_FuckLoop", 1.6,
                       [make_line("Akizuki Misaki", en_map.get("GenericMoan_3", "Ahh~❤"), ja_map.get("GenericMoan_3", "ああぁあ～～"), fmod.resolve_ja_voice("WBG_FQuick_01"))],
                       [sfx_impact], mix=a_clm),
            make_phase("Misaki — Climax", "A_Cum", 1.0,
                       [make_line("Akizuki Misaki", en_map.get("GenericMoan_5", "Ah~❤"), ja_map.get("GenericMoan_5", "ンはぁぁ～～"), fmod.resolve_ja_voice("WBG_Orgasm_1"))],
                       [sfx_cum, sfx_orgasm], mix=a_clm, fallback_sec=4.5),
            make_phase("Mirai — Slow", "B_FuckLoop", 1.0,
                       [make_line("Uehara Mirai", en_map.get("GenericMoan_2", "Nn~❤"), ja_map.get("GenericMoan_2", "んぁあ～～"), fmod.resolve_ja_voice("LSG_FSlow_02"))],
                       [sfx_impact], mix=b_shy),
            make_phase("Mirai — Fast", "B_FuckLoop", 1.6,
                       [make_line("Uehara Mirai", en_map.get("GenericMoan_3", "Ahh~❤"), ja_map.get("GenericMoan_3", "ああぁあ～～"), fmod.resolve_ja_voice("LSG_FQuick_03"))],
                       [sfx_impact], mix=b_clm),
            make_phase("Mirai — Climax", "B_Cum", 1.0,
                       [make_line("Uehara Mirai", en_map.get("GenericMoan_4", "Hah...❤"), ja_map.get("GenericMoan_4", "はあぁ..."), fmod.resolve_ja_voice("CG_B_06_Sex_44"))],
                       [sfx_cum, sfx_orgasm], mix=b_clm, fallback_sec=4.5),
        ]
        fh_ab = std_freeh([
            simple_pos("Misaki", "A_FuckLoop", "A_Cum", "A_AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm]),
            simple_pos("Mirai", "B_FuckLoop", "B_Cum", "B_AfterCum", [sfx_impact], [sfx_cum, sfx_orgasm]),
        ])
        finalize_scene(slug, phases_ab, [sfx_impact, sfx_cum, sfx_orgasm], freeh=fh_ab, source="freeH")

    # --- 14. Extract all referenced audio clips to Opus in parallel ---
    print(f"\nExtracting {len(audio_jobs)} unique audio clips to {audio_root} ...")
    ext_cnt, skip_cnt = fmod.extract_clips(audio_jobs, max_workers=8)
    fmod.close()
    print(f"Audio extraction done: extracted={ext_cnt}, skipped_existing={skip_cnt}")

    # Verify zero missing audio files referenced by peepingdm-scenes.json
    missing_audio: list[str] = []
    total_lines = 0
    total_voiced = 0
    for mid, sc in sorted(scenes.items()):
        urls: list[str] = []
        if sc.get("bgm"):
            urls.append(sc["bgm"])
        urls.extend(sc.get("touch") or [])
        for ph in sc["phases"]:
            urls.extend(ph.get("sfx") or [])
            for ln in ph.get("lines") or []:
                total_lines += 1
                if ln.get("voice"):
                    total_voiced += 1
                    urls.append(ln["voice"])
                urls.extend(ln.get("sfx") or [])
        for pos in (sc.get("freeH") or {}).get("positions") or []:
            for st in pos.get("stages") or []:
                urls.extend(st.get("sfx") or [])
            cl = pos.get("climax") or {}
            urls.extend(cl.get("sfx") or [])
            urls.extend(cl.get("afterSfx") or [])
        for u in urls:
            if not u.startswith("/peepingdm-audio/"):
                continue
            rel = u[len("/peepingdm-audio/") :]
            if not (audio_root / rel).is_file():
                missing_audio.append(f"{mid}: {u}")

    if missing_audio:
        raise RuntimeError(f"Missing {len(missing_audio)} audio files: {missing_audio[:10]}")

    out_json = repo_root / "data" / "peepingdm-scenes.json"
    out_json.write_text(json.dumps(scenes, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Summary stats
    for mid in sorted(scenes):
        sc = scenes[mid]
        nl = sum(len(p["lines"]) for p in sc["phases"])
        nv = sum(1 for p in sc["phases"] for l in p["lines"] if l.get("voice"))
        print(f"  {mid:26s} src={sc['source']:8s} phases={len(sc['phases']):2d} lines={nl:3d} voiced={nv:3d} freeH={'yes' if sc.get('freeH') else 'no '}")

    print(
        f"\nDONE: {len(scenes)} scenes written to {out_json} | "
        f"lines={total_lines}, voiced={total_voiced}, audio_files={len(audio_jobs)}, missing=0"
    )


if __name__ == "__main__":
    main()
