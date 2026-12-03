import io
import logging
import unittest
from urllib.parse import quote, quote_plus

from app.redaction import (
    SecretRegistry, format_safe_network_event, install_redacting_formatter,
    redact_text, safe_exception, safe_url_summary,
)


class RedactionTests(unittest.TestCase):
    def test_patterns_and_encoded_separators(self):
        cases = [
            ("Set-Cookie: unusual=secret-01; other=secret-02\nContent-Type: text/plain", "secret-01", "secret-02"),
            ("{'CoOkIe': 'unusual=secret-03; x=secret-04', 'other': 'ok'}", "secret-03", "secret-04"),
            ("Authorization: Bearer secret-05", "secret-05"),
            ("proxy-authorization=Basic secret-06", "secret-06"),
            ("https://foo:secret-07@example.test/asset?%6DsToken=secret-08&safe=yes", "secret-07", "secret-08"),
            ("https%3A%2F%2Ffoo%3Asecret-09%40example.test%2F%3Ftoken%3Dsecret-10%26safe%3D1", "secret-09", "secret-10"),
            ('{"signature": "secret-11 with spaces", "odin_tt": "secret-12"}', "secret-11", "secret-12"),
        ]
        for message, *secrets in cases:
            safe = redact_text(message)
            for secret in secrets:
                self.assertNotIn(secret, safe)
        self.assertIn("safe=yes", redact_text(cases[4][0]))

    def test_registry_variants_and_pre_truncation(self):
        registry = SecretRegistry()
        secret = "fixture+/ with space"
        registry.replace([secret])
        for value in (secret, quote(secret, safe=""), quote_plus(secret, safe="")):
            self.assertNotIn(value, redact_text(value, registry=registry))
        self.assertNotIn("fixture", redact_text(secret, registry=registry, max_len=8))
        registry.update(cookies=["unknown=fake-cookie-prefix; extra=other-secret"], proxies=["http://demo:fake-pass@example.test"])
        for value in ("fake-cookie-prefix", "unknown=fake-cookie-prefix", "other-secret", "fake-pass"):
            self.assertNotIn(value, redact_text(value, registry=registry))

    def test_safe_summaries_and_formatter(self):
        url = "https://user:ignored@example.test:443/private/secret?q=raw#frag"
        self.assertEqual(safe_url_summary(url), "https://example.test")
        event = format_safe_network_event("download", method="GET", status=200, host=url,
                                          endpoint="/private/secret", password="discard")
        for value in ("ignored", "private", "discard"):
            self.assertNotIn(value, event)
        self.assertIn("example.test", event)
        self.assertNotIn("fake-error-secret", safe_exception(RuntimeError("token=fake-error-secret")))
        logger = logging.Logger("test")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        install_redacting_formatter(handler, SecretRegistry())
        logger.addHandler(handler)
        try:
            raise ValueError("token=trace-secret")
        except ValueError:
            logger.exception("Bearer %s", "log-secret")
        self.assertIn("ERROR", stream.getvalue())
        self.assertNotIn("trace-secret", stream.getvalue())
        self.assertNotIn("log-secret", stream.getvalue())
