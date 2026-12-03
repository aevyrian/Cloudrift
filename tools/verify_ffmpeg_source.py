"""Fail the distribution gate until the pinned FFmpeg source bundle is verified."""
import argparse
import hashlib
import hmac
import json
import re
import sys
from pathlib import Path

if __package__:
    from .prepare_ffmpeg import NAME, SHA256, URL
else:
    from prepare_ffmpeg import NAME, SHA256, URL

DEFAULT_MANIFEST = Path(__file__).resolve().parent / "ffmpeg" / "source-manifest.json"


def verify_source(manifest: Path, source: Path | None = None) -> None:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("source_verification_status") != "verified":
        raise ValueError("FFmpeg corresponding source has not been verified")
    if (data.get("binary_filename"), data.get("binary_sha256"), data.get("binary_url")) != (NAME, SHA256, URL):
        raise ValueError("Source manifest does not match the pinned FFmpeg binary")
    name, digest = data.get("source_bundle"), data.get("source_sha256")
    if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("Missing or invalid FFmpeg source bundle metadata")
    source = source if source is not None else manifest.parent / name
    if source.name != name or not source.is_file():
        raise ValueError("Pinned FFmpeg source bundle is missing")
    with source.open("rb") as stream:
        if not hmac.compare_digest(hashlib.file_digest(stream, "sha256").hexdigest(), digest):
            raise ValueError("FFmpeg source bundle checksum mismatch")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--runtime", choices=("btbn", "debian"), default="btbn")
    args = parser.parse_args()
    if args.runtime == "debian":
        print("Debian FFmpeg inputs are recorded; complete image dependency source review is pending", file=sys.stderr)
        return 1
    try:
        verify_source(args.manifest, args.source)
    except (OSError, json.JSONDecodeError):
        print("Cannot read FFmpeg source manifest or bundle", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Verified pinned FFmpeg source bundle checksum")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
