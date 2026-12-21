# Reverse: 1999 (Reverse1999)

Updater library untuk **Reverse: 1999** (Bluepoch) — dua root aset dari satu
sumber: repo dump GitHub komunitas
[`myssal/Reverse-1999-CN-Asset`](https://github.com/myssal/Reverse-1999-CN-Asset).

| Root | Isi | Jumlah |
|---|---|---|
| `assets/reverse1999/` | Spine battle 4.2.36 (`_fight`, `_room`, `_ui`, `_special`) | 1.435 folder / 3.528 model |
| `assets/reverse1999-l2d/` | Live2D Cubism 4 arcanist (`moc3` + motions + expressions) | 370 model |

## Cara pakai

```bash
/srv/venv-spine/bin/python tools/reverse1999/update.py --check
/srv/venv-spine/bin/python tools/reverse1999/update.py --apply [--only spine|l2d|all]
                                                        [--limit N] [--force]
                                                        [--workers 8]
                                                        [--skip-thumbs] [--skip-meta]
```

- `--check`: `git ls-remote` HEAD + `git fetch --depth 1` (tanpa blob) lalu
  hitung target dari `git ls-tree` → JSON `{ok, game, version, changed,
  expected, have, missing, new}`. Kalau commit belum berubah cukup cek disk.
- `--apply`: sparse-checkout partial clone (`git clone --filter=blob:none
  --sparse`) hanya untuk `roles/`, `live2d/roles/`, `mappings/`,
  `singlebg/headicon_middle/`, `singlebg/headicon_monster/` (±5,7 GB; repo
  aslinya ±20 GB), lalu salin ke `assets/` dengan swap direktori atomik.
  Tiap target menyimpan `sig` (hash nama+ukuran file sumber) di
  `data/reverse1999-state.json` sehingga apply berikutnya cuma menyentuh yang
  berubah.

## Yang dinormalisasi saat ekstraksi

- **Atlas sisa:** dump menyimpan atlas lama (mis. `300301_hujisheng_room.atlas`)
  yang regionnya tidak cocok dengan skeleton mana pun. Yang disalin cuma satu
  atlas per folder: stem = core stem skeleton (`_fight/_room/_ui/_special`
  dibuang), fallback stem awalan salah satu skeleton. Server mem-pair skel ke
  atlas pertama kalau stem-nya beda, jadi cuma atlas ini yang aman.
- **Campur versi Spine:** ±251 folder mencampur `_room/_ui` 3.8.95 dengan
  `_fight` 4.2.36, padahal atlasnya format 4.2 (`bounds:`). Filter ke versi
  mayoritas folder (baca 64 byte pertama `.skel`); folder yang mayoritasnya
  bukan `4.` dilewati (23 folder).
- **Skeleton milik model lain:** `311302_alf_fight.skel` di folder
  `v3a1_311303_alf` dibuang dengan mencocokkan 6 digit id di nama file dengan
  id folder.
- **Live2D:** tekstur diratakan ke root sebagai `texture_NN.png` (hanya yang
  dirujuk `model3.json`; `_bloom.png` bukan tekstur Cubism), `motions/` +
  `expressions/` disalin apa adanya. `model3.json`/`.cdi3.json` tidak disalin.

## Metadata

- `data/reverse1999-names.json` — key leaf folder → `{name, character, skin,
  variants}`; `variants` memetakan stem → label (`Battle`/`Dorm`/`UI`/`Special`)
  sehingga server menamai model `#stem` jadi `<nama> · <label>`.
- `data/reverse1999-family.json` — satu kartu per arcanist (semua skin ×
  varian) / monster; 822 family.
- `data/reverse1999-l2d-names.json` + `data/reverse1999-l2d-family.json` — per
  arcanist, member = skin (`Lilya — The Barents Witch`, dst); 101 family.
- Nama berasal dari `mappings/ArcanistMap.json` (nama EN + nama skin EN) dan
  `mappings/GeneralMap.json` (monster); folder tanpa mapping memakai nama
  folder yang dirapikan.
- Thumbnail WebP 160×160 dari `singlebg/headicon_middle/<id>.png` (arcanist)
  atau `singlebg/headicon_monster/<id>.png` (monster) → `public/thumbs/reverse1999{,-l2d}/`
  + `_manifest.json`. 146 folder tanpa ikon (fallback inisial di UI).

## Regresi

```bash
node tools/check-reverse1999.cjs   # aset, nama, family, thumb, updater, API, render browser
```

Ikon game: `public/thumbs/_game/reverse1999.png` & `reverse1999-l2d.png`
(dari `res/mipmap-xxxhdpi-v4/app_icon.png` APK `com.bluepoch.m.en.reverse1999`
v4.0.0).
