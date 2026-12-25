# Ash Arms (`com.cydonia.asharmdolls`)

Pembaru live CDN langsung dari server resmi JP Cydonia (tanpa Redroid / tanpa APK):

1. `POST http://gl.prod.asharms.com:7055/AsharmsLogin/getRouteVersion`
   (fallback `http://47.74.10.0:7055/AsharmsLogin/getRouteVersion`)
   - Body form: `data=<HEX_UPPER>`
   - Enkripsi: DES-CBC + PKCS7 (`key = b"HgKeAEzJ"`, `iv = b"Areyoumy"`), plaintext `version=1.0.26&channelid=999`.
   - Respons JSON berisi `resourceurl` (`https://jp.asharms.com/prod/`) dan `MD5` (`<android_md5>,<ios_md5>`).
2. `GET {resourceurl}android/DownLoadList.txt.{android_md5}`
   - Format `#`-separated: `name,rel_path,md5,size`.
   - Semua aset diunduh dari `{resourceurl}android/{rel_path}.{md5}` (suffix `.{md5}` wajib; tanpa suffix server mengembalikan HTTP 424).
3. Config JSON (`base64(gzip(utf-8-sig))`):
   `CharacterSet`, `ArmsSet`, `ArmsDataDetail`, `ItemSet` (`itemskins`, `itemSkinPlaces`), `EnemyDataSet`, `ArmBundleInfo`, `EnemyBundleInfo`.

## Root Aset

- `assets/asharms-l2d/<bundle>/`: Live2D Cubism 4 dari bundle `l2d_*` (`*.moc3`, `texture_*.png`, `motions/*.motion3.json` hasil konversi Unity `AnimationClip`).
- `assets/asharms/<stem>/`: Spine 3.7 JSON PMA dari bundle `dolls*`, `sd_dol*`, `sd_arp*`, `enemy*` (`*.json`, `*.atlas`, `*.png`). Bundle `room_spine` dilewati karena hanya backup lama dari 14 doll yang sudah ada di `sd_dol*`.
- Thumbnail potret 160×160 WebP diekstrak dari tekstur `ARM*_{Normal,Battle,Get}` dan `EMY*_{Card,avatar}` ke `public/thumbs/{asharms,asharms-l2d}/_manifest.json`.

## Penggunaan

```bash
/srv/venv-spine/bin/python tools/asharms/update.py --self-check
/srv/venv-spine/bin/python tools/asharms/update.py --check
/srv/venv-spine/bin/python tools/asharms/update.py --apply --workers 8
```
