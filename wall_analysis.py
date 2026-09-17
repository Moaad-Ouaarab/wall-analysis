"""
wall_analysis.py — Option Charts Wall Validation Engine
Synchronized with the user's SAS PROC SQL reference implementation (2026-09-03).

Replaces the earlier v5 ATTAQUE/DEFENSE gamma-camp engine with a simpler,
SAS-verified wall validation strategy:
  1. Call wall / put wall = the contract with the highest open interest within
     30% of spot (highest_open_interest_*_options_contracts.csv).
  2. Tickers are kept only if liquid enough (options_volume >= 50,000 and
     ticker-level open_interest >= 1,000,000) and at least one wall survives
     the 30% distance re-check.
  3. Each wall is validated against same-contract activity: is it currently
     among the most active contracts, does it show up in unusual options
     activity, and what does the same-contract options flow look like
     (bullish / bearish / neutral notional split).
  4. Distance to the wall is normalized by the 1-day expected move
     (underlying_price * iv_30d / sqrt(252)); near_wall = within 1 EM and
     under 21 DTE.
  5. gamma_flip (Zero Gamma) is fetched live per ticker/expiration and
     appended as an extra column — informative only, not part of the SAS
     reference.

The same engine runs twice, once per market (see MARKETS below): once on the
stock tables in optioncharts_downloads/, once on the equivalent ETF tables in
optioncharts_etf_downloads/ (identical column schema on both sides, only the
file names/directory differ) — each market gets its own sheet in
wall_analysis_output.xlsx. One row per wall (a ticker can contribute a
CALL_WALL row, a PUT_WALL row, or both). Output columns and order match the
reference file (Resultat SAS.xlsx) exactly, plus gamma_flip appended at the
end.
"""

import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests
from dotenv import load_dotenv
from openpyxl import load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

import paths
from market_cap_downloader import fetch_market_caps, normalize_ticker

load_dotenv()

DOWNLOADS_DIR  = paths.DOWNLOADS_DIR
OUTPUT_XLSX    = paths.WALL_XLSX
HISTORY_FILE   = paths.WALL_HISTORY_CSV
SHORTLIST_CSV  = paths.SHORTLIST_CSV

# Module 0 — thresholds (proc SAS constants)
MAX_STRIKE_DIST_PCT  = 30        # oi_contracts_near_spot / post-selection re-check
MIN_OPT_VOLUME       = 50_000    # structure_inputs_pertinent quality filter
MIN_OPEN_INTEREST    = 1_000_000
NEAR_WALL_DTE_MAX     = 21
JOIN_STRIKE_DECIMALS = 2

# Gamma flip scraping parameters
OPTIONCHARTS_EMAIL    = os.environ.get("OPTIONCHARTS_EMAIL", "")
OPTIONCHARTS_PASSWORD = os.environ.get("OPTIONCHARTS_PASSWORD", "")
BASE_URL              = "https://optioncharts.io"
LOGIN_PAGE_URL        = f"{BASE_URL}/users/sign_in"
SCRAPE_MAX_WORKERS    = 5

# norm_distance_to_wall <= MAX_LISTED_DIST est le seul critere d'affichage :
# au-dela, le mur est juge trop loin du spot pour etre suivi.
MAX_LISTED_DIST = 2
LISTE_1_MAX_DIST = 1  # < 1 EM -> "liste 1" ; entre 1 et MAX_LISTED_DIST inclus -> "liste 2"

# Tranches usuelles de capitalisation (USD, borne haute exclue) — informatif,
# aucun filtre : sert a comparer le comportement des murs par tranche en backtest.
CAP_BUCKETS = [(3e8, "micro"), (2e9, "small"), (1e10, "mid"), (2e11, "large"), (float("inf"), "mega")]

# Un seul moteur, lance une fois par marche : les tables ETF sont le pendant
# exact des tables actions (memes en-tetes, seuls le dossier et les noms de
# fichiers changent), donc aucune logique de parsing separee n'est necessaire.
MARKETS = {
    "stock": dict(
        downloads_dir=paths.DOWNLOADS_DIR,
        ticker_table="most_active_stock_options",
        high_iv_table="high_iv_rank_stocks",
        low_iv_table="low_iv_rank_stocks",
        oi_contracts_table="highest_open_interest_stock_options_contracts",
        active_contracts_table="most_active_stock_options_contracts",
        unusual_contracts_table="unusual_options_activity_stock_contracts",
        flow_table="options_flow_stock",
        sheet_name="Wall_Validation",
        with_market_cap=True,
        title="Wall Validation",
        subtitle="Murs actions valides par activite live (contrats actifs, activite inhabituelle, flux) + gamma flip.",
    ),
    "etf": dict(
        downloads_dir=paths.ETF_DOWNLOADS_DIR,
        ticker_table="most_active_etf_options",
        high_iv_table="high_iv_rank_etfs",
        low_iv_table="low_iv_rank_etfs",
        oi_contracts_table="highest_open_interest_etf_options_contracts",
        active_contracts_table="most_active_etf_options_contracts",
        unusual_contracts_table="unusual_options_activity_etf_contracts",
        flow_table="options_flow_etf",
        sheet_name="ETF_Wall_Validation",
        with_market_cap=False,  # companiesmarketcap.com ne couvre que des societes, pas les ETF
        title="ETF Wall Validation",
        subtitle="Murs ETF valides par activite live (contrats actifs, activite inhabituelle, flux) + gamma flip.",
    ),
}

FINAL_COLUMNS = [
    "ticker", "ticker_name", "liste", "norm_distance_to_wall", "near_wall", "wall_option_type",
    "wall_strike", "wall_dte", "wall_expiration", "wall_oi", "underlying_price",
    "distance_to_wall_pct", "active_contract_flag", "unusual_contract_flag", "wall_flow_flag",
    "active_volume_oi_ratio", "unusual_volume_oi_ratio", "wall_flow_total_value",
    "wall_bullish_flow_value", "wall_bearish_flow_value", "wall_neutral_flow_value",
    "wall_flow_count", "wall_max_single_flow_value", "ratio_ad", "implied_volatility_30d", "iv_rank",
    "expected_move_1d", "ticker_type", "volume_put_call_ratio", "open_interest",
    "open_interest_put_call_ratio", "high_iv_rank_flag", "low_iv_rank_flag", "options_volume",
    "highest_call_oi_strike", "max_call_oi", "call_wall_dte", "call_wall_expiration",
    "call_wall_distance_pct", "highest_put_oi_strike", "max_put_oi", "put_wall_dte",
    "put_wall_expiration", "put_wall_distance_pct", "wall_type", "iv_30d_decimal",
    "distance_to_wall", "abs_distance_to_wall",
]


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_numeric(series):
    """Coerce to float, tolerating '$', ',' and '%' as optionchart's exports use them."""
    s = (
        pd.Series(series).astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("$", "", regex=False)
        .str.replace("%", "", regex=False)
        .str.strip()
    )
    return pd.to_numeric(s, errors="coerce")


def parse_percent_to_decimal(series):
    """'32.68%' -> 0.3268, matching the SAS reference's iv_30d_decimal convention."""
    return parse_numeric(series) / 100.0


def normalize_date(series):
    return pd.to_datetime(series, errors="coerce").dt.strftime("%Y-%m-%d")


def input_file(basename, downloads_dir=DOWNLOADS_DIR):
    path = os.path.join(downloads_dir, f"{basename}.csv")
    if not os.path.exists(path):
        raise FileNotFoundError(f"No file matching '{basename}.csv' in {downloads_dir}")
    return path


def load_table(basename, downloads_dir=DOWNLOADS_DIR):
    df = pd.read_csv(input_file(basename, downloads_dir), on_bad_lines="skip")
    df.columns = df.columns.str.strip()
    return df


# ---------------------------------------------------------------------------
# Gamma flip scraping (login + async gamma-exposure table). Max pain is
# dropped: it is not part of the SAS reference and was not requested.
# ---------------------------------------------------------------------------

def get_authenticity_token(session):
    resp = session.get(LOGIN_PAGE_URL, timeout=15)
    resp.raise_for_status()
    match = re.search(r'name="authenticity_token"\s+value="([^"]+)"', resp.text)
    if not match:
        raise RuntimeError("[login] authenticity_token not found - login page HTML may have changed.")
    return match.group(1)


def get_csrf_token(session):
    resp = session.get(BASE_URL, timeout=15)
    resp.raise_for_status()
    match = re.search(r'<meta\s+name="csrf-token"\s+content="([^"]+)"', resp.text)
    return match.group(1) if match else None


def get_gamma_flip_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
        "Accept-Encoding": "gzip, deflate, br",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "max-age=0",
    })

    if OPTIONCHARTS_EMAIL and OPTIONCHARTS_PASSWORD:
        try:
            token = get_authenticity_token(session)
            payload = {
                "authenticity_token": token,
                "user[email]": OPTIONCHARTS_EMAIL,
                "user[password]": OPTIONCHARTS_PASSWORD,
                "user[remember_me]": "0",
                "commit": "Sign in",
            }
            resp = session.post(LOGIN_PAGE_URL, data=payload, timeout=15, allow_redirects=True)
            resp.raise_for_status()
            if "/users/sign_out" in resp.text or "is_user_premium" in resp.text:
                print("[login] Successfully logged in for gamma flip scraping.")
            else:
                print("[warning] Gamma flip login may have failed; continuing anyway.")
        except Exception as e:
            print(f"[warning] Could not log in for gamma flip scraping ({e}); continuing without login.")
    else:
        print("[warning] OPTIONCHARTS_EMAIL/PASSWORD not set; gamma flip scraping may fail if login is required.")

    csrf = get_csrf_token(session)
    if csrf:
        session.headers.update({
            "X-CSRF-Token": csrf,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": BASE_URL,
        })
    else:
        print("[warning] Could not extract CSRF token; async requests may fail.")

    return session


def fetch_gamma_flip(ticker, exp_date, session):
    if pd.isna(exp_date):
        return np.nan

    date_str = pd.to_datetime(exp_date).strftime("%Y-%m-%d")
    url = (
        f"{BASE_URL}/async/options_charts/gamma_exposure"
        f"?expiration_dates={date_str}&option_type=all&strike_range=all"
        f"&ticker={ticker}&gamma_exposure_type=open_interest"
    )

    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        print(f"[warning] Failed to fetch {url} for gamma flip: {e}")
        return np.nan

    html = resp.text
    row_match = re.search(r'<th>\s*Gamma Flip \(Zero Gamma\)', html, re.IGNORECASE)
    td_match = re.search(r'<td[^>]*>(.*?)</td>', html[row_match.end():], re.DOTALL) if row_match else None

    if not td_match:
        debug_path = paths.DEBUG_DIR / f"gamma_flip_{ticker}.html"
        with open(debug_path, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"[warning] No 'Gamma Flip (Zero Gamma)' row found for {ticker} {date_str} (debug saved to {debug_path})")
        return np.nan

    gamma_flip_text = re.sub(r'<[^>]+>', '', td_match.group(1)).strip()
    if not gamma_flip_text:
        return np.nan
    try:
        return float(gamma_flip_text.replace(',', '').replace('$', ''))
    except ValueError:
        print(f"[warning] Could not parse gamma flip '{gamma_flip_text}' for {ticker} {date_str}")
        return np.nan


# ---------------------------------------------------------------------------
# 1. base_ticker_inputs — most_active_stock_options.csv
# ---------------------------------------------------------------------------

def load_base_ticker_inputs(cfg):
    df = load_table(cfg["ticker_table"], cfg["downloads_dir"])
    return pd.DataFrame({
        "ticker": df["Ticker"].astype(str).str.strip().str.upper(),
        "ticker_type": df["Type"],
        "ticker_name": df["Name"],
        "underlying_price": parse_numeric(df["Price"]),
        "implied_volatility_30d": parse_percent_to_decimal(df["Implied Volatility (30d)"]),
        "iv_rank": df["IV Rank"],  # kept as raw text (e.g. "22.51%"), matches the reference
        "options_volume": parse_numeric(df["Option Volume"]),
        "volume_put_call_ratio": parse_numeric(df["Volume Put-Call Ratio"]),
        "open_interest": parse_numeric(df["Open Interest"]),
        "open_interest_put_call_ratio": parse_numeric(df["Open Interest Put-Call Ratio"]),
    })


# ---------------------------------------------------------------------------
# 2/3. high_iv_flag / low_iv_flag — high_iv_rank_stocks.csv / low_iv_rank_stocks.csv
# ---------------------------------------------------------------------------

def load_iv_rank_flag(basename, flag_col, downloads_dir=DOWNLOADS_DIR):
    df = load_table(basename, downloads_dir)
    tickers = df["Ticker"].astype(str).str.strip().str.upper().drop_duplicates()
    return pd.DataFrame({"ticker": tickers, flag_col: 1})


# ---------------------------------------------------------------------------
# 4/5. call_wall / put_wall — highest_open_interest_stock_options_contracts.csv
# ---------------------------------------------------------------------------

def build_walls(ticker_inputs, cfg):
    oi = load_table(cfg["oi_contracts_table"], cfg["downloads_dir"]).rename(columns={
        "Ticker": "ticker", "Call/Put": "option_type", "Strike": "strike",
        "DTE": "dte", "Expiration": "expiration", "Open Interest": "open_interest",
    })
    oi["ticker"] = oi["ticker"].astype(str).str.strip().str.upper()
    oi["option_type"] = oi["option_type"].astype(str).str.strip().str.upper()
    oi["strike"] = parse_numeric(oi["strike"])
    oi["dte"] = parse_numeric(oi["dte"])
    oi["open_interest"] = parse_numeric(oi["open_interest"])
    oi["expiration"] = normalize_date(oi["expiration"])

    oi = oi.merge(ticker_inputs[["ticker", "underlying_price"]], on="ticker", how="left")
    oi["strike_distance_pct"] = (oi["strike"] - oi["underlying_price"]).abs() / oi["underlying_price"] * 100
    oi = oi[oi["strike_distance_pct"] <= MAX_STRIKE_DIST_PCT]

    oi_sorted = oi.sort_values(["ticker", "open_interest"], ascending=[True, False])

    call = (
        oi_sorted[oi_sorted["option_type"] == "CALL"]
        .groupby("ticker", as_index=False).first()
        [["ticker", "strike", "open_interest", "dte", "expiration", "strike_distance_pct"]]
        .rename(columns={
            "strike": "highest_call_oi_strike", "open_interest": "max_call_oi",
            "dte": "call_wall_dte", "expiration": "call_wall_expiration",
            "strike_distance_pct": "call_wall_distance_pct",
        })
    )
    put = (
        oi_sorted[oi_sorted["option_type"] == "PUT"]
        .groupby("ticker", as_index=False).first()
        [["ticker", "strike", "open_interest", "dte", "expiration", "strike_distance_pct"]]
        .rename(columns={
            "strike": "highest_put_oi_strike", "open_interest": "max_put_oi",
            "dte": "put_wall_dte", "expiration": "put_wall_expiration",
            "strike_distance_pct": "put_wall_distance_pct",
        })
    )
    return call.merge(put, on="ticker", how="outer")


# ---------------------------------------------------------------------------
# 6. structure_inputs
# ---------------------------------------------------------------------------

def build_structure_inputs(ticker_inputs, high_iv, low_iv, walls):
    s = ticker_inputs.merge(high_iv, on="ticker", how="left")
    s = s.merge(low_iv, on="ticker", how="left")
    s["high_iv_rank_flag"] = s["high_iv_rank_flag"].fillna(0).astype(int)
    s["low_iv_rank_flag"] = s["low_iv_rank_flag"].fillna(0).astype(int)
    return s.merge(walls, on="ticker", how="left")


# ---------------------------------------------------------------------------
# 7. structure_inputs_pertinent — quality filter + wall re-validation
# ---------------------------------------------------------------------------

def filter_pertinent(s):
    s = s.copy()

    before = len(s)
    s = s[s["highest_call_oi_strike"].notna() | s["highest_put_oi_strike"].notna()]
    _log("has at least one wall", before, len(s))

    before = len(s)
    s = s[~((s["options_volume"] < MIN_OPT_VOLUME) | (s["open_interest"] < MIN_OPEN_INTEREST))]
    _log("quality (options_volume, open_interest)", before, len(s))

    has_call = s["highest_call_oi_strike"].notna()
    call_dist = (s["highest_call_oi_strike"] - s["underlying_price"]).abs() / s["underlying_price"] * 100
    drop_call = has_call & (call_dist > MAX_STRIKE_DIST_PCT)
    call_cols = ["highest_call_oi_strike", "max_call_oi", "call_wall_dte", "call_wall_expiration", "call_wall_distance_pct"]
    s.loc[drop_call, call_cols] = np.nan

    has_put = s["highest_put_oi_strike"].notna()
    put_dist = (s["highest_put_oi_strike"] - s["underlying_price"]).abs() / s["underlying_price"] * 100
    drop_put = has_put & (put_dist > MAX_STRIKE_DIST_PCT)
    put_cols = ["highest_put_oi_strike", "max_put_oi", "put_wall_dte", "put_wall_expiration", "put_wall_distance_pct"]
    s.loc[drop_put, put_cols] = np.nan

    before = len(s)
    s = s[s["highest_call_oi_strike"].notna() | s["highest_put_oi_strike"].notna()]
    _log("wall still pertinent after 30% re-check", before, len(s))

    return s


def _log(label, before, after):
    print(f"[filter] {label}: {before} -> {after}")


# ---------------------------------------------------------------------------
# 8. walls_to_validate — one row per wall (call and/or put)
# ---------------------------------------------------------------------------

COMMON_COLS = [
    "ticker", "ticker_name", "ticker_type", "underlying_price", "implied_volatility_30d",
    "iv_rank", "options_volume", "volume_put_call_ratio", "open_interest",
    "open_interest_put_call_ratio", "high_iv_rank_flag", "low_iv_rank_flag",
    "highest_call_oi_strike", "max_call_oi", "call_wall_dte", "call_wall_expiration", "call_wall_distance_pct",
    "highest_put_oi_strike", "max_put_oi", "put_wall_dte", "put_wall_expiration", "put_wall_distance_pct",
]


def melt_walls(s):
    call_rows = s[s["highest_call_oi_strike"].notna()][COMMON_COLS].copy()
    call_rows["wall_type"] = "CALL_WALL"
    call_rows["wall_option_type"] = "CALL"
    call_rows["wall_strike"] = call_rows["highest_call_oi_strike"]
    call_rows["wall_oi"] = call_rows["max_call_oi"]
    call_rows["wall_dte"] = call_rows["call_wall_dte"]
    call_rows["wall_expiration"] = call_rows["call_wall_expiration"]

    put_rows = s[s["highest_put_oi_strike"].notna()][COMMON_COLS].copy()
    put_rows["wall_type"] = "PUT_WALL"
    put_rows["wall_option_type"] = "PUT"
    put_rows["wall_strike"] = put_rows["highest_put_oi_strike"]
    put_rows["wall_oi"] = put_rows["max_put_oi"]
    put_rows["wall_dte"] = put_rows["put_wall_dte"]
    put_rows["wall_expiration"] = put_rows["put_wall_expiration"]

    return pd.concat([call_rows, put_rows], ignore_index=True)


# ---------------------------------------------------------------------------
# 9. wall_validation_flags — active / unusual / options flow, matched on
#    ticker + strike (rounded) + option_type + expiration
# ---------------------------------------------------------------------------

def load_validation_tables(cfg):
    def prep_contract_table(basename):
        df = load_table(basename, cfg["downloads_dir"]).rename(columns={
            "Ticker": "ticker", "Call/Put": "option_type", "Strike": "strike", "Expiration": "expiration",
        })
        df["ticker"] = df["ticker"].astype(str).str.strip().str.upper()
        df["option_type"] = df["option_type"].astype(str).str.strip().str.upper()
        df["strike"] = parse_numeric(df["strike"]).round(JOIN_STRIKE_DECIMALS)
        df["expiration"] = normalize_date(df["expiration"])
        df["volume_oi_ratio"] = parse_numeric(df["Volume/Open Interest"])
        keys = ["ticker", "option_type", "strike", "expiration"]
        return df[keys + ["volume_oi_ratio"]].drop_duplicates(keys)

    active = prep_contract_table(cfg["active_contracts_table"])
    unusual = prep_contract_table(cfg["unusual_contracts_table"])

    flow = load_table(cfg["flow_table"], cfg["downloads_dir"]).rename(columns={
        "Ticker": "ticker", "Call/Put": "option_type", "Strike": "strike",
        "Expiration": "expiration", "Total Value": "total_value", "Sentiment": "sentiment",
    })
    flow["ticker"] = flow["ticker"].astype(str).str.strip().str.upper()
    flow["option_type"] = flow["option_type"].astype(str).str.strip().str.upper()
    flow["strike"] = parse_numeric(flow["strike"]).round(JOIN_STRIKE_DECIMALS)
    flow["expiration"] = normalize_date(flow["expiration"])
    flow["total_value"] = parse_numeric(flow["total_value"])
    flow["sentiment"] = flow["sentiment"].astype(str).str.strip().str.upper()

    return active, unusual, flow


def validate_walls(walls, cfg):
    active, unusual, flow = load_validation_tables(cfg)
    w = walls.copy()
    w["ticker"] = w["ticker"].astype(str).str.strip().str.upper()
    w["option_type"] = w["wall_option_type"].astype(str).str.strip().str.upper()
    w["strike"] = w["wall_strike"].round(JOIN_STRIKE_DECIMALS)
    w["expiration"] = normalize_date(w["wall_expiration"])
    join_keys = ["ticker", "option_type", "strike", "expiration"]

    active_m = active.rename(columns={"volume_oi_ratio": "active_volume_oi_ratio"})
    w = w.merge(active_m, on=join_keys, how="left")
    w["active_contract_flag"] = w["active_volume_oi_ratio"].notna().astype(int)

    unusual_m = unusual.rename(columns={"volume_oi_ratio": "unusual_volume_oi_ratio"})
    w = w.merge(unusual_m, on=join_keys, how="left")
    w["unusual_contract_flag"] = w["unusual_volume_oi_ratio"].notna().astype(int)

    flow2 = flow.copy()
    flow2["bullish_value"] = np.where(flow2["sentiment"] == "BULLISH", flow2["total_value"], 0.0)
    flow2["bearish_value"] = np.where(flow2["sentiment"] == "BEARISH", flow2["total_value"], 0.0)
    flow2["neutral_value"] = np.where(flow2["sentiment"] == "NEUTRAL", flow2["total_value"], 0.0)
    flow_grp = flow2.groupby(join_keys, as_index=False).agg(
        wall_flow_total_value=("total_value", "sum"),
        wall_bullish_flow_value=("bullish_value", "sum"),
        wall_bearish_flow_value=("bearish_value", "sum"),
        wall_neutral_flow_value=("neutral_value", "sum"),
        wall_flow_count=("total_value", "count"),
        wall_max_single_flow_value=("total_value", "max"),
    )
    w = w.merge(flow_grp, on=join_keys, how="left")
    # SAS: sum(case when sentiment=X then value else 0 end) is 0 (not missing) for an
    # unmatched wall, because the LEFT JOIN still emits one row with 0-valued cases.
    # sum(total_value) / max(total_value) over that same empty match stay missing.
    for col in ("wall_bullish_flow_value", "wall_bearish_flow_value", "wall_neutral_flow_value"):
        w[col] = w[col].fillna(0.0)
    w["wall_flow_count"] = w["wall_flow_count"].fillna(0).astype(int)
    w["wall_flow_flag"] = (w["wall_flow_count"] > 0).astype(int)

    # ratio_ad (attaque/defense) : sur un CALL_WALL (resistance), le flux
    # bullish pousse a le franchir (attaque) et le flux bearish le defend ;
    # sur un PUT_WALL (support), c'est l'inverse. Sentinel 99.0 quand la
    # defense est nulle mais l'attaque positive (meme convention que
    # l'ancien aggregate_verdict, commit 34bb4ae) plutot qu'un inf/NaN muet.
    is_call_wall = w["wall_type"] == "CALL_WALL"
    attaque_value = np.where(is_call_wall, w["wall_bullish_flow_value"], w["wall_bearish_flow_value"])
    defense_value = np.where(is_call_wall, w["wall_bearish_flow_value"], w["wall_bullish_flow_value"])
    with np.errstate(divide="ignore", invalid="ignore"):
        safe_ratio = attaque_value / defense_value
    w["ratio_ad"] = np.where(
        defense_value > 0, safe_ratio,
        np.where(attaque_value > 0, 99.0, np.nan),
    )

    return w.drop(columns=["option_type", "strike", "expiration"])


# ---------------------------------------------------------------------------
# 10. wall_validation_distance
# ---------------------------------------------------------------------------

def compute_distance(w):
    w = w.copy()
    w["iv_30d_decimal"] = w["implied_volatility_30d"]
    w["expected_move_1d"] = np.where(
        (w["underlying_price"] > 0) & (w["iv_30d_decimal"] > 0),
        w["underlying_price"] * w["iv_30d_decimal"] / np.sqrt(252),
        np.nan,
    )

    valid = (w["underlying_price"] > 0) & (w["wall_strike"] > 0)
    w["distance_to_wall"] = np.where(valid, (w["underlying_price"] - w["wall_strike"]) / w["underlying_price"], np.nan)
    w["distance_to_wall_pct"] = w["distance_to_wall"] * 100
    w["abs_distance_to_wall"] = np.where(valid, (w["underlying_price"] - w["wall_strike"]).abs(), np.nan)
    w["norm_distance_to_wall"] = np.where(
        (w["expected_move_1d"] > 0) & pd.notna(w["abs_distance_to_wall"]),
        w["abs_distance_to_wall"] / w["expected_move_1d"],
        np.nan,
    )
    w["near_wall"] = (
        pd.notna(w["norm_distance_to_wall"]) & (w["norm_distance_to_wall"] <= 1)
        & pd.notna(w["wall_dte"]) & (w["wall_dte"] < NEAR_WALL_DTE_MAX)
    ).astype(int)
    return w


def classify_and_filter(w):
    """
    Ne garder que les murs a <= MAX_LISTED_DIST expected moves du spot, et les
    repartir en deux listes de suivi : liste 1 (< 1 EM, le plus urgent), liste
    2 (entre 1 et MAX_LISTED_DIST EM inclus).
    """
    before = len(w)
    w = w[pd.notna(w["norm_distance_to_wall"]) & (w["norm_distance_to_wall"] <= MAX_LISTED_DIST)].copy()
    _log(f"norm_distance_to_wall <= {MAX_LISTED_DIST}", before, len(w))

    w["liste"] = np.where(w["norm_distance_to_wall"] < LISTE_1_MAX_DIST, "liste 1", "liste 2")
    return w


# ---------------------------------------------------------------------------
# Excel formatting (single sheet)
# ---------------------------------------------------------------------------

def apply_formatting(path, sheet_name, numeric_cols, date_cols, title, subtitle):
    wb = load_workbook(path)
    ws = wb[sheet_name]
    last_col = ws.max_column

    ws.insert_rows(1, 3)
    ws.cell(row=1, column=1, value=title)
    ws.cell(row=1, column=1).font = Font(name="Arial", bold=True, size=14)
    ws.cell(row=3, column=1, value=subtitle)
    ws.cell(row=3, column=1).font = Font(name="Arial", italic=True, size=10)
    if last_col > 1:
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
        ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=last_col)
    ws.row_dimensions[1].height = 25
    ws.row_dimensions[2].height = 12
    ws.row_dimensions[3].height = 20

    header_row = 4
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(name="Arial", bold=True, color="FFFFFF", size=11)
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    data_font = Font(name="Arial", size=10)
    data_alignment = Alignment(vertical="center", wrap_text=True)
    thin_border = Border(left=Side(style='thin'), right=Side(style='thin'), top=Side(style='thin'), bottom=Side(style='thin'))

    for col_idx in range(1, last_col + 1):
        cell = ws.cell(row=header_row, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
        cell.border = thin_border

    for row_idx in range(header_row + 1, ws.max_row + 1):
        for col_idx in range(1, last_col + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.font = data_font
            cell.alignment = data_alignment
            cell.border = thin_border
            header = ws.cell(row=header_row, column=col_idx).value
            if header in date_cols:
                cell.number_format = "yyyy-mm-dd"
            elif header in numeric_cols:
                cell.number_format = "#,##0.00"

    for col_idx in range(1, last_col + 1):
        col_letter = get_column_letter(col_idx)
        max_length = 0
        for row_idx in range(1, ws.max_row + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            if cell.value:
                max_length = max(max_length, len(str(cell.value)))
        ws.column_dimensions[col_letter].width = max(8, min(max_length + 2, 60))

    ws.row_dimensions[header_row].height = 30
    ws.freeze_panes = f"B{header_row + 1}"
    # Le filtre doit demarrer sur la ligne des en-tetes (header_row), pas sur
    # la ligne 1 (titre) : ws.dimensions couvre tout le range et placerait les
    # boutons de filtre sur la ligne de titre.
    last_col_letter = get_column_letter(last_col)
    ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{ws.max_row}"
    wb.save(path)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

NUMERIC_EXCLUDE_COLS = (
    "ticker", "ticker_name", "ticker_type", "wall_option_type", "wall_type", "cap_bucket",
    "wall_expiration", "call_wall_expiration", "put_wall_expiration",
)
DATE_COLS = ["wall_expiration", "call_wall_expiration", "put_wall_expiration"]


def run_market(cfg, session):
    """Executer le moteur de murs pour un marche (stock ou etf) et renvoyer le DataFrame final."""
    ticker_inputs = load_base_ticker_inputs(cfg)
    high_iv = load_iv_rank_flag(cfg["high_iv_table"], "high_iv_rank_flag", cfg["downloads_dir"])
    low_iv = load_iv_rank_flag(cfg["low_iv_table"], "low_iv_rank_flag", cfg["downloads_dir"])

    walls = build_walls(ticker_inputs, cfg)
    structure = build_structure_inputs(ticker_inputs, high_iv, low_iv, walls)
    pertinent = filter_pertinent(structure)

    melted = melt_walls(pertinent)
    validated = validate_walls(melted, cfg)
    result = compute_distance(validated)
    result = classify_and_filter(result)

    result["wall_expiration"] = pd.to_datetime(result["wall_expiration"], errors="coerce")
    result["call_wall_expiration"] = pd.to_datetime(result["call_wall_expiration"], errors="coerce")
    result["put_wall_expiration"] = pd.to_datetime(result["put_wall_expiration"], errors="coerce")

    result = result.sort_values("norm_distance_to_wall", na_position="last").reset_index(drop=True)

    # Gamma flip — informative extra column, fetched per unique ticker/expiration.
    targets = result[["ticker", "wall_expiration"]].drop_duplicates()
    gamma_flip_map = {}
    if not targets.empty:
        print(f"[info] Fetching gamma flip for {len(targets)} ticker/expiration pair(s) "
              f"({result['ticker'].nunique()} tickers)...")

        def scrape(ticker, exp):
            return ticker, exp, fetch_gamma_flip(ticker, exp, session)

        with ThreadPoolExecutor(max_workers=SCRAPE_MAX_WORKERS) as executor:
            futures = [executor.submit(scrape, row.ticker, row.wall_expiration) for row in targets.itertuples()]
            for future in as_completed(futures):
                ticker, exp, gamma_flip_val = future.result()
                gamma_flip_map[(ticker, exp)] = gamma_flip_val

    result["gamma_flip"] = [gamma_flip_map.get((t, e), np.nan) for t, e in zip(result["ticker"], result["wall_expiration"])]

    columns = FINAL_COLUMNS + ["gamma_flip"]
    if cfg["with_market_cap"]:
        caps = fetch_market_caps().set_index("ticker")["capitalisation"]
        result["capitalisation"] = normalize_ticker(result["ticker"]).map(caps)
        found = result.loc[result["capitalisation"].notna(), "ticker"].nunique()
        print(f"[info] Capitalisation trouvee pour {found}/{result['ticker'].nunique()} ticker(s)")
        result["cap_bucket"] = pd.cut(
            result["capitalisation"],
            bins=[0] + [limit for limit, _ in CAP_BUCKETS],
            labels=[label for _, label in CAP_BUCKETS],
            right=False,
        ).astype(object).where(result["capitalisation"].notna(), "inconnue")
        # Meme position que dans le code SAS de reference : juste apres ticker_name.
        pos = columns.index("ticker_name") + 1
        columns[pos:pos] = ["capitalisation", "cap_bucket"]

    out = result[columns].copy()
    out = out.round(2)  # 2 decimales sur toutes les colonnes numeriques (flags/comptes inclus, sans effet)
    return out


def main():
    paths.ensure_outputs()

    # Une seule session/login gamma-flip partagee entre les deux marches,
    # executes sequentiellement (pas de contention thread-safe entre eux).
    session = get_gamma_flip_session()
    outputs_by_market = {key: run_market(cfg, session) for key, cfg in MARKETS.items()}
    stock_out = outputs_by_market["stock"]

    # --- Excel : un onglet par marche ---
    output_path = OUTPUT_XLSX
    if os.path.exists(output_path):
        try:
            os.remove(output_path)
        except PermissionError:
            output_path = paths.choose_output_path(OUTPUT_XLSX)
            print(f"[warning] {OUTPUT_XLSX} is locked. Writing to {output_path} instead.")

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        for key, cfg in MARKETS.items():
            outputs_by_market[key].to_excel(writer, sheet_name=cfg["sheet_name"], index=False)

    for key, cfg in MARKETS.items():
        out = outputs_by_market[key]
        numeric_cols = [c for c in out.columns if c not in NUMERIC_EXCLUDE_COLS]
        apply_formatting(output_path, cfg["sheet_name"], numeric_cols, DATE_COLS,
                          title=cfg["title"], subtitle=cfg["subtitle"])
    print(f"[ok] Wrote {paths.relative(output_path)}")

    # --- Shortlist CSV (consumed by generate_report.py) — actions uniquement ---
    stock_out.to_csv(SHORTLIST_CSV, index=False, sep=";", decimal=",")
    print(f"[ok] Wrote {paths.relative(SHORTLIST_CSV)}")

    # --- History — actions uniquement ---
    history_row = stock_out.copy()
    history_row["signal_date"] = date.today() - timedelta(days=1)
    history_row["date_inserted"] = date.today()

    if os.path.exists(HISTORY_FILE):
        try:
            history = pd.read_csv(HISTORY_FILE)
        except Exception as e:
            print(f"[warning] Could not read {HISTORY_FILE} ({e}) — starting fresh history.")
            history = pd.DataFrame()
        if "date_inserted" not in history.columns:
            history["date_inserted"] = date.today()
        history = pd.concat([history, history_row], ignore_index=True).drop_duplicates()
    else:
        history = history_row
    history.to_csv(HISTORY_FILE, index=False)
    print(f"[ok] Appended {len(history_row)} row(s) to {paths.relative(HISTORY_FILE)}")

    return outputs_by_market


if __name__ == "__main__":
    main()
