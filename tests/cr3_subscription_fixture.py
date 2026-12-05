"""Offline subscription fixture: real acquisition/extraction/queue/store and loopback API.

The fixture substitutes just HTTP page payloads, share landing and media transfers.
It never starts the real application lifespan or creates any upstream client.
"""

import asyncio
from base64 import b64decode
from contextlib import nullcontext
from pathlib import Path
import struct
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import zlib

from app.core import Core
from app.main import make_app

AUTHOR_A, AUTHOR_B, AUTHOR_SHORT = 'CR3Fixture_A', 'CR3Fixture_B', 'CR3Fixture_Short'
SHORT_LINK = 'https://v.douyin.com/CR3FixtureOnly/'
PUBLISHED = 1733020200
RUN_AT = 1733020200  # 10:30 in the existing Beijing scheduler window.
CURSOR = PUBLISHED * 1000
ADMIN = ''.join(('LocalFix', 'CrThree', '!29Q'))
FIRST_COUNT = 32
# Single 120 × 64 VP8 frame synthesized from two solid canvas colors, no source video.
SYNTHETIC_WEBM = b64decode(
    'GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibUKHgQJChYECGFOAZ0DtFUmpZqYq17GDD0JATYCHZml4dHVyZVdB'
    'h2ZpeHR1cmVEiYhAWQAAAAAAABZUrmubrpnXgQFzxYEBg4EBhoVWX1ZQOOCGsIF4uoFAH0O2dUCc54EAo0CWgQAAgN'
    'AGAJ0BKngAQAA+nU6hSyWkoyGoCACwE4llANYt7D1f8AAMJBvvvUm7E1uNzXDj0XrjCWCVxhxLItlKi+R0AAD+bXR7'
    '4UoxSPxg/611q24FbaCSEAczsd5x7lvtKRX77zw3lGVoHZKumT4ZFlZgreVaJXg2fI2U/7kwcZG+QNdTQPQVEB2g'
    'mq2KC3/HGgAAAAAA'
)


def synthetic_png(width, height):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    data = zlib.compress((b'\0' + b'\0\x80\x80' * width) * height)
    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', data) + chunk(b'IEND', b'')

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'vendor' / 'TikTokDownloader'))
from src.application.main_server import APIServer
from src.extract.extractor import Extractor
from src.interface.account import Account
from src.tools.cleaner import Cleaner


def profile(author):
    return f'https://www.douyin.com/user/{author}'


def work_id(serial):
    return str(7000000000000000000 + serial)


def raw_work(serial, author, *, video=False):
    uid = {AUTHOR_A: '10001', AUTHOR_B: '10002', AUTHOR_SHORT: '10003'}[author]
    work = {
        'aweme_id': work_id(serial), 'desc': f'合成作品 {serial}', 'create_time': PUBLISHED,
        'author': {'uid': uid, 'sec_uid': author, 'nickname': author},
    }
    if video:
        work['video'] = {'duration': 100, 'bit_rate': [{'FPS': 1, 'bit_rate': 5120, 'play_addr': {
            'data_size': len(SYNTHETIC_WEBM), 'height': 64, 'width': 120,
            'url_list': ['https://media.example.invalid/synthetic.webm'],
        }}]}
    else:
        work['images'] = [{'url_list': ['https://media.example.invalid/synthetic.jpg'] * 3}]
    return work


def pages_by(author, pages):
    return {
        (author, 0 if not i else CURSOR - i + 1): {
            'status_code': 0, 'aweme_list': rows, 'max_cursor': CURSOR - i,
            'has_more': int(i < len(pages) - 1),
        }
        for i, rows in enumerate(pages)
    }


class SyntheticSubscriptions:
    def __init__(self, root, *, render_media=False):
        self.root = root
        self.pages = {}
        self.requests = []
        self.transfers = []
        self.fail_ids = set()
        self.render_media = render_media
        self.landing = AUTHOR_SHORT
        self.core = Core(root / 'data', root / 'media')
        self.core.start = AsyncMock(side_effect=AssertionError('synthetic fixture must not start upstream'))
        self.core.ready = True
        self.core.egress_gateway = SimpleNamespace(resolve_share_url=self.resolve_share)
        self.core.download = self.download
        self.core._download = self.write_media
        self.detail_refreshes = []
        self.parser = APIServer.__new__(APIServer)
        self.core.parser = self.parser
        params = Mock(
            headers={}, CLEANER=Cleaner(), download=True, original_quality=False,
            date_format='%Y-%m-%d %H:%M:%S', max_retry=0, max_pages=1,
            egress_gateway=None, egress_purposes=None, egress_denied=(), egress_network_errors=(),
        )
        self.parser.parameter = params
        self.parser.logger = params.logger
        self.parser.console = params.console
        self.parser.extractor = Extractor(params)
        self.parser.handle_detail = self.detail
        self.parser.cache = SimpleNamespace(has_cache=AsyncMock(return_value=None))
        self.parser.record = Mock()
        self.parser.record.run.return_value = (root, {}, lambda *_args, **_kw: nullcontext(AsyncMock()))
        self.app = make_app(root / 'data', root / 'media', token=ADMIN, core=self.core, _environ={})
        self.store = self.app.state.store
        self.service = self.app.state.service

    async def resolve_share(self, link):
        if link != SHORT_LINK:
            raise AssertionError('unexpected share fixture')
        return profile(self.landing)

    async def download(self, item):
        work = item['id']
        self.transfers.append((work, item['sec_uid'], bool(item['downloads'])))
        return await Core.download(self.core, item)

    async def detail(self, target):
        work = target.detail_id
        self.detail_refreshes.append(work)
        author, = {owner for work_id_, owner, _ in self.transfers if work_id_ == work}
        return SimpleNamespace(data={'id': work, 'type': '图集', 'sec_uid': author,
                                     'downloads': ['https://media.example.invalid/renewed.jpg']})

    async def write_media(self, item):
        work = item['id']
        if work in self.fail_ids:
            raise RuntimeError('合成文件传输失败')
        name = f'作品/{work}/{work}_1.jpg'
        payload = b'cloudrift synthetic media'
        if self.render_media and work in (work_id(2), work_id(FIRST_COUNT)):
            name, payload = f'作品/{work}/{work}.webm', SYNTHETIC_WEBM
        elif self.render_media and work in (work_id(1), work_id(FIRST_COUNT - 1)):
            name = f'作品/{work}/{work}_1.png'
            payload = synthetic_png(16384, 96) if work == work_id(1) else synthetic_png(96, 16384)
        dest = self.core.media_root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return [name]

    async def process(self, at):
        async def request(_account, _url, *, params, data, method, headers, finished):
            key = (params['sec_user_id'], params['max_cursor'])
            self.requests.append(key)
            if key not in self.pages or method != 'GET' or not finished:
                raise AssertionError(f'unexpected upstream fixture request {key}')
            return self.pages[key]

        with patch.object(Account, 'request_data', request), \
             patch.object(Account, 'progress_object', lambda _account: nullcontext(Mock())), \
             patch('app.job_service.time.time', return_value=at), \
             patch('app.job_service.secrets.randbelow', return_value=0):
            return await self.service.process_one()

    def schedule(self, at, author_id):
        self.store.patch_author(author_id, next_check=at)
        with patch('app.job_service.time.time', return_value=at):
            self.service.schedule()

    async def seed_catalog(self):
        self.store.save_author('fixture-a', profile(AUTHOR_A), AUTHOR_A, True, 4320)
        self.store.save_author('fixture-b', profile(AUTHOR_B), AUTHOR_B, True, 4320)
        self.store.patch_author('fixture-a', next_check=RUN_AT + 7200)
        self.store.patch_author('fixture-b', next_check=RUN_AT + 7200)
        first = [raw_work(i, AUTHOR_A, video=self.render_media and i == 2) for i in range(1, 19)]
        second = [first[-1], *[raw_work(i, AUTHOR_A) for i in range(19, FIRST_COUNT)]]
        self.pages = pages_by(AUTHOR_A, [first, second])
        self.schedule(RUN_AT, 'fixture-a')
        assert await self.process(RUN_AT)
        self.pages = pages_by(AUTHOR_B, [[raw_work(FIRST_COUNT, AUTHOR_B, video=self.render_media)]])
        self.schedule(RUN_AT + 600, 'fixture-b')
        assert await self.process(RUN_AT + 600)

    async def advance_catalog(self):
        at = RUN_AT + 1200
        self.pages = pages_by(AUTHOR_A, [
            [raw_work(i, AUTHOR_A) for i in range(101, 119)],
            [raw_work(i, AUTHOR_A) for i in range(119, 132)],
        ])
        self.schedule(at, 'fixture-a')
        assert await self.process(at)

    def close(self):
        self.app.state.media_lookup.close()


async def run_server():
    import tempfile
    import uvicorn

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                print(self.servers[0].sockets[0].getsockname()[1], flush=True)

    with tempfile.TemporaryDirectory(prefix='cloudrift-cr3-browser-') as directory:
        fixture = SyntheticSubscriptions(Path(directory), render_media=True)
        try:
            await fixture.seed_catalog()
            server = Server(uvicorn.Config(fixture.app, host='127.0.0.1', port=0, lifespan='off',
                                           proxy_headers=False, log_level='warning', access_log=False,
                                           timeout_graceful_shutdown=4))
            media_offset = 0
            media_clock = SimpleNamespace(time=lambda: time.time() + media_offset, monotonic=time.monotonic)

            async def control():
                nonlocal media_offset
                while line := await asyncio.to_thread(sys.stdin.buffer.readline):
                    if line.strip() == b'advance':
                        await fixture.advance_catalog()
                        print('advanced', flush=True)
                    elif line.strip() == b'expire-signatures':
                        media_offset += 601
                        print('media-time-advanced', flush=True)
                    else:
                        raise AssertionError('unsupported fixture command')
                server.should_exit = True

            task = asyncio.create_task(control())
            try:
                # Move only the actual media signer/verifier clock, not authentication or scheduling.
                with patch('app.media_routes.time', media_clock), patch('app.media_signing.time', media_clock):
                    await server.serve()
            finally:
                await task
        finally:
            fixture.close()


if __name__ == '__main__':
    asyncio.run(run_server())
