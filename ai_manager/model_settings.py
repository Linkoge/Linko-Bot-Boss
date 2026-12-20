"""Exact manager pairs, automatic Codex workers, and Claude worker selections.

The repo record, when locked, overrides the global record. Claude automatic pools contain explicit model and effort
lists. A task keeps the pair it first ran on.
"""
import copy
import json
import re

from .providers import provider_of, route_provider, start_for

KEY = 'model_choice'
REPAIR_KEY = 'privileged_admin_model_choice'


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
        return value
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


FAMILIES = {'codex': ('Luna', 'Sol', 'Astra'), 'claude': ('Haiku', 'Sonnet', 'Opus')}
PICKER_LEVELS = ('low', 'medium', 'high')
_NAME = re.compile(r'^(?:gpt-(\d+(?:\.\d+)*)-(luna|sol|astra)|claude-(haiku|sonnet|opus)-(\d+(?:-\d+)*))$')


def _family(model):
    if match := _NAME.fullmatch(model):
        return (match[2] or match[3]).title(), tuple(int(n) for n in re.split(r'[.-]', match[1] or match[4]))


def _levels(entry):
    return [e['reasoningEffort'] for e in entry['supportedReasoningEfforts']]


def choices(server, provider, extra=()):
    """What the picker shows (presentation only; dispatch accepts any catalog model): the provider's three families in
    their fixed order, each as its newest installed model with Low/Medium/High. Only catalog models currently saved,
    pooled or favorited in `extra` are appended, so selections outside the newest families stay visible and pressed;
    an id missing from the catalog adds nothing (no phantom button)."""
    visible = [m for m in server.catalog if not m.get('hidden') and provider_of(m['model']) == provider]
    result = []
    for name in FAMILIES[provider]:
        found = [(f[1], m) for m in visible if (f := _family(m['model'])) and f[0] == name
                 and 'text' in m.get('inputModalities', ['text', 'image']) and set(_levels(m)) & set(PICKER_LEVELS)]
        best = max(found, key=lambda item: item[0])[1] if found else None  # numeric version, never catalog order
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
    with db.transaction() as conn:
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
    return {'mode': 'automatic', 'provider': 'codex', 'favor_savings': favor_savings}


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
    return [m for m in server.catalog if not m.get('hidden') and provider_of(m['model']) == provider
            and 'text' in m.get('inputModalities', ['text', 'image'])]


def initial_pool(server, provider):
    """Start with only the newest selectable model of each known family and its catalog efforts."""
    models = {c['model'] for c in choices(server, provider) if c['levels']}
    entries = [m for m in provider_catalog(server, provider) if m['model'] in models]
    return {'mode': 'automatic', 'provider': provider,
            'allowed_models': list(dict.fromkeys(m['model'] for m in entries if _levels(m))),
            'allowed_efforts': list(dict.fromkeys(e for m in entries for e in _levels(m)))}


def current(db, server=None, project_id=None, *, migrate=True):
    """Resolve ordinary Codex settings and adopt legacy Claude pools when their catalog is available."""
    value = copy.deepcopy(saved(db, project_id))
    value['manual'] = value.get('manual') or (None if automatic(value['worker']) else value['worker']) or DEFAULT['worker']
    provider = worker_provider(value)
    if provider is None:
        provider = active(db) if locked(db, project_id) else provider_of(value['manager'].get('model'))
    if provider == 'codex' and not codex_automatic(value['worker']):
        value['worker'] = codex_worker()
    if value['worker'] and not automatic(value['worker']) and not value['worker'].get('model') and provider == 'claude':
        value['worker'] = initial_pool(server, provider) if server else {'mode': 'automatic', 'provider': provider,
                                                                        'allowed_models': [], 'allowed_efforts': []}
    for role in ('manager', 'worker', 'manual'):
        if server and value[role] and not automatic(value[role]) and not value[role].get('model'):
            try:
                target = default_provider(value) if role == 'manager' else provider
                backend = server.backend(target) if hasattr(server, 'backend') else server
                value[role] = backend.route(None, value[role]['effort'])
            except ValueError:
                pass
    if value['worker'] is None and server:
        value['worker'] = initial_pool(server, provider)
        # Persist only the migration, without adopting implicit defaults or widening this pool on later reads.
        if migrate and value['worker']['allowed_models']:
            with db.transaction() as conn:
                before = saved(db, project_id)
                if before['worker'] is None and worker_provider(before) == 'claude':
                    pool = initial_pool(server, 'claude')
                    if not pool['allowed_models']:
                        return {**value, 'worker': pool}
                    key = repo_key(db, project_id) if locked(db, project_id) else KEY
                    migrated = {**before, 'worker': pool}
                    if project_id and locked(db, project_id):
                        migrated.pop('default_provider', None)
                    conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                 (key, json.dumps(migrated)))
            return current(db, server, project_id)
    value.pop('default_provider', None)
    return value


def validate_pool(server, worker, label='worker'):
    if (not isinstance(worker, dict) or set(worker) != {'mode', 'provider', 'allowed_models', 'allowed_efforts'}
            or worker['mode'] != 'automatic' or not isinstance(worker['provider'], str)
            or worker['provider'] not in FAMILIES):
        raise ValueError(f'Choose an automatic {label} provider and pool')
    for key in ('allowed_models', 'allowed_efforts'):
        values = worker[key]
        if (not isinstance(values, list) or not values or any(not isinstance(v, str) or not v for v in values)
                or len(set(values)) != len(values)):
            raise ValueError(f'Automatic {label} pool needs at least one model and one effort, without duplicates')
    entries = provider_catalog(server, worker['provider'])
    models = {m['model'] for m in entries}
    efforts = {e for m in entries for e in _levels(m)}
    if set(worker['allowed_models']) - models:
        raise ValueError(f'Automatic {label} pool models must be available from the selected provider')
    if set(worker['allowed_efforts']) - efforts:
        raise ValueError(f'Automatic {label} pool efforts must be available from the selected provider')
    return copy.deepcopy(worker)


def selection_models(settings):
    """Keep every saved model visible, including older automatic pool members."""
    result = {p['model'] for k in ('manager', 'worker', 'manual') if (p := settings.get(k)) and p.get('model')}
    if automatic(settings['worker']):
        result.update(settings['worker'].get('allowed_models', []))
    return result


def picker_providers(server, extra=()):
    """Family choices and retained extras, plus all independent provider catalog effort toggles."""
    providers = {}
    for provider in FAMILIES:
        providers[provider] = {'choices': choices(server, provider, extra),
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
            'choices': [c for c in choices(server, 'claude', {harness.OPUS}) if c['model'] == harness.OPUS]}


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
    legacy_manual = None
    if codex_automatic(worker):
        if set(worker) != set(codex_worker()) or type(worker['favor_savings']) is not bool:
            raise ValueError('Favor savings must be true or false')
    else:
        # Accept legacy clients' valid selections, projecting Codex to its new settings shape.
        worker = validate_pool(server, worker) if automatic(worker) else validate_pair(server, worker)
        if (worker['provider'] if automatic(worker) else provider_of(worker['model'])) == 'codex':
            if not automatic(worker):
                legacy_manual = worker
            worker = codex_worker()
    new = {'revision': value['revision'] + 1, 'manager': validate_pair(server, value['manager']), 'worker': worker}
    with db.transaction() as conn:
        is_locked = locked(db, project_id)
        if expected_locked is not None and is_locked != expected_locked:
            raise ValueError('Settings scope changed; reopen the panel before editing')
        before = saved(db, project_id)
        if before['revision'] != value['revision']:
            raise ValueError('Settings changed; reopen the panel before editing')
        manual = (legacy_manual or before.get('manual') or (None if automatic(before['worker']) else before['worker']) or DEFAULT['worker']
                  if automatic(new['worker']) else new['worker'])
        if (automatic(new['worker']) and new['worker']['provider'] == 'claude'
                and (worker_provider(before) or active(db)) == 'codex'
                and provider_of(manual.get('model')) != 'claude'):
            entry = next(m for m in provider_catalog(server, 'claude') if m['model'] == new['worker']['allowed_models'][0])
            manual = {'model': entry['model'], 'effort': entry['defaultReasoningEffort']}
        try:
            new['manual'] = manual if manual.get('model') else server.route(None, manual['effort'])
        except ValueError:
            new['manual'] = manual
        if 'default_provider' in before:
            # The existing picker submits both displayed roles even when only one was edited.
            # Project inherited values without saving a read-time catalog projection as an override.
            inherited = {role for role in DEFAULT if role not in explicit and inherits_role(before, role)}
            if inherited:
                shown = current(db, server, project_id, migrate=False)
                for role in inherited:
                    if value[role] == shown[role]:
                        new[role] = before[role]
            if not is_locked:
                new['default_provider'] = before['default_provider']
        key = repo_key(db, project_id) if is_locked else KEY
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(new)))
        db.event(conn, 'models.saved', new, project_id if is_locked else None)
    return current(db, server, project_id) if 'default_provider' in before else new


def manager_route(db, project_id=None):
    choice = saved(db, project_id)
    manager = choice['manager']
    if not manager.get('model') and 'default_provider' in choice:
        return inherited_route(choice, manager['effort'])
    return manager


def update_default(db, revision, provider=None, *, reset=(), project_id=None):
    """Commit a previously validated default or reset the named roles to inheritance."""
    with db.transaction() as conn:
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
        conn.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(new)))
        db.event(conn, 'models.routing_saved', {'provider': provider, 'reset': list(reset)}, project_id)


LARGE_WORDS = re.compile(r"\b(security|secur\w*|credential\w*|password\w*|auth\w*|permission\w*|migrat\w*|schema|database|"
                         r"deploy\w*|rollback|architecture|refactor\w*|rewrite|redesign|concurren\w*|race condition|"
                         r"injection|encrypt\w*|privacy|data loss|backup\w*)\b", re.I)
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
    return [entry for entry in provider_catalog(server, 'codex') if _levels(entry)]


def codex_delegation(server, model, effort):
    entries = codex_worker_entries(server)
    if not entries:
        raise ValueError('The Codex worker catalog is unavailable')
    if model is not None:
        entry = next((entry for entry in entries if entry['model'] == model), None)
        if entry is None:
            raise ValueError(f'{model} is not in the Codex worker catalog')
        if effort is not None and effort not in _levels(entry):
            raise ValueError(f'Reasoning effort {effort} is not supported by {model}')
        return server.route(model, effort)
    # Direct tasks and older callers can omit a pair. Use the provider default where it supports the effort.
    candidates = [entry for entry in entries if effort is None or effort in _levels(entry)]
    if not candidates:
        raise ValueError(f'Reasoning effort {effort} is not in the Codex worker catalog')
    entry = next((entry for entry in candidates if entry.get('isDefault')), candidates[0])
    return server.route(entry['model'], effort)


def delegation(db, server, model=None, effort=None, project_id=None, brief=None):
    """Validate explicit picks and fill omissions within the configured provider.

    `brief` ({'objective','acceptance','haiku_ok'}) sizes an Automatic Claude pick: small edits go to the cheapest Claude tier,
    normal work to Sonnet, large or safety-critical work to Opus (inside the pool; explicit picks always win)."""
    worker = current(db, server, project_id)['worker']
    if codex_automatic(worker):
        return codex_delegation(server, model, effort)
    if not automatic(worker):
        return server.route(worker.get('model'), worker['effort'])
    models, efforts = worker['allowed_models'], worker['allowed_efforts']
    pool = f"{worker['provider']} models: {', '.join(models)}; efforts: {', '.join(efforts)}"
    if not models or not efforts:
        raise ValueError('Automatic worker pool is empty; choose at least one model and one effort in settings')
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


def repair_choice(db, server):
    """Adopt the global worker selection once, without following subsequent worker or project edits."""
    if value := db.setting(REPAIR_KEY):
        return value
    legacy = saved(db)
    selection = legacy['worker']
    manual = legacy.get('manual') or (None if automatic(selection) else selection) or DEFAULT['worker']
    if not manual.get('model'):
        try:
            manual = server.route(None, manual['effort'])
        except ValueError:
            manual = None
    if codex_automatic(selection):
        if manual and provider_of(manual.get('model')) == 'codex':
            selection = manual
        else:
            pool = initial_pool(server, 'codex')
            selection = pool if pool['allowed_models'] else None
    elif selection is None:
        pool = initial_pool(server, worker_provider(legacy))
        selection = pool if pool['allowed_models'] else None
    elif not automatic(selection) and not selection.get('model'):
        selection = manual
    value = {'revision': 0, 'selection': selection, 'manual': manual}
    if selection:
        db.run('INSERT OR IGNORE INTO settings VALUES(?,?)', (REPAIR_KEY, json.dumps(value)))
        return db.setting(REPAIR_KEY)
    return value


def repair_provider(selection):
    return selection['provider'] if automatic(selection) else provider_of(selection['model'])


def repair_models(settings):
    selection, manual = settings['selection'], settings['manual']
    models = {manual['model']} if manual else set()
    if selection:
        models.update(selection['allowed_models'] if automatic(selection) else [selection['model']])
    return models


def validate_repair_provider(provider, providers):
    if provider not in providers:
        raise RouteBlocked(f'The installed host launcher does not support {provider}; choose a supported provider '
                           'in Privileged Administration settings')


def validate_repair_pair(server, pair):
    effort = pair.get('effort')
    if not isinstance(effort, str) or not effort:
        raise ValueError('Choose an exact model and reasoning effort')
    validated = validate_pair(server, pair)
    if validated != pair or not any(m['model'] == pair['model'] for m in provider_catalog(server, provider_of(pair['model']))):
        raise ValueError('Exact model unavailable in the selected provider catalog')
    return validated


async def save_repair_choice(db, server, value, providers):
    if (not isinstance(value, dict) or set(value) != {'revision', 'selection'}
            or type(value['revision']) is not int or value['revision'] < 0):
        raise ValueError('Invalid Privileged Administration settings')
    selection = value['selection']
    if not isinstance(selection, dict):
        raise ValueError('Choose a Privileged Administration model and effort or an Automatic pool')
    provider = selection.get('provider') if automatic(selection) else provider_of(selection.get('model'))
    validate_repair_provider(provider, providers)
    try:
        backend = await start_for(server, provider)
    except Exception as error:
        raise RouteBlocked(f'Cannot load the Privileged Administration catalog: {error}') from error
    if automatic(selection):
        selection = validate_pool(backend, selection, 'Privileged Administration')
        entries = provider_catalog(backend, provider)
        if not any(m['model'] in selection['allowed_models'] and set(_levels(m)) & set(selection['allowed_efforts'])
                   for m in entries):
            raise ValueError('Choose a Privileged Administration pool with at least one supported pair')
    else:
        selection = validate_repair_pair(backend, selection)
    # Resolve legacy defaults before acquiring the write lock.
    repair_choice(db, server)
    with db.transaction() as conn:
        before = db.setting(REPAIR_KEY) or {'revision': 0}
        if before['revision'] != value['revision']:
            raise ValueError('Privileged Administration settings changed; reopen the panel before editing')
        new = {'revision': value['revision'] + 1, 'selection': selection,
               'manual': before.get('manual') if automatic(selection) else selection}
        conn.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (REPAIR_KEY, json.dumps(new)))
        db.event(conn, 'models.privileged_admin_saved', new)
    return new


async def repair_route(db, server, args, providers):
    """Pin exactly one independently approved pair for a new app-originated host request."""
    settings = repair_choice(db, server)
    choice = settings['selection']
    if not choice:
        raise RouteBlocked('Choose a model and reasoning effort in Privileged Administration settings')
    provider = repair_provider(choice)
    validate_repair_provider(provider, providers)
    model, effort, rationale = (args.get(k) for k in ('model', 'effort', 'rationale'))
    if args.get('provider') is not None and args['provider'] != provider:
        raise RouteBlocked('Provider is outside the saved Privileged Administration selection')
    if automatic(choice):
        if not isinstance(model, str) or model not in choice['allowed_models']:
            raise RouteBlocked('Choose a model from the saved Privileged Administration pool')
        if not isinstance(effort, str) or effort not in choice['allowed_efforts']:
            raise RouteBlocked('Choose a reasoning effort from the saved Privileged Administration pool')
        rationale = ' '.join(rationale.split()) if isinstance(rationale, str) else ''
        if not rationale or len(rationale) > 240:
            raise RouteBlocked('Give a brief Privileged Administration selection rationale (1–240 characters)')
        try:
            backend = await start_for(server, provider)
            pair = validate_repair_pair(backend, {'model': model, 'effort': effort})
        except Exception as error:
            raise RouteBlocked(f'Cannot use the selected Privileged Administration pair: {error}') from error
        if db.setting(REPAIR_KEY) != settings:
            raise RouteBlocked('Privileged Administration settings changed; choose again from the saved settings')
    else:
        if (model is not None and model != choice['model']) or (effort is not None and effort != choice['effort']):
            raise RouteBlocked('Manual Privileged Administration uses the exact pair saved by the owner')
        # The host runs the saved pair under its own login, even if the app provider is offline.
        catalog = provider_catalog(server, provider)
        if catalog and not any(m['model'] == choice['model'] and choice['effort'] in _levels(m) for m in catalog):
            raise RouteBlocked('The saved Manual Privileged Administration pair is unavailable in the provider catalog')
        pair, rationale = choice, 'Exact pair from the owner’s Manual Privileged Administration settings.'
    return {'provider': provider, **pair, 'rationale': rationale}


async def submit_repair(db, server, repair, key, instructions, conversation, args):
    if existing := repair.existing(key, conversation):
        return existing
    route = await repair_route(db, server, args, repair.supported_providers())
    return repair.submit(key, instructions, conversation, **route)


def repair_context(db, server, repair):
    choice = repair_choice(db, server)['selection']
    if not choice or repair_provider(choice) not in repair.supported_providers():
        return {'available': False, 'instruction': 'Ask the owner to choose a supported Privileged Administration pair.'}
    if not repair.selection_ready():
        return {'available': False, 'instruction': 'The installed host repair launcher needs an update or its first tick.'}
    if automatic(choice):
        entries = provider_catalog(server, choice['provider'])
        return {**choice, 'supported_efforts_by_model': {
            m['model']: [e for e in _levels(m) if e in choice['allowed_efforts']]
            for m in entries if m['model'] in choice['allowed_models']},
            'instruction': 'For emergency_repair on an explicit owner request, choose a supported model and effort '
                           'from this pool based on this host operation’s complexity and risk. Pass model, effort and '
                           'a brief rationale describing why the pair fits.'}
    return {'mode': 'manual', 'provider': repair_provider(choice), **choice,
            'instruction': 'For emergency_repair omit model, effort and rationale; the exact owner-selected pair is used.'}


def worker_context(db, server, project_id=None):
    worker = current(db, server, project_id)['worker']
    if codex_automatic(worker):
        return {**worker, 'supported_efforts_by_model': {
            entry['model']: _levels(entry) for entry in codex_worker_entries(server)
        }, 'automatic': 'Pass a catalog model and supported effort to delegate. Honor owner-requested pairs, '
            'including comparisons. Give each comparison task a distinct objective naming its pair. Choose for task '
            'complexity and risk. When Favor savings is on, '
            'prefer lower cost when it fits: Luna for straightforward, verifiable tasks; Terra for routine coding; '
            'Sol for complex or consequential work; Astra for exceptional cases. Every catalog pair remains available.'}
    if automatic(worker):
        return {**worker, 'automatic': 'Pick the cheapest fit from this provider and allowed pool only; pass model and '
                'effort to delegate. Omitted picks are filled deterministically from this pool.'}
    return worker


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
    """The pair this task runs on, recorded when it is first resolved; a continued task keeps it."""
    selected = pinned_assignment(db, task)
    if not selected:
        try:
            selected = delegation(db, server, project_id=task['project_id'])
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
