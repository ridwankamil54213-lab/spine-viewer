# Counter:Side (`counterside` + `counterside-chibi`)

Pembaru dan ekstraktor aset Spine `3.7.93` untuk **Counter:Side** dari arsip [`myrhhcaiah/counterside_reader`](https://github.com/myrhhcaiah/counterside_reader) (`main`).

## Pembagian Root
- **`assets/counterside/`**: ilustrasi standing + varian skin (`ab_unit_illust_*`), animasi skill cut-in (`ab_fx_skill_*`), UI (`ab_ui_nkm_*`), dan login screen (`ab_login_screen_*`).
- **`assets/counterside-chibi/`**: unit combat SD/chibi (`ab_unit_game_*`, `ui_cutscen_sd_*`).

## Catatan Teknis
- Clone parsial (`--filter=blob:none`) + sparse-checkout non-cone di `/srv/spine-assets/counterside/repo` hanya menarik folder `story_l2d/`, `login_screen/`, dan `dist/index.html` (melewati ribuan chunk story JS, audio, dan APK).
- JSON dump Unity Sprite (`*_S.json`, `*_BG.json`, `*_EMISSIVE.json` dengan `m_AtlasRD`) disaring keluar supaya tidak mengganggu pairing skeleton Spine.
- Nama EN resmi dan family varian diekstrak dari `dist/assets/index-*.js` (`m_PrefabStr` -> `m_CharStr_ENG`) ke `data/counterside*-{names,family}.json`.

## Pemakaian
```bash
/srv/venv-spine/bin/python tools/counterside/update.py --self-check
/srv/venv-spine/bin/python tools/counterside/update.py --check
/srv/venv-spine/bin/python tools/counterside/update.py --apply
```
