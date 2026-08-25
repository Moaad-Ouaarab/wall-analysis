"""
Tests unitaires de generate_report.py.

Lancer :  py tests/test_generate_report.py
      ou  py generate_report.py --test
      ou  py tests/run_all.py

Couverture :
  T1 parseur multi-blocs : 5 blocs, en-tete de lecture, typage des colonnes
  T2 bloc manquant -> dict partiel, signale au LLM, pas d'exception
  T3 system prompt purge de tout le vocabulaire du schema herite
  T4 contrat des 6 sections : un rapport tronque doit echouer
  T5 decoupage du Markdown et conversion inline vers reportlab
  T6 rendu PDF
  T7 chaine complete sur les artefacts du jour (ignore s'ils sont absents)
  T8 _format_exc : cause chainee exposee, message inchange si pas de cause
"""

import os
import re
import sys
import tempfile
import traceback

import pandas as pd

from _common import Results          # ajoute aussi la racine du depot a sys.path

import paths
from generate_report import (
    BLOCK_LABELS,
    GROQ_BLOC_E_ROWS,
    REQUIRED_SECTIONS,
    SYSTEM_PROMPT_DEFAULT,
    SYSTEM_PROMPT_GROQ,
    _count_retained,
    _format_exc,
    build_user_prompt,
    compact_blocks_for_groq,
    format_macro_for_prompt,
    group_blocks,
    md_inline,
    parse_multiblock_csv,
    render_pdf,
    split_sections,
    strip_accents,
    validate_sections,
)


_SAMPLE_CSV = """# MACRO SENTIMENT SUMMARY - SPY/QQQ - genere le 2026-08-01 19:00
# Lecture : gex_ratio>+0.10 dealers longs gamma (marche ancre) ; <-0.10 courts gamma.
# taux_exploitable<0.40 ou n_flux<10 : bucket peu fiable.

[BLOC_A_SENTIMENT_PAR_HORIZON]
ticker;bucket;dte_min;dte_max;n_flux;flux_brut_musd;taux_exploitable;gex_ratio;net_flow;skew;put_call_value;concordance;n_signaux_dispo;iv_bucket
SPY;short;0;5;82;20.28;0.68;-0.74;-0.21;NA;0.55;1;2;NA
QQQ;short;0;5;126;72.91;0.61;-0.22;-0.09;NA;2.85;1;2;NA

[BLOC_B_STRUCTURE]
ticker;bucket;oi_top3_strikes;oi_concentration;vol_oi_ratio
SPY;short;550P:302k|470P:153k;0.28;8.15

[BLOC_C_REGIME_VOL]
ticker;spot;iv30;iv_rank;term_slope;skew_global
SPY;748.22;13.1;12.4;NA;NA
QQQ;689.34;22.9;54.7;NA;NA

[BLOC_D_HORS_HORIZON]
ticker;n_flux;flux_brut_musd;gex_ratio;net_flow;plus_gros_flux
SPY;280;278.99;0.69;0.46;"PUT 625 77DTE 38.5M VENTE"

[BLOC_E_TOP_FLUX]
ticker;dte;strike;option_type;total_value_musd;trade_side;sentiment_fournisseur
SPY;77;625;PUT;38.55;VENTE;bullish
"""

_COMPLETE_REPORT = """## 1. Sentiment ETF par horizon

| Horizon | QQQ | SPY | Gamma dealer indice | Sentiment | Effet sur les positions du jour |
|---|---|---|---|---|---|
| COURT<br/>0-5 jours | bearish (gex -0.22) | bearish (gex -0.74) | Short | Instable | Aucun mur sur cet horizon. |

Lecture d'ensemble : les deux indices sont courts gamma sur le court terme.

## 2. Tableau de décision

| Ticker | Cas | Position (terme technique) | Sens | Taille | Point d'attention |
|---|---|---|---|---|---|
| AMD | 3 | Covered call 500 | Haussier borné | Demie | Vol implicite élevée |
| META | — | Aucune | — | — | Pas d'ancrage |

*Une position retenue sur deux tickers analysés.*

## 3. Positions retenues

### AMD — Cas 3 : NORMAL · CALL_WALL · gamma LONG_FORT

Le ratio 0,38 est cohérent avec le gamma LONG_FORT. **Modulation :** horizon LONG en short
gamma, la vente de prime perd un cran. **Trajet adverse :** détour vers le bas.
**Parade :** le collar. **Invalidation :** regime_gamma qui quitte LONG.

## 4. Exclusions qui méritent un regard

| Ticker | Motif | Lecture |
|---|---|---|
| META | Cas 6 | Exclusion propre par la matrice, aucun ancrage exploitable. |

## 5. Contrôle de volatilité implicite

Mouvement journalier reconstruit = |spot - strike| / Dist EM.

| Ticker | Mouvement journalier | En % du spot | Volatilité annualisée | Lecture |
|---|---|---|---|---|
| AMD | 24,27 | 4,94 % | ~78 % | Anormalement élevé. |

*La vérification du calendrier n'est pas faite par ce module.*

## 6. Garde-fous

| Thème | Consigne |
|---|---|
| Avant d'entrer | Relever la volatilité implicite réelle. |
| Pendant la position | Relancer le pipeline tous les 2-3 jours. |
| Corrélation entre positions | Une seule position, pas de corrélation. |
| Dimensionnement | Dimensionner petit. |

*Lecture de structure de marché, pas un conseil d'investissement.*
"""

# Columns and vocabulary of the legacy schema that must no longer appear.
LEGACY_TOKENS = [
    "macro_aggregated", "camp_dominant", "conviction_agregee", "verdict_agrege",
    "ratio_ad_agrege", "pct_dominant", "val_attaque", "val_defense",
    "duration_bucket", "macro_composite",
]


def run_tests():
    """
    Point d'entree de la suite.

    Possede le dossier de travail temporaire et garantit son nettoyage :
    l'ancienne version utilisait mkdtemp sans jamais le supprimer, laissant
    un dossier (et un PDF genere) dans %TEMP% a chaque execution.
    """
    with tempfile.TemporaryDirectory(prefix="genreport_tests_") as tmpdir:
        return _run_suite(tmpdir)


def _run_suite(tmpdir):
    r = Results("Tests unitaires generate_report")
    check = r.check


    # -- T1 : parseur multi-blocs -----------------------------------------
    print("\n--- T1 : parseur multi-blocs ---")
    path = os.path.join(tmpdir, "macro.csv")
    with open(path, "w", encoding="utf-8") as f:
        f.write(_SAMPLE_CSV)
    header, blocks = parse_multiblock_csv(path)
    check("5 blocs extraits", sorted(blocks) == ["A", "B", "C", "D", "E"], sorted(blocks))
    check("en-tete de lecture recupere",
          header.startswith("# MACRO SENTIMENT SUMMARY") and "gex_ratio" in header)
    check("bloc A : 2 lignes", len(blocks["A"]) == 2, len(blocks["A"]))
    check("bloc A : colonnes completes",
          list(blocks["A"].columns)[:4] == ["ticker", "bucket", "dte_min", "dte_max"])
    check("numerique converti", float(blocks["A"].iloc[0]["gex_ratio"]) == -0.74,
          blocks["A"].iloc[0]["gex_ratio"])
    check("colonne 100 % NA laissee telle quelle",
          str(blocks["A"].iloc[0]["skew"]) in ("NA", "nan", "None"),
          blocks["A"].iloc[0]["skew"])
    check("texte non converti", blocks["B"].iloc[0]["oi_top3_strikes"] == "550P:302k|470P:153k",
          blocks["B"].iloc[0]["oi_top3_strikes"])
    check("guillemets retires du bloc D",
          blocks["D"].iloc[0]["plus_gros_flux"] == "PUT 625 77DTE 38.5M VENTE",
          blocks["D"].iloc[0]["plus_gros_flux"])
    check("separateur dans un champ texte non eclate",
          "|" in blocks["B"].iloc[0]["oi_top3_strikes"])

    # -- T2 : bloc manquant -----------------------------------------------
    print("\n--- T2 : bloc manquant ---")
    degraded = _SAMPLE_CSV.replace(
        "[BLOC_B_STRUCTURE]\nticker;bucket;oi_top3_strikes;oi_concentration;vol_oi_ratio\n"
        "SPY;short;550P:302k|470P:153k;0.28;8.15\n",
        "[BLOC_B_STRUCTURE]\n# table absente : highest open interest by contract\n",
    )
    path2 = os.path.join(tmpdir, "macro_degrade.csv")
    with open(path2, "w", encoding="utf-8") as f:
        f.write(degraded)
    try:
        header2, blocks2 = parse_multiblock_csv(path2)
        check("dict partiel, pas d'exception", sorted(blocks2) == ["A", "C", "D", "E"],
              sorted(blocks2))
        check("les autres blocs restent complets", len(blocks2["A"]) == 2)
        rendered = format_macro_for_prompt(header2, blocks2)
        check("bloc absent signale au LLM", "[BLOC B]" in rendered and "BLOC ABSENT" in rendered)
        check("consigne de ne rien inferer", "ne rien en inferer" in rendered)
        check("en-tete de lecture injecte verbatim",
              "# MACRO SENTIMENT SUMMARY" in rendered and "CLE DE LECTURE" in rendered)

        # Allegement Groq : seul le bloc E est coupe, et il annonce sa coupe.
        big_e = pd.DataFrame({"ticker": [f"T{i}" for i in range(15)],
                              "valeur": list(range(15))})
        full = dict(blocks2, E=big_e)
        trimmed, labels = compact_blocks_for_groq(full)
        check("bloc E coupe a GROQ_BLOC_E_ROWS",
              len(trimmed["E"]) == GROQ_BLOC_E_ROWS, len(trimmed["E"]))
        check("blocs de decision A-D intacts",
              all(trimmed[k].equals(full[k]) for k in ("A", "C", "D") if k in full))
        check("source non mutee", len(full["E"]) == 15, len(full["E"]))
        check("coupe annoncee au LLM",
              "tronquee" in format_macro_for_prompt(header2, trimmed, labels))
        small = dict(blocks2, E=big_e.head(3))
        check("bloc E deja court laisse tel quel",
              compact_blocks_for_groq(small)[0]["E"].equals(small["E"]))
    except Exception as exc:
        check("T2 sans exception", False, exc)
        traceback.print_exc()

    # Fichier entierement vide / illisible
    path3 = os.path.join(tmpdir, "vide.csv")
    with open(path3, "w", encoding="utf-8") as f:
        f.write("# rien\n")
    header3, blocks3 = parse_multiblock_csv(path3)
    check("fichier sans bloc -> dict vide", blocks3 == {}, blocks3)

    # -- T3 : system prompts purges du schema legacy -----------------------
    # Les deux variantes (defaut / Groq) portent la meme logique de decision :
    # elles sont tenues au meme contrat.
    print("\n--- T3 : system prompts ---")
    for label, prompt in [("defaut", SYSTEM_PROMPT_DEFAULT), ("groq", SYSTEM_PROMPT_GROQ)]:
        folded_prompt = prompt.lower()
        for token in LEGACY_TOKENS:
            check(f"[{label}] absent du prompt : {token}", token not in folded_prompt)
        check(f"[{label}] ATTAQUE/DEFENSE absent du volet ETF",
              "attaque" not in folded_prompt and "defense" not in folded_prompt)
        for needed in ["gex_ratio", "net_flow", "put_call_value", "n_signaux_dispo",
                       "taux_exploitable", "term_slope", "iv_rank", "vol_oi_ratio"]:
            check(f"[{label}] present dans le prompt : {needed}", needed in folded_prompt)
        check(f"[{label}] consigne NA presente", "limite de données" in prompt)
        check(f"[{label}] matrice 8 cas conservee",
              all(f"| {n} |" in prompt for n in range(1, 9)))
        check(f"[{label}] max pain toujours exclu", "Max Pain" in prompt)
        check(f"[{label}] regle de divergence presente", "QQQ pour la tech Nasdaq" in prompt)
        # Le contrat de sortie doit etre identique quel que soit le fournisseur :
        # validate_sections() et le rendu PDF ne connaissent qu'une seule structure.
        for titre, _ in REQUIRED_SECTIONS:
            check(f"[{label}] section imposee : {titre}", f"## {titre}" in prompt)

    check("variante groq plus courte que la variante par defaut",
          len(SYSTEM_PROMPT_GROQ) < len(SYSTEM_PROMPT_DEFAULT),
          f"groq={len(SYSTEM_PROMPT_GROQ)} defaut={len(SYSTEM_PROMPT_DEFAULT)}")

    # -- T4 : validation des sections --------------------------------------
    print("\n--- T4 : contrat des 6 sections ---")
    check("rapport complet accepte", validate_sections(_COMPLETE_REPORT) == [],
          validate_sections(_COMPLETE_REPORT))
    truncated = _COMPLETE_REPORT.split("## 6. Garde-fous")[0]
    missing = validate_sections(truncated)
    check("section manquante detectee", missing == ["6. Garde-fous"], missing)
    without_three = re.sub(r"## 3\. Positions retenues.*?(?=## 4\.)", "",
                           _COMPLETE_REPORT, flags=re.DOTALL)
    check("section centrale manquante detectee",
          validate_sections(without_three) == ["3. Positions retenues"],
          validate_sections(without_three))
    check("rapport vide -> 6 sections manquantes", len(validate_sections("")) == 6)
    check("titres sans accents acceptes",
          validate_sections(_COMPLETE_REPORT.replace("décision", "decision")
                            .replace("méritent", "meritent")) == [])
    # Typographie du modele : un tiret insecable (U+2011) dans "Garde-fous" a
    # deja fait rejeter un rapport complet comme tronque. Idem tiret cadratin
    # et espace insecable.
    check("tiret insecable (U+2011) tolere dans un titre",
          validate_sections(_COMPLETE_REPORT.replace("Garde-fous", "Garde‑fous")) == [],
          validate_sections(_COMPLETE_REPORT.replace("Garde-fous", "Garde‑fous")))
    check("tiret cadratin tolere dans un titre",
          validate_sections(_COMPLETE_REPORT.replace("Garde-fous", "Garde–fous")) == [])
    check("espace insecable toleree dans un titre",
          validate_sections(_COMPLETE_REPORT.replace("Positions retenues",
                                                     "Positions retenues")) == [])
    check("pliage typographique de strip_accents",
          strip_accents("Garde‑fous") == "garde-fous",
          strip_accents("Garde‑fous"))
    check("comptage des positions retenues", _count_retained(_COMPLETE_REPORT) == 1,
          _count_retained(_COMPLETE_REPORT))

    # -- T5 : decoupage et rendu -------------------------------------------
    print("\n--- T5 : decoupage du Markdown ---")
    sections = split_sections(_COMPLETE_REPORT)
    check("6 sections decoupees", len(sections) == 6, len(sections))
    chunks5 = group_blocks(dict(sections)["5. Contrôle de volatilité implicite"])
    kinds = [k for k, _ in chunks5]
    check("prose avant tableau puis note apres",
          kinds == ["prose", "table", "prose"], kinds)
    chunks3 = group_blocks(dict(sections)["3. Positions retenues"])
    check("sous-titre de position reconnu",
          any(k == "heading" and c.startswith("AMD") for k, c in chunks3))
    check("### non confondu avec une section",
          "AMD" not in [t for t, _ in sections])
    check("gras converti", "<b>" in md_inline("**Modulation :**"))
    check("italique converti", "<i>" in md_inline("*note*"))
    check("saut de ligne conserve", "<br/>" in md_inline("COURT<br/>0-5 jours"))
    check("balise etrangere echappee", "&lt;script&gt;" in md_inline("<script>"))

    # -- T6 : rendu PDF -----------------------------------------------------
    print("\n--- T6 : rendu PDF ---")
    pdf_path = os.path.join(tmpdir, "decision_test.pdf")
    try:
        ok = render_pdf(_COMPLETE_REPORT, pdf_path, date_str="01/08/2026")
        if ok:
            check("PDF genere", os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 3000,
                  os.path.getsize(pdf_path) if os.path.exists(pdf_path) else "absent")
        else:
            check("PDF ignore proprement (reportlab absent)", True)
    except Exception as exc:
        check("T6 sans exception", False, exc)
        traceback.print_exc()

    # -- T7 : chaine complete sur les donnees du jour ------------------------
    print("\n--- T7 : chaine complete sur les donnees du jour ---")
    # Chemins absolus via paths.py : ce test tournait auparavant sur des noms
    # relatifs au repertoire courant et se sautait silencieusement des que le
    # CWD changeait — sans faire baisser le nombre de tests reussis.
    real_macro = paths.MACRO_SUMMARY_CSV
    real_short = paths.SHORTLIST_CSV
    if os.path.exists(real_macro) and os.path.exists(real_short):
        try:
            header7, blocks7 = parse_multiblock_csv(real_macro)
            check("blocs du jour parses", sorted(blocks7) == ["A", "B", "C", "D", "E"],
                  sorted(blocks7))
            check("bloc A du jour : 6 lignes", len(blocks7["A"]) == 6, len(blocks7["A"]))
            check("n_signaux_dispo present", "n_signaux_dispo" in blocks7["A"].columns)
            shortlist = pd.read_csv(real_short, sep=";", decimal=",")
            prompt = build_user_prompt(shortlist.to_markdown(index=False),
                                       format_macro_for_prompt(header7, blocks7),
                                       "01/08/2026")
            check("prompt utilisateur construit", "BLOC A" in prompt and "SHORTLIST" in prompt)
            check("prompt sans reference legacy",
                  not any(t in prompt.lower() for t in
                          ["camp_dominant", "conviction_agregee", "verdict_agrege"]))
            print(f"  [info] prompt = {len(prompt):,} caracteres "
                  f"(~{len(prompt) // 4:,} tokens)")
        except Exception as exc:
            check("T7 sans exception", False, exc)
            traceback.print_exc()
    else:
        print("  [info] donnees du jour absentes, test ignore "
              "(lancer macro_sentiment_summary.py et wall_analysis.py)")

    # -- T8 : _format_exc — diagnostic sur erreur reseau ---------------------
    print("\n--- T8 : _format_exc ---")
    try:
        try:
            raise ConnectionError("getaddrinfo failed")
        except ConnectionError as inner:
            raise RuntimeError("Connection error.") from inner
    except RuntimeError as chained:
        formatted = _format_exc(chained)
        check("cause chainee exposee", "getaddrinfo failed" in formatted, formatted)
        check("message d'origine conserve", "Connection error." in formatted, formatted)

    try:
        raise RuntimeError("erreur simple, sans cause")
    except RuntimeError as plain:
        formatted = _format_exc(plain)
        check("pas de cause -> message inchange", formatted == "erreur simple, sans cause",
              formatted)

    return r.summary()

if __name__ == "__main__":
    sys.exit(0 if run_tests() else 1)
