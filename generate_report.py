import os
import sys
import time
import argparse
import pandas as pd

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5")

SYSTEM_PROMPT = """Tu es analyste quantitatif spécialisé en flux d'options sur indices.
Tu produis des notes de marché institutionnelles, factuelles et non spéculatives.

RÈGLES DE FORMAT — IMPÉRATIVES :
- Le rapport tient sur UNE PAGE maximum (350 mots absolus, jamais plus).
- EXCLUSIVEMENT des bullet points. Aucun paragraphe narratif.
- Chaque bullet fait une ligne, deux au maximum.
- Toute affirmation est ancrée sur un chiffre du tableau fourni.
- Aucun conseil d'investissement, aucune recommandation d'achat ou de vente.
- Langue : français.

GRILLE D'INTERPRÉTATION :
- ratio A/D > 1,5 : pression directionnelle offensive
- ratio A/D 0,8-1,5 : équilibre / attentisme
- ratio A/D < 0,8 : dominance défensive (couverture)
- CALL_WALL = résistance gamma (plafond) ; PUT_WALL = support gamma (plancher)
- wall_score élevé = ancrage difficile à franchir
- wall_dte <= 5 : pin risk immédiat, pression physique sur le prix
- Un verdict BULL avec camp DEFENSE se lit "bull défensif" : maintien des
  niveaux par la couverture, non par une dynamique acheteuse.

STRUCTURE OBLIGATOIRE :
# SENTIMENT OPTIONS — SPY & QQQ | {date}

## Synthèse
- Biais global : ...
- Signal le plus lisible : ...
- Risque principal : ...

## SPY
- COURT (0-5j) : verdict | conviction | ratio A/D | mur clé
- MOYEN (6-20j) : ...
- LONG (21-60j) : ...

## QQQ
- (même structure)

## Niveaux de surveillance
- 2 à 4 bullets : strikes des murs les plus forts + implication

## Divergences
- 1 à 3 bullets : cross-ticker et structure par terme
"""


def build_user_prompt(agg_md, comp_md, date_str):
    return f"""Date d'analyse : {date_str}

TABLEAU AGRÉGÉ (6 lignes — un groupe ticker x horizon par ligne) :
{agg_md}

INDICATEURS COMPOSITES :
{comp_md}

Produis le rapport en respectant strictement la structure et la limite d'une page."""


def main():
    p = argparse.ArgumentParser(description="Générateur de rapport options-flow via l'API Claude")
    p.add_argument("--agg", required=True, help="Chemin du CSV macro_aggregated.csv")
    p.add_argument("--composite", required=True, help="Chemin du CSV macro_composite.csv")
    p.add_argument("--out", default="rapport.md", help="Fichier markdown de sortie")
    p.add_argument("--date", default=None, help="Date d'analyse (ex: DD/MM/YYYY)")
    args = p.parse_args()

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("[Erreur] La clé d'API ANTHROPIC_API_KEY n'est pas définie dans les variables d'environnement.", file=sys.stderr)
        print("Veuillez la définir via `set ANTHROPIC_API_KEY=your_key` (Windows) ou `$env:ANTHROPIC_API_KEY=\"your_key\"` (PowerShell).", file=sys.stderr)
        sys.exit(1)

    try:
        import anthropic
    except ImportError:
        print("[Erreur] Le module 'anthropic' n'est pas installé dans l'environnement Python.", file=sys.stderr)
        print("Installez-le avec `pip install anthropic>=0.40 tabulate`.", file=sys.stderr)
        sys.exit(1)

    try:
        agg = pd.read_csv(args.agg, sep=";", decimal=",")
    except Exception as e:
        print(f"[Erreur] Impossible de lire le fichier agrégé '{args.agg}': {e}", file=sys.stderr)
        sys.exit(1)

    try:
        comp = pd.read_csv(args.composite, sep=";", decimal=",")
    except Exception as e:
        print(f"[Erreur] Impossible de lire le fichier composite '{args.composite}': {e}", file=sys.stderr)
        sys.exit(1)

    date_str = args.date or pd.Timestamp.today().strftime("%d/%m/%Y")

    client = anthropic.Anthropic(api_key=api_key)

    user_prompt = build_user_prompt(
        agg.to_markdown(index=False),
        comp.to_markdown(index=False),
        date_str,
    )

    max_retries = 1
    resp = None
    for attempt in range(max_retries + 1):
        try:
            resp = client.messages.create(
                model=MODEL,
                max_tokens=1200,
                temperature=0.2,
                system=SYSTEM_PROMPT.format(date=date_str),
                messages=[{
                    "role": "user",
                    "content": user_prompt,
                }],
            )
            break
        except (anthropic.APIError, anthropic.RateLimitError, anthropic.APIConnectionError) as e:
            if attempt < max_retries:
                print(f"[Avertissement] Erreur API Anthropic ({e}). Retry dans 2 secondes...", file=sys.stderr)
                time.sleep(2)
            else:
                print(f"[Erreur] Échec de l'appel API Anthropic après retry : {e}", file=sys.stderr)
                sys.exit(1)

    if resp is None:
        sys.exit(1)

    texte = "".join(b.text for b in resp.content if b.type == "text")

    try:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(texte)
    except Exception as e:
        print(f"[Erreur] Impossible d'écrire dans '{args.out}': {e}", file=sys.stderr)

    print(texte)
    print(f"\n[OK] Rapport écrit dans {args.out}")
    print(f"[Tokens] in={resp.usage.input_tokens} out={resp.usage.output_tokens}")


if __name__ == "__main__":
    main()
