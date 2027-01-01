#!/usr/bin/env python3
"""
Build interactive metadata & JP audio/BGM for Take Me to the Dungeon!! (v1.7.6):
  - /root/spine-viewer/assets/takemedungeon-audio/*.mp3  (referenced JP voices + BGMs, 128k MP3)
  - /root/spine-viewer/data/takemedungeon-scenes.json    (13 ctScene entries across 12 HCG plots)
  - /root/spine-viewer/data/takemedungeon-interactive.json (11 standing portraits, mtMode kind="front")
  - /root/spine-viewer/data/takemedungeon-names.json     (clean EN names, defaultSkin, defaultAnim, defaultHideSlots)
  - /root/spine-viewer/data/takemedungeon-family.json    (character family groups)

Usage:
  /srv/venv-spine/bin/python tools/takemedungeon/build_interactive.py [--force]
"""
import sys
sys.modules["UnityPy.UnityPyBoost"] = None

import argparse
import json
import re
import shutil
import struct
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import UnityPy
from fmod_toolkit import raw_to_wav

DATA_DIR = Path("/srv/spine-assets/takemedungeon/extracted/Take Me To The Dungeon-v1.7.6/Take Me To The Dungeon!!_Data")
VIEWER = Path("/root/spine-viewer")
ASSETS_SPINE = VIEWER / "assets" / "takemedungeon"
AUDIO_DIR = VIEWER / "assets" / "takemedungeon-audio"
OUT_SCENES = VIEWER / "data" / "takemedungeon-scenes.json"
OUT_INTER = VIEWER / "data" / "takemedungeon-interactive.json"
OUT_NAMES = VIEWER / "data" / "takemedungeon-names.json"
OUT_FAMILY = VIEWER / "data" / "takemedungeon-family.json"
AUDIO_BASE = "/takemedungeon-audio"

CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")
WS_RE = re.compile(r"\s+")

SPEAKER_FALLBACK = {
    "": "Narrator",
    "尤娜": "Una",
    "我": "Me",
    "潘蜜拉": "Pamela",
    "夢娜": "Mona",
    "吸血女王": "Vampire Queen",
    "魅魔女王": "Succubus Queen",
    "諾亞": "Noah",
    "小黑": "Blackey",
    "小藍": "Bluey",
    "小粉": "Pinky",
    "小黃": "Yello",
    "魅魔小黑": "Blackey",
    "魅魔小藍": "Bluey",
    "魅魔小粉": "Pinky",
    "魅魔小黃": "Yello",
    "尤娜、夢娜": "Una & Mona",
    "夢娜、尤娜": "Una & Mona",
    "我、尤娜": "Una & Me",
    "尤娜&夢娜": "Una & Mona",
    "尤娜&我": "Una & Me",
    "我&尤娜": "Me & Una",
    "觸手怪": "Tentacles",
    "半獸人": "Orc",
    "眾人": "Everyone",
    "???": "???",
    "？？？": "???",
}

HCG_PLOT_MAP = [
    ("cg_10101_clean_20211012", "plot9021401", None),
    ("cg_10102_clean", "plot9021101", None),
    ("CG_10201_clean_size50_", "plot9031301", None),
    ("CG_10202_clean_50_", "plot9031001", None),
    ("CG_10301_clean_50", "plot9041001", None),
    ("CG_10302_clean_steam_50", "plot9040701", None),
    ("CG_10402_clean", "plot9051001", None),
    ("CG_10403_clean_50", "plot9050701", None),
    ("CG_10510_clean_50", "plot9070702", None),
    ("CG_10502_clean_50", "plot9070502", None),
    ("CG_10601_part1_clean", "plot9080601", "part1"),
    ("CG_10601_part2_clean", "plot9080601", "part2"),
    ("CG_10701_clean", "plot9100601", None),
]

PORTRAIT_CONFIGS = {
    "Char_Una": {
        "speaker": "Una",
        "defaultAnim": "Una_Home_idle01",
        "defaultSkin": None,
        "poses": [
            ("Home", "Una_Home_idle01"),
            ("Lv1", "Una_lv1_idle"),
            ("Lv1 Alt", "Una_lv1_idle01"),
            ("Lv2", "Una_lv2_idle"),
            ("Lv2 Alt", "Una_lv2_idle01"),
            ("Lv3", "Una_lv3_idle"),
            ("Lv3 Alt", "Una_lv3_idle01"),
        ],
        "normalFace": "Face_normal",
        "skins": [],
        "voicePrefixes": ["una_city_idle_", "una_dungeon_normal_", "una_victory"],
        "bgm": "BGM01",
    },
    "Char_Una_wedding": {
        "speaker": "Una (Wedding)",
        "defaultAnim": "Una_wedding_idle",
        "defaultSkin": None,
        "poses": [("Wedding", "Una_wedding_idle")],
        "normalFace": "Face_normal",
        "skins": [],
        "voicePrefixes": ["una_city_idle_", "una_win_with_ally_"],
        "bgm": "BGM01",
    },
    "Char_Noah_clean": {
        "speaker": "Noah",
        "defaultAnim": "idle",
        "defaultSkin": "skin_normal",
        "poses": [("Idle", "idle")],
        "normalFace": "face_normal",
        "skins": ["skin_normal", "skin_normal2", "skin_broken"],
        "voicePrefixes": ["noah_120f_", "noah_130f_", "noah_strong_attack_"],
        "bgm": "BGM03",
    },
    "Boss_Stand_Clean": {
        "speaker": "Mona",
        "defaultAnim": "idle_lv1_01",
        "defaultSkin": "cloth01",
        "poses": [
            ("Lv1 A", "idle_lv1_01"),
            ("Lv1 B", "idle_lv1_02"),
            ("Lv1 C", "idle_lv1_03_for_lv1"),
            ("Lv1 D", "idle_lv1_04"),
            ("Lv2", "idle_lv2_01"),
            ("Lv3", "idle_lv3_01"),
        ],
        "normalFace": "Face_normal",
        "skins": ["cloth01", "cloth02", "cloth03"],
        "voicePrefixes": ["mona_city_idle_", "ally_mona_"],
        "bgm": "BGM02",
    },
    "Miniboss_Stand_steam_clean": {
        "speaker": "Pamela",
        "defaultAnim": "idle_lv12",
        "defaultSkin": "Lv1",
        "poses": [
            ("Lv1-2", "idle_lv12"),
            ("Lv3", "idle_lv3"),
        ],
        "normalFace": "face_normal",
        "skins": ["Lv1", "Lv2", "Lv3"],
        "voicePrefixes": ["pamela_city_idle_", "ally_pamela_"],
        "bgm": "BGM02",
    },
    "Queen_clean_v1": {
        "speaker": "Succubus Queen",
        "defaultAnim": "idle_N",
        "defaultSkin": "Skin_Normal",
        "poses": [
            ("Normal", "idle_N"),
            ("H", "idle_H"),
        ],
        "normalFace": "Face_smile",
        "skins": ["Skin_Normal", "Skin_Broken"],
        "voicePrefixes": ["succ_queen_city_idle_", "ally_succ_queen_"],
        "bgm": "BGM04",
    },
    "vampirequeen_clean_v1": {
        "speaker": "Vampire Queen",
        "defaultAnim": "idle_noface_Lv1",
        "defaultSkin": None,
        "poses": [
            ("Lv1", "idle_noface_Lv1"),
            ("Lv1 Crazy", "idle_noface_Lv1_crazy"),
            ("Lv2", "idle_noface_Lv2"),
            ("Lv2 Crazy", "idle_noface_Lv2_crazy"),
        ],
        "normalFace": "face_normal",
        "skins": [],
        "voicePrefixes": ["vamp_queen_city_idle_", "ally_vamp_queen_"],
        "bgm": "BGM04",
    },
    "black_clean_v1": {
        "speaker": "Blackey",
        "defaultAnim": "idle_no_face_N",
        "defaultSkin": None,
        "poses": [("Normal", "idle_no_face_N"), ("H", "idle_no_face_H")],
        "normalFace": "Face_normal",
        "skins": [],
        "voicePrefixes": ["succ_blackey_"],
        "bgm": "BGM04",
    },
    "blue_clean": {
        "speaker": "Bluey",
        "defaultAnim": "idle_no_face_N",
        "defaultSkin": None,
        "poses": [("Normal", "idle_no_face_N"), ("H", "idle_no_face_H")],
        "normalFace": "face_open",
        "skins": [],
        "voicePrefixes": ["succ_bluey_"],
        "bgm": "BGM04",
    },
    "pink_clean_v1": {
        "speaker": "Pinky",
        "defaultAnim": "idle_no_face_N",
        "defaultSkin": None,
        "poses": [("Normal", "idle_no_face_N"), ("H", "idle_no_face_H")],
        "normalFace": "face_normal",
        "skins": [],
        "voicePrefixes": ["succ_pinky_"],
        "bgm": "BGM04",
    },
    "yellow_clean_v1": {
        "speaker": "Yello",
        "defaultAnim": "idle_no_face_N",
        "defaultSkin": None,
        "poses": [("Normal", "idle_no_face_N"), ("H", "idle_no_face_H")],
        "normalFace": "Face_normal",
        "skins": [],
        "voicePrefixes": ["succ_yellow_"],
        "bgm": "BGM04",
    },
}

RIG_DISPLAY_NAMES = {
    "BigTentacles_clean": ("Big Tentacles", "Tentacles", "Monster"),
    "black_clean_v1": ("Blackey (Portrait)", "Blackey", "Portrait"),
    "blue_clean": ("Bluey (Portrait)", "Bluey", "Portrait"),
    "Boss_Stand_Clean": ("Mona (Portrait)", "Mona", "Portrait"),
    "CG-10100_a": ("First Meeting With Una (BG)", "Una", "CG"),
    "CG-10100_b": ("First Meeting With Una (CG)", "Una", "CG"),
    "CG-10103N": ("Una — After Tentacle Field", "Una", "CG"),
    "CG-10650_clean": ("Vampire Queen (CG)", "Vampire Queen", "CG"),
    "CG_00101_clean": ("Una — Title Screen", "Una", "CG"),
    "cg_10101_clean_20211012": ("Una — Tentacle Field HCG", "Una", "HCG"),
    "cg_10102_clean": ("Una — Tentacle Monster HCG", "Una", "HCG"),
    "CG_10201_clean_size50_": ("Una — Vampire Bat HCG", "Una", "HCG"),
    "CG_10202_clean_50_": ("Una & Vampire Queen HCG", "Una & Vampire Queen", "HCG"),
    "CG_10204_clean_50": ("Una & Vampire Queen (Normal)", "Una & Vampire Queen", "CG"),
    "CG_10301_clean_50": ("Pamela — Defeat HCG", "Pamela", "HCG"),
    "CG_10302_clean_steam_50": ("Pamela — Bondage HCG", "Pamela", "HCG"),
    "CG_10303_clean": ("Pamela (CG)", "Pamela", "CG"),
    "CG_10402_clean": ("Mona — Defeat HCG", "Mona", "HCG"),
    "CG_10403_clean_50": ("Mona — Restraint HCG", "Mona", "HCG"),
    "CG_10404_clean": ("Mona (CG)", "Mona", "CG"),
    "CG_10500_clean": ("Una — Wedding (CG)", "Una", "CG"),
    "CG_10502_clean_50": ("Mona — Mistress HCG", "Mona", "HCG"),
    "CG_10503N": ("Mona — Wedding (CG)", "Mona", "CG"),
    "CG_10510_clean_50": ("Una — Wedding Night HCG", "Una", "HCG"),
    "CG_10601_part1_clean": ("Vampire Queen — Climax HCG (Part 1)", "Vampire Queen", "HCG"),
    "CG_10601_part2_clean": ("Vampire Queen — Climax HCG (Part 2)", "Vampire Queen", "HCG"),
    "CG_10700_clean": ("Group Portrait (CG)", "Cast", "CG"),
    "CG_10701_clean": ("Group Finale HCG", "Una & Mona", "HCG"),
    "CG_N20103_clean": ("Succubus Queen (CG)", "Succubus Queen", "CG"),
    "Char_Noah_clean": ("Noah (Portrait)", "Noah", "Portrait"),
    "Char_Una": ("Una (Portrait)", "Una", "Portrait"),
    "Char_Una_wedding": ("Una — Wedding (Portrait)", "Una", "Portrait"),
    "Chibi_clean_v2": ("Una (Chibi)", "Una", "Chibi"),
    "crazy_clean": ("Vampire Queen (Crazy Chibi)", "Vampire Queen", "Chibi"),
    "lionking": ("Lion King", "Lion King", "Monster"),
    "mimic_clean": ("Chest Monster (Mimic)", "Mimic", "Monster"),
    "Miniboss_Stand_steam_clean": ("Pamela (Portrait)", "Pamela", "Portrait"),
    "mona_50": ("Mona (Cut-In)", "Mona", "Cut-In"),
    "mona_chibi_clean": ("Mona (Chibi)", "Mona", "Chibi"),
    "monster_goburin": ("Orc", "Orc", "Monster"),
    "Nekomata_Black": ("Nekomata (Black)", "Nekomata", "Monster"),
    "Nekomata_White": ("Nekomata (White)", "Nekomata", "Monster"),
    "Nekomata_Yellow": ("Nekomata (Yellow)", "Nekomata", "Monster"),
    "noah_chibi": ("Noah (Chibi)", "Noah", "Chibi"),
    "pamela_chibi_clean": ("Pamela (Chibi)", "Pamela", "Chibi"),
    "pink_clean_v1": ("Pinky (Portrait)", "Pinky", "Portrait"),
    "pml_50": ("Pamela (Cut-In)", "Pamela", "Cut-In"),
    "Queen_clean_v1": ("Succubus Queen (Portrait)", "Succubus Queen", "Portrait"),
    "SmallTentacles_clean": ("Small Tentacles", "Tentacles", "Monster"),
    "SmallTentacles_green": ("Small Tentacles (Green)", "Tentacles", "Monster"),
    "Succubus_clean": ("Succubus Sisters (Chibi)", "Succubus Sisters", "Chibi"),
    "Succubusqueen_clean": ("Succubus Queen (Chibi)", "Succubus Queen", "Chibi"),
    "sus_50": ("Succubus Queen (Cut-In)", "Succubus Queen", "Cut-In"),
    "ui_little_una": ("Una (Mini Run)", "Una", "Chibi"),
    "una_50": ("Una (Cut-In)", "Una", "Cut-In"),
    "vam_50": ("Vampire Queen (Cut-In)", "Vampire Queen", "Cut-In"),
    "VampireQueen_clean": ("Vampire Queen (Chibi)", "Vampire Queen", "Chibi"),
    "vampirequeen_clean_v1": ("Vampire Queen (Portrait)", "Vampire Queen", "Portrait"),
    "yellow_clean_v1": ("Yello (Portrait)", "Yello", "Portrait"),
}


def resolve_pptr(obj, fid, pid):
    if pid == 0:
        return None
    if fid == 0:
        return (obj.assets_file.name, pid)
    exts = obj.assets_file.externals
    if 1 <= fid <= len(exts):
        return (exts[fid - 1].path.split("/")[-1], pid)
    return None


def read_str(buf, off):
    n = struct.unpack_from("<i", buf, off)[0]
    off += 4
    s = buf[off:off + n].decode("utf-8", "replace")
    off += (n + 3) & ~3
    return s, off


def clean_en(s: str) -> str:
    if not s:
        return ""
    s = s.replace("\\n", " ").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace("\u25fc\u25fc\u25fc\u25fc\u25fc", "Hero").replace("◼", "")
    s = s.replace("\u3000", " ").replace("\uff5e", "~").replace("\u2014", "—")
    s = s.replace("\u300c", '"').replace("\u300d", '"').replace("\u300e", '"').replace("\u300f", '"')
    s = s.replace("\u2026", "...")
    s = re.sub(r"<[^>]+>", "", s)
    s = WS_RE.sub(" ", s).strip()
    if CJK_RE.search(s):
        s = CJK_RE.sub("", s).strip()
    return s


def safe_audio_name(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("_")
    return s or "clip"


def pretty_face_label(anim_name: str) -> str:
    s = re.sub(r"^[Ff]ace_", "", anim_name)
    s = s.replace("_", " ").strip()
    return s.title() if s else anim_name


def pretty_anim_label(anim_name: str) -> str:
    s = anim_name.replace("animation_", "Stage ").replace("animation", "Stage ")
    s = s.replace("CG10101_", "").replace("ani0", "Stage ").replace("ani", "Stage ")
    s = s.replace("idle0", "Stage ").replace("idle", "Stage ")
    s = s.replace("_final", "").replace("_fin", "").replace("_", " ").strip()
    return s.title() if s else anim_name


def inspect_rig_json(rig_dir: str):
    p = ASSETS_SPINE / rig_dir / f"{rig_dir}.json"
    j = json.loads(p.read_text(encoding="utf-8"))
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
    skins = [s.get("name", "") for s in (j.get("skins") or [])]
    return anims, skins


def encode_mp3(wav_bytes: bytes, out_path: Path):
    tmp = out_path.with_suffix(".mp3.tmp")
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "wav", "-i", "pipe:0",
        "-c:a", "libmp3lame", "-b:a", "128k",
        "-f", "mp3", str(tmp),
    ]
    r = subprocess.run(cmd, input=wav_bytes, capture_output=True, check=False)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed for {out_path.name}: {r.stderr.decode('utf-8', 'ignore')[:250]}")
    tmp.replace(out_path)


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

    print("Loading assets for plots, locales, and AudioClips...")
    env = UnityPy.load(
        str(DATA_DIR / "globalgamemanagers"),
        str(DATA_DIR / "globalgamemanagers.assets"),
        str(DATA_DIR / "resources.assets"),
        str(DATA_DIR / "sharedassets0.assets"),
    )

    objs, scripts, rm, texts = {}, {}, {}, {}
    audio_map = {}  # lower_name -> (orig_name, AudioClip_data)
    for obj in env.objects:
        k = (obj.assets_file.name, obj.path_id)
        objs[k] = obj
        t = obj.type.name
        if t == "MonoScript":
            scripts[k] = obj.read().m_ClassName
        elif t == "ResourceManager":
            for p, pptr in obj.read().m_Container:
                if pptr.path_id:
                    rk = resolve_pptr(obj, pptr.file_id, pptr.path_id)
                    if rk:
                        rm[p] = rk
        elif t == "TextAsset":
            d = obj.read()
            raw = d.m_Script
            texts[k] = raw.encode("utf-8", "surrogateescape") if isinstance(raw, str) else bytes(raw)
        elif t == "AudioClip":
            d = obj.read()
            audio_map[d.m_Name.lower()] = (d.m_Name, d)

    # Parse locales/en/main/character
    char_map = dict(SPEAKER_FALLBACK)
    ck = rm.get("locales/en/main/character")
    if ck and ck in texts:
        for line in texts[ck].decode("utf-8", "replace").splitlines():
            line = line.strip()
            if line.startswith("character.") and ".name=" in line:
                key, val = line.split("=", 1)
                cn_name = key[len("character."):-len(".name")]
                val = clean_en(val)
                if val:
                    char_map[cn_name] = val

    def map_speaker(spk: str) -> str:
        s = spk.strip()
        if s in char_map:
            return char_map[s]
        if CJK_RE.search(s):
            return SPEAKER_FALLBACK.get(s, "Character")
        return clean_en(s) or "Narrator"

    needed_audio = set()  # lower_name keys
    audio_file_of = {}    # lower_name -> "<safe>.mp3"

    def want_audio(clip_name: str):
        if not clip_name:
            return None
        lk = clip_name.strip().lower()
        if lk not in audio_map:
            return None
        if lk not in audio_file_of:
            orig = audio_map[lk][0]
            audio_file_of[lk] = f"{safe_audio_name(orig)}.mp3"
            needed_audio.add(lk)
        return f"{AUDIO_BASE}/{audio_file_of[lk]}"

    # === 1. Build data/takemedungeon-scenes.json (13 entries across 12 HCG plots) ===
    print("\n=== [1/4] Building HCG ctScene timelines ===")
    scenes = {}
    for rig_dir, plot_key, part_mode in HCG_PLOT_MAP:
        rig_anims, _ = inspect_rig_json(rig_dir)
        rig_anims_lower = {k.lower(): k for k in rig_anims}
        rk = rm.get(f"_naughtytime/plot/{plot_key}") or rm.get(f"plot/{plot_key}")
        ek = rm.get(f"_naughtytime/locales/en/plot/{plot_key}") or rm.get(f"locales/en/plot/{plot_key}")
        if not rk or not ek:
            raise RuntimeError(f"Missing plot or EN locale for {rig_dir} ({plot_key})")

        en_by_id = {}
        for line in texts[ek].decode("utf-8", "replace").splitlines():
            if ".message=" in line:
                lhs, rhs = line.split("=", 1)
                m = re.search(r"#(\d+)\.message$", lhs)
                if m:
                    en_by_id[int(m.group(1))] = clean_en(rhs)

        # Collect PlotBlock commands in exact PPtr[] order
        go = objs[rk].read()
        blocks = []
        for cp in go.m_Component:
            ck2 = resolve_pptr(objs[rk], cp.component.file_id, cp.component.path_id)
            if ck2 in objs and objs[ck2].type.name in ("Transform", "RectTransform"):
                for ch in objs[ck2].read().m_Children:
                    chk = resolve_pptr(objs[ck2], ch.file_id, ch.path_id)
                    if chk in objs:
                        blocks.append(resolve_pptr(objs[chk], objs[chk].read().m_GameObject.file_id, objs[chk].read().m_GameObject.path_id))

        events = []  # ("INST"|"PLAY"|"TS"|"BGM"|"DLG", payload)
        for bk in blocks:
            for c2 in objs[bk].read().m_Component:
                ck2 = resolve_pptr(objs[bk], c2.component.file_id, c2.component.path_id)
                if ck2 not in objs or objs[ck2].type.name != "MonoBehaviour":
                    continue
                raw = objs[ck2].get_raw_data()
                off = 28
                _, off = read_str(raw, off)
                bid, flg, cnt = struct.unpack_from("<iii", raw, off)
                off += 12
                for _ in range(cnt):
                    cf, cpid = struct.unpack_from("<iq", raw, off)
                    off += 12
                    c3 = resolve_pptr(objs[ck2], cf, cpid)
                    if c3 not in objs:
                        continue
                    r3 = objs[c3].get_raw_data()
                    sf, sp = struct.unpack_from("<iq", r3, 16)
                    cn = scripts.get(resolve_pptr(objs[c3], sf, sp), "")
                    o3 = 28
                    _, o3 = read_str(r3, o3)
                    cid, cfl = struct.unpack_from("<ii", r3, o3)
                    o3 += 8
                    if cn == "PlotCmd_SpineObject_Instantiate":
                        events.append(("INST", cid))
                    elif cn == "PlotCmd_SpineObject_PlayAnim":
                        o3 += 16
                        anm, o3 = read_str(r3, o3)
                        lp, trk, wt, um = struct.unpack_from("<iiii", r3, o3)
                        o3 += 16
                        mix, ts = struct.unpack_from("<ff", r3, o3)
                        events.append(("PLAY", (anm, bool(lp), round(ts, 2) if 0.1 <= ts <= 4.0 else 1.0)))
                    elif cn == "PlotCmd_SpineObject_TimeScale":
                        o3 += 4
                        ts = struct.unpack_from("<f", r3, o3)[0]
                        if 0.1 <= ts <= 4.0:
                            events.append(("TS", round(ts, 2)))
                    elif cn == "PlotCmd_Audio_PlayBGM":
                        bgmid = struct.unpack_from("<i", r3, o3)[0]
                        events.append(("BGM", bgmid))
                    elif cn == "PlotCmd_Dialog":
                        spk, o3 = read_str(r3, o3)
                        _zh, o3 = read_str(r3, o3)
                        dt, unk = struct.unpack_from("<ii", r3, o3)
                        o3 += 8
                        dub, o3 = read_str(r3, o3)
                        events.append(("DLG", (cid, spk, dub)))

        # Pick BGM from full plot
        bgm_url = None
        for et, payload in events:
            if et == "BGM":
                cand = f"BGM{payload:02d}"
                bgm_url = want_audio(cand)
                if bgm_url:
                    break

        # Split plot9080601 cleanly at the 2nd Instantiate
        if part_mode in ("part1", "part2"):
            inst_indices = [i for i, (et, _) in enumerate(events) if et == "INST"]
            if len(inst_indices) >= 2:
                if part_mode == "part1":
                    events = events[: inst_indices[1]]
                else:
                    events = events[inst_indices[1] :]

        # Build phases chronologically
        phases = []
        cur_phase = None
        cur_speed = 1.0
        for et, payload in events:
            if et == "TS":
                cur_speed = payload
                if cur_phase is not None:
                    cur_phase["speed"] = cur_speed
            elif et == "PLAY":
                anm_raw, is_loop, ts = payload
                resolved_anim = anm_raw if anm_raw in rig_anims else rig_anims_lower.get(anm_raw.lower())
                if not resolved_anim:
                    # Try matching partial prefix/suffix (e.g., missing _final)
                    continue
                if cur_phase is not None and cur_phase["anim"] == resolved_anim and not cur_phase["lines"]:
                    cur_phase["speed"] = ts or cur_speed
                    cur_phase["_loop"] = is_loop
                    continue
                cur_speed = ts if ts else cur_speed
                cur_phase = {
                    "anim": resolved_anim,
                    "label": pretty_anim_label(resolved_anim),
                    "speed": cur_speed,
                    "_loop": is_loop,
                    "lines": [],
                }
                phases.append(cur_phase)
            elif et == "DLG":
                cid, spk_raw, dub_raw = payload
                txt = en_by_id.get(cid, "")
                if not txt:
                    continue
                voice_url = want_audio(dub_raw) if dub_raw else None
                dur = 0.0
                if voice_url:
                    dur = round(float(audio_map[dub_raw.strip().lower()][1].m_Length), 2)
                if dur <= 0.0:
                    dur = round(max(2.0, min(8.0, len(txt) * 0.055 + 1.2)), 2)
                line_obj = {
                    "speaker": map_speaker(spk_raw),
                    "text": txt,
                    "voice": voice_url,
                    "seconds": dur,
                }
                if cur_phase is None:
                    # Attach pre-PlayAnim dialogs to first valid anim we find later (buffer)
                    cur_phase = {
                        "anim": "__PENDING__",
                        "label": "Intro",
                        "speed": 1.0,
                        "_loop": True,
                        "lines": [],
                    }
                    phases.append(cur_phase)
                cur_phase["lines"].append(line_obj)

        # Resolve any __PENDING__ intro bucket onto the first real PlayAnim phase
        if phases and phases[0]["anim"] == "__PENDING__":
            intro_lines = phases[0]["lines"]
            real = [p for p in phases[1:] if p["anim"] in rig_anims]
            if real:
                real[0]["lines"] = intro_lines + real[0]["lines"]
                phases = phases[1:]
            else:
                first_an = sorted(rig_anims.keys())[0]
                phases[0]["anim"] = first_an
                phases[0]["label"] = pretty_anim_label(first_an)

        # Compute durations & drop empty phases if duplicate of adjacent or keep short transitions
        final_phases = []
        for idx, p in enumerate(phases):
            if p["anim"] not in rig_anims:
                continue
            if p["lines"]:
                secs = round(sum(l["seconds"] for l in p["lines"]), 2)
            else:
                secs = round(max(1.2, min(4.0, rig_anims[p["anim"]] / max(0.25, p["speed"]))), 2)
            # Deduplicate identical consecutive anim when empty
            if final_phases and final_phases[-1]["anim"] == p["anim"] and not p["lines"]:
                continue
            final_phases.append({
                "anim": p["anim"],
                "label": p["label"],
                "speed": p["speed"],
                "seconds": secs,
                "lines": p["lines"],
            })

        # Ensure phases numbered cleanly if duplicate labels exist
        label_counts = defaultdict(int)
        for p in final_phases:
            label_counts[p["label"]] += 1
        seen_lbl = defaultdict(int)
        for p in final_phases:
            if label_counts[p["label"]] > 1:
                seen_lbl[p["label"]] += 1
                p["label"] = f"{p['label']} ({seen_lbl[p['label']]})"

        # Prefer first phase anim with lines as defaultAnim
        model_id = f"takemedungeon/{rig_dir}"
        total_lines = sum(len(p["lines"]) for p in final_phases)
        voiced_lines = sum(1 for p in final_phases for l in p["lines"] if l["voice"])
        scenes[model_id] = {
            "altLang": None,
            "censor": False,
            "bgm": bgm_url,
            "touch": [],
            "phases": final_phases,
            "audio": {
                "tracks": ([{"label": f"BGM — {bgm_url.split('/')[-1]}", "url": bgm_url, "category": "bgm"}] if bgm_url else []),
            },
        }
        print(f"  {rig_dir:26s} ({plot_key}): phases={len(final_phases):2d} lines={total_lines:2d} voiced={voiced_lines:2d} bgm={bgm_url}")

    # === 2. Build data/takemedungeon-interactive.json (11 Standing Portraits) ===
    print("\n=== [2/4] Building standing portrait mtMode configs ===")
    interactive = {}
    for rig_dir, cfg in PORTRAIT_CONFIGS.items():
        if not (ASSETS_SPINE / rig_dir / f"{rig_dir}.json").exists():
            print(f"  SKIP missing {rig_dir}")
            continue
        rig_anims, rig_skins = inspect_rig_json(rig_dir)
        # Collect Face_* / face_* animations with Normal first
        face_anims = sorted(a for a in rig_anims if re.match(r"^face_", a, re.I))
        norm = cfg["normalFace"]
        if norm in face_anims:
            face_anims = [norm] + [a for a in face_anims if a != norm]
        expressions = [{"label": pretty_face_label(a), "anim": a} for a in face_anims]
        poses = [{"id": lbl.lower().replace(" ", "_"), "label": lbl, "anim": an} for lbl, an in cfg["poses"] if an in rig_anims]
        skins = [s for s in cfg["skins"] if s in rig_skins]
        # Collect matching JP character voice clips
        voice_urls = []
        for lk in sorted(audio_map.keys()):
            orig = audio_map[lk][0]
            if any(orig.lower().startswith(pref.lower()) for pref in cfg["voicePrefixes"]):
                if "backup" in orig.lower():
                    continue
                u = want_audio(orig)
                if u:
                    voice_urls.append(u)
        bgm_url = want_audio(cfg["bgm"])
        model_id = f"takemedungeon/{rig_dir}"
        interactive[model_id] = {
            "kind": "front",
            "autoOverlay": True,
            "speaker": cfg["speaker"],
            "idleAnim": cfg["defaultAnim"],
            "poses": poses,
            "expressions": expressions,
            "skins": skins,
            "voices": voice_urls[:16],
            "bgm": bgm_url,
        }
        print(f"  {rig_dir:28s}: poses={len(poses)} expr={len(expressions)} skins={skins} voices={len(voice_urls[:16])} bgm={bgm_url}")

    # === 3. Extract referenced MP3 audio clips in parallel ===
    print(f"\n=== [3/4] Extracting {len(needed_audio)} referenced JP audio & BGM clips -> {AUDIO_DIR} ===")
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    res_cache = {}

    def read_res_slice(source: str, offset: int, size: int) -> bytes:
        p = DATA_DIR / source
        if p not in res_cache:
            res_cache[p] = p.open("rb")
        f = res_cache[p]
        f.seek(offset)
        return f.read(size)

    jobs = []
    cached = 0
    for lk in sorted(needed_audio):
        orig, d = audio_map[lk]
        out_path = AUDIO_DIR / audio_file_of[lk]
        if not args.force and out_path.exists() and out_path.stat().st_size > 0:
            cached += 1
            continue
        r = d.m_Resource
        chunk = read_res_slice(r.m_Source, r.m_Offset, r.m_Size)
        if not chunk:
            raise RuntimeError(f"Empty FSB5 slice for {orig}")
        wavs = raw_to_wav(chunk, orig, d.m_Channels, d.m_Frequency)
        if not wavs:
            raise RuntimeError(f"raw_to_wav returned empty for {orig}")
        wav_bytes = next(iter(wavs.values()))
        jobs.append((wav_bytes, out_path))

    for f in res_cache.values():
        f.close()

    print(f"  Encoding {len(jobs)} new MP3s ({cached} cached)...")
    if jobs:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(encode_mp3, wb, op) for wb, op in jobs]
            done = 0
            for f in as_completed(futs):
                f.result()
                done += 1
                if done % 100 == 0 or done == len(jobs):
                    print(f"    {done}/{len(jobs)} done")

    # Verify total audio size
    total_mp3 = list(AUDIO_DIR.glob("*.mp3"))
    total_bytes = sum(p.stat().st_size for p in total_mp3)
    print(f"  Audio dir: {len(total_mp3)} MP3 files, {total_bytes:,} B")

    # === 4. Build data/takemedungeon-names.json & data/takemedungeon-family.json ===
    print("\n=== [4/4] Building names & family JSONs ===")
    names = {}
    for rig_dir in sorted(p.name for p in ASSETS_SPINE.iterdir() if p.is_dir()):
        rig_anims, rig_skins = inspect_rig_json(rig_dir)
        disp, char_name, rtype = RIG_DISPLAY_NAMES.get(
            rig_dir, (rig_dir.replace("_", " "), rig_dir.replace("_", " "), "Other")
        )
        rec = {
            "name": disp,
            "character": char_name,
            "type": rtype,
            "source": "Take Me to the Dungeon!! v1.7.6",
        }
        if rig_dir in PORTRAIT_CONFIGS:
            pc = PORTRAIT_CONFIGS[rig_dir]
            if pc["defaultSkin"] and pc["defaultSkin"] in rig_skins:
                rec["defaultSkin"] = pc["defaultSkin"]
            if pc["defaultAnim"] in rig_anims:
                rec["defaultAnim"] = pc["defaultAnim"]
        elif rig_dir == "Succubus_clean":
            rec["defaultSkin"] = "Succubus_Black"
            rec["defaultAnim"] = "idle_black"
            rec["defaultHideSlots"] = ["EyeHeart"]
        elif rig_dir == "mona_chibi_clean":
            rec["defaultSkin"] = "Lv_1"
            rec["defaultAnim"] = "Lv1_idle"
        elif rig_dir == "pamela_chibi_clean":
            rec["defaultSkin"] = "skin_lv1"
            rec["defaultAnim"] = "idle_lv1"
        elif rig_dir == "Chibi_clean_v2":
            rec["defaultAnim"] = "Una_idle0_lv1"
        elif rig_dir == "noah_chibi":
            rec["defaultAnim"] = "idle_a"
        elif f"takemedungeon/{rig_dir}" in scenes:
            sc_phases = scenes[f"takemedungeon/{rig_dir}"]["phases"]
            if sc_phases:
                rec["defaultAnim"] = sc_phases[0]["anim"]
        names[rig_dir] = rec

    families = {
        "families": [
            {
                "root": "takemedungeon/Char_Una",
                "members": [
                    {"id": "takemedungeon/Char_Una", "label": "Portrait"},
                    {"id": "takemedungeon/Char_Una_wedding", "label": "Wedding"},
                    {"id": "takemedungeon/Chibi_clean_v2", "label": "Chibi"},
                    {"id": "takemedungeon/ui_little_una", "label": "Mini"},
                    {"id": "takemedungeon/una_50", "label": "Cut-In"},
                    {"id": "takemedungeon/CG_00101_clean", "label": "Title CG"},
                    {"id": "takemedungeon/CG-10103N", "label": "Aftermath CG"},
                    {"id": "takemedungeon/CG_10500_clean", "label": "Wedding CG"},
                    {"id": "takemedungeon/cg_10101_clean_20211012", "label": "Tentacle Field HCG"},
                    {"id": "takemedungeon/cg_10102_clean", "label": "Tentacle Monster HCG"},
                    {"id": "takemedungeon/CG_10201_clean_size50_", "label": "Vampire Bat HCG"},
                    {"id": "takemedungeon/CG_10510_clean_50", "label": "Wedding Night HCG"},
                ],
            },
            {
                "root": "takemedungeon/vampirequeen_clean_v1",
                "members": [
                    {"id": "takemedungeon/vampirequeen_clean_v1", "label": "Portrait"},
                    {"id": "takemedungeon/VampireQueen_clean", "label": "Chibi"},
                    {"id": "takemedungeon/crazy_clean", "label": "Crazy Chibi"},
                    {"id": "takemedungeon/vam_50", "label": "Cut-In"},
                    {"id": "takemedungeon/CG-10650_clean", "label": "CG"},
                    {"id": "takemedungeon/CG_10202_clean_50_", "label": "w/ Una HCG"},
                    {"id": "takemedungeon/CG_10204_clean_50", "label": "w/ Una CG"},
                    {"id": "takemedungeon/CG_10601_part1_clean", "label": "Climax Part 1"},
                    {"id": "takemedungeon/CG_10601_part2_clean", "label": "Climax Part 2"},
                ],
            },
            {
                "root": "takemedungeon/Miniboss_Stand_steam_clean",
                "members": [
                    {"id": "takemedungeon/Miniboss_Stand_steam_clean", "label": "Portrait"},
                    {"id": "takemedungeon/pamela_chibi_clean", "label": "Chibi"},
                    {"id": "takemedungeon/pml_50", "label": "Cut-In"},
                    {"id": "takemedungeon/CG_10303_clean", "label": "CG"},
                    {"id": "takemedungeon/CG_10301_clean_50", "label": "Defeat HCG"},
                    {"id": "takemedungeon/CG_10302_clean_steam_50", "label": "Bondage HCG"},
                ],
            },
            {
                "root": "takemedungeon/Boss_Stand_Clean",
                "members": [
                    {"id": "takemedungeon/Boss_Stand_Clean", "label": "Portrait"},
                    {"id": "takemedungeon/mona_chibi_clean", "label": "Chibi"},
                    {"id": "takemedungeon/mona_50", "label": "Cut-In"},
                    {"id": "takemedungeon/CG_10404_clean", "label": "CG"},
                    {"id": "takemedungeon/CG_10503N", "label": "Wedding CG"},
                    {"id": "takemedungeon/CG_10402_clean", "label": "Defeat HCG"},
                    {"id": "takemedungeon/CG_10403_clean_50", "label": "Restraint HCG"},
                    {"id": "takemedungeon/CG_10502_clean_50", "label": "Mistress HCG"},
                ],
            },
            {
                "root": "takemedungeon/Queen_clean_v1",
                "members": [
                    {"id": "takemedungeon/Queen_clean_v1", "label": "Portrait"},
                    {"id": "takemedungeon/Succubusqueen_clean", "label": "Chibi"},
                    {"id": "takemedungeon/sus_50", "label": "Cut-In"},
                    {"id": "takemedungeon/CG_N20103_clean", "label": "CG"},
                ],
            },
            {
                "root": "takemedungeon/Succubus_clean",
                "members": [
                    {"id": "takemedungeon/Succubus_clean", "label": "Chibi (4 Skins)"},
                    {"id": "takemedungeon/black_clean_v1", "label": "Blackey"},
                    {"id": "takemedungeon/blue_clean", "label": "Bluey"},
                    {"id": "takemedungeon/pink_clean_v1", "label": "Pinky"},
                    {"id": "takemedungeon/yellow_clean_v1", "label": "Yello"},
                ],
            },
            {
                "root": "takemedungeon/Char_Noah_clean",
                "members": [
                    {"id": "takemedungeon/Char_Noah_clean", "label": "Portrait"},
                    {"id": "takemedungeon/noah_chibi", "label": "Chibi"},
                ],
            },
            {
                "root": "takemedungeon/Nekomata_Black",
                "members": [
                    {"id": "takemedungeon/Nekomata_Black", "label": "Black"},
                    {"id": "takemedungeon/Nekomata_White", "label": "White"},
                    {"id": "takemedungeon/Nekomata_Yellow", "label": "Yellow"},
                ],
            },
            {
                "root": "takemedungeon/BigTentacles_clean",
                "members": [
                    {"id": "takemedungeon/BigTentacles_clean", "label": "Big"},
                    {"id": "takemedungeon/SmallTentacles_clean", "label": "Small"},
                    {"id": "takemedungeon/SmallTentacles_green", "label": "Small (Green)"},
                ],
            },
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
    print(f"Wrote scenes ({len(scenes)}), interactive ({len(interactive)}), names ({len(names)}), family ({len(families['families'])}) — 0 CJK verified!")


if __name__ == "__main__":
    main()
