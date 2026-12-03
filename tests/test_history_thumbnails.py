import base64
import errno
import os
import shutil
import struct
import zlib
from subprocess import CompletedProcess, TimeoutExpired
from types import SimpleNamespace
from unittest import skipIf
from unittest.mock import patch

from app import history_thumbnails
from app.disk_guard import DiskGuard
from tests.test_history_governance import HISTORY, HistoryCase, event


def chunk(kind, content):
    return (struct.pack('>I', len(content)) + kind + content
            + struct.pack('>I', zlib.crc32(kind + content)))


def png(width=3, height=2, tone=60):
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 0, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\x00' + bytes([tone]) * width) * height))
            + chunk(b'IEND', b''))


def png_at_upload_limit():
    small = png()
    text = b'boundary\x00' + b'x' * (49152 - len(small) - 12 - len(b'boundary\x00'))
    return small[:-12] + chunk(b'tEXt', text) + small[-12:]


WEBP = base64.b64decode('UklGRjwAAABXRUJQVlA4IDAAAADQAQCdASoDAAIAAUAmJaACdLoB+AADsAD+8ut//NgVzXPv9//S4P0uD9Lg/9KQAAA=')
SMALL_WEBP = bytes.fromhex('5249464614000000574542505650384c080000002f00000010888808')


def jpeg_segment(marker, payload):
    return bytes((0xff, marker)) + struct.pack('>H', len(payload) + 2) + payload


# Baseline grayscale JPEG with a single flat 8x8 block cropped to 3x2.
JPEG = (b'\xff\xd8' + jpeg_segment(0xdb, b'\x00' + b'\x01' * 64)
        + jpeg_segment(0xc0, struct.pack('>BHHBBBB', 8, 2, 3, 1, 1, 0x11, 0))
        + jpeg_segment(0xc4, (b'\x00\x01' + bytes(16)) + (b'\x10\x01' + bytes(16)))
        + jpeg_segment(0xda, b'\x01\x01\x00\x00\x3f\x00') + b'\x3f\xff\xd9')


def decode_fixture(args, *, input, capture_output, timeout, check):
    """On hosts without a decoder, fake only its process boundary for these known bitmaps."""
    codec = args[args.index('-c:v') + 1]
    if codec == 'webp' and input == SMALL_WEBP:
        return CompletedProcess(args, 0, b'#dimensions 0: 1x1\n0, frame\n', b'')
    if codec == 'png':
        offset = 8
        while offset < len(input):
            size, kind = struct.unpack_from('>I4s', input, offset)
            if kind == b'IDAT':
                try:
                    valid = zlib.decompress(input[offset + 8:offset + 8 + size]) in (
                        (b'\x00' + bytes([tone]) * 3) * 2 for tone in (60, 120))
                except zlib.error:
                    valid = False
                break
            offset += size + 12
        else:
            valid = False
    else:
        valid = {'mjpeg': JPEG, 'webp': WEBP}.get(codec) == input
    return CompletedProcess(args, 0, b'#dimensions 0: 3x2\n0, frame\n', b'') if valid else CompletedProcess(
        args, 1, b'', b'fixture decode failed')


class HistoryThumbnailTests(HistoryCase):
    def setUp(self):
        super().setUp()
        if history_thumbnails.Image is None and shutil.which(self.thumbnails.ffmpeg) is None:
            self.enterContext(patch.object(history_thumbnails, 'shutil',
                                           SimpleNamespace(which=lambda path: path)))
            self.enterContext(patch.object(history_thumbnails, 'subprocess',
                                           SimpleNamespace(run=decode_fixture, TimeoutExpired=TimeoutExpired)))

    def test_absent_decoder_fails_closed(self):
        item = event()
        self.send(item)
        with patch.object(history_thumbnails, 'Image', None), patch.object(
            history_thumbnails, 'shutil', SimpleNamespace(which=lambda _: None),
        ), patch.object(history_thumbnails, 'subprocess', SimpleNamespace(
            run=lambda *args, **kwargs: (_ for _ in ()).throw(FileNotFoundError()),
            TimeoutExpired=TimeoutExpired,
        )):
            self.assertFalse(self.thumbnails.is_available())
            self.assertEqual(self.put(item, png()).status_code, 503)
        self.assertEqual(self.files(), [])

    def test_capability_allows_small_valid_upload_but_rejects_tiny_quota(self):
        for quota in (1, len(SMALL_WEBP) - 1):
            with self.subTest(quota=quota):
                self.thumbnails.max_bytes = quota
                self.assertFalse(self.thumbnails.is_available())
        self.thumbnails.max_bytes = len(SMALL_WEBP)
        item = event()
        self.send(item)
        self.assertTrue(self.thumbnails.is_available())
        self.assertEqual(self.files(), [])
        self.assertEqual(self.put(item, png()).status_code, 507)
        self.assertEqual(self.put(item, SMALL_WEBP).status_code, 200)
        self.assertEqual(self.get(item).content, SMALL_WEBP)

    def test_capability_rejects_existing_shard_that_cannot_create_files(self):
        # Both event IDs hash to ff, distinct from other available shards.
        one = dict(event(), event_id='00000000-0000-4000-8000-000000000030')
        two = dict(event(), event_id='00000000-0000-4000-8000-000000000300')
        self.send(one, two)
        self.assertEqual(self.put(one, png()).status_code, 200)
        shard = self.thumbnails.root / 'ff'
        if os.name == 'nt':
            real_open = history_thumbnails.win_open

            def deny_create(path, **kwargs):
                if path.parent == shard and kwargs.get('flags', 0) & os.O_CREAT:
                    raise PermissionError(errno.EACCES, 'test')
                return real_open(path, **kwargs)

            fault = patch.object(history_thumbnails, 'win_open', deny_create)
        else:
            real_open, shard_stat = os.open, shard.stat()

            def deny_create(path, flags, mode=0o777, *, dir_fd=None):
                if flags & os.O_CREAT and dir_fd is not None and os.path.samestat(os.fstat(dir_fd), shard_stat):
                    raise PermissionError(errno.EACCES, 'test')
                return real_open(path, flags, mode, dir_fd=dir_fd)

            fault = patch.object(os, 'open', deny_create)
        with fault:
            self.assertEqual(self.put(two, png()).status_code, 503)
            self.assertFalse(self.thumbnails.is_available())
        self.assertTrue(self.thumbnails.is_available())
        self.assertEqual(self.get(one).content, png())
        self.assertEqual(self.history()['total'], 2)

    def test_capability_rejects_quota_held_by_pending_cleanup(self):
        full = png_at_upload_limit()
        self.thumbnails.max_bytes = len(full)
        one, two = event(), event()
        self.send(one, two)
        self.assertEqual(self.put(one, full).status_code, 200)
        with self.thumbnails.leases.lease(self.files()[0]):
            response = self.client.delete(self.url(one).removesuffix('/thumbnail'), headers=self.headers)
            self.assertEqual(response.json(), {'deleted': True})
            self.assertEqual(self.put(two, png()).status_code, 507)
            self.assertFalse(self.thumbnails.is_available())
            self.assertEqual(len(self.files()), 1)
        self.assertTrue(self.thumbnails.is_available())
        self.assertEqual(self.put(two, png()).status_code, 200)
        self.assertEqual(self.history()['total'], 1)

    def test_capability_tracks_disk_write_admission(self):
        usage = SimpleNamespace(free=len(SMALL_WEBP) - 1, total=1 << 40)
        thresholds = {f'APP_DISK_{mount}_{level}_MIB': '0'
                      for mount in ('DATA', 'MEDIA') for level in ('LOW', 'RESUME')}
        with patch.dict(os.environ, thresholds):
            self.thumbnails.disk_guard = DiskGuard(self.store.root, self.store.root, usage_probe=lambda _: usage)
        self.assertFalse(self.thumbnails.is_available())
        usage.free = len(SMALL_WEBP)
        self.assertTrue(self.thumbnails.is_available())

    def test_capability_rejects_file_fsync_failure(self):
        self.assertTrue(self.thumbnails.is_available())
        with patch('app.history_thumbnails.fsync_file_and_parent', side_effect=OSError(errno.EIO, 'test')):
            self.assertFalse(self.thumbnails.is_available())
        self.assertEqual(self.files(), [])
        self.assertTrue(self.thumbnails.is_available())

    def test_missing_thumbnail_read_does_not_mask_root_parent_sync_failure(self):
        old, new = event(), event()
        self.send(old, new)
        with self.store.connect() as conn:
            history_thumbnails.HistoryThumbnailStore(self.store.root).put(conn, old['event_id'], png())
        root = self.thumbnails.root
        root.rename(root.with_name('previous-history-thumbnails'))

        with patch.object(self.thumbnails, '_fsync_root_parent', side_effect=OSError(errno.EIO, 'test')):
            self.assertFalse(self.thumbnails.is_available())
            self.assertTrue(root.is_dir())
            self.assertEqual(self.get(old).status_code, 404)
            self.assertEqual((self.thumbnails.is_available(), self.put(new, png()).status_code), (False, 503))
        self.assertEqual(self.files(), [])
        self.assertTrue(self.thumbnails.is_available())
        self.assertEqual(self.put(new, png()).status_code, 200)
        self.assertEqual(self.history()['total'], 2)

    def test_duplicate_put_requires_root_parent_sync_without_replacing_saved_thumbnail(self):
        item = event()
        self.send(item)
        original = png()
        replacement = png(tone=120)
        saved = self.put(item, original)
        self.assertEqual(saved.status_code, 200)
        saved_files = self.files()
        self.thumbnails.disk_guard = DiskGuard(self.store.root, self.store.root)

        for code in (errno.EIO, errno.ENOSPC):
            with self.subTest(errno=code), patch.object(
                self.thumbnails, '_fsync_root_parent', side_effect=OSError(code, 'test'),
            ):
                self.assertEqual(self.put(item, replacement).status_code, 503)

        recovered = self.put(item, replacement)
        self.assertEqual(recovered.status_code, 200)
        self.assertEqual(recovered.json(), saved.json())
        self.assertEqual(self.get(item).content, original)
        self.assertEqual(self.files(), saved_files)

    def test_duplicate_put_syncs_the_parent_handle_opened_for_validation(self):
        item = event()
        self.send(item)
        original, replacement = png(), png(tone=120)
        saved = self.put(item, original)
        self.assertEqual(saved.status_code, 200)
        saved_files = self.files()
        open_directory_tree = history_thumbnails.open_directory_tree
        fsync_root_parent = self.thumbnails._fsync_root_parent
        opened, synced = [], []

        def track_parent(stack, path):
            parent = open_directory_tree(stack, path)
            if path == self.thumbnails.root.parent:
                opened.append(parent)
            return parent

        def sync_parent(parent):
            os.fstat(parent)
            synced.append(parent)
            if fail_sync and parent == opened[0]:
                raise OSError(errno.EIO, 'test')
            fsync_root_parent(parent)

        with patch.object(history_thumbnails, 'open_directory_tree', track_parent), patch.object(
            self.thumbnails, '_fsync_root_parent', sync_parent,
        ):
            for fail_sync, expected in ((True, 503), (False, 200)):
                with self.subTest(fail_sync=fail_sync):
                    opened.clear()
                    synced.clear()
                    response = self.put(item, replacement)
                    self.assertEqual(response.status_code, expected)
                    self.assertEqual(len(opened), 1)
                    self.assertEqual(synced, opened)
                    if not fail_sync:
                        self.assertEqual(response.json(), saved.json())

        self.assertEqual(self.files(), saved_files)
        self.assertEqual(self.get(item).content, original)

    def test_get_requires_root_parent_sync_even_when_writes_are_disabled(self):
        item = event()
        self.send(item)
        original = png()
        self.assertEqual(self.put(item, original).status_code, 200)
        self.thumbnails.max_bytes = 0
        self.assertFalse(self.thumbnails.is_available())
        if os.name != 'nt':
            for directory in (self.thumbnails.root, self.files()[0].parent):
                directory.chmod(0o500)
                self.addCleanup(directory.chmod, 0o700)

        with patch.object(self.thumbnails, '_fsync_root_parent', side_effect=OSError(errno.EIO, 'test')):
            for _ in range(2):
                self.assertEqual(self.get(item).status_code, 503)

        recovered = self.get(item)
        self.assertEqual(recovered.status_code, 200)
        self.assertEqual(recovered.content, original)

    @skipIf(os.name == 'nt', 'POSIX directory fsync')
    def test_capability_rejects_directory_fsync_failure(self):
        item = event()
        self.send(item)
        self.assertEqual(self.put(item, png()).status_code, 200)
        saved = self.files()[0]
        real_fsync = os.fsync
        for directory in (self.thumbnails.root.parent, self.thumbnails.root, saved.parent):
            with self.subTest(directory=directory.name):
                directory_stat = directory.stat()

                def fail_directory_sync(fd):
                    if os.path.samestat(os.fstat(fd), directory_stat):
                        raise OSError(errno.EIO, 'test')
                    real_fsync(fd)

                with patch.object(os, 'fsync', fail_directory_sync):
                    self.assertFalse(self.thumbnails.is_available())
                self.assertEqual(self.files(), [saved])
        self.assertTrue(self.thumbnails.is_available())

    @skipIf(os.name == 'nt', 'POSIX directory permissions')
    def test_read_only_private_directory_still_serves_saved_thumbnail(self):
        item = event()
        self.send(item)
        self.assertEqual(self.put(item, png()).status_code, 200)
        for directory in (self.thumbnails.root, self.files()[0].parent):
            with self.subTest(directory=directory.name):
                directory.chmod(0o500)
                try:
                    self.assertFalse(self.thumbnails.is_available())
                    self.assertEqual(self.put(item, png()).status_code, 503)
                    response = self.get(item)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.content, png())
                    directory.chmod(0o550)
                    self.assertEqual(self.get(item).status_code, 404)
                finally:
                    directory.chmod(0o700)

    def put(self, item, data, **headers):
        return self.client.put(self.url(item), headers={**self.headers, **headers}, content=data)

    def get(self, item):
        return self.client.get(self.url(item), headers=self.headers)

    @staticmethod
    def url(item):
        return f"{HISTORY}/{item['event_id']}/thumbnail"

    def files(self):
        return [path for path in self.thumbnails.root.rglob('*') if path.is_file()]

    def test_validated_bitmap_types_are_served_from_private_endpoint(self):
        self.assertTrue(self.thumbnails.is_available())
        for mime, data in (('image/png', png()), ('image/jpeg', JPEG), ('image/webp', WEBP)):
            with self.subTest(mime=mime):
                item = event()
                self.send(item)
                response = self.put(item, data, **{'Content-Type': 'text/html'})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual((response.json()['width'], response.json()['height']), (3, 2))
                saved = self.get(item)
                self.assertEqual(saved.content, data)
                self.assertEqual(saved.headers['content-type'], mime)
                self.assertEqual(saved.headers['x-content-type-options'], 'nosniff')
                self.assertEqual(saved.headers['cache-control'], 'private, no-store')
                self.assertEqual(saved.headers['content-security-policy'], "default-src 'none'; sandbox")

    def test_excess_body_is_rejected_even_when_length_is_unknown(self):
        item = event()
        self.send(item)
        self.assertEqual(self.put(item, b'x' * 49153).status_code, 413)
        data = iter((b'x' * 24576, b'x' * 24577))
        self.assertEqual(self.put(item, data).status_code, 413)
        self.assertEqual(self.files(), [])

    def test_valid_image_at_exact_upload_limit_is_accepted(self):
        item = event()
        self.send(item)
        image = png_at_upload_limit()
        self.assertEqual(len(image), 49152)
        self.assertEqual(self.put(item, image).status_code, 200)
        self.assertEqual(self.get(item).content, image)

    def test_magic_only_truncated_and_oversized_images_are_rejected(self):
        item = event()
        self.send(item)
        bad = (b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', b'<html>',
               png()[:35], png() + b'<html>', png(4097, 1),
               JPEG[:40] + b'\xff\xd9', WEBP[:35])
        for data in bad:
            with self.subTest(prefix=data[:12], length=len(data)):
                self.assertEqual(self.put(item, data, **{'Content-Type': 'image/png'}).status_code, 422)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.history()['total'], 1)

    def test_early_upload_can_retry_and_different_duplicate_cannot_overwrite(self):
        item = event()
        self.assertEqual(self.put(item, png()).status_code, 404)
        self.assertEqual(self.files(), [])
        self.send(item)
        first = self.put(item, png()).json()
        self.assertEqual(self.put(item, png()).json()['sha256'], first['sha256'])
        self.assertEqual(self.put(item, png(tone=120)).json()['sha256'], first['sha256'])
        self.assertEqual(self.get(item).content, png())
        self.assertEqual(len(self.files()), 1)

    def test_lru_access_prevents_eviction_and_history_survives(self):
        self.thumbnails.max_bytes = len(png()) * 2
        one, two, three = event(), event(), event()
        self.send(one, two, three)
        for item in (one, two):
            self.assertEqual(self.put(item, png()).status_code, 200)
        self.assertTrue(self.thumbnails.is_available())
        self.assertEqual(len(self.files()), 2)
        self.assertEqual(self.get(one).status_code, 200)
        self.assertEqual(self.put(three, png()).status_code, 200)
        self.assertEqual(self.get(two).status_code, 404)
        self.assertEqual(self.get(one).status_code, 200)
        self.assertEqual(self.get(three).status_code, 200)
        self.assertEqual(len(self.files()), 2)
        self.assertEqual(self.history()['total'], 3)

    def test_guard_and_fsync_faults_leave_history_writable(self):
        from pathlib import Path
        from types import SimpleNamespace

        item = event()
        self.send(item)
        self.thumbnails.disk_guard = DiskGuard(self.store.root, self.store.root,
                                               usage_probe=lambda _: SimpleNamespace(free=0))
        self.assertEqual(self.put(item, png()).status_code, 507)
        self.thumbnails.disk_guard = None
        with patch('app.history_thumbnails.fsync_file_and_parent', side_effect=OSError(errno.EIO, 'test')):
            self.assertEqual(self.put(item, png()).status_code, 503)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.send(event()).json(), {'accepted': 1})
        self.assertEqual(self.history()['total'], 2)

    def test_failed_upload_at_quota_preserves_previous_thumbnail(self):
        self.thumbnails.max_bytes = len(png())
        one, two = event(), event()
        self.send(one, two)
        self.assertEqual(self.put(one, png()).status_code, 200)
        with patch('app.history_thumbnails.fsync_file_and_parent', side_effect=OSError(errno.EIO, 'test')):
            self.assertEqual(self.put(two, png()).status_code, 503)
        self.assertEqual(self.get(one).content, png())
        self.assertEqual(self.get(two).status_code, 404)
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(self.history()['total'], 2)

    def test_failed_metadata_write_at_quota_preserves_previous_thumbnail(self):
        self.thumbnails.max_bytes = len(png())
        one, two = event(), event()
        self.send(one, two)
        self.assertEqual(self.put(one, png()).status_code, 200)
        with self.store.connect() as db:
            db.execute('''CREATE TRIGGER fail_thumbnail_insert BEFORE INSERT ON browse_history_thumbnails
                BEGIN SELECT RAISE(ABORT, 'simulated metadata failure'); END''')
        self.assertEqual(self.put(two, png()).status_code, 503)
        self.assertEqual(self.get(one).content, png())
        self.assertEqual(self.get(two).status_code, 404)
        self.assertEqual(len(self.files()), 1)

    def test_committed_eviction_retries_cleanup_and_bounds_pending_bytes(self):
        self.thumbnails.max_bytes = len(png())
        one, two, three = event(), event(), event()
        self.send(one, two, three)
        self.assertEqual(self.put(one, png()).status_code, 200)

        def blocked_cleanup(_):
            with self.store.connect(read_only=True) as db:
                active = db.execute('SELECT event_id FROM browse_history_thumbnails').fetchall()
                self.assertEqual([row[0] for row in active], [two['event_id']])
            raise PermissionError('simulated eviction failure')

        with patch.object(self.thumbnails, '_unlink', side_effect=blocked_cleanup):
            self.assertEqual(self.put(two, png()).status_code, 200)
            self.assertEqual(len(self.files()), 2)
            self.assertEqual(self.put(three, png()).status_code, 507)
            self.assertEqual(len(self.files()), 2)
        self.assertEqual(self.get(one).status_code, 404)
        self.assertEqual(self.get(two).content, png())
        self.assertEqual(self.put(three, png()).status_code, 200)
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(self.get(two).status_code, 404)
        self.assertEqual(self.history()['total'], 3)

    def test_non_directory_cannot_be_advertised_as_available(self):
        self.thumbnails.root.write_bytes(b'not a directory')
        self.assertFalse(self.thumbnails.is_available())
        self.assertEqual(self.send(event()).json(), {'accepted': 1})
        self.assertEqual(self.history()['total'], 1)

    def test_corrupt_bytes_are_never_returned(self):
        item = event()
        self.send(item)
        self.assertEqual(self.put(item, png()).status_code, 200)
        self.files()[0].write_bytes(png(tone=120))
        self.assertEqual(self.get(item).status_code, 404)
        self.assertEqual(self.put(item, png()).status_code, 200)
        self.assertEqual(self.get(item).content, png())

    def test_deletion_detaches_thumbnail_and_retries_failed_physical_cleanup(self):
        one, two = event(), event()
        self.send(one, two)
        self.assertEqual(self.put(one, png()).status_code, 200)
        with patch.object(self.thumbnails, '_unlink', side_effect=PermissionError('test')):
            response = self.client.delete(self.url(one).removesuffix('/thumbnail'), headers=self.headers)
            self.assertEqual(response.json(), {'deleted': True})
            self.assertEqual(self.get(one).status_code, 404)
            self.assertEqual(self.history()['total'], 1)
        self.assertEqual(self.put(two, png()).status_code, 200)
        self.assertEqual(len(self.files()), 1)
        response = self.client.post(HISTORY + '/purge', headers=self.headers, json={'clear_all': True})
        self.assertEqual(response.json(), {'deleted': 1})
        self.assertEqual(self.files(), [])
