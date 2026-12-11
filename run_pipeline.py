"""
run_pipeline.py
===============
Master entry point — transactional pipeline orchestrator.

Behaviour (all-or-nothing):
  Every non-download step is mandatory. If any step fails the pipeline rolls
  back all generated output files and exits with a non-zero code so that no
  partial / inconsistent artefacts remain on disk.

Sequence:
  [1] Download CSVs      (optioncharts_downloader.py + optioncharts_etf_downloader.py)
  [2] Macro Analysis     (macro_sentiment_summary.py → macro_sentiment_summary.csv)
  [3] Single-Stock       (wall_analysis.py            → shortlist_actionable.csv)
  [4] Prime ETF/actions  (premium_synthesis.py        → etf_/stock_premium_synthesis.xlsx/.csv)
  [5] Decision Report    (generate_report.py          → decision.md + decision.pdf)
  [6] Archivage          (history_archiver.py         → history/, hors transaction)

Volet ETF : l'étape 2 produit le CSV multi-blocs macro_sentiment_summary.csv,
que l'étape 4 consomme directement (parseur multi-blocs dans generate_report.py).
Le schéma hérité macro_aggregated.csv n'est plus utilisé par le pipeline ; seul
macro_wall_analysis_legacy.py le produit encore, hors pipeline.

Optional flags:
  --skip-download   Skip step 1 (useful when CSVs are already on disk)

Usage:
  python run_pipeline.py
  python run_pipeline.py --skip-download
"""

import os
import sys
import time
import shutil
import argparse
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

import paths

# Meme correctif que run_production.py : des que stdout n'est pas une vraie
# console (pipe, fichier, journal systemd), Windows retombe sur le codepage
# ANSI local (cp1252) pour print() — ce qui plante sur les caracteres hors
# cp1252 (ex : '→') utilises dans les bannieres ci-dessous. reconfigure() est
# un no-op inoffensif la ou stdout est deja UTF-8 (Linux, console UTF-8 recente).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()

PYTHON_EXE = sys.executable

# Etape 5 (rapport LLM) desactivee temporairement (2026-09-03) : generate_report.py route ses
# recommandations sur des colonnes (regime_gamma, ratio_pilote, wall_regime,
# scenario, conviction, p_touch...) que le nouveau wall_analysis.py, aligne sur
# la strategie SAS de l'utilisateur, ne produit plus. A remettre a True une
# fois le prompt de decision reecrit pour le nouveau schema.
ENABLE_DECISION_REPORT = False

# Artefacts produits par le pipeline, utilises pour la sauvegarde / rollback.
# Definis dans paths.py : n'y figure que ce qu'une etape ecrit reellement.
PIPELINE_ARTEFACTS = paths.PIPELINE_ARTEFACTS


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _banner(step_num: int, title: str) -> None:
    print(f"\n{'=' * 70}")
    print(f"  [ÉTAPE {step_num}] {title}")
    print(f"{'=' * 70}")


def _run(step_name: str, cmd: list, cwd: str = ".") -> None:
    """
    Run a subprocess command. Raises RuntimeError on failure.
    The caller is responsible for rollback.
    """
    start = time.time()
    print(f"\n[Exécution] {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=cwd)
    elapsed = time.time() - start
    if result.returncode != 0:
        raise RuntimeError(
            f"[Échec] '{step_name}' a échoué (code {result.returncode}) après {elapsed:.1f}s"
        )
    print(f"[Succès] {step_name} ({elapsed:.1f}s)")


def _backup_slot(backup_dir: str, artefact) -> Path:
    """
    Emplacement d'un artefact dans la sauvegarde, arborescence miroir comprise.

    Les artefacts vivent desormais dans outputs/ : un simple join du nom de
    fichier ne suffit plus (os.path.join avec un chemin absolu a droite renvoie
    ce chemin absolu, et une copie sur soi-meme leve SameFileError). On reproduit
    donc le chemin relatif a la racine du depot sous backup_dir.
    """
    slot = Path(backup_dir) / Path(artefact).relative_to(paths.ROOT)
    slot.parent.mkdir(parents=True, exist_ok=True)
    return slot


def _backup_existing_artefacts(backup_dir: str) -> None:
    """Copier chaque artefact existant dans backup_dir avant le run."""
    os.makedirs(backup_dir, exist_ok=True)
    for f in PIPELINE_ARTEFACTS:
        if f.exists():
            shutil.copy2(f, _backup_slot(backup_dir, f))


def _rollback(backup_dir: str) -> None:
    """
    Strategie de rollback :
      1. Supprimer les artefacts apparus pendant le run echoue.
      2. Restaurer les versions precedentes depuis backup_dir.
    """
    print("\n[Rollback] Suppression des artefacts partiels...", file=sys.stderr)
    for f in PIPELINE_ARTEFACTS:
        if f.exists():
            try:
                os.remove(f)
                print(f"  supprimé  : {paths.relative(f)}", file=sys.stderr)
            except Exception as e:
                print(f"  impossible de supprimer {paths.relative(f)} : {e}", file=sys.stderr)

    print("[Rollback] Restauration des versions précédentes...", file=sys.stderr)
    for f in PIPELINE_ARTEFACTS:
        src = _backup_slot(backup_dir, f)
        if src.exists():
            shutil.copy2(src, f)
            print(f"  restauré  : {paths.relative(f)}", file=sys.stderr)

    # Clean up backup dir
    try:
        shutil.rmtree(backup_dir)
    except Exception:
        pass

    print("[Rollback] Terminé — état antérieur restauré.", file=sys.stderr)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Pipeline transactionnel OptionCharts Watchers — tout ou rien."
    )
    parser.add_argument(
        "--skip-download",
        action="store_true",
        help="Sauter l'étape de téléchargement (CSV déjà présents sur disque).",
    )
    args = parser.parse_args()

    pipeline_start = time.time()
    run_ts = datetime.now().astimezone()
    cwd = os.path.dirname(os.path.abspath(__file__))

    print("=" * 70)
    print("  OPTIONCHARTS WATCHERS — PIPELINE TRANSACTIONNEL")
    print(f"  Démarrage : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("  Mode      : tout ou rien (rollback automatique en cas d'échec)")
    print("=" * 70)

    paths.ensure_outputs()

    # Snapshot existing artefacts so we can restore them if any step fails.
    # Si la sauvegarde echoue, on s'arrete AVANT de lancer quoi que ce soit :
    # un rollback sans sauvegarde complete detruirait les historiques cumules
    # (wall_history.csv fait plusieurs centaines de Ko, non reconstituables).
    backup_dir = tempfile.mkdtemp(prefix="optioncharts_backup_")
    try:
        _backup_existing_artefacts(backup_dir)
    except Exception as exc:
        print(f"[Erreur] Sauvegarde préalable impossible : {exc}", file=sys.stderr)
        print("[Erreur] Abandon avant exécution — aucun artefact n'a été touché.",
              file=sys.stderr)
        shutil.rmtree(backup_dir, ignore_errors=True)
        sys.exit(1)
    print(f"[info] Sauvegarde temporaire : {backup_dir}")

    try:
        # ----------------------------------------------------------------
        # Étape 1 — Téléchargement des CSV
        # ----------------------------------------------------------------
        if not args.skip_download:
            _banner(1, "Téléchargement des données OptionCharts (Stock & ETF)")
            # Téléchargement Actions : TRANSACTIONNEL. wall_analysis.py ne doit
            # jamais tourner silencieusement sur des CSV actions perimes — un
            # echec ici doit annuler tout le run, pas se degrader en poursuite
            # sur les donnees existantes.
            _run("Téléchargement Actions", [PYTHON_EXE, "optioncharts_downloader.py"], cwd=cwd)

            # Téléchargement ETF : non transactionnel par nature. macro_sentiment_summary.py
            # degrade deja proprement bloc par bloc quand une table d'entree manque
            # (# table absente), donc on log et on poursuit avec les CSV existants.
            try:
                _run("Téléchargement ETF", [PYTHON_EXE, "optioncharts_etf_downloader.py"], cwd=cwd)
            except RuntimeError as e:
                print(f"[Avertissement] {e}", file=sys.stderr)
                print("[Avertissement] Téléchargement ETF échoué — poursuite avec les CSV existants.", file=sys.stderr)
        else:
            print("\n[Info] Téléchargement ignoré (--skip-download).")

        # ----------------------------------------------------------------
        # Étape 2 — Analyse Macro SPY/QQQ  [TRANSACTIONNEL]
        # ----------------------------------------------------------------
        _banner(2, "Résumé de sentiment macro SPY/QQQ (macro_sentiment_summary.py)")
        _run("Résumé Macro ETF", [PYTHON_EXE, "macro_sentiment_summary.py"], cwd=cwd)

        # ----------------------------------------------------------------
        # Étape 3 — Analyse Single-Stock & export CSV  [TRANSACTIONNEL]
        # ----------------------------------------------------------------
        _banner(3, "Analyse Single-Stock & Murs (wall_analysis.py)")
        _run("Analyse Single-Stock", [PYTHON_EXE, "wall_analysis.py"], cwd=cwd)

        # ----------------------------------------------------------------
        # Étape 4 — Synthèse de la prime ETF et actions  [TRANSACTIONNEL]
        # ----------------------------------------------------------------
        # Collecte en direct sur OptionCharts (spot, IV/HV, OI par strike,
        # gamma flip) : un titre en echec est ecarte, seul un echec global
        # (login, univers vide, aucun titre collecte) fait echouer l'etape.
        _banner(4, "Synthèse de la prime ETF et actions (premium_synthesis.py)")
        _run("Synthèse prime ETF/actions", [PYTHON_EXE, "premium_synthesis.py"], cwd=cwd)

        # ----------------------------------------------------------------
        # Étape 5 — Rapport de décision LLM + PDF  [TRANSACTIONNEL]
        # ----------------------------------------------------------------
        if ENABLE_DECISION_REPORT:
            _banner(5, "Rapport de décision LLM (generate_report.py → decision.md + decision.pdf)")

            # Verify required inputs exist before spending API credits.
            for required in (paths.SHORTLIST_CSV, paths.MACRO_SUMMARY_CSV):
                if not required.exists():
                    raise RuntimeError(
                        f"Fichier requis introuvable pour l'étape LLM : {paths.relative(required)}"
                    )

            # Aucun chemin passe en argument : generate_report.py tire ses valeurs
            # par defaut de paths.py, ce qui evite d'encoder les memes chemins ici.
            _run("Rapport de décision LLM", [PYTHON_EXE, "generate_report.py"], cwd=cwd)
        else:
            print("\n[Info] Étape 5 (rapport de décision LLM) désactivée — ENABLE_DECISION_REPORT=False.")

    except RuntimeError as exc:
        # ----------------------------------------------------------------
        # Échec transactionnel : rollback de tous les artefacts
        # ----------------------------------------------------------------
        print(f"\n{'!' * 70}", file=sys.stderr)
        print(f"  ÉCHEC TRANSACTIONNEL : {exc}", file=sys.stderr)
        print(f"{'!' * 70}", file=sys.stderr)
        _rollback(backup_dir)
        sys.exit(1)

    # ----------------------------------------------------------------
    # Étape 6 — Archivage historique  [HORS TRANSACTION]
    # ----------------------------------------------------------------
    # Un echec ici ne remet pas en cause les sorties du jour, deja valides :
    # erreur visible, pas de rollback. Avec --skip-download, les entrees sont
    # celles du run precedent, deja archivees : pas de doublon d'instantane.
    if args.skip_download:
        print("\n[Info] Archivage historique ignoré (--skip-download).")
    else:
        _banner(6, "Archivage historique (history_archiver.py → history/)")
        try:
            import history_archiver
            history_archiver.archive_run(run_ts)
        except Exception as exc:
            print(f"\n[ERREUR] Archivage historique échoué : {exc}", file=sys.stderr)

    # ----------------------------------------------------------------
    # Succès : nettoyer la sauvegarde temporaire
    # ----------------------------------------------------------------
    try:
        shutil.rmtree(backup_dir)
    except Exception:
        pass

    total_elapsed = time.time() - pipeline_start
    print("\n" + "=" * 70)
    print("  WORKFLOW COMPLET TERMINÉ AVEC SUCCÈS")
    print(f"  Durée totale : {total_elapsed:.1f} secondes")
    print(f"  Livrables générés dans {paths.relative(paths.OUTPUTS_DIR)}/ :")
    print("    • macro_sentiment_summary.csv  (Sentiment SPY/QQQ par horizon, multi-blocs)")
    print("    • shortlist_actionable.csv     (Murs d'options single-stock)")
    print("    • wall_analysis_output.xlsx    (Rapport Excel détaillé)")
    print("    • etf_premium_synthesis.xlsx   (Prime ETF : vendre / acheter / ne rien faire)")
    print("    • stock_premium_synthesis.xlsx (Prime actions : vendre / acheter / ne rien faire)")
    if ENABLE_DECISION_REPORT:
        print("    • decision.md                  (Rapport de décision LLM - Markdown)")
        print("    • decision.pdf                 (Rapport de décision LLM - PDF A4 paysage)")
    else:
        print("    (decision.md / decision.pdf non générés — étape 5 désactivée)")
    print("=" * 70 + "\n")


if __name__ == "__main__":
    main()
