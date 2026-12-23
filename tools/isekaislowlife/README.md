# Isekai: Slow Life Updater

Live-CDN updater for **Isekai: Slow Life** (`com.iskslowtest.mislen`, Mars-Games).

## Source & Format
- **Version check API:**
  - Primary: `http://mislen-account-13200.mars.games/resVersion?r=<rand>&baseversion=<bv>&platform=Android&uid=&isEditor=false&serverId=0&code=2`
  - Fallback (EU): `http://mislen-account-13200-eu.mars.games/resVersion?...`
  - Non-JSON responses are XOR-decoded with `0x2B`.
  - If the cached `baseversion` returns `err: 404`, the updater probes `manifest.json` inside APKPure's XAPK (`https://d.apkpure.net/b/XAPK/com.iskslowtest.mislen?version=latest`) via HTTP Range to discover the newest `version_code`.
- **Bundle manifest:** `{CdnUrl}/BundleInfo_{version}.mmc` (AES-128-CBC + PKCS7 unpad -> protobuf `BundleInfoList`).
- **Asset bundles:** `{CdnUrl}/{name}_{md5}.mmc`
  - 32-byte `MOMC` header followed by `UnityFS` (plain when `format=0`, AES-128-CBC + PKCS7 when `format=2`).
  - Stripped Unity version string -> `UnityPy.config.FALLBACK_UNITY_VERSION = "2021.3.57f2"`.
  - Spine models extracted as binary `.skel` (from `TextAsset` raw bytes), `.atlas`, and `.png` (`compress_level=1`).
- **Categories synced:** `hero/`, `wife/`, `npc/`, `pet/` (only complete models containing both `_skel` and `_atlas`, and validated `.skel`/`.atlas`/`.png` page pairings).
- **Existing disk models:** Preserved without deletion or needless re-download; first `--apply` seeds their live manifest signatures into `/srv/spine-assets/isekaislowlife/state.json`.

## Metadata & Thumbnails
- Official English names and costume/form families generated from live decrypted config bundles (`config/logic/en/translate_v1`, `hero_v1`, `h_v1`, `wife_v1`, `w_v1`, `p_v1`) ->
  - `data/isekaislowlife-names.json`
  - `data/isekaislowlife-family.json`
- Portrait thumbnails extracted from non-bg `avatarimg/hero/*` and `avatarimg/wife/*` bundles as top-focused 256×256 `.webp` files under `public/thumbs/isekaislowlife/` with bare filenames in `_manifest.json`.

## Usage
```bash
/srv/venv-spine/bin/python tools/isekaislowlife/update.py --self-check
/srv/venv-spine/bin/python tools/isekaislowlife/update.py --check
/srv/venv-spine/bin/python tools/isekaislowlife/update.py --apply --workers 8
```
