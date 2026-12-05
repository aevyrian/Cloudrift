"""Build a standard docker-save archive with crane when no Docker daemon is available."""
import argparse
import ast
import hashlib
import importlib.metadata
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
if __package__:
    from .prepare_ffmpeg import prepare as prepare_ffmpeg
else:
    from prepare_ffmpeg import prepare as prepare_ffmpeg

ROOT = Path(__file__).resolve().parents[1]
BASE = "python:3.12-slim-bookworm@sha256:57d96f71de145a98e7ceca18ee4ade77bba4103a33a72dfaea026b23625c6bf0"
HEALTH = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=5)"]
ENV = {"PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "/opt/python", "APP_DATA": "/data", "APP_MEDIA": "/media", "APP_CORE": "/app/vendor/TikTokDownloader"}
EXCLUDED = {".git", ".venv", ".comet", "__pycache__", "Volume", "node_modules"}
PUBLIC_SOURCE_DIRS = {
    "frontend/src": {".ts", ".tsx", ".js", ".css", ".svg", ".json"},
    "frontend/tests": {".mjs"},
    "app": {".py", ".js", ".css", ".html", ".svg"},
    "userscripts": {".js"},
    "tests": {".py", ".mjs"},
    "vendor/TikTokDownloader/src": {".py"},
    "vendor/TikTokDownloader/static": {".js", ".png", ".jpg", ".jpeg", ".ico", ".icns"},
    "vendor/TikTokDownloader/locale": {".py", ".md", ".po", ".mo", ".pot"},
}
PUBLIC_SOURCE_FILES = (
    "OPS.md", "frontend/index.html", "frontend/package.json", "frontend/package-lock.json",
    "frontend/tsconfig.json", "frontend/vite.config.ts", "frontend/.gitignore",
    "Dockerfile", "docker-compose.yml", "docker-compose.legacy.yml", "docker-compose.vaapi.yml",
    ".dockerignore", ".gitignore", ".gitattributes", ".env.example", "requirements.txt", "requirements-dev.txt",
    "README.md", "README.zh-CN.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "CHANGELOG.md", "tools/README.md",
    ".github/workflows/ci.yml", ".github/workflows/publish-image.yml", "docs/architecture.md", "docs/migration.md",
    "docs/VERSIONS.md", "docs/screenshots/cr4-desktop-library.png", "docs/screenshots/cr4-mobile-subscriptions.png",
    "docs/openapi.json",
    "docs/screenshots/cr5-mobile-feed.png",
    "docs/screenshots/cr5-mobile-gallery.png",
    "docs/screenshots/cr5-mobile-downloads.png",
    "docs/screenshots/cr5-desktop-theater.png",
    "docs/screenshots/cr5-desktop-gallery.png",
    "vendor/TikTokDownloader/PATCHES.md",
    "tools/package_image.py", "tools/prepare_ffmpeg.py", "tools/build_vaapi.sh",
    "tools/check_release_privacy.py", "tools/rotate_data_key.py", "tools/verify_ffmpeg_source.py",
    "tools/debian_ffmpeg.py", "tools/ffmpeg/debian-lock.json",
    "tools/ffmpeg/source-manifest.json", "tools/ffmpeg/.gitkeep", "tools/vaapi/.gitkeep", "tools/wheels/.gitkeep",
    "vendor/TikTokDownloader/license", "vendor/TikTokDownloader/README.md",
    "vendor/TikTokDownloader/README_EN.md", "vendor/TikTokDownloader/requirements.txt",
    "vendor/TikTokDownloader/pyproject.toml", "vendor/TikTokDownloader/main.py",
    "vendor/TikTokDownloader/setup.py", "vendor/TikTokDownloader/encipher_example.py",
)


REQUIRED_LICENSE_FILES = frozenset({
    "LICENSE", "THIRD_PARTY_NOTICES.md", "vendor/TikTokDownloader/license",
    "licenses/Apache-2.0", "licenses/NOTICE-evil0ctal.txt", "licenses/ffmpeg/SOURCE.md",
    "tools/ffmpeg/source-manifest.json",
})
SENDER = "userscripts/douyin-send.user.js"
_RUNTIME_DIRS = ("app/", "vendor/TikTokDownloader/", "userscripts/", "licenses/")
_WINDOWS_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)


@dataclass(frozen=True)
class GitSnapshot:
    commit: str
    files: Mapping[str, bytes]


def _git(root, *args, data=None):
    return subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
                          input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout


def _public_path(name):
    if name in PUBLIC_SOURCE_FILES or name in REQUIRED_LICENSE_FILES:
        return True
    parts = name.split("/")
    if parts[0].casefold() in {"data", "media"}:
        return False
    if any(part.casefold() in {x.casefold() for x in EXCLUDED} or part.startswith(".") for part in parts):
        return False
    if re.search(r"\.(?:bak|before)(?:\.|$)", parts[-1], re.I):
        return False
    suffix = Path(name).suffix.lower()
    return any(name.startswith(directory + "/") and suffix in suffixes
               for directory, suffixes in PUBLIC_SOURCE_DIRS.items()) or (
        name.startswith("licenses/") and suffix in {".txt", ".md", ".license"}
    )


def checkout_snapshot(root: Path, ref: str = "HEAD") -> GitSnapshot:
    """Read only immutable Git objects. The index and checkout are never inputs."""
    sha = _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode("ascii").strip()
    selected = {}
    seen_paths = {}
    for entry in _git(root, "ls-tree", "-r", "-z", "--full-tree", sha).split(b"\0"):
        if not entry:
            continue
        header, raw_name = entry.split(b"\t", 1)
        mode, kind, oid = header.split()
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError("Git snapshot contains a non-regular file")
        name = raw_name.decode("utf-8")
        parts = name.split("/")
        if any(not part or part in {".", ".."} or part.casefold() == ".git"
               or part.endswith((" ", ".")) or _WINDOWS_RESERVED.match(part)
               or re.search(r'[\x00-\x1f\x7f\\:<>|?*"]', part) for part in parts):
            raise ValueError("Unsafe path in Git snapshot")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            identity = (prefix, i == len(parts))
            if seen_paths.setdefault(prefix.casefold(), identity) != identity:
                raise ValueError("Path or case collision in Git snapshot")
        if _public_path(name):
            selected[name] = oid
    missing = REQUIRED_LICENSE_FILES - selected.keys()
    if missing:
        raise FileNotFoundError("Missing required license or notice: " + ", ".join(sorted(missing)))
    # Read by object ID from the one resolved commit, never by the moving ref.
    selected = dict(sorted(selected.items()))
    batch = io.BytesIO(_git(root, "cat-file", "--batch", data=b"".join(oid + b"\n" for oid in selected.values())))
    files = {}
    for name, oid in selected.items():
        header = batch.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"blob"]:
            raise ValueError("Cannot read snapshot blob")
        size = int(header[2])
        payload = batch.read(size)
        if len(payload) != size or batch.read(1) != b"\n":
            raise ValueError("Incomplete snapshot blob")
        files[name] = payload
    if any(not files[name].strip() for name in REQUIRED_LICENSE_FILES):
        raise ValueError("A required license or notice is empty")
    return GitSnapshot(sha, MappingProxyType(files))


def write_docker_context(output: Path, snapshot: GitSnapshot) -> None:
    # A fresh directory prevents old or untracked files surviving materialization.
    output.mkdir(parents=True, exist_ok=False)
    for name, payload in snapshot.files.items():
        if name.startswith("frontend/tests/"):
            continue
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)


def write_application_layer(output: Path, snapshot: GitSnapshot) -> None:
    with tarfile.open(output, "w", format=tarfile.PAX_FORMAT) as archive:
        for name, payload in snapshot.files.items():
            if name.startswith(_RUNTIME_DIRS) or name in REQUIRED_LICENSE_FILES:
                member = tarfile.TarInfo("app/" + name)
                member.mode, member.size = 0o644, len(payload)
                archive.addfile(member, io.BytesIO(payload))


def write_snapshot_manifest(output: Path, snapshot: GitSnapshot) -> None:
    hashes = (f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in snapshot.files.items())
    output.write_text(f"# commit {snapshot.commit}\n" + "".join(hashes), encoding="utf-8", newline="\n")


def write_layer(output, files):
    with tarfile.open(output, "w", format=tarfile.PAX_FORMAT) as archive:
        for path, name in files:
            info = tarfile.TarInfo(name)
            info.mode = 0o755 if name in {'usr/local/bin/ffmpeg','usr/local/bin/ffprobe'} else 0o644
            info.size = path.stat().st_size
            with path.open("rb") as stream:
                archive.addfile(info, stream)


def add_healthcheck(source, target):
    # crane has no HEALTHCHECK flag; only rewrite docker-save config metadata.
    with tarfile.open(source) as original, tarfile.open(target, "w") as result:
        manifest = json.load(original.extractfile("manifest.json"))
        if len(manifest) != 1:
            raise ValueError("Expected one image in archive")
        old_name = manifest[0]["Config"]
        config = json.load(original.extractfile(old_name))
        config["config"]["Healthcheck"] = {"Test": HEALTH, "Interval": 30_000_000_000,
                                             "Timeout": 10_000_000_000, "StartPeriod": 30_000_000_000, "Retries": 3}
        payload = json.dumps(config, separators=(",", ":")).encode()
        config_name = hashlib.sha256(payload).hexdigest() + ".json"
        manifest[0]["Config"] = config_name
        for item in original.getmembers():
            if item.name not in {old_name, "manifest.json", "repositories"}:
                result.addfile(item, original.extractfile(item) if item.isfile() else None)
        for name, data in [(config_name, payload), ("manifest.json", json.dumps(manifest).encode())]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            result.addfile(info, io.BytesIO(data))


def run(*args):
    subprocess.run([str(arg) for arg in args], check=True, cwd=ROOT)


def verify_vaapi(path):
    with path.open('rb') as stream:
        if hashlib.file_digest(stream,'sha256').hexdigest()!=(path.parent/'SHA256SUMS').read_text(encoding='ascii').split()[0]:
            raise ValueError('VAAPI runtime checksum mismatch')


def verify_linux_dependencies(directory):
    for path in directory.rglob("*"):
        if path.is_file() and ".so" in path.name:
            with path.open("rb") as stream:
                header = stream.read(20)
            if header[:6] != b"\x7fELF\x02\x01" or int.from_bytes(header[18:20], "little") != 62:
                raise ValueError(f"Expected Linux amd64 ELF dependency: {path.name}")


def prepare(stage, requirements):
    dependencies = stage / "python"
    if dependencies.exists():
        if dependencies.resolve().parent != stage.resolve() or dependencies.is_symlink():
            raise ValueError("Refusing to clean dependencies outside package staging")
        shutil.rmtree(dependencies)
    dependencies.mkdir(parents=True, exist_ok=True)
    run(sys.executable, "-m", "pip", "install", "--only-binary=:all:", "--platform", "manylinux2014_x86_64",
        "--platform", "manylinux_2_17_x86_64", "--python-version", "3.12", "--implementation", "cp",
        "--abi", "cp312", "--target", dependencies, "--no-compile", "--report", stage / "pip-report.json",
        "-r", requirements)
    forbidden = [p for p in dependencies.rglob("*") if p.suffix.lower() in {".pyd", ".exe", ".dll"}]
    # Windows launchers are wheel resources, never needed by this Python-only entry point.
    for path in forbidden:
        path.unlink()
    verify_linux_dependencies(dependencies)
    installed = sorted(f"{d.metadata['Name']}=={d.version}" for d in importlib.metadata.distributions(path=[str(dependencies)]))
    (stage / "resolved-requirements.txt").write_text("\n".join(installed) + "\n", encoding="utf-8")
    write_layer(stage / "dependencies.tar", [(p, "opt/python/" + p.relative_to(dependencies).as_posix())
                                            for p in sorted(dependencies.rglob("*")) if p.is_file()])
    (stage / "requirements.sha256").write_text(hashlib.sha256(requirements.read_bytes()).hexdigest())


def source_zip(output: Path, snapshot: GitSnapshot) -> None:
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in snapshot.files.items():
            member = zipfile.ZipInfo(name)
            member.create_system = 3
            member.external_attr = 0o100644 << 16
            archive.writestr(member, payload, compress_type=zipfile.ZIP_DEFLATED)


def application_version(snapshot: GitSnapshot) -> str:
    tree = ast.parse(snapshot.files["app/main.py"])
    version = next((ast.literal_eval(node.value) for node in tree.body
                    if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets)), None)
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
        raise ValueError("Expected a numeric application VERSION")
    return version


def package_source(snapshot: GitSnapshot) -> None:
    version = application_version(snapshot)
    script = snapshot.files[SENDER]
    output = ROOT / "dist"
    output.mkdir(exist_ok=True)
    archive_path = output / f"cloudrift-v{version}-source.zip"
    manifest = output / f"cloudrift-v{version}-files.sha256"
    sender = output / "douyin-send.user.js"
    source_zip(archive_path, snapshot)
    write_snapshot_manifest(manifest, snapshot)
    sender.write_bytes(script)
    sums = [f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}"
            for path in (archive_path, manifest, sender)]
    (output / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    print(f"Created source release in {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--version", action="store_true", help="Print the application version")
    mode.add_argument("--prepare-only", action="store_true", help="Download Linux dependencies without packaging app")
    mode.add_argument("--source-only", action="store_true", help="Package sources and Sender without downloads or crane")
    mode.add_argument("--docker-context", type=Path, help="Materialize the snapshot in a new directory")
    parser.add_argument("--ref", default="HEAD", help="Git commit or ref to package")
    parser.add_argument("--crane", type=Path, default=ROOT / ".comet/tools/crane/crane.exe")
    args = parser.parse_args()
    try:
        snapshot = checkout_snapshot(ROOT, args.ref)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Cannot read release snapshot: {exc}" if isinstance(exc, (ValueError, FileNotFoundError))
                         else "Cannot resolve or read the requested Git commit") from None
    if args.version:
        print(application_version(snapshot))
        return
    if args.source_only:
        package_source(snapshot)
        return
    if args.docker_context:
        write_docker_context(args.docker_context, snapshot)
        write_snapshot_manifest(args.docker_context.with_name(args.docker_context.name + ".files.sha256"),
                                GitSnapshot(snapshot.commit, {k: v for k, v in snapshot.files.items()
                                                              if not k.startswith("frontend/tests/")}))
        return
    if not args.prepare_only:
        parser.error("Image assembly requires the Dockerfile; use --docker-context to materialize the source snapshot")
    stage = ROOT / ".comet/package"
    stage.mkdir(parents=True, exist_ok=True)
    stamp = stage / "requirements.sha256"
    requirements = stage / "requirements.txt"
    requirements.write_bytes(snapshot.files["requirements.txt"])
    expected = hashlib.sha256(requirements.read_bytes()).hexdigest()
    if args.prepare_only or not (stage / "dependencies.tar").exists() or not stamp.exists() or stamp.read_text() != expected:
        prepare(stage, requirements)
    if args.prepare_only:
        print("Linux amd64 dependencies prepared; container has not been run.")
        return
    if "app/__main__.py" not in snapshot.files or SENDER not in snapshot.files:
        raise SystemExit("App entry point and userscript must be ready before final packaging")
    crane = args.crane if args.crane.is_file() else shutil.which("crane")
    if not crane:
        raise SystemExit("Install official crane v0.22.1 or pass --crane PATH")
    verify_linux_dependencies(stage / "python")
    runtime=stage/'ffmpeg'
    prepare_ffmpeg(runtime,ROOT/'tools/ffmpeg/ffmpeg.tar.xz')
    write_layer(stage/'ffmpeg.tar',[(runtime/name,'usr/local/bin/'+name) for name in ('ffmpeg','ffprobe','LICENSE.txt')])
    vaapi=ROOT/'tools/vaapi/runtime.tar'
    verify_vaapi(vaapi)
    write_application_layer(stage / "application.tar", snapshot)
    output = ROOT / "dist"
    output.mkdir(exist_ok=True)
    raw = stage / "image-raw.tar"
    version = application_version(snapshot)
    tag = f"cloudrift:{version}"
    command = [crane, "mutate", BASE, "--platform", "linux/amd64", "--append", stage / "dependencies.tar",
               "--append", stage / "ffmpeg.tar", "--append", vaapi,
               "--append", stage / "application.tar", "--cmd", "python,-m,app", "--workdir", "/app",
               "--exposed-ports", "8090/tcp", "--label", "org.opencontainers.image.title=Cloudrift",
               "--label", "org.opencontainers.image.source=https://github.com/aevyrian/Cloudrift",
               "--label", "org.opencontainers.image.licenses=GPL-3.0",
               "--label", f"org.opencontainers.image.version={version}",
               "--label", "org.opencontainers.image.vendor-core=473c90ff70c663cfb69310fff2b8d5192f200661",
               "--tag", tag, "--output", raw]
    for key, value in ENV.items():
        command.extend(["--env", f"{key}={value}"])
    run(*command)
    image = output / "douyin-library-linux-amd64.tar"
    add_healthcheck(raw, image)
    run(crane, "validate", "--tarball", image)
    digest = subprocess.check_output([str(crane), "digest", "--tarball", str(image)], text=True).strip()
    with tarfile.open(image) as archive:
        manifest = json.load(archive.extractfile("manifest.json"))[0]
        config = json.load(archive.extractfile(manifest["Config"]))
    info = {"source_commit": snapshot.commit, "base": BASE, "tag": tag, "manifest_digest": digest, "image_id": "sha256:" + manifest["Config"].removesuffix(".json"),
            "architecture": config["architecture"], "os": config["os"], "layers": len(manifest["Layers"]),
            "core_commit": "473c90ff70c663cfb69310fff2b8d5192f200661",
            "crane_version": subprocess.check_output([str(crane), "version"], text=True).strip(),
            "archive_validated": True, "container_run_verified": False}
    (output / "build-info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(digest)
    source_zip(output / "douyin-library-project.zip", snapshot)
    write_snapshot_manifest(output / f"cloudrift-v{version}-files.sha256", snapshot)
    (output / "douyin-send.user.js").write_bytes(snapshot.files[SENDER])
    shutil.copyfile(stage / "resolved-requirements.txt", output / "resolved-requirements.txt")
    hashes = []
    for path in sorted(output.iterdir()):
        if path.is_file() and path.name != "SHA256SUMS.txt":
            with path.open("rb") as stream:
                hashes.append(f"{hashlib.file_digest(stream, 'sha256').hexdigest()}  {path.name}")
    (output / "SHA256SUMS.txt").write_text("\n".join(hashes) + "\n", encoding="utf-8")
    print(f"Created {image}; NAS import and container health still require verification.")


if __name__ == "__main__":
    main()
