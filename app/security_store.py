"""SQLite authentication state, independently composable with the library store."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time
from unicodedata import category

from .security import (
    AuthStateCorruptedError, AuthValidationError, KDF_VERSION, ensure_auth_seed,
    generate_scoped_token, hash_admin_key, hash_scoped_secret, load_auth_seed,
    make_display_prefix, parse_scoped_token, validate_admin_key, verify_admin_key,
    verify_scoped_secret,
)


class AuthConflictError(RuntimeError):
    status_code = 409


class AuthNotFoundError(LookupError):
    status_code = 404


@dataclass(frozen=True)
class BootstrapState:
    setup_required: bool
    admin_epoch: int | None = None


_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS admin_credentials (
    id INTEGER PRIMARY KEY CHECK(id=1),
    kdf_version INTEGER NOT NULL,
    salt BLOB NOT NULL,
    verifier BLOB NOT NULL,
    epoch INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    rotated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS scoped_tokens (
    id TEXT PRIMARY KEY,
    secret_hash BLOB NOT NULL,
    display_prefix TEXT NOT NULL,
    name TEXT NOT NULL,
    scope TEXT NOT NULL CHECK(scope='sender'),
    created_at INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked_at INTEGER
);
CREATE INDEX IF NOT EXISTS scoped_tokens_created_idx ON scoped_tokens (created_at DESC, id);
CREATE INDEX IF NOT EXISTS scoped_tokens_revoked_idx ON scoped_tokens (revoked_at);
COMMIT;
"""
_PUBLIC_TOKEN = 'id, display_prefix, name, scope, created_at, last_used_at, revoked_at'


class SecurityStore:
    def __init__(self, db_path: Path, data_dir: Path):
        self.db_path = Path(db_path)
        self.data_dir = Path(data_dir)

    @contextmanager
    def _connect(self, *, write=False, secure_delete=False):
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if secure_delete:
                    db.execute('PRAGMA secure_delete=ON')
                if write:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    @staticmethod
    def _credentials(db):
        return db.execute('SELECT kdf_version,salt,verifier,epoch FROM admin_credentials WHERE id=1').fetchone()

    @staticmethod
    def _legacy(db):
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='settings'").fetchone():
            return None
        try:
            old = {row['key']: json.loads(row['value']) for row in db.execute(
                "SELECT key,value FROM settings WHERE key IN ('access_token','admin_key_set')"
            )}
        except (ValueError, TypeError):
            raise AuthStateCorruptedError('旧版管理员鉴权配置格式无效') from None
        access_token = old.get('access_token', '')
        if not isinstance(access_token, str):
            raise AuthStateCorruptedError('旧版管理员密钥格式无效')
        if not access_token and old.get('admin_key_set') not in (None, False):
            raise AuthStateCorruptedError('旧库标记已初始化，但缺少管理员凭据')
        if access_token:
            try:
                access_token.encode('utf-8')
            except UnicodeError:
                raise AuthStateCorruptedError('旧版管理员密钥编码无效') from None
        return access_token or None

    @staticmethod
    def _has_business_data(db):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        # Booting an unclaimed library writes defaults without creating business data.
        if 'settings' in tables and db.execute(
            """SELECT 1 FROM settings WHERE key NOT IN (
                'access_token', 'admin_key_set', 'library_cursor_generation',
                '_secret_encryption_sentinel', '_secret_encryption_pages_scrubbed',
                'comment_identity_salt', 'comment_accounts_paused', 'comment_accounts_reason',
                'quarterly_schedule_v1'
            ) AND NOT (key='interval_minutes' AND value='129600' AND EXISTS (
                SELECT 1 FROM settings WHERE key='quarterly_schedule_v1' AND value='true'
            )) LIMIT 1"""
        ).fetchone():
            return True
        return any(table in tables and db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone()
                   for table in ('works', 'tasks', 'authors', 'work_aliases', 'favorites', 'browse_history',
                                 'comments', 'comment_jobs', 'comment_assets', 'verified_author_profiles',
                                 'comment_batches', 'comment_batch_items'))

    @staticmethod
    def _insert_admin(db, hashed):
        now = int(time.time())
        db.execute('INSERT INTO admin_credentials VALUES (1, ?, ?, ?, 1, ?, ?)', (*hashed, now, now))

    @staticmethod
    def _check_credentials(row):
        if (type(row['epoch']) is not int or row['epoch'] < 1 or row['kdf_version'] != KDF_VERSION
                or not isinstance(row['salt'], bytes) or not 16 <= len(row['salt']) <= 64
                or not isinstance(row['verifier'], bytes) or len(row['verifier']) != 32):
            raise AuthStateCorruptedError('管理员凭据记录无效或 KDF 版本不受支持')

    def bootstrap(self, preset_token: str | None = None, *, preset_token_loader=None) -> BootstrapState:
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(_SCHEMA)
        pending = hashed = None
        migrated = False
        while True:
            with self._connect(write=True, secure_delete=True) as db:
                existing = self._credentials(db)
                if existing is not None:
                    self._check_credentials(existing)
                    load_auth_seed(self.data_dir)
                    state = BootstrapState(False, existing['epoch'])
                    break

                legacy = self._legacy(db)
                if legacy is None:
                    if self._has_business_data(db):
                        preset = None
                    elif pending is not None and not pending[0]:
                        preset = pending[1]
                    elif preset_token_loader is not None:
                        preset = preset_token_loader()
                    else:
                        preset = validate_admin_key(preset_token) if preset_token else None
                    if preset is None:
                        ensure_auth_seed(self.data_dir)
                        return BootstrapState(True)
                    candidate = (False, preset)
                else:
                    candidate = (True, legacy)
                if candidate == pending:
                    ensure_auth_seed(self.data_dir)
                    self._insert_admin(db, hashed)
                    if legacy is not None:
                        db.execute("DELETE FROM settings WHERE key IN ('access_token','admin_key_set')")
                        migrated = True
                    state = BootstrapState(False, 1)
                    break
            # Derive outside the write transaction and then re-read the legacy value under the lock.
            pending = candidate
            hashed = hash_admin_key(candidate[1])

        if migrated:
            try:
                with self._connect() as db:
                    db.execute('PRAGMA busy_timeout=0')
                    db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            except sqlite3.OperationalError:
                pass  # Another connection may still own a snapshot.
        return state

    @property
    def auth_seed(self) -> bytes:
        return load_auth_seed(self.data_dir)

    def complete_setup(self, new_key: str) -> int:
        with self._connect(write=True) as db:
            if self._credentials(db) is not None:
                raise AuthConflictError('管理员已初始化')
            if self._legacy(db) is not None:
                raise AuthStateCorruptedError('旧版鉴权尚未迁移')
            load_auth_seed(self.data_dir)
            self._insert_admin(db, hash_admin_key(validate_admin_key(new_key)))
        return 1

    def verify_admin(self, raw_key: str) -> int | None:
        with self._connect() as db:
            row = self._credentials(db)
        if row is None or not verify_admin_key(raw_key, row['kdf_version'], row['salt'], row['verifier']):
            return None
        epoch = row['epoch']
        return epoch if self.current_admin_epoch() == epoch else None

    def rotate_admin_key(self, expected_epoch: int, new_key: str) -> int:
        hashed = hash_admin_key(validate_admin_key(new_key))
        with self._connect(write=True) as db:
            row = self._credentials(db)
            if row is None or type(expected_epoch) is not int or row['epoch'] != expected_epoch:
                raise AuthConflictError('管理员密钥代次已变化，请重新登录')
            epoch = expected_epoch + 1
            db.execute('UPDATE admin_credentials SET kdf_version=?,salt=?,verifier=?,epoch=?,rotated_at=? WHERE id=1',
                       (*hashed, epoch, int(time.time())))
        return epoch

    def current_admin_epoch(self) -> int | None:
        with self._connect() as db:
            row = db.execute('SELECT epoch FROM admin_credentials WHERE id=1').fetchone()
            return row['epoch'] if row else None

    def is_setup_required(self) -> bool:
        return self.current_admin_epoch() is None

    @staticmethod
    def _insert_token(db, name, scope, now):
        raw = generate_scoped_token()
        token_id, secret = parse_scoped_token(raw)
        row = db.execute(f'''
            INSERT INTO scoped_tokens(id, secret_hash, display_prefix, name, scope, created_at)
            VALUES (?, ?, ?, ?, ?, ?) RETURNING {_PUBLIC_TOKEN}
        ''', (token_id, hash_scoped_secret(token_id, secret), make_display_prefix(raw), name, scope, now)).fetchone()
        return dict(row), raw

    @classmethod
    def _require_epoch(cls, db, expected_epoch):
        if expected_epoch is not None:
            row = cls._credentials(db)
            if row is None or row['epoch'] != expected_epoch:
                raise AuthConflictError('管理员密钥代次已变化，请重新登录')

    def create_scoped_token(self, name: str, scope: str = 'sender', *, expected_epoch=None) -> tuple[dict, str]:
        if (not isinstance(name, str) or not 1 <= len(name) <= 64
                or any(category(char).startswith('C') for char in name)):
            raise AuthValidationError('令牌名称须含 1–64 个字符，且不能包含控制字符')
        if scope != 'sender':
            raise AuthValidationError('令牌权限范围无效')
        with self._connect(write=True) as db:
            self._require_epoch(db, expected_epoch)
            return self._insert_token(db, name, scope, int(time.time()))

    def list_scoped_tokens(self, limit: int = 50, offset: int = 0) -> tuple[list[dict], int | None]:
        if type(limit) is not int or limit < 1 or type(offset) is not int or not 0 <= offset <= 2**63 - 1:
            raise AuthValidationError('令牌分页参数无效')
        limit = min(limit, 100)
        with self._connect() as db:
            rows = db.execute(f'SELECT {_PUBLIC_TOKEN} FROM scoped_tokens ORDER BY created_at DESC, id LIMIT ? OFFSET ?',
                              (limit + 1, offset)).fetchall()
        return [dict(row) for row in rows[:limit]], offset + limit if len(rows) > limit else None

    def revoke_scoped_token(self, token_id: str, *, expected_epoch=None) -> bool:
        with self._connect(write=True) as db:
            self._require_epoch(db, expected_epoch)
            return bool(db.execute('UPDATE scoped_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL',
                                   (int(time.time()), token_id)).rowcount)

    def rotate_scoped_token(self, token_id: str, *, expected_epoch=None) -> tuple[dict, str]:
        now = int(time.time())
        with self._connect(write=True) as db:
            self._require_epoch(db, expected_epoch)
            existing = db.execute('SELECT name,scope,revoked_at FROM scoped_tokens WHERE id=?', (token_id,)).fetchone()
            if existing is None:
                raise AuthNotFoundError('Sender 令牌不存在')
            if existing['revoked_at'] is not None:
                raise AuthConflictError('Sender 令牌已撤销')
            db.execute('UPDATE scoped_tokens SET revoked_at=? WHERE id=?', (now, token_id))
            return self._insert_token(db, existing['name'], existing['scope'], now)

    def authenticate_scoped_token(self, raw_token: str, *, now: int | None = None) -> dict | None:
        parsed = parse_scoped_token(raw_token)
        if parsed is None:
            return None
        token_id, secret = parsed
        now = int(time.time()) if now is None else now
        with self._connect() as db:
            row = db.execute(f'SELECT {_PUBLIC_TOKEN},secret_hash FROM scoped_tokens WHERE id=?',
                             (token_id,)).fetchone()
            if (row is None or row['revoked_at'] is not None
                    or not verify_scoped_secret(token_id, secret, row['secret_hash'])):
                return None
            last = row['last_used_at']
            if last is None or last <= now - 60:
                db.execute('''UPDATE scoped_tokens SET last_used_at=?
                              WHERE id=? AND revoked_at IS NULL AND (last_used_at IS NULL OR last_used_at<=?)''',
                           (now, token_id, now - 60))
                row = db.execute(f'SELECT {_PUBLIC_TOKEN} FROM scoped_tokens WHERE id=? AND revoked_at IS NULL',
                                 (token_id,)).fetchone()
                return dict(row) if row is not None else None
            result = dict(row)
            del result['secret_hash']
            return result
