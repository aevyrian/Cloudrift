"""Run from the checkout being measured. Uses only a temporary synthetic SQLite DB."""
import asyncio
import inspect
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, os.getcwd())
from app.main import make_app

AUTH = {'Authorization': 'Bearer synthetic-only'}
WORK = '7000000000000000007'


class Core:
    ready = True

    async def start(self, *args):
        pass


def measure(client, path, runs=7):
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        response = client.get(path)
        response.raise_for_status()
        times.append((time.perf_counter() - start) * 1000)
    return {'median_ms': round(statistics.median(times), 2), 'bytes': len(response.content)}, response.json()


async def write_contention(app):
    lock_ready = threading.Event()
    write_attempted = threading.Event()
    released = threading.Event()
    loop_notified = asyncio.Event()
    loop = asyncio.get_running_loop()
    store, sync = app.state.store, app.state.cookie_sync
    app.state.service.running = True
    app.state.service.worker = asyncio.current_task()
    started = None
    original = store.set_settings

    def write(values, *args, **kwargs):
        nonlocal started
        if values.get('cookie') == 'sessionid=synthetic':
            started = time.perf_counter()
            write_attempted.set()
            loop.call_soon_threadsafe(loop_notified.set)
        return original(values, *args, **kwargs)

    def owner():
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            lock_ready.set()
            if write_attempted.wait(3):
                time.sleep(0.35)
        released.set()

    holder = threading.Thread(target=owner)
    holder.start()
    try:
        if not await asyncio.to_thread(lock_ready.wait, 2):
            raise RuntimeError('writer did not start')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local', headers=AUTH) as client:
            with patch.object(store, 'set_settings', side_effect=write), patch('app.cookie_sync.verify_cookie', new=AsyncMock(return_value=True)):
                item = await sync.create('synthetic-only')
                submitted = sync.submit(item['id'], 'synthetic-only', cookie='sessionid=synthetic')
                if inspect.isawaitable(submitted):
                    await submitted
                await asyncio.wait_for(loop_notified.wait(), 2)

                async def probe(path):
                    response = await client.get(path)
                    assert response.status_code == 200, response.text
                    return {'ms_from_write_attempt': round((time.perf_counter() - started) * 1000, 2),
                            'while_writer_held': not released.is_set()}

                paths = ['/health', '/api/auth']
                if hasattr(store, 'task_page'):
                    paths += ['/api/tasks/v2?limit=1', f'/api/works/{WORK}/comments/status']
                result = dict(zip(paths, await asyncio.gather(*(probe(path) for path in paths))))
                await asyncio.wait_for(sync.task, 3)
                return result
    finally:
        await asyncio.to_thread(holder.join)
        app.state.service.running = False
        app.state.service.worker = None


def main():
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
        root = Path(tmp)
        app = make_app(root / 'data', root / 'media', token='synthetic-only', core=Core())
        store = app.state.store
        preview = json.dumps([{'id': str(i), 'desc': 'preview text ' * 10, 'nickname': f'author-{i % 23}',
                               'type': 'video', 'downloads': 'https://example.invalid/synthetic'} for i in range(1001)])
        with store.connect() as db:
            db.executemany("""INSERT INTO tasks(id,kind,link,status,created_at,updated_at,preview)
                              VALUES (?,'author',?,'awaiting_confirmation','2026-01-01','2026-01-01',?)""",
                           ((f'{i:016x}', f'link-{i}', preview) for i in range(1000)))
            db.execute('INSERT INTO works VALUES (?,?,?,?,?,?,?,?)', (WORK, '', '', '', '', '', '[]', '{}'))
            db.executemany('INSERT INTO comments VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                           ((WORK, str(i), '', '', '', '', 'synthetic', 0, 0, 0, '', '') for i in range(51)))
            db.executemany('INSERT INTO comment_assets(id,work_id,comment_id,kind,source_url,status) VALUES (?,?,?,?,?,?)',
                           ((str(i), WORK, str(i), 'image', 'example.invalid', 'saved') for i in range(51)))
            sql = []
            db.set_trace_callback(sql.append)
            assert len(store._comment_items(db, WORK, '', 0, 51)) == 51
        result = {'tasks': 1000, 'previews_per_task': 1001,
                  'attachment_selects': sum('FROM comment_assets' in q for q in sql)}
        @asynccontextmanager
        async def idle(_):
            yield

        app.router.lifespan_context = idle
        with TestClient(app, headers=AUTH) as client:
            result['legacy_summary'], _ = measure(client, '/api/tasks?summary=true')
            result['legacy_comment_page'], _ = measure(client, f'/api/works/{WORK}/comments')
            if hasattr(store, 'task_page'):
                result['task_page_v2'], current = measure(client, '/api/tasks/v2')
                result['task_v2_unchanged'], _ = measure(client, '/api/tasks/v2?since_version=' + current['version'])
                result['comment_status'], _ = measure(client, f'/api/works/{WORK}/comments/status')
        result['write_contention'] = asyncio.run(write_contention(app))
        print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
