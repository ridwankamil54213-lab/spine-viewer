#!/usr/bin/env python3
"""
Extract all uncensored Spine 4.1 rigs from *Kaiju Princess 2: Galactic Gourmet Quest*
(Unity 2020.3.49f1 Mono, Steam AppID 2289720) without loading the 25.4 GB
resources.assets.resS into RAM or unpacking it to disk.

Outputs:
  - assets/kaijuprincess2/<id>/<stem>.json|skel + .atlas + *.png
  - data/kaijuprincess2-names.json
  - data/kaijuprincess2-family.json

Usage:
  /srv/venv-spine/bin/python tools/kaijuprincess2/extract.py [--force]
"""
from __future__ import annotations

import sys

# Avoid UnityPyBoost SIGSEGV on Python 3.14 before importing UnityPy.
sys.modules["UnityPy.UnityPyBoost"] = None

import argparse
import bisect
import csv
import functools
import io
import json
import os
import re
import struct
import time
from collections import defaultdict
from pathlib import Path

import lz4.block
import UnityPy
from UnityPy.export import Texture2DConverter

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR_SRC = Path(
    "/srv/spine-assets/kaijuprincess2/extracted/[Kimochi] RJ01497069/Kaiju Princess 2_Data"
)
UNITY3D_PATH = DATA_DIR_SRC / "data.unity3d"
RESOURCES_ASSETS_PATH = Path("/srv/spine-assets/kaijuprincess2/resources.assets")
OUT_DIR = REPO_ROOT / "assets" / "kaijuprincess2"
NAMES_JSON = REPO_ROOT / "data" / "kaijuprincess2-names.json"
FAMILY_JSON = REPO_ROOT / "data" / "kaijuprincess2-family.json"

SKIP_PATH_TOKENS = (
    "_noh",
    "kpq_old_stand_mouth",
    "kpq_stand_voiceani_ja",
    "kpq_stand_voiceani_zh",
    "type-v_stand_dontuse",
    "poochiq_fighting",
)

# Canonical clean IDs for key rigs keyed by ResourceManager path
CANONICAL_IDS = {
    "spine/hmoderelated/kpq_hmode_normal/kpq_hmode_normal_skeletondata": "KPQ_HMode_Normal",
    "spine/hmoderelated/kpq_hmode_cowgirl/kpq_hmode_cowgirl_skeletondata": "KPQ_HMode_Cowgirl",
    "spine/hmoderelated/kpq_hmode_doggystyle/kpq_hmode_doggystyle_skeletondata": "KPQ_HMode_DoggyStyle",
    "spine/hmoderelated/hmode_spread_ass/hmode_spread_ass_skeletondata": "HMode_Spread_Ass",
    "spine/hmoderelated/hmode_spread_face/hmode_spread_face_skeletondata": "HMode_Spread_Face",
    "spine/hmoderelated/hmode_spread_oppai/hmode_spread_oppai_skeletondata": "HMode_Spread_Oppai",
    "spine/hmoderelated/hmode_spread_pussy/hmode_spread_pussy_skeletondata": "HMode_Spread_Pussy",
    "spine/takecare_spread_footjob/hmode_spread_foot_skeletondata": "HMode_Spread_Foot",
    "spine/hcg_typev1/type-v_hcg_1_skeletondata": "Type-V_HCG_1",
    "spine/hcg_typev2/typev-hcg2_skeletondata": "TypeV-HCG2",
    "spine/hcg_typev3/typev-hcg3_skeletondata": "TypeV-HCG3",
    "spine/hcg_yagi_1/aki-1_hcg_spine_skeletondata": "Aki-1_HCG_Spine",
    "spine/hcg_yagi_2/aki-2_hcg_skeletondata": "Aki-2_HCG",
    "spine/hcg_neko/neko_hcg_skeletondata": "Neko_HCG",
    "spine/hcg_georgie/georgy_spine_skeletondata": "Georgy_spine",
    "spine/hcg_kpq_nun/kpq_hcg_nun_skeletondata": "KPQ_HCG_Nun",
    "spine/hcg_kpq_devil/hcg_demon_spine_skeletondata": "HCG_Demon_Spine",
    "spine/hcg_kpq_wedding/hcg_wedding_skeletondata": "HCG_Wedding",
    "spine/hcg_kpq_swimwear/hcg_swimsuit_spine_skeletondata": "HCG_Swimsuit_Spine",
    "spine/hcg_kpq_magical/hcg_magical_skeletondata": "HCG_Magical",
    "spine/hcg_kpq_bj/kpq_hcg_05_skeletondata": "KPQ_HCG_Blowjob",
    "spine/kpq_stand/kpq_stand_skeletondata": "KPQ_Stand",
    "spine/kpq_main/kpq_main_skeletondata": "KPQ_Main",
    "spine/kpq_takecare/kpq_takecare_skeletondata": "KPQ_TakeCare",
    "spine/kpq_cooking/kpq_cook_skeletondata": "KPQ_Cook",
    "spine/georgie_stand/georgie_stand_skeletondata": "Georgie_Stand",
    "spine/nun_stand/nun_stand_skeletondata": "Nun_Stand",
    "spine/nyan_stand/nyan_stand_skeletondata": "Nyan_Stand",
    "spine/yagi_stand/yagi_stand_skeletondata": "Yagi_Stand",
    "spine/type-v_lv1_stand/type-v_stand_lv1_skeletondata": "Type-V_Stand_Lv1",
    "spine/typev2_stand/type-v_stand_lv2_skeletondata": "Type-V_Stand_Lv2",
    "spine/typev3_stand/type-v_stand_lv3_skeletondata": "Type-V_Stand_Lv3",
    "spine/shop_show/shop_show_neko/character01_shop_skeletondata": "Shop_Neko",
    "spine/explore_spine/poochiq/q_explore_skeletondata": "Q_explore",
    "spine/explore_spine/poochiq_n/q_explore_n_skeletondata": "Q_explore_n",
    "spine/explore_spine/boss_show/boss_show_008/2_8_show_skeletondata": "BossShow_008",
    "spine/explore_spine/boss_show/boss_show_012/character01_show_skeletondata": "BossShow_012",
    "spine/explore_spine/boss_show/boss_show_016/q_yaji_1_show_skeletondata": "BossShow_016",
    "spine/explore_spine/boss_show/boss_show_020/v_2_show_skeletondata": "BossShow_020",
    "spine/explore_spine/boss_show/boss_show_024/q_choky_002_show_skeletondata": "BossShow_024",
    "spine/explore_spine/boss_show/boss_show_028/yaji_attack_show_skeletondata": "BossShow_028",
    "spine/explore_spine/boss_show/boss_show_033/v_3_show_skeletondata": "BossShow_033",
    "spine/explore_spine/boss_show/boss_show_q1/q_explore_show_skeletondata": "BossShow_Q1",
    "spine/explore_spine/monster/monster_012_boss/character01_skeletondata": "Monster_012",
    "spine/explore_spine/monster/monster_016_boss/q_yaji_1_skeletondata": "Monster_016",
    "spine/explore_spine/monster/monster_020_boss/v_2_skeletondata": "Monster_020",
    "spine/explore_spine/monster/monster_024_boss/q_choky_002_skeletondata": "Monster_024",
    "spine/explore_spine/monster/monster_028_boss/yaji_attack_skeletondata": "Monster_028",
    "spine/explore_spine/monster/monster_033_boss/v_3_skeletondata": "Monster_033",
    "spine/cooking_show/q_eat_skeletondata": "Q_eat",
    "spine/cooking_show_front/q_front_skeletondata": "Q_Front",
    "spine/cooking_spine/q_skeletondata": "Q_Cooking",
    "spine/cooking_spine_mask/eat_5_skeletondata": "eat_5",
    "spine/explore_spine/player/player_skeletondata": "player",
    "spine/explore_spine/monster/monster_000/monster_skeletondata": "Monster_000",
}

PRETTY_NAMES = {
    "KPQ_HMode_Normal": ("Poochi Q — Missionary (H-Mode)", "Poochi Q", "Missionary (H-Mode)"),
    "KPQ_HMode_Cowgirl": ("Poochi Q — Cowgirl (H-Mode)", "Poochi Q", "Cowgirl (H-Mode)"),
    "KPQ_HMode_DoggyStyle": ("Poochi Q — Doggystyle (H-Mode)", "Poochi Q", "Doggystyle (H-Mode)"),
    "HMode_Spread_Ass": ("Poochi Q — Spread: Ass", "Poochi Q", "Spread: Ass"),
    "HMode_Spread_Face": ("Poochi Q — Spread: Face", "Poochi Q", "Spread: Face"),
    "HMode_Spread_Oppai": ("Poochi Q — Spread: Chest", "Poochi Q", "Spread: Chest"),
    "HMode_Spread_Pussy": ("Poochi Q — Spread: Pussy", "Poochi Q", "Spread: Pussy"),
    "HMode_Spread_Foot": ("Poochi Q — Spread: Footjob", "Poochi Q", "Spread: Footjob"),
    "KPQ_Stand": ("Poochi Q — Standing", "Poochi Q", "Standing"),
    "KPQ_Main": ("Poochi Q — Main Lobby", "Poochi Q", "Main Lobby"),
    "KPQ_TakeCare": ("Poochi Q — Take Care", "Poochi Q", "Take Care"),
    "KPQ_Cook": ("Poochi Q — Cooking", "Poochi Q", "Cooking"),
    "Q_eat": ("Poochi Q — Chibi Eat", "Poochi Q", "Chibi Eat"),
    "Q_Front": ("Poochi Q — Chibi Front", "Poochi Q", "Chibi Front"),
    "Q_Cooking": ("Poochi Q — Chibi Cooking", "Poochi Q", "Chibi Cooking"),
    "Q_explore": ("Poochi Q — Explore", "Poochi Q", "Explore"),
    "Q_explore_n": ("Poochi Q — Explore (Alt)", "Poochi Q", "Explore (Alt)"),
    "BossShow_Q1": ("Poochi Q — Boss Cut-in", "Poochi Q", "Boss Cut-in"),
    "eat_5": ("Poochi Q — Eat Effect", "Poochi Q", "Eat Effect"),
    "KPQ_HCG_Nun": ("Poochi Q — Nun (HCG)", "Poochi Q", "Nun (HCG)"),
    "HCG_Demon_Spine": ("Poochi Q — Devil (HCG)", "Poochi Q", "Devil (HCG)"),
    "HCG_Wedding": ("Poochi Q — Wedding (HCG)", "Poochi Q", "Wedding (HCG)"),
    "HCG_Swimsuit_Spine": ("Poochi Q — Swimsuit (HCG)", "Poochi Q", "Swimsuit (HCG)"),
    "HCG_Magical": ("Poochi Q — Magical Girl (HCG)", "Poochi Q", "Magical Girl (HCG)"),
    "KPQ_HCG_Blowjob": ("Poochi Q — Blowjob (HCG)", "Poochi Q", "Blowjob (HCG)"),
    "Type-V_Stand_Lv1": ("Type-V — Standing (Lv.1)", "Type-V", "Standing Lv.1"),
    "Type-V_Stand_Lv2": ("Type-V — Standing (Lv.2)", "Type-V", "Standing Lv.2"),
    "Type-V_Stand_Lv3": ("Type-V — Standing (Lv.3)", "Type-V", "Standing Lv.3"),
    "Type-V_HCG_1": ("Type-V — HCG 1", "Type-V", "HCG 1"),
    "TypeV-HCG2": ("Type-V — HCG 2", "Type-V", "HCG 2"),
    "TypeV-HCG3": ("Type-V — HCG 3", "Type-V", "HCG 3"),
    "Yagi_Stand": ("Yagi — Standing", "Yagi", "Standing"),
    "Aki-1_HCG_Spine": ("Yagi — HCG 1", "Yagi", "HCG 1"),
    "Aki-2_HCG": ("Yagi — HCG 2", "Yagi", "HCG 2"),
    "Georgie_Stand": ("Georgie — Standing", "Georgie", "Standing"),
    "Georgy_spine": ("Georgie — HCG", "Georgie", "HCG"),
    "Nyan_Stand": ("Nyan — Standing", "Nyan", "Standing"),
    "Neko_HCG": ("Nyan — HCG", "Nyan", "HCG"),
    "Shop_Neko": ("Nyan — Shop", "Nyan", "Shop"),
    "Nun_Stand": ("Mrs. Nun — Standing", "Mrs. Nun", "Standing"),
    "player": ("Mr. Chef — Explore", "Mr. Chef", "Explore"),
}


class UnityFSStreamReader:
    """Random-access LZ4 block reader over UnityFS data.unity3d (~8 MB RAM)."""

    def __init__(self, path: Path):
        self.path = path
        self.fp = open(path, "rb")
        while self.fp.read(1) != b"\x00":
            pass
        self.ver = struct.unpack(">I", self.fp.read(4))[0]
        while self.fp.read(1) != b"\x00":
            pass
        while self.fp.read(1) != b"\x00":
            pass
        _size, c_info, u_info, flags = struct.unpack(">QIII", self.fp.read(20))
        pos = self.fp.tell()
        if pos % 16:
            self.fp.seek(16 - (pos % 16), 1)
        comp = self.fp.read(c_info)
        ct = flags & 0x3F
        if ct == 0:
            info = comp
        elif ct in (2, 3):
            info = lz4.block.decompress(comp, uncompressed_size=u_info)
        else:
            raise RuntimeError(f"Unsupported UnityFS info compression type {ct}")
        if flags & 0x200:
            pos = self.fp.tell()
            if pos % 16:
                self.fp.seek(16 - (pos % 16), 1)
        self.data_start = self.fp.tell()

        p = 16
        nblocks = struct.unpack_from(">I", info, p)[0]
        p += 4
        self.blocks: list[tuple[int, int, int, int, int]] = []
        self.block_starts: list[int] = []
        u_off = c_off = 0
        for _ in range(nblocks):
            bu, bc, bf = struct.unpack_from(">IIH", info, p)
            p += 10
            self.blocks.append((u_off, bu, c_off, bc, bf))
            self.block_starts.append(u_off)
            u_off += bu
            c_off += bc

        ndirs = struct.unpack_from(">I", info, p)[0]
        p += 4
        self.dirs: dict[str, tuple[int, int, int]] = {}
        for _ in range(ndirs):
            off, sz, df = struct.unpack_from(">QQI", info, p)
            p += 20
            ne = info.index(b"\x00", p)
            name = info[p:ne].decode("utf-8", "replace")
            p = ne + 1
            self.dirs[name] = (off, sz, df)

        self._read_block = functools.lru_cache(maxsize=64)(self._read_block_uncached)

    def _read_block_uncached(self, idx: int) -> bytes:
        _u_off, bu, c_off, bc, bf = self.blocks[idx]
        self.fp.seek(self.data_start + c_off)
        raw = self.fp.read(bc)
        ct = bf & 0x3F
        if ct == 0:
            return raw
        if ct in (2, 3):
            return lz4.block.decompress(raw, uncompressed_size=bu)
        raise RuntimeError(f"Unsupported UnityFS block compression type {ct}")

    def read_range(self, start: int, length: int) -> bytes:
        end = start + length
        out = bytearray()
        i = max(0, bisect.bisect_right(self.block_starts, start) - 1)
        while i < len(self.blocks) and self.blocks[i][0] < end:
            bu_off, bu, _c_off, _bc, _bf = self.blocks[i]
            dec = self._read_block(i)
            s = max(0, start - bu_off)
            e = min(bu, end - bu_off)
            out.extend(dec[s:e])
            i += 1
        return bytes(out)

    def close(self):
        self.fp.close()


def read_str(buf: bytes, off: int) -> tuple[str, int]:
    n = struct.unpack_from("<i", buf, off)[0]
    off += 4
    s = buf[off : off + n].decode("utf-8", "replace")
    off += n
    return s, (off + 3) & ~3


def parse_atlas_pages(atlas_text: str) -> list[tuple[str, int, int]]:
    pages: list[tuple[str, int, int]] = []
    lines = atlas_text.replace("\r\n", "\n").split("\n")
    for i, line in enumerate(lines):
        s = line.strip()
        if not s or not s.lower().endswith(".png"):
            continue
        for nxt in lines[i + 1 : i + 4]:
            ns = nxt.strip()
            if not ns:
                continue
            m = re.match(r"^size:\s*(\d+)\s*,\s*(\d+)$", ns)
            if m:
                pages.append((s, int(m.group(1)), int(m.group(2))))
            break
    return pages


def derive_folder_id(rpath: str, skel_name: str, used: set[str]) -> str:
    if rpath in CANONICAL_IDS:
        fid = CANONICAL_IDS[rpath]
    else:
        stem = skel_name[:-5] if skel_name.lower().endswith(".skel") else skel_name
        # Derive clean name for monsters / bosses / misc
        m = re.search(r"/monster/monster_(\d+)(?:_boss)?/", rpath)
        if m:
            fid = f"Monster_{m.group(1)}"
        else:
            fid = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_")
    base = fid
    idx = 2
    while fid in used:
        fid = f"{base}_{idx}"
        idx += 1
    used.add(fid)
    return fid


def raw_text_bytes(script) -> bytes:
    return script.encode("utf-8", "surrogateescape") if isinstance(script, str) else bytes(script)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    t0 = time.time()
    print("Opening data.unity3d streaming LZ4 reader...", flush=True)
    reader = UnityFSStreamReader(UNITY3D_PATH)
    res_s_off, _res_s_sz, _ = reader.dirs["resources.assets.resS"]

    if not RESOURCES_ASSETS_PATH.exists():
        off, sz, _ = reader.dirs["resources.assets"]
        RESOURCES_ASSETS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(RESOURCES_ASSETS_PATH, "wb") as wf:
            wf.write(reader.read_range(off, sz))
        print(f"Extracted resources.assets ({sz} B)", flush=True)

    ggm_bytes = reader.read_range(*reader.dirs["globalgamemanagers"][:2])
    ggma_bytes = reader.read_range(*reader.dirs["globalgamemanagers.assets"][:2])

    env_ggm = UnityPy.load(io.BytesIO(ggm_bytes))
    res_fid = None
    for sf in env_ggm.files.values():
        for i, e in enumerate(getattr(sf, "externals", []), 1):
            if e.path == "resources.assets":
                res_fid = i
                break
    rm_map: dict[int, str] = {}
    for o in env_ggm.objects:
        if o.type.name == "ResourceManager":
            for k, pptr in o.read().m_Container:
                if pptr.file_id == res_fid:
                    rm_map[pptr.path_id] = k
            break

    env_ggma = UnityPy.load(io.BytesIO(ggma_bytes))
    ms_by_pid = {}
    for o in env_ggma.objects:
        if o.type.name == "MonoScript":
            sd = o.read()
            ms_by_pid[o.path_id] = (sd.m_ClassName, sd.m_Namespace)

    print("Loading resources.assets via UnityPy...", flush=True)
    env_res = UnityPy.load(str(RESOURCES_ASSETS_PATH))
    by_pid = {o.path_id: o for o in env_res.objects}

    mats_by_pid = {}
    texs_by_pid = {}
    texs_by_name: dict[str, list] = defaultdict(list)
    texts_by_pid = {}
    texts_by_name = {}
    for o in env_res.objects:
        tn = o.type.name
        if tn == "Material":
            mats_by_pid[o.path_id] = o.read()
        elif tn == "Texture2D":
            td = o.read()
            texs_by_pid[o.path_id] = td
            texs_by_name[td.m_Name.lower()].append(td)
        elif tn == "TextAsset":
            d = o.read()
            texts_by_pid[o.path_id] = (d.m_Name, d.m_Script)
            texts_by_name[d.m_Name] = d.m_Script

    # Parse SkeletonDataAsset and SpineAtlasAsset MonoBehaviours
    skel_assets = []
    atlas_assets = {}
    for o in env_res.objects:
        if o.type.name != "MonoBehaviour":
            continue
        raw = o.get_raw_data()
        if len(raw) < 32:
            continue
        _ms_fid, ms_pid = struct.unpack_from("<iq", raw, 16)
        cls, _ns = ms_by_pid.get(ms_pid, ("", ""))
        if cls == "SkeletonDataAsset":
            name, off = read_str(raw, 28)
            cnt = struct.unpack_from("<i", raw, off)[0]
            off += 4
            apids = []
            for _ in range(cnt):
                _, apid = struct.unpack_from("<iq", raw, off)
                off += 12
                apids.append(apid)
            _scale = struct.unpack_from("<f", raw, off)[0]
            off += 4
            _, spid = struct.unpack_from("<iq", raw, off)
            off += 12
            skel_assets.append((rm_map.get(o.path_id, ""), name, spid, apids))
        elif cls == "SpineAtlasAsset":
            name, off = read_str(raw, 28)
            _, afpid = struct.unpack_from("<iq", raw, off)
            off += 12
            mcnt = struct.unpack_from("<i", raw, off)[0]
            off += 4
            mpids = []
            for _ in range(mcnt):
                _, mpid = struct.unpack_from("<iq", raw, off)
                off += 12
                mpids.append(mpid)
            atlas_assets[o.path_id] = (rm_map.get(o.path_id, ""), name, afpid, mpids)

    def resolve_tex(page_file: str, w: int, h: int, mat_pids: list[int]):
        stem = os.path.splitext(os.path.basename(page_file))[0].lower()
        # 1. Try material _MainTex exact link first (only if not 2x2 stub)
        candidates = []
        for mp in mat_pids:
            mat = mats_by_pid.get(mp)
            if not mat:
                continue
            for k, v in mat.m_SavedProperties.m_TexEnvs:
                if k == "_MainTex" and v.m_Texture.path_id in texs_by_pid:
                    td = texs_by_pid[v.m_Texture.path_id]
                    if td.m_Name.lower() == stem and td.m_Width > 2 and td.m_Height > 2:
                        candidates.append(td)
        if candidates:
            exact = [c for c in candidates if c.m_Width == w and c.m_Height == h]
            return exact[0] if exact else max(candidates, key=lambda c: c.m_Width * c.m_Height)

        # 2. Fallback: largest Texture2D by name (avoiding 2x2 placeholders)
        pool = [td for td in texs_by_name.get(stem, []) if td.m_Width > 2 and td.m_Height > 2]
        if not pool:
            return None
        exact = [c for c in pool if c.m_Width == w and c.m_Height == h]
        return exact[0] if exact else max(pool, key=lambda c: c.m_Width * c.m_Height)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    used_ids: set[str] = set()
    extracted = []
    skipped = []
    failed = []
    total_png_bytes = 0
    total_pngs = 0

    for rpath, name, spid, apids in sorted(skel_assets):
        low = f"{rpath} {name}".lower()
        if any(tok in low for tok in SKIP_PATH_TOKENS):
            skipped.append(rpath or name)
            continue
        if spid not in texts_by_pid:
            failed.append((rpath, "missing skeleton TextAsset"))
            continue
        skel_name, skel_script = texts_by_pid[spid]
        skel_raw = raw_text_bytes(skel_script)
        is_bin = skel_name.lower().endswith(".skel") or not skel_raw.lstrip().startswith(b"{")
        ext = ".skel" if is_bin else ".json"

        # Collect atlas text & materials
        atlas_parts = []
        mat_pids: list[int] = []
        for ap in apids:
            if ap not in atlas_assets:
                continue
            _ar, _an, afpid, mps = atlas_assets[ap]
            mat_pids.extend(mps)
            if afpid in texts_by_pid:
                _aname, ascript = texts_by_pid[afpid]
                atlas_parts.append(raw_text_bytes(ascript).decode("utf-8", "replace"))
        if not atlas_parts:
            failed.append((rpath, "missing atlas TextAsset"))
            continue
        atlas_text = "\n".join(p.strip("\r\n") for p in atlas_parts) + "\n"
        pages = parse_atlas_pages(atlas_text)
        if not pages:
            failed.append((rpath, "no atlas pages parsed"))
            continue

        fid = derive_folder_id(rpath, skel_name, used_ids)
        dest = OUT_DIR / fid
        dest.mkdir(parents=True, exist_ok=True)

        # Write skeleton & atlas with matching canonical basename `fid`
        skel_path = dest / f"{fid}{ext}"
        atlas_path = dest / f"{fid}.atlas"

        all_pages_ok = True
        if args.force or not skel_path.exists() or not atlas_path.exists():
            skel_path.write_bytes(skel_raw)
            atlas_path.write_text(atlas_text, encoding="utf-8")

        for pg_name, aw, ah in pages:
            pg_base = os.path.basename(pg_name)
            pg_path = dest / pg_base
            if not args.force and pg_path.exists() and pg_path.stat().st_size > 1000:
                total_pngs += 1
                total_png_bytes += pg_path.stat().st_size
                continue
            td = resolve_tex(pg_name, aw, ah, mat_pids)
            if td is None:
                failed.append((fid, f"missing full-res Texture2D for {pg_name} ({aw}x{ah})"))
                all_pages_ok = False
                continue
            sd = getattr(td, "m_StreamData", None)
            if sd and sd.size > 0 and sd.path and sd.path.endswith("resources.assets.resS"):
                raw_img = reader.read_range(res_s_off + sd.offset, sd.size)
                td.image_data = raw_img
            img = Texture2DConverter.get_image_from_texture2d(td)
            if img.mode != "RGBA":
                img = img.convert("RGBA")
            if img.size[0] <= 2 or img.size[1] <= 2:
                failed.append((fid, f"decoded 2x2 stub for {pg_name}"))
                all_pages_ok = False
                continue
            # Always match atlas page exact declared size if needed? Only warn on mismatch.
            tmp = pg_path.with_suffix(".png.tmp")
            img.save(tmp, "PNG", compress_level=6)
            tmp.replace(pg_path)
            total_pngs += 1
            total_png_bytes += pg_path.stat().st_size

        if all_pages_ok:
            extracted.append((fid, rpath, len(pages), ext))
            if len(extracted) % 10 == 0:
                print(f"  extracted {len(extracted)} rigs ({total_pngs} PNGs, {total_png_bytes/1e9:.2f} GB)...", flush=True)

    # Build names & families
    monster_names: dict[str, str] = {}
    if "ExploreMonsterExcelEntity" in texts_by_name:
        rows = list(csv.reader(io.StringIO(texts_by_name["ExploreMonsterExcelEntity"].lstrip("\ufeff"))))
        hdr = rows[0] if rows else []
        idx_id = hdr.index("MonsterID") if "MonsterID" in hdr else 0
        idx_nm = hdr.index("MonsterName") if "MonsterName" in hdr else 1
        for r in rows[2:]:
            if len(r) > max(idx_id, idx_nm) and r[idx_id].strip().isdigit():
                mid = int(r[idx_id].strip())
                monster_names[f"{mid:03d}"] = r[idx_nm].strip()

    names_out: dict[str, dict] = {}
    families_by_char: dict[str, list[dict]] = defaultdict(list)

    for fid, _rpath, _npages, _ext in sorted(extracted):
        if fid in PRETTY_NAMES:
            full, char, label = PRETTY_NAMES[fid]
            names_out[fid] = {"name": full, "character": char, "skin": label, "source": "kaijuprincess2"}
            if char in ("Poochi Q", "Type-V", "Yagi", "Georgie", "Nyan"):
                families_by_char[char].append({"id": f"kaijuprincess2/{fid}", "label": label})
        elif fid.startswith("BossShow_"):
            num = fid.split("_", 1)[1]
            title = f"Boss Cut-in #{num}"
            names_out[fid] = {"name": title, "character": "Bosses", "skin": f"Cut-in {num}", "source": "kaijuprincess2"}
            families_by_char["Bosses"].append({"id": f"kaijuprincess2/{fid}", "label": f"Cut-in {num}"})
        elif fid.startswith("Monster_"):
            num = fid.split("_", 1)[1]
            mn = monster_names.get(num, "")
            label = f"Monster {num}" + (f" ({mn})" if mn and mn.isascii() else "")
            names_out[fid] = {"name": label, "character": "Monsters", "skin": num, "source": "kaijuprincess2"}
            families_by_char["Monsters"].append({"id": f"kaijuprincess2/{fid}", "label": label})
        else:
            names_out[fid] = {"name": fid.replace("_", " "), "character": fid, "source": "kaijuprincess2"}

    # Order family members cleanly (Standing/Main first, H-Mode, HCG, Spreads, Chibi)
    def member_rank(item: dict) -> tuple[int, str]:
        lbl = item["label"]
        if lbl.startswith("Standing") or lbl == "Main Lobby":
            return (0, lbl)
        if "(H-Mode)" in lbl:
            return (1, lbl)
        if "HCG" in lbl:
            return (2, lbl)
        if "Spread:" in lbl:
            return (3, lbl)
        return (4, lbl)

    families_out = []
    for char in ("Poochi Q", "Type-V", "Yagi", "Georgie", "Nyan", "Bosses", "Monsters"):
        members = sorted(families_by_char.get(char, []), key=member_rank)
        if len(members) >= 2:
            families_out.append({"root": members[0]["id"], "members": members})

    NAMES_JSON.write_text(json.dumps(names_out, indent=2, ensure_ascii=False), encoding="utf-8")
    FAMILY_JSON.write_text(json.dumps({"families": families_out}, indent=2, ensure_ascii=False), encoding="utf-8")

    reader.close()
    print(f"\nDONE in {time.time() - t0:.1f}s")
    print(f"  extracted : {len(extracted)} rigs ({total_pngs} PNGs, {total_png_bytes / 1e9:.2f} GB)")
    print(f"  skipped   : {len(skipped)} (NoH / deprecated / voice-only)")
    print(f"  failed    : {len(failed)}")
    for f in failed:
        print("  FAIL:", f)
    print(f"  names     : {len(names_out)} | families: {len(families_out)}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
