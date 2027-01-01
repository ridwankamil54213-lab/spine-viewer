#!/usr/bin/env python3
"""Download CrossCore interaction voices (4,123), 7 full ASMRs (14 tracks), and CV voices (6,308)."""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

R2 = "https://pub-3be583976a374ca9aacd740e9d14ad96.r2.dev"
CC_ASSETS = "https://assets-crosscore.arthub.skin/crosscore/"
GH_AUDIO_LOGIC = "https://raw.githubusercontent.com/Talors1225/arthub-viewer-web/main/crosscore/audio-logic.json"

OUT_ROOT = Path("/root/spine-viewer/assets/crosscore-audio")
ANALYSIS_DIR = Path("/srv/spine-assets/crosscore/analysis")
UA = "Mozilla/5.0"


def fetch_bytes(url: str, timeout: int = 60, retries: int = 4) -> bytes:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            wait = 2.0 * (i + 1) if "429" in str(e) else 0.7 * (i + 1)
            time.sleep(wait)
    raise RuntimeError(f"GET {url} failed: {last}")


def save_audio(raw: bytes, dst: Path) -> int:
    if raw[:4] == b"OggS":
        out = raw
    elif raw[:4] == b"RIFF":
        p = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", "48k", "-f", "ogg", "pipe:1"],
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if p.returncode != 0 or not p.stdout:
            raise RuntimeError(f"ffmpeg failed for {dst.name}: {p.stderr.decode('utf-8', 'ignore')[:200]}")
        out = p.stdout
    else:
        # Fallback: save raw bytes if it's already valid audio container
        out = raw
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp")
    tmp.write_bytes(out)
    tmp.rename(dst)
    return len(out)


def dl_job(url: str, dst: Path, timeout: int = 60) -> tuple[str, str, int]:
    if dst.is_file() and dst.stat().st_size > 100:
        return dst.name, "skip", dst.stat().st_size
    raw = fetch_bytes(url, timeout=timeout, retries=4)
    sz = save_audio(raw, dst)
    return dst.name, "ok", sz


def quote_url_path(path: str) -> str:
    return urllib.parse.quote(urllib.parse.unquote(path), safe="/:")


def main() -> int:
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    OUT_ROOT.mkdir(parents=True, exist_ok=True)

    print("Fetching catalog.json and audio-logic.json...", flush=True)
    cat_raw = fetch_bytes(f"{R2}/crosscore-interaction/catalog/catalog.json", timeout=60)
    (ANALYSIS_DIR / "catalog.json").write_bytes(cat_raw)
    catalog = json.loads(cat_raw.decode("utf-8"))

    al_raw = fetch_bytes(GH_AUDIO_LOGIC, timeout=60)
    (ANALYSIS_DIR / "audio-logic.json").write_bytes(al_raw)
    audio_logic = json.loads(al_raw.decode("utf-8"))

    cues = catalog.get("cues") or {}
    clips = audio_logic.get("clips") or {}

    jobs: list[tuple[str, str, Path, int]] = []  # (bucket, url, dst, timeout)

    # 1. Interactive voice cues
    for cid, c in cues.items():
        p = c.get("path")
        if not p:
            continue
        url = R2 + quote_url_path(p)
        if str(cid).startswith("asmr_"):
            dst = OUT_ROOT / "asmr" / f"{cid}.ogg"
            jobs.append(("asmr", url, dst, 180))
        else:
            dst = OUT_ROOT / "voices" / f"{cid}.ogg"
            jobs.append(("voices", url, dst, 25))

    # 2. Character CV voices from audio-logic.json
    for ck, cv in clips.items():
        rel = cv.get("url")
        if not rel:
            continue
        if rel.startswith("/crosscore-interaction/") or rel.startswith(("audio/updates-20261218/", "audio/updates-20261222-asmr/")):
            # Already downloaded into voices/ or unpublished upstream (404 on R2)
            continue
        if rel.startswith("/crosscore/"):
            url = "https://assets-crosscore.arthub.skin" + quote_url_path(rel)
            stem = Path(rel).stem
            dst = OUT_ROOT / "voices" / f"{stem}.ogg"
            jobs.append(("voices", url, dst, 25))
            continue
        sub = rel[len("audio/"):] if rel.startswith("audio/") else rel
        sub_ogg = sub.rsplit(".", 1)[0] + ".ogg"
        url = CC_ASSETS + quote_url_path(rel)
        dst = OUT_ROOT / sub_ogg
        jobs.append(("cv", url, dst, 25))

    # Deduplicate by dst
    seen = set()
    uniq_jobs = []
    for bucket, url, dst, to in jobs:
        if dst not in seen:
            seen.add(dst)
            uniq_jobs.append((bucket, url, dst, to))

    counts_plan = Counter(b for b, *_ in uniq_jobs)
    print(f"Total audio jobs: {len(uniq_jobs)} -> {dict(counts_plan)}", flush=True)

    t0 = time.time()
    stats = {b: Counter() for b in ("voices", "asmr", "cv")}
    tot_bytes = Counter()
    fails = []

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(dl_job, url, dst, to): (bucket, url, dst) for bucket, url, dst, to in uniq_jobs}
        done = 0
        for fut in as_completed(futs):
            done += 1
            bucket, url, dst = futs[fut]
            try:
                _, st, sz = fut.result()
                stats[bucket][st] += 1
                tot_bytes[bucket] += sz
            except Exception as e:
                stats[bucket]["fail"] += 1
                fails.append({"bucket": bucket, "url": url, "dst": str(dst), "error": str(e)})
                if len(fails) <= 15:
                    print(f"  [FAIL] {bucket} {dst.name}: {e}", flush=True)
            if done % 1000 == 0 or done == len(uniq_jobs):
                mb = sum(tot_bytes.values()) / 1048576
                print(f"  [{done}/{len(uniq_jobs)}] elapsed={time.time()-t0:.1f}s total={mb:.1f}MB fails={len(fails)}", flush=True)

    # Retry failed jobs once
    if fails:
        print(f"Retrying {len(fails)} failed clips...", flush=True)
        still_fails = []
        for f in fails:
            try:
                _, st, sz = dl_job(f["url"], Path(f["dst"]), timeout=90)
                stats[f["bucket"]][st] += 1
                stats[f["bucket"]]["fail"] -= 1
                tot_bytes[f["bucket"]] += sz
            except Exception as e:
                f["error"] = str(e)
                still_fails.append(f)
        fails = still_fails

    summary = {
        "updated_at": int(time.time()),
        "total_jobs": len(uniq_jobs),
        "stats": {b: dict(c) for b, c in stats.items()},
        "bytes": dict(tot_bytes),
        "total_bytes": sum(tot_bytes.values()),
        "fail_count": len(fails),
        "fails_sample": fails[:20],
        "seconds": round(time.time() - t0, 1),
    }
    (ANALYSIS_DIR / "audio_manifest.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\nDONE in {summary['seconds']}s | total={summary['total_bytes']/1048576:.1f}MB | fails={len(fails)}", flush=True)
    print("Stats:", json.dumps(summary["stats"]), flush=True)
    fail_rate = len(fails) / max(1, len(uniq_jobs))
    if fail_rate > 0.02:
        print(f"ERROR: fail rate too high ({fail_rate:.2%})", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
