"""Author management routes, with the Sender allowlist enforced before writes."""

import hashlib
import time
from typing import Literal

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .author_count import SEC_UID_PATTERN
from .blocking import run_blocking
from .core import normalize_input
from .library_authors import parse_author_key
from .redaction import redact_text, safe_exception
from .store import FREQUENCIES, author_target_id


Frequency = Literal["once", "daily", "three_days", "weekly", "monthly", "quarterly", "yearly"]


class AuthorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=2000)
    name: str = Field(default="", max_length=100)
    enabled: bool = False
    favorite: bool | None = None
    interval_minutes: int | None = Field(default=None, ge=5, le=525600)
    frequency: Frequency | None = None


class AuthorPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    interval_minutes: int | None = Field(default=None, ge=5, le=525600)
    frequency: Frequency | None = None
    starred: bool | None = None
    favorite: bool | None = None


def subscription_target(url):
    try:
        _, canonical = normalize_input(url, 'author')
        target = author_target_id(canonical)
    except ValueError:
        return ''
    return target if target.lower() != 'self' and parse_author_key(f'sec_uid:{target}') else ''


def register_author_routes(app, store, authorize, sender_or_admin, *,
                           database, known_author, schedule_author_name, public_task, count_cache):
    """Mount in place of the inline author routes, reusing the worker and name resolution callbacks."""

    def sender_fields(allowed, detail):
        async def authorize_fields(request: Request, principal=Depends(sender_or_admin)):
            if not principal.is_admin:
                try:
                    fields = await request.json()
                except ValueError:
                    # Invalid JSON still uses FastAPI's normal input validation.
                    return principal
                if isinstance(fields, dict) and fields.keys() - allowed:
                    raise HTTPException(403, detail)
            return principal
        return authorize_fields

    create_author_principal = sender_fields({"url", "name", "frequency"}, "Sender 无权设置这些订阅字段")
    patch_author_principal = sender_fields({"frequency"}, "Sender 只能调整订阅频率")

    def public_authors(authors, *, sender=False):
        result_fields = {'last_error', 'last_result'}
        authors = [{key: (redact_text(value, registry=store.secret_registry) if key in result_fields else value)
                    for key, value in author.items() if not sender or key not in result_fields} for author in authors]
        targets = [subscription_target(author['url']) for author in authors]
        confirmed = store.confirmed_author_identities(set(targets) - {''})
        return [author | {'author_key': f'sec_uid:{target}', 'sec_uid': target} if target in confirmed else author
                for author, target in zip(authors, targets)]

    def get_author(author_id):
        author = store.author(author_id)
        if not author:
            raise HTTPException(404, "博主不存在")
        return author

    def save_author(body, author_id, url, name):
        if body.favorite is not None:
            existing = store.author_by_url(url)
            if existing:
                if name:
                    store.fill_author_name(name, author_ids=(existing['id'],))
                return store.patch_author(existing['id'], favorite=body.favorite)
        author = store.save_author(author_id, url, name,
                                   body.frequency != "once" if body.frequency else body.enabled,
                                   FREQUENCIES[body.frequency] if body.frequency else body.interval_minutes or store.setting("interval_minutes", 129600))
        if body.frequency and author["enabled"]:
            store.mark_author_scheduled(author["id"], reset=True)
        if body.favorite is not None:
            store.patch_author(author['id'], favorite=body.favorite)
        return store.author(author["id"])

    @app.get("/api/authors/history", dependencies=[Depends(authorize)])
    def author_history():
        return public_authors(store.author_history())

    @app.get("/api/authors")
    def authors(principal=Depends(sender_or_admin)):
        return public_authors(store.authors(), sender=not principal.is_admin)

    @app.get("/api/sender/author-state")
    async def sender_author_state(sec_uid: str | None = Query(default=None, pattern=SEC_UID_PATTERN),
                                  url: str | None = Query(default=None, max_length=2000),
                                  author_id: str | None = Query(default=None, min_length=1, max_length=128),
                                  principal=Depends(sender_or_admin)):
        url_key = None
        if url:
            try:
                _, canonical = normalize_input(url, 'author')
                target = author_target_id(canonical)
                url_key = f'sec_uid:{target}' if target else canonical.split('?', 1)[0].rstrip('/')
            except ValueError:
                if not (sec_uid or author_id):
                    raise HTTPException(422, "只接受有效的抖音博主页链接") from None
        sender = not principal.is_admin

        def local_state():
            author, tasks, target = store.sender_author_state(sec_uid, author_id, url_key)
            author = public_authors([author], sender=sender)[0] if author else None
            tasks = [public_task(task, legacy_message=True, sender=sender, include_preview=False) for task in tasks]
            return author, tasks, target

        author, tasks, target = await run_blocking(local_state)
        entry = await count_cache.peek(target) if target else None
        return JSONResponse(
            {'matched': bool(author or tasks), 'author': author, 'tasks': tasks,
             'author_count': {'count': entry.profile['count'] if entry else None,
                              'source': ('stale_cache' if entry.stale else 'cache') if entry else None,
                              'cached': entry is not None},
             'server_ts': int(time.time())},
            headers={'Cache-Control': 'no-store'},
        )

    @app.post("/api/authors")
    async def add_author(body: AuthorInput, principal=Depends(create_author_principal)):
        try:
            _, url = normalize_input(body.url, "author")
        except ValueError as exc:
            raise HTTPException(422, safe_exception(exc, registry=store.secret_registry)) from None
        if "\n" in url:
            raise HTTPException(422, "每次添加一个博主")
        author_id = hashlib.sha256(url.encode()).hexdigest()[:16]
        name = await known_author(url, body.name)
        author = await database(save_author, body, author_id, url, name)
        if not name:
            schedule_author_name(url, author_id=author['id'])
        return (await run_blocking(public_authors, [author], sender=not principal.is_admin))[0]

    @app.get("/api/authors/{author_id}", dependencies=[Depends(authorize)])
    def author_detail(author_id: str):
        return public_authors([get_author(author_id)])[0]

    @app.patch("/api/authors/{author_id}")
    def patch_author(author_id: str, body: AuthorPatch, principal=Depends(patch_author_principal)):
        get_author(author_id)
        values = body.model_dump(exclude_none=True)
        frequency = values.pop("frequency", None)
        if frequency:
            values.update(enabled=frequency != "once", interval_minutes=FREQUENCIES[frequency])
        if not values:
            raise HTTPException(422, "没有需要修改的设置")
        author = store.patch_author(author_id, **values)
        if not author:
            raise HTTPException(404, "博主不存在")
        if (frequency or body.enabled is True or body.interval_minutes) and author["enabled"]:
            store.mark_author_scheduled(author_id, reset=True)
        return public_authors([get_author(author_id)], sender=not principal.is_admin)[0]

    @app.delete("/api/authors/{author_id}", dependencies=[Depends(authorize)])
    def delete_author(author_id: str):
        with store.connect() as db:
            removed = db.execute("DELETE FROM authors WHERE id=?", (author_id,)).rowcount
        if not removed:
            raise HTTPException(404, "博主不存在")
        return {'deleted': author_id}

    @app.post("/api/authors/{author_id}/check")
    def check_author(author_id: str, principal=Depends(sender_or_admin)):
        author = get_author(author_id)
        store.mark_author_scheduled(author_id, reset=True)
        name = store.known_author_name(author["url"])
        return public_task(store.create_task(author["url"], "author", author_id=author_id,
                                             preview=[{'nickname': name}] if name else None), sender=not principal.is_admin)
