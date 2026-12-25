"""Known pitfalls housekeeping in code (ai_manager/lessons.py) and the About section the manager sees."""
import datetime
import subprocess

import pytest

from ai_manager import lessons

TODAY = datetime.date(2026, 12, 2)


def lesson(title, stamp, extra=""):
    return (f"### {title} ({stamp})\nWhen: you do the thing {extra}.\n"
            f"Symptom: `tests/test_{title.split()[0].lower()}.py::test_it_{title.split()[0].lower()}` fails.\nDo: fix it.\n")


def document(*entries, about="## About this project\nA small project.\n\n"):
    return about + "## Known pitfalls\n\n" + "\n".join(entries) + "\n## Other\ntext\n"


@pytest.mark.smoke
def test_untouched_document_is_a_fixed_point_and_headings_are_normalised():
    source = document(lesson("Alpha one", "last helped 2026-11-30"), lesson("Beta two", "2026-11-01, task abc123"))
    new, archive, changes = lessons.maintain(source, "", (), TODAY)
    assert changes == {"helped": [], "archived": []} and archive == ""
    assert "### Beta two (last helped 2026-11-01)" in new and "task abc123" not in new
    assert "## Other\ntext" in new and new.startswith("## About this project\nA small project.")
    assert lessons.maintain(new, "", (), TODAY)[0] == new


@pytest.mark.smoke
def test_lesson_not_helped_for_90_days_moves_to_the_archive_and_is_never_deleted():
    old = lesson("Alpha one", "last helped 2026-09-02")  # 91 days
    edge = lesson("Beta two", "last helped 2026-09-03")  # 90 days: stays
    new, archive, changes = lessons.maintain(document(old, edge), "", (), TODAY)
    assert changes["archived"] == ["Alpha one"]
    assert "Alpha one" not in new and "Beta two" in new
    assert archive.startswith("# Archived lessons")
    assert "### Alpha one (last helped 2026-09-02; archived 2026-12-02)" in archive
    assert "Symptom: `tests/test_alpha.py::test_it_alpha` fails." in archive  # the whole lesson, not a stub
    again, archive2, _ = lessons.maintain(new, archive, (), TODAY)
    assert again == new and archive2 == archive


@pytest.mark.smoke
def test_over_the_limit_the_lesson_that_helped_longest_ago_goes_first():
    entries = [lesson(f"Title{n} item", f"last helped 2026-11-{10 + n:02d}") for n in range(15)]
    new, archive, changes = lessons.maintain(document(*entries), "", (), TODAY)
    assert changes["archived"] == ["Title0 item", "Title1 item", "Title2 item"]
    assert len(lessons.lessons_of(new)) == lessons.MAX_LESSONS and "Title3 item" in new and "Title0 item" in archive
    filler = "x" * 400
    heavy = [lesson(f"Heavy{n} item", f"last helped 2026-11-{10 + n:02d}", filler * 3) for n in range(9)]
    new, _, changes = lessons.maintain(document(*heavy), "", (), TODAY)
    section = new[new.index("## Known pitfalls"):new.index("## Other")]
    assert lessons.tokens(section) <= lessons.MAX_TOKENS + 10 and changes["archived"][0] == "Heavy0 item"


@pytest.mark.smoke
def test_failure_text_and_report_refresh_the_date_without_archiving():
    source = document(lesson("Alpha one", "last helped 2026-09-02"), lesson("Beta two", "last helped 2026-09-02"),
                      lesson("Gamma three", "last helped 2026-09-02"))
    failure = "smoke: tests/test_alpha.py::test_it_alpha - assert 1 == 2"
    assert lessons.helped(source, failure, "I applied the lesson Gamma three first.") == ["Alpha one", "Gamma three"]
    assert lessons.helped(source, "smoke: tests/test_zzz.py::test_other", "no lesson used") == []
    new, archive, changes = lessons.maintain(source, "", lessons.helped(source, failure, "Gamma three"), TODAY)
    assert changes == {"helped": ["Alpha one", "Gamma three"], "archived": ["Beta two"]}
    assert "### Alpha one (last helped 2026-12-02)" in new and "### Gamma three (last helped 2026-12-02)" in new
    assert "Beta two" not in new and "### Beta two" in archive


def test_maintain_root_writes_files_only_when_something_changed(tmp_path):
    assert lessons.maintain_root(tmp_path) is None  # no AGENTS.md
    (tmp_path / "AGENTS.md").write_text(document(lesson("Alpha one", "last helped 2026-09-02")))
    changes = lessons.maintain_root(tmp_path, today=TODAY)
    assert changes["archived"] == ["Alpha one"]
    assert "Alpha one" in (tmp_path / "AGENTS-archive.md").read_text()
    assert lessons.maintain_root(tmp_path, today=TODAY) is None


def test_about_is_at_most_five_short_lines(tmp_path):
    assert lessons.about(tmp_path) == ""
    (tmp_path / "AGENTS.md").write_text("## Known pitfalls\n")
    assert lessons.about(tmp_path) == ""
    (tmp_path / "AGENTS.md").write_text("## About this project\n" + "\n".join("w" * 900 for _ in range(9)) + "\n\n## Next\nx\n")
    out = lessons.about(tmp_path).splitlines()
    assert len(out) == 5 and all(len(line) == lessons.ABOUT_LINE_CHARS for line in out)


def test_about_over_the_limit_moves_verbatim_to_the_archive_once():
    kept = [f"Line {n}." for n in range(1, 6)]
    extra = "- Sixth, `kept` as is.\n\n  indented " + "w" * 300
    pitfalls = "## Known pitfalls\n\n" + lesson("Alpha one", "last helped 2026-11-30")
    rest = "## Other\n\n\ntext  \n"
    source = "# Title\n\n## About this project\n" + "\n".join(kept) + "\n" + extra + "\n\n" + pitfalls + "\n" + rest
    new, archive, changes = lessons.maintain(source, "", (), TODAY)
    assert changes == {"helped": [], "archived": [], "about": 2}
    assert new == "# Title\n\n## About this project\n" + "\n".join(kept) + "\n\n" + pitfalls + "\n" + rest
    assert archive == lessons.ARCHIVE_HEAD + f"\n### About overflow (archived 2026-12-02)\n{extra}\n"
    assert lessons.maintain(new, archive, (), TODAY) == (new, archive, {"helped": [], "archived": []})


def test_about_is_trimmed_in_a_repo_without_pitfalls(tmp_path):
    head = "## About this project\n" + "".join(f"Line {n}.\n" for n in range(1, 6))
    (tmp_path / "AGENTS.md").write_text(head + "Line 6.\n\n## Other\nkeep\n")
    (tmp_path / "AGENTS-archive.md").write_text("# Mine\n\nold text\n")
    assert lessons.maintain_root(tmp_path, today=TODAY) == {"helped": [], "archived": [], "about": 1}
    assert (tmp_path / "AGENTS.md").read_text() == head + "\n## Other\nkeep\n"
    assert (tmp_path / "AGENTS-archive.md").read_text() == (
        "# Mine\n\nold text\n\n### About overflow (archived 2026-12-02)\nLine 6.\n")
    assert lessons.maintain_root(tmp_path, today=TODAY) is None
    (tmp_path / "AGENTS.md").write_text(head)  # exactly at the limit, About last in the file
    assert lessons.maintain_root(tmp_path, today=TODAY) is None


def test_this_repos_own_lessons_fit_the_limit_and_about_is_five_lines():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    source = (root / "AGENTS.md").read_text()
    assert source.startswith("## About this project")
    start, end = lessons.section(source, lessons.ABOUT_TITLE)  # the file itself: about() already truncates
    lines = [line for line in source[start:end].splitlines() if line.strip()]
    assert 0 < len(lines) <= lessons.ABOUT_LINES and all(len(line) <= lessons.ABOUT_LINE_CHARS for line in lines)
    found = lessons.lessons_of(source)
    assert 0 < len(found) <= lessons.MAX_LESSONS and all(item.date for item in found)
    assert lessons.maintain(source, "", (), datetime.date.today())[2]["archived"] in ([], [item.title for item in found if
        (datetime.date.today() - datetime.date.fromisoformat(item.date)).days > lessons.DAYS])
    assert (root / "AGENTS-archive.md").read_text().startswith("# Archived lessons")
    assert all(len(item.body.splitlines()) <= 3 for item in found)


@pytest.mark.asyncio
async def test_core_commits_the_refresh_and_archive_after_a_passing_job(tmp_path):
    from ai_manager.core import Core
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                    check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    (repo / "AGENTS.md").write_text(document(lesson("Alpha one", "last helped 2026-01-01"), lesson("Beta two", "last helped 2026-01-02")))
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    events = []
    fake = type("Fake", (), {"event": lambda self, task, eid, kind, payload: events.append((kind, payload))})()
    task = {"id": "t" * 32, "workspace_base": "x", "history": [{"ok": False, "failures": ["smoke: tests/test_alpha.py::test_it_alpha"], "output": ""}]}
    Core.keep_lessons(fake, task, "e", repo, "done")
    assert events and events[0][0] == "task.lessons" and events[0][1]["archived"] == ["Beta two"]
    assert events[0][1]["helped"] == ["Alpha one"]
    assert git("status", "--porcelain").strip() == ""
    assert "Lessons: refresh" in git("log", "-1", "--format=%s")
    assert "Beta two" in (repo / "AGENTS-archive.md").read_text() and "Beta two" not in (repo / "AGENTS.md").read_text()
