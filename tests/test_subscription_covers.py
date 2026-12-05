"""The subscriptions-only preview never exports an unbounded local original."""
import struct
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import make_app
from app.subscription_store import record_subscription_ingested


ADMIN = 'Cover-fixture!' + '9'
AUTHOR_KEY = 'sec_uid:CoverFixture'
CAP = 2 * 1024 * 1024


def box(kind, data):
    return struct.pack('>I4s', 8 + len(data), kind) + data


class SubscriptionCoverTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.media = self.root / 'media'
        self.app = make_app(data_dir=self.root / 'data', media_dir=self.media, token=ADMIN,
                            core=object(), watchdog_enabled=False, _environ={})
        self.store = self.app.state.store
        self.client = TestClient(self.app)  # Do not start the downloader, periodic work, or recovery.
        self.addCleanup(self.client.close)
        self.admin = {'Authorization': 'Bearer ' + ADMIN}

    @staticmethod
    def path(serial):
        return f'/api/subscriptions/feed/{serial}/video-preview'

    def save(self, serial, *files, subscribed=True):
        work_id = str(serial)
        self.store.save_work({'id': work_id, 'desc': f'fixture-{serial}', 'nickname': '合成博主',
                              'type': '视频', 'static_cover': 'https://example.invalid/not-a-local-cover.png'}, files)
        if subscribed:
            with self.store.connect() as db:
                db.execute('BEGIN')
                record_subscription_ingested(db, work_id=work_id, author_key=AUTHOR_KEY, author_id=None,
                                             ingested_at=serial, source='subscription')

    def test_feed_hint_and_private_exact_work_transfer(self):
        payload = b'\x1a\x45\xdf\xa3synthetic'
        (self.media / 'one.webm').write_bytes(payload)
        (self.media / 'two.webm').write_bytes(payload + b'not-one')
        self.save(101, 'one.webm')
        self.save(102, 'two.webm', subscribed=False)
        self.save(103, 'only.jpg')
        self.save(104, 'not-present.mp4')
        response = self.client.get('/api/subscriptions/feed', headers=self.admin)
        self.assertEqual(response.status_code, 200)
        rows = {item['work_id']: item for item in response.json()['items']}
        self.assertEqual(rows['101']['video_preview_url'], self.path(101))
        self.assertEqual(rows['101']['author_key'], AUTHOR_KEY)
        self.assertIsNone(rows['103'].get('video_preview_url'))
        self.assertIsNotNone(rows['103']['cover'])
        self.assertNotIn('example.invalid', response.text)
        _, token = self.store.security_store.create_scoped_token('Sender')
        self.assertEqual(self.client.get(self.path(101)).status_code, 401)
        self.assertEqual(self.client.get(self.path(101), headers={'Authorization': 'Bearer ' + token}).status_code, 403)
        self.assertEqual(self.client.get(self.path(101) + '?exp=2000000000&sig=fixture').status_code, 401)
        self.assertEqual(self.client.get(self.path(101) + '?file=two.webm', headers=self.admin).status_code, 404)
        result = self.client.get(self.path(101), headers=self.admin)
        self.assertEqual((result.status_code, result.headers['content-type'], result.content),
                         (200, 'video/webm', payload))
        self.assertIn('no-store', result.headers['cache-control'])
        for serial in (102, 103, 104, 105):
            with self.subTest(serial=serial):
                self.assertEqual(self.client.get(self.path(serial), headers=self.admin).status_code, 404)

    def test_old_feed_index_cannot_select_an_external_or_nonvideo_file(self):
        self.save(111, 'first.webm')
        (self.media / 'other.jpg').write_bytes(b'nothing should be served')
        for path in ('other.jpg', '../outside.mp4', 'https://example.invalid/other.mp4', 'some\\other.mp4'):
            with self.subTest(path=path):
                self.store.save_work({'id': '111', 'type': '视频'}, [path])
                self.assertEqual(self.client.get(self.path(111), headers=self.admin).status_code, 404)

    def test_link_target_is_not_read(self):
        outside = self.root / 'other.webm'
        outside.write_bytes(b'outside media root')
        try:
            (self.media / 'link.webm').symlink_to(outside)
        except OSError:
            self.skipTest('creating a symlink requires Windows developer mode or privileges')
        self.save(112, 'link.webm')
        self.assertEqual(self.client.get(self.path(112), headers=self.admin).status_code, 404)

    def test_mp4_with_front_or_tail_metadata_keeps_sample_offsets_and_caps_response(self):
        ftyp = box(b'ftyp', b'isom\0\0\0\0isom')
        moov = box(b'moov', b'fixture-metadata')
        data = b'original-start' + b'x' * (3 * CAP)
        mdat = box(b'mdat', data)
        for n, before, after in ((121, ftyp + moov, b''), (122, ftyp, moov)):
            with self.subTest(serial=n):
                name = f'{n}.mp4'
                (self.media / name).write_bytes(before + mdat + after)
                self.save(n, name)
                result = self.client.get(self.path(n), headers={**self.admin, 'Range': 'bytes=0-'})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.headers['content-type'], 'video/mp4')
                preview = result.content
                self.assertEqual(len(preview), CAP)
                self.assertEqual(preview[:len(before)], before)
                self.assertEqual(preview[len(before) + 4:len(before) + 8], b'mdat')
                self.assertEqual(preview[len(before) + 8:len(before) + 22], b'original-start')
                self.assertEqual(struct.unpack_from('>I', preview, len(before))[0], CAP - len(before) - len(after))
                self.assertTrue(preview.endswith(after))

        (self.media / 'bad.mp4').write_bytes(box(b'ftyp', b'isom\0\0\0\0isom') + mdat)
        self.save(123, 'bad.mp4')
        self.assertEqual(self.client.get(self.path(123), headers=self.admin).status_code, 404)
