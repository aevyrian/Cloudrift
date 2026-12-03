import io
import logging
import tempfile
from contextlib import redirect_stderr, redirect_stdout
import sys
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor/TikTokDownloader"))
from src.tools.console import ColorfulConsole
from src.record import LoggerManager
from app.redaction import SecretRegistry, redact_text


class RedactionSinkTests(unittest.TestCase):
    def test_console_sanitizes_raw_and_encoded_values(self):
        registry = SecretRegistry()
        registry.update(["canary?token"])
        out = io.StringIO()
        console = ColorfulConsole(file=out, log_sanitizer=lambda text: redact_text(text, registry=registry))
        console.print("canary?token canary%3Ftoken")
        self.assertNotIn("canary", out.getvalue())

    def test_vendor_python_rich_and_file_sinks_on_success_and_exception(self):
        cookie, password, token = "cookie/canary+17", "proxy#canary+91", "token?canary/53"
        credentials = [cookie, password, token]
        registry = SecretRegistry()
        registry.update([token], cookies=["sessionid=" + cookie],
                        proxies=["socks5://tester:" + quote(password, safe="") + "@8.8.4.4:1080"])
        sanitizer = lambda text: redact_text(text, registry=registry)
        stdout, stderr, python_log = io.StringIO(), io.StringIO(), io.StringIO()
        line = " ".join(credentials + [quote(value, safe="") for value in credentials])
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(stdout), redirect_stderr(stderr):
            root = Path(temp)
            console = ColorfulConsole(log_sanitizer=sanitizer)
            error_console = ColorfulConsole(stderr=True, log_sanitizer=sanitizer)
            logger = LoggerManager(root, console, log_sanitizer=sanitizer)
            logger.run(filename="captured")
            handler = logging.StreamHandler(python_log)
            logging.getLogger().addHandler(handler)
            try:
                logger.info("Success " + line)
                error_console.warning("Failure " + line)
                try:
                    raise RuntimeError(line)
                except RuntimeError:
                    logger.log.exception("Exception %s", line, stack_info=True)
                    error_console.print_exception(show_locals=True)
                log_text = next(root.rglob("captured.log")).read_text(encoding="utf-8-sig")
            finally:
                logger.close()
                logging.getLogger().removeHandler(handler)
        for output in (stdout.getvalue(), stderr.getvalue(), python_log.getvalue(), log_text):
            self.assertTrue(output.strip())
            self.assertNotIn("Traceback", output)
            self.assertNotIn("canary", output)
        self.assertIn("Success", log_text)
        self.assertIn("Failure", stderr.getvalue())
        self.assertIn("Exception", python_log.getvalue())
