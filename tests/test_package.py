import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from tools.package_image import (
    add_healthcheck, checkout_snapshot, package_source, source_zip, verify_linux_dependencies,
    verify_vaapi, write_application_layer, write_docker_context, write_layer,
)
from tools.prepare_ffmpeg import prepare as prepare_ffmpeg


class PackageTests(unittest.TestCase):
    def make_snapshot(self, root, *, extra=(), missing=None):
        source = Path(__file__).resolve().parents[1]
        files = {
            ".gitignore": b"app/ignored.py\n",
            "Dockerfile": b"FROM scratch\n",
            "frontend/package.json": b"{}",
            "frontend/package-lock.json": b"{}",
            "frontend/src/core/media/media.ts": b"export {};",
            "frontend/dist/index.html": b"BUILD CANARY",
            "frontend/node_modules/private.js": b"CACHE CANARY",
            "media/private.ts": b"MEDIA CANARY",
            "app/main.py": b'VERSION = "9.8.7"\n',
            "app/__main__.py": b"pass\n",
            "userscripts/douyin-send.user.js": b"// synthetic sender\n",
            ".env": b"tracked private canary\n",
            "AGENTS.md": b"local instructions\n",
            "docs/superpowers/private.md": b"tracked internal notes\n",
            "LICENSE": b"GPL fixture\n",
            "THIRD_PARTY_NOTICES.md": b"Fixture notices\n",
            "vendor/TikTokDownloader/license": b"Upstream GPL fixture\n",
        }
        for name in ("licenses/Apache-2.0", "licenses/NOTICE-evil0ctal.txt", "licenses/ffmpeg/SOURCE.md",
                     "tools/ffmpeg/source-manifest.json"):
            files[name] = (source / name).read_bytes()
        files.pop(missing, None)
        for name, value in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        def git(*args, input=None):
            return subprocess.check_output(["git", "-C", str(root), *args], input=input).strip()

        git("init", "-q")
        git("config", "core.ignorecase", "false")
        ref = git("symbolic-ref", "HEAD")
        # Fast-import only writes to this disposable repository, not the shared branch.
        stream = (b"commit " + ref + b"\ncommitter Fixture <fixture@example.invalid> 1000000000 +0000\n"
                  b"data 0\n")
        for name, mode, value in [(name, "100644", value) for name, value in files.items()] + list(extra):
            stream += f"M {mode} inline {name}\ndata {len(value)}\n".encode() + value + b"\n"
        git("fast-import", "--quiet", input=stream + b"\ndone\n")
        return git("rev-parse", "HEAD").decode(), files

    def test_zip_docker_and_crane_ignore_all_worktree_canaries(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sha, files = self.make_snapshot(root)
            (root / "app/main.py").write_text("DIRTY CANARY", encoding="utf-8")
            (root / "app/untracked.py").write_bytes(b"UNTRACKED CANARY")
            (root / "app/ignored.py").write_bytes(b"IGNORED CANARY")
            try:
                (root / "app/local-link.py").symlink_to(root / "app/ignored.py")
            except OSError:
                pass  # Windows test runners may not have symlink privileges.
            snapshot = checkout_snapshot(root, sha)
            with patch("tools.package_image.ROOT", root):
                package_source(snapshot)
            context = root / "context"
            write_docker_context(context, snapshot)
            layer = root / "app.tar"
            write_application_layer(layer, snapshot)
            dist = root / "dist"
            manifest = (dist / "cloudrift-v9.8.7-files.sha256").read_text(encoding="utf-8").splitlines()
            self.assertEqual(manifest[0], f"# commit {sha}")
            expected = sorted(set(files) - {".env", "AGENTS.md", "docs/superpowers/private.md",
                                            "frontend/dist/index.html", "frontend/node_modules/private.js", "media/private.ts"})
            sums = dict(line.split("  ", 1)[::-1] for line in manifest[1:])
            self.assertEqual(list(sums), expected)
            with zipfile.ZipFile(dist / "cloudrift-v9.8.7-source.zip") as zipped, tarfile.open(layer) as tar:
                self.assertEqual(zipped.namelist(), expected)
                self.assertEqual(sorted(p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file()), expected)
                self.assertTrue(set(tar.getnames()) <= {f"app/{name}" for name in expected})
                for name in expected:
                    self.assertEqual(zipped.read(name), files[name])
                    self.assertEqual((context / name).read_bytes(), files[name])
                    self.assertEqual(sums[name], hashlib.sha256(files[name]).hexdigest())
                for item in tar.getnames():
                    self.assertEqual(tar.extractfile(item).read(), files[item.removeprefix("app/")])
                self.assertIn(b"Apache License", tar.extractfile("app/licenses/Apache-2.0").read())
                self.assertIn(b"Evil0ctal", zipped.read("licenses/NOTICE-evil0ctal.txt"))
            self.assertEqual((dist / "douyin-send.user.js").read_bytes(), files["userscripts/douyin-send.user.js"])

    def test_source_zip_whitelists_only_named_preview_docs_and_screenshots(self):
        published = {
            "README.zh-CN.md": b"# Cloudrift\n",
            "docs/VERSIONS.md": b"# Version tree\n",
            "docs/openapi.json": b"{}\n",
            "docs/screenshots/cr5-mobile-feed.png": b"CR-5 screenshot 0",
            "docs/screenshots/cr5-mobile-gallery.png": b"CR-5 screenshot 1",
            "docs/screenshots/cr5-mobile-downloads.png": b"CR-5 screenshot 2",
            "docs/screenshots/cr5-desktop-theater.png": b"CR-5 screenshot 3",
            "docs/screenshots/cr5-desktop-gallery.png": b"CR-5 screenshot 4",
            "docs/screenshots/cr4-desktop-library.png": b"desktop screenshot fixture",
            "docs/screenshots/cr4-mobile-subscriptions.png": b"mobile screenshot fixture",
        }
        excluded = {
            "README.fr.md",
            "docs/extra.md",
            "docs/screenshots/extra.png",
            "docs/screenshots/cr4-draft.png",
            "docs/screenshots/cr5-draft.png",
            "docs/screenshots/private/preview.png",
            "docs/screenshots/cr4-mobile-subscriptions.png.bak",
        }
        extra = [(name, "100644", value) for name, value in published.items()]
        extra += [(name, "100644", b"not for release") for name in sorted(excluded)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sha, _ = self.make_snapshot(root, extra=extra)
            archive = root / "source.zip"
            source_zip(archive, checkout_snapshot(root, sha))
            with zipfile.ZipFile(archive) as zipped:
                self.assertEqual(set(zipped.namelist()) & (published.keys() | excluded), set(published))
                for name, value in published.items():
                    self.assertEqual(zipped.read(name), value)

    def test_default_image_path_refuses_to_assemble_without_dockerfile(self):
        from tools.package_image import main
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.make_snapshot(root)
            with patch("tools.package_image.ROOT", root), patch.object(sys, "argv", ["package_image.py"]), patch("sys.stderr", new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit) as raised:
                    main()
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("Image assembly requires the Dockerfile", err.getvalue())
            self.assertFalse((root / ".comet/package").exists())

    def test_rejects_tracked_symlink_case_collision_and_missing_license(self):
        for extra, missing, error in (
            ([("app/link.py", "120000", b"../LICENSE")], None, "non-regular"),
            ([("app/Main.py", "100644", b"conflict")], None, "case"),
            ([("app/same/first.py", "100644", b"x"), ("app/Same/second.py", "100644", b"x")], None, "case"),
            ([], "licenses/Apache-2.0", "licenses/Apache-2.0"),
        ):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                self.make_snapshot(root, extra=extra, missing=missing)
                with self.assertRaisesRegex((ValueError, FileNotFoundError), error):
                    checkout_snapshot(root)

    def test_hardware_runtime_checksum_rejects_corrupt_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);archive=root/'runtime.tar';archive.write_bytes(b'linux-vaapi-runtime')
            (root/'SHA256SUMS').write_text(hashlib.sha256(archive.read_bytes()).hexdigest()+'  runtime.tar\n')
            verify_vaapi(archive)
            archive.write_bytes(b'truncated-download')
            with self.assertRaisesRegex(ValueError,'checksum'):verify_vaapi(archive)
    def test_playback_binaries_keep_execute_mode_and_bad_archive_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);binary=root/'ffmpeg';binary.write_bytes(b'linux-binary')
            layer=root/'runtime.tar';write_layer(layer,[(binary,'usr/local/bin/ffmpeg')])
            with tarfile.open(layer) as archive:self.assertEqual(archive.getmember('usr/local/bin/ffmpeg').mode,0o755)
            bad=root/'bad.tar.xz';bad.write_bytes(b'wrong-download')
            with self.assertRaisesRegex(ValueError,'checksum'):prepare_ffmpeg(root/'bin',bad)
    def test_dependency_check_rejects_foreign_native_code(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary = root / "foreign.so"
            header = bytearray(64)
            header[:6] = b"\x7fELF\x02\x01"
            header[18:20] = (183).to_bytes(2, "little")
            binary.write_bytes(header)
            with self.assertRaisesRegex(ValueError, "amd64"):
                verify_linux_dependencies(root)
            header[18:20] = (62).to_bytes(2, "little")
            binary.write_bytes(header)
            verify_linux_dependencies(root)

    def test_healthcheck_rewrites_config_id_and_keeps_layers(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / "source.tar", Path(folder) / "target.tar"
            config = json.dumps({"architecture": "amd64", "os": "linux", "config": {}}).encode()
            manifest = [{"Config": "old.json", "RepoTags": ["douyin-library:local"], "Layers": ["layer.tar"]}]
            with tarfile.open(source, "w") as archive:
                for name, data in [("old.json", config), ("manifest.json", json.dumps(manifest).encode()), ("layer.tar", b"layer")]:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            add_healthcheck(source, target)
            with tarfile.open(target) as archive:
                result = json.load(archive.extractfile("manifest.json"))[0]
                payload = archive.extractfile(result["Config"]).read()
                self.assertEqual(result["Config"], hashlib.sha256(payload).hexdigest() + ".json")
                self.assertEqual(archive.extractfile("layer.tar").read(), b"layer")
                self.assertEqual(json.loads(payload)["config"]["Healthcheck"]["Test"][0], "CMD")
                self.assertNotIn("old.json", archive.getnames())


if __name__ == "__main__":
    unittest.main()

