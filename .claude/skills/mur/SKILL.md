---
name: mur
description: Construit ou met à jour dans TradingView l'indicateur Pine « Murs <TICKER> » à partir des données d'options d'OptionCharts. Il affiche les call et put walls (open interest et volume) avec leur poids en GEX, le gamma flip de la prochaine mensuelle, le max pain hebdomadaire et le cône de volatilité. Déclencher sur « /mur QQQ », « /mur(NVDA) », « mets à jour les murs de SPY », « actualise les murs », « construis les murs de X dans TradingView ».
argument-hint: <TICKER>   (ex. QQQ, SPY, NVDA)
---

# /mur — murs d'options dans TradingView

Argument : `$ARGUMENTS`. Prends le ticker sous-jacent d'options (lettres seules, en majuscules) dans `QQQ`, `(QQQ)` ou `mur(qqq)`. Sans ticker, demande-le.

Pour le Nasdaq-100, utilise **QQQ** : ses options sont bien plus liquides que celles de NDX. L'indicateur convertit tout seul les niveaux sur un graphique NDX ou sur un CFD US100. Même logique : SPY pour le S&P 500, IWM pour le Russell 2000.

## Étapes

1. **Construire.** Depuis la racine du projet, lance :
   ```
   python .claude/skills/mur/scripts/build_murs.py <TICKER>
   ```
   Le script lit OptionCharts avec le cookie de session `OPTIONCHARTS_COOKIE` du `.env` (lecture seule, environ 20 requêtes, 1 à 3 minutes). Il écrit `.claude/skills/mur/out/murs_<TICKER>.pine` et termine par une ligne `RESULT_JSON:{...}`.
   - `ERREUR_COOKIE` : le cookie a expiré. Explique à l'utilisateur comment le renouveler, puis arrête-toi :
     1. Dans Chrome, connecté à optioncharts.io, ouvrir DevTools (F12), onglet Network, filtre Fetch/XHR.
     2. Ouvrir une requête `/async/...`, onglet Headers, Request Headers, ligne `Cookie:`, clic droit puis Copy value.
     3. Remplacer la ligne `OPTIONCHARTS_COOKIE="..."` dans `.env`. Ne jamais coller ce cookie dans le chat.
   - `ERREUR_TICKER` ou `ERREUR_DONNEES` : signale-le à l'utilisateur sans insister.

2. **Publier dans TradingView** avec le serveur MCP `mcp-tradingview`. Chaque appel compte dans le quota quotidien.
   - Lis le fichier `.pine` en entier et passe son contenu tel quel, sans le modifier.
   - Si `script_id` dans le JSON est renseigné : `mcp-tv-update-pine-script` avec ce `script_id`.
   - Sinon : `mcp-tv-create-pine-script` avec `name` = `script_name`. Enregistre ensuite l'identifiant reçu :
     ```
     python .claude/skills/mur/scripts/build_murs.py --register <TICKER> "<script_id>"
     ```
   - En cas d'erreur de compilation, corrige `scripts/murs_template.pine` (pas seulement le fichier généré), régénère, puis republie.
   - En cas d'erreur réseau (TLS, ECONNREFUSED), réessaie une seule fois.

3. **Répondre en français, brièvement.**
   - Le prix et sa variation, et l'heure des données (`asof`).
   - Un tableau par échéance : call wall et put wall, en strikes et en niveaux d'indice si `index` est renseigné, avec leur GEX en M$ ou Md$.
   - Le gamma flip de la prochaine mensuelle, et si le prix est au-dessus (gamma positif, mouvements amortis) ou en dessous (gamma négatif, mouvements amplifiés).
   - Les murs calculés sur le volume quand ils s'écartent des murs calculés sur l'open interest.
   - Une ou deux remarques utiles : mur le plus lourd, niveau confirmé par les deux mesures, max pain proche de l'échéance.
   - Rappeler : « retire et remets l'indicateur depuis Mes scripts pour voir la mise à jour ».

## Ce que dessine l'indicateur (choix validés par l'utilisateur, ne pas les modifier sans qu'il le demande)
- **Call walls** en vert et **put walls** en rouge, calculés sur l'open interest : un par échéance, en très petits cercles reliés par une ligne, sans texte. La valeur et le GEX du mur s'affichent seulement au survol. Lignes pleines jusqu'à la 4e mensuelle, puis pointillé atténué jusqu'en juin N+1.
- **Murs calculés sur le volume** : mêmes couleurs, plus claires, sur les 3 premières échéances.
- **Gamma flip** : uniquement celui de la prochaine mensuelle, en fine bande orange qui s'arrête à son échéance. Pas de projection sur plusieurs mois.
- **Max pain** : un point par semaine (vendredi, ou jeudi si férié), en violet avec une ligne en tirets.
- **Cône ±1σ** à partir de l'IV 30 jours, en gris très léger, sous tout le reste.
- Ni max pain mensuel, ni tableau récapitulatif, ni étiquettes de texte sur le graphique.

## À savoir
- Les murs calculés sur l'open interest ne changent qu'une fois par jour : l'open interest est publié la nuit. Le volume et le gamma flip bougent pendant la séance.
- Le tableau GEX vient du fragment `/async/options_charts/gamma_exposure` (balises `oc-sortable-th`, paramètre `gamma_exposure_type=open_interest|volume`). Le GEX par strike vient de `chart_exposure_data`.
- `registry.json` associe chaque ticker à son script TradingView. QQQ correspond à l'indicateur historique « Murs NAS100 ».
