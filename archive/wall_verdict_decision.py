import os
import sys
import argparse
import traceback
from math import erf, sqrt
from datetime import date

import numpy as np
import pandas as pd

# ===========================================================================
# Section 1 — Imports et constantes
# ===========================================================================

P_TOUCH_MIN       = 0.60
MIN_FLUX_TOTAL    = 2_000_000.0
MIN_FLUX_VERDICT  = 3
MIN_DTE           = 5
RATIO_SENTINEL    = 99.0
RATIO_EXTREME     = 8.0
IV_RANK_EVENT     = 80.0
VOL_RATIO_EVENT   = 1.5
HIST_MIN_RUNS     = 5
TD_RATIO          = 0.6904  # 252/365

TAILLES = ["ABSTENTION", "QUART", "DEMI", "PLEINE"]

TAILLE_BASE = {
    "FORTE":   "PLEINE",
    "MOYENNE": "DEMI",
    "FAIBLE":  "ABSTENTION",
}


def reduire_taille(taille, crans=1):
    """Descend d'un ou plusieurs crans, plancher a ABSTENTION."""
    if taille not in TAILLES:
        return "ABSTENTION"
    i = TAILLES.index(taille)
    return TAILLES[max(0, i - crans)]


def gamma_direction(regime_gamma):
    """Normalise regime_gamma en trois etats."""
    if not regime_gamma or pd.isna(regime_gamma):
        return "NEUTRE"
    rg = str(regime_gamma).upper().strip()
    if rg in ("LONG_FORT", "LONG"):
        return "LONG"
    if rg in ("SHORT_FORT", "SHORT"):
        return "SHORT"
    return "NEUTRE"


ETF_PAR_DEFAUT = "SPY"

TICKERS_QQQ = {
    "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "GOOG", "TSLA",
    "AVGO", "AMD", "INTC", "NFLX", "PLTR", "MU", "MSTR", "COST", "PEP",
}


def etf_de_reference(ticker):
    """QQQ pour la tech / grandes capitalisations Nasdaq, SPY sinon."""
    if not ticker or pd.isna(ticker):
        return ETF_PAR_DEFAUT
    return "QQQ" if str(ticker).upper().strip() in TICKERS_QQQ else ETF_PAR_DEFAUT


# ===========================================================================
# Section 2 — Chargement des entrées
# ===========================================================================

def load_wall_verdict(path="wall_analysis_output.xlsx", sheet_name="Shortlist_Actionable"):
    """Charge la feuille Excel wall_analysis_output.xlsx et normalise ses colonnes."""
    if not os.path.exists(path):
        print(f"[Erreur] Le fichier '{path}' est introuvable.", file=sys.stderr)
        sys.exit(1)

    try:
        with pd.ExcelFile(path) as xl:
            if sheet_name not in xl.sheet_names:
                # Fallback to Shortlist_Actionable or Wall_Verdict or first sheet
                if "Shortlist_Actionable" in xl.sheet_names:
                    sheet_name = "Shortlist_Actionable"
                elif "Wall_Verdict" in xl.sheet_names:
                    sheet_name = "Wall_Verdict"
                else:
                    sheet_name = xl.sheet_names[0]
            df = pd.read_excel(xl, sheet_name=sheet_name)
    except Exception as e:
        print(f"[Erreur] Impossible de lire la feuille '{sheet_name}' dans '{path}': {e}", file=sys.stderr)
        sys.exit(1)

    mapping = {
        "underlying_price": "spot",
        "mur": "wall_type",
        "strike": "wall_strike",
        "regime": "wall_regime",
        "dte": "wall_dte",
        "dist_em": "norm_dist_wall",
        "p_touch": "p_touch",
        "p(touch)": "p_touch",
        "ptouch": "p_touch",
        "ratio_pilote": "ratio_pilote",
        "ratio": "ratio_pilote",
        "canal_pilote": "canal_pilote",
        "canal": "canal_pilote",
        "scenario": "scenario",
        "gamma_dealer": "regime_gamma",
        "conviction": "conviction",
        "flux_total": "flow_total_qualifie",
        "n_gamma": "n_gam_qualifie",
        "n_flux": "n_flux_qualifie",
    }

    raw_cols = {col: str(col).strip().lower().replace(" ", "_") for col in df.columns}
    df = df.rename(columns=raw_cols)

    renames = {}
    for col in df.columns:
        if col in mapping:
            renames[col] = mapping[col]
        elif col.strip("()") in mapping:
            renames[col] = mapping[col.strip("()")]

    df = df.rename(columns=renames)

    # Convert numeric columns safely
    for num_col in ["spot", "wall_strike", "wall_dte", "norm_dist_wall", "p_touch",
                    "ratio_pilote", "flow_total_qualifie", "n_gam_qualifie",
                    "n_flux_qualifie", "iv_rank", "wall_oi", "annualized_vol"]:
        if num_col in df.columns:
            def _clean_num(val):
                if pd.isna(val):
                    return np.nan
                if isinstance(val, (int, float)):
                    return float(val)
                s = str(val).strip().replace(" ", "").replace("$", "")
                if s.endswith("%"):
                    try:
                        return float(s[:-1].replace(",", ".")) / 100.0
                    except ValueError:
                        return np.nan
                s = s.replace(",", ".")
                try:
                    return float(s)
                except ValueError:
                    return np.nan

            df[num_col] = df[num_col].apply(_clean_num)

    return df


def load_macro_aggregated(path="macro_aggregated.csv"):
    """Charge le CSV macro (séparateur ;, décimal ,)."""
    if not os.path.exists(path):
        return None
    try:
        return pd.read_csv(path, sep=";", decimal=",")
    except Exception as e:
        print(f"[Avertissement] Impossible de lire '{path}': {e}", file=sys.stderr)
        return None


def load_history(path="wall_verdict_history.csv"):
    """Charge le CSV historique produit par wall_analysis.py."""
    if not os.path.exists(path):
        return None
    try:
        return pd.read_csv(path)
    except Exception as e:
        print(f"[Avertissement] Impossible de lire '{path}': {e}", file=sys.stderr)
        return None


# ===========================================================================
# Section 3 — Fiabilité et filtres
# ===========================================================================

def normal_cdf(x):
    return 0.5 * (1.0 + erf(x / sqrt(2.0)))


def reconstruct_p_touch(norm_dist_wall, wall_dte):
    """p_touch = 2 * Phi(-z), z = norm_dist_wall / sqrt(TD_RATIO * wall_dte)"""
    if pd.isna(norm_dist_wall) or pd.isna(wall_dte) or wall_dte <= 0:
        return np.nan
    z = norm_dist_wall / sqrt(TD_RATIO * wall_dte)
    return min(1.0, 2.0 * normal_cdf(-z))


def reconstruct_volatility(row):
    """Reconstruit annualized_vol si expected_move_1d ou spot/norm_dist_wall présent."""
    spot = row.get("spot")
    norm_dist = row.get("norm_dist_wall")
    wall_strike = row.get("wall_strike")
    em1d = row.get("expected_move_1d")

    if (pd.isna(em1d) or em1d <= 0) and (pd.notna(spot) and pd.notna(norm_dist) and norm_dist > 0 and pd.notna(wall_strike)):
        em1d = abs(spot - wall_strike) / norm_dist

    if pd.notna(spot) and spot > 0 and pd.notna(em1d) and em1d > 0:
        daily_move_pct = em1d / spot
        return daily_move_pct * sqrt(252) * 100.0
    return np.nan


def detect_contradiction(row):
    """
    Le camp indique par le ratio contredit le signe du gamma dealer.
    Ne s'applique que si ratio != RATIO_SENTINEL (99.0) et ratio n'est pas NaN.
    """
    ratio = row.get("ratio_pilote")
    direction = gamma_direction(row.get("regime_gamma", ""))

    if pd.isna(ratio) or ratio == RATIO_SENTINEL or direction == "NEUTRE":
        return False

    ratio_dit_rupture = ratio >= 2.0
    ratio_dit_maintien = ratio <= 0.5

    return ((ratio_dit_rupture and direction == "LONG") or (ratio_dit_maintien and direction == "SHORT"))


def direction_source(row):
    """Ou lire la direction quand il n'y a PAS de contradiction."""
    if str(row.get("canal_pilote", "")).upper() == "DOLLAR":
        return "regime_gamma"
    return "ratio_pilote"


def detect_event_premium(row, hist_df=None):
    """Détecte une prime d'événement. Retourne (statut, motif)."""
    iv_rank = row.get("iv_rank")
    if pd.notna(iv_rank):
        if iv_rank >= IV_RANK_EVENT:
            return True, f"iv_rank={iv_rank:.0f}"
        return False, ""

    vol = row.get("annualized_vol")
    if pd.isna(vol):
        vol = reconstruct_volatility(row)

    if hist_df is not None and not hist_df.empty and "ticker" in hist_df.columns and "annualized_vol" in hist_df.columns:
        passe = hist_df[hist_df["ticker"] == row.get("ticker")]
        if len(passe) >= HIST_MIN_RUNS:
            mediane = passe["annualized_vol"].median()
            if mediane > 0 and pd.notna(vol):
                ratio = vol / mediane
                if ratio >= VOL_RATIO_EVENT:
                    return True, f"vol {vol:.0f}% vs mediane {mediane:.0f}% du titre"
                return False, ""

    return None, "indeterminable (iv_rank absent, historique insuffisant)"


def apply_reliability_filters(df, pre_filtered=False, hist_df=None):
    """Applique les filtres dans l'ordre obligatoire et retourne (qualified_df, excluded_df)."""
    if df is None or df.empty:
        empty = pd.DataFrame()
        return empty, empty

    qualified_rows = []
    excluded_rows = []

    for idx, orig_row in df.iterrows():
        row = orig_row.to_dict()

        # Étape 0 — Reconstruction
        if pd.isna(row.get("p_touch")) and pd.notna(row.get("norm_dist_wall")) and pd.notna(row.get("wall_dte")):
            row["p_touch"] = reconstruct_p_touch(row["norm_dist_wall"], row["wall_dte"])

        if pd.isna(row.get("annualized_vol")):
            row["annualized_vol"] = reconstruct_volatility(row)

        reg_gamma = row.get("regime_gamma")
        if pd.isna(reg_gamma) or str(reg_gamma).strip() == "" or str(reg_gamma).upper().strip() in ("ND", "NAN", "NONE"):
            row["exclusion_reason"] = "donnees_incompletes"
            row["exclusion_detail"] = "regime_gamma absent ou ND"
            excluded_rows.append(row)
            continue

        # Filtre 1 — DTE insuffisant
        dte = row.get("wall_dte")
        if pd.isna(dte) or dte < MIN_DTE:
            row["exclusion_reason"] = "dte_insuffisant"
            row["exclusion_detail"] = f"DTE={dte} < {MIN_DTE}"
            excluded_rows.append(row)
            continue

        # Filtre 2 — p_touch insuffisant
        ptouch = row.get("p_touch")
        if pd.isna(ptouch) or ptouch < P_TOUCH_MIN:
            pt_str = f"{ptouch:.2f}" if pd.notna(ptouch) else "NaN"
            row["exclusion_reason"] = "p_touch_insuffisant"
            row["exclusion_detail"] = f"P(Touch)={pt_str} < {P_TOUCH_MIN}"
            excluded_rows.append(row)
            continue

        # Filtre 3 — Gamma neutre
        g_dir = gamma_direction(reg_gamma)
        if g_dir == "NEUTRE":
            row["exclusion_reason"] = "gamma_neutre_ou_nd"
            row["exclusion_detail"] = f"regime_gamma={reg_gamma}"
            excluded_rows.append(row)
            continue

        # Filtre 4 — Flux insuffisant
        if not pre_filtered:
            flux_total = row.get("flow_total_qualifie")
            if pd.isna(flux_total) or flux_total < MIN_FLUX_TOTAL:
                ft_str = f"{flux_total:,.0f}$" if pd.notna(flux_total) else "NaN"
                row["exclusion_reason"] = "flux_insuffisant"
                row["exclusion_detail"] = f"flux_total={ft_str} < {MIN_FLUX_TOTAL:,.0f}$"
                excluded_rows.append(row)
                continue

        # Filtre 5 — Contradiction ratio / gamma
        if detect_contradiction(row):
            row["exclusion_reason"] = "contradiction_ratio_gamma"
            row["exclusion_detail"] = f"ratio={row.get('ratio_pilote')} vs gamma={reg_gamma}"
            excluded_rows.append(row)
            continue

        # Filtre 6 — Risque événement
        is_event, event_motif = detect_event_premium(row, hist_df)
        if is_event is True:
            row["exclusion_reason"] = "risque_evenement"
            row["exclusion_detail"] = event_motif
            excluded_rows.append(row)
            continue
        elif is_event is None:
            row["event_warning"] = "risque événement non vérifiable — la vérification du calendrier de résultats incombe à l'utilisateur"
        else:
            row["event_warning"] = None

        # Flag 7 — Ratio extrême (n'exclut pas)
        ratio = row.get("ratio_pilote")
        if pd.notna(ratio) and (ratio == RATIO_SENTINEL or ratio >= RATIO_EXTREME):
            row["low_sample_warning"] = True
        else:
            row["low_sample_warning"] = False

        qualified_rows.append(row)

    q_df = pd.DataFrame(qualified_rows) if qualified_rows else pd.DataFrame()
    e_df = pd.DataFrame(excluded_rows) if excluded_rows else pd.DataFrame()
    return q_df, e_df


# ===========================================================================
# Section 4 — Routage dans la matrice
# ===========================================================================

MATRIX_ROUTES = {
    ("NORMAL",  "PUT_WALL",  "LONG"):  (1, "bull_put_spread",  "Bull put spread au mur",           "HAUSSIER",        "vente_prime"),
    ("NORMAL",  "PUT_WALL",  "SHORT"): (2, "bear_put_spread",  "Bear put spread",                  "BAISSIER",        "achat_prime"),
    ("NORMAL",  "CALL_WALL", "LONG"):  (3, "covered_call",     "Covered call / collar",            "NEUTRE_HAUSSIER", "vente_prime"),
    ("NORMAL",  "CALL_WALL", "SHORT"): (4, "long_call",        "Long call au mur",                 "HAUSSIER",        "achat_prime"),
    ("FRANCHI", "PUT_WALL",  "LONG"):  (5, "action_vers_mur",  "Action vers le mur + vente call",  "HAUSSIER",        "vente_prime"),
    ("FRANCHI", "PUT_WALL",  "SHORT"): (6, "aucune",           "Aucune position",                  "NEUTRE",          "aucune"),
    ("FRANCHI", "CALL_WALL", "LONG"):  (7, "cash_secured_put", "Cash-secured put / attendre repli", "NEUTRE_HAUSSIER", "vente_prime"),
    ("FRANCHI", "CALL_WALL", "SHORT"): (8, "aucune",           "Aucune position",                  "NEUTRE",          "aucune"),
}


def route_to_matrix(row):
    """Route une ligne qualifiée vers la matrice de décision à 8 cas."""
    w_regime = str(row.get("wall_regime", "NORMAL")).upper().strip()
    w_type = str(row.get("wall_type", "")).upper().strip()
    g_dir = gamma_direction(row.get("regime_gamma"))

    key = (w_regime, w_type, g_dir)
    route_info = MATRIX_ROUTES.get(key)

    if not route_info:
        # Fallback if unmapped
        cas_num, pos_key, pos_name, sens, famille = 0, "aucune", "Aucune position (non mappe)", "NEUTRE", "aucune"
    else:
        cas_num, pos_key, pos_name, sens, famille = route_info

    conviction = str(row.get("conviction", "FAIBLE")).upper().strip()
    taille_base = TAILLE_BASE.get(conviction, "ABSTENTION")
    if cas_num in (6, 8):
        taille_base = "ABSTENTION"

    result = dict(row)
    result.update({
        "cas": cas_num,
        "position_key": pos_key,
        "position_name": pos_name,
        "sens": sens,
        "famille": famille,
        "taille_base": taille_base,
    })
    return result


# ===========================================================================
# Section 5 — Sentiment ETF et modulation
# ===========================================================================

def build_bucket_map(macro_df):
    """Construit le mapping DTE -> bucket depuis les bornes reelles du CSV macro."""
    if macro_df is None or macro_df.empty:
        return None
    requis = {"dte_min", "dte_max", "duration_bucket"}
    if not requis.issubset(set(macro_df.columns)):
        return None

    bornes = (macro_df[["duration_bucket", "dte_min", "dte_max"]]
              .drop_duplicates()
              .sort_values("dte_min"))
    return [(int(r.dte_min), int(r.dte_max), str(r.duration_bucket))
            for r in bornes.itertuples()]


def dte_to_bucket(dte, bucket_map=None):
    """Apparie un DTE a un bucket ETF."""
    if pd.isna(dte):
        return "mid"
    dte = float(dte)

    if not bucket_map:
        if dte <= 5:
            return "short"
        if dte <= 20:
            return "mid"
        return "long"

    for dmin, dmax, bucket in bucket_map:
        if dmin <= dte <= dmax:
            return bucket

    def distance(b):
        dmin, dmax, _ = b
        return dmin - dte if dte < dmin else dte - dmax

    return min(bucket_map, key=distance)[2]


def modulate_by_etf_sentiment(position, macro_df, bucket_map=None):
    """Module la taille de position en fonction du sentiment ETF de référence."""
    pos = dict(position)
    taille = pos.get("taille_base", "ABSTENTION")
    famille = pos.get("famille", "aucune")

    if taille == "ABSTENTION" or famille == "aucune" or macro_df is None or macro_df.empty:
        pos.update({
            "taille_finale": taille,
            "etf_utilise": None,
            "bucket_utilise": None,
            "etf_camp": None,
            "modulation_reason": "Aucune modulation (taille base abstention ou macro absent)",
            "divergence_etf": False,
        })
        return pos

    dte = pos.get("wall_dte", 10)
    bucket = dte_to_bucket(dte, bucket_map)
    etf_pref = etf_de_reference(pos.get("ticker"))

    # Helper to look up ETF info
    def get_etf_info(e_name, b_name):
        sub = macro_df[(macro_df["ticker"] == e_name) & (macro_df["duration_bucket"] == b_name)]
        if sub.empty:
            return None, None
        row = sub.iloc[0]
        return str(row.get("camp_dominant", "")).upper().strip(), str(row.get("conviction_agregee", "")).upper().strip()

    camp_pref, conv_pref = get_etf_info(etf_pref, bucket)

    alt_etf = "QQQ" if etf_pref == "SPY" else "SPY"
    camp_alt, conv_alt = get_etf_info(alt_etf, bucket)

    etf_final = etf_pref
    camp_final = camp_pref
    conv_final = conv_pref
    divergence = False

    if conv_pref == "FAIBLE" and conv_alt != "FAIBLE" and conv_alt is not None:
        etf_final = alt_etf
        camp_final = camp_alt
        conv_final = conv_alt
        reason_hdr = f"Conviction {etf_pref} FAIBLE -> Bascule sur {alt_etf}"
    elif conv_pref == "FAIBLE" and (conv_alt == "FAIBLE" or conv_alt is None):
        pos.update({
            "taille_finale": taille,
            "etf_utilise": etf_pref,
            "bucket_utilise": bucket,
            "etf_camp": camp_pref,
            "modulation_reason": f"Conviction FAIBLE sur SPY et QQQ ({bucket}) -> Aucune modulation",
            "divergence_etf": False,
        })
        return pos
    elif conv_pref != "FAIBLE" and conv_alt != "FAIBLE" and conv_alt is not None and camp_pref != camp_alt:
        divergence = True
        # Keep ETF with stronger conviction if applicable
        reason_hdr = f"Divergence {etf_pref} ({camp_pref}) vs {alt_etf} ({camp_alt})"
    else:
        reason_hdr = f"Alignement {etf_pref} ({bucket})"

    taille_mod = taille
    mod_effect = "Taille inchangée"

    if famille == "vente_prime":
        if camp_final == "ATTAQUE":
            taille_mod = reduire_taille(taille, 1)
            mod_effect = "Taille réduite (marché instable / ATTAQUE)"
    elif famille == "achat_prime":
        if camp_final == "DEFENSE":
            taille_mod = reduire_taille(taille, 1)
            mod_effect = "Taille réduite (marché ancré / DEFENSE)"

    pos.update({
        "taille_finale": taille_mod,
        "etf_utilise": etf_final,
        "bucket_utilise": bucket,
        "etf_camp": camp_final,
        "modulation_reason": f"{reason_hdr} — {mod_effect}",
        "divergence_etf": divergence,
    })
    return pos


# ===========================================================================
# Section 6 — Fiches des 8 cas
# ===========================================================================

def get_case_details(cas_number):
    """Retourne la fiche détaillée du cas (1 à 8)."""
    fiches = {
        1: {
            "contexte": "Le support tient, rebond attendu au contact du mur. Les dealers longs gamma achètent chaque baisse à l'approche du niveau.",
            "position": "Bull put spread au strike du mur (vendre put + acheter put plus bas)",
            "alternative": "Ordre d'achat de l'action au niveau du mur",
            "pourquoi": "Se faire payer pour promettre d'acheter exactement là où le gamma dealer dit que le prix rebondira.",
            "trajet_adverse": "Le flush — le prix perce le support de 2-3 % puis remonte. Put vendu dans la monnaie, perte latente violente, assignation anticipée possible.",
            "parade": "La jambe achetée borne la perte, tenir sans agir. Si assigné, réception des actions au strike = l'achat visé, garder le cash disponible. Jamais de stop sur le prix du spread.",
            "invalidation": "regime_gamma passe à NEUTRE/SHORT, ou wall_oi s'érode sur deux relevés.",
        },
        2: {
            "contexte": "Le support cède, chute accélérée à travers le mur. Dealers courts gamma vendent dans la baisse.",
            "position": "Bear put spread (acheter put au spot, vendre put sous le mur)",
            "alternative": "Achat de put sec",
            "pourquoi": "L'achat de prime n'est justifié qu'en régime SHORT — la volatilité réalisée attendue rémunère la prime avant que le thêta ne la mange.",
            "trajet_adverse": "Le détour — rebond de chat mort avant la chute. Triple dégât : delta contre soi, thêta qui fond, vol implicite qui se dégonfle sur le rebond.",
            "parade": "Échéance longue, jamais courte. Entrée en deux tranches. Taille = perte totale de la prime acceptable.",
            "invalidation": "regime_gamma passe à LONG/NEUTRE.",
        },
        3: {
            "contexte": "La résistance tient, montée vers le mur puis rejet. Dealers vendent chaque hausse à l'approche.",
            "position": "Covered call (action + vente call au mur) ; ajouter un put = collar",
            "alternative": "Vente de call credit spread",
            "pourquoi": "Capter le trajet spot->mur en vendant un potentiel au-delà du mur auquel le signal ne croit pas.",
            "trajet_adverse": "Détour vers le bas avant la montée, perte latente sur la jambe action.",
            "parade": "Le collar EST la réponse — le put borne la perte. Put placé sous la zone de bruit (2-3 EM journaliers).",
            "invalidation": "regime_gamma passe à NEUTRE/SHORT.",
        },
        4: {
            "contexte": "La résistance saute, cassure haussière accélérée.",
            "position": "Long call au strike du mur ou légèrement au-dessus",
            "alternative": "Bull call spread",
            "pourquoi": "Le régime SHORT promet un mouvement rapide qui justifie de payer la prime ; le hedging dealer accélère dans le bon sens.",
            "trajet_adverse": "Détour vers le bas avant la cassure (delta, thêta, temps).",
            "parade": "Échéance >= celle du mur, tranches, taille = perte totale acceptable, jamais de stop sur le prix de l'option.",
            "invalidation": "regime_gamma passe à LONG/NEUTRE.",
        },
        5: {
            "contexte": "Aimantation vers le haut puis blocage au mur (RETOUR_REJET). Le prix est passé SOUS le put wall.",
            "position": "Acheter l'action, viser une sortie AVANT le mur (ordre limite sous le strike). Version rémunérée : covered call",
            "alternative": "Achat d'un call ITM",
            "pourquoi": "Le signal donne une cible sans date — l'action est le seul instrument sans horloge.",
            "trajet_adverse": "Stop whipsaw — flush à la baisse, stop déclenché, puis montée au mur sans la position.",
            "parade": "UNE protection, jamais deux. Stop au-delà du bruit (2,5-3 EM journaliers) OU put de protection.",
            "invalidation": "regime_gamma passe à NEUTRE/SHORT, ou wall_oi s'érode.",
        },
        6: {
            "contexte": "Aucune force de rappel, dérive baissière continue.",
            "position": "AUCUNE",
            "alternative": "S'abstenir",
            "pourquoi": "Ni niveau d'appui ni force de rappel — tout trade serait un pari nu.",
            "trajet_adverse": "Rebond momentané ressemblant à un retournement.",
            "parade": "S'abstenir est une position. Attendre le prochain run et un nouveau mur.",
            "invalidation": "Sans objet.",
        },
        7: {
            "contexte": "Repli vers l'ancien mur devenu soutien. Le prix est passé AU-DESSUS du call wall.",
            "position": "Attendre le repli et acheter au mur. Version rémunérée : cash-secured put au mur",
            "alternative": "Ordre limite d'achat action au mur",
            "pourquoi": "Acheter au mur, c'est acheter là où la force de rappel est maximale.",
            "trajet_adverse": "Dépassement — le prix perce l'ancien mur vers le bas puis remonte. Assignation pendant le flush.",
            "parade": "Vendre le put légèrement SOUS le strike du mur pour absorber le dépassement. Cash disponible. Jamais de rachat en panique.",
            "invalidation": "regime_gamma passe à NEUTRE/SHORT, ou wall_oi s'érode.",
        },
        8: {
            "contexte": "Aucune force de rappel, poursuite sans ancrage.",
            "position": "AUCUNE",
            "alternative": "S'abstenir",
            "pourquoi": "Même logique que le cas 6.",
            "trajet_adverse": "Repli momentané ressemblant à un retour vers le support.",
            "parade": "Attendre le prochain run (mur redevenu NORMAL ou nouveau mur).",
            "invalidation": "Sans objet.",
        },
    }
    return fiches.get(cas_number, {
        "contexte": "Cas inconnu",
        "position": "AUCUNE",
        "alternative": "-",
        "pourquoi": "-",
        "trajet_adverse": "-",
        "parade": "-",
        "invalidation": "-",
    })


# ===========================================================================
# Section 7 — Génération du rapport & Rendu (MD & PDF)
# ===========================================================================

def build_sections(qualified_positions, excluded_df, macro_df=None, bucket_map=None):
    """Construit la structure de rapport intermédiaire à 6 sections."""
    sections = []

    # Section 1: Sentiment ETF par horizon
    s1_blocs = []
    if macro_df is not None and not macro_df.empty and {"duration_bucket", "ticker", "camp_dominant", "conviction_agregee"}.issubset(set(macro_df.columns)):
        headers = ["Horizon", "SPY camp", "SPY conv.", "QQQ camp", "QQQ conv.", "Sentiment net"]
        rows = []
        for b in ["short", "mid", "long"]:
            h_label = {"short": "COURT (0-5j)", "mid": "MOYEN (6-20j)", "long": "LONG (21-60j)"}.get(b, b)
            spy_sub = macro_df[(macro_df["ticker"] == "SPY") & (macro_df["duration_bucket"] == b)]
            qqq_sub = macro_df[(macro_df["ticker"] == "QQQ") & (macro_df["duration_bucket"] == b)]

            spy_c = spy_sub.iloc[0]["camp_dominant"] if not spy_sub.empty else "ND"
            spy_v = spy_sub.iloc[0]["conviction_agregee"] if not spy_sub.empty else "ND"
            qqq_c = qqq_sub.iloc[0]["camp_dominant"] if not qqq_sub.empty else "ND"
            qqq_v = qqq_sub.iloc[0]["conviction_agregee"] if not qqq_sub.empty else "ND"

            if spy_c == qqq_c:
                net = f"Aligné ({spy_c})"
            else:
                net = f"Divergent (SPY={spy_c} / QQQ={qqq_c})"
            rows.append([h_label, str(spy_c), str(spy_v), str(qqq_c), str(qqq_v), net])

        s1_blocs.append({"type": "table", "entetes": headers, "lignes": rows})
        s1_blocs.append({"type": "prose", "texte": "Implication : le sentiment ETF module la taille de position. Un marché en ATTAQUE réduit les ventes de prime, tandis qu'un marché en DEFENSE réduit les achats de prime."})
    else:
        s1_blocs.append({"type": "prose", "texte": "Table macro non fournie — modulation par sentiment ETF désactivée."})

    sections.append({"titre": "1. Sentiment ETF par horizon", "blocs": s1_blocs})

    # Section 2: Tableau de décision
    s2_blocs = []
    headers2 = ["Ticker", "Cas", "Position (terme technique)", "Sens", "Taille", "Point d'attention"]
    rows2 = []

    all_familles = []

    for pos in qualified_positions:
        tk = pos.get("ticker", "ND")
        cas = str(pos.get("cas", 0))
        pname = pos.get("position_name", "Aucune")
        sens = pos.get("sens", "NEUTRE")
        taille = pos.get("taille_finale", pos.get("taille_base", "ABSTENTION"))
        if pos.get("famille") and pos.get("famille") != "aucune":
            all_familles.append(pos.get("famille"))

        att_points = []
        if pos.get("low_sample_warning"):
            att_points.append("Échantillon faible (ratio pilote extrême)")
        if direction_source(pos) == "regime_gamma":
            att_points.append("Direction lue sur regime_gamma (canal DOLLAR)")
        if pos.get("divergence_etf"):
            att_points.append("Divergence ETF détectée")
        if pos.get("event_warning"):
            att_points.append("Risque événement non vérifiable")

        att_str = " | ".join(att_points) if att_points else "-"
        rows2.append([str(tk), cas, pname, sens, taille, att_str])

    if excluded_df is not None and not excluded_df.empty:
        for _, ex in excluded_df.iterrows():
            tk = ex.get("ticker", "ND")
            reason = ex.get("exclusion_reason", "exclu")
            detail = ex.get("exclusion_detail", "")
            rows2.append([str(tk), "-", "Aucune", "NEUTRE", "ABSTENTION", f"Exclu: {reason} ({detail})"])

    s2_blocs.append({"type": "table", "entetes": headers2, "lignes": rows2})
    sections.append({"titre": "2. Tableau de décision", "blocs": s2_blocs})

    # Section 3: Positions retenues
    s3_blocs = []
    retenues = [p for p in qualified_positions if p.get("taille_finale", p.get("taille_base")) != "ABSTENTION"]
    if retenues:
        for pos in retenues:
            tk = pos.get("ticker")
            cas_num = pos.get("cas")
            fiche = get_case_details(cas_num)
            strike = pos.get("wall_strike")
            dte = pos.get("wall_dte")
            t_fin = pos.get("taille_finale")

            txt = (f"**{tk}** — Cas {cas_num} : {fiche['position']}\n"
                   f"- **Taille finale :** {t_fin} ({pos.get('modulation_reason')})\n"
                   f"- **Paramètres :** Strike = {strike}, DTE >= {dte}\n"
                   f"- **Contexte :** {fiche['contexte']}\n"
                   f"- **Pourquoi :** {fiche['pourquoi']}\n"
                   f"- **Trajet adverse :** {fiche['trajet_adverse']}\n"
                   f"- **Parade :** {fiche['parade']}\n"
                   f"- **Invalidation :** {fiche['invalidation']}\n")
            s3_blocs.append({"type": "prose", "texte": txt})
    else:
        s3_blocs.append({"type": "prose", "texte": "Aucune position retenue (toutes en ABSTENTION ou exclues)."})

    sections.append({"titre": "3. Positions retenues", "blocs": s3_blocs})

    # Section 4: Exclusions qui méritent un regard
    s4_blocs = []
    if excluded_df is not None and not excluded_df.empty:
        headers4 = ["Ticker", "Motif", "Lecture"]
        rows4 = []
        for _, ex in excluded_df.iterrows():
            tk = ex.get("ticker", "ND")
            r = ex.get("exclusion_reason", "exclu")
            d = ex.get("exclusion_detail", "")
            rows4.append([str(tk), str(r), str(d)])
        s4_blocs.append({"type": "table", "entetes": headers4, "lignes": rows4})
    else:
        s4_blocs.append({"type": "prose", "texte": "Aucune exclusion."})

    sections.append({"titre": "4. Exclusions qui méritent un regard", "blocs": s4_blocs})

    # Section 5: Contrôle de volatilité implicite
    s5_blocs = []
    if qualified_positions:
        headers5 = ["Ticker", "Mvt 1D (EM)", "% du spot", "Vol annualisée", "Statut événement"]
        rows5 = []
        for pos in qualified_positions:
            tk = pos.get("ticker", "ND")
            spot = pos.get("spot", np.nan)
            em1d = pos.get("expected_move_1d", np.nan)
            vol = pos.get("annualized_vol", np.nan)
            ew = pos.get("event_warning")

            pct_spot = (em1d / spot * 100.0) if pd.notna(em1d) and pd.notna(spot) and spot > 0 else np.nan
            mvt_str = f"{em1d:.2f}$" if pd.notna(em1d) else "ND"
            pct_str = f"{pct_spot:.2f}%" if pd.notna(pct_spot) else "ND"
            vol_str = f"{vol:.1f}%" if pd.notna(vol) else "ND"
            stat_str = ew if ew else "OK (pas d'événement)"

            rows5.append([str(tk), mvt_str, pct_str, vol_str, stat_str])
        s5_blocs.append({"type": "table", "entetes": headers5, "lignes": rows5})
    else:
        s5_blocs.append({"type": "prose", "texte": "Aucun ticker qualifié à analyser."})

    sections.append({"titre": "5. Contrôle de volatilité implicite", "blocs": s5_blocs})

    # Section 6: Garde-fous (encadré)
    s6_blocs = []
    corr_warn = ""
    if len(set(all_familles)) == 1 and len(all_familles) > 1:
        corr_warn = f"\n- **ALERTE CORRÉLATION :** Toutes les positions retenues appartiennent à la même famille ({all_familles[0]}). Réduire l'exposition globale."

    encadre_txt = (
        "- **Avant d'entrer :** vérifier la volatilité implicite réelle, ainsi que l'absence de résultats ou d'événement macro dans la fenêtre — le module ne le vérifie pas.\n"
        "- **Pendant la position :** relancer le pipeline tous les 2-3 jours ; si regime_gamma quitte LONG ou si wall_oi s'érode sur deux relevés, sortir, que le prix ait bougé ou non.\n"
        f"- **Corrélation :** attention à l'exposition globale cumulative.{corr_warn}\n"
        "- **Dimensionnement :** la matrice est déduite de la mécanique, pas validée par l'historique — dimensionner petit.\n"
        "- **Disclaimer :** lecture de structure, pas un conseil d'investissement. Les positions réelles des dealers restent inobservables. Un contre-mouvement de 1-2 EM journaliers est du bruit prévu par le modèle, pas une invalidation."
    )
    s6_blocs.append({"type": "encadre", "titre": "GARDE-FOUS ET RÈGLES D'EXÉCUTION", "texte": encadre_txt})
    sections.append({"titre": "6. Garde-fous", "blocs": s6_blocs})

    return sections


def render_markdown(sections, output_path="decision.md"):
    """Rend la structure intermédiaire en Markdown."""
    lines = []
    lines.append("# Rapport de Décision — Murs d'Options\n")
    lines.append(f"*Date : {date.today().strftime('%d/%m/%Y')}*\n")

    for sec in sections:
        lines.append(f"## {sec['titre']}\n")
        for bloc in sec["blocs"]:
            btype = bloc["type"]
            if btype == "prose":
                lines.append(f"{bloc['texte']}\n")
            elif btype == "table":
                entetes = bloc["entetes"]
                lignes = bloc["lignes"]
                lines.append("| " + " | ".join(entetes) + " |")
                lines.append("| " + " | ".join(["---"] * len(entetes)) + " |")
                for lig in lignes:
                    lines.append("| " + " | ".join([str(c) for c in lig]) + " |")
                lines.append("")
            elif btype == "encadre":
                lines.append(f"> ### {bloc['titre']}")
                for sub_line in bloc["texte"].split("\n"):
                    lines.append(f"> {sub_line}")
                lines.append("")

    content = "\n".join(lines)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"[ok] Rapport Markdown écrit dans {output_path}")


def render_pdf(sections, output_path="decision.pdf"):
    """Rend la structure intermédiaire en PDF paysage A4 élégant via ReportLab."""
    try:
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether, HRFlowable
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.pdfgen import canvas
    except ImportError:
        print("[Avertissement] reportlab n'est pas installé. Rendu PDF ignoré (utilisez `pip install reportlab`).", file=sys.stderr)
        return

    class NumberedCanvas(canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_page_states = []

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            num_pages = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                self.draw_page_number(num_pages)
                super().showPage()
            super().save()

        def draw_page_number(self, page_count):
            self.saveState()
            self.setFont("Helvetica", 8)
            self.setFillColor(colors.HexColor("#555555"))
            text = f"Page {self._pageNumber} sur {page_count} — Rapport de Décision OptionCharts"
            self.drawRightString(A4[1] - 30, 20, text)
            self.restoreState()

    NAVY = colors.HexColor("#1F3864")
    BLEU = colors.HexColor("#2E5FA3")
    GRIS_PALE = colors.HexColor("#F2F5FA")
    OR_PALE = colors.HexColor("#FBF6E8")
    OR_BORD = colors.HexColor("#C89B2A")
    BORD = colors.HexColor("#B8C4D8")

    doc = SimpleDocTemplate(
        output_path,
        pagesize=landscape(A4),
        rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=35
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("DocTitle", parent=styles["Heading1"], fontSize=18, leading=22, textColor=NAVY, spaceAfter=4)
    h2_style = ParagraphStyle("SecTitle", parent=styles["Heading2"], fontSize=13, leading=16, textColor=BLEU, spaceBefore=10, spaceAfter=6)
    body_style = ParagraphStyle("Body", parent=styles["Normal"], fontSize=9, leading=12, textColor=colors.HexColor("#222222"))
    cell_style = ParagraphStyle("Cell", parent=styles["Normal"], fontSize=8, leading=10)
    cell_hdr = ParagraphStyle("CellHdr", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.white, fontName="Helvetica-Bold")
    enc_hdr = ParagraphStyle("EncHdr", parent=styles["Heading3"], fontSize=10, leading=13, textColor=NAVY, fontName="Helvetica-Bold", spaceAfter=4)

    elements = []
    elements.append(Paragraph("Rapport de Décision — Murs d'Options", title_style))
    elements.append(Paragraph(f"Date d'analyse : {date.today().strftime('%d/%m/%Y')}", body_style))
    elements.append(Spacer(1, 8))

    for sec in sections:
        elements.append(Paragraph(sec["titre"], h2_style))
        elements.append(HRFlowable(width="100%", thickness=1, color=BORD, spaceAfter=6, spaceBefore=0))

        for bloc in sec["blocs"]:
            btype = bloc["type"]

            if btype == "prose":
                # Handle basic formatting
                p_text = bloc["texte"].replace("\n", "<br/>")
                elements.append(Paragraph(p_text, body_style))
                elements.append(Spacer(1, 6))

            elif btype == "table":
                entetes = bloc["entetes"]
                lignes = bloc["lignes"]

                table_data = []
                hdr_row = [Paragraph(c, cell_hdr) for c in entetes]
                table_data.append(hdr_row)

                for r in lignes:
                    row_cells = [Paragraph(str(c), cell_style) for c in r]
                    table_data.append(row_cells)

                t = Table(table_data, hAlign="LEFT")
                t_style = [
                    ('BACKGROUND', (0, 0), (-1, 0), NAVY),
                    ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                    ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ('INNERGRID', (0, 0), (-1, -1), 0.4, BORD),
                    ('BOX', (0, 0), (-1, -1), 0.6, NAVY),
                    ('TOPPADDING', (0, 0), (-1, -1), 4),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                ]
                for i in range(1, len(table_data)):
                    if i % 2 == 0:
                        t_style.append(('BACKGROUND', (0, i), (-1, i), GRIS_PALE))

                t.setStyle(TableStyle(t_style))
                elements.append(t)
                elements.append(Spacer(1, 8))

            elif btype == "encadre":
                enc_data = [
                    [Paragraph(bloc["titre"], enc_hdr)],
                    [Paragraph(bloc["texte"].replace("\n", "<br/>"), body_style)]
                ]
                enc_table = Table(enc_data, colWidths=[780], hAlign="LEFT")
                enc_table.setStyle(TableStyle([
                    ('BACKGROUND', (0, 0), (-1, -1), OR_PALE),
                    ('BOX', (0, 0), (-1, -1), 0.5, BORD),
                    ('LINELEFT', (0, 0), (0, -1), 3.5, OR_BORD),
                    ('TOPPADDING', (0, 0), (-1, -1), 6),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
                    ('LEFTPADDING', (0, 0), (-1, -1), 10),
                    ('RIGHTPADDING', (0, 0), (-1, -1), 10),
                ]))
                elements.append(enc_table)
                elements.append(Spacer(1, 8))

    doc.build(elements, canvasmaker=NumberedCanvas)
    print(f"[ok] Rapport PDF écrit dans {output_path}")


# ===========================================================================
# Section 8 — CLI et point d'entrée
# ===========================================================================

def main():
    parser = argparse.ArgumentParser(description="Décision sur les murs d'options")
    parser.add_argument("--wall", default="wall_analysis_output.xlsx",
                        help="Chemin du wall_analysis_output.xlsx")
    parser.add_argument("--sheet", default="Shortlist_Actionable",
                        help="Feuille a lire (Shortlist_Actionable ou Wall_Verdict)")
    parser.add_argument("--macro", default="macro_aggregated.csv",
                        help="CSV macro agrege (optionnel)")
    parser.add_argument("--history", default="wall_verdict_history.csv",
                        help="CSV historique, pour la detection d'evenement (optionnel)")
    parser.add_argument("--out", default="decision",
                        help="Chemin de sortie sans extension")
    parser.add_argument("--format", choices=["md", "pdf", "both"], default="both",
                        help="Format de sortie (defaut : les deux)")
    parser.add_argument("--pre-filtered", action="store_true",
                        help="Table deja filtree en amont — ne pas reappliquer le filtre de flux")
    parser.add_argument("--test", action="store_true", help="Executer les tests unitaires")

    args = parser.parse_args()

    if args.test:
        _run_tests()
        return

    wall_df = load_wall_verdict(args.wall, args.sheet)
    macro_df = load_macro_aggregated(args.macro)
    hist_df = load_history(args.history)

    bucket_map = build_bucket_map(macro_df)

    qualified_df, excluded_df = apply_reliability_filters(
        wall_df, pre_filtered=args.pre_filtered, hist_df=hist_df
    )

    qualified_positions = []
    if not qualified_df.empty:
        for _, row in qualified_df.iterrows():
            pos_routed = route_to_matrix(row.to_dict())
            pos_modulated = modulate_by_etf_sentiment(pos_routed, macro_df, bucket_map)
            qualified_positions.append(pos_modulated)

    sections = build_sections(qualified_positions, excluded_df, macro_df, bucket_map)

    out_md = f"{args.out}.md"
    out_pdf = f"{args.out}.pdf"

    if args.format in ("md", "both"):
        render_markdown(sections, out_md)
    if args.format in ("pdf", "both"):
        render_pdf(sections, out_pdf)

    # Resume stdout
    n_qual = len(qualified_positions)
    n_excl = len(excluded_df) if excluded_df is not None and not excluded_df.empty else 0
    n_ret = len([p for p in qualified_positions if p.get("taille_finale", p.get("taille_base")) != "ABSTENTION"])

    print("\n" + "=" * 60)
    print("RÉSUMÉ D'EXÉCUTION — DECISION ENGINE")
    print(f"  - Tickers analysés : {n_qual + n_excl}")
    print(f"  - Tickers qualifiés : {n_qual} ({n_ret} positions retenues)")
    print(f"  - Tickers écartés   : {n_excl}")

    if n_excl > 0 and "exclusion_reason" in excluded_df.columns:
        top_reasons = excluded_df["exclusion_reason"].value_counts().to_dict()
        print("  - Motifs d'exclusion :", top_reasons)
    print("=" * 60)


# ===========================================================================
# UNIT TESTS
# ===========================================================================

def _run_tests():
    """Suite de tests unitaires (T1 à T16)."""
    print("=" * 60)
    print("Exécution des tests unitaires (wall_verdict_decision.py)")
    print("=" * 60)

    passed = 0
    failed = 0

    def check(name, cond, details=""):
        nonlocal passed, failed
        if cond:
            print(f"  [PASS] {name}")
            passed += 1
        else:
            print(f"  [FAIL] {name} -- {details}")
            failed += 1

    # T1 — 8 cas de la matrice
    print("\n--- T1: Matrix Routing (8 cases) ---")
    try:
        cases_test = [
            ("NORMAL", "PUT_WALL", "LONG_FORT", 1, "bull_put_spread"),
            ("NORMAL", "PUT_WALL", "SHORT", 2, "bear_put_spread"),
            ("NORMAL", "CALL_WALL", "LONG", 3, "covered_call"),
            ("NORMAL", "CALL_WALL", "SHORT_FORT", 4, "long_call"),
            ("FRANCHI", "PUT_WALL", "LONG", 5, "action_vers_mur"),
            ("FRANCHI", "PUT_WALL", "SHORT", 6, "aucune"),
            ("FRANCHI", "CALL_WALL", "LONG", 7, "cash_secured_put"),
            ("FRANCHI", "CALL_WALL", "SHORT", 8, "aucune"),
        ]
        for w_reg, w_type, g_reg, exp_cas, exp_key in cases_test:
            res = route_to_matrix({"wall_regime": w_reg, "wall_type": w_type, "regime_gamma": g_reg, "conviction": "FORTE"})
            check(f"Case {exp_cas} ({w_reg}/{w_type}/{g_reg})", res["cas"] == exp_cas and res["position_key"] == exp_key, f"got cas={res['cas']}, key={res['position_key']}")
    except Exception as e:
        print(f"  [FAIL] T1 exception: {e}")
        failed += 1

    # T2 — p_touch < 0.60 -> exclusion
    print("\n--- T2: p_touch < 0.60 Exclusion ---")
    try:
        df_t2 = pd.DataFrame([{
            "ticker": "AAPL", "wall_dte": 10, "p_touch": 0.55, "regime_gamma": "LONG",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 1.0, "canal_pilote": "GAMMA"
        }])
        q, e = apply_reliability_filters(df_t2)
        check("p_touch=0.55 excluded", len(q) == 0 and len(e) == 1 and e.iloc[0]["exclusion_reason"] == "p_touch_insuffisant")
    except Exception as e:
        print(f"  [FAIL] T2 exception: {e}")
        failed += 1

    # T3 — regime_gamma NEUTRE/ND -> exclusion
    print("\n--- T3: regime_gamma Neutral Exclusion ---")
    try:
        df_t3 = pd.DataFrame([{
            "ticker": "MSFT", "wall_dte": 10, "p_touch": 0.80, "regime_gamma": "NEUTRE",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 1.0, "canal_pilote": "GAMMA"
        }])
        q, e = apply_reliability_filters(df_t3)
        check("gamma=NEUTRE excluded", len(q) == 0 and len(e) == 1 and e.iloc[0]["exclusion_reason"] == "gamma_neutre_ou_nd")
    except Exception as e:
        print(f"  [FAIL] T3 exception: {e}")
        failed += 1

    # T4 — Flux < 2M$ -> exclusion sauf pre_filtered
    print("\n--- T4: Flow Threshold & Pre-filtered Flag ---")
    try:
        df_t4 = pd.DataFrame([{
            "ticker": "NVDA", "wall_dte": 10, "p_touch": 0.80, "regime_gamma": "LONG",
            "flow_total_qualifie": 1_000_000.0, "ratio_pilote": 1.0, "canal_pilote": "GAMMA"
        }])
        q1, e1 = apply_reliability_filters(df_t4, pre_filtered=False)
        q2, e2 = apply_reliability_filters(df_t4, pre_filtered=True)
        check("flow < 2M excluded when pre_filtered=False", len(q1) == 0 and len(e1) == 1)
        check("flow < 2M accepted when pre_filtered=True", len(q2) == 1 and len(e2) == 0)
    except Exception as e:
        print(f"  [FAIL] T4 exception: {e}")
        failed += 1

    # T5 — Contradiction ratio/gamma
    print("\n--- T5: Ratio/Gamma Contradiction ---")
    try:
        df_t5_gam = pd.DataFrame([{
            "ticker": "AMD", "wall_dte": 10, "p_touch": 0.80, "regime_gamma": "LONG_FORT",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 2.65, "canal_pilote": "GAMMA"
        }])
        df_t5_dlr = pd.DataFrame([{
            "ticker": "AMD", "wall_dte": 10, "p_touch": 0.80, "regime_gamma": "LONG_FORT",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 2.65, "canal_pilote": "DOLLAR"
        }])
        q_g, e_g = apply_reliability_filters(df_t5_gam)
        q_d, e_d = apply_reliability_filters(df_t5_dlr)
        check("Contradiction on GAMMA channel excluded", len(e_g) == 1 and e_g.iloc[0]["exclusion_reason"] == "contradiction_ratio_gamma")
        check("Contradiction on DOLLAR channel also excluded", len(e_d) == 1 and e_d.iloc[0]["exclusion_reason"] == "contradiction_ratio_gamma")
    except Exception as e:
        print(f"  [FAIL] T5 exception: {e}")
        failed += 1

    # T6 — Ratio sentinelle 99 -> warning sans exclusion
    print("\n--- T6: Sentinel Ratio 99.0 ---")
    try:
        df_t6 = pd.DataFrame([{
            "ticker": "META", "wall_dte": 10, "p_touch": 0.80, "regime_gamma": "LONG",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 99.0, "canal_pilote": "GAMMA"
        }])
        q, e = apply_reliability_filters(df_t6)
        check("Sentinel ratio 99.0 not excluded", len(q) == 1 and bool(q.iloc[0]["low_sample_warning"]) is True)
    except Exception as e:
        print(f"  [FAIL] T6 exception: {e}")
        failed += 1

    # T7 — Reconstruction p_touch
    print("\n--- T7: p_touch Reconstruction ---")
    try:
        pt = reconstruct_p_touch(norm_dist_wall=1.0, wall_dte=10)
        check("Reconstructed p_touch > 0.60 for dist 1.0, DTE 10", pt is not None and pt > 0.60, f"got {pt}")
    except Exception as e:
        print(f"  [FAIL] T7 exception: {e}")
        failed += 1

    # T8 — Modulation: vente de prime + ATTAQUE -> QUART (pas ABSTENTION)
    print("\n--- T8: ETF Modulation (Selling Premium + ATTAQUE) ---")
    try:
        pos_t8 = {
            "ticker": "AAPL", "wall_dte": 10, "taille_base": "DEMI", "famille": "vente_prime",
            "cas": 1, "position_key": "bull_put_spread"
        }
        macro_df8 = pd.DataFrame([
            {"ticker": "QQQ", "duration_bucket": "mid", "camp_dominant": "ATTAQUE", "conviction_agregee": "FORTE"}
        ])
        mod8 = modulate_by_etf_sentiment(pos_t8, macro_df8)
        check("DEMI reduced by 1 step to QUART", mod8["taille_finale"] == "QUART", f"got {mod8['taille_finale']}")
    except Exception as e:
        print(f"  [FAIL] T8 exception: {e}")
        failed += 1

    # T9 — Modulation: achat de prime + DEFENSE -> réduction d'un cran
    print("\n--- T9: ETF Modulation (Buying Premium + DEFENSE) ---")
    try:
        pos_t9 = {
            "ticker": "AAPL", "wall_dte": 10, "taille_base": "PLEINE", "famille": "achat_prime",
            "cas": 4, "position_key": "long_call"
        }
        macro_df9 = pd.DataFrame([
            {"ticker": "QQQ", "duration_bucket": "mid", "camp_dominant": "DEFENSE", "conviction_agregee": "FORTE"}
        ])
        mod9 = modulate_by_etf_sentiment(pos_t9, macro_df9)
        check("PLEINE reduced by 1 step to DEMI", mod9["taille_finale"] == "DEMI", f"got {mod9['taille_finale']}")
    except Exception as e:
        print(f"  [FAIL] T9 exception: {e}")
        failed += 1

    # T10 — Report Structure (6 sections)
    print("\n--- T10: Report Section Structure ---")
    try:
        secs = build_sections([], pd.DataFrame())
        check("Report contains 6 sections", len(secs) == 6, f"got {len(secs)}")
    except Exception as e:
        print(f"  [FAIL] T10 exception: {e}")
        failed += 1

    # T11 — Flexible Column Mapping
    print("\n--- T11: Flexible Column Mapping ---")
    try:
        # Tested by load_wall_verdict normalization logic
        df_raw = pd.DataFrame([{"Underlying Price": 150.0, "Mur": "CALL_WALL", "Strike": 160.0, "DTE": 10, "Dist EM": 1.2, "P(Touch)": "75%", "Regime": "NORMAL", "Gamma dealer": "LONG", "Conviction": "FORTE", "Flux Total": 5000000}])
        # Save temp file
        tmp_xlsx = "_tmp_test_t11.xlsx"
        df_raw.to_excel(tmp_xlsx, sheet_name="Shortlist_Actionable", index=False)
        loaded = load_wall_verdict(tmp_xlsx, "Shortlist_Actionable")
        os.remove(tmp_xlsx)
        check("Columns normalized correctly", "spot" in loaded.columns and "wall_strike" in loaded.columns and loaded.iloc[0]["p_touch"] == 0.75)
    except Exception as e:
        print(f"  [FAIL] T11 exception: {e}")
        failed += 1

    # T12 — DTE = 1 -> exclusion
    print("\n--- T12: Low DTE Exclusion ---")
    try:
        df_t12 = pd.DataFrame([{
            "ticker": "TSLA", "wall_dte": 1, "p_touch": 0.80, "regime_gamma": "LONG",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 1.0
        }])
        q, e = apply_reliability_filters(df_t12)
        check("DTE=1 excluded for dte_insuffisant", len(e) == 1 and e.iloc[0]["exclusion_reason"] == "dte_insuffisant")
    except Exception as e:
        print(f"  [FAIL] T12 exception: {e}")
        failed += 1

    # T13 — Event risk (iv_rank vs vol annualisee)
    print("\n--- T13: Event Risk Filter ---")
    try:
        df_t13_a = pd.DataFrame([{
            "ticker": "GOOGL", "wall_dte": 10, "p_touch": 0.80, "regime_gamma": "LONG",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 1.0, "iv_rank": 85.0
        }])
        df_t13_b = pd.DataFrame([{
            "ticker": "GOOGL", "wall_dte": 10, "p_touch": 0.80, "regime_gamma": "LONG",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 1.0, "iv_rank": 40.0, "annualized_vol": 85.0
        }])
        q_a, e_a = apply_reliability_filters(df_t13_a)
        q_b, e_b = apply_reliability_filters(df_t13_b)
        check("iv_rank=85 excluded for risque_evenement", len(e_a) == 1 and e_a.iloc[0]["exclusion_reason"] == "risque_evenement")
        check("iv_rank=40 not excluded by high vol without history", len(q_b) == 1)
    except Exception as e:
        print(f"  [FAIL] T13 exception: {e}")
        failed += 1

    # T14 — Dynamic bucket map (DTE 22 -> long)
    print("\n--- T14: Dynamic Bucket Map ---")
    try:
        macro_dyn = pd.DataFrame([
            {"duration_bucket": "short", "dte_min": 0, "dte_max": 5},
            {"duration_bucket": "mid", "dte_min": 6, "dte_max": 16},
            {"duration_bucket": "long", "dte_min": 23, "dte_max": 51},
        ])
        b_map = build_bucket_map(macro_dyn)
        b22 = dte_to_bucket(22, b_map)
        check("DTE 22 mapped to 'long' (closest bound 23)", b22 == "long", f"got {b22}")
    except Exception as e:
        print(f"  [FAIL] T14 exception: {e}")
        failed += 1

    # T15 — Filter order (Step 0 reconstruction before evaluation)
    print("\n--- T15: Filter Order (Step 0 Reconstruction) ---")
    try:
        df_t15 = pd.DataFrame([{
            "ticker": "AMZN", "norm_dist_wall": 1.0, "wall_dte": 10, "regime_gamma": "LONG",
            "flow_total_qualifie": 3_000_000.0, "ratio_pilote": 1.0
            # p_touch missing!
        }])
        q, e = apply_reliability_filters(df_t15)
        check("Missing p_touch reconstructed and qualified", len(q) == 1 and pd.notna(q.iloc[0]["p_touch"]))
    except Exception as e:
        print(f"  [FAIL] T15 exception: {e}")
        failed += 1

    # T16 — FAIBLE conviction on both ETFs -> no modulation, flagged
    print("\n--- T16: Both ETFs FAIBLE Conviction ---")
    try:
        pos_t16 = {
            "ticker": "NFLX", "wall_dte": 10, "taille_base": "DEMI", "famille": "vente_prime",
            "cas": 1, "position_key": "bull_put_spread"
        }
        macro_df16 = pd.DataFrame([
            {"ticker": "SPY", "duration_bucket": "mid", "camp_dominant": "ATTAQUE", "conviction_agregee": "FAIBLE"},
            {"ticker": "QQQ", "duration_bucket": "mid", "camp_dominant": "ATTAQUE", "conviction_agregee": "FAIBLE"},
        ])
        mod16 = modulate_by_etf_sentiment(pos_t16, macro_df16)
        check("Taille unchanged when both ETFs FAIBLE", mod16["taille_finale"] == "DEMI" and "Aucune modulation" in mod16["modulation_reason"])
    except Exception as e:
        print(f"  [FAIL] T16 exception: {e}")
        failed += 1

    print("\n" + "=" * 60)
    print(f"Résultats : {passed} réussis, {failed} échoués")
    print("=" * 60)


if __name__ == "__main__":
    main()
