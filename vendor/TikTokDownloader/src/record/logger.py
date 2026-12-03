from logging import INFO as INFO_LEVEL
from logging import Formatter, Logger, getLogger
from logging.handlers import RotatingFileHandler
from pathlib import Path
from platform import system
from shutil import move
from threading import RLock
from typing import TYPE_CHECKING

from ..custom import (
    DEBUG,
    ERROR,
    INFO,
    WARNING,
)
from .base import BaseLogger

if TYPE_CHECKING:
    from ..tools import ColorfulConsole


class _RotatingHandler(RotatingFileHandler):
    def emit(self, record):
        # A logging call that raced with close must not reopen a detached file.
        if not self._closed:
            super().emit(record)


class LoggerManager(BaseLogger):
    """日志记录"""

    encode = "UTF-8-SIG" if system() == "Windows" else "UTF-8"
    _handlers = {}
    _handler_lock = RLock()

    def __init__(
        self, main_path: Path, console: "ColorfulConsole", root="", folder="", name="", *, log_sanitizer=None
    ):
        if log_sanitizer is None:
            log_sanitizer = getattr(console, "log_sanitizer", None)
        super().__init__(main_path, console, root, folder, name, log_sanitizer=log_sanitizer)
        self._file_handler = None
        self._log_path = None

    def run(
        self,
        format_="%(asctime)s[%(levelname)s]:  %(message)s",
        filename=None,
    ):
        dir_ = self._root.joinpath(self._folder)
        with self._handler_lock:
            self.compatible(dir_)
            dir_.mkdir(exist_ok=True)
            path = (dir_ / f"{filename or 'TikTokDownloader'}.log").resolve()
            if path == self._log_path:
                return
            self.close()
            if self.log is None:
                self.log = Logger(__name__, INFO_LEVEL)
                self.log.parent = getLogger()
                if self.log_sanitizer is not None:
                    self.log.addFilter(self._sanitize_record)
            if path in self._handlers:
                handler, users = self._handlers[path]
            else:
                handler = _RotatingHandler(path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding=self.encode)
                handler.setFormatter(Formatter(format_, datefmt="%Y-%m-%d %H:%M:%S"))
                users = 0
            self._handlers[path] = handler, users + 1
            self._file_handler, self._log_path = handler, path
            self.log.addHandler(handler)

    def _sanitize_record(self, record):
        record.msg = self._safe(record.getMessage())
        record.args = ()
        record.exc_info = record.exc_text = record.stack_info = None
        return True

    def close(self):
        with self._handler_lock:
            if self._file_handler is None:
                return
            path = self._log_path
            handler, users = self._handlers[path]
            self.log.removeHandler(handler)
            self._file_handler = self._log_path = None
            if users == 1:
                del self._handlers[path]
                handler.close()
            else:
                self._handlers[path] = handler, users - 1

    def info(self, text: str, output=True, **kwargs):
        if output:
            self.console.print(self._safe(text), style=INFO, **kwargs)
        self.log.info(self._safe(text).strip())

    def warning(self, text: str, output=True, **kwargs):
        if output:
            self.console.print(self._safe(text), style=WARNING, **kwargs)
        self.log.warning(self._safe(text).strip())

    def error(self, text: str, output=True, **kwargs):
        if output:
            self.console.print(self._safe(text), style=ERROR, **kwargs)
        self.log.error(self._safe(text).strip())

    def debug(self, text: str, **kwargs):
        if self.DEBUG:
            self.console.print(self._safe(text), style=DEBUG, **kwargs)
            self.log.debug(self._safe(text).strip())

    def compatible(
        self,
        path: Path,
    ):
        if (
            old := self._root.parent.joinpath(self._folder)
        ).exists() and not path.exists():
            move(old, path)
