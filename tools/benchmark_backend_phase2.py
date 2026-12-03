"""Benchmark only synthetic, temporary SQLite files. Run python tools/benchmark_backend_phase2.py --rows 50000."""
import argparse
import json
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.library_index import CatalogIndex
from app.store import Store


def make_work(i):
    uid = str(10000 + i % 2048)
    nickname = f'合成作者{i % 2048:04d}'
    topic = '稀有话题咖啡' if i % 1613 == 0 else ('样本美食川菜' if i % 9 == 0 else '合成作品日常')
    desc = f'{topic} 第{i:07d}条 {i * 9915494 % 999999:06d} MixCase 标题尾'
    if i % 4 == 0:
        return ({'id': f'legacy-{i:024x}', 'uid': uid, 'nickname': nickname, 'desc': desc, 'type': '视频'},
                [f'历史/UID{uid}_{nickname}_发布作品/{i}.mp4'])
    identity = {'uid': uid} if i % 5 != 1 else {}
    if i % 7 != 1:
        identity['sec_uid'] = f'MS4wLjAB_fake_{uid}'
    return ({'id': str(7000000000000000001 + i), 'nickname': nickname, 'desc': desc, 'type': '视频', **identity},
            [f'作品/{i}/video.mp4'])


def elapsed(fn, runs):
    timings = []
    for _ in range(runs):
        start = time.perf_counter()
        value = fn()
        timings.append((time.perf_counter() - start) * 1000)
    return round(statistics.median(timings), 3), value


def search(store, index, pattern, runs):
    with store.connect() as db:
        db.execute('BEGIN')
        predicate = '(description LIKE ? OR author LIKE ?)'
        params = (pattern, pattern)
        old_count_ms, matches = elapsed(lambda: db.execute(
            f'SELECT COUNT(*) FROM works WHERE {predicate}', params).fetchone()[0], runs)
        old_page_ms, expected = elapsed(lambda: tuple(r[0] for r in db.execute(
            f'SELECT rowid FROM works WHERE {predicate} ORDER BY rowid DESC LIMIT 30', params)), runs)
        details = {'pattern': pattern, 'matches': matches, 'old_exact_count_ms': old_count_ms, 'old_page_ms': old_page_ms}

        def recall_page():
            result, cursor, seen = [], None, 0
            while True:
                page = index.fts_candidates(pattern, main_db=db, before_rowid=cursor, limit=128)
                if not page.ready:
                    return None, page.reason
                if page.rowids:
                    placeholders = ','.join('?' for _ in page.rowids)
                    result.extend(r[0] for r in db.execute(
                        f'SELECT rowid FROM works WHERE rowid IN ({placeholders}) AND {predicate} ORDER BY rowid DESC',
                        (*page.rowids, *params)))
                    seen += len(page.rowids)
                if len(result) >= 30 or not page.has_more:
                    return tuple(result[:30]), seen
                cursor = page.rowids[-1]

        fts_page_ms, (actual, count_or_reason) = elapsed(recall_page, runs)
        if actual is None:
            return {**details, 'fallback_reason': count_or_reason}
        if expected != actual:
            raise RuntimeError(f'FTS and original LIKE differ for {pattern!r}')
        return {**details, 'fts_verified_page_ms': fts_page_ms, 'fts_candidates_examined': count_or_reason}


def benchmark(rows, runs, batch_size, no_fts):
    with tempfile.TemporaryDirectory(prefix='cloudrift-phase2-synthetic-') as tmp:
        store = Store(tmp)
        index = CatalogIndex(store.path, batch_size=batch_size, fts_enabled=not no_fts)
        started = time.perf_counter()
        for start in range(0, rows, 2500):
            store.save_works(make_work(i) for i in range(start, min(start + 2500, rows)))
        seed_seconds = time.perf_counter() - started
        started = time.perf_counter()
        batches = 0
        while index.sync_once():
            batches += 1
        build_seconds = time.perf_counter() - started
        state = index.status()
        if not state['authors_ready']:
            raise RuntimeError(f'Index did not settle: {state}')
        searches = [search(store, index, pattern, runs) for pattern in
                    ('%稀有话题咖啡%', '%样本美食%', '%样本美食_%尾%', '%mixcase%', '%美食%')]
        author_ms, authors = elapsed(lambda: index.author_candidates('uid:10103', limit=30), runs)
        if not authors.ready:
            raise RuntimeError(f'Author index not ready: {authors}')
        start = time.perf_counter()
        store.save_works([make_work(rows + 111)])
        write_ms = (time.perf_counter() - start) * 1000
        assert not index.author_candidates('uid:10103').ready
        start = time.perf_counter()
        index.sync_once()
        settle_ms = (time.perf_counter() - start) * 1000
        assert index.status()['authors_ready']
        return {
            'sqlite_version': sqlite3.sqlite_version, 'synthetic_rows': rows, 'runs': runs,
            'seed_seconds': round(seed_seconds, 3), 'backfill_seconds': round(build_seconds, 3),
            'checkpoint_batches': batches, 'sidecar_bytes': index.index_path.stat().st_size,
            'fts_ready': state['fts_ready'], 'fts_reason': state['fts_reason'], 'search': searches,
            'author_page_ms': author_ms, 'author_page_rows': len(authors.rowids),
            'write_with_hooks_ms': round(write_ms, 3), 'incremental_settle_ms': round(settle_ms, 3),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rows', type=int, default=100_000)
    parser.add_argument('--runs', type=int, default=7)
    parser.add_argument('--batch-size', type=int, default=500)
    parser.add_argument('--no-fts', action='store_true')
    args = parser.parse_args()
    if not (1 <= args.rows <= 5_000_000 and 1 <= args.runs <= 100 and 1 <= args.batch_size <= 500):
        parser.error('rows 1..5000000, runs 1..100, batch-size 1..500')
    print(json.dumps(benchmark(args.rows, args.runs, args.batch_size, args.no_fts), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
