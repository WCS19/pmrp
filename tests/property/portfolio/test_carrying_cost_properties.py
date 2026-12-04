"""Cost conservation across partial and final closes."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from pmrp.portfolio.carrying_cost import split_carrying_cost

pytestmark = pytest.mark.property


@given(
    basis_units=st.integers(min_value=0, max_value=10**20),
    first_quantity=st.integers(min_value=1, max_value=10**8),
    last_quantity=st.integers(min_value=1, max_value=10**8),
)
def test_split_and_final_close_conserve_basis(
    basis_units: int, first_quantity: int, last_quantity: int
) -> None:
    basis = Decimal(basis_units).scaleb(-18)
    first, remaining = split_carrying_cost(
        basis,
        open_quantity=Decimal(first_quantity + last_quantity),
        closed_quantity=Decimal(first_quantity),
    )
    final, residual = split_carrying_cost(
        remaining, open_quantity=Decimal(last_quantity), closed_quantity=Decimal(last_quantity)
    )
    assert first >= 0
    assert final >= 0
    assert first + final == basis
    assert residual == 0
