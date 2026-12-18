"""
render.py — HTML dashboard generator for RayDar Data Center (PLAN.md step 6).

Adapted from render.py in the parent's code as copied here at ebc5d6f (1782 lines). Reuses the dark hero, laser
beam, chain status bar, sub-layer cards with ratings/forecasts, expand
panels, and heat trail (Part A5/A6) — with fixes and deliberate scope cuts,
both stated explicitly here and in the commit message, not left as silent
omissions.

Fixed during the port (decision #6 — same anti-pattern as every other file
this session, just at the render layer this time):
  - company_rating()/rating_forecast(): reference did
    `(t_scored.get("fund_delta") or 0) * 100` — a None fund_delta (delta
    genuinely uncomputable) silently became 0, and company_rating() turned
    that into a real-looking "B" grade, indistinguishable from a ticker
    with a genuinely flat, known delta. Now: delta=None -> rating=None,
    rendered as a muted "—" badge, never a fabricated letter grade.
  - rating_forecast()'s elif chain had no guard for a missing rating — it
    would silently fall through to the `else: # D` branch, mislabeling
    missing data as a real D-rated failing company. Guarded explicitly now.
  - save_scores_history() assumed `result["best"]` is always a dict
    (checked via `"best" in result`, then `.get(...)`) — but 5a's design
    means `best` can be `None` (every ticker in a sub-layer insufficient).
    Fixed to check `result.get("best")` truthy, not just key presence.
  - Macro card values: reference did `macro_data.get("vix", 0)` — the same
    bug already fixed in fetch_macro()/score_engine.py this session (a
    `.get(key, default)` default is never used when the key is present
    with value `None`). Missing macro fields now show "—" instead of a
    fabricated 0 or crashing on `None > 30`.

Dropped, explicitly:
  - Next Nvidia Radar section — next_nvidia.py doesn't exist, no
    equivalent in Part B.
  - AI-generated analysis narrative / "One Action" pick / track record —
    analyze.py doesn't exist, no equivalent in this project's spec.
  - EARNINGS_WATCH / earnings-soon badges — reference hardcoded specific
    per-ticker earnings-month guesses with no real data source backing
    them. Fabricating dates would violate the core data-honesty rule
    (CLAUDE.md), so this feature is dropped rather than carried over with
    invented dates.
  - Email/Telegram delivery — no .env/secrets configured for this
    project, no deploy target yet (PLAN.md step 7). Delivery is HTML file
    + console print only.

Added (5b overlay, decision #1 — visually distinct from sub-layer scores,
never blended into them): capex direction strip + beneficiary-map display,
positioned above the sub-layer cards.
"""

import os
import json
import logging
import datetime
from pathlib import Path

from config import SUB_LAYERS, MODEL_VERSION

log = logging.getLogger(__name__)

SCORES_HISTORY_FILE = "scores_history.json"
# Link previews (ledger R92); the image is built by tools/make_og_images.py.
SITE_URL         = "https://datacenter.raydar.fi/"
SITE_TITLE       = "RayDar Data Center — bottleneck intelligence"
# NYSE full-day holidays, as published at nyse.com/markets/hours-calendars
# (read 2026-12-17; it lists 2026-2028). The staleness banner counts trading
# days with them (ledger R112). Early closes (13:00 ET) aren't listed: the
# banner then treats the day as closing at 16:00, which only delays it.
# Extend the list when NYSE publishes 2029; tools/check_confirmation.py fails
# once it no longer covers the next calendar year.
NYSE_HOLIDAYS = (
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
    "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
)
NYSE_HOLIDAYS_THROUGH = 2028

SITE_DESCRIPTION = ("Daily bottleneck signals for AI data center infrastructure, from cooling and networking "
                    "to colocation, built from fundamentals, news and price action.")
OG_IMAGE_ALT     = "RayDar Data Center title over the data center ecosystem poster"
# config.MODEL_VERSION: the first history entry under a new version is flagged
# methodology_change (for backtests). The page compares nothing across
# versions, marks the last old-version day in the heat trail, and shows
# METHOD_NOTE, dated, for METHOD_NOTE_DAYS calendar days after it (ledger R88,
# the parent's rule).
METHOD_NOTE      = ("Revenue growth is now true year-over-year (each quarter against the same quarter a year "
                    "earlier), with SEC filings filling quarters Yahoo Finance lacks, and each company's news is "
                    "scored on its own feed. Earlier colours rested on a 2-quarter calculation; colour changes "
                    "from this date reflect the fix, not a market move.")
METHOD_NOTE_DAYS = 7
# Sessions kept in the history: enough for the heat trail's 90 calendar
# days (about 64 sessions), now that the history persists between runs.
MAX_HISTORY_DAYS    = 70

CC = {
    "Red":    {"bg": "#FCEBEB", "border": "#E24B4A", "pill": "#E24B4A", "pft": "#FCEBEB", "lbl": "Hot",     "tc": "#791F1F"},
    "Orange": {"bg": "#FAEEDA", "border": "#EF9F27", "pill": "#EF9F27", "pft": "#FAEEDA", "lbl": "Emerging", "tc": "#633806"},
    "Green":  {"bg": "#EAF3DE", "border": "#639922", "pill": "#639922", "pft": "#EAF3DE", "lbl": "Neutral",  "tc": "#27500A"},
    "Blue":   {"bg": "#E6F1FB", "border": "#378ADD", "pill": "#378ADD", "pft": "#E6F1FB", "lbl": "Easing",   "tc": "#0C447C"},
}

SUB_LAYER_SUBTITLES = {
    "cooling":    "liquid cooling",
    "networking": "switch silicon",
    "optical":    "800G → 1.6T",
    "compute":    "server integration",
    "colocation": "data center real estate",
}


def pp(fund_delta: float | None) -> float | None:
    """fund_delta (a fraction, 0.371) in percentage points (37.1), the unit the
    rating thresholds are written in (ledger R90)."""
    return fund_delta * 100 if fund_delta is not None else None


def company_rating(delta: float | None, color: str, is_hype: bool) -> str | None:
    """
    A/B/C/D rating for individual companies; delta is the growth delta in
    percentage points (pp(fund_delta)). The fraction used to come in, so
    "> 20" needed +2,000 pp and A never appeared (ledger R90). C is a drop
    below DECEL_THRESHOLD in pp (-5), as in the parent. Returns None (not a
    fabricated letter) when delta is None — see module docstring.
    """
    if delta is None:
        return None
    if color in ("Red", "Orange") and delta > 20 and not is_hype:
        return "A"
    elif color in ("Red", "Orange", "Green") and delta > 0 and not is_hype:
        return "B"
    elif is_hype or delta < -5:   # decelerating: score_engine.DECEL_THRESHOLD in pp
        return "C"
    else:
        return "B"


def rating_forecast(current_rating: str | None, delta: float | None, delta_band: str,
                    is_hype: bool, color: str) -> dict:
    """
    Forecast where rating is heading based on momentum signals; delta is in
    percentage points, like company_rating's (ledger R90). Explicit
    guard for a missing rating — reference's elif chain had none, so a
    missing rating would silently fall through to `else: # D`.
    """
    if current_rating is None:
        return {"direction": "—", "target": None, "label": "Insufficient data",
                "color": "#888780", "reason": "fund_delta could not be computed this run"}

    accelerating   = delta_band == "accelerating"
    decelerating   = delta_band == "decelerating"
    hot_layer      = color in ("Red", "Orange")
    real_hype_risk = is_hype and delta < 0

    if current_rating == "A":
        if decelerating and real_hype_risk:
            return {"direction": "↓", "target": "C", "label": "Warning — hype peaking",
                    "color": "#E24B4A", "reason": "Growth decelerating with hype risk"}
        elif decelerating:
            return {"direction": "↓", "target": "B", "label": "Watch for pullback",
                    "color": "#EF9F27", "reason": "Growth decelerating from peak"}
        else:
            return {"direction": "→", "target": "A", "label": "Holding strong",
                    "color": "#27500A", "reason": "Sustained acceleration"}
    elif current_rating == "B":
        if accelerating and hot_layer:
            return {"direction": "↑", "target": "A", "label": "Upgrade likely",
                    "color": "#27500A", "reason": "Accelerating into bottleneck layer"}
        elif real_hype_risk or (decelerating and delta < -10):
            return {"direction": "↓", "target": "C", "label": "Downgrade risk",
                    "color": "#E24B4A", "reason": "Growth slowing with hype or sharp delta drop"}
        elif decelerating:
            return {"direction": "↓", "target": "C", "label": "Watch closely",
                    "color": "#EF9F27", "reason": "Growth decelerating — monitor next quarter"}
        else:
            return {"direction": "→", "target": "B", "label": "Stable",
                    "color": "#378ADD", "reason": "Fundamentals holding steady"}
    elif current_rating == "C":
        if accelerating and not real_hype_risk:
            return {"direction": "↑", "target": "B", "label": "Recovery signal",
                    "color": "#EF9F27", "reason": "Momentum improving — watch for confirmation"}
        elif real_hype_risk and decelerating:
            return {"direction": "↓", "target": "D", "label": "Avoid",
                    "color": "#E24B4A", "reason": "Hype unwinding with deteriorating fundamentals"}
        else:
            return {"direction": "→", "target": "C", "label": "Still cautious",
                    "color": "#EF9F27", "reason": "No clear recovery signal yet"}
    else:  # D
        if accelerating:
            return {"direction": "↑", "target": "C", "label": "Early recovery",
                    "color": "#EF9F27", "reason": "Momentum turning — confirm next quarter"}
        return {"direction": "→", "target": "D", "label": "Avoid",
                "color": "#E24B4A", "reason": "No recovery signals yet"}


# ── History helpers ───────────────────────────────────────────────────────────

def day_label(d) -> str:
    """Session date as shown on the page and in the notes, e.g. "Fri Oct 9".
    Accepts a date or an ISO date string."""
    if isinstance(d, str):
        d = datetime.date.fromisoformat(d)
    return f"{d:%a} {d:%b} {d.day}"


def load_scores_history() -> list:
    """
    Load scores history from disk — the one reader for both colour
    confirmation (main.py) and the page. Handles: missing file -> []; current
    list format -> as-is; legacy dict format -> converted.

    A file that exists but can't be read is an error in CI (ledger R33d):
    starting fresh there would silently discard the stored history and
    re-enter the single-day disclosure. Locally it's logged and treated as
    empty, as before.
    """
    p = Path(SCORES_HISTORY_FILE)
    if not p.exists():
        return []
    in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
    try:
        data = json.loads(p.read_text())
    except Exception as e:
        if in_ci:
            raise RuntimeError(f"{SCORES_HISTORY_FILE} is unreadable ({e}) — failing the run "
                               "rather than starting a fresh history") from e
        log.warning(f"scores_history.json unreadable ({e}) — starting fresh")
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        log.warning("scores_history.json is in legacy dict format — converting to list.")
        converted = [{"date": k, "scores": v} for k, v in data.items()]
        return sorted(converted, key=lambda x: x.get("date", ""))
    if in_ci:
        raise RuntimeError(f"{SCORES_HISTORY_FILE} has unexpected type {type(data).__name__} — "
                           "failing the run rather than starting a fresh history")
    log.warning(f"scores_history.json unexpected type {type(data)} — starting fresh")
    return []


def save_scores_history(scored_data: dict, session: str):
    """
    Writes scores_history.json — the write side main.py's 3-day color
    confirmation has been waiting on since 5a. No action_ticker/
    action_price params (dropped with the "One Action" feature).
    result.get("best") truthy-checked, not "best" in result — 5a's design
    means best can be explicitly None (every ticker insufficient).

    Entries are dated by the last completed US session (ledger R33b), not
    the wall clock; the last run for a session replaces earlier ones.
    run_at records when the run actually happened (UTC).
    """
    history = load_scores_history()
    # An entry stored under another model version is kept as published: it's
    # what the site showed for that session (ledger R88). This version's first
    # entry is written when the session advances.
    existing = next((e for e in history if e.get("date") == session), None)
    if existing and existing.get("model_version") != MODEL_VERSION:
        log.info(f"  {session} is stored under model_version {existing.get('model_version')}; "
                 "kept as published, not overwritten")
        return
    history = [e for e in history if e.get("date") != session]
    earlier = [e for e in history if e.get("date", "") < session]
    changed = bool(earlier) and earlier[-1].get("model_version") != MODEL_VERSION
    history.append({
        "date": session,
        "time": datetime.datetime.now().strftime("%H:%M"),
        "run_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "model_version": MODEL_VERSION,     # ledger R45 item 4
        **({"methodology_change": True, "methodology_note": METHOD_NOTE} if changed else {}),
        "scores": {
            layer_id: {
                "score": result["best"].get("score"),
                "color": result["best"].get("color"),
                "ratings": {
                    t.get("ticker"): company_rating(
                        pp(t.get("fund_delta")),
                        t.get("color", "Green"),
                        t.get("is_hype", False),
                    )
                    for t in result.get("all_tickers", [])
                    if t.get("ticker")
                },
            }
            for layer_id, result in scored_data.items()
            if result.get("best")
        },
    })
    history = history[-MAX_HISTORY_DAYS:]
    Path(SCORES_HISTORY_FILE).write_text(json.dumps(history, indent=2, allow_nan=False))
    log.info(f"  Scores history saved ({len(history)} days)")


def get_yesterday_scores(scored_data: dict, session: str) -> tuple[str | None, dict]:
    """
    Returns (date, {layer_id: {score, color, ratings}}) for the most recent
    session stored before this one, or (None, {}). The card labels the
    score delta with that date, never "yesterday" (ledger R42).
    """
    history = load_scores_history()
    prev    = [e for e in history if e.get("date") and e["date"] < session]
    if not prev:
        return None, {}
    return prev[-1]["date"], prev[-1].get("scores", {})


# ── Ticker lookup ─────────────────────────────────────────────────────────────

def build_ticker_lookup(market_data: dict) -> dict:
    """market_data is {"sub_layers": {...}, "meta": {...}} per fetch_market.run_pipeline()."""
    lookup = {}
    for tickers in market_data.get("sub_layers", {}).values():
        for t in (tickers or []):
            if t and t.get("ticker"):
                lookup[t["ticker"]] = t
    return lookup


# ── JS data builders ──────────────────────────────────────────────────────────

def _chain_js_data(scored_data: dict, market_data: dict, yesterday: dict) -> str:
    """
    Build the LAYERS JS array. A sub-layer with best=None (every ticker
    insufficient, 5a) gets an explicit insufficient-data entry — never
    silently skipped or defaulted to a fake score (decision #6).
    """
    ticker_lookup = build_ticker_lookup(market_data)
    yesterday_ratings = {}
    for layer_scores in yesterday.values():
        for ticker, rating in layer_scores.get("ratings", {}).items():
            yesterday_ratings[ticker] = rating
    layers = []

    for layer_id, layer_result in scored_data.items():
        best = layer_result.get("best")
        n1 = SUB_LAYERS.get(layer_id, {}).get("name", layer_id.capitalize())
        n2 = SUB_LAYER_SUBTITLES.get(layer_id, "")

        if not best:
            layers.append({
                "id": layer_id, "n1": n1, "n2": n2,
                "score": None, "color": None, "insufficient": True,
                "tickers_scored": layer_result.get("tickers_scored", 0),
                "tickers_total":  layer_result.get("tickers_total", 0),
                "insufficient_reasons": layer_result.get("insufficient", []),
                "tickers": [], "news_vel": None, "momentum_label": "",
                "delta_score": None, "prev_color": "", "color_changed": False,
                "divergence": False, "divergence_msg": "",
            })
            continue

        color      = best.get("color", "Green")
        score      = round(best.get("score", 0), 1)
        all_scores = layer_result.get("all_tickers", [])

        prev       = yesterday.get(layer_id, {})
        prev_score = prev.get("score")
        prev_color = prev.get("color", "")
        if prev_score is not None:
            delta_score   = round(score - prev_score, 1)
            color_changed = color != prev_color
        else:
            delta_score   = None
            color_changed = False

        # The best ticker's own news, the same company as fund_delta below in
        # the divergence text. The first ticker with a value (config order)
        # paired one company's news with another's growth (the parent's
        # 9c546d2, ledger R88 step 5).
        news_vel  = best.get("news_velocity")

        fund_delta = best.get("fund_delta")

        tickers_out = []
        for t_scored in all_scores[:4]:
            sym   = t_scored.get("ticker", "")
            raw   = ticker_lookup.get(sym, {})
            t_fd  = t_scored.get("fund_delta")
            raw_delta = t_fd * 100 if t_fd is not None else None
            if raw_delta is None:
                delta_band = "unknown"
            elif raw_delta > 5:
                delta_band = "accelerating"
            elif raw_delta < -5:
                delta_band = "decelerating"
            else:
                delta_band = "stable"
            hist_raw  = raw.get("price_history", [])
            sparkline = [round(p, 2) for p in hist_raw[-30:]] if hist_raw else []
            # Each point's own session date for the chart labels (R43).
            spark_dates = [f"{d:%b} {d.day}" for d in
                           (datetime.date.fromisoformat(x) for x in raw.get("price_history_dates", [])[-30:])]
            if len(spark_dates) != len(sparkline):
                spark_dates = []
            t_color   = t_scored.get("color", "Green")
            t_hype    = t_scored.get("is_hype", False)
            t_rating  = company_rating(pp(t_fd), t_color, t_hype)
            t_prev_rating  = yesterday_ratings.get(sym, "")
            rating_changed = bool(t_prev_rating) and bool(t_rating) and t_prev_rating != t_rating
            ret30    = t_scored.get("price_30d_return")
            price    = t_scored.get("price") if t_scored.get("price") is not None else raw.get("price")
            rev_q    = raw.get("revenue_quarterly")
            w52h     = raw.get("week52_high")
            tickers_out.append({
                "sym":          sym or "?",
                "name":         t_scored.get("name") or raw.get("name") or sym or "?",
                "price":        price,
                "price_date":   day_label(raw["data_date"]) if raw.get("data_date") else "",
                "ret30":        round(ret30 * 100, 1) if ret30 is not None else None,
                "delta_band":   delta_band,
                "accel_pp":     round(raw_delta, 1) if raw_delta is not None else None,
                "hype":         t_hype,
                "color":        t_color,
                "sparkline":    sparkline,
                "spark_dates":  spark_dates,
                "rating":       t_rating,
                "prev_rating":  t_prev_rating,
                "rating_up":    rating_changed and t_rating is not None and t_prev_rating in ("A","B","C","D") and ord(t_rating) < ord(t_prev_rating),
                "rating_down":  rating_changed and t_rating is not None and t_prev_rating in ("A","B","C","D") and ord(t_rating) > ord(t_prev_rating),
                "forecast":     rating_forecast(t_rating, pp(t_fd), delta_band, t_hype, t_color),
                "run_rate":     round(rev_q * 4 / 1e9, 1) if rev_q else None,
                "pct_of_high":  round((price / w52h) * 100) if price and w52h else None,
                "week52_high":  w52h,
                "week52_low":   raw.get("week52_low"),
                "data_missing": t_scored.get("data_missing", []),
            })

        if fund_delta is not None:
            momentum_band  = "strong" if abs(fund_delta * 100) > 20 else "moderate" if abs(fund_delta * 100) > 5 else "mild"
            momentum_label = f"{'+' if fund_delta >= 0 else '-'}{momentum_band}"
        else:
            momentum_label = "not measured"

        divergence     = False
        divergence_msg = ""
        if fund_delta is not None and news_vel is not None:
            if news_vel >= 4 and fund_delta < -0.05:
                divergence     = True
                divergence_msg = ("News narrative is active but revenue growth is decelerating. "
                                   "The market story is running ahead of reported financials.")
            elif news_vel >= 5 and fund_delta < 0.03 and color == "Green":
                divergence     = True
                divergence_msg = ("News activity detected but fundamental acceleration is weak. "
                                   "Watch for confirmation in next results before positioning.")
            elif news_vel == 0 and color == "Green" and fund_delta < 0:
                divergence     = True
                divergence_msg = ("Revenue growth is decelerating with no supporting news signal. "
                                   "Fundamentals are weakening — monitor for further deterioration.")

        layers.append({
            "id": layer_id, "n1": n1, "n2": n2,
            "score": score, "color": color, "insufficient": False,
            "tickers_scored": layer_result.get("tickers_scored"),
            "tickers_total":  layer_result.get("tickers_total"),
            "news_vel": news_vel, "momentum_label": momentum_label,
            "delta_score": delta_score, "prev_color": prev_color, "color_changed": color_changed,
            "note": layer_result.get("confirm_note") or "",
            "floor": layer_result.get("leader_floor"),
            "reduced": reduced_input_notes(layer_result.get("all_tickers") or []),
            "tickers": tickers_out,
            "divergence": divergence, "divergence_msg": divergence_msg,
        })

    # allow_nan=False: a NaN that got past fetch_market's checks fails the
    # run instead of reaching the page (ledger R41). Same for HISTORY/CAPEX.
    return json.dumps(layers, allow_nan=False)


def method_boundary(history: list):
    """The last session stored under an older MODEL_VERSION (ISO date), or None."""
    old = [e["date"] for e in history if e.get("date") and e.get("model_version") != MODEL_VERSION]
    return max(old) if old else None


# The engine inputs whose absence re-weights a score over the remaining ones
# (score_engine: acceleration, constraints and smart-money components), in
# plain words for the card's reduced-input note (ledger R113). Other missing
# markers only skip a bonus, a damper or a warning, so they're not listed.
REWEIGHTED_INPUTS = {
    "growth_curr": "revenue growth", "growth_prev": "revenue acceleration", "gm_delta": "margin change",
    "news_velocity": "news count", "capex_div": "capex-to-cash-flow ratio",
    "vol_spike": "volume spike", "analyst_upgrades": "analyst upgrades", "short_int_change": "short-interest change",
    "price_momentum": "price momentum", "price_30d_return": "30-day return",
}


def reduced_input_notes(scored_tickers: list) -> list:
    """One line per company whose score rests on re-weighted inputs, e.g.
    "DLR: margin change not measured, score uses the other inputs." (R113)."""
    out = []
    for t in scored_tickers:
        gone = [name for key, name in REWEIGHTED_INPUTS.items() if key in (t.get("data_missing") or [])]
        if gone:
            names = gone[0] if len(gone) == 1 else ", ".join(gone[:-1]) + " and " + gone[-1]
            out.append(f"{t.get('ticker', '?')}: {names} not measured, score uses the other inputs.")
    return out


def _history_js_data(history: list, scored_data: dict, session: str = None) -> str:
    """90 calendar days for the heat trail. Each day's status (ledger R113):
    "data" (a stored session), "lost" (a trading day between the first stored
    session and this run's session with nothing stored: a run failed or never
    ran), "closed" (weekend or NYSE holiday) or "pending" (before the history
    began, or not yet closed)."""
    layer_ids = list(scored_data.keys())
    date_map  = {e["date"]: e.get("scores", {}) for e in history}
    boundary  = method_boundary(history)
    today     = datetime.datetime.now().date()
    first     = min(date_map) if date_map else None
    days_out  = []
    for i in range(89, -1, -1):
        d     = today - datetime.timedelta(days=i)
        d_str = d.strftime("%Y-%m-%d")
        trading = d.weekday() < 5 and d_str not in NYSE_HOLIDAYS
        status = ("data" if d_str in date_map else "closed" if not trading
                  else "lost" if first and session and first < d_str < session else "pending")
        day_data = {"date": d_str, "label": d.strftime("%b %d"), "short": d.strftime("%d"), "layers": {},
                    "method_boundary": d_str == boundary, "status": status, "trading": trading}
        scores = date_map.get(d_str, {})
        for lid in layer_ids:
            day_data["layers"][lid] = scores[lid].get("color", "none") if lid in scores else "none"
        days_out.append(day_data)
    return json.dumps({"layer_ids": layer_ids, "days": days_out}, allow_nan=False)


def _capex_js_data(capex_data: dict) -> str:
    """Passthrough of main.py's stage_capex() output (capex.fetch() plus the beneficiary map)."""
    default = {"available": False, "reason": "not computed this run", "companies": [], "beneficiary_map": {}}
    return json.dumps(capex_data or default, allow_nan=False)


# ── Company context (static profile text, not dynamic data — see D3) ──────────

COMPANY_CONTEXT = {
    "VRT":   "Vertiv makes liquid cooling systems for dense GPU clusters. As GPU power density rises, air cooling fails — Vertiv's moment is now.",
    "ANET":  "Arista Networks makes the high-speed ethernet switches connecting GPU clusters, central to the Ultra Ethernet Consortium's AI networking push.",
    "CSCO":  "Cisco provides networking backbone for enterprise AI deployments, pivoting its silicon and software strategy around data center switching.",
    "CIEN":  "Ciena makes optical networking equipment — the bandwidth pipes connecting AI data centers across distances, critical for multi-site clusters.",
    "LITE":  "Lumentum makes optical components and transceivers for the 800G/1.6T bandwidth transition inside and between data centers.",
    "COHR":  "Coherent supplies optical and photonic components — transceivers, lasers, and materials used in AI data center interconnects.",
    "GLW":   "Corning makes the fiber optic cable and glass infrastructure that data center interconnects and long-haul AI networking run on.",
    "SMCI":  "Super Micro Computer builds AI-optimized server racks, fastest to market with liquid-cooled GPU servers.",
    "DELL":  "Dell Technologies builds AI server infrastructure at hyperscaler and enterprise scale, a major GPU server integrator.",
    "HPE":   "Hewlett Packard Enterprise builds AI servers and networking gear, expanding its AI infrastructure and services portfolio.",
    "EQIX":  "Equinix operates 260+ data centers globally. AI workloads need colocation space close to fiber interconnects — Equinix's core offering.",
    "DLR":   "Digital Realty operates hyperscale and colocation data center capacity globally, a direct beneficiary of AI-driven facility demand.",
    "MSFT":  "Microsoft's Azure AI services and Copilot are the monetization vehicle for one of the largest AI capex programs in history.",
    "GOOGL": "Google runs Gemini models on Google Cloud and designs its own TPU AI chips — vertically integrated from silicon to application.",
    "AMZN":  "AWS is the largest cloud provider; Amazon Bedrock offers multi-model AI access, alongside custom Trainium/Inferentia chips.",
    "META":  "Meta open-sources LLaMA models and is running one of the largest AI infrastructure capex programs of any hyperscaler.",
}


# ── Master HTML builder ───────────────────────────────────────────────────────

def regime_label(scored_data: dict, macro_data: dict) -> str:
    """The market regime and multiplier the scores actually used (ledger R71).

    Every scored ticker result carries the engine's "regime" and "multiplier",
    so the page reads them instead of re-deriving the rule here. Only when no
    ticker was scored at all does it ask the engine's own rule for this macro data.
    """
    applied = {(r.get("regime"), r.get("multiplier"))
               for layer in scored_data.values() for r in (layer.get("all_tickers") or [])
               if r.get("regime") is not None}
    if not applied:
        from score_engine import ScoreEngine
        applied = {ScoreEngine(macro_data).get_macro_multiplier([])[::-1]}
    if len(applied) > 1:
        raise ValueError(f"scores used more than one market regime in one run: {sorted(applied)}")
    regime, mult = applied.pop()
    if regime.startswith("Unknown"):
        return f"Market regime: {regime}"
    return f"Market regime: {regime} · scores × {mult:.2f} · {signal_summary(macro_data)}"


def signal_summary(macro_data: dict) -> str:
    """Which signals voted, e.g. "1 caution signal (VIX)" (ledger R112)."""
    from score_engine import macro_signals
    fired = macro_signals(macro_data)
    parts = []
    for level in ("risk", "caution"):
        names = [n for n, lv in fired if lv == level]
        if names:
            parts.append(f"{len(names)} {level} signal{'s' if len(names) > 1 else ''} ({', '.join(names)})")
    return " · ".join(parts) if parts else "no risk or caution signals"


def generate_dashboard(scored_data: dict, macro_data: dict, market_data: dict = None,
                       capex_data: dict = None) -> str:
    if market_data is None:
        market_data = {"sub_layers": {}, "meta": {}}
    if capex_data is None:
        capex_data = {"available": False, "reason": "not computed this run", "companies": [], "beneficiary_map": {}}

    session = market_data["meta"]["session"]
    save_scores_history(scored_data, session)

    prev_date, yesterday = get_yesterday_scores(scored_data, session)
    full_history = load_scores_history()
    # No comparison across model versions: if the previous stored session was
    # scored under another version, no score deltas, colour-change badges or
    # rating arrows (ledger R88, the parent's rule).
    by_date      = {e.get("date"): e for e in full_history}
    method_break = bool(prev_date) and (by_date.get(prev_date) or {}).get("model_version") != MODEL_VERSION
    if method_break:
        prev_date, yesterday = None, {}
    prev_label   = day_label(prev_date) if prev_date else ""
    boundary     = method_boundary(full_history)
    method_note_html = ""
    if boundary and 0 <= (datetime.date.fromisoformat(session) - datetime.date.fromisoformat(boundary)).days <= METHOD_NOTE_DAYS:
        method_note_html = (f'<div class="fetch-note" style="margin-bottom:8px;color:#5F5E5A">'
                            f'<strong>Methodology change after the {day_label(boundary)} close:</strong> {METHOD_NOTE}</div>')
    # Run time in UTC, labelled as such in the header, title and footer (R43).
    now          = datetime.datetime.now(datetime.timezone.utc)
    date_str     = f"{now:%A}, {now:%B} {now.day}, {now.year}"   # Saturday, December 5, 2026 (R111)
    time_str     = now.strftime("%H:%M")
    datetime_str = f"{date_str} · {time_str} UTC"
    # The session the scores belong to, next to when they were fetched (R42).
    fetch_note   = (f"Data: close of {day_label(session)} · fetched {time_str} UTC · "
                    "Quarterly financials are the latest reported quarter and can be several months old")
    # Companies scored without this session's price bar (R101 allows up to
    # half): named until a later run fills them, i.e. until the next render (R114).
    no_bar       = market_data["meta"].get("no_session_bar") or []
    price_gap_html = (f'<div class="fetch-note price-gap" role="status" style="margin-bottom:8px;color:#854F0B">'
                      f'Prices incomplete for {len(no_bar)} of {market_data["meta"].get("companies_fetched") or "?"} companies '
                      f'({", ".join(no_bar)}); the next run will update them.</div>') if no_bar else ""

    vix          = macro_data.get("vix")
    yield_ch     = macro_data.get("yield_10y_change")
    nasdaq_raw   = macro_data.get("nasdaq_vs_spx_20d")
    nasdaq_r     = nasdaq_raw * 100 if nasdaq_raw is not None else None

    reg_lbl = regime_label(scored_data, macro_data)

    vix_disp    = f"{vix:.1f}" if vix is not None else "—"
    # Card notes against the regime rule's lines (score_engine.macro_signals,
    # ledger R112), not the sign of the move; the colours are unchanged.
    vix_note    = ("No data" if vix is None else "High fear, above the 30 line" if vix > 30
                   else "Elevated, above the 20 line" if vix > 20 else "Low fear, below the 20 line")
    # Card colours follow the regime rule's lines, as the pill does (R113):
    # neutral below the caution line, amber above it, red above the risk line.
    from score_engine import macro_signals
    level   = dict(macro_signals(macro_data))
    sig_col = lambda value, name: ("#888780" if value is None else
                                   {"risk": "#E24B4A", "caution": "#FAC775"}.get(level.get(name), "#C8D4E8"))
    vix_col     = sig_col(vix, "VIX")

    yield_disp  = f"{yield_ch:+.1f}" if yield_ch is not None else "—"
    yield_note  = ("no data" if yield_ch is None else "falling" if yield_ch < 0 else "unchanged" if yield_ch == 0
                   else "rising, above the 100 bps line" if yield_ch > 100 else "rising, above the 50 bps line" if yield_ch > 50
                   else "rising, below the 50 bps line")
    yield_col   = sig_col(yield_ch, "10Y yield")

    nasdaq_disp = f"{nasdaq_r:+.1f}%" if nasdaq_r is not None else "—"
    nasdaq_note = ("No data" if nasdaq_raw is None else "Tech leading" if nasdaq_raw > 0 else "Level with the S&amp;P 500" if nasdaq_raw == 0
                   else "Tech lagging, above the 5 pp line" if nasdaq_raw < -0.05 else "Tech lagging, above the 2 pp line" if nasdaq_raw < -0.02
                   else "Tech lagging, below the 2 pp line")
    nasdaq_col  = sig_col(nasdaq_raw, "NASDAQ lag")

    total_tickers = sum(len(v) for v in market_data.get("sub_layers", {}).values())

    layers_js  = _chain_js_data(scored_data, market_data, yesterday)
    history_js = _history_js_data(full_history, scored_data, session)
    capex_js   = _capex_js_data(capex_data)
    has_yesterday = "true" if yesterday else "false"
    # Only while at least one card is in the insufficient-history branch (not
    # for "not sustained" or other unconfirmed notes): say once at page level
    # that colours are the latest session's reading only (R36/R42).
    # Disappears by itself.
    single_day = any(r.get("history_insufficient") for r in scored_data.values() if r.get("best"))
    single_day_html = ('<div class="single-day-note">'
                       "Colours are based on the latest session's reading only; multi-day "
                       "confirmation starts once a few sessions of history are stored.</div>") if single_day else ""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>RayDar Data Center — bottleneck intelligence · {datetime_str}</title>
<meta name="description" content="{SITE_DESCRIPTION}">
<meta property="og:title" content="{SITE_TITLE}">
<meta property="og:description" content="{SITE_DESCRIPTION}">
<meta property="og:type" content="website">
<meta property="og:url" content="{SITE_URL}">
<meta property="og:image" content="{SITE_URL}og-image.jpg">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="627">
<meta property="og:image:alt" content="{OG_IMAGE_ALT}">
<meta property="og:locale" content="en_US">
<meta name="twitter:card" content="summary_large_image">
<link rel="icon" href="favicon.svg" type="image/svg+xml">
<link rel="icon" href="favicon.png" type="image/png" sizes="32x32">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
      background:#0E1628;color:#1A1A1A;min-height:100vh;padding:0 0 32px}}
.hero{{background:linear-gradient(135deg,#08081A 0%,#0C1A3A 30%,#1A0830 60%,#0A0818 100%);
       padding:22px 24px 20px;position:relative;overflow:hidden}}
.hero-laser{{position:absolute;top:0;left:0;right:0;height:3px;
             background:linear-gradient(90deg,transparent 0%,transparent 10%,#534AB7 28%,#85B7EB 45%,#ffffff 50%,#85B7EB 55%,#534AB7 72%,transparent 90%,transparent 100%);
             opacity:0.9}}
.hero-glow{{position:absolute;top:0;left:10%;right:10%;height:40px;
            background:radial-gradient(ellipse at 50% 0%,rgba(133,183,235,0.45) 0%,rgba(83,74,183,0.2) 40%,transparent 75%)}}
.hero-accent{{position:absolute;bottom:-40px;right:-40px;width:200px;height:200px;
              background:radial-gradient(circle,rgba(60,52,137,0.15) 0%,transparent 70%)}}
.hero-top{{display:flex;justify-content:space-between;align-items:center;
           margin-bottom:14px;position:relative;flex-wrap:wrap;gap:8px}}
.hero-title{{font-size:22px;color:#fff;line-height:1.2;letter-spacing:-0.3px}}
.hero-sub{{font-size:11px;color:#8A9AB8;margin-top:3px}}
.hero-sibling-link{{font-size:12px;font-weight:600;color:#fff;text-decoration:none;
                    border:1px solid rgba(175,169,236,0.5);padding:4px 10px;border-radius:10px;
                    background:#3C3489;
                    box-shadow:0 0 8px rgba(133,183,235,0.35);
                    display:inline-flex;align-items:center;gap:4px;
                    transition:background .15s,box-shadow .15s}}
.hero-sibling-link:hover{{background:#4a3fb0;box-shadow:0 0 14px rgba(133,183,235,0.6)}}
.reg-pill{{font-size:11px;font-weight:500;padding:5px 14px;border-radius:20px;
           border:1px solid rgba(255,255,255,.3);color:#fff;
           background:rgba(255,255,255,.15);cursor:pointer;position:relative}}
.reg-pill:hover .reg-tooltip,.reg-pill:focus .reg-tooltip{{display:block}}
.reg-tooltip{{display:none;position:absolute;top:calc(100% + 8px);right:0;
              background:#1A1A1A;color:#F8F8F7;font-size:11px;line-height:1.6;
              padding:10px 12px;border-radius:6px;width:260px;z-index:200;
              font-weight:400;box-shadow:0 4px 16px rgba(0,0,0,.4);text-align:left}}
.reg-tooltip::before{{content:"";position:absolute;bottom:100%;right:16px;
                      border:5px solid transparent;border-bottom-color:#1A1A1A}}
.reg-tooltip b{{color:#97C459}}
.hm-grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;position:relative}}
.hm-card{{background:rgba(255,255,255,.07);border:0.5px solid rgba(133,183,235,0.2);
          border-radius:8px;padding:5px 12px 6px}}
.hm-lbl{{font-size:11px;color:#85B7EB;margin-bottom:1px;letter-spacing:.06em;font-weight:500}}
.hm-val{{font-size:14px;font-weight:500;color:#fff;line-height:1.1}}
.hm-note{{font-size:11px;margin-top:1px;line-height:1.1}}
.body{{padding:16px 16px 0;margin-top:0;position:relative;
       background:linear-gradient(180deg,#0E1628 0%,#101C32 40%,#13182A 75%,#0F1420 100%);
       min-height:100vh}}
.card{{background:white;border:0.5px solid #E0DFDC;border-radius:12px;
       padding:16px;margin-bottom:12px}}
/* Key for the ticker rows (ledger R63): the arrow is the revenue-growth trend,
   not the price, and the percentage is the 30-day share price change. */
.key-col{{display:flex;flex-direction:column;align-items:flex-end;gap:4px}}
.trend-key{{font-size:11px;color:#6A7A9A}}
@media(max-width:768px){{ .key-col{{align-items:flex-start}} }}
.card-label{{font-size:11px;font-weight:500;color:#888780;
             letter-spacing:.05em;margin-bottom:12px}}
/* Section heading on a white card (ledger R59 item 2): dark navy, the page's
   own background colour. It was pale blue (#C8D4E8), styled for the dark
   hero, which left it nearly invisible on white. */
.section-heading{{margin:0;font-size:20px;font-weight:700;line-height:1.25;
                  letter-spacing:-0.01em;color:#0E1628}}
.fetch-note{{font-size:11px;color:#B4B2A9;margin-top:4px}}
.stale-banner{{background:#FCEBEB;color:#791F1F;border-bottom:2px solid #E24B4A;padding:10px 16px;font-size:13px;line-height:1.45;text-align:center}}
.stale-banner[hidden]{{display:none}}
.layer{{flex:1;min-width:120px;width:148px;border:1.5px solid;border-radius:10px;
        padding:11px 10px;cursor:pointer;transition:transform .1s,box-shadow .1s}}
.layer:hover{{transform:translateY(-2px)}}
.chain-arrow{{display:flex;align-items:center;padding:20px 3px 0;flex-shrink:0}}
.layer.insufficient{{border-style:dashed}}
.lyr-pill{{font-size:11px;font-weight:500;padding:2px 8px;border-radius:10px;
           display:inline-block;margin-bottom:6px}}
.lyr-name{{font-size:11px;font-weight:500;color:#1A1A1A;margin-bottom:2px;line-height:1.3}}
.lyr-score{{font-size:28px;font-weight:500;line-height:1;margin:5px 0 2px}}
.lyr-delta{{font-size:11px;margin-bottom:4px;display:flex;align-items:center;gap:4px}}
.lyr-bar{{height:3px;border-radius:2px;background:rgba(0,0,0,.08);margin-bottom:8px}}
.lyr-fill{{height:3px;border-radius:2px}}
.lyr-meta{{font-size:11px;color:#888780;margin-bottom:8px}}
/* Colour-confirmation note per sub-layer, and the page line shown while any
   sub-layer is unconfirmed for lack of history (ledger R30). Neutral grey,
   not a signal colour. */
.lyr-note{{font-size:11px;color:#6E6D68;line-height:1.35;margin:-4px 0 8px}}
.single-day-note{{font-size:11px;color:#5F5E5A;background:#F1EFE8;border-left:2px solid #B4B2A9;
                  border-radius:0 6px 6px 0;padding:6px 10px;margin-bottom:8px}}
.lyr-tickers{{border-top:1px solid rgba(0,0,0,.06);padding-top:7px;
              display:flex;flex-direction:column;gap:4px}}
.lyr-tk{{display:flex;justify-content:space-between;font-size:11px;font-weight:500}}
.expand{{border:0.5px solid #E0DFDC;border-radius:10px;padding:14px;
         margin-top:10px;background:#F8F8F7;display:none}}
.expand.open{{display:block}}
.ex-hdr{{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}}
.ex-title{{font-size:13px;font-weight:500;color:#1A1A1A}}
.ex-btn{{font-size:11px;padding:4px 10px;border:0.5px solid #E0DFDC;
         border-radius:6px;background:white;cursor:pointer;color:#1A1A1A}}
.ex-grid{{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}}
.ex-tk{{background:white;border:0.5px solid #E0DFDC;border-radius:8px;padding:10px}}
.ex-sym{{font-size:13px;font-weight:500;color:#1A1A1A}}
.ex-name{{font-size:11px;color:#888780;margin:2px 0 6px}}
.ex-row{{display:flex;justify-content:space-between;font-size:11px;margin-bottom:2px}}
.ex-lbl{{color:#888780}}
.heat-grid{{display:grid;grid-template-columns:56px repeat(7,1fr);
            gap:3px;align-items:center;margin-top:14px}}
.heat-lbl{{font-size:11px;color:#888780;text-align:right;padding-right:8px}}
.hbtn{{font-size:12px;font-weight:500;padding:5px 14px;border:none;border-radius:5px;
       background:transparent;color:#378ADD;cursor:pointer;transition:all .15s}}
.hbtn:hover{{background:white;color:#0C447C}}
.active-hbtn{{background:white!important;color:#0C447C!important;font-weight:600!important;
              box-shadow:0 1px 4px rgba(12,68,124,.2)}}
.heat-day{{font-size:11px;color:#B4B2A9;text-align:center}}
.heat-cell{{height:18px;border-radius:3px}}
/* A lost session (R113): hatched, unlike a weekend's plain grey. */
.heat-lost{{background:repeating-linear-gradient(135deg,#C9C4B5 0 2px,#F7F5EF 2px 5px)!important;outline:0.5px solid #C9C4B5;outline-offset:-0.5px}}
.meth-trigger{{display:flex;justify-content:space-between;align-items:center;
               cursor:pointer;padding:14px 16px;background:#E6F1FB;
               border:2px solid #378ADD;border-radius:10px;margin-bottom:4px;
               transition:background .15s;box-shadow:0 2px 6px rgba(55,138,221,.15)}}
.meth-trigger:hover{{background:#D4E8F7}}
.meth-body{{display:none;background:white;border:0.5px solid #E0DFDC;
            border-radius:10px;padding:14px;margin-bottom:12px}}
.meth-body.open{{display:block}}
.mc{{padding:8px 10px;border-radius:7px;border:0.5px solid;margin-bottom:6px}}
.mc-name{{font-size:11px;font-weight:500;margin-bottom:3px}}
.mc-desc{{font-size:11px;line-height:1.5}}
.sigs{{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px}}
.sig{{border:0.5px solid #E0DFDC;border-radius:8px;padding:10px}}
.sig-icon{{width:22px;height:22px;border-radius:5px;display:flex;align-items:center;
           justify-content:center;font-size:12px;margin-bottom:6px}}
.sig-name{{font-size:11px;font-weight:500;color:#1A1A1A;margin-bottom:4px}}
.sig-items{{font-size:11px;color:#5F5E5A;line-height:1.7}}
.override{{background:#F8F8F7;border-left:2px solid #B4B2A9;border-radius:0 6px 6px 0;
           padding:8px 10px;font-size:11px;color:#5F5E5A;line-height:1.6;margin-bottom:12px}}
.ip-note{{font-size:11px;color:#B4B2A9;text-align:center;line-height:1.6}}
.div-flag{{display:inline-flex;align-items:center;gap:4px;background:#FFF3CD;
           border:0.5px solid #EF9F27;border-radius:4px;padding:2px 6px;
           font-size:11px;font-weight:500;color:#633806;cursor:pointer;
           margin-top:4px;position:relative}}
.div-flag:hover .div-tooltip,.div-flag:focus .div-tooltip{{display:block}}
.div-tooltip{{display:none;position:absolute;bottom:calc(100% + 6px);left:0;
              background:#1A1A1A;color:#F8F8F7;font-size:11px;line-height:1.5;
              padding:8px 10px;border-radius:6px;width:220px;z-index:100;
              font-weight:400;box-shadow:0 4px 12px rgba(0,0,0,.3)}}
.div-tooltip::after{{content:"";position:absolute;top:100%;left:12px;
                     border:5px solid transparent;border-top-color:#1A1A1A}}
.rating-A{{background:#EAF3DE;color:#27500A;border:0.5px solid #639922;font-weight:600}}
.rating-B{{background:#E6F1FB;color:#0C447C;border:0.5px solid #378ADD;font-weight:600}}
.rating-C{{background:#FAEEDA;color:#633806;border:0.5px solid #EF9F27;font-weight:600}}
.rating-D{{background:#FCEBEB;color:#791F1F;border:0.5px solid #E24B4A;font-weight:600}}
.rating-na{{background:#F1EFE8;color:#888780;border:0.5px solid #B4B2A9;font-weight:500}}
.rating-badge{{font-size:11px;padding:1px 6px;border-radius:4px;display:inline-block}}
.ticker-band{{background:#05050F;border-top:0.5px solid rgba(83,74,183,0.35);border-bottom:none;
              overflow:hidden;padding:5px 0;position:relative;z-index:10}}
.ticker-scroll{{display:flex;white-space:nowrap;animation:ticker-move 28s linear infinite}}
.ticker-scroll:hover{{animation-play-state:paused}}
.t-item{{display:inline-flex;align-items:center;gap:6px;padding:0 18px;
         font-size:11px;color:#85B7EB;border-right:0.5px solid #1A3A5C;flex-shrink:0}}
.t-sym{{color:white;font-weight:500}}
.t-up{{color:#97C459}}.t-dn{{color:#E24B4A}}.t-neu{{color:#888780}}
@keyframes ticker-move{{0%{{transform:translateX(0)}}100%{{transform:translateX(-50%)}}}}
.signal-bars{{display:flex;align-items:flex-end;justify-content:center;
              gap:3px;height:28px;margin-top:12px}}
.sbar{{width:4px;border-radius:2px;animation:sbar-pulse 1.4s ease-in-out infinite}}
@keyframes sbar-pulse{{0%,100%{{opacity:.2;transform:scaleY(.35)}}50%{{opacity:1;transform:scaleY(1)}}}}
.footer{{font-size:12px;color:#8A9AB8;text-align:center;margin-top:16px;
         padding:20px 16px;border-top:1px solid rgba(255,255,255,0.06);
         background:#080812;border-radius:8px;line-height:2.0}}
.footer-cobhc{{font-size:12px;color:#C8D4E8;font-weight:500;margin-top:6px;
              letter-spacing:.02em}}
.footer-cobhc span{{color:#E24B4A;font-style:italic}}
.footer-family a{{color:#85B7EB;text-decoration:none}}
.footer-family a:hover{{text-decoration:underline}}
.pdf-btn{{display:inline-flex;align-items:center;gap:6px;background:rgba(255,255,255,.15);
          border:1px solid rgba(255,255,255,.3);color:#fff;font-size:11px;font-weight:500;
          padding:5px 14px;border-radius:20px;cursor:pointer;transition:background .15s}}
.pdf-btn:hover{{background:rgba(255,255,255,.25)}}
/* Tap targets (R101 E): at least 24px tall everywhere, 40px on touch screens. */
.pdf-btn,.hbtn{{min-height:24px;box-sizing:border-box}}
@media (pointer:coarse){{.pdf-btn,.hbtn{{min-height:40px}}}}
.capex-strip{{background:linear-gradient(135deg,#1A1830,#0F1A2E);border:1px solid rgba(175,169,236,0.35);
             border-radius:10px;padding:14px 16px;margin-bottom:12px;color:#E8E6DF}}
.capex-strip.insufficient{{opacity:0.75;border-style:dashed}}
/* Family links: the dashboard, the ecosystem map and the business-models
   explainer link to each other with cards (one icon per site:
   📈 Daily signals, 🗺️ Ecosystem map, 📊 Data center business models). Same style
   as ecosystem.html's since R50/R51 (ledger R59 item 5): a coloured icon
   tile, an "Open →" pill and a lift on hover (no continuous animation), each
   card looking like where it leads. The ecosystem map keeps the poster's
   blue-violet gradient; the explainer is in its own cream-and-navy
   editorial colours and opens its English pages, which link to the Finnish
   ones (ledger R104). The explainer uses header pills. */
.family-links{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px}}
.family-link{{display:flex;align-items:center;gap:11px;padding:7px 12px;border-radius:10px;
              color:#fff;text-decoration:none;
              background:linear-gradient(135deg,#0C1A3A,#3C3489);
              box-shadow:0 0 0 1px rgba(133,183,235,0.65),0 0 16px rgba(83,74,183,0.6);
              transition:box-shadow .15s,transform .15s}}
.family-link:hover{{transform:translateY(-2px);
              box-shadow:0 0 0 1px rgba(133,183,235,0.95),0 0 24px rgba(83,74,183,0.9),0 6px 14px rgba(0,0,0,0.35)}}
.family-link:focus-visible{{outline:2px solid #85B7EB;outline-offset:2px}}
.fl-icon{{width:32px;height:32px;border-radius:8px;flex-shrink:0;display:flex;align-items:center;
          justify-content:center;font-size:17px;line-height:1;background:var(--tile);
          box-shadow:0 0 12px color-mix(in srgb,var(--tile) 65%,transparent)}}
.fl-text{{display:flex;flex-direction:column;gap:1px;min-width:0;flex:1}}
.fl-title{{font-size:13.5px;font-weight:700}}
.fl-sub{{font-size:11.5px;color:#C8D4E8}}
.fl-tag{{display:inline-block;margin-left:7px;font-size:11px;font-weight:700;letter-spacing:.06em;
         color:#0C1A3A;background:#85B7EB;padding:1px 6px;border-radius:5px;vertical-align:1px}}
.fl-open{{flex-shrink:0;font-size:12px;font-weight:700;color:#fff;white-space:nowrap;padding:6px 13px;
          border-radius:999px;background:rgba(255,255,255,0.12);border:1px solid rgba(255,255,255,0.4);
          transition:background .15s}}
.family-link:hover .fl-open{{background:rgba(255,255,255,0.24)}}
.family-link.fl-editorial{{background:#F3F1EB;color:#12222E;
              box-shadow:0 0 0 1px rgba(243,241,235,0.9),0 0 14px rgba(243,241,235,0.22)}}
.family-link.fl-editorial:hover{{box-shadow:0 0 0 1px #FFFFFF,0 0 20px rgba(243,241,235,0.4),0 6px 14px rgba(0,0,0,0.35)}}
.fl-editorial .fl-sub{{color:#3B4A55}}
.fl-editorial .fl-tag{{background:#12222E;color:#F3F1EB}}
.fl-editorial .fl-open{{color:#12222E;background:transparent;border-color:#12222E}}
.fl-editorial:hover .fl-open{{background:rgba(18,34,46,0.08)}}
@media (prefers-reduced-motion: reduce){{
  .family-link{{transition:box-shadow .15s}}
  .family-link:hover{{transform:none}}
}}
@media(max-width:768px){{ .family-links{{grid-template-columns:1fr}} }}
.capex-lbl{{font-size:11px;font-weight:500;color:#AFA9EC;letter-spacing:.06em;margin-bottom:6px}}
.capex-dir{{font-size:18px;font-weight:500;display:flex;align-items:center;gap:8px;margin-bottom:4px;flex-wrap:wrap}}
.capex-meta{{font-size:11px;color:#8A9AB8;margin-bottom:10px}}
.capex-fund{{font-size:11px;color:#C8D4E8;line-height:1.5;margin:-4px 0 10px}}
.capex-cos{{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}}
.capex-co{{background:rgba(255,255,255,.06);border:0.5px solid rgba(175,169,236,0.3);border-radius:8px;
          padding:5px 9px;font-size:11px;color:#C8D4E8}}
.capex-co b{{color:#fff}}
.capex-off{{border-color:#EF9F27;color:#FAC775}}
.capex-chips{{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px}}
.capex-chip{{background:rgba(255,255,255,.06);border:0.5px solid rgba(175,169,236,0.3);
            border-radius:8px;padding:6px 10px;font-size:11px;color:#C8D4E8}}
.capex-chip b{{color:#fff}}
.capex-caveat{{font-size:11px;color:#6A7A9A;line-height:1.5}}
@media print{{
  .pdf-btn,.meth-trigger,.meth-body,.expand{{display:none!important}}
  .hero{{-webkit-print-color-adjust:exact;print-color-adjust:exact}}
  .card{{break-inside:avoid;page-break-inside:avoid}}
  body{{padding:0}}
  .layer{{min-width:100px}}
}}
@media(max-width:768px){{
  /* Chain bar on phones (R79): its own full-width row on one line; a longer bar
     scrolls sideways, with a fade at the cut edge as the cue (.is-cut, set by script). */
  #bottleneck-strip{{flex:1 1 100% !important;flex-wrap:nowrap !important;white-space:nowrap;overflow-x:auto;scrollbar-width:none}}   /* over its inline style */
  #bottleneck-strip::-webkit-scrollbar{{display:none}}
  #bottleneck-strip > *{{flex-shrink:0}}
  #bottleneck-strip.is-cut{{-webkit-mask-image:linear-gradient(90deg,#000 82%,transparent);mask-image:linear-gradient(90deg,#000 82%,transparent)}}
  .hero{{padding:14px 12px 16px}}
  .hero-title{{font-size:15px}}
  .hero-title span:first-child{{font-size:22px!important}}
  .hero-sub{{font-size:11px}}
  .hm-grid{{grid-template-columns:1fr 1fr;gap:5px}}
  .hm-val{{font-size:13px}}
  .hm-lbl,.hm-note{{font-size:11px}}
  .body{{padding:8px 8px 0;margin-top:0}}
  .card{{padding:10px 8px;border-radius:8px;margin-bottom:8px}}
  .card-label{{font-size:11px;margin-bottom:6px}}
  .layer{{min-width:120px;max-width:150px;padding:8px 7px}}
  .lyr-score{{font-size:20px}}
  .lyr-name{{font-size:11px}}
  .lyr-pill{{font-size:11px;padding:1px 5px}}
  .lyr-meta{{font-size:11px}}
  .lyr-tk{{font-size:11px}}
  .heat-grid{{grid-template-columns:40px repeat(7,1fr);gap:2px;margin-top:10px}}
  .heat-lbl{{font-size:11px;padding-right:4px}}
  .heat-day{{font-size:11px}}
  .heat-cell{{height:13px}}
  .heat-grid--dense{{gap:1px}}
  .meth-trigger{{padding:8px 10px}}
  .sigs{{grid-template-columns:1fr}}
  #bottleneck-strip{{font-size:11px;padding:5px 8px;gap:5px}}
  .footer{{font-size:11px}}
  .pdf-btn{{font-size:11px;padding:3px 8px}}
  .reg-pill{{font-size:11px;padding:3px 8px}}
  .ex-grid{{grid-template-columns:1fr 1fr}}
  .hero-top{{gap:6px}}
  #hero-chain-status{{flex-wrap:wrap}}
  #hero-chain-status > div{{min-width:calc(33.3% - 1px);flex:none}}

  /* Swipeable sub-layer row (mobile only; desktop #chain is untouched).
     Peek-width cards (80vw) are the primary swipe cue since mobile
     browsers hide scrollbars; scroll-snap makes each swipe land cleanly
     on a card. #chain .layer's specificity (id+class) overrides the
     bare .layer rule above without needing !important. */
  #chain{{display:flex;overflow-x:auto;scroll-snap-type:x mandatory;
         -webkit-overflow-scrolling:touch;gap:10px;
         margin:0 -8px;padding:2px 8px 6px;scroll-padding-left:8px}}
  #chain .layer{{flex:0 0 80vw;max-width:80vw;min-width:0;scroll-snap-align:start}}
  .chain-arrow{{display:none}} /* doesn't fit naturally at 80vw card width */
  .chain-fade{{position:absolute;top:0;right:0;bottom:6px;width:32px;
              background:linear-gradient(90deg,rgba(14,22,40,0) 0%,#101C32 100%);
              pointer-events:none;opacity:1;transition:opacity .15s}}
  .chain-fade.hidden{{opacity:0}}
}}
@media(min-width:769px){{
  .chain-fade{{display:none}} /* desktop: row never overflows, no fade needed */
}}
@media(max-width:380px){{
  .hm-grid{{grid-template-columns:1fr 1fr}}
  .layer{{min-width:110px}}
  #hero-chain-status > div{{min-width:calc(50% - 1px)}}
}}
</style>
</head>
<body>
<div class="stale-banner" id="stale-banner" role="alert" hidden></div>

<div class="hero">
  <div class="hero-laser"></div>
  <div class="hero-glow"></div>
  <div class="hero-accent"></div>
  <div class="hero-top">
    <div>
      <div class="hero-title" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <span style="font-size:30px;font-weight:500;letter-spacing:-1px">Ray<span style="color:#85B7EB;font-weight:300">Dar</span></span>
        <span style="font-size:11px;font-weight:600;color:#0A0818;background:#85B7EB;padding:2px 8px;border-radius:10px;letter-spacing:.04em">DATA CENTER</span>
        <a href="https://raydar.fi/" class="hero-sibling-link">← RayDar AI value chain</a>
        <span style="width:5px;height:5px;border-radius:50%;background:#E24B4A;flex-shrink:0;display:inline-block;margin-top:6px"></span>
        <span style="font-size:14px;font-weight:400;background:linear-gradient(90deg,#85B7EB,#AFA9EC,#85B7EB);-webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text;letter-spacing:0.08em;opacity:0.95">AI data center infrastructure intelligence</span>
      </div>
      <div class="hero-sub">{datetime_str}</div>
    </div>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <button class="pdf-btn" onclick="window.print()">↓ PDF</button>
      <div class="reg-pill" tabindex="0">{reg_lbl}
        <div class="reg-tooltip">
          <b>What is Market Regime?</b><br><br>
          A systemic filter applied to all sub-layer scores.<br><br>
          <b>Risk-On</b> — no risk signal and at most one caution signal. Full signal strength.<br>
          <b>Neutral</b> — Some uncertainty. Scores dampened.<br>
          <b>Risk-Off</b> — High fear, rising yields, tech selling off.<br><br>
          Signals: VIX · 10Y yield change · NASDAQ vs S&amp;P 500<br><br>
          <b>Rule applied:</b> Risk-Off (scores × 0.65) needs two risk signals: VIX above 30, 10Y yield up more than 100 bps over 20 sessions, NASDAQ more than 5 percentage points behind the S&amp;P 500 over its last 20 closes. Neutral (× 0.85) needs one risk signal or two neutral ones: VIX above 20, yield up more than 50 bps, NASDAQ more than 2 percentage points behind. Otherwise Risk-On (× 1.00). A missing signal doesn't vote.
        </div>
      </div>
    </div>
  </div>
  <div class="hm-grid" style="margin-bottom:12px">
    <div class="hm-card">
      <div class="hm-lbl">VIX</div>
      <div class="hm-val">{vix_disp}</div>
      <div class="hm-note" style="color:{vix_col}">{vix_note}</div>
    </div>
    <div class="hm-card">
      <div class="hm-lbl">10Y YIELD CHANGE</div>
      <div class="hm-val">{yield_disp}</div>
      <div class="hm-note" style="color:{yield_col}">bps · {yield_note}</div>
    </div>
    <div class="hm-card">
      <div class="hm-lbl">NASDAQ VS S&amp;P</div>
      <div class="hm-val">{nasdaq_disp}</div>
      <div class="hm-note" style="color:{nasdaq_col}">{nasdaq_note}</div>
    </div>
    <div class="hm-card">
      <div class="hm-lbl">SUB-LAYERS SCORED</div>
      <div class="hm-val">{len(scored_data)}</div>
      <div class="hm-note" style="color:#85B7EB">{total_tickers} tickers</div>
    </div>
  </div>
  <div id="hero-chain-status" style="position:relative;display:flex;gap:1px;background:rgba(255,255,255,0.04);border-radius:8px;overflow:hidden;margin-top:12px"></div>
</div>

<div class="ticker-band">
  <div class="ticker-scroll" id="top-ticker"></div>
</div>
<div class="body">

<div class="capex-strip" id="capex-strip"></div>

<nav class="family-links" aria-label="RayDar Data Center pages">
  <a href="ecosystem.html" class="family-link" style="--tile:#534AB7"><span class="fl-icon" aria-hidden="true">🗺️</span><span class="fl-text"><span class="fl-title">Ecosystem map</span><span class="fl-sub">Who the players are and how they connect</span></span><span class="fl-open" aria-hidden="true">Open →</span></a>
  <a href="business-models/en/" class="family-link fl-editorial" hreflang="en" style="--tile:#12222E"><span class="fl-icon" aria-hidden="true">📊</span><span class="fl-text"><span class="fl-title">Data center business models</span><span class="fl-sub">Business models explainer: how capacity is bought, leased and financed. Also in Finnish.</span></span><span class="fl-open" aria-hidden="true">Open →</span></a>
</nav>

<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px">
    <h2 class="section-heading">Data center infrastructure — signal scores</h2>
    <div class="key-col">
    <div style="display:flex;gap:12px;font-size:11px;color:#8A9AB8;align-items:center;flex-wrap:wrap">
      <span><span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#E24B4A;margin-right:4px"></span>Hot / bottleneck</span>
      <span><span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#EF9F27;margin-right:4px"></span>Emerging</span>
      <span><span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#639922;margin-right:4px"></span>Neutral / healthy</span>
      <span><span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:#378ADD;margin-right:4px"></span>Easing</span>
    </div>
    <div class="trend-key">▲ ▼ — revenue growth speeding up / slowing / steady · 30d = share price change over 30 days</div>
    </div>
  </div>
  <div class="fetch-note" style="margin-bottom:8px;color:#6A7A9A">{fetch_note}</div>
  {price_gap_html}
  {method_note_html}
  {single_day_html}
  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;flex-wrap:wrap">
    <div id="bottleneck-strip" style="display:flex;align-items:center;gap:8px;padding:8px 12px;
         border-radius:6px;background:#F8F8F7;border:0.5px solid #E0DFDC;
         font-size:11px;color:#5F5E5A;flex-wrap:wrap;flex:1"></div>
    <button onclick="toggleAbout()" style="font-size:12px;font-weight:500;
            padding:8px 16px;border:1.5px solid #378ADD;border-radius:6px;
            background:#E6F1FB;color:#0C447C;cursor:pointer;white-space:nowrap;
            flex-shrink:0;display:flex;align-items:center;gap:6px"
            id="about-btn">ℹ️ About this dashboard</button>
  </div>
  <div id="about-section" style="display:none;background:#F8F8F7;border:0.5px solid #E0DFDC;
       border-radius:8px;padding:14px;margin-bottom:10px;font-size:12px;color:#5F5E5A;line-height:1.7">
    <div style="font-size:13px;font-weight:500;color:#1A1A1A;margin-bottom:10px">About this dashboard</div>
    <p style="margin-bottom:8px">A signal dashboard tracking the data center infrastructure buildout — cooling, networking, optical, compute assembly, and colocation — identifying which part of the buildout is currently the most constrained.</p>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:10px">
      <div style="background:white;border-radius:6px;padding:8px 10px;border:0.5px solid #E0DFDC">
        <div style="font-size:11px;font-weight:500;color:#1A1A1A;margin-bottom:4px">🔴 Hot / Bottleneck</div>
        <div style="font-size:11px">Current dominant constraint. Supply cannot meet demand.</div>
      </div>
      <div style="background:white;border-radius:6px;padding:8px 10px;border:0.5px solid #E0DFDC">
        <div style="font-size:11px;font-weight:500;color:#1A1A1A;margin-bottom:4px">🟠 Emerging</div>
        <div style="font-size:11px">Building momentum toward a bottleneck, or price ahead of fundamentals.</div>
      </div>
      <div style="background:white;border-radius:6px;padding:8px 10px;border:0.5px solid #E0DFDC">
        <div style="font-size:11px;font-weight:500;color:#1A1A1A;margin-bottom:4px">🟢 Neutral / Healthy</div>
        <div style="font-size:11px">Stable. No constraint pressure.</div>
      </div>
      <div style="background:white;border-radius:6px;padding:8px 10px;border:0.5px solid #E0DFDC">
        <div style="font-size:11px;font-weight:500;color:#1A1A1A;margin-bottom:4px">🔵 Easing</div>
        <div style="font-size:11px">Previously hot, constraint easing.</div>
      </div>
    </div>
    <div style="font-size:11px;font-weight:500;color:#1A1A1A;margin-bottom:6px">Data sources</div>
    <p style="margin-bottom:2px">Stock prices &amp; fundamentals — Yahoo Finance · Revenue, capex and cash flow — SEC EDGAR filings, cross-checked with Yahoo Finance · News signals — Reuters, Yahoo Finance, MarketWatch, CNBC</p>
    <p style="margin-top:8px;font-size:11px;color:#B4B2A9">Quarterly financials are the latest reported quarter and can be several months old · Not financial advice · Always do your own research</p>
  </div>
  <div id="chain-wrap" style="position:relative">
    <div style="display:flex;align-items:stretch;gap:0" id="chain"></div>
    <div id="chain-fade" class="chain-fade"></div>
  </div>
  <div id="expand-area"></div>
  <div style="margin-top:14px">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px">
      <div style="display:flex;align-items:center;gap:10px">
        <div style="display:flex;gap:3px;background:#E6F1FB;border-radius:8px;padding:4px;border:1.5px solid #378ADD">
          <button onclick="setHeatDays(7)"  id="hbtn-7"  class="hbtn active-hbtn">7d</button>
          <button onclick="setHeatDays(30)" id="hbtn-30" class="hbtn">30d</button>
          <button onclick="setHeatDays(90)" id="hbtn-90" class="hbtn">90d</button>
        </div>
        <div style="font-size:11px;font-weight:500;color:#888780" id="heat-label">Signal heat trail</div>
      </div>
    </div>
    <div class="heat-grid" id="heat"></div>
  </div>
</div>

<div class="meth-trigger" onclick="toggleMeth()">
  <div style="display:flex;align-items:center;gap:8px">
    <span style="font-size:12px;font-weight:500;color:#1A1A1A">How to read this dashboard</span>
    <span style="font-size:11px;padding:1px 7px;border:0.5px solid #E0DFDC;border-radius:8px;color:#888780">methodology</span>
  </div>
  <span style="font-size:11px;color:#B4B2A9" id="marrow">▾</span>
</div>
<div class="meth-body" id="meth-body">
  <div style="font-size:11px;font-weight:500;color:#1A1A1A;margin-bottom:8px">What the colors mean</div>
  <div class="mc" style="background:#FCEBEB;border-color:#E24B4A">
    <div class="mc-name" style="color:#791F1F">Red — current bottleneck</div>
    <div class="mc-desc" style="color:#A32D2D">All three signal categories agree. This sub-layer is the dominant constraint right now.</div>
  </div>
  <div class="mc" style="background:#FAEEDA;border-color:#EF9F27">
    <div class="mc-name" style="color:#633806">Orange — emerging or hype warning</div>
    <div class="mc-desc" style="color:#854F0B">Building momentum toward a bottleneck, or price action is outrunning the fundamentals.</div>
  </div>
  <div class="mc" style="background:#EAF3DE;border-color:#639922">
    <div class="mc-name" style="color:#27500A">Green — neutral / healthy</div>
    <div class="mc-desc" style="color:#3B6D11">Stable activity, no constraint pressure.</div>
  </div>
  <div class="mc" style="background:#E6F1FB;border-color:#378ADD">
    <div class="mc-name" style="color:#0C447C">Blue — easing</div>
    <div class="mc-desc" style="color:#185FA5">Previously hot sub-layer, constraint easing.</div>
  </div>
  <div style="background:#F8F8F7;border-left:2px solid #378ADD;border-radius:0 6px 6px 0;
              padding:8px 10px;font-size:11px;color:#5F5E5A;line-height:1.6;margin-top:4px">
    <strong>Note on Cooling:</strong> this sub-layer is currently a single ticker (VRT). Its score is
    that company's own score directly — market-cap weighting degenerates correctly to N=1, and the
    Red reality check (which needs 2+ companies) does not apply here.
  </div>
  <div style="background:#F8F8F7;border-left:2px solid #AFA9EC;border-radius:0 6px 6px 0;
              padding:8px 10px;font-size:11px;color:#5F5E5A;line-height:1.6;margin-top:6px">
    <strong>Note on the capex strip above:</strong> hyperscaler capex direction is a display overlay
    only — it does not feed into any sub-layer's score or weighting.
  </div>
  <div style="font-size:11px;font-weight:500;color:#1A1A1A;margin:12px 0 8px">Three signal categories</div>
  <div class="sigs">
    <div class="sig">
      <div class="sig-icon" style="background:#EAF3DE">F</div>
      <div class="sig-name">Fundamentals</div>
      <div class="sig-items">Revenue growth acceleration<br>Gross margin expansion<br>Pricing power trend</div>
    </div>
    <div class="sig">
      <div class="sig-icon" style="background:#FCEBEB">C</div>
      <div class="sig-name">Constraint signal</div>
      <div class="sig-items">News narrative velocity<br>Capital expenditure trends<br>Supply/demand pressure</div>
    </div>
    <div class="sig">
      <div class="sig-icon" style="background:#E6F1FB">S</div>
      <div class="sig-name">Smart money</div>
      <div class="sig-items">Volume-price confirmation<br>Analyst upgrade clusters<br>Short interest direction</div>
    </div>
  </div>
  <div class="override"><strong>Fundamental override:</strong> if revenue growth is decelerating, a sub-layer cannot be Red regardless of price momentum.</div>
  <div class="ip-note">Signal weights and exact scoring logic are proprietary.<br>This summary describes methodology categories only. Not financial advice.</div>
</div>

</div>

<div class="footer">
  <div><strong>RayDar Data Center</strong> · {datetime_str}</div>
  <div style="font-size:11px;color:#888780;margin-top:2px">
    Not financial advice · Always do your own research · Quarterly financials are the latest reported quarter and can be several months old
  </div>
  <div class="footer-family" style="margin-top:6px">
    <a href="https://raydar.fi/" target="_blank" rel="noopener">Part of the RayDar family</a> — AI value chain intelligence, one layer at a time.
  </div>
  <div style="font-size:11px;color:#8A9AB8;margin-top:4px">
    Personal project by Miika Ray Wires
  </div>
  <div class="footer-cobhc">
    ⚔️ Built in Espoo, Finland · <span>Are You Dead Yet?</span> — the market will tell you 🤘
  </div>
  <div class="signal-bars" id="signal-bars"></div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<script>
const LAYERS       = {layers_js};
const HISTORY      = {history_js};
const CAPEX        = {capex_js};
const HAS_YESTERDAY= {has_yesterday};
// False while any card is on a single session's reading (the page line shows):
// then the chain bar names scores, not trends (ledger R63).
const CONFIRMED_HISTORY = {"false" if single_day else "true"};
const PREV_LABEL   = {json.dumps(prev_label)};
const METHOD_BREAK = {"true" if method_break else "false"};
// Staleness banner (ledger R112). Decided in the visitor's browser, not at
// render time: when runs fail nothing is deployed, so only the browser knows
// how old the published data has become (8-16 Dec 2026 showed 4 Dec as current).
const DATA_SESSION  = {json.dumps(session)};
const NYSE_HOLIDAYS = new Set({json.dumps(list(NYSE_HOLIDAYS))});
function shiftDay(iso, n) {{ const d = new Date(iso + "T12:00:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); }}
function isTradingDay(iso) {{ const w = new Date(iso + "T12:00:00Z").getUTCDay(); return w !== 0 && w !== 6 && !NYSE_HOLIDAYS.has(iso); }}
function lastCompletedSession(now) {{
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {{timeZone: "America/New_York", year: "numeric", month: "2-digit",
    day: "2-digit", hour: "2-digit", hourCycle: "h23"}}).formatToParts(now).map(x => [x.type, x.value]));
  let iso = `${{p.year}}-${{p.month}}-${{p.day}}`;
  if (!(isTradingDay(iso) && +p.hour >= 16)) iso = shiftDay(iso, -1);
  while (!isTradingDay(iso)) iso = shiftDay(iso, -1);
  return iso;
}}
function sessionsBehind(dataIso, now) {{
  const last = lastCompletedSession(now);
  let n = 0, d = dataIso;
  for (let i = 0; d < last && i < 4000; i++) {{ d = shiftDay(d, 1); if (isTradingDay(d)) n++; }}
  return n;
}}
function showStaleBanner(now = new Date()) {{
  const el = document.getElementById("stale-banner");
  if (!el || !DATA_SESSION) return;
  const n = sessionsBehind(DATA_SESSION, now);
  if (n <= 1) {{ el.hidden = true; return; }}
  const day = new Date(DATA_SESSION + "T12:00:00Z").toLocaleDateString("en-US",
    {{weekday: "long", month: "long", day: "numeric", year: "numeric", timeZone: "UTC"}});
  el.innerHTML = `<strong>Out of date:</strong> these scores are from the close of ${{day}}. ` +
    `${{n}} newer US trading sessions have closed since, and the daily update hasn't published them.`;
  el.hidden = false;
}}

const CC = {{
  Red:    {{bg:"#FCEBEB",border:"#E24B4A",pill:"#E24B4A",pft:"#FCEBEB",lbl:"Hot"}},
  Orange: {{bg:"#FAEEDA",border:"#EF9F27",pill:"#EF9F27",pft:"#FAEEDA",lbl:"Emerging"}},
  Green:  {{bg:"#EAF3DE",border:"#639922",pill:"#639922",pft:"#EAF3DE",lbl:"Neutral"}},
  Blue:   {{bg:"#E6F1FB",border:"#378ADD",pill:"#378ADD",pft:"#E6F1FB",lbl:"Easing"}},
}};

let active = null;

// What the ticker rows' arrow means (ledger R63): fund_delta x 100 against
// the +/-5 percentage-point bands set in _chain_js_data().
const TREND_TIP = {{
  accelerating: "Revenue growth speeding up: year-on-year growth in the latest quarter is more than 5 percentage points above the previous quarter's.",
  decelerating: "Revenue growth slowing: year-on-year growth in the latest quarter is more than 5 percentage points below the previous quarter's.",
  stable:       "Revenue growth steady: within 5 percentage points of the previous quarter's.",
  unknown:      "Revenue growth acceleration not measured: fewer than 6 quarters of revenue, so there's no year-on-year figure for the previous quarter.",
}};

function fmt(v, decimals=1) {{
  return (v >= 0 ? "+" : "") + v.toFixed(decimals);
}}

function deltaArrow(d) {{
  if (d === null || d === undefined) return "";
  const col   = d > 0 ? "#27500A" : d < 0 ? "#A32D2D" : "#888780";
  const arrow = d > 0 ? "▲" : d < 0 ? "▼" : "—";
  return `<span style="color:${{col}};font-size:11px">${{arrow}} ${{Math.abs(d).toFixed(1)}}</span>`;
}}

function colorChangeBadge(l) {{
  if (!HAS_YESTERDAY || !l.color_changed || !l.prev_color) return "";
  const prev = CC[l.prev_color] || CC.Green;
  return `<span style="font-size:11px;padding:1px 5px;border-radius:4px;
                        background:${{prev.bg}};color:${{prev.pill}};
                        border:0.5px solid ${{prev.pill}};margin-left:4px">was ${{prev.lbl}}</span>`;
}}

const COMPANY_CONTEXT = {json.dumps(COMPANY_CONTEXT)};

function getCompanyContext(sym, layerId) {{
  return COMPANY_CONTEXT[sym] || `${{sym}} is a key player in the ${{layerId}} sub-layer.`;
}}

const sparkCharts = {{}};

function toggleTickerDetail(id) {{
  const el = document.getElementById(id);
  if (!el) return;
  const open = el.style.display === "none";
  document.querySelectorAll('[id^="tk-detail-"]').forEach(d => d.style.display = "none");
  Object.keys(sparkCharts).forEach(k => {{ try {{ sparkCharts[k].destroy(); }} catch(e) {{}} delete sparkCharts[k]; }});
  el.style.display = open ? "block" : "none";
  if (!open) return;

  const sym = id.replace(/^tk-detail-[^-]+-/, "");
  LAYERS.forEach(l => (l.tickers||[]).forEach(t => {{
    if (t.sym !== sym || !t.sparkline || t.sparkline.length < 5) return;
    const data  = t.sparkline;
    const mn    = Math.min(...data);
    const mx    = Math.max(...data);
    const range = mx - mn;
    const canvasWrap = document.getElementById("spark-wrap-" + sym);
    if (range < 1) {{
      if (canvasWrap) canvasWrap.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100%;font-size:11px;color:#B4B2A9;font-style:italic">Fetching 6-month history...</div>';
      return;
    }}
    const pad   = range * 0.12;
    const col   = (t.ret30 == null || t.ret30 >= 0) ? "#27500A" : "#A32D2D";
    const bgCol = col === "#27500A" ? "rgba(39,80,10,0.07)" : "rgba(163,45,45,0.07)";
    // Each point's own session date, ending at the session the scores belong
    // to; never counted back from the viewer's date (R43).
    const labels = (t.spark_dates && t.spark_dates.length === data.length) ? t.spark_dates : data.map(() => "");
    if (canvasWrap) canvasWrap.innerHTML = '<canvas id="spark-' + sym + '" style="width:100%;height:100%"></canvas>';
    setTimeout(() => {{
      const canvas = document.getElementById("spark-" + sym);
      if (!canvas) return;
      sparkCharts["spark-" + sym] = new Chart(canvas, {{
        type: "line",
        data: {{ labels, datasets: [{{ data, borderColor: col, borderWidth: 2, pointRadius: 0,
                 pointHoverRadius: 3, fill: true, backgroundColor: bgCol, tension: 0.35 }}] }},
        options: {{
          responsive: true, maintainAspectRatio: false,
          interaction: {{ mode:"index", intersect:false }},
          plugins: {{ legend:{{display:false}}, tooltip:{{ callbacks:{{
            label: c => "$" + c.parsed.y.toFixed(2), title: c => c[0].label }} }} }},
          scales: {{
            x: {{ display:true, ticks:{{maxTicksLimit:5,font:{{size:11}},color:"#888780",maxRotation:0}},
                  grid:{{display:false}}, border:{{display:false}} }},
            y: {{ display:true, min:mn-pad, max:mx+pad,
                  ticks:{{maxTicksLimit:4,font:{{size:11}},color:"#888780",callback:v=>"$"+Math.round(v)}},
                  grid:{{color:"rgba(0,0,0,0.04)"}}, border:{{display:false}} }}
          }},
          animation: {{ duration:500 }}
        }}
      }});
    }}, 80);
  }}));
}}

function toggleAbout() {{
  const sec = document.getElementById("about-section");
  const btn = document.getElementById("about-btn");
  const open = sec.style.display === "none";
  sec.style.display = open ? "block" : "none";
  btn.innerHTML = open ? "✕ Close" : "ℹ️ About this dashboard";
}}

// layers/confirmed default to the page's own; tools/check_confirmation.py passes others.
function buildBottleneckStrip(layers = LAYERS, confirmed = CONFIRMED_HISTORY) {{
  const strip = document.getElementById("bottleneck-strip");
  if (!strip) return;
  const scored = layers.filter(l => !l.insufficient);
  if (scored.length === 0) {{ strip.innerHTML = `<span style="color:#888780">No sub-layers scored this run.</span>`; return; }}
  const sorted = [...scored].sort((a,b) => b.score - a.score);
  const label  = t => `<span style="color:#888780">${{t}}</span>`;
  const named  = l => `<strong style="color:${{(CC[l.color]||CC.Green).border}}">${{l.n1}}</strong>`;
  const scored_ = l => `<strong style="color:${{(CC[l.color]||CC.Green).border}}">${{l.n1}} (${{l.score.toFixed(0)}})</strong>`;
  const arrow  = `<span style="color:#B4B2A9;margin:0 4px">→</span>`;
  const dot    = `<span style="color:#B4B2A9;margin:0 4px">·</span>`;
  const highest = label("Highest score:") + scored_(sorted[0]);
  const lowest  = label("Lowest score:") + scored_(sorted[sorted.length-1]);

  // Trend words only when the colours rest on stored history (ledger R63):
  // a confirmed Red is a bottleneck, Orange emerging, Blue easing. Without
  // them, or before confirmation has history, the bar names the highest and
  // the lowest score.
  let html;
  if (!confirmed) {{
    html = highest + dot + lowest;
  }} else {{
    const hot      = sorted.filter(l => l.color === "Red");
    const emerging = sorted.find(l => l.color === "Orange");
    const easing   = sorted.find(l => l.color === "Blue");
    const first = [];
    if (hot.length) first.push(label(`Bottleneck${{hot.length > 1 ? "s" : ""}}:`) +
                               hot.map(named).join(`<span style="color:#E24B4A;margin:0 2px">+</span>`));
    if (emerging) first.push(label("Emerging:") + named(emerging));
    if (!first.length) first.push(highest);
    const last = easing ? label("Easing:") + named(easing) : lowest;
    html = first.join(arrow) + (hot.length || emerging || easing ? arrow : dot) + last;
  }}
  const insuffCount = layers.length - scored.length;
  if (insuffCount > 0) html += `<span style="color:#B4B2A9;margin-left:6px">(${{insuffCount}} insufficient data)</span>`;
  strip.innerHTML = html;
  syncStripCut();
}}

// Phones (R79): .is-cut shows the fade cue while the one-line chain bar has more to
// scroll to; it goes once the end is reached or nothing overflows.
function syncStripCut() {{
  const s = document.getElementById("bottleneck-strip");
  if (s) s.classList.toggle("is-cut", s.scrollLeft + s.clientWidth < s.scrollWidth - 1);
}}
window.addEventListener("resize", syncStripCut);
document.addEventListener("DOMContentLoaded", () => {{
  const s = document.getElementById("bottleneck-strip");
  if (s) s.addEventListener("scroll", syncStripCut, {{ passive: true }});
}});

// Reusable mobile swipe-row pattern (see .chain-arrow/.chain-fade/#chain-wrap
// in the <style> block for the CSS half) — horizontally scroll-snapping row
// with a peek-width next card and an edge fade that hides once scrolled to
// the end. Self-contained: only touches #chain/#chain-fade by id, so the
// parent AI_valuechain dashboard's own layer row can reuse it as-is.
function updateChainFade() {{
  const chain = document.getElementById("chain");
  const fade = document.getElementById("chain-fade");
  if (!chain || !fade) return;
  const atEnd = chain.scrollLeft + chain.clientWidth >= chain.scrollWidth - 4;
  fade.classList.toggle("hidden", atEnd);
}}

function buildChain() {{
  const wrap = document.getElementById("chain");
  wrap.innerHTML = "";
  LAYERS.forEach((l, idx) => {{
    const div = document.createElement("div");
    div.className = "layer" + (l.insufficient ? " insufficient" : "");
    div.id = "layer-" + l.id;      // card anchor, see openFromHash()

    if (l.insufficient) {{
      div.style.cssText = `background:#F1EFE8;border-color:#B4B2A9;`;
      div.innerHTML = `
        <div class="lyr-pill" style="background:#B4B2A9;color:#fff">No data</div>
        <div class="lyr-name" style="margin-top:6px">${{l.n1}}<br><span style="color:#888780;font-weight:400">${{l.n2}}</span></div>
        <div style="font-size:11px;color:#5F5E5A;margin-top:10px;line-height:1.5">
          ${{l.tickers_scored}}/${{l.tickers_total}} tickers scored this run
        </div>`;
      div.onclick = () => {{ active = active === l.id ? null : l.id; buildChain(); buildExpand(); }};
      wrap.appendChild(div);
      if (idx < LAYERS.length - 1) {{
        const arrow = document.createElement("div");
        arrow.className = "chain-arrow";
        arrow.innerHTML = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M3 8h10M9 4l4 4-4 4" stroke="#B4B2A9" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
        wrap.appendChild(arrow);
      }}
      return;
    }}

    const c   = CC[l.color] || CC.Green;
    const pct = Math.min(100, Math.round(l.score));
    const top3 = l.tickers.slice(0, 3);
    const tkHtml = top3.map(t => {{
      const col   = t.ret30 != null ? (t.ret30 >= 0 ? "#27500A" : "#A32D2D") : "#888780";
      const db    = t.delta_band === "accelerating" ? "▲" : t.delta_band === "decelerating" ? "▼" : t.delta_band === "unknown" ? "?" : "—";
      const dc    = t.delta_band === "accelerating" ? "#27500A" : t.delta_band === "decelerating" ? "#A32D2D" : "#888780";
      const retTxt = "30d " + (t.ret30 != null ? fmt(t.ret30) + "%" : "—");
      const tip   = TREND_TIP[t.delta_band] || TREND_TIP.unknown;
      return `<div class="lyr-tk">
        <span>${{t.sym}} <span class="tk-arrow" style="color:${{dc}};font-size:11px" title="${{tip}}" aria-label="${{tip}}">${{db}}</span></span>
        <span style="color:${{col}}">${{retTxt}}</span>
      </div>`;
    }}).join("");

    const div_ = div;
    div_.style.cssText = `background:${{c.bg}};border-color:${{c.border}};${{active===l.id?"box-shadow:0 0 0 2px "+c.border:""}}`;
    div_.innerHTML = `
      <div style="display:flex;align-items:center;flex-wrap:wrap;gap:3px;margin-bottom:6px">
        <span class="lyr-pill" style="background:${{c.pill}};color:${{c.pft}}">${{c.lbl}}</span>
        ${{colorChangeBadge(l)}}
      </div>
      <div class="lyr-name">${{l.n1}}<br><span style="color:#888780;font-weight:400">${{l.n2}}</span></div>
      <div class="lyr-score" style="color:${{c.border}}">${{l.score.toFixed(0)}}</div>
      <div class="lyr-delta">
        ${{HAS_YESTERDAY && l.delta_score !== null
          ? deltaArrow(l.delta_score) + "<span style='font-size:11px;color:#888780;margin-left:2px'>vs " + PREV_LABEL + "</span>"
          : METHOD_BREAK
            ? "<span style='font-size:11px;color:#B4B2A9'>no comparison: method changed</span>"
            : "<span style='font-size:11px;color:#B4B2A9'>first run</span>"}}
      </div>
      <div class="lyr-bar"><div class="lyr-fill" style="width:${{pct}}%;background:${{c.border}}"></div></div>
      <div class="lyr-meta">News ${{l.news_vel != null ? l.news_vel : "—"}} hits · <span title="Revenue acceleration of the sub-layer's top-scoring company (YoY change vs the prior quarter), not price momentum">Rev. acceleration ${{l.momentum_label}}</span></div>
      ${{l.floor ? `<div class="lyr-note">Score set by the leader floor (${{l.floor}}).</div>` : ""}}
      ${{(l.reduced || []).length ? `<div class="lyr-note lyr-reduced">${{l.reduced.join("<br>")}}</div>` : ""}}
      ${{l.note ? `<div class="lyr-note">${{l.note}}</div>` : ""}}
      <div style="display:flex;gap:3px;margin-bottom:4px;flex-wrap:wrap">
        ${{top3.map(t => {{
          const rc = t.rating || "na";
          const rTxt = t.rating || "—";
          const rTitle = t.rating ? `${{t.sym}}: ${{t.rating==='A'?'Accelerating':t.rating==='B'?'Stable':t.rating==='C'?'Caution':'Deteriorating'}}` : `${{t.sym}}: insufficient data`;
          return `<span class="rating-badge rating-${{rc}}" style="font-size:11px;padding:1px 4px" title="${{rTitle}}">${{t.sym}} ${{rTxt}}</span>`;
        }}).join("")}}
      </div>
      ${{l.divergence ? `<div class="div-flag" tabindex="0">⚡ Narrative ahead of fundamentals
        <div class="div-tooltip">${{l.divergence_msg}}</div></div>` : ""}}
      <div class="lyr-tickers">${{tkHtml}}</div>`;
    div_.onclick = () => {{ active = active === l.id ? null : l.id; buildChain(); buildExpand(); }};
    wrap.appendChild(div_);

    if (idx < LAYERS.length - 1) {{
      const arrow = document.createElement("div");
      arrow.className = "chain-arrow";
      arrow.innerHTML = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none">
        <path d="M3 8h10M9 4l4 4-4 4" stroke="#B4B2A9" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>`;
      wrap.appendChild(arrow);
    }}
  }});
  buildBottleneckStrip();
  updateChainFade();
}}

function buildExpand() {{
  const area = document.getElementById("expand-area");
  if (!active) {{ area.innerHTML = ""; return; }}
  const l = LAYERS.find(x => x.id === active);
  if (!l) {{ area.innerHTML = ""; return; }}

  if (l.insufficient) {{
    const reasons = (l.insufficient_reasons||[]).map(r => `<div style="margin-top:4px">• ${{r.ticker}}: ${{r.reason}}</div>`).join("");
    area.innerHTML = `<div class="expand open" style="border-color:#B4B2A9;background:#F8F8F7">
      <div class="ex-title" style="margin-bottom:6px">${{l.n1}} — Insufficient data</div>
      <div style="font-size:11px;color:#5F5E5A;line-height:1.6">
        ${{l.tickers_scored}}/${{l.tickers_total}} tickers scored this run. No sub-layer score can be
        computed until at least one ticker has usable data.${{reasons}}
      </div>
    </div>`;
    return;
  }}

  const c = CC[l.color] || CC.Green;

  const cards = l.tickers.map(t => {{
    const rc      = t.ret30 != null ? (t.ret30 >= 0 ? "#27500A" : "#A32D2D") : "#888780";
    const retTxt  = t.ret30 != null ? fmt(t.ret30) + "%" : "—";
    const hyp     = t.hype ? `<span style="font-size:11px;background:#FAEEDA;color:#854F0B;padding:1px 5px;border-radius:4px;margin-left:4px">hype</span>` : "";
    const tIcon   = t.delta_band === "accelerating" ? "▲" : t.delta_band === "decelerating" ? "▼" : t.delta_band === "unknown" ? "?" : "—";
    const tCol    = t.delta_band === "accelerating" ? "#27500A" : t.delta_band === "decelerating" ? "#A32D2D" : "#888780";
    const cardId  = `tk-detail-${{l.id}}-${{t.sym}}`;
    const rCls    = t.rating || "na";
    const rTxt    = t.rating || "—";
    const priceTxt = t.price != null ? "$" + t.price.toLocaleString() : "—";
    const missing = (t.data_missing && t.data_missing.length)
      ? `<div style="font-size:11px;color:#B4B2A9;margin-top:6px">Data gaps this run: ${{t.data_missing.join(", ")}}</div>` : "";
    const deepDive = `Give me a focused investment deep dive on ${{t.sym}} (${{t.name}}) in the context of the AI data center buildout. Cover: 1) What role does ${{t.sym}} play? 2) Latest revenue trend — accelerating or decelerating? 3) Gross margin trend. 4) The strongest bull case in one paragraph. 5) The main risk. 6) Compared to peers in the ${{l.n1}} sub-layer, is ${{t.sym}} gaining or losing ground?`;

    return `<div class="ex-tk" style="cursor:pointer" onclick="toggleTickerDetail('${{cardId}}')">
      <div style="display:flex;align-items:center;justify-content:space-between">
        <div style="display:flex;align-items:center;gap:6px">
          <div class="ex-sym">${{t.sym}}</div>
          <span class="rating-badge rating-${{rCls}}"
                title="${{t.rating_up ? 'Upgraded from '+t.prev_rating : t.rating_down ? 'Downgraded from '+t.prev_rating : (t.rating ? 'Rating: '+t.rating : 'Insufficient data')}}"
          >${{rTxt}}</span>
          ${{t.rating_up ? `<span style="font-size:11px;color:#27500A;font-weight:600">↑ was ${{t.prev_rating}}</span>` : ""}}
          ${{t.rating_down ? `<span style="font-size:11px;color:#A32D2D;font-weight:600">↓ was ${{t.prev_rating}}</span>` : ""}}
          ${{hyp}}
        </div>
        <span style="font-size:11px;color:#B4B2A9">tap for insight ↓</span>
      </div>
      <div class="ex-name">${{t.name}}</div>
      ${{t.run_rate ? `<div style="font-size:11px;font-weight:600;color:#27500A;margin:3px 0;
          padding:2px 6px;background:#EAF3DE;border-radius:4px;display:inline-block">
        Run rate $${{t.run_rate}}B/yr</div>` : ""}}
      <div class="ex-row"><span class="ex-lbl">${{t.price_date ? "Close " + t.price_date : "Price"}}</span><span>${{priceTxt}}</span></div>
      <div class="ex-row"><span class="ex-lbl">30d return</span><span style="color:${{rc}}">${{retTxt}}</span></div>
      <div class="ex-row"><span class="ex-lbl">YoY vs prior qtr</span><span style="color:${{tCol}}" title="${{TREND_TIP[t.delta_band] || TREND_TIP.unknown}}">${{t.delta_band === "unknown" || t.accel_pp == null ? "— not measured" : tIcon + " " + fmt(t.accel_pp) + " pp · " + t.delta_band}}</span></div>
      <div style="margin-top:6px;padding:5px 8px;border-radius:5px;
                  background:#F8F8F7;border-left:2px solid ${{t.forecast.color}}">
        <span style="font-size:11px;font-weight:500;color:${{t.forecast.color}}">
          ${{t.forecast.direction}} ${{rTxt}}${{t.forecast.target ? " → " + t.forecast.target : ""}}
        </span>
        <span style="font-size:11px;color:#888780;margin-left:6px">${{t.forecast.label}}</span>
      </div>
      ${{missing}}
      <div id="${{cardId}}" style="display:none;margin-top:10px;padding-top:10px;
           border-top:0.5px solid #E0DFDC" onclick="event.stopPropagation()">
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-bottom:10px">
          ${{t.run_rate ? `<div style="background:#EAF3DE;border-radius:6px;padding:8px 10px;border:0.5px solid #639922">
            <div style="font-size:11px;color:#27500A;font-weight:500;margin-bottom:2px">REVENUE RUN RATE</div>
            <div style="font-size:16px;font-weight:500;color:#27500A">$${{t.run_rate}}B</div>
            <div style="font-size:11px;color:#3B6D11">annualized · latest quarter ×4</div>
          </div>` : ""}}
          ${{t.pct_of_high ? `<div style="background:#F8F8F7;border-radius:6px;padding:8px 10px;border:0.5px solid #E0DFDC">
            <div style="font-size:11px;color:#888780;font-weight:500;margin-bottom:2px">52W POSITION</div>
            <div style="font-size:16px;font-weight:500;color:#1A1A1A">${{t.pct_of_high}}%</div>
            <div style="font-size:11px;color:#888780">of 52-week high (${{t.week52_high != null ? "$"+t.week52_high.toFixed(0) : "—"}})</div>
            <div style="margin-top:4px;height:4px;background:#E0DFDC;border-radius:2px">
              <div style="height:4px;border-radius:2px;background:${{t.pct_of_high>80?'#E24B4A':t.pct_of_high>50?'#EF9F27':'#639922'}};width:${{t.pct_of_high}}%"></div>
            </div>
          </div>` : ""}}
        </div>
        <div style="font-size:11px;color:#888780;margin-bottom:4px;font-weight:500">6-month price trend</div>
        <div id="spark-wrap-${{t.sym}}" style="position:relative;width:100%;height:120px;margin-bottom:8px;background:#F8F8F7;border-radius:4px">
          <canvas id="spark-${{t.sym}}" style="width:100%;height:100%" role="img" aria-label="${{t.sym}} 6-month price chart"></canvas>
        </div>
        <div style="font-size:11px;color:#888780;margin-bottom:4px;font-weight:500">Strategic role</div>
        <div style="font-size:11px;color:#5F5E5A;line-height:1.6;margin-bottom:8px">${{getCompanyContext(t.sym, l.id)}}</div>
        <button onclick="sendPrompt('${{deepDive}}')"
                style="width:100%;padding:7px;border:1px solid #378ADD;border-radius:6px;
                       background:#E6F1FB;color:#0C447C;font-size:11px;font-weight:500;cursor:pointer">
          🔍 Deep dive with Claude ↗
        </button>
      </div>
    </div>`;
  }}).join("");

  area.innerHTML = `<div class="expand open" style="border-color:${{c.border}}">
    <div class="ex-hdr">
      <div class="ex-title">${{l.n1}} ${{l.n2}} — ${{c.lbl}} · score ${{l.score.toFixed(1)}}</div>
      <button class="ex-btn" onclick="sendPrompt('Deep dive on the ${{l.n1}} sub-layer of the data center buildout today. Which company is best positioned and what would make this sub-layer turn Red?')">Deep dive ↗</button>
    </div>
    <div class="ex-grid">${{cards}}</div>
  </div>`;
}}

function colorFromName(c) {{
  return {{Red:"#E24B4A",Orange:"#EF9F27",Green:"#97C459",Blue:"#B5D4F4"}}[c] || "#E8E6DF";
}}

let currentHeatDays = 7;

function setHeatDays(days) {{
  currentHeatDays = days;
  [7,30,90].forEach(d => {{
    const btn = document.getElementById("hbtn-"+d);
    if (btn) btn.className = "hbtn" + (d===days ? " active-hbtn" : "");
  }});
  const lbl = document.getElementById("heat-label");
  if (lbl) lbl.textContent = `Signal heat trail · last ${{days}} days`;
  buildHeat();
}}

function buildHeat() {{
  const g = document.getElementById("heat");
  if (!g) return;
  g.innerHTML = "";
  const days    = currentHeatDays;
  // 7 days = the last 7 trading days up to the data's session, lost ones
  // included as gaps (R113); 30 and 90 are calendar days.
  const slice   = days === 7
    ? HISTORY.days.filter(day => day.trading && day.date <= DATA_SESSION).slice(-7)
    : HISTORY.days.slice(HISTORY.days.length - days);
  // 30 and 90 days shrink to the card's width instead of widening the page
  // on phones (ledger R102: 90 days was 403px too wide at 390px).
  const cellMin = days<=7?"32px":"0px";
  g.style.gridTemplateColumns = `56px repeat(${{slice.length}}, minmax(${{cellMin}},1fr))`;
  g.classList.toggle("heat-grid--dense", days > 7);

  g.appendChild(document.createElement("div"));
  const showEvery = days<=7?1:days<=30?5:15;
  slice.forEach((day,i) => {{
    const d = document.createElement("div");
    d.className = "heat-day";
    d.style.fontSize = "11px";
    d.textContent = i%showEvery===0 ? day.short : "";
    g.appendChild(d);
  }});

  const displaySlice = slice;

  LAYERS.forEach((l) => {{
    const lbl = document.createElement("div");
    lbl.className = "heat-lbl";
    lbl.textContent = l.n1;
    g.appendChild(lbl);
    displaySlice.forEach((day) => {{
      const cell = document.createElement("div");
      cell.className = "heat-cell";
      cell.style.height = days>30?"13px":"18px";
      const realColor = day.layers[l.id];
      let displayColor;
      if (realColor && realColor !== "none") {{
        displayColor = colorFromName(realColor);
        cell.title = `${{l.n1}} · ${{day.label}} · ${{realColor}}`;
      }} else if (day.status === "lost") {{
        // Never filled with another day's colour (R113): a gap, marked as one.
        displayColor = "#F7F5EF";
        cell.classList.add("heat-lost");
        cell.title = `${{l.n1}} · ${{day.label}} · Session not recorded (data outage)`;
      }} else {{
        displayColor = "#EDEAE0";
        cell.title = `${{l.n1}} · ${{day.label}} · no data yet`;
      }}
      if (day.method_boundary) {{
        cell.style.borderRight = "2px dashed #888780";
        cell.title += " · scoring method changed after this day — later colors aren't comparable";
      }}
      cell.style.background = displayColor;
      g.appendChild(cell);
    }});
  }});
}}

function buildTopTicker(layers) {{
  const el = document.getElementById("top-ticker");
  if (!el) return;
  const STATUS = {{Red:"Hot",Orange:"Emerging",Green:"Neutral",Blue:"Easing"}};
  const ICONS  = {{cooling:"❄️",networking:"🔌",optical:"💡",compute:"🖥️",colocation:"🏢"}};
  const items = [];
  layers.forEach(l => {{
    if (l.insufficient) return;
    l.tickers.slice(0,3).forEach(t => {{
      if (t.ret30 == null) return;
      const dir = t.ret30 > 1 ? "up" : t.ret30 < -1 ? "dn" : "neu";
      items.push(`<span class="t-item">
        <span class="t-sym">${{t.sym}}</span>
        <span>${{ICONS[l.id]||""}} ${{l.n1}} · ${{STATUS[l.color]||"Neutral"}}</span>
        <span class="t-${{dir}}">${{t.ret30>=0?"+":""}}${{t.ret30.toFixed(1)}}%</span>
      </span>`);
    }});
  }});
  if (items.length === 0) {{ el.innerHTML = ""; return; }}
  // The second copy only makes the scroll seamless: hidden from screen readers (R111).
  const copy = items.map(s => s.replace('<span class="t-item">', '<span class="t-item" aria-hidden="true">'));
  el.innerHTML = [...items,...copy].join("");
}}

function buildSignalBars() {{
  const wrap = document.getElementById("signal-bars");
  if (!wrap) return;
  const heights = [8,14,22,28,24,18,10,14,20,28,22,16,8,12,20,26,28,18,10,8];
  const colors  = ["#378ADD","#378ADD","#534AB7","#534AB7","#E24B4A","#E24B4A",
                   "#534AB7","#534AB7","#378ADD","#378ADD","#534AB7","#E24B4A",
                   "#E24B4A","#534AB7","#378ADD","#378ADD","#534AB7","#534AB7","#E24B4A","#378ADD"];
  wrap.innerHTML = heights.map((h,i) =>
    `<div class="sbar" style="height:${{h}}px;background:${{colors[i]}};animation-delay:${{(i*0.07).toFixed(2)}}s"></div>`
  ).join("");
}}

function toggleMeth() {{
  const b = document.getElementById("meth-body");
  const a = document.getElementById("marrow");
  const open = b.classList.toggle("open");
  a.textContent = open ? "▴" : "▾";
}}

function sendPrompt(text) {{
  window.open('https://claude.ai/new?q=' + encodeURIComponent(text), '_blank');
}}

function buildCapexStrip() {{
  // capex.py's aggregate (ledger R98): dollars, date-matched, stale/missing named.
  const el = document.getElementById("capex-strip");
  if (!el || !CAPEX) return;
  const qd = iso => new Date(iso + "T00:00:00Z").toLocaleDateString("en-US", {{month: "short", day: "numeric", year: "numeric", timeZone: "UTC"}});
  // Each company's own trend (±5 pp) and capex as a share of operating cash flow (ledger R99).
  const TREND = {{accelerating: ["▲", "#97C459"], decelerating: ["▼", "#E8898A"], stable: ["—", "#FAC775"]}};
  const trend = c => c.trend ? ` <span style="color:${{TREND[c.trend][1]}}">${{TREND[c.trend][0]}} ${{fmt(c.change_pp)}} pp</span>` : "";
  const ratio = c => c.capex_to_ocf != null ? ` · capex ${{Math.round(c.capex_to_ocf * 100)}}% of OCF` : "";
  const bn = (v, sign) => (v < 0 ? "−" : (sign ? "+" : "")) + "$" + (Math.abs(v) / 1e9).toFixed(1) + "bn";
  const F = CAPEX.funding || {{}};
  let fund;
  if (!F.available) fund = `Funding: not available this run (${{F.note || "no data"}})`;
  else if (F.capex_to_ocf == null) fund = `Funding: operating cash flow was not positive this quarter; free cash flow ${{bn(F.fcf, true)}}.`;
  else fund = `Funding: capex was ${{Math.round(F.capex_to_ocf * 100)}}% of operating cash flow this quarter (${{bn(F.capex)}} vs ${{bn(F.ocf)}}); free cash flow ${{bn(F.fcf, true)}}.`
            + (F.capex_to_ocf > 1 ? " The difference came from other sources such as cash on hand or financing; this strip doesn't show which." : "");
  const ttm = F.ttm_available && F.ttm_capex_to_ocf != null
    ? `Last four quarters: capex ${{Math.round(F.ttm_capex_to_ocf * 100)}}% of operating cash flow.`
    : `Last four quarters: not available (${{F.ttm_note || F.note || "no data"}}).`;
  const cos = (CAPEX.companies || []).map(c => c.status === "included"
    ? `<span class="capex-co"><b>${{c.ticker}}</b> ${{qd(c.quarter)}} · $${{(c.value / 1e9).toFixed(1)}}bn · ${{fmt(c.yoy * 100)}}%${{trend(c)}}${{ratio(c)}}</span>`
    : `<span class="capex-co capex-off"><b>${{c.ticker}}</b> ${{c.status}}: ${{c.status === "stale" && c.latest_quarter ? "latest quarter " + qd(c.latest_quarter) : (c.note || "")}} · not included</span>`
  ).join("");
  if (!CAPEX.available) {{
    el.classList.add("insufficient");
    el.innerHTML = `
      <div class="capex-lbl">HYPERSCALER CAPEX (LAST REPORTED QUARTERS)</div>
      <div class="capex-dir" style="color:#8A9AB8">— Not available this run</div>
      <div class="capex-meta">${{CAPEX.reason || ""}}</div>
      <div class="capex-cos">${{cos}}</div>`;
    return;
  }}
  const dir   = CAPEX.direction;
  const arrow = dir === "accelerating" ? "▲" : dir === "decelerating" ? "▼" : dir === "stable" ? "—" : "";
  const col   = dir === "accelerating" ? "#97C459" : dir === "decelerating" ? "#E8898A" : "#85B7EB";
  const head  = dir ? `${{arrow}} ${{dir.charAt(0).toUpperCase() + dir.slice(1)}}` : "Direction not measured";
  const nTrend = (CAPEX.companies || []).filter(c => c.trend).length;
  const sub   = dir ? `${{fmt(CAPEX.change_pp)}} pp vs the previous quarter · ${{CAPEX.accelerating_companies || 0}} of ${{nTrend}} companies accelerating` : (CAPEX.direction_note || "");
  const part  = CAPEX.included === (CAPEX.companies || []).length ? "" : ` · ${{CAPEX.included}} of ${{CAPEX.companies.length}} companies`;
  const chips = Object.values(CAPEX.beneficiary_map || {{}}).map(cat =>
    `<div class="capex-chip"><b>${{cat.description}}</b> → ${{cat.sub_layers.join(", ")}}</div>`
  ).join("");
  el.innerHTML = `
    <div class="capex-lbl">HYPERSCALER CAPEX (LAST REPORTED QUARTERS)</div>
    <div class="capex-dir" style="color:${{col}}">${{head}}
      <span style="font-size:13px;color:#C8D4E8;font-weight:400">${{sub}}</span></div>
    <div class="capex-meta">$${{(CAPEX.total / 1e9).toFixed(1)}}bn in the quarter ending ${{qd(CAPEX.quarter)}}, ${{fmt(CAPEX.yoy * 100)}}% vs a year earlier${{part}}</div>
    <div class="capex-fund">${{fund}}<br>${{ttm}}</div>
    <div class="capex-cos">${{cos}}</div>
    <div class="capex-chips">${{chips}}</div>
    <div class="capex-caveat">Context, not a per-category breakdown — capex data isn't differentiated by spend category. All beneficiary categories shown reflect where AI capex generally flows, not this run's specific allocation. Each company's arrow is its own YoY this quarter vs the previous quarter's, ±5 pp. Free cash flow here = operating cash flow − capex, as filed; single-quarter operating cash flow is seasonal, so the last four quarters are shown too. Reported cash capex: backward-looking. Company guidance isn't included. Figures are cash capex as filed; headline figures in company releases or the press can differ, for example by including finance leases.</div>`;
}}

function buildHeroStatus() {{
  const el = document.getElementById("hero-chain-status");
  if (!el || !LAYERS.length) return;
  const HCOLOR = {{
    Red:    {{label:"BOTTLENECK", val:"#E24B4A", bg:"rgba(226,75,74,0.12)",   border:"rgba(226,75,74,0.5)"}},
    Orange: {{label:"EMERGING",   val:"#EF9F27", bg:"rgba(239,159,39,0.10)",  border:"rgba(239,159,39,0.4)"}},
    Green:  {{label:"NEUTRAL",    val:"#639922", bg:"rgba(8,8,26,0.5)",        border:"rgba(255,255,255,0.04)"}},
    Blue:   {{label:"EASING",     val:"#378ADD", bg:"rgba(55,138,221,0.10)",  border:"rgba(55,138,221,0.3)"}},
  }};
  const order = {{Red:0, Orange:1, Blue:2, Green:3}};
  const sorted = [...LAYERS].sort((a,b) => {{
    if (a.insufficient && b.insufficient) return 0;
    if (a.insufficient) return 1;
    if (b.insufficient) return -1;
    return (order[a.color] ?? 3) - (order[b.color] ?? 3);
  }});
  el.innerHTML = sorted.map(l => {{
    if (l.insufficient) {{
      return `<div style="flex:1;padding:7px 10px;background:rgba(180,178,169,0.1);border-right:0.5px solid rgba(255,255,255,0.06);">
        <div style="font-size:11px;color:#B4B2A9;font-weight:600;letter-spacing:.08em;margin-bottom:1px">NO DATA</div>
        <div style="font-size:11px;font-weight:500;color:#fff;margin-bottom:1px">${{l.n1}}</div>
        <div style="font-size:16px;font-weight:500;color:#8A9AB8;line-height:1">—</div>
      </div>`;
    }}
    const c = HCOLOR[l.color] || HCOLOR.Green;
    return `<div style="flex:1;padding:7px 10px;background:${{c.bg}};border-right:0.5px solid rgba(255,255,255,0.06);">
      <div style="font-size:11px;color:${{c.val}};font-weight:600;letter-spacing:.08em;margin-bottom:1px">${{c.label}}</div>
      <div style="font-size:11px;font-weight:500;color:#fff;margin-bottom:1px">${{l.n1}}</div>
      <div style="font-size:16px;font-weight:500;color:${{c.val}};line-height:1">${{l.score.toFixed(0)}}</div>
    </div>`;
  }}).join("");
}}

// Card anchors (ledger R53/R59): index.html#layer-<id> opens that sub-layer's
// card and scrolls it into view. The ecosystem page links here this way.
function openFromHash() {{
  const m = location.hash.match(/^#layer-([\\w-]+)$/);
  const l = m && LAYERS.find(x => x.id === m[1]);
  if (!l) return;
  active = l.id; buildChain(); buildExpand();
  const card = document.getElementById("layer-" + l.id);
  if (card) card.scrollIntoView({{block: "center", inline: "center"}});
}}

buildChain(); buildExpand(); buildHeat(); buildHeroStatus();
buildTopTicker(LAYERS); buildSignalBars(); buildCapexStrip(); showStaleBanner();
openFromHash();
window.addEventListener("hashchange", openFromHash);
document.getElementById("chain").addEventListener("scroll", updateChainFade, {{passive:true}});
window.addEventListener("resize", updateChainFade);
</script>
</body>
</html>"""

    path = Path("index.html")
    path.write_text(html, encoding="utf-8")
    log.info(f"  Dashboard saved: {path.absolute()}")
    return str(path.absolute())


# ── Delivery ──────────────────────────────────────────────────────────────────

def deliver(html_path: str):
    """
    HTML file + console print only. No email/Telegram — no .env/secrets
    configured for this project, no deploy target yet (PLAN.md step 7).
    """
    print("\n" + "="*60)
    print("  RAYDAR DATA CENTER — DASHBOARD GENERATED")
    print("="*60)
    print(f"\nDashboard: {html_path}")
    print("Open this file in your browser.\n")
