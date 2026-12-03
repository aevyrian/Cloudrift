import asyncio
import csv
import hashlib
import importlib.util
import io
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

from curl_cffi.requests import Headers

from app import net_guard
from app.net_guard import EgressGateway, GuardedResponse


class CommentAssetsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('app.comment_assets'), 'offline assets/export helper is missing')
        from app import comment_assets
        self.assets = comment_assets
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def snapshot(self):
        return {'work_id': '1234567890123456789', 'source_url': 'https://secret/?token=private',
                'status': {'operation': 'finished', 'integrity': 'partial', 'total': 2, 'replies': 1},
                'items': [{'id': '9876543210987654321', 'root_id': '', 'nickname': '=cmd',
                           'text': '\t+formula\n"emoji😀"', 'source_url': 'https://secret/?token=private',
                           'attachments': [{'id': 1, 'status': 'saved', 'kind': 'image',
                                            'relative_path': 'comment-assets/one.png', 'source_url': 'https://secret/?token=private'}]},
                          {'id': '2', 'root_id': '9876543210987654321', 'reply_to_id': 'missing',
                           'text': 'reply', 'attachments': [{'id': 2, 'status': 'pending', 'source_url': 'https://secret/?token=private'}]}]}

    def local_image(self):
        path = self.root / 'comment-assets' / 'one.png'
        path.parent.mkdir()
        path.write_bytes(b'\x89PNG\r\n\x1a\ncontent')
        return path

    async def test_exports_whitelist_ids_csv_and_zip_missing_manifest(self):
        self.local_image()
        original = self.snapshot()
        for fmt in ('json', 'csv', 'zip'):
            output, mime, filename = self.assets.export_snapshot(original, self.root, fmt)
            self.assertTrue(filename.endswith('.' + fmt))
            self.assertTrue(mime)
            with output:
                if fmt == 'zip':
                    with zipfile.ZipFile(output) as archive:
                        payload = archive.read('comments.json')
                        self.assertEqual(archive.read('assets/one.png'), b'\x89PNG\r\n\x1a\ncontent')
                        self.assertIn('missing', archive.read('README.txt').decode())
                        self.assertEqual(len(archive.namelist()), 4)
                else:
                    payload = output.read()
            self.assertNotIn(b'token=private', payload)
            self.assertNotIn(b'source_url', payload)
            if fmt in ('json', 'zip'):
                doc = json.loads(payload)
                self.assertEqual(doc['format_version'], 1)
                self.assertEqual(doc['items'][0]['id'], '9876543210987654321')
                self.assertEqual(doc['items'][1]['root_id'], '9876543210987654321')
                self.assertEqual(doc['status']['total'], 2)
            else:
                self.assertTrue(payload.startswith(b'\xef\xbb\xbf'))
                rows = list(csv.DictReader(io.StringIO(payload.decode('utf-8-sig'))))
                self.assertEqual(rows[0]['nickname'], "'=cmd")
                self.assertEqual(rows[0]['text'], "'\t+formula\n\"emoji😀\"")
        self.assertEqual(original, self.snapshot())

    async def test_path_requires_saved_and_rejects_traversal_and_symlink(self):
        path = self.local_image()
        self.assertEqual(self.assets.asset_path(self.root, {'status': 'saved', 'relative_path': 'comment-assets/one.png'}), path)
        for relative in ('../outside', 'comment-assets/../outside', 'comment-assets\\one.png', '/etc/passwd', 'C:/Windows/win.ini'):
            with self.subTest(relative=relative), self.assertRaises(RuntimeError):
                self.assets.asset_path(self.root, {'status': 'saved', 'relative_path': relative})
        with self.assertRaises(RuntimeError):
            self.assets.asset_path(self.root, {'status': 'pending', 'relative_path': 'comment-assets/one.png'})
        link = path.parent / 'link.png'
        try:
            link.symlink_to(path)
        except OSError:
            pass
        else:
            with self.assertRaises(RuntimeError):
                self.assets.asset_path(self.root, {'status': 'saved', 'relative_path': 'comment-assets/link.png'})

    async def test_download_rejects_unknown_and_private_dns_without_network(self):
        seen = []
        gateway = self.fixture_gateway([], seen, resolver=lambda *_: ['127.0.0.1'])
        for url in ('http://p1.douyinpic.com/a', 'https://localhost/a', 'https://p1.douyinpic.com.evil.test/a',
                    'https://user:password@p1.douyinpic.com/a', 'https://p1.douyinpic.com:444/a',
                    'https://p1.douyinpic.com/a'):
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                await self.assets.download_asset(url, self.root, 100, gateway=gateway)
        self.assertEqual(seen, [])
        self.assertFalse((self.root / 'comment-assets').exists())

    async def test_injected_gateway_downloads_comment_images_without_reusing_its_proxy_or_cookie(self):
        png = b'\x89PNG\r\n\x1a\ncontent'
        calls = []

        @asynccontextmanager
        async def transport(hop):
            calls.append(hop)
            yield GuardedResponse(200, Headers({'content-type': 'image/png'}), hop.target.url, png)

        gateway = EgressGateway(transport=transport, resolver=lambda *_: ['8.8.8.8'],
                                proxy_url='socks5://8.8.4.4:1080')
        result = await self.assets.download_asset('https://p1.douyinpic.com/a', self.root, 100, gateway=gateway)
        self.assertEqual((self.root / result['relative_path']).read_bytes(), png)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0].proxy)
        self.assertNotIn('Cookie', calls[0].headers)

    def fixture_gateway(self, responses, seen, *, resolver=lambda *_: ['93.184.216.34']):
        @asynccontextmanager
        async def transport(hop):
            seen.append(hop)
            status, headers, chunks = responses.pop(0)
            async def body():
                for chunk in chunks:
                    yield chunk
            yield GuardedResponse(status, Headers(headers), hop.target.url, _body=body())
        return EgressGateway(transport=transport, resolver=resolver)

    async def test_download_pins_public_dns_and_saves_by_content_hash_without_credentials(self):
        png = b'\x89PNG\r\n\x1a\ncontent'
        seen = []
        response = [(200, {'content-type': 'image/png'}, [png[:4], png[4:]])]
        gateway = self.fixture_gateway(response, seen)
        with patch.object(self.assets, 'EgressGateway', return_value=gateway):
            result = await self.assets.download_asset('https://p1.douyinpic.com/a?signature=secret', self.root, 100)
        self.assertEqual((self.root / result['relative_path']).read_bytes(), png)
        self.assertEqual(result['bytes'], len(png))
        self.assertIn(result['sha256'], result['relative_path'])
        self.assertEqual(len(seen), 1)
        hop = seen[0]
        self.assertEqual((hop.target.host, hop.target.port, hop.ip), ('p1.douyinpic.com', 443, '93.184.216.34'))
        self.assertGreater(hop.timeout, 0)
        self.assertLessEqual(hop.timeout, 15)
        self.assertEqual(hop.max_bytes, 100)
        self.assertNotIn('Cookie', hop.headers)
        self.assertNotIn('Authorization', hop.headers)
        self.assertFalse(list((self.root / 'comment-assets').glob('*.tmp')))

    async def test_download_rejects_bad_magic_redirect_and_quota_and_cleans_partial(self):
        cases = [([(200, {'content-type': 'image/png'}, [b'<svg>bad</svg>'])], 100, RuntimeError),
                 ([(200, {'content-type': 'image/png'}, [b'\x89PNG\r\n\x1a\n', b'x' * 10])], 10, self.assets.AssetLimit),
                 ([(302, {'location': 'https://127.0.0.1/a'}, [])], 100, RuntimeError),
                 ([(200, {'content-type': 'image/png', 'content-length': str(21 * 1024 * 1024)}, [])], 30 * 1024 * 1024, RuntimeError)]
        for responses, remaining, error in cases:
            with self.subTest(responses=responses):
                with self.assertRaises(error) as caught:
                    await self.assets.download_asset('https://p1.douyinpic.com/a?signature=secret', self.root, remaining,
                                                     gateway=self.fixture_gateway(responses, []))
                self.assertNotIn('secret', str(caught.exception))
                self.assertFalse(list(self.root.rglob('*.tmp')))

    async def test_existing_attachment_is_reused_only_when_bytes_match(self):
        png = b'\x89PNG\r\n\x1a\ncontent'
        sha256 = hashlib.sha256(png).hexdigest()
        relative = f'comment-assets/{sha256}.png'
        existing = self.root / relative
        existing.parent.mkdir()
        for original in (png, b'\x89PNG\r\n\x1a\nchanged', png + b'extra'):
            with self.subTest(original=original):
                existing.write_bytes(original)
                info = existing.stat()
                response = [(200, {'content-type': 'image/png'}, [png])]
                download = self.assets.download_asset('https://p1.douyinpic.com/a', self.root, 100,
                                                      gateway=self.fixture_gateway(response, []))
                if original == png:
                    self.assertEqual(await download, {'relative_path': relative, 'sha256': sha256, 'bytes': len(png)})
                else:
                    with self.assertRaises(RuntimeError):
                        await download
                self.assertEqual(existing.read_bytes(), original)
                self.assertTrue(os.path.samestat(info, existing.stat()))
                self.assertEqual(list((self.root / 'comment-assets-staging').iterdir()), [])

    async def test_disk_failure_is_distinct_and_does_not_expose_paths(self):
        self.assertTrue(hasattr(self.assets, 'AssetStorageError'), 'disk errors must stop collection')
        response = [(200, {'content-type': 'image/png'}, [b'\x89PNG\r\n\x1a\ncontent'])]
        with patch.object(Path, 'open', side_effect=OSError('secret private filesystem path')):
            with self.assertRaises(self.assets.AssetStorageError) as caught:
                await self.assets.download_asset('https://p1.douyinpic.com/a', self.root, 100,
                                                 gateway=self.fixture_gateway(response, []))
            self.assertNotIn('secret', str(caught.exception))

    async def test_timeout_removes_partial_file_and_redirects_revalidate_dns(self):
        seen = []
        response = [(302, {'location': 'https://p2.douyinpic.com/b'}, []),
                    (200, {'content-type': 'image/png'}, [b'\x89PNG\r\n\x1a\ncontent'])]
        resolver = Mock(side_effect=[['93.184.216.34'], ['10.0.0.1']])
        with self.assertRaises(RuntimeError):
            await self.assets.download_asset('https://p1.douyinpic.com/a', self.root, 100,
                                             gateway=self.fixture_gateway(response, seen, resolver=resolver))
        self.assertEqual(len(seen), 1)
        self.assertEqual(resolver.call_count, 2)
        self.assertFalse(list(self.root.rglob('*.tmp')))
        wait_for = asyncio.wait_for
        async def brief_wait(awaitable, timeout):
            self.assertEqual(timeout, 15)
            return await wait_for(awaitable, .01)
        async def slow_body():
            yield b'\x89PNG\r\n\x1a\n'
            await asyncio.sleep(.1)
        @asynccontextmanager
        async def slow_transport(hop):
            yield GuardedResponse(200, Headers({'content-type': 'image/png'}), hop.target.url, _body=slow_body())
        gateway = EgressGateway(transport=slow_transport, resolver=lambda *_: ['93.184.216.34'])
        with patch.object(self.assets.asyncio, 'wait_for', brief_wait):
            with self.assertRaises(RuntimeError):
                await self.assets.download_asset('https://p1.douyinpic.com/a', self.root, 100, gateway=gateway)
        self.assertFalse(list(self.root.rglob('*.tmp')))

    async def test_real_curl_aborts_announced_and_unannounced_oversize_and_timeout(self):
        openssl = shutil.which('openssl') or r'C:\Program Files\Git\usr\bin\openssl.exe'
        if not Path(openssl).is_file():
            self.skipTest('openssl is needed for the local trusted TLS fixture')
        cert, key = self.root / 'cert.pem', self.root / 'key.pem'
        subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(key),
                        '-out', str(cert), '-days', '1', '-subj', '/CN=p1.douyinpic.com',
                        '-addext', 'subjectAltName=DNS:p1.douyinpic.com'], check=True, capture_output=True)
        sent, done = {}, {}
        png = b'\x89PNG\r\n\x1a\ncontent'
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                path = self.path
                sent[path] = 0
                done[path] = threading.Event()
                try:
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/png')
                    if path != '/unknown':
                        self.send_header('Content-Length', str(64 * 1024 * 1024 if path == '/huge' else 100 if path == '/slow' else len(png)))
                    self.end_headers()
                    chunks = [png] if path == '/ok' else [b'x'] * 100 if path == '/slow' else [b'x' * 65536] * 1024
                    for chunk in chunks:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        sent[path] += len(chunk)
                        if path != '/ok':
                            time.sleep(.01 if path == '/slow' else .001)
                except OSError:
                    pass
                finally:
                    done[path].set()
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        curl = net_guard._CurlTransport(str(cert))
        def loopback_transport(hop):
            return curl(replace(hop, target=replace(hop.target, port=server.server_port)))
        gateway = EgressGateway(transport=loopback_transport, resolver=lambda *_: ['127.0.0.1'])
        async def download(endpoint, remaining):
            return await self.assets.download_asset('https://p1.douyinpic.com' + endpoint, self.root,
                                                    remaining, gateway=gateway)
        try:
            with patch.object(net_guard, 'is_public_ip', return_value=True):
                saved = await download('/ok', 100)
                self.assertEqual((self.root / saved['relative_path']).read_bytes(), png)
                with self.assertRaises(self.assets.AssetLimit):
                    await download('/ok', 10)
                for endpoint, remaining in (('/huge', 100 * 1024 * 1024), ('/unknown', 65536)):
                    with self.assertRaises(RuntimeError) as caught:
                        await download(endpoint, remaining)
                    self.assertNotIsInstance(caught.exception, self.assets.AssetStorageError)
                    await asyncio.to_thread(done[endpoint].wait, 2)
                    self.assertLess(sent[endpoint], 4 * 1024 * 1024, 'rejected body must stop real transfer, not collect it in a queue')
                    self.assertFalse(list(self.root.rglob('*.tmp')))
                wait_for = asyncio.wait_for
                async def brief_wait(awaitable, timeout):
                    return await wait_for(awaitable, .05)
                with patch.object(self.assets.asyncio, 'wait_for', brief_wait):
                    start = time.monotonic()
                    with self.assertRaises(RuntimeError) as caught:
                        await download('/slow', 100)
                    self.assertNotIsInstance(caught.exception, self.assets.AssetStorageError)
                    self.assertLess(time.monotonic() - start, .3)
                    self.assertIn('/slow', sent)
                self.assertFalse(list(self.root.rglob('*.tmp')))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
