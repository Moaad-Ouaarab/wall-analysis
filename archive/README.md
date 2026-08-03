# archive/ — code et artefacts supersédés

**Ce dossier est gelé.** Rien ici n'est refactoré, testé ou maintenu, et rien
ici n'importe `paths.py` : les modules archivés gardent leurs chemins relatifs
d'origine et s'exécutent depuis la racine du dépôt (`py archive/<module>.py`).
Le pipeline actif (`run_pipeline.py`) ne référence aucun de ces fichiers.

| Fichier | Remplacé par | Raison |
|---|---|---|
| `macro_wall_analysis_legacy.py` | `macro_sentiment_summary.py` | Refonte du volet ETF : abandon de la logique de murs (rayon 3 EM, camps ATTAQUE/DEFENSE, seuils en percentiles). Seul producteur de `macro_aggregated.csv` / `macro_composite.csv`. |
| `wall_verdict_decision.py` | `generate_report.py` | Moteur de décision programmatique. Lisait `macro_aggregated.csv` (schéma hérité) ; n'était plus atteignable que par du code mort dans `wall_analysis.py`. |
| `outputs/*` | `outputs/` à la racine | Artefacts produits par les deux modules ci-dessus, ou versions `_v1` antérieures. |
| `sql/proc.sql`, `sql/proq2.sql` | `proc_v5.sql` (racine) | Générations antérieures de la référence SAS. `proc_v5.sql` reste à la racine : c'est la référence vivante de `wall_analysis.py`. |
| `IMPLEMENTATION_PROMPT.md` | — | Spécification ponctuelle ayant servi à écrire `wall_verdict_decision.py`. |
| `wall-verdict-decision_v0.skill` | `wall-verdict-decision.skill` (racine) | Doublon ; l'archive extraite dans `skill_extracted/` correspond au fichier sans suffixe. |

## Pourquoi garder tout ça

`macro_wall_analysis_legacy.py` est le chemin de retour arrière : lui seul
reproduit l'ancien `macro_aggregated.csv` si la nouvelle chaîne ETF doit être
comparée à l'ancienne. `wall_verdict_decision.py` reste la seule voie de
décision sans appel API. Les deux restent exécutables tels quels ; ils ne sont
simplement plus branchés.
