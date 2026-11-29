"""Course configuration (CONTRACTS.md section 3)."""

from __future__ import annotations

import os
from datetime import date, time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, available_timezones

from pydantic import BaseModel, ConfigDict, HttpUrl, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from canvas_sync.dates import Term
from canvas_sync.errors import ConfigError


class AssignmentDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    submission_types: list[str] = ["online_upload"]
    due_time: time = time(23, 59)


class Defaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    published: bool = False
    unlock_time: time = time(9, 0)
    assignment: AssignmentDefaults = AssignmentDefaults()


class CourseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canvas_url: HttpUrl
    course_id: int
    timezone: str  # IANA name; validated with zoneinfo
    token_env: str = "CANVAS_TOKEN"
    student_ref: Literal["login_id", "sis", "alias"] = "login_id"
    files_root: str = "/"  # Canvas folder that files/ maps to
    term_start: date | None = None  # week 1 is the week containing this date
    term_breaks: list[date] = []  # a date inside each break week (not counted in week numbers)
    defaults: Defaults = Defaults()

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, v: str) -> str:
        # Exact match: ZoneInfo() is case-insensitive on some filesystems only.
        if v not in available_timezones():
            raise ValueError(f"unknown IANA timezone {v!r}")
        return v

    @model_validator(mode="after")
    def _check_breaks(self) -> CourseConfig:
        if self.term_start is not None:
            first = self.term_start - timedelta(days=self.term_start.weekday())
            for b in self.term_breaks:
                if first <= b < first + timedelta(days=7):
                    raise ValueError(f"term_breaks: {b.isoformat()} is in week 1")
        return self

    def with_term_of(self, other: CourseConfig) -> CourseConfig:
        """This config with ``other``'s term_start and term_breaks."""
        return self.model_copy(
            update={"term_start": other.term_start, "term_breaks": list(other.term_breaks)}
        )

    @property
    def term(self) -> Term | None:
        """Calendar for ``week N <day>`` dates; None without ``term_start``."""
        if self.term_start is None:
            return None
        return Term(self.term_start, tuple(self.term_breaks))

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def load_config(root: Path) -> CourseConfig:
    """Read ``<root>/course.yaml``; raises ConfigError with a one-line message."""
    path = root / "course.yaml"
    try:
        raw: object = YAML(typ="safe").load(  # pyright: ignore[reportUnknownMemberType]
            path.read_text(encoding="utf-8")
        )
    except FileNotFoundError:
        raise ConfigError(f"{path}: not found") from None
    except (YAMLError, OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path}: cannot read: {str(e).splitlines()[0]}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping at top level")
    try:
        return CourseConfig.model_validate(raw)
    except PydanticValidationError as e:
        err = e.errors()[0]
        loc = ".".join(str(x) for x in err["loc"])
        raise ConfigError(f"{path}: {loc}: {err['msg']}") from None


def get_token(cfg: CourseConfig) -> str:
    """Strips whitespace; raises ConfigError if unset, empty or containing whitespace."""
    token = os.environ.get(cfg.token_env, "").strip()
    if not token:
        raise ConfigError(f"environment variable {cfg.token_env} is not set or empty")
    if any(c.isspace() for c in token):
        raise ConfigError(f"environment variable {cfg.token_env} contains whitespace")
    return token
