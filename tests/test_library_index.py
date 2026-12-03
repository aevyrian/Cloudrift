import json
import sqlite3
import subprocess
import tempfile
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.library_authors import extract_author_evidence, parse_author_key
from app.library_index import CatalogIndex, required_like_fragment
from app.store import Store


def platform_id(n):
    return str(7000000000000000001 + n)


class CatalogIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.index = self.new_index()
        self.addCleanup(self.index.stop)

    def new_index(self, **options):
        return CatalogIndex(self.store.path, **{'batch_size': 2, 'poll_interval': 0.01, **options})

    def save(self, n, *, store=None, files=None, **fields):
        item = {'id': platform_id(n) if isinstance(n, int) else n, **fields}
        (store or self.store).save_work(item, [] if files is None else files)
        return item['id']

    def settle(self, index=None):
        index = index or self.index
        for _ in range(100):
            index.sync_once()
            state = index.status()
            if state['authors_ready'] and (not state['fts_enabled'] or not state['fts_supported'] or state['fts_ready']):
                return state
        self.fail(state)

    def wait_for(self, predicate):
        state = {}
        for _ in range(300):
            state = self.index.status()
            if predicate(state):
                return state
            time.sleep(0.01)
        self.fail(state)

    def like_rows(self, db, pattern):
        return db.execute('SELECT rowid FROM works WHERE (description LIKE ? OR author LIKE ?) ORDER BY rowid DESC',
                          (pattern, pattern)).fetchall()

    def assert_like(self, pattern, *, limit=2):
        with self.store.connect() as db:
            db.execute('BEGIN')
            expected = [r[0] for r in self.like_rows(db, pattern)]
            page = self.index.fts_candidates(pattern, main_db=db, limit=limit)
            if not required_like_fragment(pattern):
                self.assertFalse(page.ready)
                return
            actual = []
            while True:
                self.assertTrue(page.ready, page)
                if page.rowids:
                    marks = ','.join('?' for _ in page.rowids)
                    actual.extend(r[0] for r in db.execute(
                        f'SELECT rowid FROM works WHERE rowid IN ({marks}) AND (description LIKE ? OR author LIKE ?) ORDER BY rowid DESC',
                        (*page.rowids, pattern, pattern)))
                if not page.has_more:
                    break
                page = self.index.fts_candidates(pattern, before_rowid=page.rowids[-1], main_db=db, limit=limit)
            self.assertEqual(actual, expected, pattern)

    def test_like_recall_pages_match_original_predicate(self):
        for n, (desc, name) in enumerate([
            ('街头美食日记', '老陈'), ('美食_美食ABC', '三字博主'), ('旧街头美食', 'AbC'),
            ('AbCX', '短'), ('AbC川菜日记', '老陈'), ('xxabcyy', '新博主'), ('abX午餐', 'aBc'),
            ('a"b & c', '空格 名'), ('x😀中菜x', 'ÄBC'), ('中菜\x00街头美食', 'Äbc'),
            ('AbC\x00Z', 'A\u0301bc'), ('xxA_BC', 'Übc'), ('XYZ ÄBC 尾巴', 'Übc'),
            ('😀😀😀', '记录'), ('a"b', 'cc'), ('prefix ABc', '零'),
        ]):
            self.save(n, desc=desc, nickname=name, uid='101')
        self.settle()
        if not self.index.status()['fts_supported']:
            self.skipTest('当前 SQLite 未编译 trigram')
        for pattern in ('%美%', '%美食%', '%街头美食%', '%三字博%', '%美食%AbC%', '%abc_%', '%_ABC%',
                        '%ABC_日记%', '%a_c%', '%abc%午餐%', 'xxabc%', '%a"b%', '%ÄBC%',
                        '%äbc%', '%😀中菜%', '%😀😀😀%', '%\x00街头美食%', '%AbC\x00foo%',
                        '%ABC_%＿%', '%_%%', '%ABC%ABC%', '%%AbC%', '%|ABC|%', '% & %'):
            with self.subTest(pattern=pattern):
                self.assert_like(pattern)

    def test_fts_text_candidates_plus_exact_id_and_alias_preserve_library_results(self):
        viral = self.save(1, desc='其他标题', uid='101')
        text = self.save(2, desc='搜索 旗舰旧链接', uid='102')
        self.save(3, desc=f'相关 {viral}', uid='103')
        with self.store.connect() as db:
            db.execute('INSERT INTO work_aliases VALUES (?,?)', ('旗舰旧链接', viral))
        self.settle()
        if not self.index.status()['fts_supported']:
            self.skipTest('当前 SQLite 未编译 trigram')
        for query in (viral, '旗舰旧链接'):
            with self.store.connect() as db:
                db.execute('BEGIN')
                pattern = f'%{query}%'
                page = self.index.fts_candidates(pattern, main_db=db)
                self.assertTrue(page.ready)
                exact = {row[0] for row in db.execute(
                    'SELECT rowid FROM works WHERE id=? OR id=(SELECT work_id FROM work_aliases WHERE id=?)',
                    (query, query))}
                candidates = exact.union(page.rowids)
                marks = ','.join('?' for _ in candidates)
                ids = tuple(row[0] for row in db.execute(
                    f'''SELECT id FROM works WHERE rowid IN ({marks})
                        AND (description LIKE ? OR author LIKE ? OR id=? OR id=(SELECT work_id FROM work_aliases WHERE id=?))
                        ORDER BY rowid DESC''', (*candidates, pattern, pattern, query, query)))
                self.assertEqual(ids, tuple(row['id'] for row in self.store.library(query)['items']))
        self.assertIn(text, ids)
        with self.assertRaises(ValueError):
            self.index.fts_candidates('%旗舰旧链接%', before_rowid=1 << 63)

    def test_partial_catchup_cannot_expose_502_to_in_memory_501_snapshot(self):
        index = self.new_index(batch_size=1)
        self.assertTrue(index.ensure_main_hooks())
        self.save(1, desc='基线内容', uid='101')
        with self.store.connect() as db:
            db.execute('UPDATE catalog_index_clock SET revision=500')
        self.settle(index)
        with self.store.connect() as db:
            db.execute("UPDATE works SET description='旧版标题'")
        with closing(sqlite3.connect(':memory:')) as old:
            with self.store.connect(read_only=True) as main:
                _, schema_version, _, _ = index._source(main)
                main.backup(old)
            old.execute(f'PRAGMA schema_version={schema_version}')
            old.execute('BEGIN')
            self.assertEqual(index._source(old)[2], 501)
            with self.store.connect() as db:
                db.execute("UPDATE works SET description='未来标题',metadata=json_set(metadata,'$.uid','202')")
            self.assertTrue(index.sync_once())
            for key in ('uid:101', 'uid:202'):
                with self.subTest(key=key):
                    self.assertFalse(index.author_candidates(key, main_db=old).ready)
            if index.status()['fts_supported']:
                for pattern in ('%旧版标题%', '%未来标题%'):
                    with self.subTest(pattern=pattern):
                        self.assertFalse(index.fts_candidates(pattern, main_db=old).ready)
            status = index.status(main_db=old)
            self.assertEqual((status['indexed_seq'], status.get('data_snapshot_seq')), (501, 502))
            self.settle(index)
            self.assertFalse(index.author_candidates('uid:202', main_db=old).ready)
        self.assertEqual(index.author_candidates('uid:202').rowids, (1,))
        self.assertEqual(index.author_candidates('uid:101').rowids, ())

    def test_old_side_schema_is_never_used_and_rebuilds_without_main_changes(self):
        self.save('legacy-collection', uid='101', files=['UID101_收藏者_收藏作品/作品.mp4'])
        self.settle()
        with closing(sqlite3.connect(self.index.index_path)) as side, side:
            side.execute('PRAGMA user_version=1')
            side.execute("INSERT INTO catalog_authors VALUES (1,'101',NULL)")
        with self.store.connect(read_only=True) as db:
            before = self.index._source(db)
        self.assertFalse(self.index.author_candidates('uid:101').ready)
        status = self.settle()
        self.assertEqual((status['indexed_seq'], status['data_snapshot_seq']), (before[2], before[2]))
        self.assertEqual(self.index.author_candidates('uid:101').rowids, ())
        with self.store.connect(read_only=True) as db:
            self.assertEqual(self.index._source(db), before)

    def test_worker_pins_main_before_reading_change_rows(self):
        self.save(1, desc='基线内容', uid='101')
        self.settle()
        self.save(1, desc='旧版标题', uid='303')
        changes = self.index._changes

        def concurrent_write(db, source, state):
            self.assertTrue(db.in_transaction)
            self.save(1, desc='未来标题', uid='202')
            return changes(db, source, state)

        with self.store.connect(read_only=True) as old:
            old.execute('BEGIN')
            self.index._source(old)
            with patch.object(self.index, '_changes', side_effect=concurrent_write):
                self.assertTrue(self.index.sync_once())
            self.assertEqual(self.index.author_candidates('uid:303', main_db=old).rowids, (1,))
            self.assertEqual(self.index.author_candidates('uid:202', main_db=old).rowids, ())
        self.assertFalse(self.index.author_candidates('uid:303').ready)

    def test_strict_same_snapshot_gate_and_changes(self):
        first = self.save(1, desc='先前标题', uid='101', nickname='同名')
        deleted = self.save(2, desc='推送作品', uid='102', nickname='同名')
        self.settle()
        with self.store.connect() as unpinned:
            self.assertFalse(self.index.author_candidates('uid:101', main_db=unpinned).ready)
        with self.store.connect() as old:
            old.execute('BEGIN')
            old.execute('SELECT COUNT(*) FROM works').fetchone()
            self.save(1, desc='更新标题', uid='101', nickname='新名')
            self.save(3, desc='新增标题', uid='103', nickname='同名')
            with self.store.connect() as writer:
                writer.execute('DELETE FROM works WHERE id=?', (deleted,))
                writer.execute('UPDATE works SET rowid=-8 WHERE id=?', (first,))
            self.assertFalse(self.index.author_candidates('uid:101').ready)
            self.assertTrue(self.index.author_candidates('uid:101', main_db=old).ready)
            self.settle()
            self.assertFalse(self.index.author_candidates('uid:101', main_db=old).ready)
        self.assertEqual(self.index.author_candidates('uid:101').rowids, (-8,))
        self.assertEqual(self.index.author_candidates('uid:102').rowids, ())
        self.assertEqual(self.index.author_candidates('uid:103').rowids, (3,))
        if self.index.status()['fts_supported']:
            for pattern in ('%先前标%', '%更新标%', '%新增标%', '%推送作%'):
                self.assert_like(pattern)

    def test_fts_disabled_preserves_ready_authors_and_probes_unavailable(self):
        self.save(1, desc='可搜索中文', uid=101)
        self.settle()
        with patch.dict('os.environ', {'APP_CATALOG_FTS': '0'}):
            disabled = self.new_index()
        with patch.object(CatalogIndex, '_probe_fts', side_effect=AssertionError('disabled')):
            self.assertTrue(disabled.status()['authors_ready'])
            self.assertEqual(disabled.author_candidates('uid:101').rowids, (1,))
            self.assertFalse(disabled.fts_candidates('%可搜索%').ready)
            self.save(2, uid=101)
            self.settle(disabled)
        self.assertEqual(disabled.author_candidates('uid:101').rowids, (2, 1))
        with patch.object(CatalogIndex, '_probe_fts', return_value=False):
            unsupported = self.new_index(fts_enabled=True)
            state = self.settle(unsupported)
            self.assertFalse(state['fts_supported'])
            self.assertEqual(unsupported.author_candidates('uid:101').rowids, (2, 1))
        self.settle(self.new_index(fts_enabled=True))

    def test_resumes_checkpoint_and_catches_changes_between_batches(self):
        for n in range(12):
            self.save(n, desc=f'原始项目{n}', uid='55')
        self.assertTrue(self.index.sync_once())
        progress = self.index.status()
        self.assertEqual(progress['backfill_rowid'], 2)
        self.assertFalse(progress['authors_ready'])
        self.save(0, desc='断点之前改变', uid='56')
        self.save(15, desc='断点之后新增', uid='56')
        with self.store.connect() as db:
            db.execute('DELETE FROM works WHERE rowid=7')
        restarted = self.new_index()
        restarted.sync_once()
        self.assertEqual(restarted.status()['backfill_rowid'], 4)
        self.settle(restarted)
        self.assertEqual(restarted.author_candidates('uid:56').rowids, (13, 1))
        self.assertNotIn(7, restarted.author_candidates('uid:55').rowids)

    def test_bounded_overflow_gap_and_vacuum_invalidate(self):
        self.index = self.new_index(change_capacity=4)
        for n in range(8):
            self.save(n, uid='100')
        self.settle()
        for n in range(10, 22):
            self.save(n, uid='101')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM catalog_index_changes').fetchone()[0], 4)
        self.assertFalse(self.index.author_candidates('uid:101').ready)
        self.index.sync_once()
        self.assertEqual(self.index.status()['backfill_rowid'], 2)
        self.settle()
        with self.store.connect() as db:
            db.execute('DELETE FROM works WHERE rowid=2')
        self.settle()
        with self.store.connect() as db:
            before = db.execute('PRAGMA schema_version').fetchone()[0]
            db.execute('VACUUM')
            self.assertNotEqual(db.execute('PRAGMA schema_version').fetchone()[0], before)
        self.assertFalse(self.index.author_candidates('uid:101').ready)
        self.settle()
        with self.store.connect() as db:
            expected = tuple(row[0] for row in db.execute(
                "SELECT rowid FROM works WHERE author_id='101' ORDER BY rowid DESC"))
        self.assertEqual(self.index.author_candidates('uid:101').rowids, expected)
        self.save(30, uid='102')
        self.save(31, uid='103')
        with self.store.connect() as db:
            db.execute('DELETE FROM catalog_index_changes WHERE seq=(SELECT MAX(seq)-1 FROM catalog_index_changes)')
        self.index.sync_once()
        self.assertFalse(self.index.status()['authors_ready'])
        self.settle()
        self.assertEqual(len(self.index.author_candidates('uid:102').rowids), 1)

    def test_corruption_self_heals_in_worker_and_stop_is_idempotent(self):
        self.save(1, desc='自愈检查', uid='101')
        self.settle()
        self.index.index_path.write_bytes(b'not a sqlite database\n' * 200)
        self.assertFalse(self.index.author_candidates('uid:101').ready)
        self.index.start()
        self.index.start()
        self.wait_for(lambda s: s['authors_ready'])
        self.assertEqual(self.index.author_candidates('uid:101').rowids, (1,))
        self.index.stop()
        self.index.stop()
        self.assertFalse(self.index.status()['running'])

    def test_budget_downgrades_fts_without_stopping_main_writes(self):
        self.index = self.new_index(max_bytes=64 * 1024)
        self.addCleanup(self.index.stop)
        for n in range(35):
            self.save(n, uid='42', desc='自愈预算测试' * 1000 + str(n))
        self.index.start()
        state = self.wait_for(lambda s: s['authors_ready'])
        self.assertFalse(state['fts_ready'])
        self.assertLessEqual(self.index.index_path.stat().st_size, 64 * 1024)
        self.save(99, uid='99')
        self.wait_for(lambda s: s['authors_ready'])
        self.assertEqual(self.index.author_candidates('uid:99').rowids, (36,))

    def test_evidenced_author_keys_and_conflicting_pair_never_bridge(self):
        sec = 'MS4wLjABsec_1'
        self.save(0, uid='101', sec_uid=sec, nickname='同名')
        self.save(1, uid='101', nickname='新名')
        self.save(2, sec_uid=sec, nickname='第三个名字')
        self.save('legacy-good', uid='101', sec_uid='NotFromPlatform', nickname='老名',
                  files=['UID101_老名_发布作品/作品.mp4'])
        self.save('legacy-bad', uid='101', nickname='同名', files=['UID111_同名_发布作品/作品.mp4'])
        self.save('legacy-nick', uid='同名', nickname='同名', files=['同名/作品.mp4'])
        self.save('legacy-traversal', uid='101', files=['../UID101_老名_发布作品/作品.mp4'])
        self.save(7, nickname='同名')
        self.save(8, uid='202', nickname='同名')
        self.save('work-unverified', uid='101', sec_uid=sec)
        with self.store.connect() as db:
            db.execute("UPDATE works SET author_id='101' WHERE rowid=8")
            db.execute("INSERT INTO authors(id,name,url,enabled,interval_minutes) VALUES('12abef','同名','https://www.douyin.com/user/foo',0,42)")
        self.assertFalse(self.index.author_candidates('uid:101').ready)
        self.settle()
        first = self.index.author_candidates('uid:101', limit=2)
        self.assertTrue(first.has_more)
        self.assertEqual(first.rowids, (4, 3))
        self.assertEqual(self.index.author_candidates('uid:101', before_rowid=3, limit=2).rowids, (2, 1))
        self.assertEqual(self.index.author_candidates(f'sec_uid:{sec}').rowids, (4, 3, 2, 1))
        self.assertEqual(self.index.author_candidates('sec_uid:NotFromPlatform').rowids, ())
        self.assertEqual(self.index.author_candidates('sec_uid:12abef').rowids, ())
        self.assertFalse(self.index.author_candidates('同名').ready)
        self.save(11, uid='202', sec_uid=sec)
        self.settle()
        self.assertEqual(self.index.author_candidates('uid:101').rowids, (4, 2, 1))
        self.assertEqual(self.index.author_candidates('uid:202').rowids, (11, 9))
        self.assertEqual(self.index.author_candidates(f'sec_uid:{sec}').rowids, (11, 3, 1))
        with self.store.connect() as db:
            db.execute('DELETE FROM works WHERE id=?', (platform_id(11),))
        self.settle()
        self.assertEqual(self.index.author_candidates('uid:101').rowids, (4, 3, 2, 1))
        self.save(12, uid='101', sec_uid='MS4wLjABsec_2')
        self.settle()
        self.assertEqual(self.index.author_candidates('uid:101').rowids, (11, 4, 2, 1))

    def test_old_1413_store_runs_reads_and_writes_with_hooks_and_reupgrade(self):
        source = subprocess.check_output(['git', 'show', '4f1c6a19f70e400783a06fd3fccaca0ca47beea4:app/store.py'],
                                         cwd=Path(__file__).resolve().parents[1])
        module = types.ModuleType('app._rollback_1413_fixture')
        module.__package__ = 'app'
        exec(compile(source, '1.4.13:app/store.py', 'exec'), module.__dict__)
        self.save(1, desc='升级之前作品', uid='101')
        self.settle()
        base_status = self.index.status()
        self.index.stop()
        old = module.Store(self.tmp.name)
        self.assertEqual(len(old.library('升级之前')['items']), 1)
        self.save(1, store=old, desc='旧版改写作品', uid='101')
        self.save(2, store=old, desc='旧版新增作品', uid='102')
        self.save('legacy-deleted', store=old, desc='旧库清理', uid='104',
                  files=['UID104_旧_发布作品/作品.mp4'])
        self.assertEqual(len(old.library('旧版')['items']), 2)
        old.prune_legacy('another-scan')
        with old.connect() as db:
            self.assertEqual([row[1] for row in db.execute('PRAGMA table_info(works)')],
                             ['id', 'description', 'author', 'author_id', 'type', 'created_at', 'files', 'metadata'])
            trigger_sql = ' '.join(r[0] for r in db.execute(
                "SELECT sql FROM sqlite_schema WHERE type='trigger' AND tbl_name='works'"))
            self.assertNotIn('fts', trigger_sql.lower())
            self.assertNotIn('search_index', trigger_sql)
        self.store = Store(self.tmp.name)
        self.index = self.new_index()
        self.assertFalse(self.index.author_candidates('uid:102').ready)
        self.settle()
        self.assertGreater(self.index.status()['indexed_seq'], base_status['indexed_seq'])
        self.assertEqual(self.index.author_candidates('uid:102').rowids, (2,))
        self.assertEqual(self.index.author_candidates('uid:104').rowids, ())
        if self.index.status()['fts_supported']:
            self.assert_like('%旧版%')
            self.assert_like('%升级之前%')

    def test_replace_and_rolled_back_writes_keep_watermark_correct(self):
        original = self.save(1, uid='101')
        self.save(2, uid='202')
        self.settle()
        watermark = self.index.status()['indexed_seq']
        with self.store.connect() as db:
            db.execute('DELETE FROM works')
            db.rollback()
        self.assertEqual(self.index.status()['indexed_seq'], watermark)
        with self.store.connect() as db:
            db.execute("INSERT OR REPLACE INTO works VALUES(?, '', '', '303', '', '', '[]', ?)",
                       (original, json.dumps({'id': original, 'uid': '303'})))
        self.settle()
        self.assertEqual(self.index.author_candidates('uid:101').rowids, ())
        self.assertEqual(self.index.author_candidates('uid:303').rowids, (3,))

    def test_never_rebuilds_over_main_or_an_unrelated_sqlite_database(self):
        with self.assertRaises(ValueError):
            CatalogIndex(self.store.path, index_path=self.store.path)
        with self.assertRaises(ValueError):
            CatalogIndex(self.store.path, index_path=str(self.store.path) + '-wal')
        other = Path(self.tmp.name) / 'unrelated.db'
        with closing(sqlite3.connect(other)) as db:
            db.execute('CREATE TABLE untouched(x)')
        worker = self.new_index(index_path=other)
        self.assertFalse(worker.sync_once())
        with closing(sqlite3.connect(other)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_schema").fetchall(), [('untouched',)])


class AuthorEvidenceTests(unittest.TestCase):
    def test_old_collection_metadata_does_not_prove_a_work_author(self):
        for folder in ('喜欢作品', '收藏作品', '喜欢', '收藏'):
            with self.subTest(folder=folder):
                work_id = 'legacy-misattributed'
                files = json.dumps([f'UID123_收藏者_{folder}/作品.mp4'])
                self.assertIsNone(extract_author_evidence(work_id, files, json.dumps({'id': work_id, 'uid': '123'})))

    def test_evidence_helpers(self):
        work_id = platform_id(1)
        self.assertEqual(parse_author_key('uid:0123'), ('uid', '0123'))
        self.assertIsNone(parse_author_key('uid:true'))
        self.assertIsNone(parse_author_key('uid:0'))
        self.assertIsNone(parse_author_key('sec_uid:123'))
        self.assertIsNone(extract_author_evidence(work_id, '[]', '{"uid":123}'))
        self.assertIsNone(extract_author_evidence(work_id, '[]', '{bad'))
        evidence = extract_author_evidence(work_id, '[]', json.dumps({'id': work_id, 'uid': 123, 'sec_uid': 'MS4wLjAB-123'}))
        self.assertEqual((evidence.uid, evidence.sec_uid), ('123', 'MS4wLjAB-123'))
        self.assertIsNone(extract_author_evidence('legacy-path', '["UID123_老名_发布作品/x.mp4", "某处/y.jpg"]',
                                                  '{"id":"legacy-path","uid":"123"}'))


if __name__ == '__main__':
    unittest.main()
