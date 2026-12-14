"""Pin the documented raw-partition naming and UTC bounds without a database."""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy.sql.elements import TextClause

from pmrp.storage.raw_partitions import provision_raw_exchange_month

pytestmark = pytest.mark.unit


class _RecordingConnection:
    """Capture the administrative statements instead of executing them."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, statement: TextClause) -> None:
        self.statements.append(str(statement))


async def _provision(month: date) -> list[str]:
    connection = _RecordingConnection()
    await provision_raw_exchange_month(connection, month=month)  # type: ignore[arg-type]
    return connection.statements


@pytest.mark.parametrize(
    ("month", "name", "upper_bound"),
    [
        (date(2026, 7, 1), "exchange_records_2026_07", "2026-08-01"),
        (date(2026, 12, 1), "exchange_records_2026_12", "2027-01-01"),
        (date(2027, 1, 1), "exchange_records_2027_01", "2027-02-01"),
    ],
)
async def test_partition_name_and_bounds_follow_the_documented_convention(
    month: date, name: str, upper_bound: str
) -> None:
    lock, create = await _provision(month)
    assert "pg_advisory_xact_lock" in lock
    assert f"CREATE TABLE IF NOT EXISTS pmrp_raw.{name} " in create
    assert f"FROM ('{month.isoformat()}T00:00:00Z') TO ('{upper_bound}T00:00:00Z')" in create


async def test_bounds_are_half_open_so_no_two_months_overlap() -> None:
    _, july = await _provision(date(2026, 7, 1))
    _, august = await _provision(date(2026, 8, 1))
    assert "TO ('2026-08-01T00:00:00Z')" in july
    assert "FROM ('2026-08-01T00:00:00Z')" in august


@pytest.mark.parametrize(
    "month",
    [
        date(2026, 7, 2),
        date(2026, 7, 31),
        datetime(2026, 7, 1, tzinfo=UTC),
    ],
)
async def test_only_the_first_day_of_a_month_as_a_plain_date_provisions(month: object) -> None:
    connection = _RecordingConnection()
    with pytest.raises(ValueError, match="first day"):
        await provision_raw_exchange_month(connection, month=month)  # type: ignore[arg-type]
    assert connection.statements == []
