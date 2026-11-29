"""``git-remote-canvas``: a git remote helper, so ``git fetch canvas`` and
``git push canvas main`` work natively (SPEC.md "Commands").

Set up inside a course repository with::

    git remote add canvas canvas::
    git config remote.canvas.fetch '+refs/heads/*:refs/canvas/remote/*'

(the second line keeps git from overwriting ``refs/remotes/canvas/main``, see
``TRACKING_FETCH_REFSPEC``; the helper refuses to run without it). The helper
reads ``course.yaml`` and the token from the repository it runs in, exactly like
``canvas fetch``. It contains no fetch, push, guard or plan logic of its own: it parses
the helper protocol (gitremote-helpers(7)) and calls :func:`run_fetch` and
:func:`run_push`.

Capabilities: ``fetch``, ``push`` and ``option``; no ``import``/``export``, because the
snapshot commits are built by ``run_fetch`` itself and no fast-import stream could
reproduce them (blob store, compare-and-swap ref update, carried files).

- ``list``: runs ``run_fetch`` (this is where Canvas is read; it moves
  ``refs/remotes/canvas/main``) and advertises that commit as ``refs/heads/main``.
  ``list for-push`` advertises the local ``canvas/main`` without touching the network.
- ``fetch``: nothing to do, the snapshot objects are already in the repository.
- ``push``: only ``HEAD``'s branch to ``refs/heads/main``; delegates to ``run_push`` with
  ``yes=True`` (``git push`` is the confirmation) and the confirm flags given as push
  options (``git push -o confirm-grading-change canvas main``). Nothing is ever asked on
  stdin, which carries the protocol. ``git push --dry-run`` becomes a dry run.

Every human-readable line goes to stderr; stdout carries only protocol lines.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from rich.console import Console

from canvas_sync import gitops
from canvas_sync.commands.fetch import run_fetch
from canvas_sync.commands.push import ALL_FLAGS, run_push
from canvas_sync.config import CourseConfig, get_token, load_config
from canvas_sync.errors import CanvasSyncError
from canvas_sync.remote.http import CanvasClient

BRANCH_REF = "refs/heads/main"
# Where git itself records the remote's branch. It must not be refs/remotes/canvas/main:
# after a successful push git writes the pushed commit there, which would overwrite the
# snapshot that run_push recorded (canvas/main must stay the snapshot of Canvas).
TRACKING_FETCH_REFSPEC = "+refs/heads/*:refs/canvas/remote/*"
CAPABILITIES = ("option", "fetch", "push")

# push options accepted besides the confirm flags
_OTHER_OPTIONS = {"no-delete": "no_delete", "allow-dirty": "allow_dirty"}


def open_client(config: CourseConfig, mode: str) -> CanvasClient:
    """The only place the helper builds a client (tests replace it)."""
    return CanvasClient(
        str(config.canvas_url),
        get_token(config),
        course_id=config.course_id,
        mode="read" if mode == "read" else "write",
    )


class Helper:
    def __init__(
        self,
        stdin: TextIO,
        stdout: TextIO,
        stderr: TextIO,
        *,
        root: Path | None = None,
        remote: str = "canvas",
        client_factory: Callable[[CourseConfig, str], CanvasClient] | None = None,
    ) -> None:
        self.stdin, self.stdout, self.stderr = stdin, stdout, stderr
        self.root = root
        self.remote = remote
        self.client_factory = client_factory or open_client
        self.err = Console(file=stderr, force_terminal=False, width=200, highlight=False)
        self.dry_run = False
        self.flags: set[str] = set()
        self.extra: dict[str, bool] = {}

    # ---- plumbing ---------------------------------------------------------------------

    def send(self, line: str = "") -> None:
        self.stdout.write(line + "\n")
        self.stdout.flush()

    def say(self, message: str) -> None:
        self.stderr.write(message + "\n")
        self.stderr.flush()

    def repo(self) -> Path:
        return self.root if self.root is not None else gitops.repo_root(Path.cwd())

    def check_refspec(self, root: Path) -> None:
        """Accept only fetch refspecs whose destination is under refs/canvas/remote/ (anything
        else, e.g. refs/remotes/canvas/*, refs/canvas/pushed, short forms or no destination,
        could let git overwrite canvas/main or another tool ref)."""
        for spec in gitops.config_values(root, f"remote.{self.remote}.fetch"):
            dst = spec.partition(":")[2]
            if not dst.startswith("refs/canvas/remote/") or ".." in dst:
                raise CanvasSyncError(
                    f"remote {self.remote!r}: fetch refspec {spec!r} must map into "
                    f"refs/canvas/remote/ (git would otherwise overwrite {gitops.REMOTE_REF}); run: "
                    f"git config remote.{self.remote}.fetch '{TRACKING_FETCH_REFSPEC}'"
                )

    # ---- main loop --------------------------------------------------------------------

    def run(self) -> int:
        while True:
            line = self.stdin.readline()
            if line == "":
                return 0  # git closed the pipe
            line = line.rstrip("\n")
            if line == "":
                return 0  # blank line outside a batch ends the session
            cmd, _, arg = line.partition(" ")
            if cmd == "capabilities":
                for c in CAPABILITIES:
                    self.send(c)
                self.send()
            elif cmd == "option":
                self.send(self.option(arg))
            elif cmd == "list":
                self.list_refs(for_push=arg == "for-push")
            elif cmd == "fetch":
                self.fetch_batch()
            elif cmd == "push":
                self.push_batch(arg)
            else:
                self.say(f"git-remote-canvas: unsupported command: {cmd}")
                return 1

    # ---- options ----------------------------------------------------------------------

    def option(self, arg: str) -> str:
        name, _, value = arg.partition(" ")
        if name == "dry-run":
            self.dry_run = value == "true"
            return "ok"
        if name == "push-option":
            opt = value.strip().removeprefix("--")
            if f"--{opt.split(' ', 1)[0]}" in ALL_FLAGS:  # also "<flag> <path>" (scoped)
                self.flags.add(f"--{opt}")
            elif opt in _OTHER_OPTIONS:
                self.extra[_OTHER_OPTIONS[opt]] = True
            else:
                known = ", ".join(sorted(f[2:] for f in ALL_FLAGS) + sorted(_OTHER_OPTIONS))
                return f"error unknown push option {value!r} (known: {known})"
            return "ok"
        if name in ("verbosity", "progress", "followtags", "cloning", "check-connectivity"):
            return "ok"  # accepted, no effect
        return "unsupported"

    # ---- list / fetch -----------------------------------------------------------------

    def list_refs(self, *, for_push: bool) -> None:
        try:
            root = self.repo()
            self.check_refspec(root)
            if not for_push:
                config = load_config(root)
                with self.client_factory(config, "read") as client:
                    run_fetch(root, client, config)
            main = gitops.ref_commit(root)
        except (CanvasSyncError, ValueError, OSError) as e:
            self.say(f"error: {e}")
            # an empty list would look like a successful fetch of nothing
            self.stdout.flush()
            raise SystemExit(1) from None
        if main is not None:
            self.send(f"{main} {BRANCH_REF}")
        self.send()

    def fetch_batch(self) -> None:
        # `fetch <sha> <name>` lines up to a blank line. The objects are local already
        # (``list`` wrote the snapshot), so there is nothing to transfer.
        while self.stdin.readline() not in ("", "\n"):
            pass
        self.send()

    # ---- push -------------------------------------------------------------------------

    def push_batch(self, first: str) -> None:
        specs = [first]
        while (line := self.stdin.readline()) not in ("", "\n"):
            cmd, _, arg = line.rstrip("\n").partition(" ")
            if cmd == "push":
                specs.append(arg)
        results: list[str] = []
        pushed = False
        for spec in specs:
            src, _, dst = spec.removeprefix("+").partition(":")
            if dst != BRANCH_REF:
                results.append(f"error {dst} only {BRANCH_REF} can be pushed to canvas")
            elif not src:
                results.append(f"error {dst} deleting the branch is not supported")
            elif pushed:
                results.append(f"error {dst} pushed twice")
            else:
                pushed = True
                results.append(self.push_one(src, dst))
        for r in results:
            self.send(r)
        self.send()

    def push_one(self, src: str, dst: str) -> str:
        try:
            root = self.repo()
            head = gitops.head_commit(root)
            source = gitops.ref_commit(root, src)
            if head is None or source != head:
                return f"error {dst} only the checked-out branch can be pushed (push HEAD's branch)"
            config = load_config(root)
            console = Console(file=self.stderr, force_terminal=False, width=200, highlight=False)
            with self.client_factory(config, "read" if self.dry_run else "write") as client:
                result = run_push(
                    root,
                    client,
                    config,
                    dry_run=self.dry_run,
                    yes=True,
                    allow_dirty=self.extra.get("allow_dirty", False),
                    no_delete=self.extra.get("no_delete", False),
                    confirmed=set(self.flags),
                    console=console,
                )
        except (CanvasSyncError, ValueError, OSError) as e:
            self.say(f"error: {e}")
            for flag in sorted(ALL_FLAGS):
                if flag in str(e):
                    self.say(f"hint: to allow this, run git push -o {flag[2:]} canvas main")
            return f"error {dst} {_one_line(str(e))}"
        if not result.ok:
            return f"error {dst} push did not complete (see messages above)"
        return f"ok {dst}"


def _one_line(text: str) -> str:
    return " ".join(text.split())[:300] or "refused"


def main(argv: list[str] | None = None) -> int:
    # argv: <remote name> <url>; neither is used (single remote, config from course.yaml).
    remote = argv[0] if argv else "canvas"
    try:
        return Helper(sys.stdin, sys.stdout, sys.stderr, remote=remote).run()
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 1
    except (CanvasSyncError, ValueError, OSError) as e:
        sys.stderr.write(f"error: {e}\n")
        return 1


def cli() -> None:
    raise SystemExit(main(sys.argv[1:]))
