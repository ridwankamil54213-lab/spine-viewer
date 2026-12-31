#!/srv/venv-spine/bin/python
"""
Build Mitao Utopia (v1.12.2 iOS) full interactive upgrade data & Opus audio:
  - Extracts referenced FMOD clips (voice, H-SFX, moans, ButtPlug, BGM) ->
    /root/spine-viewer/assets/mitao-utopia-audio/{voice,sfx,bgm}/*.opus
  - Writes /root/spine-viewer/data/mitao-scenes.json (42 hfront/hspecial ctScene + freeH, NO subtitles)
  - Writes /root/spine-viewer/data/mitao-interactive.json (142 interactive rigs: h, front/avg, back, ass/boob/down)

User requirement: NO subtitles (text="", textZh="", speaker="", noSubtitle=true, freeH.ono.words=[]).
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
import fmod_toolkit  # MUST be imported before pyfmodex
import pyfmodex
import UnityPy

STATE = Path("/srv/spine-assets/mitao")
ALL = STATE / "all-bundles"
REPO = Path("/root/spine-viewer")
ASSETS_MITAO = REPO / "assets" / "mitao-utopia"
SHADOW_DIR = REPO / "assets" / "mitao-utopia-extra" / "shadow"
AUDIO_ROOT = REPO / "assets" / "mitao-utopia-audio"
DATA_OUT = REPO / "data"
CACHE_PATH = DATA_OUT / "models-cache.json"

NON_ASCII_RE = re.compile(r"[^A-Za-z0-9._-]+")
MULTI_US_RE = re.compile(r"_+")


def safe_bytes(v) -> bytes:
    if isinstance(v, bytes):
        return v
    if isinstance(v, str):
        return v.encode("utf-8", "surrogateescape")
    return bytes(v or b"")


def ascii_stem(name: str) -> str:
    s = NON_ASCII_RE.sub("_", name.strip())
    s = MULTI_US_RE.sub("_", s).strip("._-")
    if not s or any(ord(c) > 127 for c in name):
        h = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        s = (s[:64] + "_" if s else "clip_") + h
    if len(s) > 96:
        h = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        s = f"{s[:87]}_{h}"
    return s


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
        b"RIFF", data_len + 36, b"WAVE", b"fmt ", 16,
        audio_format, channels, sample_rate,
        sample_rate * channels * bits // 8,
        channels * bits // 8, bits,
        b"data", data_len,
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


class MitaoFmodIndex:
    """Indexes voice (CN preferred + defaultavgbank), AutoBank SFX.1..12, and Music.1..5."""

    def __init__(self):
        self.sys_obj = pyfmodex.System()
        self.sys_obj.init(maxchannels=32, flags=pyfmodex.flags.INIT_FLAGS.NORMAL)
        self.slices: list[bytes] = []
        # clip_key -> (slice_idx, sub_idx, ms, source_group)
        # Keys stored as (category, clip_name) so voice/sfx/bgm don't collide
        self.clips: dict[tuple[str, str], tuple[int, int, int, str]] = {}
        self.voice_by_hero: dict[str, dict[str, tuple[int, int, int]]] = defaultdict(dict)
        self.sfx_by_name: dict[str, tuple[int, int, int]] = {}
        self.bgm_by_name: dict[str, tuple[int, int, int]] = {}

        manifest = json.loads((STATE / "manifest.json").read_text(encoding="utf-8"))
        bundles = [b["BundleName"] for b in manifest["Bundles"]]
        mode = pyfmodex.flags.MODE.OPENMEMORY | pyfmodex.flags.MODE.CREATESTREAM

        def load_bundle(bn: str, cat: str, hero_id: str | None = None, overwrite: bool = True) -> None:
            p = ALL / bn
            if not p.is_file():
                return
            env = UnityPy.load(str(p))
            for o in env.objects:
                if o.type.name != "TextAsset":
                    continue
                d = o.read()
                raw = safe_bytes(d.m_Script)
                for fsb in extract_fsb5_slices(raw):
                    s_idx = len(self.slices)
                    self.slices.append(fsb)
                    ex = pyfmodex.structures.CREATESOUNDEXINFO(length=len(fsb))
                    snd = self.sys_obj.create_sound(fsb, mode, ex)
                    try:
                        for i in range(snd.num_subsounds):
                            sub = snd.get_subsound(i)
                            nm = sub.name.decode("utf-8", "replace") if isinstance(sub.name, bytes) else sub.name
                            if not nm:
                                continue
                            ms = int(sub.get_length(pyfmodex.enums.TIMEUNIT.MS))
                            if cat == "voice" and hero_id:
                                if overwrite or nm not in self.voice_by_hero[hero_id]:
                                    self.voice_by_hero[hero_id][nm] = (s_idx, i, ms)
                                    self.clips[(f"voice:{hero_id}", nm)] = (s_idx, i, ms, bn)
                            elif cat == "sfx":
                                if overwrite or nm not in self.sfx_by_name:
                                    self.sfx_by_name[nm] = (s_idx, i, ms)
                                    self.clips[("sfx", nm)] = (s_idx, i, ms, bn)
                            elif cat == "bgm":
                                if overwrite or nm not in self.bgm_by_name:
                                    self.bgm_by_name[nm] = (s_idx, i, ms)
                                    self.clips[("bgm", nm)] = (s_idx, i, ms, bn)
                    finally:
                        snd.release()

        # 1. Load defaultavgbank voice first, then overwrite/enrich with lang_chinesesimplified voice
        for bn in sorted(bundles):
            m = re.match(r"^assets_res_audio_defaultavgbank_voice_\d+_(\d+)\.bundle$", bn)
            if m:
                load_bundle(bn, "voice", hero_id=m.group(1), overwrite=False)
        for bn in sorted(bundles):
            m = re.match(r"^assets_res_audio_lang_chinesesimplified_voice_\d+_(\d+)_", bn)
            if m:
                load_bundle(bn, "voice", hero_id=m.group(1), overwrite=True)

        # 2. Load AutoBank SFX.1..12
        for bn in sorted(bundles):
            if re.match(r"^assets_res_audio_autobank_sfx_\d+\.bundle$", bn):
                load_bundle(bn, "sfx", overwrite=False)

        # 3. Load Music.1..5
        for bn in sorted(bundles):
            if re.match(r"^assets_res_audio_defaultavgbank_music_\d+\.bundle$", bn):
                load_bundle(bn, "bgm", overwrite=False)

        print(
            f"Indexed Mitao FMOD: {len(self.slices)} FSB5 chunks | "
            f"{len(self.voice_by_hero)} heroes ({sum(len(v) for v in self.voice_by_hero.values())} voice clips) | "
            f"{len(self.sfx_by_name)} SFX | {len(self.bgm_by_name)} BGM",
            flush=True,
        )

    def extract(self, jobs_map: dict[tuple[str, str], tuple[int, int, Path, str, bool]], max_workers: int = 8) -> tuple[int, int]:
        """jobs_map: key -> (slice_idx, sub_idx, out_path, bitrate, normalize)."""
        by_slice: dict[int, list[tuple[int, Path, str, bool]]] = defaultdict(list)
        skipped = 0
        seen_paths: set[Path] = set()
        for _k, (s_idx, sub_idx, out_p, br, norm) in sorted(jobs_map.items(), key=lambda kv: str(kv[1][2])):
            if out_p in seen_paths:
                continue
            seen_paths.add(out_p)
            if out_p.is_file() and out_p.stat().st_size > 0:
                skipped += 1
                continue
            by_slice[s_idx].append((sub_idx, out_p, br, norm))
        if not by_slice:
            return (0, skipped)

        mode = pyfmodex.flags.MODE.OPENMEMORY | pyfmodex.flags.MODE.OPENONLY
        futs = []
        done = 0
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for s_idx, items in sorted(by_slice.items()):
                fsb = self.slices[s_idx]
                ex = pyfmodex.structures.CREATESOUNDEXINFO(length=len(fsb))
                snd = self.sys_obj.create_sound(fsb, mode, ex)
                try:
                    for sub_idx, out_p, br, norm in items:
                        sub = snd.get_subsound(sub_idx)
                        wav = read_subsound_wav(sub)
                        futs.append(pool.submit(encode_wav_to_opus, wav, out_p, br, norm))
                finally:
                    snd.release()
            for fut in as_completed(futs):
                fut.result()
                done += 1
                if done % 250 == 0 or done == len(futs):
                    print(f"  encoded audio: {done}/{len(futs)}", flush=True)
        return (done, skipped)

    def close(self) -> None:
        self.sys_obj.release()


def main() -> None:
    (AUDIO_ROOT / "voice").mkdir(parents=True, exist_ok=True)
    (AUDIO_ROOT / "sfx").mkdir(parents=True, exist_ok=True)
    (AUDIO_ROOT / "bgm").mkdir(parents=True, exist_ok=True)

    # Load model metadata (animations + skins) from models-cache.json
    cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    model_meta: dict[str, dict[str, Any]] = {}
    for m in cache.get("models", []):
        if m.get("game") == "mitao-utopia":
            model_meta[m["id"]] = m
    print(f"Loaded {len(model_meta)} mitao-utopia models from models-cache.json", flush=True)

    fmod = MitaoFmodIndex()
    audio_jobs: dict[tuple[str, str], tuple[int, int, Path, str, bool]] = {}
    url_cache: dict[tuple[str, str], str] = {}

    def use_voice(hero_id: str, clip_name: str) -> str:
        hv = fmod.voice_by_hero.get(hero_id, {})
        if clip_name not in hv:
            return ""
        ck = (f"voice:{hero_id}", clip_name)
        if ck in url_cache:
            return url_cache[ck]
        s_idx, sub_idx, _ms = hv[clip_name]
        # Include hero_id prefix only if clip doesn't already carry it (avoids collisions)
        stem = ascii_stem(clip_name if hero_id in clip_name else f"{hero_id}_{clip_name}")
        out_p = AUDIO_ROOT / "voice" / f"{stem}.opus"
        audio_jobs[ck] = (s_idx, sub_idx, out_p, "64k", False)
        u = f"/mitao-utopia-audio/voice/{stem}.opus"
        url_cache[ck] = u
        return u

    def voice_dur(hero_id: str, clip_name: str) -> float:
        info = fmod.voice_by_hero.get(hero_id, {}).get(clip_name)
        return round(max(1.8, info[2] / 1000.0 + 0.4), 2) if info else 2.5

    def use_sfx(clip_name: str) -> str:
        if clip_name not in fmod.sfx_by_name:
            return ""
        ck = ("sfx", clip_name)
        if ck in url_cache:
            return url_cache[ck]
        s_idx, sub_idx, _ms = fmod.sfx_by_name[clip_name]
        stem = ascii_stem(clip_name)
        out_p = AUDIO_ROOT / "sfx" / f"{stem}.opus"
        audio_jobs[ck] = (s_idx, sub_idx, out_p, "64k", False)
        u = f"/mitao-utopia-audio/sfx/{stem}.opus"
        url_cache[ck] = u
        return u

    def use_bgm(clip_name: str | None) -> str | None:
        if not clip_name or clip_name not in fmod.bgm_by_name:
            return None
        ck = ("bgm", clip_name)
        if ck in url_cache:
            return url_cache[ck]
        s_idx, sub_idx, _ms = fmod.bgm_by_name[clip_name]
        stem = ascii_stem(clip_name)
        out_p = AUDIO_ROOT / "bgm" / f"{stem}.opus"
        audio_jobs[ck] = (s_idx, sub_idx, out_p, "96k", True)
        u = f"/mitao-utopia-audio/bgm/{stem}.opus"
        url_cache[ck] = u
        return u

    def pick_bgm_for_hero(hid: str, kind: str) -> str | None:
        names = sorted(fmod.bgm_by_name.keys())
        if kind == "back":
            cands = [f"bgm_ba_01_001", "bgm_ba_02_001", "bgm_ba_402_01"]
        else:
            cands = [
                *[n for n in names if n.startswith(f"bgm_main_{hid}")],
                *[n for n in names if n.startswith(f"bgm_date_{hid}")],
                "bgm_avgGeneral_06" if kind == "h" else "bgm_01General_01",
                "bgm_02General_01",
            ]
        for c in cands:
            if c in fmod.bgm_by_name:
                return use_bgm(c)
        return None

    def pick_sfx_list(*names: str) -> list[str]:
        out = []
        for nm in names:
            u = use_sfx(nm)
            if u and u not in out:
                out.append(u)
        return out

    # Pre-bind core shared H-SFX
    sfx_insert = pick_sfx_list("insert1")
    sfx_piston_slow = pick_sfx_list("h_piston1.1", "h_piston1.2", "h_piston1.3")
    sfx_piston_fast = pick_sfx_list("fastpiston1", "h_piston2.1", "h_piston2.2")
    sfx_finish = pick_sfx_list("finish1", "finish2")
    sfx_slap = pick_sfx_list("dickslap1")
    sfx_plug_in = pick_sfx_list("ButtPlug_In")
    sfx_plug_sw = pick_sfx_list("ButtPlug_Switch.1", "ButtPlug_Switch.2")
    sfx_plug_out = pick_sfx_list("ButtPlug_Out")

    def hero_clips_matching(hid: str, *patterns: str) -> list[str]:
        hv = fmod.voice_by_hero.get(hid, {})
        hits = []
        for nm in sorted(hv):
            for pat in patterns:
                if re.search(pat, nm, re.I):
                    if nm not in hits:
                        hits.append(nm)
                    break
        return hits

    # --- Helper: partition H voice clips for hfront (01) vs hspecial (02/03) ---
    def get_h_voice_buckets(hid: str, is_special: bool) -> dict[str, list[str]]:
        hv = sorted(fmod.voice_by_hero.get(hid, {}).keys())
        # Filter to hero's own H clips when available (otherwise fallback to any H/moan clips)
        own_h = [c for c in hv if (c.startswith(f"H_{hid}_") or "hText" in c) and hid in c]
        pref_tag = "_02_" if is_special else "_01_"
        alt_tags = ("_02_", "_03_") if is_special else ("_01_",)
        preferred = [c for c in own_h if any(t in c for t in alt_tags)]
        pool = preferred if len(preferred) >= 4 else own_h
        moans_soft = [c for c in hv if re.search(r"moan_0?[123](?:\.\d+)?_" + re.escape(hid), c, re.I) or re.search(r"lightmoan|midmoan", c, re.I)]
        moans_hard = [c for c in hv if re.search(r"moan_0?[456](?:\.\d+)?_" + re.escape(hid), c, re.I) or re.search(r"hardmoan", c, re.I)]
        all_moans = [c for c in hv if "moan" in c.lower()]
        if not moans_soft:
            moans_soft = all_moans[:3]
        if not moans_hard:
            moans_hard = all_moans[3:7] or all_moans[:3]

        # Also check global AutoBank moans if hero has none
        def fallback_global_moans():
            return [n for n in sorted(fmod.sfx_by_name) if f"moan_" in n.lower() and hid in n]

        if not moans_soft and not moans_hard:
            gm = fallback_global_moans()
            moans_soft = gm[:2]
            moans_hard = gm[2:4] or gm[:2]

        idle = [c for c in pool if re.search(r"idle_?start", c, re.I)][:4]
        enter = [c for c in pool if re.search(r"progress25|start|in_?idle|pre", c, re.I) and c not in idle][:4]
        if not enter:
            enter = moans_soft[:2]
        slow = [c for c in pool if re.search(r"progress50|progress75|inProgress(?!150)", c, re.I)][:5]
        if not slow:
            slow = moans_soft[:3]
        power = [c for c in pool if re.search(r"progress100|progress150|inProgress150|fast", c, re.I)][:5]
        if not power:
            power = moans_hard[:3] or moans_soft[:3]
        climax = [c for c in pool if re.search(r"cumming|finish[123]", c, re.I)][:5]
        if not climax:
            climax = moans_hard[-2:]
        after = [c for c in pool if re.search(r"finish_?idle|finish_?out", c, re.I)][:4]
        return {
            "idle": idle,
            "enter": enter,
            "slow": slow,
            "power": power,
            "climax": climax,
            "after": after,
            "moans_soft": moans_soft,
            "moans_hard": moans_hard,
            "all_moans": all_moans or moans_soft + moans_hard,
        }

    scenes: dict[str, Any] = {}
    interactive: dict[str, Any] = {}

    def make_silent_line(hid: str, clip_name: str) -> dict[str, Any]:
        return {
            "speaker": "",
            "text": "",
            "textZh": "",
            "voice": use_voice(hid, clip_name),
            "seconds": voice_dur(hid, clip_name),
            "sfx": [],
        }

    # --- 1. Build ctScene + freeH + mtMode for all 42 hfront / hspecial ---
    h_ids_by_hero: dict[str, dict[str, str]] = defaultdict(dict)
    for mid in sorted(model_meta):
        slug = mid.split("/", 1)[1]
        m = re.match(r"^(hfront|hspecial)_(\d{4,6})(?:_.*)?$", slug)
        if m:
            h_ids_by_hero[m.group(2)][m.group(1)] = mid

    for mid, m in sorted(model_meta.items()):
        slug = mid.split("/", 1)[1]
        anims = m.get("animations") or []
        anim_set = set(anims)
        skins = m.get("skins") or ["default"]
        skin_set = set(skins)

        # ---- HFRONT / HSPECIAL ----
        mh = re.match(r"^(hfront|hspecial)_(\d{4,6})(?:_.*)?$", slug)
        if mh:
            kind_pref, hid = mh.group(1), mh.group(2)
            is_spec = kind_pref == "hspecial"
            b = get_h_voice_buckets(hid, is_spec)
            bgm_u = pick_bgm_for_hero(hid, "h")

            def pick_a(*cands: str) -> str:
                for c in cands:
                    if c in anim_set:
                        return c
                return anims[0] if anims else ""

            a_idle = pick_a("h_1_1_idle")
            a_enter = pick_a("h_1_2_idle", "h_1_2_in_idle")
            a_slow = pick_a("h_1_2_in_move")
            a_power = pick_a("h_1_2_in_move_power", "h_1_2_in_move")
            a_climax = pick_a("h_1_2_in_finish")
            a_after = pick_a("h_1_2_in_finish_idle", "h_1_2_hend_idle")

            def build_phase(label: str, anim: str, speed: float, clips: list[str], sfx_urls: list[str], fallback_sec: float = 5.0) -> dict[str, Any]:
                lines = [make_silent_line(hid, c) for c in clips if c in fmod.voice_by_hero.get(hid, {})]
                lines = [l for l in lines if l["voice"]]
                sec = round(max(fallback_sec, sum(l["seconds"] for l in lines) + 0.4), 2) if lines else fallback_sec
                return {
                    "label": label,
                    "anim": anim,
                    "speed": speed,
                    "seconds": sec,
                    "skins": [],
                    "mix": [],
                    "lines": lines,
                    "sfx": list(sfx_urls),
                }

            phases = [
                build_phase("Idle", a_idle, 1.0, b["idle"], [], 4.5),
                build_phase("Enter", a_enter, 1.0, b["enter"], sfx_insert, 4.5),
                build_phase("Slow", a_slow, 1.0, b["slow"], sfx_piston_slow, 6.0),
                build_phase("Power", a_power, 1.35, b["power"], sfx_piston_fast, 6.0),
                build_phase("Climax", a_climax, 1.0, b["climax"], sfx_finish, 4.5),
                build_phase("Afterglow", a_after, 1.0, b["after"], [], 5.0),
            ]
            # Touch moans + audio track list
            touch_urls = [use_voice(hid, c) for c in b["all_moans"][:8]]
            touch_urls = [u for u in touch_urls if u]
            all_voice_tracks: list[str] = []
            seen_vt: set[str] = set()
            for ph in phases:
                for l in ph["lines"]:
                    if l["voice"] and l["voice"] not in seen_vt:
                        seen_vt.add(l["voice"])
                        all_voice_tracks.append(l["voice"])

            soft_moan_urls = [use_voice(hid, c) for c in b["moans_soft"][:3]]
            hard_moan_urls = [use_voice(hid, c) for c in b["moans_hard"][:3]]
            climax_v_urls = [use_voice(hid, c) for c in b["climax"][:1]]
            soft_stage_sfx = [u for u in (sfx_piston_slow[:2] + soft_moan_urls[:1]) if u]
            fast_stage_sfx = [u for u in (sfx_piston_fast[:2] + hard_moan_urls[:1]) if u]
            climax_sfx = [u for u in (climax_v_urls + sfx_finish) if u]

            scenes[mid] = {
                "phases": phases,
                "bgm": bgm_u,
                "touch": touch_urls,
                "censor": False,
                "noSubtitle": True,
                "source": "hscene",
                "audio": {"lang": "JP", "tracks": all_voice_tracks or touch_urls},
                "freeH": {
                    "positions": [
                        {
                            "label": "H",
                            "stages": [
                                {"min": 0, "max": 49, "anim": a_slow, "minSpeed": 0.75, "maxSpeed": 1.35, "sfx": soft_stage_sfx},
                                {"min": 50, "max": 100, "anim": a_power, "minSpeed": 1.1, "maxSpeed": 1.9, "sfx": fast_stage_sfx},
                            ],
                            "climax": {
                                "anim": a_climax,
                                "afterAnim": a_after,
                                "duration": 4.5,
                                "sfx": climax_sfx,
                                "afterSfx": [],
                            },
                        }
                    ],
                    "ono": {"words": []},
                },
            }

            shadow_file = f"{hid}{'h2' if is_spec else 'h1'}.png"
            shadow_url = f"/mitao-utopia-extra/shadow/{shadow_file}" if (SHADOW_DIR / shadow_file).is_file() else None
            # Fallback to h1 if h2 doesn't exist
            if not shadow_url and is_spec and (SHADOW_DIR / f"{hid}h1.png").is_file():
                shadow_url = f"/mitao-utopia-extra/shadow/{hid}h1.png"

            render_anims = [a for a in ("h_1_2_render0", "h_1_2_render1", "h_1_2_render2") if a in anim_set]
            click_anim = "h_1_idle_click_all" if "h_1_idle_click_all" in anim_set else None
            sib_key = "hfront" if is_spec else "hspecial"
            interactive[mid] = {
                "kind": "h",
                "heroId": hid,
                "renderAnims": render_anims,
                "clickAnim": click_anim,
                "clickVoices": touch_urls[:4],
                "shadow": shadow_url,
                "insideModelId": "mitao-utopia/inside_10001" if "mitao-utopia/inside_10001" in model_meta else None,
                "flowModelId": "mitao-utopia/flow_10001" if "mitao-utopia/flow_10001" in model_meta else None,
                "siblingH": h_ids_by_hero[hid].get(sib_key),
                "bgm": bgm_u,
            }
            continue

        # ---- FRONT / AVG ----
        mf = re.match(r"^(front|avg)_(\d{4,6})$", slug)
        if mf:
            hid = mf.group(2)
            bgm_u = pick_bgm_for_hero(hid, "front")
            ordered_skins = [s for s in ("default", "Upgrade1", "Upgrade2", "Upgrade4", "alter") if s in skin_set]
            for s in skins:
                if s not in ordered_skins:
                    ordered_skins.append(s)

            expr_defs = [
                ("normal", "Normal", "idle_0", "idle_0_talk"),
                ("shy", "Shy", "idle_0_shy", "idle_0_shy_talk"),
                ("excited", "Excited", "idle_0_excited", "idle_0_excited_talk"),
                ("angry", "Angry", "idle_0_angry", "idle_0_angry_talk"),
                ("sad", "Sad", "idle_0_sad", "idle_0_sad_talk"),
                ("avg", "AVG", "idle_0_avg", "idle_0_avg_talk"),
                ("facial", "Facial", "idle_0_facial_1", "idle_0_facial_1_talk"),
            ]
            expressions = []
            for eid, elbl, eanim, etalk in expr_defs:
                if eanim in anim_set:
                    expressions.append({
                        "id": eid,
                        "label": elbl,
                        "anim": eanim,
                        "talkAnim": etalk if etalk in anim_set else None,
                    })

            v_head = [use_voice(hid, c) for c in hero_clips_matching(hid, r"ClickHead", r"sfx_si_Greeting", r"sfx_si_Likability1")[:4]]
            v_boob = [use_voice(hid, c) for c in hero_clips_matching(hid, r"ClickBoob", r"sfx_si_Touch", r"sfx_si_Multitouch")[:4]]
            v_down = [use_voice(hid, c) for c in hero_clips_matching(hid, r"ClickDown", r"clickdown", r"sfx_si_Likability2")[:4]]
            v_touch = [use_voice(hid, c) for c in hero_clips_matching(hid, r"sfx_si_Talk", r"sfx_si_Touch", r"sfx_si_Greeting", r"sfx_si_Multitouch", r"sfx_si_Likability")[:6]]
            zones: dict[str, Any] = {}
            if "idle_0_click_head" in anim_set:
                zones["head"] = {"anim": "idle_0_click_head", "voices": [u for u in v_head if u]}
            if "idle_0_click_boob" in anim_set:
                zones["boob"] = {"anim": "idle_0_click_boob", "voices": [u for u in v_boob if u]}
            if "idle_0_click_down" in anim_set:
                zones["down"] = {"anim": "idle_0_click_down", "voices": [u for u in v_down if u]}
            touch_anims = [a for a in ("idle_0_click_1", "idle_0_click_2") if a in anim_set]
            if touch_anims:
                zones["touch"] = {"anims": touch_anims, "voices": [u for u in v_touch if u]}

            interactive[mid] = {
                "kind": "front",
                "heroId": hid,
                "idleAnim": "idle_0" if "idle_0" in anim_set else (anims[0] if anims else ""),
                "skins": ordered_skins,
                "expressions": expressions,
                "zones": zones,
                "bgm": bgm_u,
            }
            continue

        # ---- BACK ----
        mb = re.match(r"^back_(\d{4,6})$", slug)
        if mb:
            hid = mb.group(1)
            bgm_u = pick_bgm_for_hero(hid, "back")
            ordered_skins = [s for s in ("default", "Upgrade1", "Upgrade2", "Upgrade3", "Upgrade4") if s in skin_set]
            for s in skins:
                if s not in ordered_skins:
                    ordered_skins.append(s)

            v_atk = [use_voice(hid, c) for c in hero_clips_matching(hid, r"sfx_si_Attack", r"sfx_si_Combat")[:3]]
            v_sk = [use_voice(hid, c) for c in hero_clips_matching(hid, r"sfx_ba_skill3cg", r"sfx_si_Ascension", r"sfx_si_LevelUp")[:3]]
            v_slap = [use_voice(hid, c) for c in hero_clips_matching(hid, r"sfx_ba_slap", r"sfx_si_Hurt", r"moan_0?[123]")[:4]]
            actions = []
            for aid, lbl, an, loop, pre, vs in [
                ("idle", "Idle", "fight_idle", True, None, []),
                ("beg", "Beg", "fight_beg", True, "fight_idle_to_beg" if "fight_idle_to_beg" in anim_set else None, []),
                ("attack", "Attack", "fight_attack", False, None, [u for u in v_atk if u]),
                ("skill1", "Skill 1", "fight_skill_1_att", False, "fight_skill_1_pre" if "fight_skill_1_pre" in anim_set else None, [u for u in v_sk if u]),
                ("skill2", "Skill 2", "fight_skill_2_att", False, "fight_skill_2_pre" if "fight_skill_2_pre" in anim_set else None, [u for u in v_sk if u]),
            ]:
                if an in anim_set:
                    actions.append({"id": aid, "label": lbl, "anim": an, "loop": loop, "pre": pre, "voices": vs, "sfx": []})

            spank = None
            if "fight_spank" in anim_set:
                spank = {
                    "anim": "fight_spank",
                    "begAnim": "fight_beg_spank" if "fight_beg_spank" in anim_set else "fight_spank",
                    "voices": [u for u in v_slap if u],
                    "sfx": sfx_slap,
                }

            plug = None
            if "plug_in" in anim_set:
                v_pin = [use_voice(hid, c) for c in hero_clips_matching(hid, r"ButtPlug_In")[:2]]
                v_psw = [use_voice(hid, c) for c in hero_clips_matching(hid, r"ButtPlug_Switch")[:2]]
                v_pout = [use_voice(hid, c) for c in hero_clips_matching(hid, r"ButtPlug_Out")[:2]]
                plug = {
                    "inAnim": "plug_in",
                    "inIdle": "plug_in_idle" if "plug_in_idle" in anim_set else "plug_in",
                    "openAnim": "plug_open" if "plug_open" in anim_set else "plug_in",
                    "openIdle": "plug_open_idle" if "plug_open_idle" in anim_set else "plug_in_idle",
                    "outAnim": "plug_open_idle_to_fight_idle" if "plug_open_idle_to_fight_idle" in anim_set else None,
                    "voicesIn": [u for u in v_pin if u],
                    "voicesSwitch": [u for u in v_psw if u],
                    "voicesOut": [u for u in v_pout if u],
                    "sfxIn": sfx_plug_in,
                    "sfxSwitch": sfx_plug_sw,
                    "sfxOut": sfx_plug_out,
                }

            interactive[mid] = {
                "kind": "back",
                "heroId": hid,
                "skins": ordered_skins,
                "actions": actions,
                "spank": spank,
                "plug": plug,
                "bgm": bgm_u,
            }
            continue

        # ---- PART (ass / boob / down) ----
        mp = re.match(r"^(ass|boob|down)_(\d{4,6})$", slug)
        if mp:
            pkind = mp.group(1)
            if pkind == "ass":
                acts = []
                for aid, lbl, an, lp, sf in [
                    ("in", "Plug In", "plug_in", False, sfx_plug_in),
                    ("in_idle", "Plug Idle", "plug_in_idle", True, []),
                    ("open", "Plug Open", "plug_open_idle", True, sfx_plug_sw),
                    ("trans", "Switch", "plug_in_idle_to_plug_open_idle", False, sfx_plug_sw),
                ]:
                    if an in anim_set:
                        acts.append({"id": aid, "label": lbl, "anim": an, "loop": lp, "sfx": sf, "voices": []})
                interactive[mid] = {"kind": "part", "partType": "ass", "skins": skins, "actions": acts}
            elif pkind == "boob":
                acts = []
                for aid, lbl, an, lp in [
                    ("idle", "Idle", "tattoo_boob_idle", True),
                    ("ascend", "Ascend", "tattoo_boob_ascend", False),
                ]:
                    if an in anim_set:
                        acts.append({"id": aid, "label": lbl, "anim": an, "loop": lp, "sfx": [], "voices": []})
                interactive[mid] = {"kind": "part", "partType": "boob", "skins": skins, "actions": acts}
            elif pkind == "down":
                acts = []
                for aid, lbl, an, lp in [
                    ("idle", "Idle", "tattoo_down_idle", True),
                    ("rankup", "Rank Up", "tattoo_down_rankup", False),
                ]:
                    if an in anim_set:
                        acts.append({"id": aid, "label": lbl, "anim": an, "loop": lp, "sfx": [], "voices": []})
                interactive[mid] = {"kind": "part", "partType": "down", "skins": skins, "actions": acts}

    # --- 2. Extract all referenced audio clips to Opus ---
    print(f"\nExtracting {len(audio_jobs)} referenced FMOD clips to {AUDIO_ROOT} ...", flush=True)
    ext_cnt, skip_cnt = fmod.extract(audio_jobs, max_workers=8)
    fmod.close()
    print(f"Audio extraction done: extracted={ext_cnt}, skipped_existing={skip_cnt}", flush=True)

    # --- 3. Strict Validation ---
    def check_audio_url(u: str, ctx: str) -> None:
        if not u:
            return
        assert u.startswith("/mitao-utopia-audio/"), f"bad url {u} in {ctx}"
        rel = u[len("/mitao-utopia-audio/"):]
        assert (AUDIO_ROOT / rel).is_file(), f"MISSING audio {u} ({ctx})"

    for mid, sc in scenes.items():
        assert sc.get("noSubtitle") is True
        if sc.get("bgm"):
            check_audio_url(sc["bgm"], mid)
        for u in sc.get("touch") or []:
            check_audio_url(u, mid)
        for ph in sc["phases"]:
            assert ph["anim"] in set(model_meta[mid]["animations"]), f"{mid} bad anim {ph['anim']}"
            for u in ph.get("sfx") or []:
                check_audio_url(u, mid)
            for l in ph.get("lines") or []:
                assert l["text"] == "" and l["textZh"] == "" and l["speaker"] == "", f"{mid} has subtitle text!"
                check_audio_url(l["voice"], mid)
        assert sc["freeH"]["ono"]["words"] == [], f"{mid} has ono words!"
        for pos in sc["freeH"]["positions"]:
            for st in pos["stages"]:
                assert st["anim"] in set(model_meta[mid]["animations"])
                for u in st["sfx"]:
                    check_audio_url(u, mid)
            cl = pos.get("climax") or {}
            if cl.get("anim"):
                assert cl["anim"] in set(model_meta[mid]["animations"])
            for u in cl.get("sfx") or []:
                check_audio_url(u, mid)

    for mid, cfg in interactive.items():
        aset = set(model_meta[mid]["animations"])
        sset = set(model_meta[mid]["skins"])
        if cfg.get("bgm"):
            check_audio_url(cfg["bgm"], mid)
        if cfg.get("shadow"):
            rel = cfg["shadow"][len("/mitao-utopia-extra/"):]
            assert (REPO / "assets" / "mitao-utopia-extra" / rel).is_file(), f"MISSING shadow {cfg['shadow']}"
        for s in cfg.get("skins") or []:
            assert s in sset, f"{mid} bad skin {s}"
        for a in cfg.get("renderAnims") or []:
            assert a in aset, f"{mid} bad renderAnim {a}"
        for ex in cfg.get("expressions") or []:
            assert ex["anim"] in aset
            if ex.get("talkAnim"):
                assert ex["talkAnim"] in aset
        for z in (cfg.get("zones") or {}).values():
            if z.get("anim"):
                assert z["anim"] in aset
            for a in z.get("anims") or []:
                assert a in aset
            for u in z.get("voices") or []:
                check_audio_url(u, mid)
        for act in cfg.get("actions") or []:
            assert act["anim"] in aset
            if act.get("pre"):
                assert act["pre"] in aset
            for u in act.get("voices") or []:
                check_audio_url(u, mid)
            for u in act.get("sfx") or []:
                check_audio_url(u, mid)
        sp = cfg.get("spank")
        if sp:
            assert sp["anim"] in aset and sp["begAnim"] in aset
            for u in sp["voices"] + sp["sfx"]:
                check_audio_url(u, mid)
        pl = cfg.get("plug")
        if pl:
            for k in ("inAnim", "inIdle", "openAnim", "openIdle"):
                assert pl[k] in aset
            for u in pl["voicesIn"] + pl["voicesSwitch"] + pl["voicesOut"] + pl["sfxIn"] + pl["sfxSwitch"] + pl["sfxOut"]:
                check_audio_url(u, mid)

    scenes_path = DATA_OUT / "mitao-scenes.json"
    inter_path = DATA_OUT / "mitao-interactive.json"
    scenes_path.write_text(json.dumps(scenes, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    inter_path.write_text(json.dumps(interactive, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")

    cnt_k = defaultdict(int)
    for c in interactive.values():
        cnt_k[c["kind"]] += 1
    tot_vlines = sum(len(p["lines"]) for sc in scenes.values() for p in sc["phases"])
    tot_shadows = sum(1 for c in interactive.values() if c.get("shadow"))
    print(
        f"\nDONE!\n"
        f"  {scenes_path}: {len(scenes)} H-scenes (noSubtitle=True, {tot_vlines} voiced lines, 0 missing audio)\n"
        f"  {inter_path}: {len(interactive)} rigs {dict(cnt_k)} ({tot_shadows} with HSpineShadow)"
    )


if __name__ == "__main__":
    main()
