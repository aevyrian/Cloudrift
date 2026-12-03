"""AES-GCM envelopes for serialized settings values, independent of Store."""
import base64
import binascii
import hashlib
import json
import os
import re
import sqlite3
import warnings
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


PROTECTED_SETTING_KEYS = frozenset({"cookie", "cookie_tiktok", "proxy", "proxy_tiktok", "twc_tiktok"})
SECRET_ENCRYPTION_SENTINEL = "_secret_encryption_sentinel"
_PAGES_SCRUBBED = "_secret_encryption_pages_scrubbed"
_ALG = "AES-256-GCM"
_SENTINEL = "cloudrift-settings-encryption-enabled"
_ENVELOPE_FIELDS = frozenset({"v", "alg", "kid", "nonce", "ct"})


class DataKeyConfigError(ValueError):
    pass


class SecretDecryptionError(ValueError):
    pass


@dataclass(frozen=True)
class DataKeyConfig:
    key: bytes = field(repr=False)

    @property
    def kid(self) -> str:
        return hashlib.sha256(self.key).hexdigest()[:32]


def _decode_base64(value: str) -> bytes:
    if not re.fullmatch(r"(?:[A-Za-z0-9+/]+|[A-Za-z0-9_-]+)={0,2}", value):
        raise ValueError("Invalid encoding")
    decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    encoders = (base64.b64encode, base64.urlsafe_b64encode)
    if not any(value in (form, form.rstrip("=")) for form in (encode(decoded).decode() for encode in encoders)):
        raise ValueError("Invalid encoding")
    return decoded


def load_data_key(env_key: str | None, env_key_file: str | None) -> DataKeyConfig | None:
    if env_key is not None and env_key_file is not None:
        raise DataKeyConfigError("Configure only one of APP_DATA_KEY and APP_DATA_KEY_FILE")
    if env_key_file is not None:
        try:
            with Path(env_key_file).open("rb") as stream:
                data = stream.read(67)
            env_key = (data[:-2] if data.endswith(b"\r\n") else data.removesuffix(b"\n")).decode("ascii")
        except (OSError, ValueError):
            raise DataKeyConfigError("Cannot read APP_DATA_KEY_FILE") from None
    if env_key is None:
        return None
    try:
        key = bytes.fromhex(env_key) if re.fullmatch(r"[0-9a-fA-F]{64}", env_key) else _decode_base64(env_key)
        if len(key) != 32:
            raise ValueError("Invalid length")
    except (ValueError, binascii.Error):
        raise DataKeyConfigError("Data key must encode exactly 32 bytes as hex, Base64 or Base64URL") from None
    return DataKeyConfig(key)


def _json_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate envelope fields")
    return obj


class SettingsCipher:
    def __init__(self, config: DataKeyConfig):
        if len(config.key) != 32:
            raise DataKeyConfigError("Data key must be 32 bytes")
        self._aes = AESGCM(config.key)
        self.kid = config.kid

    @staticmethod
    def _aad(field_name: str) -> bytes:
        return f"cloudrift/settings/v1:{field_name}".encode("utf-8")

    @staticmethod
    def is_encrypted_envelope(stored: str) -> bool:
        if not isinstance(stored, str) or not stored.lstrip().startswith("{"):
            return False
        # Reserve the wire shape even if the document was truncated or corrupted.
        if re.match(r'\s*\{\s*"v"\s*:\s*\d+', stored):
            return True
        try:
            obj = json.loads(stored)
        except (ValueError, RecursionError):
            return bool(re.search(r'"(?:alg|kid|nonce|ct)"\s*:', stored))
        return isinstance(obj, dict) and (
            obj.get("alg") == _ALG or len(_ENVELOPE_FIELDS.intersection(obj)) >= 2
        )

    def encrypt_value(self, field_name: str, plaintext: str) -> str:
        nonce = os.urandom(12)
        ct = self._aes.encrypt(nonce, plaintext.encode("utf-8"), self._aad(field_name))
        return json.dumps({"v": 1, "alg": _ALG, "kid": self.kid,
                           "nonce": base64.urlsafe_b64encode(nonce).decode(),
                           "ct": base64.urlsafe_b64encode(ct).decode()}, separators=(",", ":"))

    def decrypt_value(self, field_name: str, stored: str) -> str:
        if not self.is_encrypted_envelope(stored):
            return stored
        try:
            obj = json.loads(stored, object_pairs_hook=_json_object)
            if (set(obj) != _ENVELOPE_FIELDS or type(obj["v"]) is not int or obj["v"] != 1
                    or obj["alg"] != _ALG or obj["kid"] != self.kid):
                raise ValueError("Unsupported envelope")
            nonce = _decode_base64(obj["nonce"])
            ct = _decode_base64(obj["ct"])
            if len(nonce) != 12 or len(ct) < 16:
                raise ValueError("Invalid envelope")
            return self._aes.decrypt(nonce, ct, self._aad(field_name)).decode("utf-8")
        except (ValueError, TypeError, KeyError, InvalidTag, RecursionError):
            raise SecretDecryptionError("Cannot authenticate encrypted settings") from None

    def make_sentinel_envelope(self) -> str:
        return self.encrypt_value(SECRET_ENCRYPTION_SENTINEL, _SENTINEL)

    def verify_sentinel(self, stored: str) -> None:
        if not self.is_encrypted_envelope(stored) or self.decrypt_value(SECRET_ENCRYPTION_SENTINEL, stored) != _SENTINEL:
            raise SecretDecryptionError("Invalid settings encryption sentinel")


@contextmanager
def _settings_transaction(conn: sqlite3.Connection):
    nested = conn.in_transaction
    conn.execute("SAVEPOINT cloudrift_settings_encryption" if nested else "BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("RELEASE cloudrift_settings_encryption" if nested else "COMMIT")
    except BaseException:
        if nested:
            conn.execute("ROLLBACK TO cloudrift_settings_encryption")
            conn.execute("RELEASE cloudrift_settings_encryption")
        elif conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _secret_rows(conn: sqlite3.Connection) -> dict[str, str]:
    keys = (*sorted(PROTECTED_SETTING_KEYS), SECRET_ENCRYPTION_SENTINEL)
    return {key: value for key, value in
            conn.execute(f"SELECT key, value FROM settings WHERE key IN ({','.join('?' for _ in keys)})", keys)}


def migrate_settings_table(conn: sqlite3.Connection, cipher: SettingsCipher | None) -> None:
    """Authenticate and migrate existing serialized SQLite values atomically."""
    if cipher is not None:
        conn.execute("PRAGMA secure_delete=ON")
    with _settings_transaction(conn):
        rows = _secret_rows(conn)
        sentinel = rows.pop(SECRET_ENCRYPTION_SENTINEL, None)
        if cipher is None:
            if sentinel is not None or any(SettingsCipher.is_encrypted_envelope(v) for v in rows.values()):
                raise DataKeyConfigError("Encrypted settings require APP_DATA_KEY or APP_DATA_KEY_FILE")
            warnings.warn("Cloudrift settings use plaintext compatibility mode; configure a data key to encrypt.",
                          RuntimeWarning)
            return
        if sentinel is not None:
            cipher.verify_sentinel(sentinel)
        for key, value in rows.items():
            if cipher.is_encrypted_envelope(value):
                cipher.decrypt_value(key, value)
            elif sentinel is not None:
                raise SecretDecryptionError("Plaintext protected setting found after encryption was enabled")
            else:
                conn.execute("UPDATE settings SET value=? WHERE key=?", (cipher.encrypt_value(key, value), key))
        if sentinel is None:
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)",
                         (SECRET_ENCRYPTION_SENTINEL, cipher.make_sentinel_envelope()))


def scrub_settings_pages(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (_PAGES_SCRUBBED,)).fetchone():
        return
    # Old deletions may predate secure_delete. Rebuild before truncating all pre-migration WAL frames.
    conn.execute("VACUUM")
    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise DataKeyConfigError("Settings encryption cleanup is blocked by another SQLite connection")
    # If cleanup is interrupted, the missing marker makes the next startup retry it.
    with _settings_transaction(conn):
        conn.execute("INSERT OR IGNORE INTO settings VALUES (?, 'true')", (_PAGES_SCRUBBED,))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
