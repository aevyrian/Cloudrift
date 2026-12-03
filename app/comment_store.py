"""Bounded comment reads over the library's existing schema."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CommentWindow:
    status: dict
    last_id: str | None
    last_rowid: int | None
    last_asset_rowid: int | None


class CommentEntryLimit(RuntimeError):
    """More comments and attachments than the reader's entry budget."""


class CommentStore:
    def __init__(self, store):
        self.store = store

    def target_state(self, work_id):
        # Preserve Store's alias validation and constant-size state/counter lookup.
        return self.store.comment_target_state(work_id)

    def export_window(self, work_id):
        with self.store.connect(read_only=True) as db:
            db.execute('BEGIN')
            status = self.store._comment_state(db, work_id)
            last = db.execute('''SELECT (SELECT MAX(id) FROM comments WHERE work_id=?),
                (SELECT MAX(rowid) FROM comments), (SELECT MAX(rowid) FROM comment_assets)''',
                              (work_id,)).fetchone()
            return CommentWindow(status, *last)

    @staticmethod
    def _items(db, work_id, root_id, limit, *, offset=0, after=None, window=None, max_entries=None):
        link_cutoff = ' AND {alias}.rowid<=?' if window is not None else ''
        replies = link_cutoff.format(alias='r')
        target = link_cutoff.format(alias='p')
        query = f'''SELECT c.id,c.root_id,c.reply_to_id,c.reply_to_user,c.nickname,c.text,c.created_at,
            c.likes,c.first_saved_at,c.last_saved_at,
            (SELECT COUNT(*) FROM comments r WHERE r.work_id=c.work_id AND r.root_id=c.id{replies}) AS reply_count,
            (c.reply_to_id!='' AND NOT EXISTS(SELECT 1 FROM comments p
               WHERE p.work_id=c.work_id AND p.id=c.reply_to_id{target})) AS reply_target_missing
            FROM comments c WHERE c.work_id=?'''
        args = [window.last_rowid, window.last_rowid, work_id] if window is not None else [work_id]
        if root_id is not None:
            query += ' AND c.root_id=?'
            args.append(root_id)
        if window is not None:
            query += ' AND c.id<=? AND c.rowid<=?'
            args.extend((window.last_id, window.last_rowid))
            if after is not None:
                query += ' AND c.id>?'
                args.append(after)
            query += ' ORDER BY c.id LIMIT ?'
            args.append(limit)
        else:
            # Public offset pagination retains its original insertion order.
            query += ' ORDER BY c.rowid LIMIT ? OFFSET ?'
            args.extend((limit, offset))
        items = {}
        for row in db.execute(query, args):
            item = dict(row)
            item['reply_target_missing'] = bool(item['reply_target_missing'])
            item['attachments'] = []
            if window is None:
                item['work_id'] = work_id
            items[item['id']] = item
        if not items:
            return []
        if max_entries is not None and len(items) > max_entries:
            raise CommentEntryLimit

        fields = 'id,kind,status,error,comment_id' if window is None else 'id,kind,status,relative_path,comment_id'
        args = [work_id, *items]
        assets = f"SELECT {fields} FROM comment_assets WHERE work_id=? AND comment_id IN ({','.join('?' for _ in items)})"
        if window is not None:
            assets += ' AND rowid<=?'
            args.append(window.last_asset_rowid)
        remaining = None if max_entries is None else max_entries - len(items)
        assets += ' ORDER BY rowid'
        if remaining is not None:
            assets += ' LIMIT ?'
            args.append(remaining + 1)
        for n, row in enumerate(db.execute(assets, args)):
            if remaining is not None and n >= remaining:
                raise CommentEntryLimit
            asset = dict(row)
            items[asset.pop('comment_id')]['attachments'].append(asset)
        return list(items.values())

    def page(self, work_id, root_id='', offset=0, limit=50):
        with self.store.connect(read_only=True) as db:
            db.execute('BEGIN')
            items = self._items(db, work_id, root_id, limit + 1, offset=offset)
        return {'items': items[:limit], 'next_offset': offset + limit if len(items) > limit else None}

    def iter_batches(self, work_id, *, root_id=None, batch_size=500, window=None, max_entries=None):
        """Yield ID-ordered batches with a closed read transaction between pages.

        The high-water marks exclude later inserts. Updates/deletions are not a global
        snapshot, so export all formats in one pass and derive counts from emitted rows.
        """
        if type(batch_size) is not int or not 1 <= batch_size <= 500:
            raise ValueError('评论分页大小必须介于 1 和 500 之间')
        window = self.export_window(work_id) if window is None else window
        if window.last_id is None:
            return
        after = None
        remaining = max_entries
        while True:
            limit = batch_size if remaining is None else min(batch_size, remaining + 1)
            with self.store.connect(read_only=True) as db:
                db.execute('BEGIN')
                items = self._items(db, work_id, root_id, limit, after=after, window=window,
                                    max_entries=remaining)
            if not items:
                return
            after = items[-1]['id']
            if remaining is not None:
                remaining -= sum(1 + len(item['attachments']) for item in items)
            yield items
            if len(items) < limit or after == window.last_id:
                return
