"""
AGROLINKING COMMODITY INTELLIGENCE SYSTEM
Quality Gate — run after the pipeline, before anything is committed/pushed.

Fails (exit code 1) if the data or the latest outputs are unfit to serve:
  - git conflict markers in the master dataset or feature files
  - NaN / Infinity anywhere in the latest validated, zonal or intelligence
    JSON (the API can't encode these — endpoints return 500)
  - a commodity missing from the latest validated forecast or state prices,
    or any missing / non-positive / non-finite point on its 6-month curve or
    range, or a range that does not contain its own line
  - the latest validated, zonal and intelligence files not from the same run
    (a step that failed quietly leaves yesterday's file as the newest)
  - "nan" rendered into the latest subscriber alert

Usage:
  python pipeline/quality_gate.py
"""

import os, sys, re, glob, json, math

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config.settings import PATHS, COMMODITIES, ROOT

CONFLICT_MARKER = re.compile(r"^(<<<<<<<|=======|>>>>>>>)", re.MULTILINE)
NAN_WORD        = re.compile(r"(?<![a-z])nan(?![a-z])")
DATE_IN_NAME    = re.compile(r"\d{4}-\d{2}-\d{2}")


def _reject_non_finite(token):
    raise ValueError(f"contains {token}")


def latest(pattern):
    files = sorted(glob.glob(pattern))
    return files[-1] if files else None


def check_conflict_markers(errors):
    paths = [PATHS["master"]]
    paths += glob.glob(os.path.join(ROOT, "data", "processed", "features", "*.csv"))
    for path in paths:
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            if CONFLICT_MARKER.search(f.read()):
                errors.append(f"git conflict markers in {os.path.relpath(path, ROOT)}")


def load_strict(path, errors):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f, parse_constant=_reject_non_finite)
    except ValueError as e:
        errors.append(f"{os.path.relpath(path, ROOT)}: {e}")
        return None


def check_outputs(errors):
    fc_dir = PATHS["forecasts_dir"]
    targets = {
        "validated":    os.path.join(fc_dir, "validated", "forecast_validated_*.json"),
        "zonal":        os.path.join(fc_dir, "zonal", "zonal_forecast_*.json"),
        "intelligence": os.path.join(ROOT, "outputs", "intelligence", "intelligence_*.json"),
    }
    loaded, stamps = {}, {}
    for name, pattern in targets.items():
        path = latest(pattern)
        if path is None:
            errors.append(f"no {name} output file found")
            continue
        loaded[name] = load_strict(path, errors)
        m = DATE_IN_NAME.search(os.path.basename(path))
        stamps[name] = m.group(0) if m else None
    if len(set(stamps.values())) > 1:
        errors.append("latest output files are from different runs: "
                      + ", ".join(f"{k} {v}" for k, v in stamps.items()))

    zonal = loaded.get("zonal")
    if zonal is not None:
        anchors = zonal.get("national_anchors", {})
        for commodity in COMMODITIES:
            price = (anchors.get(commodity) or {}).get("price")
            if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
                errors.append(f"state prices: {commodity} missing or invalid national price {price!r}")

    validated = loaded.get("validated")
    if validated is not None:
        validated = validated.get("forecasts", validated)
        for commodity in COMMODITIES:
            fc = validated.get(commodity)
            if fc is None:
                errors.append(f"validated forecast missing commodity: {commodity}")
                continue
            vals = fc.get("horizons", {}).get("daily", {}).get("ensemble", {}).get("values", [])
            price = vals[0] if vals else None
            if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
                errors.append(f"{commodity}: invalid daily price {price!r}")
            ens = fc.get("horizons", {}).get("6_months", {}).get("ensemble", {})
            line, lo, hi = ens.get("values") or [], ens.get("lower_ci") or [], ens.get("upper_ci") or []
            if not line or not (len(line) == len(lo) == len(hi)):
                errors.append(f"{commodity}: 6-month curve or range missing")
                continue
            ok = lambda x: isinstance(x, (int, float)) and math.isfinite(x) and x > 0
            bad = [i for i, (v, l, h) in enumerate(zip(line, lo, hi))
                   if not (ok(v) and ok(h) and isinstance(l, (int, float)) and math.isfinite(l)
                           and l >= 0 and l <= v <= h)]
            if bad:
                errors.append(f"{commodity}: {len(bad)} bad points on the 6-month curve/range (first day {bad[0] + 1})")

    alert = latest(os.path.join(PATHS["daily_alerts_dir"], "alert_validated_*.txt"))
    if alert:
        with open(alert, encoding="utf-8") as f:
            if NAN_WORD.search(f.read()):
                errors.append(f"{os.path.relpath(alert, ROOT)} contains 'nan' prices")


def run_gate() -> bool:
    errors = []
    check_conflict_markers(errors)
    check_outputs(errors)
    if errors:
        print("QUALITY GATE FAILED - do not commit or push these outputs:")
        for e in errors[:50]:
            print(f"  - {e}")
        if len(errors) > 50:
            print(f"  ... and {len(errors) - 50} more")
        return False
    print(f"QUALITY GATE PASSED - {len(COMMODITIES)} commodities, outputs valid")
    return True


if __name__ == "__main__":
    sys.exit(0 if run_gate() else 1)
