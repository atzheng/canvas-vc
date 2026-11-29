"""Keep relative dates (``week 3 fri 23:59``) across a fetch (CONTRACTS.md section 3).

Canvas only stores instants, so a fetch yields absolute dates. ``keep_relative`` puts the
relative form back for every date field where a reference course (HEAD, then the previous
canvas/main) has the same object and field written relatively and that text, resolved under
the snapshot's own term (``course.config``), gives the fetched instant.
Everything else stays absolute.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from canvas_sync.dates import RelativeDT, Term, parse_local, to_canvas
from canvas_sync.errors import ValidationError
from canvas_sync.model.base import CanvasObject, Kind, ObjectKey
from canvas_sync.model.course import Course
from canvas_sync.model.modules import module_keys

Path = tuple[str | int, ...]
_Fn = Callable[[Path, datetime], datetime]


def map_dates(value: Any, fn: _Fn, path: Path = ()) -> Any:
    """``value`` with every datetime replaced by ``fn(path, datetime)``; containers and
    models are rebuilt only where something changed. ``path`` names the field."""
    if isinstance(value, datetime):
        return fn(path, value)
    if isinstance(value, BaseModel):
        update: dict[str, Any] = {}
        for name in type(value).model_fields:
            old = getattr(value, name)
            new = map_dates(old, fn, (*path, name))
            if new is not old:
                update[name] = new
        return value.model_copy(update=update) if update else value
    if isinstance(value, list):
        items = [map_dates(v, fn, (*path, i)) for i, v in enumerate(value)]  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType]
        return items if any(a is not b for a, b in zip(items, value, strict=True)) else value  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType]
    if isinstance(value, dict):
        d = {k: map_dates(v, fn, (*path, str(k))) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType]
        return d if any(d[k] is not value[k] for k in d) else value  # pyright: ignore[reportUnknownVariableType]
    return value


def _lookup(value: Any, path: Path) -> Any:
    cur: Any = value
    for step in path:
        if isinstance(cur, BaseModel) and isinstance(step, str):
            cur = getattr(cur, step, None)
        elif isinstance(cur, list | tuple) and isinstance(step, int):
            seq = cast("Sequence[Any]", cur)
            cur = seq[step] if step < len(seq) else None
        elif isinstance(cur, dict):
            cur = cast("dict[Any, Any]", cur).get(step)
        else:
            return None
    return cur


class _Refs:
    """Objects of the reference courses, found by Canvas id, else by tree path."""

    def __init__(self, courses: Sequence[Course]) -> None:
        self.by_id: list[dict[tuple[str, int | str], Any]] = []
        self.by_path: list[dict[str, Any]] = []
        for c in courses:
            ids: dict[tuple[str, int | str], Any] = {}
            paths: dict[str, Any] = {}
            for key, obj in c.objects.items():
                paths[key.path] = obj
                if obj.canvas_id is not None:
                    ids[(key.kind.value, obj.canvas_id)] = obj
            for mkey, mod in zip(module_keys(c.modules), c.modules, strict=True):
                paths[mkey] = mod
                if mod.canvas_id is not None:
                    ids[("module", mod.canvas_id)] = mod
            self.by_id.append(ids)
            self.by_path.append(paths)

    def find(self, i: int, kind: str, path: str, obj: CanvasObject) -> Any:
        if obj.canvas_id is not None:
            hit = self.by_id[i].get((kind, obj.canvas_id))
            if hit is not None:
                return hit
        return self.by_path[i].get(path)


def _reresolve(old: RelativeDT, dt: datetime, tz: ZoneInfo, term: Term | None) -> RelativeDT | None:
    """``old``'s text resolved under the snapshot's own term; it is kept only when that is the
    fetched instant (the reference's own term may differ, e.g. HEAD after a term roll)."""
    try:
        new = parse_local(old.relative, tz, old.timetz().replace(tzinfo=None), term)
    except ValidationError:
        return None
    if isinstance(new, RelativeDT) and to_canvas(new) == to_canvas(dt):
        return new
    return None


def _keeper(
    refs: _Refs, kind: str, path: str, obj: CanvasObject, tz: ZoneInfo, term: Term | None
) -> _Fn:
    def fn(field: Path, dt: datetime) -> datetime:
        if isinstance(dt, RelativeDT) and dt.relative:
            return dt
        for i in range(len(refs.by_id)):
            old = _lookup(refs.find(i, kind, path, obj), field)
            if old is None or old is False:
                continue  # this reference has no value here; ask the next
            if isinstance(old, RelativeDT) and old.relative:
                return _reresolve(old, dt, tz, term) or dt
            return dt
        return dt

    return fn


def keep_relative(course: Course, refs: Sequence[Course]) -> Course:
    """``course`` with relative date text restored where ``refs`` (in order of priority)
    still describe the same instant. Returns ``course`` itself when nothing applies."""
    if not any(_has_relative(r) for r in refs):
        return course
    lookup = _Refs(refs)
    tz, term = course.config.tz, course.config.term
    objects: dict[ObjectKey, CanvasObject] = {}
    for key, obj in course.objects.items():
        objects[key] = map_dates(obj, _keeper(lookup, key.kind.value, key.path, obj, tz, term))
    files = {p: objects.get(ObjectKey(Kind.FILE, p), e) for p, e in course.files_meta.files.items()}
    meta = course.files_meta.model_copy(update={"files": files})
    mods = [
        map_dates(mod, _keeper(lookup, "module", mkey, mod, tz, term))
        for mkey, mod in zip(module_keys(course.modules), course.modules, strict=True)
    ]
    return replace(course, objects=objects, files_meta=meta, modules=mods)


def _has_relative(course: Course) -> bool:
    found = False

    def probe(_: Path, dt: datetime) -> datetime:
        nonlocal found
        found = found or (isinstance(dt, RelativeDT) and bool(dt.relative))
        return dt

    map_dates(list(course.objects.values()), probe)
    map_dates(course.modules, probe)
    return found
