"""Materialize the pinned Debian FFmpeg build and its upstream source records."""

import argparse
import hashlib
import json
import re
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_LOCK = Path(__file__).with_name("ffmpeg") / "debian-lock.json"


def verify_file(path, expected):
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise ValueError(f"SHA-256 mismatch: {path.name}")


def fetch_file(path, urls, expected):
    if path.exists():
        verify_file(path, expected)
        return
    partial = path.with_name(path.name + ".part")
    for url in urls:
        try:
            try:
                with urllib.request.urlopen(url, timeout=45) as response, partial.open("wb") as out:
                    shutil.copyfileobj(response, out)
            except (urllib.error.URLError, TimeoutError):
                continue
            verify_file(partial, expected)
            partial.replace(path)
            return
        finally:
            partial.unlink(missing_ok=True)
    raise ValueError(f"No pinned download available: {path.name}")


def checksum_entries(record):
    lines = record.read_text(encoding="utf-8").split("Checksums-Sha256:\n", 1)[1].splitlines()
    files = {}
    for line in lines:
        if not line.startswith(" "):
            break
        digest, _, filename = line.split()
        files[filename] = digest
    return files


def check_source(folder, lock):
    build = folder / lock["buildinfo"]
    source = folder / lock["source_record"]
    for record in (build, source):
        if f"Version: {lock['version']}" not in record.read_text(encoding="utf-8").splitlines():
            raise ValueError(f"Debian version mismatch: {record.name}")
    compiled = checksum_entries(build)
    if not all(compiled.get(filename) == digest for filename, digest in lock["runtime"].items()):
        raise ValueError("Debian buildinfo does not match the pinned runtime packages")
    inputs = {filename: digest for filename, digest in lock["source"].items()
              if filename not in {build.name, source.name}}
    if checksum_entries(source) != inputs:
        raise ValueError("Debian source control file does not match the pinned source inputs")


def materialize(folder, lock, kind, *, download):
    files = lock[kind]
    if download:
        folder.mkdir(parents=True, exist_ok=True)
    for name, digest in files.items():
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9+_.-]*", name):
            raise ValueError("Invalid Debian artifact filename")
        path = folder / name
        if download:
            urls = ([lock["buildinfo_url"]] if name == lock["buildinfo"]
                    else [url + name for url in lock["pool_urls"]])
            fetch_file(path, urls, digest)
        else:
            verify_file(path, digest)
    if kind == "source":
        check_source(folder, lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument("action", choices=("fetch-runtime", "check-runtime", "fetch-source", "check-source", "apt-sources"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    try:
        lock = json.loads(args.lock.read_text(encoding="utf-8"))
        if args.action == "apt-sources":
            args.folder.write_text(
                "".join(f"deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] "
                        f"{url} {suite} main\n" for suite, url in lock["apt_snapshots"].items()),
                encoding="utf-8",
            )
            return 0
        method, kind = args.action.split("-", 1)
        materialize(args.folder, lock, kind, download=method == "fetch")
        print(f"Verified Debian FFmpeg {lock['version']} {kind}")
    except (OSError, ValueError, KeyError, IndexError) as exc:
        print(f"Debian FFmpeg verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
