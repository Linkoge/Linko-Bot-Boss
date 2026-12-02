"""Memory page: chat memory items (edit, delete archives), lessons with dates and archive, rules. Main and instance."""
import time

from test_instance_models import pair  # noqa: F401  (fixture: Main + one restricted instance)

from ai_manager import chat_memory
from ai_manager.chat_memory import ACTIVE, ARCHIVE, read_row, write_row

DOC = """# X

## About this project
Line one.

## Known pitfalls

### Old thing (last helped 2026-11-01)
When: a.
Do: b.
"""
ARCH = "# Archived lessons\n\nintro\n\n### Gone (last helped 2026-01-02; archived 2026-05-01)\nWhen: x.\n"


def seed(db, project):
    now = time.time()
    with db.transaction() as conn:
        write_row(conn, project, ACTIVE, {"items": [
            {"id": "m_a", "text": "Prefers short answers", "tier": "long", "created_at": now, "last_used": now, "reuses": 0},
            {"id": "m_b", "text": "Waiting for the PC", "tier": "short", "created_at": now, "last_used": now, "reuses": 0}]})


def test_page_edit_and_delete_archive_on_main_and_instance(pair, tmp_path):
    owner, client, main_app, user_app, main, user, entry = pair
    for who, app, settings in ((owner, main_app, main), (client, user_app, user)):
        path = settings.project_path or (tmp_path / 'main-projects' / 'p')
        path.mkdir(parents=True, exist_ok=True)
        project = app.state.registry.add(path)["id"]
        (path / 'AGENTS.md').write_text(DOC)
        (path / 'AGENTS-archive.md').write_text(ARCH)
        seed(app.state.db, project)
        page = who.get(f'/api/projects/{project}/memory-page').json()
        assert [i['text'] for i in page['chat']['items']] == ['Prefers short answers', 'Waiting for the PC']
        assert page['chat']['tokens'] > 0
        assert page['lessons']['about'] == 'Line one.'
        assert [(i['title'], i['date']) for i in page['lessons']['items']] == [('Old thing', '2026-11-01')]
        assert [(i['title'], i['date']) for i in page['lessons']['archived']] == [('Gone', '2026-01-02')]
        assert page["lessons"]["limit"] == 2000 and page["rules"]["tokens"] > 100
        assert who.put(f'/api/projects/{project}/memory-items/m_a', json={'text': '  Likes\n short  '}).status_code == 200
        assert who.put(f'/api/projects/{project}/memory-items/nope', json={'text': 'x'}).status_code == 409
        assert who.put(f'/api/projects/{project}/memory-items/m_a', json={'text': ' '}).status_code == 409
        left = who.delete(f'/api/projects/{project}/memory-items/m_b').json()
        assert [i['text'] for i in left['items']] == ['Likes short']
        db = app.state.db
        with db.transaction() as conn:
            archived = read_row(conn, project, ARCHIVE)['items']
        assert [i['id'] for i in archived] == ['m_b'] and archived[0]['archive_reason'] == 'owner'
        assert chat_memory.sweep(db, project)[1] == 1
    assert client.get(f'/api/projects/other/memory-page').status_code == 403
