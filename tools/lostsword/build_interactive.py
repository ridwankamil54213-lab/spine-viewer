#!/usr/bin/env python3
"""Build Lost Sword interactive metadata (Memorial Room, Dual-Layer Lobby, Standing, Chibi, Pet) & extra family polish."""
import json
import os
import re
import subprocess
import sys
from collections import defaultdict

ASSETS_LS = "/root/spine-viewer/assets/lostsword"
ASSETS_VID = "/root/spine-viewer/assets/lostsword-video"
AUDIO_INDEX = "/srv/spine-assets/lostsword/analysis/audio_index.json"
MODELS_CACHE = "/root/spine-viewer/data/models-cache.json"

OUT_INTER = "/root/spine-viewer/data/lostsword-interactive.json"
OUT_EXTRA_FAM = "/root/spine-viewer/data/lostsword-extra-families.json"


def probe_all_skels():
    """Read exact animation & skin names from all local Lost Sword Spine rigs via Node (@pixi-spine/runtime-4.1 + 4.2)."""
    js = r"""
const fs = require("fs");
const path = require("path");
const base = require("/root/spine-viewer/node_modules/@pixi-spine/base");
const r41 = require("/root/spine-viewer/node_modules/@pixi-spine/runtime-4.1");
const root = "/root/spine-viewer/assets/lostsword";
const out = {};
for (const sub of ["standing", "chibi", "pet"]) {
  const sdir = path.join(root, sub);
  if (!fs.existsSync(sdir)) continue;
  for (const dn of fs.readdirSync(sdir).sort()) {
    const dp = path.join(sdir, dn);
    if (!fs.statSync(dp).isDirectory()) continue;
    const files = fs.readdirSync(dp);
    const skels = files.filter(f => /\.(skel|json)$/i.test(f)).sort();
    for (const sf of skels) {
      const stem = sf.replace(/\.(skel|json)$/i, "");
      const id = skels.length > 1 ? `lostsword/${sub}/${dn}#${stem}` : `lostsword/${sub}/${dn}`;
      const af = files.find(f => f.replace(/\.atlas(\.txt)?$/i, "").toLowerCase() === stem.toLowerCase() && /\.atlas/i.test(f))
              || files.find(f => /\.atlas/i.test(f));
      if (!af) continue;
      try {
        const buf = fs.readFileSync(path.join(dp, sf));
        const head = buf.slice(0, 64).toString("latin1");
        const vm = head.match(/[234]\.\d+\.\d+/);
        const ver = vm ? vm[0] : "";
        if (ver.startsWith("4.2")) {
          // Will fill 4.2 in async pass below
          out[id] = { _pending42: true, dp, sf, af };
          continue;
        }
        const atxt = fs.readFileSync(path.join(dp, af), "utf8");
        const stub = { width: 4096, height: 4096, realWidth: 4096, realHeight: 4096, resolution: 1, valid: true, setSize(){}, once(){}, on(){}, off(){}, scaleMode:0, wrapMode:0, mipmap:0 };
        const atlas = new base.TextureAtlas(atxt, (line, cb) => cb(stub));
        const data = /\.json$/i.test(sf)
          ? new r41.SkeletonJson(new r41.AtlasAttachmentLoader(atlas)).readSkeletonData(JSON.parse(buf.toString("utf8")))
          : new r41.SkeletonBinary(new r41.AtlasAttachmentLoader(atlas)).readSkeletonData(new Uint8Array(buf));
        out[id] = {
          anims: (data.animations || []).map(a => a.name),
          skins: (data.skins || []).map(s => s.name),
          version: ver || data.version,
        };
      } catch (e) {
        out[id] = { anims: [], skins: ["default"], err: String(e).slice(0, 80) };
      }
    }
  }
}
(async () => {
  const s42 = await import("/root/spine-viewer/node_modules/spine-pixi-v7-42/dist/index.js");
  for (const [id, info] of Object.entries(out)) {
    if (!info._pending42) continue;
    try {
      const buf = fs.readFileSync(path.join(info.dp, info.sf));
      const atxt = fs.readFileSync(path.join(info.dp, info.af), "utf8");
      const atlas = new s42.TextureAtlas(atxt);
      for (const p of atlas.pages) p.setTexture({ getImage: () => ({ width: 4096, height: 4096 }), setFilters(){}, setWraps(){} });
      const data = new s42.SkeletonBinary(new s42.AtlasAttachmentLoader(atlas)).readSkeletonData(new Uint8Array(buf));
      out[id] = {
        anims: (data.animations || []).map(a => a.name),
        skins: (data.skins || []).map(s => s.name),
        version: data.version,
      };
    } catch (e) {
      out[id] = { anims: [], skins: ["default"], err: String(e).slice(0, 80) };
    }
  }
  console.log(JSON.stringify(out));
})();
"""
    p = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True)
    return json.loads(p.stdout)


def hero_key_from_id(mid: str, audio_keys: set[str]) -> str | None:
    slug = mid.split("/")[-1].split("#")[0]
    low = slug.lower()
    # Strip prefixes/suffixes
    s = re.sub(r"^(lobby_|pet_|ps_|pc_|npc_|eb_|raid_)", "", low)
    s = re.sub(r"_(memorial_room|memorial|awakening|jin|bunny|bikini\d*|daily|lingerie|special|christmas|hanbok|v\d+|f|b|\d+)$", "", s)
    s = re.sub(r"_(memorial_room|memorial|awakening|jin|bunny|bikini\d*|daily|lingerie|special|f|b|\d+)$", "", s)
    s = re.sub(r"\d+$", "", s)
    ALIAS = {
        "anesa": "anessa",
        "balin": "balin",
        "morgan": "morganlefay",
        "elisabeth": "elizabeth",
        "eva_jin": "eva",
        "kei_jin": "kei",
        "bedivere_jin": "bedivere",
        "cowqueen": "cowqueen",
        "merry": "merry",
    }
    for cand in (ALIAS.get(s, s), s.split("_")[0], ALIAS.get(s.split("_")[0], s.split("_")[0])):
        if cand in audio_keys:
            return cand
    return None


def collect_voices(rec: dict, is_memorial: bool = False):
    out = {}
    for lang in ("kr", "en"):
        buckets = rec.get(lang) or {}
        if is_memorial:
            t_list = buckets.get("memorial_touch", []) + buckets.get("touch1", []) + buckets.get("touch2", []) + buckets.get("touch", [])
            e_list = buckets.get("memorial_ep", [])
            b_list = buckets.get("memorial_body", [])
            if t_list or e_list or b_list:
                out[lang] = {"touch": t_list, "episode": e_list, "body": b_list}
        else:
            t1 = buckets.get("touch1", [])
            t2 = buckets.get("touch2", [])
            tt = buckets.get("touch", [])
            all_v = t1 + t2 + tt + buckets.get("combat", []) + buckets.get("voice", [])
            if all_v:
                out[lang] = {"touch1": t1 or tt, "touch2": t2 or tt, "touch": tt or t1 or t2, "all": all_v}
    return out


def main():
    print("Probing all local Lost Sword skeletons...", flush=True)
    skels = probe_all_skels()
    print(f"  Probed {len(skels)} skeletons", flush=True)

    audio_idx = json.load(open(AUDIO_INDEX, encoding="utf-8")) if os.path.isfile(AUDIO_INDEX) else {}
    audio_keys = set(audio_idx.keys())
    print(f"  Loaded audio index for {len(audio_keys)} heroes", flush=True)

    # Index dual-layer Lobby B/F pairs
    all_ids = set(skels.keys())
    lobby_b_map = {}
    for mid in all_ids:
        if "/standing/Lobby_" in mid and "#" in mid:
            base, stem = mid.split("#", 1)
            if re.search(r"_F$", stem, re.I):
                # Look for matching _B case-insensitively
                target_b = re.sub(r"_F$", "_B", stem, flags=re.I).lower()
                for cand in all_ids:
                    if cand.startswith(base + "#") and cand.split("#", 1)[1].lower() == target_b:
                        lobby_b_map[mid] = cand
                        break
    print(f"  Detected {len(lobby_b_map)} dual-layer Lobby F+B pairs", flush=True)

    ZONE_ORDER = [
        "Head1", "Head2", "Neck", "Breast", "BreastL", "BreastR",
        "ArmL", "ArmR", "Butt", "ButtL", "LegL", "LegR", "FootL",
        "Carrot", "Fever", "Damage",
    ]
    ZONE_LABELS = {
        "Head1": "Head 1", "Head2": "Head 2", "Neck": "Neck",
        "Breast": "Breast", "BreastL": "Breast L", "BreastR": "Breast R",
        "ArmL": "Arm L", "ArmR": "Arm R", "Butt": "Butt", "ButtL": "Butt L",
        "LegL": "Leg L", "LegR": "Leg R", "FootL": "Foot L",
        "Carrot": "Carrot", "Fever": "Fever", "Damage": "Damage",
    }

    inter = {}
    for mid, info in sorted(skels.items()):
        anims = info.get("anims", [])
        anim_set = set(anims)
        skins = info.get("skins", ["default"])
        hk = hero_key_from_id(mid, audio_keys)
        arec = audio_idx.get(hk, {}) if hk else {}

        is_memorial = any(a.startswith(("Kiss1_", "Breast_", "Carrot_", "Fever_")) for a in anims)
        if is_memorial:
            mem_skins = sorted({m.group(1) for a in anims for m in [re.search(r"_(Skin\d+)", a)] if m})
            if not mem_skins:
                mem_skins = ["Skin1"]
            faces = []
            for f in ("Face1", "Face2"):
                if any(f"Idle_{f}_{s}" in anim_set for s in mem_skins):
                    faces.append(f)
            zones = []
            for zk in ZONE_ORDER:
                if any(a == zk or a.startswith(zk + "_Skin") for a in anims):
                    zones.append({"id": zk, "label": ZONE_LABELS.get(zk, zk)})
            kisses = []
            for i in range(1, 10):
                kk = f"Kiss{i}"
                if any(a.startswith(kk + "_Skin") or a == kk for a in anims):
                    kisses.append({"id": kk, "label": f"Kiss {i}"})
            mix_anims = sorted(a for a in anims if a.startswith("Mix_"))
            has_nct = any(a.endswith("_Nct") for a in anims)
            inter[mid] = {
                "kind": "memorial",
                "heroKey": hk,
                "skins": mem_skins,
                "faces": faces or ["Face1"],
                "hasNct": has_nct,
                "zones": zones,
                "kisses": kisses,
                "mixAnims": mix_anims,
                "voices": collect_voices(arec, is_memorial=True),
            }
            continue

        # Dual-layer / single-layer Lobby
        bg_id = lobby_b_map.get(mid)
        if "/standing/" in mid and (bg_id or "Lobby_" in mid):
            actions = []
            for lbl, an, lp in [
                ("Start", "Idle_Start", False),
                ("Stand", "Idle_Stand", True),
                ("Idle", "idle_01", True),
                ("Smile", "Idle_Smile", True),
                ("Annoy", "Idle_Annoy", True),
                ("Touch 1", "Touch1", False),
                ("Touch 2", "Touch2", False),
            ]:
                if an in anim_set and all(x["anim"] != an for x in actions):
                    actions.append({"label": lbl, "anim": an, "loop": lp})
            voices = collect_voices(arec, is_memorial=False)
            if bg_id or len(actions) > 1 or voices or len(skins) > 1:
                inter[mid] = {
                    "kind": "lobby",
                    "heroKey": hk,
                    "bgSpineId": bg_id,
                    "actions": actions,
                    "skins": skins if len(skins) > 1 else [],
                    "voices": voices,
                }
            continue

        if "/standing/" in mid:
            actions = []
            for lbl, an, lp in [
                ("Start", "Idle_Start", False),
                ("Stand", "Idle_Stand", True),
                ("Idle", "idle_01", True),
                ("Idle 1", "Idle_01", True),
                ("Idle 1", "Idle_1", True),
                ("Idle", "Idle", True),
                ("Smile", "Idle_Smile", True),
                ("Annoy", "Idle_Annoy", True),
                ("Touch 1", "Touch1", False),
                ("Touch 2", "Touch2", False),
            ]:
                if an in anim_set and all(x["anim"] != an for x in actions):
                    actions.append({"label": lbl, "anim": an, "loop": lp})
            voices = collect_voices(arec, is_memorial=False)
            if len(actions) > 1 or voices or len(skins) > 1:
                inter[mid] = {
                    "kind": "standing",
                    "heroKey": hk,
                    "actions": actions,
                    "skins": skins if len(skins) > 1 else [],
                    "voices": voices,
                }
            continue

        # Chibi / Pet
        kind = "chibi" if "/chibi/" in mid else "pet"
        actions = []
        for lbl, an, lp in [
            ("Idle", "Idle", True),
            ("Summon", "Idle_Summon", True),
            ("Walk", "Walk", True),
            ("Run", "Run", True),
            ("Attack 1", "Attack_1", False),
            ("Attack 2", "Attack_2", False),
            ("Attack 3", "Attack_3", False),
            ("Skill", "Skill", False),
            ("Ultimate", "Ultimate", False),
            ("Pain", "Pain", False),
            ("Pinch", "Pinch", False),
            ("Stun", "Stun", False),
            ("Die", "Die", False),
        ]:
            if an in anim_set and all(x["anim"] != an for x in actions):
                actions.append({"label": lbl, "anim": an, "loop": lp})
        voices = collect_voices(arec, is_memorial=False)
        if len(actions) > 1 or voices or len(skins) > 1:
            inter[mid] = {
                "kind": kind,
                "heroKey": hk,
                "actions": actions,
                "skins": skins if len(skins) > 1 else [],
                "voices": voices,
            }

    # Build extra family merge instructions (pair new rigs/videos & previously unpaired models)
    extra_fams = []
    # 1. Attach into existing families by base hero stem
    MERGE_TARGETS = [
        ("lostsword/standing/Caira", "lostsword/standing/Caira", "Base"),
        ("lostsword/chibi/Caira", "lostsword/standing/Caira", "Battle Mode"),
        ("lostsword/standing/Claris_Enemy", "lostsword/standing/Claris_Bunny", "Story / Enemy"),
        ("lostsword/standing/Npc_Bedivere_02", "lostsword/standing/Bedivere", "NPC"),
        ("lostsword/standing/Npc_Crassa_01", "lostsword/standing/Crassa", "NPC"),
        ("lostsword/standing/Npc_Elizabeth_01", "lostsword/standing/Elizabeth", "NPC"),
        ("lostsword/standing/Raid_Tiamat", "lostsword/standing/Tiamat", "Raid Boss"),
        ("lostsword/standing/Tina_v2", "lostsword/standing/Tina", "v2"),
        ("lostsword/pet/Ps_Morgana_01", "lostsword/standing/Morgana", "Pet (Special)"),
        ("lostsword-video/extra-videos/Pc_Lancelot_01_Additional", "lostsword/standing/Lancelot", "Cutscene (Extra)"),
        ("lostsword-video/extra-videos/Eb_ElizabethTT_01", "lostsword/standing/Elizabeth", "Cutscene (EB)"),
    ]
    vid_exists = set()
    if os.path.isdir(ASSETS_VID):
        for r, _, fs in os.walk(ASSETS_VID):
            for f in fs:
                if f.lower().endswith((".mp4", ".m4v", ".webm")):
                    rel = os.path.relpath(os.path.join(r, f), ASSETS_VID).split(os.sep)
                    vid_exists.add("lostsword-video/" + "/".join(rel).rsplit(".", 1)[0])

    # Load existing family lookup from models-cache.json to find exact roots
    existing_roots = {}
    if os.path.isfile(MODELS_CACHE):
        cache = json.load(open(MODELS_CACHE, encoding="utf-8"))
        for m in (cache["models"] if isinstance(cache, dict) else cache):
            if m.get("game") == "lostsword" and m.get("family"):
                existing_roots[m["id"]] = m["family"]["root"]

    merges = defaultdict(list)
    for add_id, anchor_id, lbl in MERGE_TARGETS:
        if add_id in all_ids or add_id in vid_exists:
            root = existing_roots.get(anchor_id, anchor_id)
            if add_id != root:
                merges[root].append({"id": add_id, "label": lbl})

    # New standalone families for unpaired multi-item groups
    new_groups = [
        ("Shuri", "lostsword/standing/Pc_Shuri_01", [
            ("lostsword/standing/Pc_Shuri_01", "Utama"),
            ("lostsword/standing/Pc_Shuri_01_v2", "v2"),
            ("lostsword/standing/Npc_Shuri_01", "NPC"),
        ]),
        ("Medusa", "lostsword/chibi/Medusa", [
            ("lostsword/chibi/Medusa", "Battle Mode"),
            ("lostsword/pet/Ps_Medusa_01", "Pet (Special)"),
        ]),
        ("Griffon", "lostsword/pet/Pet_Griffon_01", [
            ("lostsword/pet/Pet_Griffon_01", "Pet"),
            ("lostsword/pet/Ps_Griffon_01", "Pet (Special)"),
        ]),
        ("Lilia", "lostsword/pet/Pet_Lilia_01", [
            ("lostsword/pet/Pet_Lilia_01", "Pet"),
            ("lostsword/pet/Ps_Lilia_01", "Pet (Special)"),
        ]),
    ]
    # Also attach extra-videos Cain/Vortigern if their standing roots exist
    for add_id, kw, lbl in [
        ("lostsword-video/extra-videos/Pc_Cain_01", "cain", "Cutscene"),
        ("lostsword-video/extra-videos/Pc_Vortigern_01", "vortigern", "Cutscene"),
    ]:
        if add_id in vid_exists:
            hit = next((mid for mid in sorted(all_ids) if "/standing/" in mid and kw in mid.lower() and not mid.lower().startswith("lostsword/standing/npc_")), None)
            if hit:
                root = existing_roots.get(hit, hit)
                merges[root].append({"id": add_id, "label": lbl})

    # Also attach Ps_Siri_01 / Pet_Athena_01 if hero standing exists
    for add_id, kw, lbl in [
        ("lostsword/pet/Ps_Siri_01", "siri", "Pet (Special)"),
        ("lostsword/pet/Pet_Athena_01", "athena", "Pet"),
    ]:
        if add_id in all_ids:
            hit = next((mid for mid in sorted(all_ids) if "/standing/" in mid and kw in mid.lower()), None)
            if hit:
                root = existing_roots.get(hit, hit)
                merges[root].append({"id": add_id, "label": lbl})

    new_fams = []
    for nm, root, mems in new_groups:
        present = [{"id": i, "label": l} for i, l in mems if i in all_ids or i in vid_exists]
        if len(present) >= 2:
            new_fams.append({"name": nm, "root": present[0]["id"], "members": present})

    with open(OUT_INTER, "w", encoding="utf-8") as fp:
        json.dump(inter, fp, indent=1, ensure_ascii=False)
    with open(OUT_EXTRA_FAM, "w", encoding="utf-8") as fp:
        json.dump({"merges": dict(merges), "newFamilies": new_fams}, fp, indent=1, ensure_ascii=False)

    from collections import Counter
    print(f"SAVED {OUT_INTER}: {len(inter)} rigs -> {dict(Counter(v['kind'] for v in inter.values()))}")
    print(f"  memorial={sum(1 for v in inter.values() if v['kind']=='memorial')}, dual_lobby={sum(1 for v in inter.values() if v.get('bgSpineId'))}, voiced={sum(1 for v in inter.values() if v.get('voices'))}")
    print(f"SAVED {OUT_EXTRA_FAM}: {len(merges)} merges, {len(new_fams)} new families")
    return 0


if __name__ == "__main__":
    sys.exit(main())
