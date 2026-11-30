"""Decide which daily bars still need a paper decision.

The first start only looks at the newest bar. After that, a restart walks
forward through bars it slept through. A date that was already decided is
left alone, so a wake-up cannot place the same trade twice.
"""

from __future__ import annotations


def slice_frames(coins: dict, day: str) -> dict:
    """Keep only bars on or before day, so a catch-up cannot see the future."""
    sliced = {}
    for symbol, frame in coins.items():
        dates = list(frame.get("date") or [])
        indexes = [index for index, date in enumerate(dates) if date <= day]
        if not indexes:
            continue
        piece = {}
        for key, values in frame.items():
            if isinstance(values, list) and len(values) == len(dates):
                piece[key] = [values[index] for index in indexes]
            else:
                piece[key] = values
        sliced[symbol] = piece
    return sliced


def dates_to_catch_up(all_dates: list[str], last_decision_date: str | None) -> list[str]:
    ordered = sorted({date for date in all_dates if date})
    if not ordered:
        return []
    if not last_decision_date:
        return [ordered[-1]]
    return [date for date in ordered if date > last_decision_date]
