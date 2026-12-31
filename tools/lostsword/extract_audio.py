#!/usr/bin/env python3
"""Extract Lost Sword v1.632.1 KR & EN voice audio (Touch, Memorial Room, Combat) -> .opus."""
import gc
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.modules["UnityPy.UnityPyBoost"] = None
import UnityPy

UNP = "/srv/spine-assets/lostsword/unpacked"
OUT_AUDIO = "/root/spine-viewer/assets/lostsword-audio"
OUT_INDEX = "/srv/spine-assets/lostsword/analysis/audio_index.json"

# Korean -> canonical hero key map (lowercase)
KR_TO_HERO = {
    "에바": "eva",
    "진에바": "eva",
    "갤러해드": "galahad",
    "아네사": "anessa",
    "케이": "kei",
    "진케이": "kei",
    "에스테리아": "estheria",
    "리사": "risa",
    "모르가나": "morgana",
    "메리": "merry",
    "해변의메리": "merry",
    "벨시": "belsi",
    "리타": "rita",
    "베디비어": "bedivere",
    "진베디비어": "bedivere",
    "란슬롯": "lancelot",
    "멀린": "merlin",
    "크라사": "crassa",
    "카리샤라": "karishara",
    "티아마트": "tiamat",
    "루아": "lua",
    "에린": "erin",
    "비비안": "vivien",
    "엘리자베스": "elizabeth",
    "기네비어": "guinevere",
    "이졸데": "isolde",
    "트리스탄": "tristan",
    "가웨인": "gawain",
    "퍼시벌": "percival",
    "모드레드": "mordred",
    "팔라메데스": "palamedes",
    "아그라베인": "agravaine",
    "카이라": "caira",
    "클라리스": "claris",
    "티나": "tina",
    "아스카": "asuka",
    "유미": "yumi",
    "히카게": "hikage",
    "루미": "lumi",
    "니아": "nia",
    "네샤": "nesha",
    "루에이라": "lueira",
    "이시스": "isis",
    "로엔그린": "lohengrin",
    "크리스티나": "cristina",
    "디안케트": "diancecht",
    "모르간르페이": "morganlefay",
    "클레어": "claire",
    "에단": "ethan",
    "보티건": "vortigern",
    "카인": "cain",
    "릴리스": "lilith",
    "미아": "mia",
    "란": "ran",
    "루시우스": "lucius",
    "에드워드": "edward",
    "시몬": "simon",
    "레이": "rey",
    "사라": "sarah",
    "발린": "balin",
    "베린": "balin",
    "카우퀸": "cowqueen",
    "엔야": "enya",
    "로에나": "roena",
    "로이": "roy",
    "유리엔": "urien",
    "바이올렛": "violet",
    "엘레인": "elaine",
    "엘린": "elin",
    "슈리": "shuri",
    "아그네스": "agnes",
    "이안": "ian",
    "마하": "macha",
    "유피": "eupi",
    "발키리": "valkyrie",
    "릴리아": "lilia",
    "메두사": "medusa",
    "시리": "siri",
    "아테나": "athena",
    "벨라": "bella",
    "에이미": "amy",
    "헬레나": "helena",
    "아리스": "iris",
    "이리스": "iris",
    "하르만": "harman",
    "레온": "reon",
    "마크": "mark",
    "탈린": "talin",
    "루나": "luna",
    "스카렛": "scarlet",
    "아스트리드": "astrid",
    "오필리아": "ophelia",
    "카밀라": "camilla",
    "아르샤라": "arshara",
    "이그레인": "igraine",
    "노아": "noah",
    "미라": "mira",
    "세실리아": "cecilia",
    "셀린": "celine",
    "로라": "laura",
    "에스더": "esther",
    "릴리": "lily",
}

SKIP_PREFIXES = (
    "S_", "SFX_", "UI_", "Eff_", "Fx_", "Hit_", "BGM_", "Amb_", "Se_",
    "Unit_Orc", "Unit_Goblin", "Unit_Slime", "Unit_Wolf", "Unit_Skeleton",
    "Unit_Zombie", "Unit_Bat", "Unit_Spider", "Unit_Ghost", "Unit_Golem",
    "Unit_Bandit", "Unit_Thief", "Unit_Ent", "Unit_Troll", "Unit_Lizard",
    "Unit_Dragon", "Unit_Fish", "Unit_Harpy", "Unit_Demon", "Unit_Imp",
    "Unit_Knight_", "Unit_Soldier_", "Unit_Guard_", "Unit_Archer_",
    "V_Die_", "V_Ent_", "V_Orc", "V_Goblin", "V_Slime", "V_Golem",
    "FlameK_", "IceK_", "DarkK_",
)

ALIAS_HERO = {
    "evameorial": "eva",
    "evamemorial": "eva",
    "evam": "eva",
    "sumerry": "merry",
    "aness": "anessa",
    "anes": "anessa",
    "morg": "morgana",
    "morgan": "morganlefay",
    "elisabeth": "elizabeth",
    "elizabethtt": "elizabeth",
    "beli": "belsi",
    "belsey": "belsi",
    "bediver": "bedivere",
    "karis": "karishara",
    "guinev": "guinevere",
    "lancel": "lancelot",
    "gala": "galahad",
}


def ascii_slug(name: str) -> str:
    h = hashlib.md5(name.encode("utf-8", errors="ignore")).hexdigest()[:8]
    clean = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_")[:36]
    return f"{clean}_{h}" if clean else f"clip_{h}"


def classify_clip(name: str, force_lang: str | None = None):
    """Return (hero, lang, cat, is_memorial) or None to skip."""
    if not name:
        return None
    if name.startswith(SKIP_PREFIXES):
        return None
    low = name.lower()
    if any(k in low for k in ("_monster", "mob_", "orc", "goblin", "slime", "footstep", "sword_", "arrow_", "magic_", "explod")):
        if not name.startswith(("Pc_", "PC_", "VE_", "Unit_")):
            return None

    # Determine language
    has_kr = any("\uac00" <= c <= "\ud7a3" for c in name)
    if force_lang:
        lang = force_lang
    elif name.startswith("VE_") or "evameorial" in low or "_mepisode" in low:
        lang = "en"
    else:
        lang = "kr"

    # Determine memorial & category
    is_mem = any(k in low for k in ("memorial", "meorial", "mepisode", "_mtouch"))
    if is_mem:
        if "touch" in low:
            cat = "memorial_touch"
        elif "episode" in low or "mepisode" in low:
            cat = "memorial_ep"
        elif "body" in low or "breast" in low or "hip" in low:
            cat = "memorial_body"
        else:
            cat = "memorial_touch"
    elif "touch_01" in low or "touch01" in low or "touch1" in low:
        cat = "touch1"
    elif "touch_02" in low or "touch02" in low or "touch2" in low:
        cat = "touch2"
    elif "touch" in low:
        cat = "touch"
    elif any(k in low for k in ("active", "cutscene", "win", "lose", "dead", "kill", "select", "startbattle", "ultimate", "skill", "levelup")):
        cat = "combat"
    else:
        cat = "voice"

    # Determine hero stem
    hero = ""
    if has_kr:
        for kr_nm, en_nm in sorted(KR_TO_HERO.items(), key=lambda kv: -len(kv[0])):
            if kr_nm in name:
                hero = en_nm
                break
    if not hero:
        s = name
        s = re.sub(r"^(?:Lb_Memorial|Episode_|Pc_|PC_|VE_|Unit_|V_Active_|V_Dead_|V_Win_|V_Lose_|V_)", "", s, flags=re.I)
        # Keep only leading alpha token
        m = re.match(r"([A-Za-z]+)", s)
        if m:
            tok = m.group(1).lower()
            if tok in ("memorial", "touch", "episode", "en", "ko", "z", "prologue", "comeback", "die", "ent"):
                return None
            hero = ALIAS_HERO.get(tok, tok)
    if not hero or len(hero) < 2:
        return None
    # Filter obvious generic tokens
    if hero in ("sound", "audio", "sfx", "bgm", "ui", "hit", "cut", "fire", "ice", "wind", "dark", "light", "skill", "ut", "summon", "atk", "dmg", "buff", "heal", "btn", "popup", "click", "open", "close", "fail", "clear", "victory", "defeat", "gacha", "drop", "coin", "item", "equip", "shop", "lobby", "battle", "common", "system", "story"):
        return None

    return (hero, lang, cat, is_mem)


def encode_wav_to_opus(wav_bytes: bytes, out_opus: str) -> bool:
    if os.path.isfile(out_opus) and os.path.getsize(out_opus) > 150:
        return True
    os.makedirs(os.path.dirname(out_opus), exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        tf.write(wav_bytes)
        wav_p = tf.name
    tmp_op = out_opus + ".tmp.opus"
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", wav_p, "-c:a", "libopus", "-b:a", "48k", "-ac", "1", "-vbr", "on", tmp_op],
            capture_output=True,
        )
        if r.returncode != 0 or not os.path.isfile(tmp_op) or os.path.getsize(tmp_op) < 100:
            return False
        os.replace(tmp_op, out_opus)
        return True
    finally:
        for p in (wav_p, tmp_op):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def main():
    os.makedirs(OUT_AUDIO, exist_ok=True)
    jobs = []  # (hero, lang, cat, is_mem, out_path, url, wav_bytes) — stream encoding in batches to keep RAM low!
    index = defaultdict(lambda: {"kr": defaultdict(list), "en": defaultdict(list)})
    seen_urls = set()
    ok = fail = skipped = 0

    def submit_batch(batch, pool):
        nonlocal ok, fail
        futs = [pool.submit(encode_wav_to_opus, wb, op) for _, _, _, _, op, _, wb in batch]
        for (hero, lang, cat, is_mem, op, url, _), fut in zip(batch, futs):
            if fut.result():
                ok += 1
                if url not in seen_urls:
                    seen_urls.add(url)
                    index[hero][lang][cat].append(url)
            else:
                fail += 1

    with ThreadPoolExecutor(max_workers=8) as pool:
        batch = []

        # 1. UnityDataAssetPack.apk AudioClips (6,544 clips: Touch, Combat, Memorial, EN/KR)
        print("=== 1. Extracting UnityDataAssetPack.apk AudioClips ===", flush=True)
        with zipfile.ZipFile(f"{UNP}/UnityDataAssetPack.apk") as z:
            all_names = set(z.namelist())
            data_files = sorted(n for n in all_names if n.startswith("assets/bin/Data/") and not n.endswith(".resource"))
            # Fast pass: only extract serialized files that have matching .resource sibling (or are small assets)
            tmp_root = tempfile.mkdtemp(prefix="ls_aud_")
            try:
                for i, dn in enumerate(data_files, 1):
                    if dn.endswith(("unity default resources", "boot.config", "data.unity3d")):
                        continue
                    res_sib = dn + ".resource"
                    if res_sib not in all_names:
                        continue
                    try:
                        # Write pair cleanly so UnityPy resolves external .resource
                        base_fn = os.path.basename(dn)
                        p1 = os.path.join(tmp_root, base_fn)
                        p2 = os.path.join(tmp_root, base_fn + ".resource")
                        with open(p1, "wb") as f1:
                            f1.write(z.read(dn))
                        with open(p2, "wb") as f2:
                            f2.write(z.read(res_sib))
                        env = UnityPy.load(tmp_root)
                        for o in env.objects:
                            if o.type.name != "AudioClip":
                                continue
                            try:
                                d = o.read()
                                info = classify_clip(d.m_Name or "")
                                if not info:
                                    skipped += 1
                                    continue
                                hero, lang, cat, is_mem = info
                                sl = ascii_slug(d.m_Name)
                                if is_mem:
                                    rel = f"memorial/{hero}/{lang}/{sl}.opus"
                                else:
                                    rel = f"{lang}/{hero}/{sl}.opus"
                                out_p = os.path.join(OUT_AUDIO, rel)
                                url = f"/lostsword-audio/{rel}"
                                if os.path.isfile(out_p) and os.path.getsize(out_p) > 150:
                                    ok += 1
                                    if url not in seen_urls:
                                        seen_urls.add(url)
                                        index[hero][lang][cat].append(url)
                                    continue
                                samps = d.samples
                                if not samps:
                                    fail += 1
                                    continue
                                wb = next(iter(samps.values()))
                                batch.append((hero, lang, cat, is_mem, out_p, url, wb))
                                if len(batch) >= 40:
                                    submit_batch(batch, pool)
                                    batch.clear()
                            except Exception:
                                fail += 1
                        # Explicitly close file handles inside UnityPy env
                        for _fv in list(getattr(env, "files", {}).values()):
                            _fr = getattr(_fv, "reader", None)
                            if _fr and hasattr(_fr, "stream") and hasattr(_fr.stream, "close"):
                                try: _fr.stream.close()
                                except Exception: pass
                            if hasattr(_fv, "close"):
                                try: _fv.close()
                                except Exception: pass
                        del env
                        if i % 100 == 0:
                            gc.collect()
                        os.remove(p1)
                        os.remove(p2)
                    except Exception:
                        for p in (os.path.join(tmp_root, os.path.basename(dn)), os.path.join(tmp_root, os.path.basename(dn) + ".resource")):
                            if os.path.exists(p):
                                os.remove(p)
                    if i % 2000 == 0:
                        print(f"    data [{i}/{len(data_files)}] ok={ok} fail={fail} skip={skipped}", flush=True)
            finally:
                shutil.rmtree(tmp_root, ignore_errors=True)
        if batch:
            submit_batch(batch, pool)
            batch.clear()
        print(f"  After DataAssetPack: ok={ok} fail={fail} skip={skipped}", flush=True)

        # 2. UnityStreamingAssetsPack.apk: action_en (all memorial + char) + action_ko (memorial episodes only!)
        print("=== 2. Extracting StreamingAssetsPack EN/KR Memorial clips ===", flush=True)
        with zipfile.ZipFile(f"{UNP}/UnityStreamingAssetsPack.apk") as z:
            for bn in sorted(z.namelist()):
                is_en = "res_dir_sound_action_en" in bn.lower()
                is_ko = "res_dir_sound_action_ko" in bn.lower()
                if not (is_en or is_ko):
                    continue
                env = UnityPy.load(io.BytesIO(z.read(bn)))
                for o in env.objects:
                    if o.type.name != "AudioClip":
                        continue
                    try:
                        d = o.read()
                        nm = d.m_Name or ""
                        low = nm.lower()
                        if is_ko and not any(k in low for k in ("memorial", "meorial", "episode_galahad", "episode_crassa", "episode_eva", "episode_karishara", "episode_kei")):
                            skipped += 1
                            continue
                        info = classify_clip(nm, force_lang="en" if is_en else "kr")
                        if not info:
                            skipped += 1
                            continue
                        hero, lang, cat, is_mem = info
                        sl = ascii_slug(nm)
                        rel = f"memorial/{hero}/{lang}/{sl}.opus" if is_mem else f"{lang}/{hero}/{sl}.opus"
                        out_p = os.path.join(OUT_AUDIO, rel)
                        url = f"/lostsword-audio/{rel}"
                        if os.path.isfile(out_p) and os.path.getsize(out_p) > 150:
                            ok += 1
                            if url not in seen_urls:
                                seen_urls.add(url)
                                index[hero][lang][cat].append(url)
                            continue
                        samps = d.samples
                        if not samps:
                            fail += 1
                            continue
                        wb = next(iter(samps.values()))
                        batch.append((hero, lang, cat, is_mem, out_p, url, wb))
                        if len(batch) >= 60:
                            submit_batch(batch, pool)
                            batch.clear()
                    except Exception:
                        fail += 1
        if batch:
            submit_batch(batch, pool)
            batch.clear()

    # Convert defaultdicts cleanly & sort URLs
    out_obj = {}
    for hero in sorted(index):
        out_obj[hero] = {
            "kr": {k: sorted(v) for k, v in sorted(index[hero]["kr"].items())},
            "en": {k: sorted(v) for k, v in sorted(index[hero]["en"].items())},
        }
    os.makedirs(os.path.dirname(OUT_INDEX), exist_ok=True)
    with open(OUT_INDEX, "w", encoding="utf-8") as fp:
        json.dump(out_obj, fp, indent=1, ensure_ascii=False)

    print(f"\nDONE AUDIO: ok={ok} fail={fail} skip={skipped} heroes={len(out_obj)}")
    for h in ("eva", "galahad", "crassa", "karishara", "kei", "anessa"):
        if h in out_obj:
            print(f"  {h:10s} KR={ {k: len(v) for k, v in out_obj[h]['kr'].items()} }  EN={ {k: len(v) for k, v in out_obj[h]['en'].items()} }")
    return 0


if __name__ == "__main__":
    sys.exit(main())
