import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "tools/check_release_privacy.py"


class ReleasePrivacyTests(unittest.TestCase):
    def test_code_references_not_mistaken_for_literal_secrets(self):
        from tools.check_release_privacy import findings

        for path, clean in (
            ("app/example.py", b"token = self.generate_access_token()"),
            ("app/core.py", b'headers=query.headers | {"Cookie": '
                            b"visitor.OutputString().split(';', 1)[0]},"),
            ("app/example.js", b"state = {token: window.storage.accessor('access')};"),
            ("app/example.js", b"autocomplete = setup ? 'new-password' : 'current-password';"),
            ("README.md", b"https://github.com/users/example/packages"),
        ):
            with self.subTest(path=path, clean=clean):
                self.assertEqual(list(findings(path, clean)), [])
                leak = b'\ntoken="' + b'do_not_publish_0123456789"'
                self.assertEqual([rule for _, rule, _ in findings(path, clean + leak)], ["credential-pattern"])

    def test_code_like_strings_and_comments_remain_subject_to_detection(self):
        from tools.check_release_privacy import findings

        pattern = b'{"Cookie": ' + b"visitor.OutputString()}"
        for data in (b"payload = '" + pattern + b"'",
                     b'"""documentation\n' + pattern + b'\n"""',
                     b"pass  # " + pattern):
            with self.subTest(data=data):
                self.assertEqual([rule for _, rule, _ in findings("app/example.py", data)], ["credential-pattern"])

    def test_fixture_exemption_is_bound_to_exact_path_and_full_line(self):
        from tools.check_release_privacy import findings

        path = "tests/test_author_count_api.py"
        sample = b"TOKEN = '" + b"test-admin-key_V9" + b"!7.Qx43-7C'"
        self.assertEqual(list(findings(path, sample)), [])
        for other_path, data in (
            ("tests/test_unreviewed.py", sample),
            (path, sample.replace(b"!7", b"!8")),
        ):
            with self.subTest(path=other_path, data=data):
                self.assertTrue(list(findings(other_path, data)))
        other_credential = b"token=" + b"unreviewed_replacement_0123456789"
        changed_line = sample + b" # " + other_credential
        self.assertIn((1, "credential-pattern", other_credential.decode()), findings(path, changed_line))

    def test_sender_token_format_boundaries(self):
        from tools.check_release_privacy import findings

        prefix = b"crs_v1_"
        token_id = b"0123456789abCD_-"
        secret = b"AbZ_9-" * 4
        bare = prefix + token_id + b"." + secret
        self.assertEqual(list(findings("notes.txt", bare)), [(1, "sender-token", bare.decode())])
        for invalid in (prefix + token_id[:-1] + b"." + secret,
                        prefix + token_id + b"." + secret[:-1],
                        prefix + token_id + b":" + secret):
            with self.subTest(data=invalid):
                self.assertEqual(list(findings("notes.txt", invalid)), [])

    def test_sender_token_in_filename_is_not_echoed(self):
        raw = "crs_v1_" + "a" * 32 + "." + "Z" * 43
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / raw).write_bytes(b"")
            result = subprocess.run([sys.executable, str(SCRIPT), "--directory", str(root)],
                                    capture_output=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "path": "[redacted-path]", "line": 0, "rule": "sender-token",
            "fingerprint": hashlib.sha256(raw.encode()).hexdigest()[:16],
        })
        self.assertNotIn(raw.encode(), result.stdout + result.stderr)

    def test_test_fixture_comments_do_not_disable_real_detection(self):
        from tools.check_release_privacy import findings

        path = "tests/test_auth_limiter.py"
        local = ".".join(map(str, (192, 168, 5, 112)))
        payload = f'host="{local}"  # privacy-fixture: private-ip'.encode()
        self.assertEqual([rule for _, rule, _ in findings(path, payload)], ["private-ip"])

    def test_directory_tree_and_archives_never_echo_matches(self):
        # Build the synthetic credentials at runtime so this file itself is clean.
        generic = b"token=" + b"not_for_release_abc1234567890"
        sender = b"crs_v1_" + b"0123456789abcdef" * 2 + b"." + b"AbZ_9-" * 7 + b"q"
        data = b"\n".join((generic, sender, b""))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tracked = root / "docs"
            tracked.mkdir()
            (tracked / "example.txt").write_bytes(data)
            (tracked / ".env").write_text("x", encoding="utf-8")

            def git(*args, input=None):
                return subprocess.check_output(
                    ["git", "-c", "core.autocrlf=false", "-C", str(root), *args], input=input
                ).strip()

            git("init", "-q")
            git("add", "docs")
            tree = git("write-tree").decode("ascii")
            archive = root / "fixture.zip"
            tar = root / "fixture.tar.gz"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("docs/example.txt", data)
            with tarfile.open(tar, "w:gz") as zipped:
                member = tarfile.TarInfo("docs/example.txt")
                member.size = len(data)
                zipped.addfile(member, io.BytesIO(data))
            for args in (("--directory", str(tracked)), ("--git-tree", tree),
                         ("--archive", str(archive)), ("--archive", str(tar))):
                result = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=root, capture_output=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                reports = [json.loads(line) for line in result.stdout.splitlines()]
                for finding in reports:
                    self.assertEqual(set(finding), {"path", "line", "rule", "fingerprint"})
                self.assertEqual(
                    [(item["line"], item["fingerprint"]) for item in reports if item["rule"] == "sender-token"],
                    [(2, hashlib.sha256(sender).hexdigest()[:16])],
                )
                self.assertNotIn(generic, result.stdout + result.stderr)
                self.assertNotIn(sender, result.stdout + result.stderr)
