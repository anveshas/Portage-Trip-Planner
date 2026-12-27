"""Display-only filters for the planner page.

These format numbers and timestamps the gate already produced. They never change a
calculated value: an amount that is not a whole number is shown with its decimals,
and anything unrecognised is returned unchanged rather than guessed at.
"""

from datetime import datetime, timedelta

from django import template

register = template.Library()

IST = timedelta(hours=5, minutes=30)


def _whole(value):
    """The value as an int if it is exactly a whole number, else None. Never rounds."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


@register.filter
def inr(value):
    """50540 -> "50,540", matching the grouping the narrative uses.

    Fractional amounts keep their decimals; missing values render as an empty string.
    """
    if value is None:
        return ""
    number = _whole(value)
    if number is not None:
        return f"{number:,}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return value


@register.filter
def share_of(part, whole):
    """Percent of `whole` that `part` is, as an int clamped to 0-100, for progress bars.

    A zero, negative, or missing budget gives 0, so the bar width is always valid CSS.
    """
    try:
        part, whole = float(part), float(whole)
    except (TypeError, ValueError):
        return 0
    if whole <= 0 or part != part or whole != whole:  # also rejects NaN
        return 0
    return int(max(0.0, min(100.0, part * 100.0 / whole)))


@register.filter
def gap(left, right):
    """Absolute difference, used for "Left in budget" / "Over budget by"."""
    left, right = _whole(left), _whole(right)
    if left is None or right is None:
        return ""
    return abs(left - right)


@register.filter
def total_nights(stays):
    """Sum of nights across the plan's hotel stays."""
    total = 0
    for stay in stays or []:
        if isinstance(stay, dict):
            total += _whole(stay.get("nights")) or 0
    return total


@register.filter
def stamp(value):
    """RFC 3339 "2026-12-27T10:00:00+05:30" -> "27 Dec 2026, 10:00 IST".

    The time stays in the offset the gate wrote it in (it is not converted to the
    server's or viewer's zone), and that offset is labelled. Unparseable input is
    returned unchanged; the template also puts the raw value in a title attribute.
    """
    if value is None:
        return ""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return value
    text = f"{moment.day} {moment:%b %Y, %H:%M}"
    offset = moment.utcoffset()
    if offset is None:
        return text
    if offset == IST:
        return f"{text} IST"
    if offset == timedelta(0):
        return f"{text} UTC"
    sign = "+" if offset >= timedelta(0) else "-"
    minutes = abs(int(offset.total_seconds())) // 60
    return f"{text} UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"


@register.filter
def count_source(rows, source):
    """How many legs, stays or lines carry this source. Display only."""
    return sum(1 for row in rows or [] if isinstance(row, dict) and row.get("source") == source)
