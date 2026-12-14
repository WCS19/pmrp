"""Operator-owned provisioning for UTC raw exchange record partitions."""

from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


async def provision_raw_exchange_month(connection: AsyncConnection, *, month: date) -> None:
    """Create a month partition in the caller's administrative transaction."""

    if type(month) is not date or month.day != 1:
        raise ValueError("raw exchange partition month must be a date on the first day")
    next_month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    suffix = f"{month.year:04d}{month.month:02d}"
    # Use a dedicated transaction lock; an idempotent retry can run alongside another provisioner.
    await connection.execute(text("SELECT pg_advisory_xact_lock(1347244624, 1380013926)"))
    await connection.execute(
        text(
            f"CREATE TABLE IF NOT EXISTS pmrp_raw.exchange_records_m{suffix} "
            "PARTITION OF pmrp_raw.exchange_records "
            f"FOR VALUES FROM ('{month.isoformat()}T00:00:00Z') "
            f"TO ('{next_month.isoformat()}T00:00:00Z')"
        )
    )
