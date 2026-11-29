"""git-remote-canvas (bead ac3): protocol tests in process, and real ``git fetch canvas`` /
``git push canvas main`` against FakeCanvas served over a loopback HTTP server."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from canvas_sync import gitops
from canvas_sync.commands.clone import clone_course
from canvas_sync.config import CourseConfig
from canvas_sync.remote.http import CanvasClient
from canvas_sync.remote_helper import TRACKING_FETCH_REFSPEC, Helper
from tests.fake_canvas.assignments import add_assignment, add_assignment_group
from tests.fake_canvas.core import FakeCanvas
from tests.fake_canvas.discussion_topics import add_announcement
from tests.fake_canvas.pages import add_page

TZ = "America/Vancouver"


# ---- a loopback HTTP face for FakeCanvas (so a real subprocess can reach it) -----------


def _serve(fake: FakeCanvas) -> tuple[HTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def _do(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            request = httpx.Request(
                self.command,
                fake.base_url + self.path,
                headers={k: v for k, v in self.headers.items() if k.lower() != "host"},
                content=body,
            )
            resp = fake.handle_request(request)
            resp.read()
            self.send_response(resp.status_code)
            for k, v in resp.headers.items():
                if k.lower() not in ("content-length", "transfer-encoding", "content-encoding"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp.content)))
            self.end_headers()
            self.wfile.write(resp.content)

        do_GET = do_POST = do_PUT = do_DELETE = _do

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}"
    fake.base_url = url
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, url


@pytest.fixture
def fake() -> FakeCanvas:
    f = FakeCanvas()
    ag = add_assignment_group(f, "Homework")
    hw = add_assignment(
        f,
        "Homework 1",
        description="<p>One</p>",
        points_possible=10,
        assignment_group_id=ag["id"],
        submission_types=["online_upload"],
        has_submitted_submissions=True,
    )
    f.seed_submissions(
        hw["id"],
        [
            {
                "user_id": 7001,
                "workflow_state": "submitted",
                "submitted_at": "2026-09-21T10:00:00Z",
                "score": 8,
                "grade": "8",
                "attempt": 1,
                "submission_type": "online_upload",
            }
        ],
    )
    add_page(f, "Notes", "<p>Plain notes.</p>")
    add_announcement(f, "Hello", "<p>First day.</p>", published=False)
    return f


@pytest.fixture
def server(fake: FakeCanvas) -> Iterator[str]:
    srv, url = _serve(fake)
    yield url
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def repo(fake: FakeCanvas, server: str, tmp_path: Path) -> Path:
    root = tmp_path / "course"
    clone_course(fake.client("read"), server, 101, root, TZ)
    git(root, "remote", "add", "canvas", "canvas::")
    git(root, "config", "remote.canvas.fetch", TRACKING_FETCH_REFSPEC)
    return root


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Environment for real git: the helper from this venv on PATH, a token set."""
    helper = shutil.which("git-remote-canvas", path=str(Path(sys.executable).parent))
    assert helper, "git-remote-canvas is not installed (uv sync)"
    monkeypatch.setenv("PATH", f"{Path(helper).parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CANVAS_TOKEN", "test-token")
    return dict(os.environ)


def git(root: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env or dict(os.environ),
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args}: {proc.stderr}")
    return proc.stdout


def run_git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )


def commit_edit(root: Path, path: str, old: str, new: str) -> None:
    p = root / path
    p.write_text(p.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")
    git(root, "commit", "-aqm", "edit")


def writes(fake: FakeCanvas) -> list[str]:
    return [f"{r.method} {r.path}" for r in fake.log if r.method != "GET"]


# ---- end to end with real git -----------------------------------------------------------


def test_git_fetch_matches_canvas_fetch(
    fake: FakeCanvas, repo: Path, env: dict[str, str], tmp_path: Path
) -> None:
    add_page(fake, "Late", "<p>Added in the UI.</p>")
    twin = tmp_path / "twin"
    shutil.copytree(repo, twin)
    from canvas_sync.commands.fetch import run_fetch
    from canvas_sync.config import load_config

    r = run_git(repo, "fetch", "canvas")
    assert r.returncode == 0, r.stderr
    run_fetch(twin, fake.client("read"), load_config(twin))
    mine = gitops.ref_commit(repo, "refs/remotes/canvas/main")
    theirs = gitops.ref_commit(twin, "refs/remotes/canvas/main")
    assert gitops.tree_of(repo, mine or "") == gitops.tree_of(twin, theirs or "")
    assert "pages/late.md" in git(repo, "ls-tree", "-r", "--name-only", "canvas/main")
    # the chain: new snapshot's parent is the previous canvas/main
    assert git(repo, "rev-list", "--count", "canvas/main").strip() == "2"
    assert writes(fake) == []
    # nothing changed: no new commit
    assert run_git(repo, "fetch", "canvas").returncode == 0
    assert git(repo, "rev-list", "--count", "canvas/main").strip() == "2"


def test_git_push_applies_and_keeps_canvas_main(
    fake: FakeCanvas, repo: Path, env: dict[str, str]
) -> None:
    snap = fake.snapshot_submissions()
    commit_edit(repo, "pages/notes.md", "Plain notes.", "Edited notes.")
    r = run_git(repo, "push", "canvas", "main")
    assert r.returncode == 0, r.stderr
    assert any("notes" in w for w in writes(fake)), writes(fake)
    assert git(repo, "log", "-1", "--format=%s", "canvas/main").startswith("canvas push:")
    # canvas/main is the snapshot Canvas stored, an ancestor of main, and the tree is clean
    assert gitops.is_ancestor(repo, "refs/remotes/canvas/main", "HEAD")
    assert gitops.is_clean(repo)
    fake.log.clear()
    assert run_git(repo, "push", "canvas", "main").returncode == 0
    assert writes(fake) == []
    fake.assert_submissions_intact(snap)


def test_refused_push_exits_nonzero_and_changes_nothing(
    fake: FakeCanvas, repo: Path, env: dict[str, str]
) -> None:
    snap = fake.snapshot_submissions()
    git(repo, "rm", "-q", "assignments/homework-1.md")  # has submissions: hard block
    git(repo, "commit", "-qm", "drop hw1")
    head, main = gitops.head_commit(repo), gitops.ref_commit(repo)
    fake.log.clear()
    r = run_git(repo, "push", "canvas", "main")
    assert r.returncode != 0
    assert "submissions" in r.stderr
    assert writes(fake) == []
    assert gitops.head_commit(repo) == head and gitops.ref_commit(repo) == main
    fake.assert_submissions_intact(snap)


def test_confirm_flag_via_push_option(fake: FakeCanvas, repo: Path, env: dict[str, str]) -> None:
    commit_edit(repo, "assignments/homework-1.md", "points: 10", "points: 20")
    fake.log.clear()
    r = run_git(repo, "push", "canvas", "main")
    assert r.returncode != 0
    assert "--confirm-grading-change" in r.stderr
    assert "git push -o confirm-grading-change canvas main" in r.stderr  # the hint
    assert writes(fake) == []
    # an unrelated flag does not help
    r = run_git(repo, "push", "-o", "confirm-notify", "canvas", "main")
    assert r.returncode != 0 and writes(fake) == []
    r = run_git(repo, "push", "-o", "confirm-grading-change", "canvas", "main")
    assert r.returncode == 0, r.stderr
    assert any(w.startswith("PUT") and "assignments" in w for w in writes(fake))


def test_scoped_confirm_option(fake: FakeCanvas, repo: Path, env: dict[str, str]) -> None:
    commit_edit(repo, "assignments/homework-1.md", "points: 10", "points: 20")
    r = run_git(
        repo, "push", "-o", "confirm-grading-change assignments/homework-1.md", "canvas", "main"
    )
    assert r.returncode == 0, r.stderr


def test_unknown_push_option_refused(fake: FakeCanvas, repo: Path, env: dict[str, str]) -> None:
    commit_edit(repo, "pages/notes.md", "Plain notes.", "Edited.")
    fake.log.clear()
    r = run_git(repo, "push", "-o", "bogus", "canvas", "main")
    assert r.returncode != 0 and writes(fake) == []


def test_dry_run_applies_nothing(fake: FakeCanvas, repo: Path, env: dict[str, str]) -> None:
    commit_edit(repo, "pages/notes.md", "Plain notes.", "Edited.")
    head, main = gitops.head_commit(repo), gitops.ref_commit(repo)
    fake.log.clear()
    r = run_git(repo, "push", "--dry-run", "canvas", "main")
    assert r.returncode == 0, r.stderr
    assert "pages/notes.md" in r.stderr and "Dry run" in r.stderr
    assert writes(fake) == []
    assert gitops.head_commit(repo) == head and gitops.ref_commit(repo) == main


def test_other_refs_and_branches_refused(fake: FakeCanvas, repo: Path, env: dict[str, str]) -> None:
    git(repo, "branch", "other")
    fake.log.clear()
    r = run_git(repo, "push", "canvas", "other")
    assert r.returncode != 0 and "refs/heads/main" in r.stderr
    r = run_git(repo, "push", "canvas", "main:refs/heads/other")
    assert r.returncode != 0 and "refs/heads/main" in r.stderr
    r = run_git(repo, "push", "canvas", ":main")  # delete
    assert r.returncode != 0
    # a local branch that is not HEAD cannot be pushed in HEAD's place
    git(repo, "branch", "side", "HEAD~0")
    commit_edit(repo, "pages/notes.md", "Plain notes.", "Edited.")
    r = run_git(repo, "push", "canvas", "side:main")
    assert r.returncode != 0
    assert writes(fake) == []


def test_non_fast_forward_refused(fake: FakeCanvas, repo: Path, env: dict[str, str]) -> None:
    add_page(fake, "Late", "<p>UI edit.</p>")
    assert run_git(repo, "fetch", "canvas").returncode == 0
    commit_edit(repo, "pages/notes.md", "Plain notes.", "Edited.")
    fake.log.clear()
    r = run_git(repo, "push", "canvas", "main")
    assert r.returncode != 0 and writes(fake) == []


def test_unsafe_fetch_refspec_refused(fake: FakeCanvas, repo: Path, env: dict[str, str]) -> None:
    git(repo, "config", "remote.canvas.fetch", "+refs/heads/*:refs/remotes/canvas/*")
    commit_edit(repo, "pages/notes.md", "Plain notes.", "Edited.")
    fake.log.clear()
    r = run_git(repo, "push", "canvas", "main")
    assert r.returncode != 0 and "git config remote.canvas.fetch" in r.stderr
    assert writes(fake) == []
    assert run_git(repo, "fetch", "canvas").returncode != 0


# ---- protocol, in process ---------------------------------------------------------------


def drive(
    root: Path, fake: FakeCanvas, script: str
) -> tuple[int, list[str], str, list[tuple[str, str]]]:
    modes: list[tuple[str, str]] = []

    def factory(config: CourseConfig, mode: str) -> CanvasClient:
        modes.append((config.canvas_url.__str__(), mode))
        return fake.client("read" if mode == "read" else "write")

    out, err = io.StringIO(), io.StringIO()
    code = Helper(io.StringIO(script), out, err, root=root, client_factory=factory).run()
    return code, out.getvalue().split("\n"), err.getvalue(), modes


@pytest.fixture
def local(fake: FakeCanvas, tmp_path: Path) -> Path:
    root = tmp_path / "c"
    clone_course(fake.client("read"), "https://canvas.test", 101, root, TZ)
    git(root, "config", "remote.canvas.fetch", TRACKING_FETCH_REFSPEC)
    return root


def test_protocol_capabilities_and_list(fake: FakeCanvas, local: Path) -> None:
    code, out, err, modes = drive(local, fake, "capabilities\nlist\n\n")
    assert code == 0
    assert out[:4] == ["option", "fetch", "push", ""]
    main = gitops.ref_commit(local)
    assert out[4:6] == [f"{main} refs/heads/main", ""]
    assert [m for _, m in modes] == ["read"]
    # list for-push needs no network
    modes.clear()
    code, out, _, modes = drive(local, fake, "list for-push\n\n")
    assert out[:2] == [f"{main} refs/heads/main", ""] and modes == []


def test_protocol_push_options_dry_run_and_errors(fake: FakeCanvas, local: Path) -> None:
    commit_edit(local, "assignments/homework-1.md", "points: 10", "points: 20")
    fake.log.clear()
    script = (
        "option dry-run true\noption push-option confirm-grading-change\n"
        "option push-option nonsense\noption verbosity 1\noption bogus 1\n"
        "push refs/heads/main:refs/heads/main\n\n"
    )
    code, out, err, modes = drive(local, fake, script)
    assert out[:2] == ["ok", "ok"] and out[3:5] == ["ok", "unsupported"]
    assert out[2].startswith("error unknown push option 'nonsense' (known: ")
    assert out[5] == "ok refs/heads/main" and out[6] == ""
    assert "Dry run" in err and writes(fake) == []
    assert [m for _, m in modes] == ["read"]  # a dry run never gets a write client


def test_protocol_real_push_uses_write_client(fake: FakeCanvas, local: Path) -> None:
    commit_edit(local, "pages/notes.md", "Plain notes.", "Edited.")
    code, out, err, modes = drive(local, fake, "push refs/heads/main:refs/heads/main\n\n")
    assert out[:2] == ["ok refs/heads/main", ""], err
    assert [m for _, m in modes] == ["write"] and writes(fake)


def test_protocol_refusals_report_error_lines(fake: FakeCanvas, local: Path) -> None:
    commit_edit(local, "assignments/homework-1.md", "points: 10", "points: 20")
    fake.log.clear()
    code, out, err, _ = drive(
        local,
        fake,
        "push refs/heads/main:refs/heads/main\n\n"
        "push refs/heads/main:refs/heads/other\npush :refs/heads/main\n\n",
    )
    assert out[0].startswith("error refs/heads/main ") and "confirm-grading-change" in out[0]
    assert "confirm-grading-change canvas main" in err
    assert writes(fake) == []
    code, out, err, _ = drive(
        local, fake, "push refs/heads/main:refs/heads/other\npush :refs/heads/main\n\n"
    )
    assert out[0].startswith("error refs/heads/other ")
    assert out[1].startswith("error refs/heads/main ")


def test_protocol_stdout_is_protocol_only(fake: FakeCanvas, local: Path) -> None:
    commit_edit(local, "pages/notes.md", "Plain notes.", "Edited.")
    _, out, err, _ = drive(
        local, fake, "capabilities\nlist\npush refs/heads/main:refs/heads/main\n\n"
    )
    allowed = ("option", "fetch", "push", "ok ", "error ", "unsupported")
    for line in out:
        assert line == "" or line.startswith(allowed) or line.endswith(" refs/heads/main"), line
    assert "canvas push" in err or "Pushed" in err


def test_protocol_unknown_command_fails(fake: FakeCanvas, local: Path) -> None:
    code, _, err, _ = drive(local, fake, "import refs/heads/main\n")
    assert code == 1 and "unsupported command" in err


def test_helper_without_token_fails_cleanly(
    fake: FakeCanvas, repo: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CANVAS_TOKEN")
    r = subprocess.run(
        ["git", "-C", str(repo), "fetch", "canvas"],
        capture_output=True,
        text=True,
        check=False,
        env={k: v for k, v in os.environ.items() if k != "CANVAS_TOKEN"},
    )
    assert r.returncode != 0 and "CANVAS_TOKEN" in r.stderr


_unused: Callable[..., Any] | None = None


@pytest.mark.parametrize(
    "spec",
    [
        "+refs/heads/*:refs/canvas/pushed",
        "+refs/heads/*:remotes/canvas/main",
        "+refs/heads/main:refs/remotes/canvas/main",
        "refs/heads/main",
        "+refs/heads/*:refs/canvas/remote/../remotes/canvas/*",
    ],
)
def test_only_private_fetch_refspec_accepted(fake: FakeCanvas, local: Path, spec: str) -> None:
    git(local, "config", "remote.canvas.fetch", spec)
    err = io.StringIO()
    with pytest.raises(SystemExit):
        Helper(io.StringIO("list for-push\n\n"), io.StringIO(), err, root=local).run()
    assert "refs/canvas/remote/" in err.getvalue()


def test_bad_canvas_url_gives_error_line_not_traceback(fake: FakeCanvas, local: Path) -> None:
    commit_edit(local, "pages/notes.md", "Plain notes.", "Edited.")

    def factory(config: CourseConfig, mode: str) -> CanvasClient:
        raise ValueError("base_url is malformed")

    out, err = io.StringIO(), io.StringIO()
    Helper(
        io.StringIO("push refs/heads/main:refs/heads/main\n\n"),
        out,
        err,
        root=local,
        client_factory=factory,
    ).run()
    assert out.getvalue().startswith("error refs/heads/main base_url is malformed")
    assert "Traceback" not in err.getvalue()
