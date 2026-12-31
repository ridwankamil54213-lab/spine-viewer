#!/usr/bin/env python3
"""Extract Shoujou Kaisen MP4 video BGs, Wwise audio (.bnk/.wem -> .opus via vgmstream-cli), and card WebP thumbs."""
import glob
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy

UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f2"

FULL_RAW = "/srv/spine-assets/shoujoukaisen/full-raw"
TABLES_DIR = "/srv/spine-assets/shoujoukaisen/analysis/tables"
AUDIO_INDEX_PATH = "/srv/spine-assets/shoujoukaisen/analysis/audio_index.json"

ASSETS_SPINE = "/root/spine-viewer/assets/shoujoukaisen"
ASSETS_L2D = "/root/spine-viewer/assets/shoujoukaisen-l2d"
ASSETS_VIDEO = "/root/spine-viewer/assets/shoujoukaisen-video"
ASSETS_AUDIO = "/root/spine-viewer/assets/shoujoukaisen-audio"
THUMBS_SPINE = "/root/spine-viewer/public/thumbs/shoujoukaisen"
THUMBS_L2D = "/root/spine-viewer/public/thumbs/shoujoukaisen-l2d"


def strip_prefix(data: bytes) -> bytes:
    first = data.find(b"UnityFS\x00")
    if first != 0:
        return data
    second = data.find(b"UnityFS\x00", first + 1)
    return data if second == -1 else data[second:]


def fnv1_32(name: str) -> int:
    h = 0x811C9DC5
    for b in name.lower().encode("ascii", errors="ignore"):
        h = (h * 0x01000193) & 0xFFFFFFFF
        h ^= b
    return h


def parse_bnk_full(path: str):
    """Parse DIDX, DATA, and HIRC (Sound/RandomContainer/Action/Event) from a Wwise BNK."""
    buf = open(path, "rb").read()
    off = 0
    didx = []
    data_off = None
    hirc_events = {}      # event_id -> [action_ids]
    hirc_actions = {}     # action_id -> target_id
    hirc_sounds = {}      # sound_id -> source_wem_id
    hirc_containers = {}  # container_id -> [child_ids]

    while off + 8 <= len(buf):
        cid = buf[off:off + 4]
        csz = struct.unpack_from("<I", buf, off + 4)[0]
        off += 8
        body = buf[off:off + csz]
        if cid == b"DIDX":
            for i in range(0, csz - (csz % 12), 12):
                wid, woff, wlen = struct.unpack_from("<III", body, i)
                didx.append((wid, woff, wlen))
        elif cid == b"DATA":
            data_off = off
        elif cid == b"HIRC" and csz >= 4:
            cnt = struct.unpack_from("<I", body, 0)[0]
            pos = 4
            for _ in range(cnt):
                if pos + 5 > len(body):
                    break
                htype = body[pos]
                hlen = struct.unpack_from("<I", body, pos + 1)[0]
                hbody = body[pos + 5:pos + 5 + hlen]
                pos += 5 + hlen
                if len(hbody) < 4:
                    continue
                oid = struct.unpack_from("<I", hbody, 0)[0]
                if htype == 2 and len(hbody) >= 13:
                    # Wwise Sound (v135/v140+): sid(4), plugin(4), streamType(1), sourceID(4), ...
                    src_id = struct.unpack_from("<I", hbody, 9)[0]
                    hirc_sounds[oid] = src_id
                elif htype == 3 and len(hbody) >= 10:
                    # EventAction: sid(4), scope(1), actionType(1), idExt(4)
                    id_ext = struct.unpack_from("<I", hbody, 6)[0]
                    hirc_actions[oid] = id_ext
                elif htype == 4 and len(hbody) >= 5:
                    # Event: sid(4), numActions(1) + uint32[] actionIDs
                    na = hbody[4]
                    acts = []
                    for j in range(na):
                        if 5 + (j + 1) * 4 <= len(hbody):
                            acts.append(struct.unpack_from("<I", hbody, 5 + j * 4)[0])
                    hirc_events[oid] = acts
                elif htype == 5 and len(hbody) >= 12:
                    # RanSeqCntr: collect embedded child IDs matching later sounds/containers
                    pass
        off += csz

    wems = []
    wem_set = set()
    if didx and data_off is not None:
        for wid, woff, wlen in didx:
            wems.append((wid, buf[data_off + woff:data_off + woff + wlen]))
            wem_set.add(wid)

    # Resolve event_id -> [wem_ids]
    event_map = {}
    for ev_id, acts in hirc_events.items():
        found = []
        for aid in acts:
            tgt = hirc_actions.get(aid)
            if tgt is None:
                continue
            if tgt in hirc_sounds:
                sw = hirc_sounds[tgt]
                if sw in wem_set and sw not in found:
                    found.append(sw)
            elif tgt in wem_set and tgt not in found:
                found.append(tgt)
        if found:
            event_map[str(ev_id)] = found

    return wems, event_map


def decode_wem_to_opus(wem_bytes: bytes, out_opus: str, bitrate: str = "48k", channels: int = 1) -> bool:
    if os.path.isfile(out_opus) and os.path.getsize(out_opus) > 200:
        return True
    os.makedirs(os.path.dirname(out_opus), exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".wem", delete=False) as tf_wem:
        tf_wem.write(wem_bytes)
        wem_p = tf_wem.name
    wav_p = wem_p + ".wav"
    tmp_opus = out_opus + ".tmp.opus"
    try:
        r1 = subprocess.run(["vgmstream-cli", "-o", wav_p, wem_p], capture_output=True)
        if r1.returncode != 0 or not os.path.isfile(wav_p) or os.path.getsize(wav_p) < 100:
            return False
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-i", wav_p,
            "-c:a", "libopus", "-b:a", bitrate, "-ac", str(channels), "-vbr", "on", tmp_opus,
        ]
        r2 = subprocess.run(cmd, capture_output=True)
        if r2.returncode != 0 or not os.path.isfile(tmp_opus) or os.path.getsize(tmp_opus) < 100:
            return False
        os.replace(tmp_opus, out_opus)
        return True
    finally:
        for p in (wem_p, wav_p, tmp_opus):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def copy_videos():
    print("=== Extracting MP4 videos ===", flush=True)
    src_dir = os.path.join(FULL_RAW, "movie")
    os.makedirs(ASSETS_VIDEO, exist_ok=True)
    copied = 0
    for fn in sorted(os.listdir(src_dir)):
        if not fn.lower().endswith(".mp4"):
            continue
        dst = os.path.join(ASSETS_VIDEO, fn)
        src = os.path.join(src_dir, fn)
        if not os.path.isfile(dst) or os.path.getsize(dst) != os.path.getsize(src):
            shutil.copy2(src, dst)
        copied += 1
    print(f"  Copied {copied} MP4s -> {ASSETS_VIDEO}", flush=True)
    return copied


def extract_audio():
    print("=== Extracting Wwise audio (.bnk/.wem -> .opus) ===", flush=True)
    snd_dir = os.path.join(FULL_RAW, "sound/Android")
    if not os.path.isdir(snd_dir):
        print("  MISS sound/Android")
        return {}

    audio_idx = {"marry": {}, "voice": {}, "bgm": [], "event_map": {}}
    tasks = []  # (kind, bank_stem, wem_id_or_name, wem_bytes, out_path, bitrate, channels)

    for fn in sorted(os.listdir(snd_dir)):
        fp = os.path.join(snd_dir, fn)
        stem = os.path.splitext(fn)[0]
        if fn.endswith(".wem"):
            out_p = os.path.join(ASSETS_AUDIO, "bgm", f"{stem}.opus")
            tasks.append(("bgm", stem, stem, open(fp, "rb").read(), out_p, "64k", 2))
            audio_idx["bgm"].append(f"/shoujoukaisen-audio/bgm/{stem}.opus")
        elif fn.endswith(".bnk") and fn.startswith(("hs_", "c_", "Play_")):
            wems, ev_map = parse_bnk_full(fp)
            if fn.startswith("hs_"):
                kind = "marry"
                audio_idx["marry"][stem] = [str(w[0]) for w in wems]
                if ev_map:
                    audio_idx["event_map"][stem] = ev_map
                for wid, wbuf in wems:
                    out_p = os.path.join(ASSETS_AUDIO, "marry", stem, f"{wid}.opus")
                    tasks.append((kind, stem, str(wid), wbuf, out_p, "48k", 1))
            elif fn.startswith("c_"):
                kind = "voice"
                audio_idx["voice"][stem] = [str(w[0]) for w in wems]
                for wid, wbuf in wems:
                    out_p = os.path.join(ASSETS_AUDIO, "voice", stem, f"{wid}.opus")
                    tasks.append((kind, stem, str(wid), wbuf, out_p, "48k", 1))
            elif fn.startswith("Play_"):
                kind = "play_bgm"
                if ev_map:
                    audio_idx["event_map"][stem] = ev_map
                for wid, wbuf in wems:
                    name = f"{stem}_{wid}"
                    out_p = os.path.join(ASSETS_AUDIO, "bgm", f"{name}.opus")
                    tasks.append((kind, stem, name, wbuf, out_p, "48k", 1))
                    audio_idx["bgm"].append(f"/shoujoukaisen-audio/bgm/{name}.opus")

    # Map known hs_<hero>_N event hashes against audio_index event_map
    marry_actions_p = os.path.join(TABLES_DIR, "table_MarryAction.json")
    if os.path.isfile(marry_actions_p):
        ma = json.load(open(marry_actions_p, encoding="utf-8"))
        hash_to_name = {}
        for _, row in ma.get("config", {}).items():
            cv = row.get("8") if isinstance(row, dict) else (row[7] if isinstance(row, list) and len(row) > 7 else "")
            if cv:
                hash_to_name[str(fnv1_32(cv))] = cv
        named_events = {}
        for bank, emap in audio_idx["event_map"].items():
            for eh, wids in emap.items():
                nm = hash_to_name.get(eh)
                if nm:
                    named_events[nm] = [f"/shoujoukaisen-audio/marry/{bank}/{wid}.opus" for wid in wids]
        audio_idx["named_marry_events"] = named_events
        print(f"  Resolved {len(named_events)} exact hs_* voice events via FNV-1 HIRC", flush=True)

    print(f"  Encoding {len(tasks)} WEM streams -> Opus (10 workers)...", flush=True)
    ok = fail = 0
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = [ex.submit(decode_wem_to_opus, t[3], t[4], t[5], t[6]) for t in tasks]
        for i, fut in enumerate(as_completed(futs), 1):
            if fut.result():
                ok += 1
            else:
                fail += 1
            if i % 500 == 0 or i == len(tasks):
                print(f"    [{i}/{len(tasks)}] ok={ok} fail={fail}", flush=True)

    audio_idx["encoded_ok"] = ok
    audio_idx["encoded_fail"] = fail
    with open(AUDIO_INDEX_PATH, "w", encoding="utf-8") as fp:
        json.dump(audio_idx, fp, indent=1)
    print(f"  Saved {AUDIO_INDEX_PATH} (ok={ok}, fail={fail})", flush=True)
    return audio_idx


def get_col(row, idx1):
    if isinstance(row, dict):
        return row.get(str(idx1))
    if isinstance(row, list) and 0 <= idx1 - 1 < len(row):
        return row[idx1 - 1]
    return None


def extract_thumbnails():
    print("=== Extracting card thumbnails -> WebP ===", flush=True)
    tex_dir = os.path.join(FULL_RAW, "texture")
    os.makedirs(THUMBS_SPINE, exist_ok=True)
    os.makedirs(THUMBS_L2D, exist_ok=True)

    # Build lookup from card asset stem -> list of texture paths
    extracted_cards = {}  # lower_stem -> webp filename
    assets = sorted(f for f in os.listdir(tex_dir) if f.endswith(".asset") and f.startswith(("herocard_", "marrycard_")))
    card_out_tmp = os.path.join(THUMBS_SPINE, "_cards")
    os.makedirs(card_out_tmp, exist_ok=True)

    ok = fail = 0
    for i, fn in enumerate(assets, 1):
        stem = fn[:-6].lower()
        fp = os.path.join(tex_dir, fn)
        is_marry = stem.startswith("marrycard_")
        out_dir = THUMBS_L2D if is_marry else THUMBS_SPINE
        out_webp = os.path.join(out_dir, f"{stem}.webp")
        if os.path.isfile(out_webp) and os.path.getsize(out_webp) > 200:
            extracted_cards[stem] = f"{'shoujoukaisen-l2d' if is_marry else 'shoujoukaisen'}/{stem}.webp"
            ok += 1
            continue
        try:
            env = UnityPy.load(io.BytesIO(strip_prefix(open(fp, "rb").read())))
            saved = False
            for obj in env.objects:
                if obj.type.name == "Texture2D":
                    d = obj.read()
                    if d.image is not None:
                        img = d.image.convert("RGBA") if d.image.mode not in ("RGB", "RGBA") else d.image
                        # Save clean crisp card thumb
                        img.save(out_webp, "WEBP", quality=85, method=4)
                        extracted_cards[stem] = f"{'shoujoukaisen-l2d' if is_marry else 'shoujoukaisen'}/{stem}.webp"
                        saved = True
                        break
            if saved:
                ok += 1
            else:
                fail += 1
        except Exception:
            fail += 1
        if i % 250 == 0 or i == len(assets):
            print(f"    [{i}/{len(assets)}] card webp ok={ok} fail={fail}", flush=True)

    # Remove unused temp dir
    try:
        os.rmdir(card_out_tmp)
    except OSError:
        pass

    # Map model stems -> webp using table_ArtResource + table_MarryLive2dRes + direct stem match
    spine_manifest = {}
    l2d_manifest = {}

    ar = json.load(open(os.path.join(TABLES_DIR, "table_ArtResource.json"), encoding="utf-8"))
    model_to_card = {}
    for _, row in ar.get("config", {}).items():
        mname = get_col(row, 3)  # name
        card = get_col(row, 7)   # iconBig
        if mname and card:
            model_to_card[str(mname).lower()] = str(card).lower()

    ml = json.load(open(os.path.join(TABLES_DIR, "table_MarryLive2dRes.json"), encoding="utf-8"))
    marry_to_card = {}
    for _, row in ml.get("config", {}).items():
        mname = get_col(row, 3)  # marryLive2d
        card = get_col(row, 6)   # marryHalf (marrycard_*)
        if mname and card:
            marry_to_card[str(mname).lower()] = str(card).lower()

    # Match Spine models
    for slug in sorted(os.listdir(ASSETS_SPINE)):
        if not os.path.isdir(os.path.join(ASSETS_SPINE, slug)):
            continue
        low = slug.lower()
        card_key = model_to_card.get(low) or marry_to_card.get(low)
        if not card_key:
            for cand in (f"herocard_{low}", f"marrycard_{low}"):
                if cand in extracted_cards:
                    card_key = cand
                    break
        if not card_key and low.startswith(("battlespine_", "q_", "bg_")):
            base = re.sub(r"^(battlespine_|q_|bg_)", "", low)
            card_key = model_to_card.get(base) or (f"herocard_{base}" if f"herocard_{base}" in extracted_cards else None)
        if card_key and card_key in extracted_cards:
            spine_manifest[f"shoujoukaisen/{slug}"] = extracted_cards[card_key]

    # Match Live2D models
    if os.path.isdir(ASSETS_L2D):
        for slug in sorted(os.listdir(ASSETS_L2D)):
            if not os.path.isdir(os.path.join(ASSETS_L2D, slug)):
                continue
            low = slug.lower()
            card_key = marry_to_card.get(low) or model_to_card.get(low)
            if not card_key:
                for cand in (f"marrycard_{low}", f"herocard_{low}", f"herocard_{re.sub(r'_?\d+$', '', low)}01"):
                    if cand in extracted_cards:
                        card_key = cand
                        break
            if card_key and card_key in extracted_cards:
                l2d_manifest[f"shoujoukaisen-l2d/{slug}"] = extracted_cards[card_key]

    with open(os.path.join(THUMBS_SPINE, "_manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(spine_manifest, fp, indent=1, ensure_ascii=False)
    with open(os.path.join(THUMBS_L2D, "_manifest.json"), "w", encoding="utf-8") as fp:
        json.dump(l2d_manifest, fp, indent=1, ensure_ascii=False)
    print(f"  Manifests saved: spine={len(spine_manifest)}, l2d={len(l2d_manifest)}", flush=True)


def main():
    copy_videos()
    extract_audio()
    extract_thumbnails()
    print("\nMEDIA EXTRACTION COMPLETE!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
