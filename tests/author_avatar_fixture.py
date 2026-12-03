"""Offline external-CDN fixture shared by the API and browser avatar tests."""

from base64 import b64decode
from contextlib import asynccontextmanager

from curl_cffi.requests import Headers

from app.net_guard import EgressGateway, GuardedResponse


CDN_AVATAR = 'https://p3-pc-sign.douyinpic.com/tos-cn-i-0813/avatar.png?signature=fixture'
PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNg+M8AAAICAQB7CYF4AAAAAElFTkSuQmCC')
ADMIN_KEY = 'TestAuthors!93'


def avatar_gateway(calls, *, status=200, content_type='image/png', data=PNG):
    @asynccontextmanager
    async def cdn(hop):
        calls.append(hop)
        assert hop.target.url == CDN_AVATAR
        headers = Headers({'content-type': content_type})
        if status == 302:
            headers['location'] = CDN_AVATAR.replace('avatar.png', 'other.png')
        yield GuardedResponse(status, headers, hop.target.url, data)

    return EgressGateway(transport=cdn, resolver=lambda host, port: ['8.8.8.8'])


def run_browser_fixture():
    import asyncio
    import os
    from pathlib import Path
    import sys
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    import uvicorn
    from starlette.routing import Mount
    from starlette.staticfiles import StaticFiles

    from app.main import make_app

    class FixtureServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                print(self.servers[0].sockets[0].getsockname()[1], flush=True)

    async def stop_on_eof(server):
        await asyncio.to_thread(sys.stdin.buffer.read)
        server.should_exit = True

    async def serve(app):
        server = FixtureServer(uvicorn.Config(app, host='127.0.0.1', port=0, lifespan='off', log_level='warning'))
        task = asyncio.create_task(stop_on_eof(server))
        await server.serve()
        await task

    with TemporaryDirectory(prefix='cloudrift-avatar-browser-') as directory:
        root = Path(directory)
        with patch('app.library_authors.EgressGateway', return_value=avatar_gateway([]), create=True):
            app = make_app(root / 'data', root / 'media', token=ADMIN_KEY, core=object(), _environ={})
        if dist := os.environ.get('CLOUDRIFT_TEST_UI_DIST'):
            app.router.routes.insert(0, Mount('/ui', StaticFiles(directory=dist, html=True)))
        store, index = app.state.store, app.state.catalog_index
        try:
            store.save_work({'id': '7100000000000000000', 'sec_uid': 'AvatarAuthor', 'nickname': '头像作者',
                             'type': '视频', 'avatar_thumb': {'url_list': [CDN_AVATAR]}}, [])
            store.save_work({'id': '7100000000000000001', 'sec_uid': 'MissingAvatar', 'nickname': '没有头像',
                             'type': '视频'}, [])
            while index.sync_once():
                pass
            asyncio.run(serve(app))
        finally:
            app.state.media_lookup.close()


if __name__ == '__main__':
    run_browser_fixture()
