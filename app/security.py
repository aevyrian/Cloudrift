"""Credential primitives and private on-disk state."""

import base64
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import hmac
import os
from pathlib import Path
import re
import stat
from typing import Literal


KDF_VERSION = 1
_SEED = '.auth_seed'
_TOKEN_RE = re.compile(r'crs_v1_([0-9a-f]{32}|[A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})')



class AuthValidationError(ValueError):
    status_code = 422


class AuthStateCorruptedError(RuntimeError):
    pass


def validate_admin_key(key: str) -> str:
    if (not isinstance(key, str) or not re.fullmatch(r'[!-~]{6,20}', key)
            or not re.search(r'[A-Z]', key) or not re.search(r'[a-z]', key)
            or not re.search(r'[^A-Za-z0-9]', key)):
        raise AuthValidationError('管理员密钥需 6–20 位，至少包含一个大写英文字母、一个小写英文字母和一个特殊符号（英文标点），数字可选，不含空白。')
    return key


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _is_canonical_b64(text: str, size: int) -> bool:
    return (len(text) == (size * 8 + 5) // 6
            and bool(re.fullmatch(r'[A-Za-z0-9_-]+', text))
            and _b64(base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))) == text)


def generate_high_entropy_secret(nbytes: int = 32) -> str:
    if type(nbytes) is not int or nbytes < 1:
        raise ValueError('随机字节数须为正整数')
    return _b64(os.urandom(nbytes))


def _scrypt(key: str, salt: bytes) -> bytes:
    return hashlib.scrypt(key.encode('utf-8'), salt=salt, n=2**15, r=8, p=3, dklen=32, maxmem=64 * 1024**2)


def hash_admin_key(key: str) -> tuple[int, bytes, bytes]:
    """Hash exact bytes, including legacy weak keys. Validate new keys before calling."""
    salt = os.urandom(16)
    return KDF_VERSION, salt, _scrypt(key, salt)


def verify_admin_key(key: str, kdf_version: int, salt: bytes, verifier: bytes) -> bool:
    if (type(kdf_version) is not int or kdf_version != KDF_VERSION or not isinstance(key, str)
            or not isinstance(salt, bytes) or not 16 <= len(salt) <= 64
            or not isinstance(verifier, bytes) or len(verifier) != 32):
        return False
    try:
        return hmac.compare_digest(_scrypt(key, salt), verifier)
    except UnicodeEncodeError:
        return False


def load_preset_admin_token(env_token: str | None, env_token_file: str | None) -> str | None:
    if env_token and env_token_file:
        raise AuthValidationError('不能同时配置管理员密钥和管理员密钥文件')
    if env_token_file:
        try:
            with os.fdopen(os.open(env_token_file, os.O_RDONLY | getattr(os, 'O_BINARY', 0)
                                   | getattr(os, 'O_NONBLOCK', 0)), 'rb') as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise OSError
                raw = source.read(4097)
            if len(raw) > 4096:
                raise AuthValidationError('管理员密钥文件超过大小上限')
            env_token = raw.removesuffix(b'\r\n').decode('ascii') if raw.endswith(b'\r\n') else (
                raw.removesuffix(b'\n').decode('ascii'))
        except (OSError, UnicodeError, ValueError) as exc:
            if isinstance(exc, AuthValidationError):
                raise
            raise AuthValidationError('无法读取管理员密钥文件或文件格式无效') from None
        return validate_admin_key(env_token)
    return validate_admin_key(env_token) if env_token else None


def _check_location(path: Path, *, missing_leaf: bool = False) -> None:
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise AuthStateCorruptedError('鉴权状态目录禁止符号链接或重解析点')
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing_leaf:
            return
        raise
    if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise AuthStateCorruptedError(f'鉴权状态文件禁止符号链接或重解析点：{path.name}')
    if os.name != 'nt' and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise AuthStateCorruptedError(f'鉴权状态文件必须由当前用户持有且权限为 0600：{path.name}')


@lru_cache(maxsize=1)
def _windows_sid() -> str:
    import subprocess

    whoami = Path(os.environ['SystemRoot']) / 'System32' / 'whoami.exe'
    output = subprocess.check_output([str(whoami), '/user', '/fo', 'csv', '/nh'],
                                     creationflags=subprocess.CREATE_NO_WINDOW, timeout=5)
    matches = re.findall(rb'S-1-\d+(?:-\d+)+', output)
    if not matches:
        raise AuthStateCorruptedError('无法确认 Windows 当前用户 SID')
    return matches[-1].decode('ascii')


def _open_windows_private(path: Path, *, create: bool) -> int:
    """Open the final component without following reparse points, with a protected DACL at creation."""
    import ctypes as c
    from ctypes import wintypes as t
    import msvcrt

    class SecurityAttributes(c.Structure):
        _fields_ = [('size', t.DWORD), ('descriptor', t.LPVOID), ('inherit', t.BOOL)]

    kernel = c.WinDLL('kernel32', use_last_error=True)
    advapi = c.WinDLL('advapi32', use_last_error=True)

    def bind(dll, name, result, *args):
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = result, args
        return fn

    local_free = bind(kernel, 'LocalFree', t.HLOCAL, t.HLOCAL)
    close = bind(kernel, 'CloseHandle', t.BOOL, t.HANDLE)
    open_file = bind(kernel, 'CreateFileW', t.HANDLE, t.LPCWSTR, t.DWORD, t.DWORD,
                     c.POINTER(SecurityAttributes), t.DWORD, t.DWORD, t.HANDLE)
    stat_file = bind(kernel, 'GetFileInformationByHandleEx', t.BOOL, t.HANDLE, c.c_int, t.LPVOID, t.DWORD)
    from_sddl = bind(advapi, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', t.BOOL,
                     t.LPCWSTR, t.DWORD, c.POINTER(t.LPVOID), c.POINTER(t.DWORD))
    to_sddl = bind(advapi, 'ConvertSecurityDescriptorToStringSecurityDescriptorW', t.BOOL,
                   t.LPVOID, t.DWORD, t.DWORD, c.POINTER(t.LPWSTR), c.POINTER(t.DWORD))
    get_security = bind(advapi, 'GetSecurityInfo', t.DWORD, t.HANDLE, c.c_int, t.DWORD,
                        t.LPVOID, t.LPVOID, t.LPVOID, t.LPVOID, c.POINTER(t.LPVOID))

    sid = _windows_sid()
    descriptor = t.LPVOID()
    attrs = None
    if create:
        aces = ''.join(f'(A;;FA;;;{who})' for who in (sid, 'SY', 'BA'))
        if not from_sddl('O:' + sid + 'D:P' + aces, 1, c.byref(descriptor), None):
            raise c.WinError(c.get_last_error())
        attrs = SecurityAttributes(c.sizeof(SecurityAttributes), descriptor, False)
    try:
        access = (0x40000000 if create else 0x80000000) | 0x20000  # WRITE/READ + READ_CONTROL
        handle = open_file(str(path), access, 7, c.byref(attrs) if attrs else None,
                           1 if create else 3, 0x00200000, None)  # CREATE_NEW/OPEN_EXISTING, OPEN_REPARSE_POINT
        if handle == c.c_void_p(-1).value:
            err = c.get_last_error()
            if err in (2, 3):
                raise FileNotFoundError(path)
            if err in (80, 183):
                raise FileExistsError(path)
            raise c.WinError(err)
    finally:
        if descriptor:
            local_free(descriptor)
    try:
        info = (t.DWORD * 2)()
        if not stat_file(handle, 9, info, c.sizeof(info)):
            raise c.WinError(c.get_last_error())
        if info[0] & 0x410:  # directory or reparse point
            raise AuthStateCorruptedError(f'鉴权状态文件不是普通文件：{path.name}')
        sd, sddl = t.LPVOID(), t.LPWSTR()
        try:
            error = get_security(handle, 1, 5, None, None, None, None, c.byref(sd))
            if error:
                raise c.WinError(error)
            if not to_sddl(sd, 1, 5, c.byref(sddl), None):
                raise c.WinError(c.get_last_error())
            owner = {'S-1-5-18': 'SY', 'S-1-5-32-544': 'BA'}.get(sid, sid)
            match = re.fullmatch(r'O:([^:]+)D:P(?:AI|AR)*((?:\([^()]+\))+)', sddl.value)
            aces = re.findall(r'\(([^()]+)\)', match[2]) if match else ()
            allowed = {sid, 'SY', 'BA', 'S-1-5-18', 'S-1-5-32-544'}
            if (not match or match[1] not in {owner, sid} or not aces
                    or any(not re.fullmatch(r'A;;(?:FA|GA|0x1f01ff);;;[^;]+', ace)
                           or ace.rsplit(';', 1)[1] not in allowed for ace in aces)
                    or not any(ace.rsplit(';', 1)[1] in {owner, sid} for ace in aces)):
                raise AuthStateCorruptedError(f'Windows 鉴权状态文件的所有者或 ACL 不安全：{path.name}')
        finally:
            if sddl:
                local_free(c.cast(sddl, t.HLOCAL))
            if sd:
                local_free(sd)
        fd = msvcrt.open_osfhandle(handle, (os.O_WRONLY if create else os.O_RDONLY) | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    return fd


def _open_private(path: Path, *, create: bool) -> int:
    if os.name == 'nt':
        return _open_windows_private(path, create=create)
    fd = os.open(path, (os.O_WRONLY | os.O_CREAT | os.O_EXCL if create else os.O_RDONLY)
                 | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if create:
            os.fchmod(fd, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise AuthStateCorruptedError(f'鉴权状态文件的所有者或权限不安全：{path.name}')
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_private_secret_file(path: Path, content: bytes, *, exclusive: bool = False) -> None:
    path = Path(path).absolute()
    _check_location(path, missing_leaf=True)
    if exclusive and path.exists():
        raise FileExistsError(path)
    if os.name == 'nt' and path.exists():
        os.close(_open_private(path, create=False))
    tmp = path.with_name(f'.{path.name}.{generate_high_entropy_secret(16)}.tmp')
    try:
        with os.fdopen(_open_private(tmp, create=True), 'wb') as dest:
            dest.write(content)
            dest.flush()
            os.fsync(dest.fileno())
        _check_location(path, missing_leaf=True)
        if not exclusive:
            os.replace(tmp, path)
        elif os.name == 'nt':
            os.rename(tmp, path)  # Windows rename never replaces an existing destination.
        else:
            os.link(tmp, path, follow_symlinks=False)
        if os.name != 'nt':
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def read_private_secret_file(path: Path, *, max_bytes: int = 4096) -> bytes:
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError('状态文件大小上限无效')
    path = Path(path).absolute()
    _check_location(path)
    with os.fdopen(_open_private(path, create=False), 'rb') as source:
        raw = source.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise AuthStateCorruptedError(f'鉴权状态文件超过大小上限：{path.name}')
    return raw


def _ensure_private(path: Path, candidate: bytes, *, max_bytes: int) -> bytes:
    try:
        return read_private_secret_file(path, max_bytes=max_bytes)
    except FileNotFoundError:
        try:
            write_private_secret_file(path, candidate, exclusive=True)
        except FileExistsError:
            pass
        return read_private_secret_file(path, max_bytes=max_bytes)


def load_auth_seed(data_dir: Path) -> bytes:
    """Read an existing seed only, for already initialized databases."""
    try:
        seed = read_private_secret_file(Path(data_dir) / _SEED, max_bytes=32)
    except FileNotFoundError:
        raise AuthStateCorruptedError('已初始化的鉴权状态缺少 .auth_seed') from None
    if len(seed) != 32:
        raise AuthStateCorruptedError('鉴权种子 .auth_seed 长度无效')
    return seed


def ensure_auth_seed(data_dir: Path) -> bytes:
    data_dir = Path(data_dir)
    seed = _ensure_private(data_dir / _SEED, os.urandom(32), max_bytes=32)
    if len(seed) != 32:
        raise AuthStateCorruptedError('鉴权种子 .auth_seed 长度无效')
    return seed


def derive_purpose_key(auth_seed: bytes, purpose: str, admin_epoch: int) -> bytes:
    if not isinstance(auth_seed, bytes) or len(auth_seed) != 32:
        raise ValueError('鉴权种子必须为 32 字节')
    if type(admin_epoch) is not int or not 1 <= admin_epoch <= 2**63 - 1:
        raise ValueError('管理员密钥代次无效')
    if not isinstance(purpose, str) or not re.fullmatch(r'[a-z0-9/-]{1,128}', purpose):
        raise ValueError('派生用途无效')
    root = hmac.digest(b'cloudrift/auth-seed/v1', auth_seed, 'sha256')
    info = b'cloudrift/purpose/v1\0' + admin_epoch.to_bytes(8, 'big') + purpose.encode('ascii') + b'\x01'
    return hmac.digest(root, info, 'sha256')


def generate_scoped_token() -> str:
    return 'crs_v1_' + os.urandom(16).hex() + '.' + generate_high_entropy_secret()


def parse_scoped_token(raw: str) -> tuple[str, str] | None:
    match = _TOKEN_RE.fullmatch(raw) if isinstance(raw, str) else None
    if match is None:
        return None
    token_id, secret = match.groups()
    if (len(token_id) == 22 and not _is_canonical_b64(token_id, 16)) or not _is_canonical_b64(secret, 32):
        return None
    return token_id, secret


def hash_scoped_secret(token_id: str, secret: str) -> bytes:
    return hashlib.sha256(b'cloudrift/scoped-token/v1\0' + token_id.encode('ascii') + b'\0' + secret.encode('ascii')).digest()


def verify_scoped_secret(token_id: str, secret: str, secret_hash: bytes) -> bool:
    return (parse_scoped_token(f'crs_v1_{token_id}.{secret}') is not None
            and isinstance(secret_hash, bytes)
            and hmac.compare_digest(hash_scoped_secret(token_id, secret), secret_hash))


def make_display_prefix(raw: str) -> str:
    parsed = parse_scoped_token(raw)
    if parsed is None:
        raise AuthValidationError('Sender 令牌格式无效')
    return 'crs_v1_' + parsed[0][:8]


@dataclass(frozen=True)
class Principal:
    kind: Literal['admin', 'sender']
    admin_epoch: int
    token_id: str | None = None
    scopes: frozenset[str] = frozenset()

    @property
    def is_admin(self) -> bool:
        return self.kind == 'admin'

    def has_scope(self, scope: str) -> bool:
        return self.is_admin or scope in self.scopes
