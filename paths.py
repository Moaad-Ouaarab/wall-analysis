"""
paths.py — emplacement unique de tous les fichiers du pipeline.

Tout chemin est **absolu**, ancre sur l'emplacement de ce fichier. C'est
deliberé : les scripts sont lances tantot depuis la racine du depot, tantot en
sous-processus par run_pipeline.py, tantot depuis tests/. Des chemins relatifs
au repertoire courant produisaient des artefacts eparpilles selon le point
d'entree. Ici, `py wall_analysis.py` depuis n'importe ou ecrit toujours au meme
endroit.

Convention : les **entrees** (CSV telecharges, market_cap.csv) restent a la
racine ; les **sorties** vont dans outputs/. market_cap.csv fait exception :
c'est une sortie de market_cap_downloader.py mais une entree de
wall_analysis.py, et elle est versionnee — elle reste donc a la racine.
"""

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Racine et dossiers
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent

OUTPUTS_DIR = ROOT / "outputs"
DEBUG_DIR = OUTPUTS_DIR / "debug"

# Entrees : dossiers alimentes par les downloaders
DOWNLOADS_DIR = ROOT / "optioncharts_downloads"
ETF_DOWNLOADS_DIR = ROOT / "optioncharts_etf_downloads"

# Entree semi-statique, rafraichie a la main, versionnee : reste a la racine.
MARKET_CAP_CSV = ROOT / "market_cap.csv"

# ---------------------------------------------------------------------------
# Artefacts produits par le pipeline
# ---------------------------------------------------------------------------
# Volet actions (wall_analysis.py)
WALL_XLSX = OUTPUTS_DIR / "wall_analysis_output.xlsx"
WALL_HISTORY_CSV = OUTPUTS_DIR / "wall_history.csv"
SHORTLIST_CSV = OUTPUTS_DIR / "shortlist_actionable.csv"

# Volet ETF (macro_sentiment_summary.py) — construit par prefixe
MACRO_PREFIX = OUTPUTS_DIR / "macro_sentiment"
MACRO_SUMMARY_CSV = OUTPUTS_DIR / "macro_sentiment_summary.csv"
MACRO_DETAIL_XLSX = OUTPUTS_DIR / "macro_sentiment_detail.xlsx"
MACRO_HISTORY_CSV = OUTPUTS_DIR / "macro_sentiment_history.csv"

# Rapport de decision (generate_report.py) — construit par prefixe
DECISION_BASE = OUTPUTS_DIR / "decision"
DECISION_MD = OUTPUTS_DIR / "decision.md"
DECISION_PDF = OUTPUTS_DIR / "decision.pdf"

# Inventaire utilise par run_pipeline.py pour la sauvegarde / le rollback
# transactionnel. N'y mettre que ce qu'une etape du pipeline ecrit reellement :
# une entree fantome ferait supprimer puis restaurer un fichier jamais produit.
PIPELINE_ARTEFACTS = [
    MACRO_SUMMARY_CSV,
    MACRO_DETAIL_XLSX,
    MACRO_HISTORY_CSV,
    SHORTLIST_CSV,
    WALL_XLSX,
    WALL_HISTORY_CSV,
    DECISION_MD,
    DECISION_PDF,
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def ensure_outputs():
    """
    Creer outputs/ et outputs/debug/ si besoin.

    Appelee explicitement au debut de chaque main() — jamais a l'import, pour
    qu'importer paths.py reste sans effet de bord (les tests l'importent).
    """
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)


def choose_output_path(path):
    """
    Chemin de repli quand le fichier cible est verrouille (classeur ouvert
    dans Excel) : suffixe _1, _2, ... puis le PID en dernier recours.

    Implementation unique — il en existait trois copies divergentes
    (wall_analysis, macro_sentiment_summary, module legacy).
    """
    path = Path(path)
    for i in range(1, 100):
        candidate = path.with_name(f"{path.stem}_{i}{path.suffix}")
        if not candidate.exists():
            return candidate
    return path.with_name(f"{path.stem}_{os.getpid()}{path.suffix}")


def history_dir():
    """
    Racine de l'historique (history_archiver.py). Lue a l'appel et non a
    l'import : HISTORY_DIR peut venir de .env, charge apres l'import de paths.
    """
    return Path(os.environ.get("HISTORY_DIR") or ROOT / "history")


def relative(path):
    """Chemin affichable, relatif a la racine du depot quand c'est possible."""
    try:
        return str(Path(path).resolve().relative_to(ROOT))
    except ValueError:
        return str(path)
