"""Fail-closed write admission for the two application storage mounts."""
import errno
import math
import os
import shutil
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Literal


MountLabel = Literal['data', 'media']
_MIB = 1024 ** 2
_LABELS = ('data', 'media')
_SPACE_ERRNOS = {errno.ENOSPC, getattr(errno, 'EDQUOT', errno.ENOSPC)}


class DiskLowError(Exception):
    def __init__(self, mount_label: MountLabel, reason_code: str,
                 free_mib: float | None, required_mib: float):
        super().__init__(f'Disk space unavailable ({mount_label}: {reason_code})')
        self.mount_label = mount_label
        self.reason_code = reason_code
        self.free_mib = free_mib
        self.required_mib = required_mib


def _threshold(label, level, default):
    name = f'APP_DISK_{label.upper()}_{level}_MIB'
    try:
        value = float(os.environ.get(name, default))
        byte_count = value * _MIB
        if value < 0 or not math.isfinite(byte_count):
            raise ValueError
        return math.ceil(byte_count)
    except ValueError:
        raise ValueError(f'{name} must be a finite, nonnegative MiB value') from None


def _device(path):
    try:
        if device := path.stat().st_dev:
            return ('device', device)
    except OSError:
        pass
    if os.name == 'nt' and path.drive:
        return ('drive', path.drive.casefold())
    return None


class DiskGuard:
    def __init__(self, data_dir: Path, media_dir: Path, *, usage_probe=shutil.disk_usage):
        self._paths = {'data': Path(data_dir).absolute(), 'media': Path(media_dir).absolute()}
        self._usage_probe = usage_probe
        self._thresholds = {}
        for label, low, resume in (('data', 512, 1024), ('media', 2048, 3072)):
            levels = (_threshold(label, 'LOW', low), _threshold(label, 'RESUME', resume))
            if levels[1] < levels[0]:
                raise ValueError(f'APP_DISK_{label.upper()}_RESUME_MIB must be at least the low watermark')
            self._thresholds[label] = levels
        self._reserved = dict.fromkeys(_LABELS, 0)
        self._lock = RLock()
        self._usage = {}
        self._paused = True
        self._last_triggered_at = None
        self.can_resume()

    def _refresh(self):
        # Resolve on each admission so a mount change cannot strand an old reservation key.
        self._devices = {label: _device(path) for label, path in self._paths.items()}
        for label, path in self._paths.items():
            try:
                usage = self._usage_probe(path)
                if not (type(usage.free) is int and type(usage.total) is int and 0 <= usage.free <= usage.total):
                    raise ValueError
                self._usage[label] = (usage.free, usage.total)
            except Exception:
                self._usage[label] = (None, None)

    def _shares_volume(self, left, right):
        a, b = self._devices[left], self._devices[right]
        # If identity is uncertain, count both reservations rather than double-spend.
        return left == right or a is None or b is None or a[0] != b[0] or a == b

    def _failure(self, *, recovering, label=None, needed_bytes=0):
        for mount in (_LABELS if label is None else (label, 'data' if label == 'media' else 'media')):
            free, _ = self._usage[mount]
            threshold = self._thresholds[mount][recovering]
            want = threshold + sum(self._reserved[other] for other in _LABELS if self._shares_volume(mount, other))
            if label is not None and self._shares_volume(mount, label):
                want += needed_bytes
            if free is None:
                return DiskLowError(mount, 'probe_failed', None, want / _MIB)
            if free < want:
                reason = 'resume_watermark' if recovering else 'low_watermark' if free < threshold else 'insufficient_headroom'
                return DiskLowError(mount, reason, free / _MIB, want / _MIB)
        return None

    def _pause(self):
        if not self._paused or self._last_triggered_at is None:
            self._last_triggered_at = time.time()
        self._paused = True

    @staticmethod
    def _validate(mount_label, needed_bytes):
        if mount_label not in _LABELS or type(needed_bytes) is not int or needed_bytes < 0:
            raise ValueError('Expected data/media and a nonnegative byte count')

    def check_space(self, mount_label: MountLabel, needed_bytes: int = 0) -> None:
        self._validate(mount_label, needed_bytes)
        with self._lock:
            self._refresh()
            if self._paused:
                if failure := self._failure(recovering=True, label=mount_label):
                    self._pause()
                    raise failure
                self._paused = False
            if failure := self._failure(recovering=False, label=mount_label, needed_bytes=needed_bytes):
                self._pause()
                raise failure

    @contextmanager
    def reserve(self, mount_label: MountLabel, expected_bytes: int):
        with self._lock:
            self.check_space(mount_label, expected_bytes)
            self._reserved[mount_label] += expected_bytes
        try:
            yield
        finally:
            with self._lock:
                self._reserved[mount_label] -= expected_bytes

    @staticmethod
    def is_enospc(exc: BaseException) -> bool:
        seen, pending = set(), [exc]
        while pending:
            current = pending.pop()
            if current is None or id(current) in seen:
                continue
            seen.add(id(current))
            if isinstance(current, OSError) and (current.errno in _SPACE_ERRNOS
                                                or getattr(current, 'winerror', None) in (112, 39)):
                return True
            if isinstance(current, sqlite3.Error):
                code = getattr(current, 'sqlite_errorcode', None)
                if code is not None and (code & 0xff) == sqlite3.SQLITE_FULL:
                    return True
                if code is None and str(current).strip().casefold() in ('database or disk is full', 'sqlite_full'):
                    return True
            pending.append(current.__cause__)
            if not current.__suppress_context__:
                pending.append(current.__context__)
        return False

    def record_write_space_error(self, mount_label: MountLabel, exc: BaseException) -> bool:
        self._validate(mount_label, 0)
        if not self.is_enospc(exc):
            return False
        with self._lock:
            self._paused = True
            self._last_triggered_at = time.time()
        return True

    def can_resume(self) -> bool:
        with self._lock:
            self._refresh()
            if not self._paused and self._failure(recovering=False):
                self._pause()
            if self._failure(recovering=True):
                if self._paused:
                    self._pause()
                return False
            self._paused = False
            return True

    def snapshot(self) -> dict:
        with self._lock:
            result = {'disk_low': self._paused, 'last_triggered_at': self._last_triggered_at}
            for label, (free, total) in self._usage.items():
                low, resume = self._thresholds[label]
                result[label] = {'free_mib': None if free is None else free / _MIB,
                                 'total_mib': None if total is None else total / _MIB,
                                 'low_mib': low / _MIB, 'resume_mib': resume / _MIB}
            return result
