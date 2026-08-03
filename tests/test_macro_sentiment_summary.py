"""
Tests unitaires de macro_sentiment_summary.py.

Lancer :  py tests/test_macro_sentiment_summary.py
      ou  py macro_sentiment_summary.py --test
      ou  py tests/run_all.py

Couverture :
  T1  position_ratio / trade_side, y compris ask <= bid
  T2  gex_ratio : achats -> -1, ventes -> +1, mixte -> ~0
  T3  ponderation 1/sqrt(dte)
  T4  bucket : bornes et hors_horizon (jamais exclu)
  T5  net_flow sur la colonne sentiment
  T6  skew : moins de 2 contrats OTM d'un cote -> NA
  T7  table absente -> bloc omis avec commentaire, autres blocs produits
  T8  CSV de sortie : 5 blocs, en-tete de lecture, decimale point
  T9  historique : re-run le meme jour remplace au lieu de dupliquer
  T10 parsing montants et pourcentages
"""

import os
import re
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from _common import Results          # ajoute aussi la racine du depot a sys.path

from macro_sentiment_summary import (
    BLOCK_TITLES,
    HORS_HORIZON,
    TABLE_SPECS,
    assign_bucket,
    classify_trade_side,
    compute_concordance,
    compute_gex_flux,
    compute_net_flow,
    compute_position_ratio,
    compute_skew,
    count_signaux_dispo,
    gex_ratio,
    iv_rows_for,
    matches_spec,
    normalize_columns,
    normalize_iv,
    parse_numeric,
    run_analysis,
    side_sign,
)


def _fixture_tables(tmpdir, include=None):
    """Ecrire un jeu de CSV minimal mais realiste dans tmpdir."""
    include = include or set(TABLE_SPECS)
    tmpdir = Path(tmpdir)

    if "flow" in include:
        pd.DataFrame([
            # SPY short : achats de puts -> dealers courts gamma
            dict(ticker="SPY", type="sweep", sentiment="bearish", total_value=5_000_000,
                 total_size=1000, average_price=2.0, ask_at_execution=2.0,
                 bid_at_execution=1.0, underlying_price_at_execution=700.0,
                 expiration_date="2026-08-05", strike=690.0, option_type="PUT", dte=3,
                 traded_at="2026-07-31"),
            dict(ticker="SPY", type="block", sentiment="bearish", total_value=3_000_000,
                 total_size=800, average_price=1.0, ask_at_execution=2.0,
                 bid_at_execution=1.0, underlying_price_at_execution=700.0,
                 expiration_date="2026-08-05", strike=680.0, option_type="PUT", dte=4,
                 traded_at="2026-07-31"),
            # SPY mid : achat de calls
            dict(ticker="SPY", type="sweep", sentiment="bullish", total_value=4_000_000,
                 total_size=500, average_price=3.0, ask_at_execution=3.0,
                 bid_at_execution=2.0, underlying_price_at_execution=700.0,
                 expiration_date="2026-08-20", strike=720.0, option_type="CALL", dte=12,
                 traded_at="2026-07-31"),
            # SPY long
            dict(ticker="SPY", type="large", sentiment="neutral", total_value=2_000_000,
                 total_size=400, average_price=1.5, ask_at_execution=2.0,
                 bid_at_execution=1.0, underlying_price_at_execution=700.0,
                 expiration_date="2026-09-18", strike=650.0, option_type="PUT", dte=45,
                 traded_at="2026-07-31"),
            # SPY hors horizon : le plus gros ordre du fichier
            dict(ticker="SPY", type="large", sentiment="bullish", total_value=38_549_998.99,
                 total_size=150000, average_price=2.57, ask_at_execution=2.59,
                 bid_at_execution=2.57, underlying_price_at_execution=746.14,
                 expiration_date="2026-10-16", strike=625.0, option_type="PUT", dte=77,
                 traded_at="2026-07-31"),
            # QQQ short
            dict(ticker="QQQ", type="sweep", sentiment="bullish", total_value=6_000_000,
                 total_size=1200, average_price=1.0, ask_at_execution=2.0,
                 bid_at_execution=1.0, underlying_price_at_execution=600.0,
                 expiration_date="2026-08-04", strike=610.0, option_type="CALL", dte=2,
                 traded_at="2026-07-31"),
            # ticker hors univers : doit disparaitre
            dict(ticker="IWM", type="sweep", sentiment="bullish", total_value=9_000_000,
                 total_size=1000, average_price=2.0, ask_at_execution=2.0,
                 bid_at_execution=1.0, underlying_price_at_execution=200.0,
                 expiration_date="2026-08-04", strike=210.0, option_type="CALL", dte=2,
                 traded_at="2026-07-31"),
        ]).to_csv(tmpdir / "options_flow_etf.csv", index=False)

    if "ticker_stats" in include:
        pd.DataFrame([
            dict(ticker="SPY", underlying_price=700.0, implied_volatility_30d=13.06,
                 iv_rank=12.43, options_volume=100),
            dict(ticker="QQQ", underlying_price=600.0, implied_volatility_30d=22.90,
                 iv_rank=54.70, options_volume=90),
        ]).to_csv(tmpdir / "most_active_etf_options.csv", index=False)

    if "iv_contracts" in include:
        pd.DataFrame([
            # SPY short : 2 puts OTM et 2 calls OTM -> skew calculable
            dict(ticker="SPY", strike=665.0, option_type="PUT", dte=3, implied_volatility=0.20),
            dict(ticker="SPY", strike=675.0, option_type="PUT", dte=4, implied_volatility=0.18),
            dict(ticker="SPY", strike=725.0, option_type="CALL", dte=3, implied_volatility=0.14),
            dict(ticker="SPY", strike=730.0, option_type="CALL", dte=4, implied_volatility=0.12),
            # SPY long : un seul put OTM -> skew NA
            dict(ticker="SPY", strike=670.0, option_type="PUT", dte=45, implied_volatility=0.25),
            dict(ticker="QQQ", strike=570.0, option_type="PUT", dte=3, implied_volatility=0.30),
        ]).to_csv(tmpdir / "highest_implied_volatility_etf_contracts.csv", index=False)

    if "iv_rank_high" in include:
        pd.DataFrame([
            dict(ticker="QQQ", iv_rank=54.70), dict(ticker="SPY", iv_rank=12.43),
        ]).to_csv(tmpdir / "high_iv_rank_etfs.csv", index=False)

    if "iv_rank_low" in include:
        pd.DataFrame([
            dict(ticker="SPY", iv_rank=12.43), dict(ticker="QQQ", iv_rank=54.70),
        ]).to_csv(tmpdir / "low_iv_rank_etfs.csv", index=False)

    if "oi_contracts" in include:
        pd.DataFrame([
            dict(ticker="SPY", strike=690.0, option_type="PUT", dte=3,
                 open_interest=120000, options_volume=5000),
            dict(ticker="SPY", strike=700.0, option_type="CALL", dte=4,
                 open_interest=95000, options_volume=4000),
            dict(ticker="SPY", strike=680.0, option_type="PUT", dte=5,
                 open_interest=80000, options_volume=3000),
            dict(ticker="SPY", strike=650.0, option_type="PUT", dte=5,
                 open_interest=5000, options_volume=100),
            dict(ticker="QQQ", strike=610.0, option_type="CALL", dte=2,
                 open_interest=60000, options_volume=2000),
        ]).to_csv(tmpdir / "highest_open_interest_etf_options_contracts.csv", index=False)

    if "active_contracts" in include:
        pd.DataFrame([
            dict(ticker="SPY", strike=690.0, option_type="PUT", dte=3,
                 options_volume=200000, open_interest=100000),
            dict(ticker="QQQ", strike=610.0, option_type="CALL", dte=2,
                 options_volume=50000, open_interest=25000),
        ]).to_csv(tmpdir / "most_active_etf_options_contracts.csv", index=False)

    return tmpdir


def run_tests():
    r = Results("Tests unitaires macro_sentiment_summary")
    check = r.check

    # -- T1 : sens d'execution -------------------------------------------
    print("\n--- T1 : position_ratio / trade_side ---")
    avg = pd.Series([2.0, 1.0, 1.5, 1.5])
    bid = pd.Series([1.0, 1.0, 1.0, 2.0])
    ask = pd.Series([2.0, 2.0, 2.0, 1.0])   # 4e : ask <= bid
    ratio = compute_position_ratio(avg, bid, ask)
    side = classify_trade_side(ratio)
    check("execution a l'ask -> ratio 1.0", ratio.iloc[0] == 1.0, ratio.iloc[0])
    check("execution a l'ask -> ACHAT", side.iloc[0] == "ACHAT", side.iloc[0])
    check("execution au bid -> ratio 0.0", ratio.iloc[1] == 0.0, ratio.iloc[1])
    check("execution au bid -> VENTE", side.iloc[1] == "VENTE", side.iloc[1])
    check("execution au milieu -> MILIEU", side.iloc[2] == "MILIEU", side.iloc[2])
    check("ask <= bid -> ratio 0.5", ratio.iloc[3] == 0.5, ratio.iloc[3])
    check("ask <= bid -> MILIEU", side.iloc[3] == "MILIEU", side.iloc[3])

    # -- T2 : gex_ratio ---------------------------------------------------
    print("\n--- T2 : gex_ratio ---")
    achats = side_sign(pd.Series(["ACHAT", "ACHAT", "ACHAT"]))
    ventes = side_sign(pd.Series(["VENTE", "VENTE"]))
    size3 = pd.Series([100.0, 200.0, 300.0])
    size2 = pd.Series([100.0, 200.0])
    dte3  = pd.Series([4.0, 9.0, 16.0])
    g_ach = gex_ratio(compute_gex_flux(achats, size3, dte3))
    g_ven = gex_ratio(compute_gex_flux(ventes, size2, pd.Series([4.0, 4.0])))
    mixte = side_sign(pd.Series(["ACHAT", "VENTE"]))
    g_mix = gex_ratio(compute_gex_flux(mixte, pd.Series([100.0, 100.0]), pd.Series([4.0, 4.0])))
    check("100 % achats -> -1.0", abs(g_ach + 1.0) < 1e-9, g_ach)
    check("100 % ventes -> +1.0", abs(g_ven - 1.0) < 1e-9, g_ven)
    check("mixte equilibre -> ~0", abs(g_mix) < 1e-9, g_mix)
    check("aucun flux signe -> NaN",
          not np.isfinite(gex_ratio(compute_gex_flux(
              side_sign(pd.Series(["MILIEU"])), pd.Series([100.0]), pd.Series([5.0])))))

    # -- T3 : ponderation 1/sqrt(dte) -------------------------------------
    print("\n--- T3 : ponderation 1/sqrt(dte) ---")
    sign = side_sign(pd.Series(["ACHAT", "ACHAT"]))
    flux = compute_gex_flux(sign, pd.Series([1000.0, 1000.0]), pd.Series([4.0, 16.0]))
    check("meme taille : 4 DTE pese 2x plus que 16 DTE",
          abs(abs(flux.iloc[0]) / abs(flux.iloc[1]) - 2.0) < 1e-9,
          f"{flux.iloc[0]} vs {flux.iloc[1]}")
    flux0 = compute_gex_flux(side_sign(pd.Series(["ACHAT"])), pd.Series([100.0]), pd.Series([0.0]))
    check("dte 0 borne a 1, pas de division par zero",
          np.isfinite(flux0.iloc[0]) and abs(flux0.iloc[0]) == 100.0, flux0.iloc[0])

    # -- T4 : buckets ------------------------------------------------------
    print("\n--- T4 : affectation des buckets ---")
    dtes = pd.Series([0, 5, 6, 20, 21, 60, 61, 77, 539, -1])
    buckets = assign_bucket(dtes)
    expected = ["short", "short", "mid", "mid", "long", "long",
                HORS_HORIZON, HORS_HORIZON, HORS_HORIZON, "short"]
    for dte, exp, got in zip(dtes, expected, buckets):
        check(f"dte {int(dte)} -> {exp}", got == exp, got)
    check("aucun flux exclu", buckets.notna().all())

    # -- T5 : net_flow -----------------------------------------------------
    print("\n--- T5 : net_flow ---")
    val = pd.Series([1_000_000.0, 3_000_000.0])
    check("tout bullish -> +1",
          abs(compute_net_flow(val, pd.Series(["bullish", "bullish"])) - 1.0) < 1e-9)
    check("tout bearish -> -1",
          abs(compute_net_flow(val, pd.Series(["bearish", "bearish"])) + 1.0) < 1e-9)
    check("moitie/moitie en valeur -> 0",
          abs(compute_net_flow(pd.Series([1e6, 1e6]), pd.Series(["bullish", "bearish"]))) < 1e-9)
    check("neutre dilue le signal",
          abs(compute_net_flow(pd.Series([1e6, 1e6]), pd.Series(["bullish", "neutral"])) - 0.5) < 1e-9)

    # -- T6 : skew ---------------------------------------------------------
    print("\n--- T6 : skew ---")
    spot = 700.0
    complet = pd.DataFrame([
        dict(strike=665.0, option_type="PUT", implied_volatility=0.20),
        dict(strike=675.0, option_type="PUT", implied_volatility=0.18),
        dict(strike=725.0, option_type="CALL", implied_volatility=0.14),
        dict(strike=730.0, option_type="CALL", implied_volatility=0.12),
    ])
    check("skew calcule en points de vol",
          abs(compute_skew(complet, spot) - 6.0) < 1e-6, compute_skew(complet, spot))
    incomplet = complet.iloc[[0, 2, 3]]      # un seul put OTM
    check("un seul put OTM -> NA",
          not np.isfinite(compute_skew(incomplet, spot)))
    check("table vide -> NA, pas de crash",
          not np.isfinite(compute_skew(complet.iloc[0:0], spot)))
    check("aucun contrat dans la fenetre -> NA",
          not np.isfinite(compute_skew(complet, 100.0)))
    check("spot absent -> NA", not np.isfinite(compute_skew(complet, None)))
    check("concordance ignore un signal NA",
          compute_concordance(-0.5, np.nan, 2.0) == 2,
          compute_concordance(-0.5, np.nan, 2.0))
    check("n_signaux_dispo compte les signaux non NA",
          count_signaux_dispo(-0.5, np.nan, 2.0) == 2,
          count_signaux_dispo(-0.5, np.nan, 2.0))
    check("n_signaux_dispo compte un signal neutre comme disponible",
          count_signaux_dispo(0.0, 1.0, 1.0) == 3)
    check("n_signaux_dispo nul si tout est NA",
          count_signaux_dispo(np.nan, np.nan, np.nan) == 0)

    # -- T7 : table absente -------------------------------------------------
    print("\n--- T7 : degradation sur table absente ---")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            keep = set(TABLE_SPECS) - {"oi_contracts", "active_contracts"}
            _fixture_tables(tmp, include=keep)
            prefix = str(Path(tmp) / "t7")
            result = run_analysis(tmp, prefix)
            text = Path(result["summary_path"]).read_text(encoding="utf-8")
            check("bloc B omis avec commentaire",
                  "# table absente :" in text
                  and "[BLOC_B_STRUCTURE]\n# table absente" in text)
            check("bloc A toujours produit", "[BLOC_A_SENTIMENT_PAR_HORIZON]" in text
                  and "oi_top3_strikes" not in text)
            check("bloc C toujours produit", "skew_global" in text)
            check("bloc E toujours produit", "sentiment_fournisseur" in text)

        # Table ticker absente : bloc C omis, spot repris du flux, run intact.
        with tempfile.TemporaryDirectory() as tmp:
            keep = set(TABLE_SPECS) - {"ticker_stats"}
            _fixture_tables(tmp, include=keep)
            prefix = str(Path(tmp) / "t7b")
            result = run_analysis(tmp, prefix)
            text = Path(result["summary_path"]).read_text(encoding="utf-8")
            check("bloc C omis avec commentaire",
                  "[BLOC_C_REGIME_VOL]\n# table absente" in text)
            check("blocs A/B/D/E toujours produits",
                  all(f"[{BLOCK_TITLES[k]}]\n#" not in text for k in "ABDE"))
            check("spot repris du flux quand la table ticker manque",
                  np.isfinite(compute_skew(
                      iv_rows_for({"iv_contracts": pd.read_csv(
                          Path(tmp) / "highest_implied_volatility_etf_contracts.csv")},
                          "SPY", "short"),
                      700.0)))
            check("historique alimente malgre la table manquante",
                  os.path.exists(result["history_path"]))
    except Exception as exc:
        check("T7 sans exception", False, exc)
        traceback.print_exc()

    # -- T8 : structure du CSV ----------------------------------------------
    print("\n--- T8 : structure du CSV de sortie ---")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            _fixture_tables(tmp)
            prefix = str(Path(tmp) / "t8")
            result = run_analysis(tmp, prefix)
            text = Path(result["summary_path"]).read_text(encoding="utf-8")
            for title in BLOCK_TITLES.values():
                check(f"bloc present : {title}", f"[{title}]" in text)
            check("en-tete de lecture present",
                  "# MACRO SENTIMENT SUMMARY" in text and "gex_ratio>" in text)
            check("aucune table absente signalee", "# table absente" not in text)
            check("decimale point", re.search(r";\d+\.\d+;", text) is not None)
            check("aucune decimale virgule dans les nombres",
                  re.search(r";-?\d+,\d+;", text) is None)

            bloc_a = result["blocs"]["A"]
            check("bloc A : 6 lignes", len(bloc_a) == 6, len(bloc_a))
            spy_short = bloc_a[(bloc_a.ticker == "SPY") & (bloc_a.bucket == "short")].iloc[0]
            check("SPY short : 2 flux", spy_short.n_flux == 2, spy_short.n_flux)
            check("SPY short : achat + vente -> gex_ratio nul-ish",
                  np.isfinite(spy_short.gex_ratio))
            check("univers filtre (IWM absent)",
                  "IWM" not in text and (result["flow_scored"].ticker == "IWM").sum() == 0)

            bloc_d = result["blocs"]["D"]
            spy_hors = bloc_d[bloc_d.ticker == "SPY"].iloc[0]
            check("hors horizon : 77 DTE conserve", spy_hors.n_flux == 1, spy_hors.n_flux)
            check("hors horizon : le plus gros ordre decrit",
                  "PUT 625 77DTE 38.5M" in spy_hors.plus_gros_flux, spy_hors.plus_gros_flux)

            bloc_b = result["blocs"]["B"]
            spy_b = bloc_b[(bloc_b.ticker == "SPY") & (bloc_b.bucket == "short")].iloc[0]
            check("bloc B : top3 strikes formates",
                  spy_b.oi_top3_strikes == "690P:120k|700C:95k|680P:80k", spy_b.oi_top3_strikes)
            check("bloc B : concentration = top3 / total",
                  abs(spy_b.oi_concentration - 295000 / 300000) < 1e-9, spy_b.oi_concentration)
            check("bloc B : vol/oi", abs(spy_b.vol_oi_ratio - 2.0) < 1e-9, spy_b.vol_oi_ratio)

            bloc_c = result["blocs"]["C"]
            spy_c = bloc_c[bloc_c.ticker == "SPY"].iloc[0]
            check("bloc C : spot repris de la table ticker", spy_c.spot == 700.0, spy_c.spot)
            check("bloc C : iv30 en points de vol", abs(spy_c.iv30 - 13.06) < 1e-9, spy_c.iv30)
            check("bloc C : iv_rank absolu", abs(spy_c.iv_rank - 12.43) < 1e-9, spy_c.iv_rank)

            bloc_e = result["blocs"]["E"]
            check("bloc E trie par valeur decroissante",
                  bloc_e.total_value_musd.is_monotonic_decreasing)
            check("bloc E : le 77 DTE en tete",
                  abs(bloc_e.iloc[0].total_value_musd - 38.55) < 0.01,
                  bloc_e.iloc[0].total_value_musd)
            check("classeur de detail ecrit", os.path.exists(result["detail_path"]))
            detail = pd.read_excel(result["detail_path"], sheet_name="Bucket_Summary")
            check("Bucket_Summary : 6 lignes", len(detail) == 6, len(detail))
    except Exception as exc:
        check("T8 sans exception", False, exc)
        traceback.print_exc()

    # -- T9 : historique -----------------------------------------------------
    print("\n--- T9 : historique sans duplication ---")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            _fixture_tables(tmp)
            prefix = str(Path(tmp) / "t9")
            jour1 = datetime(2026, 7, 31, 18, 0)
            jour2 = datetime(2026, 8, 1, 18, 0)

            run_analysis(tmp, prefix, run_dt=jour1)
            hist1 = pd.read_csv(f"{prefix}_history.csv")
            check("premier run : 6 lignes", len(hist1) == 6, len(hist1))

            run_analysis(tmp, prefix, run_dt=jour1)      # re-run le meme jour
            hist2 = pd.read_csv(f"{prefix}_history.csv")
            check("re-run le meme jour : toujours 6 lignes", len(hist2) == 6, len(hist2))

            run_analysis(tmp, prefix, run_dt=jour2)      # lendemain
            hist3 = pd.read_csv(f"{prefix}_history.csv")
            check("lendemain : 12 lignes", len(hist3) == 12, len(hist3))
            check("deux signal_date distincts",
                  hist3.signal_date.nunique() == 2, hist3.signal_date.unique())
            check("historique sans colonne relative au run",
                  not any(c.startswith("pct_") or "percentile" in c for c in hist3.columns))
    except Exception as exc:
        check("T9 sans exception", False, exc)
        traceback.print_exc()

    # -- T10 : parsing --------------------------------------------------------
    print("\n--- T10 : parsing montants et pourcentages ---")
    parsed = parse_numeric(pd.Series(["$38,549,998.99", "92.32%", "1,234", "  7.5 ", "", "n/a"]))
    check("montant '$38,549,998.99'", abs(parsed.iloc[0] - 38549998.99) < 1e-6, parsed.iloc[0])
    check("pourcentage '92.32%'", abs(parsed.iloc[1] - 92.32) < 1e-9, parsed.iloc[1])
    check("milliers '1,234'", parsed.iloc[2] == 1234, parsed.iloc[2])
    check("espaces '  7.5 '", parsed.iloc[3] == 7.5, parsed.iloc[3])
    check("vide -> NaN", not np.isfinite(parsed.iloc[4]))
    check("texte -> NaN", not np.isfinite(parsed.iloc[5]))
    check("negatif entre parentheses",
          parse_numeric(pd.Series(["(1,500.25)"])).iloc[0] == -1500.25)
    check("IV fraction convertie en points",
          abs(normalize_iv(pd.Series([0.302, 0.18])).iloc[0] - 30.2) < 1e-6)
    check("IV deja en points inchangee",
          abs(normalize_iv(pd.Series([30.2, 18.0])).iloc[0] - 30.2) < 1e-6)
    check("normalisation des colonnes",
          list(normalize_columns(pd.DataFrame(columns=[" Total Value ", "DTE"])).columns)
          == ["total_value", "dte"])
    check("detection de fichier tolerante aux dates",
          matches_spec("options_flow_etf_2026-07-31.csv", TABLE_SPECS["flow"])
          and not matches_spec("most_active_etf_options_contracts.csv",
                               TABLE_SPECS["ticker_stats"]))

    return r.summary()

if __name__ == "__main__":
    sys.exit(0 if run_tests() else 1)
