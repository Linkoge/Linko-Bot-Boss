"""Publish shared picker preferences and preserve the legacy routing sync until local settings are adopted.

The Environment picker can edit a registered instance's model record directly. Default-provider operations
run inside the target instance because the catalog, launchers and logins belong to its service and worker users.
Main still publishes favorites and picker visibility to each registered instance."""
import json
import logging
import sqlite3

from . import chat_memory, model_settings, wiki_update
from .instance_models import ExistingDatabase, instances

KEYS = ('manager_favorites', model_settings.VISIBILITY, 'chat_compaction', wiki_update.TICK,
        chat_memory.KEEP + 'compact')
log = logging.getLogger(__name__)


def values(db):
    """What Main resolves now; None means "unset on Main": the instance's copy is removed so its defaults apply."""
    return {k: db.setting(k) for k in (model_settings.KEY, *KEYS)}


def apply(target, wanted):
    with target.transaction() as conn, model_settings.tasks_follow(conn):
        source = wanted[model_settings.KEY] or {}
        target_choice = model_settings.global_choice(target.setting)
        local_routing = 'default_provider' in source or 'default_provider' in target_choice
        local_compaction = (local_routing or (wanted['chat_compaction'] or {}).get('inherit_instance')
                            or (target.setting('chat_compaction') or {}).get('inherit_instance'))
        for key, value in wanted.items():
            if (key == model_settings.KEY and local_routing) or (key == 'chat_compaction' and local_compaction):
                continue
            if value is None:
                conn.execute('DELETE FROM settings WHERE key=?', (key,))
            else:
                conn.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                             (key, json.dumps(value)))
        # A per-project lock would override the global choice Main sets.
        if not local_routing:
            conn.execute("DELETE FROM settings WHERE key LIKE 'model\\_choice:%' ESCAPE '\\'")


def push(main_db, data_dir):
    """Copy Main's values into every registered instance; returns the names that could not be reached."""
    failed = []
    try:
        entries, wanted = instances(data_dir), values(main_db)
    except (ValueError, sqlite3.Error) as error:
        log.warning('instance_sync.skipped reason=%s', error)
        return failed
    for entry in entries:
        try:
            apply(ExistingDatabase(entry['data']), wanted)
        except (OSError, sqlite3.Error) as error:
            failed.append(entry['name'])
            log.warning('instance_sync.unreachable instance=%s reason=%s', entry['name'], error)
    return failed
