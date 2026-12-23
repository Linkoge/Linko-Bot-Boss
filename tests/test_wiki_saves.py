"""Saving a Wiki note: repairable folder permissions, named causes, ordinary names and credential checks."""
import errno
import json
import os
import shutil
import stat
import subprocess
import time

import pytest
from test_web import sign_in
from test_wiki import environment, message, send, version
from test_wiki_files import WikiServer, natural, writable_world  # noqa: F401  (fixture)

from ai_manager import wiki_errors, wiki_files, wiki_index, wiki_secrets, wiki_source
from ai_manager.push_diagnosis import ASSIGNMENT

needs_user = pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses folder permissions")
CREATE = {"operation": "create", "path": "plan.md", "content": "A plan"}


def add_acl(path, *entries):
    if not shutil.which("setfacl"):
        pytest.skip("setfacl is not installed")
    result = subprocess.run(["setfacl", *entries, str(path)], capture_output=True, text=True, timeout=15)
    if result.returncode:
        pytest.skip("this filesystem has no POSIX ACLs")


def context(world):
    """The refreshed index, retrying only the time bound of a loaded host."""
    _, app, _, project, _, _ = world
    wiki, conversation = app.state.chat.wiki, app.state.chat.conversation(project)["id"]
    for _ in range(40):
        data = wiki.refresh(project, conversation)
        if data["status"] != "busy" if "status" in data else True:
            return data
        time.sleep(0.05)
    pytest.fail("Wiki stayed busy")


@pytest.fixture
def started(writable_world):  # noqa: F811
    client, app, settings, *_, folder = writable_world
    sign_in(client, app, settings)
    send(writable_world, "/wiki create first.md\nFirst")
    recovery = folder / ".wiki"
    assert stat.S_IMODE(recovery.stat().st_mode) == 0o700
    yield writable_world, folder, recovery
    for path in (folder, recovery):
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o700)


@pytest.mark.parametrize("opened", ["mode", "acl", "acl-without-rights", "recursive-default-acl"])
def test_save_makes_an_opened_recovery_folder_private_and_continues(started, opened):
    world, folder, recovery = started
    if opened == "mode":
        recovery.chmod(0o775)
    elif opened == "acl":
        add_acl(recovery, "-m", "u:65534:rwx")
    elif opened == "acl-without-rights":
        # The named entry grants nothing itself, but the mask makes the folder look like 0750.
        add_acl(recovery, "-m", "u:65534:---,m::r-x")
    else:
        add_acl(folder, "-R", "-m", "u:65534:rX,d:u:65534:rX")
    assert stat.S_IMODE(recovery.stat().st_mode) & 0o077
    result = natural(world, "Save the plan.", CREATE).results[0]
    assert result["status"].startswith("Wiki saved `plan.md`")
    assert (folder / "plan.md").read_text() == "A plan"
    assert stat.S_IMODE(recovery.stat().st_mode) == 0o700
    send(world, f"/wiki append plan.md {version(world, 'plan.md')}\nMore")
    assert (folder / "plan.md").read_text() == "A plan\nMore"


def test_recovery_folder_of_another_user_is_named_and_left_alone(started, monkeypatch):
    world, folder, recovery = started
    recovery.chmod(0o750)
    owner = os.geteuid()
    monkeypatch.setattr(wiki_source.os, "geteuid", lambda: owner + 1)
    server = natural(world, "Save the plan.", CREATE)
    for text in (json.loads(server.prompts[-1])["context"]["wiki"].get("write_problem"), context(world)["write_problem"],
                 server.results[0]["error"]):
        if text is None:  # The first bounded refresh may report busy on a loaded host.
            continue
        assert f"Wiki/.wiki/ is owned by uid {owner} with mode 0750, and the app runs as uid {owner + 1}" in text
        assert "chown" in text and str(folder.parent) not in text
    assert stat.S_IMODE(recovery.stat().st_mode) == 0o750
    assert not (folder / "plan.md").exists()


@needs_user
@pytest.mark.parametrize("target,mode", [("Wiki/", 0o555), ("Wiki/.wiki/", 0o500), ("Wiki/.wiki/", 0o000)])
def test_unwritable_folder_is_named_in_the_error_and_the_context(started, target, mode):
    world, folder, recovery = started
    assert "write_problem" not in context(world)
    (folder if target == "Wiki/" else recovery).chmod(mode)
    error = send(world, "/wiki create plan.md\nSECRET BODY", 409)["detail"]
    warning = context(world)["write_problem"]
    assert warning.startswith("Notes cannot be saved now.")
    for text in (error, warning):
        assert "EACCES" in text and f"mode {mode:04o}" in text and f"uid {os.geteuid()}" in text
        assert "Give the app's user" in text
        assert "SECRET BODY" not in text and str(folder.parent) not in text
    assert target in warning
    assert not (folder / "plan.md").exists()


@needs_user
def test_empty_wiki_that_cannot_be_written_is_not_reported_as_just_empty(writable_world):  # noqa: F811
    client, app, settings, *_, folder = writable_world
    sign_in(client, app, settings)
    folder.chmod(0o555)
    try:
        data = context(writable_world)
        assert data["status"] == "empty" and "EACCES" in data["write_problem"]
        server = natural(writable_world, "Hello.")
        assert json.loads(server.prompts[-1])["context"]["wiki"] in (data, {"status": "busy"})
        folder.rmdir()
        folder.parent.chmod(0o555)
        data = context(writable_world)
        assert data["status"] == "unavailable" and "could not create Wiki/: EACCES" in data["problem"]
    finally:
        folder.parent.chmod(0o755)
        if folder.exists():
            folder.chmod(0o755)
    assert context(writable_world) == {"status": "empty"}


@pytest.mark.parametrize("kind,cause", [("file", "ENOTDIR"), ("symlink", "ELOOP")])
def test_recovery_name_taken_by_something_else_is_named(started, tmp_path, kind, cause):
    world, folder, recovery = started
    shutil.rmtree(recovery)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o755)
    recovery.symlink_to(outside) if kind == "symlink" else recovery.write_text("")
    error = send(world, "/wiki create plan.md\nData", 409)["detail"]
    assert f"could not open Wiki/.wiki/: {cause}" in error
    assert cause in context(world)["write_problem"]
    assert not list(outside.iterdir()) and stat.S_IMODE(outside.stat().st_mode) == 0o755


@pytest.mark.parametrize("call,code,text", [
    ("fsync", errno.ENOSPC, "could not write a draft in Wiki/.wiki/: ENOSPC"),
    ("rename", errno.EROFS, "could not move the draft to plan.md in Wiki/: EROFS"),
    ("rename", errno.EINVAL, "renameat2"),
])
def test_disk_failures_report_step_and_errno_and_leave_no_draft(started, monkeypatch, call, code, text):
    world, folder, recovery = started
    before = set(recovery.iterdir())
    real = os.fsync

    def fail(*args):
        if call == "fsync" and stat.S_ISDIR(os.fstat(args[0]).st_mode):
            return real(*args)
        raise OSError(code, "failed")

    monkeypatch.setattr(wiki_files.os if call == "fsync" else wiki_files, call, fail)
    response = send(world, "/wiki create plan.md\nData", 409 if call == "fsync" else 200)
    assert text in (response["detail"] if call == "fsync" else message(world))
    assert not (folder / "plan.md").exists()
    if call == "fsync":
        assert set(recovery.iterdir()) == before
    assert not world[1].state.db.all("SELECT * FROM wiki_file_pending")


def test_unusable_notes_name_the_reason(started, tmp_path):
    world, folder, _ = started
    outside = tmp_path / "outside.md"
    outside.write_text("Outside")
    os.link(outside, folder / "hard.md")
    (folder / "soft.md").symlink_to(outside)
    os.mkfifo(folder / "pipe.md")
    (folder / "repo" / ".git").mkdir(parents=True)
    for path, reason in (("hard.md", "2 hard links"), ("soft.md", "ELOOP"), ("pipe.md", "not a regular file"),
                         ("repo/new.md", "Git repository of its own")):
        error = send(world, f"/wiki create {path}\nData", 409)["detail"]
        assert reason in error and "Wiki/" in error and str(tmp_path) not in error


def test_unannotated_error_still_names_its_errno():
    assert "EIO" in wiki_errors.explain(OSError(errno.EIO, "failed"))


@pytest.mark.parametrize("path", [
    "security-plan.md", "project-status.md", "system-overview.md", "deploy-notes.md", "tasks.md", "password-policy.md",
    "readme-notes.md", "agents-we-hired.md", "security/api-key-rotation.md", "config/state.md", "Claude pricing.md",
])
def test_ordinary_names_are_accepted(path):
    wiki_source.parts(path, note=True)


@pytest.mark.parametrize("path", [
    "AGENTS.md", "agent.md", "Claude.md", "CLAUDE-local.md", "GEMINI.md", "codex.markdown", "team/SKILL.md", "skills.md",
    "AGENTS-override.md", "copilot-instructions.md", "README.md", "readme.markdown", "README Wiki.md", "README Wiki 2.md",
])
def test_instruction_and_index_names_are_refused(path):
    with pytest.raises(ValueError, match="reserved file name"):
        wiki_source.parts(path, note=True)


def test_ordinary_names_save_and_secret_shaped_names_do_not(started):
    world, folder, _ = started
    server = natural(world, "Save these.", *({**CREATE, "path": path} for path in (
        "password-policy.md", "tasks.md", "security/project-status.md")))
    assert all(result["status"].startswith("Wiki saved") for result in server.results)
    name = "gh" + "p_" + "a1B2" * 8
    error = natural(world, "Save it.", {**CREATE, "path": name + ".md"}).results[0]["error"]
    assert "shaped like a credential" in error and name not in error


ALLOWED = """\
Passwords: at least 14 characters, stored in Bitwarden.
Password: ask the owner
Password: min. 14 characters
Password: 14+ characters
Credentials: see 1Password vault
SSH key: ed25519, stored on the laptop
password_hash: bcrypt
`SECRET_KEY`: Django signing key
The API key is rotated quarterly. Tokens expire after 90 days.
API keys: rotate every quarter
Set `OPENAI_API_KEY=` in the `.env` file.
Set OPENAI_API_KEY= in .env and restart
API_TOKEN=
DB_PASSWORD=""
DB_PASSWORD=${DB_PASSWORD}
password: $DB_PASS
token = os.environ["API_TOKEN"]
token: ${{ secrets.GITHUB_TOKEN }}
api_key = get_key("billing")
API_KEY=<your key>
API_KEY=your-api-key-here
API_KEY=changeme # set on the host
**Password:** `<password>`
"password": null,
"client_secret": "***"
USE_TOKEN=true
max_tokens: 4096
token_ttl: 3600s
password_min_length = 14
secret_name: billing-prod
Token: https://vault.example/items/billing
primary_key: user_id
keywords: hiring, onboarding
Key takeaway: pair interviews
Key: value
Secretary: Nino
| Token | Owner |
Clone ssh://git@example.com/team/app or postgres://$USER:${PASS}@db/app
Contact https://example.com/@team
Tokens:
- GitHub
password:
  ask-the-owner
token: short-lived
PasswordAuthentication yes
PasswordAuthentication: yes
password login: enabled
password_hash: argon2id
token = createAccessTokenFromRefreshToken()
Token: https://vault.example/items/a1b2c3d4e5
Connect to ssh://root@server.example/
Search for `-----BEGIN """ + """PRIVATE KEY-----` in the repository
"""


@pytest.mark.parametrize("line", ALLOWED.splitlines())
def test_prose_and_placeholder_settings_are_accepted(line):
    assert wiki_secrets.find(line) is None


def test_credential_documentation_saves_as_one_note(started):
    world, folder, _ = started
    result = natural(world, "Save it.", {**CREATE, "content": ALLOWED}).results[0]
    assert result["status"].startswith("Wiki saved") and (folder / "plan.md").read_text() == ALLOWED


def secrets():
    """Key-shaped values are assembled here so that none is committed."""
    value, word = "".join(("q7", "Zp", "4k", "Lw", "9x", "Tb", "2m")), "sword" + "fish"
    return {
        "github": "gh" + "p_" + "a1B2" * 8,
        "pem": "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END " + "PRIVATE KEY-----",
        "url": f"https://bot:{word}@example.com/x",
        "url-token": f"https://{value}@example.com/x",
        "env": f"API_TOKEN={value}",
        "code": f"Use `api_key={value}` for staging",
        "spaced": f"Access key: {value}",
        "prose": f"Password: the staging one is {value}",
        "default": f"password: ${{DB_PASSWORD:-{value}}}",
        "after-placeholder": f"password: none or {value}",
        "second": f"token=none&password={value}",
        "json": f'{{"password": "{value}"}}',
        "quoted-phrase": f'password = "correct {value} staple"',
        "bold": f"**Password:** {value}",
        "symbols": "password: " + "#".join(("K7", "mP2$vL9", "xw")),
        "weak-name": f"key: {value}",
        "bracketed": f"password: <{value}>",
        "next-line": f"password:\n  {value}",
    }


@pytest.mark.parametrize("line", [
    "DB_PASSWORD={}", "password = {} # staging", "password: {}", '{{"password": "{}"}}', 'password = "correct {} staple"',
    "**Password:** {}", "token=none&password={}",
])
def test_ordinary_words_after_a_credential_name_are_accepted(line):
    line = line.format("sword" + "fish")
    assert wiki_secrets.find(line) is None and wiki_secrets.mask(line) == line


@pytest.mark.parametrize("kind", secrets())
def test_actual_secrets_are_refused_by_line_without_their_value(kind):
    secret = secrets()[kind]
    with pytest.raises(ValueError) as refused:
        wiki_source.refuse_secrets("# Notes\nIntro\n" + secret)
    error = str(refused.value)
    assert f"line {4 if kind == 'next-line' else 3} has a" in error
    assert not any(part in error for part in ("q7Zp", "swordfish", "a1B2", "BEGIN", "staple", "mP2"))


@pytest.mark.parametrize("kind", secrets())
def test_masking_hides_only_the_value_and_keeps_every_line(kind):
    text = f"# Notes\nBefore\n{secrets()[kind]}\nAfter\n"
    masked = wiki_secrets.mask(text, "version")
    assert not any(part in masked for part in ("q7Zp", "2m", "swordfish", "a1B2", "abc", "mP2"))
    assert masked.startswith("# Notes\nBefore\n") and masked.endswith("\nAfter\n")
    assert len(masked.splitlines()) == len(text.splitlines())
    assert wiki_secrets.unmask(masked, text, "version") == text


def test_masking_covers_long_and_truncated_values():
    value = secrets()["env"].partition("=")[2]
    key = "-----BEGIN " + "RSA PRIVATE KEY-----\n" + "Ab1/" * 16 + "\nAb==\n"
    assert wiki_secrets.mask(f"API_KEY={value * 60} tail") == "API_KEY=[masked secret] tail"
    assert wiki_secrets.mask(key + "\nLater text") == "[masked secret]\n" * 3 + "\nLater text"


def test_secret_is_refused_through_the_manager_tool(started):
    world, folder, _ = started
    error = natural(world, "Save it.", {**CREATE, "content": "# Access\n" + secrets()["env"]}).results[0]["error"]
    assert "line 2 has a value assigned to a credential setting" in error and "q7Zp" not in error
    assert not (folder / "plan.md").exists()


@pytest.fixture
def audit(started):
    """A note that was already on disk, with a line the old check refused and a real-looking secret."""
    world, folder, _ = started
    note, secret = folder / "audit.md", secrets()["env"]
    note.write_text(f"# Audit\nIntro\ntoken: short-lived\n## Access {secret}\n{secret}\nLast line\n")
    return world, note, secret


def masked(result, lines=2):
    assert "q7Zp" not in json.dumps(result)
    assert json.dumps(result).count("API_TOKEN=[masked secret ") >= lines


def test_flagged_note_opens_without_its_value(audit):
    world, note, secret = audit
    before = note.read_bytes(), note.stat()
    read = {"operation": "read", "path": note.name}
    server = natural(world, "Open the audit.", read, {**read, "start_line": 5, "end_line": 5},
                     {**read, "section": "Audit"}, {"operation": "history", "path": note.name})
    full, line, section, history = server.results
    data = full["reference_data"]
    assert data["total_lines"] == 6 and "token: short-lived" in data["text"] and "Last line" in data["text"]
    assert "still has them" in full["masked"]
    masked(full, 3)
    assert line["reference_data"]["text"].startswith("API_TOKEN=[masked secret ")
    masked(section)
    assert history["current_version"] == full["version"]

    assert (note.read_bytes(), note.stat().st_mtime_ns) == (before[0], before[1].st_mtime_ns)

    send(world, "/wiki read audit.md")
    assert secret in message(world)
    owner = natural(world, "Show me the audit.", {**read, "display": "owner"}).results[0]
    assert owner["status"] == "Displayed in owner chat" and "q7Zp" not in json.dumps(owner)
    assert any(secret in row["content"] for row in world[1].state.db.all("SELECT content FROM wiki_chat"))


def test_flagged_note_is_in_search_and_index_but_its_value_cannot_be_probed(audit, monkeypatch):
    world, note, secret = audit
    note.write_text(f"Summary: hardening {secret}\n")
    clock = time.monotonic()
    monkeypatch.setattr(wiki_index.time, "monotonic", lambda: clock)  # No scan deadline on a loaded host.
    search = {"operation": "search", "query": "hardening"}
    found, probed, shaped = natural(world, "Find it.", search, {**search, "query": "q7Zp"},
                                    {**search, "query": secret}).results
    assert [entry["path"] for entry in found["reference_data"]["matches"]] == ["audit.md"]
    assert found["reference_data"]["matches"][0]["description"] == "hardening API_TOKEN=[masked secret]"
    assert probed["reference_data"]["matches"] == shaped["reference_data"]["matches"] == []
    with wiki_source.seed_directory(note.parent.parent, "Wiki") as seed:
        entries, limited, _ = wiki_index.scan(seed)
    index = wiki_index.context(entries, limited)
    assert "audit.md" in json.dumps(index) and "q7Zp" not in json.dumps(index) + wiki_index.rendered(entries, limited)
    send(world, f"/wiki search {secret}")
    assert "audit.md" in message(world)


def test_flagged_note_can_be_edited_archived_and_restored(audit):
    world, note, secret = audit
    original = note.read_text()
    change = {"path": note.name, "version": "CURRENT"}
    first = natural(world, "Open it.", {"operation": "read", "path": note.name}).results[0]
    results = natural(world, "Edit it.", {"operation": "read", "path": note.name},
                      {**change, "operation": "append", "content": "PasswordAuthentication: yes\n"},
                      {**change, "operation": "insert", "anchor": "Intro", "content": "\nInserted"},
                      {**change, "operation": "archive"},
                      {**change, "operation": "restore", "target": first["version"]}).results
    assert not any("error" in result for result in results)
    assert note.read_text() == original
    refused = natural(world, "Add it.", {"operation": "read", "path": note.name},
                      {**change, "operation": "append", "content": "Fine\n" + secret}).results[1]["error"]
    assert "line 2 has a value assigned" in refused and "q7Zp" not in refused
    assert note.read_text() == original


def test_update_from_a_masked_read_keeps_the_original_value(audit):
    world, note, secret = audit
    original = note.read_text()
    read = {"operation": "read", "path": note.name}
    first = natural(world, "Open it.", read).results[0]
    text = first["reference_data"]["text"] + "\n"
    update = {"operation": "update", "path": note.name, "version": first["version"]}
    marker = wiki_secrets.MARKER.search(text)[0]
    new = secrets()["github"]
    stale, bare, added = natural(world, "Tidy it.", {**update, "content": text.replace(marker, "[masked secret 1]")},
                                 {**update, "content": f"Notes\n{marker}\n"},
                                 {**update, "content": text + new}).results
    assert "Read the note again" in stale["error"] and "would reveal it" in bare["error"]
    assert "line 7 has a value shaped like" in added["error"]
    assert not any(value in json.dumps([stale, bare, added]) for value in ("q7Zp", new))
    assert note.read_text() == original

    saved = natural(world, "Tidy it.", {**update, "content": text.replace("Intro", "Better intro")}).results[0]
    assert saved["status"].startswith("Wiki saved")
    assert note.read_text() == original.replace("Intro", "Better intro")
    # Removing the lines, or updating with the literal text as the owner, stays possible.
    send(world, f"/wiki update audit.md {saved['version']}\n{original}")
    assert note.read_text() == original
    send(world, f"/wiki update audit.md {version(world, 'audit.md')}\nClean")
    assert note.read_text() == "Clean"


def test_insert_cannot_move_a_masked_value_away_from_its_name(audit):
    world, note, secret = audit
    note.write_text(secret + "\n")
    read = {"operation": "read", "path": note.name}
    insert = {"operation": "insert", "path": note.name, "version": "CURRENT"}
    error = natural(world, "Edit it.", read, {**insert, "anchor": "API_TOKEN=", "content": "\nmoved\n"}).results[1]["error"]
    assert "would reveal it" in error and note.read_text() == secret + "\n"
    line = natural(world, "Open it.", read).results[0]["reference_data"]["text"]
    natural(world, "Edit it.", read, {**insert, "anchor": line, "content": "\nBelow"})
    assert note.read_text() == secret + "\nBelow\n"


def test_flagged_legacy_note_is_migrated(tmp_path):
    secret = secrets()["env"]

    def legacy(_settings, _project, project_path):
        (project_path / "linko-files").mkdir()
        (project_path / "linko-files" / "old.md").write_text(secret)

    for world in environment(tmp_path, configured=True, server=WikiServer, before_start=legacy):
        client, app, settings, *_, folder = world
        sign_in(client, app, settings)
        send(world, "/wiki read old.md")
        assert secret in message(world) and (folder / "old.md").read_text() == secret


def test_shared_redaction_stays_strict():
    assert ASSIGNMENT.search("password=changeme") and ASSIGNMENT.search("token: ask")


def test_credential_scan_stays_fast_on_a_full_size_note():
    started_at = time.monotonic()
    for text in ("a" * 48_000, "key-" * 12_000, "token: " * 6_800, "key=\n" * 9_600, "`" * 48_000,
                 "token:a1b2c3d4" * 3_400, "://a:" * 9_600, ("-----BEGIN " + "PRIVATE KEY-----") * 1_700):
        wiki_secrets.mask(text)
    assert time.monotonic() - started_at < 5
