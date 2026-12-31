#!/usr/bin/env python
r"""Sportrix CDN asset pipeline.

Turns an archived Google Drive folder (nested event zips + loose flyer
images) into CDN-ready event folders:

    kompetisi/id-<id>-<slug>/
        banner.jpeg
        photo-1.jpeg .. photo-6.jpeg

Rules (same conventions as GUIDE.md):
- banner.jpeg is the event flyer / poster / banner graphic.
- photo-N.jpeg are N randomly picked documentation photos (never flyers).
- Every output is re-encoded to a web-sized progressive JPEG (no EXIF).
- Folders are named id-<event_id>-<slug> where slug = slugify(API name).
- Manifests are regenerated at the end of a run (unless --no-manifest).

The Drive archive can be produced from the Drive folder UI (Download -> zip).
Nested zip numbering does NOT match the sportrix event id; the mapping lives
explicitly in pipeline.json.

Workflow:
    .\.venv\Scripts\python cdn_pipeline.py status
    .\.venv\Scripts\python cdn_pipeline.py run --archive "C:\path\download.zip" --dry-run
    .\.venv\Scripts\python cdn_pipeline.py run --archive "C:\path\download.zip"
    .\.venv\Scripts\python cdn_pipeline.py clean
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent
TMP_DIR = ROOT / "_tmp"
CONFIG_PATH = ROOT / "pipeline.json"
KOMPETISI_DIR = ROOT / "kompetisi"

IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv"}
FLYER_HINTS = ("flyer", "flayer", "banner", "poster")
JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}
PHOTO_RE = re.compile(r"^photo-(\d+)\.jpeg$", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def slugify(name: str) -> str:
    """Same rule as sportrix/src/lib/slugify.ts."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(f"Missing config: {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def fetch_events(api_url: str) -> dict[int, str]:
    """Return {event_id: name} from the public sportrix API (cached in _tmp)."""
    cache = TMP_DIR / "events_api.json"
    try:
        req = urllib.request.Request(
            api_url, headers={"User-Agent": "sportrix-cdn-pipeline/1.0"}
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        events = {int(e["id"]): str(e["nama"]) for e in payload}
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "events": {str(k): v for k, v in sorted(events.items())},
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return events
    except Exception as exc:  # noqa: BLE001
        if cache.exists():
            print(f"[warn] API fetch failed ({exc}); using cached event list {cache}")
            raw = json.loads(cache.read_text(encoding="utf-8"))["events"]
            return {int(k): str(v) for k, v in raw.items()}
        raise SystemExit(f"Could not fetch events from {api_url}: {exc}")


def group_sources(cfg: dict, only: str = "") -> dict[int, list[dict]]:
    tokens = {t.strip().lower() for t in only.split(",") if t.strip()}
    groups: dict[int, list[dict]] = {}
    for src in cfg["sources"]:
        key = str(src["key"]).lower()
        eid = int(src["event_id"])
        if tokens and key not in tokens and str(eid) not in tokens:
            continue
        groups.setdefault(eid, []).append(src)
    return groups


def find_event_dirs(event_id: int) -> list[Path]:
    if not KOMPETISI_DIR.exists():
        return []
    pat = re.compile(rf"^id-{event_id}-")
    return sorted(p for p in KOMPETISI_DIR.iterdir() if p.is_dir() and pat.match(p.name))


def is_junk(parts: list[str]) -> bool:
    if any(p == "__MACOSX" for p in parts):
        return True
    base = parts[-1]
    if base.startswith(".") or base.startswith("._"):
        return True
    return base.lower() in JUNK_NAMES


def looks_like_flyer(parts: list[str]) -> bool:
    rel = "/".join(parts).lower()
    if rel.endswith(".png"):
        return True
    return any(h in rel for h in FLYER_HINTS)


def lookup_by_name(items: list[Path], wanted: str) -> Path:
    wanted_base = Path(wanted.replace("\\", "/")).name.lower()
    for p in items:
        if p.name.lower() == wanted_base:
            return p
    raise SystemExit(f"File '{wanted}' not found among extracted images")


# --------------------------------------------------------------------------- #
# archive staging + extraction (all working files stay in _tmp/)
# --------------------------------------------------------------------------- #
def find_archive_item(outer: zipfile.ZipFile, item: str) -> zipfile.ZipInfo | None:
    wanted = item.replace("\\", "/").strip("/").lower()
    wanted_base = Path(wanted).name
    for info in outer.infolist():
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/").lstrip("./").strip("/")
        if name.lower() == wanted or Path(name).name.lower() == wanted_base:
            return info
    return None


def stage_item(outer: zipfile.ZipFile, info: zipfile.ZipInfo, dest: Path) -> Path:
    """Copy one archive member to _tmp, reusing an already-staged file."""
    if dest.exists() and dest.stat().st_size == info.file_size:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    with outer.open(info) as src, open(part, "wb") as out:
        shutil.copyfileobj(src, out, length=4 * 1024 * 1024)
    os.replace(part, dest)
    return dest


def extract_images_from_zip(zip_path: Path, out_dir: Path, include_videos: bool = False) -> dict:
    """Extract images (and optionally videos) from an event zip; classify flyers vs photos."""
    docs: list[Path] = []
    flyers: list[Path] = []
    videos: list[Path] = []
    skipped_videos = 0
    skipped_other = 0

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    used: set[str] = set()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            parts = [p for p in info.filename.replace("\\", "/").split("/") if p]
            if not parts or is_junk(parts):
                continue
            suffix = Path(parts[-1]).suffix.lower()
            is_video = suffix in VIDEO_EXTS
            if not is_video and suffix not in IMAGE_EXTS:
                skipped_other += 1
                continue
            if is_video and not include_videos:
                skipped_videos += 1
                continue

            name = parts[-1]
            stem, ext = Path(name).stem, Path(name).suffix
            candidate = name
            n = 1
            while candidate.lower() in used:
                candidate = f"{stem}-{n}{ext}"
                n += 1
            used.add(candidate.lower())

            dest = out_dir / candidate
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)

            if is_video:
                videos.append(dest)
            elif looks_like_flyer(parts):
                flyers.append(dest)
            else:
                docs.append(dest)

    return {
        "docs": sorted(docs, key=lambda p: p.name.lower()),
        "flyers": sorted(flyers, key=lambda p: p.name.lower()),
        "videos": sorted(videos, key=lambda p: p.name.lower()),
        "skipped_videos": skipped_videos,
        "other": skipped_other,
    }


# --------------------------------------------------------------------------- #
# image processing
# --------------------------------------------------------------------------- #
def process_image(src: Path, dst: Path, max_side: int, quality: int) -> tuple[int, int, int]:
    """Resize + re-encode to JPEG. Strips EXIF. Returns (w, h, bytes)."""
    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")

            w, h = im.size
            if max(w, h) > max_side:
                scale = max_side / max(w, h)
                im = im.resize(
                    (max(1, round(w * scale)), max(1, round(h * scale))),
                    Image.Resampling.LANCZOS,
                )

            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".part")
            im.save(tmp, format="JPEG", quality=quality, optimize=True, progressive=True)
            out_w, out_h = im.size
    except (UnidentifiedImageError, OSError) as exc:
        raise SystemExit(f"Could not process image {src}: {exc}") from exc

    os.replace(tmp, dst)
    return out_w, out_h, dst.stat().st_size


def pick_photos(pool: list[Path], count: int, seed: int | str,
                pinned: list[str] | None) -> list[Path]:
    """Pick the documentation photos for one event (deterministic by default)."""
    pool = sorted(pool, key=lambda p: p.name.lower())
    if pinned:
        by_name = {p.name.lower(): p for p in pool}
        chosen = []
        for nm in pinned:
            hit = by_name.get(Path(nm.replace("\\", "/")).name.lower())
            if hit is None:
                raise SystemExit(f"Pinned photo '{nm}' not available in docs pool")
            if hit not in chosen:
                chosen.append(hit)
        return chosen[:count]
    if not pool:
        return []
    k = min(count, len(pool))
    rng = random.SystemRandom() if seed == "random" else random.Random(seed)
    chosen = rng.sample(pool, k)
    return sorted(chosen, key=lambda p: p.name.lower())


# --------------------------------------------------------------------------- #
# manifests
# --------------------------------------------------------------------------- #
def rebuild_manifests(cdn_base: str) -> None:
    py = sys.executable
    script = str(ROOT / "build_manifest.py")
    subprocess.run(
        [py, script, "--source", "kompetisi", "--out", "manifest.json"],
        cwd=ROOT, check=True,
    )
    subprocess.run(
        [py, script, "--source", "kompetisi", "--out", "manifest.cdn.json",
         "--cdn-base", cdn_base],
        cwd=ROOT, check=True,
    )


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_compress(cfg: dict, args: argparse.Namespace) -> None:
    """Re-encode oversized / heavy / EXIF-carrying assets in kompetisi/ in place."""
    banner_side = int(cfg.get("banner_max_side", 1600))
    photo_side = int(cfg.get("photo_max_side", 1600))
    quality = int(cfg.get("jpeg_quality", 82))
    max_kb = int(cfg.get("compress_if_over_kb", 600))

    files: list[tuple[Path, int]] = []
    for d in sorted(KOMPETISI_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not d.is_dir():
            continue
        for f in sorted(d.iterdir()):
            if not f.is_file():
                continue
            if f.name.lower() == "banner.jpeg":
                files.append((f, banner_side))
            elif PHOTO_RE.match(f.name):
                files.append((f, photo_side))

    before_total = after_total = 0
    changed: list[tuple[Path, float, float]] = []
    dry = bool(getattr(args, "dry_run", False))

    for f, max_side in files:
        with Image.open(f) as im:
            w, h = im.size
            has_exif = len(im.getexif()) > 0
        size = f.stat().st_size
        kb = size / 1024
        before_total += size
        over = max(w, h) > max_side or kb > max_kb or has_exif
        rel = f.relative_to(ROOT)
        if not over:
            after_total += size
            continue
        if dry:
            print(f"   would compress {rel}: {w}x{h}, {kb:.0f} KB, exif={int(has_exif)}")
            after_total += size
            continue
        nw, nh, nb = process_image(f, f, max_side, quality)
        print(f"   {rel}: {w}x{h} {kb:.0f} KB -> {nw}x{nh} {nb / 1024:.0f} KB")
        changed.append((f, kb, nb / 1024))
        after_total += nb

    print(
        f"\nChecked {len(files)} files | changed {len(changed)} | "
        f"{before_total / 1048576:.1f} MB -> {after_total / 1048576:.1f} MB"
    )
    if changed and not args.no_manifest:
        print("Rebuilding manifests...")
        rebuild_manifests(cfg["cdn_base"])


def cmd_status(cfg: dict) -> None:
    events = fetch_events(cfg["api_url"])
    groups = group_sources(cfg)
    ids = sorted(set(events) | set(groups))

    print(f"{'id':>3}  {'banner':6} {'photos':6} {'source':34} slug")
    print("-" * 100)
    have_source = have_photos = 0
    for eid in ids:
        dirs = find_event_dirs(eid)
        banner = "no"
        photos = "-"
        if dirs:
            files = [f.name for f in dirs[0].iterdir() if f.is_file()]
            banner = "yes" if "banner.jpeg" in files else "NO"
            photos = str(sum(1 for f in files if PHOTO_RE.match(f)))
        keys = ",".join(s["key"] for s in groups.get(eid, [])) or "-"
        name = events.get(eid)
        slug = slugify(name) if name else "(not in API)"
        if dirs:
            slug = dirs[0].name
        if groups.get(eid):
            have_source += 1
        if dirs and photos not in ("-", "0"):
            have_photos += 1
        mark = " " if dirs else "!"
        print(f"{mark}{eid:>3}  {banner:6} {photos:>6}  {keys:34.34} {slug}")

    total = len(ids)
    print("-" * 100)
    print(f"API events: {len(events)} | in API: {total} | with configured source: {have_source} | with CDN photos: {have_photos}")
    print("! = no kompetisi/ folder yet")


def cmd_clean() -> None:
    if TMP_DIR.exists():
        shutil.rmtree(TMP_DIR)
        print(f"Removed {TMP_DIR}")
    else:
        print("Nothing to clean (no _tmp/)")


def cmd_run(cfg: dict, args: argparse.Namespace) -> None:
    cdn_base = cfg["cdn_base"]
    per_event = int(cfg.get("photos_per_event", 6))
    banner_max = int(cfg.get("banner_max_side", 1600))
    photo_max = int(cfg.get("photo_max_side", 1600))
    quality = int(cfg.get("jpeg_quality", 82))

    events = fetch_events(cfg["api_url"])
    groups = group_sources(cfg, args.only)
    if not groups:
        raise SystemExit("No sources matched --only")

    archive = args.archive.expanduser().resolve()
    if not archive.is_file():
        raise SystemExit(f"Archive not found: {archive}")

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    used_items: set[str] = set()
    summary: list[tuple[int, str, str, int, int]] = []  # id, folder, banner, photos, bytes

    with zipfile.ZipFile(archive) as outer:
        archive_names = [Path(i.filename.replace("\\", "/")).name for i in outer.infolist() if not i.is_dir()]

        for eid in sorted(groups):
            group = groups[eid]
            name = events.get(eid)
            if not name:
                raise SystemExit(f"[{eid}] not found in API event list; fix pipeline.json")
            slug = slugify(name)
            existing = find_event_dirs(eid)
            if len(existing) > 1:
                raise SystemExit(f"[{eid}] multiple folders exist: {[d.name for d in existing]}")
            dest = KOMPETISI_DIR / f"id-{eid}-{slug}"
            if existing and existing[0].name != dest.name:
                raise SystemExit(
                    f"[{eid}] existing folder {existing[0].name} != computed {dest.name}; "
                    f"API name is '{name}'"
                )

            print(f"\n== id {eid} - {re.sub(r'\\s+', ' ', name)}")
            print(f"   folder : kompetisi/{dest.name}")

            docs: list[Path] = []
            embedded_flyers: list[Path] = []
            explicit_banner: Path | None = None
            pinned: list[str] | None = None
            notes: list[str] = []

            for src in group:
                item = str(src["item"])
                info = find_archive_item(outer, item)
                if info is None:
                    raise SystemExit(f"[{eid}] '{item}' is not inside {archive.name}")
                used_items.add(Path(item).name.lower())
                kind = src.get("kind")

                if kind == "zip":
                    zip_path = stage_item(outer, info, TMP_DIR / "zips" / Path(item).name)
                    extracted = extract_images_from_zip(
                        zip_path, TMP_DIR / "extracted" / str(src["key"])
                    )
                    docs.extend(extracted["docs"])
                    embedded_flyers.extend(extracted["flyers"])
                    notes.append(
                        f"zip '{item}': {len(extracted['docs'])} docs, "
                        f"{len(extracted['flyers'])} flyer(s), "
                        f"skipped {extracted['skipped_videos']} video(s)"
                    )
                    if src.get("photo_files") and pinned is None:
                        pinned = list(src["photo_files"])
                    if src.get("banner_file"):
                        explicit_banner = lookup_by_name(
                            extracted["docs"] + extracted["flyers"], src["banner_file"]
                        )
                elif kind == "image":
                    img_path = stage_item(outer, info, TMP_DIR / "loose" / Path(item).name)
                    if explicit_banner is None:
                        explicit_banner = img_path
                else:
                    raise SystemExit(f"[{eid}] unknown source kind '{kind}' in pipeline.json")

            banner_src = explicit_banner or (embedded_flyers[0] if embedded_flyers else None)

            if args.seed == "random":
                seed: int | str = "random"
            elif args.seed is not None:
                seed = int(args.seed)
            else:
                seed = eid

            if pinned:
                try:
                    chosen = pick_photos(docs, per_event, seed, pinned)
                except SystemExit as exc:
                    raise SystemExit(f"[{eid}] {exc}") from exc
            else:
                chosen = pick_photos(docs, per_event, seed, None)

            # ---- report the plan ----
            for n in notes:
                print(f"   note   : {n}")
            if banner_src:
                print(f"   banner : {banner_src.name}")
            elif (dest / "banner.jpeg").exists():
                print("   banner : (no new flyer; existing banner.jpeg kept)")
            else:
                print("   banner : NONE AVAILABLE")
            if docs:
                how = "pinned" if pinned else f"random seed={seed}"
                print(f"   photos : {len(chosen)} of {len(docs)} picked ({how})")
                for p in chosen:
                    print(f"            - {p.name}")
            else:
                print("   photos : (no documentation zip for this event; photos untouched)")

            if args.dry_run:
                summary.append((eid, dest.name, banner_src.name if banner_src else "-", len(chosen), 0))
                continue

            # ---- install ----
            dest.mkdir(parents=True, exist_ok=True)

            banner_out = "kept existing"
            if banner_src is not None:
                w, h, b = process_image(banner_src, dest / "banner.jpeg", banner_max, quality)
                banner_out = f"{banner_src.name} -> banner.jpeg ({w}x{h}, {b // 1024} KB)"
            elif not (dest / "banner.jpeg").exists():
                warnings.append(f"[{eid}] {dest.name}: no banner available")

            photo_bytes = 0
            if docs:
                for old in sorted(dest.glob("photo-*.jpeg")):
                    m = PHOTO_RE.match(old.name)
                    if m and int(m.group(1)) > len(chosen):
                        old.unlink()
                        print(f"   removed stale {old.name}")
                for i, src_img in enumerate(chosen, start=1):
                    out = dest / f"photo-{i}.jpeg"
                    _, _, b = process_image(src_img, out, photo_max, quality)
                    photo_bytes += b
                print(
                    f"   wrote  : banner ({banner_out}) + {len(chosen)} photo(s) "
                    f"[{photo_bytes // 1024} KB total]"
                )
            else:
                if banner_src is not None:
                    print(f"   wrote  : banner ({banner_out})")

            summary.append(
                (eid, dest.name, banner_out, len(chosen) if docs else -1, photo_bytes)
            )

        # archive items nobody referenced (helps spot unmapped flyers)
        all_items: set[str] = set()
        for src in cfg["sources"]:
            all_items.add(Path(str(src["item"])).name.lower())
        unused = sorted({n for n in archive_names if n.lower() not in all_items})

    # ---- manifests + summary ----
    if not args.dry_run:
        if not args.no_manifest:
            print("\nRebuilding manifests...")
            rebuild_manifests(cdn_base)
        if unused:
            print("\nUnmapped archive items (not in pipeline.json):")
            for n in unused:
                print(f"   - {n}")

    print("\n===== SUMMARY" + (" (dry run)" if args.dry_run else "") + " =====")
    for eid, folder, banner, nphotos, nbytes in summary:
        if nphotos < 0:
            p = "photos untouched"
        else:
            p = f"{nphotos} photos" + (f", {nbytes // 1024} KB" if not args.dry_run else "")
        print(f"  id {eid:>2}  {folder:58} {p}")
    if warnings:
        print("\nWarnings:")
        for w in warnings:
            print(f"   ! {w}")


def drive_folder_name(event_id: int, slug: str) -> str:
    """Readable library folder name: `<id> <slug with spaces>`, e.g. `8 tirta benteng ...`."""
    return f"{event_id} {slug.replace('-', ' ')}".lower()


def sync_from_kompetisi(library: Path) -> None:
    """Add events that only exist in kompetisi/ (no Drive source archive) to the library."""
    if not KOMPETISI_DIR.exists():
        return
    for src in sorted(KOMPETISI_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not src.is_dir():
            continue
        m = re.match(r"^id-(\d+)-(.+)$", src.name)
        dest = library / (drive_folder_name(int(m.group(1)), m.group(2)) if m else src.name)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "videos").mkdir(exist_ok=True)
        photos_dest = dest / "photos"
        has_banner = dest.exists() and any(dest.glob("banner.*"))
        src_banner = src / "banner.jpeg"
        src_photos = sorted(src.glob("photo-*.jpeg"))
        copied: list[str] = []

        if src_banner.exists() and not has_banner:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_banner, dest / "banner.jpeg")
            copied.append("banner.jpeg")

        if src_photos:
            existing = (
                [p for p in photos_dest.iterdir() if p.is_file()]
                if photos_dest.exists() else []
            )
            # Only seed from kompetisi/ when the library has no photos for this event yet;
            # events from the archive already carry their full-resolution originals.
            if not existing:
                photos_dest.mkdir(parents=True, exist_ok=True)
                for p in src_photos:
                    shutil.copy2(p, photos_dest / p.name)
                copied.append(f"{len(src_photos)} photos")

        if copied:
            print(f"   + kompetisi -> drive/{src.name}: {', '.join(copied)}")


def cmd_drive(cfg: dict, args: argparse.Namespace) -> None:
    """Build the local `drive/` source library (all originals per event)."""
    events = fetch_events(cfg["api_url"])
    groups = group_sources(cfg, args.only)
    if not groups:
        raise SystemExit("No sources matched --only")

    archive = args.archive.expanduser().resolve()
    if not archive.is_file():
        raise SystemExit(f"Archive not found: {archive}")

    library = ROOT / "drive"
    library.mkdir(parents=True, exist_ok=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)

    print(f"{'id':>3}  {'banner':12} {'photos':>6} {'videos':>6}  folder")
    print("-" * 96)
    with zipfile.ZipFile(archive) as outer:
        for eid in sorted(groups):
            name = events.get(eid)
            if not name:
                raise SystemExit(f"[{eid}] not found in API event list")
            slug = slugify(name)
            evdir = library / drive_folder_name(eid, slug)
            photos_dir = evdir / "photos"
            photos_dir.mkdir(parents=True, exist_ok=True)
            (evdir / "videos").mkdir(exist_ok=True)

            # canonical banner: remove old banner.* so an extension change leaves no stale file
            for old in evdir.glob("banner.*"):
                if old.is_file():
                    old.unlink()

            banner_written: Path | None = None
            docs_written = 0
            videos_written = 0
            for src in groups[eid]:
                item = str(src["item"])
                info = find_archive_item(outer, item)
                if info is None:
                    raise SystemExit(f"[{eid}] '{item}' is not inside {archive.name}")
                kind = src.get("kind")

                if kind == "zip":
                    zip_path = stage_item(outer, info, TMP_DIR / "zips" / Path(item).name)
                    extracted = extract_images_from_zip(
                        zip_path, TMP_DIR / "extracted" / str(src["key"]), include_videos=True
                    )
                    for i, flyer in enumerate(extracted["flyers"]):
                        if i == 0 and banner_written is None:
                            banner_written = evdir / f"banner{flyer.suffix.lower()}"
                            shutil.copy2(flyer, banner_written)
                        else:
                            extra_dir = evdir / "flyers"
                            extra_dir.mkdir(exist_ok=True)
                            shutil.copy2(flyer, extra_dir / flyer.name)
                    for doc in extracted["docs"]:
                        shutil.copy2(doc, photos_dir / doc.name)
                        docs_written += 1
                    if extracted["videos"]:
                        videos_dir = evdir / "videos"
                        videos_dir.mkdir(exist_ok=True)
                        for vid in extracted["videos"]:
                            shutil.copy2(vid, videos_dir / vid.name)
                            videos_written += 1
                elif kind == "image":
                    # explicit loose flyer overrides any embedded zip flyer
                    img_path = stage_item(outer, info, TMP_DIR / "loose" / Path(item).name)
                    banner_written = evdir / f"banner{img_path.suffix.lower()}"
                    shutil.copy2(img_path, banner_written)
                else:
                    raise SystemExit(f"[{eid}] unknown kind '{kind}' in pipeline.json")

            bname = banner_written.name if banner_written else "-"
            print(f"{eid:>3}  {bname:12} {docs_written:>6} {videos_written:>6}  drive/{evdir.name}")

        # items in the archive that are not mapped to any event
        configured = {Path(str(s["item"])).name.lower() for s in cfg["sources"]}
        unused: list[tuple[zipfile.ZipInfo, str]] = []
        for info in outer.infolist():
            if info.is_dir():
                continue
            base = Path(info.filename.replace("\\", "/")).name
            if base.lower() in configured:
                continue
            unused.append((info, base))
        if unused:
            un_dir = library / "_unassigned"
            un_dir.mkdir(exist_ok=True)
            for info, base in unused:
                with outer.open(info) as s, open(un_dir / base, "wb") as d:
                    shutil.copyfileobj(s, d, length=1024 * 1024)
            print("\nUnassigned archive items copied to drive/_unassigned/:")
            for _, base in unused:
                print(f"   - {base}")

    print("\nSyncing events that only exist in kompetisi/ (compressed selection):")
    sync_from_kompetisi(library)

    readme = library / "README.md"
    readme.write_text(
        "# drive/ - local source library\n\n"
        f"Generated from `{archive.name}` by `cdn_pipeline.py drive --archive ...`.\n"
        "This folder is gitignored (originals are large); it is your working library.\n\n"
        "Layout:\n"
        "- `<id> <event name>/banner.png|jpeg` - canonical flyer, e.g. `8 tirta benteng "
        "fun swimming competition ft area` (a loose flyer image source wins over an embedded "
        "zip flyer)\n"
        "- `<id> <event name>/photos/` - ALL documentation photos from the event zip "
        "(originals, not compressed)\n"
        "- `<id> <event name>/flyers/` - extra flyer variants from the zip, if any\n"
        "- `<id> <event name>/videos/` - videos from the event zip (originals, e.g. 13 mp4\n"
        "  in `19 sportrix funswimming competition 2025`); exists for every event (empty when\n"
        "  the zip had none); never copied to kompetisi/\n"
        "- `_unassigned/` - archive items not mapped to an event in pipeline.json\n\n"
        "Folder naming: sportrix event id first, then the slug with '-' replaced by spaces,\n"
        "all lowercase. This is for the library only; the CDN still uses `id-<id>-<slug>`.\n\n"
        "Events that had no source in the Drive archive are synced from `kompetisi/`:\n"
        "`banner.jpeg` + `photos/photo-1..6.jpeg` (compressed selection only, no originals).\n\n"
        "`cdn_pipeline.py run` still reads the Drive archive (through `pipeline.json`);\n"
        "the 6-photo random pick + compression happens only when writing to `kompetisi/`.\n",
        encoding="utf-8",
    )

    if not args.keep_tmp:
        cmd_clean()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build CDN-ready event folders from the archived Drive folder."
    )
    parser.add_argument("command", nargs="?", default="run",
                        choices=["run", "status", "clean", "drive", "compress"],
                        help="Default: run")
    parser.add_argument("--archive", type=Path,
                        help="Path to the Drive folder zip (contains nested event zips + flyers)")
    parser.add_argument("--only", default="",
                        help="Comma-separated source keys or event ids to process")
    parser.add_argument("--seed", default=None,
                        help="Photo-pick seed: integer or 'random' (default: event id)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show the plan without touching kompetisi/ or manifests")
    parser.add_argument("--no-manifest", action="store_true",
                        help="Do not regenerate manifest.json / manifest.cdn.json")
    parser.add_argument("--keep-tmp", action="store_true",
                        help="drive command: keep _tmp/ staging files after building drive/")
    args = parser.parse_args()

    cfg = load_config()
    if args.command == "clean":
        cmd_clean()
        return
    if args.command == "status":
        cmd_status(cfg)
        return
    if args.command == "compress":
        cmd_compress(cfg, args)
        return
    if args.archive is None:
        raise SystemExit(f"--archive <drive-folder.zip> is required for {args.command}")
    if args.command == "drive":
        cmd_drive(cfg, args)
        return
    cmd_run(cfg, args)


if __name__ == "__main__":
    main()
