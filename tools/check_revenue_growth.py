"""Checks for revenue growth (PLAN.md ledger R88 steps 1-2): growth is
year-over-year, a quarter against the quarter ending ~a year earlier,
matched by date. Acceleration (growth delta) is the change in that YoY
between the latest two quarters, so it needs 6 quarters; with fewer it's
unmeasured (None), never estimated from EPS growth.

The old code took dropna() columns 0,1,2,3 as q0,q1,q4,q5, i.e. compared the
latest quarter with the one 2 quarters back, and growth_prev fell back to
info's earningsGrowth (EPS growth). Ported from the parent's
test_revenue_growth.py. Offline: yfinance and EDGAR are stubbed.

Run: python tools/check_revenue_growth.py   (exit 0 when every check passes)
"""
import os
import sys
import math
import logging
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fetch_market  # noqa: E402

results = []
NAN = float("nan")


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))


class FakeTicker:
    def __init__(self, revenue, label="Total Revenue", extra=None, **info):
        dates = pd.bdate_range(end="2026-10-23", periods=80)
        n = len(dates)
        self.info = {"marketCap": 1e11, "currentPrice": 100.0, "grossMargins": 0.5, **info}
        self._bars = pd.DataFrame({"Close": [100.0] * n, "Adj Close": [100.0] * n, "High": [101.0] * n,
                                   "Low": [99.0] * n, "Volume": [1e6] * n}, index=dates)
        rows = {label: revenue, **(extra or {})}
        self.quarterly_financials = pd.DataFrame(
            {pd.Timestamp(k): [rows[r][k] * 1e9 for r in rows] for k in revenue}, index=list(rows))
        self.quarterly_cashflow = pd.DataFrame()
        self.upgrades_downgrades = pd.DataFrame()

    def history(self, **kw):
        return self._bars


def fetch(revenue, edgar_rev=None, label="Total Revenue", extra=None, **info):
    """revenue: {quarter_end: $bn}, newest first as yfinance orders it."""
    edgar_ret = ({pd.Timestamp(k).date(): v * 1e9 for k, v in edgar_rev.items()}, "us-gaap:Revenues [USD]") \
        if edgar_rev else (None, "off in this check")
    with patch("fetch_market.yf.Ticker", return_value=FakeTicker(revenue, label, extra, **info)), \
         patch("edgar.quarterly_revenue", return_value=edgar_ret):
        return fetch_market.fetch_ticker_data("TST", [], ["x"], layer_tickers=["TST"])


def check_true_yoy():
    # MU's real yfinance revenue on 2026-10-24 ($bn), the parent's case: latest column NaN.
    mu = {"2026-08-31": NAN, "2026-05-31": 41.456, "2026-02-28": 23.86,
          "2025-11-30": 13.643, "2025-08-31": 11.315, "2025-05-31": 9.301}
    r = fetch(mu, earningsGrowth=9.99)
    want = round(41.456 / 9.301 - 1, 4)
    check("growth is date-matched YoY, not 2 quarters back (old code: 2.0386)",
          r["growth_curr"] is not None and math.isclose(r["growth_curr"], want, abs_tol=1e-4), r["growth_curr"])
    check("growth_quarter names the quarter-end", r["growth_quarter"] == "2026-05-31", r["growth_quarter"])
    check("with 5 quarters, acceleration is unmeasured, not EPS growth (old code: earningsGrowth)",
          r["growth_prev"] is None and "growth_prev" in r["data_missing"], (r["growth_prev"], r["data_missing"]))


def check_six_quarters():
    six = {"2026-06-30": 15.0, "2026-03-31": 13.0, "2025-12-31": 12.0,
           "2025-09-30": 11.0, "2025-06-30": 10.0, "2025-03-31": 10.0}
    r = fetch(six)
    check("6 quarters give YoY for the latest two quarters (+50%, +30%)",
          math.isclose(r["growth_curr"], 0.5, abs_tol=1e-4) and math.isclose(r["growth_prev"], 0.3, abs_tol=1e-4),
          (r["growth_curr"], r["growth_prev"]))


def check_edgar_fill():
    # DLR's case (2026-10-28): yfinance's newest column empty; EDGAR has it and older quarters.
    yf_q = {"2026-06-30": NAN, "2026-03-31": 1.6352, "2025-12-31": 1.6347, "2025-09-30": 1.5772,
            "2025-06-30": 1.4932, "2025-03-31": 1.4076}
    ed = {"2026-06-30": 1.70, "2026-03-31": 1.6352, "2025-12-31": 1.6347, "2025-09-30": 1.5772,
          "2025-06-30": 1.4932, "2025-03-31": 1.4076, "2024-12-31": 1.4355, "2024-09-30": 1.4300}
    r = fetch(yf_q, edgar_rev=ed)
    check("EDGAR supplies the quarter yfinance leaves blank (growth_quarter 2026-06-30)",
          r["growth_quarter"] == "2026-06-30", r["growth_quarter"])
    check("acceleration measured from the EDGAR-filled series",
          r["growth_prev"] is not None and math.isclose(r["growth_prev"], round(1.6352 / 1.4076 - 1, 4), abs_tol=1e-4),
          r["growth_prev"])
    check("revenue_source names EDGAR", r["revenue_source"].startswith("yfinance + EDGAR"), r["revenue_source"])


def check_operating_revenue():
    """Yahoo stopped filling Total Revenue around 2026-12-08 and kept Operating
    Revenue (ledger R111): the run reads it rather than failing or going
    without revenue; Total Revenue still wins when both are there."""
    six = {"2026-06-30": 15.0, "2026-03-31": 13.0, "2025-12-31": 12.0,
           "2025-09-30": 11.0, "2025-06-30": 10.0, "2025-03-31": 10.0}
    gp = {k: v / 2 for k, v in six.items()}
    r = fetch(six, label="Operating Revenue", extra={"Gross Profit": gp})
    check("Operating Revenue alone gives YoY and acceleration (+50%, +30%)",
          None not in (r["growth_curr"], r["growth_prev"]) and math.isclose(r["growth_curr"], 0.5, abs_tol=1e-4) and math.isclose(r["growth_prev"], 0.3, abs_tol=1e-4),
          (r["growth_curr"], r["growth_prev"]))
    check("Operating Revenue alone gives the gross-margin delta (0.0, not missing)",
          r["gm_delta"] == 0.0 and "gm_delta" not in r["data_missing"], (r["gm_delta"], r["data_missing"]))
    check("the revenue field counts as seen, so the format check passes",
          "quarterly_financials.Total Revenue|Revenue|Operating Revenue" in r.get("_fields_seen", ()),
          r.get("_fields_seen"))
    both = fetch(six, extra={"Operating Revenue": {k: 1.0 for k in six}})   # flat: YoY 0 if read
    check("Total Revenue is preferred over Operating Revenue when both exist",
          math.isclose(both["growth_curr"], 0.5, abs_tol=1e-4) and both["revenue_source"].startswith("yfinance"),
          both["growth_curr"])


def check_margin_delta():
    """gm_delta compares adjacent quarters only (ledger R112): a missing middle
    quarter (DLR: no Q2 2026) leaves it missing instead of comparing Q3 with Q1,
    and gross profit is divided by the same quarter's revenue."""
    dlr = {"2026-09-30": 1.9024, "2026-03-31": 1.6352, "2025-12-31": 1.6347,
           "2025-09-30": 1.5772, "2025-06-30": 1.4932}
    gp = {k: v * 0.5 for k, v in dlr.items()}
    gp["2026-09-30"] = 1.9024 * 0.48
    r = fetch(dlr, extra={"Gross Profit": gp})
    check("a missing middle quarter leaves gm_delta missing (old code: Q3 vs Q1, -0.02)",
          r["gm_delta"] is None and "gm_delta" in r["data_missing"], (r["gm_delta"], r["data_missing"]))
    six = {"2026-06-30": 15.0, "2026-03-31": 13.0, "2025-12-31": 12.0,
           "2025-09-30": 11.0, "2025-06-30": 10.0, "2025-03-31": 10.0}
    gp = {"2026-06-30": NAN, "2026-03-31": 6.5, "2025-12-31": 4.8,
          "2025-09-30": 4.4, "2025-06-30": 4.0, "2025-03-31": 4.0}
    r = fetch(six, extra={"Gross Profit": gp})
    want = round(6.5 / 13.0 - 4.8 / 12.0, 4)
    check("gross profit is divided by the same quarter's revenue (Q1 vs Q4 when Q2's profit is blank)",
          r["gm_delta"] is not None and math.isclose(r["gm_delta"], want, abs_tol=1e-4), (r["gm_delta"], want))


def check_growth_history():
    """Step 2: each run stores growth_curr at its quarter-end; next quarter the
    stored value is growth_prev when EDGAR has none. The same quarter dated a
    few days apart by Yahoo and EDGAR is stored once (the parent's 2026-10-25 bug)."""
    import json, tempfile
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "growth_history.json")
        run1 = {"cooling": [{"ticker": "VRT", "growth_quarter": "2026-06-30", "growth_curr": 0.212, "growth_prev": None,
                             "revenue_source": "yfinance only", "data_missing": ["growth_prev"]},
                            {"ticker": "NONE", "growth_quarter": None, "growth_curr": None, "growth_prev": None}]}
        fetch_market.apply_growth_history(run1, path)
        check("growth history stores computed YoY only", json.load(open(path)) == {"VRT": {"2026-06-30": 0.212}},
              open(path).read())
        run2 = {"cooling": [{"ticker": "VRT", "growth_quarter": "2026-09-30", "growth_curr": 0.30, "growth_prev": None,
                             "revenue_source": "yfinance only", "data_missing": ["growth_prev"]}]}
        fetch_market.apply_growth_history(run2, path)
        t = run2["cooling"][0]
        check("next quarter, the stored YoY measures acceleration EDGAR can't",
              t["growth_prev"] == 0.212 and "growth_prev" not in t["data_missing"]
              and "growth_history.json (2026-06-30)" in t["revenue_source"], t)
        mu = lambda q: {"compute": [{"ticker": "SMCI", "growth_quarter": q, "growth_curr": 0.93, "growth_prev": 1.22,
                                     "revenue_source": "x", "data_missing": []}]}
        fetch_market.apply_growth_history(mu("2026-07-03"), path)
        fetch_market.apply_growth_history(mu("2026-06-30"), path)
        stored = json.load(open(path))["SMCI"]
        check("one entry per quarter when the source date shifts by days", list(stored) == ["2026-06-30"], stored)


def run():
    logging.disable(logging.CRITICAL)
    check_true_yoy()
    check_six_quarters()
    check_edgar_fill()
    check_operating_revenue()
    check_margin_delta()
    check_growth_history()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
