#!/usr/bin/env python3
"""
Build in-game R18 HCG scene timelines (EN/JA dialogue + JP voice acting +
background H-SFX + BGM + dynamic Spine 4.3 combined skins) for all 10 HCGs of
*Kaiju Princess: Super Survivor Showdown* (KPSSS).

Outputs:
  - assets/kaijuprincess-sss-audio/*.mp3
  - data/kaijuprincess-sss-scenes.json

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess-sss/build_scenes.py [--force]
"""

import sys

# Avoid UnityPyBoost SIGSEGV on Python 3.14 before importing UnityPy.
sys.modules["UnityPy.UnityPyBoost"] = None

import argparse
import hashlib
import json
import os
import re
import struct
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fmod_toolkit
import pyfmodex
import UnityPy

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets" / "kaijuprincess-sss"
AUDIO_DIR = REPO_ROOT / "assets" / "kaijuprincess-sss-audio"
OUT_JSON = REPO_ROOT / "data" / "kaijuprincess-sss-scenes.json"
AUDIO_BASE = "/kaijuprincess-sss-audio"

DEFAULT_BASE = Path(
    "/srv/spine-assets/kaijuprincess-survivor/extracted/Kaiju Princess SSS"
)
EBX_KEY = b"NeverGonnaGiveYouUp"

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
NON_ASCII_RE = re.compile(r"[^A-Za-z0-9._-]+")
MULTI_US_RE = re.compile(r"_+")

# (script_name, hcg_actor_name, model_folder)
HCG_TARGETS = [
    ("PC000_HCG_A", "PC000_HCG_01", "PC000_HCG_A"),
    ("PC000_HCG_B", "PC000_HCG_02", "PC000_HCG_B"),
    ("PC001_HCG_A", "PC001_HCG_01", "PC001_HCG_A"),
    ("PC001_HCG_B", "PC001_HCG_02", "PC001_HCG_B"),
    ("PC002_HCG_A", "PC002_HCG_01", "PC002_HCG_A"),
    ("PC002_HCG_B", "PC002_HCG_02", "PC002_HCG_B"),
    ("PC003_HCG_A", "PC003_HCG_01", "PC003_HCG_A"),
    ("PC004_HCG_A", "PC004_HCG_01", "PC004_HCG_A"),
    ("PC005_HCG_A", "PC005_HCG_01", "PC005_HCG_A"),
    ("PC006_HCG_A", "PC006_HCG_01", "PC006_HCG_A"),
]

# FMOD music path -> BGM.bank clip name
BGM_MAP = {
    "event:/BGM/AVG_Sexy": "14 AVG_Sexy 0518",
    "event:/BGM/AVG_Happy": "12 AVG_Happy 0518",
    "event:/BGM/AVG_Tense": "15 AVG_Tense 0508",
    "event:/BGM/AVG_Peaceful": "16 AVG_Peaceful 0514",
    "event:/BGM/HCG1": "HCG1",
    "event:/BGM/HCG2": "HCG2",
}

# Ordered (substring_in_fmod_event, label_tag, H.bank_clip_candidates, is_oneshot_climax)
H_SFX_RULES = [
    ("PC005_HCG_A_SFX_long", "Toy", ["PC005_HCG_A_SFX_long"], False),
    ("PC005_HCG_A_SFX_oneshot", "Climax", ["PC005_HCG_A_SFX_oneshot"], True),
    ("Squirt", "Climax", ["Funsya(8)"], True),
    ("Shasei", "Climax", ["Shasei1"], True),
    ("Cum", "Climax", ["Shasei1"], True),
    ("Blowjob", "Blowjob", ["Rhythm_Blowjob5(1)", "Rhythm_Blowjob1"], False),
    ("Paizuri_Wet", "Paizuri", ["Paizuri_Wet_Normal2"], False),
    ("Paizuri_Dry", "Paizuri", ["Paizuri_Dry_Normal2"], False),
    ("Paizuri", "Paizuri", ["Paizuri_Dry_Normal2"], False),
    ("Ride_Wet", "Riding", ["Ride_Wet_Fast_2", "Ride_Wet_Normal_condom"], False),
    ("Ride_Dry", "Riding", ["Ride_Dry_Normal_1"], False),
    ("Thrust_Water", "Thrust", ["Tanetsuke_Piston2", "Tanetsuke_Piston3"], False),
    ("Piston", "Thrust", ["Tanetsuke_Piston2"], False),
    ("Caress_Water", "Caress", ["1.Fingering_Slow(1)"], False),
    ("Handjob", "Handjob", ["Handjob4", "Handjob1"], False),
    ("Kunni", "Oral", ["Kunni12(1)", "Kunni2(1)"], False),
    ("Lick", "Lick", ["4.Licking_sound"], False),
    ("Kiss", "Kiss", ["11.Pero_Kiss_sound", "9.Kiss2"], False),
    ("Cloth_Dry", "Cloth", ["Paizuri_Dry_Normal_Clothed_Friction"], False),
    ("Tit_Fuck", "Paizuri", ["Paizuri_Wet_Normal2", "Paizuri_Dry_Normal2"], False),
    ("In_Water", "Thrust", ["Inserted_sound8", "Squelch3(Normal)"], False),
    ("Oil_Massage", "Massage", ["1.Fingering_Slow(1)"], False),
    ("Rub_Universal", "Rub", ["Squelch3(Normal)"], False),
    ("Cowbell", "Cowbell", ["Cowbell02Gb5"], False),
    ("Impact", "Impact", ["impact_05"], True),
    ("Vibrator", "Toy", ["Squelch1(Slow)"], False),
    ("Squelch", "Wet", ["Squelch3(Normal)", "Squelch1(Slow)"], False),
    ("Spank", "Spank", ["Spank1"], False),
    ("Whip", "Whip", ["Whip4"], False),
    ("Rope", "Rope", ["Rope_Creak_1", "Rope_Creak_2"], False),
]


def xor_fast(data: bytes, key: bytes) -> bytes:
    out = bytearray(len(data))
    rep = key * 4096
    rlen = len(rep)
    k_int = int.from_bytes(rep, "little")
    pos = 0
    n = len(data)
    while pos + rlen <= n:
        out[pos : pos + rlen] = (
            int.from_bytes(data[pos : pos + rlen], "little") ^ k_int
        ).to_bytes(rlen, "little")
        pos += rlen
    if pos < n:
        rem = n - pos
        out[pos:] = (
            int.from_bytes(data[pos:], "little") ^ int.from_bytes(rep[:rem], "little")
        ).to_bytes(rem, "little")
    return bytes(out)


def load_bundle(path: Path):
    raw = path.read_bytes()
    if raw[:4] == b"EBX1":
        orig_len = struct.unpack_from("<Q", raw, 5)[0]
        return UnityPy.load(xor_fast(raw[13 : 13 + orig_len], EBX_KEY))
    return UnityPy.load(raw)


def clean_text(s: str) -> str:
    if not s:
        return ""
    s = TAG_RE.sub("", s)
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = WS_RE.sub(" ", s).strip()
    return s


def compact(v):
    if isinstance(v, dict):
        if "hasValue" in v:
            if not v["hasValue"]:
                return None
            return compact(v.get("value", v.get("rawValue")))
        out = {}
        for k, val in v.items():
            if k in (
                "PlaybackSpot",
                "playbackSpot",
                "Indent",
                "indent",
                "ConditionalExpression",
                "spot",
                "raw",
            ):
                continue
            cv = compact(val)
            if cv not in (None, "", [], False):
                out[k] = cv
        return out or None
    if isinstance(v, list):
        lst = [compact(x) for x in v]
        lst = [x for x in lst if x is not None]
        return lst or None
    return v


def sanitize_stem(prefix: str, name: str, used: dict[tuple[str, str], str], rev: dict[str, str]) -> str:
    key = (prefix, name)
    if key in used:
        return used[key]
    stem = NON_ASCII_RE.sub("_", name.strip().lower())
    stem = MULTI_US_RE.sub("_", stem).strip("._-")
    if not stem:
        stem = hashlib.md5(name.encode("utf-8")).hexdigest()[:10]
    cand = f"{prefix}_{stem}" if prefix else stem
    if len(cand) > 88:
        h = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        cand = f"{cand[:79]}_{h}"
    if cand in rev and rev[cand] != f"{prefix}:{name}":
        h = hashlib.md5(f"{prefix}:{name}".encode("utf-8")).hexdigest()[:8]
        cand = f"{cand}_{h}"
    used[key] = cand
    rev[cand] = f"{prefix}:{name}"
    return cand


def extract_fsb5_slices(bank_path: Path) -> list[bytes]:
    raw = bank_path.read_bytes()
    slices = []
    pos = 0
    while True:
        off = raw.find(b"FSB5", pos)
        if off < 0 or off + 60 > len(raw):
            break
        _ver, _n, shdr, nsz, dsz = struct.unpack_from("<5I", raw, off + 4)
        end = off + 60 + shdr + nsz + dsz
        if end <= len(raw) and shdr + nsz + dsz > 0:
            slices.append(raw[off:end])
            pos = end
        else:
            pos = off + 4
    if not slices:
        raise RuntimeError(f"No FSB5 slice found in {bank_path}")
    return slices


def index_bank(sys_obj, bank_path: Path) -> dict[str, tuple[int, int, int]]:
    slices = extract_fsb5_slices(bank_path)
    out = {}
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


def read_subsound_wav(sub) -> bytes:
    fmt = sub.format
    channels = int(fmt.channels)
    bits = int(fmt.bits)
    sample_rate = int(sub.default_frequency)
    plen = int(sub.get_length(pyfmodex.enums.TIMEUNIT.PCMBYTES))
    sub.seek_data(0)
    chunks = []
    remaining = plen
    while remaining > 0:
        buf, nread = sub.read_data(min(remaining, 1024 * 1024))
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


def encode_mp3(wav_bytes: bytes, out_path: Path, normalize: bool = False):
    tmp_path = out_path.with_suffix(".mp3.tmp")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "wav", "-i", "pipe:0"]
    if normalize:
        cmd.extend(["-af", "loudnorm=I=-15:TP=-1.5:LRA=11"])
    cmd.extend(["-c:a", "libmp3lame", "-q:a", "4", "-f", "mp3", str(tmp_path)])
    proc = subprocess.run(cmd, input=wav_bytes, capture_output=True, check=False)
    if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"ffmpeg failed for {out_path.name}: {proc.stderr.decode('utf-8', 'ignore')[:300]}"
        )
    tmp_path.replace(out_path)


def extract_bank_clips(
    sys_obj,
    bank_path: Path,
    index: dict[str, tuple[int, int, int]],
    wanted: dict[str, Path],
    label: str,
    force: bool = False,
    normalize: bool = False,
    max_workers: int = 8,
):
    todo = defaultdict(list)
    skipped = 0
    for nm, out_path in wanted.items():
        if out_path.is_file() and out_path.stat().st_size > 0 and not force:
            skipped += 1
            continue
        if nm not in index:
            raise KeyError(f"[{label}] Clip missing in {bank_path.name}: {nm}")
        s_idx, sub_idx, _ms = index[nm]
        todo[s_idx].append((sub_idx, nm, out_path))

    if not todo:
        print(f"  [{label}] 0 to extract ({skipped} already cached)", flush=True)
        return

    out_dir = next(iter(wanted.values())).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    slices = extract_fsb5_slices(bank_path)
    total = sum(len(v) for v in todo.values())
    done = 0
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
                for b0 in range(0, len(items), BATCH):
                    batch = items[b0 : b0 + BATCH]
                    for sub_idx, nm, out_path in batch:
                        sub = snd.get_subsound(sub_idx)
                        wav_bytes = read_subsound_wav(sub)
                        futures.append(
                            (nm, pool.submit(encode_mp3, wav_bytes, out_path, normalize))
                        )
                    for nm, fut in futures:
                        fut.result()
                        done += 1
                    futures.clear()
                    if done % 64 == 0 or done == total:
                        print(f"  [{label}] {done}/{total} encoded...", flush=True)
            finally:
                snd.release()


def load_char_names(resources_path: Path) -> dict[str, str]:
    env = UnityPy.load(str(resources_path))
    out = {}
    for o in env.objects:
        if o.type.name != "MonoBehaviour":
            continue
        raw_d = o.get_raw_data()
        if b"Character_Name/PC000" not in raw_d:
            continue

        def u32(buf, off):
            return struct.unpack_from("<I", buf, off)[0]

        def al4(off):
            return (off + 3) & ~3

        for m in re.finditer(rb"Character_Name/[A-Za-z0-9_]+", raw_d):
            start = m.start()
            tlen = u32(raw_d, start - 4)
            if tlen != len(m.group(0)):
                continue
            term = m.group(0).decode("utf-8")
            p = al4(start + tlen)
            for skip in (0, 4, 8):
                if p + skip + 4 <= len(raw_d) and u32(raw_d, p + skip) == 6:
                    q = p + skip + 4
                    vals = []
                    ok = True
                    for _ in range(6):
                        if q + 4 > len(raw_d):
                            ok = False
                            break
                        sl = u32(raw_d, q)
                        q += 4
                        if sl > 200 or q + sl > len(raw_d):
                            ok = False
                            break
                        vals.append(raw_d[q : q + sl].decode("utf-8", "ignore"))
                        q = al4(q + sl)
                    if ok and vals[0]:
                        out[term] = vals[0]
                    break
        if out:
            break
    return out


def probe_skel_meta(folders: list[str]) -> dict[str, dict]:
    js = r"""
const fs = require('fs');
const path = require('path');
const core43 = require('/root/spine-viewer/node_modules/@esotericsoftware/spine-core');
const base = process.argv[1];
const folders = JSON.parse(process.argv[2]);
const out = {};
for (const folder of folders) {
  const full = path.join(base, folder);
  const skf = fs.readdirSync(full).find(f => f.endsWith('.skel'));
  const atf = fs.readdirSync(full).find(f => f.endsWith('.atlas'));
  const atlas = new core43.TextureAtlas(fs.readFileSync(path.join(full, atf), 'utf8'));
  for (const p of atlas.pages) {
    p.setTexture({ setFilters(){}, setWraps(){}, dispose(){}, getImage: () => ({ width: p.width, height: p.height }) });
  }
  const data = new core43.SkeletonBinary(new core43.AtlasAttachmentLoader(atlas)).readSkeletonData(new Uint8Array(fs.readFileSync(path.join(full, skf))));
  out[folder] = {
    version: data.version,
    skins: data.skins.map(s => s.name),
    anims: data.animations.map(a => a.name),
  };
}
console.log(JSON.stringify(out));
"""
    r = subprocess.run(
        ["node", "-e", js, str(ASSETS_DIR), json.dumps(folders)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(r.stdout)


def human_phase_label(anim: str, tag: str = "") -> str:
    base = anim.replace("_", " ").strip()
    if tag and tag.lower() not in base.lower():
        return f"{base} · {tag}"
    return base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=str(DEFAULT_BASE))
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    base = Path(args.base)
    r18_bundle = base / "KPSSS_Data" / "StreamingAssets" / "aa" / "StandaloneWindows64" / "r18_assets_all.bundle"
    resources_path = base / "KPSSS_Data" / "resources.assets"
    sa_dir = base / "KPSSS_Data" / "StreamingAssets"

    print("1. Loading character names & r18_assets_all.bundle ...", flush=True)
    char_names = load_char_names(resources_path)
    print(f"   Loaded {len(char_names)} speaker names", flush=True)

    env_r18 = load_bundle(r18_bundle)
    scripts = {}
    fmod_events = {}
    i2_r18 = {}
    for o in env_r18.objects:
        if o.type.name != "MonoBehaviour":
            continue
        try:
            t = o.read_typetree()
        except Exception:
            continue
        nm = t.get("m_Name", "")
        if "lines" in t and "textMap" in t:
            scripts[nm] = t
        elif nm.endswith("_FmodEvents"):
            fmod_events[nm] = t.get("events", [])
        elif "mSource" in t and "mTerms" in t.get("mSource", {}):
            for tm in t["mSource"]["mTerms"]:
                ls = tm.get("Languages", [])
                en = clean_text(ls[0]) if len(ls) > 0 else ""
                ja = clean_text(ls[3]) if len(ls) > 3 else ""
                i2_r18[tm["Term"]] = (en, ja)

    print(f"   Loaded {len(scripts)} HCG scripts, {len(fmod_events)} FmodEvents, {len(i2_r18)} I2 R18 terms", flush=True)

    print("2. Probing Spine 4.3.23 metadata (skins & anims) via Node ...", flush=True)
    skel_meta = probe_skel_meta([t[2] for t in HCG_TARGETS])

    print("3. Indexing FMOD banks (BGM.bank, H.bank, VC_H_ja.bank) ...", flush=True)
    sys_obj = pyfmodex.System()
    sys_obj.init(maxchannels=64)
    bgm_idx = index_bank(sys_obj, sa_dir / "BGM.bank")
    h_idx = index_bank(sys_obj, sa_dir / "H.bank")
    vch_idx = index_bank(sys_obj, sa_dir / "VC_H_ja.bank")
    print(f"   BGM={len(bgm_idx)}, H={len(h_idx)}, VC_H_ja={len(vch_idx)}", flush=True)

    used_names: dict[tuple[str, str], str] = {}
    rev_names: dict[str, str] = {}
    wanted_bgm: dict[str, Path] = {}
    wanted_h: dict[str, Path] = {}
    wanted_vch: dict[str, Path] = {}
    unmatched_sfx = set()

    def reg_audio(bank_kind: str, clip_name: str) -> str:
        prefix = {"bgm": "bgm", "h": "h", "vch": ""}[bank_kind]
        stem = sanitize_stem(prefix, clip_name, used_names, rev_names)
        out_p = AUDIO_DIR / f"{stem}.mp3"
        if bank_kind == "bgm":
            wanted_bgm[clip_name] = out_p
        elif bank_kind == "h":
            wanted_h[clip_name] = out_p
        else:
            wanted_vch[clip_name] = out_p
        return f"{AUDIO_BASE}/{stem}.mp3"

    scenes = {}
    total_voiced = 0

    print("4. Building 10 R18 HCG scene timelines ...", flush=True)
    for script_name, hcg_actor, folder in HCG_TARGETS:
        model_id = f"kaijuprincess-sss/{folder}"
        sc = scripts[script_name]
        meta = skel_meta[folder]
        valid_skins = set(meta["skins"])
        valid_anims = set(meta["anims"])

        rm = {r["rid"]: r for r in sc.get("references", {}).get("RefIds", [])}
        tmap = dict(zip(sc["textMap"]["idToText"]["keys"], sc["textMap"]["idToText"]["values"]))
        evs = fmod_events.get(f"{folder}_FmodEvents", [])

        # Group FMOD SFX events by animationName
        ev_by_anim: dict[str, list[dict]] = defaultdict(list)
        for ev in evs:
            an = ev.get("animationName", "")
            fn = ev.get("fmodEventName", "")
            if an and "/SFX/H/" in fn:
                ev_by_anim[an].append(ev)

        def sfx_for_anim(anim_name: str):
            bg_urls = []
            enter_urls = []
            flash = False
            tag = ""
            for ev in ev_by_anim.get(anim_name, []):
                fn = ev.get("fmodEventName", "")
                matched = False
                for sub, lbl, cands, is_cut_oneshot in H_SFX_RULES:
                    if sub.lower() in fn.lower():
                        matched = True
                        chosen = next((c for c in cands if c in h_idx), None)
                        if not chosen:
                            break
                        url = reg_audio("h", chosen)
                        if is_cut_oneshot or ev.get("isCut") == 1 and sub in ("Squirt", "Shasei", "Cum"):
                            if url not in enter_urls:
                                enter_urls.append(url)
                            flash = True
                            if not tag:
                                tag = lbl
                        else:
                            if url not in bg_urls and len(bg_urls) < 2:
                                bg_urls.append(url)
                            if not tag:
                                tag = lbl
                        break
                if not matched:
                    unmatched_sfx.add(fn)
            return bg_urls, enter_urls, flash, tag

        # Walk Naninovel lines
        hcg_active = False
        cur_skins: list[str] = []
        pending_skins: list[str] | None = None
        pending_flash = False
        cur_bgm_clip = BGM_MAP["event:/BGM/AVG_Sexy"]
        phases = []
        cur_phase = None

        for ln in sc.get("lines", []):
            r = rm.get(ln["rid"], {})
            cls = r.get("type", {}).get("class", "")
            if cls == "CommandScriptLine":
                cm = rm.get(r["data"].get("command", {}).get("rid"), {})
                ccls = cm.get("type", {}).get("class", "")
                cd = compact(cm.get("data", {})) or {}
                if ccls == "FmodCommand":
                    mp = cd.get("musicPath")
                    if mp in BGM_MAP and BGM_MAP[mp] in bgm_idx:
                        if hcg_active or mp == "event:/BGM/AVG_Sexy":
                            cur_bgm_clip = BGM_MAP[mp]
                elif ccls == "Spawn":
                    pth = str(cd.get("Path") or "")
                    if "White" in pth or "Flash" in pth:
                        pending_flash = True
                elif ccls == "SpineExpendCommand":
                    ida = cd.get("IdAndAppearance") or {}
                    aname = ida.get("name", "")
                    if aname != hcg_actor:
                        continue
                    if cd.get("Visible") == 0:
                        if hcg_active:
                            break
                        continue
                    hcg_active = True
                    emo = cd.get("emo")
                    if emo:
                        new_skins = [sk for sk in emo if sk in valid_skins]
                        if new_skins != cur_skins:
                            cur_skins = new_skins
                            pending_skins = list(cur_skins)
                    queue = cd.get("SpineAnimationQueue")
                    if queue:
                        target_anim = next((a for a in reversed(queue) if a in valid_anims), None)
                        if target_anim:
                            cur_phase = {
                                "anim": target_anim,
                                "skins": list(cur_skins),
                                "lines": [],
                                "flash": pending_flash,
                            }
                            phases.append(cur_phase)
                            pending_skins = None
                            pending_flash = False
            elif cls == "GenericTextScriptLine" and hcg_active:
                for c in r["data"].get("inlinedCommands", []):
                    cm = rm.get(c["rid"], {})
                    if cm.get("type", {}).get("class") != "PrintText":
                        continue
                    cd = compact(cm.get("data", {})) or {}
                    parts = (cd.get("Text") or {}).get("parts") or []
                    en_parts, ja_parts = [], []
                    clip_key = None
                    for pt in parts:
                        pid = pt.get("id")
                        raw_txt = pt.get("text")
                        if pid and pid in tmap:
                            term = tmap[pid].lstrip("$")
                            if not clip_key and "/" in term:
                                clip_key = term.rsplit("/", 1)[-1]
                            en_t, ja_t = i2_r18.get(term, ("", ""))
                            if en_t:
                                en_parts.append(en_t)
                            if ja_t:
                                ja_parts.append(ja_t)
                        elif raw_txt:
                            en_parts.append(clean_text(str(raw_txt)))
                    en = clean_text(" ".join(en_parts))
                    ja = clean_text(" ".join(ja_parts))
                    if not en and not ja:
                        continue

                    auth_raw = cd.get("AuthorId") or ""
                    speaker = ""
                    if auth_raw:
                        auth_term = auth_raw.lstrip("$")
                        speaker = char_names.get(auth_term, auth_term.rsplit("/", 1)[-1])

                    voice_url = None
                    if clip_key and clip_key in vch_idx:
                        voice_url = reg_audio("vch", clip_key)
                        ms = vch_idx[clip_key][2]
                        secs = round(max(1.8, ms / 1000.0 + 0.45), 2)
                    else:
                        secs = round(max(2.0, min(6.5, 1.4 + len(en) / 22.0)), 2)

                    if cur_phase is None:
                        fallback_anim = meta["anims"][0]
                        cur_phase = {
                            "anim": fallback_anim,
                            "skins": list(cur_skins),
                            "lines": [],
                            "flash": False,
                        }
                        phases.append(cur_phase)

                    line_obj = {
                        "speaker": speaker,
                        "text": en,
                        "textZh": ja,
                        "seconds": secs,
                    }
                    if voice_url:
                        line_obj["voice"] = voice_url
                    if pending_skins is not None:
                        line_obj["skins"] = pending_skins
                        pending_skins = None
                    if pending_flash:
                        line_obj["flash"] = True
                        pending_flash = False
                    cur_phase["lines"].append(line_obj)

        # Post-process phases & assign H-SFX
        bgm_url = reg_audio("bgm", cur_bgm_clip)
        final_phases = []
        audio_tracks = []
        seen_tracks = set()
        for ph in phases:
            if not ph["lines"]:
                continue
            bg_sfx, enter_sfx, ev_flash, tag = sfx_for_anim(ph["anim"])
            secs = round(sum(ln["seconds"] for ln in ph["lines"]), 2)
            out_ph = {
                "anim": ph["anim"],
                "label": human_phase_label(ph["anim"], tag),
                "seconds": secs,
                "skins": ph["skins"],
                "lines": ph["lines"],
            }
            if bg_sfx:
                out_ph["sfx"] = bg_sfx
            if enter_sfx:
                out_ph["enterSfx"] = enter_sfx
            if ph["flash"] or ev_flash:
                out_ph["flash"] = True
            for ln in ph["lines"]:
                v = ln.get("voice")
                if v and v not in seen_tracks:
                    seen_tracks.add(v)
                    audio_tracks.append(v)
            final_phases.append(out_ph)

        n_lines = sum(len(p["lines"]) for p in final_phases)
        n_voiced = sum(1 for p in final_phases for ln in p["lines"] if ln.get("voice"))
        total_voiced += n_voiced
        scenes[model_id] = {
            "script": script_name,
            "altLang": "JA",
            "censor": False,
            "bgm": bgm_url,
            "touch": [],
            "phases": final_phases,
            "audio": {
                "lang": "JA",
                "tracks": audio_tracks,
            },
        }
        print(
            f"   {folder:14s} bgm={cur_bgm_clip:18s} phases={len(final_phases):2d} "
            f"lines={n_lines:3d} voiced={n_voiced:2d} sfx_ph={sum(1 for p in final_phases if p.get('sfx') or p.get('enterSfx')):2d}",
            flush=True,
        )

    if unmatched_sfx:
        print(f"   (unmatched H-SFX events: {len(unmatched_sfx)}) sample={sorted(unmatched_sfx)[:12]}", flush=True)

    print(
        f"\n5. Extracting MP3s: BGM={len(wanted_bgm)}, H-SFX={len(wanted_h)}, VC_H_ja={len(wanted_vch)} ...",
        flush=True,
    )
    extract_bank_clips(sys_obj, sa_dir / "BGM.bank", bgm_idx, wanted_bgm, "BGM", force=args.force, normalize=True, max_workers=4)
    extract_bank_clips(sys_obj, sa_dir / "H.bank", h_idx, wanted_h, "H-SFX", force=args.force, max_workers=8)
    extract_bank_clips(sys_obj, sa_dir / "VC_H_ja.bank", vch_idx, wanted_vch, "VC_H_ja", force=args.force, max_workers=8)
    sys_obj.release()

    # Self-validation against parsed Spine 4.3.23 metadata and disk MP3s
    checked_urls = set()
    for model_id, sc_out in scenes.items():
        folder = model_id.split("/", 1)[1]
        meta = skel_meta[folder]
        valid_anims = set(meta["anims"])
        valid_skins = set(meta["skins"])
        assert len(sc_out["phases"]) >= 6, f"{model_id}: too few phases ({len(sc_out['phases'])})"
        urls = [sc_out["bgm"]]
        for ph in sc_out["phases"]:
            assert ph["anim"] in valid_anims, f"{model_id}: invalid anim {ph['anim']}"
            for skn in ph.get("skins") or []:
                assert skn in valid_skins, f"{model_id}: invalid skin {skn}"
            urls.extend(ph.get("sfx") or [])
            urls.extend(ph.get("enterSfx") or [])
            for ln in ph["lines"]:
                for skn in ln.get("skins") or []:
                    assert skn in valid_skins, f"{model_id}: invalid line skin {skn}"
                if ln.get("voice"):
                    urls.append(ln["voice"])
        for u in urls:
            if u in checked_urls:
                continue
            fn = u.rsplit("/", 1)[-1]
            mp3_p = AUDIO_DIR / fn
            assert mp3_p.is_file() and mp3_p.stat().st_size > 0, f"{model_id}: missing MP3 {mp3_p}"
            checked_urls.add(u)

    assert len(scenes) == 10, f"Expected 10 scenes, got {len(scenes)}"
    assert total_voiced >= 390, f"Expected >= 390 voiced lines, got {total_voiced}"

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(scenes, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"\nOK: wrote {OUT_JSON} ({OUT_JSON.stat().st_size / 1024:.1f} KiB) | "
        f"scenes={len(scenes)} | total_voiced={total_voiced} | verified_mp3s={len(checked_urls)}",
        flush=True,
    )


if __name__ == "__main__":
    main()
