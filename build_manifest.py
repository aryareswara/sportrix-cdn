#!/usr/bin/env python
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

DIR_PATTERN = re.compile(r"^id-(\d+)-(.+)$")
PHOTO_PATTERN = re.compile(r"^photo-(\d+)\.jpeg$", re.IGNORECASE)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a manifest for kompetisi image folders."
    )
    parser.add_argument(
        "--source",
        default="kompetisi",
        help="Source directory that contains id-<id>-<slug> folders.",
    )
    parser.add_argument(
        "--out",
        default="manifest.json",
        help="Output JSON manifest path.",
    )
    parser.add_argument(
        "--cdn-base",
        default="",
        help=(
            "Optional CDN base URL. Example: "
            "https://cdn.jsdelivr.net/gh/<owner>/<repo>@main/kompetisi"
        ),
    )
    return parser.parse_args()


def normalize_cdn_base(raw: str) -> str:
    return raw.rstrip("/")


def build_manifest(source_dir: Path, cdn_base: str) -> dict:
    events = []

    for folder in sorted(source_dir.iterdir(), key=lambda p: p.name.lower()):
        if not folder.is_dir():
            continue

        match = DIR_PATTERN.match(folder.name)
        if not match:
            continue

        event_id = int(match.group(1))
        slug = match.group(2)

        files = sorted([p for p in folder.iterdir() if p.is_file()], key=lambda p: p.name.lower())
        file_names = [f.name for f in files]

        banner_name = "banner.jpeg" if "banner.jpeg" in [n.lower() for n in file_names] else None
        # Find exact banner filename preserving case if needed.
        for n in file_names:
            if n.lower() == "banner.jpeg":
                banner_name = n
                break

        photos = []
        for n in file_names:
            photo_match = PHOTO_PATTERN.match(n)
            if photo_match:
                photos.append((int(photo_match.group(1)), n))
        photos.sort(key=lambda x: x[0])

        rel_prefix = f"{source_dir.name}/{folder.name}"

        event = {
            "id": event_id,
            "slug": slug,
            "folder": folder.name,
            "banner": f"{rel_prefix}/{banner_name}" if banner_name else None,
            "photos": [f"{rel_prefix}/{name}" for _, name in photos],
        }

        if cdn_base:
            event["banner_url"] = (
                f"{cdn_base}/{folder.name}/{banner_name}" if banner_name else None
            )
            event["photo_urls"] = [
                f"{cdn_base}/{folder.name}/{name}" for _, name in photos
            ]

        events.append(event)

    events.sort(key=lambda x: x["id"])

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": str(source_dir.as_posix()),
        "cdn_base": cdn_base or None,
        "events": events,
    }


def main() -> None:
    args = parse_args()
    source_dir = Path(args.source)
    if not source_dir.exists() or not source_dir.is_dir():
        raise SystemExit(f"Source directory not found: {source_dir}")

    cdn_base = normalize_cdn_base(args.cdn_base)
    manifest = build_manifest(source_dir, cdn_base)

    out_path = Path(args.out)
    out_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Wrote {out_path} with {len(manifest['events'])} events")


if __name__ == "__main__":
    main()
