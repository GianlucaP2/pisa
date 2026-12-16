"""Events: how pisa writes an event's price."""

from typing import Any


def price_words(price: dict[str, Any] | None) -> str | None:
    """An event's price range as pisa writes it ("25-40 EUR"), None for none."""
    if not price:
        return None
    low, high, currency = price.get("min"), price.get("max"), price.get("currency") or ""
    shown = f"{low:g}" if low is not None else ""
    if high is not None and high != low:
        shown = f"{shown}-{high:g}" if shown else f"{high:g}"
    return f"{shown} {currency}".strip() or None
