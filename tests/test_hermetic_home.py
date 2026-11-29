"""The autouse fixture in conftest.py keeps backups out of the real home."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from canvas_sync.remote.backup import backup_dir


def test_backup_dir_lands_under_the_tmp_home(tmp_path_factory: pytest.TempPathFactory) -> None:
    config: Any = SimpleNamespace(course_id=101)
    d = backup_dir(cast(Any, config))
    base = tmp_path_factory.getbasetemp()
    assert Path(os.environ["HOME"]).is_relative_to(base)
    assert d.is_relative_to(base)
