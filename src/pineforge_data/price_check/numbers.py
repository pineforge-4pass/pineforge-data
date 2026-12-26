"""Rounding and decimal spellings used in price reports."""

from math import floor, isinf, isnan


def js_round(value: float) -> int:
    """Round a finite number to the nearest integer, breaking ties upwards."""
    lower = floor(value)
    return lower + (value - lower >= 0.5)


def js_string(value: float) -> str:
    """Write the shortest decimal, using exponents only outside [1e-6, 1e21)."""
    if value == 0:
        return "0"
    if value < 0:
        return "-" + js_string(-value)
    if isnan(value):
        return "NaN"
    if isinf(value):
        return "Infinity"
    significand, marker, power = repr(float(value)).partition("e")
    if not marker:
        return significand.removesuffix(".0")
    exponent = int(power)
    if exponent < -6 or exponent >= 21:
        return f"{significand}e{exponent:+d}"
    digits = significand.replace(".", "")
    if exponent < 0:
        return "0." + "0" * (-1 - exponent) + digits
    return digits.ljust(exponent + 1, "0")


def whole(value: float) -> int | float:
    """Keep whole quantities as integers when the report goes to JSON."""
    if isinstance(value, int) or not value.is_integer():
        return value
    if 2**53 < abs(value) < 1e21:
        return int(js_string(value))
    return int(value)
