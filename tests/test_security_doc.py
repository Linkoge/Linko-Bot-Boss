"""docs/SECURITY.md exists and names the Admin credentials exactly as admin_api.CREDENTIALS does."""
from pathlib import Path

from ai_manager import admin_api

DOC = Path(__file__).resolve().parent.parent / 'docs' / 'SECURITY.md'


def test_security_doc_names_every_admin_credential():
    assert DOC.is_file()
    text = DOC.read_text(encoding='utf-8')
    assert list(admin_api.CREDENTIALS) == ['github'] and len(admin_api.ENV_NAMES) == 1  # the others: root only, `cloud-keys`
    assert 'AI_MANAGER_TAILSCALE_OAUTH_*' in text and '`AI_MANAGER_CLOUDFLARE_API_TOKEN`' in text  # named as no longer used
    for name in admin_api.ENV_NAMES:
        assert f'`{name}`' in text, name
    assert '~/.config/linko-security-state.md' in text
