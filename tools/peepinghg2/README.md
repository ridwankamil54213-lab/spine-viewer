# Peeping Office Worker / PeepingHG2 (`ver1.20`)

Ekstraktor aset offline dari build Windows Unity `6000.2.7f2` Mono (Horny Doge, `PeepingHG2`). Tidak ada updater live CDN karena game didistribusikan sebagai arsip offline.

## Sumber & Struktur Aset

- **Bundle**: `PeepingHG2_Data/StreamingAssets/aa/StandaloneWindows64/*.bundle` (tanpa enkripsi).
- **Spine 4.2.36** (`assets/peepinghg2/<folder>/`): **78** model unik —
  61 CG/HCG prefab, 15 portrait karakter prefab (`Itsuki _Portrait` dinormalisasi ke `Itsuki_Portrait`), `Player_Portrait`, dan `CG_KeyVisual`.
  - Lima aset duplikat/low-res/test sengaja dilewati: `CG_Rin_Shower` LowRes (512×512), `Iori_Portrait` (4.2.35 duplikat) & `Rin_Portrait` duplikat di `scenes_generic_scenes_all`, serta `CG_Iori_RescuePt1` duplikat & `Shiotsuki_HCG04` (test JSON 4.2.33) di `0986684abb`.
- **Video MP4** (`assets/peepinghg2-video/*.mp4`): **7** `VideoClip` (1 `V6` ventilasi gereja + 6 rekaman Rin/kucing).
- **Metadata**: `data/peepinghg2-names.json`, `data/peepinghg2-family.json` (9 family karakter), `data/peepinghg2-video-names.json`.
- **Thumbnail**: 160×160 WebP di `public/thumbs/peepinghg2/` (55 tekstur `*_4K` dari `scenes_generic_scenes_all`), `public/thumbs/peepinghg2-video/` (7 frame video via `ffmpeg`), dan ikon 256×256 di `public/thumbs/_game/peepinghg2{,-video}.png` (diambil dari Steam `clienticon` resmi AppID `3651540`).

## PMA (Premultiplied Alpha)

Atlas model utama tidak memiliki baris `pma:`, sementara material prefab memakai `SkeletonGraphicDefault-Straight` (`_StraightAlphaInput: 1.0`) dan tekstur BC7 memiliki nilai RGB non-nol pada piksel transparan. Kategori `peepinghg2` dikonfigurasi dengan `pmaDefault: "upload"` agar renderer Spine 4.2 (`spine-pixi-v7-42`) mengunggah tekstur dengan `ALPHA_MODES.UNPACK`.

## Penggunaan

```bash
/srv/venv-spine/bin/python tools/peepinghg2/extract.py \
  --source "/root/work/peepinghg2/extracted/[Kimochi] PeepingHG2 ver1.20"
node tools/check-peepinghg2.cjs
```
