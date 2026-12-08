from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db import Database
from app.services import LendingService


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: int) -> None:
        self.value += timedelta(**kwargs)


@pytest.fixture
def clock() -> MutableClock:
    return MutableClock(datetime(2026, 1, 1, 23, 50, tzinfo=timezone.utc))


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "test.sqlite3", seed_examples=False)
    db.initialize()
    return db


@pytest.fixture
def service(database, clock):
    return LendingService(database, clock=clock)

