"""Exact manager choices, live worker tiers and immutable task pins."""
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
    return {settings['manager'].get('model')}


def picker_providers(server, extra=(), *, repair=False):
    """Family choices and retained extras, plus all independent provider catalog effort toggles."""
    providers = {}
    for provider in FAMILIES:
        providers[provider] = {'tiers': [{'name': _family(m['model'])[0], 'model': m['model'], 'levels': _levels(m)}
                                         for m in newest(server, provider).values()],
                               'choices': choices(server, provider, extra),
                               'efforts': list(dict.fromkeys(e for m in provider_catalog(server, provider) for e in _levels(m)))}
        if repair:
            providers[provider]['choices'] = providers[provider]['tiers']
            providers[provider]['efforts'] = list(dict.fromkeys(e for m in providers[provider]['tiers'] for e in m['levels']))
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
    if automatic(worker) and 'favor_savings' in worker:
        if (set(worker) != set(codex_worker()) or type(worker['favor_savings']) is not bool
                or not isinstance(worker.get('provider'), str) or worker.get('provider') not in FAMILIES):
            raise ValueError('Choose a provider and a boolean Favor savings preference')
    else:
        # Old clients may still submit their previous settings. Retain only the provider.
        legacy = validate_pool(server, worker) if automatic(worker) else validate_pair(server, worker)
        worker = automatic_worker(repair_provider(legacy))
    new = {'revision': value['revision'] + 1, 'manager': validate_pair(server, value['manager']), 'worker': worker}
    with db.transaction() as conn:
        is_locked = locked(db, project_id)
        if expected_locked is not None and is_locked != expected_locked:
            raise ValueError('Settings scope changed; reopen the panel before editing')
        before = saved(db, project_id)
        if before['revision'] != value['revision']:
            raise ValueError('Settings changed; reopen the panel before editing')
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


def stored_selection(choice):
    if automatic(choice):
        return {**choice, 'allowed_models': list(dict.fromkeys(map(tier_id, choice['allowed_models'])))}
    return {**choice, 'model': tier_id(choice['model'])} if choice else None


def repair_projection(server, choice):
    if not automatic(choice):
        return resolve_pair(server, choice) if choice else None
    models = list(dict.fromkeys(resolve_model(server, m) for m in choice['allowed_models']))
    levels = [e for m in provider_catalog(server, choice['provider']) if m['model'] in models for e in _levels(m)]
    return {**choice, 'allowed_models': models,
            'allowed_efforts': list(dict.fromkeys(nearest(e, levels) for e in choice['allowed_efforts']))}


def repair_choice(db, server):
    """Persist tier preferences, returning the exact catalog projection for the panel and dispatch."""
    raw = db.setting(REPAIR_KEY)
    if not raw:
        legacy = saved(db)
        worker = legacy['worker'] or {}
        manual = worker if worker.get('model') else legacy.get('manual')
        if not manual or not manual.get('model'):
            try:
                manual = server.route(None, 'medium')
            except ValueError:
                manual = None
        selection = worker if 'allowed_models' in worker else manual
        if not selection:
            return {'revision': 0, 'selection': None, 'manual': None}
        initial = {'revision': 0, 'selection': stored_selection(selection), 'manual': stored_selection(manual)}
        db.run('INSERT OR IGNORE INTO settings VALUES(?,?)', (REPAIR_KEY, json.dumps(initial)))
        raw = db.setting(REPAIR_KEY)
    shown = {**raw, **{k: repair_projection(server, raw.get(k)) for k in ('selection', 'manual')}}
    migrate_record(db, REPAIR_KEY, raw, {**shown, **{k: stored_selection(shown[k]) for k in ('selection', 'manual')}})
    return shown


def repair_provider(selection):
    return selection['provider'] if automatic(selection) else provider_of(selection['model'])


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
    provider = selection.get('provider') if automatic(selection) else provider_of(tier_id(selection.get('model')))
    validate_repair_provider(provider, providers)
    try:
        backend = await start_for(server, provider)
    except Exception as error:
        raise RouteBlocked(f'Cannot load the Privileged Administration catalog: {error}') from error
    if automatic(selection) and isinstance(selection.get('allowed_models'), list):
        models = [resolve_model(backend, m) for m in selection['allowed_models']]
        selection = {**selection, 'allowed_models': list(dict.fromkeys(models))}
    elif isinstance(selection.get('model'), str):
        selection = {**selection, 'model': resolve_model(backend, selection['model'])}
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
        new = {'revision': value['revision'] + 1, 'selection': stored_selection(selection),
               'manual': before.get('manual') if automatic(selection) else stored_selection(selection)}
        conn.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (REPAIR_KEY, json.dumps(new)))
        db.event(conn, 'models.privileged_admin_saved', new)
    return repair_choice(db, server)


async def repair_route(db, server, args, providers):
    """Pin exactly one independently approved pair for a new app-originated host request."""
    settings = repair_choice(db, server)
    choice = settings['selection']
    if not choice:
        raise RouteBlocked('Choose a model and reasoning effort in Privileged Administration settings')
    provider = repair_provider(choice)
    validate_repair_provider(provider, providers)
    if not provider_catalog(server, provider):
        try:
            await start_for(server, provider)
        except Exception as error:
            raise RouteBlocked(f'Cannot load the Privileged Administration catalog: {error}') from error
        refreshed = repair_choice(db, server)
        if refreshed['revision'] != settings['revision']:
            raise RouteBlocked('Privileged Administration settings changed; choose again from the saved settings')
        settings, choice = refreshed, refreshed['selection']
    model, effort, rationale = (args.get(k) for k in ('model', 'effort', 'rationale'))
    if isinstance(model, str):
        model = resolve_model(server, model)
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
        if repair_choice(db, server) != settings:
            raise RouteBlocked('Privileged Administration settings changed; choose again from the saved settings')
    else:
        if (model is not None and model != choice['model']) or (effort is not None and effort != choice['effort']):
            raise RouteBlocked('Manual Privileged Administration uses the exact pair saved by the owner')
        # The host uses its own login. A loaded catalog suffices to resolve its tier.
        catalog = provider_catalog(server, provider)
        if not any(m['model'] == choice['model'] and choice['effort'] in _levels(m) for m in catalog):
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
