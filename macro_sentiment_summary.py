"""
macro_sentiment_summary.py — Resume de sentiment macro SPY/QQQ (volet ETF)
==========================================================================
Remplace macro_wall_analysis.py (conserve sous macro_wall_analysis_legacy.py).

ROLE DU MODULE
--------------
Ce script ne calcule AUCUN verdict, n'appelle AUCUNE API et ne produit AUCUNE
narration. Il condense les exports optioncharts ETF en un resume compact,
deterministe et fidele. Le LLM en aval interprete ; Python calcule.

En aval, un module de decision fait un seul appel a l'API Anthropic avec le
system prompt (framework de decision), le CSV d'analyse actions et le resume
produit ici. Le LLM y rend, par horizon et par ETF : bullish/bearish/neutral,
la position des dealers (long/short gamma), une justification narrative et
l'effet sur les positions actions du jour.

ABANDON DES MURS
----------------
L'ancienne version construisait des « murs » (strikes a fort open interest) et
classait chaque flux en ATTAQUE/DEFENSE par rapport au mur. Cette logique est
entierement abandonnee cote ETF :
  - le rayon de 3 EM autour du mur rejetait la majorite du flux (buckets a
    100 % de « donnees insuffisantes ») ;
  - le bucket court (0-5 DTE) n'avait jamais de mur, l'open interest etant
    concentre sur les mensuelles -> bucket systematiquement aveugle ;
  - le camp ATTAQUE/DEFENSE melangeait deux conventions (gamma vs directionnel)
    et produisait des lectures contradictoires.
La refonte mesure directement, sur TOUT le flux de chaque bucket, sans filtre
spatial : signe du gamma dealer, direction nette, regime de volatilite et
structure par terme.

Disparaissent egalement : build_walls / WALL_RADIUS_EM / DECAY_EM / poids_flux,
les colonnes val_attaque / val_defense, verdict_agrege / camp_dominant /
conviction_agregee, les seuils en percentiles, macro_composite.csv, et
l'exclusion silencieuse des DTE > 60 (desormais agreges dans le bloc D).

TABLES D'ENTREE (dossier optioncharts_etf_downloads/)
-----------------------------------------------------
  1. Options flow                            -> source principale, blocs A/B/D/E
  2. Most active options by ticker           -> spot, IV30, iv_rank (bloc C)
  3. Highest implied volatility by contract  -> structure par terme + skew (bloc C)
  4. High IV rank                            -> iv_rank (bloc C)
  5. Low IV rank                             -> iv_rank (bloc C)
  6. Highest open interest by contract       -> concentration OI par bucket (bloc B)
  7. Most active options by contract         -> ratio volume/OI par bucket (bloc B)

TABLES VOLONTAIREMENT IGNOREES
------------------------------
  8. Highest open interest by ticker  : agregat ticker-level entierement
     redondant avec la table 2 (memes colonnes, meme univers) ; la version
     contract-level (table 6) porte le seul detail utile ici, le strike.
  9. Highest implied volatility by ticker : idem, doublon ticker-level de la
     table 2 ; la structure par terme exige le detail contract-level (table 3).
 10. Unusual option activity by contract : sous-ensemble du flux deja couvert
     par la table 1, avec moins de colonnes (ni sens d'execution, ni valeur
     notionnelle) ; le bloc E livre deja le top flux par valeur.

Toute table utilisee mais absente degrade proprement : le bloc concerne est
omis avec une ligne « # table absente : <nom> » dans le CSV de sortie, les
autres blocs sont produits, le run ne plante pas.

SORTIES
-------
  <prefix>_summary.csv   livrable principal, CSV multi-blocs (sep ';', decimale '.')
  <prefix>_detail.xlsx   feuilles Flow_Scored et Bucket_Summary (audit manuel)
  <prefix>_history.csv   append quotidien du bloc A, valeurs absolues uniquement

Aucun seuil relatif au run (percentile, mediane du jour) n'intervient nulle
part : toutes les valeurs historisees sont absolues et comparables d'un jour a
l'autre. C'etait un defaut bloquant de l'ancienne version.

CLI
---
  python macro_sentiment_summary.py [--input-dir DIR] [--out-prefix PREFIX]
  python macro_sentiment_summary.py --test
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import paths

# ---------------------------------------------------------------------------
# Parametres globaux
# ---------------------------------------------------------------------------
DEFAULT_INPUT_DIR  = str(paths.ETF_DOWNLOADS_DIR)
DEFAULT_OUT_PREFIX = str(paths.MACRO_PREFIX)

UNIVERSE = ["SPY", "QQQ"]

# Horizons. Bornes inclusives des deux cotes.
DURATION_BUCKETS = {
    "short": (0, 5),
    "mid":   (6, 20),
    "long":  (21, 60),
}
HORS_HORIZON_MIN = 61   # flux au-dela : agreges dans une ligne dediee, jamais jetes
HORS_HORIZON     = "hors_horizon"

# Sens d'execution
SIDE_THRESHOLD = 0.6    # >= 0.6 -> ACHAT ; <= 0.4 -> VENTE ; sinon MILIEU

# Lecture du gamma dealer
GEX_LONG_MIN  = 0.10    # gex_ratio > +0.10 -> dealers longs gamma (marche ancre)
GEX_SHORT_MAX = -0.10   # gex_ratio < -0.10 -> dealers courts gamma (amplification)

# Seuils de concordance directionnelle. TOUS absolus : aucun percentile ni
# mediane du run, pour que la valeur historisee reste comparable jour a jour.
NET_FLOW_THRESHOLD   = 0.10   # |net_flow| au-dela duquel le flux a une direction
PUT_CALL_BEARISH_MIN = 1.30   # put/call en valeur au-dela -> biais defensif
PUT_CALL_BULLISH_MAX = 0.77   # ~ 1 / 1.30, symetrique
# Le cahier des charges evoquait « skew > mediane des skews du run ». Un seuil
# relatif au run rendrait la colonne concordance incomparable d'un jour a
# l'autre, ce que la contrainte « aucun seuil relatif au run » interdit
# explicitement pour tout ce qui est historise (le bloc A l'est). On retient
# donc un seuil absolu en points de vol : au-dela de 3 points d'ecart put/call
# OTM, la demande de protection depasse le skew index normal (2-3 points).
SKEW_BEARISH_MIN = 3.0
SKEW_BULLISH_MAX = 0.0   # calls OTM plus cheres que puts OTM : biais haussier franc

# Fiabilite du bucket (consigne de lecture pour le LLM, pas un filtre)
RELIABLE_TAUX_MIN   = 0.40
RELIABLE_N_FLUX_MIN = 10

# Fenetres OTM pour le skew, en fraction du spot
OTM_PUT_LOW   = 0.93
OTM_PUT_HIGH  = 0.97
OTM_CALL_LOW  = 1.03
OTM_CALL_HIGH = 1.07
MIN_OTM_CONTRACTS = 2    # sous ce seuil d'un cote : skew = NA

# Regime de volatilite : iv_rank absolu
IV_RANK_HIGH = 70.0      # au-dela : prime d'evenement
IV_RANK_LOW  = 30.0      # en deca  : regime calme

OI_TOP_N   = 3           # nombre de strikes livres par bucket dans le bloc B
TOP_FLUX_N = 15          # lignes du bloc E

NA = "NA"


# ---------------------------------------------------------------------------
# Detection des fichiers d'entree
# ---------------------------------------------------------------------------
# Chaque table est identifiee par des jetons presents / absents dans le nom de
# fichier normalise (minuscules, dates et numeros retires). Cela tolere les
# variantes de nommage et les dates inserees dans le nom.
#
# must     : tous ces jetons doivent apparaitre
# must_not : aucun de ces jetons ne doit apparaitre
TABLE_SPECS = {
    "flow": dict(
        label="options flow",
        must=["option", "flow"],
        must_not=[],
    ),
    "ticker_stats": dict(
        label="most active options by ticker",
        must=["most", "active"],
        must_not=["contract"],
    ),
    "iv_contracts": dict(
        label="highest implied volatility by contract",
        must=["implied", "volatility", "contract"],
        must_not=["ticker"],
    ),
    "iv_rank_high": dict(
        label="high IV rank",
        must=["high", "iv", "rank"],
        must_not=["low"],
    ),
    "iv_rank_low": dict(
        label="low IV rank",
        must=["low", "iv", "rank"],
        must_not=["high"],
    ),
    "oi_contracts": dict(
        label="highest open interest by contract",
        must=["open", "interest", "contract"],
        must_not=[],
    ),
    "active_contracts": dict(
        label="most active options by contract",
        must=["most", "active", "contract"],
        must_not=[],
    ),
}

# Tables lues par chaque bloc : sert a decider quel bloc omettre.
BLOCK_REQUIREMENTS = {
    "A": ["flow"],
    "B": ["oi_contracts", "active_contracts"],
    "C": ["ticker_stats"],
    "D": ["flow"],
    "E": ["flow"],
}


def normalize_filename(name):
    """Reduire un nom de fichier a ses jetons alphabetiques minuscules."""
    stem = Path(name).stem.lower()
    stem = re.sub(r"\d+", " ", stem)          # retire les dates / numeros
    stem = re.sub(r"[^a-z]+", " ", stem)
    return f" {stem.strip()} "


def matches_spec(filename, spec):
    """Vrai si le nom de fichier porte tous les jetons must et aucun must_not."""
    tokens = normalize_filename(filename)
    if any(bad in tokens for bad in spec["must_not"]):
        return False
    return all(good in tokens for good in spec["must"])


def find_table_file(input_dir, spec):
    """Retourner le CSV le plus recent correspondant au motif, ou None."""
    candidates = []
    for path in sorted(Path(input_dir).glob("*.csv")):
        if matches_spec(path.name, spec):
            candidates.append(path)
    if not candidates:
        return None
    # Le plus recent : mtime d'abord, nom ensuite (les noms dates trient bien).
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name))
    return candidates[-1]


# ---------------------------------------------------------------------------
# Parsing et normalisation
# ---------------------------------------------------------------------------

def normalize_columns(df):
    """strip, minuscules, espaces -> underscores sur les noms de colonnes."""
    df = df.copy()
    df.columns = [
        re.sub(r"\s+", "_", str(col).strip().lower()) for col in df.columns
    ]
    return df


# Le parametre columns= choisit QUELLES colonnes l'export contient, mais pas
# l'intitule de leur en-tete : optioncharts renvoie toujours son libelle
# d'affichage (« Call/Put », « Expiration », « Avg Price », « Option Volume »)
# quel que soit l'identifiant demande (option_type, expiration_date,
# average_price, options_volume). Sans cet alias, le reste du module ne
# retrouve pas ces colonnes sous les noms qu'il attend.
COLUMN_ALIASES = {
    "flow": {"call/put": "option_type", "expiration": "expiration_date", "avg_price": "average_price"},
    "oi_contracts": {"call/put": "option_type"},
    "active_contracts": {"call/put": "option_type", "option_volume": "options_volume"},
    "iv_contracts": {"call/put": "option_type", "expiration": "expiration_date", "option_volume": "options_volume"},
}


def apply_column_aliases(key, df):
    """Renommer les en-tetes reels d'optioncharts vers les noms canoniques du module."""
    aliases = COLUMN_ALIASES.get(key)
    if not aliases:
        return df
    return df.rename(columns={k: v for k, v in aliases.items() if k in df.columns})


def parse_numeric(series):
    """
    Coercer une colonne vers float en tolerant les conventions optioncharts :
    symbole dollar, separateurs de milliers, pourcentages, parentheses
    negatives, espaces insecables.
    Exemples : '$38,549,998.99' -> 38549998.99 ; '92.32%' -> 92.32
    """
    s = (
        pd.Series(series)
        .astype(str)
        .str.replace(" ", "", regex=False)
        .str.replace(",", "", regex=False)
        .str.replace("$", "", regex=False)
        .str.replace("%", "", regex=False)
        .str.strip()
    )
    # (1 234) -> -1234
    neg = s.str.startswith("(") & s.str.endswith(")")
    s = s.str.strip("()")
    out = pd.to_numeric(s, errors="coerce")
    out = out.where(~neg, -out)
    return out


def normalize_iv(series):
    """
    Ramener une colonne d'IV en points de vol (30.0 = 30 %).

    Les exports contract-level expriment l'IV en fraction (0.302 pour 30,2 %)
    alors que les exports ticker-level l'expriment deja en points (22.9). On
    tranche sur la mediane : une IV mediane sous 3.0 ne peut etre qu'une
    fraction (300 % de vol mediane serait aberrant).
    """
    iv = parse_numeric(series)
    if iv.notna().any() and iv.median() <= 3.0:
        iv = iv * 100.0
    return iv


def read_table(path):
    """Lire un CSV et normaliser ses noms de colonnes."""
    df = pd.read_csv(path)
    return normalize_columns(df)


def load_tables(input_dir):
    """
    Charger toutes les tables utiles.

    Retourne (tables, missing) ou tables est un dict cle -> DataFrame (absent
    si le fichier manque ou est illisible) et missing un dict cle -> libelle
    des tables manquantes.
    """
    tables, missing = {}, {}
    for key, spec in TABLE_SPECS.items():
        path = find_table_file(input_dir, spec)
        if path is None:
            missing[key] = spec["label"]
            print(f"[warning] table absente : {spec['label']}")
            continue
        try:
            tables[key] = apply_column_aliases(key, read_table(path))
            print(f"[ok] {spec['label']:<42s} <- {path.name}")
        except Exception as exc:                      # fichier corrompu
            missing[key] = spec["label"]
            print(f"[warning] lecture impossible de {path.name} ({exc})")
    return tables, missing


# ---------------------------------------------------------------------------
# Horizons
# ---------------------------------------------------------------------------

def assign_bucket(dte_series):
    """
    Mapper un DTE vers short / mid / long / hors_horizon.

    Aucun flux n'est jamais exclu : au-dela de HORS_HORIZON_MIN - 1 jours, la
    ligne part dans hors_horizon (bloc D). Un DTE negatif (donnee aberrante)
    est ramene a 0, donc au bucket short. Un DTE illisible reste None : la
    ligne est comptee et signalee, jamais fondue dans un bucket au hasard.
    """
    dte = pd.to_numeric(pd.Series(dte_series), errors="coerce")
    valid = dte.notna()
    clamped = dte.clip(lower=0)

    conditions = [~valid]
    choices = [None]
    for name, (lo, hi) in DURATION_BUCKETS.items():
        conditions.append(valid & (clamped >= lo) & (clamped <= hi))
        choices.append(name)

    buckets = np.select(conditions, choices, default=HORS_HORIZON)
    return pd.Series(buckets, index=dte.index, dtype=object)


def bucket_bounds(bucket):
    """Bornes DTE affichees dans le bloc A."""
    return DURATION_BUCKETS[bucket]


# ---------------------------------------------------------------------------
# Sens d'execution et gamma dealer signe
# ---------------------------------------------------------------------------

def compute_position_ratio(average_price, bid, ask):
    """
    Position de l'execution dans la fourchette : 0 = au bid, 1 = a l'ask.
    Fourchette nulle ou inversee (ask <= bid) : 0.5, soit MILIEU.
    """
    avg = parse_numeric(average_price)
    b   = parse_numeric(bid)
    a   = parse_numeric(ask)
    spread = a - b
    ratio = np.where(spread > 0, (avg - b) / spread.replace(0, np.nan), 0.5)
    ratio = pd.Series(ratio, index=avg.index).fillna(0.5).clip(0, 1)
    return ratio


def classify_trade_side(position_ratio):
    """ACHAT si l'agresseur paye l'ask, VENTE s'il frappe le bid, sinon MILIEU."""
    ratio = pd.Series(position_ratio)
    side = np.select(
        [ratio >= SIDE_THRESHOLD, ratio <= (1 - SIDE_THRESHOLD)],
        ["ACHAT", "VENTE"],
        default="MILIEU",
    )
    return pd.Series(side, index=ratio.index, dtype=object)


def side_sign(trade_side):
    """
    Signe du gamma dealer. Regle unique, sans exception, independante du type
    d'option : l'agresseur ACHETE -> le dealer vend l'option -> dealer short
    gamma -> il amplifie (signe -1). L'agresseur VEND -> dealer long gamma ->
    il freine (signe +1). MILIEU -> 0, la ligne ne porte pas de signe.
    """
    side = pd.Series(trade_side)
    sign = np.select([side == "ACHAT", side == "VENTE"], [-1.0, 1.0], default=0.0)
    return pd.Series(sign, index=side.index, dtype=float)


def compute_gex_flux(sign, total_size, dte):
    """
    Gamma dealer signe d'un flux : signe * taille / sqrt(max(dte, 1)).
    Le 1/sqrt(T) est un proxy de gamma : a taille egale, une echeance courte
    pese davantage sur la couverture du dealer.
    """
    size = parse_numeric(total_size).fillna(0.0)
    d = pd.to_numeric(pd.Series(dte), errors="coerce").fillna(1.0).clip(lower=1.0)
    return pd.Series(sign, index=size.index).astype(float) * size / np.sqrt(d)


def gex_ratio(gex_flux):
    """
    Somme signee / somme des valeurs absolues, borne [-1, +1].
    Vide ou 100 % de flux MILIEU -> NaN (aucun signal exploitable).
    """
    g = pd.Series(gex_flux).astype(float)
    denom = g.abs().sum()
    if denom <= 0:
        return np.nan
    return float(g.sum() / denom)


# ---------------------------------------------------------------------------
# Direction nette : trois signaux independants, jamais fusionnes
# ---------------------------------------------------------------------------

def compute_net_flow(total_value, sentiment):
    """
    Flux directionnel a partir de la colonne sentiment du fournisseur, qui
    integre deja le sens d'execution. Borne [-1, +1]. Le denominateur inclut
    les flux neutres : ils diluent le signal, ce qui est le comportement voulu.
    """
    value = parse_numeric(total_value).fillna(0.0)
    sent  = pd.Series(sentiment).astype(str).str.lower().str.strip()
    total = value.sum()
    if total <= 0:
        return np.nan
    bullish = value[sent == "bullish"].sum()
    bearish = value[sent == "bearish"].sum()
    return float((bullish - bearish) / total)


def compute_put_call_value(total_value, option_type):
    """Put/call en valeur notionnelle. Aucun call dans le bucket -> NA."""
    value = parse_numeric(total_value).fillna(0.0)
    kind  = pd.Series(option_type).astype(str).str.upper().str.strip()
    call_value = value[kind == "CALL"].sum()
    put_value  = value[kind == "PUT"].sum()
    if call_value <= 0:
        return np.nan
    return float(put_value / call_value)


def compute_skew(iv_rows, spot):
    """
    Skew en points de vol : IV moyenne des puts OTM moins IV moyenne des calls
    OTM, sur les fenetres [0.93 ; 0.97] et [1.03 ; 1.07] du spot.

    Moins de MIN_OTM_CONTRACTS contrats d'un cote -> NA, jamais de crash.
    Un skew eleve traduit une demande de protection, donc un biais defensif.
    """
    if iv_rows is None or len(iv_rows) == 0 or spot is None or not np.isfinite(spot) or spot <= 0:
        return np.nan

    rows = iv_rows.copy()
    rows["strike"] = parse_numeric(rows["strike"])
    rows["iv_pts"] = normalize_iv(rows["implied_volatility"])
    rows["kind"]   = rows["option_type"].astype(str).str.upper().str.strip()
    rows = rows[rows["strike"].notna() & rows["iv_pts"].notna()]

    puts = rows[
        (rows["kind"] == "PUT")
        & (rows["strike"] >= spot * OTM_PUT_LOW)
        & (rows["strike"] <= spot * OTM_PUT_HIGH)
    ]
    calls = rows[
        (rows["kind"] == "CALL")
        & (rows["strike"] >= spot * OTM_CALL_LOW)
        & (rows["strike"] <= spot * OTM_CALL_HIGH)
    ]
    if len(puts) < MIN_OTM_CONTRACTS or len(calls) < MIN_OTM_CONTRACTS:
        return np.nan
    return float(puts["iv_pts"].mean() - calls["iv_pts"].mean())


def count_signaux_dispo(net_flow, skew, put_call):
    """
    Nombre de signaux directionnels reellement disponibles (non NA), de 0 a 3.

    Se lit conjointement a la concordance : 1 signal aligne sur 1 disponible
    n'a pas le meme poids que 1 sur 3. Le skew etant frequemment NA (source
    biaisee vers les ailes), cette colonne evite au LLM de sur-interpreter une
    concordance basse qui ne traduit qu'un manque de donnees.
    """
    return int(sum(
        1 for value in (net_flow, skew, put_call)
        if value is not None and np.isfinite(value)
    ))


def compute_concordance(net_flow, skew, put_call):
    """
    Nombre de signaux (net_flow, skew, put_call) pointant dans le meme sens,
    de 0 a 3. Un signal NA ne compte pas. Le CSV livre les trois valeurs ET la
    concordance : c'est le LLM qui tranche le verdict, pas le script.
    """
    bearish = bullish = 0

    if net_flow is not None and np.isfinite(net_flow):
        if net_flow < -NET_FLOW_THRESHOLD:
            bearish += 1
        elif net_flow > NET_FLOW_THRESHOLD:
            bullish += 1

    if skew is not None and np.isfinite(skew):
        if skew > SKEW_BEARISH_MIN:
            bearish += 1
        elif skew < SKEW_BULLISH_MAX:
            bullish += 1

    if put_call is not None and np.isfinite(put_call):
        if put_call > PUT_CALL_BEARISH_MIN:
            bearish += 1
        elif put_call < PUT_CALL_BULLISH_MAX:
            bullish += 1

    return max(bearish, bullish)


# ---------------------------------------------------------------------------
# Preparation du flux
# ---------------------------------------------------------------------------

FLOW_DETAIL_COLS = [
    "ticker", "bucket", "dte", "expiration_date", "strike", "option_type",
    "sentiment", "flow_type", "total_value", "total_value_musd", "total_size",
    "average_price", "bid_at_execution", "ask_at_execution",
    "position_ratio", "trade_side", "signe", "gex_flux", "traded_at",
]


def score_flow(flow_df):
    """
    Filtrer le flux sur l'univers, scorer chaque ligne (sens d'execution,
    signe dealer, gex_flux) et lui affecter son bucket. Aucune ligne n'est
    exclue pour cause de DTE : les echeances lointaines partent dans
    hors_horizon.
    """
    f = flow_df.copy()

    if "ticker" not in f.columns:
        return pd.DataFrame(columns=FLOW_DETAIL_COLS)

    f["ticker"] = f["ticker"].astype(str).str.upper().str.strip()
    before = len(f)
    f = f[f["ticker"].isin(UNIVERSE)].copy()
    print(f"[info] flux : {before} lignes -> {len(f)} sur {'/'.join(UNIVERSE)}")

    if f.empty:
        return pd.DataFrame(columns=FLOW_DETAIL_COLS)

    f["option_type"] = f["option_type"].astype(str).str.upper().str.strip()
    f["sentiment"]   = f["sentiment"].astype(str).str.lower().str.strip()
    f["flow_type"]   = f.get("type", pd.Series("", index=f.index)).astype(str).str.lower().str.strip()

    f["total_value"] = parse_numeric(f["total_value"])
    f["total_size"]  = parse_numeric(f["total_size"])
    f["strike"]      = parse_numeric(f["strike"])
    f["dte"]         = parse_numeric(f["dte"])
    f["total_value_musd"] = f["total_value"] / 1e6

    f["position_ratio"] = compute_position_ratio(
        f["average_price"], f["bid_at_execution"], f["ask_at_execution"]
    )
    f["trade_side"] = classify_trade_side(f["position_ratio"])
    f["signe"]      = side_sign(f["trade_side"])
    f["gex_flux"]   = compute_gex_flux(f["signe"], f["total_size"], f["dte"])
    f["bucket"]     = assign_bucket(f["dte"])

    unknown = f["bucket"].isna().sum()
    if unknown:
        print(f"[warning] {unknown} flux sans DTE exploitable : ecartes du resume")
        f = f[f["bucket"].notna()].copy()

    n_hors = int((f["bucket"] == HORS_HORIZON).sum())
    if n_hors:
        musd = f.loc[f["bucket"] == HORS_HORIZON, "total_value_musd"].sum()
        print(f"[info] {n_hors} flux au-dela de {HORS_HORIZON_MIN - 1} DTE "
              f"({musd:.1f} M$) agreges dans le bloc hors_horizon")

    for col in FLOW_DETAIL_COLS:
        if col not in f.columns:
            f[col] = np.nan
    return f.reset_index(drop=True)


def resolve_spots(tables, flow_df):
    """
    Spot par ticker, depuis Most active by ticker. Si la table manque, repli
    sur le dernier underlying_price_at_execution du flux brut (mieux qu'un NA
    qui ferait tomber tout le calcul de skew).
    """
    spots = {}
    ticker_stats = tables.get("ticker_stats")
    if ticker_stats is not None and "underlying_price" in ticker_stats.columns:
        stats = ticker_stats.copy()
        stats["ticker"] = stats["ticker"].astype(str).str.upper().str.strip()
        stats = stats[stats["ticker"].isin(UNIVERSE)]
        for _, row in stats.iterrows():
            price = parse_numeric(pd.Series([row["underlying_price"]])).iloc[0]
            if np.isfinite(price) and price > 0:
                spots[row["ticker"]] = float(price)

    missing = [t for t in UNIVERSE if t not in spots]
    if missing and flow_df is not None and not flow_df.empty:
        if "underlying_price_at_execution" in flow_df.columns:
            fallback = flow_df.copy()
            fallback["ticker"] = fallback["ticker"].astype(str).str.upper().str.strip()
            fallback["px"] = parse_numeric(fallback["underlying_price_at_execution"])
            for ticker in missing:
                px = fallback.loc[fallback["ticker"] == ticker, "px"].dropna()
                if not px.empty:
                    spots[ticker] = float(px.iloc[-1])
                    print(f"[warning] spot {ticker} repris du flux ({spots[ticker]:.2f})")
    return spots


# ---------------------------------------------------------------------------
# Bloc A — sentiment par horizon
# ---------------------------------------------------------------------------

BLOC_A_COLS = [
    "ticker", "bucket", "dte_min", "dte_max", "n_flux", "flux_brut_musd",
    "taux_exploitable", "gex_ratio", "net_flow", "skew", "put_call_value",
    "concordance", "n_signaux_dispo", "iv_bucket",
]


def iv_rows_for(tables, ticker, bucket=None):
    """Sous-ensemble de Highest IV by contract pour un ticker (et un bucket)."""
    iv = tables.get("iv_contracts")
    if iv is None or "ticker" not in iv.columns:
        return None
    rows = iv.copy()
    rows["ticker"] = rows["ticker"].astype(str).str.upper().str.strip()
    rows = rows[rows["ticker"] == ticker]
    if rows.empty:
        return rows
    rows["bucket"] = assign_bucket(rows["dte"])
    if bucket is not None:
        rows = rows[rows["bucket"] == bucket]
    return rows


def mean_iv(iv_rows):
    """IV moyenne d'un ensemble de contrats, en points de vol. Vide -> NaN."""
    if iv_rows is None or len(iv_rows) == 0:
        return np.nan
    iv = normalize_iv(iv_rows["implied_volatility"])
    if iv.notna().sum() == 0:
        return np.nan
    return float(iv.mean())


def build_bloc_a(flow_scored, tables, spots):
    """Une ligne par (ticker x bucket), les 6 lignes sont toujours produites."""
    rows = []
    for ticker in UNIVERSE:
        spot = spots.get(ticker)
        for bucket in DURATION_BUCKETS:
            dte_min, dte_max = bucket_bounds(bucket)
            sub = flow_scored[
                (flow_scored["ticker"] == ticker) & (flow_scored["bucket"] == bucket)
            ] if not flow_scored.empty else flow_scored

            n_flux = int(len(sub))
            if n_flux == 0:
                skew_vide = compute_skew(iv_rows_for(tables, ticker, bucket), spot)
                rows.append({
                    "ticker": ticker, "bucket": bucket,
                    "dte_min": dte_min, "dte_max": dte_max,
                    "n_flux": 0, "flux_brut_musd": 0.0,
                    "taux_exploitable": np.nan, "gex_ratio": np.nan,
                    "net_flow": np.nan, "skew": skew_vide,
                    "put_call_value": np.nan, "concordance": 0,
                    "n_signaux_dispo": count_signaux_dispo(np.nan, skew_vide, np.nan),
                    "iv_bucket": mean_iv(iv_rows_for(tables, ticker, bucket)),
                })
                continue

            pct_milieu = float((sub["trade_side"] == "MILIEU").mean())
            skew  = compute_skew(iv_rows_for(tables, ticker, bucket), spot)
            nf    = compute_net_flow(sub["total_value"], sub["sentiment"])
            pc    = compute_put_call_value(sub["total_value"], sub["option_type"])

            rows.append({
                "ticker": ticker, "bucket": bucket,
                "dte_min": dte_min, "dte_max": dte_max,
                "n_flux": n_flux,
                "flux_brut_musd": float(sub["total_value"].sum() / 1e6),
                "taux_exploitable": 1.0 - pct_milieu,
                "gex_ratio": gex_ratio(sub["gex_flux"]),
                "net_flow": nf,
                "skew": skew,
                "put_call_value": pc,
                "concordance": compute_concordance(nf, skew, pc),
                "n_signaux_dispo": count_signaux_dispo(nf, skew, pc),
                "iv_bucket": mean_iv(iv_rows_for(tables, ticker, bucket)),
            })
    return pd.DataFrame(rows, columns=BLOC_A_COLS)


# ---------------------------------------------------------------------------
# Bloc B — structure et concentration
# ---------------------------------------------------------------------------

BLOC_B_COLS = ["ticker", "bucket", "oi_top3_strikes", "oi_concentration", "vol_oi_ratio"]


def format_oi(value):
    """120345 -> '120k' ; 850 -> '850'."""
    if not np.isfinite(value):
        return NA
    if abs(value) >= 1000:
        return f"{value / 1000:.0f}k"
    return f"{value:.0f}"


def format_strike_tag(strike, option_type):
    """650.0 + PUT -> '650P'."""
    kind = str(option_type).upper().strip()
    letter = "P" if kind.startswith("P") else "C"
    return f"{strike:g}{letter}"


def build_bloc_b(tables):
    """
    Strikes livres bruts : pas de selection de « mur », pas de distance au
    spot. Le LLM juge de leur pertinence.
    """
    oi_df     = tables.get("oi_contracts")
    active_df = tables.get("active_contracts")

    oi = None
    if oi_df is not None and "ticker" in oi_df.columns:
        oi = oi_df.copy()
        oi["ticker"] = oi["ticker"].astype(str).str.upper().str.strip()
        oi = oi[oi["ticker"].isin(UNIVERSE)].copy()
        oi["open_interest"] = parse_numeric(oi["open_interest"])
        oi["strike"] = parse_numeric(oi["strike"])
        oi["bucket"] = assign_bucket(oi["dte"])

    act = None
    if active_df is not None and "ticker" in active_df.columns:
        act = active_df.copy()
        act["ticker"] = act["ticker"].astype(str).str.upper().str.strip()
        act = act[act["ticker"].isin(UNIVERSE)].copy()
        act["options_volume"] = parse_numeric(act["options_volume"])
        act["open_interest"]  = parse_numeric(act["open_interest"])
        act["bucket"] = assign_bucket(act["dte"])

    rows = []
    for ticker in UNIVERSE:
        for bucket in DURATION_BUCKETS:
            top3, concentration, vol_oi = NA, np.nan, np.nan

            if oi is not None:
                sub = oi[(oi["ticker"] == ticker) & (oi["bucket"] == bucket)]
                sub = sub[sub["open_interest"].notna() & sub["strike"].notna()]
                total_oi = sub["open_interest"].sum()
                if not sub.empty and total_oi > 0:
                    best = sub.nlargest(OI_TOP_N, "open_interest")
                    top3 = "|".join(
                        f"{format_strike_tag(r.strike, r.option_type)}:{format_oi(r.open_interest)}"
                        for r in best.itertuples()
                    )
                    concentration = float(best["open_interest"].sum() / total_oi)

            if act is not None:
                sub = act[(act["ticker"] == ticker) & (act["bucket"] == bucket)]
                oi_sum  = sub["open_interest"].sum()
                vol_sum = sub["options_volume"].sum()
                if oi_sum > 0:
                    vol_oi = float(vol_sum / oi_sum)

            rows.append({
                "ticker": ticker, "bucket": bucket,
                "oi_top3_strikes": top3,
                "oi_concentration": concentration,
                "vol_oi_ratio": vol_oi,
            })
    return pd.DataFrame(rows, columns=BLOC_B_COLS)


# ---------------------------------------------------------------------------
# Bloc C — regime de volatilite
# ---------------------------------------------------------------------------

BLOC_C_COLS = ["ticker", "spot", "iv30", "iv_rank", "term_slope", "skew_global"]


def resolve_iv_rank(tables, ticker):
    """
    iv_rank absolu du ticker. Les tables High IV rank / Low IV rank exportent
    le meme univers complet trie dans les deux sens : la simple presence dans
    l'une ou l'autre ne signale rien. On lit donc la valeur, jamais
    l'appartenance, et on la compare a des seuils absolus (IV_RANK_HIGH /
    IV_RANK_LOW) documentes dans l'en-tete du CSV.
    """
    for key in ("iv_rank_high", "iv_rank_low", "ticker_stats"):
        df = tables.get(key)
        if df is None or "iv_rank" not in df.columns or "ticker" not in df.columns:
            continue
        sub = df.copy()
        sub["ticker"] = sub["ticker"].astype(str).str.upper().str.strip()
        sub = sub[sub["ticker"] == ticker]
        if sub.empty:
            continue
        rank = parse_numeric(sub["iv_rank"]).dropna()
        if not rank.empty:
            return float(rank.iloc[0])
    return np.nan


def resolve_iv30(tables, ticker):
    """IV 30 jours du ticker, en points de vol."""
    stats = tables.get("ticker_stats")
    if stats is None or "implied_volatility_30d" not in stats.columns:
        return np.nan
    sub = stats.copy()
    sub["ticker"] = sub["ticker"].astype(str).str.upper().str.strip()
    sub = sub[sub["ticker"] == ticker]
    if sub.empty:
        return np.nan
    iv = parse_numeric(sub["implied_volatility_30d"]).dropna()
    return float(iv.iloc[0]) if not iv.empty else np.nan


def build_bloc_c(tables, spots, bloc_a):
    """
    term_slope = IV du bucket court / IV du bucket long.
    > 1 : backwardation, stress immediat price ; < 1 : contango, regime normal.
    """
    rows = []
    for ticker in UNIVERSE:
        spot = spots.get(ticker, np.nan)

        iv_short = iv_long = np.nan
        if not bloc_a.empty:
            sub = bloc_a[bloc_a["ticker"] == ticker].set_index("bucket")
            if "short" in sub.index:
                iv_short = sub.loc["short", "iv_bucket"]
            if "long" in sub.index:
                iv_long = sub.loc["long", "iv_bucket"]

        term_slope = np.nan
        if np.isfinite(iv_short) and np.isfinite(iv_long) and iv_long > 0:
            term_slope = float(iv_short / iv_long)

        rows.append({
            "ticker": ticker,
            "spot": float(spot) if spot is not None and np.isfinite(spot) else np.nan,
            "iv30": resolve_iv30(tables, ticker),
            "iv_rank": resolve_iv_rank(tables, ticker),
            "term_slope": term_slope,
            "skew_global": compute_skew(iv_rows_for(tables, ticker), spots.get(ticker)),
        })
    return pd.DataFrame(rows, columns=BLOC_C_COLS)


# ---------------------------------------------------------------------------
# Bloc D — hors horizon
# ---------------------------------------------------------------------------

BLOC_D_COLS = ["ticker", "n_flux", "flux_brut_musd", "gex_ratio", "net_flow", "plus_gros_flux"]


def describe_flow(row):
    """'PUT 625 77DTE 38.5M VENTE'."""
    return (
        f"{str(row['option_type']).upper()} {row['strike']:g} "
        f"{row['dte']:.0f}DTE {row['total_value'] / 1e6:.1f}M {row['trade_side']}"
    )


def build_bloc_d(flow_scored):
    """
    Le flux au-dela de l'horizon long n'est jamais jete : il est agrege ici,
    une ligne par ticker. L'ancienne version l'excluait silencieusement, ce
    qui rendait invisible le plus gros ordre du fichier.
    """
    rows = []
    for ticker in UNIVERSE:
        sub = flow_scored[
            (flow_scored["ticker"] == ticker) & (flow_scored["bucket"] == HORS_HORIZON)
        ] if not flow_scored.empty else flow_scored

        if len(sub) == 0:
            rows.append({
                "ticker": ticker, "n_flux": 0, "flux_brut_musd": 0.0,
                "gex_ratio": np.nan, "net_flow": np.nan, "plus_gros_flux": NA,
            })
            continue

        biggest = sub.loc[sub["total_value"].idxmax()]
        rows.append({
            "ticker": ticker,
            "n_flux": int(len(sub)),
            "flux_brut_musd": float(sub["total_value"].sum() / 1e6),
            "gex_ratio": gex_ratio(sub["gex_flux"]),
            "net_flow": compute_net_flow(sub["total_value"], sub["sentiment"]),
            "plus_gros_flux": describe_flow(biggest),
        })
    return pd.DataFrame(rows, columns=BLOC_D_COLS)


# ---------------------------------------------------------------------------
# Bloc E — top flux
# ---------------------------------------------------------------------------

BLOC_E_COLS = [
    "ticker", "dte", "strike", "option_type", "total_value_musd",
    "trade_side", "sentiment_fournisseur",
]


def build_bloc_e(flow_scored, limit=TOP_FLUX_N):
    """Les plus gros ordres du jour, tous buckets et tickers confondus."""
    if flow_scored is None or flow_scored.empty:
        return pd.DataFrame(columns=BLOC_E_COLS)

    top = flow_scored.nlargest(limit, "total_value").copy()
    out = pd.DataFrame({
        "ticker": top["ticker"],
        "dte": top["dte"],
        "strike": top["strike"],
        "option_type": top["option_type"],
        "total_value_musd": top["total_value"] / 1e6,
        "trade_side": top["trade_side"],
        "sentiment_fournisseur": top["sentiment"],
    })
    return out.reset_index(drop=True)[BLOC_E_COLS]


# ---------------------------------------------------------------------------
# Rendu du CSV multi-blocs
# ---------------------------------------------------------------------------
# L'en-tete de lecture fait partie du contrat : c'est la cle de lecture du LLM.
# Il est construit a partir des constantes du module pour ne jamais desynchroniser.

SEP = ";"

BLOCK_TITLES = {
    "A": "BLOC_A_SENTIMENT_PAR_HORIZON",
    "B": "BLOC_B_STRUCTURE",
    "C": "BLOC_C_REGIME_VOL",
    "D": "BLOC_D_HORS_HORIZON",
    "E": "BLOC_E_TOP_FLUX",
}

# Precision d'arrondi par colonne (2-3 decimales).
ROUNDING = {
    "flux_brut_musd": 2, "taux_exploitable": 2, "gex_ratio": 2, "net_flow": 2,
    "skew": 2, "put_call_value": 2, "iv_bucket": 1,
    "oi_concentration": 2, "vol_oi_ratio": 2,
    "spot": 2, "iv30": 1, "iv_rank": 1, "term_slope": 2, "skew_global": 2,
    "total_value_musd": 2, "dte": 0,
}

# Colonnes rendues sans decimale superflue : 625.0 -> 625, 5.5 -> 5.5.
COMPACT_COLUMNS = {"strike"}


def format_value(column, value):
    """Formater une cellule : decimale point, NA explicite, pas de notation sci."""
    if value is None:
        return NA
    if isinstance(value, float) and not np.isfinite(value):
        return NA
    if isinstance(value, str):
        return value if value.strip() else NA
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    if isinstance(value, (float, np.floating)):
        if column in COMPACT_COLUMNS:
            return f"{round(float(value), 2):g}"
        digits = ROUNDING.get(column, 2)
        return f"{round(float(value), digits):.{digits}f}"
    return str(value)


def render_block(key, df, missing_label=None, quote_columns=()):
    """
    Rendre un bloc. Table absente -> titre du bloc suivi de la seule ligne
    « # table absente : <nom> », les autres blocs restent produits.
    """
    lines = [f"[{BLOCK_TITLES[key]}]"]
    if missing_label is not None:
        lines.append(f"# table absente : {missing_label}")
        return lines

    lines.append(SEP.join(df.columns))
    for _, row in df.iterrows():
        cells = []
        for col in df.columns:
            text = format_value(col, row[col])
            if col in quote_columns and text != NA:
                text = f'"{text}"'
            cells.append(text)
        lines.append(SEP.join(cells))
    return lines


def build_header(run_dt):
    """Cle de lecture destinee au LLM, generee depuis les constantes."""
    return [
        f"# MACRO SENTIMENT SUMMARY - {'/'.join(UNIVERSE)} - genere le "
        f"{run_dt.strftime('%Y-%m-%d %H:%M')}",
        f"# Lecture : gex_ratio>{GEX_LONG_MIN:+.2f} dealers longs gamma (marche ancre) ; "
        f"<{GEX_SHORT_MAX:+.2f} courts gamma (amplification).",
        "# net_flow/skew/put_call = direction ; concordance = nb de signaux alignes, "
        "a lire sur n_signaux_dispo (nb de signaux non NA).",
        f"# taux_exploitable<{RELIABLE_TAUX_MIN:.2f} ou n_flux<{RELIABLE_N_FLUX_MIN} : "
        "bucket peu fiable. term_slope>1 : stress immediat.",
        f"# Seuils concordance : net_flow +/-{NET_FLOW_THRESHOLD:.2f} ; "
        f"skew bear>{SKEW_BEARISH_MIN:.1f} bull<{SKEW_BULLISH_MAX:.1f} pts de vol ; "
        f"put_call bear>{PUT_CALL_BEARISH_MIN:.2f} bull<{PUT_CALL_BULLISH_MAX:.2f}.",
        f"# iv_rank absolu : >{IV_RANK_HIGH:.0f} prime d'evenement ; "
        f"<{IV_RANK_LOW:.0f} regime calme. Tous les seuils sont absolus, "
        "aucun percentile du run.",
        "# skew/iv_bucket viennent du screener Highest IV by contract, biaise vers "
        "les ailes : NA frequent, a lire avec prudence.",
        "# Valeurs en M$ ; NA = donnee indisponible ; decimale = point.",
    ]


def build_summary_lines(blocs, missing_blocks, run_dt):
    """Assembler l'integralite du CSV multi-blocs."""
    lines = build_header(run_dt)
    # Seul plus_gros_flux est guillemete : c'est le seul champ en texte libre.
    # oi_top3_strikes ne contient jamais le separateur, il reste nu.
    order = [
        ("A", ()),
        ("B", ()),
        ("C", ()),
        ("D", ("plus_gros_flux",)),
        ("E", ()),
    ]
    for key, quoted in order:
        lines.append("")
        lines.extend(
            render_block(key, blocs.get(key), missing_blocks.get(key), quote_columns=quoted)
        )
    return lines


def write_summary_csv(path, lines):
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[ok] ecrit {paths.relative(path)} ({os.path.getsize(path):,} octets)")


# ---------------------------------------------------------------------------
# Sorties annexes
# ---------------------------------------------------------------------------

def write_detail_xlsx(path, flow_scored, bloc_a, bloc_b):
    """
    Classeur d'audit : Flow_Scored (flux ligne a ligne) et Bucket_Summary
    (blocs A et B fusionnes en tableau).
    """
    flow_out = (
        flow_scored.reindex(columns=FLOW_DETAIL_COLS)
        if flow_scored is not None and not flow_scored.empty
        else pd.DataFrame(columns=FLOW_DETAIL_COLS)
    )
    summary = bloc_a.merge(bloc_b, on=["ticker", "bucket"], how="left")

    out_path = path
    if os.path.exists(out_path):
        try:
            os.remove(out_path)
        except PermissionError:
            out_path = paths.choose_output_path(path)
            print(f"[warning] {path} verrouille, ecriture dans {out_path}")

    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        flow_out.to_excel(writer, sheet_name="Flow_Scored", index=False)
        summary.to_excel(writer, sheet_name="Bucket_Summary", index=False)
    print(f"[ok] ecrit {paths.relative(out_path)}")
    return out_path


HISTORY_COLS = ["signal_date", "date_inserted"] + BLOC_A_COLS


def append_history(path, bloc_a, signal_date, run_date):
    """
    Append quotidien du bloc A. Un re-run le meme jour remplace les lignes de
    ce signal_date au lieu de les dupliquer. Toutes les colonnes historisees
    sont absolues, donc comparables d'un jour a l'autre.
    """
    rows = bloc_a.copy()
    rows.insert(0, "date_inserted", str(run_date))
    rows.insert(0, "signal_date", str(signal_date))
    rows = rows.reindex(columns=HISTORY_COLS)

    if os.path.exists(path):
        try:
            history = pd.read_csv(path)
            history["signal_date"] = history["signal_date"].astype(str)
            history = history[history["signal_date"] != str(signal_date)]
            history = pd.concat([history, rows], ignore_index=True)
        except Exception as exc:
            print(f"[warning] historique illisible ({exc}) : reinitialise")
            history = rows
    else:
        history = rows

    history.to_csv(path, index=False)
    print(f"[ok] historique {paths.relative(path)} : {len(rows)} ligne(s) pour {signal_date}")
    return history


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def resolve_missing_blocks(missing):
    """Bloc -> libelle de la premiere table requise manquante."""
    missing_blocks = {}
    for block, required in BLOCK_REQUIREMENTS.items():
        absent = [missing[k] for k in required if k in missing]
        if absent:
            missing_blocks[block] = ", ".join(absent)
    return missing_blocks


def run_analysis(input_dir, out_prefix, run_dt=None):
    """
    Executer le pipeline complet et ecrire les trois sorties.

    Point d'entree bibliotheque : cree lui-meme le dossier de destination du
    prefixe, pour ne pas dependre d'un appel prealable a paths.ensure_outputs()
    (les tests appellent cette fonction avec un prefixe en dossier temporaire).
    """
    run_dt = run_dt or datetime.now()
    Path(out_prefix).parent.mkdir(parents=True, exist_ok=True)

    tables, missing = load_tables(input_dir)
    missing_blocks = resolve_missing_blocks(missing)

    flow_scored = (
        score_flow(tables["flow"]) if "flow" in tables
        else pd.DataFrame(columns=FLOW_DETAIL_COLS)
    )
    spots = resolve_spots(tables, tables.get("flow"))

    bloc_a = build_bloc_a(flow_scored, tables, spots)
    bloc_b = build_bloc_b(tables)
    bloc_c = build_bloc_c(tables, spots, bloc_a)
    bloc_d = build_bloc_d(flow_scored)
    bloc_e = build_bloc_e(flow_scored)

    blocs = {"A": bloc_a, "B": bloc_b, "C": bloc_c, "D": bloc_d, "E": bloc_e}

    summary_path = f"{out_prefix}_summary.csv"
    detail_path  = f"{out_prefix}_detail.xlsx"
    history_path = f"{out_prefix}_history.csv"

    lines = build_summary_lines(blocs, missing_blocks, run_dt)
    write_summary_csv(summary_path, lines)
    write_detail_xlsx(detail_path, flow_scored, bloc_a, bloc_b)

    signal_date = run_dt.date() - timedelta(days=1)   # seance couverte par l'export
    if "A" not in missing_blocks:
        append_history(history_path, bloc_a, signal_date, run_dt.date())
    else:
        print("[warning] bloc A indisponible : historique non alimente")

    return {
        "blocs": blocs,
        "flow_scored": flow_scored,
        "missing_blocks": missing_blocks,
        "summary_path": summary_path,
        "detail_path": detail_path,
        "history_path": history_path,
        "lines": lines,
    }


def _run_tests():
    """
    Deleguer a tests/test_macro_sentiment_summary.py.

    Import paresseux : un run de production ne charge pas la suite de tests, et
    un dossier tests/ absent ne casse que --test, pas le pipeline.
    """
    sys.path.insert(0, str(paths.ROOT / "tests"))
    from test_macro_sentiment_summary import run_tests
    return run_tests()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Resume de sentiment macro SPY/QQQ a partir des exports optioncharts ETF."
    )
    parser.add_argument("--input-dir", default=DEFAULT_INPUT_DIR,
                        help=f"dossier des CSV (defaut : {paths.relative(DEFAULT_INPUT_DIR)})")
    parser.add_argument("--out-prefix", default=DEFAULT_OUT_PREFIX,
                        help=f"prefixe des fichiers de sortie "
                             f"(defaut : {paths.relative(DEFAULT_OUT_PREFIX)})")
    parser.add_argument("--test", action="store_true",
                        help="executer les tests unitaires integres")
    args = parser.parse_args(argv)

    if args.test:
        return 0 if _run_tests() else 1

    if not os.path.isdir(args.input_dir):
        print(f"[erreur] dossier introuvable : {args.input_dir}", file=sys.stderr)
        return 1

    paths.ensure_outputs()
    print("=" * 66)
    print("macro_sentiment_summary.py  --  resume macro SPY/QQQ")
    print("=" * 66)
    run_analysis(args.input_dir, args.out_prefix)
    print("[ok] termine")
    return 0


if __name__ == "__main__":
    sys.exit(main())
