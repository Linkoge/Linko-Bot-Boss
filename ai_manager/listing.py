"""Bounded task listing for the manager, independent of per-record compressed history pages."""
from contextlib import closing

CARD_WINDOW = 10


def bounded_listing(db, *, table, columns, terminal, clock, scope=None, where='1', params=(),
                    active_order='rowid', limit=CARD_WINDOW, offset=0):
    """All matching unfinished rows (first page only) plus a SQL-limited page of terminal ones, newest first."""
    if offset < 0:
        raise ValueError('Offset must be nonnegative')
    predicate = f'({where})' + (' AND project_id=?' if scope else '')
    values = (*params, *((scope,) if scope else ()))
    with closing(db.connect()) as conn:
        conn.execute('BEGIN')  # Active rows and terminal pages share one read snapshot.
        def read(condition, order, extra=()):
            return [dict(row) for row in conn.execute(
                f'SELECT {columns} FROM {table} WHERE {predicate} AND {condition} ORDER BY {order}', (*values, *extra))]
        active = read(f'NOT ({terminal})', active_order) if offset == 0 else []
        finished = read(f'({terminal})', f'{clock} DESC,rowid DESC LIMIT ? OFFSET ?', (limit + 1, offset))
    has_more = len(finished) > limit
    return {'rows': active + finished[:limit], 'has_more': has_more, 'next_offset': offset + limit if has_more else None}
