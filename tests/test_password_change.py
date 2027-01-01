"""Settings, Set new password: POST /api/password on disposable databases in both instance modes."""
import logging
import secrets

import pytest
from fastapi.testclient import TestClient
from test_sessions import session_client  # noqa: F401  (fixture: Main and restricted, signed in)

from ai_manager import deploy_health
from ai_manager.browser_driver import BROWSER_ORIGIN_HEADER

main_only = pytest.mark.parametrize("session_client", [False], ids=["main"], indirect=True)
NEW = "new-" + secrets.token_urlsafe(16)


def snapshot(app):
    db = app.state.db
    return (db.all("SELECT * FROM owner"), db.all("SELECT token_hash,csrf FROM sessions ORDER BY token_hash"),
            db.all("SELECT * FROM events WHERE kind='owner.password_changed'"))


def sign_in(app, password, username="owner"):
    """Another device: its own cookies."""
    device = TestClient(app, base_url="https://localhost")
    answer = device.post("/api/login", json={"username": username, "password": password})
    if answer.status_code == 200:
        device.headers["X-CSRF-Token"] = answer.json()["csrf"]
    return device, answer


@main_only
@pytest.mark.smoke
def test_new_password_works_old_fails_and_only_this_session_stays(session_client, caplog):
    browser, app, _, login, _ = session_client
    old = "old-" + secrets.token_urlsafe(16)
    assert browser.post("/api/password", json={"password": old}).json() == {"changed": True}
    other, answer = sign_in(app, old)
    assert answer.status_code == 200 and other.get("/api/portfolio").status_code == 200
    app.state.db.set_setting("global_instructions", "Be brief")
    caplog.set_level(logging.DEBUG)
    response = browser.post("/api/password", json={"password": NEW})
    assert response.status_code == 200 and response.json() == {"changed": True}
    assert other.get("/api/portfolio").status_code == 401
    assert browser.get("/api/portfolio").status_code == 200  # same cookie, same CSRF token
    assert browser.put("/api/settings/instructions", json={"content": "Be brief"}).status_code == 200
    assert [row["csrf"] for row in app.state.db.all("SELECT csrf FROM sessions")] == [login.json()["csrf"]]
    assert sign_in(app, old)[1].status_code == 401
    assert sign_in(app, NEW)[1].status_code == 200
    settings = browser.get("/api/settings").json()
    assert settings["username"] == "owner" and settings["global_instructions"] == "Be brief"
    stored = app.state.db.one("SELECT password_hash FROM owner")["password_hash"]
    events = app.state.db.all("SELECT * FROM events")
    assert [e["payload"] for e in events if e["kind"] == "owner.password_changed"] == ["{}", "{}"]
    for text in (str(events), caplog.text, response.text, str(settings)):
        assert NEW not in text and old not in text and stored not in text


@pytest.mark.parametrize("session_client", [True], ids=["restricted"], indirect=True)
def test_restricted_instance_refuses_and_shows_no_username(session_client):
    browser, app, *_ = session_client
    before = snapshot(app)
    assert browser.post("/api/password", json={"password": NEW}).status_code == 403
    assert snapshot(app) == before
    assert browser.get("/api/settings").json()["username"] is None


@main_only
def test_refused_without_a_valid_owner_session(session_client):
    browser, app, *_ = session_client
    db, body = app.state.db, {"password": NEW}
    revoked_token = browser.cookies["ai_manager_session"]
    health = TestClient(app, base_url="https://localhost")
    health.cookies.set("ai_manager_session", deploy_health.open_session(db))
    health_csrf = db.one("SELECT csrf FROM sessions WHERE csrf LIKE ?", (deploy_health.CSRF_PREFIX + "%",))["csrf"]
    before = snapshot(app)
    stranger = TestClient(app, base_url="https://localhost")
    assert stranger.post("/api/password", json=body).status_code == 401
    assert browser.post("/api/password", json=body, headers={"X-CSRF-Token": ""}).status_code == 403
    assert browser.post("/api/password", json=body, headers={"Origin": "https://other.example"}).status_code == 403
    assert browser.post("/api/password", json=body, headers={BROWSER_ORIGIN_HEADER: "1"}).status_code == 403
    assert health.post("/api/password", json=body, headers={"X-CSRF-Token": health_csrf}).status_code == 403
    assert snapshot(app) == before
    db.run("DELETE FROM sessions")
    before = snapshot(app)
    assert browser.post("/api/password", json=body).status_code == 401
    assert app.state.auth.change_password(revoked_token, NEW) is False
    assert app.state.auth.change_password(None, NEW) is False
    assert snapshot(app) == before


@main_only
@pytest.mark.parametrize("ending", ["revoked", "expired"])
def test_session_that_ends_while_hashing_changes_nothing(session_client, monkeypatch, ending):
    browser, app, _, _, clock = session_client
    real = app.state.auth.hasher

    class Hasher:
        def hash(self, password):
            if ending == "revoked":
                app.state.db.run("DELETE FROM sessions")
            else:
                clock[0] += 31 * 24 * 3600
            return real.hash(password)

    monkeypatch.setattr(app.state.auth, "hasher", Hasher())
    owner = app.state.db.one("SELECT * FROM owner")
    assert browser.post("/api/password", json={"password": NEW}).status_code == 401
    assert app.state.db.one("SELECT * FROM owner") == owner
    assert snapshot(app)[2] == []


@main_only
def test_login_with_the_old_password_cannot_finish_after_the_change(session_client, monkeypatch):
    browser, app, *_ = session_client
    old = "old-" + secrets.token_urlsafe(16)
    assert browser.post("/api/password", json={"password": old}).status_code == 200
    auth, token = app.state.auth, browser.cookies["ai_manager_session"]
    real = auth.hasher

    class Hasher:
        hash = staticmethod(real.hash)

        def verify(self, stored, password):
            real.verify(stored, password)
            assert auth.change_password(token, NEW)
            return True

    monkeypatch.setattr(auth, "hasher", Hasher())
    assert sign_in(app, old)[1].status_code == 401
    assert len(app.state.db.all("SELECT * FROM sessions")) == 1


@main_only
def test_bad_passwords_are_refused_and_never_echoed(session_client, caplog):
    browser, app, *_ = session_client
    caplog.set_level(logging.DEBUG)
    before, marker = snapshot(app), "zq7marker"
    bodies = [({"password": "zq7marker12"}, 409), ({"password": marker + "x" * 1016}, 409),
              ({"password": [marker * 2]}, 422), ({"passwort": marker * 2}, 422)]
    for body, status in bodies:
        response = browser.post("/api/password", json=body)
        assert response.status_code == status and marker not in response.text, body
    raw = {"Content-Type": "application/json"}
    for content, status in ((b'{"password": "zq7markerzq7marker', 422), (b'{"password": "zq7markerzq7marker\\ud800"}', 409)):
        response = browser.post("/api/password", content=content, headers=raw)
        assert response.status_code == status and marker not in response.text and "ud800" not in response.text
    assert snapshot(app) == before
    assert marker not in caplog.text and "ud800" not in caplog.text
    for edge in ("é" * 12, "x" * 1024):
        assert browser.post("/api/password", json={"password": edge}).status_code == 200
        assert sign_in(app, edge)[1].status_code == 200
