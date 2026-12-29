# King of Kinks (`king-of-kinks`)

Updater live CDN publik (tanpa login / tanpa Redroid) untuk **King of Kinks** menggunakan manifest Nutaku dan companion Steam:

1. `GET https://ntk-zone-api.kokmm.net/api/system/assets?device_type=androidodd` (CDN `d3by1dtp06zoz6.cloudfront.net`) — sumber utama Spine, CG, dan video `PetBG1130_*.mp4`.
2. `GET https://steam-zone1.kokmm.net/api/system/assets?device_type=pcodd` (CDN `d3b602qwcw0djp.cloudfront.net`) — pelengkap aset yang di Android tertanam di dalam APK.
3. `GET https://steam-zone1.kokmm.net/api/system/assets?device_type=pcsecret` — aset R18 (`AvgSpine` + `Pets` + 3 video `*_Play.mp4`), karena endpoint secret Nutaku mengosongkan URL.
4. `GET https://ntk-zone-api.kokmm.net/api/system/assets?device_type=android` — config metadata: `Localization.csv`, `GodSetting.zip`, dan `PetSkinSetting.zip`.

## Dekripsi

- **Bundle `euab`**: `off = max(8, sum(sha1(stem).hexdigest().lower().encode()) % 16)`, buang `off` byte awal → `UnityFS`.
- **Bundle `eeab`**: buang 8 byte header → tiap blok 16 byte di-permute memakai 4 mask nibble (`0x189E7AC52BF4063D`, `0x3C97EA058BF264D1`, `0xE86BA20491D5F7C3`, `0x569C8B73D01E2FA4`) → XOR dengan `sha1(stem)` ASCII huruf kecil → `UnityFS`.
- **Config ZIP** (`GodSetting.zip`, `PetSkinSetting.zip`): ZipCrypto password `Ky54RycjC7GnUzJK`, berisi file `msgpack`.

## Root Aset

- `assets/kingofkinks/<top>_<stem>/`: Spine `3.8.84` PMA (`Pets`, `petSignature`, `Gods`, `PetEventSpine`, `SexualDatingSpine`, `Secretary`, `MultiverseEventSpine`, `GSpirit`, `NewYearEventSpine`, `AvgSpine`).
- `assets/kingofkinks-r18/<top>_<stem>/`: Spine `3.8.84` PMA R18 (`AvgSpine`, `Pets`).
- `assets/kingofkinks-cg/<top>_<filename>`: Gambar CG / `PetImage` / `CommonBg` / `Secretary`.
- `assets/kingofkinks-video/<filename>`: Video MP4 (disajikan via `/kingofkinks-video`).

## Penggunaan

```bash
/srv/venv-spine/bin/python tools/kingofkinks/update.py --self-check
/srv/venv-spine/bin/python tools/kingofkinks/update.py --check
/srv/venv-spine/bin/python tools/kingofkinks/update.py --apply --workers 8
```
