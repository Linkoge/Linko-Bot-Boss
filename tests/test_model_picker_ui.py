"""Picker structure and accessible repo lock controls; browser tests verify behavior and layout."""
import hashlib
import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / 'ai_manager' / 'static'
digest = lambda text: hashlib.sha256(text.encode()).hexdigest()  # noqa: E731
LOCK_HEADER = '<span id="repo-lock-separator" aria-hidden="true">·</span><div id="repo-lock-container" class="model-choice-row"></div>'
TOP = ('<div class="model-top"><select id="model-environment" aria-label="Environment" hidden></select>'
       '<button id="model-close" type="button" aria-label="Close model settings">×</button></div>'
       '<p id="model-environment-error" role="alert" hidden></p>'
       '<section id="provider-switch" aria-labelledby="provider-switch-heading" hidden>'
       '<h2 id="provider-switch-heading">Use for everything</h2>'
       '<div id="provider-switch-choices" class="model-choice-row" role="group" aria-labelledby="provider-switch-heading"></div>'
       '<p id="provider-switch-error" role="alert"></p><dl id="provider-parts"></dl>'
       '<div id="provider-switch-notes"></div></section>')
SHOWN = ('<div class="provider-shown"><span aria-hidden="true">Models shown</span><div id="provider-visibility" role="group" '
         'aria-label="Show or hide models in this window"></div></div>')


def _js():
    return (STATIC / 'model-settings.js').read_text()


@pytest.mark.smoke
def test_dialog_markup_is_the_original_manager_worker_favorites_layout_without_a_worker_switch():
    html = (STATIC / 'index.html').read_text()
    dialog = re.search(r'<dialog id="model-dialog".*?</dialog>', html)[0]
    assert 'Privileged Administration' not in html and 'repair-' not in dialog
    # The window's name is checked below; the digest pins the rest of the layout.
    layout = dialog.replace('aria-label="Model picker"', 'aria-label="Manager and worker settings"', 1)
    assert digest(layout.replace(LOCK_HEADER, '').replace(TOP, '').replace(SHOWN, '')) == 'a404aa4d497009e79397bba3ae81fd4a20a731c698cdc58292136896a7e82b96'
    # The environment selector and the provider switch sit on top; show/hide sits beside the model list it filters.
    assert SHOWN + '<div id="manager-choices">' in dialog
    assert dialog.startswith('<dialog id="model-dialog" aria-label="Model picker">' + TOP)
    assert 'users-heading' not in dialog and 'instance-models' not in dialog
    assert '<h2 id="manager-heading">Manager</h2>' + LOCK_HEADER in dialog
    assert 'id="repo-lock-container" class="model-choice-row"' in dialog
    assert '<h2 id="worker-heading">Worker</h2></div>' in dialog and 'worker-mode' not in dialog
    assert dialog.index('id="manager-choices"') < dialog.index('id="worker-choices"') < dialog.index('id="manager-favorites"')


def test_provider_cards_have_distinct_backgrounds_and_a_vertical_logo():
    css = (STATIC / 'style.css').read_text()
    assert '.provider-card{display:grid;grid-template-columns:minmax(0,1fr) 38px;' in css
    assert '.provider-card[data-provider=claude]{background:' in css
    assert '.provider-card .provider-logo{grid-column:2;grid-row:1 / 3;width:38px;' in css
    assert '#repo-lock-container button{width:100%;overflow:hidden;text-overflow:ellipsis;' in css
    assert '#repair-' not in css and 'automatic-pool' not in css


def test_client_uses_one_settings_write_path_and_one_repo_toggle():
    js = _js()
    assert "card.prepend(models,levels);container.append(card)" in js
    assert "logo.innerHTML=PROVIDER_LOGOS[provider]" in js
    assert "logo.removeAttribute('aria-pressed')" in js
    assert "renderManager(panel,changeEnvironmentModels)" in js
    assert "select.hidden=!!state.restricted" in js
    assert "'/api/instance-model-settings?name='+encodeURIComponent(env)" in js
    assert 'renderUserModels' not in js and 'user-model-choices' not in js
    assert "if(typeof clearUsage==='function')clearUsage()" in js
    assert 'setUsageProvider(provider,forceUsage)' in js
    assert 'setProviderIcon(modelPanel.provider,true)' in js
    assert 'setUsageProvider(null,true)' in js
    assert "function renderWorkers(panel=modelPanel,change=changeModels)" in js
    assert 'modelWriteScope(project)' in js and 'model-lock' in js
    assert 'worker-model' not in js and 'project_worker' not in js and 'worker-default' not in js


def test_automatic_workers_keep_savings_and_nothing_has_mode_switches():
    js = _js()
    assert "'worker-favor-savings'" in js and "Automatic — manager chooses per task" in js
    assert "Workers and emergency agent: Automatic" in js
    for gone in ('worker-mode', 'renderMode(', "'manual'", 'repair', 'privileged', 'togglePool', 'newPool'):
        assert gone not in js, gone


def test_no_overlapping_pin_global_or_permitted_pairs_controls():
    js = _js().lower()
    assert 'pin' not in js and 'permitted' not in js and 'allowed_pairs' not in js
    assert "modelbutton('global'" not in js and "modelbutton('pin'" not in js
