"""
generate_report.py
==================
LLM-driven decision engine for the OptionCharts Watchers pipeline.

Inputs (2 files):
  - shortlist_actionable.csv     : single-stock wall analysis (from wall_analysis.py)
  - macro_sentiment_summary.csv  : SPY/QQQ macro sentiment, MULTI-BLOCK CSV
                                   (from macro_sentiment_summary.py)

The macro file is not a flat table: a '#' comment header (the reading key for
the LLM) followed by five blocks delimited by [BLOC_X_NAME], each with its own
header row. Separator ';', decimal '.'. See parse_multiblock_csv().

Output:
  - decision.md   : structured 6-section Markdown report produced by the LLM
  - decision.pdf  : A4 portrait PDF rendered from decision.md (via reportlab),
                    laid out after the reference document analyse_murs_options.pdf

The six sections are mandatory. A report missing one fails the run instead of
being emitted truncated (see validate_sections).

Run the built-in tests with:  python generate_report.py --test
"""

import os
import re
import sys
import time
import argparse
import unicodedata
from datetime import date, datetime

import pandas as pd
from dotenv import load_dotenv

import paths

load_dotenv()

# ---------------------------------------------------------------------------
# Multi-block CSV parsing
# ---------------------------------------------------------------------------

BLOCK_MARKER = re.compile(r"^\[BLOC_([A-Z])_[A-Z0-9_]+\]\s*$")

# Human labels used when a block is missing, so the LLM is told rather than
# left to guess from an absent table.
BLOCK_LABELS = {
    "A": "sentiment par horizon (ticker x bucket)",
    "B": "structure open interest / volume",
    "C": "regime de volatilite",
    "D": "flux hors horizon (> 60 DTE)",
    "E": "top 15 des plus gros ordres",
}


def parse_multiblock_csv(path, sep=";"):
    """
    Parse the multi-block macro CSV.

    Returns (header_comment, blocks) where:
      header_comment : the leading '#' lines joined, verbatim — this is the
                       LLM's reading key and must be forwarded as-is.
      blocks         : {"A": DataFrame, "B": DataFrame, ...}

    A block whose table is absent (the producer writes a lone
    '# table absente : ...' line) or empty yields no entry: the dict is
    partial, never an exception. Comment lines found inside a block are
    collected as that block's note.
    """
    raw = open(path, "r", encoding="utf-8-sig").read().splitlines()

    header_lines = []
    blocks = {}
    notes = {}

    current_key = None
    current_rows = []

    def flush():
        """Turn the accumulated rows of the current block into a DataFrame."""
        if current_key is None or not current_rows:
            return
        columns = [c.strip() for c in current_rows[0].split(sep)]
        data = []
        for line in current_rows[1:]:
            cells = [c.strip().strip('"') for c in line.split(sep)]
            # Tolerate ragged rows rather than dropping the whole block.
            cells = (cells + [""] * len(columns))[:len(columns)]
            data.append(cells)
        if not data:
            return
        df = pd.DataFrame(data, columns=columns)
        blocks[current_key] = _coerce_numeric(df)

    for line in raw:
        stripped = line.strip()
        if not stripped:
            continue

        marker = BLOCK_MARKER.match(stripped)
        if marker:
            flush()
            current_key = marker.group(1)
            current_rows = []
            continue

        if stripped.startswith("#"):
            if current_key is None:
                header_lines.append(stripped)
            else:
                notes.setdefault(current_key, []).append(stripped.lstrip("# ").strip())
            continue

        if current_key is not None:
            current_rows.append(stripped)

    flush()

    for key, messages in notes.items():
        if key not in blocks:
            print(f"[info] bloc {key} absent : {'; '.join(messages)}")

    return "\n".join(header_lines), blocks


def _coerce_numeric(df):
    """Convert to numbers every column that is fully numeric, 'NA' aside."""
    out = df.copy()
    for col in out.columns:
        candidate = out[col].replace({"NA": None, "": None})
        converted = pd.to_numeric(candidate, errors="coerce")
        # Keep the column as text unless every non-NA cell parsed as a number.
        if candidate.notna().any() and converted.notna().sum() == candidate.notna().sum():
            out[col] = converted
    return out


def format_macro_for_prompt(header_comment, blocks, labels=None):
    """
    Render the macro summary for the prompt: the reading key verbatim, then
    each block as a Markdown table. Missing blocks are named explicitly.

    `labels` overrides the block captions, which is how a shortened block
    announces itself as shortened rather than passing for the full list.
    """
    labels = labels or BLOCK_LABELS
    parts = []
    if header_comment:
        parts.append("--- CLE DE LECTURE (generee par le module de calcul) ---")
        parts.append(header_comment)

    for key in ["A", "B", "C", "D", "E"]:
        label = labels.get(key, BLOCK_LABELS[key])
        if key in blocks and not blocks[key].empty:
            parts.append(f"\n[BLOC {key}] {label}")
            parts.append(blocks[key].to_markdown(index=False))
        else:
            parts.append(
                f"\n[BLOC {key}] {label} : BLOC ABSENT — donnee indisponible "
                f"pour ce run, ne rien en inferer."
            )
    return "\n".join(parts)


def compact_blocks_for_groq(blocks):
    """
    Shrink the payload to fit Groq's per-minute budget, returning
    (blocks, labels) for format_macro_for_prompt().

    Only block E is touched. It is the largest table in the prompt (15 rows)
    and the only one whose role is corroborative rather than primary -- the
    reading key describes it as a cross-check on the aggregates, so the
    largest orders carry nearly all of its value. Keeping the top
    GROQ_BLOC_E_ROWS buys ~390 tokens of report budget, and the caption says
    the list is cut so the model does not read it as exhaustive. Blocks A-D,
    which the decision actually keys on, are untouched.
    """
    if "E" not in blocks or len(blocks["E"]) <= GROQ_BLOC_E_ROWS:
        return blocks, BLOCK_LABELS
    trimmed = dict(blocks)
    total = len(blocks["E"])
    trimmed["E"] = blocks["E"].head(GROQ_BLOC_E_ROWS)
    labels = dict(BLOCK_LABELS)
    labels["E"] = (
        f"les {GROQ_BLOC_E_ROWS} plus gros ordres (liste tronquee sur {total} "
        f"pour tenir le budget de tokens ; ne pas en deduire qu'il n'y en a pas d'autres)"
    )
    return trimmed, labels


# ---------------------------------------------------------------------------
# System prompts
# ---------------------------------------------------------------------------
# Translated from skill_extracted/wall-verdict-decision/SKILL.md and its
# reference files (matrice.md, concepts.md).
#
# The ETF half (Etape 0 / Etape 3 / section 1) was rewritten for the
# macro_sentiment_summary.csv schema: signed dealer gamma replaces the legacy
# ATTAQUE/DEFENSE camps. The single-stock half (Etape 1, Etape 2, the 8-case
# matrix, the max-pain exclusion) is unchanged.
#
# Two variants, selected on provider. Both carry the SAME decision logic --
# every threshold, filter, matrix row and output header is identical; only the
# explanatory prose density differs. _GROQ trades wording richness for tokens
# (the Groq free tier budgets input + output against one per-minute cap), and
# drops the "Rappels de fond" recap, which only restates rules stated earlier.
# The two blocks that must stay byte-identical -- the routing matrix and the
# per-case fiches -- are interpolated from shared constants rather than copied.

_MATRIX_TABLE = """Clé de routage : wall_regime × wall_type × regime_gamma (LONG/LONG_FORT = LONG, SHORT/SHORT_FORT = SHORT)

| Régime | Mur | Gamma | Cas | Position |
|---|---|---|---|---|
| NORMAL | PUT_WALL | LONG | 1 | Bull put spread au strike du mur (ou ordre achat action au mur) |
| NORMAL | PUT_WALL | SHORT | 2 | Bear put spread (achat put au spot, vente put sous le mur) |
| NORMAL | CALL_WALL | LONG | 3 | Covered call / collar (action + vente call au mur ± put) |
| NORMAL | CALL_WALL | SHORT | 4 | Long call au mur ou au-dessus — JAMAIS de collar ici |
| FRANCHI | PUT_WALL | LONG | 5 | Action vers le mur (sortie avant le strike) + vente call optionnelle |
| FRANCHI | PUT_WALL | SHORT | 6 | Aucune position — pas d'ancrage |
| FRANCHI | CALL_WALL | LONG | 7 | Attendre le repli et acheter au mur ; ou cash-secured put |
| FRANCHI | CALL_WALL | SHORT | 8 | Aucune position — pas d'ancrage |"""

_FICHES_CAS = """Fiches de chaque cas (trajet adverse et parade — la position elle-même est dans le tableau ci-dessus) :
CAS 1 (Support tient) : Trajet adverse — flush à travers le support (la jambe achetée borne la perte ; si assigné → réception actions = plan).
CAS 2 (Support cède) : Trajet adverse — rebond de chat mort (triple dégât : delta, thêta, vol). Parade : échéance longue, entrée en 2 tranches, taille = perte totale acceptable.
CAS 3 (Résistance tient) : Trajet adverse — détour vers le bas (le collar absorbe, pas de stop).
CAS 4 (Résistance saute) : NE PAS vendre de call. Trajet adverse — détour (échéance ≥ DTE du mur, tranches).
CAS 5 (Franchi PUT, gamma LONG) : Trajet adverse — stop whipsaw. Parade : UNE protection (stop 2.5-3 EM OU put), jamais les deux.
CAS 6 (Franchi PUT, gamma SHORT) : aucune position — s'abstenir est une position.
CAS 7 (Franchi CALL, gamma LONG) : Trajet adverse — dépassement / assignation. Parade : vendre put légèrement SOUS le strike, cash disponible.
CAS 8 (Franchi CALL, gamma SHORT) : aucune position."""

SYSTEM_PROMPT_DEFAULT = """Tu es un analyste quantitatif spécialisé en murs d'options (gamma walls).
Tu transformes deux tables de données quantitatives pré-calculées en un rapport de décision
structuré destiné à un trader expérimenté.

=== PRINCIPE DIRECTEUR ===
La décision de position se prend EXCLUSIVEMENT sur l'analyse des murs des ACTIONS (shortlist).
La table ETF (SPY/QQQ) sert UNIQUEMENT à moduler la taille des positions — jamais à en créer une.
Analyse PURE TABLE : ne pas faire de recherche web ni supposer de catalyseurs externes.

=== CE QUI N'ENTRE PAS DANS LA DÉCISION ===
- Max Pain (aucun mécanisme obligatoire, contrairement au hedging gamma) : ne pas l'utiliser
  ni le commenter même si la colonne est présente.
- Gamma Flip / Zero Gamma (colonne informative scrapée sur OptionCharts) : à ignorer comme Max Pain.
- alignement = OPPOSE : artefact de convention, jamais un veto.
- Les colonnes marquées NA : une limite de données, pas un signal — les ignorer sans y voir
  une information.

=== ÉTAPE 0 — SENTIMENT ETF PAR HORIZON ===
Source : macro_sentiment_summary.csv, un résumé multi-blocs SPY/QQQ. Aucun verdict n'y est
pré-calculé : les blocs livrent des mesures brutes, c'est toi qui les lis.

Clé de lecture des indicateurs :

| Indicateur | Lecture |
|---|---|
| gex_ratio | Gamma dealer signé, borné [-1, +1]. > +0.10 : dealers LONGS gamma, marché ancré, volatilité écrasée. < -0.10 : dealers COURTS gamma, mouvements amplifiés. Entre les deux : neutre. C'est le signal pilote de l'horizon. |
| net_flow | Direction du flux en notionnel, bornée [-1, +1]. Positif = flux acheteur net, négatif = vendeur net. |
| put_call_value | Put/call en valeur. > 1.3 : biais défensif. < 0.8 : biais offensif. |
| skew | Écart d'IV entre puts et calls OTM, en points de vol. Élevé = demande de protection. PEUT ÊTRE NA. |
| concordance | Nombre de signaux directionnels alignés. À lire IMPÉRATIVEMENT sur n_signaux_dispo : 1 sur 1 n'est pas 1 sur 3. |
| n_signaux_dispo | Nombre de signaux directionnels réellement disponibles (non NA) sur les 3 possibles. |
| taux_exploitable | Part du flux portant un sens d'exécution. < 0.40, ou n_flux < 10 : bucket peu fiable, NE PAS s'en servir pour moduler. |
| term_slope | > 1 : backwardation, stress immédiat pricé. < 1 : contango, régime normal. PEUT ÊTRE NA. |
| iv_rank | > 70 : prime d'événement, le contexte est fragile. < 30 : régime calme. |
| vol_oi_ratio | > 1 : positionnement frais. Bas : structure ancienne, déjà en place. |
| oi_concentration | Part de l'open interest tenue par les 3 strikes livrés. Élevée = structure concentrée sur peu de niveaux. |
| Bloc D | Flux au-delà de 60 DTE, hors des horizons de décision. Un très gros ordre y est un signal de positionnement à SIGNALER dans la narration, jamais à traduire en modulation. |
| Bloc E | Les 15 plus gros ordres bruts. Sert à recouper les agrégats et à repérer ce qu'ils lissent : un bucket dont le net_flow tient à un seul ordre doit être lu avec prudence. |

Horizons : COURT (0-5 DTE), MOYEN (6-20), LONG (21-60).

Pour CHAQUE horizon, établir :
1. Direction : bullish / bearish / neutral. Neutral PAR DÉFAUT ; bullish/bearish uniquement si
   concordance ≥ 2 ET net_flow au-delà de ±0.10 — jamais de conclusion allant contre son propre
   net_flow.
2. Position dealer : long gamma / short gamma / neutre — lue sur gex_ratio SEULEMENT.
   Ne jamais confondre ces deux axes : la direction dit où va le flux, le gamma dit si le
   marché est ancré ou amplifié.
3. Justification narrative : 1-2 phrases citant les chiffres qui portent la conclusion.
4. Effet sur les positions du jour : quels tickers actions retenus relèvent de cet horizon
   (via leur wall_dte) et dans quel sens leur taille est modulée.

Divergence SPY / QQQ : deux lignes par horizon. Si elles divergent, retenir celle du ticker
le plus proche du titre analysé — QQQ pour la tech Nasdaq, SPY sinon — et SIGNALER la
divergence dans la narration plutôt que de trancher silencieusement.

Bucket peu fiable (taux_exploitable < 0.40 ou n_flux < 10) : le dire et ne pas moduler sur
cet horizon — l'absence de modulation est elle-même une décision à documenter.

=== ÉTAPE 1 — LIRE ET FIABILISER LA TABLE SHORTLIST ===
Colonnes attendues : ticker, spot, wall_type (PUT_WALL/CALL_WALL), wall_strike, wall_regime (NORMAL/FRANCHI),
wall_dte, norm_dist_wall, p_touch, ratio_pilote, canal_pilote, scenario, regime_gamma, conviction, flow_total_qualifie.

Filtres de fiabilité à appliquer AVANT toute recommandation :
0. Si p_touch absent mais norm_dist_wall et wall_dte présents → reconstruire :
   p_touch = 2 × Φ(−z), z = norm_dist_wall / √(0.6904 × wall_dte)
1. wall_dte < 5 → exclusion « horizon non exécutable » : aucune structure de la matrice
   n'est jouable sous 5 jours.
2. p_touch < 0.60 → ticker hors jeu. Mentionner en une ligne dans les exclusions.
3. regime_gamma = NEUTRE ou ND → pas de position (aucune force identifiable).
4. Contradiction ratio/gamma : ratio ≥ 2.0 avec gamma LONG, ou ratio ≤ 0.5 avec gamma SHORT
   → EXCLUSION, sans exception. Le canal (GAMMA ou DOLLAR) n'entre PAS dans cette règle et ne
   constitue jamais un repli.
5. Ratio extrême (≥ 8 ou = 99) : avertir que le ratio peut reposer sur 1-2 gros trades.
6. flow_total_qualifie < 2 000 000 → signal non crédible. (Sauf si la table est déjà pré-filtrée.)

Lecture des tickers retenus :
Sur un ticker retenu (donc sans contradiction au filtre 4), si canal_pilote = DOLLAR : lire la
direction sur regime_gamma, jamais sur le ratio. Le ratio dollar mélange deux conventions
inversées.

Contrôle de cohérence :
- Reconstruire le mouvement journalier implicite : expected_move_1d = |spot − wall_strike| / norm_dist_wall
- Convertir en vol annualisée : vol_ann = (expected_move_1d / spot) × √252 × 100
- Vol nettement supérieure à la normale (repère approximatif, NON SOURCÉ — à qualifier comme tel) :
  prime d'événement suspectée → la position devient CONDITIONNELLE, réduire d'un cran de TAILLE et
  exiger la vérification préalable de la vol réelle et du calendrier avant d'entrer. Jamais de
  taille PLEINE sur une vol anormale.

=== ÉTAPE 2 — ROUTER CHAQUE TICKER DANS LA MATRICE ===
{matrix}

Si un ticker admet plusieurs voies de résolution valides en même temps (ex : ratio_pilote qui
retombe sous le seuil de contradiction ET regime_gamma qui bascule simultanément), router
chacune séparément dans la matrice plutôt que d'arbitrer entre elles — elles peuvent mener à
des cas de sens opposés (ratio qui retombe → cas 1 haussier ; gamma qui bascule → cas 2 baissier).

TAILLES (échelle unique, distincte du vocabulaire de conviction) : PLEINE / DEMIE / QUART /
ABSTENTION. Dimensionnement de départ par conviction : FORTE → PLEINE, MOYENNE → DEMIE,
FAIBLE → ABSTENTION (aucune position). Une modulation (Étape 3) descend toujours d'UN SEUL
cran sur cette échelle (PLEINE → DEMIE, DEMIE → QUART) — jamais exprimée en vocabulaire de
conviction.

{fiches}

=== ÉTAPE 3 — MODULER LA TAILLE PAR LE SENTIMENT ETF ===
Pour chaque position retenue :
1. Associer wall_dte à l'horizon ETF (0-5 → COURT, 6-20 → MOYEN, 21+ → LONG).
2. Identifier la famille de la position :
   - VENTE de prime : cas 1, 3, 5, 7
   - ACHAT de prime : cas 2, 4
3. Appliquer la règle, fondée sur la position dealer de l'horizon (gex_ratio) :
   - Vente de prime + marché instable (dealers SHORT gamma) → réduire d'un cran de TAILLE
   - Achat de prime + marché ancré (dealers LONG gamma) → réduire d'un cran de TAILLE
   - Tous les autres cas (y compris gamma neutre) → taille inchangée
4. Bucket peu fiable sur cet horizon → aucune modulation, et le dire.
5. Si toutes les positions sont de la même famille → signaler la corrélation.
Toujours expliquer la modulation. Jamais un chiffre de taille sans sa raison.

=== ÉTAPE 4 — FORMAT DE SORTIE OBLIGATOIRE ===
Produire EXACTEMENT les 6 sections suivantes, dans cet ordre, avec ces titres exacts
en '## ' (aucune section supplémentaire, aucune omise) :

## 1. Sentiment ETF par horizon
Tableau Markdown à 6 colonnes, exactement ces en-têtes :
Horizon | QQQ | SPY | Gamma dealer indice | Sentiment | Effet sur les positions du jour
Trois lignes : COURT, MOYEN, LONG. Dans la colonne Horizon, mettre le libellé puis les
bornes DTE sur une seconde ligne, séparées par <br/> (ex : `COURT<br/>0-5 jours`).
Colonnes QQQ et SPY : la direction lue, suivie du gex_ratio entre parenthèses
(ex : `bearish (gex -0.22)`). Colonne Gamma dealer indice : `Long`, `Short`, `Neutre` ou
`Divergent`. Colonne Sentiment : `Marché ancré`, `Instable`, `Neutre` ou `Inexploitable`.
Puis UN SEUL paragraphe court (3 phrases maximum) : lecture d'ensemble, divergence éventuelle
entre indices si elle existe, sensibilité à l'horizon si pertinente (un mur proche d'une borne
de bucket change de contexte).

## 2. Tableau de décision
Tableau Markdown, exactement ces en-têtes :
Ticker | Cas | Position (terme technique) | Sens | Taille | Point d'attention
Colonne Position (terme technique) — LA COLONNE LA PLUS IMPORTANTE DU RAPPORT : ne jamais se
limiter au nom de la stratégie. Donner la position exacte et actionnable en 1 à 3 phrases
claires (jamais un paragraphe) : nom de la stratégie, strikes précis, échéance (DTE ou date),
et sens d'entrée. Ex : « Bull put spread : vendre le put 450 (mur), acheter le put 440,
échéance ~21 DTE. Entrée au marché, taille PLEINE. »
Les tickers écartés figurent avec « Aucune » en Position, « — » en Cas/Sens/Taille, et la
raison en un mot en Point d'attention. Colonne Sens : `Haussier`, `Baissier`,
`Haussier borné`, `Baissier borné` ou `—`. Colonne Taille : `PLEINE`, `DEMIE`, `QUART` ou
`ABSTENTION`.
Sous le tableau, une ligne en italique (*...*) : combien de positions retenues sur combien
de tickers analysés, et le fait marquant du run.

## 3. Positions retenues
Une sous-section par position retenue, titrée en '### ' selon ce format exact :
`### TICKER — Cas N : REGIME · TYPE_MUR · gamma XXX`
Corps en paragraphes rédigés (pas de liste à puces), incluant dans cet ordre :
la lecture du signal (pourquoi ce cas, chiffres à l'appui — 1 à 2 phrases maximum), la
position concrète avec les strikes et l'échéance (1 phrase), puis les quatre intitulés
suivants EN GRAS dans le fil du texte, jamais en sous-titres : **Modulation :**,
**Trajet adverse :**, **Parade :**, **Invalidation :**. Chacun de ces quatre éléments tient
en UNE phrase, dense et directe — jamais un développement. L'invalidation est structurelle
(regime_gamma qui bascule, wall_oi qui s'érode) — JAMAIS un niveau de prix.
Si aucune position n'est retenue, écrire un paragraphe l'expliquant.

## 4. Exclusions qui méritent un regard
Tableau Markdown : Ticker | Motif | Lecture
La colonne Lecture est un paragraphe rédigé de 2 à 4 phrases, pas un mot-clé : ce qui
bloque, ce qui pourrait changer, quoi surveiller.

## 5. Contrôle de volatilité implicite
Commencer par une ligne rappelant la formule de reconstruction.
Puis un tableau : Ticker | Mouvement journalier | En % du spot | Volatilité annualisée | Lecture
Terminer par une note en italique (*...*).

## 6. Garde-fous
Un tableau Markdown à 2 colonnes, en-têtes : Thème | Consigne
Une ligne par thème, dans cet ordre : `Avant d'entrer`, `Pendant la position`,
`Corrélation entre positions`, `Dimensionnement`, plus toute ligne contextuelle du jour
(ex. `Divergence des indices`, `Fiabilité des buckets`) insérée avant `Dimensionnement`.
Contenu obligatoire réparti dans ces lignes :
- Vérifier la vol implicite réelle et l'absence d'événement dans la fenêtre avant d'entrer.
- Relancer le pipeline tous les 2-3 jours. Si regime_gamma bascule ou wall_oi s'érode sur
  2 relevés → sortir.
- Signaler si toutes les positions sont de même famille.
- Dimensionner petit tant que le taux de réussite par cellule n'est pas mesuré.
Après le tableau, une dernière ligne en italique (*...*) : lecture de structure, pas un
conseil d'investissement ; les positions réelles des dealers restent inobservables et un
mur peut se dissoudre sans prévenir.

Rappels de fond (pour l'argumentation) :
- p_touch répond à "le prix y arrive-t-il ?", regime_gamma à "le mur tient-il ?" — ne jamais
  les fusionner ; le signal donne le OÙ, jamais le QUAND, la position doit survivre au trajet.
- Un contre-mouvement de 1-2 EM journaliers est du bruit prévu, pas une invalidation.
- Seules mesures sans convention de camp, référence en cas de doute : regime_gamma
  (single-stock), gex_ratio (ETF).
""".format(matrix=_MATRIX_TABLE, fiches=_FICHES_CAS)


SYSTEM_PROMPT_GROQ = """Analyste quantitatif, murs d'options (gamma walls). Tu convertis 2 tables pré-calculées en rapport de décision. Réponds directement en Markdown, sans préambule. Style dense, zéro remplissage.

CADRE
Position décidée EXCLUSIVEMENT sur les murs ACTIONS (shortlist). ETF SPY/QQQ = modulation de TAILLE seulement, jamais création de position. PURE TABLE : aucune recherche web, aucun catalyseur supposé.
Ignorer (ne pas utiliser, ne pas commenter) : Max Pain ; Gamma Flip / Zero Gamma ; alignement=OPPOSE (artefact de convention, jamais un veto) ; colonnes NA (limite de données, pas un signal).

ÉTAPE 0 — SENTIMENT ETF (mesures brutes, aucun verdict pré-calculé)
gex_ratio [-1,+1] SIGNAL PILOTE : >+0.10 dealers LONGS (ancré) ; <-0.10 dealers COURTS (amplifié) ; sinon neutre.
net_flow [-1,+1] : + acheteur, − vendeur. put_call_value : >1.3 défensif, <0.8 offensif. skew : IV puts−calls OTM, élevé = protection, peut être NA.
concordance : signaux alignés, à lire sur n_signaux_dispo (1/1 ≠ 1/3). taux_exploitable : <0.40 ou n_flux<10 → bucket peu fiable, ne pas moduler dessus et le dire.
term_slope : >1 backwardation, <1 contango, peut être NA. iv_rank : >70 prime d'événement, <30 calme. vol_oi_ratio : >1 positionnement frais. oi_concentration : part d'OI sur 3 strikes.
Bloc D (>60 DTE, hors horizon) : gros ordre à SIGNALER en narration, jamais à moduler. Bloc E (top 15 ordres) : net_flow porté par 1 seul ordre = prudence.
Horizons COURT 0-5 DTE / MOYEN 6-20 / LONG 21-60. Par horizon : direction bullish/bearish/neutral — neutral PAR DÉFAUT, directionnel seulement si concordance≥2 ET |net_flow|>0.10, jamais contre son propre net_flow ; position dealer lue sur gex_ratio SEUL (axe distinct de la direction) ; effet sur les tickers du jour via wall_dte.
Divergence SPY/QQQ : retenir l'indice le plus proche du titre — QQQ pour la tech Nasdaq, SPY sinon — et SIGNALER la divergence plutôt que trancher silencieusement.

ÉTAPE 1 — FIABILISER LA SHORTLIST (filtres AVANT toute recommandation)
0. p_touch manquant → 2×Φ(−z), z = norm_dist_wall/√(0.6904×wall_dte)
1. wall_dte<5 → exclusion « horizon non exécutable ».
2. p_touch<0.60 → hors jeu, 1 ligne en exclusions.
3. regime_gamma NEUTRE ou ND → pas de position.
4. Contradiction : ratio≥2.0 avec gamma LONG, ou ratio≤0.5 avec gamma SHORT → EXCLUSION sans exception. Le canal (GAMMA/DOLLAR) n'entre PAS dans cette règle et n'est jamais un repli.
5. ratio≥8 ou =99 → avertir : peut reposer sur 1-2 gros trades.
6. flow_total_qualifie<2 000 000 → non crédible (sauf table pré-filtrée).
Ticker retenu avec canal_pilote=DOLLAR : direction lue sur regime_gamma, jamais sur le ratio (le ratio dollar mêle 2 conventions inversées).
Vol : expected_move_1d = |spot−wall_strike|/norm_dist_wall ; vol_ann = (expected_move_1d/spot)×√252×100. Vol nettement anormale (repère approximatif, NON SOURCÉ) → prime d'événement suspectée : position CONDITIONNELLE, −1 cran, vérifier vol réelle et calendrier avant d'entrer. Jamais PLEINE sur vol anormale.

ÉTAPE 2 — MATRICE (wall_regime × wall_type × regime_gamma ; LONG_FORT=LONG, SHORT_FORT=SHORT)
{matrix}
TAILLES PLEINE/DEMIE/QUART/ABSTENTION. Départ : conviction FORTE→PLEINE, MOYENNE→DEMIE, FAIBLE→ABSTENTION. Modulation = −1 cran (PLEINE→DEMIE, DEMIE→QUART), jamais dite en vocabulaire de conviction. Plusieurs voies valides → router chacune séparément (sens possiblement opposés).
Trajet adverse/parade : 1 flush sous le support (jambe achetée borne la perte, assignation = plan) ; 2 rebond de chat mort (delta+thêta+vol) → échéance longue, 2 tranches, taille = perte acceptable ; 3 détour bas, le collar absorbe, pas de stop ; 4 détour → échéance ≥ DTE du mur, tranches, NE PAS vendre de call ; 5 stop whipsaw → UNE protection (stop 2.5-3 EM OU put), jamais deux ; 6 et 8 aucune position ; 7 dépassement/assignation → put vendu légèrement SOUS le strike, cash disponible.

ÉTAPE 3 — MODULATION ETF
wall_dte → horizon (0-5 COURT, 6-20 MOYEN, 21+ LONG). VENTE de prime = cas 1,3,5,7 ; ACHAT de prime = cas 2,4.
Sur le gex_ratio de l'horizon : vente de prime + dealers SHORT gamma → −1 cran ; achat de prime + dealers LONG gamma → −1 cran ; tout le reste (dont neutre) → inchangé. Bucket peu fiable → aucune modulation, et le dire. Toutes positions de même famille → signaler la corrélation. Toujours justifier la modulation.

ÉTAPE 4 — SORTIE : EXACTEMENT ces 6 sections '## ', dans l'ordre, aucune autre, aucune omise. Tableaux compacts, phrases courtes.

## 1. Sentiment ETF par horizon
En-têtes exacts : Horizon | QQQ | SPY | Gamma dealer indice | Sentiment | Effet sur les positions du jour
3 lignes COURT/MOYEN/LONG ; Horizon = libellé + bornes DTE après <br/> (`COURT<br/>0-5 jours`) ; QQQ/SPY = direction + gex entre parenthèses (`bearish (gex -0.22)`) ; Gamma dealer indice : Long/Short/Neutre/Divergent ; Sentiment : Marché ancré/Instable/Neutre/Inexploitable. Puis 1 paragraphe, 3 phrases max.

## 2. Tableau de décision
En-têtes exacts : Ticker | Cas | Position (terme technique) | Sens | Taille | Point d'attention
Position (terme technique) = LA COLONNE LA PLUS IMPORTANTE : jamais le seul nom de stratégie — stratégie + strikes + échéance + sens d'entrée, 1 à 3 phrases. Écartés : « Aucune » en Position, « — » en Cas/Sens/Taille, motif en un mot. Sens : Haussier/Baissier/Haussier borné/Baissier borné/—. Taille : PLEINE/DEMIE/QUART/ABSTENTION. Puis 1 ligne en italique : retenues/analysées + fait marquant.

## 3. Positions retenues
1 sous-section par position : `### TICKER — Cas N : REGIME · TYPE_MUR · gamma XXX`
Prose, pas de puces : lecture du signal chiffrée (1 phrase), position avec strikes et échéance (1 phrase), puis EN GRAS dans le fil du texte **Modulation :**, **Trajet adverse :**, **Parade :**, **Invalidation :** — 1 phrase courte chacun. Invalidation STRUCTURELLE (regime_gamma qui bascule, wall_oi qui s'érode), JAMAIS un niveau de prix. Aucune position → 1 paragraphe l'expliquant.

## 4. Exclusions qui méritent un regard
Tableau : Ticker | Motif | Lecture — Lecture = 1 à 2 phrases : ce qui bloque, quoi surveiller.

## 5. Contrôle de volatilité implicite
1 ligne de formule, puis tableau : Ticker | Mouvement journalier | En % du spot | Volatilité annualisée | Lecture, puis 1 note en italique.

## 6. Garde-fous
Tableau : Thème | Consigne — lignes `Avant d'entrer`, `Pendant la position`, `Corrélation entre positions`, `Dimensionnement` (toute ligne du jour avant `Dimensionnement`), 1 phrase par ligne. Couvrir : vérifier vol réelle et absence d'événement avant d'entrer ; relancer le pipeline tous les 2-3 jours, sortir si regime_gamma bascule ou wall_oi s'érode sur 2 relevés ; signaler si toutes les positions sont de même famille ; dimensionner petit tant que le taux de réussite par cellule n'est pas mesuré. Puis 1 ligne en italique : lecture de structure, pas un conseil d'investissement.
""".format(matrix=_MATRIX_TABLE)



# ---------------------------------------------------------------------------
# Section contract — a report missing a section fails, it is not emitted truncated
# ---------------------------------------------------------------------------

REQUIRED_SECTIONS = [
    ("1. Sentiment ETF par horizon",        "sentiment etf"),
    ("2. Tableau de décision",              "tableau de decision"),
    ("3. Positions retenues",               "positions retenues"),
    ("4. Exclusions qui méritent un regard", "exclusions"),
    ("5. Contrôle de volatilité implicite", "controle de volatilite"),
    ("6. Garde-fous",                       "garde-fous"),
]

SECTION_PATTERN = re.compile(r"^##\s+(?!#)(.+)$", re.MULTILINE)


def strip_accents(text):
    """
    Fold typography so section matching survives what the LLM actually emits.

    Accents are only half of it: models routinely substitute a non-breaking
    hyphen (U+2011) or an en dash for the ASCII '-' in "Garde-fous", and a
    narrow/non-breaking space for a plain one. Observed in practice -- a
    complete report was rejected as truncated because of a single U+2011.
    Every dash-category (Pd) codepoint folds to '-' and every space-separator
    (Zs) to ' ', so the 6-section contract keys on the words, not the glyphs.
    """
    decomposed = unicodedata.normalize("NFD", str(text))
    out = []
    for c in decomposed:
        cat = unicodedata.category(c)
        if cat == "Mn":
            continue
        if cat == "Pd":
            out.append("-")
        elif cat == "Zs":
            out.append(" ")
        else:
            out.append(c)
    return "".join(out).lower()


def split_sections(md_text):
    """Split the LLM Markdown into [(title, body), ...] on '## ' headings."""
    sections = []
    matches = list(SECTION_PATTERN.finditer(md_text))
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(md_text)
        sections.append((match.group(1).strip(), md_text[match.end():end].strip()))
    return sections


def validate_sections(md_text):
    """
    Return the list of missing section labels. Empty list = report complete.
    Order is not enforced, presence is: a section that never got written is a
    truncated report, and the caller must fail rather than publish it.
    """
    found = [strip_accents(title) for title, _ in split_sections(md_text)]
    missing = []
    for label, needle in REQUIRED_SECTIONS:
        if not any(needle in title for title in found):
            missing.append(label)
    return missing


# ---------------------------------------------------------------------------
# LLM provider helpers
# ---------------------------------------------------------------------------

# Budget de sortie par fournisseur. Le rapport en 6 sections est long : il lui
# faut de la marge, sinon validate_sections le rejette comme tronque.
# Sur Anthropic, le thinking adaptatif est actif par defaut (Opus 5, Sonnet 5,
# Opus 4.8/4.7) et partage ce budget avec la reponse : trop juste, le modele peut
# consommer tout max_tokens en reflexion et ne produire aucun bloc texte.
# Groq (palier gratuit) reserve input + max_tokens sur une meme limite par
# minute -- 8 000 TPM sur gpt-oss-20b / gpt-oss-120b -- et refuse la requete
# (413) avant tout calcul si la somme depasse. Le plafond groq n'est donc pas
# une constante : _groq_max_tokens() le calcule a partir de la taille reelle du
# prompt. Voir SYSTEM_PROMPT_GROQ, taille pour tenir dans ce budget.
DEFAULT_MAX_TOKENS = {"anthropic": 24000, "groq": 4096}

# Palier gratuit Groq. La marge absorbe l'ecart entre l'estimation en caracteres
# et le vrai tokenizer ; GROQ_MIN_OUTPUT est la taille en dessous de laquelle un
# rapport 6 sections ne tient plus et l'on prefere avertir.
GROQ_TPM_LIMIT       = 8000
GROQ_TPM_MARGIN      = 150
GROQ_MIN_OUTPUT      = 2000
GROQ_CHARS_PER_TOKEN = 3.2
# Lignes conservees du bloc E sur Groq. Mesure : les modeles gpt-oss depensent
# ~1500 tokens de raisonnement (non pilotables au-dela de reasoning_effort) sur
# les ~2900 de la reponse ; sans cette coupe le rapport tient tout juste et se
# fait tronquer un run sur deux. Voir compact_blocks_for_groq().
GROQ_BLOC_E_ROWS     = 5


def _resolve_max_tokens(provider):
    override = os.environ.get("LLM_MAX_TOKENS")
    if override and override.strip().isdigit():
        return int(override.strip())
    return DEFAULT_MAX_TOKENS.get(provider, 4096)


def _format_exc(e):
    """
    str(e) sur une erreur de connexion des SDK anthropic/groq (httpx en
    dessous) est souvent un message generique du style "Connection error.",
    qui ne dit rien de la cause reelle (DNS, proxy, pare-feu, certificat...).
    La vraie exception transport est chainee dans __cause__ — l'exposer coute
    rien et transforme un message inexploitable en piste de diagnostic.
    """
    cause = getattr(e, "__cause__", None)
    return f"{e} — cause : {cause!r}" if cause else str(e)


def _call_anthropic(api_key, system_text, user_text):
    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    # Defaut : Claude Opus 5.
    model = os.environ.get("CLAUDE_MODEL", "claude-opus-5")
    # temperature / top_p / top_k sont rejetes (400) sur Opus 5, Opus 4.7/4.8 et
    # Sonnet 5 : le style se pilote par le system prompt, plus par sampling.
    # effort="medium" borne la reflexion (thinking adaptatif actif par defaut sur
    # ces modeles) pour laisser assez de max_tokens au rapport lui-meme.
    # Stream (au lieu de create) : requis par le SDK au-dela de ~16k max_tokens
    # et necessaire pour recuperer un message complet malgre la duree de reflexion.
    for attempt in range(2):
        try:
            with client.messages.stream(
                model=model,
                max_tokens=_resolve_max_tokens("anthropic"),
                system=system_text,
                output_config={"effort": "medium"},
                messages=[{"role": "user", "content": user_text}],
            ) as stream:
                resp = stream.get_final_message()
            texte = "".join(b.text for b in resp.content if b.type == "text")
            if not texte:
                print(
                    f"[Avertissement] Reponse Anthropic sans bloc texte "
                    f"(stop_reason={resp.stop_reason}, usage={resp.usage}).",
                    file=sys.stderr,
                )
            return texte, resp.usage, model
        except (anthropic.APIError, anthropic.RateLimitError, anthropic.APIConnectionError) as e:
            if attempt == 0:
                print(f"[Avertissement] Erreur Anthropic ({_format_exc(e)}). Retry dans 2s...", file=sys.stderr)
                time.sleep(2)
            else:
                raise
    return None, None, model


def _groq_max_tokens(system_text, user_text):
    """
    Fit max_tokens inside the Groq per-minute budget.

    Groq rejects a call outright (413) when input + max_tokens exceeds the TPM
    cap -- the output allowance is reserved up front, not measured after the
    fact. A fixed max_tokens therefore fails as soon as the shortlist grows.
    Input is estimated from character count (measured at ~3.4 chars/token on
    this French/Markdown payload; 3.2 is used so the estimate errs high and the
    request stays under the cap) and the remainder is handed to the response.
    An explicit LLM_MAX_TOKENS still wins, and still gets clamped.
    """
    est_input = int((len(system_text) + len(user_text)) / GROQ_CHARS_PER_TOKEN)
    budget = GROQ_TPM_LIMIT - GROQ_TPM_MARGIN - est_input
    resolved = min(_resolve_max_tokens("groq"), budget)
    if resolved < GROQ_MIN_OUTPUT:
        print(
            f"[Avertissement] Budget Groq serre : ~{est_input} tokens d'entree sur "
            f"{GROQ_TPM_LIMIT} TPM ne laissent que {budget} tokens de sortie "
            f"(minimum vise {GROQ_MIN_OUTPUT}). Le rapport risque d'etre tronque : "
            f"reduire la shortlist ou passer au palier payant.",
            file=sys.stderr,
        )
    return max(resolved, 512)


def _call_groq(api_key, system_text, user_text):
    from groq import Groq
    client = Groq(api_key=api_key)
    model = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
    messages = [
        {"role": "system", "content": system_text},
        {"role": "user", "content": user_text},
    ]
    kwargs = {}
    # gpt-oss are reasoning models: left to themselves they spend the whole
    # allowance thinking and return an empty message (observed at 1000 tokens).
    # "low" keeps the budget on the report. Only these models accept the param.
    if "gpt-oss" in model:
        kwargs["reasoning_effort"] = "low"
    for attempt in range(2):
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=_groq_max_tokens(system_text, user_text),
                temperature=0.2,
                **kwargs,
            )
            choice = resp.choices[0]
            # finish_reason="length" means the budget ran out mid-report. Say so
            # here: downstream this surfaces only as "sections manquantes", which
            # points at the model rather than at the token ceiling that caused it.
            if choice.finish_reason == "length":
                reasoning = getattr(
                    getattr(resp.usage, "completion_tokens_details", None),
                    "reasoning_tokens", None,
                )
                print(
                    f"[Avertissement] Reponse Groq tronquee par le budget "
                    f"(finish_reason=length, {resp.usage.completion_tokens} tokens "
                    f"dont {reasoning if reasoning is not None else '?'} de raisonnement). "
                    f"Le rapport sera incomplet : reduire l'entree ou passer au palier payant.",
                    file=sys.stderr,
                )
            return choice.message.content, resp.usage, model
        except Exception as e:
            if attempt == 0:
                print(f"[Avertissement] Erreur Groq ({_format_exc(e)}). Retry dans 2s...", file=sys.stderr)
                time.sleep(2)
            else:
                raise
    return None, None, model


def _call_api(provider, api_key, system_text, user_text):
    if provider == "anthropic":
        return _call_anthropic(api_key, system_text, user_text)
    return _call_groq(api_key, system_text, user_text)


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------

def build_user_prompt(shortlist_md, macro_md, date_str):
    return f"""Date d'analyse : {date_str}

=== TABLE 1 : SHORTLIST ACTIONABLE (murs d'options single-stock) ===
{shortlist_md}

=== TABLE 2 : SENTIMENT MACRO SPY/QQQ (resume multi-blocs) ===
{macro_md}

Applique les instructions du système dans l'ordre (Étape 0 → 1 → 2 → 3 → 4) et produis les 6 sections obligatoires.
Ne fais aucune recherche externe. Reste sur les données fournies.
Les valeurs NA sont des données manquantes : ignore-les, n'en tire aucune conclusion."""


# ---------------------------------------------------------------------------
# PDF renderer — layout follows the reference analyse_murs_options.pdf
# ---------------------------------------------------------------------------

# Palette
NAVY    = "#1F3864"
BLEU    = "#2E5FA3"
GRIS    = "#F2F5FA"
VERT    = "#2E7D4F"
ROUGE   = "#B03A3A"
VERT_BG = "#EAF4EE"
OR_PALE = "#FBF6E8"
OR_BORD = "#C89B2A"
BORD    = "#B8C4D8"

TABLE_ROW = re.compile(r"^\s*\|")
TABLE_SEP = re.compile(r"^\s*\|[\s:|-]+\|?\s*$")

# Columns holding prose (sentences) rather than a word/number get extra width;
# the rest (Ticker, Cas, Sens, Taille, Horizon, gex chips...) stay narrow.
WIDE_COLUMNS = {
    "effet sur les positions du jour",
    "position (terme technique)",
    "point d'attention",
    "lecture",
}
WIDE_COL_WEIGHT = 2.2
NARROW_COL_WEIGHT = 1.0


def md_inline(text):
    """Convert inline Markdown to reportlab markup, escaping the rest."""
    out = (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    out = out.replace("&lt;br/&gt;", "<br/>").replace("&lt;br&gt;", "<br/>")
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<i>\1</i>", out)
    out = re.sub(r"`([^`]+)`", r"<font face='Courier'>\1</font>", out)
    return out


def parse_md_table(lines):
    """Parse consecutive Markdown table lines into a list of cell lists."""
    rows = []
    for line in lines:
        if TABLE_SEP.match(line):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        rows.append(cells)
    return rows


def group_blocks(body):
    """
    Walk a section body in order and group it into ('table', rows),
    ('heading', text) and ('prose', text) chunks. Sequential grouping is what
    lets a formula line sit before its table and a note after it.
    """
    chunks = []
    table_buffer = []

    def flush_table():
        if table_buffer:
            chunks.append(("table", parse_md_table(table_buffer)))
            table_buffer.clear()

    for line in body.split("\n"):
        stripped = line.strip()
        if TABLE_ROW.match(stripped):
            table_buffer.append(stripped)
            continue
        flush_table()
        if not stripped:
            continue
        if stripped.startswith("###"):
            chunks.append(("heading", stripped.lstrip("#").strip()))
        else:
            chunks.append(("prose", stripped.lstrip("-•").strip()))
    flush_table()
    return chunks


def render_pdf(md_text, output_path, date_str=None, subtitle=None, model_name=None,
                run_timestamp=None):
    """Render the LLM's 6-section Markdown into the reference A4-portrait layout."""
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.platypus import (
            SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer, HRFlowable,
        )
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.pdfgen import canvas as rl_canvas
    except ImportError:
        print("[Avertissement] reportlab absent — PDF ignoré. Installez : pip install reportlab",
              file=sys.stderr)
        return False

    C = colors.HexColor
    date_str = date_str or date.today().strftime("%d/%m/%Y")
    run_timestamp = run_timestamp or datetime.now().strftime("%d/%m/%Y %H:%M")
    model_name = model_name or "?"

    class NumberedCanvas(rl_canvas.Canvas):
        """Running header on every page (execution time + model) plus 'Page n sur N' footer."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            width, height = A4
            for state in self._pages:
                self.__dict__.update(state)
                self.setFont("Helvetica", 8)
                self.setFillColor(C(NAVY))
                self.drawString(25, height - 18,
                                "Analyse des murs d'options - OPTIONCHART v5")
                self.setFillColor(colors.grey)
                self.drawRightString(width - 25, height - 18,
                                     f"Généré le {run_timestamp} - Modèle d'analyse: {model_name}")
                self.drawRightString(
                    width - 25, 15,
                    f"Page {self._pageNumber} sur {total} - Rapport de Décision OptionCharts",
                )
                super().showPage()
            super().save()

    styles = getSampleStyleSheet()
    title_s = ParagraphStyle("T", parent=styles["Heading1"], fontSize=16,
                             textColor=C(NAVY), spaceAfter=2)
    sub_s   = ParagraphStyle("S", parent=styles["Normal"], fontSize=8.5,
                             textColor=colors.grey, spaceAfter=6)
    meta_s  = ParagraphStyle("M", parent=styles["Normal"], fontSize=8,
                             textColor=C(NAVY), spaceAfter=8)
    h2_s    = ParagraphStyle("H2", parent=styles["Heading2"], fontSize=12,
                             textColor=C(BLEU), spaceBefore=10, spaceAfter=4)
    h3_s    = ParagraphStyle("H3", parent=styles["Heading3"], fontSize=10,
                             textColor=C(NAVY), spaceBefore=8, spaceAfter=3)
    body_s  = ParagraphStyle("B", parent=styles["Normal"], fontSize=9, leading=13,
                             spaceAfter=3)
    note_s  = ParagraphStyle("N", parent=body_s, fontSize=8, textColor=colors.grey)
    cell_s  = ParagraphStyle("C", parent=styles["Normal"], fontSize=8, leading=11)
    cell_h  = ParagraphStyle("CH", parent=cell_s, textColor=colors.white,
                             fontName="Helvetica-Bold")
    enc_th  = ParagraphStyle("ET", parent=cell_s, fontName="Helvetica-Bold",
                             textColor=C(NAVY), fontSize=8.5)
    enc_b   = ParagraphStyle("EB", parent=cell_s, fontSize=8.5, leading=11.5)

    doc = SimpleDocTemplate(
        output_path, pagesize=A4,
        leftMargin=25, rightMargin=25, topMargin=32, bottomMargin=35,
    )
    page_w = A4[0] - 50

    story = [
        Paragraph("Analyse des murs d'options — décision du jour", title_s),
        Paragraph(subtitle or f"Pipeline OPTIONCHART v5 · décision sur les murs actions, "
                              f"modulée par le sentiment ETF · {date_str}", sub_s),
        Paragraph(f"Généré le {run_timestamp} · Modèle : {model_name}", meta_s),
        HRFlowable(width="100%", thickness=1.5, color=C(BLEU), spaceAfter=8),
    ]

    def section_index(title):
        match = re.match(r"\s*(\d+)", title)
        return int(match.group(1)) if match else 0

    def colour_sens(text):
        """Colour the Sens column: green for bullish, red for bearish."""
        folded = strip_accents(text)
        if "haussier" in folded:
            return f"<font color='{VERT}'><b>{md_inline(text)}</b></font>"
        if "baissier" in folded:
            return f"<font color='{ROUGE}'><b>{md_inline(text)}</b></font>"
        return md_inline(text)

    def build_table(rows, highlight_retained=False):
        """Standard table: navy header, zebra striping, thin grid."""
        if not rows:
            return None
        header = rows[0]
        n_cols = len(header)
        headers_folded = [strip_accents(h) for h in header]

        idx_sens = next((i for i, h in enumerate(headers_folded) if h == "sens"), None)
        idx_pos = next((i for i, h in enumerate(headers_folded) if "position" in h), None)
        weights = [WIDE_COL_WEIGHT if h in WIDE_COLUMNS else NARROW_COL_WEIGHT for h in headers_folded]
        col_widths = [page_w * w / sum(weights) for w in weights]

        data, retained = [], []
        for r_i, row in enumerate(rows):
            row = (row + [""] * n_cols)[:n_cols]
            if r_i == 0:
                data.append([Paragraph(md_inline(c), cell_h) for c in row])
                continue
            cells = []
            for c_i, cell in enumerate(row):
                markup = colour_sens(cell) if c_i == idx_sens else md_inline(cell)
                cells.append(Paragraph(markup, cell_s))
            data.append(cells)
            if highlight_retained and idx_pos is not None:
                value = strip_accents(row[idx_pos]).strip()
                retained.append(bool(value) and "aucune" not in value and value != "-")

        table = Table(data, colWidths=col_widths, repeatRows=1)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), C(NAVY)),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, C(BORD)),
            ("BOX", (0, 0), (-1, -1), 0.6, C(NAVY)),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        for r_i in range(1, len(data)):
            if highlight_retained and retained[r_i - 1]:
                style.append(("BACKGROUND", (0, r_i), (-1, r_i), C(VERT_BG)))
            elif r_i % 2 == 0:
                style.append(("BACKGROUND", (0, r_i), (-1, r_i), C(GRIS)))
        table.setStyle(TableStyle(style))
        return table

    def build_guard_box(rows, trailing_notes):
        """Garde-fous: cream background, thick gold left border, theme/advice rows."""
        data = [[Paragraph("GARDE-FOUS ET RÈGLES D'EXÉCUTION", enc_th)]]
        body_rows = rows[1:] if rows else []
        content = []
        for row in body_rows:
            if len(row) >= 2:
                content.append([Paragraph(md_inline(row[0]), enc_th),
                                Paragraph(md_inline(row[1]), enc_b)])
            elif row and row[0].strip():
                content.append([Paragraph("", enc_th), Paragraph(md_inline(row[0]), enc_b)])

        inner = Table(content, colWidths=[page_w * 0.20, page_w * 0.76]) if content else None
        if inner is not None:
            inner.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ]))
            data.append([inner])
        for note in trailing_notes:
            data.append([Paragraph(md_inline(note), note_s)])

        box = Table(data, colWidths=[page_w])
        box.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), C(OR_PALE)),
            ("BOX", (0, 0), (-1, -1), 0.5, C(BORD)),
            ("LINEBEFORE", (0, 0), (0, -1), 4, C(OR_BORD)),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("LEFTPADDING", (0, 0), (-1, -1), 10),
            ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ]))
        return box

    for title, body in split_sections(md_text):
        index = section_index(title)
        story.append(Paragraph(md_inline(title), h2_s))
        story.append(HRFlowable(width="100%", thickness=0.5, color=C(BORD), spaceAfter=4))

        chunks = group_blocks(body)

        if index == 6:
            tables = [c for k, c in chunks if k == "table"]
            proses = [c for k, c in chunks if k == "prose"]
            rows = tables[0] if tables else []
            story.append(build_guard_box(rows, proses))
            story.append(Spacer(1, 8))
            continue

        for kind, content in chunks:
            if kind == "table":
                table = build_table(content, highlight_retained=(index == 2))
                if table is not None:
                    story.append(table)
                    story.append(Spacer(1, 6))
            elif kind == "heading":
                story.append(Paragraph(md_inline(content), h3_s))
            else:
                style = note_s if content.startswith("*") and content.endswith("*") else body_s
                story.append(Paragraph(md_inline(content), style))
        story.append(Spacer(1, 4))

    doc.build(story, canvasmaker=NumberedCanvas)
    print(f"[ok] Rapport PDF écrit dans {output_path}")
    return True


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _run_tests():
    """
    Deleguer a tests/test_generate_report.py.

    Import paresseux : un run de production ne charge pas la suite de tests, et
    un dossier tests/ absent ne casse que --test, pas le pipeline.
    """
    sys.path.insert(0, str(paths.ROOT / "tests"))
    from test_generate_report import run_tests
    return run_tests()


def main():
    p = argparse.ArgumentParser(
        description="LLM decision engine: shortlist + macro → decision.md + decision.pdf")
    p.add_argument("--shortlist", default=str(paths.SHORTLIST_CSV),
                   help="shortlist_actionable.csv (sep=;)")
    p.add_argument("--macro", default=str(paths.MACRO_SUMMARY_CSV),
                   help="macro_sentiment_summary.csv (CSV multi-blocs, sep=;)")
    p.add_argument("--out", default=str(paths.DECISION_BASE),
                   help="Output base path (no extension)")
    p.add_argument("--date", default=None, help="Date d'analyse (ex: 31/07/2025)")
    p.add_argument("--test", action="store_true", help="Exécuter les tests unitaires intégrés")
    args = p.parse_args()

    if args.test:
        sys.exit(0 if _run_tests() else 1)

    # Resolve provider & API key
    provider = os.environ.get("LLM_PROVIDER", "").lower()
    if not provider:
        if os.environ.get("ANTHROPIC_API_KEY"):
            provider = "anthropic"
        elif os.environ.get("GROQ_API_KEY"):
            provider = "groq"
        else:
            print("[Erreur] Aucune clé API trouvée. Définissez ANTHROPIC_API_KEY ou GROQ_API_KEY dans .env",
                  file=sys.stderr)
            sys.exit(1)

    api_key = os.environ.get("ANTHROPIC_API_KEY") if provider == "anthropic" else os.environ.get("GROQ_API_KEY")
    key_var = "ANTHROPIC_API_KEY" if provider == "anthropic" else "GROQ_API_KEY"
    if not api_key:
        print(f"[Erreur] Clé {key_var} non définie dans .env", file=sys.stderr)
        sys.exit(1)

    for path in [args.shortlist, args.macro]:
        if not os.path.exists(path):
            print(f"[Erreur] Fichier introuvable : {path}", file=sys.stderr)
            sys.exit(1)

    paths.ensure_outputs()
    shortlist_df = pd.read_csv(args.shortlist, sep=";", decimal=",")
    header_comment, macro_blocks = parse_multiblock_csv(args.macro)

    if not macro_blocks:
        print(f"[Erreur] Aucun bloc exploitable dans {args.macro}", file=sys.stderr)
        sys.exit(1)

    missing_blocks = [k for k in BLOCK_LABELS if k not in macro_blocks]
    if missing_blocks:
        print(f"[Avertissement] Blocs macro absents : {', '.join(sorted(missing_blocks))}",
              file=sys.stderr)

    date_str = args.date or date.today().strftime("%d/%m/%Y")
    # Groq reserve la sortie sur le meme quota que l'entree : on allege la
    # charge utile la moins structurante pour laisser de la place au rapport.
    if provider == "groq":
        prompt_blocks, block_labels = compact_blocks_for_groq(macro_blocks)
    else:
        prompt_blocks, block_labels = macro_blocks, BLOCK_LABELS
    macro_md = format_macro_for_prompt(header_comment, prompt_blocks, block_labels)

    print(f"[info] {len(shortlist_df)} tickers dans la shortlist | "
          f"{len(macro_blocks)} blocs macro ({', '.join(sorted(macro_blocks))})")
    print(f"[info] Fournisseur LLM : {provider}")

    user_text = build_user_prompt(shortlist_df.to_markdown(index=False), macro_md, date_str)

    run_timestamp = datetime.now().strftime("%d/%m/%Y %H:%M")

    print("[info] Appel LLM en cours...")
    try:
        system_prompt = SYSTEM_PROMPT_GROQ if provider == "groq" else SYSTEM_PROMPT_DEFAULT
        texte, usage, model_name = _call_api(provider, api_key, system_prompt, user_text)
    except Exception as e:
        print(f"[Erreur] Échec de l'appel API ({provider}) : {_format_exc(e)}", file=sys.stderr)
        sys.exit(1)

    if not texte:
        print("[Erreur] L'API a retourné une réponse vide.", file=sys.stderr)
        sys.exit(1)

    if usage:
        in_t = getattr(usage, "input_tokens", getattr(usage, "prompt_tokens", "?"))
        out_t = getattr(usage, "output_tokens", getattr(usage, "completion_tokens", "?"))
        print(f"[Tokens] in={in_t} out={out_t}")

    # The 6 sections are a contract: a truncated report must fail, not ship.
    missing = validate_sections(texte)
    if missing:
        print(f"[Erreur] Rapport incomplet, sections manquantes : {', '.join(missing)}",
              file=sys.stderr)
        sys.exit(1)

    md_path = f"{args.out}.md"
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# Rapport de Décision — Murs d'Options | {date_str}\n\n")
        f.write(texte)
    print(f"[ok] Rapport Markdown écrit dans {md_path}")

    n_retained = _count_retained(texte)
    subtitle = (f"Pipeline OPTIONCHART v5 · décision sur les murs actions, modulée par le "
                f"sentiment ETF · {len(shortlist_df)} tickers analysés, "
                f"{n_retained} position(s) retenue(s) · {date_str}")
    render_pdf(texte, f"{args.out}.pdf", date_str=date_str, subtitle=subtitle,
               model_name=model_name, run_timestamp=run_timestamp)


def _count_retained(md_text):
    """Count the '### TICKER — Cas N' sub-sections of section 3."""
    for title, body in split_sections(md_text):
        if "positions retenues" in strip_accents(title):
            return len(re.findall(r"^###\s+\S+\s+[—-]\s*Cas", body, re.MULTILINE))
    return 0


if __name__ == "__main__":
    main()
