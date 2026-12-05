"""Admin-only lightweight subscription feed and favorite-author pages."""

from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from .media_routes import signed_media
from .redaction import redact_text
from .subscription_cover import subscription_video_preview_url
from .subscription_store import list_favorite_authors, list_subscription_feed


def register_subscription_routes(app, store, authorize, auth_seed):
    """Mount with Authentication.require_admin and the existing media signing seed."""

    def page(read, **filters):
        try:
            with store.connect(read_only=True) as db:
                return read(db, **filters)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    def signed_asset(principal, work_id, index, *, playback=False):
        if index is None:
            return None
        try:
            asset = signed_media(auth_seed, principal.admin_epoch, 'work-original', work_id, index)
        except ValueError:
            return None
        if playback:
            asset['playback_url'] = f'/api/media/{work_id}/{index}/playback'
        return asset

    @app.get('/api/subscriptions/feed')
    def subscription_feed(
        author_key: str | None = Query(default=None, max_length=136),
        cursor: str | None = Query(default=None, max_length=2048),
        limit: int = Query(default=30, ge=1, le=100),
        principal=Depends(authorize),
    ):
        result = page(list_subscription_feed, author_key=author_key, cursor=cursor, limit=limit)
        for item in result['items']:
            cover_index = item.pop('cover_index')
            cover = signed_asset(principal, item['work_id'], cover_index)
            item['cover'] = {**cover, 'index': cover_index} if cover is not None else None
            item['playback'] = signed_asset(principal, item['work_id'], item.pop('playback_index'), playback=True)
            if item['playback'] is not None:
                item['video_preview_url'] = subscription_video_preview_url(item['work_id'])
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @app.get('/api/subscriptions/authors', dependencies=[Depends(authorize)])
    def subscription_authors(
        starred: bool | None = None,
        q: str | None = Query(default=None, max_length=100),
        cursor: str | None = Query(default=None, max_length=2048),
        limit: int = Query(default=50, ge=1, le=100),
    ):
        result = page(list_favorite_authors, starred=starred, q=q, cursor=cursor, limit=limit)
        for item in result['items']:
            item['last_error'] = redact_text(item['last_error'], registry=store.secret_registry)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
