"""Regression tests for exact portfolio cost allocation."""

from decimal import Decimal, Inexact, Rounded, localcontext

import pytest

from pmrp.portfolio.carrying_cost import reporting_average, split_carrying_cost
from pmrp.portfolio.errors import PortfolioProjectionError

pytestmark = pytest.mark.unit


def test_full_close_consumes_original_basis_despite_rounded_average() -> None:
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        context.traps[Rounded] = True
        average = reporting_average(Decimal("0.70"), open_quantity=Decimal("3"))
        allocated, remaining = split_carrying_cost(
            Decimal("0.70"), open_quantity=Decimal("3"), closed_quantity=Decimal("3")
        )
    assert average == Decimal("0.233333333333333333")
    assert allocated == Decimal("0.70")
    assert remaining == Decimal("0")


@pytest.mark.parametrize(("basis", "allocated"), [("1e-18", "0"), ("3e-18", "2e-18")])
def test_partial_close_rounds_half_even_once(basis: str, allocated: str) -> None:
    actual, remaining = split_carrying_cost(
        Decimal(basis), open_quantity=Decimal("2"), closed_quantity=Decimal("1")
    )
    assert actual == Decimal(allocated)
    assert actual + remaining == Decimal(basis)


@pytest.mark.parametrize("closed", ["0", "4"])
def test_partial_close_validates_quantity(closed: str) -> None:
    with pytest.raises(PortfolioProjectionError, match="closed quantity"):
        split_carrying_cost(
            Decimal("0.70"), open_quantity=Decimal("3"), closed_quantity=Decimal(closed)
        )


@pytest.mark.parametrize(
    ("basis", "error"),
    [("NaN", "finite"), ("1e-19", "scale"), ("1e20", "precision"), ("-1", "nonnegative")],
)
def test_reporting_average_rejects_invalid_input(basis: str, error: str) -> None:
    with pytest.raises(PortfolioProjectionError, match=error):
        reporting_average(Decimal(basis), open_quantity=Decimal("2"))


def test_reporting_average_flat_and_overflow() -> None:
    assert reporting_average(Decimal(0), open_quantity=Decimal(0)) is None
    with pytest.raises(PortfolioProjectionError, match="flat position"):
        reporting_average(Decimal(1), open_quantity=Decimal(0))
    with pytest.raises(PortfolioProjectionError, match="reporting average exceeds"):
        reporting_average(Decimal("100"), open_quantity=Decimal("1e-18"))
