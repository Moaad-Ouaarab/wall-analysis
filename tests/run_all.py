"""
run_all.py — executer toutes les suites de tests.

    py tests/run_all.py

Code de sortie 0 si tout passe, 1 sinon — utilisable tel quel en CI ou en
pre-commit. Chaque suite reste executable seule (`py tests/test_<module>.py`)
ou via le drapeau --test de son module de production.
"""

import sys

from _common import WIDTH          # ajoute aussi la racine du depot a sys.path

import test_generate_report
import test_macro_sentiment_summary
import test_premium_synthesis
import test_telegram_notifier
import test_zonebourse_levels

SUITES = [
    ("macro_sentiment_summary", test_macro_sentiment_summary.run_tests),
    ("generate_report", test_generate_report.run_tests),
    ("telegram_notifier", test_telegram_notifier.run_tests),
    ("premium_synthesis", test_premium_synthesis.run_tests),
    ("zonebourse_levels", test_zonebourse_levels.run_tests),
]


def main():
    results = []
    for name, run in SUITES:
        print()
        results.append((name, run()))

    print("\n" + "=" * WIDTH)
    print("RECAPITULATIF")
    print("=" * WIDTH)
    for name, ok in results:
        print(f"  {'[OK]  ' if ok else '[ECHEC]'} {name}")

    failed = [name for name, ok in results if not ok]
    print("=" * WIDTH)
    if failed:
        print(f"{len(failed)} suite(s) en echec : {', '.join(failed)}")
        return 1
    print(f"{len(results)} suite(s), tout est vert.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
