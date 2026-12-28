"""Exact manager choices, live worker tiers and immutable task pins."""
import copy
import json
import logging
import re
import time
from contextlib import contextmanager

from .providers import provider_of, route_provider, start_for

KEY = 'model_choice'


class RouteBlocked(ValueError):
    """No provider turn may start until the retained choice is usable."""


DEFAULT = {'manager': {'effort': 'low'}, 'worker': {'effort': 'medium'}}  # no model yet: the provider's default model


def active(db, project_id=None):
    """The manager's effective provider before harness-specific locks."""
    return route_provider(manager_route(db, project_id))


def default_provider(choice):
    return choice.get('default_provider', provider_of(choice['manager'].get('model')))


def inherited_route(choice, effort='low'):
    return {'provider': default_provider(choice), 'effort': effort}


def scoped_choice(db, project_id):
    return db.setting(repo_key(db, project_id)) if project_id else None


def saved(db, project_id=None):
    """Use the scoped record, filling roles absent from older partial records."""
    override = scoped_choice(db, project_id)
    global_settings = global_choice(db.setting)
    if override is None:
        return global_settings
    # Older records can carry just the scoped manager pair.
    override = {**{role: global_settings[role] for role in DEFAULT}, **override}
    if 'default_provider' in global_settings or any((override[role] or {}).get('inherit') for role in DEFAULT):
        return {**override, 'default_provider': default_provider(global_settings)}
    return override


def global_choice(setting):
    """Global defaults, including adoption of settings from before the unified picker."""
    if value := setting(KEY):
        # An incomplete record still opens the picker and dispatches on the defaults of the missing parts.
        return {**value, 'revision': value.get('revision', 0), 'worker': value.get('worker', DEFAULT['worker']),
                'manager': {**DEFAULT['manager'], **(value.get('manager') or {})}}
    olds = [v for v in (setting('model_settings'), setting('model_settings:claude')) if v]
    if olds:
        old = max(olds, key=lambda v: v['revision'])
        return {'revision': 0, 'manager': old['manager'],
                'worker': None if old['bot'].get('mode') == 'automatic' else old['bot']['manual'],
                'manual': old['bot']['manual']}
    routes = setting('model_routes') or {}
    return {'revision': 0, **{k: routes.get(r, DEFAULT[k]) for k, r in (('manager', 'interactive'), ('worker', 'execution'))}}


def migrate_repo_locks(conn):
    """Schema 16: consume worker-only overrides once, preserving explicit Automatic and Manual."""
    def setting(key):
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    global_settings = global_choice(setting)
    for key, raw in conn.execute("SELECT key,value FROM settings WHERE key GLOB 'project_worker:*'").fetchall():
        project_id = key.split(':', 1)[1]
        override = json.loads(raw).get('override')
        if override is not None and conn.execute('SELECT 1 FROM projects WHERE id=?', (project_id,)).fetchone():
            choice = {**global_settings, **override, 'revision': 0}
            conn.execute('INSERT OR IGNORE INTO settings VALUES(?,?)', (KEY + ':' + project_id, json.dumps(choice)))
        conn.execute('DELETE FROM settings WHERE key=?', (key,))


FAMILIES = {'codex': ('Luna', 'Terra', 'Sol', 'Astra'), 'claude': ('Haiku', 'Sonnet', 'Opus')}
PICKER_LEVELS = ('low', 'medium', 'high')
_NAME = re.compile(
    r'(?:gpt-(\d+(?:[.-]\d+)*)-(luna|terra|sol|astra)|claude-(haiku|sonnet|opus)-(\d+(?:[.-]\d+)*?))'
    r'(?:-(\d{8}|\d{4}-\d{2}-\d{2}|latest))?', re.I)
_TIER_IDS = {name.lower(): prefix + name.lower() for provider, prefix in (('codex', 'gpt-'), ('claude', 'claude-'))
             for name in FAMILIES[provider]}


def _family(model):
    if match := _NAME.fullmatch(model):
        version = tuple(map(int, re.split(r'[.-]', match[1] or match[4])))
        date = (match[5] or '').replace('-', '')
        return (match[2] or match[3]).title(), (version, date if date.isdigit() else '')


def tier_id(model):
    if not isinstance(model, str):
        return model
    family = _family(model)
    return _TIER_IDS.get((family[0] if family else model).lower(), model)


def newest(server, provider, *, manager=False):
    """Index visible text models by stable tier, independent of catalog order."""
    best = {}
    for entry in provider_catalog(server, provider):
        model = entry['model']
        family = _family(model)
        if family and _levels(entry) and (not manager or set(_levels(entry)).intersection(PICKER_LEVELS)):
            key = tier_id(model)
            if key not in best or family[1] > _family(best[key]['model'])[1]:
                best[key] = entry
    return {tier_id(name): best[tier_id(name)] for name in FAMILIES[provider] if tier_id(name) in best}


def resolve_model(server, model):
    if not isinstance(model, str):
        raise ValueError('Choose a model or tier name')
    key = tier_id(model)
    return newest(server, provider_of(key)).get(key, {}).get('model', model)


def nearest(effort, levels):
    order = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
    if not levels or effort in levels or effort is None:
        return effort
    if effort not in order:
        return levels[0]
    return min(levels, key=lambda e: abs(order.index(e) - order.index(effort)) if e in order else len(order))


# The tier for demanding background work: Opus on Claude, and on Codex the tier `worker_context` recommends for the same
# complex work (Astra stays for exceptional cases). A catalog without it falls back to the biggest tier below.
TOP_TIER = {'codex': 'Sol', 'claude': 'Opus'}


# The fast lane's quick tier (fast_lane.py), always at low effort.
FAST_TIER = {'codex': 'Terra', 'claude': 'Sonnet'}


def tier_route(server, provider, effort, *, top=False):
    """The provider's smallest tier, or its TOP_TIER, at the newest installed version and the nearest supported effort."""
    entries = newest(server, provider)  # smallest tier first
    if not entries:  # a catalog without named tiers: its own default model
        return server.route(server.route(None, None)['model'], nearest(effort, default_levels(server)))
    names = FAMILIES[provider]
    upto = [entries[key] for name in names[:names.index(TOP_TIER[provider]) + 1] if (key := tier_id(name)) in entries]
    entry = upto[-1] if top and upto else next(iter(entries.values()))
    return server.route(entry['model'], nearest(effort, _levels(entry)))


def opus_route(server):
    """The newest installed Opus at low effort, for a message marked with the O button. Never another model."""
    entry = newest(server, 'claude').get(tier_id('Opus'))
    if not entry:
        raise RouteBlocked('Opus is not available on this machine right now, so nothing was started. Send the message '
                           'again without the O button to use the saved model')
    return server.route(entry['model'], nearest('low', _levels(entry)))


def default_levels(backend):
    """The efforts of the model that a role without its own model runs on."""
    model = backend.route(None, None)['model']
    return _levels(next(m for m in backend.catalog if m['model'] == model))


def resolve_pair(server, pair):
    key = tier_id(pair['model'])
    entry = newest(server, provider_of(key)).get(key)
    if not entry:
        return pair
    return {'model': entry['model'], 'effort': nearest(pair['effort'], _levels(entry))}


def _levels(entry):
    return [e['reasoningEffort'] for e in entry['supportedReasoningEfforts']]


def choices(server, provider, extra=()):
    """Manager picker: the provider's three established families in
    their fixed order, each as its newest installed model with Low/Medium/High. Only catalog models currently saved,
    or favorited in `extra` are appended, so selections outside the newest families stay visible and pressed;
    an id missing from the catalog adds nothing (no phantom button)."""
    visible = [m for m in (server.catalog or []) if not m.get('hidden') and provider_of(m['model']) == provider]
    result = []
    latest = newest(server, provider, manager=True)
    for name in FAMILIES[provider]:
        if name == 'Terra':  # Keep the compact manager layout.
            continue
        best = latest.get(tier_id(name))
        result.append({'name': name, 'model': best['model'] if best else name,
                       'levels': [e for e in _levels(best) if e in PICKER_LEVELS] if best else []})
    shown = {c['model'] for c in result}
    for m in visible:
        if m['model'] in extra and m['model'] not in shown:
            shown.add(m['model'])
            name = m.get('displayName') or m['model']
            if name in FAMILIES[provider]:
                name = m['model']  # An older saved version must be distinguishable from its newer family button.
            result.append({'name': name, 'model': m['model'], 'levels': _levels(m)})
    # A saved id the catalog does not list (a stale favorite or pair) never becomes a button of its own.
    return result


def repo_key(db, project_id):
    if not db.one('SELECT id FROM projects WHERE id=?', (project_id,)):
        raise ValueError('Unknown project')
    return KEY + ':' + project_id


def locked(db, project_id):
    return bool(project_id and db.setting(repo_key(db, project_id)) is not None)


def set_lock(db, project_id, value, server=None):
    """Existence is the toggle: ON copies global; OFF deletes every repo choice."""
    if (not isinstance(value, dict) or set(value) != {'revision', 'locked'}
            or type(value['locked']) is not bool or type(value['revision']) is not int):
        raise ValueError('Invalid repo lock')
    key = repo_key(db, project_id)
    # Resolve legacy Automatic before taking the write lock: catalog-backed migration also writes settings.
    global_settings = current(db, server) if value['locked'] else None
    with db.transaction() as conn, tasks_follow(conn):
        if saved(db, project_id)['revision'] != value['revision']:
            raise ValueError('Settings changed; reopen the panel before editing')
        if value['locked'] and not locked(db, project_id):
            conn.execute('INSERT INTO settings VALUES(?,?)', (key, json.dumps(global_settings)))
        elif not value['locked']:
            conn.execute('DELETE FROM settings WHERE key=?', (key,))
        db.event(conn, 'models.repo_lock', value, project_id)


def automatic(worker):
    return isinstance(worker, dict) and worker.get('mode') == 'automatic'


def codex_automatic(worker):
    return automatic(worker) and worker.get('provider') == 'codex' and 'favor_savings' in worker


def codex_worker(favor_savings=False):
    return automatic_worker('codex', favor_savings)


def worker_provider(choice):
    worker = choice['worker']
    if automatic(worker):
        return worker['provider']
    if worker is None:
        return provider_of((choice.get('manual') or {}).get('model') or choice['manager'].get('model'))
    return provider_of(worker['model']) if worker.get('model') else choice.get('default_provider')


def inherits_role(choice, role):
    selection = choice[role]
    return selection is not None and not (selection.get('model') or automatic(selection))


def provider_catalog(server, provider):
    return [m for m in (getattr(server, 'catalog', None) or []) if not m.get('hidden') and provider_of(m['model']) == provider
            and 'text' in m.get('inputModalities', ['text', 'image'])]


def initial_pool(server, provider):
    """Start with only the newest selectable model of each known family and its catalog efforts."""
    entries = list(newest(server, provider).values())
    return {'mode': 'automatic', 'provider': provider,
            'allowed_models': list(dict.fromkeys(m['model'] for m in entries if _levels(m))),
            'allowed_efforts': list(dict.fromkeys(e for m in entries for e in _levels(m)))}


def current(db, server=None, project_id=None, *, migrate=True):
    """Project inherited settings and convert legacy fixed workers and pools to Automatic."""
    value = copy.deepcopy(saved(db, project_id))
    provider = worker_provider(value) or (active(db) if locked(db, project_id) else provider_of(value['manager'].get('model')))
    worker = value['worker'] or {}
    value['worker'] = automatic_worker(provider, worker.get('favor_savings', False))
    manual = value.pop('manual', None)
    if migrate and (manual or worker.get('model') or 'allowed_models' in worker or not worker):
        key = repo_key(db, project_id) if locked(db, project_id) else KEY
        raw = db.setting(key)
        if raw is None and key == KEY:
            db.run('INSERT OR IGNORE INTO settings VALUES(?,?)', (key, json.dumps(value)))
        elif raw and 'worker' in raw and raw['worker'] == (worker or None):
            updated = {**raw, 'worker': value['worker'] if not inherits_role(raw, 'worker') else raw['worker']}
            updated.pop('manual', None)
            migrate_record(db, key, raw, updated)
    if server and not value['manager'].get('model'):
        try:
            backend = server.backend(default_provider(value)) if hasattr(server, 'backend') else server
            value['manager'] = backend.route(None, value['manager']['effort'])
        except ValueError:
            pass
    value.pop('default_provider', None)
    return value


def migrate_record(db, key, before, after):
    """Compare and swap so lazy migrations never overwrite a concurrent settings edit."""
    if before != after:
        row = db.one('SELECT value FROM settings WHERE key=?', (key,))
        if row and json.loads(row['value']) == before:
            db.run('UPDATE settings SET value=? WHERE key=? AND value=?', (json.dumps(after), key, row['value']))


def automatic_worker(provider, favor_savings=False):
    return {'mode': 'automatic', 'provider': provider, 'favor_savings': favor_savings}


def validate_pool(server, worker):
    if (not isinstance(worker, dict) or set(worker) != {'mode', 'provider', 'allowed_models', 'allowed_efforts'}
            or worker['mode'] != 'automatic' or not isinstance(worker['provider'], str)
            or worker['provider'] not in FAMILIES):
        raise ValueError('Choose an automatic worker provider and pool')
    for key in ('allowed_models', 'allowed_efforts'):
        values = worker[key]
        if (not isinstance(values, list) or not values or any(not isinstance(v, str) or not v for v in values)
                or len(set(values)) != len(values)):
            raise ValueError('Automatic worker pool needs at least one model and one effort, without duplicates')
    entries = provider_catalog(server, worker['provider'])
    models = {m['model'] for m in entries}
    efforts = {e for m in entries for e in _levels(m)}
    if set(worker['allowed_models']) - models:
        raise ValueError('Automatic worker pool models must be available from the selected provider')
    if set(worker['allowed_efforts']) - efforts:
        raise ValueError('Automatic worker pool efforts must be available from the selected provider')
    return copy.deepcopy(worker)


def selection_models(settings):
    return {settings['manager'].get('model')}


def picker_providers(server, extra=()):
    """Family choices and retained extras, plus all independent provider catalog effort toggles."""
    providers = {}
    for provider in FAMILIES:
        providers[provider] = {'tiers': [{'name': _family(m['model'])[0], 'model': m['model'], 'levels': _levels(m)}
                                         for m in newest(server, provider).values()],
                               'choices': choices(server, provider, extra),
                               'efforts': list(dict.fromkeys(e for m in provider_catalog(server, provider) for e in _levels(m)))}
        backend = getattr(server, 'backends', {}).get(provider)
        if backend and backend.catalog_error:
            providers[provider]['error'] = backend.catalog_error
    return providers


def validate_pair(server, pair):
    if not isinstance(pair, dict) or set(pair) != {'model', 'effort'} or not pair['model'] or not isinstance(pair['model'], str):
        raise ValueError('Choose an exact model and reasoning effort')
    return server.route(**pair)


def manager_lock(db, server, project_id=None):
    """For a scope whose manager harness runs only on Opus: what the picker offers for the manager, else None."""
    from . import harness
    locked_to = harness.opus_lock(db, project_id)
    if not locked_to:
        return None
    return {'harness': locked_to.name, 'pair': harness.opus_route(locked_to, manager_route(db, project_id)),
            # The harness's own release can be older than the newest Opus, which would then show its full model id.
            'choices': [{**c, 'name': 'Opus'} for c in choices(server, 'claude', {harness.OPUS}) if c['model'] == harness.OPUS]}


def check_harness_model(db, server, manager, project_id=None):
    """Under an Opus-only harness a newly chosen manager model must be Opus; an unchanged one may be saved along."""
    from . import harness
    locked_to = harness.opus_lock(db, project_id)
    if locked_to and manager not in (saved(db, project_id)['manager'], current(db, server, project_id)['manager']):
        harness.check_model(locked_to, manager.get('model') if isinstance(manager, dict) else None)


def save(db, server, value, project_id=None, expected_locked=None):
    if (not isinstance(value, dict) or set(value) - {'manual', 'override'} != {'revision', 'manager', 'worker'}
            or type(value['revision']) is not int or value['revision'] < 0):
        raise ValueError('Invalid model settings')
    explicit = value.get('override', [])
    if not isinstance(explicit, list) or any(role not in tuple(DEFAULT) for role in explicit):
        raise ValueError('Override must list manager or worker roles')
    check_harness_model(db, server, value['manager'], project_id)
    worker = value['worker']
    if automatic(worker) and 'favor_savings' in worker:
        if (set(worker) != set(codex_worker()) or type(worker['favor_savings']) is not bool
                or not isinstance(worker.get('provider'), str) or worker.get('provider') not in FAMILIES):
            raise ValueError('Choose a provider and a boolean Favor savings preference')
    else:
        # Old clients may still submit their previous settings. Retain only the provider.
        legacy = validate_pool(server, worker) if automatic(worker) else validate_pair(server, worker)
        worker = automatic_worker(legacy['provider'] if automatic(legacy) else provider_of(legacy['model']))
    new = {'revision': value['revision'] + 1, 'manager': validate_pair(server, value['manager']), 'worker': worker}
    with db.transaction() as conn, tasks_follow(conn):
        is_locked = locked(db, project_id)
        if expected_locked is not None and is_locked != expected_locked:
            raise ValueError('Settings scope changed; reopen the panel before editing')
        before = saved(db, project_id)
        if before['revision'] != value['revision']:
            raise ValueError('Settings changed; reopen the panel before editing')
        shown = current(db, server, project_id, migrate=False)
        manager_changed_provider = (route_provider(manager_route(db, project_id)) !=
                                    provider_of(new['manager']['model']))
        if manager_changed_provider:
            new['worker'] = automatic_worker(provider_of(new['manager']['model']),
                                             worker.get('favor_savings', False))
        if 'default_provider' in before:
            # The existing picker submits both displayed roles even when only one was edited.
            # Project inherited values without saving a read-time catalog projection as an override.
            inherited = {role for role in DEFAULT if role not in explicit and inherits_role(before, role)}
            if inherited:
                for role in inherited:
                    if value[role] == shown[role] and not (role == 'worker' and manager_changed_provider):
                        new[role] = before[role]
            if not is_locked:
                new['default_provider'] = before['default_provider']
        key = repo_key(db, project_id) if is_locked else KEY
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(new)))
        db.event(conn, 'models.saved', new, project_id if is_locked else None)
    follow_worker_provider(db)
    return current(db, server, project_id) if 'default_provider' in before else new


def manager_route(db, project_id=None):
    choice = saved(db, project_id)
    manager = choice['manager']
    if not manager.get('model') and 'default_provider' in choice:
        return inherited_route(choice, manager['effort'])
    return manager


def follow_default(choice, levels=()):
    """Drop the global role choices that would keep a role off the default provider. Effort and Favor savings stay;
    `levels` are the efforts of the default provider's own default model."""
    provider, choice, cleared = choice['default_provider'], dict(choice), []
    manager, worker = choice['manager'], choice['worker']
    if inherits_role(choice, 'manager') or provider_of(manager['model']) != provider:
        if manager.get('model'):
            cleared.append('manager')
        choice['manager'] = {'effort': nearest(manager['effort'], levels)}
    if worker is None or worker_provider(choice) != provider:
        cleared.append('worker')
        choice['worker'] = {**DEFAULT['worker'], **({'favor_savings': True} if (worker or {}).get('favor_savings') else {})}
        choice.pop('manual', None)
    return choice, cleared


def update_default(db, revision, provider=None, *, reset=(), project_id=None, everything=False, levels=()):
    """Commit a previously validated default or reset the named roles to inheritance.

    `everything` moves manager, workers and compaction to `provider` in this one transaction."""
    from . import chat_memory
    if everything and (project_id or reset or provider not in FAMILIES):
        raise ValueError('Switching everything needs a provider and applies to the whole instance')
    with db.transaction() as conn, tasks_follow(conn):
        scoped = scoped_choice(db, project_id)
        before = scoped if scoped is not None else global_choice(db.setting)
        if before['revision'] != revision:
            raise ValueError('Settings changed; reopen the panel before editing')
        key = repo_key(db, project_id) if scoped is not None else KEY
        if project_id and key == KEY:
            raise ValueError('Lock the project model settings before resetting project roles')
        new = {**before, 'revision': revision + 1}
        if key == KEY:
            new['default_provider'] = provider or default_provider(before)
        else:
            new.pop('default_provider', None)
        for role in reset:
            new[role] = {**DEFAULT[role], 'inherit': True} if key != KEY else DEFAULT[role]
        cleared = list(reset)
        if everything:
            new, cleared = follow_default(new, levels)
            if chat_memory.follow_default(conn, provider):
                cleared.append('compaction')
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(new)))
        db.event(conn, 'models.routing_saved', {'provider': provider, 'reset': cleared}, project_id)
    follow_worker_provider(db)


LARGE_WORDS = re.compile(r"\b(security|secur\w*|credential\w*|password\w*|auth\w*|permission\w*|migrat\w*|schema|database|"
                         r"deploy\w*|rollback|architecture|refactor\w*|rewrite|redesign|concurren\w*|race condition|"
                         r"injection|encrypt\w*|privacy|data loss|backup\w*|approval\w*|privileg\w*|"
                         r"root (?:host|service|access|script|helper|agent)|host repair|git merg\w*|recovery)\b", re.I)
SMALL_WORDS = re.compile(r"\b(typo|rename|reconcil\w*|merge conflict|conflict markers|bump|version bump|comment|wording|"
                         r"docs?|readme|copy change|label|spelling|whitespace|format\w*|lint)\b", re.I)
LARGE_CHARS, SMALL_CHARS = 2500, 500
TIERS = {'haiku': 0, 'sonnet': 1, 'opus': 2}


def job_size(objective, acceptance=''):
    """'small' | 'normal' | 'large' from the brief alone: long or safety-critical text is large, a short routine edit small."""
    text = f'{objective or ""}\n{acceptance or ""}'
    if len(text) > LARGE_CHARS or len(LARGE_WORDS.findall(text)) >= 2 or (
            LARGE_WORDS.search(text) and len(text) > SMALL_CHARS):
        return 'large'
    if len(text) <= SMALL_CHARS and SMALL_WORDS.search(text) and not LARGE_WORDS.search(text):
        return 'small'
    return 'normal'


def tier(model):
    name = str(model or '').lower()
    return next((rank for word, rank in TIERS.items() if word in name), None)


def size_order(models, efforts, size, haiku_ok=True):
    """(models, efforts) of the pool reordered so the first choice fits the job size. Only Claude tiers are ranked;
    a pool without them keeps its saved order. Haiku is dropped for untrusted work (RULES.md rule 13)."""
    ranked = [m for m in models if tier(m) is not None and (haiku_ok or tier(m) != 0)]
    if not ranked:
        return models, efforts
    want = {'small': 0 if haiku_ok else 1, 'normal': 1, 'large': 2}[size]
    # Nearest tier to the wish; a tie goes up (never silently under-power a big job).
    ranked.sort(key=lambda m: (abs(tier(m) - want), -tier(m)))
    others = [m for m in models if m not in ranked and tier(m) is None]
    order = {'small': ('low', 'medium', 'high'), 'normal': ('medium', 'low', 'high'), 'large': ('high', 'medium', 'low')}[size]
    levels = sorted(efforts, key=lambda e: order.index(e) if e in order else len(order))
    return ranked + others, levels


def codex_worker_entries(server):
    # Custom backends without named GPT tiers retain their own catalog.
    return list(newest(server, 'codex').values()) or [
        m for m in provider_catalog(server, 'codex') if _levels(m)]


def codex_delegation(server, model, effort):
    entries = codex_worker_entries(server)
    if not entries:
        raise ValueError('The Codex worker catalog is unavailable')
    if model is not None:
        model = resolve_model(server, model)
        entry = next((entry for entry in entries if entry['model'] == model), None)
        if entry is None:
            raise ValueError(f'{model} is not in the Codex worker catalog')
        if effort is not None and effort not in _levels(entry):
            raise ValueError(f'Reasoning effort {effort} is not supported by {model}')
        return server.route(model, effort or nearest(entry['defaultReasoningEffort'], _levels(entry)))
    # Direct tasks and older callers can omit a pair. Use the provider default where it supports the effort.
    candidates = [entry for entry in entries if effort is None or effort in _levels(entry)]
    if not candidates:
        raise ValueError(f'Reasoning effort {effort} is not in the Codex worker catalog')
    default = next((tier_id(m['model']) for m in provider_catalog(server, 'codex') if m.get('isDefault')), None)
    entry = next((m for m in candidates if tier_id(m['model']) == default), candidates[0])
    return server.route(entry['model'], effort or nearest(entry['defaultReasoningEffort'], _levels(entry)))


def delegation(db, server, model=None, effort=None, project_id=None, brief=None):
    """Validate explicit picks and fill omissions within the configured provider.

    `brief` ({'objective','acceptance','haiku_ok'}) sizes an Automatic Claude pick: small edits go to the cheapest Claude tier,
    normal work to Sonnet, large or safety-critical work to Opus (inside the pool; explicit picks always win)."""
    worker = current(db, server, project_id)['worker']
    if codex_automatic(worker):
        return codex_delegation(server, model, effort)
    worker = initial_pool(server, worker['provider'])
    if model is not None:
        model = resolve_model(server, model)
    models, efforts = worker['allowed_models'], worker['allowed_efforts']
    pool = f"{worker['provider']} models: {', '.join(models)}; efforts: {', '.join(efforts)}"
    if not models or not efforts:
        raise ValueError('Automatic worker pool is empty; check the Claude catalog')
    if model is not None and model not in models:
        raise ValueError(f"{model} is not in the automatic worker pool: {pool}")
    if effort is not None and effort not in efforts:
        raise ValueError(f"{effort} is not in the automatic worker pool: {pool}")
    if brief and model is None:
        models, efforts_ordered = size_order(models, efforts, job_size(brief.get('objective'), brief.get('acceptance')),
                                             brief.get('haiku_ok', True))
        efforts = efforts_ordered if effort is None else efforts
    for candidate in ([model] if model is not None else models):
        for level in ([effort] if effort is not None else efforts):
            try:
                return server.route(candidate, level)
            except ValueError:
                if model is not None and effort is not None:
                    raise  # Explicit unsupported combinations are never silently replaced.
    raise ValueError(f'No supported execution pair in the automatic worker pool: {pool}')


def task_delegation(db, server, project_id, objective, acceptance='', *, harness_id=None, selected=None,
                    model=None, effort=None, untrusted=False):
    """The pair for a new ordinary task, sized from its brief. Every caller that has a task's text uses this."""
    from . import taint
    return delegation(db, server, model, effort, project_id, brief={
        'objective': objective, 'acceptance': acceptance,
        'haiku_ok': not untrusted and taint.haiku_ok(objective, harness_id, selected)})


def fast_delegation(db, server, project_id=None):
    """The fast lane's pair on the project's worker provider: its quick tier at low effort, else the ordinary choice."""
    provider = current(db, server, project_id)['worker']['provider']
    entry = newest(server, provider).get(tier_id(FAST_TIER[provider])) if provider in FAST_TIER else None
    if entry:
        return server.route(entry['model'], nearest('low', _levels(entry)))
    return delegation(db, server, project_id=project_id)


TITLES = {'codex': 'Codex', 'claude': 'Claude'}
# Sent with the one request an outdated Codex-only root launcher may still run while workers use Claude. Remove it with
# CODEX_ONLY_ROOT_PROTOCOL in emergency_repair.py.
BOOTSTRAP_NOTE = ('BOOTSTRAP: the installed host launcher can run only Codex, and workers use Claude. This request only '
                  'updates the host launcher and installs the trusted Claude runtime, following "Root host agent '
                  'runtimes" in docs/INSTALL.md. Keep the Codex runtime and its login, back up what you replace, and do '
                  'no other host work. The owner signs in personally.\n\n')


def effective_worker_provider(db, project_id=None):
    return current(db, project_id=project_id, migrate=False)['worker']['provider']


def save_worker_provider(db):
    """Keep the host agent's durable copy of the global worker provider, used while the application is down."""
    from .emergency_repair import WORKER_PROVIDER, Repair
    from .emergency_repair import locked as file_lock

    repair = Repair(db.path.parent)
    with file_lock(repair.root / (WORKER_PROVIDER + '.lock')):  # read and write together: the last save wins
        repair.save_worker_provider(effective_worker_provider(db))


def follow_worker_provider(db):
    """After a settings change, only where a host agent spool exists (restricted instances have none)."""
    if (db.path.parent / 'repair').is_dir():
        try:
            save_worker_provider(db)
        except OSError as error:
            logging.getLogger(__name__).error('Cannot save the worker provider for the host agent: %s', error)


def validate_repair_pair(server, pair):
    validated = validate_pair(server, pair)
    if validated != pair or not any(m['model'] == pair['model'] for m in provider_catalog(server, provider_of(pair['model']))):
        raise ValueError('Exact model unavailable in the selected provider catalog')
    return validated


async def repair_route(db, server, args, repair, project_id=None, *, owner_typed=False):
    """Pin one pair on the project's worker provider for a new app-originated host request."""
    worker = provider = effective_worker_provider(db, project_id)
    model, effort, rationale = (args.get(k) for k in ('model', 'effort', 'rationale'))
    chosen = provider_of(tier_id(model.strip())) if isinstance(model, str) and model.strip() else None
    state, bootstrap = repair.availability(worker), False
    if not state['ready']:
        if not state.get('bootstrap'):
            raise RouteBlocked(state['reason'])
        if chosen != 'codex':
            raise RouteBlocked(state['reason'] + '. Nothing was started. To update the launcher, the owner asks for that '
                               'update in chat and the request names a Codex model')
        if not owner_typed:
            raise RouteBlocked('The launcher update bootstrap needs a request the owner typed in chat')
        provider, bootstrap = 'codex', True
    title = TITLES[provider]
    if args.get('provider') not in (None, provider) or chosen not in (None, provider):
        raise RouteBlocked(f'Workers use {title}, so the emergency agent does too; choose a {title} model')
    if not chosen:
        raise RouteBlocked(f'Choose a {title} model or tier for this host operation')
    if not isinstance(effort, str) or not effort:
        raise RouteBlocked('Choose a reasoning effort for this host operation')
    rationale = ' '.join(rationale.split()) if isinstance(rationale, str) else ''
    if not rationale or len(rationale) > 240:
        raise RouteBlocked('Give a brief rationale for the model and effort (1–240 characters)')
    try:
        backend = await start_for(server, provider)
    except Exception as error:
        raise RouteBlocked(f'Cannot load the {title} model catalog: {error}') from error
    try:
        pair = validate_repair_pair(backend, {'model': resolve_model(backend, model.strip()), 'effort': effort})
    except ValueError as error:
        raise RouteBlocked(f'Cannot use the selected {title} model and effort: {error}') from error
    if effective_worker_provider(db, project_id) != worker:
        raise RouteBlocked('The worker provider changed meanwhile; choose again from the current settings')
    return {'provider': provider, **pair, 'rationale': rationale, 'bootstrap': bootstrap}


async def submit_repair(db, server, repair, key, instructions, conversation, args, project_id=None, *, owner_typed=False,
                        reserve=None):
    """`reserve(conn)` records an automatic step in the transaction that spans the submission; its refusal prevents it."""
    if existing := repair.existing(key, conversation):
        return existing
    route = await repair_route(db, server, args, repair, project_id, owner_typed=owner_typed)
    if route['bootstrap'] and isinstance(instructions, str) and instructions.strip():
        instructions = BOOTSTRAP_NOTE + instructions
    if reserve:
        with db.transaction() as conn:
            reserve(conn)
            return repair.submit(key, instructions, conversation, **route)
    return repair.submit(key, instructions, conversation, **route)


def repair_context(db, server, repair, project_id=None):
    follow_worker_provider(db)
    provider = effective_worker_provider(db, project_id)
    state = repair.availability(provider)
    context = {'provider': provider, 'available': state['ready'], 'instruction': (
        'The emergency agent uses the worker provider and has no settings of its own; this replaces any earlier '
        'privileged_administration context. For emergency_repair within an owner request, choose a tier or model '
        'and a supported effort from `worker` for this host operation’s complexity and risk. Pass model, effort and a '
        'brief rationale describing why the pair fits.') if state['ready'] else state['reason']}
    if state.get('update'):
        context['launcher_update'] = state['update']
    if state.get('bootstrap'):
        context['bootstrap'] = {
            'provider': 'codex', 'supported_efforts_by_model': {m['model']: _levels(m) for m in codex_worker_entries(server)},
            'instruction': 'Bootstrap only: when the owner asks in chat to update the host launcher, emergency_repair with '
                           'one of these Codex models runs that single update on Codex. Tell the owner it is a bootstrap '
                           'on Codex although workers use Claude. Never use it for other host work.'}
    return context


def worker_context(db, server, project_id=None):
    worker = current(db, server, project_id)['worker']
    provider = worker['provider']
    entries = codex_worker_entries(server) if provider == 'codex' else newest(server, provider).values()
    return {**worker, 'tiers': {_family(m['model'])[0]: m['model'] for m in entries if _family(m['model'])},
            'supported_efforts_by_model': {m['model']: _levels(m) for m in entries},
            'automatic': 'Pass a tier or its current model and supported effort to delegate. Honor owner-requested pairs, '
            'including comparisons. Give each comparison task a distinct objective naming its pair. Choose for task '
            'complexity and risk. When Favor savings is on, prefer lower cost when it fits: '
            + ('Luna for straightforward, verifiable tasks; Terra for routine coding; Sol for complex or consequential '
               'work; Astra for exceptional cases.' if provider == 'codex' else 'Haiku for trusted simple tasks, '
               'Sonnet for routine coding, Opus for complex work.')}


def pinned_assignment(db, task):
    row = db.one("SELECT payload FROM events WHERE task_id=? AND kind='task.model_selected' ORDER BY seq DESC LIMIT 1", (task['id'],))
    if row:
        return json.loads(row['payload'])
    return db.one("SELECT model,effort FROM executions WHERE task_id=? AND model IS NOT NULL ORDER BY started_at LIMIT 1",
                  (task['id'],))


async def start_worker(db, server, project_id, selection=None):
    """Load the catalog the worker will use, even when the manager uses a different provider."""
    if selection:
        await start_for(server, provider_of(selection['model']))
        return
    provider = worker_provider(saved(db, project_id))
    while True:
        try:
            await start_for(server, provider)
        except Exception:
            if provider == (latest := worker_provider(saved(db, project_id))):
                raise
        else:
            if provider == (latest := worker_provider(saved(db, project_id))):
                return
        # A settings commit can land while the previous backend is starting.
        provider = latest


def assignment_route(db, server, task):
    """The pair this task runs on, recorded when it is first resolved; only a requested move changes it."""
    selected = pinned_assignment(db, task)
    if not selected:
        try:
            if task.get('fast'):
                selected = fast_delegation(db, server, project_id=task['project_id'])
            else:  # a task queued without a pair (such as the app's own deploy setup task)
                from . import harness as harnesses, taint
                selected = task_delegation(
                    db, server, task['project_id'], task.get('description'), task.get('acceptance'),
                    harness_id=(harnesses.task_choice(db, task['id']) or {}).get('id'),
                    untrusted=bool(taint.reasons(db, task['id'])))
        except ValueError as error:
            raise RouteBlocked(str(error)) from error
        with db.transaction() as conn:
            db.event(conn, 'task.model_selected', selected, task['project_id'], task['id'])
    pair = {k: selected[k] for k in ('model', 'effort')}
    try:
        server.route(**pair)
    except ValueError as error:
        raise RouteBlocked(str(error)) from error
    return pair


# --- moving a task to another pair ----------------------------------------------------------------------------------------
# `tasks.move` holds what the owner asked for: {"provider"} from a settings change, or {"provider","model","effort"} from
# the chat. It is applied when the task's next run starts (dispatch_route), never during a turn, in one transaction.
COUNTERPART = {'claude': {'Luna': 'Haiku', 'Terra': 'Sonnet', 'Sol': 'Opus', 'Astra': 'Opus'},
               'codex': {'Haiku': 'Luna', 'Sonnet': 'Terra', 'Opus': 'Sol'}}


class Within:
    """The database as an open transaction sees it, for the readers above that take a `db`."""
    def __init__(self, conn):
        self.conn = conn

    def one(self, sql, params=()):
        row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def setting(self, key, default=None):
        row = self.one('SELECT value FROM settings WHERE key=?', (key,))
        return json.loads(row['value']) if row else default


def scope_providers(conn):
    view = Within(conn)
    return {row['id']: effective_worker_provider(view, row['id']) for row in conn.execute('SELECT id FROM projects').fetchall()}


@contextmanager
def tasks_follow(conn):
    """Around a settings change, in its transaction: tasks of every project whose worker provider changed move along.

    Finished tasks are marked too, because a failed deploy or Continue can bring one back."""
    before = scope_providers(conn)
    yield
    # An instance's database is written from Main and can still lack the column until that instance starts.
    if not any(row['name'] == 'move' for row in conn.execute('PRAGMA table_info(tasks)')):
        return
    for project_id, provider in scope_providers(conn).items():
        if provider != before.get(project_id):
            request_move(conn, {'provider': provider}, 'project_id', project_id)


def request_move(conn, move, column, value):
    """Record a move for one task (`id`) or a project's tasks (`project_id`) and end limit waits of a provider they leave."""
    if column not in ('id', 'project_id'):
        raise ValueError('Unknown move scope')
    conn.execute(f'UPDATE tasks SET move=? WHERE {column}=?', (json.dumps(move), value))
    view, now = Within(conn), time.time()
    for task in conn.execute(f"SELECT id,retry_at,move FROM tasks WHERE {column}=? AND state='queued' AND retry_at>?",
                             (value, now)).fetchall():
        if moves(pinned_assignment(view, task), move) is not None and limited_by(view, task) not in (None, move['provider']):
            conn.execute("UPDATE tasks SET retry_at=NULL,blocker='',updated_at=? WHERE id=?", (now, task['id']))


def limited_by(view, task):
    """The provider whose usage limit this queued task waits for, or None for any other wait."""
    row = view.one("SELECT payload,execution_id FROM events WHERE task_id=? AND kind='worker.retry_scheduled' ORDER BY seq DESC LIMIT 1",
                   (task['id'],))
    wait = json.loads(row['payload']) if row else {}
    if wait.get('kind') not in ('usage_limit', 'throttled') or wait.get('retry_at') != task['retry_at']:
        return None
    if wait.get('provider'):
        return wait['provider']
    run = view.one('SELECT model FROM executions WHERE id=?', (row['execution_id'],))
    return provider_of((run or {}).get('model') or (pinned_assignment(view, task) or {}).get('model'))


def requested_move(db, task_id):
    row = db.one('SELECT move FROM tasks WHERE id=?', (task_id,))
    return json.loads(row['move']) if row and row['move'] else None


def moves(selected, move):
    """The requested move of a task that runs on `selected`: False when it changes nothing, None when it may not move."""
    if (selected or {}).get('opus_only'):
        return None  # the O button: no other model
    if not move:
        return False
    if move.get('model'):
        return not selected or any(move[k] != selected.get(k) for k in ('model', 'effort'))
    return bool(selected) and provider_of(selected['model']) != move['provider']


def next_route(selected, move):
    """What task context shows beside the recorded pair until a requested move is applied, else None."""
    return {k: move[k] for k in ('provider', 'model', 'effort') if k in move} if moves(selected, move) else None


def haiku_allowed(db, task):
    from . import harness, taint
    return not taint.needs_upgrade(db, task['id'], (harness.task_choice(db, task['id']) or {}).get('id'), 'haiku')


def moved_pair(server, selected, move, haiku_ok=True):
    """The pair on the new provider: the owner's own choice, or the comparable tier at its newest installed version."""
    provider = move['provider']
    if move.get('model'):
        return server.route(**resolve_pair(server, {k: move[k] for k in ('model', 'effort')}))
    entries, names = newest(server, provider), FAMILIES[provider]
    family = _family(selected['model'])
    wanted = names.index(COUNTERPART[provider].get(family[0] if family else None, FAST_TIER[provider]))
    found = [name for name in names if tier_id(name) in entries and (haiku_ok or name != 'Haiku')]
    if found:  # a missing tier: the nearest one, a tie goes up; Astra only when nothing else is installed
        name = min(found, key=lambda n: (n == 'Astra', abs(names.index(n) - wanted), -names.index(n)))
        entry = entries[tier_id(name)]
    else:  # a catalog without named tiers: its default model
        listed = [m for m in provider_catalog(server, provider) if haiku_ok or 'haiku' not in m['model'].lower()]
        entry = next((m for m in listed if m.get('isDefault')), listed[0] if listed else None)
    if not entry:
        raise ValueError(f'{TITLES[provider]} has no model this task may run on')
    return server.route(entry['model'], nearest(selected.get('effort'), _levels(entry)))


def record_move(db, conn, task, pair):
    """The one way a recorded pair is replaced by another choice. A native thread stays with the provider that owns it."""
    view = Within(conn)
    old = pinned_assignment(view, task)
    db.event(conn, 'task.model_selected', pair, task['project_id'], task['id'])
    conn.execute('UPDATE tasks SET move=NULL WHERE id=?', (task['id'],))
    if old and provider_of(old['model']) != provider_of(pair['model']):
        conn.execute('UPDATE tasks SET native_thread=NULL WHERE id=?', (task['id'],))
        db.event(conn, 'task.provider_moved', {'from': {k: old[k] for k in ('model', 'effort')},
                                               'to': {k: pair[k] for k in ('model', 'effort')}}, task['project_id'], task['id'])


async def dispatch_route(db, server, task):
    """Start the provider of this run and return its pair, after applying a requested move. The move stays requested until
    its provider has started, so an unready provider or a restart loses nothing."""
    from .recovery import limit_failure
    from .resume import kind_of
    while True:
        selected, move = pinned_assignment(db, task), requested_move(db, task['id'])
        if not moves(selected, move):
            break
        title = TITLES[move['provider']]
        try:
            await start_for(server, move['provider'])
            pair = moved_pair(server, selected, move, haiku_allowed(db, task))
        except Exception as error:
            if requested_move(db, task['id']) != move:
                continue  # the owner chose again meanwhile
            if limit_failure(error) or kind_of(error):
                raise  # a limit or lost connection waits like any other start
            why = (str(error) or type(error).__name__).rstrip('. ')
            raise RouteBlocked(f"{title} is not ready, so this task has not moved to it: {why}. Its work and branch are kept. "
                               f"Fix {title} and continue the task, or move it back") from error
        with db.transaction() as conn:
            if requested_move(Within(conn), task['id']) == move:
                record_move(db, conn, task, pair)
                break
    await start_worker(db, server, task['project_id'], pinned_assignment(db, task))
    return assignment_route(db, server, task)


async def chosen_move(db, server, task, model=None, effort=None):
    """Validate the owner's chat request to move one task; ValueError says why it is refused, and nothing changed."""
    selected = pinned_assignment(db, task)
    if moves(selected, {}) is None:
        raise ValueError('This task was sent with the O button and runs only on Opus')
    for value in (model, effort):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError('Name a tier or model, and an effort')
    asked = requested_move(db, task['id'])
    base = selected or {}
    if not (model or asked or selected):
        raise ValueError('Choose a model or tier for this task')
    provider = (provider_of(tier_id(model.strip())) if model else asked['provider'] if asked
                else provider_of(selected['model']))
    try:
        await start_for(server, provider)
        if moves(selected, asked):
            base = moved_pair(server, selected, asked, haiku_allowed(db, task))
    except Exception as error:
        raise ValueError(f'{TITLES[provider]} is not ready, so the task was not changed: {error}') from error
    if not (model or base):
        raise ValueError('Choose a model or tier for this task')
    model = resolve_model(server, model.strip() if model else base['model'])
    entry = next((m for m in provider_catalog(server, provider) if m['model'] == model), None)
    if not entry:
        raise ValueError(f'{model} is not available from {TITLES[provider]}; the task was not changed')
    if effort and effort not in _levels(entry):
        raise ValueError(f'{model} supports these efforts: {", ".join(_levels(entry))}; the task was not changed')
    if 'haiku' in model.lower() and not haiku_allowed(db, task):
        raise ValueError('This task is untrusted or reads outside content, so it never runs on Haiku; choose Sonnet or Opus')
    keep = base.get('effort') or entry['defaultReasoningEffort']
    return {'provider': provider, 'model': model, 'effort': effort or nearest(keep, _levels(entry))}


def handoff(db, task, execution_id=None):
    """For the first turn after a provider change: whose work this is and the failure it left, else None."""
    moved = db.one("SELECT seq FROM events WHERE task_id=? AND kind='task.provider_moved' ORDER BY seq DESC LIMIT 1", (task['id'],))
    turns = moved and db.one("SELECT MIN(seq) AS first,MAX(seq) AS last FROM events WHERE task_id=? AND kind='worker.started'",
                             (task['id'],))
    if not turns or turns['first'] is None or turns['first'] > moved['seq'] or turns['last'] > moved['seq']:
        return None
    value = {'instruction': 'Another agent did the earlier work on this task, and its conversation is not available. Read the '
                            'branch log and the diff from the base first. Keep finished work, do not repeat it or replay '
                            'uncertain operations, and continue from there.'}
    # The run that ended before this one; a run that never reached a turn (a wait, an unready provider) says nothing new.
    last = db.one("""SELECT id,status,error,output FROM executions WHERE task_id=? AND id IS NOT ? AND finished_at IS NOT NULL
        AND status IN ('completed','failed') AND (status='completed' OR turn_id IS NOT NULL OR id NOT IN (
            SELECT execution_id FROM events WHERE task_id=? AND kind='worker.queued'))
        ORDER BY rowid DESC LIMIT 1""", (task['id'], execution_id, task['id']))
    if last and last['status'] == 'failed':
        check = db.one("SELECT payload FROM events WHERE execution_id=? AND kind='task.check' ORDER BY seq DESC LIMIT 1", (last['id'],))
        check = json.loads(check['payload']) if check else {}
        value['last_failure'] = {'reason': (last['error'] or '')[:1500],
                                 **({'failures': check['failures'][:20]} if check.get('ok') is False else {})}
        tail = (last['output'] or '').rpartition('hecks failed:\n')
        if tail[1]:
            value['last_failure']['output_tail'] = tail[2][-2500:]
    return value


def favorites(db, server):
    """Saved manager favorites projected to the current catalog without silently replacing unavailable pairs."""
    result = []
    for slot in (db.setting('manager_favorites', [None, None]) + [None, None])[:2]:
        item = copy.deepcopy(slot)
        if item:
            try:
                item['pair'] = validate_pair(server, item['pair'])
                item['available'] = True
            except (ValueError, KeyError):
                item['available'] = False
        result.append(item)
    return result


def insert_favorite(db, server, slot, project_id=None):
    if slot not in (0, 1):
        raise ValueError('Choose favorite slot 1 or 2')
    pair = validate_pair(server, current(db, server, project_id)['manager'])
    with db.transaction() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='manager_favorites'").fetchone()
        slots = json.loads(row[0]) if row else [None, None]
        slots[slot] = {'provider': provider_of(pair['model']), 'pair': pair}
        conn.execute("INSERT INTO settings VALUES('manager_favorites',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (json.dumps(slots),))
        db.event(conn, 'models.favorite_inserted', {'slot': slot, **slots[slot]})
    return favorites(db, server)


def recall_favorite(db, server, slot, project_id=None, expected_locked=None):
    if slot not in (0, 1):
        raise ValueError('Choose favorite slot 1 or 2')
    item = favorites(db, server)[slot]
    if not item or not item['available']:
        raise ValueError('Favorite unavailable; insert a supported Manager selection to replace it')
    return save(db, server, {**current(db, server, project_id), 'manager': item['pair']}, project_id, expected_locked)


VISIBILITY = 'model_picker_hidden_providers'


def provider_visibility(db, providers):
    """Which providers' rows the picker hides (display only; saved choices never change). The owner's saved choice
    applies on every device; until one is saved, providers without an available model are hidden. At least one
    provider always stays shown."""
    value = db.setting(VISIBILITY)
    if isinstance(value, list) and set(value) < set(FAMILIES):
        return {'hidden': [p for p in FAMILIES if p in value], 'saved': True}
    hidden = [p for p in FAMILIES if not any(c['levels'] for c in providers.get(p, {}).get('choices', []))]
    return {'hidden': hidden if len(hidden) < len(FAMILIES) else [], 'saved': False}


def save_provider_visibility(db, body):
    hidden = body.get('hidden') if isinstance(body, dict) and set(body) == {'hidden'} else None
    if (not isinstance(hidden, list) or any(p not in FAMILIES for p in hidden) or len(set(hidden)) != len(hidden)):
        raise ValueError('Send hidden: a list of provider ids (codex, claude)')
    if len(hidden) >= len(FAMILIES):
        raise ValueError('At least one provider must stay visible')
    value = [p for p in FAMILIES if p in hidden]
    db.set_setting(VISIBILITY, value)
    return {'hidden': value, 'saved': True}
