import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REMOVED = {
    "X-Bogus.js", "a_bogus.js", "environment.js", "runtime_bundler_34.js",
    "sdk-glue.js", "webmssdk.es5.js", "tiktok-web-params.js",
}
APACHE = {"websign.py", "douyin_params.py", "aBogus.py", "sm3.py", "tiktok_params.py", "tiktok_sign.py", "xBogus.py"}


class ThirdPartyTests(unittest.TestCase):
    def test_unused_sdk_has_no_runtime_references(self):
        vendor = ROOT / "vendor/TikTokDownloader"
        for name in REMOVED:
            self.assertFalse((vendor / "static/js" / name).exists())
        pattern = re.compile("|".join(map(re.escape, REMOVED)), re.I)
        for directory in (vendor, ROOT / "app", ROOT / "userscripts"):
            for path in directory.rglob("*"):
                if path.suffix not in {".py", ".js", ".html"} or "Volume" in path.parts:
                    continue
                content = path.read_text(encoding="utf-8")
                self.assertFalse(any(pattern.search(line) for line in content.splitlines()
                                     if not line.lstrip().startswith(("#", "//"))), path.name)

    def test_license_and_notices(self):
        license_text = (ROOT / "licenses/Apache-2.0").read_text(encoding="utf-8")
        self.assertIn("END OF TERMS AND CONDITIONS", license_text)
        self.assertIn("APPENDIX", license_text)
        notice = (ROOT / "licenses/NOTICE-evil0ctal.txt").read_text(encoding="utf-8")
        self.assertIn("Evil0ctal", notice)
        for filename in APACHE:
            text = (ROOT / "vendor/TikTokDownloader/src/encrypt" / filename).read_text(encoding="utf-8")
            self.assertIn("licenses/NOTICE-evil0ctal.txt", text)
            self.assertIn("licenses/Apache-2.0", text)

    def test_ffmpeg_gate_requires_verified_matching_source(self):
        manifest_path = ROOT / "tools/ffmpeg/source-manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        command = [sys.executable, str(ROOT / "tools/verify_ffmpeg_source.py")]
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "manifest.json"
            source = Path(folder) / "fixture.tar"
            payload = b"synthetic bundle"
            data.update(source_verification_status="verified", source_bundle=source.name,
                        source_sha256=hashlib.sha256(payload).hexdigest())
            manifest.write_text(json.dumps(data), encoding="utf-8")
            command += ["--manifest", str(manifest), "--source", str(source)]
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
            source.write_bytes(b"incorrect")
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
            source.write_bytes(payload)
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
