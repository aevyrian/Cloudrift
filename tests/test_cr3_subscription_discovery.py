import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from cr3_subscription_fixture import (
    ADMIN, AUTHOR_A, AUTHOR_B, AUTHOR_SHORT, CURSOR, FIRST_COUNT, RUN_AT, SHORT_LINK,
    SyntheticSubscriptions, pages_by, profile, raw_work, work_id,
)


class SubscriptionDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = SyntheticSubscriptions(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.store
        self.client = TestClient(self.fixture.app, headers={'Authorization': 'Bearer ' + ADMIN})
        self.addCleanup(self.client.close)

    def add_author(self, link, frequency='daily'):
        response = self.client.post('/api/authors', json={'url': link, 'frequency': frequency, 'name': '合成名称'})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def feed(self, **params):
        response = self.client.get('/api/subscriptions/feed', params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def ids(self, packet=None):
        return [row['work_id'] for row in (self.feed() if packet is None else packet)['items']]

    async def test_confirmed_scheduled_short_link_saved_then_included_without_wrong_author(self):
        author = self.add_author(SHORT_LINK, 'once')
        self.assertFalse(author['enabled'])
        self.fixture.schedule(RUN_AT, author['id'])
        self.assertEqual(self.store.tasks(), [])
        author = self.client.patch('/api/authors/' + author['id'], json={'frequency': 'daily'}).json()
        self.assertTrue(author['enabled'])
        self.assertNotIn('author_key', author)  # Enabled is not the same as verified ownership.
        self.store.set_setting('quality_policy', 'confirm')
        self.fixture.pages = pages_by(AUTHOR_SHORT, [
            [raw_work(40, AUTHOR_SHORT), raw_work(41, AUTHOR_B)],
            [raw_work(40, AUTHOR_SHORT), raw_work(42, AUTHOR_SHORT)],
        ])
        self.fixture.schedule(RUN_AT, author['id'])
        task, = self.store.tasks()
        self.assertEqual(task['status'], 'queued')
        self.assertEqual(self.ids(), [])
        self.assertTrue(await self.fixture.process(RUN_AT))
        self.assertEqual(self.store.task(task['id'])['status'], 'awaiting_confirmation')
        self.assertEqual(self.fixture.requests, [(AUTHOR_SHORT, 0), (AUTHOR_SHORT, CURSOR)])
        self.assertEqual(self.fixture.transfers, [])
        self.assertIsNone(self.store.work(work_id(40)))
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.client.post('/api/tasks/' + task['id'] + '/confirm').status_code, 200)
        self.assertTrue(await self.fixture.process(RUN_AT + 1))
        self.assertEqual(self.store.task(task['id'])['status'], 'completed')
        self.assertEqual(self.store.work(work_id(42))['author_id'], AUTHOR_SHORT)
        self.assertIsNone(self.store.work(work_id(41)))  # Wrong resolved author.
        self.assertIsNone(self.store.work(work_id(43)))  # Upstream never returned this ID.
        self.assertCountEqual([t[0] for t in self.fixture.transfers], [work_id(40), work_id(42)])
        self.assertEqual(self.ids(self.feed(author_key='sec_uid:' + AUTHOR_SHORT)), [work_id(42), work_id(40)])
        self.assertEqual(self.ids(self.feed(author_key='sec_uid:' + AUTHOR_B)), [])

        # A later redirect cannot reassign the already bound registration to another author.
        self.store.set_setting('quality_policy', 'upstream')
        self.fixture.landing = AUTHOR_B
        self.fixture.pages = pages_by(AUTHOR_B, [[raw_work(44, AUTHOR_B)]])
        self.fixture.schedule(RUN_AT + 601, author['id'])
        self.assertTrue(await self.fixture.process(RUN_AT + 601))
        self.assertEqual(self.store.work(work_id(44))['author_id'], AUTHOR_B)
        self.assertEqual(self.ids(), [work_id(42), work_id(40)])

    async def test_resume_only_original_missing_and_manual_or_foreign_saved_excluded(self):
        author = self.add_author(profile(AUTHOR_A))
        self.fixture.pages = pages_by(AUTHOR_A, [
            [raw_work(51, AUTHOR_A), raw_work(54, AUTHOR_B)],
            [raw_work(51, AUTHOR_A), raw_work(52, AUTHOR_A)],
        ])
        self.fixture.fail_ids = {work_id(52)}
        self.fixture.schedule(RUN_AT, author['id'])
        task, = self.store.tasks()
        self.assertTrue(await self.fixture.process(RUN_AT))
        first = self.store.task(task['id'])
        self.assertEqual((first['status'], first['completed']), ('queued', 2))
        self.assertEqual(self.fixture.requests, [(AUTHOR_A, 0), (AUTHOR_A, CURSOR)])
        self.assertEqual(self.ids(), [work_id(51)])
        self.assertEqual(self.store.work(work_id(54))['author_id'], AUTHOR_B)
        self.assertIsNone(self.store.work(work_id(52)))

        self.fixture.fail_ids.clear()
        self.fixture.pages = pages_by(AUTHOR_A, [[raw_work(51, AUTHOR_A), raw_work(53, AUTHOR_A)]])
        self.assertTrue(await self.fixture.process(first['retry_at']))
        self.assertEqual(self.store.task(task['id'])['status'], 'completed')
        self.assertEqual([row for row in self.fixture.transfers if row[0] == work_id(51)],
                         [(work_id(51), AUTHOR_A, True)])
        self.assertEqual([row for row in self.fixture.transfers if row[0] == work_id(52)],
                         [(work_id(52), AUTHOR_A, True), (work_id(52), AUTHOR_A, False)])
        self.assertEqual(self.fixture.detail_refreshes, [work_id(52)])
        self.assertIsNone(self.store.work(work_id(53)))  # Newly returned; outside the fixed CR-1 batch.
        self.assertIsNone(self.store.work(work_id(55)))  # Not returned or in the saved preview.
        self.assertEqual(self.ids(), [work_id(52), work_id(51)])

        manual = self.client.post('/api/authors/' + author['id'] + '/check').json()
        self.fixture.pages = pages_by(AUTHOR_A, [[raw_work(56, AUTHOR_A)]])
        self.assertTrue(await self.fixture.process(first['retry_at'] + 600))
        self.assertEqual(self.store.task(manual['id'])['status'], 'completed')
        self.assertIsNotNone(self.store.work(work_id(56)))
        self.assertEqual(self.ids(), [work_id(52), work_id(51)])

    async def test_author_scoped_sql_cursor_crosses_equal_time_and_cannot_be_reused(self):
        await self.fixture.seed_catalog()
        self.assertEqual(self.fixture.requests, [(AUTHOR_A, 0), (AUTHOR_A, CURSOR), (AUTHOR_B, 0)])
        page = self.feed()
        self.assertEqual(len(page['items']), 30)
        self.assertTrue(page['has_more'])
        tail = self.feed(cursor=page['next_cursor'])
        self.assertEqual(page['items'][-1]['ingested_at'], tail['items'][0]['ingested_at'])
        self.assertEqual(self.ids(page) + self.ids(tail), [work_id(i) for i in range(FIRST_COUNT, 0, -1)])
        self.assertFalse(tail['has_more'])
        self.assertIsNone(tail['next_cursor'])
        key = 'sec_uid:' + AUTHOR_A
        self.assertEqual(self.client.get('/api/subscriptions/feed', params={'author_key': key, 'cursor': page['next_cursor']}).status_code, 422)
        first = self.feed(author_key=key)
        last = self.feed(author_key=key, cursor=first['next_cursor'])
        self.assertEqual(self.ids(first) + self.ids(last), [work_id(i) for i in range(FIRST_COUNT - 1, 0, -1)])
        self.assertEqual(self.ids(self.feed(author_key='sec_uid:' + AUTHOR_B)), [work_id(FIRST_COUNT)])
        self.assertEqual(self.ids(self.feed(author_key='sec_uid:CR3Fixture_Absent')), [])
