"""Real Chromium: Settings, Set new password, on a disposable server with dummy passwords."""
import os
import secrets
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright
from test_model_picker_browser import PROGRAM, serving

from ai_manager.db import Database

SIZES = {"desktop": {"width": 1200, "height": 900}, "phone": {"width": 390, "height": 844}}
NAME = "owner-of-this-app"


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    with serving(tmp_path_factory.mktemp("password"), PROGRAM) as running, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser, *running, {"password": secrets.token_urlsafe(16)}
        browser.close()


def sign_in(page, url, root, password):
    page.set_default_timeout(10000)
    Database(root / "data" / "manager.sqlite3").run("DELETE FROM login_attempts")
    page.goto(url)
    page.locator("#username").fill(NAME)
    page.locator("#password").fill(password)
    if page.locator("#setup-token").is_visible():
        page.locator("#setup-token").fill((root / "data/setup-token").read_text())
    page.locator("#login-button").click()


@pytest.mark.parametrize("size", SIZES)
def test_set_new_password(site, size):
    browser, url, root, account = site
    context, elsewhere = browser.new_context(viewport=SIZES[size]), browser.new_context()
    page, other, errors = context.new_page(), elsewhere.new_page(), []
    page.on("pageerror", lambda error: errors.append(str(error)))
    for device in (page, other):
        sign_in(device, url, root, account["password"])
        device.wait_for_function("()=>state.ready")
    shots = os.environ.get("PASSWORD_SHOTS")

    def shot(name):
        if shots:
            panel.screenshot(path=str(Path(shots) / f"{size}-{name}.png"))

    page.evaluate("()=>showView('settings')")
    panel, new, repeat = page.locator("#password-panel"), page.locator("#new-password"), page.locator("#repeat-password")
    error, status, save = page.locator("#password-error"), page.locator("#password-status"), page.locator("#password-save")
    panel.scroll_into_view_if_needed()
    expect(page.locator("#password-username")).to_have_text(NAME)
    expect(page.locator("#password-account")).to_have_value(NAME)
    assert page.locator("#view-settings > article").last.get_attribute("id") == "password-panel"
    assert page.evaluate("()=>document.documentElement.scrollWidth<=innerWidth")
    shot("form")

    posts = []
    page.on("request", lambda r: posts.append(r.url) if r.url.endswith("/api/password") else None)
    password = secrets.token_urlsafe(16)
    for first, second, message in (("short", "short", "Use a password of 12–1024 characters."),
                                   ("x" * 1025, "x" * 1025, "Use a password of 12–1024 characters."),
                                   (password, password + "x", "The two passwords do not match.")):
        new.fill(first)
        repeat.fill(second)
        save.click()
        expect(error).to_have_text(message)
        expect(status).to_be_empty()
    assert posts == []
    shot("error")

    repeat.fill(password)
    expect(error).to_be_empty()
    save.click()
    expect(status).to_have_text("Password changed. All other devices are signed out.")
    expect(new).to_have_value("")
    expect(repeat).to_have_value("")
    shot("success")
    old, account["password"] = account["password"], password
    page.reload()
    page.wait_for_function("()=>state.ready")  # this browser stays signed in
    other.reload()
    expect(other.locator("#auth-screen")).to_be_visible()
    sign_in(other, url, root, old)
    expect(other.locator("#auth-error")).to_have_text("Invalid username or password")
    sign_in(other, url, root, password)
    other.wait_for_function("()=>state.ready")

    # Signed out from the other device meanwhile: back to the sign-in page, with nothing left in the fields.
    page.evaluate("()=>showView('settings')")
    new.fill(password)
    repeat.fill(password)
    Database(root / "data" / "manager.sqlite3").run("DELETE FROM sessions")
    save.click()
    expect(page.locator("#auth-screen")).to_be_visible()
    expect(new).to_have_value("")
    assert errors == []
    context.close()
    elsewhere.close()
