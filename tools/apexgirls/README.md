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

Hasil: `assets/apexgirls/<id>/<id>.{json,atlas,png}` — 205 model.

## Yang belum ada

Tabel `assets/Static/*.json` dienkripsi, jadi nama karakter belum dipetakan;
sidebar memakai id (`hero_099`). Rig efek/UI/battle tidak diekstrak.
