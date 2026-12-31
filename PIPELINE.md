# PIPELINE.md

Asset pipeline that turns the Sportrix Drive archive (nested event zips +
loose flyers) into CDN-ready folders under `kompetisi/`.

## What it produces

```
kompetisi/id-<event_id>-<slug>/
  banner.jpeg            <- flyer / poster (or loose flyer image)
  photo-1.jpeg .. photo-6.jpeg   <- 6 random documentation photos
```

- `slug` = `slugify(event.nama)` from the live API (`https://speedzone.id/api/kompetisi`),
  identical to `sportrix/src/lib/slugify.ts`. Verified against existing folders.
- **Flyer/banner** = file whose name contains `flyer`/`flayer`/`banner`/`poster`,
  or any `.png` inside an event zip, or a configured loose `image` source.
  A configured loose image always wins over an embedded zip flyer.
- **Documentation photos** = `.jpg/.jpeg` files that are not flyers. 6 are picked
  **randomly** using a `random.Random(event_id)` seed so re-runs are reproducible.
  Each event folder therefore gets 6 photos, even if the zip holds more (id 19
  alone has 52).
- Videos (`.mp4`, ...) inside zips are skipped and only counted in the log.
- Everything is re-encoded with Pillow from `.venv`: max side 1600px, JPEG q82,
  progressive + optimize, alpha flattened on white, EXIF stripped, `banner.jpeg`
  / `photo-N.jpeg` naming. Raw 10-18 MB camera files become ~200-400 KB.
- Manifests (`manifest.json`, `manifest.cdn.json`) are rebuilt at the end of a run.

## Files

| File | Purpose |
| --- | --- |
| `pipeline.json` | Source mapping: Drive item name -> sportrix `event_id` + kind (`zip` / `image`), tuning knobs |
| `cdn_pipeline.py` | The pipeline (`run`, `status`, `clean`, `drive`) |
| `_tmp/` | Working dir (gitignored): `zips/`, `extracted/`, `loose/`, `events_api.json` |
| `drive/` | Source library (gitignored, ~1.6 GB): every event's flyer + ALL photos + videos, organised per event |

Nested zip numbering in Drive **does not match** sportrix event ids
(e.g. `7. Tirta Benteng...zip` -> event id 8, `21. Sportrix...zip` -> id 19),
so the mapping is explicit in `pipeline.json`.

## Prerequisites

```powershell
# once, if .venv is missing
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```

## Workflow

1. Download the Drive folder ("Web Sportrix") as a zip from Drive UI.
2. See coverage:

```powershell
.\.venv\Scripts\python cdn_pipeline.py status
```

3. Preview a run (extracts to `_tmp/`, does not touch `kompetisi/`):

```powershell
.\.venv\Scripts\python cdn_pipeline.py run --archive "C:\Users\<you>\Downloads\drive-download-....zip" --dry-run
```

4. Run it for real (installs folders, compresses, rebuilds both manifests):

```powershell
.\.venv\Scripts\python cdn_pipeline.py run --archive "C:\Users\<you>\Downloads\drive-download-....zip"
```

5. Review, commit, push, and purge jsDelivr for changed files:

```powershell
git status --short
git add .
git commit -m "update kompetisi assets"
git push

# jsDelivr caches aggressively; purge the paths you changed
curl.exe "https://purge.jsdelivr.net/gh/aryareswara/sportrix-cdn@main/kompetisi/id-19-sportrix-funswimming-competition-2025/banner.jpeg"
```

## Source library (`drive/`)

`drive/` is the organised, local copy of everything that came out of the Drive
archive (plus `kompetisi/`-seeded assets for events the archive did not cover).
It is gitignored (~1 GB, not part of the repo) and rebuilt with:

```powershell
.\.venv\Scripts\python cdn_pipeline.py drive --archive "C:\Users\<you>\Downloads\drive-download-....zip"
```

Naming: `<id> <event name>` — sportrix event id first, slug with `-` replaced by
spaces, all lowercase. The CDN side (`kompetisi/`) keeps `id-<id>-<slug>`.

```
drive/
  8 tirta benteng fun swimming competition ft area/
    banner.png            <- canonical flyer (loose flyer source wins over zip flyer)
    photos/               <- ALL documentation photos from the zip, originals untouched
      IMG20240601071019.jpg ...   (12)
  12 tirta benteng swimming competition series 2/   banner.png + photos/ (13)
  19 sportrix funswimming competition 2025/
    banner.png + photos/ (52) + videos/ (13 mp4, 583 MB)
  21 shero fun swimming competition 2025/           banner.png + photos/ (39)
  22 yss fun swim competition 2026/                 banner.png + photos/ (24)
  3 area speed challenge 2025/ ... 18 pamulang sport centre fun swimming 2025/
    banner.jpeg + photos/photo-1..6.jpeg            (seeded from kompetisi, compressed)
  26 vireta swimming festival 2026/ ... 40 area fun swimming competition 2026/
    banner.png|jpeg only                            (flyer-only events)
  _unassigned/            <- archive items with no event mapping (2.png, 3.png)
```

Only 5 event zips were in the downloaded Drive archive (numbered 7, 16, 21, 22, 23):
12 + 13 + 52 + 39 + 24 = **140 originals**, all present under `photos/`. The archive's
13 `.mp4` videos (all inside `21. Sportrix...zip`, 583 MB) are extracted to
`19 sportrix funswimming competition 2025/videos/`; `run` never copies videos to
`kompetisi/`. The rest of the numbered series (other zip numbers) was never in
this archive. Adding/curating assets is straightforward: drop photos into
`photos/`, then rerun `run` (selection + compression only happen on the way to
`kompetisi/`). Staging files in `_tmp/` are removed after building `drive/`
unless `--keep-tmp` is passed.

Events that had **no source in the Drive archive** (ids 3-7, 9-11, 17, 18) are
seeded from `kompetisi/` instead: `banner.jpeg` + `photos/photo-1..6.jpeg`
(compressed selection only — the originals were never in the archive). Events
that do come from the archive keep their full-resolution originals only, so
`drive/` holds all 24 CDN events / 200 photos + 13 videos (~1.6 GB) without duplicates.

## Useful options

| Option | Effect |
| --- | --- |
| `--only <key|id>,...` | Process only matching source keys or event ids, e.g. `--only 19,shero-2025` |
| `--seed <int>` | Override the photo-pick seed (default = event id) |
| `--seed random` | Truly random pick (non-reproducible) |
| `--dry-run` | Print the plan only |
| `--no-manifest` | Skip manifest regeneration |
| `cdn_pipeline.py clean` | Delete `_tmp/` (~2.3 GB of extracted originals) |
| `cdn_pipeline.py drive --archive ...` | Rebuild the `drive/` source library (banner + all originals per event) |
| `cdn_pipeline.py compress [--dry-run]` | Re-encode any `kompetisi/` jpeg over `max_side`, over `compress_if_over_kb` KB, or carrying EXIF (in place) |

## Compressing existing assets

Over time `kompetisi/` accumulated full-resolution camera originals (up to
5472px). `compress` scans every `banner.jpeg` / `photo-N.jpeg`, and only
touches files that exceed `banner_max_side` / `photo_max_side`, are larger than
`compress_if_over_kb` (600 KB), or still have EXIF. They are re-encoded in
place with the same settings as `run` (q82, progressive, EXIF stripped) and the
manifests are rebuilt. `drive/` is never touched.

```powershell
.\.venv\Scripts\python cdn_pipeline.py compress --dry-run
.\.venv\Scripts\python cdn_pipeline.py compress
```
| `cdn_pipeline.py status` | API events vs. CDN coverage vs. configured sources |

Pinning exact photos/banner for an event: add to that source in `pipeline.json`:

```json
{ "key": "sportrix-fun-swimming-2025", "kind": "zip", "item": "21. ... .zip", "event_id": 19,
  "photo_files": ["IMG20251122102825.jpg", "..."], "banner_file": "flyer Sportrix-5.png" }
```

## Adding a new event

1. Upload its zip/flyer to Drive, add an entry to `sources` in `pipeline.json`
   (`kind: "zip"` or `"image"`, `item` = exact file name as shown in Drive,
   `event_id` = sportrix API id).
2. `status` -> confirms the slug/folder it will write.
3. `run --archive ... --only <key>` -> verify -> manifest + push.

## Behaviour notes

- Existing folders are matched by `id-<event_id>-*`. If the API name produces a
  different slug than the existing folder, the run aborts instead of creating a
  duplicate (`id-12` and `id-19` slugs match).
- For events with a zip source, old `photo-N.jpeg` beyond the chosen count are
  removed so the folder always has exactly the manifest's 6 photos.
- Events with only a flyer source (`kind: "image"`) get a `banner.jpeg` and their
  existing photos are left untouched.
- Archive items not referenced by `pipeline.json` are listed at the end of a run
  (`2.png` and `3.png` at the time of writing are Banten Finswimming info/training
  posters, not mapped to separate API events).
- Legacy pre-pipeline assets (events 3-11, 17, 18) were partly full-resolution
  (43 files, 146.8 MB). They were compressed in place with `compress`, bringing
  `kompetisi/` from 167.7 MB to 33.9 MB; all 114 jpegs are now <=1600px,
  <=600 KB, and EXIF-free. `drive/` still holds the untouched originals.
