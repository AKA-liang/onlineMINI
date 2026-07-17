from __future__ import annotations

from datetime import UTC, date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.services import history as history_service

BEIJING = ZoneInfo("Asia/Shanghai")


def _activity(start_date: date, end_date: date) -> SimpleNamespace:
    """Build the date-bearing subset used by the pure scheduling helpers."""

    return SimpleNamespace(
        start_at=datetime.combine(start_date, time.min, tzinfo=BEIJING).astimezone(UTC),
        end_at=datetime.combine(end_date, time.max, tzinfo=BEIJING).astimezone(UTC),
        product_id="3827976174177484956",
    )


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 7, 15, 0, 59, 59, tzinfo=UTC), False),  # Beijing 08:59:59
        (datetime(2026, 7, 15, 1, 0, 0, tzinfo=UTC), True),  # Beijing 09:00:00
        (datetime(2026, 7, 15, 15, 59, 59, tzinfo=UTC), True),  # Beijing 23:59:59
        (datetime(2026, 7, 15, 16, 0, 0, tzinfo=UTC), False),  # next day 00:00
    ],
)
def test_daily_poll_is_open_only_after_beijing_0900(
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    expected: bool,
) -> None:
    monkeypatch.setattr(
        history_service,
        "get_settings",
        lambda: SimpleNamespace(
            daily_history_poll_hour_beijing=9,
            daily_history_poll_minute_beijing=0,
        ),
    )

    assert history_service.daily_poll_ready(now) is expected


@pytest.mark.parametrize(
    ("start_date", "end_date", "poll_date", "expected"),
    [
        # A test claim whose start is already queryable scans immediately.
        (
            date(2026, 7, 11),
            date(2026, 7, 21),
            date(2026, 7, 15),
            (date(2026, 7, 11), date(2026, 7, 14)),
        ),
        # Chanmama has no current-day product data, so a claim starting today waits.
        (date(2026, 7, 15), date(2026, 7, 21), date(2026, 7, 15), None),
        # A long activity always uses the rolling previous seven complete days.
        (
            date(2026, 7, 1),
            date(2026, 7, 31),
            date(2026, 7, 20),
            (date(2026, 7, 13), date(2026, 7, 19)),
        ),
        # The activity end clips the rolling provider window on the final poll.
        (
            date(2026, 7, 11),
            date(2026, 7, 21),
            date(2026, 7, 22),
            (date(2026, 7, 15), date(2026, 7, 21)),
        ),
        # Shorter-than-seven-day activities are valid and scan only their own dates.
        (
            date(2026, 7, 14),
            date(2026, 7, 14),
            date(2026, 7, 15),
            (date(2026, 7, 14), date(2026, 7, 14)),
        ),
    ],
)
def test_daily_query_window_is_the_activity_intersection_with_previous_seven_days(
    start_date: date,
    end_date: date,
    poll_date: date,
    expected: tuple[date, date] | None,
) -> None:
    activity = _activity(start_date, end_date)

    assert history_service.daily_query_window(activity, poll_date=poll_date) == expected


def test_complete_daily_intervals_merge_across_a_long_activity() -> None:
    intervals = [
        (date(2026, 7, 1), date(2026, 7, 7)),
        (date(2026, 7, 5), date(2026, 7, 11)),
    ]

    assert history_service.merge_date_intervals(intervals) == (
        (date(2026, 7, 1), date(2026, 7, 11)),
    )
    assert history_service.covers_activity_window(
        intervals,
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 11),
    )


def test_a_single_missing_day_prevents_a_negative_result() -> None:
    intervals = [
        (date(2026, 7, 1), date(2026, 7, 5)),
        (date(2026, 7, 7), date(2026, 7, 11)),
    ]

    assert history_service.merge_date_intervals(intervals) == (
        (date(2026, 7, 1), date(2026, 7, 5)),
        (date(2026, 7, 7), date(2026, 7, 11)),
    )
    assert not history_service.covers_activity_window(
        intervals,
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 11),
    )


class _Rows:
    def __init__(self, values: list[tuple[date, date]]) -> None:
        self._values = values

    def all(self) -> list[tuple[date, date]]:
        return self._values


class _CoverageSession:
    def __init__(
        self,
        values: list[tuple[date, date]],
        *,
        positive_count: int = 0,
    ) -> None:
        self._values = values
        self._positive_count = positive_count

    async def execute(self, statement: object) -> _Rows:
        del statement
        return _Rows(self._values)

    async def scalar(self, statement: object) -> int:
        del statement
        return self._positive_count


@pytest.mark.asyncio
async def test_not_completed_waits_for_end_plus_one_0900_and_full_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        history_service,
        "get_settings",
        lambda: SimpleNamespace(
            daily_history_poll_hour_beijing=9,
            daily_history_poll_minute_beijing=0,
        ),
    )
    activity = _activity(date(2026, 7, 1), date(2026, 7, 11))
    complete = _CoverageSession(
        [
            (date(2026, 7, 1), date(2026, 7, 7)),
            (date(2026, 7, 5), date(2026, 7, 11)),
        ]
    )

    assert not await history_service.daily_no_match_is_final(
        complete,  # type: ignore[arg-type]
        "member-1",
        activity,  # type: ignore[arg-type]
        as_of=datetime(2026, 7, 12, 0, 59, 59, tzinfo=UTC),  # Beijing 08:59:59
    )
    assert await history_service.daily_no_match_is_final(
        complete,  # type: ignore[arg-type]
        "member-1",
        activity,  # type: ignore[arg-type]
        as_of=datetime(2026, 7, 12, 1, 0, 0, tzinfo=UTC),  # Beijing 09:00:00
    )


@pytest.mark.asyncio
async def test_not_completed_is_blocked_when_cumulative_coverage_has_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        history_service,
        "get_settings",
        lambda: SimpleNamespace(
            daily_history_poll_hour_beijing=9,
            daily_history_poll_minute_beijing=0,
        ),
    )
    activity = _activity(date(2026, 7, 1), date(2026, 7, 11))
    missing_day_six = _CoverageSession(
        [
            (date(2026, 7, 1), date(2026, 7, 5)),
            (date(2026, 7, 7), date(2026, 7, 11)),
        ]
    )

    assert not await history_service.daily_no_match_is_final(
        missing_day_six,  # type: ignore[arg-type]
        "member-1",
        activity,  # type: ignore[arg-type]
        as_of=datetime(2026, 7, 12, 1, 0, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_any_existing_positive_observation_blocks_a_negative_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        history_service,
        "get_settings",
        lambda: SimpleNamespace(
            daily_history_poll_hour_beijing=9,
            daily_history_poll_minute_beijing=0,
        ),
    )
    activity = _activity(date(2026, 7, 1), date(2026, 7, 11))
    activity.product_id = "3827976174177484956"
    complete_with_positive = _CoverageSession(
        [(date(2026, 7, 1), date(2026, 7, 11))],
        positive_count=1,
    )

    assert not await history_service.daily_no_match_is_final(
        complete_with_positive,  # type: ignore[arg-type]
        "member-1",
        activity,  # type: ignore[arg-type]
        as_of=datetime(2026, 7, 12, 1, 0, 0, tzinfo=UTC),
    )
