"""Plain decimal formatting shared by schemas, services and templates (``AGENTS.md`` §2.2).

It lives in ``app.core`` so that ``app.schemas`` can use it without importing ``app.services``
(``app.services.finops.core`` imports the FinOps schemas, so the reverse would be a cycle).
"""

from __future__ import annotations

from decimal import Decimal


def format_decimal_plain(value: object) -> str:
    """Return ``value`` as a plain decimal string without exponent or trailing zeros.

    ``Decimal("1234.567890120000")`` becomes ``"1234.56789012"`` and ``Decimal("0E-8")`` becomes
    ``"0"``; the numeric value never changes. ``None`` and ``""`` become ``""``.
    """
    if value is None or value == "":
        return ""
    d = Decimal(str(value))
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text
