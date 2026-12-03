import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.legacy import LegacyIndex
from app.main import JobService, make_app
from app.store import Store
from tests.test_backend import FakeCore, WORK_ID


class DownloadFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_download_finishes_without_confirmation_or_subscription(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "data")
            service = JobService(store, FakeCore(root / "media"), root / "media")
            task = store.create_task(WORK_ID, "detail")
            await service.process_one()
            self.assertEqual(store.task(task["id"])["status"], "completed")
            self.assertEqual(store.stats()["works"], 1)
            self.assertEqual(store.authors(), [])


class AuthorDownloadFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.core = FakeCore(self.root / 'media')
        token = 'CloudriftKey!01'
        app = make_app(self.root / 'data', self.root / 'media', token=token, core=self.core)
        self.addCleanup(app.state.media_lookup.close)
        self.client = TestClient(app, headers={'Authorization': f'Bearer {token}'})
        self.addCleanup(self.client.close)
        self.store, self.service = app.state.store, app.state.service
        self.author = self.store.save_author('abc', 'https://www.douyin.com/user/abc')

    def new_check(self):
        response = self.client.post(f"/api/authors/{self.author['id']}/check")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['id']

    async def process(self, at):
        with patch('app.main.time.time', return_value=at), patch('app.main.secrets.randbelow', return_value=0):
            self.assertTrue(await self.service.process_one())

    async def test_zero_files_and_empty_retry_do_not_complete(self):
        async def no_file(item):
            self.core.download_calls += 1
            return []

        self.core.download = no_file
        task_id = self.new_check()
        await self.process(1000)
        first = self.store.task(task_id)
        self.assertEqual((first['status'], first['completed']), ('queued', 0))
        self.assertIn('文件未完整保存', first['message'])
        self.assertIn('文件未完整保存', self.client.get('/api/authors/abc').json()['last_error'])
        for path in (f'/api/tasks/{task_id}', f'/api/tasks/v2/{task_id}'):
            self.assertIn('文件未完整保存', self.client.get(path).json()['message'])

        parse = self.core.parse

        async def empty(*args):
            return []

        self.core.parse = empty
        with self.assertLogs('app.store', level='WARNING'):
            await self.process(first['retry_at'])
        retried = self.store.task(task_id)
        self.assertEqual((retried['status'], retried['completed']), ('cancelled', 0))
        self.assertIn('文件未完整保存', retried['message'])
        self.assertIn('文件未完整保存', self.store.author('abc')['last_error'])
        self.assertEqual(self.store.stats()['works'], 0)

        response = self.client.post(f'/api/tasks/{task_id}/retry')
        self.assertEqual(response.status_code, 200, response.text)
        self.core.parse = parse
        await self.process(first['retry_at'] + 600)
        manual = self.store.task(task_id)
        self.assertEqual((manual['status'], manual['completed']), ('queued', 0))
        self.assertEqual(self.core.download_calls, 3)
        self.assertEqual(self.store.stats()['works'], 0)

    async def test_retry_recovers_original_work_when_homepage_is_empty(self):
        download = self.core.download

        async def empty(*args):
            return []

        task_id = self.new_check()
        await self.process(1000)
        original = self.store.task(task_id)
        self.assertEqual(original['status'], 'completed')
        file, = self.store.work(WORK_ID)['files']
        (self.root / 'media' / file).unlink()
        self.store.update_task(task_id, status='failed')
        self.assertEqual(self.client.post(f'/api/tasks/{task_id}/retry').status_code, 200)

        async def refresh(item):
            self.assertEqual((item['id'], item['downloads']), (WORK_ID, []))
            return await download(item)

        self.core.parse, self.core.download = empty, refresh
        await self.process(1400)
        result = self.store.task(task_id)
        self.assertEqual((result['status'], result['completed'], result['total']), ('completed', 1, 1))
        self.assertGreater((self.root / 'media' / file).stat().st_size, 0)

    async def test_empty_homepage_without_original_batch_is_not_no_update(self):
        async def empty(*args):
            return []

        self.core.parse = empty
        task_id = self.new_check()
        await self.process(1000)
        self.assertIn('未取得博主作品', self.store.task(task_id)['message'])
        self.assertEqual(self.core.download_calls, 0)

    async def test_other_works_video_in_library_does_not_count_as_saved(self):
        item, = await self.core.parse(None, None)
        other = {**item, 'id': '7000000000000000008', 'sec_uid': 'other'}
        foreign, = await self.core.download(other)
        self.store.save_work(other, [foreign])
        self.store.save_work(item, [foreign])

        task_id = self.new_check()
        await self.process(1000)
        self.assertEqual(self.store.task(task_id)['status'], 'completed')
        file, = self.store.work(WORK_ID)['files']
        self.assertEqual(Path(file).stem, WORK_ID)
        self.assertGreater((self.root / 'media' / file).stat().st_size, 0)
        self.assertEqual(self.store.work(other['id'])['files'], [foreign])
        self.assertEqual(self.core.download_calls, 2)

    async def test_retry_rejects_a_legacy_alias_from_another_author(self):
        item, = await self.core.parse(None, None)
        item = {**item, 'uid': '123', 'create_time': '2025-12-01T12:30:00'}
        old = self.root / 'legacy' / 'UID456_作者_发布作品' / '2025-12-01 12.30.00-视频-作者-旧作品.mp4'
        old.parent.mkdir(parents=True)
        old.write_bytes(b'foreign')
        self.service.legacy_root = old.parent.parent
        LegacyIndex(self.store, self.service.legacy_root).scan()
        foreign = self.store.library()['items'][0]
        self.store.link_work(WORK_ID, foreign['id'])
        self.core.parse = AsyncMock(return_value=[item])

        task_id = self.new_check()
        self.store.update_task(task_id, status='failed', preview=[item])
        self.store.requeue_task(task_id)
        await self.process(1000)

        self.assertEqual(self.store.task(task_id)['status'], 'completed')
        self.assertEqual(self.core.download_calls, 1)
        self.assertEqual(self.store.work(WORK_ID)['id'], WORK_ID)
        self.assertEqual(old.read_bytes(), b'foreign')

    async def test_retry_keeps_original_gallery_page_count_without_fresh_addresses(self):
        item, = await self.core.parse(None, None)
        gallery = {**item, 'type': '图集', 'downloads': ['page-1', 'page-2', 'page-3']}
        one = Path('作品') / WORK_ID / f'{WORK_ID}_1.jpg'
        path = self.root / 'media' / one
        path.parent.mkdir(parents=True)
        path.write_bytes(b'first-page')
        self.store.save_work(gallery, [one.as_posix()])
        self.core.parse = AsyncMock(return_value=[{**gallery, 'downloads': []}])
        self.core.download = AsyncMock(return_value=[one.as_posix()])

        task_id = self.new_check()
        self.store.update_task(task_id, status='failed', preview=[gallery])
        self.store.requeue_task(task_id)
        await self.process(1000)

        result = self.store.task(task_id)
        self.assertEqual((result['status'], result['completed']), ('queued', 0))
        self.assertIn('1 个未完成', result['message'])
        self.assertEqual(result['preview'][0]['downloads'], gallery['downloads'])
        self.assertEqual(self.core.download.await_args.args[0]['downloads'], [])

    async def test_retry_ignores_unrelated_homepage_parse_issue_after_original_is_saved(self):
        original, = await self.core.parse(None, None)
        unrelated = {**original, 'id': '7000000000000000009'}
        current = [original]

        async def parse(*args):
            self.core.parse_issues = ['有作品缺少有效标识，或类型暂不支持']
            return current.copy()

        self.core.parse = parse
        task_id = self.new_check()
        await self.process(1000)
        task = self.store.task(task_id)
        self.assertEqual((task['status'], task['completed']), ('queued', 1))

        current[:] = [unrelated]
        await self.process(task['retry_at'])
        result = self.store.task(task_id)
        self.assertEqual((result['status'], result['completed'], result['total']), ('no_update', 1, 1))
        self.assertEqual(self.store.author('abc')['last_error'], '')
        self.assertIsNone(self.store.work(unrelated['id']))
        self.assertEqual(self.core.download_calls, 1)

    async def test_retry_into_same_link_merges_original_batch_without_foreign_works(self):
        current, = await self.core.parse(None, None)
        missing = {**current, 'id': '7000000000000000008'}
        foreign = {**current, 'id': '7000000000000000009', 'sec_uid': 'other'}
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[missing, foreign])
        successor_id = self.new_check()
        self.store.update_task(successor_id, preview=[current])

        response = self.client.post(f'/api/tasks/{old_id}/retry?existing_task_id={successor_id}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['id'], successor_id)
        self.assertEqual(self.store.task(old_id)['status'], 'cancelled')
        await self.process(1000)
        result = self.store.task(successor_id)
        self.assertEqual((result['status'], result['completed'], result['total']), ('completed', 2, 2))
        self.assertIsNotNone(self.store.work(missing['id']))
        self.assertIsNone(self.store.work(foreign['id']))
        self.assertEqual(self.core.download_calls, 2)

    async def test_batch_merged_before_first_parse_keeps_newly_discovered_works(self):
        item, = await self.core.parse(None, None)
        original = {**item, 'id': '7000000000000000008'}
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[original])
        successor_id = self.new_check()
        self.assertEqual(self.store.requeue_task(old_id)['id'], successor_id)

        await self.process(1000)

        result = self.store.task(successor_id)
        self.assertEqual((result['status'], result['completed']), ('completed', 2))
        self.assertEqual({entry['id'] for entry in result['preview']}, {WORK_ID, original['id']})

    async def test_short_link_continuation_checks_the_resolved_author(self):
        item, = await self.core.parse(None, None)
        original = {**item, 'id': '7000000000000000008'}
        foreign = {**item, 'id': '7000000000000000009', 'sec_uid': 'other'}
        unknown = {**item, 'id': '7000000000000000010', 'sec_uid': ''}
        short = 'https://v.douyin.com/sample/'
        landing = 'https://www.douyin.com/user/abc'
        resolver = AsyncMock(return_value=landing)
        self.core.egress_gateway = SimpleNamespace(resolve_share_url=resolver)
        self.core.parse = AsyncMock(return_value=[item, foreign, unknown])
        old = self.store.create_task(short, 'author', accept_quality=True)
        self.store.update_task(old['id'], status='failed', preview=[original, foreign, unknown])
        new = self.store.create_task(short, 'author', accept_quality=True, preview=[item])

        result = self.store.requeue_task(old['id'], new['id'])
        self.assertEqual({entry['id'] for entry in result['preview']}, {WORK_ID, original['id']})
        await self.process(1000)
        resolver.assert_awaited_once_with(short)
        self.core.parse.assert_awaited_once_with(landing, 'author')
        self.assertEqual(self.store.task(new['id'])['status'], 'completed')
        self.assertIsNotNone(self.store.work(original['id']))
        self.assertIsNone(self.store.work(foreign['id']))
        self.assertIsNone(self.store.work(unknown['id']))
        self.assertEqual(self.core.download_calls, 2)

    async def test_short_link_cannot_replay_a_batch_for_a_different_landing_author(self):
        item, = await self.core.parse(None, None)
        short = 'https://v.douyin.com/sample/'
        self.core.egress_gateway = SimpleNamespace(
            resolve_share_url=AsyncMock(return_value='https://www.douyin.com/user/other'))
        self.core.parse = AsyncMock(return_value=[])
        task = self.store.create_task(short, 'author', accept_quality=True, preview=[item])
        await self.process(1000)

        self.assertEqual(self.core.download_calls, 0)
        self.assertEqual(self.store.task(task['id'])['status'], 'queued')
        self.assertIn('同博主', self.store.task(task['id'])['message'])

    async def test_active_successor_keeps_late_merge_before_finishing(self):
        item, = await self.core.parse(None, None)
        missing = {**item, 'id': '7000000000000000008'}
        started, proceed = asyncio.Event(), asyncio.Event()
        download = self.core.download

        async def transfer(item):
            started.set()
            await proceed.wait()
            return await download(item)

        self.core.download = transfer
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[missing])
        successor_id = self.new_check()
        running = asyncio.create_task(self.process(1000))
        try:
            await asyncio.wait_for(started.wait(), 3)
            response = self.client.post(f'/api/tasks/{old_id}/retry')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['id'], successor_id)
        finally:
            proceed.set()
            await asyncio.wait_for(running, 3)

        self.assertEqual(self.store.task(successor_id)['status'], 'queued')
        await self.process(1500)
        self.assertEqual(self.store.task(successor_id)['status'], 'completed')
        self.assertIsNotNone(self.store.work(missing['id']))
        self.assertEqual(self.core.download_calls, 2)

    async def test_active_successor_rechecks_a_shared_work_removed_after_audit(self):
        item, = await self.core.parse(None, None)
        files = await self.core.download(item)
        self.store.save_work(item, files)
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[item])
        successor_id = self.new_check()
        audited, proceed = asyncio.Event(), asyncio.Event()
        audit = self.service.audit_saved

        async def hold_audit(*args, **kwargs):
            result = await audit(*args, **kwargs)
            audited.set()
            await proceed.wait()
            return result

        with patch.object(self.service, 'audit_saved', hold_audit):
            running = asyncio.create_task(self.process(1000))
            try:
                await asyncio.wait_for(audited.wait(), 3)
                path = self.root / 'media' / files[0]
                path.unlink()
                self.assertEqual(self.store.requeue_task(old_id)['id'], successor_id)
            finally:
                proceed.set()
                await asyncio.wait_for(running, 3)

        self.assertEqual(self.store.task(successor_id)['status'], 'queued')
        await self.process(1400)
        self.assertEqual(self.store.task(successor_id)['status'], 'completed')
        self.assertGreater(path.stat().st_size, 0)

    async def test_empty_profile_does_not_delay_a_batch_merged_during_parsing(self):
        item, = await self.core.parse(None, None)
        started, proceed = asyncio.Event(), asyncio.Event()

        async def empty(*args):
            started.set()
            await proceed.wait()
            return []

        self.core.parse = empty
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[item])
        successor_id = self.new_check()
        running = asyncio.create_task(self.process(1000))
        try:
            await asyncio.wait_for(started.wait(), 3)
            result = self.store.requeue_task(old_id)
            self.assertEqual(result['id'], successor_id)
        finally:
            proceed.set()
            await asyncio.wait_for(running, 3)

        self.assertEqual(self.store.task(successor_id)['status'], 'completed')
        self.assertEqual(self.core.download_calls, 1)

    async def test_batch_merged_during_first_parse_keeps_newly_discovered_works(self):
        item, = await self.core.parse(None, None)
        original = {**item, 'id': '7000000000000000008'}
        started, proceed = asyncio.Event(), asyncio.Event()

        async def first_parse(*args):
            started.set()
            await proceed.wait()
            return [item]

        self.core.parse = first_parse
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[original])
        successor_id = self.new_check()
        running = asyncio.create_task(self.process(1000))
        try:
            await asyncio.wait_for(started.wait(), 3)
            self.assertEqual(self.store.requeue_task(old_id)['id'], successor_id)
        finally:
            proceed.set()
            await asyncio.wait_for(running, 3)

        result = self.store.task(successor_id)
        self.assertEqual((result['status'], result['completed'], result['total']), ('completed', 2, 2))
        self.assertEqual({entry['id'] for entry in result['preview']}, {WORK_ID, original['id']})
        self.assertIsNotNone(self.store.work(WORK_ID))
        self.assertIsNotNone(self.store.work(original['id']))

    async def test_completed_successor_reopens_to_recover_omitted_original(self):
        item, = await self.core.parse(None, None)
        missing = {**item, 'id': '7000000000000000008'}
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[missing])
        successor_id = self.new_check()
        await self.process(1000)
        self.assertEqual(self.store.task(successor_id)['status'], 'completed')

        result = self.store.requeue_task(old_id, successor_id)
        self.assertEqual((result['id'], result['status']), (successor_id, 'queued'))
        await self.process(1400)
        self.assertEqual(self.store.task(successor_id)['status'], 'completed')
        self.assertIsNotNone(self.store.work(missing['id']))
        self.assertEqual(self.core.download_calls, 2)

    async def test_completed_successor_rechecks_a_shared_work_whose_file_was_removed(self):
        item, = await self.core.parse(None, None)
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[item])
        successor_id = self.new_check()
        await self.process(1000)
        file, = self.store.work(WORK_ID)['files']
        path = self.root / 'media' / file
        path.unlink()

        result = self.store.requeue_task(old_id, successor_id)
        self.assertEqual((result['id'], result['status']), (successor_id, 'queued'))
        await self.process(1400)
        self.assertEqual(self.store.task(successor_id)['status'], 'completed')
        self.assertGreater(path.stat().st_size, 0)
        self.assertEqual(self.core.download_calls, 2)

    async def test_no_update_successor_rechecks_a_shared_work_whose_file_was_removed(self):
        item, = await self.core.parse(None, None)
        files = await self.core.download(item)
        self.store.save_work(item, files)
        old_id = self.new_check()
        self.store.update_task(old_id, status='failed', preview=[item])
        successor_id = self.new_check()
        await self.process(1000)
        self.assertEqual(self.store.task(successor_id)['status'], 'no_update')
        path = self.root / 'media' / files[0]
        path.unlink()

        result = self.store.requeue_task(old_id, successor_id)
        self.assertEqual((result['id'], result['status']), (successor_id, 'queued'))
        await self.process(1400)
        self.assertEqual(self.store.task(successor_id)['status'], 'completed')
        self.assertGreater(path.stat().st_size, 0)

    async def test_partial_retry_downloads_only_missing_original_works(self):
        first, = await self.core.parse(None, None)
        missing = {**first, 'id': '7000000000000000008'}
        unrelated = {**first, 'id': '7000000000000000009'}
        current = [first, missing]
        attempts = []
        download = self.core.download

        async def parse(link, kind):
            self.assertEqual(kind, 'author')
            return current.copy()

        async def transfer(item):
            attempts.append((item['id'], bool(item['downloads'])))
            if item['id'] == missing['id'] and len(current) == 2 and missing in current:
                raise RuntimeError('媒体连接中断')
            return await download(item)

        self.core.parse, self.core.download = parse, transfer
        task_id = self.new_check()
        await self.process(1000)
        task = self.store.task(task_id)
        self.assertEqual((task['status'], task['completed'], task['total']), ('queued', 1, 2))
        self.assertIn('已完整保存 1 个', task['message'])
        self.assertIn('1 个未完成', task['message'])
        self.assertIn('媒体连接中断', self.store.author('abc')['last_error'])
        self.assertIsNone(self.store.work(missing['id']))

        current[:] = [first, unrelated]
        await self.process(task['retry_at'])
        self.assertEqual(attempts, [(first['id'], True), (missing['id'], True), (missing['id'], False)])
        result = self.store.task(task_id)
        self.assertEqual((result['status'], result['completed'], result['total']), ('completed', 2, 2))
        self.assertEqual(self.store.author('abc')['last_error'], '')
        self.assertIn('已完整保存 1 个', self.client.get('/api/authors/abc').json()['last_result'])
        self.assertIsNone(self.store.work(unrelated['id']))
        for work_id in (first['id'], missing['id']):
            path, = self.store.work(work_id)['files']
            self.assertGreater((self.root / 'media' / path).stat().st_size, 0)

    async def test_check_with_only_verified_existing_files_is_not_download_completion(self):
        task_id = self.new_check()
        await self.process(1000)
        self.assertEqual(self.store.task(task_id)['status'], 'completed')
        repeated = self.new_check()
        await self.process(1500)
        result = self.client.get(f'/api/tasks/v2/{repeated}').json()
        self.assertEqual((result['status'], result['completed']), ('no_update', 0))
        self.assertEqual(result['display_label'], '无新增下载')
        self.assertEqual(result['allowed_actions'], ['delete'])
        self.assertIn('无新增下载', result['message'])
        self.assertIn('无新增下载', self.client.get('/api/authors/abc').json()['last_result'])
        self.assertEqual(self.core.download_calls, 1)


class FollowupTests(unittest.TestCase):
    def test_author_frequency_is_opt_in_and_all_three_choices_are_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = make_app(root / "data", root / "media", token="CloudriftKey!01", core=FakeCore(root / "media"))
            headers = {"Authorization": "Bearer CloudriftKey!01"}
            with TestClient(app) as client:
                first = client.post("/api/authors", headers=headers, json={"url": "https://www.douyin.com/user/onlyonce"}).json()
                self.assertFalse(first["enabled"])
                self.assertEqual(app.state.store.due_authors(), [])
                for frequency, minutes in (("daily", 1440), ("weekly", 10080), ("monthly", 43200)):
                    response = client.patch(f"/api/authors/{first['id']}", headers=headers, json={"frequency": frequency})
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.json()["enabled"])
                    self.assertEqual(response.json()["interval_minutes"], minutes)
                    self.assertEqual(app.state.store.due_authors(), [])
                response = client.patch(f"/api/authors/{first['id']}", headers=headers, json={"frequency": "once"})
                self.assertFalse(response.json()["enabled"])
                self.assertEqual(client.patch(f"/api/authors/{first['id']}", headers=headers, json={"frequency": "hourly"}).status_code, 422)

    def test_monthly_uses_next_calendar_month_and_handles_year_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            store.save_author("monthly", "https://www.douyin.com/user/monthly", enabled=True, interval_minutes=43200)
            for current, expected in ((datetime(2027, 1, 31, 10), datetime(2027, 2, 28, 10)),
                                      (datetime(2028, 1, 31, 10), datetime(2028, 2, 29, 10)),
                                      (datetime(2027, 12, 15, 10), datetime(2028, 1, 15, 10))):
                with patch("app.store.time.time", return_value=current.timestamp()):
                    store.mark_author_scheduled("monthly", reset=True)
                result=store.author('monthly')
                self.assertEqual(result['schedule_until'], expected.timestamp()+60)
                self.assertGreater(result['next_check'], current.timestamp())
                self.assertLess(result['next_check'], result['schedule_until'])

    def test_search_finds_description_author_and_work_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            store.save_work({"id": WORK_ID, "desc": "海边日落", "nickname": "Cloud Creator", "sec_uid": "creator"}, ["one.jpg"])
            store.save_work({"id": "7000000000000000014", "desc": "城市夜晚", "nickname": "Other"}, ["two.jpg"])
            for query in ("日落", "Cloud", WORK_ID):
                result = store.library(q=query)
                self.assertEqual([item["id"] for item in result["items"]], [WORK_ID])
            self.assertEqual(store.library(q="没有这个作品")["total"], 0)


if __name__ == "__main__":
    unittest.main()
