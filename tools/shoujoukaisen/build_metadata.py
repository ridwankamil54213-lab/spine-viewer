#!/usr/bin/env python3
"""Build Shoujou Kaisen names, family grouping, and interactive metadata JSONs."""
import io
import json
import os
import re
import sys
from collections import defaultdict

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy

UnityPy.config.FALLBACK_UNITY_VERSION = "2022.3.62f2"

TABLES_DIR = "/srv/spine-assets/shoujoukaisen/analysis/tables"
AUDIO_INDEX_PATH = "/srv/spine-assets/shoujoukaisen/analysis/audio_index.json"
FULL_RAW = "/srv/spine-assets/shoujoukaisen/full-raw"

ASSETS_SPINE = "/root/spine-viewer/assets/shoujoukaisen"
ASSETS_L2D = "/root/spine-viewer/assets/shoujoukaisen-l2d"
ASSETS_VIDEO = "/root/spine-viewer/assets/shoujoukaisen-video"
MODELS_CACHE = "/root/spine-viewer/data/models-cache.json"

OUT_NAMES = "/root/spine-viewer/data/shoujoukaisen-names.json"
OUT_L2D_NAMES = "/root/spine-viewer/data/shoujoukaisen-l2d-names.json"
OUT_FAMILY = "/root/spine-viewer/data/shoujoukaisen-family.json"
OUT_INTER = "/root/spine-viewer/data/shoujoukaisen-interactive.json"


def strip_prefix(data: bytes) -> bytes:
    first = data.find(b"UnityFS\x00")
    if first != 0:
        return data
    second = data.find(b"UnityFS\x00", first + 1)
    return data if second == -1 else data[second:]


def get_col(row, idx1):
    if isinstance(row, dict):
        return row.get(str(idx1))
    if isinstance(row, list) and 0 <= idx1 - 1 < len(row):
        return row[idx1 - 1]
    return None


def pretty_slug(s: str) -> str:
    return re.sub(r"[-_]+", " ", s).strip().title()


def scan_prefabs(want_stems):
    """Parse hero/L2D prefabs for normalized BoxCollider2D hitboxes and exact BG/MP4 links."""
    pref_dir = os.path.join(FULL_RAW, "prefab")
    out = {}
    if not os.path.isdir(pref_dir):
        return out
    files = {f[:-6].lower(): f for f in os.listdir(pref_dir) if f.endswith(".asset")}
    for stem in sorted(want_stems):
        fn = files.get(stem.lower())
        if not fn:
            continue
        fp = os.path.join(pref_dir, fn)
        try:
            env = UnityPy.load(io.BytesIO(strip_prefix(open(fp, "rb").read())))
        except Exception:
            continue
        gos = {}
        trs = {}
        go_to_tr = {}
        colls = []
        mp4_ref = None
        bg_refs = []
        for o in env.objects:
            tn = o.type.name
            if tn == "GameObject":
                try:
                    d = o.read()
                    gos[o.path_id] = d.m_Name
                except Exception:
                    pass
            elif tn in ("Transform", "RectTransform"):
                try:
                    d = o.read()
                    gid = d.m_GameObject.path_id
                    pid = d.m_Father.path_id if d.m_Father else 0
                    lp = d.m_LocalPosition
                    trs[o.path_id] = (gid, pid, (float(lp.x), float(lp.y)))
                    go_to_tr[gid] = o.path_id
                except Exception:
                    pass
            elif tn == "BoxCollider2D":
                try:
                    d = o.read()
                    gid = d.m_GameObject.path_id
                    colls.append((gid, float(d.m_Size.x), float(d.m_Size.y), float(d.m_Offset.x), float(d.m_Offset.y)))
                except Exception:
                    pass
            elif tn == "MonoBehaviour":
                try:
                    raw = o.get_raw_data()
                    m = re.search(rb'([A-Za-z0-9_./-]+\.mp4)', raw)
                    if m and not mp4_ref:
                        mp4_ref = os.path.basename(m.group(1).decode("ascii", errors="ignore"))
                    for bm in re.finditer(rb'(Bg_[A-Za-z0-9_]+)', raw):
                        bs = bm.group(1).decode("ascii", errors="ignore")
                        if bs not in bg_refs:
                            bg_refs.append(bs)
                except Exception:
                    pass

        def world_xy(gid):
            x = y = 0.0
            tid = go_to_tr.get(gid)
            seen = set()
            while tid and tid in trs and tid not in seen:
                seen.add(tid)
                _, pid, (lx, ly) = trs[tid]
                if abs(lx) < 100 and abs(ly) < 100:  # ignore canvas 540,959 drag offsets
                    x += lx
                    y += ly
                tid = pid
            return x, y

        # Determine bounding ref (kongbai or reasonable drag box)
        ref_w, ref_h, ref_cx, ref_cy = 15.2, 23.46, 0.0, -1.0
        for gid, sx, sy, ox, oy in colls:
            gn = gos.get(gid, "").lower()
            if gn == "kongbai" and sx > 5 and sy > 5:
                wx, wy = world_xy(gid)
                ref_w, ref_h, ref_cx, ref_cy = sx, sy, wx + ox, wy + oy
                break

        hitboxes = []
        for gid, sx, sy, ox, oy in colls:
            gn = gos.get(gid, "").lower()
            if gn in ("click", "special01", "special02", "baowu"):
                wx, wy = world_xy(gid)
                cx = wx + ox
                cy = wy + oy
                # Normalize to [0..1] over ref box (y flipped for screen coords)
                nx = (cx - (ref_cx - ref_w / 2)) / max(0.001, ref_w)
                ny = ((ref_cy + ref_h / 2) - cy) / max(0.001, ref_h)
                nw = sx / max(0.001, ref_w)
                nh = sy / max(0.001, ref_h)
                hitboxes.append({
                    "zone": gn,
                    "x": round(nx, 4),
                    "y": round(ny, 4),
                    "w": round(nw, 4),
                    "h": round(nh, 4),
                })

        out[stem.lower()] = {
            "hitboxes": hitboxes,
            "mp4": mp4_ref,
            "bg_refs": bg_refs[:6],
        }
    return out


def label_l2d_motion(fname: str) -> str:
    stem = fname.replace(".motion3.json", "")
    low = stem.lower()
    if "idle" in low or "daiji" in low:
        return "Idle"
    if "tuoyifu" in low:
        return "Undress"
    if "tuosiwa" in low:
        return "Stockings"
    if "moxiong" in low:
        return "Chest " + (stem[-2:] if stem[-2:].isdigit() else "").strip()
    if "mopigu" in low:
        return "Hip " + (stem[-2:] if stem[-2:].isdigit() else "").strip()
    if "motou" in low:
        return "Head " + (stem[-2:] if stem[-2:].isdigit() else "").strip()
    if "motui" in low:
        return "Leg"
    if "gaoxing" in low or "kaixin" in low or "xiaolian" in low:
        return "Happy"
    if "shangxin" in low or "liulei" in low:
        return "Sad"
    if "haixiu" in low:
        return "Shy"
    if "shuijiao" in low:
        return "Sleep"
    if "jinzhang" in low:
        return "Nervous"
    if "baoqian" in low:
        return "Sorry"
    if "fuqin" in low:
        return "Harp"
    return pretty_slug(stem)


def main():
    tj = json.load(open(os.path.join(TABLES_DIR, "table_txt_jp.json"), encoding="utf-8"))
    th = json.load(open(os.path.join(TABLES_DIR, "table_txt_h_jp.json"), encoding="utf-8"))
    heroes = json.load(open(os.path.join(TABLES_DIR, "table_Hero.json"), encoding="utf-8")).get("config", {})
    ar = json.load(open(os.path.join(TABLES_DIR, "table_ArtResource.json"), encoding="utf-8")).get("config", {})
    marry_res = json.load(open(os.path.join(TABLES_DIR, "table_MarryLive2dRes.json"), encoding="utf-8")).get("config", {})
    marry_act = json.load(open(os.path.join(TABLES_DIR, "table_MarryAction.json"), encoding="utf-8")).get("config", {})
    audio_idx = json.load(open(AUDIO_INDEX_PATH, encoding="utf-8")) if os.path.isfile(AUDIO_INDEX_PATH) else {}

    def loc(key):
        if not key:
            return ""
        return tj.get(key) or th.get(key) or ""

    # Build lookup: resourceId -> {model_stem, hero_jp, title_jp, master_id}
    rid_info = {}
    for _, row in ar.items():
        rid = str(get_col(row, 1) or "")
        mname = str(get_col(row, 3) or "").strip()
        doll = str(get_col(row, 10) or "").strip()
        if rid:
            rid_info[rid] = {"model": mname, "doll": doll}

    stem_meta = {}  # lower model stem -> {hero_jp, title_jp, rid, bank, master_stem}
    master_to_hero_jp = {}
    for hk, hrow in heroes.items():
        mid = str(get_col(hrow, 5) or hk)
        nm = loc(get_col(hrow, 2))
        nj = loc(get_col(hrow, 3))
        if hk == mid and nm:
            master_to_hero_jp[mid] = nm
        elif nj and mid not in master_to_hero_jp:
            master_to_hero_jp[mid] = nj

    voice_banks = audio_idx.get("voice", {})
    marry_banks = audio_idx.get("marry", {})

    for hk, hrow in sorted(heroes.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 99999999):
        rid = str(get_col(hrow, 15) or "")
        mid = str(get_col(hrow, 5) or hk)
        rrec = rid_info.get(rid)
        if not rrec:
            continue
        title = loc(get_col(hrow, 2))
        base_jp = master_to_hero_jp.get(mid) or loc(get_col(hrow, 2)) or loc(get_col(hrow, 3))
        bank = f"c_{rid}" if rid else ""
        rec_obj = {
            "hero_jp": base_jp,
            "title_jp": title if title and title != base_jp else "",
            "rid": rid,
            "bank": bank,
            "mid": mid,
        }
        if rrec["model"]:
            mk = rrec["model"].lower()
            prev = stem_meta.get(mk)
            if not prev or (bank in voice_banks and prev["bank"] not in voice_banks):
                stem_meta[mk] = rec_obj
        if rrec["doll"]:
            dk = rrec["doll"].lower()
            prev = stem_meta.get(dk)
            if not prev or (bank in voice_banks and prev["bank"] not in voice_banks):
                stem_meta[dk] = {
                    **rec_obj,
                    "title_jp": f"{title} (Chibi)" if title and title != base_jp else "Chibi",
                }

    marry_meta = {}  # lower huajia stem -> {name_jp, hero_key, actions}
    for _, row in marry_res.items():
        mname = str(get_col(row, 3) or "").strip()
        if not mname:
            continue
        nm_jp = loc(get_col(row, 2))
        # Derive hs_<hero> bank name from huajia_<hero>01
        hero_part = re.sub(r"^huajia_", "", mname.lower())
        hero_part = re.sub(r"\d+$", "", hero_part)
        marry_meta[mname.lower()] = {
            "name_jp": nm_jp,
            "hero_part": hero_part,
            "bank": f"hs_{hero_part}",
        }

    # Named marry actions per hero_part
    named_evs = audio_idx.get("named_marry_events", {})
    marry_actions_by_hero = defaultdict(list)
    for _, row in marry_act.items():
        cv = str(get_col(row, 8) or "")
        anim = str(get_col(row, 9) or "")
        part = str(get_col(row, 10) or "")
        m = re.match(r"hs_([a-z]+)_", cv.lower())
        if not m:
            continue
        hpart = m.group(1)
        voices = named_evs.get(cv, [])
        marry_actions_by_hero[hpart].append({"cv": cv, "anim": anim, "part": part, "voices": voices})

    # Load existing spine animations from models-cache.json
    cache = json.load(open(MODELS_CACHE, encoding="utf-8"))
    all_models = cache["models"] if isinstance(cache, dict) else cache
    sk_anims = {m["id"].split("/", 1)[1]: m.get("animations", []) for m in all_models if m.get("game") == "shoujoukaisen"}

    spine_slugs = sorted(d for d in os.listdir(ASSETS_SPINE) if os.path.isdir(os.path.join(ASSETS_SPINE, d)))
    l2d_slugs = sorted(d for d in os.listdir(ASSETS_L2D) if os.path.isdir(os.path.join(ASSETS_L2D, d))) if os.path.isdir(ASSETS_L2D) else []
    video_files = {os.path.splitext(f)[0][3:].lower(): f for f in os.listdir(ASSETS_VIDEO) if f.lower().startswith("bg_") and f.lower().endswith(".mp4")} if os.path.isdir(ASSETS_VIDEO) else {}
    video_exact = {f.lower(): f for f in os.listdir(ASSETS_VIDEO) if f.lower().endswith(".mp4")} if os.path.isdir(ASSETS_VIDEO) else {}

    bg_spine_map = {s[3:].lower(): s for s in spine_slugs if s.startswith("bg_")}
    voice_banks = audio_idx.get("voice", {})
    marry_banks = audio_idx.get("marry", {})
    bgm_list = sorted(audio_idx.get("bgm", []))
    default_bgm = next((b for b in bgm_list if "neizhai" in b.lower() or "login" in b.lower()), bgm_list[0] if bgm_list else None)
    main_bgm = next((b for b in bgm_list if "/bgm/" in b and not os.path.basename(b).startswith("Play_")), default_bgm)

    # Scan prefabs for all Spine heroes/marry/L2D
    print("Scanning prefabs for hitboxes & BG/MP4 links...", flush=True)
    pref_info = scan_prefabs(set(spine_slugs) | set(l2d_slugs))
    print(f"  Parsed {len(pref_info)} prefabs ({sum(1 for v in pref_info.values() if v['hitboxes'])} with hitboxes, {sum(1 for v in pref_info.values() if v['mp4'])} with MP4)", flush=True)

    # 1. Names JSON (attachCharacters expects { leaf: { name, character, skin, ... } })
    names = {}
    for slug in spine_slugs:
        low = slug.lower()
        rec = None
        if low in stem_meta:
            sm = stem_meta[low]
            jp = sm["hero_jp"]
            ttl = sm["title_jp"]
            disp = f"{jp} — {ttl}" if (jp and ttl) else (jp or ttl or pretty_slug(slug))
            rec = {"name": disp, "character": jp or disp, "skin": ttl or None, "source": "table_Hero"}
        elif low in marry_meta:
            mm = marry_meta[low]
            base_jp = stem_meta.get(f"{mm['hero_part']}01", {}).get("hero_jp", pretty_slug(mm["hero_part"]))
            disp = f"{base_jp} — {mm['name_jp']} (花嫁)" if mm["name_jp"] else f"{base_jp} (花嫁)"
            rec = {"name": disp, "character": base_jp, "skin": mm["name_jp"] or "花嫁", "kind": "marry", "source": "table_MarryLive2dRes"}
        elif low.startswith("bg_"):
            inner = low[3:]
            sm = stem_meta.get(inner)
            disp = f"BG: {sm['hero_jp']} ({inner})" if sm and sm["hero_jp"] else f"BG: {pretty_slug(inner)}"
            rec = {"name": disp, "character": sm["hero_jp"] if sm else pretty_slug(inner), "kind": "bg"}
        elif low.startswith("battlespine_"):
            inner = low[len("battlespine_"):]
            sm = stem_meta.get(inner)
            disp = f"{sm['hero_jp']} (Battle)" if sm and sm["hero_jp"] else f"{pretty_slug(inner)} (Battle)"
            rec = {"name": disp, "character": sm["hero_jp"] if sm else pretty_slug(inner), "kind": "battle"}
        elif low.startswith("q_"):
            inner = low[2:]
            sm = stem_meta.get(inner)
            disp = f"{sm['hero_jp']} (Q)" if sm and sm["hero_jp"] else f"{pretty_slug(inner)} (Q)"
            rec = {"name": disp, "character": sm["hero_jp"] if sm else pretty_slug(inner), "kind": "chibi"}
        elif low.startswith("ui_"):
            rec = {"name": f"UI: {pretty_slug(slug[3:])}", "kind": "ui"}
        else:
            base = re.sub(r"_?\d+$", "", low)
            sm = stem_meta.get(f"{base}01")
            if sm and sm["hero_jp"]:
                rec = {"name": f"{sm['hero_jp']} ({pretty_slug(slug)})", "character": sm["hero_jp"]}
            else:
                rec = {"name": pretty_slug(slug)}
        names[slug] = rec

    l2d_names = {}
    for slug in l2d_slugs:
        low = slug.lower()
        if low in marry_meta:
            mm = marry_meta[low]
            base_jp = stem_meta.get(f"{mm['hero_part']}01", {}).get("hero_jp", pretty_slug(mm["hero_part"]))
            disp = f"{base_jp} — {mm['name_jp']} (Live2D 花嫁)" if mm["name_jp"] else f"{base_jp} (Live2D 花嫁)"
            l2d_names[slug] = {"name": disp, "character": base_jp, "skin": mm["name_jp"] or "花嫁", "kind": "marry-l2d", "source": "table_MarryLive2dRes"}
        elif low.startswith("caiwenji"):
            base_jp = stem_meta.get("caiwenji01", {}).get("hero_jp", "蔡文姫")
            l2d_names[slug] = {"name": f"{base_jp} ({pretty_slug(slug)})", "character": base_jp, "kind": "l2d"}
        elif low.startswith("lolichitu"):
            l2d_names[slug] = {"name": f"赤兎 (LoliChitu {slug.replace('lolichitu', '').strip('_') or '4'})", "character": "赤兎", "kind": "l2d"}
        else:
            l2d_names[slug] = {"name": pretty_slug(slug), "kind": "l2d"}

    # 2. Family grouping JSON (attachCharacters expects { families: [{ root, name, members: [{id, label}] }] })
    families_list = []
    spine_set = set(spine_slugs)
    hero_groups = defaultdict(list)
    SKIP_PREFIX = ("bg_", "ui_", "battlespine_", "q_", "wnxxgj_", "wish_", "sddh_", "huajia_", "dafuweng", "dsmj", "houzhai", "qrj", "hd_", "ylwc")
    for slug in spine_slugs:
        if slug.startswith(SKIP_PREFIX):
            continue
        m = re.match(r"^([a-z]+)_?(\d+)$", slug)
        if not m:
            continue
        base = m.group(1)
        hero_groups[base].append(slug)

    for base, forms in sorted(hero_groups.items()):
        forms = sorted(forms)
        members = []
        seen_ids = set()

        def add_mem(sl, lbl):
            mid = f"shoujoukaisen/{sl}"
            if sl in spine_set and mid not in seen_ids:
                seen_ids.add(mid)
                members.append({"id": mid, "label": lbl})

        for f in forms:
            num = re.search(r"\d+$", f).group(0)
            sm = stem_meta.get(f.lower(), {})
            lbl = sm.get("title_jp") or f"Form {num}"
            if len(lbl) > 18:
                lbl = f"Form {num}"
            add_mem(f, lbl)
        for f in forms:
            num_m = re.search(r"\d+$", f)
            num_s = num_m.group(0) if num_m else ""
            if f"bg_{f}" in spine_set:
                add_mem(f"bg_{f}", f"BG {num_s}" if num_s else "BG")
            if f"battlespine_{f}" in spine_set:
                add_mem(f"battlespine_{f}", "Battle")
            if f"q_{f}" in spine_set:
                add_mem(f"q_{f}", "Chibi")
        for s in spine_slugs:
            if s.startswith("huajia_") and re.sub(r"\d+$", "", s[7:]) == base:
                add_mem(s, "花嫁")

        if len(members) >= 2:
            root_slug = members[0]["id"].split("/", 1)[1]
            root_name = (names.get(root_slug) or {}).get("name") or pretty_slug(base)
            families_list.append({
                "root": members[0]["id"],
                "name": root_name,
                "members": members,
            })
    family = {"families": families_list}

    # 3. Interactive JSON (Spine + Live2D)
    inter = {}
    for slug in spine_slugs:
        if slug.startswith(("bg_", "ui_")):
            continue
        low = slug.lower()
        anims = sk_anims.get(slug, [])
        anim_set = set(anims)
        pf = pref_info.get(low, {})

        # BG Spine pairing
        bg_slug = bg_spine_map.get(low)
        bg_spine_id = f"shoujoukaisen/{bg_slug}" if bg_slug else None

        # BG Video pairing (prefab MP4 ref first, then stem match)
        bg_video_url = None
        if pf.get("mp4") and pf["mp4"].lower() in video_exact:
            bg_video_url = f"/assets/shoujoukaisen-video/{video_exact[pf['mp4'].lower()]}"
        elif low in video_files:
            bg_video_url = f"/assets/shoujoukaisen-video/{video_files[low]}"

        prefer_bg = "video" if bg_video_url else ("spine" if bg_spine_id else None)

        # Actions list
        actions = []
        for lbl, cand_list, is_loop in [
            ("Stand", ["Stand", "Stand_01", "Stand_s01", "animation"], True),
            ("Stand 2", ["Stand02", "Stand_02"], True),
            ("Open", ["Open", "Open_s01"], False),
            ("Click", ["Click", "Click_01", "Click_s01"], False),
            ("Click 2", ["Click_02"], False),
            ("Special 1", ["Special01", "special01", "Special01_01", "Special01_s01"], False),
            ("Special 2", ["Special02", "special02", "Special02_01", "Special02_s01"], False),
            ("Transform", ["Transfrom", "Transform"], False),
            ("Attack", ["Attack01"], False),
        ]:
            hit = next((a for a in cand_list if a in anim_set), None)
            if hit and all(x["anim"] != hit for x in actions):
                actions.append({"label": lbl, "anim": hit, "loop": is_loop})

        # Voices (marry hs_* bank for huajia_*, else c_XXXX bank via table_Hero/ArtResource)
        voices = []
        action_voices = {}
        if low in marry_meta:
            mm = marry_meta[low]
            mb = mm["bank"]
            if mb in marry_banks:
                voices = [f"/shoujoukaisen-audio/marry/{mb}/{wid}.opus" for wid in marry_banks[mb]]
            for ma in marry_actions_by_hero.get(mm["hero_part"], []):
                if ma["voices"] and ma["anim"]:
                    action_voices[ma["anim"]] = ma["voices"]
        else:
            sm = stem_meta.get(low)
            if not sm:
                base = re.sub(r"_?\d+$", "", low)
                sm = stem_meta.get(f"{base}01")
            if sm and sm.get("bank") in voice_banks:
                b = sm["bank"]
                voices = [f"/shoujoukaisen-audio/voice/{b}/{wid}.opus" for wid in voice_banks[b]]

        # Only register models with at least one feature (BG, hitboxes, actions, or voices)
        if not (bg_spine_id or bg_video_url or pf.get("hitboxes") or len(actions) > 1 or voices):
            continue

        inter[f"shoujoukaisen/{slug}"] = {
            "kind": "spine",
            "bgSpineId": bg_spine_id,
            "bgVideoUrl": bg_video_url,
            "preferBg": prefer_bg,
            "hitboxes": pf.get("hitboxes", []),
            "actions": actions,
            "actionVoices": action_voices,
            "voices": voices,
            "bgm": default_bgm if low.startswith("huajia_") else main_bgm,
        }

    # Live2D interactive configs
    for slug in l2d_slugs:
        low = slug.lower()
        mdir = os.path.join(ASSETS_L2D, slug, "motions")
        mfiles = sorted(f for f in os.listdir(mdir) if f.endswith(".motion3.json")) if os.path.isdir(mdir) else []
        voices = []
        action_voices = {}
        if low in marry_meta:
            mm = marry_meta[low]
            mb = mm["bank"]
            if mb in marry_banks:
                voices = [f"/shoujoukaisen-audio/marry/{mb}/{wid}.opus" for wid in marry_banks[mb]]
            for ma in marry_actions_by_hero.get(mm["hero_part"], []):
                if ma["voices"] and ma["anim"]:
                    action_voices[ma["anim"].lower()] = ma["voices"]

        actions = []
        for mf in mfiles:
            mstem = mf.replace(".motion3.json", "")
            lbl = label_l2d_motion(mf)
            av = action_voices.get(mstem.lower(), [])
            actions.append({
                "label": lbl,
                "motion": mstem,
                "loop": "idle" in mstem.lower() or "daiji" in mstem.lower(),
                "voices": av,
            })

        inter[f"shoujoukaisen-l2d/{slug}"] = {
            "kind": "l2d",
            "bgSpineId": None,
            "bgVideoUrl": None,
            "preferBg": None,
            "hitboxes": [],
            "actions": actions,
            "voices": voices,
            "bgm": default_bgm,
        }

    for out_p, obj in [
        (OUT_NAMES, names),
        (OUT_L2D_NAMES, l2d_names),
        (OUT_FAMILY, family),
        (OUT_INTER, inter),
    ]:
        with open(out_p, "w", encoding="utf-8") as fp:
            json.dump(obj, fp, indent=1, ensure_ascii=False)

    print(f"SAVED names={len(names)}, l2d_names={len(l2d_names)}, families={len(families_list)}, interactive={len(inter)}")
    print("  interactive breakdown:", {
        "spine": sum(1 for v in inter.values() if v["kind"] == "spine"),
        "l2d": sum(1 for v in inter.values() if v["kind"] == "l2d"),
        "bgSpine": sum(1 for v in inter.values() if v.get("bgSpineId")),
        "bgVideo": sum(1 for v in inter.values() if v.get("bgVideoUrl")),
        "hitboxes": sum(1 for v in inter.values() if v.get("hitboxes")),
        "voiced": sum(1 for v in inter.values() if v.get("voices")),
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
