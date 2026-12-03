"""Rotate an encrypted Cloudrift database while the service is stopped."""
import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.secret_settings import (
    DataKeyConfigError, SECRET_ENCRYPTION_SENTINEL, SecretDecryptionError,
    SettingsCipher, _secret_rows, _settings_transaction, load_data_key,
)


def rotate_data_key(db: Path, old_cipher: SettingsCipher, new_cipher: SettingsCipher) -> None:
    if old_cipher.kid == new_cipher.kid:
        raise DataKeyConfigError("The replacement key must differ from the old key")
    with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=rw", uri=True)) as conn:
        with _settings_transaction(conn):
            rows = _secret_rows(conn)
            old_cipher.verify_sentinel(rows.pop(SECRET_ENCRYPTION_SENTINEL, ""))
            for key, stored in rows.items():
                if not old_cipher.is_encrypted_envelope(stored):
                    raise SecretDecryptionError("Plaintext protected setting found in encrypted database")
                conn.execute("UPDATE settings SET value=? WHERE key=?", (
                    new_cipher.encrypt_value(key, old_cipher.decrypt_value(key, stored)), key))
            conn.execute("UPDATE settings SET value=? WHERE key=?",
                         (new_cipher.make_sentinel_envelope(), SECRET_ENCRYPTION_SENTINEL))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--old-key-file", required=True)
    parser.add_argument("--new-key-file", required=True)
    args = parser.parse_args()
    try:
        old = SettingsCipher(load_data_key(None, args.old_key_file))
        new = SettingsCipher(load_data_key(None, args.new_key_file))
        rotate_data_key(args.db, old, new)
    except (DataKeyConfigError, SecretDecryptionError, sqlite3.Error, OSError, ValueError):
        print("Data key rotation failed; no database changes committed.", file=sys.stderr)
        return 1
    print("Data key rotation complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
