"""Check current source files, a Git tree, or ZIP/tar without echoing findings."""
import argparse
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import tarfile
import tokenize
import zipfile
from pathlib import Path, PurePosixPath


_LIMIT = 32 * 1024 * 1024
_IP = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_V6 = re.compile(r"(?<![\w:])(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):[0-9a-f:.]+", re.I)
_LAN = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10",
)))
_PRIVATE_PATH = re.compile(
    r"""(?i)(?:[a-z]:[\\/](?:Users|Codex|Obsidian|项目)[\\/]|(?<![\w:/])/(?:Users|home)/[^/\s"'<>]+/|/vol\d+/|\\(?:Users|Obsidian)\\|飞牛(?:试运行|NAS))"""
)
_SENDER_TOKEN = re.compile(r"crs_v1_[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{24,}")
_CREDENTIAL = re.compile(
    r"(?i)(?:\b(?:gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{25,}|sk-(?:proj-)?[A-Za-z0-9_-]{25,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16})\b|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
    r"\beyJ[\w-]{7,}\.eyJ[\w-]{7,}\.[\w-]{12,}\b|"
    r"\b[a-z][a-z0-9+.-]*://[^/\s:]+:[^/\s@]+@|"
    r"\b(?:bearer|basic)[ \t]+[A-Za-z0-9_./+=-]{16,}|"
    r"(?<![\w-])(?:app_data_key|app_token|access_token|token|signature|mstoken|a_bogus|ttwid|uifid|tt_chain_token|"
    r"sessionid(?:_ss)?|odin_tt|password|secret|api_key|cookie)['\"]?\s*(?:=|:)\s*(?P<quote>['\"]?)(?P<value>[A-Za-z0-9_./+@=-]{16,}))"
)
_SENSITIVE_NAMES = {".bootstrap_code", ".auth_seed", "settings.json", "credentials.json", "secrets.json", "id_rsa", "id_ed25519"}
# Reviewed policy constants and deterministic fixtures only. The path and exact
# matching text must both agree, so unrelated secrets on the same line still fail.
_REVIEWED_MATCHES = {
    "app/net_guard.py": (
        "4fb0798e0eb02d53 5da4236dba69f926 ae58a01f45ef3678 b0d56c1d28390f7e "
        "eedd9f0e02ee29cf "
    ).split(),
    "tests/test_admin_key.py": "2b42859567574cc1".split(),
    "tests/test_auth_limiter.py": "6d6dc150a1de1917 b0d56c1d28390f7e cb5f37b4762871e6 d3a9ab1e0c6c8c51".split(),
    "tests/test_author_count_api.py": "636f70a1566e05a9".split(),
    "tests/test_backend.py": "9b4aefce16f9acde fbddae166ead16d1".split(),
    "tests/test_comment_accounts.py": (
        "0dea8cb0769d3689 38ab893fd5be8c4c 3941583ccc06dd38 597f437a292bff7d "
        "b1995daf02497f78 "
    ).split(),
    "tests/test_comment_accounts_ui.mjs": "d5db1505c13be4ad".split(),
    "tests/test_comment_assets.py": "093866188144b021 f5047344122f0dee".split(),
    "tests/test_comment_binding_cookie_api.py": "60799183a55fdcc3 9c686f42a91f907f f4434393d862e3eb".split(),
    "tests/test_comment_browser.py": "204b36e2a0c690cc 9026aaf5e6a2a5ae".split(),
    "tests/test_comment_fixtures.py": "597f437a292bff7d fd889d68fed5cfdb".split(),
    "tests/test_comments_api.py": "225663afadccf5f2 46edb5c89e9c1517 c3c8772aadf420bb".split(),
    "tests/test_comments_service.py": "597f437a292bff7d".split(),
    "tests/test_cookie_api.py": "1d410ac6a7c7864c b1c88abb57de5612".split(),
    "tests/test_cookie_bridge.mjs": "41bceaf44f1087d9".split(),
    "tests/test_cookie_sync.py": "bfd441fcd7e909c7".split(),
    "tests/test_cookie_ui.mjs": "2cfb40a0d96687b7 52db708ce435eac5".split(),
    "tests/test_core_comments.py": "c98bcd5e3c35aae4".split(),
    "tests/test_library_v2.py": "a62fc5698df95147 b87a8968e9a5f9f6".split(),
    "tests/test_navigation.py": "1b154273eaca4464 8a838148915f47c1".split(),
    "tests/test_net_guard.py": (
        "11834e1fe164b791 34146ce1ba492ed7 3513b013d2cc6165 6d6dc150a1de1917 "
        "8c855bc6f33c906b 936541b0dd1bc76d 9e17d334f30c30b9 c5eb5a4cc76a5cdb "
        "d5cf3ffc80b85620 eedd9f0e02ee29cf f473289d4aa9d4a3 f5047344122f0dee "
        "fe1bceaaf33fb94e "
    ).split(),
    "tests/test_priority_pause.py": "da977a86333ebfdb".split(),
    "tests/test_redaction.py": (
        "3a6d941ed41a2587 6c39fa776d6d7f2e 952b65d3f42f7506 afa36eeb0eef356a "
        "e03975888555573a "
    ).split(),
    "tests/test_release_privacy.py": "378742e7d15f5c1c bcc72eaf0912b1bc".split(),
    "tests/test_settings_atomic.py": (
        "2959c0865e784c52 597f437a292bff7d 6878eb91a7b30f08 843eaec7a4a24bf6 "
        "97c66b776bde11fa eeb066017cc8f642 "
    ).split(),
    "tests/test_task_view.mjs": "6ff6cf3d5caeb2c9".split(),
    "tests/test_ui_regressions.mjs": "eb71a87a944568e1".split(),
    "tests/test_userscript.mjs": "093866188144b021".split(),
    "tools/benchmark_backend_phase1.py": "eb19d5a9393594f3".split(),
    "tools/check_release_privacy.py": (
        "4fb0798e0eb02d53 5da4236dba69f926 a3ed9f61f7dd1b3a ae58a01f45ef3678 "
        "b0d56c1d28390f7e da51cf1afeda313d "
    ).split(),
    "vendor/TikTokDownloader/src/testers/params.py": "240c5dec1580908e".split(),
    "vendor/TikTokDownloader/src/testers/test_tiktok_params.py": "8c1a9fa3e5bdc4dd".split(),
}

# The generic regex can stop at punctuation inside a literal. Require the
# exact fixture line too, so a different credential with the same prefix fails.
_REVIEWED_FIXTURE_LINES = {
    "tests/test_admin_key.py": "1f028a3e2942227d 438e5891831920fa".split(),
    "tests/test_api_performance.py": (
        "0a3077d444d4c75a 193a560beb60fcf6 bdbc0381025397e0 d0598874d9643b0c"
    ).split(),
    "tests/test_audit_fixes.py": "0657f6e2c44c3528 54c2dce4104de1da 9546a263120ef052 a1134d5c9029f6bb".split(),
    "tests/test_author_count_api.py": "9dcfce2f7a12fc48 fe397b035e0543e6".split(),
    "tests/test_backend.py": (
        "207f3530658b8f8a 6b31b07b87ed72a4 89299730d2596908 fa407b5671a4d8ff 4876c085b0f6649d "
        "855dfd8c443b9ec7 86fb8e0932f70a79 d15156881217f14b"
    ).split(),
    "tests/test_browse_history.py": (
        "d2492ce23ced4db1 ff1c1dd02c4c7461 b044ef1ddfc8019a d5856e373f1c0c82"
    ).split(),
    "tests/test_comment_accounts.py": (
        "69b0b26a450e3fe6 ed1cbf625f362c84 2710894fff4c638b ce2583c8d7be8a42"
    ).split(),
    "tests/test_comment_batch_worker.py": (
        "2cef348a4731768b 5241f47be865a8b6 d5c93a4eb151271a 0a4ab5ba0d77660e a3fcb2196e4bdf9d "
        "f62253dbe5b1f2b0"
    ).split(),
    "tests/test_comment_binding_cookie_api.py": (
        "093e1cc88726ebd5 fb08342d46934b2d 3c1b76c780648c36 94bbb952bd03f80a"
    ).split(),
    "tests/test_comment_browser.py": (
        "56b3e0daaf263800 77a79ab01bb59274 ca0dedc5e1a50344 f8ee6cd525f70dbf"
    ).split(),
    "tests/test_comments_api.py": (
        "0d3127d89d8fe6c2 2f34ebda519984cc d3c4b7a0ea309bc1 984fc76bb7fdd512 b173705c802a6800 "
        "fed3b81112753251"
    ).split(),
    "tests/test_cookie_api.py": (
        "08de6f6df61c8c46 52fcd9a784695e49 5b4f362dcfdd3447 6c8b8d657a296afc aebdac2781ed5b52 "
        "e7b2fe532f100a51"
    ).split(),
    "tests/test_core_secret_injection.py": (
        "0da27e8f938431c5 17f6e93baceee102 bc98c48e57d39c6d f8d4a3fa3af6e1a2 fccf58e6e3bc89e9 "
        "c8b86cd2fae8517a"
    ).split(),
    "tests/test_download_egress.py": (
        "2ffd7e4b214f39d0 642b8aa0db313fbf 888711f54ad4a94f 88eb4f794207bb83 "
        "95c4860b05c17725 9f24955301375ba7 fe5ab9d4b0ca0c7e"
    ).split(),
    "tests/test_download_flow.py": "5bf9008d78169fa2 94e085a9daa0be4f".split(),
    "tests/test_legacy.py": (
        "9b9d4d4835fbae3c a9c50d160b143872 b4186334a2c3d97f 4c14421c5ea4c292 b8f29b7e29d03d62 "
        "f560de661dd9bc31"
    ).split(),
    "tests/test_library_v2.py": (
        "6d49ed579b145adb 7efd8bf9ccbb6e83 e45e97f5d42dfe68 46deba93860a5200 b286bf8258a54786 "
        "f6543ae6e1da5302"
    ).split(),
    "tests/test_navigation.py": "ce2d62eca309dd6f fef4352db8ac8020 096ffc5debbf56eb 775950b54663aa8a".split(),
    "tests/test_phase3_playback_hotpath.py": "6bbd4ad382eab498 5eae27194fc6091f".split(),
    "tests/test_priority_pause.py": (
        "5cff01f3ac51d742 b371779e4862812a 3f049f77ba0aadcd afbc1611e1e0688b"
    ).split(),
    "tests/test_redaction_sinks.py": "7be86fc5eadd2811".split(),
    "tests/test_sender_scopes.py": "c681a2d5f73c400e e4831d1cceac29a3 ee4183cc0bd712b8".split(),
    "tests/test_settings_atomic.py": (
        "61dbb43a03c66221 936fd9c87fc71d5f 4ab10cd8238d782f 5e8dadc7aaa7588b"
    ).split(),
}

_CODE_SUFFIXES = {".py", ".js", ".mjs"}
_CODE_REFERENCE = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")


_SOURCE_STRING = re.compile(r"""(?P<q>["'\x60])(?:\\.|(?!(?P=q)|\\).)*(?:(?P=q)|$)""")


def _fingerprint(sample):
    return hashlib.sha256(sample.encode("utf-8", errors="replace")).hexdigest()[:16]


def _git(root, *args, data=None):
    return subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout


def _review_fingerprint(lines, index, sample):
    if not sample.startswith("-----BEGIN "):
        return _fingerprint(sample)
    line = lines[index]
    if line.strip() == sample:
        end = sample.replace("BEGIN ", "END ", 1)
        for following in range(index + 1, min(index + 128, len(lines))):
            if lines[following].strip() == end:
                return _fingerprint("\n".join(lines[index:following + 1]))
    return _fingerprint(line)


def _python_name_positions(lines):
    source = iter(line + "\n" for line in lines)
    try:
        for token in tokenize.generate_tokens(lambda: next(source, "")):
            if token.type == tokenize.NAME:
                yield token.start
    except (SyntaxError, tokenize.TokenError):
        pass  # Incomplete source must not turn an unverified value into a code reference.


def _lines(name, payload):
    extension = PurePosixPath(name).suffix
    code = extension in _CODE_SUFFIXES
    reviewed = _REVIEWED_MATCHES.get(name, ())
    fixture_lines = _REVIEWED_FIXTURE_LINES.get(name, ())
    lines = payload.decode("utf-8", errors="replace").splitlines()
    python_names = _python_name_positions(lines) if extension == ".py" else None
    python_position, end_position = (0, 0), (len(lines) + 1, 0)
    for n, line in enumerate(lines, 1):
        for match in _SENDER_TOKEN.finditer(line):
            yield n, "sender-token", match[0]
        for rule, pattern in (("private-path", _PRIVATE_PATH), ("credential-pattern", _CREDENTIAL)):
            for match in pattern.finditer(line):
                if rule == "credential-pattern" and code and match["value"] and not match["quote"]:
                    value = match["value"]
                    suffix = line[match.end():].lstrip()
                    if (_CODE_REFERENCE.fullmatch(value)
                            and (suffix.startswith("(") or "." in value and suffix.startswith((",", "or ")))):
                        if python_names is not None:
                            # A quoted dict key is a string, but its value may be a real name token.
                            value_position = (n, match.start("value"))
                            while python_position < value_position:
                                python_position = next(python_names, end_position)
                            if python_position == value_position:
                                continue
                        elif not any(s.start() < match.start() < s.end() for s in _SOURCE_STRING.finditer(line)):
                            continue
                if (rule == "credential-pattern" and fixture_lines
                        and _fingerprint(line.strip() + "\0" + match[0]) in fixture_lines):
                    continue
                if _review_fingerprint(lines, n - 1, match[0]) not in reviewed:
                    yield n, rule, match[0]
        for pattern in (_IP, _V6):
            for match in pattern.finditer(line):
                addr = match[0]
                if _fingerprint(addr) in reviewed:
                    continue
                try:
                    ip = ipaddress.ip_address(addr)
                except ValueError:
                    continue
                if any(ip in network for network in _LAN):
                    yield n, "private-ip", addr


def findings(name, payload):
    for match in _SENDER_TOKEN.finditer(name):
        yield 0, "sender-token", match[0]
    components = name.replace("\\", "/").split("/")
    if (any(part in {"", ".", ".."} for part in components)
            or any(re.match(r"^[a-z]:", part, re.I) for part in components)):
        yield 0, "unsafe-path", name
    for part in components:
        lower = part.lower()
        if (lower in _SENSITIVE_NAMES or lower.endswith((".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3",
                                                         ".sqlite-wal", ".sqlite3-wal", ".sqlite3-shm", ".pem", ".key", ".pfx"))
                or lower == ".env" or lower.startswith(".env.") and lower != ".env.example"):
            yield 0, "sensitive-filename", part
    if payload is None:
        yield 0, "unscannable-file", name
    else:
        yield from _lines(name, payload)


def _read(path):
    if not path.is_file() or path.is_symlink():
        return None
    with path.open("rb") as stream:
        payload = stream.read(_LIMIT + 1)
    return payload if len(payload) <= _LIMIT else None


def _current(root):
    names = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")
    for raw in sorted(set(names) - {b""}):
        name = raw.decode("utf-8", errors="replace")
        path = root / name
        if not path.resolve().is_relative_to(root):
            yield name, None
        elif path.exists() or path.is_symlink():
            yield name, _read(path)


def _tree(root, ref):
    sha = _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{tree}}").decode("ascii").strip()
    for item in _git(root, "ls-tree", "-r", "-z", "--full-tree", sha).split(b"\0"):
        if not item:
            continue
        header, name = item.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        payload = None
        if mode in {"100644", "100755"} and kind == "blob" and int(_git(root, "cat-file", "-s", oid)) <= _LIMIT:
            payload = _git(root, "cat-file", "blob", oid)
        yield name.decode("utf-8", errors="replace"), payload


def _directory(root):
    for directory, subdirs, names in os.walk(root, followlinks=False):
        parent = Path(directory)
        for name in subdirs[:]:
            child = parent / name
            if name == ".git" or child.is_symlink() or child.is_junction():
                subdirs.remove(name)
                if name != ".git":
                    yield child.relative_to(root).as_posix(), None
        for name in names:
            child = parent / name
            if child != root / ".git":
                yield child.relative_to(root).as_posix(), _read(child)


def _archive(path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for member in archive.infolist():
                if member.is_dir():
                    continue
                mode = stat.S_IFMT(member.external_attr >> 16)
                payload = (archive.read(member) if mode in {0, stat.S_IFREG}
                           and member.file_size <= _LIMIT and not member.flag_bits & 1 else None)
                yield member.filename, payload
    else:
        with tarfile.open(path, "r:*") as archive:
            for member in archive:
                if member.isdir():
                    continue
                payload = None
                if member.isfile() and member.size <= _LIMIT:
                    with archive.extractfile(member) as stream:
                        payload = stream.read()
                yield member.name, payload


def _report(name, n, rule, sample):
    filelabel = name
    if any(pattern.search(name) for pattern in (_PRIVATE_PATH, _CREDENTIAL, _SENDER_TOKEN, _IP, _V6)):
        filelabel = "[redacted-path]"
    print(json.dumps({"path": filelabel, "line": n, "rule": rule,
                      "fingerprint": _fingerprint(sample)},
                     ensure_ascii=True))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--directory", "--dir", type=Path)
    mode.add_argument("--git-tree", "--ref")
    mode.add_argument("--archive", type=Path)
    args = parser.parse_args()
    found = False
    try:
        if args.archive:
            files = _archive(args.archive)
        elif args.directory:
            if not args.directory.is_dir():
                raise OSError()
            files = _directory(args.directory.resolve())
        else:
            root = Path(os.fsdecode(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())).resolve()
            files = _tree(root, args.git_tree) if args.git_tree is not None else _current(root)
        for name, payload in files:
            for n, rule, sample in findings(name, payload):
                _report(name, n, rule, sample)
                found = True
    except (OSError, ValueError, EOFError, RuntimeError, subprocess.SubprocessError,
            zipfile.BadZipFile, tarfile.TarError):
        _report("[input]", 0, "scan-error", "scan-error")
        return 2
    return int(found)


if __name__ == "__main__":
    raise SystemExit(main())
