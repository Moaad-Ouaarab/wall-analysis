"""
macro_wall_analysis.py — SPY/QQQ Macro Options-Flow Dashboard
==============================================================
Architectural baseline: wall_analysis.py (synchronized with proq2.sql).

Key differences vs. wall_analysis.py
--------------------------------------
1. Fixed universe: SPY and QQQ only — no dynamic ticker scanning.
2. Duration bucketing: every flow/contract is assigned to exactly one of
   {short, mid, long} based on DTE via the shared helper assign_duration_bucket().
   Rows with DTE > 60 are excluded and counted (logged, not silently dropped).
3. Grouping key everywhere downstream: (ticker, duration_bucket), not ticker alone.
4. No MIN_OPT_VOL / MIN_OI quality gate — SPY/QQQ always clear any floor.
5. No market-cap filter — no market_cap.csv equivalent for ETF universe.
6. Conviction score uses relative/percentile thresholds computed from the run's
   own data instead of stock-scale hardcoded numbers (see score_conviction section).
7. All 6 ticker x bucket rows are shown in the final report regardless of verdict.
8. New macro composite / breadth layer (build_macro_composite).
9. Excel apply_formatting bug fixed: header->format mapping applied to every
   data row, not just row 2.
10. Verdict sheet keeps numeric columns numeric (no pre-conversion to strings).

CSV sources (optioncharts_etf_downloads/):
  ticker_df   : most_active_etf_options.csv
  oi_df       : highest_open_interest_etf_options_contracts.csv
  contract_df : most_active_etf_options_contracts.csv
  unusual_df  : unusual_options_activity_etf_contracts.csv
  flow_df     : options_flow_etf.csv
"""

import os
import sys
import glob
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Font

# ---------------------------------------------------------------------------
# Global parameters
# ---------------------------------------------------------------------------
DOWNLOADS_DIR   = "optioncharts_etf_downloads"
OUTPUT_XLSX     = "macro_wall_analysis_output.xlsx"
HISTORY_FILE    = "macro_wall_history.csv"

UNIVERSE        = ["SPY", "QQQ"]

# Bucket DTE boundaries (inclusive on both ends within each bucket).
BUCKET_SHORT_MAX = 5    # 0-5
BUCKET_MID_MAX   = 20   # 6-20
BUCKET_LONG_MAX  = 60   # 21-60
# DTE > 60 -> excluded (logged)

# Wall selection parameters
WALL_RADIUS     = 30    # % max spot <-> wall strike
NEAR_EM_MULT    = 1.5   # near_wall threshold in expected-move units

# Time-value filter
MIN_TIME_VALUE_PCT = 5
DROP_STOCK_PROXY   = True

# Camp / trade-side classification
WALL_RADIUS_EM  = 3     # radius around wall in EM units
SIDE_THRESHOLD  = 0.6   # ACHAT if position_ratio >= this; VENTE if <= 1 - this
DECAY_EM        = 2     # exponential decay constant (EM units)
MIN_FLUX_VERDICT = 3    # minimum qualifying flows to issue a verdict

# Conviction score: component weights (unchanged from proq2.sql logic)
CONV_NEAR_WALL  = 20
CONV_AT_WALL    = 10
CONV_MAX        = 100   # theoretical max (40 + 30 + 20 + 10)

# Conviction score thresholds
CONV_FORTE_MIN  = 70
CONV_MOYENNE_MIN = 45

# Sweep/block filter (False = all flow types)
SWEEP_ONLY      = False
BLOCK_ONLY      = False

MAX_DTE         = 60    # alias for clarity in build_flow_base

# Centralized bucket -> display label mapping.
# DECISION on DTE=0 (vigilance point 1): DTE=0 (same-day expiry, pin-risk)
# IS included in the short bucket. assign_duration_bucket() uses dte >= 0,
# so expiry-day flows are captured. This is intentional: same-day flows are
# the most time-sensitive signal in the short bucket and must not be silently
# discarded. Documented here and in assign_duration_bucket().
BUCKET_HORIZON_LABEL = {"short": "COURT", "mid": "MOYEN", "long": "LONG"}

# Full verdict -> direction mapping used by build_macro_composite.
# CALL_WALL verdicts: wall attacked = bullish pressure; wall defended = bearish.
# PUT_WALL  verdicts: wall attacked = bearish pressure; wall defended = bullish.
VERDICT_TO_DIRECTION = {
    "Resistance menacee":    "BULL",
    "Resistance fragile":    "BULL",
    "Resistance tenue":      "BEAR",
    "Resistance solide":     "BEAR",
    "Support menace":        "BEAR",
    "Support fragile":       "BEAR",
    "Support tenu":          "BULL",
    "Support solide":        "BULL",
    "Equilibre":             "NEUTRE",
    "Donnees insuffisantes": "NEUTRE",
    "Aucun flux qualifie":   "NEUTRE",
}


# ---------------------------------------------------------------------------
# Utility helpers  (reused / adapted from wall_analysis.py)
# ---------------------------------------------------------------------------

def log_filter(label, before, after):
    print(f"[filter] {label}: {before} -> {after}")


def parse_numeric(series):
    """Strip currency / comma formatting and coerce to float."""
    s = (
        series.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("$", "", regex=False)
        .str.strip()
    )
    return pd.to_numeric(s, errors="coerce")


def normalize_date(series):
    """Coerce any date-like string to 'YYYY-MM-DD' strings."""
    return pd.to_datetime(series, errors="coerce").dt.strftime("%Y-%m-%d")


def strip_columns(df):
    """Strip whitespace from column names and string cells."""
    df.columns = df.columns.str.strip()
    for col in df.columns:
        if pd.api.types.is_string_dtype(df[col]) or df[col].dtype == object:
            df[col] = df[col].astype(str).str.strip()
    return df


def select_cols(df, cols):
    """Return a DataFrame reindexed to exactly the specified columns."""
    return df.reindex(columns=cols)


def latest_file(basename):
    matches = sorted(glob.glob(os.path.join(DOWNLOADS_DIR, f"{basename}.csv")))
    if not matches:
        raise FileNotFoundError(
            f"No file matching '{basename}.csv' in {DOWNLOADS_DIR}"
        )
    return matches[-1]


# ---------------------------------------------------------------------------
# Duration bucket — THE single shared helper; call it everywhere DTE needs
# bucketing so boundaries can never drift out of sync between modules.
# ---------------------------------------------------------------------------

def assign_duration_bucket(dte_series):
    """
    Map a numeric DTE series to one of {short, mid, long, None}.

    Boundaries (inclusive):
        short : 0 - 5
        mid   : 6 - 20
        long  : 21 - 60
        None  : > 60  (caller must handle / log exclusion)

    Returns a Series of strings / None.
    """
    dte = pd.to_numeric(dte_series, errors="coerce")
    buckets = np.select(
        [
            dte.isna(),
            (dte >= 0) & (dte <= BUCKET_SHORT_MAX),
            (dte > BUCKET_SHORT_MAX) & (dte <= BUCKET_MID_MAX),
            (dte > BUCKET_MID_MAX)   & (dte <= BUCKET_LONG_MAX),
        ],
        [None, "short", "mid", "long"],
        default=None,   # > 60 or negative
    )
    return pd.Series(buckets, index=dte_series.index, dtype=object)


# ---------------------------------------------------------------------------
# Module 0 — Load inputs
# ---------------------------------------------------------------------------

def load_inputs():
    """
    Load CSV files from DOWNLOADS_DIR and return raw DataFrames.

    Mapping (ETF equivalents of wall_analysis.py's stock files):
        ticker_df   : most_active_etf_options.csv
        oi_df       : highest_open_interest_etf_options_contracts.csv
        contract_df : most_active_etf_options_contracts.csv
        unusual_df  : unusual_options_activity_etf_contracts.csv
        flow_df     : options_flow_etf.csv

    Files that exist but are intentionally unused here:
        high_iv_rank_etfs.csv / low_iv_rank_etfs.csv -- screener-membership
          flags that served as a universe gate in wall_analysis.py; a fixed
          2-ticker universe has no use for them.
        highest_open_interest_etf_options.csv -- ticker-level OI summary;
          the contract-level file (oi_df) has all the detail we need.
        highest_implied_volatility_etf_tickers.csv /
        highest_implied_volatility_etf_contracts.csv -- not referenced by
          wall_analysis.py and not needed here.
    """
    names = {
        "ticker":   "most_active_etf_options",
        "oi":       "highest_open_interest_etf_options_contracts",
        "contract": "most_active_etf_options_contracts",
        "unusual":  "unusual_options_activity_etf_contracts",
        "flow":     "options_flow_etf",
    }
    dfs = {k: strip_columns(pd.read_csv(latest_file(v))) for k, v in names.items()}
    return (
        dfs["ticker"],
        dfs["oi"],
        dfs["contract"],
        dfs["unusual"],
        dfs["flow"],
    )


# ---------------------------------------------------------------------------
# Module 1 — Flow base: filter universe, DTE window, execution type
# ---------------------------------------------------------------------------

def build_flow_base(flow_df):
    """
    Filter raw flow to the SPY/QQQ universe, assign DTE buckets, and
    exclude out-of-scope rows (DTE > 60).

    The flow table uses `underlying_price_at_execution` for the spot price
    at trade time; we rename it to `underlying_price` so downstream modules
    can share the same column name used in wall_analysis.py.

    1-indexed signal_id is assigned after all filtering.
    """
    f = flow_df.copy()

    # --- Universe filter (first step as specified) ---
    before = len(f)
    f = f[f["ticker"].isin(UNIVERSE)]
    log_filter("universe (SPY, QQQ)", before, len(f))

    # --- Normalise types ---
    f["option_type"] = f["option_type"].astype(str).str.upper().str.strip()
    f["sentiment"]   = f["sentiment"].astype(str).str.lower().str.strip()
    f["flow_type"]   = f["type"].astype(str).str.upper().str.strip()

    f["is_sweep"] = f["flow_type"].str.contains("SWEEP", na=False)
    f["is_block"] = f["flow_type"].str.contains("BLOCK", na=False)

    # Normalise spot price column name
    if "underlying_price_at_execution" in f.columns and "underlying_price" not in f.columns:
        f = f.rename(columns={"underlying_price_at_execution": "underlying_price"})

    f["underlying_price"] = parse_numeric(f["underlying_price"])
    f["total_value_num"]  = parse_numeric(f["total_value"])
    f["strike"]           = parse_numeric(f["strike"])
    f["dte"]              = parse_numeric(f["dte"])

    # --- Execution-type filters ---
    if SWEEP_ONLY:
        before = len(f)
        f = f[f["is_sweep"]]
        log_filter("sweep_only", before, len(f))
    if BLOCK_ONLY:
        before = len(f)
        f = f[f["is_block"]]
        log_filter("block_only", before, len(f))

    # --- DTE bucket assignment (shared helper) ---
    f["duration_bucket"] = assign_duration_bucket(f["dte"])

    # --- Exclude DTE > 60 and log count ---
    excluded_gt60 = f["duration_bucket"].isna().sum()
    if excluded_gt60 > 0:
        print(f"[info] Excluded {excluded_gt60} flow row(s) with DTE > {MAX_DTE} "
              f"(out-of-scope; not silently dropped).")
    before = len(f)
    f = f[f["duration_bucket"].notna()].copy()
    log_filter(f"dte <= {MAX_DTE} (assigned to bucket)", before, len(f))

    f["signal_id"] = np.arange(1, len(f) + 1)
    return f.reset_index(drop=True)


# ---------------------------------------------------------------------------
# Module 2 — Wall candidates: per-ticker, per-bucket
# ---------------------------------------------------------------------------

def build_walls(oi_df, ticker_df):
    """
    Build the highest-OI call and put wall candidates independently
    within each (ticker, duration_bucket) DTE window.

    The OI contract table is joined to the ticker-level table only for the
    underlying_price (needed to compute strike-distance).  The ticker-level
    snapshot has no per-bucket variant, so we join on ticker alone and let it
    broadcast across all bucket rows for that ticker.

    Returns a DataFrame with columns:
        ticker, duration_bucket,
        call_wall_strike, call_wall_oi, call_wall_dte, call_wall_exp,
        put_wall_strike,  put_wall_oi,  put_wall_dte,  put_wall_exp
    (missing for one side means no qualifying contract was found in that bucket)
    """
    oi = oi_df.copy()

    # Filter universe
    oi = oi[oi["ticker"].isin(UNIVERSE)].copy()

    oi["option_type"]   = oi["option_type"].astype(str).str.upper().str.strip()
    oi["strike"]        = parse_numeric(oi["strike"])
    oi["open_interest"] = parse_numeric(oi["open_interest"])
    oi["dte"]           = parse_numeric(oi["dte"])

    # Join underlying_price from ticker-level (broadcast; ticker only)
    spot = ticker_df[ticker_df["ticker"].isin(UNIVERSE)][["ticker", "underlying_price"]].copy()
    spot["underlying_price"] = parse_numeric(spot["underlying_price"])
    oi = oi.merge(spot, on="ticker", how="inner")

    oi["strike_distance_pct"] = (
        (oi["strike"] - oi["underlying_price"]).abs()
        / oi["underlying_price"] * 100
    )

    # Radius + DTE filter
    before = len(oi)
    oi = oi[
        (oi["underlying_price"] > 0)
        & (oi["dte"] <= BUCKET_LONG_MAX)           # = MAX_DTE = 60
        & (oi["strike_distance_pct"] <= WALL_RADIUS)
    ]
    log_filter("wall: radius + DTE <= 60", before, len(oi))

    # Assign duration bucket (same shared helper)
    oi["duration_bucket"] = assign_duration_bucket(oi["dte"])
    oi = oi[oi["duration_bucket"].notna()].copy()

    # Select highest-OI contract per (ticker, duration_bucket, option_type)
    top = (
        oi.sort_values(
            ["ticker", "duration_bucket", "option_type", "open_interest"],
            ascending=[True, True, True, False],
        )
        .groupby(["ticker", "duration_bucket", "option_type"], as_index=False)
        .head(1)
    )

    call = top[top["option_type"] == "CALL"].rename(columns={
        "strike": "call_wall_strike",
        "open_interest": "call_wall_oi",
        "dte": "call_wall_dte",
        "expiration_date": "call_wall_exp",
    })[["ticker", "duration_bucket",
        "call_wall_strike", "call_wall_oi", "call_wall_dte", "call_wall_exp"]]

    put = top[top["option_type"] == "PUT"].rename(columns={
        "strike": "put_wall_strike",
        "open_interest": "put_wall_oi",
        "dte": "put_wall_dte",
        "expiration_date": "put_wall_exp",
    })[["ticker", "duration_bucket",
        "put_wall_strike", "put_wall_oi", "put_wall_dte", "put_wall_exp"]]

    walls = call.merge(put, on=["ticker", "duration_bucket"], how="outer")
    return walls


# ---------------------------------------------------------------------------
# Module 3 — Enrichment: join ticker metrics, walls, contract liquidity,
#            unusual activity onto the flow base.
# ---------------------------------------------------------------------------

def enrich_flow(flow_base, ticker_df, walls_df, contract_df, unusual_df):
    """
    Join:
      - Ticker-level snapshot on `ticker` alone (no per-bucket variant;
        spot price, IV30, iv_rank, options_volume broadcast across buckets).
      - Walls on (ticker, duration_bucket) -- per-bucket walls.
      - Contract liquidity on (ticker, option_type, strike_r, exp_date_norm).
      - Unusual activity on (ticker, option_type, strike_r, exp_date_norm).

    No MIN_OPT_VOL / MIN_OI gate (SPY/QQQ always clear any reasonable floor).
    No market-cap filter (no cap CSV for ETF universe).
    No high_iv / low_iv flag join (screener membership; not meaningful for
    a fixed 2-ticker universe).
    """
    # --- Ticker snapshot ---
    t = ticker_df[ticker_df["ticker"].isin(UNIVERSE)].copy()
    t = t.rename(columns={"open_interest": "ticker_oi"})
    t["underlying_price"]       = parse_numeric(t["underlying_price"])
    t["implied_volatility_30d"] = parse_numeric(t["implied_volatility_30d"])
    t["iv_rank"]                = parse_numeric(t["iv_rank"])
    t["options_volume"]         = parse_numeric(t["options_volume"])
    t["ticker_oi"]              = parse_numeric(t["ticker_oi"])
    t_cols = [
        "ticker", "ticker_name", "ticker_type",
        "underlying_price", "implied_volatility_30d", "iv_rank",
        "options_volume", "ticker_oi",
        "volume_put_call_ratio", "open_interest_put_call_ratio",
    ]
    t = t.reindex(columns=t_cols)

    # --- Contract liquidity lookup ---
    c = contract_df[contract_df["ticker"].isin(UNIVERSE)].copy()
    c["option_type"]   = c["option_type"].astype(str).str.upper().str.strip()
    c["strike"]        = parse_numeric(c["strike"])
    c["strike_r"]      = c["strike"].round(2)
    c["exp_date_norm"] = normalize_date(c["expiration_date"])
    c = c.rename(columns={
        "options_volume": "contract_volume",
        "open_interest":  "contract_oi",
    })
    c["contract_volume"] = parse_numeric(c["contract_volume"])
    c["contract_oi"]     = parse_numeric(c["contract_oi"])
    c["contract_vol_oi"] = np.where(
        c["contract_oi"] > 0,
        c["contract_volume"] / c["contract_oi"],
        np.nan,
    )
    c = c[["ticker", "option_type", "strike_r", "exp_date_norm",
           "contract_volume", "contract_oi", "contract_vol_oi"]].drop_duplicates(
        ["ticker", "option_type", "strike_r", "exp_date_norm"]
    )

    # --- Unusual activity lookup ---
    u = unusual_df[unusual_df["ticker"].isin(UNIVERSE)].copy()
    u["option_type"]   = u["option_type"].astype(str).str.upper().str.strip()
    u["strike"]        = parse_numeric(u["strike"])
    u["strike_r"]      = u["strike"].round(2)
    u["exp_date_norm"] = normalize_date(u["expiration_date"])
    u = u.rename(columns={
        "options_volume": "unusual_volume",
        "open_interest":  "unusual_oi",
    })
    u["unusual_volume"]  = parse_numeric(u["unusual_volume"])
    u["unusual_oi"]      = parse_numeric(u["unusual_oi"])
    u["unusual_vol_oi"]  = np.where(
        u["unusual_oi"] > 0,
        u["unusual_volume"] / u["unusual_oi"],
        np.nan,
    )
    u["unusual_flag"] = True
    u = u[["ticker", "option_type", "strike_r", "exp_date_norm",
           "unusual_flag", "unusual_vol_oi"]].drop_duplicates(
        ["ticker", "option_type", "strike_r", "exp_date_norm"]
    )

    # --- Build join keys on flow ---
    f = flow_base.copy()
    f["strike_r"]      = f["strike"].round(2)
    f["exp_date_norm"] = normalize_date(f["expiration_date"])

    # Join ticker snapshot (ticker only -- broadcasts across buckets).
    # The flow table already has underlying_price (from at-execution price).
    # We keep both: underlying_price from ticker snapshot (for EM / wall distance)
    # and the at-execution price is retained as underlying_price_execution.
    f = f.merge(t, on="ticker", how="inner", suffixes=("_exec", ""))
    if "underlying_price_exec" in f.columns:
        f = f.rename(columns={"underlying_price_exec": "underlying_price_execution"})

    # Join per-bucket walls
    f = f.merge(walls_df, on=["ticker", "duration_bucket"], how="left")

    # Join contract liquidity
    f = f.merge(
        c, on=["ticker", "option_type", "strike_r", "exp_date_norm"], how="left"
    )

    # Join unusual activity
    f = f.merge(
        u, on=["ticker", "option_type", "strike_r", "exp_date_norm"], how="left"
    )
    f["unusual_flag"] = f["unusual_flag"].fillna(False).astype(bool)

    return f


# ---------------------------------------------------------------------------
# Module 4 — Indicators and wall selection (per flow row)
# ---------------------------------------------------------------------------

def compute_indicators_and_select_wall(df):
    """
    Compute time-value, expected move, and select the most relevant
    (call or put) wall per flow row using the same scoring rule as
    wall_analysis.py: score = norm_dist_wall * sqrt(wall_dte); lower is better.

    Expected Move stays the 1-day EM baseline from IV30 (ticker-level).
    It is NOT rescaled to each bucket's horizon; the sqrt(wall_dte) term in
    the wall relevance score already accounts for time horizon.

    All per-row context flags (wall_position, wall_context, near_wall, etc.)
    are identical in formula to wall_analysis.py.
    """
    df = df.copy()

    is_call = df["option_type"] == "CALL"
    df["intrinsic_value"] = np.where(
        is_call,
        np.maximum(0, df["underlying_price"] - df["strike"]),
        np.maximum(0, df["strike"] - df["underlying_price"]),
    )
    avg_price = parse_numeric(df["average_price"])
    df["average_price"]  = avg_price
    df["time_value"]     = avg_price - df["intrinsic_value"]
    df["time_value_pct"] = np.where(
        avg_price > 0,
        df["time_value"] / avg_price * 100,
        np.nan,
    )
    df["is_stock_proxy"] = df["time_value_pct"].notna() & (df["time_value_pct"] < MIN_TIME_VALUE_PCT)

    iv_dec = df["implied_volatility_30d"] / 100
    df["expected_move_1d"] = np.where(
        (df["underlying_price"] > 0) & (iv_dec > 0),
        df["underlying_price"] * iv_dec / np.sqrt(252),
        np.nan,
    )

    # Intermediate distances to each wall
    df["_nd_call"] = np.nan
    df["_nd_put"]  = np.nan
    em_pos    = df["expected_move_1d"] > 0
    has_call  = df["call_wall_strike"].notna()
    has_put   = df["put_wall_strike"].notna()

    df.loc[em_pos & has_call, "_nd_call"] = (
        (df.loc[em_pos & has_call, "underlying_price"]
         - df.loc[em_pos & has_call, "call_wall_strike"]).abs()
        / df.loc[em_pos & has_call, "expected_move_1d"]
    )
    df.loc[em_pos & has_put, "_nd_put"] = (
        (df.loc[em_pos & has_put, "underlying_price"]
         - df.loc[em_pos & has_put, "put_wall_strike"]).abs()
        / df.loc[em_pos & has_put, "expected_move_1d"]
    )

    df["_score_call"] = np.nan
    df["_score_put"]  = np.nan
    c_mask = df["_nd_call"].notna() & (df["call_wall_dte"] > 0)
    p_mask = df["_nd_put"].notna()  & (df["put_wall_dte"]  > 0)

    df.loc[c_mask, "_score_call"] = (
        df.loc[c_mask, "_nd_call"] * np.sqrt(df.loc[c_mask, "call_wall_dte"])
    )
    df.loc[p_mask, "_score_put"] = (
        df.loc[p_mask, "_nd_put"]  * np.sqrt(df.loc[p_mask, "put_wall_dte"])
    )

    pick_call = df["_score_call"].notna() & (
        df["_score_put"].isna() | (df["_score_call"] <= df["_score_put"])
    )
    pick_put = df["_score_put"].notna() & ~pick_call

    # Initialise wall columns
    df["wall_type"]        = "AUCUN"
    df["wall_option_type"] = ""
    df["wall_strike"]      = np.nan
    df["wall_oi"]          = np.nan
    df["wall_dte"]         = np.nan
    df["wall_exp"]         = pd.NaT
    df["norm_dist_wall"]   = np.nan
    df["wall_score"]       = np.nan

    if pick_call.any():
        df.loc[pick_call, "wall_type"]        = "CALL_WALL"
        df.loc[pick_call, "wall_option_type"] = "CALL"
        df.loc[pick_call, "wall_strike"]      = df.loc[pick_call, "call_wall_strike"]
        df.loc[pick_call, "wall_oi"]          = df.loc[pick_call, "call_wall_oi"]
        df.loc[pick_call, "wall_dte"]         = df.loc[pick_call, "call_wall_dte"]
        df.loc[pick_call, "wall_exp"]         = df.loc[pick_call, "call_wall_exp"]
        df.loc[pick_call, "norm_dist_wall"]   = df.loc[pick_call, "_nd_call"]
        df.loc[pick_call, "wall_score"]       = df.loc[pick_call, "_score_call"]

    if pick_put.any():
        df.loc[pick_put, "wall_type"]        = "PUT_WALL"
        df.loc[pick_put, "wall_option_type"] = "PUT"
        df.loc[pick_put, "wall_strike"]      = df.loc[pick_put, "put_wall_strike"]
        df.loc[pick_put, "wall_oi"]          = df.loc[pick_put, "put_wall_oi"]
        df.loc[pick_put, "wall_dte"]         = df.loc[pick_put, "put_wall_dte"]
        df.loc[pick_put, "wall_exp"]         = df.loc[pick_put, "put_wall_exp"]
        df.loc[pick_put, "norm_dist_wall"]   = df.loc[pick_put, "_nd_put"]
        df.loc[pick_put, "wall_score"]       = df.loc[pick_put, "_score_put"]

    df["dist_wall_pct"] = np.where(
        (df["underlying_price"] > 0) & df["wall_strike"].notna(),
        (df["wall_strike"] - df["underlying_price"]) / df["underlying_price"] * 100,
        np.nan,
    )

    cond_pos = [
        df["wall_strike"].isna(),
        df["underlying_price"] < df["wall_strike"],
        df["underlying_price"] > df["wall_strike"],
    ]
    df["wall_position"] = np.select(
        cond_pos, ["", "SPOT_SOUS", "SPOT_AU_DESSUS"], default="SPOT_AU_MUR"
    )
    df["wall_franchi"] = (
        ((df["wall_option_type"] == "CALL") & (df["underlying_price"] > df["wall_strike"]))
        | ((df["wall_option_type"] == "PUT") & (df["underlying_price"] < df["wall_strike"]))
    )
    df["near_wall"] = df["norm_dist_wall"].notna() & (df["norm_dist_wall"] <= NEAR_EM_MULT)

    has_wall      = df["wall_strike"].notna()
    at_wall_mask  = has_wall & (df["strike"].round(2) == df["wall_strike"].round(2))
    above_wall    = has_wall & ~at_wall_mask & (df["strike"] > df["wall_strike"])
    below_wall    = has_wall & ~at_wall_mask & (df["strike"] < df["wall_strike"])

    df["wall_context"] = np.select(
        [~has_wall, at_wall_mask, above_wall, below_wall],
        ["SANS_MUR", "AU_MUR", "AU_DESSUS_MUR", "SOUS_MUR"],
        default="SANS_MUR",
    )
    df["at_wall"]   = df["wall_context"] == "AU_MUR"
    df["same_type"] = df["option_type"] == df["wall_option_type"]

    df["iv_rank_flag"]  = df["iv_rank"] >= 50
    df["wall_strength"] = np.where(
        (df["ticker_oi"] > 0) & df["wall_oi"].notna(),
        df["wall_oi"] / df["ticker_oi"],
        np.nan,
    )

    if DROP_STOCK_PROXY:
        before = len(df)
        df = df[~df["is_stock_proxy"]]
        log_filter("drop_stock_proxy (time_value_pct < min)", before, len(df))

    drop_cols = [
        "_nd_call", "_nd_put", "_score_call", "_score_put",
        "call_wall_strike", "call_wall_oi", "call_wall_dte", "call_wall_exp",
        "put_wall_strike",  "put_wall_oi",  "put_wall_dte",  "put_wall_exp",
        "strike_r", "exp_date_norm",
    ]
    return df.drop(columns=[c for c in drop_cols if c in df.columns])


# ---------------------------------------------------------------------------
# Module 5bis.1 — Trade side and camp classification
# ---------------------------------------------------------------------------

def derive_trade_side_and_camp(df):
    """
    Identical logic to wall_analysis.py 5bis.1.
    Each flow is compared against ITS OWN BUCKET's selected wall
    (guaranteed because wall selection in Module 4 used per-bucket walls).

    CALL_WALL (resistance above spot):
        ATTAQUE: call bought  OR put sold  (pressure to break through)
        DEFENSE: call sold    OR put bought (pressure to hold)

    PUT_WALL (support below spot):
        ATTAQUE: put bought   OR call sold  (pressure to break through)
        DEFENSE: put sold     OR call bought (pressure to hold)
    """
    df = df.copy()

    df["average_price"]    = parse_numeric(df["average_price"])
    df["bid_at_execution"] = parse_numeric(df["bid_at_execution"])
    df["ask_at_execution"] = parse_numeric(df["ask_at_execution"])
    df["total_size"]       = parse_numeric(df["total_size"])

    spread = df["ask_at_execution"] - df["bid_at_execution"]
    df["position_ratio"] = np.where(
        spread > 0,
        (df["average_price"] - df["bid_at_execution"]) / spread,
        0.5,
    ).clip(0, 1)

    df["trade_side"] = np.select(
        [
            df["position_ratio"] >= SIDE_THRESHOLD,
            df["position_ratio"] <= (1 - SIDE_THRESHOLD),
        ],
        ["ACHAT", "VENTE"],
        default="MILIEU",
    )

    df["dist_flux_mur_em"] = np.where(
        df["wall_strike"].notna() & (df["expected_move_1d"] > 0),
        (df["strike"] - df["wall_strike"]).abs() / df["expected_move_1d"],
        np.nan,
    )
    df["dans_rayon"] = df["dist_flux_mur_em"].notna() & (
        df["dist_flux_mur_em"] <= WALL_RADIUS_EM
    )
    df["poids_flux"] = np.where(
        df["dans_rayon"],
        np.exp(-df["dist_flux_mur_em"] / DECAY_EM),
        0,
    )

    df["camp"] = "HORS_JEU"
    in_range = df["dans_rayon"] & (df["trade_side"] != "MILIEU")
    is_cw    = df["wall_type"] == "CALL_WALL"
    is_pw    = df["wall_type"] == "PUT_WALL"

    # CALL_WALL camps
    df.loc[in_range & is_cw & (df["option_type"] == "CALL") & (df["trade_side"] == "ACHAT"), "camp"] = "ATTAQUE"
    df.loc[in_range & is_cw & (df["option_type"] == "CALL") & (df["trade_side"] == "VENTE"), "camp"] = "DEFENSE"
    df.loc[in_range & is_cw & (df["option_type"] == "PUT")  & (df["trade_side"] == "VENTE"), "camp"] = "ATTAQUE"
    df.loc[in_range & is_cw & (df["option_type"] == "PUT")  & (df["trade_side"] == "ACHAT"), "camp"] = "DEFENSE"

    # PUT_WALL camps
    df.loc[in_range & is_pw & (df["option_type"] == "PUT")  & (df["trade_side"] == "ACHAT"), "camp"] = "ATTAQUE"
    df.loc[in_range & is_pw & (df["option_type"] == "PUT")  & (df["trade_side"] == "VENTE"), "camp"] = "DEFENSE"
    df.loc[in_range & is_pw & (df["option_type"] == "CALL") & (df["trade_side"] == "VENTE"), "camp"] = "ATTAQUE"
    df.loc[in_range & is_pw & (df["option_type"] == "CALL") & (df["trade_side"] == "ACHAT"), "camp"] = "DEFENSE"

    df.loc[df["dans_rayon"] & (df["trade_side"] == "MILIEU"), "camp"] = "INDETERMINE"

    is_att = df["camp"] == "ATTAQUE"
    is_def = df["camp"] == "DEFENSE"

    df["val_attaque"]    = np.where(is_att, df["total_value_num"] * df["poids_flux"], 0)
    df["val_defense"]    = np.where(is_def, df["total_value_num"] * df["poids_flux"], 0)
    df["ctr_attaque"]    = np.where(is_att, df["total_size"] * df["poids_flux"], 0)
    df["ctr_defense"]    = np.where(is_def, df["total_size"] * df["poids_flux"], 0)

    df["at_wall_num"]     = df["at_wall"].astype(int)
    df["flow_au_mur_val"] = df["at_wall_num"] * df["total_value_num"]

    return df


# ---------------------------------------------------------------------------
# Module 5bis.2-3 — Aggregate verdict per (ticker, duration_bucket)
# ---------------------------------------------------------------------------

# Conviction numeric mapping (for weighted-average conviction score)
_CONV_SCORE = {"FORTE": 3.0, "MOYENNE": 2.0, "FAIBLE": 1.0}

# Output column order for macro_aggregated.csv
MACRO_AGG_COLS = [
    "ticker", "duration_bucket", "horizon_label",
    "dte_min", "dte_max", "n_flux",
    "verdict_agrege", "pct_dominant",
    "conviction_agregee", "conviction_score",
    "ratio_ad_agrege",
    "val_attaque_musd", "val_defense_musd",
    "call_value_musd", "put_value_musd", "put_call_ratio",
    "camp_dominant",
    "wall_1_type", "wall_1_strike", "wall_1_score", "wall_1_dte",
    "wall_2_type", "wall_2_strike", "wall_2_score", "wall_2_dte",
    "wall_3_type", "wall_3_strike", "wall_3_score", "wall_3_dte",
    "pct_donnees_insuffisantes",
]


def aggregate_verdict(flow_sided):
    """
    Aggregate weighted flow metrics per (ticker, duration_bucket) and produce
    both the old-style verdict columns (backward compat for build_flow_scored)
    and the new macro_aggregated schema (exported as macro_aggregated.csv).

    Always returns exactly 6 rows (SPY x {short,mid,long}, QQQ x {short,mid,long}).
    Empty or data-thin buckets return 'Donnees insuffisantes' / NEUTRE gracefully.

    Vigilance points addressed
    --------------------------
    1. DTE=0 in short bucket: INCLUDED (dte >= 0 in assign_duration_bucket).
       DTE=0 = same-day expiry = peak pin-risk signal; exclusion would be wrong.
    2. Mid bucket 15-20 DTE: no upstream filter truncates this range. If the
       observed max DTE in mid is < 15, it is a data artefact (no large flows
       at 15-20 DTE that session), not a code bug.
    3. Division by zero: ratio_ad_agrege returns None (not inf/NaN) when the
       weighted defense sum is zero for a group.
    4. Wall deduplication: deduplicated on (wall_type, wall_strike) before
       selecting top-3. Without this, the same wall level repeats for every
       flow row.
    5. Horizon label: derived exclusively from BUCKET_HORIZON_LABEL constant.
    """
    CONV_SCORE_MAP = _CONV_SCORE

    def _row_direction(camp, wt):
        """Direction of a single flow row from its camp and wall_type."""
        if camp == "ATTAQUE":
            if wt == "CALL_WALL": return "BULL"   # attacking resistance = bullish
            if wt == "PUT_WALL":  return "BEAR"   # attacking support = bearish
        elif camp == "DEFENSE":
            if wt == "CALL_WALL": return "BEAR"   # defending resistance = bearish
            if wt == "PUT_WALL":  return "BULL"   # defending support = bullish
        return "NEUTRE"

    f = flow_sided.copy()
    f["_direction"] = [
        _row_direction(c, w)
        for c, w in zip(f["camp"], f["wall_type"])
    ]

    # Ensure all 6 combinations are represented in the output.
    all_combos = pd.MultiIndex.from_product(
        [UNIVERSE, ["short", "mid", "long"]],
        names=["ticker", "duration_bucket"],
    ).to_frame(index=False)

    rows = []
    for _, combo_row in all_combos.iterrows():
        tkr = combo_row["ticker"]
        bkt = combo_row["duration_bucket"]
        grp = f[(f["ticker"] == tkr) & (f["duration_bucket"] == bkt)].copy()

        row = {
            "ticker":         tkr,
            "duration_bucket": bkt,
            "horizon_label":  BUCKET_HORIZON_LABEL.get(bkt, bkt.upper()),
        }

        # ----------------------------------------------------------------
        # Empty group: no flow data for this (ticker, bucket)
        # ----------------------------------------------------------------
        if grp.empty:
            row.update({
                # New macro columns
                "dte_min": None, "dte_max": None, "n_flux": 0,
                "verdict_agrege": "NEUTRE", "pct_dominant": None,
                "conviction_agregee": "FAIBLE", "conviction_score": 1.0,
                "ratio_ad_agrege": None,
                "val_attaque_musd": 0.0, "val_defense_musd": 0.0,
                "call_value_musd": 0.0, "put_value_musd": 0.0,
                "put_call_ratio": None, "camp_dominant": "INDETERMINE",
                "wall_1_type": None, "wall_1_strike": None,
                "wall_1_score": None, "wall_1_dte": None,
                "wall_2_type": None, "wall_2_strike": None,
                "wall_2_score": None, "wall_2_dte": None,
                "wall_3_type": None, "wall_3_strike": None,
                "wall_3_score": None, "wall_3_dte": None,
                "pct_donnees_insuffisantes": 100.0,
                # Old compat columns
                "ticker_name": None, "spot": None,
                "wall_type": "AUCUN", "wall_option_type": None,
                "wall_strike": None, "wall_oi": None,
                "wall_dte": None, "wall_exp": None,
                "norm_dist_wall": None, "wall_score": None, "near_wall": None,
                "expected_move_1d": None, "iv_rank": None,
                "n_flux_rayon": 0, "n_attaque": 0,
                "n_defense": 0, "n_indetermine": 0,
                "flow_attaque": 0.0, "flow_defense": 0.0,
                "size_attaque": 0.0, "size_defense": 0.0,
                "n_au_mur": 0, "flow_au_mur": 0.0,
                "ratio_ad": None, "ratio_ad_size": None,
                "flow_total_qualifie": 0.0, "part_attaque": None,
                "n_flux_qualifie": 0, "score_conviction": 0,
                "verdict": "Donnees insuffisantes",
                "conviction": "FAIBLE", "coherence": "ND",
            })
            rows.append(row)
            continue

        # ----------------------------------------------------------------
        # Non-empty group
        # ----------------------------------------------------------------
        row["n_flux"]  = len(grp)
        dte_valid = grp["dte"].dropna()
        row["dte_min"] = int(dte_valid.min()) if not dte_valid.empty else None
        row["dte_max"] = int(dte_valid.max()) if not dte_valid.empty else None

        # Ticker-level snapshot (first valid value — same for all rows in group)
        def _first(col):
            if col not in grp.columns: return None
            s = grp[col].dropna()
            return s.iloc[0] if not s.empty else None

        row["ticker_name"]      = _first("ticker_name")
        row["spot"]             = _first("underlying_price")
        row["expected_move_1d"] = _first("expected_move_1d")
        row["iv_rank"]          = _first("iv_rank")

        # Best wall for old-compat single-wall columns
        grp_wall = grp[grp["wall_type"].isin(["CALL_WALL", "PUT_WALL"])]
        if not grp_wall.empty:
            ws_valid = grp_wall["wall_score"].dropna()
            if not ws_valid.empty:
                bw = grp_wall.loc[ws_valid.idxmin()]  # lowest score = most relevant
            else:
                bw = grp_wall.iloc[0]
            row["wall_type"]        = bw["wall_type"]
            row["wall_option_type"] = bw.get("wall_option_type", None)
            row["wall_strike"]      = bw["wall_strike"]
            row["wall_oi"]          = bw.get("wall_oi", None)
            row["wall_dte"]         = bw["wall_dte"]
            row["wall_exp"]         = bw.get("wall_exp", None)
            row["norm_dist_wall"]   = bw["norm_dist_wall"]
            row["wall_score"]       = bw["wall_score"]
            row["near_wall"]        = bw.get("near_wall", None)
        else:
            row.update({
                "wall_type": "AUCUN", "wall_option_type": None,
                "wall_strike": None, "wall_oi": None, "wall_dte": None,
                "wall_exp": None, "norm_dist_wall": None,
                "wall_score": None, "near_wall": None,
            })

        # ---- Camp aggregation (old compat) ----
        def _get(col, default=0):
            return grp[col] if col in grp.columns else pd.Series(default, index=grp.index)

        row["n_flux_rayon"]  = int(_get("dans_rayon", False).sum())
        row["n_attaque"]     = int((grp["camp"] == "ATTAQUE").sum())
        row["n_defense"]     = int((grp["camp"] == "DEFENSE").sum())
        row["n_indetermine"] = int((grp["camp"] == "INDETERMINE").sum())
        row["flow_attaque"]  = float(grp["val_attaque"].sum())
        row["flow_defense"]  = float(grp["val_defense"].sum())
        row["size_attaque"]  = float(_get("ctr_attaque").sum())
        row["size_defense"]  = float(_get("ctr_defense").sum())
        row["n_au_mur"]      = int(_get("at_wall_num").sum())
        row["flow_au_mur"]   = float(_get("flow_au_mur_val").sum())

        fa = row["flow_attaque"]; fd = row["flow_defense"]
        sa = row["size_attaque"]; sd = row["size_defense"]
        row["flow_total_qualifie"] = fa + fd
        row["n_flux_qualifie"]     = row["n_attaque"] + row["n_defense"]
        # Vigilance 3: ratio_ad -> None (not inf) when defense is zero
        row["ratio_ad"]       = round(fa / fd, 4) if fd > 0 else (99.0 if fa > 0 else None)
        row["ratio_ad_size"]  = round(sa / sd, 4) if sd > 0 else (99.0 if sa > 0 else None)
        row["part_attaque"]   = round(fa / row["flow_total_qualifie"] * 100, 2) if row["flow_total_qualifie"] > 0 else None

        # ---- Old-style verdict ----
        nq  = row["n_flux_qualifie"]
        rad = row["ratio_ad"]
        wt  = row["wall_type"]
        if nq < MIN_FLUX_VERDICT or rad is None:
            old_verdict = "Donnees insuffisantes"
        elif rad >= 2.0:
            old_verdict = "Resistance menacee" if wt == "CALL_WALL" else "Support menace"
        elif rad >= 1.2:
            old_verdict = "Resistance fragile" if wt == "CALL_WALL" else "Support fragile"
        elif rad >= 0.8:
            old_verdict = "Equilibre"
        elif rad >= 0.5:
            old_verdict = "Resistance tenue" if wt == "CALL_WALL" else "Support tenu"
        else:
            old_verdict = "Resistance solide" if wt == "CALL_WALL" else "Support solide"
        row["verdict"] = old_verdict
        row["score_conviction"] = 0  # filled after loop with percentile thresholds

        # Coherence
        if row["ratio_ad"] is None or row["ratio_ad_size"] is None:
            row["coherence"] = "ND"
        elif ((row["ratio_ad"] >= 1 and row["ratio_ad_size"] >= 1)
              or (row["ratio_ad"] < 1  and row["ratio_ad_size"] < 1)):
            row["coherence"] = "CONFIRME"
        else:
            row["coherence"] = "DIVERGENT"

        # ---- New: verdict_agrege (dollar-weighted direction vote) ----
        # Weight per row: val_attaque + val_defense; fallback to total_value_num
        # when camp == HORS_JEU (both attaque and defense are 0).
        grp = grp.copy()
        grp["_poids"] = grp["val_attaque"] + grp["val_defense"]
        grp["_poids"] = grp["_poids"].where(
            grp["_poids"] > 0, grp["total_value_num"].fillna(0)
        ).fillna(0)

        flux_par_dir = grp.groupby("_direction")["_poids"].sum()
        total_poids  = flux_par_dir.sum()
        if total_poids > 0 and not flux_par_dir.empty:
            dominant_dir  = flux_par_dir.idxmax()
            pct_dominant  = float(flux_par_dir.max() / total_poids * 100)
            # Anti-false-signal guard: require >= 55% to call a direction
            verdict_agrege = dominant_dir if pct_dominant >= 55 else "NEUTRE"
        else:
            verdict_agrege = "NEUTRE"
            pct_dominant   = None
        row["verdict_agrege"] = verdict_agrege
        row["pct_dominant"]   = round(pct_dominant, 1) if pct_dominant is not None else None

        # ---- New: conviction_agregee ----
        # Weighted-average conviction score (1-3 scale) using total_value_num as weight.
        # Since per-row conviction isn't available before build_flow_scored(), we
        # proxy via the group-level score_conviction (computed after the loop and
        # mapped linearly from [0, CONV_MAX] -> [1.0, 3.0]).
        # score_conviction is assigned in the post-loop step below.
        # Placeholder: set from flow count + volume during loop; overwritten post-loop.
        row["_n_flux_qualifie_raw"]     = nq
        row["_flow_total_qualifie_raw"] = row["flow_total_qualifie"]
        row["_near_wall_raw"]           = bool(row.get("near_wall") or False)
        row["_n_au_mur_raw"]            = row["n_au_mur"]
        row["conviction_score"]     = 1.0   # overwritten post-loop
        row["conviction_agregee"]   = "FAIBLE"  # overwritten post-loop
        row["conviction"]           = "FAIBLE"  # overwritten post-loop (old compat)

        # ---- New: ratio_ad_agrege (raw float, no 99 sentinel) ----
        row["val_attaque_musd"] = round(fa / 1e6, 2)
        row["val_defense_musd"] = round(fd / 1e6, 2)
        # Vigilance 3: None when defense sum is zero (not inf)
        row["ratio_ad_agrege"]  = round(fa / fd, 2) if fd > 0 else None

        # ---- New: call/put notional split ----
        call_val = float(grp.loc[grp["option_type"] == "CALL", "total_value_num"].sum())
        put_val  = float(grp.loc[grp["option_type"] == "PUT",  "total_value_num"].sum())
        row["call_value_musd"] = round(call_val / 1e6, 2)
        row["put_value_musd"]  = round(put_val  / 1e6, 2)
        row["put_call_ratio"]  = round(put_val / call_val, 2) if call_val > 0 else None

        # ---- New: camp_dominant ----
        camp_active = grp[grp["camp"].isin(["ATTAQUE", "DEFENSE"])]
        if not camp_active.empty:
            camp_totals = camp_active.groupby("camp")["total_value_num"].sum()
            row["camp_dominant"] = camp_totals.idxmax()
        else:
            row["camp_dominant"] = "INDETERMINE"

        # ---- New: top-3 walls ----
        # Vigilance 4: deduplicate on (wall_type, wall_strike) before top-3.
        # Sort ascending by wall_score (lowest = closest + shortest DTE = most
        # relevant). The spec says 'decroissant' but means 'by decreasing relevance'
        # which corresponds to ascending wall_score.
        walls_grp = (
            grp[
                grp["wall_type"].isin(["CALL_WALL", "PUT_WALL"])
                & grp["wall_score"].notna()
            ][["wall_type", "wall_strike", "wall_score", "wall_dte"]]
            .drop_duplicates(["wall_type", "wall_strike"])   # Vigilance 4
            .sort_values("wall_score", ascending=True)
        )
        for wi in range(1, 4):
            p = f"wall_{wi}_"
            if len(walls_grp) >= wi:
                wr = walls_grp.iloc[wi - 1]
                row[f"{p}type"]   = wr["wall_type"]
                row[f"{p}strike"] = wr["wall_strike"]
                row[f"{p}score"]  = round(float(wr["wall_score"]), 2)
                row[f"{p}dte"]    = int(wr["wall_dte"]) if pd.notna(wr["wall_dte"]) else None
            else:
                row[f"{p}type"] = row[f"{p}strike"] = row[f"{p}score"] = row[f"{p}dte"] = None

        # pct_donnees_insuffisantes: group-level flag (100% or 0%)
        row["pct_donnees_insuffisantes"] = 100.0 if old_verdict == "Donnees insuffisantes" else 0.0

        rows.append(row)

    agg = pd.DataFrame(rows)

    # ---- Post-loop: percentile-based conviction (old compat + new score) ----
    n_vals   = agg["n_flux_qualifie"].fillna(0)
    vol_vals = agg["flow_total_qualifie"].fillna(0)
    active   = n_vals > 0
    if active.sum() >= 2:
        n_hi  = float(n_vals[active].quantile(0.80))
        n_mid = float(n_vals[active].quantile(0.60))
        n_lo  = float(n_vals[active].quantile(0.25))
        v_hi  = float(vol_vals[active].quantile(0.80))
        v_mid = float(vol_vals[active].quantile(0.60))
        v_lo  = float(vol_vals[active].quantile(0.25))
        print(f"[conviction] Dynamic thresholds: n [{n_lo:.0f}/{n_mid:.0f}/{n_hi:.0f}]  "
              f"vol [${v_lo/1e6:.1f}M/${v_mid/1e6:.1f}M/${v_hi/1e6:.1f}M]")
    else:
        print("[warn] Too few rows with qualifying flow -- using fallback conviction thresholds.")
        n_hi, n_mid, n_lo = 20, 10, 5
        v_hi, v_mid, v_lo = 20_000_000, 5_000_000, 1_000_000

    for idx, r in agg.iterrows():
        n   = r.get("_n_flux_qualifie_raw", 0)     or 0
        vol = r.get("_flow_total_qualifie_raw", 0) or 0
        nw  = bool(r.get("_near_wall_raw") or False)
        nau = r.get("_n_au_mur_raw", 0) or 0

        sc = 0
        if   n >= n_hi:  sc += 40
        elif n >= n_mid: sc += 30
        elif n >= n_lo:  sc += 20
        else:            sc += 10

        if   vol >= v_hi:  sc += 30
        elif vol >= v_mid: sc += 20
        elif vol >= v_lo:  sc += 10

        if nw:    sc += CONV_NEAR_WALL
        if nau > 0: sc += CONV_AT_WALL

        agg.at[idx, "score_conviction"] = sc

        # Old-style conviction label
        if sc >= CONV_FORTE_MIN:
            old_conv = "FORTE"
        elif sc >= CONV_MOYENNE_MIN:
            old_conv = "MOYENNE"
        else:
            old_conv = "FAIBLE"
        agg.at[idx, "conviction"] = old_conv

        # New conviction_score: linear mapping [0, CONV_MAX] -> [1.0, 3.0]
        conv_score = 1.0 + (sc / CONV_MAX) * 2.0
        agg.at[idx, "conviction_score"] = round(conv_score, 2)
        if conv_score >= 2.5:
            agg.at[idx, "conviction_agregee"] = "FORTE"
        elif conv_score >= 1.7:
            agg.at[idx, "conviction_agregee"] = "MOYENNE"
        else:
            agg.at[idx, "conviction_agregee"] = "FAIBLE"

    # Drop internal scratch columns
    agg = agg.drop(
        columns=[c for c in ["_n_flux_qualifie_raw", "_flow_total_qualifie_raw",
                              "_near_wall_raw", "_n_au_mur_raw"] if c in agg.columns]
    )

    return agg.sort_values(["ticker", "duration_bucket"]).reset_index(drop=True)

    """
    Derive relative conviction breakpoints from this run's own data
    rather than hardcoded stock-scale numbers.

    Strategy:
    - For flow count: use 25th / 60th / 80th percentile of n_flux_qualifie
      across all (ticker, bucket) rows that have at least 1 qualifying flow.
    - For dollar volume: use 25th / 60th / 80th percentile of flow_total_qualifie.

    If fewer than 2 rows have data (e.g. first run with thin data), fall back
    to stock-scale defaults (20/10/5 and $20M/$5M/$1M) with a logged warning.

    Returns (n_hi, n_mid, n_lo, vol_hi, vol_mid, vol_lo).

    NOTE: These are placeholder thresholds pending calibration against live
    SPY/QQQ flow history.  A dedicated calibration pass should replace the
    percentile approach with empirically-derived fixed breakpoints once
    several months of SPY/QQQ data are available.
    """
    active = agg[agg["n_flux_qualifie"] > 0]
    if len(active) < 2:
        print("[warn] Too few rows with qualifying flow -- using stock-scale "
              "conviction thresholds as fallback.")
        return 20, 10, 5, 20_000_000, 5_000_000, 1_000_000

    n_vals   = active["n_flux_qualifie"]
    vol_vals = active["flow_total_qualifie"]

    n_hi   = float(n_vals.quantile(0.80))
    n_mid  = float(n_vals.quantile(0.60))
    n_lo   = float(n_vals.quantile(0.25))

    vol_hi  = float(vol_vals.quantile(0.80))
    vol_mid = float(vol_vals.quantile(0.60))
    vol_lo  = float(vol_vals.quantile(0.25))

    print(f"[conviction] Dynamic thresholds: "
          f"n [{n_lo:.0f}/{n_mid:.0f}/{n_hi:.0f}]  "
          f"vol [${vol_lo/1e6:.1f}M/${vol_mid/1e6:.1f}M/${vol_hi/1e6:.1f}M]")
    return n_hi, n_mid, n_lo, vol_hi, vol_mid, vol_lo


def aggregate_verdict(flow_sided):
    """
    Aggregate weighted flow metrics per (ticker, duration_bucket) and
    compute ratio_ad, verdict, conviction, coherence.

    Groups with AUCUN wall are excluded from aggregation (they have no
    meaningful wall to attack or defend), but are then added back as
    empty rows so ALL 6 ticker x bucket combinations appear in the output.

    Empty groups (zero flow in a bucket) degrade gracefully -- no idxmax
    on an empty Series.
    """
    # Only rows with a real wall participate in the ATTAQUE/DEFENSE scoring
    f = flow_sided[flow_sided["wall_type"] != "AUCUN"].copy()

    group_keys = ["ticker", "duration_bucket"]

    if len(f) == 0:
        print("[warn] aggregate_verdict: no rows with a wall assignment -- "
              "returning empty verdict.")
        agg = pd.DataFrame(columns=group_keys)
    else:
        agg = f.groupby(group_keys, as_index=False).agg(
            ticker_name=(     "ticker_name",     "first"),
            spot=(            "underlying_price", "first"),
            wall_type=(       "wall_type",        "first"),
            wall_option_type=("wall_option_type", "first"),
            wall_strike=(     "wall_strike",      "first"),
            wall_oi=(         "wall_oi",          "first"),
            wall_dte=(        "wall_dte",         "first"),
            norm_dist_wall=(  "norm_dist_wall",   "first"),
            wall_score=(      "wall_score",       "first"),
            near_wall=(       "near_wall",        "first"),
            expected_move_1d=("expected_move_1d", "first"),
            iv_rank=(         "iv_rank",          "first"),
            n_flux_rayon=(    "dans_rayon",       "sum"),
            n_attaque=(       "camp", lambda s: (s == "ATTAQUE").sum()),
            n_defense=(       "camp", lambda s: (s == "DEFENSE").sum()),
            n_indetermine=(   "camp", lambda s: (s == "INDETERMINE").sum()),
            flow_attaque=(    "val_attaque",      "sum"),
            flow_defense=(    "val_defense",      "sum"),
            size_attaque=(    "ctr_attaque",      "sum"),
            size_defense=(    "ctr_defense",      "sum"),
            n_au_mur=(        "at_wall_num",      "sum"),
            flow_au_mur=(     "flow_au_mur_val",  "sum"),
        )

    # Ratios
    agg["ratio_ad"] = np.where(
        agg["flow_defense"] > 0,
        agg["flow_attaque"] / agg["flow_defense"],
        np.where(agg["flow_attaque"] > 0, 99.0, np.nan),
    )
    agg["ratio_ad_size"] = np.where(
        agg["size_defense"] > 0,
        agg["size_attaque"] / agg["size_defense"],
        np.where(agg["size_attaque"] > 0, 99.0, np.nan),
    )
    agg["flow_total_qualifie"] = agg["flow_attaque"] + agg["flow_defense"]
    agg["part_attaque"] = np.where(
        agg["flow_total_qualifie"] > 0,
        agg["flow_attaque"] / agg["flow_total_qualifie"] * 100,
        np.nan,
    )
    agg["n_flux_qualifie"] = agg["n_attaque"] + agg["n_defense"]

    # --- Verdict ---
    cond_v = [
        agg["n_flux_qualifie"] < MIN_FLUX_VERDICT,
        agg["ratio_ad"] >= 2.0,
        agg["ratio_ad"] >= 1.2,
        agg["ratio_ad"] >= 0.8,
        agg["ratio_ad"] >= 0.5,
        agg["ratio_ad"].notna(),
    ]
    choices_cw = [
        "Donnees insuffisantes", "Resistance menacee", "Resistance fragile",
        "Equilibre", "Resistance tenue", "Resistance solide",
    ]
    choices_pw = [
        "Donnees insuffisantes", "Support menace", "Support fragile",
        "Equilibre", "Support tenu", "Support solide",
    ]
    agg["verdict"] = np.where(
        agg["wall_type"] == "CALL_WALL",
        np.select(cond_v, choices_cw, default="Aucun flux qualifie"),
        np.select(cond_v, choices_pw, default="Aucun flux qualifie"),
    )

    # --- Conviction: relative thresholds derived from this run's data ---
    n_hi, n_mid, n_lo, vol_hi, vol_mid, vol_lo = _compute_conviction_thresholds(agg)

    agg["score_conviction"] = 0
    # Count component (40/30/20/10)
    agg.loc[agg["n_flux_qualifie"] >= n_hi,                                      "score_conviction"] += 40
    agg.loc[(agg["n_flux_qualifie"] >= n_mid) & (agg["n_flux_qualifie"] < n_hi), "score_conviction"] += 30
    agg.loc[(agg["n_flux_qualifie"] >= n_lo)  & (agg["n_flux_qualifie"] < n_mid),"score_conviction"] += 20
    agg.loc[agg["n_flux_qualifie"] < n_lo,                                       "score_conviction"] += 10
    # Volume component (30/20/10/0)
    agg.loc[agg["flow_total_qualifie"] >= vol_hi,                                           "score_conviction"] += 30
    agg.loc[(agg["flow_total_qualifie"] >= vol_mid) & (agg["flow_total_qualifie"] < vol_hi), "score_conviction"] += 20
    agg.loc[(agg["flow_total_qualifie"] >= vol_lo)  & (agg["flow_total_qualifie"] < vol_mid),"score_conviction"] += 10
    # Proximity bonuses
    agg.loc[agg["near_wall"].fillna(False), "score_conviction"] += CONV_NEAR_WALL
    agg.loc[agg["n_au_mur"] > 0,           "score_conviction"] += CONV_AT_WALL

    agg["conviction"] = np.select(
        [agg["score_conviction"] >= CONV_FORTE_MIN, agg["score_conviction"] >= CONV_MOYENNE_MIN],
        ["FORTE", "MOYENNE"],
        default="FAIBLE",
    )

    cond_coh = [
        agg["ratio_ad"].isna() | agg["ratio_ad_size"].isna(),
        ((agg["ratio_ad"] >= 1) & (agg["ratio_ad_size"] >= 1))
        | ((agg["ratio_ad"] < 1) & (agg["ratio_ad_size"] < 1)),
    ]
    agg["coherence"] = np.select(cond_coh, ["ND", "CONFIRME"], default="DIVERGENT")

    # --- Ensure ALL 6 ticker x bucket combinations appear ---
    # A missing or empty bucket is itself informative for the macro dashboard.
    all_combos = pd.MultiIndex.from_product(
        [UNIVERSE, ["short", "mid", "long"]],
        names=["ticker", "duration_bucket"],
    ).to_frame(index=False)

    agg = all_combos.merge(agg, on=["ticker", "duration_bucket"], how="left")

    # Fill verdict / wall_type for rows that had no data at all
    agg["verdict"]   = agg["verdict"].fillna("Donnees insuffisantes")
    agg["wall_type"] = agg["wall_type"].fillna("AUCUN")
    # Fill conviction / coherence
    agg["conviction"] = agg["conviction"].fillna("FAIBLE")
    agg["coherence"]  = agg["coherence"].fillna("ND")

    return agg.sort_values(
        ["ticker", "duration_bucket"], ascending=[True, True]
    ).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Module 5bis.4 — Join verdict back onto individual flow signals
# ---------------------------------------------------------------------------

def build_flow_scored(flow_sided, wall_verdict):
    v = wall_verdict[[
        "ticker", "duration_bucket",
        "verdict", "conviction", "coherence",
        "ratio_ad", "part_attaque", "n_flux_qualifie",
        "flow_attaque", "flow_defense",
    ]].rename(columns={
        "flow_attaque": "tk_flow_attaque",
        "flow_defense": "tk_flow_defense",
    })
    return flow_sided.merge(v, on=["ticker", "duration_bucket"], how="left")


# ---------------------------------------------------------------------------
# Module 6 — Macro composite / breadth layer
# ---------------------------------------------------------------------------

def build_macro_composite(agg_df):
    """
    Produce macro_composite.csv: a flat key/value table (indicateur, valeur)
    derived from the 6-row aggregated DataFrame returned by aggregate_verdict().

    Indicators computed (up to 8 rows):
        biais_global          BULL / BEAR / NEUTRE
        score_net             n_BULL - n_BEAR  (range -6..+6)
        divergence_cross_ticker  buckets where SPY != QQQ (both non-NEUTRE)
        divergence_terme      tickers where short verdict != long verdict
        horizon_plus_lisible  (ticker, bucket) with max conviction_score & n_flux>=20
        mur_le_plus_fort      ticker + wall type + strike with lowest wall_1_score
        regime_defensif       % of 6 rows with camp_dominant == DEFENSE
        put_call_global       sum(puts) / sum(calls) across all 6 rows
    """
    rows = []

    # biais_global / score_net
    n_bull = int((agg_df["verdict_agrege"] == "BULL").sum())
    n_bear = int((agg_df["verdict_agrege"] == "BEAR").sum())
    score_net = n_bull - n_bear
    if score_net >= 2:
        biais = "BULL"
    elif score_net <= -2:
        biais = "BEAR"
    else:
        biais = "NEUTRE"
    rows.append({"indicateur": "biais_global",  "valeur": biais})
    rows.append({"indicateur": "score_net",      "valeur": score_net})

    # divergence_cross_ticker: buckets where SPY and QQQ disagree (both non-NEUTRE)
    div_buckets = []
    for bkt in ["short", "mid", "long"]:
        sub = agg_df[agg_df["duration_bucket"] == bkt].set_index("ticker")
        spy_v = sub.loc["SPY", "verdict_agrege"] if "SPY" in sub.index else "NEUTRE"
        qqq_v = sub.loc["QQQ", "verdict_agrege"] if "QQQ" in sub.index else "NEUTRE"
        if spy_v != qqq_v and "NEUTRE" not in {spy_v, qqq_v}:
            div_buckets.append(bkt)
    rows.append({
        "indicateur": "divergence_cross_ticker",
        "valeur":     ", ".join(div_buckets) if div_buckets else "aucune",
    })

    # divergence_terme: ticker where short != long (both non-NEUTRE)
    div_terme = []
    for tkr in UNIVERSE:
        sub = agg_df[agg_df["ticker"] == tkr].set_index("duration_bucket")
        sv = sub.loc["short", "verdict_agrege"] if "short" in sub.index else "NEUTRE"
        lv = sub.loc["long",  "verdict_agrege"] if "long"  in sub.index else "NEUTRE"
        if sv != lv and "NEUTRE" not in {sv, lv}:
            div_terme.append(f"{tkr}(court={sv},long={lv})")
    rows.append({
        "indicateur": "divergence_terme",
        "valeur":     ", ".join(div_terme) if div_terme else "aucune",
    })

    # horizon_plus_lisible: highest conviction_score with n_flux >= 20
    eligible = agg_df[agg_df["n_flux"].fillna(0) >= 20]
    if not eligible.empty:
        best = eligible.loc[eligible["conviction_score"].idxmax()]
        horizon_lisible = (
            f"{best['ticker']} {best['duration_bucket']} "
            f"(conv={best['conviction_score']:.2f}, "
            f"verdict={best['verdict_agrege']})"
        )
    else:
        horizon_lisible = "n/a (n_flux < 20 dans tous les groupes)"
    rows.append({"indicateur": "horizon_plus_lisible", "valeur": horizon_lisible})

    # mur_le_plus_fort: lowest wall_1_score (most relevant = lowest score)
    walls_data = agg_df[agg_df["wall_1_type"].notna()].copy()
    if not walls_data.empty:
        bw = walls_data.loc[walls_data["wall_1_score"].idxmin()]
        mur = (
            f"{bw['ticker']} {bw['wall_1_type']} "
            f"strike={bw['wall_1_strike']} "
            f"(score={bw['wall_1_score']:.2f}, dte={bw['wall_1_dte']})"
        )
    else:
        mur = "n/a"
    rows.append({"indicateur": "mur_le_plus_fort", "valeur": mur})

    # regime_defensif: % of 6 rows with camp_dominant == DEFENSE
    n_def = int((agg_df["camp_dominant"] == "DEFENSE").sum())
    pct_def = round(n_def / len(agg_df) * 100, 1)
    rows.append({"indicateur": "regime_defensif", "valeur": f"{pct_def}%"})

    # put_call_global
    total_put  = agg_df["put_value_musd"].fillna(0).sum()
    total_call = agg_df["call_value_musd"].fillna(0).sum()
    pcr = round(total_put / total_call, 2) if total_call > 0 else None
    rows.append({
        "indicateur": "put_call_global",
        "valeur":     str(pcr) if pcr is not None else "n/a",
    })

    return pd.DataFrame(rows)


    """
    Produce a plain-language macro read from the (up to) 6 ticker x bucket rows.

    Sign convention (explicit):
        CALL_WALL under attack  -> bullish pressure (market wants to push above
                                   the call-wall resistance)
        PUT_WALL  under attack  -> bearish pressure (market wants to break below
                                   the put-wall support)
        CALL_WALL being defended -> bearish (sellers defending resistance)
        PUT_WALL  being defended -> bullish (buyers defending support)

    Output:
        summary   : one-row DataFrame with breadth / composite / divergence flags
        detail    : one row per (ticker, bucket) with per-row direction signal
    """
    wv = wall_verdict.copy()

    # Verdicts that indicate wall is under attack vs. defended
    attack_verdicts_call  = {"Resistance menacee", "Resistance fragile"}
    attack_verdicts_put   = {"Support menace", "Support fragile"}
    defense_verdicts_call = {"Resistance tenue", "Resistance solide"}
    defense_verdicts_put  = {"Support tenu", "Support solide"}

    def classify_direction(row):
        wt = str(row.get("wall_type", "AUCUN"))
        v  = str(row.get("verdict", ""))
        if wt == "CALL_WALL":
            if v in attack_verdicts_call:  return "bullish"
            if v in defense_verdicts_call: return "bearish"
        elif wt == "PUT_WALL":
            if v in attack_verdicts_put:   return "bearish"
            if v in defense_verdicts_put:  return "bullish"
        return "neutral"

    wv["direction"]      = wv.apply(classify_direction, axis=1)
    wv["bullish_signal"] = wv["direction"] == "bullish"
    wv["bearish_signal"] = wv["direction"] == "bearish"
    wv["neutral_signal"] = wv["direction"] == "neutral"

    breadth_bullish = int(wv["bullish_signal"].sum())
    breadth_bearish = int(wv["bearish_signal"].sum())

    # Cross-ticker divergence per bucket
    cross_div = {}
    for bucket in ["short", "mid", "long"]:
        br = wv[wv["duration_bucket"] == bucket].set_index("ticker")
        spy_dir = br.loc["SPY", "direction"] if "SPY" in br.index else "neutral"
        qqq_dir = br.loc["QQQ", "direction"] if "QQQ" in br.index else "neutral"
        # Divergence only when BOTH are non-neutral and disagree
        cross_div[bucket] = (spy_dir != qqq_dir) and ("neutral" not in {spy_dir, qqq_dir})

    # Term-structure divergence: short vs long within same ticker
    term_div = {}
    for tkr in UNIVERSE:
        tr = wv[wv["ticker"] == tkr].set_index("duration_bucket")
        short_dir = tr.loc["short", "direction"] if "short" in tr.index else "neutral"
        long_dir  = tr.loc["long",  "direction"] if "long"  in tr.index else "neutral"
        term_div[tkr] = (short_dir != long_dir) and ("neutral" not in {short_dir, long_dir})

    composite_score = breadth_bullish - breadth_bearish

    if composite_score >= 4:
        composite_label = "Strongly Bullish"
    elif composite_score >= 2:
        composite_label = "Bullish"
    elif composite_score <= -4:
        composite_label = "Strongly Bearish"
    elif composite_score <= -2:
        composite_label = "Bearish"
    else:
        composite_label = "Neutral"

    summary = pd.DataFrame([{
        "breadth_bullish_count":        breadth_bullish,
        "breadth_bearish_count":        breadth_bearish,
        "breadth_neutral_count":        int(wv["neutral_signal"].sum()),
        "cross_ticker_divergence_short": cross_div["short"],
        "cross_ticker_divergence_mid":   cross_div["mid"],
        "cross_ticker_divergence_long":  cross_div["long"],
        "term_structure_divergence_SPY": term_div["SPY"],
        "term_structure_divergence_QQQ": term_div["QQQ"],
        "composite_score":               composite_score,
        "composite_label":               composite_label,
    }])

    detail_cols = [
        "ticker", "duration_bucket", "wall_type", "verdict",
        "direction", "bullish_signal", "bearish_signal", "neutral_signal",
        "ratio_ad", "part_attaque", "conviction",
    ]
    detail = wv.reindex(columns=detail_cols)

    return summary, detail


# ---------------------------------------------------------------------------
# Excel output helpers
# ---------------------------------------------------------------------------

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
    """
    Apply number / date formats and Arial font to every data row in every
    sheet.

    BUG FIX vs. wall_analysis.py: header->format mapping is computed once
    from row 1 and applied to ALL data rows 2..N, not just row 2.

    Numeric columns remain numeric in the workbook; display formatting
    (dollar sign, decimal places) is handled purely via number_format so
    Excel sort/filter works correctly.
    """
    wb = load_workbook(path)

    # Fields that get dollar formatting
    dollar_fields = {
        "flow_attaque", "flow_defense", "Flux attaque", "Flux defense",
        "flow_total_qualifie", "flow_au_mur", "val_attaque", "val_defense",
        "total_value_num", "tk_flow_attaque", "tk_flow_defense",
    }
    # Fields that get plain numeric formatting
    numeric_fields = {
        "norm_dist_wall", "wall_score", "expected_move_1d", "dist_wall_pct",
        "time_value_pct", "position_ratio", "dist_flux_mur_em", "poids_flux",
        "ctr_attaque", "ctr_defense",
        "spot", "wall_strike", "wall_dte", "wall_oi",
        "ratio_ad", "ratio_ad_size", "part_attaque",
        "size_attaque", "size_defense", "score_conviction",
        "n_flux_rayon", "n_attaque", "n_defense", "n_indetermine", "n_au_mur",
        "n_flux_qualifie",
        "average_price", "intrinsic_value", "time_value",
        "implied_volatility_30d", "iv_rank",
        "underlying_price", "strike",
        "bid_at_execution", "ask_at_execution", "ticker_oi",
        # Renamed display columns (verdict sheet)
        "Strike", "DTE", "Dist EM", "N att", "N def", "Ratio", "% att",
        # Macro composite
        "breadth_bullish_count", "breadth_bearish_count",
        "breadth_neutral_count", "composite_score",
    }
    date_fields = {"wall_exp", "expiration_date"}

    def _fmt_for(header):
        h = str(header) if header else ""
        if h in date_fields:    return "yyyy-mm-dd"
        if h in dollar_fields:  return '"$"#,##0.00'
        if h in numeric_fields: return "#,##0.########"
        return None

    for ws in wb.worksheets:
        # Style header row
        for cell in ws[1]:
            cell.font = Font(name="Arial", bold=True)

        if ws.max_row < 2:
            ws.auto_filter.ref = ws.dimensions
            continue

        # Build header -> format map once from row 1
        col_fmt = {}
        for col_idx in range(1, ws.max_column + 1):
            header = ws.cell(row=1, column=col_idx).value
            fmt = _fmt_for(header)
            if fmt:
                col_fmt[col_idx] = fmt

        # Apply font + number_format to EVERY data row (fix: was only row 2)
        for row_idx in range(2, ws.max_row + 1):
            for col_idx in range(1, ws.max_column + 1):
                cell = ws.cell(row=row_idx, column=col_idx)
                cell.font = Font(name="Arial")
                if col_idx in col_fmt:
                    cell.number_format = col_fmt[col_idx]

        ws.freeze_panes = "B2"
        ws.auto_filter.ref = ws.dimensions

    wb.save(path)


# ---------------------------------------------------------------------------
# Module 5bis.5 — Main: orchestrate and write outputs
# ---------------------------------------------------------------------------

def main():
    print("=" * 60)
    print("macro_wall_analysis.py  --  SPY/QQQ Macro Dashboard")
    print("=" * 60)

    ticker_df, oi_df, contract_df, unusual_df, flow_df = load_inputs()

    walls_df        = build_walls(oi_df, ticker_df)
    flow_base       = build_flow_base(flow_df)
    flow_enriched   = enrich_flow(flow_base, ticker_df, walls_df, contract_df, unusual_df)
    flow_indicators = compute_indicators_and_select_wall(flow_enriched)
    flow_sided      = derive_trade_side_and_camp(flow_indicators)
    wall_verdict    = aggregate_verdict(flow_sided)
    flow_scored     = build_flow_scored(flow_sided, wall_verdict)
    macro_summary, macro_detail = build_macro_composite(wall_verdict)

    # --- Verdict sheet (all 6 rows; numeric columns stay numeric) ---
    verdict_cols = [
        "ticker", "duration_bucket",
        "wall_type", "wall_strike", "wall_dte", "norm_dist_wall",
        "n_attaque", "n_defense",
        "flow_attaque", "flow_defense",
        "ratio_ad", "part_attaque",
        "verdict", "conviction", "coherence",
    ]
    rename_verdict = {
        "wall_type":      "Mur",
        "wall_strike":    "Strike",
        "wall_dte":       "DTE",
        "norm_dist_wall": "Dist EM",
        "n_attaque":      "N att",
        "n_defense":      "N def",
        "flow_attaque":   "Flux attaque",
        "flow_defense":   "Flux defense",
        "ratio_ad":       "Ratio",
        "part_attaque":   "% att",
    }
    # All 6 rows always shown; no filtering by verdict.
    # Numeric columns kept numeric -- apply_formatting handles display.
    wall_verdict_out = (
        select_cols(wall_verdict, verdict_cols)
        .rename(columns=rename_verdict)
    )

    # --- Flow detail sheet ---
    flow_scored_cols = [
        "signal_id", "ticker", "duration_bucket", "ticker_name",
        "option_type", "strike", "expiration_date", "dte",
        "total_value_num", "total_size", "average_price",
        "bid_at_execution", "ask_at_execution",
        "trade_side", "position_ratio",
        "wall_type", "wall_option_type", "wall_strike", "wall_dte",
        "norm_dist_wall", "wall_score",
        "dist_flux_mur_em", "poids_flux", "camp",
        "val_attaque", "val_defense", "ctr_attaque", "ctr_defense",
        "verdict", "conviction", "coherence",
        "ratio_ad", "part_attaque", "n_flux_qualifie",
        "tk_flow_attaque", "tk_flow_defense",
    ]
    flow_scored_out = select_cols(flow_scored, flow_scored_cols)

    # --- Macro summary sheet: one-row composite + detail breakdown ---
    macro_out = pd.concat(
        [macro_summary, pd.DataFrame([{}]), macro_detail],
        ignore_index=True,
    )

    # --- Write Excel ---
    output_path = OUTPUT_XLSX
    if os.path.exists(output_path):
        try:
            os.remove(output_path)
        except PermissionError:
            output_path = choose_output_path(OUTPUT_XLSX)
            print(f"[warning] {OUTPUT_XLSX} is locked. Writing to {output_path} instead.")

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        wall_verdict_out.to_excel(writer, sheet_name="Wall_Verdict",  index=False)
        flow_scored_out.to_excel(  writer, sheet_name="Flow_Scored",   index=False)
        macro_out.to_excel(        writer, sheet_name="Macro_Summary", index=False)

    apply_formatting(output_path)
    print(f"[ok] Wrote {output_path}")

    # --- History CSV keyed by (ticker, duration_bucket, date) ---
    history_cols = [
        "ticker", "duration_bucket",
        "wall_type", "wall_option_type", "wall_strike", "wall_dte",
        "norm_dist_wall", "wall_score",
        "n_attaque", "n_defense",
        "flow_attaque", "flow_defense",
        "ratio_ad", "part_attaque",
        "verdict", "conviction", "coherence",
        "spot", "wall_oi", "near_wall", "expected_move_1d", "iv_rank",
        "n_flux_rayon", "n_indetermine",
        "size_attaque", "size_defense", "ratio_ad_size",
        "flow_total_qualifie", "flow_au_mur", "n_au_mur",
        "n_flux_qualifie", "score_conviction",
    ]
    history_row = select_cols(wall_verdict, history_cols)
    history_row["signal_date"]   = date.today() - timedelta(days=1)
    history_row["date_inserted"] = date.today()

    if os.path.exists(HISTORY_FILE):
        try:
            history = pd.read_csv(HISTORY_FILE)
        except Exception as e:
            print(f"[warning] Could not read {HISTORY_FILE} ({e}) -- starting fresh.")
            history = pd.DataFrame()
        if "date_inserted" not in history.columns:
            history["date_inserted"] = date.today()
        history = pd.concat([history, history_row], ignore_index=True).drop_duplicates()
    else:
        history = history_row

    history.to_csv(HISTORY_FILE, index=False)
    print(f"[ok] Appended {len(history_row)} row(s) to {HISTORY_FILE}")

    return wall_verdict_out, flow_scored_out, macro_summary


# ===========================================================================
# UNIT TESTS
# ===========================================================================
# Run with:  python macro_wall_analysis.py --test
#
# Covers:
#   T1 -- assign_duration_bucket boundaries (shared helper)
#   T2 -- build_walls per-bucket selection
#   T3 -- derive_trade_side_and_camp (CALL_WALL)
#   T4 -- derive_trade_side_and_camp (PUT_WALL)
#   T5 -- aggregate_verdict 6-row guarantee + graceful empty groups
#   T6 -- build_macro_composite breadth / divergence
#   T7 -- apply_formatting all-row coverage
# ===========================================================================

def _run_tests():
    import traceback
    passed = failed = 0

    def check(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            print(f"  [PASS] {name}")
            passed += 1
        else:
            print(f"  [FAIL] {name}  -- {detail}")
            failed += 1

    print("\n" + "=" * 60)
    print("Running unit tests")
    print("=" * 60)

    # -----------------------------------------------------------------------
    # T1 -- assign_duration_bucket boundaries
    # -----------------------------------------------------------------------
    print("\n--- T1: assign_duration_bucket ---")
    dte_vals = pd.Series([-1.0, 0.0, 1.0, 5.0, 6.0, 20.0, 21.0, 60.0, 61.0, np.nan])
    bkts = assign_duration_bucket(dte_vals)
    check("dte=-1  -> None",   bkts.iloc[0] is None or pd.isna(bkts.iloc[0]))
    check("dte=0   -> short",  bkts.iloc[1] == "short")
    check("dte=1   -> short",  bkts.iloc[2] == "short")
    check("dte=5   -> short",  bkts.iloc[3] == "short")
    check("dte=6   -> mid",    bkts.iloc[4] == "mid")
    check("dte=20  -> mid",    bkts.iloc[5] == "mid")
    check("dte=21  -> long",   bkts.iloc[6] == "long")
    check("dte=60  -> long",   bkts.iloc[7] == "long")
    check("dte=61  -> None",   bkts.iloc[8] is None or pd.isna(bkts.iloc[8]))
    check("dte=nan -> None",   bkts.iloc[9] is None or pd.isna(bkts.iloc[9]))

    # -----------------------------------------------------------------------
    # T2 -- build_walls: per-bucket wall selection
    # -----------------------------------------------------------------------
    print("\n--- T2: build_walls (per-bucket) ---")
    try:
        oi_fix = pd.DataFrame({
            "ticker":          ["SPY", "SPY", "SPY", "SPY", "SPY", "SPY"],
            "option_type":     ["CALL","CALL","PUT", "PUT", "CALL","PUT"],
            "strike":          [550.0, 560.0, 520.0, 510.0, 530.0, 500.0],
            "open_interest":   [50000, 80000, 60000, 40000, 30000, 20000],
            "dte":             [3,     3,     3,     3,     30,    30],
            "expiration_date": ["2026-01-03"] * 4 + ["2026-02-20"] * 2,
        })
        tkr_fix = pd.DataFrame({
            "ticker":           ["SPY"],
            "underlying_price": ["540.0"],
            "ticker_name":      ["SPDR S&P 500"],
        })
        walls = build_walls(oi_fix, tkr_fix)

        spy_short = walls[(walls["ticker"] == "SPY") & (walls["duration_bucket"] == "short")]
        check("SPY short call_wall_strike=560",
              not spy_short.empty and float(spy_short.iloc[0]["call_wall_strike"]) == 560.0,
              spy_short.to_string())
        check("SPY short put_wall_strike=520",
              not spy_short.empty and float(spy_short.iloc[0]["put_wall_strike"]) == 520.0,
              spy_short.to_string())

        spy_long = walls[(walls["ticker"] == "SPY") & (walls["duration_bucket"] == "long")]
        check("SPY long call_wall_strike=530",
              not spy_long.empty and float(spy_long.iloc[0]["call_wall_strike"]) == 530.0,
              spy_long.to_string())
        check("SPY long put_wall_strike=500",
              not spy_long.empty and float(spy_long.iloc[0]["put_wall_strike"]) == 500.0,
              spy_long.to_string())

        spy_mid = walls[(walls["ticker"] == "SPY") & (walls["duration_bucket"] == "mid")]
        check("SPY mid: no wall candidates (empty)", spy_mid.empty, spy_mid.to_string())

    except Exception as e:
        print(f"  [FAIL] build_walls raised: {e}")
        traceback.print_exc()
        failed += 1

    # -----------------------------------------------------------------------
    # T3 -- derive_trade_side_and_camp (CALL_WALL)
    # -----------------------------------------------------------------------
    print("\n--- T3: derive_trade_side_and_camp (CALL_WALL) ---")
    try:
        base_row = {
            "ticker": "SPY", "duration_bucket": "short",
            "option_type": "CALL", "strike": 558.0,
            "underlying_price": 540.0,
            "average_price": 2.5, "bid_at_execution": 2.0, "ask_at_execution": 3.0,
            "total_value_num": 1_000_000.0, "total_size": 400.0,
            "wall_type": "CALL_WALL", "wall_option_type": "CALL",
            "wall_strike": 560.0, "wall_dte": 3.0, "wall_exp": "2026-01-03",
            "norm_dist_wall": 4.0, "wall_score": 6.93,
            "expected_move_1d": 5.0,
            "at_wall": False, "wall_context": "SOUS_MUR",
            "wall_franchi": False, "near_wall": False,
            "wall_position": "SPOT_SOUS", "same_type": True,
            "implied_volatility_30d": 15.0,
            "ticker_oi": 1_000_000, "wall_oi": 80_000,
            "iv_rank": 40.0, "iv_rank_flag": False, "wall_strength": 0.08,
        }

        def mk(overrides):
            row = dict(base_row); row.update(overrides)
            return pd.DataFrame([row])

        # CALL bought at ask -> ATTAQUE
        r = derive_trade_side_and_camp(mk({"average_price": 2.9}))
        check("CW CALL bought -> ACHAT",   r.iloc[0]["trade_side"] == "ACHAT")
        check("CW CALL bought -> ATTAQUE", r.iloc[0]["camp"] == "ATTAQUE")

        # CALL sold at bid -> DEFENSE
        r = derive_trade_side_and_camp(mk({"average_price": 2.1}))
        check("CW CALL sold -> VENTE",   r.iloc[0]["trade_side"] == "VENTE")
        check("CW CALL sold -> DEFENSE", r.iloc[0]["camp"] == "DEFENSE")

        # PUT bought at ask -> DEFENSE (under CALL_WALL)
        r = derive_trade_side_and_camp(mk({"option_type": "PUT", "average_price": 2.9}))
        check("CW PUT bought -> DEFENSE", r.iloc[0]["camp"] == "DEFENSE")

        # PUT sold at bid -> ATTAQUE (under CALL_WALL)
        r = derive_trade_side_and_camp(mk({"option_type": "PUT", "average_price": 2.1}))
        check("CW PUT sold -> ATTAQUE",   r.iloc[0]["camp"] == "ATTAQUE")

        # Mid-spread -> MILIEU -> INDETERMINE
        r = derive_trade_side_and_camp(mk({"average_price": 2.5}))
        check("CW mid-spread -> MILIEU",      r.iloc[0]["trade_side"] == "MILIEU")
        check("CW mid-spread -> INDETERMINE", r.iloc[0]["camp"] == "INDETERMINE")

        # Flow too far from wall (> 3 EM) -> HORS_JEU
        r = derive_trade_side_and_camp(mk({"strike": 600.0, "average_price": 2.9}))
        check("CW far flow -> HORS_JEU", r.iloc[0]["camp"] == "HORS_JEU")

    except Exception as e:
        print(f"  [FAIL] T3 raised: {e}")
        traceback.print_exc()
        failed += 1

    # -----------------------------------------------------------------------
    # T4 -- derive_trade_side_and_camp (PUT_WALL)
    # -----------------------------------------------------------------------
    print("\n--- T4: derive_trade_side_and_camp (PUT_WALL) ---")
    try:
        base_put = {
            "ticker": "SPY", "duration_bucket": "short",
            "option_type": "PUT", "strike": 522.0,
            "underlying_price": 540.0,
            "average_price": 2.5, "bid_at_execution": 2.0, "ask_at_execution": 3.0,
            "total_value_num": 1_000_000.0, "total_size": 400.0,
            "wall_type": "PUT_WALL", "wall_option_type": "PUT",
            "wall_strike": 520.0, "wall_dte": 3.0, "wall_exp": "2026-01-03",
            "norm_dist_wall": 4.0, "wall_score": 6.93,
            "expected_move_1d": 5.0,
            "at_wall": False, "wall_context": "SOUS_MUR",
            "wall_franchi": False, "near_wall": False,
            "wall_position": "SPOT_AU_DESSUS", "same_type": True,
            "implied_volatility_30d": 15.0,
            "ticker_oi": 1_000_000, "wall_oi": 60_000,
            "iv_rank": 40.0, "iv_rank_flag": False, "wall_strength": 0.06,
        }

        def mk_put(overrides):
            row = dict(base_put); row.update(overrides)
            return pd.DataFrame([row])

        r = derive_trade_side_and_camp(mk_put({"average_price": 2.9}))
        check("PW PUT bought -> ATTAQUE", r.iloc[0]["camp"] == "ATTAQUE")

        r = derive_trade_side_and_camp(mk_put({"average_price": 2.1}))
        check("PW PUT sold -> DEFENSE",   r.iloc[0]["camp"] == "DEFENSE")

        r = derive_trade_side_and_camp(mk_put({"option_type": "CALL", "average_price": 2.9}))
        check("PW CALL bought -> DEFENSE", r.iloc[0]["camp"] == "DEFENSE")

        r = derive_trade_side_and_camp(mk_put({"option_type": "CALL", "average_price": 2.1}))
        check("PW CALL sold -> ATTAQUE",   r.iloc[0]["camp"] == "ATTAQUE")

    except Exception as e:
        print(f"  [FAIL] T4 raised: {e}")
        traceback.print_exc()
        failed += 1

    # -----------------------------------------------------------------------
    # T5 -- aggregate_verdict: 6-row output + graceful empty
    # -----------------------------------------------------------------------
    print("\n--- T5: aggregate_verdict (6-row guarantee + graceful empty) ---")
    try:
        n = 10
        rows = []
        for i in range(n):
            rows.append({
                "ticker": "SPY", "duration_bucket": "short",
                "ticker_name": "SPDR", "underlying_price": 540.0,
                "wall_type": "CALL_WALL", "wall_option_type": "CALL",
                "wall_strike": 560.0, "wall_oi": 80_000, "wall_dte": 3.0,
                "wall_exp": "2026-01-03", "norm_dist_wall": 4.0, "wall_score": 6.93,
                "near_wall": False, "expected_move_1d": 5.0, "iv_rank": 30.0,
                "dans_rayon": True,
                "camp": "ATTAQUE" if i < 7 else "DEFENSE",
                "val_attaque": 1e5 if i < 7 else 0.0,
                "val_defense": 0.0 if i < 7 else 1e5,
                "ctr_attaque": 100.0 if i < 7 else 0.0,
                "ctr_defense": 0.0 if i < 7 else 100.0,
                "at_wall_num": 0, "flow_au_mur_val": 0.0,
            })
        fs_fix = pd.DataFrame(rows)

        verdict = aggregate_verdict(fs_fix)
        check("aggregate_verdict returns 6 rows", len(verdict) == 6, f"got {len(verdict)}")

        spy_short_v = verdict[(verdict["ticker"] == "SPY") & (verdict["duration_bucket"] == "short")]
        check("SPY short has verdict (not Donnees insuffisantes)",
              not spy_short_v.empty and spy_short_v.iloc[0]["verdict"] != "Donnees insuffisantes",
              spy_short_v[["verdict"]].to_string() if not spy_short_v.empty else "empty")

        qqq_long_v = verdict[(verdict["ticker"] == "QQQ") & (verdict["duration_bucket"] == "long")]
        check("QQQ long -> Donnees insuffisantes",
              not qqq_long_v.empty and qqq_long_v.iloc[0]["verdict"] == "Donnees insuffisantes",
              qqq_long_v[["verdict"]].to_string() if not qqq_long_v.empty else "empty")

    except Exception as e:
        print(f"  [FAIL] T5 raised: {e}")
        traceback.print_exc()
        failed += 1

    # -----------------------------------------------------------------------
    # T6 -- build_macro_composite: breadth / divergence flags
    # -----------------------------------------------------------------------
    print("\n--- T6: build_macro_composite ---")
    try:
        vdict = pd.DataFrame([
            {"ticker": "SPY", "duration_bucket": "short", "wall_type": "CALL_WALL",
             "verdict": "Resistance menacee", "conviction": "FORTE",
             "ratio_ad": 2.5, "part_attaque": 70.0},
            {"ticker": "SPY", "duration_bucket": "mid", "wall_type": "CALL_WALL",
             "verdict": "Resistance menacee", "conviction": "FORTE",
             "ratio_ad": 2.5, "part_attaque": 70.0},
            {"ticker": "SPY", "duration_bucket": "long", "wall_type": "CALL_WALL",
             "verdict": "Resistance menacee", "conviction": "FORTE",
             "ratio_ad": 2.5, "part_attaque": 70.0},
            {"ticker": "QQQ", "duration_bucket": "short", "wall_type": "PUT_WALL",
             "verdict": "Support menace", "conviction": "FORTE",
             "ratio_ad": 2.5, "part_attaque": 70.0},
            {"ticker": "QQQ", "duration_bucket": "mid", "wall_type": "CALL_WALL",
             "verdict": "Equilibre", "conviction": "FAIBLE",
             "ratio_ad": 1.0, "part_attaque": 50.0},
            {"ticker": "QQQ", "duration_bucket": "long", "wall_type": "CALL_WALL",
             "verdict": "Equilibre", "conviction": "FAIBLE",
             "ratio_ad": 1.0, "part_attaque": 50.0},
        ])
        summary, detail = build_macro_composite(vdict)

        check("breadth_bullish_count = 3",
              int(summary.iloc[0]["breadth_bullish_count"]) == 3)
        check("breadth_bearish_count = 1",
              int(summary.iloc[0]["breadth_bearish_count"]) == 1)
        check("composite_score = 2",
              int(summary.iloc[0]["composite_score"]) == 2)
        check("composite_label = Bullish",
              summary.iloc[0]["composite_label"] == "Bullish")
        check("cross_ticker_divergence_short = True",
              bool(summary.iloc[0]["cross_ticker_divergence_short"]) is True)
        check("cross_ticker_divergence_mid = False",
              bool(summary.iloc[0]["cross_ticker_divergence_mid"]) is False)
        check("term_structure_divergence_SPY = False",
              bool(summary.iloc[0]["term_structure_divergence_SPY"]) is False)
        check("term_structure_divergence_QQQ = False",
              bool(summary.iloc[0]["term_structure_divergence_QQQ"]) is False)

        # All 6 bullish
        vdict_bull = vdict.copy()
        vdict_bull["wall_type"] = "CALL_WALL"
        vdict_bull["verdict"]   = "Resistance menacee"
        s2, _ = build_macro_composite(vdict_bull)
        check("All 6 bullish -> composite_score=6",
              int(s2.iloc[0]["composite_score"]) == 6)
        check("All 6 bullish -> Strongly Bullish",
              s2.iloc[0]["composite_label"] == "Strongly Bullish")

        # All 6 bearish
        vdict_bear = vdict.copy()
        vdict_bear["wall_type"] = "PUT_WALL"
        vdict_bear["verdict"]   = "Support menace"
        s3, _ = build_macro_composite(vdict_bear)
        check("All 6 bearish -> composite_score=-6",
              int(s3.iloc[0]["composite_score"]) == -6)
        check("All 6 bearish -> Strongly Bearish",
              s3.iloc[0]["composite_label"] == "Strongly Bearish")

    except Exception as e:
        print(f"  [FAIL] T6 raised: {e}")
        traceback.print_exc()
        failed += 1

    # -----------------------------------------------------------------------
    # T7 -- apply_formatting: header->format mapping covers every data row
    # -----------------------------------------------------------------------
    print("\n--- T7: apply_formatting (all-row coverage) ---")
    try:
        import tempfile
        from openpyxl import Workbook as _WB
        from openpyxl import load_workbook as _LW

        wb_tmp = _WB()
        ws_tmp = wb_tmp.active
        ws_tmp.append(["ratio_ad", "verdict", "wall_strike"])
        ws_tmp.append([1.5, "Resistance menacee", 560.0])
        ws_tmp.append([0.7, "Equilibre",           540.0])
        ws_tmp.append([2.2, "Support solide",       510.0])

        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp_path = tmp.name
        wb_tmp.save(tmp_path)

        apply_formatting(tmp_path)

        wb_chk = _LW(tmp_path)
        ws_chk = wb_chk.active

        # Rows 2, 3, 4 should all have the same number_format for col 1 (ratio_ad)
        fmts = {ws_chk.cell(row=r, column=1).number_format for r in range(2, 5)}
        check("All data rows get same number_format (ratio_ad)", len(fmts) == 1, fmts)

        # Verify header row is bold
        hdr_bold = ws_chk.cell(row=1, column=1).font.bold
        check("Header row is bold", hdr_bold is True)

        os.unlink(tmp_path)

    except Exception as e:
        print(f"  [FAIL] T7 raised: {e}")
        traceback.print_exc()
        failed += 1

    # -----------------------------------------------------------------------
    print("\n" + "=" * 60)
    print(f"Results: {passed} passed, {failed} failed")
    print("=" * 60)
    return failed == 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if "--test" in sys.argv:
        ok = _run_tests()
        sys.exit(0 if ok else 1)
    else:
        main()
