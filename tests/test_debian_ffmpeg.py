import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.debian_ffmpeg import materialize

ROOT = Path(__file__).resolve().parents[1]
sha256 = lambda data: hashlib.sha256(data).hexdigest()


class DebianFFmpegTests(unittest.TestCase):
    def test_missing_or_corrupt_runtime_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            lock = {"runtime": {"ffmpeg.deb": sha256(b"verified")}}
            with self.assertRaises(FileNotFoundError):
                materialize(folder, lock, "runtime", download=False)
            package = folder / "ffmpeg.deb"
            package.write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                materialize(folder, lock, "runtime", download=False)
            package.write_bytes(b"verified")
            materialize(folder, lock, "runtime", download=False)

    def test_source_files_and_binary_must_match_the_same_build(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            original = b"source"
            digest = sha256(original)
            package = sha256(b"built from source")
            descriptor = f"Version: 7:1\nChecksums-Sha256:\n {digest} 6 orig.tar.xz\n".encode()
            build = f"Version: 7:1\nChecksums-Sha256:\n {package} 17 ffmpeg.deb\n".encode()
            contents = {"orig.tar.xz": original, "ffmpeg.dsc": descriptor, "ffmpeg.buildinfo": build}
            for name, data in contents.items():
                (folder / name).write_bytes(data)
            lock = {"version": "7:1", "source_record": "ffmpeg.dsc", "buildinfo": "ffmpeg.buildinfo",
                    "source": {name: sha256(data) for name, data in contents.items()},
                    "runtime": {"ffmpeg.deb": package}}
            materialize(folder, lock, "source", download=False)
            (folder / "orig.tar.xz").unlink()
            with self.assertRaises(FileNotFoundError):
                materialize(folder, lock, "source", download=False)
            (folder / "orig.tar.xz").write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                materialize(folder, lock, "source", download=False)
            (folder / "orig.tar.xz").write_bytes(original)
            lock["runtime"]["ffmpeg.deb"] = sha256(b"different build")
            with self.assertRaisesRegex(ValueError, "buildinfo does not match"):
                materialize(folder, lock, "source", download=False)

    def test_debian_public_image_export_stays_gated(self):
        result = subprocess.run([sys.executable, str(ROOT / "tools/verify_ffmpeg_source.py"),
                                 "--runtime", "debian"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("complete image dependency source review is pending", result.stderr)
