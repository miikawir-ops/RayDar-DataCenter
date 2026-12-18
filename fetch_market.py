"""
fetch_market.py — Market data pipeline for RayDar Data Center.

Fetches all data needed by score_engine.py from free sources:
  - yfinance  : prices, revenue, gross margins, volume, short interest
  - SEC EDGAR : quarterly revenue yfinance lacks (edgar.py, from the parent)
  - feedparser: news headlines for keyword scoring

Adapted from the parent AI value chain agent's fetch_market.py (the parent's code as copied here at ebc5d6f,
2026-08-31; reference/ was removed in ledger R88).
Sub-layer swap (Part B2 of DATACENTER_RAYDAR_SPEC.md): the parent's single
"Data center" layer becomes 5 sub-layers (cooling/networking/optical/
compute/colocation), defined in config.py. Sub-layer definitions live in
config.py; everything else — including the layer-filtered news scoring
mechanism (v4 fix from the parent, non-negotiable per Part A6) — is reused
unchanged, just remapped from layers to sub-layers.

The hyperscaler capex overlay (MSFT/GOOGL/AMZN/META) comes from capex.py,
shared unchanged with the parent (ledger R98); it's a different concept
from the per-ticker capex_div (a sub-layer company's own capex/OCF ratio).

Returns:
  run_pipeline()       -> {"sub_layers": {sub_layer_id: [ticker dicts]},
                            "meta": {"generic_feed_failures": [...]}}
  fetch_macro()         -> dict with vix, yield_10y_change, nasdaq_vs_spx_20d
  fetch_trading_sessions() -> completed US sessions (dates), raises if unavailable
"""

import json
import math
import re
import statistics
import logging
import datetime
import argparse
import feedparser
import pandas as pd
import yfinance as yf
from pathlib import Path
from zoneinfo import ZoneInfo

import edgar
from config import SUB_LAYERS, MODEL_VERSION, COMPANY_NAMES, GENERIC_BOTTLENECK_KEYWORDS

log = logging.getLogger(__name__)

# ── Session dating (ledger R33b/R36, R40, R101) ───────────────────────────────
# A run's data belongs to the last completed US session, decided once per run
# from the exchange calendar (^GSPC's daily rows: one per session) and the
# clock in US/Eastern, never from the run's own date: a session is complete
# once its date is past, or it is today and 16:00 ET has passed. Every price
# series is then cut at that session, and a series without a usable bar for
# it is missing data, never the session before under the new date (R101: the
# parent's 01:17 UTC run on 2026-11-13 got an empty 11-12 bar for all 52
# tickers, and dropping it scored 11-11 prices as 11-12). Early-close days
# (13:00 ET) are treated as closing at 16:00: a run between 13:00 and 16:00
# on those days uses the previous session, which is conservative rather than
# wrong.
US_EASTERN        = ZoneInfo("America/New_York")
SESSION_CLOSE_ET  = datetime.time(16, 0)
SESSION_REFERENCE = "^GSPC"   # trading calendar: one daily bar per US session
MAX_SESSION_AGE_DAYS = 7
# More than this share of companies without a bar for the session means
# Yahoo hasn't got the session's bars (R101), not that a few companies lack
# them: the run fails instead of publishing a page without prices.
MAX_NO_SESSION_BAR_SHARE = 0.5

# ── Data-format checks (ledger R44) ───────────────────────────────────────────
# A field missing for one company is a data gap (None + data_missing). A field
# missing for EVERY company, or a column missing from the daily bars, means
# yfinance's data format changed; scoring on without it would quietly turn it
# into a 0 or a gap everywhere (as happened to the analyst data, ledger R35),
# so the run fails instead.

class SchemaError(RuntimeError):
    """A column or field the pipeline reads is missing from yfinance's data."""


class SessionDataError(RuntimeError):
    """Most companies have no bar for the session the run belongs to (R101)."""


TICKER_BAR_COLUMNS = ("Close", "Adj Close", "High", "Low", "Volume")

# Buy-side grades counted by the analyst signal (the list the old code used),
# among actions within the last ANALYST_WINDOW_DAYS up to the session
# (ledger R49; the original code had no time window).
BUY_GRADES = ("Buy", "Strong Buy", "Overweight", "Outperform", "Positive")
ANALYST_WINDOW_DAYS = 30
INDEX_BAR_COLUMNS  = ("Close",)

# Per-company fields the pipeline reads; each must be present for at least
# one company in a run.
EXPECTED_FIELDS = (
    "info.marketCap",
    "info.currentPrice|regularMarketPrice",
    "info.grossMargins",
    "info.shortPercentOfFloat",
    "quarterly_financials.Total Revenue|Revenue|Operating Revenue",
    "quarterly_financials.Gross Profit|GrossProfit",
    "quarterly_cashflow.Capital Expenditure|CapitalExpenditure",
    "quarterly_cashflow.Operating Cash Flow|OperatingCashFlow",
    "upgrades_downgrades.ToGrade",
)

# Known breaks that are already tracked: logged as an error on every run
# instead of failing it, until the fix named here ships. Each one expires:
# once MODEL_VERSION reaches `expires_at` (the release with the fix bumps
# it), or once the field is no longer read at all, the exemption itself fails
# the run until it's removed (ledger R48). Nothing else may be added here
# without Ray's approval.
KNOWN_FORMAT_BREAKS = {}   # the analyst break (ledger R35) was fixed by R45 item 1

# Revenue rows in quarterly_financials, in order of preference. Yahoo stopped
# filling Total Revenue for every company around 2026-12-08 (yfinance issues
# #3083, #3095) while Operating Revenue stayed; for all 12 companies here it
# gave the same YoY as the stored Total Revenue figures, and equals Gross
# Profit + Cost Of Revenue in every quarter (ledger R111). Total Revenue stays
# first, so it's used again if Yahoo restores it. Operating Revenue can differ
# from total revenue for banks; none are tracked here.
REVENUE_LABELS = ("Total Revenue", "Revenue", "Operating Revenue")


def revenue_row(financials):
    """The first revenue row of quarterly_financials in REVENUE_LABELS, or None."""
    for label in REVENUE_LABELS:
        if label in financials.index:
            return financials.loc[label]
    return None


def require_columns(hist, columns, label):
    """Raise SchemaError if non-empty daily bars lack a column the pipeline reads."""
    if hist is not None and not hist.empty:
        absent = [c for c in columns if c not in hist.columns]
        if absent:
            raise SchemaError(f"{label}: daily bars have no {absent} column — yfinance data format "
                              "changed? Failing the run rather than scoring without it (ledger R44)")


def check_exemptions():
    """Raise SchemaError if a format-break exemption has expired or is stale (ledger R48)."""
    for field, ex in KNOWN_FORMAT_BREAKS.items():
        if MODEL_VERSION >= ex["expires_at"]:
            raise SchemaError(f"The exemption for {field} expired at model_version {ex['expires_at']} "
                              f"(now {MODEL_VERSION}): remove it from KNOWN_FORMAT_BREAKS, so the "
                              "check covers that field again (ledger R48)")
        if field not in EXPECTED_FIELDS:
            raise SchemaError(f"The exemption for {field} covers a field the pipeline no longer "
                              "reads: remove it from KNOWN_FORMAT_BREAKS (ledger R48)")


def check_fields(tickers: list):
    """Raise SchemaError if an expected field is missing for every company fetched."""
    check_exemptions()
    if not tickers:
        return          # nothing fetched at all: a fetch failure, handled as missing data
    for field in EXPECTED_FIELDS:
        if any(field in t.get("_fields_seen", ()) for t in tickers):
            continue
        if field in KNOWN_FORMAT_BREAKS:
            log.error(f"Known data-format break: {field} is missing for all {len(tickers)} "
                      f"companies — {KNOWN_FORMAT_BREAKS[field]['reason']} (exemption expires at "
                      f"model_version {KNOWN_FORMAT_BREAKS[field]['expires_at']})")
            continue
        raise SchemaError(f"{field} is missing for all {len(tickers)} companies — yfinance data "
                          "format changed? Failing the run rather than scoring without it (ledger R44)")


def completed_dates(index, now: datetime.datetime = None) -> list:
    """
    The dates in a daily-bar index whose US session has closed: any date
    before today (US/Eastern), and today once 16:00 ET has passed. A row
    counts by its date alone, empty or not: Yahoo blanks the Close of the
    session that has just closed for a while after 00:00 UTC (ledger R41,
    R101), and that session still happened. `now` is for tests.
    """
    now_et = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(US_EASTERN)
    today, closed = now_et.date(), now_et.time() >= SESSION_CLOSE_ET
    return [d for d in (ts.date() for ts in index) if d < today or (d == today and closed)]


def session_bars(hist, session: datetime.date = None, label: str = "", now: datetime.datetime = None):
    """
    (bars, has_session): the daily bars up to and including `session`, with
    trailing empty (NaN Close) rows removed, and whether the last bar left is
    that session's. Without a session (tools, the CLI) it is the series' own
    last completed date. When has_session is False, the caller treats the
    series as missing for this run: the bar before is another session's
    price, not this one's (R101). Each dropped bar is logged with `label`.
    """
    if hist is None or hist.empty:
        return hist, False
    if session is None:
        done = completed_dates(hist.index, now)
        if not done:
            return hist.iloc[0:0], False
        session = done[-1]
    later = [ts.date() > session for ts in hist.index]
    if any(later):
        log.info(f"  {label or 'bars'}: dropped {sum(later)} bar(s) after session {session}")
        hist = hist[[not x for x in later]]
    while not hist.empty and pd.isna(hist["Close"].iloc[-1]):
        log.info(f"  {label or 'bars'}: dropped empty (NaN close) bar dated {hist.index[-1].date()}")
        hist = hist.iloc[:-1]
    has_session = not hist.empty and hist.index[-1].date() == session
    if not has_session:
        last = hist.index[-1].date() if not hist.empty else None
        log.warning(f"  {label or 'bars'}: no bar for session {session} (last usable: {last}) — "
                    "treated as missing this run, not as that session's price (R101)")
    return hist, has_session


def _finite_or_none(result: dict, data_missing: list) -> dict:
    """
    Any NaN or infinite number that still reaches a computed value becomes
    None and is named in data_missing (decision #6, ledger R41), so it can't
    be scored or written to the page. price_history loses its NaN points
    and is named if it had any.
    """
    for key, value in result.items():
        if isinstance(value, float) and not math.isfinite(value):
            result[key] = None
            if key not in data_missing:
                data_missing.append(key)
    hist = result.get("price_history")
    if hist and any(not math.isfinite(p) for p in hist):
        keep = [i for i, p in enumerate(hist) if math.isfinite(p)]
        result["price_history"] = [hist[i] for i in keep]
        if result.get("price_history_dates"):           # keep each point's date aligned
            result["price_history_dates"] = [result["price_history_dates"][i] for i in keep]
        if "price_history" not in data_missing:
            data_missing.append("price_history")
    return result


def fetch_trading_sessions(now: datetime.datetime = None) -> list:
    """
    Completed US trading sessions (datetime.date, oldest first) from the
    reference series' daily bars. Colour confirmation takes its expected
    sessions from here, so a market holiday is never reported as a missing
    day (ledger R40).

    Raises instead of returning an empty or stale calendar: without it the
    run would silently treat no sessions as expected, so the run fails
    loudly instead (R40). A session's row counts even when its Close is
    empty (completed_dates, R101): the last one is the session the run's
    data belongs to.
    """
    try:
        bars = yf.Ticker(SESSION_REFERENCE).history(period="1mo")
        require_columns(bars, INDEX_BAR_COLUMNS, SESSION_REFERENCE)
        sessions = completed_dates(bars.index, now) if bars is not None else []
    except Exception as e:
        raise RuntimeError(f"Trading-session calendar unavailable ({SESSION_REFERENCE} daily bars): {e}") from e
    if not sessions:
        raise RuntimeError(f"Trading-session calendar unavailable: {SESSION_REFERENCE} returned no completed daily bars")
    today_et = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(US_EASTERN).date()
    if (today_et - sessions[-1]).days > MAX_SESSION_AGE_DAYS:
        raise RuntimeError(f"Trading-session calendar is stale: latest {SESSION_REFERENCE} session is "
                           f"{sessions[-1]}, more than {MAX_SESSION_AGE_DAYS} days before {today_et}")
    return sessions

# Removed 2026-11-18 (ledger R103), both dead, so no headline was lost:
# feeds.reuters.com (host doesn't resolve; last archived 2020-06) and
# finance.yahoo.com/news/rssindex (404 since at least 2026-10-11).
# Replacements would add headlines and change scores: the January review.
GENERIC_FEEDS = [
    "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines",
    "https://www.cnbc.com/id/20910258/device/rss/rss.html",
]

ALL_TICKERS = [
    t for layer in SUB_LAYERS.values()
    for t in layer["tickers"]
]

# Reverse lookup: ticker → sub_layer_id
TICKER_TO_LAYER = {
    ticker: layer_id
    for layer_id, layer in SUB_LAYERS.items()
    for ticker in layer["tickers"]
}


def _feed_failed(feed) -> bool:
    """A feed that returned nothing because it failed, not because there was
    no news: feedparser doesn't raise on a dead host or an HTTP error, it
    sets bozo / status (ledger R103, from the parent's 877b6b1). A feed with
    entries, or an empty 200, hasn't failed."""
    if feed.entries:
        return False
    status = feed.get("status")
    return bool(feed.bozo) or status is None or status != 200


def fetch_ticker_headlines(tickers: list, max_per_ticker: int = 10) -> tuple:
    """
    Fetch Yahoo Finance RSS for each specific ticker.

    v4 fix (from parent, reused unchanged): ticker symbol is stored
    separately and NOT prepended to headline text. Previously:
    f"{ticker} {title}".lower() caused cross-layer contamination —
    one sub-layer's keywords matched another sub-layer's ticker headlines
    because the ticker appeared as text prefix on every headline.

    Now: headlines are cleanly separated by ticker ownership.
    score_news_velocity() filters by layer_tickers to prevent cross-contamination.

    Returns (headlines, failed_tickers). failed_tickers is the set of
    tickers whose feed failed this run (raised, or _feed_failed) — callers use
    this to mark news_velocity as missing rather than a misleadingly
    clean 0.0 (fetch-failure rule, CLAUDE.md).
    """
    headlines = []
    failed_tickers = set()
    for ticker in tickers:
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US"
        try:
            feed = feedparser.parse(url)
            if _feed_failed(feed):
                failed_tickers.add(ticker.upper())
                continue
            for entry in feed.entries[:max_per_ticker]:
                title   = entry.get("title", "")
                summary = entry.get("summary", "")[:200]
                if title:
                    headlines.append({
                        "text":   f"{title} {summary}".lower(),  # NO ticker prefix
                        "title":  " ".join(title.lower().split()),  # story identity across feeds
                        "ticker": ticker.upper(),                  # stored separately
                        "source": "ticker",
                    })
        except Exception as e:
            log.debug(f"  Ticker feed failed ({ticker}): {e}")
            failed_tickers.add(ticker.upper())
    return headlines, failed_tickers


def fetch_generic_headlines(max_per_feed: int = 20) -> tuple:
    """
    Fetch generic business news as supplementary signal.

    Returns (headlines, failed_feeds). failed_feeds is the list of feed
    URLs that failed this run (raised, or _feed_failed) — not attributable to a single
    ticker/sub-layer, so it's surfaced at the pipeline level instead.
    """
    headlines = []
    failed_feeds = []
    for url in GENERIC_FEEDS:
        try:
            feed = feedparser.parse(url)
            if _feed_failed(feed):
                log.warning(f"Generic feed failed ({url}): status {feed.get('status')}, {feed.get('bozo_exception')}")
                failed_feeds.append(url)
                continue
            for entry in feed.entries[:max_per_feed]:
                title   = entry.get("title", "")
                summary = entry.get("summary", "")[:200]
                if title:
                    headlines.append({
                        "text":   f"{title} {summary}".lower(),
                        "title":  " ".join(title.lower().split()),  # story identity across feeds
                        "ticker": "",      # no ticker — generic source
                        "source": "generic",
                    })
        except Exception as e:
            log.warning(f"Generic feed failed ({url}): {e}")
            failed_feeds.append(url)
    return headlines, failed_feeds


def fetch_all_headlines() -> tuple:
    """
    Fetch ticker-specific (primary) + generic (supplementary) headlines.

    Returns (headlines, failed_ticker_feeds, failed_generic_feeds).
    """
    log.info("  Fetching ticker-specific headlines...")
    ticker_headlines, failed_ticker_feeds = fetch_ticker_headlines(ALL_TICKERS, max_per_ticker=10)
    log.info(f"  Got {len(ticker_headlines)} ticker-specific headlines")
    if failed_ticker_feeds:
        log.warning(f"  Ticker feed fetch failed for: {sorted(failed_ticker_feeds)}")

    log.info("  Fetching generic news headlines...")
    generic_headlines, failed_generic_feeds = fetch_generic_headlines(max_per_feed=20)
    log.info(f"  Got {len(generic_headlines)} generic headlines")
    if failed_generic_feeds:
        log.warning(f"  Generic feed fetch failed for: {failed_generic_feeds}")

    return ticker_headlines + generic_headlines, failed_ticker_feeds, failed_generic_feeds


def score_news_velocity(
    headlines: list,
    context_keywords: list,
    brand_keywords: list = None,
    layer_tickers: list = None,
) -> float:
    """
    Score news velocity with sub-layer-ownership filtering.

    v4 fix (from parent, reused unchanged): ticker-specific headlines are
    ONLY counted for the sub-layer that owns that ticker. This prevents
    cross-contamination where one sub-layer's ticker headlines were being
    counted for another sub-layer.

    Brand/context split (added post-4a-checkpoint): a bare brand-name
    mention (e.g. "Vertiv") is guaranteed in almost every headline about
    that ticker regardless of real news content — ownership is already
    established via the headline's `ticker` field. So for TICKER-sourced
    headlines, only a context_keywords hit counts as a real match; brand
    name alone does not. For GENERIC headlines (no ticker field), a brand
    match still counts, since brand name is the only way to tie an
    unattributed headline to a specific company.

    Algorithm (ledger R45 item 3 replaced the brand rule above):
      - Ticker headline (this sub-layer's ticker): 2.0 pts if it has a context
        keyword (this sub-layer's terms or the shared supply terms) AND names
        the company whose feed it came from (config.COMPANY_NAMES, whole word).
      - Generic headline: 1.0 pt only through a term specific to this
        sub-layer. The shared supply keywords ("backlog", "sold out", ...) are
        in every sub-layer's list, so on their own they'd add the same story
        to all five; a bare brand name no longer counts at all.
      - Each story counts once per sub-layer, however many feeds carry it
        (same title); a ticker-feed copy is considered before a generic one.
      - Ticker headline from ANOTHER sub-layer's ticker → SKIPPED entirely.
    brand_keywords is no longer used for scoring.

    Cap: 20 weighted points → scaled to 0-10 output range.
    """
    context_lower  = [kw.lower() for kw in context_keywords]
    shared         = {kw.lower() for kw in GENERIC_BOTTLENECK_KEYWORDS}
    specific_lower = [kw for kw in context_lower if kw not in shared]
    # Normalise layer tickers to uppercase for comparison
    layer_tickers_upper = set(t.upper() for t in (layer_tickers or []))

    def names_company(text: str, ticker: str) -> bool:
        return any(re.search(r"(?<![a-z0-9])" + re.escape(n) + r"(?![a-z0-9])", text)
                   for n in COMPANY_NAMES.get(ticker, ()))

    counted = set()
    weighted_hits = 0.0
    ticker_first = sorted(headlines, key=lambda h: 0 if isinstance(h, dict) and h.get("source") == "ticker" else 1)
    for h in ticker_first:
        if isinstance(h, dict):
            text      = h.get("text", "")
            source    = h.get("source", "generic")
            h_ticker  = h.get("ticker", "").upper()
            story     = h.get("title") or text
        else:
            # Legacy string format fallback
            text     = h.lower()
            source   = "generic"
            h_ticker = ""
            story    = text

        # ── Sub-layer ownership filter ──────────────────────────────────────
        # Ticker-specific headlines only count for the sub-layer that owns the ticker
        if source == "ticker" and layer_tickers_upper:
            if h_ticker not in layer_tickers_upper:
                continue   # skip — belongs to a different sub-layer
        if story in counted:
            continue       # the same story from another feed already counted

        if source == "ticker":
            if any(kw in text for kw in context_lower) and names_company(text, h_ticker):
                weighted_hits += 2.0
                counted.add(story)
        elif any(kw in text for kw in specific_lower):
            weighted_hits += 1.0
            counted.add(story)

    # Cap at 20 weighted points, scale to 0-10 output
    return round(min(weighted_hits, 20.0) / 2.0, 1)


def margin_delta(gm_row, rev_row):
    """Gross-margin change between the two newest quarters with both gross
    profit and revenue, matched by date; None unless they are adjacent
    quarters (75-105 days apart, as in quarterly_yoy). The old code took each
    row's two newest non-empty columns, so a missing middle quarter compared
    non-adjacent quarters (DLR: Q3 2026 against Q1 2026), and a gap in one
    row only could divide one quarter's profit by another's revenue (ledger
    R112)."""
    gp  = {pd.Timestamp(k).date(): float(v) for k, v in gm_row.dropna().items()}
    rev = {pd.Timestamp(k).date(): float(v) for k, v in rev_row.dropna().items()}
    ends = sorted(set(gp) & set(rev), reverse=True)
    if len(ends) < 2 or not 75 <= (ends[0] - ends[1]).days <= 105:
        return None
    gm_c = gp[ends[0]] / rev[ends[0]] if rev[ends[0]] else 0
    gm_p = gp[ends[1]] / rev[ends[1]] if rev[ends[1]] else 0
    return round(gm_c - gm_p, 4)


def merged_revenue(ticker: str, yf_revenue: dict) -> tuple:
    """({quarter_end: revenue}, source). EDGAR fills the quarters yfinance
    lacks (older ones for acceleration, and a newest one yfinance leaves
    blank), only from a concept that matches yfinance where both exist.
    From the parent's fetch_market.py (ledger R88)."""
    revenue = dict(yf_revenue)
    edgar_rev, edgar_note = edgar.quarterly_revenue(ticker, revenue)
    if not edgar_rev:
        return revenue, f"yfinance only (EDGAR: {edgar_note})"
    for d, v in edgar_rev.items():
        if not any(abs((d - y).days) <= edgar.DATE_TOL_DAYS for y in revenue):
            revenue[d] = v
    return revenue, f"yfinance + EDGAR {edgar_note}"


def quarterly_yoy(revenue: dict) -> tuple:
    """(growth_curr, growth_prev, latest_quarter_end) from {quarter_end: revenue}.

    YoY is a quarter against the quarter ending 350-380 days earlier, matched
    by date, not column position (the old code compared the latest quarter
    with the one 2 quarters back and called it YoY, ledger R88). growth_prev
    is the YoY of the quarter before the latest one, so it needs 6 quarters
    of revenue. Anything without its year-earlier quarter is None, never a
    stand-in. From the parent's fetch_market.py.
    """
    ends = sorted(revenue, reverse=True)
    if not ends:
        return None, None, None

    def yoy(end):
        prior = next((p for p in ends if 350 <= (end - p).days <= 380), None)
        base  = revenue[prior] if prior is not None else None
        return round((revenue[end] - base) / abs(base), 4) if base else None

    q0 = ends[0]
    q1 = next((e for e in ends[1:] if 75 <= (q0 - e).days <= 105), None)
    return yoy(q0), (yoy(q1) if q1 is not None else None), q0


def fetch_ticker_data(ticker: str, headlines: list, context_keywords: list,
                      brand_keywords: list = None, layer_tickers: list = None,
                      failed_ticker_feeds: set = None, session: datetime.date = None):
    data_missing = []
    try:
        t    = yf.Ticker(ticker)
        info = t.info

        # Prices come from completed-session daily bars only (ledger R42): no
        # live intraday quote reaches scoring or the cards. One unadjusted
        # fetch serves both uses: "Adj Close" is the dividend-adjusted series
        # the signals have always used (identical to the default
        # auto-adjusted Close), while Close/High/Low are the traded prices
        # for the price, the day's move and the 52-week range. Without a bar
        # for the run's session, every price value is missing (R101).
        bars    = t.history(period="1y", auto_adjust=False)
        require_columns(bars, TICKER_BAR_COLUMNS, ticker)
        hist, has_session = session_bars(bars, session, label=ticker)
        if not has_session and hist is not None:
            hist = hist.iloc[0:0]
        seen    = set()     # expected fields present for this company (check_fields)
        if info.get("marketCap") is not None:
            seen.add("info.marketCap")
        if info.get("currentPrice") or info.get("regularMarketPrice"):
            seen.add("info.currentPrice|regularMarketPrice")
        if info.get("grossMargins") is not None:
            seen.add("info.grossMargins")
        if info.get("shortPercentOfFloat") is not None:
            seen.add("info.shortPercentOfFloat")
        closes  = hist["Adj Close"].tolist() if not hist.empty else []
        traded  = hist["Close"].tolist() if not hist.empty else []

        price = round(float(traded[-1]), 2) if traded else None
        if price is None:
            data_missing.append("price")
        if len(traded) >= 2 and traded[-2]:
            price_act = round((traded[-1] - traded[-2]) / traded[-2], 4)
        else:
            price_act = None
            data_missing.append("price_act")

        year = hist[hist.index > hist.index[-1] - pd.Timedelta(weeks=52)] if not hist.empty else hist
        week52_high = round(float(year["High"].max()), 2) if not year.empty else None
        if week52_high is None:
            data_missing.append("week52_high")
        week52_low = round(float(year["Low"].min()), 2) if not year.empty else None
        if week52_low is None:
            data_missing.append("week52_low")

        # Yahoo's marketCap follows the live quote, so it's rescaled to the
        # session close. (sharesOutstanding x close doesn't work: for DELL it
        # covers one share class only, about half the company.)
        live_quote = info.get("currentPrice") or info.get("regularMarketPrice")
        if info.get("marketCap") and live_quote and traded:
            market_cap = round(info["marketCap"] * traded[-1] / live_quote)
        else:
            market_cap = None
            data_missing.append("market_cap")
        gross_margin = info.get("grossMargins")
        if gross_margin is None:
            data_missing.append("gross_margin")

        # Sparkline: the last six months, sampled back from the last session
        # so the line ends at the session close, with each point's own date
        # for the chart labels (ledger R43).
        recent = hist[hist.index >= hist.index[-1] - pd.DateOffset(months=6)] if not hist.empty else hist
        if not recent.empty:
            step   = max(1, len(recent) // 30)
            picked = recent.iloc[::-step].iloc[:30].iloc[::-1]
            price_history       = [round(float(v), 2) for v in picked["Adj Close"]]
            price_history_dates = [ts.date().isoformat() for ts in picked.index]
        else:
            price_history, price_history_dates = [], []
            data_missing.append("price_history")
        volumes = hist["Volume"].tolist() if not hist.empty else []

        if len(closes) >= 21:
            price_30d = round((closes[-1] / closes[-21] - 1), 4)
        else:
            price_30d = None
            data_missing.append("price_30d_return")

        vol_avg = sum(volumes[-20:]) / 20 if len(volumes) >= 20 else None
        if vol_avg and volumes:
            vol_spike = round(volumes[-1] / vol_avg, 2)
        else:
            vol_spike = None
            data_missing.append("vol_spike")

        # Momentum (ledger R45 item 2): the last 5 sessions' return against the
        # average (compound) 5-session pace of the last 63 sessions (about 90
        # days); 1.0 means exactly in line with that trend. The excess over the pace is measured
        # in units of the pace when the trend is clear, and of the typical
        # 5-session move when the trend is weaker than that noise. For a clear
        # uptrend this is the old ratio. Fixed: two negative returns no longer
        # make a positive momentum, a near-flat 90 days can't blow the ratio up,
        # and the windows are 5 and 63 sessions (the old ones spanned 4
        # sessions, and divided a 62-session return as if it were 18 five-
        # session periods). Fewer than 69 sessions, or a NaN in the window, is
        # missing data.
        window = closes[-69:]
        if len(window) == 69 and all(math.isfinite(c) for c in window):
            ret_5d = closes[-1] / closes[-6] - 1
            pace   = (closes[-1] / closes[-64]) ** (5 / 63) - 1
            moves  = [closes[i] / closes[i - 5] - 1 for i in range(len(closes) - 63, len(closes))]
            scale  = max(abs(pace), statistics.pstdev(moves))
            price_momentum = round(1 + (ret_5d - pace) / scale, 2) if scale > 0 else 1.0
            price_momentum = max(-5.0, min(5.0, price_momentum))
        else:
            price_momentum = None
            data_missing.append("price_momentum")

        growth_curr       = None
        growth_prev       = None
        growth_quarter    = None   # quarter-end of growth_curr
        revenue_source    = "none"
        gm_delta          = None
        revenue_quarterly = None
        financials        = None

        try:
            financials = t.quarterly_financials
            if financials is not None and not financials.empty:
                rev_row = revenue_row(financials)
                if rev_row is not None:
                    seen.add("quarterly_financials.Total Revenue|Revenue|Operating Revenue")
                    yf_rev = {pd.Timestamp(k).date(): float(v) for k, v in rev_row.dropna().items()}
                    revenue, revenue_source = merged_revenue(ticker, yf_rev)
                    growth_curr, growth_prev, growth_quarter = quarterly_yoy(revenue)

                gm_row   = None
                for label in ["Gross Profit", "GrossProfit"]:
                    if label in financials.index:
                        gm_row = financials.loc[label]
                        seen.add("quarterly_financials.Gross Profit|GrossProfit")
                        break
                if gm_row is not None and rev_row is not None:
                    gm_delta = margin_delta(gm_row, rev_row)
        except Exception as e:
            log.debug(f"  {ticker} quarterly error: {e}")

        if gm_delta is None:
            data_missing.append("gm_delta")

        if growth_curr is None:
            try:
                if financials is not None and not financials.empty:
                    rev_row = revenue_row(financials)
                    if rev_row is not None:
                        rev_vals = [v for v in rev_row.values
                                    if v is not None and str(v) != "nan" and v == v]
                        if rev_vals:
                            revenue_quarterly = float(rev_vals[0])
            except Exception:
                pass
            growth_curr = info.get("revenueGrowth")
            if growth_curr is not None:
                revenue_source = "yfinance info.revenueGrowth"
        # No fallback for growth_prev: earningsGrowth is EPS growth, not
        # revenue. Without 6 quarters, acceleration is unmeasured (None).

        if revenue_quarterly is None:
            data_missing.append("revenue_quarterly")
        if growth_curr is None:
            data_missing.append("growth_curr")
        if growth_prev is None:
            data_missing.append("growth_prev")

        # Analyst grades (ledger R45 item 1, R49): per-action rows from
        # upgrades_downgrades. t.recommendations is a monthly summary table
        # without grades in yfinance 1.4 and 1.7, which scored every company 0
        # (ledger R35). Counted: how many actions within the 30 days up to the
        # session set a buy-side grade, at most the 10 most recent of them (the
        # original code's limit). No actions in the window is a real 0; a
        # failed fetch or no table at all is missing data (None + data_missing).
        analyst_upgrades = None
        try:
            ud = t.upgrades_downgrades
            if ud is not None and "ToGrade" in ud.columns:
                seen.add("upgrades_downgrades.ToGrade")
                if not ud.empty:
                    upto    = session or (hist.index[-1].date() if not hist.empty else datetime.date.today())
                    dates   = pd.Index([ts.date() for ts in ud.index])
                    inside  = (dates > upto - datetime.timedelta(days=ANALYST_WINDOW_DAYS)) & (dates <= upto)
                    recent  = ud[inside].sort_index().tail(10)
                    analyst_upgrades = int(recent["ToGrade"].isin(BUY_GRADES).sum())
        except Exception as e:
            log.debug(f"  {ticker} upgrades_downgrades error: {e}")
        if analyst_upgrades is None:
            data_missing.append("analyst_upgrades")

        short_int_change = None
        try:
            short_info = info.get("shortPercentOfFloat")
            if short_info is not None:
                short_int_change = round((short_info - 0.05) * -1, 4)
            else:
                data_missing.append("short_int_change")
        except Exception:
            data_missing.append("short_int_change")

        capex_div = None
        try:
            cf = t.quarterly_cashflow
            if cf is not None and not cf.empty:
                capex_row = None
                ocf_row   = None
                for label in ["Capital Expenditure", "CapitalExpenditure"]:
                    if label in cf.index:
                        capex_row = cf.loc[label]
                        seen.add("quarterly_cashflow.Capital Expenditure|CapitalExpenditure")
                        break
                for label in ["Operating Cash Flow", "OperatingCashFlow"]:
                    if label in cf.index:
                        ocf_row = cf.loc[label]
                        seen.add("quarterly_cashflow.Operating Cash Flow|OperatingCashFlow")
                        break
                if capex_row is not None and ocf_row is not None:
                    capex_val = abs(capex_row.dropna().iloc[0]) if not capex_row.dropna().empty else None
                    ocf_val   = ocf_row.dropna().iloc[0] if not ocf_row.dropna().empty else None
                    if ocf_val and ocf_val > 0 and capex_val is not None:
                        capex_div = round(min(capex_val / ocf_val, 1.0), 4)
        except Exception as e:
            log.debug(f"  {ticker} capex error: {e}")
        if capex_div is None:
            data_missing.append("capex_div")

        # News velocity — sub-layer-filtered to prevent cross-contamination.
        # Only this sub-layer's ticker headlines + generic headlines are counted.
        # If this ticker's own RSS feed failed, news_velocity is unreliable —
        # a computed 0.0 here would be indistinguishable from a genuine
        # no-signal read, so it's marked missing instead (fetch-failure rule).
        ticker_feed_failed = bool(failed_ticker_feeds) and ticker.upper() in failed_ticker_feeds
        if ticker_feed_failed:
            news_velocity = None
            data_missing.append("news_velocity")
        else:
            news_velocity = score_news_velocity(
                headlines,
                context_keywords,
                brand_keywords=brand_keywords,
                layer_tickers=layer_tickers,   # ← ownership filter
            )

        return _finite_or_none({
            "ticker":            ticker,
            "name":              info.get("longName") or info.get("shortName", ticker),
            "price":             round(float(price), 2) if price is not None else None,
            "currency":          info.get("currency", "USD"),
            "growth_curr":       growth_curr,
            "growth_prev":       growth_prev,
            "growth_quarter":    growth_quarter.isoformat() if growth_quarter else None,
            "revenue_source":    revenue_source,
            "gm_delta":          gm_delta,
            "gross_margin":      gross_margin,
            "news_velocity":     news_velocity,
            "capex_div":         capex_div,
            "vol_spike":         vol_spike,
            "price_act":         price_act,
            "analyst_upgrades":  analyst_upgrades,
            "short_int_change":  short_int_change,
            "price_30d_return":  price_30d,
            "price_history":     price_history,
            "price_history_dates": price_history_dates,
            "week52_high":       week52_high,
            "week52_low":        week52_low,
            "market_cap":        market_cap,
            "revenue_quarterly": revenue_quarterly,
            "price_momentum":    price_momentum,
            "peer_outperformance": None,
            "analyst_count":     info.get("numberOfAnalystOpinions", 0),
            "sector":            info.get("sector", "N/A"),
            "data_date":         hist.index[-1].date().isoformat() if not hist.empty else None,
            "data_age_note":     "Quarterly financials are the latest reported quarter and can be several months old",
            "data_missing":      data_missing,
            "_fields_seen":      sorted(seen),
            "_session_bar":      has_session,
        }, data_missing)

    except SchemaError:
        raise
    except Exception as e:
        log.warning(f"  {ticker}: fetch failed — {e}")
        return None


def add_peer_outperformance(ticker_list: list) -> list:
    valid = [t for t in ticker_list if t and t.get("price_30d_return") is not None]
    if not valid:
        return ticker_list
    avg_30d = sum(t["price_30d_return"] for t in valid) / len(valid)
    for t in ticker_list:
        if t and t.get("price_30d_return") is not None:
            t["peer_outperformance"] = round(t["price_30d_return"] - avg_30d, 4)
    return ticker_list


def fetch_macro(session: datetime.date = None) -> dict:
    """
    Each of the three macro signals is fetched independently — one
    signal's failure must not blank out the others (previously a single
    shared try/except meant an exception on the 2nd or 3rd fetch discarded
    an already-successful 1st fetch and returned hardcoded defaults for
    everything). Missing signals are None, listed in data_missing —
    never a hardcoded fallback number (fetch-failure rule, CLAUDE.md).
    A series without a bar for the run's session is missing too (R101).
    """
    log.info("  Fetching macro signals...")
    result = {"vix": None, "yield_10y_change": None, "nasdaq_vs_spx_20d": None}
    data_missing = []

    try:
        # Last completed session's close, not the live quote (ledger R42).
        vix_bars = yf.Ticker("^VIX").history(period="5d")
        require_columns(vix_bars, INDEX_BAR_COLUMNS, "^VIX")
        vix_hist, vix_ok = session_bars(vix_bars, session, label="^VIX")
        if vix_ok:
            result["vix"] = round(float(vix_hist["Close"].iloc[-1]), 2)
        else:
            data_missing.append("vix")
    except SchemaError:
        raise
    except Exception as e:
        log.warning(f"  VIX fetch error: {e}")
        data_missing.append("vix")

    try:
        tnx = yf.Ticker("^TNX").history(period="35d")
        require_columns(tnx, INDEX_BAR_COLUMNS, "^TNX")
        tnx, tnx_ok = session_bars(tnx, session, label="^TNX")
        if tnx_ok and len(tnx) >= 21:
            result["yield_10y_change"] = round(
                (tnx["Close"].iloc[-1] - tnx["Close"].iloc[-21]) * 100, 2
            )
        else:
            data_missing.append("yield_10y_change")
    except SchemaError:
        raise
    except Exception as e:
        log.warning(f"  10Y yield fetch error: {e}")
        data_missing.append("yield_10y_change")

    try:
        nasdaq = yf.Ticker("^IXIC").history(period="25d")
        spx    = yf.Ticker("^GSPC").history(period="25d")
        require_columns(nasdaq, INDEX_BAR_COLUMNS, "^IXIC")
        require_columns(spx, INDEX_BAR_COLUMNS, "^GSPC")
        nasdaq, nasdaq_ok = session_bars(nasdaq, session, label="^IXIC")
        spx, spx_ok       = session_bars(spx, session, label="^GSPC")
        if nasdaq_ok and spx_ok and len(nasdaq) >= 20 and len(spx) >= 20:
            nasdaq_ret = nasdaq["Close"].iloc[-1] / nasdaq["Close"].iloc[-20] - 1
            spx_ret    = spx["Close"].iloc[-1]    / spx["Close"].iloc[-20]    - 1
            result["nasdaq_vs_spx_20d"] = round(nasdaq_ret - spx_ret, 4)
        else:
            data_missing.append("nasdaq_vs_spx_20d")
    except SchemaError:
        raise
    except Exception as e:
        log.warning(f"  Nasdaq/SPX fetch error: {e}")
        data_missing.append("nasdaq_vs_spx_20d")

    result = _finite_or_none(result, data_missing)
    result["data_missing"] = data_missing
    if data_missing:
        log.warning(f"  Macro data missing: {data_missing}")
    else:
        log.info(f"  Macro: VIX={result['vix']} "
                 f"yield_chg={result['yield_10y_change']}bps "
                 f"nasdaq_rel={result['nasdaq_vs_spx_20d']*100:.1f}%")
    return result


GROWTH_HISTORY_FILE = "growth_history.json"   # persisted on the data branch, like scores_history.json


def apply_growth_history(results: dict, path: str = GROWTH_HISTORY_FILE) -> None:
    """Persist each ticker's YoY revenue growth at its quarter-end, and use
    the stored history for growth_prev (the YoY of the quarter before
    growth_quarter): a fallback when EDGAR has none (an EDGAR outage), and a
    cross-check when it does. {ticker: {"YYYY-MM-DD": yoy}}. A value only
    ever comes from a computed YoY, never an estimate. From the parent's
    fetch_market.py (ledger R88)."""
    p = Path(path)
    try:
        hist = json.loads(p.read_text()) if p.exists() else {}
    except Exception as e:
        log.warning(f"  {path} unreadable, starting a new one: {e}")
        hist = {}
    for tickers in results.values():
        for t in (tickers or []):
            q, g = t.get("growth_quarter"), t.get("growth_curr")
            if not q or g is None:
                continue
            mine = hist.setdefault(t["ticker"], {})
            q0   = datetime.date.fromisoformat(q)
            prev = next(((d, v) for d, v in sorted(mine.items(), reverse=True)
                         if 75 <= (q0 - datetime.date.fromisoformat(d)).days <= 105), None)
            if prev and t.get("growth_prev") is None:
                t["growth_prev"] = prev[1]
                t["revenue_source"] = f"{t.get('revenue_source', '')}; prev YoY from {path} ({prev[0]})"
                t["data_missing"] = [m for m in t.get("data_missing", []) if m != "growth_prev"]
            elif prev and abs(t["growth_prev"] - prev[1]) > 0.01:
                log.warning(f"  {t['ticker']}: previous-quarter YoY {t['growth_prev']:+.1%} "
                            f"disagrees with stored {prev[1]:+.1%} for {prev[0]}")
            # One entry per quarter: Yahoo and EDGAR date the same quarter a few
            # days apart (the parent's MU 2026-08-31 vs 2026-09-03), so a changed
            # label replaces the stored one instead of adding a duplicate.
            for d in [d for d in mine if d != q and abs((datetime.date.fromisoformat(d) - q0).days) <= edgar.DATE_TOL_DAYS]:
                del mine[d]
            mine[q] = g
    p.write_text(json.dumps(hist, indent=1, sort_keys=True))


def run_pipeline(portfolio_file: str = "portfolio.json", session: datetime.date = None) -> dict:
    """
    Returns {"sub_layers": {sub_layer_id: [ticker dicts]}, "meta": {...}}.
    "meta" carries pipeline-level flags that aren't attributable to one
    ticker — currently generic_feed_failures (see fetch_generic_headlines).
    Prices are cut at `session`; if most companies have no bar for it,
    raises SessionDataError (R101).
    """
    log.info("Fetching all headlines (ticker-specific + generic)...")
    headlines, failed_ticker_feeds, failed_generic_feeds = fetch_all_headlines()
    results   = {}
    for layer_id, layer_config in SUB_LAYERS.items():
        log.info(f"  Sub-layer: {layer_config['name']}")
        tickers_data = []
        layer_tickers = layer_config["tickers"]
        for ticker in layer_tickers:
            log.info(f"    Fetching {ticker}...")
            # Ownership filter on this ticker alone: the whole sub-layer's
            # list here gave every ticker in it the same, pooled news score
            # (the parent's c74acc1 bug, ledger R88 step 4).
            data = fetch_ticker_data(
                ticker, headlines,
                layer_config["context_keywords"],
                brand_keywords=layer_config["brand_keywords"],
                layer_tickers=[ticker],
                failed_ticker_feeds=failed_ticker_feeds,
                session=session,
            )
            if data:
                tickers_data.append(data)
        tickers_data      = add_peer_outperformance(tickers_data)
        results[layer_id] = tickers_data
        log.info(f"    {len(tickers_data)}/{len(layer_tickers)} tickers OK")
    fetched = [t for ts in results.values() for t in ts]
    no_bar  = [t["ticker"] for t in fetched if not t.get("_session_bar", True)]
    if fetched and len(no_bar) > MAX_NO_SESSION_BAR_SHARE * len(fetched):
        raise SessionDataError(f"{len(no_bar)} of {len(fetched)} companies have no bar for session {session} "
                               f"({', '.join(no_bar)}): Yahoo hasn't got the session's bars yet (R41, R101). "
                               "Failing the run rather than publishing without prices or under the wrong date")
    apply_growth_history(results)
    check_fields(fetched)
    for t in fetched:
        t.pop("_fields_seen", None)
        t.pop("_session_bar", None)
    return {
        "sub_layers": results,
        "meta": {
            "generic_feed_failures": failed_generic_feeds,
            # Companies scored without this session's bar (under the cutoff
            # above); the page names them until a later run fills them (R114).
            "no_session_bar":        no_bar,
            "companies_fetched":     len(fetched),
        },
    }


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S"
    )

    parser = argparse.ArgumentParser()
    parser.add_argument("--macro",  action="store_true", help="Macro data only")
    parser.add_argument("--layer",  type=str, default=None, help="One sub-layer only")
    parser.add_argument("--news",   action="store_true", help="Test news fetch + scoring")
    parser.add_argument("--capex",  action="store_true", help="Hyperscaler capex aggregate only (capex.py)")
    args = parser.parse_args()

    if args.capex:
        import capex
        print("\nFetching hyperscaler capex (capex.py)...")
        print(json.dumps(capex.fetch(), indent=2, default=str))

    elif args.macro:
        print("\nFetching macro signals...")
        macro = fetch_macro()
        print(json.dumps(macro, indent=2))
        if macro.get("data_missing"):
            print(f"\n⚠ Macro data missing this run: {macro['data_missing']}")

    elif args.news:
        print("\nTesting news fetch and velocity scoring (sub-layer-filtered)...")
        headlines, failed_ticker_feeds, failed_generic_feeds = fetch_all_headlines()
        ticker_count  = sum(1 for h in headlines if isinstance(h, dict) and h.get("source") == "ticker")
        generic_count = sum(1 for h in headlines if isinstance(h, dict) and h.get("source") == "generic")
        print(f"\nTotal headlines: {len(headlines)}")
        print(f"  Ticker-specific: {ticker_count} (weight ×2, sub-layer-filtered)")
        print(f"  Generic:         {generic_count} (weight ×1, keyword-matched)")
        if failed_ticker_feeds:
            print(f"\n⚠ Ticker feed fetch failed for: {sorted(failed_ticker_feeds)}")
        if failed_generic_feeds:
            print(f"⚠ Generic feed fetch failed for: {failed_generic_feeds}")

        print("\nNews velocity by sub-layer (filtered — no cross-contamination):")
        for layer_id, layer in SUB_LAYERS.items():
            score = score_news_velocity(
                headlines,
                layer["context_keywords"],
                brand_keywords=layer["brand_keywords"],
                layer_tickers=layer["tickers"],
            )
            bar   = "█" * int(score)
            print(f"  {layer_id:<12} {score:>4.1f}  {bar}")

        print("\nSanity check — cooling sub-layer with NO ownership filter (old broken behaviour):")
        score_unfiltered = score_news_velocity(
            headlines,
            SUB_LAYERS["cooling"]["context_keywords"],
            brand_keywords=SUB_LAYERS["cooling"]["brand_keywords"],
        )
        print(f"  cooling (unfiltered): {score_unfiltered}")
        score_filtered = score_news_velocity(
            headlines,
            SUB_LAYERS["cooling"]["context_keywords"],
            brand_keywords=SUB_LAYERS["cooling"]["brand_keywords"],
            layer_tickers=SUB_LAYERS["cooling"]["tickers"],
        )
        print(f"  cooling (filtered):   {score_filtered}  ← realistic score")

        print("\nHeadline ownership check (cross-contamination check):")
        print("  Each ticker's headlines should only appear under its own sub-layer.")
        for ticker, layer_id in TICKER_TO_LAYER.items():
            n = sum(1 for h in headlines
                     if isinstance(h, dict) and h.get("source") == "ticker"
                     and h.get("ticker", "").upper() == ticker)
            print(f"  {ticker:<6} → {layer_id:<12} ({n} headlines)")

    elif args.layer:
        if args.layer not in SUB_LAYERS:
            print(f"Unknown sub-layer. Choose from: {list(SUB_LAYERS.keys())}")
        else:
            print(f"\nFetching {args.layer} sub-layer only...")
            headlines, failed_ticker_feeds, failed_generic_feeds = fetch_all_headlines()
            if failed_generic_feeds:
                print(f"⚠ Generic feed fetch failed for: {failed_generic_feeds}")
            layer     = SUB_LAYERS[args.layer]
            tickers   = []
            for ticker in layer["tickers"]:
                print(f"  Fetching {ticker}...")
                data = fetch_ticker_data(
                    ticker, headlines,
                    layer["context_keywords"],
                    brand_keywords=layer["brand_keywords"],
                    layer_tickers=[ticker],          # this ticker's own news (R88 step 4)
                    failed_ticker_feeds=failed_ticker_feeds,
                )
                if data:
                    tickers.append(data)
            tickers = add_peer_outperformance(tickers)
            print(json.dumps(tickers, indent=2, default=str))

    else:
        print("\nRunning full pipeline...")
        pipeline_result  = run_pipeline()
        data             = pipeline_result["sub_layers"]
        generic_failures = pipeline_result["meta"]["generic_feed_failures"]
        if generic_failures:
            print(f"\n⚠ Generic feed fetch failed this run for: {generic_failures}")
        for layer_id, tickers in data.items():
            print(f"\n{layer_id.upper()} — {len(tickers)} tickers")
            for t in tickers:
                g_curr  = t.get("growth_curr")
                g_prev  = t.get("growth_prev")
                delta   = round(g_curr - g_prev, 3) if g_curr and g_prev else "N/A"
                gm      = f"{t.get('gross_margin', 0)*100:.0f}%" if t.get("gross_margin") else "N/A"
                missing = t.get("data_missing") or []
                flag    = f"  ⚠ missing: {missing}" if missing else ""
                print(f"  {t['ticker']:<6} price=${t['price']:<8} "
                      f"growth={str(g_curr):<8} delta={str(delta):<8} "
                      f"GM={gm:<6} news={t.get('news_velocity')}{flag}")
        print(f"\n✅ Pipeline complete — {sum(len(v) for v in data.values())} tickers")
