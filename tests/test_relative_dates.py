"""Relative dates (``week 3 fri 23:59``): parsing, week arithmetic, loading, preservation."""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from canvas_sync.config import CourseConfig
from canvas_sync.dates import RelativeDT, Term, format_local, parse_local, to_canvas
from canvas_sync.errors import ValidationError
from canvas_sync.model.assignment import Assignment
from canvas_sync.model.base import Kind, ObjectKey
from canvas_sync.model.course import Course, dump_tree, load_tree
from canvas_sync.model.relative import keep_relative, map_dates
from tests.helpers.fixed_point import assert_course_fixed_point, write_files

VAN = ZoneInfo("America/Vancouver")
T = time(23, 59)
TERM = Term(date(2026, 9, 3))  # a Thursday; week 1 starts Mon 2026-08-31


def rel(text: str, term: Term | None = TERM, default: time = T) -> datetime:
    return parse_local(text, VAN, default, term)


# ---- week arithmetic ---------------------------------------------------------------


def test_week_one_is_the_week_containing_term_start() -> None:
    assert format_local(rel("week 1 mon 09:00")).startswith("week 1")  # written back as text
    assert to_canvas(rel("week 1 mon 09:00")) == to_canvas(parse_local("2026-08-31 09:00", VAN, T))
    assert to_canvas(rel("week 1 sun 12:00")) == to_canvas(parse_local("2026-09-06 12:00", VAN, T))
    assert to_canvas(rel("week 3 fri 23:59")) == to_canvas(parse_local("2026-09-18 23:59", VAN, T))


def test_term_start_on_monday_and_sunday() -> None:
    mon = Term(date(2026, 8, 31))
    sun = Term(date(2026, 9, 6))
    assert mon.monday_of(1) == sun.monday_of(1) == date(2026, 8, 31)
    assert mon.monday_of(2) == date(2026, 9, 7)


def test_breaks_are_not_counted() -> None:
    term = Term(date(2026, 9, 3), (date(2026, 10, 14), date(2026, 11, 11)))
    # break week of Mon 2026-10-12 is skipped: week 6 would be 10-05, week 7 is 10-19
    assert term.monday_of(6) == date(2026, 10, 5)
    assert term.monday_of(7) == date(2026, 10, 19)
    assert term.monday_of(8) == date(2026, 10, 26)
    # second break (week of 11-09): week 9 = 11-02, week 10 = 11-16
    assert term.monday_of(9) == date(2026, 11, 2)
    assert term.monday_of(10) == date(2026, 11, 16)


def test_two_dates_in_the_same_break_week_count_once() -> None:
    term = Term(date(2026, 9, 3), (date(2026, 10, 12), date(2026, 10, 16)))
    assert term.monday_of(7) == date(2026, 10, 19)
    assert term.monday_of(8) == date(2026, 10, 26)


def test_breaks_before_term_and_unsorted_breaks() -> None:
    term = Term(date(2026, 9, 3), (date(2026, 11, 11), date(2026, 10, 14), date(2025, 1, 1)))
    assert term.monday_of(1) == date(2026, 8, 31)
    assert term.monday_of(7) == date(2026, 10, 19)
    assert term.monday_of(10) == date(2026, 11, 16)


def test_break_in_term_starts_week_is_a_config_error() -> None:
    with pytest.raises(ValueError, match=r"term_breaks: 2026-09-01 is in week 1"):
        cfg(term_start=date(2026, 9, 3), term_breaks=[date(2026, 9, 1)])
    cfg(term_start=date(2026, 9, 3), term_breaks=[date(2026, 9, 7)])  # next week is fine


def test_huge_week_is_a_validation_error_not_overflow() -> None:
    with pytest.raises(ValidationError, match="weeks are 1 to 200"):
        rel("week 99999999 mon")
    with pytest.raises(ValidationError, match="weeks are 1 to 200"):
        rel("week 201 mon")
    rel("week 200 mon")


def test_relative_dt_survives_copy_deepcopy_pickle() -> None:
    import copy
    import pickle

    dt = rel("week 3 fri 23:59")
    for other in (copy.copy(dt), copy.deepcopy(dt), pickle.loads(pickle.dumps(dt))):
        assert isinstance(other, RelativeDT)
        assert format_local(other) == "week 3 fri 23:59"
        assert to_canvas(other) == to_canvas(dt)


def test_week_below_one_rejected() -> None:
    with pytest.raises(ValidationError, match="weeks are 1 to 200"):
        TERM.monday_of(0)


def test_dst_transitions() -> None:
    fall = Term(date(2025, 10, 29))  # week 1 = Mon 2025-10-27; fall back is Sun 2025-11-02
    assert to_canvas(rel("week 1 fri 12:00", fall)) == "2025-10-31T19:00:00Z"  # PDT
    assert to_canvas(rel("week 2 mon 12:00", fall)) == "2025-11-03T20:00:00Z"  # PST
    spring = Term(date(2025, 3, 5))  # week 1 = Mon 2025-03-03; spring forward is Sun 03-09
    assert to_canvas(rel("week 1 fri 12:00", spring)) == "2025-03-07T20:00:00Z"  # PST
    assert to_canvas(rel("week 2 mon 12:00", spring)) == "2025-03-10T19:00:00Z"  # PDT
    # a nonexistent local time normalises like an absolute date
    assert to_canvas(rel("week 1 sun 02:30", spring)) == to_canvas(
        parse_local("2025-03-09 02:30", VAN, T)
    )
    # an ambiguous one is the first occurrence
    assert to_canvas(rel("week 1 sun 01:30", fall.__class__(date(2025, 10, 29)))) == (
        "2025-11-03T09:30:00Z".replace("11-03T09", "11-02T08")
    )


# ---- parsing -----------------------------------------------------------------------


def test_default_time_is_the_callers() -> None:
    assert to_canvas(rel("week 2 mon", default=time(9, 0))) == to_canvas(
        parse_local("2026-09-07", VAN, time(9, 0))
    )
    assert to_canvas(rel("week 2 mon")) == to_canvas(parse_local("2026-09-07", VAN, T))


def test_case_whitespace_seconds() -> None:
    a = rel("Week 3 FRI 23:59")
    assert to_canvas(a) == to_canvas(rel("week 3 fri 23:59"))
    assert to_canvas(rel("  week   3   fri  8:05  ")) == to_canvas(rel("week 3 fri 08:05"))
    assert to_canvas(rel("week 3 fri 23:59:59")) == "2026-09-19T06:59:59Z"


def test_result_is_a_datetime_that_remembers_its_text() -> None:
    dt = rel("week 3 fri 23:59")
    assert isinstance(dt, RelativeDT) and dt.tzinfo == VAN
    assert format_local(dt) == "week 3 fri 23:59"
    assert dt == parse_local("2026-09-18 23:59", VAN, T)  # equal as instants
    assert format_local(dt.replace(hour=1)) == "2026-09-18 01:59"  # replace drops the text
    assert format_local(parse_local("2026-09-18", VAN, T)) == "2026-09-18 23:59"


@pytest.mark.parametrize(
    ("text", "msg"),
    [
        ("week 0 fri", "weeks start at 1"),
        ("week -2 fri", "weeks start at 1"),
        ("week 3 friday", "unknown day 'friday'"),
        ("week 3 xyz 10:00", "unknown day"),
        ("week 3", "expected week N"),
        ("week fri", "expected week N"),
        ("week 3 fri 25:00", "bad time"),
        ("week 3 fri 10:61", "bad time"),
        ("week 3 fri 10", "expected week N"),
        ("week 3 fri 10:00 extra", "expected week N"),
        ("weeks 3 fri", "invalid date"),
    ],
)
def test_malformed(text: str, msg: str) -> None:
    with pytest.raises(ValidationError, match=msg):
        rel(text)


def test_needs_term_start() -> None:
    with pytest.raises(ValidationError, match="needs term_start"):
        rel("week 3 fri", term=None)


# ---- config ------------------------------------------------------------------------


def cfg(**extra: Any) -> CourseConfig:
    return CourseConfig.model_validate(
        {"canvas_url": "https://c.test", "course_id": 1, "timezone": "America/Vancouver", **extra}
    )


def test_config_term() -> None:
    assert cfg().term is None
    c = cfg(term_start=date(2026, 9, 3), term_breaks=[date(2026, 10, 14)])
    assert c.term == Term(date(2026, 9, 3), (date(2026, 10, 14),))
    assert cfg(term_start="2026-09-03").term_start == date(2026, 9, 3)
    with pytest.raises(ValueError, match="term_start"):
        cfg(term_start="soon")


# ---- loading in every place a date is accepted -------------------------------------

COURSE = """\
canvas_url: https://c.test
course_id: 1
timezone: America/Vancouver
term_start: 2026-09-03
term_breaks: [2026-10-14]
"""

TREE: dict[str, str] = {
    "course.yaml": COURSE,
    "assignments/hw1.md": (
        "---\ntitle: HW1\nunlock: week 1 mon\ndue: week 3 fri 23:59\nlock: week 4 mon\n"
        "overrides:\n  - section: A\n    due: week 3 sat 12:00\n---\nbody\n"
    ),
    "pages/p.md": "---\ntitle: P\npublish_at: week 2 mon 08:00\n---\nbody\n",
    "announcements/a.md": "---\ntitle: A\npost_at: week 2 tue\n---\nbody\n",
    "modules.yaml": (
        "- name: Week 1\n  unlock: week 1 mon\n  overrides:\n    - section: A\n"
        "      unlock: week 1 tue 10:00\n"
    ),
    "files/_meta.yaml": (
        "defaults:\n  unlock: week 1 mon\nrules:\n  - match: '*.pdf'\n    lock: week 9 fri\n"
        "files:\n  a.pdf:\n    unlock: week 2 mon 07:00\n    lock: week 3 mon\n"
    ),
    "files/a.pdf": "x",
}


def load(tmp_path: Path, files: dict[str, str] | None = None) -> Course:
    write_files(tmp_path, files or TREE)
    return load_tree(tmp_path)


def test_every_date_field_accepts_relative(tmp_path: Path) -> None:
    c = load(tmp_path)
    hw = c.objects[ObjectKey(Kind.ASSIGNMENT, "assignments/hw1.md")]
    assert isinstance(hw, Assignment)
    assert to_canvas(hw.unlock) == to_canvas(parse_local("2026-08-31", VAN, time(9, 0)))
    assert to_canvas(hw.due) == "2026-09-19T06:59:00Z"
    assert to_canvas(hw.lock) == to_canvas(parse_local("2026-09-21", VAN, T))
    assert to_canvas(hw.overrides[0].due) == "2026-09-19T19:00:00Z"
    page = c.objects[ObjectKey(Kind.PAGE, "pages/p.md")]
    assert to_canvas(page.publish_at) == to_canvas(  # pyright: ignore[reportAttributeAccessIssue]
        parse_local("2026-09-07 08:00", VAN, T)
    )
    ann = c.objects[ObjectKey(Kind.ANNOUNCEMENT, "announcements/a.md")]
    assert to_canvas(ann.post_at) == to_canvas(  # pyright: ignore[reportAttributeAccessIssue]
        parse_local("2026-09-08", VAN, time(9, 0))
    )
    assert to_canvas(c.modules[0].unlock) == to_canvas(parse_local("2026-08-31", VAN, time(9, 0)))
    assert to_canvas(c.modules[0].overrides[0].unlock) == to_canvas(  # pyright: ignore[reportOptionalSubscript]
        parse_local("2026-09-01 10:00", VAN, T)
    )
    fm = c.files_meta
    assert to_canvas(fm.defaults.unlock) == to_canvas(  # pyright: ignore[reportArgumentType]
        parse_local("2026-08-31", VAN, time(9, 0))
    )
    assert to_canvas(fm.rules[0].settings.lock) == to_canvas(  # pyright: ignore[reportArgumentType]
        parse_local("2026-11-06", VAN, T)  # week 7 is 10-19: the break week of 10-12 is skipped
    )
    entry = fm.files["files/a.pdf"]
    assert to_canvas(entry.unlock) == to_canvas(parse_local("2026-09-07 07:00", VAN, T))  # pyright: ignore[reportArgumentType]


def test_dump_writes_relative_text_back_and_is_fixed_point(tmp_path: Path) -> None:
    c = load(tmp_path)
    out = assert_course_fixed_point(c, tmp_path)
    text = out["assignments/hw1.md"].decode()
    assert "due: week 3 fri 23:59" in text and "unlock: week 1 mon" in text
    assert "due: week 3 sat 12:00" in text
    assert "publish_at: week 2 mon 08:00" in out["pages/p.md"].decode()
    assert "unlock: week 1 tue 10:00" in out["modules.yaml"].decode()
    assert "lock: week 9 fri" in out["files/_meta.yaml"].decode()
    assert "term_start: 2026-09-03" in out["course.yaml"].decode()
    assert "term_breaks: [2026-10-14]" in out["course.yaml"].decode()


@pytest.mark.parametrize(
    ("path", "old", "new", "msg"),
    [
        (
            "assignments/hw1.md",
            "due: week 3 fri 23:59",
            "due: week 0 fri",
            "assignments/hw1.md: due",
        ),
        ("assignments/hw1.md", "due: week 3 fri 23:59", "due: week 3 funday", "unknown day"),
        ("assignments/hw1.md", "due: week 3 fri 23:59", "due: week three", "assignments/hw1.md"),
        ("assignments/hw1.md", "due: week 3 sat 12:00", "due: week 99", "override 1"),
        ("pages/p.md", "week 2 mon 08:00", "week x", "pages/p.md"),
        ("announcements/a.md", "week 2 tue", "week 2", "announcements/a.md"),
        ("modules.yaml", "unlock: week 1 mon", "unlock: week 0 mon", "modules.yaml"),
        ("files/_meta.yaml", "week 2 mon 07:00", "week 0 mon", "files/_meta.yaml"),
    ],
)
def test_errors_name_the_file(tmp_path: Path, path: str, old: str, new: str, msg: str) -> None:
    files = {**TREE, path: TREE[path].replace(old, new)}
    if "week 99" in new:
        files[path] = files[path].replace("week 99", "week 0")
    with pytest.raises(ValidationError, match=msg):
        load(tmp_path, files)


def test_no_term_start_is_an_error_naming_the_file(tmp_path: Path) -> None:
    files = {**TREE, "course.yaml": COURSE.replace("term_start: 2026-09-03\n", "")}
    with pytest.raises(ValidationError, match=r"pages/p\.md|assignments/hw1\.md") as e:
        load(tmp_path, files)
    assert "needs term_start" in str(e.value)


def test_validate_reports_relative_errors(tmp_path: Path) -> None:
    from canvas_sync.commands.validate import validate_tree

    write_files(tmp_path, {**TREE, "pages/p.md": "---\ntitle: P\npublish_at: week 0 mon\n---\nb\n"})
    issues = validate_tree(tmp_path)
    assert any(i.severity == "error" and "pages/p.md" in str(i) for i in issues), issues


# ---- rolling the term ---------------------------------------------------------------


def test_rolling_term_start_moves_every_date(tmp_path: Path) -> None:
    a = load(tmp_path / "a")
    b = load(
        tmp_path / "b",
        {
            **TREE,
            "course.yaml": COURSE.replace("2026-09-03", "2027-09-02").replace(
                "2026-10-14", "2027-10-13"
            ),
        },
    )
    ia = instants(list(a.objects.values())) + instants(a.modules)
    ib = instants(list(b.objects.values())) + instants(b.modules)
    assert len(ia) == len(ib) >= 9
    # 2027-09-02 is 52 weeks after 2026-09-03, so every instant moves by 364 days (DST aside)
    for x, y in zip(ia, ib, strict=True):
        dx = datetime.fromisoformat(x.replace("Z", "+00:00"))
        dy = datetime.fromisoformat(y.replace("Z", "+00:00"))
        assert abs((dy - dx).days - 364) <= 1, (x, y)


# ---- preservation -------------------------------------------------------------------


def absolute(c: Course) -> Course:
    """What a fetch produces: the same instants as plain datetimes."""

    def plain(_p: Any, d: datetime) -> datetime:
        return datetime.fromtimestamp(d.timestamp(), d.tzinfo)

    from dataclasses import replace

    objs = {k: map_dates(o, plain) for k, o in c.objects.items()}
    files = {p: objs[ObjectKey(Kind.FILE, p)] for p in c.files_meta.files}
    meta = c.files_meta.model_copy(update={"files": files})
    return replace(c, objects=objs, files_meta=meta, modules=map_dates(c.modules, plain))


def test_keep_relative_restores_text_when_instants_match(tmp_path: Path) -> None:
    ref = load(tmp_path)
    fetched = absolute(ref)
    assert "week" not in dump_tree(fetched)["assignments/hw1.md"].decode()
    kept = keep_relative(fetched, [ref])
    assert dump_tree(kept) == dump_tree(ref)
    assert keep_relative(fetched, [ref]) is not fetched
    assert keep_relative(kept, [ref]) is not None


def test_keep_relative_is_a_no_op_without_relative_refs(tmp_path: Path) -> None:
    plain = absolute(load(tmp_path))
    assert keep_relative(plain, [plain]) is plain
    assert keep_relative(plain, []) is plain


def test_reference_text_is_reresolved_under_the_snapshot_term(tmp_path: Path) -> None:
    """A reference (HEAD) on a rolled term still matches a fetch made under the old term."""
    from dataclasses import replace

    old = load(tmp_path / "old")
    head = load(
        tmp_path / "head",
        {
            **TREE,
            "course.yaml": COURSE.replace("2026-09-03", "2027-09-02").replace(
                "2026-10-14", "2027-10-13"
            ),
        },
    )
    fetched = absolute(old)  # Canvas still has the old term's instants
    text = dump_tree(keep_relative(fetched, [head]))["assignments/hw1.md"].decode()
    assert "due: week 3 fri 23:59" in text
    # and under the rolled term the old instants no longer match
    rolled = replace(fetched, config=head.config)
    assert "due: 2026" in dump_tree(keep_relative(rolled, [head]))["assignments/hw1.md"].decode()


def test_changed_instant_is_written_absolute(tmp_path: Path) -> None:
    ref = load(tmp_path)
    fetched = absolute(ref)
    key = ObjectKey(Kind.ASSIGNMENT, "assignments/hw1.md")
    hw = fetched.objects[key]
    assert isinstance(hw, Assignment) and hw.due is not None
    moved = hw.model_copy(update={"due": hw.due.replace(day=hw.due.day + 1)})
    fetched.objects[key] = moved
    text = dump_tree(keep_relative(fetched, [ref]))["assignments/hw1.md"].decode()
    assert "due: 2026-09-19 23:59" in text  # Canvas changed it: absolute
    assert "unlock: week 1 mon" in text and "lock: week 4 mon" in text  # others kept
    assert "due: week 3 sat 12:00" in text  # override untouched


def test_head_absolute_value_blocks_fallback_but_missing_value_does_not(tmp_path: Path) -> None:
    ref = load(tmp_path)
    fetched = absolute(ref)
    head_files = {
        **TREE,
        "assignments/hw1.md": TREE["assignments/hw1.md"].replace(
            "due: week 3 fri 23:59", "due: 2026-09-18 23:59"
        ),
    }
    head = load(tmp_path / "head", head_files)
    text = dump_tree(keep_relative(fetched, [head, ref]))["assignments/hw1.md"].decode()
    assert "due: 2026-09-18 23:59" in text  # HEAD wrote it absolute: stays absolute
    assert "unlock: week 1 mon" in text
    # HEAD without the field at all: fall back to the previous canvas/main
    head2 = load(
        tmp_path / "head2",
        {
            **TREE,
            "assignments/hw1.md": TREE["assignments/hw1.md"].replace("due: week 3 fri 23:59\n", ""),
        },
    )
    text = dump_tree(keep_relative(fetched, [head2, ref]))["assignments/hw1.md"].decode()
    assert "due: week 3 fri 23:59" in text
    # HEAD without the object: fall back too
    head3 = load(tmp_path / "head3", {k: v for k, v in TREE.items() if k != "assignments/hw1.md"})
    text = dump_tree(keep_relative(fetched, [head3, ref]))["assignments/hw1.md"].decode()
    assert "due: week 3 fri 23:59" in text


def test_matches_by_canvas_id_when_path_differs(tmp_path: Path) -> None:
    files = {
        **TREE,
        "assignments/hw1.md": TREE["assignments/hw1.md"].replace(
            "title: HW1", "canvas_id: 5\ntitle: HW1"
        ),
    }
    ref = load(tmp_path, files)
    fetched = absolute(ref)
    key = ObjectKey(Kind.ASSIGNMENT, "assignments/hw1.md")
    moved = ObjectKey(Kind.ASSIGNMENT, "assignments/homework-1.md")
    fetched.objects[moved] = fetched.objects.pop(key)
    kept = keep_relative(fetched, [ref])
    assert "due: week 3 fri 23:59" in dump_tree(kept)["assignments/homework-1.md"].decode()


def instants(value: Any) -> list[str]:
    out: list[str] = []

    def add(_p: Any, d: datetime) -> datetime:
        out.append(to_canvas(d) or "")
        return d

    map_dates(value, add)
    return out


def test_never_changes_instants(tmp_path: Path) -> None:
    ref = load(tmp_path)
    fetched = absolute(ref)
    kept = keep_relative(fetched, [ref])
    for k, o in fetched.objects.items():
        assert instants(o) == instants(kept.objects[k])
