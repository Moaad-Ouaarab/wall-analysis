"""
wall_analysis.py — Option Charts Wall & Flow Analysis Engine v3
Synchronized with SAS PROC SQL reference implementation (proq2.sql).
"""

import glob
import os
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests
from dotenv import load_dotenv
from openpyxl import load_workbook
from openpyxl.styles import Font

load_dotenv()

# Global parameters and threshold constants matching Module 0 of proq2.sql.
DOWNLOADS_DIR       = "optioncharts_downloads"
MARKET_CAP_FILE     = "market_cap.csv"
OUTPUT_XLSX         = "wall_analysis_output.xlsx"
HISTORY_FILE        = "wall_history.csv"

MIN_PREMIUM         = 100_000
MAX_DTE             = 60
SWEEP_ONLY          = False
BLOCK_ONLY          = False

MIN_CAP             = 10_000_000_000
MIN_OPT_VOL         = 50_000
MIN_OI              = 1_000_000

WALL_RADIUS         = 30
MAX_WALL_DTE        = 60
NEAR_EM_MULT        = 1.5
NEAR_DTE_MAX        = 21

MIN_TIME_VALUE_PCT  = 5
DROP_STOCK_PROXY    = True

WALL_RADIUS_EM      = 3
SIDE_THRESHOLD      = 0.6
DECAY_EM            = 2
MIN_FLUX_VERDICT    = 3
EM_MULTIPLIER       = 5

# Max pain scraping parameters
OPTIONCHARTS_EMAIL    = os.environ.get("OPTIONCHARTS_EMAIL", "")
OPTIONCHARTS_PASSWORD = os.environ.get("OPTIONCHARTS_PASSWORD", "")
BASE_URL              = "https://optioncharts.io"
LOGIN_PAGE_URL        = f"{BASE_URL}/users/sign_in"
MAX_PAIN_PAUSE        = 0.5


# Utility helpers for text parsing, date normalization, column stripping, and safe selection.
def log_filter(label, before, after):
    print(f"[filter] {label}: {before} -> {after}")


def parse_numeric(series):
    s = series.astype(str).str.replace(",", "", regex=False).str.replace("$", "", regex=False).str.strip()
    return pd.to_numeric(s, errors="coerce")


def normalize_date(series):
    return pd.to_datetime(series, errors="coerce").dt.strftime("%Y-%m-%d")


def strip_columns(df):
    df.columns = df.columns.str.strip()
    for col in df.columns:
        if pd.api.types.is_string_dtype(df[col]) or df[col].dtype == object:
            df[col] = df[col].astype(str).str.strip()
    return df


def select_cols(df, cols):
    return df.reindex(columns=cols)


def latest_file(basename):
    matches = sorted(glob.glob(os.path.join(DOWNLOADS_DIR, f"{basename}.csv")))
    if not matches:
        raise FileNotFoundError(f"No file matching '{basename}.csv' in {DOWNLOADS_DIR}")
    return matches[-1]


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
    if match:
        return match.group(1)
    return None


def get_max_pain_session():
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
                print("[login] Successfully logged in for max pain scraping.")
            else:
                print("[warning] Max pain login may have failed; continuing anyway.")
        except Exception as e:
            print(f"[warning] Could not log in for max pain scraping ({e}); continuing without login.")
    else:
        print("[warning] OPTIONCHARTS_EMAIL/PASSWORD not set; max pain scraping may fail if login is required.")

    # Grab a fresh CSRF token for subsequent AJAX calls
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


def fetch_max_pain(ticker, exp_date, session):
    if pd.isna(exp_date):
        return np.nan

    date_str = pd.to_datetime(exp_date).strftime("%Y-%m-%d")
    # Use the async endpoint that returns the multi expiry summary table with Max Pain
    url = f"{BASE_URL}/async/multi_expiry_summary_table?ticker={ticker}"

    try:
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        print(f"[warning] Failed to fetch {url} for max pain: {e}")
        return np.nan

    html = resp.text

    # Search for the expiration date link anywhere in the HTML,
    # then extract the enclosing <tr>...</tr>.  Handle both
    # literal colons (:w, :m) and URL-encoded versions (%3Aw, %3Am).
    date_patterns = [
        rf'expiration_dates={re.escape(date_str)}:[wm]',
        rf'expiration_dates={re.escape(date_str)}%3A[wm]',
    ]

    row_html = None
    for pattern in date_patterns:
        match = re.search(pattern, html, re.IGNORECASE)
        if match:
            pos = match.start()
            tr_start = html.rfind('<tr', 0, pos)
            tr_end = html.find('</tr>', pos)
            if tr_start != -1 and tr_end != -1:
                row_html = html[tr_start:tr_end + 5]
                break

    if not row_html:
        # Save debug HTML so the user can inspect what was returned
        debug_path = os.path.join(os.getcwd(), f"debug_max_pain_{ticker}.html")
        with open(debug_path, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"[warning] No expiration row found for {ticker} {date_str} (debug saved to {debug_path})")
        return np.nan

    # Extract all <td> contents from the matched row
    tds = re.findall(r'<td[^>]*>(.*?)</td>', row_html, re.DOTALL)

    if len(tds) < 10:
        print(f"[warning] Not enough columns in row for {ticker} {date_str} (found {len(tds)})")
        return np.nan

    # Max Pain is the 10th <td> (index 9)
    max_pain_html = tds[9]
    max_pain_text = re.sub(r'<[^>]+>', '', max_pain_html).strip()

    if not max_pain_text:
        return np.nan

    try:
        return float(max_pain_text.replace(',', '').replace('$', ''))
    except ValueError:
        print(f"[warning] Could not parse max pain '{max_pain_text}' for {ticker} {date_str}")
        return np.nan


# Module 0: Loads and cleans all CSV inputs from the downloads folder and market cap file.
def load_inputs():
    names = {
        "ticker":   "most_active_stock_options",
        "contract": "most_active_stock_options_contracts",
        "oi":       "highest_open_interest_stock_options_contracts",
        "high_iv":  "high_iv_rank_stocks",
        "low_iv":   "low_iv_rank_stocks",
        "unusual":  "unusual_options_activity_stock_contracts",
        "flow":     "options_flow_stock",
    }
    dfs = {k: strip_columns(pd.read_csv(latest_file(v))) for k, v in names.items()}
    if os.path.exists(MARKET_CAP_FILE):
        cap_df = strip_columns(pd.read_csv(MARKET_CAP_FILE))
    else:
        print(f"[warning] {MARKET_CAP_FILE} not found — capitalisation filter skipped.")
        cap_df = pd.DataFrame(columns=["ticker", "capitalisation"])
    return dfs["ticker"], dfs["contract"], dfs["oi"], dfs["high_iv"], dfs["low_iv"], dfs["unusual"], dfs["flow"], cap_df


# Module 1: Filters raw options flow by DTE and execution type, then assigns 1-indexed signal IDs.
def build_flow_base(flow_df):
    f = flow_df.copy()
    f["option_type"] = f["option_type"].astype(str).str.upper().str.strip()
    f["sentiment"]   = f["sentiment"].astype(str).str.lower().str.strip()
    f["flow_type"]   = f["type"].astype(str).str.upper().str.strip()

    f["is_sweep"] = f["flow_type"].str.contains("SWEEP", na=False)
    f["is_block"] = f["flow_type"].str.contains("BLOCK", na=False)
    f["total_value_num"] = parse_numeric(f["total_value"])

    before = len(f)
    f = f[f["dte"].isna() | (f["dte"] <= MAX_DTE)]
    log_filter("dte <= max_dte", before, len(f))

    if SWEEP_ONLY:
        before = len(f)
        f = f[f["is_sweep"]]
        log_filter("sweep_only", before, len(f))
    if BLOCK_ONLY:
        before = len(f)
        f = f[f["is_block"]]
        log_filter("block_only", before, len(f))

    f["signal_id"] = np.arange(1, len(f) + 1)
    return f.reset_index(drop=True)


# Module 2: Computes top call and put wall candidates per ticker based on open interest and spot proximity.
def build_walls(oi_df, ticker_df):
    oi = oi_df.copy()
    oi["option_type"] = oi["option_type"].astype(str).str.upper().str.strip()
    oi = oi.merge(ticker_df[["ticker", "underlying_price"]], on="ticker", how="inner")
    oi["strike_distance_pct"] = (oi["strike"] - oi["underlying_price"]).abs() / oi["underlying_price"] * 100

    before = len(oi)
    oi = oi[(oi["underlying_price"] > 0) & (oi["dte"] <= MAX_WALL_DTE) & (oi["strike_distance_pct"] <= WALL_RADIUS)]
    log_filter("wall radius + max_wall_dte", before, len(oi))

    top = oi.sort_values(["ticker", "option_type", "open_interest"], ascending=[True, True, False]).groupby(["ticker", "option_type"], as_index=False).head(1)

    call = top[top["option_type"] == "CALL"].rename(columns={
        "strike": "call_wall_strike", "open_interest": "call_wall_oi", "dte": "call_wall_dte", "expiration_date": "call_wall_exp"
    })[["ticker", "call_wall_strike", "call_wall_oi", "call_wall_dte", "call_wall_exp"]]

    put = top[top["option_type"] == "PUT"].rename(columns={
        "strike": "put_wall_strike", "open_interest": "put_wall_oi", "dte": "put_wall_dte", "expiration_date": "put_wall_exp"
    })[["ticker", "put_wall_strike", "put_wall_oi", "put_wall_dte", "put_wall_exp"]]

    return call.merge(put, on="ticker", how="outer")


# Module 3: Joins ticker metrics, market cap, volatility regimes, contract liquidity, and wall candidates.
def enrich_flow(flow_base, ticker_df, walls_df, cap_df, high_iv_df, low_iv_df, contract_df, unusual_df):
    t = ticker_df.rename(columns={"open_interest": "ticker_oi"})
    t_cols = ["ticker", "ticker_name", "ticker_type", "underlying_price", "implied_volatility_30d", "iv_rank", "options_volume", "ticker_oi", "volume_put_call_ratio", "open_interest_put_call_ratio"]
    t = t.reindex(columns=t_cols)

    hi = high_iv_df[["ticker"]].drop_duplicates().assign(high_iv_flag=True)
    lo = low_iv_df[["ticker"]].drop_duplicates().assign(low_iv_flag=True)

    c = contract_df.copy()
    c["option_type"] = c["option_type"].astype(str).str.upper().str.strip()
    c["strike_r"] = c["strike"].round(2)
    c["exp_date_norm"] = normalize_date(c["expiration_date"])
    c = c.rename(columns={"options_volume": "contract_volume", "open_interest": "contract_oi"})
    c["contract_vol_oi"] = np.where(c["contract_oi"] > 0, c["contract_volume"] / c["contract_oi"], np.nan)
    c = c[["ticker", "option_type", "strike_r", "exp_date_norm", "contract_volume", "contract_oi", "contract_vol_oi"]].drop_duplicates(["ticker", "option_type", "strike_r", "exp_date_norm"])

    u = unusual_df.copy()
    u["option_type"] = u["option_type"].astype(str).str.upper().str.strip()
    u["strike_r"] = u["strike"].round(2)
    u["exp_date_norm"] = normalize_date(u["expiration_date"])
    u = u.rename(columns={"options_volume": "unusual_volume", "open_interest": "unusual_oi"})
    u["unusual_vol_oi"] = np.where(u["unusual_oi"] > 0, u["unusual_volume"] / u["unusual_oi"], np.nan)
    u["unusual_flag"] = True
    u = u[["ticker", "option_type", "strike_r", "exp_date_norm", "unusual_flag", "unusual_vol_oi"]].drop_duplicates(["ticker", "option_type", "strike_r", "exp_date_norm"])

    f = flow_base.copy()
    f["strike_r"] = f["strike"].round(2)
    f["exp_date_norm"] = normalize_date(f["expiration_date"])
    f = f.merge(t, on="ticker", how="inner")

    before = len(f)
    f = f[(f["options_volume"] >= MIN_OPT_VOL) & (f["ticker_oi"] >= MIN_OI)]
    log_filter("ticker quality (opt_vol, ticker_oi)", before, len(f))

    if not cap_df.empty and cap_df["capitalisation"].notna().any():
        f = f.merge(cap_df[["ticker", "capitalisation"]], on="ticker", how="left")
        before = len(f)
        f = f[f["capitalisation"].notna() & (f["capitalisation"] >= MIN_CAP)]
        log_filter("capitalisation >= min_cap", before, len(f))
    else:
        f["capitalisation"] = np.nan

    f = f.merge(hi, on="ticker", how="left").merge(lo, on="ticker", how="left")
    f["high_iv_flag"] = f["high_iv_flag"].fillna(False).astype(bool)
    f["low_iv_flag"]  = f["low_iv_flag"].fillna(False).astype(bool)

    f = f.merge(walls_df, on="ticker", how="left")
    f = f.merge(c, on=["ticker", "option_type", "strike_r", "exp_date_norm"], how="left")
    f = f.merge(u, on=["ticker", "option_type", "strike_r", "exp_date_norm"], how="left")
    f["unusual_flag"] = f["unusual_flag"].fillna(False).astype(bool)

    return f


# Module 4: Computes time value, expected move, and selects the single most relevant wall per ticker.
def compute_indicators_and_select_wall(df):
    df = df.copy()

    is_call = df["option_type"] == "CALL"
    df["intrinsic_value"] = np.where(is_call, np.maximum(0, df["underlying_price"] - df["strike"]), np.maximum(0, df["strike"] - df["underlying_price"]))
    df["time_value"] = df["average_price"] - df["intrinsic_value"]
    df["time_value_pct"] = np.where(df["average_price"] > 0, df["time_value"] / df["average_price"] * 100, np.nan)
    df["is_stock_proxy"] = df["time_value_pct"].notna() & (df["time_value_pct"] < MIN_TIME_VALUE_PCT)

    iv_dec = df["implied_volatility_30d"] / 100
    df["expected_move_1d"] = np.where((df["underlying_price"] > 0) & (iv_dec > 0), df["underlying_price"] * iv_dec / np.sqrt(252), np.nan)

    df["_nd_call"] = np.nan
    df["_nd_put"]  = np.nan
    em_pos   = df["expected_move_1d"] > 0
    has_call = df["call_wall_strike"].notna()
    has_put  = df["put_wall_strike"].notna()

    df.loc[em_pos & has_call, "_nd_call"] = (df.loc[em_pos & has_call, "underlying_price"] - df.loc[em_pos & has_call, "call_wall_strike"]).abs() / df.loc[em_pos & has_call, "expected_move_1d"]
    df.loc[em_pos & has_put, "_nd_put"]   = (df.loc[em_pos & has_put, "underlying_price"] - df.loc[em_pos & has_put, "put_wall_strike"]).abs() / df.loc[em_pos & has_put, "expected_move_1d"]

    df["_score_call"] = np.nan
    df["_score_put"]  = np.nan
    c_mask = df["_nd_call"].notna() & (df["call_wall_dte"] > 0)
    p_mask = df["_nd_put"].notna() & (df["put_wall_dte"] > 0)

    df.loc[c_mask, "_score_call"] = df.loc[c_mask, "_nd_call"] * np.sqrt(df.loc[c_mask, "call_wall_dte"])
    df.loc[p_mask, "_score_put"]  = df.loc[p_mask, "_nd_put"] * np.sqrt(df.loc[p_mask, "put_wall_dte"])

    pick_call = df["_score_call"].notna() & (df["_score_put"].isna() | (df["_score_call"] <= df["_score_put"]))
    pick_put  = df["_score_put"].notna() & ~pick_call

    df["wall_type"]        = "AUCUN"
    df["wall_option_type"] = ""
    df["wall_strike"]      = np.nan
    df["wall_oi"]          = np.nan
    df["wall_dte"]         = np.nan
    df["wall_exp"]         = pd.NaT
    df["norm_dist_wall"]   = np.nan
    df["wall_score"]       = np.nan

    df.loc[pick_call, ["wall_type", "wall_option_type", "wall_strike", "wall_oi", "wall_dte", "wall_exp", "norm_dist_wall", "wall_score"]] = (
        df.loc[pick_call, ["call_wall_strike", "call_wall_oi", "call_wall_dte", "call_wall_exp", "_nd_call", "_score_call"]].assign(wall_type="CALL_WALL", wall_option_type="CALL")[["wall_type", "wall_option_type", "call_wall_strike", "call_wall_oi", "call_wall_dte", "call_wall_exp", "_nd_call", "_score_call"]].values
    )
    df.loc[pick_put, ["wall_type", "wall_option_type", "wall_strike", "wall_oi", "wall_dte", "wall_exp", "norm_dist_wall", "wall_score"]] = (
        df.loc[pick_put, ["put_wall_strike", "put_wall_oi", "put_wall_dte", "put_wall_exp", "_nd_put", "_score_put"]].assign(wall_type="PUT_WALL", wall_option_type="PUT")[["wall_type", "wall_option_type", "put_wall_strike", "put_wall_oi", "put_wall_dte", "put_wall_exp", "_nd_put", "_score_put"]].values
    )

    df["dist_wall_pct"] = np.where((df["underlying_price"] > 0) & df["wall_strike"].notna(), (df["wall_strike"] - df["underlying_price"]) / df["underlying_price"] * 100, np.nan)

    cond_pos = [df["wall_strike"].isna(), df["underlying_price"] < df["wall_strike"], df["underlying_price"] > df["wall_strike"]]
    df["wall_position"] = np.select(cond_pos, ["", "SPOT_SOUS", "SPOT_AU_DESSUS"], default="SPOT_AU_MUR")
    df["wall_franchi"] = (((df["wall_option_type"] == "CALL") & (df["underlying_price"] > df["wall_strike"])) | ((df["wall_option_type"] == "PUT") & (df["underlying_price"] < df["wall_strike"])))
    df["near_wall"] = df["norm_dist_wall"].notna() & (df["norm_dist_wall"] <= NEAR_EM_MULT)

    has_wall = df["wall_strike"].notna()
    at_wall_mask    = has_wall & (df["strike"].round(2) == df["wall_strike"].round(2))
    above_wall_mask = has_wall & ~at_wall_mask & (df["strike"] > df["wall_strike"])
    below_wall_mask = has_wall & ~at_wall_mask & (df["strike"] < df["wall_strike"])

    df["wall_context"] = np.select([~has_wall, at_wall_mask, above_wall_mask, below_wall_mask], ["SANS_MUR", "AU_MUR", "AU_DESSUS_MUR", "SOUS_MUR"], default="SANS_MUR")
    df["at_wall"]   = df["wall_context"] == "AU_MUR"
    df["same_type"] = df["option_type"] == df["wall_option_type"]

    df["iv_rank_flag"]  = df["iv_rank"] >= 50
    df["wall_strength"] = np.where((df["ticker_oi"] > 0) & df["wall_oi"].notna(), df["wall_oi"] / df["ticker_oi"], np.nan)

    if DROP_STOCK_PROXY:
        before = len(df)
        df = df[~df["is_stock_proxy"]]
        log_filter("drop_stock_proxy (time_value_pct < min)", before, len(df))

    drop_cols = ["_nd_call", "_nd_put", "_score_call", "_score_put", "call_wall_strike", "call_wall_oi", "call_wall_dte", "call_wall_exp", "put_wall_strike", "put_wall_oi", "put_wall_dte", "put_wall_exp", "strike_r", "exp_date_norm"]
    return df.drop(columns=[c for c in drop_cols if c in df.columns])


# Module 5bis.1: Evaluates execution side within the bid/ask spread and classifies flows into ATTAQUE or DEFENSE camps.
def derive_trade_side_and_camp(df):
    df = df.copy()

    spread = df["ask_at_execution"] - df["bid_at_execution"]
    df["position_ratio"] = np.where(spread > 0, (df["average_price"] - df["bid_at_execution"]) / spread, 0.5).clip(0, 1)
    df["trade_side"] = np.select([df["position_ratio"] >= SIDE_THRESHOLD, df["position_ratio"] <= (1 - SIDE_THRESHOLD)], ["ACHAT", "VENTE"], default="MILIEU")

    df["dist_flux_mur_em"] = np.where(df["wall_strike"].notna() & (df["expected_move_1d"] > 0), (df["strike"] - df["wall_strike"]).abs() / df["expected_move_1d"], np.nan)
    df["dans_rayon"] = df["dist_flux_mur_em"].notna() & (df["dist_flux_mur_em"] <= WALL_RADIUS_EM)
    df["poids_flux"] = np.where(df["dans_rayon"], np.exp(-df["dist_flux_mur_em"] / DECAY_EM), 0)

    df["camp"] = "HORS_JEU"
    in_range = df["dans_rayon"] & (df["trade_side"] != "MILIEU")

    is_cw = df["wall_type"] == "CALL_WALL"
    is_pw = df["wall_type"] == "PUT_WALL"

    df.loc[in_range & is_cw & (df["option_type"] == "CALL") & (df["trade_side"] == "ACHAT"), "camp"] = "ATTAQUE"
    df.loc[in_range & is_cw & (df["option_type"] == "CALL") & (df["trade_side"] == "VENTE"), "camp"] = "DEFENSE"
    df.loc[in_range & is_cw & (df["option_type"] == "PUT")  & (df["trade_side"] == "VENTE"), "camp"] = "ATTAQUE"
    df.loc[in_range & is_cw & (df["option_type"] == "PUT")  & (df["trade_side"] == "ACHAT"), "camp"] = "DEFENSE"

    df.loc[in_range & is_pw & (df["option_type"] == "PUT")  & (df["trade_side"] == "ACHAT"), "camp"] = "ATTAQUE"
    df.loc[in_range & is_pw & (df["option_type"] == "PUT")  & (df["trade_side"] == "VENTE"), "camp"] = "DEFENSE"
    df.loc[in_range & is_pw & (df["option_type"] == "CALL") & (df["trade_side"] == "VENTE"), "camp"] = "ATTAQUE"
    df.loc[in_range & is_pw & (df["option_type"] == "CALL") & (df["trade_side"] == "ACHAT"), "camp"] = "DEFENSE"

    df.loc[df["dans_rayon"] & (df["trade_side"] == "MILIEU"), "camp"] = "INDETERMINE"

    is_att = df["camp"] == "ATTAQUE"
    is_def = df["camp"] == "DEFENSE"

    df["val_attaque"] = np.where(is_att, df["total_value_num"] * df["poids_flux"], 0)
    df["val_defense"] = np.where(is_def, df["total_value_num"] * df["poids_flux"], 0)
    df["ctr_attaque"] = np.where(is_att, df["total_size"] * df["poids_flux"], 0)
    df["ctr_defense"] = np.where(is_def, df["total_size"] * df["poids_flux"], 0)

    df["at_wall_num"]     = df["at_wall"].astype(int)
    df["flow_au_mur_val"] = df["at_wall_num"] * df["total_value_num"]

    return df


# Module 5bis.2-3: Aggregates weighted flow metrics per ticker to compute ratios, verdict, conviction, and coherence.
def aggregate_verdict(flow_sided):
    f = flow_sided[flow_sided["wall_type"] != "AUCUN"].copy()

    agg = f.groupby("ticker", as_index=False).agg(
        ticker_name=("ticker_name", "first"), spot=("underlying_price", "first"),
        wall_type=("wall_type", "first"), wall_option_type=("wall_option_type", "first"),
        wall_strike=("wall_strike", "first"), wall_oi=("wall_oi", "first"), wall_dte=("wall_dte", "first"), wall_exp=("wall_exp", "first"),
        norm_dist_wall=("norm_dist_wall", "first"), wall_score=("wall_score", "first"), near_wall=("near_wall", "first"),
        expected_move_1d=("expected_move_1d", "first"), iv_rank=("iv_rank", "first"),
        n_flux_rayon=("dans_rayon", "sum"),
        n_attaque=("camp", lambda s: (s == "ATTAQUE").sum()),
        n_defense=("camp", lambda s: (s == "DEFENSE").sum()),
        n_indetermine=("camp", lambda s: (s == "INDETERMINE").sum()),
        flow_attaque=("val_attaque", "sum"), flow_defense=("val_defense", "sum"),
        size_attaque=("ctr_attaque", "sum"), size_defense=("ctr_defense", "sum"),
        n_au_mur=("at_wall_num", "sum"), flow_au_mur=("flow_au_mur_val", "sum"),
    )

    agg["ratio_ad"] = np.where(agg["flow_defense"] > 0, agg["flow_attaque"] / agg["flow_defense"], np.where(agg["flow_attaque"] > 0, 99, np.nan))
    agg["ratio_ad_size"] = np.where(agg["size_defense"] > 0, agg["size_attaque"] / agg["size_defense"], np.where(agg["size_attaque"] > 0, 99, np.nan))
    agg["flow_total_qualifie"] = agg["flow_attaque"] + agg["flow_defense"]
    agg["part_attaque"] = np.where(agg["flow_total_qualifie"] > 0, agg["flow_attaque"] / agg["flow_total_qualifie"] * 100, np.nan)
    agg["n_flux_qualifie"] = agg["n_attaque"] + agg["n_defense"]

    cond_v = [agg["n_flux_qualifie"] < MIN_FLUX_VERDICT, agg["ratio_ad"] >= 2.0, agg["ratio_ad"] >= 1.2, agg["ratio_ad"] >= 0.8, agg["ratio_ad"] >= 0.5, agg["ratio_ad"].notna()]
    choices_cw = ["Donnees insuffisantes", "Resistance menacee", "Resistance fragile", "Equilibre", "Resistance tenue", "Resistance solide"]
    choices_pw = ["Donnees insuffisantes", "Support menace", "Support fragile", "Equilibre", "Support tenu", "Support solide"]

    agg["verdict"] = np.where(agg["wall_type"] == "CALL_WALL", np.select(cond_v, choices_cw, default="Aucun flux qualifie"), np.select(cond_v, choices_pw, default="Aucun flux qualifie"))

    agg["score_conviction"] = 0
    agg.loc[agg["n_flux_qualifie"] >= 20, "score_conviction"] += 40
    agg.loc[(agg["n_flux_qualifie"] >= 10) & (agg["n_flux_qualifie"] < 20), "score_conviction"] += 30
    agg.loc[(agg["n_flux_qualifie"] >= 5) & (agg["n_flux_qualifie"] < 10), "score_conviction"] += 20
    agg.loc[agg["n_flux_qualifie"] < 5, "score_conviction"] += 10

    agg.loc[agg["flow_total_qualifie"] >= 20_000_000, "score_conviction"] += 30
    agg.loc[(agg["flow_total_qualifie"] >= 5_000_000) & (agg["flow_total_qualifie"] < 20_000_000), "score_conviction"] += 20
    agg.loc[(agg["flow_total_qualifie"] >= 1_000_000) & (agg["flow_total_qualifie"] < 5_000_000), "score_conviction"] += 10

    agg.loc[agg["near_wall"], "score_conviction"] += 20
    agg.loc[agg["n_au_mur"] > 0, "score_conviction"] += 10

    agg["conviction"] = np.select([agg["score_conviction"] >= 70, agg["score_conviction"] >= 45], ["FORTE", "MOYENNE"], default="FAIBLE")
    cond_coh = [agg["ratio_ad"].isna() | agg["ratio_ad_size"].isna(), ((agg["ratio_ad"] >= 1) & (agg["ratio_ad_size"] >= 1)) | ((agg["ratio_ad"] < 1) & (agg["ratio_ad_size"] < 1))]
    agg["coherence"] = np.select(cond_coh, ["ND", "CONFIRME"], default="DIVERGENT")

    return agg.sort_values(["score_conviction", "wall_score"], ascending=[False, True]).reset_index(drop=True)


# Module 5bis.4: Joins aggregate ticker verdict metrics back onto individual flow signals.
def build_flow_scored(flow_sided, wall_verdict):
    v = wall_verdict[["ticker", "verdict", "conviction", "coherence", "ratio_ad", "part_attaque", "n_flux_qualifie", "flow_attaque", "flow_defense"]].rename(
        columns={"flow_attaque": "tk_flow_attaque", "flow_defense": "tk_flow_defense"}
    )
    return flow_sided.merge(v, on="ticker", how="left")


def choose_output_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    candidate = f"{base}_new{ext}"
    counter = 2
    while os.path.exists(candidate):
        candidate = f"{base}_new{counter}{ext}"
        counter += 1
    return candidate


def apply_formatting(path, wall_verdict_cols, flow_scored_cols):
    wb = load_workbook(path)
    numeric_fields = set([
        "capitalisation", "norm_dist_wall", "wall_score", "expected_move_1d", "dist_wall_pct", "time_value_pct", "position_ratio", "dist_flux_mur_em",
        "poids_flux", "val_attaque", "val_defense", "ctr_attaque", "ctr_defense", "spot", "wall_strike", "wall_dte", "wall_oi", "ratio_ad", "ratio_ad_size",
        "part_attaque", "flow_attaque", "flow_defense", "flow_total_qualifie", "flow_au_mur", "size_attaque", "size_defense", "score_conviction",
        "n_flux_rayon", "n_attaque", "n_defense", "n_indetermine", "n_au_mur", "total_value_num", "total_size", "average_price", "intrinsic_value",
        "time_value", "implied_volatility_30d", "iv_rank", "underlying_price", "strike", "bid_at_execution", "ask_at_execution", "ticker_oi",
        "Strike", "DTE", "Dist EM", "N att", "N def", "Flux attaque", "Flux defense", "Ratio", "% att",
        "Underlying Price", "Max Pain",
    ])
    date_fields = {"wall_exp", "expiration_date"}

    for ws in wb.worksheets:
        if ws.max_row > 1:
            for row_idx in range(2, ws.max_row + 1):
                for col_idx in range(1, ws.max_column + 1):
                    cell = ws.cell(row=row_idx, column=col_idx)
                    if row_idx == 2:
                        header = ws.cell(row=1, column=col_idx).value
                        if header in date_fields:
                            cell.number_format = "yyyy-mm-dd"
                        elif header in numeric_fields:
                            cell.number_format = "#,##0.########"
                    cell.font = Font(name="Arial")
            for cell in ws[1]:
                cell.font = Font(name="Arial", bold=True)
            ws.freeze_panes = "B2"
        ws.auto_filter.ref = ws.dimensions
    wb.save(path)


# Module 5bis.5: Exports formatted verdict and scored flow tables to Excel and updates historical records.
def main():
    ticker_df, contract_df, oi_df, high_iv_df, low_iv_df, unusual_df, flow_df, cap_df = load_inputs()

    walls_df        = build_walls(oi_df, ticker_df)
    flow_base       = build_flow_base(flow_df)
    flow_enriched   = enrich_flow(flow_base, ticker_df, walls_df, cap_df, high_iv_df, low_iv_df, contract_df, unusual_df)
    flow_indicators = compute_indicators_and_select_wall(flow_enriched)
    flow_sided      = derive_trade_side_and_camp(flow_indicators)
    wall_verdict    = aggregate_verdict(flow_sided)
    flow_scored     = build_flow_scored(flow_sided, wall_verdict)

    # Fetch max pain for all tickers from optioncharts.io
    print("[info] Fetching max pain from optioncharts.io...")
    max_pain_session = get_max_pain_session()
    max_pain_values = []
    for idx, row in wall_verdict.iterrows():
        mp = fetch_max_pain(row["ticker"], row["wall_exp"], max_pain_session)
        max_pain_values.append(mp)
        time.sleep(MAX_PAIN_PAUSE)
    wall_verdict["max_pain"] = max_pain_values

    restitution_cols = ["ticker", "wall_type", "wall_strike", "wall_dte", "norm_dist_wall", "spot", "max_pain", "n_attaque", "n_defense", "flow_attaque", "flow_defense", "ratio_ad", "part_attaque", "verdict", "conviction", "coherence"]
    rename_map = {"wall_type": "Mur", "wall_strike": "Strike", "wall_dte": "DTE", "norm_dist_wall": "Dist EM", "spot": "Underlying Price", "max_pain": "Max Pain", "n_attaque": "N att", "n_defense": "N def", "flow_attaque": "Flux attaque", "flow_defense": "Flux defense", "ratio_ad": "Ratio", "part_attaque": "% att"}

    wall_verdict_filtered = wall_verdict[wall_verdict["verdict"] != "Donnees insuffisantes"].copy()
    wall_verdict_out = wall_verdict_filtered[restitution_cols].rename(columns=rename_map)

    # Format output presentation floats to 2 decimal places and prices with $ symbol
    wall_verdict_out["Strike"]            = wall_verdict_out["Strike"].apply(lambda x: f"{x:.2f}" if pd.notna(x) else "")
    wall_verdict_out["Dist EM"]           = wall_verdict_out["Dist EM"].apply(lambda x: f"{x:.2f}" if pd.notna(x) else "")
    wall_verdict_out["Underlying Price"]  = wall_verdict_out["Underlying Price"].apply(lambda x: f"{x:.2f}" if pd.notna(x) else "")
    wall_verdict_out["Max Pain"]          = wall_verdict_out["Max Pain"].apply(lambda x: f"{x:.2f}" if pd.notna(x) else "")
    wall_verdict_out["Ratio"]             = wall_verdict_out["Ratio"].apply(lambda x: f"{x:.2f}" if pd.notna(x) else "")
    wall_verdict_out["% att"]             = wall_verdict_out["% att"].apply(lambda x: f"{x:.2f}" if pd.notna(x) else "")
    wall_verdict_out["Flux attaque"]      = wall_verdict_out["Flux attaque"].apply(lambda x: f"${x:,.2f}" if pd.notna(x) else "")
    wall_verdict_out["Flux defense"]      = wall_verdict_out["Flux defense"].apply(lambda x: f"${x:,.2f}" if pd.notna(x) else "")

    flow_scored_cols = ["signal_id", "ticker", "ticker_name", "option_type", "strike", "expiration_date", "dte", "total_value_num", "total_size", "average_price", "bid_at_execution", "ask_at_execution", "trade_side", "position_ratio", "wall_type", "wall_option_type", "wall_strike", "wall_dte", "norm_dist_wall", "wall_score", "dist_flux_mur_em", "poids_flux", "camp", "val_attaque", "val_defense", "ctr_attaque", "ctr_defense", "verdict", "conviction", "coherence", "ratio_ad", "part_attaque", "n_flux_qualifie", "tk_flow_attaque", "tk_flow_defense"]
    flow_scored_out  = select_cols(flow_scored, flow_scored_cols)

    output_path = OUTPUT_XLSX
    if os.path.exists(output_path):
        try:
            os.remove(output_path)
        except PermissionError:
            output_path = choose_output_path(OUTPUT_XLSX)
            print(f"[warning] {OUTPUT_XLSX} is locked. Writing to {output_path} instead.")

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        wall_verdict_out.to_excel(writer, sheet_name="Wall_Verdict", index=False)
        flow_scored_out.to_excel(writer, sheet_name="Flow_Scored", index=False)

    apply_formatting(output_path, list(wall_verdict_out.columns), flow_scored_cols)
    print(f"[ok] Wrote {output_path}")

    history_cols = ["ticker", "ticker_name", "wall_type", "wall_option_type", "wall_strike", "wall_dte", "norm_dist_wall", "wall_score", "n_attaque", "n_defense", "flow_attaque", "flow_defense", "ratio_ad", "part_attaque", "verdict", "conviction", "coherence", "spot", "wall_oi", "near_wall", "expected_move_1d", "iv_rank", "n_flux_rayon", "n_indetermine", "size_attaque", "size_defense", "ratio_ad_size", "flow_total_qualifie", "flow_au_mur", "n_au_mur", "n_flux_qualifie", "score_conviction", "max_pain"]
    history_row = select_cols(wall_verdict, history_cols)
    history_row["signal_date"]   = date.today() - timedelta(days=1)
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
    print(f"[ok] Appended {len(history_row)} row(s) to {HISTORY_FILE}")

    return wall_verdict_out, flow_scored_out


if __name__ == "__main__":
    main()