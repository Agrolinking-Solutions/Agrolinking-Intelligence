"""
Rising and falling phases of a published forecast curve, with its highs and lows.

John (14 Dec 2026): the chart must show when a price is likely to rise and
when to fall over the next 6 months, not one straight line. The curve itself
comes from pipeline/drift_models.py (recent trend + usual seasonal pattern);
this module only describes it in words and turning points, so the website
and the daily content say the same thing as the line.

A phase ends where the curve turns by at least DIRECTION_FLAT_PCT from its
latest high or low (smaller wiggles are not a turn). A phase that moves less
than that in total is "flat".
"""

import numpy as np

from config.settings import DIRECTION_FLAT_PCT

OUTLOOK_DAYS = 180   # the 6_months horizon

WORDS = {"up": "Bullish (rising)", "down": "Bearish (falling)", "flat": "Steady"}


def turning_points(values, min_turn_pct=DIRECTION_FLAT_PCT):
    """Indices where the curve turns (a high before a fall, a low before a rise)."""
    v = np.asarray(values, dtype=float)
    if len(v) < 3:
        return []
    pts, ext_i, trend = [], 0, 0          # trend: +1 rising, -1 falling, 0 not yet known
    for i in range(1, len(v)):
        if trend == 0:                    # direction known once the curve has moved enough
            if abs(v[i] / v[0] - 1) * 100 >= min_turn_pct:
                trend, ext_i = (1 if v[i] > v[0] else -1), i
            continue
        if (trend == 1 and v[i] >= v[ext_i]) or (trend == -1 and v[i] <= v[ext_i]):
            ext_i = i                     # a new high (rising) or low (falling)
        elif abs(v[i] / v[ext_i] - 1) * 100 >= min_turn_pct:
            pts.append(ext_i)             # turned by enough: that high/low was a turning point
            trend, ext_i = -trend, i
    return pts


def phases(dates, values, start_date, start_price, min_turn_pct=DIRECTION_FLAT_PCT):
    """[{from, to, from_price, to_price, change_pct, direction, label}] covering the curve."""
    d = [str(start_date)] + [str(x) for x in dates]
    v = [float(start_price)] + [float(x) for x in values]
    cuts = [0] + [i + 1 for i in turning_points(v[1:], min_turn_pct)] + [len(v) - 1]
    cuts = sorted(set(cuts))
    out = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        pct = (v[b] - v[a]) / v[a] * 100 if v[a] else 0.0
        direction = "flat" if abs(pct) < min_turn_pct else ("up" if pct > 0 else "down")
        if out and out[-1]["direction"] == direction:      # merge two flat (or same-way) stretches
            prev = out.pop()
            a = d.index(prev["from"])
            pct = (v[b] - v[a]) / v[a] * 100 if v[a] else 0.0
        out.append({"from": d[a], "to": d[b], "from_price": round(v[a], 2), "to_price": round(v[b], 2),
                    "change_pct": round(pct, 2), "direction": direction, "label": WORDS[direction]})
    return out


def outlook(data, pattern_words=None):
    """
    Plain description of a forecast record's daily curve (05_forecast /
    06_validate output): phases, the expected high and low, and the overall
    6-month direction. None without a daily curve.
    """
    ds = data.get("daily_series") or {}
    # to the 6-month horizon (180 days), not the curve's 182 stored days, so
    # the outlook's change matches the 6_months figure (review 21 Dec 2026)
    dates, values = (ds.get("dates") or [])[:OUTLOOK_DAYS], (ds.get("values") or [])[:OUTLOOK_DAYS]
    start_price, start_date = data.get("last_known_price"), data.get("last_known_date")
    if not dates or not values or not start_price or not start_date:
        return None
    ph = phases(dates, values, start_date, start_price)
    v = np.asarray(values, dtype=float)
    hi, lo = int(v.argmax()), int(v.argmin())
    # today counts: if the curve only rises, the expected low is today's price
    today_point = {"date": str(start_date)[:10], "price": round(float(start_price), 2), "pct_from_today": 0.0}
    total = (v[-1] - float(start_price)) / float(start_price) * 100
    overall = "flat" if abs(total) < DIRECTION_FLAT_PCT else ("up" if total > 0 else "down")
    now = ph[0] if ph else None
    return {
        "overall_direction": overall,
        "overall_label": WORDS[overall],
        "overall_change_pct": round(float(total), 2),
        "now": None if not now else {"direction": now["direction"], "label": now["label"], "until": now["to"]},
        "expected_high": (today_point if v[hi] <= float(start_price) else
                          {"date": dates[hi], "price": round(float(v[hi]), 2),
                           "pct_from_today": round((v[hi] / float(start_price) - 1) * 100, 2)}),
        "expected_low": (today_point if v[lo] >= float(start_price) else
                         {"date": dates[lo], "price": round(float(v[lo]), 2),
                          "pct_from_today": round((v[lo] / float(start_price) - 1) * 100, 2)}),
        "phases": ph,
        "pattern_from": pattern_words,
        "note": "Turning points follow the commodity's usual seasonal pattern and recent real-price "
                "trend; week-to-week moves are not forecast - the range band shows how far prices "
                "usually stray.",
    }

