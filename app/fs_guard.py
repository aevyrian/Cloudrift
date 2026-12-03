"""Open directory components without following links and keep them pinned for mutation."""
import os
import stat
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path


if os.name == 'nt':
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _create = _kernel.CreateFileW
    _create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _create.restype = wintypes.HANDLE
    _attributes = _kernel.GetFileInformationByHandleEx
    _attributes.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _attributes.restype = wintypes.BOOL
    _set_info = _kernel.SetFileInformationByHandle
    _set_info.argtypes = _attributes.argtypes
    _set_info.restype = wintypes.BOOL
    _close = _kernel.CloseHandle
    _close.argtypes = (wintypes.HANDLE,)
    _close.restype = wintypes.BOOL

    _security = ctypes.WinDLL('advapi32', use_last_error=True)
    _handle, _dword, _ptr, _bool = wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.BOOL

    def _win_function(library, name, result, *arguments):
        function = getattr(library, name)
        function.argtypes, function.restype = arguments, result
        return function

    _process = _win_function(_kernel, 'GetCurrentProcess', _handle)
    _free = _win_function(_kernel, 'LocalFree', _ptr, _ptr)
    _open_token = _win_function(_security, 'OpenProcessToken', _bool, _handle, _dword, _ptr)
    _token_info = _win_function(_security, 'GetTokenInformation', _bool, _handle, ctypes.c_int, _ptr, _dword, _ptr)
    _get_acl = _win_function(_security, 'GetSecurityInfo', _dword, _handle, ctypes.c_int, _dword,
                             _ptr, _ptr, _ptr, _ptr, _ptr)
    _acl_info = _win_function(_security, 'GetAclInformation', _bool, _ptr, _ptr, _dword, ctypes.c_int)
    _get_ace = _win_function(_security, 'GetAce', _bool, _ptr, _dword, _ptr)
    _sid_text = _win_function(_security, 'ConvertSidToStringSidW', _bool, _ptr, _ptr)

    class _Ace(ctypes.Structure):
        _fields_ = [('type', ctypes.c_ubyte), ('flags', ctypes.c_ubyte), ('size', wintypes.WORD),
                    ('mask', _dword), ('sid', _dword)]

    class _RenameInfo(ctypes.Structure):
        _fields_ = [('replace', wintypes.DWORD), ('root', wintypes.HANDLE),
                    ('length', wintypes.DWORD), ('name', wintypes.WCHAR)]


def win_open(path, *, directory=False, flags=os.O_RDONLY, share_delete=False, delete=False, security=False):
    writable = flags & (os.O_WRONLY | os.O_RDWR)
    access = 0xA0 if directory else (0x40000000 if flags & os.O_WRONLY else 0x80000000)
    if flags & os.O_RDWR:
        access |= 0x40000000
    if security:
        access |= 0x20000  # READ_CONTROL for the directory DACL.
    if delete:
        access |= 0x10000  # DELETE, used only for handle-based rename/removal.
    disposition = (1 if flags & os.O_EXCL else 4) if flags & os.O_CREAT else 3
    # In particular, directory handles omit FILE_SHARE_DELETE and pin the checked path.
    handle = _create(str(path), access, 3 | (4 if share_delete else 0), None, disposition,
                     0x00200000 | (0x02000000 if directory else 0), None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = (wintypes.DWORD * 2)()
        if not _attributes(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (info[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or bool(info[0] & stat.FILE_ATTRIBUTE_DIRECTORY) != directory):
            raise ValueError('文件路径不能是重解析点或异常类型')
        return msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_NOINHERIT
                                    | (os.O_RDWR if writable else 0) | (flags & os.O_APPEND))
    except BaseException:
        _close(handle)
        raise


def win_rename_new(fd, target):
    # FileRenameInfo, with ReplaceIfExists=False and an absolute pinned destination.
    name = str(target).encode('utf-16-le')
    offset = _RenameInfo.name.offset
    buffer = ctypes.create_string_buffer(max(ctypes.sizeof(_RenameInfo), offset + len(name) + 2))
    _RenameInfo.from_buffer(buffer).length = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + offset, name, len(name))
    if not _set_info(msvcrt.get_osfhandle(fd), 3, buffer, len(buffer)):
        raise ctypes.WinError(ctypes.get_last_error())


def win_unlink(fd):
    remove = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile
    if not _set_info(msvcrt.get_osfhandle(fd), 4, ctypes.byref(remove), ctypes.sizeof(remove)):
        raise ctypes.WinError(ctypes.get_last_error())


def _sid_string(sid):
    value = ctypes.c_wchar_p()
    if not _sid_text(sid, ctypes.byref(value)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return value.value
    finally:
        _free(value)


@lru_cache(maxsize=1)
def _trusted_windows_sids():
    token = wintypes.HANDLE()
    if not _open_token(_process(), 8, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        _token_info(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        user = ctypes.create_string_buffer(size.value)
        if not _token_info(token, 1, user, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return {_sid_string(ctypes.c_void_p.from_buffer(user)), 'S-1-5-18', 'S-1-5-32-544'}
    finally:
        _close(token)


def private_windows_directory(fd):
    owner, acl, descriptor = (ctypes.c_void_p() for _ in range(3))
    error = _get_acl(msvcrt.get_osfhandle(fd), 1, 5, ctypes.byref(owner), None,
                     ctypes.byref(acl), None, ctypes.byref(descriptor))  # OWNER | DACL
    if error:
        raise ctypes.WinError(error)
    try:
        trusted = _trusted_windows_sids()
        if not owner or not acl or _sid_string(owner) not in trusted:
            return False
        counts = (wintypes.DWORD * 3)()  # ACL_SIZE_INFORMATION
        if not _acl_info(acl, counts, ctypes.sizeof(counts), 2):
            raise ctypes.WinError(ctypes.get_last_error())
        for index in range(counts[0]):
            pointer = ctypes.c_void_p()
            if not _get_ace(acl, index, ctypes.byref(pointer)):
                raise ctypes.WinError(ctypes.get_last_error())
            ace = _Ace.from_address(pointer.value)
            if ace.type == 1:  # Access denied cannot grant another principal write access.
                continue
            if ace.type != 0:
                return False
            if ace.mask & 0x520D0156:  # Generic write/all, MAXIMUM_ALLOWED, delete and write rights.
                # OWNER RIGHTS maps to the verified owner. CREATOR OWNER only inherits.
                sid = _sid_string(pointer.value + _Ace.sid.offset)
                if sid not in trusted and sid != 'S-1-3-4' and not (sid == 'S-1-3-0' and ace.flags & 8):
                    return False
        return True
    finally:
        _free(descriptor)


def mkdir_at(path, parent, mode):
    if os.name == 'nt':
        path.mkdir(mode=mode)
    else:
        os.mkdir(path.name, mode, dir_fd=parent)


def open_directory(stack, path, parent=None, *, create=False, mode=0o700, security=False):
    def open_one():
        if os.name == 'nt':
            return win_open(path, directory=True, security=security)
        return os.open(path if parent is None else path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                       dir_fd=parent)

    try:
        fd = open_one()
    except FileNotFoundError:
        if not create or parent is None:
            raise
        try:
            mkdir_at(path, parent, mode)
        except FileExistsError:
            pass
        fd = open_one()
    stack.callback(os.close, fd)
    return fd


def open_directory_tree(stack, path, *, create=False, security=False):
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('目录路径无效')
    current = Path(path.anchor)
    fd = open_directory(stack, current)
    for name in path.parts[1:]:
        current /= name
        fd = open_directory(stack, current, fd, create=create, security=security and current == path)
    return fd


def private_directory(info):
    return stat.S_ISDIR(info.st_mode) and info.st_ino != 0 and (
        os.name == 'nt' or info.st_uid == os.geteuid() and info.st_mode & 0o777 == 0o700)

@contextmanager
def open_regular_file(path):
    """Pin every parent and open the leaf without following links."""
    path = Path(path).absolute()
    if '..' in path.parts or not path.name or (os.name == 'nt' and ':' in path.name):
        raise ValueError('文件路径无效')
    with ExitStack() as stack:
        parent = open_directory_tree(stack, path.parent)
        if os.name == 'nt':
            fd = win_open(path)
        else:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('文件类型无效')
            yield handle, info
