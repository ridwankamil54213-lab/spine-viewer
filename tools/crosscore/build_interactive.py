#!/usr/bin/env python3
"""Build data/cc-interaction.json (v2-stage) & data/crosscore-voices.json with EN-only subtitles."""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

BASE = Path("/root/spine-viewer")
CC_DIR = BASE / "assets/crosscore"
AUD_DIR = BASE / "assets/crosscore-audio"
NAMES_FILE = CC_DIR / "_names.json"
EXTRA_NAMES_FILE = BASE / "data/crosscore-extra-names.json"
ANALYSIS_DIR = Path("/srv/spine-assets/crosscore/analysis")
OUT_INTER = BASE / "data/cc-interaction.json"
OUT_VOICES = BASE / "data/crosscore-voices.json"

CJK_RE = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]")
ASCII_WORD_RE = re.compile(r"[A-Za-z]{2,}")


def en_only_text(s: object) -> str | None:
    if not isinstance(s, str):
        return None
    t = s.strip()
    if not t:
        return None
    if CJK_RE.search(t):
        return None
    if not ASCII_WORD_RE.search(t):
        return None
    return t


def clean_label(s: object, fallback: str) -> str:
    en = en_only_text(s)
    return en if en else fallback


def probe_anims(folder: Path) -> list[str]:
    jsons = sorted(folder.glob("*.json"))
    if jsons:
        try:
            d = json.loads(jsons[0].read_text(encoding="utf-8", errors="replace"))
            if isinstance(d, dict) and isinstance(d.get("animations"), dict):
                return sorted(d["animations"].keys())
        except Exception:
            pass
    return []


def pick_idle(anims: list[str]) -> str | None:
    for cand in ("idle", "idle1", "Idle", "stand", "idle_1", "in"):
        if cand in anims:
            return cand
    for a in anims:
        if "idle" in a.lower():
            return a
    return anims[0] if anims else None


def main() -> int:
    catalog = json.loads((ANALYSIS_DIR / "catalog.json").read_text(encoding="utf-8"))
    audio_logic = json.loads((ANALYSIS_DIR / "audio-logic.json").read_text(encoding="utf-8"))

    # Index local crosscore folders
    local_folders: dict[str, Path] = {}
    local_anims: dict[str, list[str]] = {}
    for p in sorted(CC_DIR.iterdir()):
        if not p.is_dir() or p.name.startswith("."):
            continue
        local_folders[p.name.lower()] = p
        local_anims[p.name] = probe_anims(p)
    print(f"Probed {len(local_folders)} local CrossCore rigs", flush=True)

    # Merged display names (_names.json + crosscore-extra-names.json)
    names_map = {}
    if NAMES_FILE.is_file():
        names_map.update(json.loads(NAMES_FILE.read_text(encoding="utf-8")))
    if EXTRA_NAMES_FILE.is_file():
        extra = json.loads(EXTRA_NAMES_FILE.read_text(encoding="utf-8"))
        for k, v in extra.items():
            if k not in names_map:
                names_map[k] = v

    # 1. Build data/cc-interaction.json
    raw_cues = catalog.get("cues") or {}
    raw_models = catalog.get("models") or []
    raw_asmrs = catalog.get("asmrs") or {}
    raw_prefabs = {k.lower(): v for k, v in (catalog.get("prefabs") or {}).items()}

    models_out = []
    used_cue_ids: set[str] = set()
    for m in raw_models:
        pf_raw = str(m.get("prefab") or "").strip()
        if not pf_raw:
            continue
        folder = local_folders.get(pf_raw.lower())
        if not folder:
            continue
        prefab = folder.name
        anims = local_anims.get(prefab, [])
        idle = pick_idle(anims)

        # Normalize variants to existing local folders
        variants = {}
        for vk, vv in (m.get("variants") or {}).items():
            vf = local_folders.get(str(vv).lower()) or local_folders.get(str(vk).lower())
            if vf:
                variants[vf.name] = vf.name

        actions_out = []
        for a in m.get("actions") or []:
            aids = a.get("audioId") or []
            if not isinstance(aids, list):
                aids = [aids] if aids is not None else []
            clean_aids = []
            for aid in aids:
                sk = str(aid)
                if (AUD_DIR / "voices" / f"{sk}.ogg").is_file():
                    clean_aids.append(sk)
                    used_cue_ids.add(sk)
            c = a.get("content") or {}
            # Keep only needed content keys
            clean_content = {}
            for ck in (
                "clicks", "isHide", "activation", "changeIdle", "changerole",
                "gestureDatas", "trackIndex", "conditions", "inIgnore", "asmr",
                "drag", "isSpineUI", "nextClick", "guochange", "reset7",
                "clickTime", "noFade", "randomActions", "noClick",
                "orderActions", "needIdle", "actions", "needClicks",
            ):
                if ck in c:
                    clean_content[ck] = c[ck]
            actions_out.append({
                "index": a.get("index"),
                "sName": a.get("sName") or "",
                "sType": a.get("sType") or 0,
                "role": a.get("role") or 1,
                "gesture": a.get("gesture") or 0,
                "areas": a.get("areas") or [],
                "audioId": clean_aids,
                "hideTxt": 1 if a.get("hideTxt") else 0,
                "content": clean_content,
            })

        nm_rec = names_map.get(f"crosscore/{prefab}") or {}
        display_name = clean_label(nm_rec.get("name"), prefab)
        display_title = clean_label(nm_rec.get("label"), "")

        pf_meta = raw_prefabs.get(prefab.lower()) or {}
        layers = pf_meta.get("layers") or []
        ml = pf_meta.get("mainLayer") or 0
        layer = layers[ml] if 0 <= ml < len(layers) else (layers[0] if layers else {})
        r = layer.get("render") or {}
        rx = float(r.get("x", layer.get("x", 0.0)) or 0.0)
        ry = float(r.get("y", layer.get("y", 0.0)) or 0.0)
        sx = float(r.get("scaleX", layer.get("sx", 1.0)) or 1.0)
        sy = float(r.get("scaleY", layer.get("sy", 1.0)) or 1.0)
        if abs(sx) < 1e-6:
            sx = 1.0
        if abs(sy) < 1e-6:
            sy = 1.0

        models_out.append({
            "id": str(m.get("id")),
            "name": display_name,
            "title": display_title,
            "group": "skin" if m.get("group") == "角色皮肤" else "scene",
            "prefab": prefab,
            "idle": idle,
            "tx": [round(rx, 4), round(ry, 4), round(sx, 6), round(sy, 6)],
            "variants": variants,
            "actions": actions_out,
        })

    # ASMRs (NO Chinese subtitles!)
    asmrs_out = {}
    asmr_by_prefab = {}
    for aid, info in sorted(raw_asmrs.items(), key=lambda x: int(x[0]) if str(x[0]).isdigit() else 999):
        pf_raw = str(info.get("prefab") or "").strip()
        pf_folder = local_folders.get(pf_raw.lower())
        prefab_exact = pf_folder.name if pf_folder else pf_raw
        tracks_out = []
        for idx, tr in enumerate(info.get("tracks") or []):
            tid = str(tr.get("id"))
            fp = AUD_DIR / "asmr" / f"{tid}.ogg"
            if fp.is_file():
                cue = raw_cues.get(tid) or {}
                tname = "Preview" if idx == 0 else "Full ASMR"
                tracks_out.append({
                    "id": tid,
                    "name": tname,
                    "url": f"/crosscore-audio/asmr/{tid}.ogg",
                    "duration": cue.get("duration") or 0,
                })
                used_cue_ids.add(tid)
        # Derive clean English title from prefab hero token
        hero_tok = re.sub(r"^\d+_skin_|\d*_asmr_spine$", "", prefab_exact, flags=re.I).replace("_", " ").strip().title()
        en_name = f"{hero_tok} ASMR #{aid}" if hero_tok else f"ASMR #{aid}"
        asmrs_out[str(aid)] = {
            "id": str(aid),
            "name": en_name,
            "prefab": prefab_exact,
            "tracks": tracks_out,
        }
        if pf_folder:
            asmr_by_prefab[pf_folder.name] = str(aid)

    # Cues map (EN-only textEn, omit CJK!)
    cues_out = {}
    en_sub_count = 0
    for cid in sorted(used_cue_ids):
        c = raw_cues.get(cid) or {}
        if cid.startswith("asmr_"):
            url = f"/crosscore-audio/asmr/{cid}.ogg"
        else:
            url = f"/crosscore-audio/voices/{cid}.ogg"
        entry = {
            "url": url,
            "duration": c.get("duration") or 0,
        }
        en_txt = en_only_text(c.get("script1")) or en_only_text(c.get("script2"))
        if en_txt:
            entry["textEn"] = en_txt
            en_sub_count += 1
        cues_out[cid] = entry

    OUT_INTER.write_text(json.dumps({
        "schemaVersion": "crosscore-interactions/v2-stage",
        "models": models_out,
        "cues": cues_out,
        "asmrs": asmrs_out,
        "asmrByPrefab": asmr_by_prefab,
    }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(
        f"SAVED {OUT_INTER}: {len(models_out)} models, {len(cues_out)} cues (en_subs={en_sub_count}), "
        f"{len(asmrs_out)} ASMRs, {len(asmr_by_prefab)} asmrByPrefab "
        f"({OUT_INTER.stat().st_size/1024:.1f}KB)",
        flush=True,
    )

    # 2. Build data/crosscore-voices.json (CV voices from audio-logic.json)
    al_clips = audio_logic.get("clips") or {}
    voice_sets = audio_logic.get("voiceSets") or {}
    res_voice_sets = audio_logic.get("resourceVoiceSets") or {}

    # Normalize voiceSet -> list of existing clip dicts
    vs_clips: dict[str, list[dict]] = {}
    cv_en_subs = 0
    for vs_key, vs_data in voice_sets.items():
        # Collect clip ids from touch.normal / touch.love / anywhere inside
        clip_ids: list[str] = []
        def collect(obj):
            if isinstance(obj, str) and obj in al_clips:
                clip_ids.append(obj)
            elif isinstance(obj, list):
                for x in obj:
                    collect(x)
            elif isinstance(obj, dict):
                for x in obj.values():
                    collect(x)
        collect(vs_data)
        seen = set()
        out_list = []
        for idx, cid in enumerate(clip_ids):
            if cid in seen:
                continue
            seen.add(cid)
            cv = al_clips[cid]
            rel = cv.get("url") or ""
            if rel.startswith("/crosscore-interaction/voices/") or rel.startswith("/crosscore/"):
                sub_ogg = f"voices/{Path(rel).stem}.ogg"
            else:
                sub = rel[len("audio/"):] if rel.startswith("audio/") else rel
                sub_ogg = sub.rsplit(".", 1)[0] + ".ogg"
            if not (AUD_DIR / sub_ogg).is_file():
                continue
            stem = Path(sub_ogg).stem
            lbl = clean_label(cv.get("label"), stem.replace("_", " "))
            row = {
                "url": f"/crosscore-audio/{sub_ogg}",
                "label": lbl,
            }
            en_txt = en_only_text(cv.get("text"))
            if en_txt:
                row["textEn"] = en_txt
                cv_en_subs += 1
            out_list.append(row)
        if out_list:
            vs_clips[vs_key] = out_list

    # Build lookup hero_token -> vs_key
    token_to_vs: dict[str, str] = {}
    for vs_key in vs_clips:
        tok = vs_key.split("/")[-1].lower().replace("_", "").replace("-", "").replace(" ", "")
        if tok:
            token_to_vs[tok] = vs_key
    # Sort tokens longest-first for substring fallback matching
    sorted_tokens = sorted(token_to_vs.keys(), key=len, reverse=True)

    # Extract slug -> vs_key directly from resourceVoiceSets
    slug_to_vs: dict[str, str] = {}
    for rkey, vs_key in res_voice_sets.items():
        if vs_key not in vs_clips:
            continue
        low = rkey.lower()
        for sl_low, folder in local_folders.items():
            if sl_low in low and folder.name not in slug_to_vs:
                slug_to_vs[folder.name] = vs_key

    # Map every local folder to a voiceSet (exact resource map first, then name/slug token fallback)
    voices_by_slug: dict[str, dict] = {}
    match_src = Counter()
    for sl_low, folder in sorted(local_folders.items()):
        slug = folder.name
        vs_key = slug_to_vs.get(slug)
        if vs_key:
            match_src["resource"] += 1
        else:
            # Try display name from _names / extra_names
            nm = str((names_map.get(f"crosscore/{slug}") or {}).get("name") or "")
            nm_norm = re.sub(r"[^a-z0-9]", "", nm.lower())
            if nm_norm and nm_norm in token_to_vs:
                vs_key = token_to_vs[nm_norm]
                match_src["name_exact"] += 1
            else:
                # Extract hero token from slug e.g. 10340_skin_uluru03b_spine -> uluru
                m = re.match(r"^\d+_(?:skin|break|synchro)_([a-z]+)", sl_low)
                cand = m.group(1) if m else re.sub(r"[^a-z]", "", sl_low)
                if cand in token_to_vs:
                    vs_key = token_to_vs[cand]
                    match_src["slug_exact"] += 1
                elif cand.endswith("sp") and cand[:-2] in token_to_vs:
                    vs_key = token_to_vs[cand[:-2]]
                    match_src["slug_base"] += 1
                else:
                    for tok in sorted_tokens:
                        if len(tok) >= 4 and (tok in sl_low.replace("_", "")):
                            vs_key = token_to_vs[tok]
                            match_src["slug_sub"] += 1
                            break
        if vs_key:
            voices_by_slug[slug] = vs_key

    OUT_VOICES.write_text(json.dumps({
        "voiceSets": vs_clips,
        "bySlug": voices_by_slug,
    }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(
        f"SAVED {OUT_VOICES}: {len(vs_clips)} voiceSets, {len(voices_by_slug)}/{len(local_folders)} slugs mapped "
        f"(sources={dict(match_src)}, en_subs={cv_en_subs}, {OUT_VOICES.stat().st_size/1024:.1f}KB)",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
