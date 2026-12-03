from rich.console import Console
from rich.text import Text
from rich.traceback import Traceback

from src.custom import (
    PROMPT,
    GENERAL,
    INFO,
    WARNING,
    ERROR,
    DEBUG,
)

__all__ = ["ColorfulConsole"]


class ColorfulConsole(Console):
    def __init__(self, *args, debug: bool = False, log_sanitizer=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.debug_mode = debug
        self.log_sanitizer = log_sanitizer

    def print(self, *args, style=GENERAL, highlight=False, **kwargs):
        if self.log_sanitizer is not None:
            args = tuple(
                "Embedded downloader operation failed" if isinstance(value, Traceback)
                else self.log_sanitizer(value) if isinstance(value, str) else value
                for value in args
            )
            kwargs["markup"] = False
        super().print(*args, style=style, highlight=highlight, **kwargs)

    def _render_buffer(self, buffer):
        rendered = super()._render_buffer(buffer)
        return self.log_sanitizer(rendered) if self.log_sanitizer is not None else rendered

    def print_exception(self, *args, **kwargs):
        if self.log_sanitizer is None:
            return super().print_exception(*args, **kwargs)
        self.error("Embedded downloader operation failed")

    def info(self, *args, highlight=False, **kwargs):
        self.print(*args, style=INFO, highlight=highlight, **kwargs)

    def warning(self, *args, highlight=False, **kwargs):
        self.print(*args, style=WARNING, highlight=highlight, **kwargs)

    def error(self, *args, highlight=False, **kwargs):
        self.print(*args, style=ERROR, highlight=highlight, **kwargs)

    def debug(self, *args, highlight=False, **kwargs):
        if self.debug_mode:
            self.print(*args, style=DEBUG, highlight=highlight, **kwargs)

    def input(self, prompt="", style=PROMPT, *args, **kwargs):
        try:
            if self.log_sanitizer is not None:
                prompt = self.log_sanitizer(prompt)
            return super().input(Text(prompt, style=style), *args, **kwargs)
        except EOFError as e:
            raise KeyboardInterrupt from e
