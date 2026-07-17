import glob
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Font

# yfinance removed due to timeout issues.

# ==================== CONFIG ====================

DOWNLOADS_DIR     = "optioncharts_downloads"
MARKET_CAP_FILE   = "market_cap.csv"
OUTPUT_XLSX       = "wall_analysis_output.xlsx"
HISTORY_FILE      = "wall_history.csv"

EM_MULTIPLIER     = 5
MAX_WALL_DIST_PCT = 30
MIN_MARKET_CAP    = 10_000_000_000
MIN_OPTIONS_VOL   = 50_000
MIN_OPEN_INT      = 1_000_000
NEAR_WALL_EM      = 1.5
NEAR_WALL_DTE     = 21

# Ordered output columns matching SAS wall_validation_fin / wall_3em_all_exp_decision.
# Bug 2 fix: wall_flow_signal was computed but missing from this list — added back.
VALIDATION_COLS = [
    "ticker", "ticker_name", "capitalisation", "decision", "setup_side",
    "norm_distance_to_wall", "near_wall", "dte_weighted_distance_to_wall",
    "wall_option_type", "wall_strike", "wall_dte", "wall_expiration", "wall_oi",
    "underlying_price", "distance_to_wall_pct",
    "active_contract_flag", "unusual_contract_flag", "wall_flow_flag",
    "active_volume_oi_ratio", "unusual_volume_oi_ratio",
    "wall_flow_total_value", "wall_bullish_flow_value", "wall_bearish_flow_value",
    "wall_neutral_flow_value", "wall_flow_count", "wall_max_single_flow_value",
    "flow_ratio", "bullish_share", "bearish_share", "neutral_share", "net_flow_ratio",
    "wall_flow_signal",
    "implied_volatility_30d", "iv_rank", "expected_move_1d", "dte_weight",
    "ticker_type", "volume_put_call_ratio", "open_interest", "open_interest_put_call_ratio",
]

DECISION_COLS = VALIDATION_COLS + [
    "lower_bound", "upper_bound",
    "bullish_flow_wall", "bearish_flow_wall",
    "bullish_flow_above", "bearish_flow_above",
    "bullish_flow_below", "bearish_flow_below",
    "total_flow_3em",
    "unusual_wall_count", "max_vol_oi_wall",
    "unusual_calls_above_count", "max_vol_oi_calls_above",
    "unusual_puts_below_count", "max_vol_oi_puts_below",
    "attack_score", "defense_score", "attack_defense_ratio",
    "wall_status", "wall_signal", "signal_date",
]

# ==================================================


def log_filter(label, before, after, suffix=""):
    print(f"[filter] {label}: {before} -> {after}" + (f" {suffix}" if suffix else ""))


def parse_numeric(series):
    """Strip thousand-separator commas and coerce to float — matches SAS compress/input."""
    return pd.to_numeric(series.astype(str).str.replace(",", "", regex=False), errors="coerce")


def select_cols(df, cols):
    """Return df with exactly cols, filling any missing ones with NaN."""
    df = df.copy()
    for col in cols:
        if col not in df.columns:
            df[col] = np.nan
    return df[cols]


def latest_file(basename):
    matches = sorted(glob.glob(os.path.join(DOWNLOADS_DIR, f"{basename}.csv")))
    if not matches:
        raise FileNotFoundError(f"No file matching '{basename}.csv' in {DOWNLOADS_DIR}")
    return matches[-1]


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
    dfs = {k: pd.read_csv(latest_file(v)) for k, v in names.items()}

    if os.path.exists(MARKET_CAP_FILE):
        cap_df = pd.read_csv(MARKET_CAP_FILE)
    else:
        print(f"[warning] {MARKET_CAP_FILE} not found - market cap will be fetched from yfinance when needed.")
        cap_df = pd.DataFrame(columns=["ticker", "capitalisation"])

    return (dfs["ticker"], dfs["contract"], dfs["oi"],
            dfs["high_iv"], dfs["low_iv"], dfs["unusual"], dfs["flow"], cap_df)


def fetch_market_cap(tickers):
    # Removed due to timeout issues
    return pd.DataFrame(columns=["ticker", "capitalisation"])


def build_walls(ticker_df, oi_df):
    oi = oi_df.merge(ticker_df[["ticker", "underlying_price"]], on="ticker", how="left")
    oi["strike_distance_pct"] = (oi["strike"] - oi["underlying_price"]).abs() / oi["underlying_price"] * 100
    before = len(oi)
    oi = oi[oi["strike_distance_pct"] <= MAX_WALL_DIST_PCT]
    log_filter("strike_distance_pct <= 30%", before, len(oi))

    def top_per_ticker(opt_type):
        sub = oi[oi["option_type"].str.upper() == opt_type].sort_values(
            ["ticker", "open_interest"], ascending=[True, False]
        )
        log_filter(f"{opt_type} contracts selected for {opt_type.lower()} wall",
                   len(oi), len(sub), f"after {opt_type} type filter")
        return sub.groupby("ticker", as_index=False).head(1)

    call_wall = (
        top_per_ticker("CALL")
        [["ticker", "strike", "open_interest", "dte", "expiration_date", "strike_distance_pct"]]
        .rename(columns={
            "strike": "highest_call_oi_strike", "open_interest": "max_call_oi",
            "dte": "call_wall_dte", "expiration_date": "call_wall_expiration",
            "strike_distance_pct": "call_wall_distance_pct",
        })
    )
    put_wall = (
        top_per_ticker("PUT")
        [["ticker", "strike", "open_interest", "dte", "expiration_date"]]
        .rename(columns={
            "strike": "highest_put_oi_strike", "open_interest": "max_put_oi",
            "dte": "put_wall_dte", "expiration_date": "put_wall_expiration",
        })
    )
    return call_wall, put_wall


def build_structure_inputs(ticker_df, high_iv_df, low_iv_df, call_wall, put_wall, cap_df):
    base = ticker_df[[
        "ticker", "ticker_type", "ticker_name", "underlying_price",
        "implied_volatility_30d", "iv_rank", "options_volume",
        "volume_put_call_ratio", "open_interest", "open_interest_put_call_ratio",
    ]].copy()

    high_flag = high_iv_df[["ticker"]].drop_duplicates().assign(high_iv_rank_flag=1)
    low_flag  = low_iv_df[["ticker"]].drop_duplicates().assign(low_iv_rank_flag=1)

    df = (
        base
        .merge(high_flag, on="ticker", how="left")
        .merge(low_flag,  on="ticker", how="left")
        .merge(call_wall, on="ticker", how="left")
        .merge(put_wall,  on="ticker", how="left")
        .merge(cap_df[["ticker", "capitalisation"]], on="ticker", how="left")
    )
    df["high_iv_rank_flag"] = df["high_iv_rank_flag"].fillna(0)
    df["low_iv_rank_flag"]  = df["low_iv_rank_flag"].fillna(0)
    return df


def filter_pertinent(df):
    before = len(df)
    df = df[df["highest_call_oi_strike"].notna() | df["highest_put_oi_strike"].notna()].copy()
    log_filter("at least one wall candidate", before, len(df))

    before = len(df)
    df = df[(df["options_volume"] >= MIN_OPTIONS_VOL) & (df["open_interest"] >= MIN_OPEN_INT)]
    log_filter(f"options_volume >= {MIN_OPTIONS_VOL} and open_interest >= {MIN_OPEN_INT}", before, len(df))

    has_cap = df["capitalisation"].notna().any()

    if has_cap:
        before = len(df)
        df = df[df["capitalisation"].notna() & (df["capitalisation"] > MIN_MARKET_CAP)]
        log_filter(f"capitalisation > {MIN_MARKET_CAP}", before, len(df))
    else:
        print("[warning] No capitalisation data available — skipping capitalisation filter.")

    # Nullify call walls that are still > 30% away after the earlier broad filter.
    has_call = df["highest_call_oi_strike"].notna()
    call_dist = (df["highest_call_oi_strike"] - df["underlying_price"]).abs() / df["underlying_price"] * 100
    drop_call = has_call & (call_dist > MAX_WALL_DIST_PCT)
    log_filter("call wall distance <= 30%", int(has_call.sum()), int((has_call & ~drop_call).sum()))
    df.loc[drop_call, "highest_call_oi_strike"] = np.nan
    df["call_wall_distance_pct"] = np.where(has_call, call_dist, np.nan)

    # Nullify put walls that are still > 30% away.
    has_put = df["highest_put_oi_strike"].notna()
    put_dist = (df["highest_put_oi_strike"] - df["underlying_price"]).abs() / df["underlying_price"] * 100
    drop_put = has_put & (put_dist > MAX_WALL_DIST_PCT)
    log_filter("put wall distance <= 30%", int(has_put.sum()), int((has_put & ~drop_put).sum()))
    df.loc[drop_put, "highest_put_oi_strike"] = np.nan
    df["put_wall_distance_pct"] = np.where(has_put, put_dist, np.nan)

    before = len(df)
    df = df[df["highest_call_oi_strike"].notna() | df["highest_put_oi_strike"].notna()]
    log_filter("still has a valid wall after cleanup", before, len(df))
    return df


def to_long_walls(df):
    """Pivot one row per ticker into one row per wall (CALL and/or PUT)."""
    wall_specs = [
        ("CALL", "highest_call_oi_strike", "max_call_oi", "call_wall_dte", "call_wall_expiration"),
        ("PUT",  "highest_put_oi_strike",  "max_put_oi",  "put_wall_dte",  "put_wall_expiration"),
    ]
    parts = []
    for opt_type, strike_col, oi_col, dte_col, exp_col in wall_specs:
        sub = df[df[strike_col].notna()].copy()
        sub["wall_type"]        = f"{opt_type}_WALL"
        sub["wall_option_type"] = opt_type
        sub["wall_strike"]      = sub[strike_col]
        sub["wall_oi"]          = sub[oi_col]
        sub["wall_dte"]         = sub[dte_col]
        sub["wall_expiration"]  = sub[exp_col]
        parts.append(sub)
    return pd.concat(parts, ignore_index=True)


def validate_walls(walls, contract_df, unusual_df, flow_df):
    walls = walls.copy()
    walls["wall_strike_r"] = walls["wall_strike"].round(2)

    join_keys  = ["ticker", "wall_strike_r", "wall_option_type", "wall_expiration"]
    right_keys = ["ticker", "strike_r",      "option_type",      "expiration_date"]

    def prep(df):
        df = df.copy()
        df["strike_r"]    = df["strike"].round(2)
        df["option_type"] = df["option_type"].str.upper()
        return df

    # Active-contract and unusual-contract flags.
    # Bug 3 fix: deduplicate the right side by its join keys before merging to
    # prevent a many-to-many explosion (SAS uses GROUP BY which naturally avoids this).
    # Using .values on the result avoids any index-alignment mis-assignment.
    for src_df, flag_col, ratio_col in [
        (contract_df, "active_contract_flag",  "active_volume_oi_ratio"),
        (unusual_df,  "unusual_contract_flag", "unusual_volume_oi_ratio"),
    ]:
        src    = prep(src_df).drop_duplicates(subset=right_keys)
        merged = walls.merge(
            src[right_keys + ["volume_to_open_interest_ratio"]],
            left_on=join_keys, right_on=right_keys, how="left",
        )
        walls[flag_col]  = merged["volume_to_open_interest_ratio"].notna().astype(int).values
        walls[ratio_col] = merged["volume_to_open_interest_ratio"].values

    # Flow aggregation matched to each wall's exact (ticker, strike, type, expiration).
    # Bug 1 fix: parse total_value with comma stripping before summing.
    # The original used f["total_value"] directly; comma-formatted values (e.g. "1,234,567")
    # would silently produce NaN totals. analyze_3em_band already did this correctly.
    f = prep(flow_df)
    f["sentiment"] = f["sentiment"].str.lower()
    f["tv"]        = parse_numeric(f["total_value"])   # Bug 1 fix
    f["bul"]       = np.where(f["sentiment"] == "bullish", f["tv"], 0)
    f["ber"]       = np.where(f["sentiment"] == "bearish", f["tv"], 0)
    f["neu"]       = np.where(f["sentiment"] == "neutral",  f["tv"], 0)

    flow_agg = f.groupby(right_keys).agg(
        wall_flow_total_value    =("tv",  "sum"),
        wall_bullish_flow_value  =("bul", "sum"),
        wall_bearish_flow_value  =("ber", "sum"),
        wall_neutral_flow_value  =("neu", "sum"),
        wall_flow_count          =("tv",  "size"),
        wall_max_single_flow_value=("tv", "max"),
    ).reset_index()

    walls = walls.merge(flow_agg, left_on=join_keys, right_on=right_keys, how="left")
    flow_cols = [
        "wall_flow_total_value", "wall_bullish_flow_value", "wall_bearish_flow_value",
        "wall_neutral_flow_value", "wall_flow_count", "wall_max_single_flow_value",
    ]
    walls[flow_cols] = walls[flow_cols].fillna(0)
    walls["wall_flow_flag"] = (walls["wall_flow_count"] > 0).astype(int)

    tv  = walls["wall_flow_total_value"]
    bul = walls["wall_bullish_flow_value"]
    ber = walls["wall_bearish_flow_value"]
    walls["flow_ratio"]    = np.where(ber > 0, bul / ber, np.where(bul > 0, 999, np.nan))
    walls["bullish_share"] = np.where(tv > 0, bul / tv, np.nan)
    walls["bearish_share"] = np.where(tv > 0, ber / tv, np.nan)
    walls["neutral_share"] = np.where(tv > 0, walls["wall_neutral_flow_value"] / tv, np.nan)
    walls["net_flow_ratio"] = np.where(tv > 0, (bul - ber) / tv, np.nan)

    def _flow_signal(r):
        if r["wall_flow_total_value"] == 0: return "Aucun flow"
        n = r["net_flow_ratio"]
        if n >= 0.50:  return "Fortement bullish"
        if n >= 0.20:  return "Bullish"
        if n > -0.20:  return "Neutre"
        if n > -0.50:  return "Bearish"
        return "Fortement bearish"

    walls["wall_flow_signal"] = walls.apply(_flow_signal, axis=1)
    return walls


def add_distance_metrics(walls):
    walls = walls.copy()
    iv_dec = walls["implied_volatility_30d"] / 100
    walls["expected_move_1d"] = np.where(
        (walls["underlying_price"] > 0) & (iv_dec > 0),
        walls["underlying_price"] * iv_dec / np.sqrt(252),
        np.nan,
    )

    valid = (walls["underlying_price"] > 0) & (walls["wall_strike"] > 0)
    walls["distance_to_wall"]      = np.where(valid,
        (walls["underlying_price"] - walls["wall_strike"]) / walls["underlying_price"], np.nan)
    walls["distance_to_wall_pct"]  = walls["distance_to_wall"] * 100
    walls["abs_distance_to_wall"]  = np.where(valid,
        (walls["underlying_price"] - walls["wall_strike"]).abs(), np.nan)
    walls["norm_distance_to_wall"] = np.where(
        walls["expected_move_1d"] > 0,
        walls["abs_distance_to_wall"] / walls["expected_move_1d"],
        np.nan,
    )

    before = len(walls)
    walls["near_wall"] = (
        walls["norm_distance_to_wall"].notna()
        & (walls["norm_distance_to_wall"] <= NEAR_WALL_EM)
        & walls["wall_dte"].notna()
        & (walls["wall_dte"] < NEAR_WALL_DTE)
    ).astype(int)
    log_filter(
        f"near_wall: norm_distance_to_wall <= {NEAR_WALL_EM} and wall_dte < {NEAR_WALL_DTE}",
        before, int(walls["near_wall"].sum()),
    )
    return walls


def analyze_3em_band(near_walls, flow_df, unusual_df):
    w = near_walls.copy()
    w["lower_bound"] = w["wall_strike"] - EM_MULTIPLIER * w["expected_move_1d"]
    w["upper_bound"] = w["wall_strike"] + EM_MULTIPLIER * w["expected_move_1d"]

    key_cols = ["ticker", "wall_option_type", "wall_strike", "wall_expiration"]

    # --- Flow within the ±5 EM band ---
    f = flow_df.copy()
    f["option_type"] = f["option_type"].str.upper()
    f["sentiment"]   = f["sentiment"].str.lower()
    f["tv"]          = parse_numeric(f["total_value"])

    m = w.merge(f, on="ticker", suffixes=("", "_flow"))
    before = len(m)
    m = m[(m["strike"] >= m["lower_bound"]) & (m["strike"] <= m["upper_bound"])]
    log_filter("options_flow within ±5 EM band", before, len(m))

    at_wall = m["strike"] == m["wall_strike"]
    above   = m["strike"] >  m["wall_strike"]
    below   = m["strike"] <  m["wall_strike"]
    bullish = m["sentiment"] == "bullish"
    bearish = m["sentiment"] == "bearish"

    m["bullish_flow_wall"]  = np.where(at_wall & bullish, m["tv"], 0)
    m["bearish_flow_wall"]  = np.where(at_wall & bearish, m["tv"], 0)
    m["bullish_flow_above"] = np.where(above   & bullish, m["tv"], 0)
    m["bearish_flow_above"] = np.where(above   & bearish, m["tv"], 0)
    m["bullish_flow_below"] = np.where(below   & bullish, m["tv"], 0)
    m["bearish_flow_below"] = np.where(below   & bearish, m["tv"], 0)

    flow_agg = m.groupby(key_cols).agg(
        bullish_flow_wall  =("bullish_flow_wall",  "sum"),
        bearish_flow_wall  =("bearish_flow_wall",  "sum"),
        bullish_flow_above =("bullish_flow_above", "sum"),
        bearish_flow_above =("bearish_flow_above", "sum"),
        bullish_flow_below =("bullish_flow_below", "sum"),
        bearish_flow_below =("bearish_flow_below", "sum"),
        total_flow_3em     =("tv",                 "sum"),
    ).reset_index()

    # --- Unusual activity within the ±5 EM band ---
    u = unusual_df.copy()
    u["option_type"] = u["option_type"].str.upper()
    mu = w.merge(u, on="ticker", suffixes=("", "_u"))
    before = len(mu)
    mu = mu[(mu["strike"] >= mu["lower_bound"]) & (mu["strike"] <= mu["upper_bound"])]
    log_filter("unusual_activity within ±5 EM band", before, len(mu))

    at_wall_u   = mu["strike"] == mu["wall_strike"]
    calls_above = (mu["strike"] > mu["wall_strike"]) & (mu["option_type"] == "CALL")
    puts_below  = (mu["strike"] < mu["wall_strike"]) & (mu["option_type"] == "PUT")

    mu["ratio_at_wall"]     = np.where(at_wall_u,   mu["volume_to_open_interest_ratio"], np.nan)
    mu["ratio_calls_above"] = np.where(calls_above, mu["volume_to_open_interest_ratio"], np.nan)
    mu["ratio_puts_below"]  = np.where(puts_below,  mu["volume_to_open_interest_ratio"], np.nan)

    unusual_agg = mu.groupby(key_cols).agg(
        unusual_wall_count        =("ratio_at_wall",     lambda s: s.notna().sum()),
        max_vol_oi_wall           =("ratio_at_wall",     "max"),
        unusual_calls_above_count =("ratio_calls_above", lambda s: s.notna().sum()),
        max_vol_oi_calls_above    =("ratio_calls_above", "max"),
        unusual_puts_below_count  =("ratio_puts_below",  lambda s: s.notna().sum()),
        max_vol_oi_puts_below     =("ratio_puts_below",  "max"),
    ).reset_index()

    monitoring = w.merge(flow_agg, on=key_cols, how="left").merge(unusual_agg, on=key_cols, how="left")
    zero_cols = [
        "bullish_flow_wall", "bearish_flow_wall", "bullish_flow_above", "bearish_flow_above",
        "bullish_flow_below", "bearish_flow_below", "total_flow_3em",
        "unusual_wall_count", "unusual_calls_above_count", "unusual_puts_below_count",
    ]
    monitoring[zero_cols] = monitoring[zero_cols].fillna(0)
    return monitoring


def score_walls(df):
    df = df.copy()
    if df.empty:
        for col in ["attack_score", "defense_score", "attack_defense_ratio"]:
            df[col] = pd.Series(dtype="float64")
        for col in ["wall_status", "wall_signal"]:
            df[col] = pd.Series(dtype="object")
        return df

    call = df["wall_option_type"].eq("CALL")
    df["attack_score"]  = np.where(call,
        df["bullish_flow_wall"] + df["bullish_flow_above"] + df["unusual_calls_above_count"] * 100_000,
        df["bearish_flow_wall"] + df["bearish_flow_below"])
    df["defense_score"] = np.where(call,
        df["bearish_flow_wall"] + df["bearish_flow_below"] + df["unusual_puts_below_count"] * 100_000,
        df["bullish_flow_wall"] + df["bullish_flow_above"])

    atk, dfn = df["attack_score"], df["defense_score"]
    df["attack_defense_ratio"] = np.where(dfn > 0, atk / dfn, np.where(atk > 0, 999, np.nan))

    r        = df["attack_defense_ratio"]
    has_r    = pd.notna(r)
    call_status = np.select(
        [has_r & (r >= 2), has_r & (r >= 1), has_r & (r >= 0.5)],
        ["Call Wall attaqué", "Call Wall fragile", "Call Wall neutre"],
        default="Call Wall défendu",
    )
    put_status = np.select(
        [has_r & (r >= 2), has_r & (r >= 1), has_r & (r >= 0.5)],
        ["Put Wall attaqué", "Put Wall fragile", "Put Wall neutre"],
        default="Put Wall défendu",
    )
    df["wall_status"] = np.where(call, call_status, put_status)

    call_signal = np.where(atk > dfn, "Pression haussière",
                  np.where(dfn > atk, "Pression baissière", "Signal équilibré"))
    put_signal  = np.where(dfn > atk, "Pression haussière / rebond",
                  np.where(atk > dfn, "Pression baissière / cassure", "Signal équilibré"))
    df["wall_signal"] = np.where(call, call_signal, put_signal)
    return df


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


def apply_formatting(path):
    wb = load_workbook(path)
    date_fields    = {"wall_expiration", "signal_date"}
    numeric_fields = {
        "capitalisation", "norm_distance_to_wall", "dte_weighted_distance_to_wall",
        "wall_strike", "wall_dte", "wall_oi", "underlying_price", "distance_to_wall_pct",
        "active_contract_flag", "unusual_contract_flag", "wall_flow_flag",
        "active_volume_oi_ratio", "unusual_volume_oi_ratio",
        "wall_flow_total_value", "wall_bullish_flow_value", "wall_bearish_flow_value",
        "wall_neutral_flow_value", "wall_flow_count", "wall_max_single_flow_value",
        "flow_ratio", "bullish_share", "bearish_share", "neutral_share", "net_flow_ratio",
        "implied_volatility_30d", "iv_rank", "expected_move_1d", "dte_weight",
        "open_interest", "open_interest_put_call_ratio",
        "lower_bound", "upper_bound",
        "bullish_flow_wall", "bearish_flow_wall", "bullish_flow_above", "bearish_flow_above",
        "bullish_flow_below", "bearish_flow_below", "total_flow_3em",
        "unusual_wall_count", "max_vol_oi_wall",
        "unusual_calls_above_count", "max_vol_oi_calls_above",
        "unusual_puts_below_count", "max_vol_oi_puts_below",
        "attack_score", "defense_score", "attack_defense_ratio",
    }

    for ws in wb.worksheets:
        if ws.title == "Wall_3EM_Decision" and ws.max_row > 1:
            for row_idx in range(2, ws.max_row + 1):
                field = ws.cell(row=row_idx, column=1).value
                for col_idx in range(2, ws.max_column + 1):
                    cell = ws.cell(row=row_idx, column=col_idx)
                    if field in date_fields:
                        cell.number_format = "yyyy-mm-dd"
                    elif field in numeric_fields:
                        cell.number_format = "#,##0.########"
                    cell.font = Font(name="Arial")
            for cell in ws[1]:
                cell.font = Font(name="Arial", bold=True)
            ws.freeze_panes = "B2"
        else:
            for row in ws.iter_rows():
                for cell in row:
                    cell.font = Font(name="Arial", bold=(cell.row == 1))
            ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    wb.save(path)


def main():
    ticker_df, contract_df, oi_df, high_iv_df, low_iv_df, unusual_df, flow_df, cap_df = load_inputs()

    call_wall, put_wall = build_walls(ticker_df, oi_df)
    structure    = build_structure_inputs(ticker_df, high_iv_df, low_iv_df, call_wall, put_wall, cap_df)
    pertinent    = filter_pertinent(structure)
    walls_long   = to_long_walls(pertinent)
    walls_val    = validate_walls(walls_long, contract_df, unusual_df, flow_df)
    walls_final  = add_distance_metrics(walls_val).drop_duplicates()

    # Validation sheet: all walls, columns ordered as SAS wall_validation_fin.
    # select_cols fills placeholder columns (decision, setup_side, etc.) with NaN.
    validation_output = select_cols(walls_final, VALIDATION_COLS)

    # Decision sheet: near walls only, scored, transposed (fields as rows, tickers as cols).
    near_walls   = validation_output[validation_output["near_wall"] == 1].copy()
    monitoring   = analyze_3em_band(near_walls, flow_df, unusual_df)
    scored       = score_walls(monitoring)
    scored["signal_date"] = date.today() - timedelta(days=1)
    decision     = select_cols(scored, DECISION_COLS).drop_duplicates().sort_values("norm_distance_to_wall")
    decision_T   = (
        decision.set_index("ticker")[[c for c in DECISION_COLS if c != "ticker"]]
        .T.rename_axis("field").reset_index()
    )

    # Write output — fall back to an alternate name if the file is locked by Excel.
    output_path = OUTPUT_XLSX
    if os.path.exists(output_path):
        try:
            os.remove(output_path)
        except PermissionError:
            output_path = choose_output_path(OUTPUT_XLSX)
            print(f"[warning] {OUTPUT_XLSX} is locked by another process "
                  f"(close it in Excel). Writing to {output_path} instead.")

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        validation_output.to_excel(writer, sheet_name="Wall_Validation",    index=False)
        decision_T.to_excel(        writer, sheet_name="Wall_3EM_Decision", index=False)

    apply_formatting(output_path)
    print(f"[ok] Wrote {output_path}")

    # Append to history CSV (matches SAS proc append semantics).
    decision["date_inserted"] = date.today()
    if os.path.exists(HISTORY_FILE):
        history = pd.read_csv(HISTORY_FILE)
        if "date_inserted" not in history.columns:
            history["date_inserted"] = date.today()
        history = pd.concat([history, decision], ignore_index=True).drop_duplicates()
    else:
        history = decision
    history.to_csv(HISTORY_FILE, index=False)
    print(f"[ok] Appended {len(decision)} row(s) to {HISTORY_FILE}")


if __name__ == "__main__":
    main()