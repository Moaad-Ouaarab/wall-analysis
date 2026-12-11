"""
Tests unitaires de premium_synthesis.py (marches ETF et actions).

Lancer :  py tests/test_premium_synthesis.py
      ou  py tests/run_all.py

Aucun appel reseau : les reponses OptionCharts sont des fragments HTML fixes.
Couverture :
  T1  parse_spot / parse_overview : spot, IV, HV, IV Rank > 100 %, IV Percentile
  T2  parse_oi_by_strike : objet par strike retenu, tableau par echeance ignore
  T3  parse_gamma_flip : valeur, ligne absente -> None
  T4  find_walls : cote du spot, ponderation 1/sqrt(DTE), echeance dominante, fenetre
  T5  regime : sens et solidite (fragile / modere / installe), flip absent
  T6  classify : vendre, acheter, motifs de NE RIEN FAIRE, hors univers
  T7  touch_probability : 1 EM ~ 31,7 %, DTE plancher a 1, plafond 100 %
  T8  load_universe : filtres prix / OI / volume, exclusion levier et volatilite
  T9  build_records + write_workbook : onglets, formules, tri, colonnes CSV
  T10 marche actions : volume moyen 30 j, pas de filtre de prix, avertissement resultats
"""

import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

from _common import Results          # ajoute aussi la racine du depot a sys.path

import premium_synthesis as eps

TODAY = date(2026, 9, 30)
ETF, STOCK = eps.MARKETS["etf"], eps.MARKETS["stock"]

OVERVIEW_HTML = """
<div><span>Implied Volatility (30d)</span><span>59.33%</span>
<script>tippy('#info-icon-iv', {content: "The average implied volatility (30d) 12.00%"});</script>
<span>IV Rank</span><span>106.51%</span><span>IV Percentile</span><span>100.0%</span>
<span>Historical Volatility</span><span>22.61%</span></div>
"""

OI_HTML = """
<script>
let chart_data = [{"expiration_date_id":"2026-10-02:w","open_interest_calls":1,"open_interest_puts":2}];
var chart_data = {"2026-10-02:w:calls":[{"strike":40.0,"open_interest":100,"option_type":"CALL"}],
                  "2026-10-02:w:puts":[{"strike":34.0,"open_interest":500,"option_type":"PUT"}],
                  "2026-11-20:m:puts":[{"strike":34.0,"open_interest":900,"option_type":"PUT"}]};
</script>
"""

FLIP_HTML = "<table><tr><th> Gamma Flip (Zero Gamma)</th><td><b>$36.03</b></td></tr></table>"


def _oi(rows):
    return pd.DataFrame(rows, columns=["expiration", "expiration_type", "option_type", "strike", "open_interest"])


def _rec(**kw):
    base = dict(spot=50.0, oi=2_000_000, volume=200_000, iv30=0.30, iv_hv=1.0, iv_pct=0.4, regime="Amorti, modéré")
    base.update(kw)
    return base


def run_tests():
    R = Results("Tests premium_synthesis.py")

    R.section("T1 parse_spot / parse_overview")
    R.check("spot lu apres le ticker", eps.parse_spot("EWZ iShares MSCI Brazil ETF EWZ 37.13 USD +0.66", "EWZ") == 37.13)
    R.check("spot absent -> None", eps.parse_spot("rien ici", "EWZ") is None)
    o = eps.parse_overview(eps.page_text(OVERVIEW_HTML))
    R.check("IV 30j (infobulle ignoree)", abs(o["iv30"] - 0.5933) < 1e-9, o)
    R.check("IV Rank > 100 % conserve", abs(o["iv_rank"] - 1.0651) < 1e-9, o)
    R.check("IV Percentile", abs(o["iv_pct"] - 1.0) < 1e-9, o)
    R.check("HV 30j", abs(o["hv30"] - 0.2261) < 1e-9, o)

    R.section("T2 parse_expirations / parse_oi_by_strike")
    R.check("echeances extraites", eps.parse_expirations(OI_HTML) == ["2026-10-02:w", "2026-11-20:m"])
    oi = eps.parse_oi_by_strike(OI_HTML)
    R.check("3 lignes par strike (tableau par echeance ignore)", len(oi) == 3, oi)
    R.check("colonnes et types", list(oi.columns) == ["expiration", "expiration_type", "option_type", "strike", "open_interest"]
            and oi["strike"].dtype == float)
    R.check("type d'echeance conserve", set(oi["expiration_type"]) == {"w", "m"})
    try:
        eps.parse_oi_by_strike("<html>pas de donnees</html>")
        R.check("chart_data absent -> ValueError", False, "aucune exception")
    except ValueError:
        R.check("chart_data absent -> ValueError", True)

    R.section("T3 parse_gamma_flip")
    R.check("flip lu", eps.parse_gamma_flip(FLIP_HTML) == 36.03)
    R.check("ligne absente -> None", eps.parse_gamma_flip("<table></table>") is None)

    R.section("T4 find_walls")
    oi = _oi([
        ("2026-10-02", "w", "PUT", 34.0, 500), ("2026-11-20", "m", "PUT", 34.0, 900),
        ("2026-12-18", "m", "PUT", 30.0, 3000),          # gros OI lointain : penalise par 1/sqrt(DTE)
        ("2026-10-16", "m", "PUT", 38.0, 9000),          # au-dessus du spot : jamais un put wall
        ("2026-10-16", "m", "CALL", 40.0, 800), ("2026-10-16", "m", "CALL", 36.0, 9000),  # sous le spot : exclu
    ])
    w3 = eps.find_walls(oi, 37.0, TODAY, 92)
    R.check("put wall sous le spot, pondere (34 et non 30 ni 38)", w3["put"]["strike"] == 34.0, w3)
    R.check("OI cumule brut du mur", w3["put"]["oi"] == 1400, w3)
    R.check("echeance dominante = plus gros OI brut", w3["put"]["dom_exp"] == "2026-11-20", w3)
    R.check("call wall au-dessus du spot", w3["call"]["strike"] == 40.0, w3)
    w1 = eps.find_walls(oi, 37.0, TODAY, 31)
    R.check("fenetre 1M : echeances > 31 j ignorees", w1["put"]["oi"] == 500 and w1["put"]["dom_exp"] == "2026-10-02", w1)
    R.check("aucun strike du bon cote -> None", eps.find_walls(oi, 20.0, TODAY, 92)["put"] is None)

    R.section("T5 regime")
    em = eps.expected_move_1d(100.0, 0.2)
    R.check("au-dessus, installe", eps.regime(100.0, 100.0 - 2 * em, 0.2) == "Amorti, installé")
    R.check("en dessous, modere", eps.regime(100.0, 100.0 + 1.0 * em, 0.2) == "Amplifié, modéré")
    R.check("pres du flip, fragile", eps.regime(100.0, 100.0 - 0.1 * em, 0.2) == "Amorti, fragile")
    R.check("spot = flip -> amorti", eps.regime(100.0, 100.0, 0.2).startswith("Amorti"))
    R.check("flip absent -> n/d", eps.regime(100.0, None, 0.2) == "n/d")

    R.section("T6 classify")
    # ETF : prime elevee (IV 30j >= 25 %) et IV/HV >= 1 ; percentile ignore.
    R.check("ETF vendre : IV 30 %, IV/HV 1,05, percentile bas",
            eps.classify(_rec(iv30=0.30, iv_hv=1.05, iv_pct=0.05, regime="Amorti, fragile"), ETF) == (eps.SELL, ""))
    c, m = eps.classify(_rec(iv30=0.16, iv_hv=1.6, iv_pct=0.98), ETF)
    R.check("ETF calme (type TLT) -> prime trop faible", c == eps.NONE and m.startswith("Prime trop faible"), (c, m))
    c, m = eps.classify(_rec(iv30=0.40, iv_hv=0.97, iv_pct=0.3), ETF)
    R.check("ETF IV < HV -> pas de vente", c == eps.NONE, (c, m))
    R.check("acheter", eps.classify(_rec(iv_hv=0.8, iv_pct=0.1, regime="Amplifié, installé"), ETF) == (eps.BUY, ""))
    c, m = eps.classify(_rec(iv_hv=1.5, iv_pct=0.8, regime="Amplifié, modéré"), ETF)
    R.check("prime chere mais regime amplifie", c == eps.NONE and m.startswith("Prime chère"), (c, m))
    R.check("ETF OI < 500k -> hors univers", eps.classify(_rec(oi=300_000), ETF)[0] == eps.OUT)
    # Actions : regle relative (IV/HV >= 1,2 et percentile >= 50 %), sans plancher d'IV.
    R.check("action vendre meme avec IV 16 %",
            eps.classify(_rec(iv30=0.16, iv_hv=1.5, iv_pct=0.8), STOCK) == (eps.SELL, ""))
    c, m = eps.classify(_rec(iv_hv=1.5, iv_pct=0.3), STOCK)
    R.check("IV > HV mais percentile bas", c == eps.NONE and m.startswith("IV > HV"), (c, m))
    c, m = eps.classify(_rec(iv_hv=0.8, iv_pct=0.6), STOCK)
    R.check("IV < HV mais percentile haut", c == eps.NONE and m.startswith("IV < HV"), (c, m))
    R.check("volatilite neutre", eps.classify(_rec(), STOCK)[1].startswith("Volatilité neutre"))
    R.check("IV/HV absent -> jamais vendre", eps.classify(_rec(iv_hv=None, iv_pct=0.9), ETF)[0] == eps.NONE)

    R.section("T7 touch_probability")
    spot, iv = 100.0, 0.2
    em_16 = spot * iv * (16 / 365) ** 0.5
    dte, em, dist, p = eps.touch_probability(spot, spot - em_16, iv, "2026-10-16", TODAY)
    R.check("DTE calendaire", dte == 16, dte)
    R.check("distance 1 EM -> P ~ 31,7 %", abs(dist - 1) < 1e-9 and abs(p - 0.3173) < 1e-3, (dist, p))
    R.check("echeance du jour -> DTE plancher 1", eps.touch_probability(spot, 99.0, iv, "2026-09-30", TODAY)[0] == 1)
    R.check("mur au spot -> P = 100 %", eps.touch_probability(spot, spot, iv, "2026-10-16", TODAY)[3] == 1.0)

    R.section("T8 load_universe")
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / "most_active_etf_options.csv"
        pd.DataFrame({
            "Ticker": ["TLT", "SPY", "TQQQ", "KBE", "UVXY", "IBIT", "SPIKE"],
            "Name": ["Bonds", "S&P", "Lev", "Banks", "Vol", "Bitcoin", "Pic"],
            "Price": ["$77.66", "$765.58", "$77.03", "$64.51", "$17.06", "$47.72", "$30.00"],
            "Open Interest": ["13,041,773", "18,135,072", "1,401,712", "152,845", "209,885", "7,147,686", "700,000"],
            "Option Volume": ["1,454,868", "13,168,325", "351,044", "42", "29,423", "492,436", "300,000"],
            "Avg Daily Volume %": ["100.00%", "100.00%", "100.00%", "100.00%", "100.00%", "100.00%", "700.00%"],
        }).to_csv(csv_path, index=False)
        universe, excluded = eps.load_universe(ETF, csv_path)
    R.check("univers : IBIT (crypto), SPY (pas de plafond de prix), TLT",
            sorted(universe["ticker"]) == ["IBIT", "SPY", "TLT"], list(universe["ticker"]))
    R.check("exclus : levier", sorted(excluded["ticker"]) == ["TQQQ"], list(excluded["ticker"]))
    R.check("KBE, UVXY (OI < 500k) et SPIKE (volume moyen 43k) filtres",
            not {"KBE", "UVXY", "SPIKE"} & (set(universe["ticker"]) | set(excluded["ticker"])))
    R.check("categorie posee", dict(zip(universe["ticker"], universe["category"]))["IBIT"] == "Crypto")

    R.section("T9 build_records + write_workbook")
    universe = pd.DataFrame([
        {"ticker": "AAA", "name": "A", "price": 50.0, "oi": 500_000, "volume": 50_000, "category": "Classique"},
        {"ticker": "BBB", "name": "B", "price": 40.0, "oi": 600_000, "volume": 60_000, "category": "Classique"},
    ])
    oi = _oi([("2026-10-16", "m", "PUT", 45.0, 1000), ("2026-10-16", "m", "CALL", 55.0, 1000),
              ("2026-11-20", "m", "PUT", 45.0, 2000), ("2026-11-20", "m", "CALL", 60.0, 9000)])
    fetched = {
        "AAA": {"spot": 50.0, "iv30": 0.30, "hv30": 0.40, "iv_pct": 0.10, "iv_rank": 0.05,
                "flips": {"1M": 52.0, "3M": 53.0}, "oi": oi},          # prime a acheter
        "BBB": {"spot": 40.0, "iv30": 0.30, "hv30": 0.20, "iv_pct": 0.90, "iv_rank": 0.80,
                "flips": {"1M": 38.0, "3M": None}, "oi": oi.assign(strike=oi["strike"] - 10)},  # prime a vendre
    }
    records = eps.build_records(universe, fetched, TODAY, ETF)
    R.check("tri : vendre avant acheter", [r["ticker"] for r in records] == ["BBB", "AAA"], [r["ticker"] for r in records])
    R.check("classements", [r["classement"] for r in records] == [eps.SELL, eps.BUY], [r["classement"] for r in records])
    bbb = records[0]
    R.check("put stable 1M = 3M", bbb["put_stable"] == "OUI", bbb["put_stable"])
    R.check("call instable (45 en 1M, 50 en 3M)", bbb["call_wall_1m"] == 45.0 and bbb["call_stable"] == "NON",
            (bbb["call_wall_1m"], bbb["call_wall_3m"]))
    R.check("colonnes CSV presentes", set(eps.CSV_COLUMNS) <= set(records[0]))
    em1d = eps.expected_move_1d(40.0, 0.30)
    R.check("distance EM 1j du put (40 -> 35)", abs(bbb["put_dist_em1d"] - 5 / em1d) < 1e-9, bbb["put_dist_em1d"])
    R.check("liste : 6,6 EM -> hors", bbb["put_liste"] == "hors", bbb["put_liste"])
    R.check("proximity_list : bornes", (eps.proximity_list(0.99), eps.proximity_list(1.0), eps.proximity_list(2.0),
                                        eps.proximity_list(2.01), eps.proximity_list(None))
            == ("liste 1", "liste 2", "liste 2", "hors", None))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "synth.xlsx"
        excluded = pd.DataFrame([{"ticker": "TQQQ", "name": "Lev", "price": 77.0, "oi": 1_400_000,
                                  "volume": 350_000, "category": "Levier / inverse"}])
        failed = [(pd.Series({"ticker": "CCC", "name": "C", "price": 20.0, "oi": 150_000, "volume": 15_000,
                              "category": "Classique"}), "Timeout")]
        eps.write_workbook(path, ETF, records, excluded, failed, datetime(2026, 9, 30, 16, 35), TODAY)
        wb = load_workbook(path)
        R.check("onglets dans l'ordre", wb.sheetnames == ["Synthese", "Technique", "Donnees", "Parametres", "Exclus", "Lecture"], wb.sheetnames)
        s, d, e = wb["Synthese"], wb["Donnees"], wb["Exclus"]
        R.check("Donnees : 2 ETF", d["A5"].value == "BBB" and d["A6"].value == "AAA" and d["A7"].value is None)
        R.check("Synthese lie a Donnees", s["A7"].value == "=Donnees!A5", s["A7"].value)
        R.check("IV 30j affichee", s["D6"].value == "IV 30j" and "Donnees!$G:$G" in s["D7"].value, s["D7"].value)
        R.check("regime en texte", "installé" in s["G7"].value and "SQRT(252)" in s["G7"].value, s["G7"].value)
        R.check("classement pilote par Parametres (plancher d'IV inclus)",
                "Parametres!$B$" in s["H7"].value and eps.SELL in s["H7"].value and "D7>=" in s["H7"].value)
        R.check("P(toucher) en NORMSDIST", s["Q6"].value == "P(toucher)" and "NORMSDIST" in s["Q7"].value, s["Q7"].value)
        R.check("Distance (EM 1j) : EM sur 1 jour", s["N6"].value == "Distance (EM 1j)" and "SQRT(252)" in s["N7"].value,
                s["N7"].value)
        R.check("Liste pilotee par Parametres", s["O6"].value == "Liste" and "liste 1" in s["O7"].value
                and "Parametres!$B$" in s["O7"].value, s["O7"].value)
        R.check("bloc call decale (P(toucher) en Y)", s["Y6"].value == "P(toucher)" and "NORMSDIST" in s["Y7"].value)
        R.check("stabilite en Z/AA", s["Z6"].value == "Put stable 1M = 3M ?" and s["AA6"].value == "Call stable 1M = 3M ?")
        R.check("Exclus : categorie et collecte echouee",
                {e["A5"].value, e["A6"].value} == {"TQQQ", "CCC"} and "Timeout" in (e["G5"].value + e["G6"].value))
        R.check("recalcul a l'ouverture", wb.calculation.fullCalcOnLoad is True)
        R.check("collecte partielle signalee en tete", "Collecte partielle : 1" in (s["A4"].value or ""), s["A4"].value)
        R.check("ETF : pas d'avertissement resultats", s["J1"].value is None, s["J1"].value)

    R.section("T11 limite de debit (HTTP 429)")

    class _Resp:
        def __init__(self, status, headers=None):
            self.status_code, self.headers, self.text = status, headers or {}, f"body {status}"

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _Session:
        def __init__(self, statuses):
            self.statuses, self.calls = list(statuses), 0

        def get(self, url, **kwargs):
            self.calls += 1
            return _Resp(self.statuses.pop(0), {"Retry-After": "0"})

    s429 = _Session([429, 429, 200])
    R.check("429 rejoue jusqu'au succes", eps._get(s429, "/x", {}) == "body 200" and s429.calls == 3, s429.calls)
    s_stuck = _Session([429] * (eps.RATE_LIMIT_RETRIES + 1))
    try:
        eps._get(s_stuck, "/x", {})
        R.check("429 persistant -> erreur", False, "aucune exception")
    except RuntimeError:
        R.check("429 persistant -> erreur apres toutes les tentatives",
                s_stuck.calls == eps.RATE_LIMIT_RETRIES + 1, s_stuck.calls)

    R.section("T10 marche actions")
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / "most_active_stock_options.csv"
        pd.DataFrame({
            "Ticker": ["MSFT", "NOK", "ABC"],
            "Name": ["Microsoft", "Nokia", "Abc"],
            "Price": ["$525.18", "$10.20", "$50.00"],
            "Open Interest": ["2,000,000", "1,500,000", "3,000,000"],
            # Volume du jour partiel (export en seance) : le volume moyen corrige.
            "Option Volume": ["60,000", "200,000", "300,000"],
            "Avg Daily Volume %": ["50.00%", "100.00%", "600.00%"],
        }).to_csv(csv_path, index=False)
        universe, excluded = eps.load_universe(STOCK, csv_path)
    vol = dict(zip(universe["ticker"], universe["volume"]))
    R.check("volume moyen = volume / Avg Daily Volume %", vol.get("MSFT") == 120_000, vol)
    R.check("action a 525 $ conservee (pas de filtre de prix)", "MSFT" in vol, vol)
    R.check("pic ponctuel ecarte (300k du jour, 50k en moyenne)", "ABC" not in vol, vol)
    R.check("aucune exclusion par categorie", excluded.empty and set(universe["category"]) == {"Action"})
    R.check("classify actions : 525 $ reste dans l'univers",
            eps.classify(_rec(spot=525.0, oi=2_000_000, volume=150_000, iv_hv=1.5, iv_pct=0.8), STOCK)[0] == eps.SELL)
    R.check("classify actions : volume moyen < 100k -> hors univers",
            eps.classify(_rec(spot=50.0, oi=2_000_000, volume=90_000), STOCK)[0] == eps.OUT)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "stock.xlsx"
        eps.write_workbook(path, STOCK, records, pd.DataFrame(columns=universe.columns), [],
                           datetime(2026, 10, 5, 17, 31), TODAY)
        wb = load_workbook(path)
        s, p, lec = wb["Synthese"], wb["Parametres"], wb["Lecture"]
        R.check("titre actions", "actions" in s["A1"].value, s["A1"].value)
        R.check("avertissement resultats en tete", "RÉSULTATS" in (s["J1"].value or ""), s["J1"].value)
        R.check("avertissement dans Lecture", any(c.value == "Résultats non filtrés" for c in lec["A"]))
        params = {p.cell(r, 1).value: p.cell(r, 2).value for r in range(4, 30)}
        R.check("Parametres : OI 1M et volume moyen 100k",
                params.get("OI total min (contrats)") == 1_000_000
                and params.get("Volume d'options moyen 30 j min") == 100_000, params)

    return R.summary()


if __name__ == "__main__":
    sys.exit(0 if run_tests() else 1)
