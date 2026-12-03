import hashlib
import json
import re
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Request, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool


class CommentChannel(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channel: Literal['browser', 'core']


class BatchStart(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channel: Literal['browser', 'core']
    allow_primary: StrictBool = False
    request_id: str = Field(pattern=r'^[a-f0-9]{32}$')


class BatchResume(BaseModel):
    model_config = ConfigDict(extra='forbid')
    allow_primary: StrictBool = False


def comment_targets(store, author_id, *, include_author=False):
    with store.connect() as db:
        db.execute('BEGIN')
        registered = db.execute('SELECT url,name FROM authors WHERE id=?', (author_id,)).fetchone()
        matches = [(registered['url'], registered['name'])] if registered else []
        for link, in db.execute("""SELECT DISTINCT t.link FROM tasks t WHERE t.kind='author'
            AND NOT EXISTS (SELECT 1 FROM authors a WHERE a.url=t.link)"""):
            if hashlib.sha256(link.encode()).hexdigest()[:16] == author_id:
                matches.append((link, ''))
        if len(matches) != 1:
            raise HTTPException(404, '博主不存在或身份不唯一')
        url, author_name = matches[0]
        try:
            parsed = urlsplit(url)
            path = re.fullmatch(r'/user/([A-Za-z0-9_-]{6,128})/?', parsed.path)
            valid = parsed.scheme == 'https' and parsed.hostname in ('www.douyin.com', 'douyin.com') and not parsed.username and not parsed.password and parsed.port in (None, 443) and path
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(409, '此博主主页无法确认真实身份，无法批量补全评论')
        sec_uid = path[1]
        uids = set()
        for row in db.execute("""SELECT link,preview FROM tasks WHERE kind='author' AND (link=? OR author_id=?)
                              ORDER BY created_at DESC,rowid DESC""", (url, author_id)):
            try:
                items = json.loads(row['preview'])
            except (ValueError, TypeError):
                continue
            if not isinstance(items, list):
                continue
            if not registered and not author_name and row['link'] == url:
                author_name = items[0].get('nickname', '') if items and isinstance(items[0], dict) else ''
                author_name = author_name or '博主信息待获取'
            for item in items:
                if isinstance(item, dict) and item.get('sec_uid') == sec_uid and re.fullmatch(r'[0-9]{1,32}', str(item.get('uid') or '')):
                    uids.add(str(item['uid']))
        identity_limited = len(uids) != 1
        identities = [sec_uid] + (list(uids) if not identity_limited else [])
        rows = db.execute("""SELECT w.id, COUNT(a.id) AS alias_count, MIN(a.id) AS alias
            FROM works w LEFT JOIN work_aliases a ON a.work_id=w.id
            WHERE w.author_id IN (""" + ','.join('?' for _ in identities) + """)
            GROUP BY w.id ORDER BY w.rowid DESC""", identities).fetchall()
    targets, seen, skipped, duplicates = [], set(), 0, 0
    for row in rows:
        local_id = row['id']
        real_id = local_id if re.fullmatch(r'[0-9]{19}', local_id or '') else row['alias'] if row['alias_count'] == 1 else None
        if not real_id or not re.fullmatch(r'[0-9]{19}', real_id):
            skipped += 1
        elif real_id in seen:
            duplicates += 1
        else:
            seen.add(real_id)
            targets.append({'work_id': local_id, 'real_id': real_id})
    result = {'targets': targets, 'matched': len(targets), 'skipped': skipped,
              'duplicates': duplicates, 'identity_limited': identity_limited}
    return (result, author_name) if include_author else result


def register_comment_entry(app, store, authorize, batch_service=None, sender_or_admin=None):
    sender_or_admin = sender_or_admin or authorize
    @app.get('/api/comment-channel', dependencies=[Depends(authorize)])
    def get_channel():
        channel = store.setting('comment_channel', 'browser')
        return JSONResponse({'channel': channel if channel in ('browser', 'core') else 'browser'}, headers={'Cache-Control': 'no-store'})

    @app.put('/api/comment-channel', dependencies=[Depends(authorize)])
    def put_channel(body: CommentChannel):
        store.set_setting('comment_channel', body.channel)
        return JSONResponse({'channel': body.channel}, headers={'Cache-Control': 'no-store'})

    @app.get('/api/authors/{author_id}/comment-targets', dependencies=[Depends(authorize)])
    def get_comment_targets(author_id: str):
        return JSONResponse(comment_targets(store, author_id), headers={'Cache-Control': 'no-store'})

    if batch_service:
        @app.post('/api/authors/{author_id}/comment-batches')
        def start_comment_batch(author_id: str, body: BatchStart, principal=Depends(authorize)):
            return JSONResponse(batch_service.start(author_id, body.model_dump(), principal=principal), headers={'Cache-Control': 'no-store'})

        @app.get('/api/comment-batches/current', dependencies=[Depends(authorize)])
        def current_comment_batch():
            return JSONResponse(batch_service.status(), headers={'Cache-Control': 'no-store'})

        @app.post('/api/comment-batches/{batch_id}/stop')
        def stop_comment_batch(batch_id: str, request: Request, principal=Depends(sender_or_admin)):
            return JSONResponse(batch_service.stop(batch_id, principal=principal, handoff=request.headers.get('X-Cloudrift-Comment-Handoff')), headers={'Cache-Control': 'no-store'})

        @app.post('/api/comment-batches/{batch_id}/pause')
        def pause_comment_batch(batch_id: str, request: Request, principal=Depends(sender_or_admin)):
            return JSONResponse(batch_service.pause(batch_id, principal=principal, handoff=request.headers.get('X-Cloudrift-Comment-Handoff')), headers={'Cache-Control': 'no-store'})

        @app.post('/api/comment-batches/{batch_id}/resume')
        def resume_comment_batch(batch_id: str, body: BatchResume, principal=Depends(authorize)):
            return JSONResponse(batch_service.resume(batch_id, body.allow_primary, principal=principal), headers={'Cache-Control': 'no-store'})

        @app.get('/api/comment-batches/{batch_id}/browser')
        def browser_comment_batch(batch_id: str, request: Request, principal=Depends(sender_or_admin)):
            return JSONResponse(batch_service.browser_current(batch_id, principal=principal, handoff=request.headers.get('X-Cloudrift-Comment-Handoff')), headers={'Cache-Control': 'no-store'})
