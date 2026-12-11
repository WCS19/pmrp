"""Exact allocation of ledger-scale carrying cost under ADR-0005."""

from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact, InvalidOperation

from pmrp.portfolio.errors import PortfolioProjectionError

_SCALE = 18
_UNITS_PER_CURRENCY: int = 10**_SCALE
_MAX_UNITS = 10**38 - 1
_QUANTUM = Decimal("1e-18")


def ledger_arithmetic_context() -> Context:
    """Isolate exact arithmetic on products of up to two ledger amounts."""

    return Context(
        prec=80,
        rounding=ROUND_HALF_EVEN,
        Emin=-80,
        Emax=80,
        capitals=1,
        clamp=0,
        flags=[],
        traps=[Inexact, InvalidOperation],
    )


def split_carrying_cost(
    carrying_cost: Decimal, *, open_quantity: Decimal, closed_quantity: Decimal
) -> tuple[Decimal, Decimal]:
    """Return allocated and remaining basis for absolute position quantities."""

    basis = _ledger_units(carrying_cost, "carrying cost")
    opened = _ledger_units(open_quantity, "open quantity")
    closed = _ledger_units(closed_quantity, "closed quantity")
    if not 0 < closed <= opened:
        raise PortfolioProjectionError(
            "closed quantity must be positive and no larger than open quantity"
        )
    allocated = _round_half_even(basis * closed, opened)
    return _ledger_decimal(allocated), _ledger_decimal(basis - allocated)


def reporting_average(carrying_cost: Decimal, *, open_quantity: Decimal) -> Decimal | None:
    """Return the reporting price from basis and absolute quantity at ledger scale."""

    basis = _ledger_units(carrying_cost, "carrying cost")
    opened = _ledger_units(open_quantity, "open quantity")
    if not opened:
        if basis:
            raise PortfolioProjectionError("flat position must have zero carrying cost")
        return None
    units = _round_half_even(basis * _UNITS_PER_CURRENCY, opened)
    if units > _MAX_UNITS:
        raise PortfolioProjectionError("reporting average exceeds ledger precision")
    return _ledger_decimal(units)


def reporting_average_from_notional(notional: Decimal, *, quantity: Decimal) -> Decimal | None:
    """Round only the price when a bounded sequence's exact notional can exceed one ledger field."""

    opened = _ledger_units(quantity, "filled quantity")
    if not notional.is_finite() or notional < 0:
        raise PortfolioProjectionError("reporting notional must be a finite nonnegative Decimal")
    if not opened:
        if notional:
            raise PortfolioProjectionError("zero filled quantity must have zero reporting notional")
        return None
    numerator, denominator = notional.as_integer_ratio()
    units = _round_half_even(numerator * _UNITS_PER_CURRENCY**2, denominator * opened)
    if units > _MAX_UNITS:
        raise PortfolioProjectionError("reporting average exceeds ledger precision")
    return _ledger_decimal(units)


def require_ledger_amount(value: Decimal, field_name: str) -> None:
    """Reject a signed amount that cannot fit the ledger without rounding."""

    _ledger_units(value.copy_abs(), field_name)


def _ledger_units(value: Decimal, field_name: str) -> int:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise PortfolioProjectionError(f"{field_name} must be a finite nonnegative Decimal")
    context = Context(
        prec=38,
        rounding=ROUND_HALF_EVEN,
        Emin=-_SCALE,
        Emax=19,
        capitals=1,
        clamp=0,
        flags=[],
        traps=[InvalidOperation],
    )
    try:
        quantized = value.quantize(_QUANTUM, context=context)
    except InvalidOperation as exc:
        raise PortfolioProjectionError(f"{field_name} exceeds ledger precision") from exc
    if quantized != value:
        raise PortfolioProjectionError(f"{field_name} exceeds ledger scale")
    numerator, denominator = quantized.as_integer_ratio()
    return numerator * _UNITS_PER_CURRENCY // denominator


def _round_half_even(numerator: int, denominator: int) -> int:
    whole, residue = divmod(numerator, denominator)
    twice_residue = 2 * residue
    return whole + int(
        twice_residue > denominator or (twice_residue == denominator and whole % 2 == 1)
    )


def _ledger_decimal(units: int) -> Decimal:
    return Decimal((0, Decimal(units).as_tuple().digits, -_SCALE))
