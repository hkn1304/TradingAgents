"""Forecast horizons: the one list used by the prompts, the web API and the summary card."""

from __future__ import annotations

from typing import NamedTuple


class Horizon(NamedTuple):
    label: str      # shown in report headings
    scope: str      # completes "predictions must be scoped to ..."
    guidance: str   # what to focus on


HORIZONS: dict[str, Horizon] = {
    "today": Horizon(
        "Today",
        "today (intraday price action and end-of-day close)",
        "Focus on the next 4–8 hours. Use 1H/4H price action, intraday key levels, "
        "and immediate catalysts only. Targets should be reachable within the session.",
    ),
    "tomorrow": Horizon(
        "Tomorrow",
        "tomorrow (next trading session open, high, low, close)",
        "Focus on the next trading session. Reference daily chart structure, overnight news "
        "catalysts, and the current key levels. Targets should be reachable within 1–2 sessions.",
    ),
    "week": Horizon(
        "This Week",
        "this week (next 5 trading days)",
        "Focus on the next 5–7 trading days. Reference weekly pivots, any scheduled macro "
        "events (FOMC, CPI, earnings), and the multi-day trend.",
    ),
    "month": Horizon(
        "This Month",
        "this month (next 3-4 weeks)",
        "Focus on the next 3–4 weeks. Reference monthly trend, key macro data releases, "
        "and medium-term support/resistance zones.",
    ),
    "longterm": Horizon(
        "Long-term",
        "the long term (3 or more months)",
        "Focus on the next 3 or more months. Reference structural fundamentals, the "
        "long-term trend, and major macro/geopolitical drivers.",
    ),
}

DEFAULT_HORIZON = "week"

# Names used before the lists were merged; saved templates and browsers still hold them.
_OLD_NAMES = {"intraday": "today", "1day": "tomorrow", "1week": "week", "1month": "month"}


def normalize_horizon(value: str | None) -> str:
    """Return the current name for a horizon. Raises ValueError when it is unknown."""
    key = (value or DEFAULT_HORIZON).strip().lower()
    key = _OLD_NAMES.get(key, key)
    if key not in HORIZONS:
        raise ValueError(f"horizon must be one of: {', '.join(HORIZONS)}")
    return key
