# CODE//NEXIA (`codenexia`)

Pembaru dan ekstraktor aset Spine `4.2.43` PMA untuk **CODE//NEXIA** (Doubao Technology / EroLabs, `gameId=362`).

## Sumber & Format
- **YooAsset `DefaultPackage` (`2025.9.30`):** Manifest & bundle patch ditarik dari Redroid (`redroid11`) di `/sdcard/Android/data/com.slimegame.codenexia.erolabs/files/DefaultPackage/`.
- **Base APK EroLabs:** Diambil lewat `https://www.ero-labs.com/api/v2/game/362` (`androidUrl`) dan di-cache di `/srv/spine-assets/codenexia/apk/` (karena `api.codenexia-game.com` timeout dari VPS tanpa VPN).
- **Aset (169 model Spine `4.2.43`, `pma: true`, tanpa enkripsi):**
  - `figure_*` (31): standing karakter & skin
  - `avgcg_*` (17): animasi H-scene R18
  - `character_*` (17): battle mecha
  - `monster_*` (57): enemy & boss
  - `wingman_*` (40): drone/wingman
  - `uianimation_*` (5) + `common_*` (2)
- **Metadata & Thumbnail:**
  - `assets_gamemain_datatables.bundle` (`I2Languages` 3.920 term EN + CSV `CharacterSkin`, `FigureAsset`, `MonsterDescription`, `WingmanUnit`).
  - `HeadPortraitSprites` (26 potret) & `FriendShipSpine` (17 preview H-scene) → `public/thumbs/codenexia/*.webp` + `_manifest.json`.

## Pemakaian
```bash
/srv/venv-spine/bin/python tools/codenexia/update.py --self-check
/srv/venv-spine/bin/python tools/codenexia/update.py --check
/srv/venv-spine/bin/python tools/codenexia/update.py --apply --workers 8
```
