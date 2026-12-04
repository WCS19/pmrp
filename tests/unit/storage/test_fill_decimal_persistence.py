"""Exact fill decimals are independent of application Decimal traps."""

from decimal import Decimal, Inexact, Rounded, localcontext

import pytest

from pmrp.storage.errors import InvariantViolationError
from pmrp.storage.repositories.fills import _exact_database_decimal

pytestmark = pytest.mark.unit


def test_fill_decimal_accepts_trailing_zeros_with_rounded_trap_enabled() -> None:
    with localcontext() as context:
        context.prec = 2
        context.traps[Rounded] = True
        stored = _exact_database_decimal(Decimal("1.0000000000000000000"), "quantity")

    assert stored == Decimal("1.000000000000000000")


def test_fill_decimal_rejects_excess_scale_with_inexact_trap_enabled() -> None:
    with localcontext() as context:
        context.traps[Inexact] = True
        with pytest.raises(InvariantViolationError, match="exceeds database scale"):
            _exact_database_decimal(Decimal("0.4500000000000000001"), "price")
