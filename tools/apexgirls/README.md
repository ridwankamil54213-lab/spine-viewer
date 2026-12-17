# Apex Girls (热战少女)

Paket: `com.neorigin.apexgirls`, v4.3.157 (Google Play / APKPure XAPK).
Aset ada di `split_install_time_asset_pack.apk` (Play Asset Delivery), bukan di APK utama.

## Ekstraksi

```bash
# 1. unduh XAPK (mis. lewat APKPure), lalu ambil install_time_asset_pack.apk darinya
python3 -c "import zipfile; z=zipfile.ZipFile('apexgirls.xapk'); open('install_time_asset_pack.apk','wb').write(z.read('install_time_asset_pack.apk'))"

# 2. ekstrak 205 rig hero
/srv/venv-spine/bin/python tools/apexgirls/extract-apexgirls.py \
    --apk install_time_asset_pack.apk \
    --out /srv/spine-assets/apexgirls
```

Struktur per karakter di dalam pack:
`assets/assetbundle/rawassets/spine/hero/<id>/{<id>.skel, <id>.atlas, <id>}`.
Dua pertama adalah bundle UnityFS berisi TextAsset; yang terakhir bundle Texture2D
(halaman atlas 4096²). Script memakai UnityPy untuk membaca ketiganya.

## Kenapa dikonversi

Skeleton aslinya **Spine 3.6.52 binary**. Viewer tidak punya loader 3.6 (hanya
3.8/4.x + legacy 2.1), jadi tiap skeleton dikonversi ke **Spine 3.8 JSON** dengan
[spine-converter](https://github.com/MindsMaster/spine-converter) v1.1.0
(biner Linux ada di `/opt/spine-converter/`). Flag `--atlas` wajib: 3.6 menyimpan
UV mesh di atlas, bukan di skeleton. Konverter kadang keluar kode 3 (*written with
losses*) untuk IK yang berada tepat di origin — pose 3.8 hanya memutar parent;
script menganggap itu masih sukses.

Hasil: `assets/apexgirls/<id>/<id>.{json,atlas,png}` — 205 model dasar.

## Live HotUpdate Auto-Updater (`update.py`)

Pembaru daring di `tools/apexgirls/update.py` mengambil patch resmi langsung
dari API & COS CDN Neorigin (`jp-web.neorigin.com/hotupdate/version` +
`cosnewfmjp.mujoy.sg/res/android/zips/<ver>.zip`) memakai **HTTP Range** dengan
header `User-Agent: UnityPlayer/2022.3.62f2` — hanya mengunduh Central
Directory dan berkas `spine/hero/*`, tabel terenkripsi, dan potret yang
berubah saja, lalu mendekripsi `Static/hero.json`, `Static/hero_skin.json`,
dan `Lang/English/lang.json` (prefix `\xbf\xbb\xef` + DES-ECB kunci `zenggege`)
untuk menghasilkan:

- `data/apexgirls-names.json` (nama resmi EN + label kostum),
- `data/apexgirls-family.json` (pengelompokan varian karakter),
- `public/thumbs/apexgirls/` (`_manifest.json` dari potret `heronewcard` / `head`).

```bash
/srv/venv-spine/bin/python tools/apexgirls/update.py --self-check
/srv/venv-spine/bin/python tools/apexgirls/update.py --check
/srv/venv-spine/bin/python tools/apexgirls/update.py --apply --workers 12
```
