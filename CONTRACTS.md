# canvas-sync contracts

The interfaces that beads share. SPEC.md says what the tool does. This file
fixes names, shapes and file locations, so that beads built separately fit
together. A bead that needs to change something here changes this file in the
same commit and says so in its PR body.

## 1. Layout

```
pyproject.toml                 uv project; console script `canvas = canvas_sync.cli:app`
src/canvas_sync/
  __init__.py
  cli.py                       typer app; imports and registers commands/*
  commands/
    clone.py fetch.py pull.py push.py status.py diff.py validate.py open.py
  config.py                    CourseConfig, load_config()                (§3)
  dates.py                     local <-> UTC                              (§3)
  errors.py                    exception hierarchy                        (§9)
  model/
    base.py                    Kind, ObjectKey, CanvasObject, registry    (§4)
    serialize.py               canonical YAML + frontmatter               (§5)
    course.py                  Course, load_tree, dump_tree               (§4)
    page.py announcement.py assignment.py overrides.py files.py modules.py roster.py
  render/
    md2html.py                 Markdown -> Canvas HTML                    (§6)
    html2md.py                 Canvas HTML -> Markdown (pandoc)           (§6)
    links.py                   relative path <-> Canvas URL               (§6)
    bodies.py                  .canvas/bodies.json                        (§6)
  remote/
    http.py                    CanvasClient                               (§7)
    context.py                 FetchContext, ApplyContext                 (§8)
    allowlist.py               ALLOWED endpoints                          (§7)
    fetch.py                   fetch_course(): calls each type's reader   (§8)
    pages.py announcements.py assignments.py files.py modules.py roster.py
                               reader + writer per type                   (§8)
    guard.py                   submission guard                           (§10)
    backup.py                  pre-push backup                            (§10)
  plan/
    core.py                    Operation, Plan, Risk, ordering            (§9)
    pages.py announcements.py assignments.py files.py modules.py
                               differ per type                            (§9)
  apply.py                     run a Plan against Canvas                  (§9)
  gitops.py                    git plumbing                               (§11)
  snapshot.py                  Course -> commit on canvas/main            (§11)
  ignore.py                    .canvasignore matching                     (§11)
  progress.py                  Progress protocol, NullProgress, rich renderer (§1a)
  ui/                          read-only explorer, `canvas ui`            (§13, UI.md)
    server.py layout.py state.py index.py
    views/overview.py modules.py objects.py timeline.py files.py changes.py
    static/ui.css
  commands/ui.py               `canvas ui [--port N] [--no-open]`         (§13)
tests/
  fake_canvas/                 FakeCanvas (§12): used by every test touching remote/
    __init__.py core.py        transport, routing, pagination, request log, course/sections/users/groups
    pages.py discussion_topics.py assignments.py files.py modules.py   one module per resource
  fixtures/                    sample course trees, Canvas JSON payloads
  test_*.py
  integration/                 opt-in, real sandbox course (§12)
```

The scaffold bead creates every module above (except `ui/` and `commands/ui.py`, which the
mbz beads create when they fill them in, §13) as a stub, with the signatures
from this file raising `NotImplementedError`. Later beads fill in a file
instead of creating shared ones.

Libraries, fixed: Python 3.11+, uv, typer, rich, pydantic v2, ruamel.yaml,
python-frontmatter (parsing only; dumping goes through `serialize.py`),
markdown-it-py + mdit-py-plugins, pygments, pypandoc (needs `pandoc` on
PATH), httpx, pytest, hypothesis, ruff, pyright (strict on `src/`). Don't add
runtime dependencies without giving a reason in the PR body.

Quality gate (every PR): `uv run pytest && uv run ruff check && uv run ruff
format --check && uv run pyright`.

### 1a. Progress (`progress.py`)

```python
class Progress(Protocol):
    def phase(self, name: str, total: int | None = None) -> None   # starts a phase; ends the previous
    def advance(self, n: int = 1, label: str | None = None) -> None
    def bytes(self, done: int, total: int) -> None                 # cumulative, current phase
class NullProgress: ...                                            # the default; does nothing
class RichProgress: ...                                            # context manager, rich bars
def rich_progress(quiet: bool = False) -> ContextManager[Progress] # RichProgress on stderr if it is
                                                                   # a TTY and not quiet, else NullProgress
```

Reporting only: a producer never changes requests, order or results because of it.
`fetch_course` / `files.read_files_meta` take `progress=`; phases in order: `roster`,
`files` (total = files listed; `bytes` totals the listed sizes, advanced per file whether
downloaded or cached, and per chunk while a file downloads; a file larger than Canvas
listed advances by what was received, so the count never decreases), `pages`,
`assignments`, `announcements` (total = objects in the id/path map), `modules`. `fetch` and `pull` take `--quiet`. Push passes the same
object to `apply()` and the post-push fetch. A phase may be announced twice with the same
name (`phase("files")`, then `phase("files", N)` once the total is known); a renderer treats the
second call as replacing the first.

## 2. Repository a user edits (the "course tree")

```
course.yaml  modules.yaml  roster.yaml  .canvasignore
pages/<slug>.md  assignments/<slug>.md  announcements/<slug>.md
files/_meta.yaml  files/**
.canvas/bodies.json            written only into snapshots by fetch; ignored by plan and validate
.canvas/roster-cache.json      gitignored
```

**Path keys.** Every object is identified within a tree by its POSIX path
relative to the tree root, for example `assignments/hw1.md` or
`files/lectures/01.pdf`. Module items refer to objects by *ref*: the path
without the type folder and without `.md` (`hw1`, `syllabus`,
`lectures/01.pdf`).

## 3. Config and dates

```python
# config.py
class AssignmentDefaults(BaseModel):
    submission_types: list[str] = ["online_upload"]
    due_time: time = time(23, 59)

class Defaults(BaseModel):
    published: bool = False
    unlock_time: time = time(9, 0)
    assignment: AssignmentDefaults = AssignmentDefaults()

class CourseConfig(BaseModel):
    canvas_url: HttpUrl
    course_id: int
    timezone: str                       # IANA name; validated with zoneinfo
    token_env: str = "CANVAS_TOKEN"
    student_ref: Literal["login_id", "sis", "alias"] = "login_id"
    files_root: str = "/"               # Canvas folder that files/ maps to
    term_start: date | None = None      # week 1 = the Mon-Sun week containing it
    term_breaks: list[date] = []        # a date inside each break week (weeks not counted)
    defaults: Defaults = Defaults()
    @property
    def term(self) -> Term | None       # None without term_start

def load_config(root: Path) -> CourseConfig
def get_token(cfg: CourseConfig) -> str   # raises ConfigError if the env var is unset
```

```python
# dates.py
LocalDT = datetime        # always timezone-aware, in the course zone, microseconds = 0

def parse_local(value: str | date | datetime, tz: ZoneInfo, default_time: time,
                term: Term | None = None) -> LocalDT
    # accepts "YYYY-MM-DD", "YYYY-MM-DD HH:MM", "YYYY-MM-DD HH:MM:SS", date, datetime,
    # and "week N <mon..sun> [HH:MM[:SS]]" (case-insensitive; needs ``term``);
    # any other type raises ValidationError. Callers pass ``cfg.term``.
def format_local(dt: LocalDT) -> str
    # "YYYY-MM-DD HH:MM" when seconds == 0, else "YYYY-MM-DD HH:MM:SS" (deterministic);
    # a RelativeDT is written as its relative text ("week 3 fri 23:59")
def to_canvas(dt: LocalDT | None) -> str | None    # UTC ISO 8601 "...Z"
def from_canvas(s: str | None, tz: ZoneInfo) -> LocalDT | None
def is_ambiguous_local(dt: LocalDT) -> bool   # wall time occurs twice (fall-back hour)
```

Known limitation: during the fall-back hour (e.g. 2025-11-02 01:30 in
Vancouver) the written local time does not say which of the two occurrences
is meant. `parse_local` always picks the first (fold=0), so a fetched
second-occurrence time (09:30Z) re-parses as 08:30Z. The format is unchanged;
`is_ambiguous_local` lets fetch/validate warn. Compare round trips via
`to_canvas` strings, since datetime `==` ignores fold.

**Relative dates.** `Term(start, breaks).monday_of(week)` gives the Monday of week N: week 1 is
the Monday-Sunday week containing `start`; each week containing a break date is skipped. A
relative string parses to `RelativeDT`, a `datetime` subclass (aware, course zone) whose
`.relative` holds the original text. It compares, hashes and converts like the instant, so
plan/diff see "no change" when it equals Canvas. Unknown day, week < 1, bad time, malformed
text and a missing `term_start` raise `ValidationError`; the type's loader prefixes the file
path (and override/entry position). Dates are resolved at load, so `Course` holds instants.
`model/relative.py: keep_relative(course, refs)` is applied at the end of `fetch_course` with
`FetchContext.relative_from` (run_fetch: HEAD's course, then the previous canvas/main; push's
refetch and the staleness check: the expected/base course). For each datetime field (found by
object, matched by canvas id else tree path, plus field path) the first reference with a value
decides: if it is relative and resolves to the fetched instant its `RelativeDT` is used, else
the fetched absolute value stays. A reference's text is re-resolved (with its own time of
day as the default) under the snapshot's term, `course.config`, and kept only if that gives the
fetched instant. `run_fetch` builds the snapshot config from HEAD's with the term fields
(`term_start`, `term_breaks`) of the previous canvas/main (`commands.fetch.snapshot_config`;
HEAD's term when there is no previous snapshot or it has no `term_start`), so canvas/main's
dates are always consistent with its own course.yaml and a term roll in HEAD is a diff, not
undone by a fetch/merge. The push refetch uses the pushed commit's term (it just wrote dates
under it); `check_stale` resolves under the base (canvas/main) term so it compares like for
like. The reference may come from another branch's HEAD; that is fine. `Config` rejects a
`term_breaks` date in term_start's own week, and weeks are limited to 1..200. `RelativeDT`
keeps its text through copy, deepcopy and pickle. A fetch with no relative references returns
the course unchanged. `dates.parse_local` is the only place that knows the syntax.

Which default time to use: `due` uses `defaults.assignment.due_time`.
`unlock`, `publish_at` and `post_at` use `defaults.unlock_time`. `lock` uses
`due_time`.

## 4. Model

```python
# model/base.py
class Kind(StrEnum):
    PAGE = "page"; ASSIGNMENT = "assignment"; ANNOUNCEMENT = "announcement"
    FILE = "file"; MODULE = "module"

@dataclass(frozen=True, order=True)
class ObjectKey:
    kind: Kind
    path: str            # tree path, e.g. "assignments/hw1.md"; modules: "modules.yaml#<name>"

class CanvasObject(BaseModel):          # frozen pydantic model
    model_config = ConfigDict(frozen=True, extra="forbid")
    canvas_id: int | str | None = None  # pages use their URL slug (str); Page also has page_id: int | None
    def key(self, path: str) -> ObjectKey: ...

class TypeSpec(Protocol):               # one per type, registered in model/__init__.py
    kind: Kind
    folder: str                         # "pages", "assignments", ...
    def load(self, root: Path, cfg: CourseConfig) -> dict[str, CanvasObject]
    def dump(self, objs: dict[str, CanvasObject], cfg: CourseConfig) -> dict[str, bytes]

REGISTRY: dict[Kind, TypeSpec]
```

`load` returns objects keyed by tree path, in on-Canvas order for modules.
A `load` must raise `ValidationError` (one line, naming both paths) when two objects
of its type carry the same `canvas_id`. Folder-per-type loads (pages, announcements)
also raise for any non-hidden entry that is not a top-level `*.md` file, so a moved
file can never look like a deletion.
`dump` returns `{tree path: exact bytes}` for the files the type owns, must not
depend on dict order of its input, and must satisfy
`dump(load(dump(objs))) == dump(objs)`; `tests/helpers/fixed_point.py`
(`assert_spec_fixed_point`, `assert_spec_normalizes`) checks this and every
type bead calls it. `CanvasObject.key(path)` derives the kind from the path
(`kind_for_path`: `modules.yaml#...`, else the first folder matched against the
registered specs).

The FILE spec has one extra, optional duty because `files/_meta.yaml` holds
`defaults` and `rules`, which a `dict[str, CanvasObject]` cannot carry:

```python
class FilesMetaSpec(TypeSpec, Protocol):
    def load_files_meta(self, root: Path, cfg: CourseConfig) -> FilesMeta
    def dump_files_meta(self, meta: FilesMeta, cfg: CourseConfig) -> dict[str, bytes]
```

`assert_files_meta_fixed_point(spec, meta, cfg, tmp_path)` in
`tests/helpers/fixed_point.py` checks `defaults`, `rules` and entries through
`dump_files_meta`/`load_files_meta` (loaded == input, second dump identical);
the files bead must call it.

If the FILE spec has these methods, `load_tree`/`dump_tree` use them for
`Course.files_meta` (keys of `FilesMeta.files` are tree paths such as
`files/lectures/01.pdf`) and mirror its entries into `Course.objects`; `dump`
is then not called for FILE. Without them, `load`/`dump` carry the entries only.
`dump_tree` gives modules the keys `modules.yaml#<name>` (`#<name>#2` for a
repeated name), in `Course.modules` order. The public helper `model.modules.module_keys(mods) -> list[str]` is the single source of this scheme (used by `dump_tree`, `load`, plan, push and the UI).

`model/__init__.py` registers **all five** TypeSpecs from the start (F3
creates them as stubs that load and dump nothing). Type beads fill in their
own module and never edit `model/__init__.py` or `course.py`. TypeSpecs whose
storage isn't "one file per object" (files: `files/_meta.yaml` + blobs;
modules: `modules.yaml`) still implement `load`/`dump`, with `load`
returning objects keyed by the paths in §4 (`modules.yaml#<name>`).

Body-bearing objects (`Page`, `Assignment`, `Announcement`) have a
`body: str` field holding **Markdown** (or HTML when `body_format: html`), with
relative links (§6).

Per-type fields (frontmatter key = field name unless noted; all dates `LocalDT | None`):

- `Page`: `title, published, publish_at, front_page: bool = False, body_format: Literal["md","html"] = "md", body`
- `Announcement`: `title, post_at, published: bool = True, body_format, body`
- `Assignment`: `title, points: float | None, group: str | None, submission_types, allowed_extensions: list[str] = [], grading_type: str = "points", omit_from_final_grade = False, published, unlock, due, lock, assign_to_overrides_only = False, overrides: list[Override] = [], body_format, body`
- `Override` (`model/overrides.py`): exactly one of `section: str`, `group: str`, `students: list[str]` (sorted), plus `title: str | None, unlock, due, lock`. Canonical order: sections by name, then groups by name, then student sets by first student. Overrides have no `canvas_id` in files, so readers and differs match existing Canvas overrides by target (section, group or student set). A section or group appears at most once, and a student in at most one student-set override. **`unknown:<canvas id>`**: for a section, group or student missing from the roster cache, the reader writes `unknown:<canvas id>` in place of the name or ref (with a warning) instead of dropping the override. The differ/writer must resolve such a value back to the Canvas id and must never send it to Canvas as a name or ref; `validate` reports a well-formed one (positive integer id) as a warning ("not in the roster cache"), because fetch writes them and push must still work; any other `unknown:` value is a malformed-ref error.
- `FileEntry` (`model/files.py`): `path, canvas_id, sha256, published, hidden, unlock, lock, stable_link = False, stable_page = None`. `FilesMeta` holds `defaults`, `rules: list[FileRule]` and `files: dict[path, FileEntry]` (only ids, hashes and settings that differ from what the rules give). `effective(path) -> FileSettings` applies defaults, then rules, then the per-file entry (`path` is a tree path, `files/a/b.pdf`, else ValueError; paths, keys and globs are NFC-normalised so macOS NFD names match; a later layer's non-None value wins, None inherits). `unlock`/`lock` are tri-state: a datetime, absent/null = inherit, `false` = explicitly no date (clears an earlier layer; `effective` returns None for it). Dump writes `false` only when an entry overrides a rule/default date, and an entry setting equal to what defaults+rules give is **not written**, so a later rule edit also changes that file (to pin a value, edit the rule or give the file a distinct value). `FileEntry.path` is relative to `files/` and equals the `_meta.yaml` key; `FilesMeta.files` keys are tree paths. In `_meta.yaml` a rule is flat (`- match: "*.pdf"` plus `published/hidden/unlock/lock`); date-only `unlock` uses `defaults.unlock_time`, date-only `lock` uses `defaults.assignment.due_time`. Dump writes an entry's `canvas_id`, `sha256`, `stable_link: true`, `stable_page` (when set) and only those settings that differ from defaults+rules, entries sorted by path, and no `_meta.yaml` at all when everything is empty. Load rejects: unknown keys, a `canvas_id` shared by two entries (`files/_meta.yaml: files.<rel>: duplicate canvas_id N (also in <other>)`) or negative, a `stable_page` that is empty or shared by two entries, `sha256` not `^[0-9a-f]{64}$`, keys that collide case-insensitively, contain a backslash, `..`, or a `_meta.yaml` component, and rule globs that don't compile (`rules[i]: match: invalid glob '<g>'`). `[]a]` makes `]` a class member; ranges are validated (`[z-a]` is invalid). **Loading from disk** (`FILE_SPEC.load_files_meta`, so `load_tree` and `load_course_at`): every regular file under `files/` (not `_meta.yaml`, `.DS_Store` or symlinks) has its `sha256` recomputed from its bytes, overriding the recorded one, and gets an entry if `_meta.yaml` has none; entries for files not on disk keep their recorded hash. Differs can therefore detect byte edits and new files from the Course alone. **Wrapper pages** (`stable_link: true`): `stable_page` is the url slug of the Canvas page push created for the file (title = file name, body = a Canvas file link to `/courses/<c>/files/<id>`, published like the file). It is tooling-written (push), kept by fetch only while `stable_link` is true, and the page is left out of `pages/` (`FetchContext.wrapper_pages`, set by `fetch_course` from the files it read). The files differ emits operations keyed `ObjectKey(Kind.FILE, "files/<rel>#page")` whose `before`/`after` are `plan.files.WrapperPage` (`canvas_id` = slug, `file_path`, `title`, `published`, `managed`), after the file operations: CREATE when the file has no `stable_page`; UPDATE (in place, URL kept) when the file is uploaded again or its published state changes; a no-op UPDATE (`managed=False`, nothing sent) when `stable_link` is turned off, so the push refetch records it and the page shows in `pages/`. `remote/files.py` hands these operations to `remote/wrappers.py` (page endpoints only, no allowlist change); the file id is read from `ctx.ids` at run time, so it is the new id after a replacement; the slug goes in `ctx.ids[ObjectKey(Kind.FILE, "files/<rel>#page")]` and push writes it back as `stable_page`. Deleting a `stable_link` file keeps the page and warns. The page's published state follows only the file's `published` (a hidden file is still reachable by link, so `hidden` is not mirrored). Safety: push refuses to update a `stable_page` whose live body is not a file link into this course and nothing else (checked in `preflight`, before any write), validation rejects a `stable_page` equal to the slug of a `pages/` object, and fetch drops `stable_page` when its slug is a tracked `pages/` object or no longer exists on Canvas (the next push re-creates the page; an update that meets a 404 also re-creates it, with a warning).
  Rule `match` globs (`model.files.glob_match`, relative to `files/`, gitignore-like, case-sensitive): `*`/`?`/`[..]` never cross `/`; `**/` = zero or more dirs, trailing `/**` = everything inside; a pattern without `/` matches the name of the file or any parent dir at any depth (`*.pdf`), one containing `/` (or a leading `/`) is anchored at `files/`; matching a directory selects everything inside it; a trailing `/` requires a directory; `\x` escapes. Intended to be unified with `ignore.py` later.
- `Module` (`model/modules.py`): `name, canvas_id, published, unlock, prerequisites: list[int] = [], require_sequential_progress: bool | None, completion_requirements: list[CompletionRequirement] = [], overrides: list[Override] (unlock only), items: list[ModuleItem]`. `ModuleItem`: exactly one of `page | assignment | file | header | url | quiz | discussion | unmanaged` (`quiz`/`discussion` are `{canvas_id: int}`, for unmanaged objects; `unmanaged` is below), plus `title, indent: int = 0, new_tab = False, published: bool | None, canvas_id`.
  **Unmanaged items and module settings (bead awi).** Canvas has module item types and module settings canvas-sync cannot write (external tools, prerequisites, completion requirements). They are *carried opaquely* so fetch followed by push is a no-op:
  - `unmanaged` item: `unmanaged: {type: str, content_id: int | None, external_url: str | None}` (canonical key order `type, content_id, external_url`). `type` is Canvas's item `type` string (`ExternalTool`, ...), non-empty. The item's own **`canvas_id` is required** (it is the identity the differ matches on); `title`, `indent`, `new_tab`, `published` keep their normal meaning but are informational. Sits in `items` at its Canvas position.
  - `prerequisites: [module canvas_id, ...]`: Canvas order, unique, never the module itself. Keyed by **canvas_id, never name**.
  - `require_sequential_progress: bool | None` (`None` = not set).
  - `completion_requirements: [{item_id: <module item canvas_id>, type: str, min_score: float | None}]` in Canvas order; one per `item_id`; `min_score` is optional even for `type: min_score` (Canvas may omit it), and is only allowed with `type: min_score`. Keyed by item `canvas_id`.
  - Canonical module key order: `canvas_id, name, published, unlock, prerequisites, require_sequential_progress, completion_requirements, overrides, items`. Empty/absent/null settings are not written.
  Rules the reader (`remote/modules.py`) MUST follow:
  - Map every Canvas item type other than page/assignment/file/header/url/quiz/discussion to an `unmanaged` item **at its position** (never skip it, never reorder); never raise on an unknown type.
  - Unmanaged item fields: item `id` -> `canvas_id`; `title`, `indent`, `published` -> the item's own fields; `type` -> `unmanaged.type`; `content_id` -> `unmanaged.content_id`; `external_url` -> `unmanaged.external_url` (absent on Canvas -> `None`).
  - Module wire fields: `prerequisite_module_ids` -> `prerequisites` (ids verbatim, Canvas order); `completion_requirements[]` `{id, type, min_score, completed}` -> `{item_id: id, type, min_score}` (drop `completed`, it is per-student state); `require_sequential_progress` as-is.
  - Page, assignment and file items whose target is not in the reader's `paths` map (the object is `.canvasignore`d or otherwise not fetched) also become `unmanaged` items at their position, with `unmanaged.type` = `Page`/`Assignment`/`File`, `content_id` = Canvas `content_id` (absent for pages, whose slug is only in the warning), and a one-line warning `modules.yaml: <module>: items[j]: <kind> <id> is not in the course tree, kept as unmanaged`. The differ treats them like any other `unmanaged` item.
  - Item titles: `page`/`assignment` items carry no `title`; `file` items carry it only when it differs from the file's basename; `url`, `quiz`, `discussion`, `unmanaged` items carry Canvas's title. Module overrides are not read in v1.
  Rules the differ (`plan/modules.py`) MUST follow:
  - **Never emit CREATE, UPDATE, DELETE or move for an `unmanaged` item**, and never write `prerequisites`, `require_sequential_progress` or `completion_requirements` (read-only in v1). They are excluded from the comparison. A hand-written `unmanaged` item whose `canvas_id` does not exist on Canvas is ignored (no CREATE).
  - Positions of managed items are computed over the **full item list, unmanaged items included**; unmanaged items are fixed anchors matched by `canvas_id`. Reordering an unmanaged item locally is ignored.
  - A fetch with no local edits yields **zero operations**. Editing another item or module field must not touch an unmanaged item or any setting; writers send only managed fields (never a module PUT body that replaces `prerequisites`).
  - **Warn, one line, with path**, and otherwise ignore, when a local file (a) changes `prerequisites`, `require_sequential_progress` or `completion_requirements`, (b) changes `title`, `indent`, `new_tab` or `published` of an unmanaged item, (c) reorders an unmanaged item, (d) deletes an unmanaged entry, or (e) adds an unknown unmanaged item. Format: `modules.yaml: <module>: prerequisites are read-only, local change ignored`. Deleting an `unmanaged` entry is never a deletion request.
  Details: `page`/`assignment` are local paths without type folder or extension, `file` is relative to `files/` (no leading `/`, no `..`); `url` must be http(s). `canvas_id` of modules and items is `int | None`; **always write it once known**, because `dump_tree` keys same-named modules positionally (`modules.yaml#<name>#2`), so renaming or reordering one of two same-named modules re-keys the other and plan/differ must match by `canvas_id` first. Module overrides use a local `ModuleOverride` (`section | group | students`, `title`, `unlock`; canonical order as for `Override`), which may be unified with `Override` later. `modules.yaml` is written only when there are modules; module and item order is exactly list order. Models raise pydantic `ValidationError` on construction (item with zero or several types, bad ref shape); `load` converts it to `errors.ValidationError` with `modules.yaml: [i].items[j]...` in the message. Duplicate `canvas_id`s within `modules.yaml` are rejected.
- `Roster` (`model/roster.py`): `sections: list[str], groups_category: str | None`. `RosterCache` (untracked): `students: dict[ref, canvas_user_id]`, `sections: dict[name, id]`, `groups: dict[name, id]`; `ref_for(user_id) -> str | None` is the inverse lookup for students. The Student View test student is cached as the reserved ref `test-student` (`TEST_STUDENT_REF`) in every `student_ref` mode.

```python
# model/course.py
@dataclass(frozen=True)
class Course:
    config: CourseConfig
    objects: dict[ObjectKey, CanvasObject]   # pages, assignments, announcements, files (FileEntry)
    files_meta: FilesMeta
    modules: list[Module]                    # order matters
    roster: Roster

def load_tree(root: Path, file_hashes: Mapping[str, str] | None = None) -> Course  # file_hashes: tree path -> sha256, replaces hashing files/ on disk
def dump_tree(course: Course) -> dict[str, bytes]    # path -> exact file contents
```

**Invariants (tested):**
- `dump_tree(load_tree(dump_tree(c))) == dump_tree(c)` (canonical form is a
  fixed point).
- `load_tree` is tolerant (date-only values, any key order, CRLF line
  endings, a missing trailing newline). `dump_tree` is strict and canonical
  (LF, UTF-8, no BOM).
- Binary file contents are not held in `Course`. `dump_tree` emits only text
  files. Snapshot and apply handle blobs by `sha256` (§11).

## 5. Canonical serialization (`model/serialize.py`)

```python
def dump_yaml(data: Mapping | Sequence, key_order: Sequence[str], *,
              nested_orders: Mapping[str, Sequence[str]] | None = None) -> str
def dump_frontmatter(meta: Mapping, body: str, key_order: Sequence[str], *,
                     nested_orders: Mapping[str, Sequence[str]] | None = None) -> str
def load_frontmatter(text: str, source: str = ...) -> tuple[dict, str]
def load_yaml(text: str, source: str = ...) -> object      # tolerant; raises ValidationError
def normalize_body(body: str) -> str
```

`key_order` orders the keys of every mapping in the document. `nested_orders`
gives a different order for the mappings found under a key name (for example
`{"items": ITEM_KEY_ORDER, "overrides": overrides.KEY_ORDER}` for
`modules.yaml`), so nested objects keep their own order. `nested_orders` matches by key name
at any depth, and nested keys it does not list inherit the parent's `key_order`.
**None vs absent**: in the file format an absent key and `null` both mean "no
value"; dump writes neither. Types must model "no value" as `None` and never
give an absent field a non-None default taken from `course.yaml`; course
defaults only supply the time part when a date-only value is parsed (and are
resolved by the code that consumes the model, not at load). `None` values in a
mapping are omitted. Datetimes must be zone-aware and are written with
`format_local` (relative dates keep their relative text; see section 3). Strings are quoted whenever a plain scalar could be read back
as anything else (YAML 1.1 and 1.2 booleans, nulls, numbers, dates, sexagesimal
`12:30`), contain `: `, `#`, control or non-printable characters, or have
leading/trailing spaces. Floats that are whole numbers are written as ints.
`dump_yaml` / `dump_frontmatter` are the only YAML writers; python-frontmatter
is not used (the front-matter splitter is `load_frontmatter`).

`load_frontmatter`: strips a BOM, accepts CRLF and a missing final newline,
ends the frontmatter at the first `---` line (the body may contain `---`),
treats a file with no opening `---` as all body, and raises `ValidationError`
for unterminated or non-mapping frontmatter and duplicate keys. The body has
CRLF normalised, leading blank lines and trailing whitespace removed
(`normalize_body`); `dump_frontmatter` applies the same normalisation so the
format is a fixed point. Values come back raw (a date-only value is a `date`
or `str`); types convert with `dates.parse_local`.

`dump_tree` also writes `course.yaml` (fields that differ from the defaults,
`HH:MM` times quoted, no trailing `/` on a bare host) and `roster.yaml` (only
when not empty), with the key orders in `model/course.py`.

Rules: block style; 2-space indent; keys in `key_order`, then any other keys
sorted; values equal to the course default are left out (the caller drops
them before dumping); strings quoted only when needed; dates via
`format_local`; lists of scalars in flow style only if `len <= 4` and they fit
in 80 columns, otherwise one item per line; the file ends with exactly one
`\n`; the body is separated from the frontmatter by one blank line; trailing
whitespace is stripped from the body.

Key order for each type is a module-level `KEY_ORDER` constant in that type's
model file, starting with `canvas_id`, then `title`/`name`. Page is the exception: its order is
`canvas_id, page_id, title, ...` (`page_id` is Canvas's stable numeric id, written once known).

## 6. Rendering and links

```python
# render/md2html.py
def md_to_html(md: str, link_ctx: LinkContext) -> str
    # markdown-it (commonmark + tables, footnotes, strikethrough), pygments
    # inline styles, $..$/$$..$$ -> Canvas equation images, relative links -> Canvas URLs

# render/html2md.py
def html_to_md(html: str, link_ctx: LinkContext) -> str
    # pypandoc, fixed options (gfm, --wrap=none), raw HTML kept for what it can't express,
    # equation images -> $..$, Canvas URLs -> relative links

# render/links.py
@dataclass
class LinkContext:
    course_id: int
    from_path: str                                 # tree path of the document being rendered
    ids: Callable[[ObjectKey], int | str | None]   # tree path -> canvas id
    paths: Callable[[Kind, int | str], str | None] # canvas id -> tree path
    exists: Callable[[str], bool] | None = None    # tree path -> local object exists (id or not)
def to_canvas_url(rel: str, ctx: LinkContext, *, image: bool = False) -> str | None
def from_canvas_url(url: str, ctx: LinkContext) -> str | None
```

URL forms: page `/courses/{c}/pages/{slug}`, assignment
`/courses/{c}/assignments/{id}`, announcement
`/courses/{c}/discussion_topics/{id}`, file link
`/courses/{c}/files/{id}?wrap=1`, image `/courses/{c}/files/{id}/preview`.
`?query` and `#fragment` on a relative link are carried through.

`render/md2html.py` exports `make_parser() -> MarkdownIt` (the one Markdown dialect: commonmark + tables, strikethrough, footnotes, `$` math; the UI link index parses with it) and `make_md(ctx, missing, unresolved)` (parser plus Canvas render rules and link rewriting). It also has `md_to_html_report(md, ctx) -> RenderResult(html,
missing_links, unresolved_links)`. `missing_links`: no such local object (an
error for `validate`/push). `unresolved_links`: the object exists locally but
has no canvas_id yet (needs `ctx.exists`). Push renders again after creating
new objects, so unresolved links get filled in. Links are also rewritten in
raw HTML `<a href>` / `<img src>`.

`html_to_md` is pinned to **pandoc 3.5** (`-f html -t gfm --wrap=none --eol=lf`,
default extensions); it emits a `RuntimeWarning` when the installed pandoc's
major.minor differs, and a test fails on drift. A different pandoc can convert
the same HTML differently and cause spurious diffs; changing the pin needs the
same re-baseline as pygments. Known lossy conversions (HTML edited in Canvas,
then fetched): pandoc drops `text-align` and `padding-left` styles on
paragraphs/headings (RCE centering and indent are lost on the next push),
spacer `<p>&nbsp;</p>`, code-block languages, and runs of `<br>` become a
paragraph break. Use `body_format: html` for pages that depend on these.
`/files/ID/download?wrap=1` links lose `wrap=1` like the plain file form.

Pinned `pygments>=2.21,<2.22`: code blocks use inline styles, which feed the
`.canvas/bodies.json` hashes, so changing the pygments version requires a body
re-baseline (re-render and re-record all bodies).

```python
# render/bodies.py   — .canvas/bodies.json: {tree_path: {"html_sha256": str, "md_sha256": str}}
class Bodies:
    @classmethod
    def load(cls, root: Path) -> "Bodies"
    def record(self, path: str, md: str, canvas_html: str) -> None
    def matches(self, path: str, canvas_html: str) -> bool   # remote HTML unchanged since our push?
    def dump(self) -> bytes                                  # canonical JSON, sorted keys
```

Fetch rule (§8): if `bodies.matches(path, remote_html)`, the snapshot body is
the Markdown from the previous `canvas/main` tree (unchanged). Otherwise it is
`html_to_md(remote_html)`. `md_sha256` lets fetch confirm it is reusing the
right Markdown.

Round-trip property (tested with hypothesis over a Markdown corpus):
`html_to_md(md_to_html(html_to_md(md_to_html(x))))` equals
`html_to_md(md_to_html(x))`.

## 7. HTTP client and allowlist

```python
# remote/http.py
class CanvasClient:
    def __init__(self, base_url: str, token: str, *, course_id: int, mode: Literal["read", "write"],
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep): ...   # sleep injectable for tests
    def get(self, path: str, params=None) -> Any              # JSON; follows Link pagination, returns full list
    def get_one(self, path: str, params=None) -> Any
    def post(self, path: str, data=None, json=None) -> Any
    def put(self, path: str, data=None, json=None) -> Any
    def delete(self, path: str, params=None) -> Any
    def upload_file(self, folder_path: str, name: str, content: bytes,
                    on_duplicate: Literal["overwrite"] = "overwrite",
                    on_chunk: Callable[[int], None] | None = None) -> dict   # 3-step upload
    def download(self, url: str, on_chunk: Callable[[int], None] | None = None) -> bytes
```

`on_chunk(n)` is observation only (progress): it gets the size of each new piece of the
download body, or of the upload content as step 2 sends it. Upload never re-reports bytes on a
retry; a download attempt that fails mid-body and is retried has already reported its chunks, so
the display may run ahead (display only).
Requests, bodies and results are identical with and without it.

- Every call checks `(method, path)` against `remote/allowlist.py` before any
  network I/O, and raises `ForbiddenEndpoint` if it isn't listed. `mode="read"`
  allows only GET.
- Rate limiting: reads `X-Rate-Limit-Remaining`; sleeps when it drops below
  50. Retries (exponential backoff, max 5): throttling (403 "Rate Limit
  Exceeded", and 429 honouring a capped `Retry-After`) for every method;
  5xx and network errors **only for GET and DELETE**. A POST or PUT that gets
  a 5xx is sent exactly once and raises `CanvasAPIError`, so a retry can never
  duplicate a create.
- Paths are normalised before matching (decoded once; query, fragment, `..`,
  `.`, empty segments, encoded `/` and double encoding are refused; one
  trailing slash dropped); the normalised path is the one sent. Absolute URLs
  (pagination `next` links, upload confirm) must be on the client's own
  origin under `/api/v1` and are re-checked like any other call.
- Any `_method` key (any case) in `data`, `json`, `params` or a URL query is
  refused (Rails method override).
- Denied names (`submissions`, `quizzes`, `enrollments`, ...) are matched
  only in resource positions (top level, or right after `/<parent>/<id>/`),
  so a page slug like `/pages/quizzes` is fine.
- **Course lock for global ids.** Before any `PUT`/`DELETE /files/N` the
  client does `GET /files/N` then `GET /folders/<folder_id>`; before any
  non-GET under `/folders/N` it does `GET /folders/N`. It requires
  `context_type == "Course"` and `context_id == course_id`, else
  `ForbiddenEndpoint` before the write (so a student's submission attachment,
  which lives in a user folder, is refused).
- Upload: step 1 is an allowlisted `POST`; step 2 posts multipart to the
  server-given `upload_url` with no credentials (https; a Canvas-origin `upload_url` is refused)
  and no redirect following; step 3 is `GET /files/\d+/create_success` on the
  Canvas origin (allowlisted). `download(url)`: on the Canvas host only
  `/files/\d+/download` or `/courses/{c}/files/\d+/download` (with token);
  other hosts must be https and never receive the token; redirects are
  followed manually (max 5) and re-checked.
- Tests inject `transport=FakeCanvas(...)` (§12). No test reaches the network.

```python
# remote/allowlist.py
ALLOWED: list[tuple[str, str]]   # (METHOD, path regex anchored at both ends)
```

The initial list (paths relative to `/api/v1`, `{c}` = course id):

```
GET    /courses/{c}  /courses/{c}/(pages|assignments|assignment_groups|discussion_topics|
       files|folders|modules|sections|groups|group_categories|users|enrollments)(/[^/]+)*
       /courses/{c}/late_policy
GET    /folders/\d+(/[^/]+)*  /files/\d+  /files/\d+/create_success  /users/self
POST   /courses/{c}/pages  /courses/{c}/assignments  /courses/{c}/assignment_groups
       /courses/{c}/discussion_topics  /courses/{c}/modules  /courses/{c}/modules/\d+/items
       /courses/{c}/assignments/\d+/overrides  /courses/{c}/files  /folders/\d+/files
       /courses/{c}/folders
PUT    /courses/{c}/pages/[^/]+  /courses/{c}/assignments/\d+  /courses/{c}/assignments/\d+/overrides/\d+
       /courses/{c}/discussion_topics/\d+  /courses/{c}/modules/\d+  /courses/{c}/modules/\d+/items/\d+
       /files/\d+  /courses/{c}/modules/\d+/assignment_overrides (if module overrides are supported)
DELETE /courses/{c}/pages/[^/]+  /courses/{c}/assignments/\d+  /courses/{c}/assignments/\d+/overrides/\d+
       /courses/{c}/modules/\d+  /courses/{c}/modules/\d+/items/\d+  /files/\d+
       /courses/{c}/discussion_topics/\d+  (announcements; the guard refuses any with replies first)
```

Assignment groups are created, never deleted, so no group `DELETE` is allowed.

**Course lock.** `CanvasClient` is constructed for one `course_id`, and
`{c}` in the allowlist matches only that id, so a client can't touch another
course. Integration tests and experiments also refuse to construct a write
client unless `course_id == CANVAS_SANDBOX_COURSE`.

Never allowed in any mode: any write under `.../submissions`, any
`DELETE /courses/{c}` (deleting or concluding the course),
any write to a topic's entries or replies (`.../discussion_topics/\d+/entries...`),
`.../assignment_groups/\d+` DELETE,
quizzes, enrollments writes. `tests/test_allowlist.py` contains a list of
forbidden calls that must stay forbidden.

## 8. Remote readers and writers (`remote/<type>.py`)

Each type module exposes:

```python
def read(client: CanvasClient, ctx: FetchContext) -> dict[str, CanvasObject] | list[Module] | ...
def create(client, obj, ctx: ApplyContext) -> int | str          # returns new canvas_id
def update(client, before, after, ctx: ApplyContext) -> None     # only changed fields are sent
def delete(client, obj, ctx: ApplyContext) -> None               # goes through guard (§10)
def preflight(client, before, after, ctx: ApplyContext) -> None # optional, read-only
```

`preflight` is optional: `apply` calls it for every non-delete operation before the first
write, so a writer can refuse (e.g. an override naming an unknown section) without a partial
push. The assignments writer writes overrides inside the assignment's own `create`/`update`,
one call per changed override (`plan.assignments.diff_overrides`), matched to live overrides
by target, never touching `noop_id` overrides.

```python
@dataclass
class FetchContext:
    config: CourseConfig
    tz: ZoneInfo
    bodies: Bodies
    previous: Course | None          # last canvas/main tree, for body reuse and file hashes
    roster: RosterCache
    ignore: IgnoreRules
    blob_store: BlobStore            # where downloaded file contents go (§11)
    wrapper_pages: frozenset[str] = frozenset()  # stable_link wrapper page slugs; set by fetch_course, kept out of pages/

@dataclass
class ApplyContext:
    config: CourseConfig
    tz: ZoneInfo
    roster: RosterCache
    ids: dict[ObjectKey, int | str]  # filled in as creates happen; used to render links
    guard: SubmissionGuard
    blobs: BlobStore
    bodies: Bodies                   # default empty; writers record (path, md, returned html)
    progress: Progress               # default NullProgress; reporting only (§1a)
    upload_total: int = 0            # bytes the push will upload (files.upload_bytes); display only
    upload_done: int = 0             # cumulative uploaded bytes, advanced by files._upload
```

`remote/modules.py`: `read(client, ctx, *, paths: Mapping[tuple[Kind, int | str], str] | None = None) -> list[Module]`.
`paths` maps (kind, id) to the ref a module item uses: pages by Canvas `page_url` slug (module items carry no page id), assignments by assignment id, files by file id; values are `syllabus`, `hw1`, `lectures/01.pdf` (no folder or extension; files relative to `files/`). `fetch_course` builds it from the already-read pages, assignments and files, so it must read those before modules. With `paths=None` the reader derives it from `ctx.previous`. Targets absent from the map become `unmanaged` items (section 4). GET only.

`remote/roster.py`: `read(client, ctx, *, aliases: Mapping[str, str] | None = None) -> RosterCache`
(not `Roster`: `Roster` comes from the tracked `roster.yaml`). Refs follow `student_ref`
(`login_id`, `sis:<id>`, or alias via `aliases`, alias -> login, from the untracked
`roster-aliases.yaml`; `load_aliases(root)`). Active students only, plus the Student View test student (second `GET /users?enrollment_type[]=student_view`) under the reserved ref `test-student` in every mode (it has no login/SIS id); a real student whose ref is `test-student` raises `ValidationError` (ambiguous ref), and several test students are left out with a warning. `SubmissionGuard` resolves `test-student` the same way when counting students kept by an override. Users without a usable
ref are skipped; duplicate refs or section names raise `ValidationError` (never naming a student). Alias lookup matches logins case-insensitively; an alias matching no student gets a one-line stderr warning (alias name only). Groups are limited to `ctx.previous.roster.groups_category` when known (a missing category warns and gives no groups); otherwise all groups, where names used in several categories are left out with a warning instead of failing. Warnings are one line each, printed with `rich` on stderr. `read` does no
file I/O; `fetch_course` calls `write_cache(root, cache)` / `load_cache(root)`
(`.canvas/roster-cache.json`).

`remote/assignments.py`: `read(client, ctx) -> dict[str, CanvasObject]` (tree path -> `Assignment`), GET only: `/assignment_groups` (id -> `group` name) and `/assignments?include[]=overrides&override_assignment_dates=false`. Paths: previous path matched by `canvas_id`, else `assignments/<slug of name>.md` with `-2`, `-3` (new ones in Canvas id order); `.canvasignore`d paths are dropped. Quiz, discussion, external-tool and attendance assignments are not mirrored. Overrides resolve through `ctx.roster`: students by `ref_for`, sections/groups by name; anything missing from the cache becomes `unknown:<canvas id>` (students, groups, sections) with a one-line warning, never dropped. An ad hoc student set keeps its `title` unless it is Canvas's automatic `N students`. With `only_visible_to_overrides` the base dates are not read. Mastery-path (`noop_id`) overrides are not mirrored. Bodies: `ctx.bodies.matches(path, html)` reuses the previous body and format; else a previous `body_format: html` keeps the raw HTML; else `html_to_md`. Signature `read(client, ctx, *, paths: Mapping[tuple[Kind, int | str], str] | None = None)`: `paths` maps (kind, id) to tree paths (pages by url slug, other kinds by id) and is used for link rewriting instead of `ctx.previous` (this read's own assignments are added where absent); `None` derives it from `ctx.previous` plus this read's assignments. Two overrides sharing a student raise `ValidationError` (path only, no names); any other invalid assignment raises a generic path-only `ValidationError`; an override with no usable target (e.g. `student_ids` with no integers) is skipped with a warning. Collisions of new paths are checked case-insensitively.

`remote/fetch.py`:

```python
def fetch_course(client: CanvasClient, ctx: FetchContext, *, root: Path | None = None,
                 progress: Progress | None = None) -> Course
```

calls roster → files → pages → assignments → announcements → modules (files
first, so that later readers can turn file URLs into paths). Objects matched
by `.canvasignore` are dropped. Tree paths for new remote objects: `slugify(title)`,
with `-2`, `-3`, ... on collision. Existing objects keep their path from
`previous` (matched by `canvas_id`).

**Pages and announcements readers** (`remote/pages.py`, `remote/announcements.py`;
helpers in `remote/paths.py`). GET only.

```python
def read(client, ctx, *, paths: Mapping[tuple[Kind, int | str], str] | None = None) -> dict[str, CanvasObject]
def assign_paths(client, ctx) -> dict[str, str]   # pages: url slug -> tree path (list + rename probes, no bodies)
def assign_paths(client, ctx) -> dict[int, str]   # announcements and assignments: id -> tree path (one list call)
```

- `paths` has the same type and keys as `modules.read` (pages by url slug, assignments,
  files and announcements by id; value = tree path). `fetch_course` does an id/path
  pre-pass (list calls only; `assign_paths` in `pages`, `announcements` and `assignments`) and passes
  the same complete map to every reader. When given, links in bodies resolve through it
  alone. When `None`, they resolve through `ctx.previous` plus the objects of the kind
  being read; previous objects of that kind that no longer exist remotely are dropped.
- `read` returns objects keyed by tree path (it must choose paths to give `html_to_md` a
  link context). `Page.canvas_id` is the current Canvas url slug (module items and links use it);
  `Page.page_id` is the stable numeric id (tracked frontmatter key right after `canvas_id`,
  optional on load, so files without it round-trip unchanged until a fetch adds it).
- Path assignment: objects in `ctx.previous` keep their path, matched by `canvas_id`.
  Pages are matched by `page_id` first; a previous page with a `page_id` never matches by
  slug (the slug may now belong to another page), so a page whose `page_id` is gone from
  Canvas is simply absent. Previous pages without `page_id` (files from before it existed)
  match by slug, else through Canvas's old-slug redirect compared by `page_id`.
  New objects (ascending Canvas id) get `<folder>/<slugify(title)>.md`, then `-2`, `-3`
  on collision with already assigned paths (compared case-insensitively). Only
  matched objects see their previous body and `body_format`; new ones never do.
- `slugify(title)`: NFKD, drop non-ASCII, lowercase, runs of non-alphanumerics become `-`,
  strip `-`, first 80 characters, strip `-` again, `untitled` if empty (one rule for pages,
  assignments and announcements, all through `remote/paths.py`;
  `unique_path(folder, title, taken)` adds the suffix).
- `previous_objects(ctx, kind)`: tree path -> previous object of that kind.
  `link_context(ctx, from_path, read, paths=None)` builds the `LinkContext`.
  `read_body(...)`: previous object with `body_format: html` keeps the HTML verbatim;
  else if `ctx.bodies.matches(path, html)` (Bodies are keyed by tree path) the previous
  Markdown is reused; else an empty body is `""`; else `html_to_md`. Results go through
  `normalize_body`.

## 9. Plan and apply

```python
# plan/core.py
class Action(StrEnum):
    CREATE="create"; UPDATE="update"; DELETE="delete"; UNPUBLISH="unpublish"
    UPLOAD="upload"; REORDER="reorder"

class RiskKind(StrEnum):
    HAS_SUBMISSIONS="has_submissions"; GRADING_CHANGE="grading_change"
    LATE_POLICY_REGRADE="late_policy_regrade"; ACCESS_REMOVED="access_removed"
    POSTED_ANNOUNCEMENT="posted_announcement"; FILE_ID_CHANGE="file_id_change"
    NOTIFIES_STUDENTS="notifies_students"   # announcement posted now: needs --confirm-notify

@dataclass(frozen=True)
class Risk:
    kind: RiskKind
    message: str
    needs_confirm: str | None       # flag name required to proceed, e.g. "--confirm-grading-change"

@dataclass(frozen=True)
class Operation:
    key: ObjectKey
    action: Action
    before: CanvasObject | None
    after: CanvasObject | None
    changes: dict[str, tuple[Any, Any]]   # field -> (old, new), for display
    risks: tuple[Risk, ...] = ()

@dataclass
class Plan:
    ops: list[Operation]            # in apply order (below)
    def render(self) -> rich.console.RenderableType
    def is_empty(self) -> bool

def diff(base: Course, target: Course) -> Plan     # base = canvas/main tree, target = HEAD tree
```

Each `plan/<type>.py` exposes `diff_type(base: Course, target: Course) -> list[Operation]`.
`core.diff` concatenates them in apply order: file uploads/updates → pages →
assignment groups → assignments (+ overrides) → announcements → modules →
module items → deletions in reverse order. Differs mark risks from what they
can see statically. The guard (§10) adds live risks at apply time.

```python
# apply.py
@dataclass
class ApplyResult:
    done: list[Operation]
    failed: Operation | None
    error: Exception | None
    new_ids: dict[ObjectKey, int | str]        # to write back into the tree

def apply(plan: Plan, client: CanvasClient, ctx: ApplyContext, *, confirmed: set[str],
          writers: Mapping[Kind, Writer] | None = None,
          progress: Progress | None = None, phase: str = "pushing") -> ApplyResult
```

`apply` reports progress only: `progress.phase(phase, len(plan.ops))`, then per operation
`advance(0, label="[i/N] <action> <path>")` before and `advance(1, label=same)` after it (the
pre-flight pass is silent). It never changes requests, order or stop-at-first-failure. `files._upload`
calls `progress.bytes(upload_done, upload_total)` after each upload (and per chunk while the file is sent).
Push passes one renderer to the first `apply`, the second pass (`phase="relinking"`) and the post-push
fetch; `canvas push` takes `--quiet`.

`apply` stops at the first failure and returns what it did so far (`done`,
`failed`, `error`, and `new_ids` of objects already created; `ctx.ids` is
filled as creates happen). It never retries a write. Before the first write it
raises `GuardBlocked` if any `Risk.needs_confirm` flag is not in `confirmed`
(the bare flag, or `"<flag> <tree path>"` for a single object; see
`plan.core.unconfirmed_risks`). Assignment operations also go through
`ctx.guard.assert_allowed` **twice**: a pre-flight pass over every guarded
operation before the first write (a refusal raises `GuardBlocked` with nothing
written), then again immediately before each guarded write, for live state.
`assert_allowed` must therefore be idempotent. An operation is guarded
(`apply.needs_guard`) if its key kind is ASSIGNMENT, if it is an ANNOUNCEMENT CREATE or UPDATE (the
guard re-derives the notify-students risk from the op and a clock, with no
network call, so `--confirm-notify` holds even if the differ omitted the static
risk), or if `Operation.touches_assignment`
is set; module differs set it on ops that change `published` on, or add or
remove, an item whose content is an assignment. A `GuardBlocked` in the
just-in-time pass is returned in `ApplyResult.error` (with `done`/`failed`), not
raised; the push CLI must report it as a stop, not a crash.

**Plug-in interface.** Type beads edit only their own files:
- differs: `plan/<type>.py` `diff_type(base, target)`, listed in
  `plan.core.DIFFER_MODULES` (apply order); `core.diff` moves every DELETE to
  the end in reverse order and drops operations under `.canvas/`;
  `plan.core.changes_between(before, after)` helps build `Operation.changes`.
- writers: `remote/<type>.py` (`create`/`update`/`delete`, section 8), found by
  `op.key.kind` via `apply.WRITER_MODULES`. CREATE and UPLOAD-without-`before`
  call `create(after)`; UPDATE, UNPUBLISH, REORDER and UPLOAD-with-`before` call
  `update(before, after)`; DELETE calls `delete(before)`.
- Differs must emit a same-key replacement (a page rename that keeps its
  slug, a file replaced at the same path) as UPDATE or UPLOAD-with-`before`,
  never as DELETE + CREATE, because deletes run last.
- A cleared value is `(old, None)` in `Operation.changes`; the writer sends an
  explicit null for it.
- Assignments (`plan/assignments.py`): matched by `canvas_id`, else by path when the id was
  stripped. An id-less file at the path of a base assignment matches it by path and updates it (never a delete + create, so submissions are kept); two target files with one `canvas_id` raise `ValidationError` naming both paths. A target `canvas_id` absent from base yields no op (deleted or no longer mirrored
  on Canvas; never re-created). Groups are `AssignmentGroup` CREATE ops keyed
  `assignments#group:<name>` (Kind.ASSIGNMENT), emitted before the assignments; the writer
  reuses a same-named Canvas group and refuses duplicate names; groups are never deleted.
  Override changes ride on the assignment's own UPDATE in `changes["overrides"]` /
  `["assign_to_overrides_only"]` (never bare `Override` ops); the writer never sends
  `assignment_overrides` and, until orx.9, the differ raises `ValidationError` at plan time for such a change (so nothing is written) and the writer refuses again. Static risk:
  GRADING_CHANGE. LATE_POLICY_REGRADE and ACCESS_REMOVED come from the guard at apply time.
- Modules are matched by `canvas_id` first, then by `modules.yaml#<name>` key
  (keys of repeated names are positional); that is the modules differ's job,
  core does not care how an operation's key was chosen.
- Module operations (`plan/modules.py`, `remote/modules.py`). Module ops use key
  `modules.yaml#<name>` (target key; base key for deletes), `before` the base `Module`,
  `after` a `PlacedModule` (a `Module` plus `place`, `pred_id`, `pred_path`). Item ops use
  key `modules.yaml#<name>/items[<j>]` (`j` = index in the target module, base index for
  deletes) with `after` a `PlacedItem` (a `ModuleItem` plus `module_path`, `module_id`,
  `from_module_id`, `content_path`, `content_id`, placement). `apply` puts a created item's
  id in `ctx.ids` under that key, so **push must write item ids back to
  `modules.yaml` by the same key** (module ids are under the module key). Order is set
  relative to a predecessor (`place`/`pred_*`), never an absolute position: deletes run last
  and Canvas positions shift. Only items outside the longest already-ordered run are moved.
  Writers send JSON bodies (`{"module": {...}}`, `{"module_item": {...}}`) and look the
  predecessor up with a live GET of the module (or item) list. New modules are created
  unpublished and then published by a PUT; the new id is put in `ctx.ids` right after the POST. Page/assignment item titles are never sent. A local module delete never removes a module that still holds `unmanaged` items on Canvas: its managed items are deleted, the module stays, with a one-line warning. A hand-written `unmanaged` entry that carries a managed item's `canvas_id` is ignored (item kept) with a warning. The pages writer must return the str slug as its id (`_content_id` relies on it).

**Pages and announcements writers** (`plan/pages.py`, `plan/announcements.py`; `remote/pages.py`, `remote/announcements.py`). Both differs pair by `canvas_id`, then by path for a target without one (pages: by `page_id` first when both sides have one, and never by slug when both have different `page_id`s; `page_id` is excluded from field changes); a same-id file at a new path with no other change gives no operation. `after` is a `PlacedPage` / `PlacedAnnouncement` (the model plus `key_path`), which the writer uses to key `ctx.ids` and `ctx.bodies`. `published: None` on a page never produces a change; a page create uses `course.yaml` `defaults.published`. Writers send JSON (`{"wiki_page": {...}}`; topic fields at top level with `is_announcement: true`), only changed fields, null for a cleared date, and render Markdown with `md_to_html` using links resolved through `ctx.ids` (links to objects created later in the same push stay as written until push renders again). After each body write they call `ctx.bodies.record(key_path, md, html)` with the HTML in Canvas's response (`body` / `message`); `body_format: html` bodies are not recorded. **Page rename:** Canvas changes the slug when the title changes; `update` puts the new slug in `ctx.ids[key]` and `apply` reports any id that changed during an UPDATE in `ApplyResult.new_ids`, so push writes the new `canvas_id` back to the page file. **Page identity:** before an UPDATE or DELETE of a page that has a `page_id`, the writer GETs its slug and refuses (`CanvasSyncError`, nothing sent) unless that page's `page_id` matches, so a reused slug is never written to. Pages without a `page_id` are addressed by slug unverified. `apply` reports only `canvas_id`, so a page created by push gets its `page_id` from the next fetch (one-time diff, like every file written before this field existed). Announcements: a deleted file is a DELETE (a posted one carries the `POSTED_ANNOUNCEMENT` warning, no flag); `delete()` sends `DELETE /courses/{c}/discussion_topics/{id}`. The guard (section 10) first GETs the topic and refuses the whole push, before any write, if `discussion_subentry_count` is missing, not an integer or above 0 (missing: `could not confirm it has no replies`) (any reply counts, the instructor's too; a 404 topic is skipped): `<path>: has N replies; announcements with replies are never deleted (set published: false to hide it)`. `needs_guard` is true for announcement DELETEs. Push passes the ids of announcements it deletes to `backup(client, config, assignment_ids, announcement_ids)`, which stores each topic's JSON under `"announcements"`. `push --no-delete` swaps an announcement DELETE for the UNPUBLISH from `plan.announcements.unpublish_instead` (nothing if already unpublished); a create, or an update that makes it posted now, carries `NOTIFIES_STUDENTS` (`--confirm-notify`); editing an already-posted one carries the `POSTED_ANNOUNCEMENT` warning.

**Files differ and writer** (`plan/files.py`, `remote/files.py`). Paired by tree path. A new path is a CREATE (upload; its `canvas_id` is ignored), a path gone from the target is a DELETE (nothing if the base entry has no id), a changed `sha256` is an UPLOAD with `before` (one upload with `on_duplicate=overwrite`; carries the informational `FILE_ID_CHANGE` risk, no flag), and a changed effective setting alone is an UPDATE (`PUT /files/<id>`, id kept). A moved path (same `canvas_id`, old path gone) raises `ValidationError`. `before`/`after` are `PlacedFile` (a `FileEntry` plus `key_path` and the *effective* settings, because the entry holds only overrides). Canvas gives an overwriting upload a new id and itself repoints module items and rewrites in-course body links (adding a `verifier` query); the writer sends nothing for them. It records the new id in `ctx.ids` (apply reports it in `new_ids`) and sends a settings `PUT` after an upload only if the response differs from the wanted settings. `render.links.from_canvas_url` drops `verifier=` from file links so such a rewrite is not a Markdown edit (`body_format: html` bodies keep Canvas's HTML verbatim and do show the new id). Safety: every write to an existing file first GETs it and refuses (`StaleRemote`/`CanvasSyncError`, nothing sent) unless Canvas returns the same id (`GET /files/<old id>` returns the current file of a replacement chain), the file's folder is `context_type=Course` of this course, and its folder and name match the tree path; a new file is refused if Canvas already has that name in its folder (overwrite would replace an unknown file). Content comes from the blob store, else the working tree file, checked against `sha256`. `preflight` (and `preflight_delete`, which `apply` calls for DELETE ops of writers that define it) does these checks before the first write, so a refused delete leaves the push unstarted. Deleting more than 5 files, or every file of the course (2+), puts a `FILES_DELETED` risk on each delete (`--confirm-delete-files`). **Existing repos get a one-time diff on the next fetch**: `verifier=` is no longer kept in file links in Markdown bodies.

```python
# errors.py
class CanvasSyncError(Exception)
class ConfigError, ValidationError, ForbiddenEndpoint, GuardBlocked, StaleRemote,
      UnresolvedConflicts, NotFastForward, DirtyTree, CanvasAPIError(status, body)
```

The CLI maps `CanvasSyncError` subclasses to a one-line message and exit code
1. Anything else is a bug and shows a traceback.

## 10. Submission safety

Announcement DELETEs: the guard also refuses a live topic that is not an announcement (`is_announcement` not true, or an `assignment_id`/`assignment` present: a graded discussion). The reply check runs at pre-flight and again just before the delete; a reply posted in between is not protected (TOCTOU, accepted).

```python
# remote/guard.py
class SubmissionGuard:
    def __init__(self, client: CanvasClient, config: CourseConfig): ...
    def check(self, op: Operation) -> list[Risk]
        # re-fetches the assignment live: has_submitted_submissions, graded_submissions_exist,
        # late policy; for override removals, which removed students have submitted
    def assert_allowed(self, op: Operation, confirmed: set[str]) -> None   # raises GuardBlocked
```

Hard rules, which `confirmed` can't override:
- `DELETE` on an assignment with any submission → `GuardBlocked`. "Has submissions" is
  deliberately broad: `has_submitted_submissions`/`graded_submissions_exist`, or any
  submission (fetched with `include[]=submission_comments`) with a submitted state, score,
  grade, excused, comment, attempt, submission_type, body, url or attachment. The differ
  cannot know about submissions, so it emits a plain `DELETE` and this block is what
  protects them: `apply` raises `GuardBlocked` in its pre-flight pass, before any write,
  and the push CLI reports it as a refusal (restore the file, or add it to `.canvasignore`
  and fetch). There is no UNPUBLISH fallback: Canvas refuses to unpublish an assignment
  with submissions, and the guard hard-blocks it.
- Changing `group_category` with submissions → `GuardBlocked`.
- Any assignment group deletion → `GuardBlocked` (also not in the allowlist).

Rules that need confirmation: `GRADING_CHANGE` (points, grading_type),
`LATE_POLICY_REGRADE`, `ACCESS_REMOVED`, `NOTIFIES_STUDENTS`.

```python
# remote/backup.py
def backup(client: CanvasClient, config: CourseConfig, assignment_ids: Iterable[int]) -> Path
    # ~/.canvas-sync/backups/<course_id>/<UTC timestamp>.json : assignment JSON, overrides,
    # submissions (metadata, score, grade, comments), via GET only. Returns the file path.
```

`push` calls `backup` for every assignment touched by the plan, before the
first write. It aborts if the backup fails: `backup` raises
`remote.backup.BackupError` (a `CanvasSyncError`) on any failure, including a
backup location inside a course repo (a parent holding `course.yaml` or `.canvas/`).
The file is mode 0600 in a 0700 directory and is never logged.

Guard details: `SubmissionGuard.__init__` also takes an optional keyword-only
`now` (clock, for tests). `check` returns live-derived risks only; `assert_allowed`
enforces `op.risks` plus the live ones, using the same flag matching as
`plan.core.unconfirmed_risks`, and fails closed (`GuardBlocked`) if live state cannot
be read. Flags: `--confirm-grading-change` (GRADING_CHANGE, LATE_POLICY_REGRADE),
`--confirm-access-removal` (ACCESS_REMOVED), `--confirm-notify` (NOTIFIES_STUDENTS).
Hard blocks also cover: unpublishing an assignment that has submissions (Canvas
refuses). Assignment groups are recognised by an `Operation` whose before/after
object's class is named `AssignmentGroup` (there is no `Kind` for groups; orx.4 **must**
name its class exactly that and write `group_category` into `Operation.changes`). Group-category and submission-type changes
are read from `Operation.changes` keys (`group_category`, `submission_types`).

## 11. Git, snapshots, blobs

```python
# gitops.py   (subprocess `git`; never changes the working tree unless the name says so)
REMOTE_REF = "refs/remotes/canvas/main"
def repo_root(start: Path) -> Path
def head_commit(root) -> str | None
def ref_commit(root, ref=REMOTE_REF) -> str | None
def config_values(root, key: str) -> list[str]                       # git config --get-all; [] if unset
def write_tree(root, files: Mapping[str, bytes | BlobRef]) -> str     # hash-object + mktree, nested
def commit_tree(root, tree: str, parents: list[str], message: str) -> str
def update_ref(root, ref: str, new: str, old: str | None) -> None    # compare-and-swap
def is_ancestor(root, a: str, b: str) -> bool
def unmerged_paths(root) -> list[str]
def conflict_marker_paths(root) -> list[str]     # tracked text files containing <<<<<<< / >>>>>>>
def is_clean(root) -> bool
def read_tree_files(root, commit: str, paths: Collection[str] | None = None) -> dict[str, bytes]  # only `paths` when given
def load_course_at(root, commit: str, skip_files: Callable[[str], bool] | None = None) -> Course
    # load_tree over a commit. files/** blobs are NOT materialised: their sha256 comes from
    # .git/canvas-sha256-cache.json (keyed by git blob id; a miss streams that blob once;
    # corrupt/missing cache = recompute). skip_files(tree path) omits files (build_plan passes
    # the .canvasignore matcher). Same Course as loading the extracted tree.
def merge(root, ref=REMOTE_REF, rebase=False) -> int        # runs git merge/rebase in the work tree; returns exit code
def fast_forward(root, ref=REMOTE_REF) -> bool             # git merge --ff-only; False if not possible
def merge_with_output(root, ref=REMOTE_REF, rebase=False) -> tuple[int, str]  # merge + git's one-line message
def ahead_behind(root, ref=REMOTE_REF) -> tuple[int, int]   # (HEAD-only, ref-only) commit counts
def changed_paths(root) -> list[str]                        # tracked files with staged/unstaged changes
def record_fetch_time(root, when_iso: str) -> None          # run_fetch writes the fetch start time
def last_fetch_time(root) -> str | None                     # .git/canvas-last-fetch, else canvas/main commit time
```

**Plan for push and diff.** `commands/diff.py: build_plan(root, ignore=None, *, head=None,
main=None) -> PlanTrees(plan, base, target)` is offline: it loads `canvas/main` and HEAD with
`load_course_at`, drops everything `.canvasignore` matches (default: the file as committed at
HEAD) from both trees, and returns `plan.core.diff(base, target)` with the two filtered trees.
`canvas diff`/`status` print/list `.plan`; `push` calls the same function, so the plans are
identical (it raises `CanvasSyncError` when canvas/main or HEAD is missing).
`canvas status` reports the remote-moved check from
GET list calls (pages, assignments, announcements) whose `updated_at` is later than
`last_fetch_time`; modules and files are not part of this cheap check.

```python
# snapshot.py
def snapshot(root: Path, course: Course, bodies: Bodies, blobs: BlobStore, message: str,
             extra_parent: str | None = None) -> str | None
    # dump_tree + bodies.dump() at .canvas/bodies.json + blobs -> tree;
    # if tree == tree of current canvas/main and extra_parent is None, return None;
    # else commit with parents [current canvas/main, extra_parent?] and update_ref (compare-and-swap).
    # push passes extra_parent=HEAD so canvas/main descends from the pushed commit.
```

Implementation notes (fixed in 2zk.6):

- Trees are built in a temporary `GIT_INDEX_FILE`; the user's index and work
  tree are never touched. Only `merge` and `fast_forward` change the work tree.
- `update_ref` raises `gitops.RefMoved` (a `GitError`, a `CanvasSyncError`) when
  the ref is not at `old` (`None` = must not exist); other failures raise `GitError`. `gitops.BlobRef` lives in
  `gitops.py`; it is resolved from `.git/canvas-blobs/` (the common git dir).
- `snapshot` writes a `BlobRef` for every `files_meta.files` entry with a
  `sha256`. If the blob is missing from the store it is recovered from the
  previous canvas/main tree when the hash matches, else snapshot raises and
  nothing is written.
- **course.yaml.** It stays in the snapshot tree (so `load_course_at` works),
  but `dump_tree` output is only used when needed. If the previous canvas/main
  (on the first snapshot: the user's HEAD) has a `course.yaml` that parses to a
  config equal to `course.config`, its exact bytes are reused, so a comment-only
  user edit never makes an unchanged Course produce a commit. A merge of canvas/main therefore
  never shows a spurious course.yaml diff or drops the user's comments. If the
  parsed config differs, the canonical dump is used.
- `merge` passes `--allow-unrelated-histories` (the first fetch makes a root
  commit). `is_clean` ignores untracked files.
- `IgnoreRules` also matches a Markdown path with `.md` dropped, so
  `pages/scratch` ignores `pages/scratch.md`.

`BlobStore` (in `snapshot.py`): `put(content) -> sha256`, `get(sha256) ->
bytes`, `path_for(sha256)`. It lives in `.git/canvas-blobs/` and is shared by
fetch (downloads) and apply (uploads). Files in the tree are real git blobs.
`BlobStore` only avoids downloading the same file again.
The files reader also keeps `.git/canvas-blobs/files-index.json` (`{file id: {updated_at, size, sha256}}`, written atomically; local cache, losing it only costs re-downloads) to skip unchanged downloads.

```python
# ignore.py
class IgnoreRules:
    @classmethod
    def load(cls, root: Path) -> "IgnoreRules"   # .canvasignore, gitignore-style globs over tree paths
    def ignored(self, path: str) -> bool
    def add(self, path: str) -> None             # used when an assignment can't be deleted
```

Commit messages on `canvas/main`: `canvas fetch: <n> changed` or
`canvas push: <n> operations`. After a push the user's branch is
fast-forwarded to `canvas/main`, or, when HEAD has files the snapshot has no place for
(`.gitignore`, `.canvasignore`, README, ignored objects) or files whose parsed content equals
the snapshot's (user comments/formatting), to a merge commit with parents HEAD and canvas/main
whose tree is the snapshot with those files restored from HEAD
(`gitops.tree_with_carried_files`). `canvas/main` is an ancestor of the branch either way.
If the fast-forward fails, the target commit is kept at `refs/canvas/pushed`. The unexpected-
difference check runs before canvas/main is moved. There's no separate write-back commit.

`plan.diff` and `validate` ignore every path under `.canvas/`.

**Remote helper** (`remote_helper.py`, console script `git-remote-canvas`): speaks the git
remote-helper protocol (capabilities `option`, `fetch`, `push`); `list` calls `run_fetch`,
`push` calls `run_push(yes=True)`; no other logic. stdout is protocol only, messages go to
stderr. See SPEC.md "Native git".

## 12. Testing

- `tests/fake_canvas/`: `FakeCanvas(httpx.BaseTransport)` keeps courses,
  pages, assignments (with `submissions` you can seed), overrides,
  discussion topics, files and folders (with the replacement-chain behaviour
  from SPEC.md, configurable), modules and items, sections, groups and users
  in memory. It implements the endpoints in §7 with Canvas-shaped JSON
  (fixtures in `tests/fixtures/canvas/`), pagination via `Link` headers, and
  HTML sanitizing that is stable but not the identity (so the round-trip code
  is exercised). It records every request in `fake.log`.
- Each resource lives in its own module (`tests/fake_canvas/<resource>.py`),
  registered by `core.py` from the start. Reader beads add GET behaviour,
  and writer beads add POST/PUT/DELETE behaviour in that module only. A
  module's `register(fake)` calls `fake.route(method, regex, handler)`
  (`{c}` in the regex is the course id; the regex is full-matched against the
  decoded path relative to `/api/v1`; `api=False` routes match raw non-API paths on
  any host, for downloads; a non-GET outside `/api/v1/` is refused unless the
  route has `upload_target=True`, as for upload step 2). A handler takes a `Req`
  (`.params`, `.body`, `.match`) and returns a list (paginated by the fake), a
  JSON value or an `httpx.Response`, or raises `CanvasError(status, msg)`.
  Module routes override core defaults. Modules keep data in
  `fake.state("<name>")`, take ids from `fake.next_id()` and sanitize HTML
  with `fake.sanitize()`.
- Core helpers: `fake.client(mode)` (a `CanvasClient` on the fake; sleeps go to
  `fake.sleeps`), `add_section/add_user/add_group_category/add_group/
  add_folder/add_file`, `seed_submissions(assignment_id, subs)`,
  `snapshot_submissions()` / `assert_submissions_intact(snap)` (submissions
  live in `fake.submissions` and only seeding writes them), fault injection
  `fail(status, method=, path=, times=, exc=)` and `throttle(times, status=,
  retry_after=)`, `max_per_page` (set small to force pagination),
  `rate_limit_remaining`. `fake.log` holds `LoggedRequest(method, path,
  params, body, request)` with `path` relative to `/api/v1`.
- A non-GET the fake has no route for, or one the allowlist would refuse,
  raises `FakeCanvasError` (an `AssertionError`); an unknown GET answers 404.
- `tests/integration/` runs only with `CANVAS_SANDBOX_URL`,
  `CANVAS_SANDBOX_COURSE`, `CANVAS_TOKEN` set (pytest marker `integration`,
  skipped by default). The safety suite seeds a test student's submissions
  through the sandbox's Student View.

## 13. Explorer UI (`canvas ui`)

What each view is for, with wireframes: UI.md. This section fixes the stack,
routes, module layout and the read-only guarantees.

**Stack.** `http.server` (stdlib `ThreadingHTTPServer`) plus server-rendered
HTML built from Python functions and f-strings, one static CSS file, no
JavaScript, no build step, **no new runtime dependency** (no jinja2: the pages
are small tables and lists, and `html.escape` through one helper is enough).
Markdown bodies render with `markdown-it-py`, already a dependency.

**Read-only rules** (hold for all of `src/canvas_sync/ui/` and
`commands/ui.py`; tested):
- Never builds a `CanvasClient`, never reads a token, never touches the
  network. Binds `127.0.0.1` only (not configurable); no CORS headers.
- Never writes to the working tree, the index, refs, git objects, `.canvas/`
  or Canvas. The one allowed write is a derived cache under `.git`
  (`gitops.load_course_at` keeps `canvas-sha256-cache.json` there, rebuilt
  if missing or corrupt). Only `GET` and `HEAD` are served; any other
  method is `405`.
- Reads the tree through `model.course.load_tree` and `gitops`
  (`load_course_at`, `ahead_behind`, `read_tree_files`, `head_commit`,
  `ref_commit`, `operation_in_progress`, `conflict_marker_paths`,
  `changed_paths`, `last_fetch_time`, the read-only `repo_root`, and the read-only
  `log_commits` / `CommitInfo` (`git --no-optional-locks log --name-only`, mbz.8)) only. No `gitops` function that changes
  refs, the index or the work tree (`update_ref`, `write_tree`,
  `commit_tree`, `merge`, `fast_forward`, `merge_with_output`,
  `record_fetch_time`, ...). The scan also forbids importing `subprocess`, `shutil`,
  `tempfile`, `open()` with a write/append/update mode (or a non-literal mode), and
  `write_text`/`write_bytes`.
- Never shows `.canvas/roster-cache.json` content (real student names).
  Overrides are shown by alias/section/group as written in the tree. Calling
  `validate_tree` is allowed (it reads the cache to check names) but the UI
  shows only `Issue.path` and `Issue.message`; a test asserts that a seeded
  cache name never appears in any page.
- Rejects any request whose `Host` header is not `127.0.0.1` or `localhost`
  (optional `:port`) with `403` (DNS-rebinding guard).
- Does not even rewrite the git index: `gitops.is_clean` and `gitops.changed_paths`
  run `git --no-optional-locks status`.
- Every request reloads from disk: no caching, no file watching.
- A path from a URL is never joined to the file system directly. It is looked
  up as a key of the loaded course (`Course.objects`, which includes the
  `files/` entries); anything else is `404`. Served file bytes come only from
  regular, non-symlink files under the working tree's `files/`.
- All text from the tree goes through `layout.esc`; bodies of
  `body_format: html` objects are shown as escaped source.
- Enforced by `tests/test_ui_readonly.py`: an AST scan of `ui/**` and
  `commands/ui.py` fails on importing `canvas_sync.remote.http`, `httpx`,
  `requests`, `canvas_sync.apply` or `canvas_sync.snapshot`, or on using a
  `gitops` name outside the read allowlist above (the allowlist is a constant
  in the test; widening it is called out in the PR body).

**Command** (`commands/ui.py`, registered in `cli.py`):
`canvas ui [--port N] [--no-open]`. Default port 8765; `--port 0` picks a
free one. Run from inside the repo (uses `gitops.repo_root`). Prints
`Serving <root> at http://127.0.0.1:<port>/ (Ctrl-C to stop)` through `rich`
and opens the browser unless `--no-open`.

**Routes** (all `GET`; unknown route or bad path `404`; internal error `500`
page with a one-line message, never a traceback):

| route | view (module) | bead |
|---|---|---|
| `/` | overview (`views/overview.py`) | mbz.2 |
| `/modules` | modules outline (`views/modules.py`) | mbz.4 |
| `/objects`, `/objects/<kind>` | object lists; kind is `pages`, `assignments`, `announcements`, `files` or `modules` (`views/objects.py`) | mbz.5 |
| `/o/<tree path>` | object detail, e.g. `/o/pages/syllabus.md`, `/o/modules.yaml%23Week%201` (`views/objects.py`) | mbz.5 |
| `/timeline` (`?kind=`) | dated events by week (`views/timeline.py`) | mbz.6 |
| `/files` | files tree (`views/files.py`) | mbz.7 |
| `/files/raw/<path under files/>` | file bytes (`views/files.py`) | mbz.7 |
| `/changes` | pending plan and history (`views/changes.py`) | mbz.8 |
| `/static/ui.css` | stylesheet, the only static file | mbz.2 |

**`/files/raw/<path>` rules** (`views/files.py`, tested). `<path>` (percent-decoded
once by the server) is looked up as `files/<path>` among the loaded course's files
entries (NFC-normalised as a fallback); no match, including `_meta.yaml`, is `404`.
Only then is the file opened: `<root>/files` and every component below it must not be a
symlink, the target must be a regular file whose resolved path is inside the resolved
`<root>/files`; otherwise `404`. The file is then opened with `O_NOFOLLOW` and the
opened descriptor is `fstat`ed: it must be a regular file with `st_nlink == 1` (else `404`)
and at most 100 MB (`MAX_RAW_BYTES`; larger is `413`, nothing is read). Bytes come from the working tree, never the blob store.
Headers: `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none';
style-src 'unsafe-inline'; sandbox`; PNG, JPEG, GIF, WebP and PDF are served inline with their
guessed type; everything else (including SVG and HTML) is
`application/octet-stream` with `Content-Disposition: attachment`.

**Shared page layout** (`ui/layout.py`, created by mbz.2, used by all views):

```python
def esc(s: object) -> str                       # html.escape(str(s), quote=True)
def link(href: str, text: str) -> str           # text escaped, href url-quoted and escaped
def obj_href(path: str) -> str                  # "/o/" + quoted tree path (module keys: "modules.yaml#name")
def badge(text: str, kind: str = "") -> str     # <span class="badge kind">
def table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> str   # cells are already HTML
@dataclass(frozen=True)
class Response:
    status: int
    body: bytes
    content_type: str = "text/html; charset=utf-8"
    headers: tuple[tuple[str, str], ...] = ()
def page(title: str, body: str, *, current: str, config: CourseConfig | None) -> Response
    # full document: nav bar (Overview Modules Objects Timeline Files Changes),
    # `current` highlighted, course name from config (course.yaml has no title, so "course <id>"), link to /static/ui.css
def not_found(msg: str = "not found") -> Response
def error_page(msg: str, status: int = 500) -> Response
```

Arguments to `table` and `page` are HTML the caller already escaped with
`esc`; the helpers never escape twice and never take raw tree text.

**View inputs.** A view is a pure function of its inputs; all I/O goes
through `State`:

```python
# ui/state.py (created by mbz.2)
@dataclass(frozen=True)
class State:                         # built fresh per request by State.load(root)
    root: Path
    course: Course | None            # None if load_tree failed
    load_error: str | None           # one-line message when course is None
    head: str | None                 # gitops.head_commit
    remote: str | None               # gitops.ref_commit (canvas/main); None = never fetched
    @classmethod
    def load(cls, root: Path) -> "State"
    def remote_course(self) -> Course | None     # load_course_at(canvas/main); None when never fetched
    def index(self) -> Index         # ui.index.build_index(course), built lazily once per State
                                     # (one build per request); ValueError if course is None

# every view module:
def render(state: State, path: str, query: Mapping[str, list[str]]) -> Response
    # `path` is what follows the route prefix ("" for /modules, "pages/x.md" for /o/pages/x.md)
```

`server.py` owns: URL parsing (percent-decode once; reject NUL and `..`
components before any lookup), the route dict `{prefix: render}`, building
`State`, turning exceptions into `error_page`, and the server loop. Views
never see the socket. `server.make_server(root, port) -> ThreadingHTTPServer`
returns the bound server (so tests read `server_address`).

**Reference index** (`ui/index.py`, mbz.3; pure: no I/O, no git):

```python
@dataclass(frozen=True)
class Link:
    source: str          # tree path of the referrer ("modules.yaml#<name>" for a module item)
    target: str          # resolved tree path, or the raw relative href when broken
    kind: Literal["link", "image", "module_item"]
    line: int | None     # 1-based line in the body when known
    broken: bool         # no such object or file in the tree

@dataclass(frozen=True)
class Index:
    outbound: dict[str, tuple[Link, ...]]    # source tree path -> its links, document order
    backlinks: dict[str, tuple[Link, ...]]   # target tree path -> links to it (modules included)
    broken: tuple[Link, ...]
    orphans: tuple[str, ...]                 # non-file objects with no backlinks, in no module
    unreferenced_files: tuple[str, ...]      # files/** with no backlinks, in no module

def build_index(course: Course) -> Index
```

Links come from `markdown-it-py` tokens (`link_open`, `image`, and
`href`/`src` in `html_inline`/`html_block`), skipping `http(s)`, `mailto` and
pure `#fragment` hrefs, and are resolved against the object's own path with
the same rule `render.links.to_canvas_url` uses (`?query`/`#fragment`
stripped). `body_format: html` bodies are scanned for `href`/`src` the same
way. Module items yield `module_item` links from `modules.yaml#<name>` to the
page, assignment or file they name. Output is sorted by path, so the index is
deterministic.

**Tests** (`tests/test_ui_*.py`; none touches the network):
- Pure view and index functions run on a `Course` built in memory or from
  `tests/fixtures/`; assert with substring checks on the HTML, escaping
  included (a title `<script>` must appear as `&lt;script&gt;`).
- `tests/helpers/ui_repo.py: make_repo(tmp_path, files, *, remote_files=None)`
  creates a real git repo with one commit of `files` and, when `remote_files`
  is given, a `canvas/main` ref built with `gitops.write_tree` /
  `commit_tree` / `update_ref` (a "fetched" repo that differs from HEAD).
  Fixture people are invented.
- HTTP tests start the real server on port 0 in a thread, call it with
  `urllib.request`, and stop it in a fixture finalizer. They cover: 200 per
  route, 404 for an unknown route and for traversal (`/o/../x`,
  `/files/raw/..%2f..%2fetc/passwd`, a symlink in `files/`), 405 for POST,
  the never-fetched state, and that `git status`, all refs and `.canvas/`
  are unchanged after the requests.
- `tests/test_ui_readonly.py`: the AST scan above, plus the roster-cache
  sentinel-name check.

**Scaffold.** No stub modules for `ui/`: the package does not exist until
mbz.2 creates `server.py`, `layout.py`, `state.py`, `commands/ui.py` and
`static/ui.css`. mbz.3 to mbz.8 each add only their own file (`index.py` or
`views/<view>.py`) and one line in `server.py`'s route dict. The CSS is
package data read through `importlib.resources` (hatch includes files inside
the package); a server test fetches it.

**Date checks (mbz.6).** The timeline flags must agree with `validate`.
mbz.6 moves the logic of `commands/validate._check_dates` into a pure
function `validate.date_issues(where, obj) -> list[Issue]` in the same PR,
and `validate_tree` calls it.
