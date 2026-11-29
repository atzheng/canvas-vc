"""Relative dates end to end over FakeCanvas: no-op push, fetch preservation, term rollover."""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from canvas_sync import gitops
from canvas_sync.commands.clone import clone_course
from canvas_sync.commands.fetch import run_fetch
from canvas_sync.commands.push import PushResult, run_push
from canvas_sync.config import load_config
from tests.fake_canvas.assignments import add_assignment
from tests.fake_canvas.core import FakeCanvas
from tests.fake_canvas.discussion_topics import add_announcement
from tests.fake_canvas.modules import add_module
from tests.fake_canvas.pages import add_page

URL = "https://canvas.test"
_IDENT = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}
HW = "assignments/homework-1.md"
DATED = ("assignments/homework-1.md", "pages/syllabus.md", "announcements/hello.md", "modules.yaml")


def git(root: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=check,
        env={**os.environ, **_IDENT},
    )
    return proc.stdout


def commit(root: Path, msg: str = "edit") -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)


def edit(root: Path, path: str, old: str, new: str) -> None:
    p = root / path
    text = p.read_text(encoding="utf-8")
    assert old in text, (path, old)
    p.write_text(text.replace(old, new, 1), encoding="utf-8")


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def fake() -> FakeCanvas:
    f = FakeCanvas()
    # Mon 2026-09-21 23:59 PDT
    add_assignment(f, "Homework 1", description="<p>One</p>", due_at="2026-09-22T06:59:00Z")
    add_page(f, "Syllabus", "<p>Welcome.</p>", front_page=True, publish_at="2026-09-21T15:00:00Z")
    add_announcement(
        f, "Hello", "<p>Hi.</p>", published=False, delayed_post_at="2026-09-15T16:00:00Z"
    )
    add_module(f, "Week 1", unlock_at="2026-09-14T16:00:00Z")
    return f


@pytest.fixture
def repo(fake: FakeCanvas, tmp_path: Path) -> Path:
    root = tmp_path / "course"
    clone_course(fake.client("read"), URL, 101, root, "America/Vancouver")
    return root


def push(fake: FakeCanvas, root: Path, **kw: Any) -> tuple[PushResult, str]:
    buf = io.StringIO()
    con = Console(file=buf, width=200, force_terminal=False)
    result = run_push(root, fake.client("write"), load_config(root), console=con, yes=True, **kw)
    return result, buf.getvalue()


def fetch(fake: FakeCanvas, root: Path) -> str | None:
    return run_fetch(root, fake.client("read"), load_config(root)).commit


def writes(fake: FakeCanvas) -> list[str]:
    return [f"{r.method} {r.path}" for r in fake.log if r.method != "GET"]


def to_relative(root: Path, term_start: str) -> None:
    """Rewrite every date in the tree as a relative date (term week 1 = week of 2026-09-14)."""
    edit(
        root,
        "course.yaml",
        "timezone: America/Vancouver\n",
        f"timezone: America/Vancouver\nterm_start: {term_start}\n",
    )
    text = (root / HW).read_text()
    due = next(ln for ln in text.splitlines() if ln.startswith("due:"))
    edit(root, HW, due, "due: week 2 mon 23:59")
    page = (root / "pages/syllabus.md").read_text()
    pub = next(ln for ln in page.splitlines() if ln.startswith("publish_at:"))
    edit(root, "pages/syllabus.md", pub, "publish_at: week 2 mon 08:00")
    ann = (root / "announcements/hello.md").read_text()
    post = next(ln for ln in ann.splitlines() if ln.startswith("post_at:"))
    edit(root, "announcements/hello.md", post, "post_at: week 1 tue 09:00")
    mods = (root / "modules.yaml").read_text()
    unl = next(ln for ln in mods.splitlines() if "unlock:" in ln)
    edit(root, "modules.yaml", unl.strip(), "unlock: week 1 mon 09:00")
    commit(root, "relative dates")


def canvas_dates(fake: FakeCanvas) -> dict[str, Any]:
    a = next(iter(fake.state("assignments")["assignments"].values()))
    p = next(iter(fake.state("pages")["pages"].values()))
    t = next(iter(fake.state("discussion_topics")["topics"].values()))
    m = next(iter(fake.state("modules")["modules"].values()))
    return {
        "due": a["due_at"],
        "publish": p["publish_at"],
        "post": t["delayed_post_at"],
        "unlock": m["unlock_at"],
    }


def no_diff(root: Path) -> None:
    assert git(root, "diff", "canvas/main", "HEAD", "--", *DATED, "course.yaml") == ""


def test_relative_equal_to_canvas_is_no_operation_and_fetch_keeps_it(
    fake: FakeCanvas, repo: Path
) -> None:
    to_relative(repo, "2026-09-14")
    fake.log.clear()
    result, out = push(fake, repo)
    assert result.ops_total == 0 and "Nothing to push" in out
    assert writes(fake) == []

    # fetch keeps the relative text HEAD has, and a second fetch changes nothing
    assert fetch(fake, repo) is not None
    assert fetch(fake, repo) is None
    git(repo, "merge", "-q", "canvas/main")  # nothing to merge in the work tree: same text
    no_diff(repo)
    text = git(repo, "show", f"canvas/main:{HW}")
    assert "due: week 2 mon 23:59" in text
    assert "publish_at: week 2 mon 08:00" in git(repo, "show", "canvas/main:pages/syllabus.md")
    assert "post_at: week 1 tue 09:00" in git(repo, "show", "canvas/main:announcements/hello.md")
    assert "unlock: week 1 mon 09:00" in git(repo, "show", "canvas/main:modules.yaml")


def test_canvas_change_replaces_relative_text_with_absolute(fake: FakeCanvas, repo: Path) -> None:
    to_relative(repo, "2026-09-14")
    assert fetch(fake, repo) is not None
    git(repo, "merge", "-q", "canvas/main")
    next(iter(fake.state("assignments")["assignments"].values()))["due_at"] = "2026-09-26T06:59:00Z"
    assert fetch(fake, repo) is not None
    new = git(repo, "show", f"canvas/main:{HW}")
    assert "due: 2026-09-25 23:59" in new and "week 2 mon" not in new
    # fields that did not change keep their relative text
    assert "publish_at: week 2 mon 08:00" in git(repo, "show", "canvas/main:pages/syllabus.md")


def test_head_absolute_wins_over_previous_relative(fake: FakeCanvas, repo: Path) -> None:
    to_relative(repo, "2026-09-14")
    assert fetch(fake, repo) is not None
    git(repo, "merge", "-q", "canvas/main")
    edit(repo, HW, "due: week 2 mon 23:59", "due: 2026-09-21 23:59")
    commit(repo, "absolute again")
    assert fetch(fake, repo) is not None
    assert "due: 2026-09-21 23:59" in git(repo, "show", f"canvas/main:{HW}")


def test_rolling_term_start_forward_a_year_moves_every_date(fake: FakeCanvas, repo: Path) -> None:
    to_relative(repo, "2026-09-14")
    assert fetch(fake, repo) is not None
    git(repo, "merge", "-q", "canvas/main")
    before = canvas_dates(fake)

    edit(repo, "course.yaml", "term_start: 2026-09-14", "term_start: 2027-09-13")  # +52 weeks
    commit(repo, "roll the term")
    result, out = push(fake, repo)
    assert result.ok and result.fast_forwarded, out
    after = canvas_dates(fake)
    assert after == {
        "due": "2027-09-21T06:59:00Z",
        "publish": "2027-09-20T15:00:00Z",
        "post": "2027-09-14T16:00:00Z",
        "unlock": "2027-09-13T16:00:00Z",
    }, (before, after)

    # the post-push fetch left canvas/main with the relative text: no diff, nothing to push
    no_diff(repo)
    assert "due: week 2 mon 23:59" in (repo / HW).read_text()
    assert "term_start: 2027-09-13" in git(repo, "show", "canvas/main:course.yaml")
    fake.log.clear()
    again, _ = push(fake, repo)
    assert again.ops_total == 0 and writes(fake) == []
    assert fetch(fake, repo) is None


def test_push_of_new_relative_dates_leaves_relative_text_in_canvas_main(
    fake: FakeCanvas, repo: Path
) -> None:
    to_relative(repo, "2026-09-14")
    edit(repo, HW, "due: week 2 mon 23:59", "due: week 3 fri 23:59")
    commit(repo, "move due")
    result, out = push(fake, repo)
    assert result.ok, out
    assert canvas_dates(fake)["due"] == "2026-10-03T06:59:00Z"
    no_diff(repo)
    assert "due: week 3 fri 23:59" in git(repo, "show", f"canvas/main:{HW}")
    assert gitops.is_clean(repo)


def test_relative_date_without_term_start_fails_validation(fake: FakeCanvas, repo: Path) -> None:
    due = next(ln for ln in (repo / HW).read_text().splitlines() if ln.startswith("due:"))
    edit(repo, HW, due, "due: week 2 mon")
    commit(repo)
    from canvas_sync.commands.validate import validate_tree

    issues = validate_tree(repo)
    assert any(
        "needs term_start" in str(i) and "assignments/homework-1.md" in str(i) for i in issues
    ), issues


def test_roll_commit_fetch_merge_keeps_the_roll_then_push_moves_dates(
    fake: FakeCanvas, repo: Path
) -> None:
    to_relative(repo, "2026-09-14")
    result, _ = push(fake, repo)  # nothing to push; canvas/main is still absolute
    assert result.ops_total == 0
    # give canvas/main the term by making one real change
    edit(repo, HW, "due: week 2 mon 23:59", "due: week 3 fri 23:59")
    commit(repo, "move due")
    assert push(fake, repo)[0].ok
    no_diff(repo)
    old_main_course = git(repo, "show", "canvas/main:course.yaml")
    assert "term_start: 2026-09-14" in old_main_course

    edit(repo, "course.yaml", "term_start: 2026-09-14", "term_start: 2027-09-13")
    commit(repo, "roll the term")
    before = canvas_dates(fake)
    assert fetch(fake, repo) is None  # a plain fetch changes nothing: Canvas is unchanged
    assert git(repo, "show", "canvas/main:course.yaml") == old_main_course
    diff = git(repo, "diff", "canvas/main", "HEAD", "--", "course.yaml")
    assert "+term_start: 2027-09-13" in diff  # the roll shows as a diff against canvas/main
    git(repo, "merge", "-q", "canvas/main")  # nothing to merge, clean
    assert "term_start: 2027-09-13" in (repo / "course.yaml").read_text()
    assert "due: week 3 fri 23:59" in (repo / HW).read_text()
    assert canvas_dates(fake) == before

    result, out = push(fake, repo)
    assert result.ok and result.fast_forwarded, out
    assert canvas_dates(fake)["due"] == "2027-10-02T06:59:00Z"  # week 3 fri of the new term
    assert "term_start: 2027-09-13" in git(repo, "show", "canvas/main:course.yaml")
    assert "due: week 3 fri 23:59" in git(repo, "show", f"canvas/main:{HW}")
    no_diff(repo)
    assert git(repo, "diff", "canvas/main", "--", "course.yaml") == ""
    assert fetch(fake, repo) is None


def test_roll_with_a_remote_edit_merges_cleanly(fake: FakeCanvas, repo: Path) -> None:
    to_relative(repo, "2026-09-14")
    edit(repo, HW, "due: week 2 mon 23:59", "due: week 3 fri 23:59")
    commit(repo, "move due")
    assert push(fake, repo)[0].ok
    edit(repo, "course.yaml", "term_start: 2026-09-14", "term_start: 2027-09-13")
    commit(repo, "roll the term")
    # someone changes the page title on Canvas
    page = next(iter(fake.state("pages")["pages"].values()))
    page["title"] = "Syllabus (edited)"
    assert fetch(fake, repo) is not None
    assert git(repo, "merge", "-q", "canvas/main", check=False) == ""
    assert gitops.unmerged_paths(repo) == []
    assert "term_start: 2027-09-13" in (repo / "course.yaml").read_text()
    assert "due: week 3 fri 23:59" in (repo / HW).read_text()
