"""Bounded library pages and single-work playback metadata."""

import hashlib
import re
import secrets
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from .media_routes import signed_work_files
from .net_guard import EgressPurpose, validate_url, EgressDenied
from .library_authors import (author_counterpart, extract_author_evidence, indexed_counterpart,
                              parse_author_key, register_library_author_routes)
from .library_index import GALLERY_SORTS, MEDIA_KINDS, gallery_assets
from .library_cursor import CursorMismatch, CursorState, LibraryCursor
from .media_signing import build_signed_media_url
from .store import AmbiguousAliasError, Store, UnverifiableAliasError, random_work_permutation
from .work_lookup import find_projected_work


_WINDOW = 256
_SCAN_BUDGET = 2048
_MAX_ROWID = 2**63 - 1
_PLATFORM_ID = r'[0-9]{19}'
_FAVORITE = 'EXISTS(SELECT 1 FROM favorites WHERE work_id=w.id)'
_FEED_FIELDS = 'w.rowid,w.*'
_GALLERY_FIELDS = 'w.rowid,w.id,w.description,w.author,w.author_id,w.type'
_SEARCH = '(w.description LIKE ? OR w.author LIKE ? OR w.id=? OR w.id=(SELECT work_id FROM work_aliases WHERE id=?))'


def _standard_work_link(value):
    if not value.startswith(('https://', 'http://')) or any(char.isspace() for char in value):
        return None
    try:
        validate_url(value, EgressPurpose.SHARE)
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)):
            return None
    except (ValueError, EgressDenied):
        return None
    match = re.fullmatch(rf'/(?:share/)?(?:video|note)/({_PLATFORM_ID})/?', parsed.path)
    return match[1] if match else None


def _author_key(row):
    evidence = extract_author_evidence(row['id'], row['files'], row['metadata'])
    if evidence:
        return f'sec_uid:{evidence.sec_uid}' if evidence.sec_uid else f'uid:{evidence.uid}'
    return None


def _feed_item(row, auth_seed, epoch):
    item = Store.work_dict(row)
    item.pop('rowid', None)
    item['author_key'] = _author_key(row)
    item['files'] = signed_work_files(auth_seed, epoch, item['id'], item['files'])
    return item


def _gallery_items(db, rows, cached, auth_seed, epoch):
    if not rows:
        return []
    assets = gallery_assets(db, [row['rowid'] for row in rows], cached)
    alias_targets = [row['id'] for row in rows if assets[row['rowid']][4]]
    aliases = {}
    if alias_targets:
        marks = ','.join('?' for _ in alias_targets)
        aliases = {target: alias for target, alias in db.execute(f"""SELECT a.work_id,a.id FROM work_aliases a
            WHERE a.work_id IN ({marks})
              AND NOT EXISTS (SELECT 1 FROM work_aliases b WHERE b.work_id=a.work_id AND b.id!=a.id)
              AND NOT EXISTS (SELECT 1 FROM works direct WHERE direct.id=a.id)""", alias_targets)
                   if re.fullmatch(_PLATFORM_ID, alias)}
    items = []
    for row in rows:
        local_id = row['id']
        author_key, duration, image_count, cover_index, _ = assets[row['rowid']]
        cover = None
        if cover_index is not None:
            try:
                cover = build_signed_media_url(auth_seed, epoch, 'work-original', local_id, cover_index)
            except ValueError:
                pass  # Unsignable historical IDs need a placeholder, too.
        items.append({'id': local_id,
                      'platform_work_id': local_id if re.fullmatch(_PLATFORM_ID, local_id) else aliases.get(local_id),
                      'title': row['description'] or '', 'author_name': row['author'] or '', 'author_key': author_key,
                      'type': row['type'], 'duration_s': None if duration == -1 else duration,
                      'image_count': image_count, 'cover': cover, 'favorite': bool(row['favorite'])})
    return items


def _type_filter(media_type):
    kinds = MEDIA_KINDS.get(media_type, ())
    return (' AND w.type IN (' + ','.join('?' for _ in kinds) + ')' if kinds else ''), kinds


def _rowid_where(state, column='w.rowid'):
    if state.position is None:
        return f'{column}<=?', state.ceiling
    return f'{column}<?', state.position


def _random_page(db, state, limit, works, media_type):
    ceiling, seed, position = state
    if ceiling <= 0:
        return [], None, 'end'
    start, step = random_work_permutation(seed, ceiling)
    position = position or 0
    stop = min(ceiling, position + _SCAN_BUDGET)
    selected = []
    page_state = 'end'
    type_sql, kinds = _type_filter(media_type)
    while position < stop and page_state != 'more':
        end = min(stop, position + max(64, limit + 1 - len(selected)))
        ids = [1 + (start + i * step) % ceiling for i in range(position, end)]
        found = {row[0] for row in db.execute(
            f"SELECT w.rowid FROM works w WHERE w.rowid IN ({','.join('?' for _ in ids)}){type_sql}", (*ids, *kinds))}
        for offset, rowid in enumerate(ids, start=position):
            if rowid in found:
                if len(selected) == limit:
                    # Leave the lookahead row for the next request.
                    position, page_state = offset, 'more'
                    break
                selected.append(rowid)
        else:
            position = end
    if page_state != 'more' and position < ceiling:
        page_state = 'scan_pending'
    rows = []
    if selected:
        found = {row['rowid']: row for row in db.execute(
            works + f" WHERE w.rowid IN ({','.join('?' for _ in selected)})", selected)}
        rows = [found[rowid] for rowid in selected]
    return rows, None if page_state == 'end' else position, page_state


def _favorites_page(db, state, limit, fields, media_type):
    where = 'w.rowid<=?'
    args = (state.ceiling,)
    if state.position is not None:
        where += ' AND (f.created_at,f.work_id)<(?,?)'
        args += tuple(state.position)
    type_sql, kinds = _type_filter(media_type)
    rows = db.execute(f"""SELECT {fields},f.created_at AS favorited_at,1 AS favorite
        FROM favorites f INDEXED BY favorites_order CROSS JOIN works w ON w.id=f.work_id
        WHERE {where}{type_sql} ORDER BY f.created_at DESC,f.work_id DESC LIMIT ?""",
                      (*args, *kinds, limit + 1)).fetchall()
    if len(rows) <= limit:
        return rows, None, 'end'
    last = rows[limit - 1]
    return rows[:limit], [last['favorited_at'], last['id']], 'more'


def _search_candidates(db, index, state, author_key, pattern, exact_ids, cap):
    where, boundary = _rowid_where(state, 'rowid')
    before = state.position if state.position is not None else (
        state.ceiling + 1 if state.ceiling < _MAX_ROWID else None)
    if author_key:
        page = index.author_candidates(author_key, before_rowid=before, limit=cap, main_db=db)
        return page.rowids, page.has_more, '' if page.ready else page.reason or 'building'
    if pattern:
        page = index.fts_candidates(pattern, before_rowid=before, limit=cap, main_db=db)
        # A dense hit window is cheaper to walk directly than to keep merging posting lists.
        dense = page.has_more and page.rowids[0] - page.rowids[-1] < 4 * len(page.rowids)
        if page.ready and not dense:
            # Don't emit a low exact hit until all higher FTS candidates have been covered.
            extra = (rid for rid in exact_ids if rid <= state.ceiling and (before is None or rid < before)
                     and (not page.has_more or rid >= page.rowids[-1]))
            merged = sorted(set(page.rowids).union(extra), reverse=True)
            return merged[:cap], page.has_more or len(merged) > cap, ''
    candidates = db.execute(f'SELECT rowid FROM works WHERE {where} ORDER BY rowid DESC LIMIT ?',
                            (boundary, cap + 1)).fetchall()
    return [row[0] for row in candidates[:cap]], len(candidates) > cap, ''


def _main_author_rowids(db, author_key):
    # A partial catalog cannot rule out a conflicting UID/sec_uid pair elsewhere.
    if db.execute('SELECT rowid FROM works ORDER BY rowid LIMIT 1 OFFSET ?', (_SCAN_BUDGET,)).fetchone():
        return None
    kind, value = parse_author_key(author_key)
    rows = db.execute('SELECT rowid,id,files,metadata FROM works ORDER BY rowid DESC LIMIT ?', (_SCAN_BUDGET,))
    evidence = {
        row['rowid']: found for row in rows
        if (found := extract_author_evidence(row['id'], row['files'], row['metadata']))
    }
    pairs = {author for author in evidence.values() if author.uid and author.sec_uid}

    def related(column, identity, other):
        return tuple({getattr(author, other) for author in pairs if getattr(author, column) == identity})

    counterpart = author_counterpart(kind, value, related)
    return tuple(rid for rid, author in evidence.items()
                 if getattr(author, kind) == value or (counterpart and getattr(author, counterpart[0]) == counterpart[1]))


def _search_filters(q, author, favorite):
    predicates, args = [], []
    if q:
        predicates.append(_SEARCH)
        args.extend((f'%{q}%', f'%{q}%', q, q))
    if author:
        predicates.append('(w.author_id=? OR w.author=?)')
        args.extend((author, author))
    if favorite:
        predicates.append(_FAVORITE)
    return ''.join(' AND ' + predicate for predicate in predicates), args


def _search_page(db, index, state, limit, q, author_key, author, favorite, works):
    suffix, args = _search_filters(q, author, favorite)
    pattern = f'%{q}%' if q else ''
    exact_ids = ()
    if q and not author_key:
        exact_ids = tuple(row[0] for row in db.execute(
            'SELECT rowid FROM works WHERE id IN (?, (SELECT work_id FROM work_aliases WHERE id=?))', (q, q)))
    rows, scanned, position = [], 0, state.position
    main_authors = None
    while scanned < _SCAN_BUDGET:
        cap = min(_WINDOW, _SCAN_BUDGET - scanned)
        if main_authors is None:
            candidates, more, unavailable = _search_candidates(
                db, index, state._replace(position=position), author_key, pattern, exact_ids, cap)
            if unavailable:
                main_authors = _main_author_rowids(db, author_key)
                if main_authors is None:
                    return [], state.position, 'index_pending', unavailable
        if main_authors is not None:
            matching = [rid for rid in main_authors if rid <= state.ceiling and (position is None or rid < position)]
            candidates, more = matching[:cap], len(matching) > cap
        if candidates:
            marks = ','.join('?' for _ in candidates)
            rows.extend(db.execute(f'{works} WHERE w.rowid IN ({marks}){suffix} ORDER BY w.rowid DESC LIMIT ?',
                                   (*candidates, *args, limit + 1 - len(rows))))
            if len(rows) > limit:
                return rows[:limit], rows[limit - 1]['rowid'], 'more', ''
            position = candidates[-1]
            scanned += len(candidates)
        if not more:
            return rows, None, 'end', ''
    return rows, position, 'scan_pending', ''


def _exact_page(db, index, state, work_id, author_key, author, favorite, works, view, media_type):
    row = (find_projected_work(db, work_id, works) if view == 'gallery'
           else Store.find_work_row(db, work_id, include_favorite=True))
    if row is None or row['rowid'] > state.ceiling:
        return [], None, 'end', ''
    if ((favorite and not row['favorite']) or (author and author not in (row['author_id'], row['author']))
            or (media_type != 'all' and row['type'] not in MEDIA_KINDS[media_type])):
        return [], None, 'end', ''
    if author_key:
        rid = row['rowid']
        before = rid + 1 if rid < _MAX_ROWID else None
        page = index.author_candidates(author_key, before_rowid=before, limit=1, main_db=db)
        rowids = page.rowids if page.ready else _main_author_rowids(db, author_key)
        if rowids is None:
            return [], None, 'index_pending', page.reason
        if rid not in rowids:
            return [], None, 'end', ''
    return [row], None, 'end', ''


def _title_hash(title):
    return hashlib.sha256(title.encode()).hexdigest()


def _rank_position(sort, rowid, value):
    if sort == 'newest':
        return rowid
    if sort == 'title_asc' and len(value.encode()) > 120:
        return [rowid, _title_hash(value), True]
    return [rowid, value]


def _rank_candidates(db, ceiling, anchor, cap, media_type, sort):
    column, direction = GALLERY_SORTS[sort]
    order = f'{column} {direction}'
    if sort != 'newest':
        order += f',work_rowid {direction}'
    index_name = f'catalog_gallery_media_{sort}' if media_type != 'all' else f'catalog_gallery_{sort}'
    media_sql, media_args = (' AND media_type=?', (media_type,)) if media_type != 'all' else ('', ())
    source = f"""SELECT work_rowid,{column} FROM libcache.catalog_gallery INDEXED BY {index_name}
        WHERE work_rowid<=?{media_sql}"""

    def fetch(boundary='', params=(), limit=cap):
        return db.execute(f'{source}{boundary} ORDER BY {order} LIMIT ?',
                          (ceiling, *media_args, *params, limit)).fetchall()

    if anchor is None:
        return fetch()
    if sort == 'newest':
        return fetch(' AND work_rowid<?', (anchor,))
    rid, value = anchor
    comparison = '<' if direction == 'DESC' else '>'
    # Seek both the rest of the tied group and the next sort value via the composite index.
    tied = fetch(f' AND {column}=? AND work_rowid{comparison}?', (value, rid))
    return tied + fetch(f' AND {column}{comparison}?', (value,), cap - len(tied)) if len(tied) < cap else tied


def _ranked_page(db, state, limit, q, author_key, author, favorite, works, media_type, sort):
    suffix, args = _search_filters(q, author, favorite)
    if author_key:
        identity = parse_author_key(author_key)
        counterpart = indexed_counterpart(db, *identity, schema='libcache')
        pieces = [identity] + ([counterpart] if counterpart else [])
        key_sql = ' OR '.join(f'a.{kind}=?' for kind, _ in pieces)
        suffix += f' AND EXISTS (SELECT 1 FROM libcache.catalog_authors a WHERE a.work_rowid=w.rowid AND ({key_sql}))'
        args.extend(value for _, value in pieces)
    anchor = state.position
    if sort == 'title_asc' and anchor is not None and len(anchor) == 3:
        rid, digest, _ = anchor
        row = db.execute('SELECT title_key FROM libcache.catalog_gallery WHERE work_rowid=?', (rid,)).fetchone()
        if not row or _title_hash(row[0]) != digest:
            raise CursorMismatch('排序边界已变化，请刷新封面墙')
        anchor = (rid, row[0])
    rows, scanned = [], 0
    while scanned < _SCAN_BUDGET:
        cap = min(_WINDOW, _SCAN_BUDGET - scanned)
        candidates = _rank_candidates(db, state.ceiling, anchor, cap + 1, media_type, sort)
        batch = candidates[:cap]
        if batch:
            marks = ','.join('?' for _ in batch)
            matches = {row['rowid']: row for row in db.execute(
                f'{works} WHERE w.rowid IN ({marks}){suffix}', (*(row[0] for row in batch), *args))}
            for rid, value in batch:
                if rid in matches:
                    if len(rows) == limit:
                        return rows, _rank_position(sort, *last), 'more'
                    rows.append(matches[rid])
                    last = rid, value
            anchor = batch[-1][0] if sort == 'newest' else tuple(batch[-1])
            scanned += len(batch)
        if len(candidates) <= cap:
            return rows, None, 'end'
    return rows, (anchor if sort == 'newest' else _rank_position(sort, *anchor)), 'scan_pending'


def _route_error(code, detail):
    return JSONResponse({'code': code, 'detail': detail}, status_code=422, headers={'Cache-Control': 'no-store'})


def register_library_routes(app, store, index, authorize, auth_seed):
    register_library_author_routes(app, store, index, authorize, auth_seed)

    @app.get('/api/library/v2')
    def library_v2(
        q: str = Query(default='', max_length=200),
        author_key: str = Query(default='', max_length=136),
        author: str = Query(default='', max_length=200),
        work_id: str | None = Query(default=None, min_length=1, max_length=128),
        favorite: bool = False,
        mode: Literal['random', 'latest', 'search'] = 'latest',
        view: Literal['feed', 'gallery'] = 'feed',
        media_type: Literal['all', 'video', 'images'] = 'all',
        sort: Literal['newest', 'duration_desc', 'title_asc'] = 'newest',
        cursor: str | None = None,
        limit: int = Query(default=30, ge=1, le=100),
        seed: int | None = Query(default=None, ge=0, le=2**32 - 1),
        principal=Depends(authorize),
    ):
        if author_key and not parse_author_key(author_key):
            return _route_error('invalid_author_key', '作者身份须为 uid:… 或 sec_uid:…')
        exact = work_id or _standard_work_link(q)
        filtered = exact or q or author_key or author
        random_mode = mode == 'random' and not (filtered or favorite) and sort == 'newest'
        ranked = sort != 'newest' or (media_type != 'all' and not (random_mode or (favorite and not filtered)))
        fields = _GALLERY_FIELDS if view == 'gallery' else _FEED_FIELDS
        works = f'SELECT {fields},{_FAVORITE} AS favorite FROM works w'
        reason = ''
        cache_ready = None
        try:
            with store.connect(read_only=True) as db:
                db.execute('BEGIN')
                generation = db.execute("SELECT value FROM settings WHERE key='library_cursor_generation'").fetchone()[0]
                filters = (q, author_key, author, work_id, favorite, mode, view)
                if (media_type, sort) != ('all', 'newest'):
                    filters += (media_type, sort)
                codec = LibraryCursor(auth_seed, principal.admin_epoch, generation, filters)
                if cursor is not None:
                    state = codec.decode(cursor)
                    if seed is not None and seed != state.seed:
                        raise CursorMismatch('分页游标的随机种子已变化，请重新提交筛选条件')
                else:
                    ceiling = db.execute('SELECT MAX(rowid) FROM works').fetchone()[0]
                    chosen_seed = secrets.randbits(32) if random_mode and seed is None else seed
                    state = CursorState(ceiling if ceiling is not None else 0, chosen_seed)
                if exact:
                    rows, position, page_state, reason = _exact_page(
                        db, index, state, exact, author_key, author, favorite, works, view, media_type)
                elif ranked:
                    reason = index.attach_gallery(db)
                    cache_ready = not reason
                    if reason:
                        rows, position, page_state = [], state.position, 'index_pending'
                    else:
                        rows, position, page_state = _ranked_page(
                            db, state, limit, q, author_key, author, favorite, works, media_type, sort)
                elif random_mode:
                    rows, position, page_state = _random_page(db, state, limit, works, media_type)
                elif favorite and not filtered:
                    rows, position, page_state = _favorites_page(db, state, limit, fields, media_type)
                elif filtered:
                    rows, position, page_state, reason = _search_page(
                        db, index, state, limit, q, author_key, author, favorite, works)
                else:
                    where, boundary = _rowid_where(state)
                    rows = db.execute(f'{works} WHERE {where} ORDER BY w.rowid DESC LIMIT ?',
                                      (boundary, limit + 1)).fetchall()
                    position = rows[limit - 1]['rowid'] if len(rows) > limit else None
                    page_state = 'more' if position is not None else 'end'
                    rows = rows[:limit]
                if view == 'gallery':
                    if rows and cache_ready is None:
                        cache_ready = not index.attach_gallery(db)
                    items = _gallery_items(db, rows, cache_ready, auth_seed, principal.admin_epoch)
                else:
                    items = [_feed_item(row, auth_seed, principal.admin_epoch) for row in rows]
        except CursorMismatch as exc:
            return _route_error('cursor_mismatch', str(exc))
        except AmbiguousAliasError as exc:
            return _route_error('ambiguous_alias', str(exc))
        except UnverifiableAliasError as exc:
            return _route_error('alias_unverifiable', str(exc))
        next_cursor = None if page_state == 'end' else codec.encode(state._replace(position=position))
        response = {'items': items, 'next_cursor': next_cursor, 'page_state': page_state}
        if reason:
            response['index_reason'] = reason
        return JSONResponse(response, headers={'Cache-Control': 'no-store'})

    @app.get('/api/works/{work_id}')
    def work_detail(work_id: str, principal=Depends(authorize)):
        try:
            with store.connect(read_only=True) as db:
                db.execute('BEGIN')
                row = Store.find_work_row(db, work_id, include_favorite=True)
                if row is None:
                    raise HTTPException(404, '作品不存在')
                return JSONResponse(_feed_item(row, auth_seed, principal.admin_epoch), headers={'Cache-Control': 'no-store'})
        except AmbiguousAliasError as exc:
            return _route_error('ambiguous_alias', str(exc))
        except UnverifiableAliasError as exc:
            return _route_error('alias_unverifiable', str(exc))
