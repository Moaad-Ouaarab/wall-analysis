"""
_common.py — socle partage des suites de tests.

Deux roles :

1. **Bootstrap du chemin d'import.** Les modules de production vivent a la
   racine du depot ; ce fichier l'ajoute a sys.path a l'import, pour que
   `import macro_sentiment_summary` fonctionne aussi bien via
   `py tests/test_x.py` que via `py tests/run_all.py` ou `py <module>.py --test`.

2. **Collecteur de resultats.** Chaque suite avait sa propre fonction `check()`
   imbriquee, avec des compteurs `nonlocal` et des signatures divergentes.
   `Results` les remplace : meme surface d'appel `check(nom, condition, detail)`,
   mais les compteurs appartiennent a l'objet, ce qui permet d'agreger
   plusieurs suites dans un seul runner.

Les tests ne dependent d'aucun framework externe : ils s'executent avec le seul
interpreteur, comme avant.
"""

import os
import sys
import traceback

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

WIDTH = 66


class Results:
    """Compteur de tests : affiche au fil de l'eau, totalise a la fin."""

    def __init__(self, title):
        self.title = title
        self.passed = 0
        self.failed = 0
        self.skipped = 0
        print("=" * WIDTH)
        print(title)
        print("=" * WIDTH)

    def section(self, label):
        """Entete d'un groupe de tests."""
        print(f"\n--- {label} ---")

    def check(self, name, condition, detail=""):
        """Verifier une condition. Signature identique aux anciens check()."""
        if condition:
            print(f"  [PASS] {name}")
            self.passed += 1
        else:
            print(f"  [FAIL] {name} -- {detail}")
            self.failed += 1
        return bool(condition)

    def fail(self, name, exc, show_traceback=True):
        """Signaler une exception comme un echec, sans repeter le boilerplate."""
        print(f"  [FAIL] {name} -- {exc}")
        self.failed += 1
        if show_traceback:
            traceback.print_exc()

    def skip(self, name, reason):
        """
        Test non execute. Compte explicitement : un test saute silencieusement
        laissait auparavant le total inchange et passait donc inapercu.
        """
        print(f"  [SKIP] {name} -- {reason}")
        self.skipped += 1

    def summary(self):
        """Afficher le total. Retourne True si aucun echec."""
        line = f"Resultat : {self.passed} reussis, {self.failed} echoues"
        if self.skipped:
            line += f", {self.skipped} ignores"
        print("\n" + "=" * WIDTH)
        print(line)
        print("=" * WIDTH)
        return self.failed == 0
