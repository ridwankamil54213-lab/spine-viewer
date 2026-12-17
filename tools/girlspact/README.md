# Girls Pact: Connect (`com.dragon.gp.solaplay`)

Pembaru live CDN langsung dari server resmi Solaplay / Ourpalm (tanpa Redroid / tanpa APK):

1. `GET https://login-2000021250.gamesbean.net/version?bundleId=com.dragon.gp.solaplay&version=1.1.43&platform=Android` -> URL CDN (`cdns2022` + `/Android`).
2. `PatchManifest.bytes` & startup bundle `Assets/Manifest.asset` -> Base64 + AES-128-CBC (`longnvhqfylongnv` / `2017111420230317`).
3. Bundle `.unity3d` memakai prefix palsu 14–15 byte sebelum header `UnityFS\0`.
4. Config Lua (`CfgCard.lua`, `CfgModel.lua`, `CfgLanguageData_eg.lua`) memakai AES-128-CBC + XOR path `Lua/Code/Config/<nama>.lua`.

## Root Aset

- `assets/girlspact-l2d/<id>/`: Live2D Cubism 4 (`*.moc3`, `*.png`, `motions/*.motion3.json` dikonversi dari Unity `AnimationClip`).
- `assets/girlspact/<id>/`: Spine 3.8.99 (`*.skel`, `*.atlas`, `*.png`, `pmaDefault: true`).
- Thumbnail potret dari `PhotoHalf` (fallback `PhotoLarge`), crop atas 160×160 WebP ke `public/thumbs/{girlspact,girlspact-l2d}/_manifest.json`.

## Penggunaan

```bash
/srv/venv-spine/bin/python tools/girlspact/update.py --self-check
/srv/venv-spine/bin/python tools/girlspact/update.py --check
/srv/venv-spine/bin/python tools/girlspact/update.py --apply --workers 12
```
