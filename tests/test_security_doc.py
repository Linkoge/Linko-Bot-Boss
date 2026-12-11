"""docs/SECURITY.md exists and names the Admin credentials exactly as admin_api.CREDENTIALS does."""
from pathlib import Path

from ai_manager import admin_api

DOC = Path(__file__).resolve().parent.parent / 'docs' / 'SECURITY.md'


def test_security_doc_names_every_admin_credential():
    assert DOC.is_file()
    text = DOC.read_text(encoding='utf-8')
    assert len(admin_api.CREDENTIALS) == 3 and len(admin_api.ENV_NAMES) == 4
    for name in admin_api.ENV_NAMES:
        assert f'`{name}`' in text, name
    assert '~/.config/linko-security-state.md' in text
