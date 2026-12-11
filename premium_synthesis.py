"""
premium_synthesis.py — classement de la prime : vendre, acheter ou ne rien faire (ETF et actions).

Strategie autonome, independante du moteur de murs SAS (wall_analysis.py). Le
meme moteur tourne sur deux marches (voir MARKETS), chacun avec son univers :

  ETF      most_active_etf_options.csv : OI >= 500k, volume MOYEN 30 j >= 50k,
           sans filtre de prix, puis exclusion des ETF a levier, inverses et de
           volatilite. Vente : IV 30j >= 25 % et IV/HV >= 1 (prime elevee).
  Actions  most_active_stock_options.csv : OI >= 1M, volume MOYEN 30 j >= 100k,
           sans filtre de prix. Les resultats trimestriels ne sont PAS filtres
           (OptionCharts ne fournit pas leur date) : le classeur le signale.

Pour chaque titre retenu, collecte en direct sur OptionCharts :
  - spot                          /async/stock_price_widget
  - IV 30j, HV 30j, IV Rank/Pct   /async/options_ticker_overview_live
  - OI par strike et par echeance /async/options_charts/open_interest
  - gamma flip 1M et 3M           /async/options_charts/gamma_exposure

Classement :
  PRIME A VENDRE   seuils du marche (actions : IV/HV >= 1,2 et IV Percentile >= 50 % ;
                   ETF : IV 30j >= 25 % et IV/HV >= 1) et spot au-dessus du flip 1M
  PRIME A ACHETER  IV/HV <= 0,9, IV Percentile <= 30 % et spot sous le flip 1M
  NE RIEN FAIRE    tous les autres cas
Execution : murs cumules par strike sur 1M (<= 31 j) et 3M (<= 92 j), ponderes
par 1/sqrt(DTE) ; put wall sous le spot, call wall au-dessus. Pour chaque mur
1M : echeance dominante, distance en EM a cette echeance, P(toucher).

Sorties par marche (outputs/) :
  <marche>_premium_synthesis.xlsx    classeur a formules (Synthese, Donnees, Parametres, Exclus, Lecture)
  <marche>_premium_synthesis.csv     memes resultats calcules en Python, seuils par defaut (historique)
  <marche>_premium_oi_by_strike.csv  OI brut par strike et echeance <= 3M (pour rejouer les murs)

Le classeur et le CSV appliquent la meme logique : le classeur en formules
(modifiables via l'onglet Parametres), le CSV en Python avec les seuils du
marche. Toute regle modifiee ici doit l'etre aux deux endroits.

Usage :  python premium_synthesis.py                 (les deux marches)
         python premium_synthesis.py --market stock  (un seul marche)
"""

import argparse
import json
import math
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

import numpy as np
import pandas as pd
import requests
from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule, FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import optioncharts_client as client
import paths

# ---------------------------------------------------------------------------
# Parametres communs (repris dans l'onglet Parametres du classeur). Les seuils
# de vente sont propres a chaque marche (voir MARKETS) ; 0 = critere desactive.
# ---------------------------------------------------------------------------
BUY_IV_HV_MAX = 0.9
BUY_IV_PCT_MAX = 0.30

# Solidite du regime : |spot - flip 1M| en expected moves sur 1 jour.
REGIME_FRAGILE_EM = 0.5   # en dessous : fragile
REGIME_SOLID_EM = 1.5     # au-dessus : installe ; entre les deux : modere

# Proximite du mur en EM sur 1 jour : liste 1 sous LIST_1_EM, liste 2 jusqu'a LIST_2_EM.
LIST_1_EM = 1
LIST_2_EM = 2

WINDOWS = {"1M": 31, "3M": 92}  # jours calendaires max jusqu'a l'echeance
SHORT_DTE_ALERT = 7

# 2 requetes en parallele : a 4, OptionCharts a renvoye des 429 puis bloque
# l'acces en 403 apres plusieurs collectes rapprochees (2026-10-06).
SCRAPE_MAX_WORKERS = 2
RATE_LIMIT_RETRIES = 5     # nouvelles tentatives sur HTTP 429
RATE_LIMIT_BACKOFF_S = 5   # 5, 10, 20, 40, 80 s si le serveur ne donne pas Retry-After
DEBUG_LOGIN_HTML = "login_response_premium.html"
NO_PRICE_CAP = 1_000_000  # borne haute de prix quand un marche n'a pas de filtre de prix

# Categories ETF posees a la main : un filtre sur le nom ne suffit pas (VXX est
# exporte sous le nom de son emetteur, "Barclays Bank PLC").
ETF_CATEGORIES = {
    **{t: "Levier / inverse" for t in [
        "TQQQ", "SQQQ", "NVDL", "TMF", "SOXS", "SOXL", "TNA", "TZA", "SPXS", "SPXL", "UPRO", "SDS",
        "SSO", "QLD", "UCO", "SCO", "BITX", "MULL", "TSLL", "TSLQ", "NVDX", "MSTU", "MSTX", "CONL",
        "LABU", "LABD", "FAS", "FAZ", "TECL", "YINN", "YANG", "BOIL", "KOLD", "AGQ", "ZSL", "NUGT",
        "DUST", "JNUG", "JDST", "UVIX", "SVIX", "ETHU", "TMV", "TBT",
    ]},
    **{t: "Volatilité" for t in ["UVXY", "VXX", "VIXY", "SVXY", "VIXM"]},
    **{t: "Crypto" for t in ["IBIT", "ETHA", "BITO", "FBTC", "GBTC", "ETHE", "ARKB", "BITB"]},
}

MARKETS = {
    # Vente de prime "juteuse" (2026-10-06) : la regle relative (IV/HV >= 1,2,
    # IV Percentile >= 50 %) ne retenait que des ETF calmes (TLT, IEF, HYG :
    # IV 8-16 %, ~1-2 % de prime par mois). Plancher sur le niveau de prime
    # (IV 30j >= 25 %, ~3 %/mois a la monnaie), IV/HV >= 1 (prime payee a son
    # juste prix), percentile desactive : il ecartait les ETF volatils par nature.
    "etf": dict(
        label="ETF", unit="ETF",
        downloads_dir=paths.ETF_DOWNLOADS_DIR, universe_table="most_active_etf_options.csv",
        price_min=0, price_max=NO_PRICE_CAP, oi_min=500_000, volume_min=50_000, volume_basis="avg30",
        sell_iv_min=0.25, sell_iv_hv_min=1.0, sell_iv_pct_min=0.0,
        categories=ETF_CATEGORIES, default_category="Classique",
        excluded_categories=("Levier / inverse", "Volatilité"),
        xlsx=paths.ETF_PREMIUM_XLSX, csv=paths.ETF_PREMIUM_CSV, oi_csv=paths.ETF_PREMIUM_OI_CSV,
        price_note="Aucun filtre de prix : au-delà de 100 $, vendre la prime en spreads.",
        exclusion_note="Levier, inverse ou volatilité (IV élevée par construction, décote, gaps) et ETF dont la collecte a échoué.",
        warnings=[],
    ),
    "stock": dict(
        label="actions", unit="action",
        downloads_dir=paths.DOWNLOADS_DIR, universe_table="most_active_stock_options.csv",
        price_min=0, price_max=NO_PRICE_CAP, oi_min=1_000_000, volume_min=100_000, volume_basis="avg30",
        sell_iv_min=0.0, sell_iv_hv_min=1.2, sell_iv_pct_min=0.50,
        categories={}, default_category="Action", excluded_categories=(),
        xlsx=paths.STOCK_PREMIUM_XLSX, csv=paths.STOCK_PREMIUM_CSV, oi_csv=paths.STOCK_PREMIUM_OI_CSV,
        price_note="Aucun filtre de prix pour les actions : au-delà de 100 $, vendre la prime en spreads.",
        exclusion_note="Actions liquides dont la collecte a échoué (souvent une opération sur titre en cours).",
        warnings=[
            ("Résultats non filtrés",
             "OptionCharts ne fournit pas la date des prochains résultats. Une action qui publie avant l'échéance "
             "dominante a une IV gonflée par l'événement : « PRIME À VENDRE » peut signifier que la prime paie un gap "
             "attendu. Même après l'échéance, des résultats à moins de 30 jours gonflent l'IV 30j, donc l'IV/HV. "
             "Vérifier la date de publication avant tout ordre."),
            ("Petits prix", "Sous ~5 $, l'écart entre strikes et le spread bid-ask rendent la vente de prime peu exploitable."),
        ],
    ),
}

SELL, BUY, NONE, OUT = "PRIME À VENDRE", "PRIME À ACHETER", "NE RIEN FAIRE", "HORS UNIVERS"


# ---------------------------------------------------------------------------
# Univers
# ---------------------------------------------------------------------------

def _num(series):
    return pd.to_numeric(series.astype(str).str.replace(r"[,$%]", "", regex=True).str.strip(), errors="coerce")


def category(ticker, cfg):
    return cfg["categories"].get(ticker, cfg["default_category"])


def load_universe(cfg, csv_path=None):
    """Titres liquides (prix, OI, volume), separes en (univers, exclus par categorie)."""
    df = pd.read_csv(csv_path or cfg["downloads_dir"] / cfg["universe_table"], on_bad_lines="skip")
    df.columns = df.columns.str.strip()
    u = pd.DataFrame({
        "ticker": df["Ticker"].astype(str).str.strip().str.upper(),
        "name": df["Name"].astype(str).str.strip(),
        "price": _num(df["Price"]),
        "oi": _num(df["Open Interest"]),
        "volume": _num(df["Option Volume"]),
    })
    if cfg["volume_basis"] == "avg30":
        # "Avg Daily Volume %" = volume du jour / volume quotidien moyen sur 30 jours.
        # Un export pris en seance n'a qu'un volume partiel : la moyenne n'en depend pas.
        u["volume"] = (u["volume"] / (_num(df["Avg Daily Volume %"]) / 100)).round()
    liquid = u[u["price"].between(cfg["price_min"], cfg["price_max"])
               & (u["oi"] >= cfg["oi_min"]) & (u["volume"] >= cfg["volume_min"])].copy()
    liquid["category"] = [category(t, cfg) for t in liquid["ticker"]]
    excluded = liquid["category"].isin(cfg["excluded_categories"])
    print(f"[univers {cfg['label']}] {len(u)} -> {len(liquid)} liquides -> {(~excluded).sum()} apres exclusion "
          f"({excluded.sum()} exclus par categorie)")
    return liquid[~excluded].reset_index(drop=True), liquid[excluded].reset_index(drop=True)


# ---------------------------------------------------------------------------
# Collecte OptionCharts
# ---------------------------------------------------------------------------

def open_session():
    """Session authentifiee (l'OI par strike et le gamma flip exigent un compte)."""
    session = requests.Session()
    session.headers.update({"User-Agent": client.USER_AGENT, "Referer": client.BASE_URL})
    client.login(session, DEBUG_LOGIN_HTML)
    resp = client._request_with_retry(session.get, client.BASE_URL, timeout=30)
    match = re.search(r'<meta\s+name="csrf-token"\s+content="([^"]+)"', resp.text)
    if match:
        session.headers["X-CSRF-Token"] = match.group(1)
    session.headers.update({"X-Requested-With": "XMLHttpRequest", "HX-Request": "true"})
    return session


def _retry_after(resp):
    try:
        return float(resp.headers.get("Retry-After", ""))
    except ValueError:
        return None


def _get(session, path, params, timeout=60):
    """
    GET d'un fragment OptionCharts. Les erreurs reseau sont rejouees par
    client._request_with_retry ; une limite de debit (HTTP 429) est rejouee
    ici, en respectant Retry-After ou par backoff exponentiel. Sans cela, un
    run sur ~60 titres perdait des titres en rafale (constate le 2026-10-06).
    """
    url = f"{client.BASE_URL}{path}"
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        resp = client._request_with_retry(session.get, url, params=params, timeout=timeout)
        if resp.status_code != 429 or attempt == RATE_LIMIT_RETRIES:
            break
        wait = _retry_after(resp)  # 0 est une valeur valide : pas de "or"
        time.sleep(RATE_LIMIT_BACKOFF_S * 2 ** attempt if wait is None else wait)
    resp.raise_for_status()
    return resp.text


def page_text(html):
    """Texte visible d'un fragment HTML (scripts et infobulles retires)."""
    html = re.sub(r"<script.*?</script>", " ", html, flags=re.S)
    html = re.sub(r"tippy\([^)]*\);", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def parse_spot(text, ticker):
    match = re.search(re.escape(ticker) + r"\s+([\d.,]+)\s+USD", text)
    return float(match.group(1).replace(",", "")) if match else None


def parse_percent(text, label):
    match = re.search(re.escape(label) + r"\s+(-?[\d.,]+)%", text)
    return float(match.group(1).replace(",", "")) / 100 if match else None


def parse_overview(text):
    return {
        "iv30": parse_percent(text, "Implied Volatility (30d)"),
        "iv_rank": parse_percent(text, "IV Rank"),
        "iv_pct": parse_percent(text, "IV Percentile"),
        "hv30": parse_percent(text, "Historical Volatility"),
    }


def parse_expirations(html):
    """Identifiants d'echeance ('2026-10-16:m') proposes par la page OI."""
    return sorted(set(re.findall(r"20\d\d-\d\d-\d\d:[a-z]", html)))


def parse_oi_by_strike(html):
    """OI par strike et echeance, lu dans l'objet JS chart_data du graphique OI."""
    match = re.search(r"(?:let|const|var)\s+chart_data\s*=\s*\{", html)
    if not match:
        raise ValueError("chart_data par strike introuvable dans la reponse open_interest")
    obj, _ = json.JSONDecoder().raw_decode(html[match.end() - 1:])
    rows = []
    for key, contracts in obj.items():
        exp, exp_type, _side = key.rsplit(":", 2)
        for c in contracts:
            rows.append((exp[:10], exp_type, c["option_type"].upper(), float(c["strike"]), int(c["open_interest"])))
    return pd.DataFrame(rows, columns=["expiration", "expiration_type", "option_type", "strike", "open_interest"])


def parse_gamma_flip(html):
    row = re.search(r"<th>\s*Gamma Flip \(Zero Gamma\)", html, re.I)
    cell = re.search(r"<td[^>]*>(.*?)</td>", html[row.end():], re.S) if row else None
    if not cell:
        return None
    value = re.sub(r"<[^>]+>", "", cell.group(1)).strip().replace(",", "").replace("$", "")
    try:
        return float(value)
    except ValueError:
        return None


def days_to(exp, today):
    return (date.fromisoformat(exp[:10]) - today).days


def fetch_ticker(session, ticker, today):
    """Toutes les donnees en direct d'un titre. Leve en cas d'echec (traite par l'appelant)."""
    spot = parse_spot(page_text(_get(session, "/async/stock_price_widget", {"ticker": ticker}, 30)), ticker)
    overview = parse_overview(page_text(_get(session, "/async/options_ticker_overview_live", {"ticker": ticker}, 30)))

    oi_params = {"chart_type": "column", "option_type": "all", "strike_range": "all", "ticker": ticker}
    all_exps = parse_expirations(_get(session, "/async/options_charts/open_interest", {**oi_params, "expiration_dates": ""}))
    window = {name: [e for e in all_exps if 0 <= days_to(e, today) <= days] for name, days in WINDOWS.items()}
    longest = max(WINDOWS, key=WINDOWS.get)
    if not window[longest]:
        raise ValueError("aucune echeance dans la fenetre 3M")
    oi = parse_oi_by_strike(_get(session, "/async/options_charts/open_interest",
                                 {**oi_params, "expiration_dates": ",".join(window[longest])}))

    flips = {}
    for name, exps in window.items():
        html = _get(session, "/async/options_charts/gamma_exposure", {
            "expiration_dates": ",".join(exps), "option_type": "all", "strike_range": "all",
            "ticker": ticker, "gamma_exposure_type": "open_interest"})
        flips[name] = parse_gamma_flip(html)

    return {"spot": spot, **overview, "flips": flips, "n_exp": {k: len(v) for k, v in window.items()}, "oi": oi}


# ---------------------------------------------------------------------------
# Calculs
# ---------------------------------------------------------------------------

def find_walls(oi, spot, today, max_days):
    """
    Put wall et call wall cumules sur les echeances a max_days jours ou moins.

    OI additionne par strike, pondere par 1/sqrt(DTE) (DTE min. 1) ; put wall
    parmi les strikes <= spot, call wall parmi les strikes >= spot. Echeance
    dominante : celle qui apporte le plus d'OI brut au strike retenu.
    """
    d = oi.copy()
    d["dte"] = [max(days_to(e, today), 1) for e in d["expiration"]]
    d = d[[days_to(e, today) <= max_days for e in d["expiration"]]]
    d["weight"] = d["open_interest"] / np.sqrt(d["dte"])
    walls = {}
    for side, opt_type, keep in (("put", "PUT", d["strike"] <= spot), ("call", "CALL", d["strike"] >= spot)):
        x = d[(d["option_type"] == opt_type) & keep]
        if x.empty:
            walls[side] = None
            continue
        by_strike = x.groupby("strike").agg(weight=("weight", "sum"), oi=("open_interest", "sum"))
        strike = float(by_strike["weight"].idxmax())
        at_strike = x[x["strike"] == strike].sort_values("open_interest", ascending=False)
        walls[side] = {"strike": strike, "oi": int(by_strike.loc[strike, "oi"]),
                       "dom_exp": at_strike.iloc[0]["expiration"]}
    return walls


def expected_move_1d(spot, iv):
    return spot * iv / math.sqrt(252)


def regime(spot, flip, iv):
    """Texte du regime gamma : sens (amorti / amplifie) et solidite (en EM sur 1 jour)."""
    if flip is None or not spot or not iv:
        return "n/d"
    gap = (spot - flip) / expected_move_1d(spot, iv)
    sense = "Amorti" if gap >= 0 else "Amplifié"
    strength = "installé" if abs(gap) >= REGIME_SOLID_EM else "modéré" if abs(gap) >= REGIME_FRAGILE_EM else "fragile"
    return f"{sense}, {strength}"


def classify(row, cfg):
    """(classement, motif) avec les seuils du marche — miroir des formules du classeur."""
    liquid = (cfg["price_min"] <= row["spot"] <= cfg["price_max"]
              and row["oi"] >= cfg["oi_min"] and row["volume"] >= cfg["volume_min"])
    if not liquid:
        return OUT, ""
    iv, ivhv, pct, reg = row["iv30"], row["iv_hv"], row["iv_pct"], row["regime"]
    sell_vol = (ivhv is not None and ivhv >= cfg["sell_iv_hv_min"]
                and pct >= cfg["sell_iv_pct_min"] and iv >= cfg["sell_iv_min"])
    buy_vol = ivhv is not None and ivhv <= BUY_IV_HV_MAX and pct <= BUY_IV_PCT_MAX
    if sell_vol and reg.startswith("Amorti"):
        return SELL, ""
    if buy_vol and reg.startswith("Amplifié"):
        return BUY, ""
    if sell_vol:
        return NONE, f"Prime chère, mais régime : {reg}"
    if buy_vol:
        return NONE, f"Prime bon marché, mais régime : {reg}"
    if ivhv is not None and ivhv >= cfg["sell_iv_hv_min"] and iv < cfg["sell_iv_min"]:
        return NONE, "Prime trop faible (IV 30j sous le plancher)"
    if ivhv is not None and ivhv >= cfg["sell_iv_hv_min"]:
        return NONE, "IV > HV, mais IV basse vs son historique 1 an"
    if ivhv is not None and ivhv <= BUY_IV_HV_MAX:
        return NONE, "IV < HV, mais IV haute vs son historique 1 an"
    return NONE, "Volatilité neutre (IV ≈ HV)"


def touch_probability(spot, wall, iv, dom_exp, today):
    """(DTE, EM a l'echeance, distance en EM a l'echeance, P(toucher)) — 2 x N(-d), sans derive."""
    dte = max(days_to(dom_exp, today), 1)
    em = spot * iv * math.sqrt(dte / 365)
    dist = abs(spot - wall) / em
    return dte, em, dist, min(1.0, math.erfc(dist / math.sqrt(2)))


def proximity_list(dist_em1d):
    """liste 1 (< LIST_1_EM), liste 2 (<= LIST_2_EM) ou hors, selon la distance au mur en EM 1 jour."""
    if dist_em1d is None:
        return None
    return "liste 1" if dist_em1d < LIST_1_EM else "liste 2" if dist_em1d <= LIST_2_EM else "hors"


def build_records(universe, fetched, today, cfg):
    """Une ligne de resultats par titre collecte (valeurs du CSV d'historique)."""
    records = []
    for _, u in universe.iterrows():
        f = fetched.get(u["ticker"])
        if f is None:
            continue
        spot = f["spot"] if f["spot"] is not None else u["price"]
        walls = {w: find_walls(f["oi"], spot, today, days) for w, days in WINDOWS.items()}
        rec = {
            "ticker": u["ticker"], "name": u["name"], "category": u["category"], "spot": spot,
            "oi": int(u["oi"]), "volume": int(u["volume"]),
            "iv30": f["iv30"], "hv30": f["hv30"], "iv_pct": f["iv_pct"], "iv_rank": f["iv_rank"],
            "iv_hv": f["iv30"] / f["hv30"] if f["iv30"] and f["hv30"] else None,
            "gamma_flip_1m": f["flips"]["1M"], "gamma_flip_3m": f["flips"]["3M"],
        }
        rec["regime"] = regime(spot, rec["gamma_flip_1m"], rec["iv30"])
        rec["classement"], rec["motif"] = classify(rec, cfg)
        for side in ("put", "call"):
            w1, w3 = walls["1M"][side], walls["3M"][side]
            rec[f"{side}_wall_1m"] = w1["strike"] if w1 else None
            rec[f"{side}_oi_1m"] = w1["oi"] if w1 else None
            rec[f"{side}_dom_exp_1m"] = w1["dom_exp"] if w1 else None
            rec[f"{side}_wall_3m"] = w3["strike"] if w3 else None
            rec[f"{side}_oi_3m"] = w3["oi"] if w3 else None
            rec[f"{side}_dom_exp_3m"] = w3["dom_exp"] if w3 else None
            if w1 and rec["iv30"]:
                dte, em, dist, p = touch_probability(spot, w1["strike"], rec["iv30"], w1["dom_exp"], today)
                dist_1d = abs(spot - w1["strike"]) / expected_move_1d(spot, rec["iv30"])
            else:
                dte = em = dist = p = dist_1d = None
            rec[f"{side}_dte"], rec[f"{side}_em_exp"], rec[f"{side}_dist_em"], rec[f"{side}_p_touch"] = dte, em, dist, p
            rec[f"{side}_dist_em1d"], rec[f"{side}_liste"] = dist_1d, proximity_list(dist_1d)
            rec[f"{side}_stable"] = None if not (w1 and w3) else ("OUI" if w1["strike"] == w3["strike"] else "NON")
        records.append(rec)
    order = {SELL: 0, BUY: 1, NONE: 2, OUT: 3}
    records.sort(key=lambda r: (order[r["classement"]], -(r["iv_hv"] or 0)))
    return records


CSV_COLUMNS = [
    "ticker", "name", "category", "spot", "oi", "volume", "iv30", "hv30", "iv_hv", "iv_pct", "iv_rank",
    "gamma_flip_1m", "gamma_flip_3m", "regime", "classement", "motif",
    "put_wall_1m", "put_oi_1m", "put_dom_exp_1m", "put_dte", "put_em_exp", "put_dist_em1d", "put_liste",
    "put_dist_em", "put_p_touch",
    "put_wall_3m", "put_oi_3m", "put_dom_exp_3m", "put_stable",
    "call_wall_1m", "call_oi_1m", "call_dom_exp_1m", "call_dte", "call_em_exp", "call_dist_em1d", "call_liste",
    "call_dist_em", "call_p_touch",
    "call_wall_3m", "call_oi_3m", "call_dom_exp_3m", "call_stable",
]


# ---------------------------------------------------------------------------
# Classeur
# ---------------------------------------------------------------------------

ARIAL = "Arial"
F_TITLE = Font(name=ARIAL, bold=True, size=14)
F_SUB = Font(name=ARIAL, italic=True, size=9, color="595959")
F_WARN = Font(name=ARIAL, italic=True, bold=True, size=9, color="C00000")
F_HEAD = Font(name=ARIAL, bold=True, color="FFFFFF", size=10)
F_BLOCK = Font(name=ARIAL, bold=True, color="1F4E78", size=10)
F_INPUT = Font(name=ARIAL, size=10, color="0000FF")
F_FORMULA = Font(name=ARIAL, size=10, color="000000")
F_FORMULA_B = Font(name=ARIAL, size=10, color="000000", bold=True)
F_LINK = Font(name=ARIAL, size=10, color="008000")
F_TEXT = Font(name=ARIAL, size=10)
F_BOLD = Font(name=ARIAL, size=10, bold=True)
F_SECTION = Font(name=ARIAL, bold=True, size=11, color="1F4E78")
FILL_HEAD = PatternFill("solid", start_color="1F4E78")
FILL_BLOCK = PatternFill("solid", start_color="DDEBF7")
FILL_PARAM = PatternFill("solid", start_color="FFFF00")
FILL_SELL = PatternFill("solid", start_color="C6EFCE")
FILL_BUY = PatternFill("solid", start_color="BDD7EE")
FILL_NONE = PatternFill("solid", start_color="F2F2F2")
FILL_OUT = PatternFill("solid", start_color="F8CBAD")
FILL_WARN = PatternFill("solid", start_color="FCE4D6")
FILL_LIST2 = PatternFill("solid", start_color="FFF2CC")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
FMT_USD, FMT_INT, FMT_PCT, FMT_PCT0, FMT_X, FMT_EM = '$#,##0.00', '#,##0', '0.0%', '0%', '0.00"x"', '0.00'
FMT_DATE = "dd/mm/yyyy"


def _title(ws, text, sub):
    ws["A1"], ws["A2"] = text, sub
    ws["A1"].font, ws["A2"].font = F_TITLE, F_SUB


def _header(ws, row, labels, widths):
    for i, (label, width) in enumerate(zip(labels, widths), start=1):
        c = ws.cell(row=row, column=i, value=label)
        c.font, c.fill, c.alignment, c.border = F_HEAD, FILL_HEAD, CENTER, BORDER
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.row_dimensions[row].height = 44


def _put(ws, row, col, value, font, fmt=None, wrap=False):
    c = ws.cell(row=row, column=col, value=value)
    c.font, c.border = font, BORDER
    c.alignment = Alignment(vertical="center", wrap_text=wrap)
    if fmt:
        c.number_format = fmt
    return c


def _color_values(ws, rng, mapping):
    for text, fill in mapping.items():
        ws.conditional_formatting.add(rng, CellIsRule(operator="equal", formula=[f'"{text}"'], fill=fill))


def _as_date(value):
    return date.fromisoformat(value[:10]) if value else None


def _volume_label(cfg):
    return "Volume d'options moyen 30 j" if cfg["volume_basis"] == "avg30" else "Volume d'options du jour"


def _sheet_parametres(wb, cfg, run_ts, today):
    p = wb.active
    p.title = "Parametres"
    _title(p, f"Paramètres : synthèse de la prime sur {cfg['label']}",
           f"Données OptionCharts du {run_ts:%d/%m/%Y %H:%M}. Les cellules jaunes sont modifiables et la synthèse se recalcule.")
    _header(p, 3, ["Paramètre", "Valeur", "Commentaire"], [40, 14, 92])
    volume_note = ("Volume moyen = volume du jour / « Avg Daily Volume % » de l'export : plus stable qu'un seul jour."
                   if cfg["volume_basis"] == "avg30" else "Filtre de liquidité : activité du jour.")
    params = [
        ("UNIVERS",),
        ("prix_min", "Prix min ($)", cfg["price_min"], FMT_USD, cfg["price_note"]),
        ("prix_max", "Prix max ($)", cfg["price_max"], FMT_USD, ""),
        ("oi_min", "OI total min (contrats)", cfg["oi_min"], FMT_INT, "Filtre de liquidité : positions ouvertes."),
        ("vol_min", f"{_volume_label(cfg)} min", cfg["volume_min"], FMT_INT, volume_note),
        ("PRIME À VENDRE : toutes les conditions + régime « Amorti »",),
        ("v_iv", "IV 30j min (niveau de prime)", cfg["sell_iv_min"], FMT_PCT,
         "Prime d'un put à la monnaie à 30 j ≈ 0,115 × IV (25 % ≈ 3 %/mois). 0 % = critère désactivé."),
        ("v_ivhv", "IV / HV min", cfg["sell_iv_hv_min"], FMT_X,
         "1,0 = la prime paie au moins le mouvement réalisé sur 30 jours ; 1,2 = elle le paie 20 % plus cher."),
        ("v_pct", "IV Percentile min", cfg["sell_iv_pct_min"], FMT_PCT,
         "Position de l'IV dans son historique 1 an. 0 % = critère désactivé."),
        ("PRIME À ACHETER : toutes les conditions + régime « Amplifié »",),
        ("a_ivhv", "IV / HV max", BUY_IV_HV_MAX, FMT_X, "IV inférieure au mouvement réalisé : l'option est bon marché."),
        ("a_pct", "IV Percentile max", BUY_IV_PCT_MAX, FMT_PCT, "IV dans le tiers bas de son historique sur 1 an."),
        ("RÉGIME GAMMA ET EXÉCUTION",),
        ("fragile", "Régime fragile sous (EM 1j)", REGIME_FRAGILE_EM, FMT_EM, "|spot − flip 1M| sous ce seuil : régime « fragile »."),
        ("solid", "Régime installé dès (EM 1j)", REGIME_SOLID_EM, FMT_EM, "|spot − flip 1M| au-delà : régime « installé » ; entre les deux : « modéré »."),
        ("liste1", "Liste 1 : mur à moins de (EM 1j)", LIST_1_EM, FMT_EM, "Distance spot ↔ mur en expected moves sur 1 jour."),
        ("liste2", "Liste 2 : mur jusqu'à (EM 1j)", LIST_2_EM, FMT_EM, "Au-delà : « hors »."),
        ("calc_date", "Date de calcul", today, FMT_DATE, "Date des données : sert à compter les jours restants jusqu'à l'échéance dominante."),
        ("dte_min", "Échéance courte : alerte si DTE <", SHORT_DTE_ALERT, FMT_INT, "Prime faible en dessous : choisir une échéance plus longue à la main (cellule surlignée)."),
    ]
    refs, r = {}, 4
    for item in params:
        if len(item) == 1:
            p.cell(row=r, column=1, value=item[0]).font = F_SECTION
        else:
            key, label, value, fmt, comment = item
            _put(p, r, 1, label, F_TEXT)
            _put(p, r, 2, value, F_INPUT, fmt).fill = FILL_PARAM
            _put(p, r, 3, comment, F_TEXT)
            refs[key] = f"Parametres!$B${r}"
        r += 1
    r += 1
    p.cell(row=r, column=1, value="Formules").font = F_SECTION
    for k, v in [
        ("Régime gamma", "Sens : spot au-dessus du gamma flip 1M = Amorti (dealers long gamma), en dessous = Amplifié. "
                         "Solidité : |spot − flip| / EM 1j, avec EM 1j = spot × IV30 / √252."),
        ("EM à l'échéance", "Spot × IV30 × √(DTE / 365), avec DTE = jours calendaires jusqu'à l'échéance dominante du mur (au moins 1)."),
        ("Distance (EM 1j)", "|Spot − mur| / EM 1j : proximité du mur en « journées types », même échelle que le régime. "
                             "Liste 1 / liste 2 / hors selon les seuils ci-dessus."),
        ("Distance (EM éch.)", "|Spot − mur| / EM à l'échéance : risque sur la vie de l'option (alimente P(toucher))."),
        ("P(toucher le mur)", "2 × N(−distance), plafonnée à 100 % : probabilité que le spot touche le mur avant l'échéance dominante "
                              "(mouvement brownien sans dérive, volatilité = IV30). 1 EM ≈ 32 %, 1,5 EM ≈ 13 %, 2 EM ≈ 5 %."),
        ("Mur cumulé", "OI additionné par strike sur les échéances de la fenêtre (1M ≤ 31 j, 3M ≤ 92 j), pondéré par 1/√DTE. "
                       "Put wall parmi les strikes ≤ spot, call wall parmi les strikes ≥ spot."),
        ("Échéance dominante", "Échéance qui apporte le plus d'OI au strike du mur. Ne pas vendre une option qui expire après elle."),
        ("Mur stable", "OUI si le mur 1M et le mur 3M sont sur le même strike."),
    ]:
        r += 1
        _put(p, r, 1, k, F_TEXT)
        p.merge_cells(start_row=r, start_column=2, end_row=r, end_column=3)
        _put(p, r, 2, v, F_TEXT, wrap=True)
        p.row_dimensions[r].height = 28
    p.freeze_panes = "A4"
    return refs


# Colonnes de l'onglet Donnees (lettres utilisees par les formules de Synthese)
DONNEES_COLUMNS = [
    ("Ticker", 8), ("Nom", 34), ("Catégorie", 13), ("Spot ($)", 10), ("OI total", 12),            # A-E
    ("Volume options", 12), ("IV 30j", 9), ("HV 30j", 9), ("IV Percentile", 10),                  # F-I
    ("IV Rank", 9), ("Gamma flip 1M", 10), ("Gamma flip 3M", 10),                                 # J-L
    ("Put wall 1M", 10), ("OI cumulé put 1M", 12), ("Éch. dom. put 1M", 12),                      # M-O
    ("Put wall 3M", 10), ("OI cumulé put 3M", 12), ("Éch. dom. put 3M", 12),                      # P-R
    ("Call wall 1M", 10), ("OI cumulé call 1M", 12), ("Éch. dom. call 1M", 12),                   # S-U
    ("Call wall 3M", 10), ("OI cumulé call 3M", 12), ("Éch. dom. call 3M", 12),                   # V-X
]


def _sheet_donnees(wb, cfg, records):
    d = wb.create_sheet("Donnees")
    _title(d, f"Données brutes (OptionCharts) : {cfg['label']}",
           f"Une ligne par {cfg['unit']} de l'univers. Aucune formule : la synthèse lit cet onglet.")
    labels = [c for c, _ in DONNEES_COLUMNS]
    labels[5] = _volume_label(cfg)
    _header(d, 4, labels, [w for _, w in DONNEES_COLUMNS])
    for i, r in enumerate(records, start=5):
        values = [(r["ticker"], None), (r["name"], None), (r["category"], None), (r["spot"], FMT_USD),
                  (r["oi"], FMT_INT), (r["volume"], FMT_INT), (r["iv30"], FMT_PCT), (r["hv30"], FMT_PCT),
                  (r["iv_pct"], FMT_PCT), (r["iv_rank"], FMT_PCT), (r["gamma_flip_1m"], FMT_USD), (r["gamma_flip_3m"], FMT_USD)]
        for side in ("put", "call"):
            for w in ("1m", "3m"):
                values += [(r[f"{side}_wall_{w}"], FMT_USD), (r[f"{side}_oi_{w}"], FMT_INT),
                           (_as_date(r[f"{side}_dom_exp_{w}"]), FMT_DATE)]
        for col, (value, fmt) in enumerate(values, start=1):
            _put(d, i, col, value, F_INPUT, fmt)
    d.freeze_panes = "B5"
    d.auto_filter.ref = f"A4:{get_column_letter(len(DONNEES_COLUMNS))}{max(5, 4 + len(records))}"


def _sheet_synthese(wb, cfg, records, P):
    s = wb.create_sheet("Synthese")
    _title(s, f"Synthèse {cfg['label']} : une ligne par {cfg['unit']} pour décider et exécuter",
           "Univers liquide, trié selon les seuils par défaut. "
           "Classement, régime, distances et probabilités sont des formules pilotées par l'onglet Parametres.")
    if cfg["warnings"]:
        s["J1"] = "⚠ " + cfg["warnings"][0][0].upper() + " : voir l'onglet Lecture avant tout ordre."
        s["J1"].font = F_WARN
    _put(s, 3, 1, "Effectifs", F_BOLD)
    labels = [SELL, BUY, NONE, OUT]
    blocks = [("Identité", 1, 3), ("Volatilité", 4, 6), ("Gamma", 7, 7), ("Décision", 8, 9),
              ("Exécution put", 10, 17), ("Exécution call", 18, 25), ("Robustesse", 26, 27)]
    for label, c1, c2 in blocks:
        if c2 > c1:
            s.merge_cells(start_row=5, start_column=c1, end_row=5, end_column=c2)
        c = s.cell(row=5, column=c1, value=label)
        c.font, c.fill, c.alignment = F_BLOCK, FILL_BLOCK, CENTER
        for cc in range(c1, c2 + 1):
            s.cell(row=5, column=cc).border = BORDER
    exec_cols = ["Échéance dominante", "DTE (j)", "EM à l'échéance ($)", "Distance (EM 1j)", "Liste",
                 "Distance (EM éch.)", "P(toucher)"]
    _header(s, 6, ["Ticker", "Catégorie", "Spot ($)", "IV 30j", "IV / HV", "IV Percentile", "Régime gamma (flip 1M)",
                   "CLASSEMENT", "Motif", "Put wall 1M", *exec_cols, "Call wall 1M", *exec_cols,
                   "Put stable 1M = 3M ?", "Call stable 1M = 3M ?"],
            [8, 13, 10, 8, 9, 10, 20, 18, 40] + [9, 12, 7, 11, 10, 9, 10, 9] * 2 + [10, 10])

    def look(col, i):
        return f"INDEX(Donnees!${col}:${col},MATCH($A{i},Donnees!$A:$A,0))"

    # Colonnes : A ticker, B categorie, C spot, D IV, E IV/HV, F IV pct, G regime,
    # H classement, I motif, J-Q execution put, R-Y execution call, Z-AA stabilite.
    first = 7
    for k, _ in enumerate(records):
        i = first + k
        iv, hv, flip1 = look("G", i), look("H", i), look("K", i)
        gap = f"(C{i}-{flip1})/(C{i}*{iv}/SQRT(252))"
        _put(s, i, 1, f"=Donnees!A{5 + k}", F_LINK)
        _put(s, i, 2, f"={look('C', i)}", F_LINK)
        _put(s, i, 3, f"={look('D', i)}", F_LINK, FMT_USD)
        _put(s, i, 4, f"={iv}", F_LINK, FMT_PCT0)
        _put(s, i, 5, f'=IF(AND(ISNUMBER({iv}),ISNUMBER({hv}),{hv}>0),{iv}/{hv},"")', F_FORMULA, FMT_X)
        _put(s, i, 6, f"={look('I', i)}", F_LINK, FMT_PCT0)
        _put(s, i, 7, f'=IF(NOT(ISNUMBER({flip1})),"n/d",IF({gap}>=0,"Amorti","Amplifié")&'
                      f'IF(ABS({gap})>={P["solid"]},", installé",IF(ABS({gap})>={P["fragile"]},", modéré",", fragile")))',
             F_FORMULA)
        liquid = (f'AND(C{i}>={P["prix_min"]},C{i}<={P["prix_max"]},{look("E", i)}>={P["oi_min"]},'
                  f'{look("F", i)}>={P["vol_min"]})')
        sell = f'AND(ISNUMBER(E{i}),E{i}>={P["v_ivhv"]},F{i}>={P["v_pct"]},D{i}>={P["v_iv"]})'
        buy = f'AND(ISNUMBER(E{i}),E{i}<={P["a_ivhv"]},F{i}<={P["a_pct"]})'
        _put(s, i, 8, f'=IF(NOT({liquid}),"{OUT}",IF(AND({sell},LEFT(G{i},6)="Amorti"),"{SELL}",'
                      f'IF(AND({buy},LEFT(G{i},8)="Amplifié"),"{BUY}","{NONE}")))', F_FORMULA_B)
        _put(s, i, 9, f'=IF(H{i}<>"{NONE}","",IF({sell},"Prime chère, mais régime : "&G{i},'
                      f'IF({buy},"Prime bon marché, mais régime : "&G{i},'
                      f'IF(AND(ISNUMBER(E{i}),E{i}>={P["v_ivhv"]},D{i}<{P["v_iv"]}),"Prime trop faible (IV 30j sous le plancher)",'
                      f'IF(AND(ISNUMBER(E{i}),E{i}>={P["v_ivhv"]}),"IV > HV, mais IV basse vs son historique 1 an",'
                      f'IF(AND(ISNUMBER(E{i}),E{i}<={P["a_ivhv"]}),"IV < HV, mais IV haute vs son historique 1 an",'
                      f'"Volatilité neutre (IV ≈ HV)"))))))', F_FORMULA, wrap=True)
        for base, wall_col, exp_col in ((10, "M", "O"), (18, "S", "U")):
            W, E, T, EM, D1, _list, DIST = (get_column_letter(base + n) for n in range(7))
            _put(s, i, base, f"={look(wall_col, i)}", F_LINK, FMT_USD)
            _put(s, i, base + 1, f"={look(exp_col, i)}", F_LINK, FMT_DATE)
            _put(s, i, base + 2, f'=IF(ISNUMBER({E}{i}),MAX(1,{E}{i}-{P["calc_date"]}),"")', F_FORMULA, FMT_INT)
            _put(s, i, base + 3, f'=IF(ISNUMBER({T}{i}),C{i}*{iv}*SQRT({T}{i}/365),"")', F_FORMULA, FMT_USD)
            _put(s, i, base + 4, f'=IF(AND(ISNUMBER({W}{i}),ISNUMBER({iv}),{iv}>0),ABS(C{i}-{W}{i})/(C{i}*{iv}/SQRT(252)),"")',
                 F_FORMULA, FMT_EM)
            _put(s, i, base + 5, f'=IF({D1}{i}="","",IF({D1}{i}<{P["liste1"]},"liste 1",'
                                 f'IF({D1}{i}<={P["liste2"]},"liste 2","hors")))', F_FORMULA)
            _put(s, i, base + 6, f'=IF(AND(ISNUMBER({W}{i}),ISNUMBER({EM}{i})),ABS(C{i}-{W}{i})/{EM}{i},"")', F_FORMULA, FMT_EM)
            _put(s, i, base + 7, f'=IF(ISNUMBER({DIST}{i}),MIN(1,2*NORMSDIST(-{DIST}{i})),"")', F_FORMULA, FMT_PCT0)
        _put(s, i, 26, f'=IF(AND(ISNUMBER({look("M", i)}),ISNUMBER({look("P", i)})),'
                       f'IF({look("M", i)}={look("P", i)},"OUI","NON"),"")', F_FORMULA)
        _put(s, i, 27, f'=IF(AND(ISNUMBER({look("S", i)}),ISNUMBER({look("V", i)})),'
                       f'IF({look("S", i)}={look("V", i)},"OUI","NON"),"")', F_FORMULA)
    last = max(first, first + len(records) - 1)
    for j, label in enumerate(labels):
        _put(s, 3, 2 + 2 * j, label, F_BOLD)
        _put(s, 3, 3 + 2 * j, f'=COUNTIF(H{first}:H{last},"{label}")', F_FORMULA_B, FMT_INT)
    fills = {SELL: FILL_SELL, BUY: FILL_BUY, NONE: FILL_NONE, OUT: FILL_OUT}
    _color_values(s, f"H{first}:H{last}", fills)
    _color_values(s, "B3:H3", fills)
    _color_values(s, f"Z{first}:AA{last}", {"OUI": FILL_SELL, "NON": FILL_WARN})
    for col in ("O", "W"):  # colonnes Liste
        _color_values(s, f"{col}{first}:{col}{last}", {"liste 1": FILL_SELL, "liste 2": FILL_LIST2})
    for col in ("L", "T"):  # colonnes DTE
        s.conditional_formatting.add(f"{col}{first}:{col}{last}", FormulaRule(
            formula=[f'AND(ISNUMBER({col}{first}),{col}{first}<{P["dte_min"]})'], fill=FILL_WARN))
    s.freeze_panes = "B7"
    s.auto_filter.ref = f"A6:AA{last}"


def _sheet_exclus(wb, cfg, excluded, failed):
    e = wb.create_sheet("Exclus")
    _title(e, f"{cfg['label'].capitalize()} liquides écartés de la synthèse", cfg["exclusion_note"])
    _header(e, 4, ["Ticker", "Nom", "Catégorie", "Prix export ($)", "OI total", _volume_label(cfg), "Raison"],
            [8, 44, 16, 12, 12, 12, 50])
    rows = [(r, "Catégorie exclue") for _, r in excluded.iterrows()] + [(r, f"Collecte échouée : {err}") for r, err in failed]
    for i, (r, reason) in enumerate(sorted(rows, key=lambda x: -x[0]["oi"]), start=5):
        for col, (value, fmt) in enumerate([(r["ticker"], None), (r["name"], None), (r["category"], None),
                                            (r["price"], FMT_USD), (r["oi"], FMT_INT), (r["volume"], FMT_INT),
                                            (reason, None)], start=1):
            _put(e, i, col, value, F_INPUT, fmt)


def _sell_rule_text(cfg):
    parts = []
    if cfg["sell_iv_min"]:
        parts.append(f"IV 30j ≥ {cfg['sell_iv_min']:.0%}")
    parts.append(f"IV/HV ≥ {cfg['sell_iv_hv_min']:.1f}")
    if cfg["sell_iv_pct_min"]:
        parts.append(f"IV Percentile ≥ {cfg['sell_iv_pct_min']:.0%}")
    return " et ".join(parts)


def _sheet_lecture(wb, cfg):
    lec = wb.create_sheet("Lecture")
    _title(lec, f"Comment lire la synthèse {cfg['label']}", "Une ligne par titre : la décision à gauche, l'exécution à droite.")
    lec.column_dimensions["A"].width = 26
    lec.column_dimensions["B"].width = 112
    guide = []
    if cfg["warnings"]:
        guide += [("AVERTISSEMENTS", None), *cfg["warnings"]]
    guide += [
        ("BLOCS", None),
        ("Volatilité", "IV/HV > 1 : le marché paie plus que le mouvement réalisé. IV Percentile : position de l'IV dans son historique sur 1 an."),
        ("Gamma", "Amorti = spot au-dessus du gamma flip 1M (dealers long gamma, mouvements amortis) ; Amplifié = en dessous. "
                  "Fragile / modéré / installé = distance au flip en expected moves sur 1 jour."),
        ("Décision", f"{SELL} : {_sell_rule_text(cfg)} + régime amorti. {BUY} : IV/HV ≤ {BUY_IV_HV_MAX:.1f} "
                     f"et IV Percentile ≤ {BUY_IV_PCT_MAX:.0%} + régime amplifié. Sinon {NONE} (le motif explique pourquoi)."),
        ("Exécution", "Le mur 1M donne le strike de référence, et son échéance dominante la durée maximale de l'option."),
        ("Distance (EM 1j)", "Proximité du mur en « journées types » : liste 1 (< 1 EM), liste 2 (≤ 2 EM), hors au-delà. "
                             "À lire avec la distance à l'échéance : un mur à 3 EM 1j n'est qu'à ~0,7 EM pour une échéance à 30 jours."),
        ("Robustesse", "OUI : même strike sur 1M et 3M, le niveau est structurel. NON : voir l'onglet Donnees (murs 3M)."),
        ("Régime « n/d »", "OptionCharts ne trouve pas de gamma flip : l'exposition gamma garde le même signe sur toute la plage "
                           "de prix. Sans régime mesurable, le titre reste en NE RIEN FAIRE."),
        ("RÉGIME FRAGILE", None),
        ("Pourquoi c'est important", "Un régime « fragile » peut basculer à la moindre séance : un put vendu en régime amorti fragile "
                                     "perd sa protection au moment précis où le spot baisse. Réduire la taille ou s'abstenir."),
        ("LECTURE DE P(TOUCHER)", None),
        ("Vendeur de prime", "Une P(toucher) faible au strike du mur = vente plus sûre. Au-delà de ~30 %, le mur est trop proche pour cette échéance."),
        ("Acheteur de prime", "Le mur dans le sens du mouvement attendu sert de cible. Une P(toucher) élevée = cible réaliste avant l'échéance."),
        ("Repères", "Distance 1 EM ≈ 32 %, 1,5 EM ≈ 13 %, 2 EM ≈ 5 %. Hypothèse : mouvement brownien sans dérive, volatilité = IV30."),
        ("ALERTES", None),
        ("DTE surligné", "L'échéance dominante est à moins de 7 jours : prime faible. Choisir une échéance plus longue, "
                         "sans dépasser celle qui porte le mur."),
        ("Événements", "Un IV/HV très élevé peut refléter un événement attendu (élection, banque centrale, résultats...) : "
                       "la prime paie un gap probable, que P(toucher) sous-estime."),
        ("Instantané", "Les données sont figées à la date de calcul. Changer un paramètre reclasse et recalcule, "
                       "mais ne rafraîchit pas les données."),
    ]
    r = 4
    for k, v in guide:
        if v is None:
            r += 1
            lec.cell(row=r, column=1, value=k).font = F_SECTION
        else:
            lec.cell(row=r, column=1, value=k).font = F_BOLD
            c = lec.cell(row=r, column=2, value=v)
            c.font, c.alignment = F_TEXT, Alignment(wrap_text=True, vertical="top")
        r += 1


def write_workbook(path, cfg, records, excluded, failed, run_ts, today):
    wb = Workbook()
    wb.calculation.fullCalcOnLoad = True  # aucune valeur en cache : Excel calcule a l'ouverture
    refs = _sheet_parametres(wb, cfg, run_ts, today)
    _sheet_donnees(wb, cfg, records)
    _sheet_synthese(wb, cfg, records, refs)
    _sheet_exclus(wb, cfg, excluded, failed)
    _sheet_lecture(wb, cfg)
    if failed:
        warn = wb["Synthese"].cell(row=4, column=1, value=(
            f"⚠ Collecte partielle : {len(failed)} {cfg['unit']}(s) sur {len(records) + len(failed)} non collecté(s) "
            f"— voir l'onglet Exclus."))
        warn.font = F_WARN
    # Onglet Technique : liens Zonebourse des titres retenus, valeurs remplies
    # ensuite par zonebourse_levels.py (import local : ce module importe celui-ci).
    from zonebourse_levels import build_technical_sheet, load_urls
    build_technical_sheet(wb, [(r["ticker"], r["classement"]) for r in records if r["classement"] in (SELL, BUY)],
                          load_urls())
    wb._sheets = [wb["Synthese"], wb["Technique"], wb["Donnees"], wb["Parametres"], wb["Exclus"], wb["Lecture"]]
    wb.active = 0
    wb.save(path)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run_market(name, session, run_ts):
    """Univers, collecte, calculs et ecriture des trois sorties d'un marche."""
    cfg = MARKETS[name]
    today = run_ts.date()
    universe, excluded = load_universe(cfg)
    if universe.empty:
        raise RuntimeError(f"Univers {cfg['label']} vide apres filtres : export {cfg['universe_table']} absent ou vide ?")

    fetched, failed = {}, []

    blocked = threading.Event()

    def fetch(row):
        # Coupe-circuit : un 403 signifie que le serveur bloque l'acces ;
        # continuer ne ferait qu'aggraver le blocage.
        if blocked.is_set():
            return row, None, "collecte interrompue : acces bloque par OptionCharts (403)"
        try:
            return row, fetch_ticker(session, row["ticker"], today), None
        except Exception as e:  # un titre en echec ne bloque pas les autres
            if getattr(getattr(e, "response", None), "status_code", None) == 403:
                blocked.set()
            return row, None, f"{type(e).__name__}: {e}"[:150]

    with ThreadPoolExecutor(max_workers=SCRAPE_MAX_WORKERS) as pool:
        for row, data, err in pool.map(fetch, (r for _, r in universe.iterrows())):
            if data is None or not data["iv30"] or not data["hv30"]:
                failed.append((row, err or "IV ou HV introuvable"))
                print(f"[warning] {row['ticker']} : {err or 'IV ou HV introuvable'}")
            else:
                fetched[row["ticker"]] = data
    if not fetched:
        raise RuntimeError(f"Aucun titre {cfg['label']} collecte sur OptionCharts : synthese non produite.")
    print(f"[collecte {cfg['label']}] {len(fetched)}/{len(universe)} collectes")

    records = build_records(universe, fetched, today, cfg)

    out_xlsx = cfg["xlsx"]
    try:
        if out_xlsx.exists():
            out_xlsx.unlink()
    except PermissionError:
        out_xlsx = paths.choose_output_path(cfg["xlsx"])
        print(f"[warning] {cfg['xlsx'].name} est verrouille : ecriture dans {out_xlsx.name}")
    write_workbook(out_xlsx, cfg, records, excluded, failed, run_ts, today)
    print(f"[ok] Wrote {paths.relative(out_xlsx)}")

    pd.DataFrame(records)[CSV_COLUMNS].to_csv(cfg["csv"], index=False)
    print(f"[ok] Wrote {paths.relative(cfg['csv'])}")

    oi = pd.concat([f["oi"].assign(ticker=t) for t, f in fetched.items()], ignore_index=True)
    oi[["ticker", "expiration", "expiration_type", "option_type", "strike", "open_interest"]].to_csv(cfg["oi_csv"], index=False)
    print(f"[ok] Wrote {paths.relative(cfg['oi_csv'])} ({len(oi)} lignes)")

    counts = pd.Series([r["classement"] for r in records]).value_counts()
    print(f"[synthese {cfg['label']}] " + " | ".join(f"{k} : {counts.get(k, 0)}" for k in (SELL, BUY, NONE, OUT)))
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description="Synthese de la prime : vendre / acheter / ne rien faire.")
    parser.add_argument("--market", choices=sorted(MARKETS), help="un seul marche (defaut : tous)")
    args = parser.parse_args(argv)

    paths.ensure_outputs()
    run_ts = datetime.now().astimezone()
    session = open_session()
    return {name: run_market(name, session, run_ts) for name in ([args.market] if args.market else MARKETS)}


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    main()
