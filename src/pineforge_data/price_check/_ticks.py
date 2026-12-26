"""The price precision of a file and arithmetic on its decimal grid."""

from collections.abc import Iterable
from fractions import Fraction
from math import floor, isfinite, ulp

from .numbers import js_round, js_string


def places(value: float) -> int:
    digits, _, exponent = repr(float(value)).partition("e")
    return max(0, len(digits.partition(".")[2].rstrip("0")) - int(exponent or "0"))


def file_decimals(prices: Iterable[float]) -> int:
    """Allow two extra places, but at most fifteen significant digits at the largest price."""
    largest = 0.0
    most = 0
    for price in prices:
        if abs(price) > largest:
            largest = abs(price)
        if not price.is_integer():
            most = max(most, places(price))
    if not largest:
        return 2
    digits, _, exponent = js_string(largest).partition("e")
    whole, _, fraction = digits.partition(".")
    width = len(whole) if whole != "0" else len(fraction.lstrip("0")) - len(fraction)
    return max(0, min(most + 2, 15 - width - int(exponent or "0")))


class Grid:
    """Round a weighted price once, with exact arithmetic near a half step."""

    def __init__(self, step: float | None, decimals: int) -> None:
        self.unit = Fraction(1, 10**decimals) if step is None else Fraction(str(step))
        self.step = float(self.unit)

    def price(
        self, first: float, weight: int, total: int, second: float = 0, other: int = 0,
    ) -> float:
        """Return the nearest step to (first * weight + second * other) / total."""
        left = first * weight
        right = second * other
        units = (left + right) / total / self.step if self.step else float("inf")
        if isfinite(units) and self.step >= 1e-300:
            uncertainty = max(1e-6, 8 * ulp(max(abs(left), abs(right))) / total / self.step)
            if abs(units - floor(units) - 0.5) > uncertainty:
                return self._multiple(js_round(units))
        exact = Fraction(str(first)) * weight
        if other:
            exact += Fraction(str(second)) * other
        ratio = exact / (total * self.unit)
        lower, rest = divmod(ratio.numerator, ratio.denominator)
        return self._multiple(lower + (2 * rest >= ratio.denominator))

    def _multiple(self, count: int) -> float:
        return count * self.unit.numerator / self.unit.denominator
