"""
Tests unitaires de zonebourse_levels.py.

Lancer :  py tests/test_zonebourse_levels.py
      ou  py tests/run_all.py

Aucun acces reseau : la page est un extrait fige d'une vraie page Zonebourse
enregistree depuis le navigateur (ALPHABET, 2026-10-07).
Couverture :
  T1  parse_fr_number : decimales a virgule, pourcentages, vide
  T2  parse_technical_table : valeurs de la page GOOGL (identiques a la capture)
  T3  page sans tableau -> ValueError explicite
  T4  saved_from_url / page_url (URL connue ou recherche)
  T5  read_pages : page du jour, page perimee, nom de fichier libre, page illisible, page manquante
  T6  nearest_level / confluence / trend_alert
  T7  build_technical_sheet + fill_technical_sheet : liens, cellules reservees, formules
  T8  page de resultats de recherche : URL de la cotation US apprise et enregistree
  T9  import_exports : exports du favori deplaces de Telechargements, autres jours laisses
  T10 read_pages sur un export JSON (valeurs, URL apprise)
  T11 priorite : une page sans tableau n'efface pas un tableau deja lu
  T12 open_pages : seuls les titres manquants, URL connue ou recherche
  T13 bookmarklet : ligne javascript: generee depuis tools/zonebourse_export.js
  T14 aller-retour : JSON produit par le favori (Node) relu par Python
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

from openpyxl import Workbook

from _common import Results          # ajoute aussi la racine du depot a sys.path

import zonebourse_levels as zl

FIXTURE = Path(__file__).parent / "fixtures" / "zonebourse_googl_trends.html"
SEARCH_FIXTURE = Path(__file__).parent / "fixtures" / "zonebourse_amzn_search.html"
GOOGL_URL = "https://www.zonebourse.com/cours/action/ALPHABET-INC-24203373/graphiques/"
URLS = {"GOOGL": GOOGL_URL}


def run_tests():
    R = Results("Tests zonebourse_levels.py")
    html = FIXTURE.read_text(encoding="utf-8")

    R.section("T1 parse_fr_number")
    R.check("decimale a virgule", zl.parse_fr_number("    354,97\n") == 354.97)
    R.check("pourcentage negatif", abs(zl.parse_fr_number("-2,05&nbsp;%") + 0.0205) < 1e-12)
    R.check("pourcentage positif avec signe", abs(zl.parse_fr_number("+26,73\xa0%") - 0.2673) < 1e-12)
    R.check("entier sans decimale", zl.parse_fr_number("400,8") == 400.8)
    R.check("vide -> None", zl.parse_fr_number("  ") is None and zl.parse_fr_number("-") is None)

    R.section("T2 parse_technical_table (page GOOGL)")
    v = zl.parse_technical_table(html)
    R.check("tendances CT/MT/LT", (v["trend_ct"], v["trend_mt"], v["trend_lt"]) == ("Neutre",) * 3, v)
    R.check("resistances 354,97 / 402,62 / 400,8",
            (v["resistance_ct"], v["resistance_mt"], v["resistance_lt"]) == (354.97, 402.62, 400.8), v)
    R.check("supports 330,65 / 317,24 / 274,34",
            (v["support_ct"], v["support_mt"], v["support_lt"]) == (330.65, 317.24, 274.34), v)
    R.check("ecarts en fraction", abs(v["gap_res_ct"] + 0.0205) < 1e-12 and abs(v["gap_sup_lt"] - 0.2673) < 1e-12, v)
    R.check("15 valeurs", len(v) == 15, len(v))

    R.section("T3 page sans tableau")
    try:
        zl.parse_technical_table("<html><body>Graphique sans tableau</body></html>")
        R.check("ValueError attendue", False, "aucune exception")
    except ValueError as e:
        R.check("ValueError explicite", "Tendances analyse technique" in str(e), str(e))

    R.section("T4 URLs")
    R.check("saved from url lue", zl.saved_from_url(html) == GOOGL_URL, zl.saved_from_url(html))
    R.check("URL connue", zl.page_url("GOOGL", URLS) == GOOGL_URL)
    R.check("URL inconnue -> recherche", zl.page_url("KWEB", URLS) == "https://www.zonebourse.com/recherche/?q=KWEB")

    R.section("T5 read_pages")
    today = date.today()
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "GOOGL.html").write_text(html, encoding="utf-8")
        old = d / "MSFT.html"
        old.write_text(html, encoding="utf-8")
        past = time.time() - 3 * 86400
        os.utime(old, (past, past))
        (d / "SMH.html").write_text("<html>page tronquee</html>", encoding="utf-8")
        (d / "NOTRETENU.html").write_text(html, encoding="utf-8")
        levels, statuses, _ = zl.read_pages(["GOOGL", "MSFT", "SMH", "KWEB"], URLS, today, d)
        R.check("page du jour lue", statuses["GOOGL"].startswith("OK") and levels["GOOGL"]["support_ct"] == 330.65, statuses)
        R.check("page perimee ignoree", statuses["MSFT"].startswith("page périmée") and "MSFT" not in levels, statuses)
        R.check("page illisible signalee", statuses["SMH"].startswith("page illisible"), statuses)
        R.check("page absente", statuses["KWEB"] == "page manquante", statuses)
        R.check("titre non retenu ignore", "NOTRETENU" not in statuses and "NOTRETENU" not in levels)
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "Alphabet Inc. - Graphiques.html").write_text(html, encoding="utf-8")
        levels, statuses, _ = zl.read_pages(["GOOGL"], URLS, today, d)
        R.check("nom de fichier libre : titre retrouve par l'URL d'origine", statuses["GOOGL"].startswith("OK"), statuses)

    R.section("T8 pages de recherche")
    search = SEARCH_FIXTURE.read_text(encoding="utf-8")
    amzn = "https://www.zonebourse.com/cours/action/AMAZON-COM-INC-12864605/graphiques/"
    R.check("cotation Nasdaq retenue (pas Toronto, pas Swiss Exchange)", zl.resolve_search_page(search, "AMZN") == amzn,
            zl.resolve_search_page(search, "AMZN"))
    R.check("ticker absent des resultats -> None", zl.resolve_search_page(search, "MSFT") is None)
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "AMZN.html").write_text(search, encoding="utf-8")
        levels, statuses, learned = zl.read_pages(["AMZN"], URLS, today, d)
        R.check("page de recherche : URL apprise", learned == {"AMZN": amzn}, learned)
        R.check("page de recherche : statut explicite, pas de valeurs",
                statuses["AMZN"].startswith("page de recherche") and "AMZN" not in levels, statuses)
        csv = d / "urls.csv"
        zl.save_urls({**URLS, **learned}, csv)
        R.check("URL apprise enregistree", zl.load_urls(csv) == {**URLS, "AMZN": amzn}, zl.load_urls(csv))

    R.section("T9 import_exports (favori -> Telechargements -> zonebourse_pages)")
    table = html[html.index('<div id="trendsTable"'):html.index("</table>") + len("</table>")]

    def export(ticker, day, url=GOOGL_URL):
        return json.dumps({"ticker": ticker, "url": url, "exported_at": f"{day}T07:50:03", "table_html": table})

    with tempfile.TemporaryDirectory() as tmp:
        src, dest = Path(tmp) / "dl", Path(tmp) / "pages"
        src.mkdir()
        (src / "zonebourse_GOOGL_20261007.json").write_text(export("GOOGL", today.isoformat()), encoding="utf-8")
        (src / "zonebourse_MSFT_20261001.json").write_text(export("MSFT", "2026-10-01"), encoding="utf-8")
        (src / "autre.json").write_text("{}", encoding="utf-8")
        moved, skipped = zl.import_exports(today, src, dest)
        R.check("export du jour deplace", moved == ["zonebourse_GOOGL_20261007.json"]
                and (dest / moved[0]).exists() and not (src / moved[0]).exists(), (moved, skipped))
        R.check("export d'un autre jour laisse en place", skipped == ["zonebourse_MSFT_20261001.json"]
                and (src / skipped[0]).exists(), skipped)
        R.check("fichier non exporte ignore", (src / "autre.json").exists())

        R.section("T10 read_pages : exports JSON")
        levels, statuses, learned = zl.read_pages(["GOOGL"], {}, today, dest)
        R.check("export lu", statuses["GOOGL"].startswith("OK") and levels["GOOGL"]["resistance_ct"] == 354.97, statuses)
        R.check("URL Graphiques apprise de l'export", learned == {"GOOGL": GOOGL_URL}, learned)

    R.section("T11 priorite entre fichiers d'un meme titre")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        good = d / "GOOGL.html"
        good.write_text(html, encoding="utf-8")
        search = d / "zonebourse_GOOGL_search.html"
        search.write_text(SEARCH_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
        now = time.time()
        os.utime(good, (now - 60, now - 60))   # page valide, plus ancienne
        os.utime(search, (now, now))            # page de recherche, plus recente
        levels, statuses, _ = zl.read_pages(["GOOGL"], URLS, today, d)
        R.check("une page sans tableau n'efface pas un tableau deja lu",
                statuses["GOOGL"].startswith("OK") and "GOOGL" in levels, statuses)

    R.section("T12 open_pages")
    opened_urls = []
    statuses = {"GOOGL": "OK (07/10)", "AMZN": "page manquante", "KWEB": "page de recherche : ..."}
    opened = zl.open_pages(["GOOGL", "AMZN", "KWEB"], {**URLS, "AMZN": "https://z/amzn/graphiques/"}, statuses,
                           opener=opened_urls.append, pause=0)
    R.check("seuls les titres sans tableau sont ouverts", opened == ["AMZN", "KWEB"], opened)
    R.check("URL connue ou recherche", opened_urls == ["https://z/amzn/graphiques/",
                                                       "https://www.zonebourse.com/recherche/?q=KWEB"], opened_urls)

    R.section("T13 bookmarklet")
    bm = zl.bookmarklet()
    R.check("ligne javascript: unique", bm.startswith("javascript:") and "\n" not in bm, bm[:60])
    R.check("commentaires retires, logique presente", "/*" not in bm and "trendsTable" in bm and "zonebourse_" in bm)

    R.section("T14 aller-retour favori (Node) -> Python")
    node = shutil.which("node")
    if node is None:
        R.skip("export Node relu par Python", "node absent")
    else:
        out = subprocess.run([node, str(Path(__file__).parent / "test_zonebourse_export.js")],
                             capture_output=True, text=True, encoding="utf-8")
        R.check("tests Node du favori", out.returncode == 0, out.stdout + out.stderr)
        printed = subprocess.run([node, str(Path(__file__).parent / "test_zonebourse_export.js"), "--print"],
                                 capture_output=True, text=True, encoding="utf-8")
        payload = json.loads(printed.stdout)
        values = zl.parse_technical_table(payload["table_html"])
        R.check("JSON du favori relu : memes valeurs que la capture",
                payload["ticker"] == "GOOGL" and values["support_ct"] == 330.65 and values["resistance_mt"] == 402.62,
                payload["ticker"])

    R.section("T6 confrontation aux murs")
    R.check("niveau le plus proche", zl.nearest_level([330.65, 317.24, 274.34], 320.0) == 317.24)
    R.check("niveau incomplet -> None", zl.nearest_level([330.65, None, 274.34], 320.0) is None)
    R.check("mur absent -> None", zl.nearest_level([1.0, 2.0, 3.0], float("nan")) is None)
    gap, flag = zl.confluence(325.0, 330.65)
    R.check("confluence a 1,7 %", abs(gap - (325 / 330.65 - 1)) < 1e-12 and flag == "Confluence", (gap, flag))
    R.check("pas de confluence a 5 %", zl.confluence(315.0, 330.65)[1] == "—")
    R.check("alerte tendance", (zl.trend_alert("Baissière").startswith("Prudence côté put"),
                                zl.trend_alert("Haussière").startswith("Prudence côté call"),
                                zl.trend_alert("Neutre")) == (True, True, ""))

    R.section("T7 onglet Technique")
    wb = Workbook()
    wb.active.title = "Synthese"
    ws = zl.build_technical_sheet(wb, [("GOOGL", "PRIME À VENDRE"), ("KWEB", "PRIME À VENDRE")], URLS)
    R.check("onglet en 2e position", wb.sheetnames == ["Synthese", "Technique"], wb.sheetnames)
    R.check("lien Graphiques pour une URL connue", GOOGL_URL in ws["D6"].value and "Graphiques GOOGL" in ws["D6"].value,
            ws["D6"].value)
    R.check("lien Rechercher sinon", "recherche/?q=KWEB" in ws["D7"].value and "Rechercher KWEB" in ws["D7"].value,
            ws["D7"].value)
    R.check("statut initial", ws["E6"].value == "page manquante")
    R.check("support le plus proche en formule", "ABS(I6-O6)" in ws["P6"].value, ws["P6"].value)
    R.check("confluence pilotee par le seuil", "$B$3" in ws["R6"].value and ws["B3"].value == zl.CONFLUENCE_PCT)
    R.check("alerte tendance en formule", "Prudence côté put" in ws["W6"].value)
    zl.fill_technical_sheet(ws, {"GOOGL": zl.parse_technical_table(html)}, {"GOOGL": "OK (07/10)"})
    R.check("valeurs ecrites F..N", (ws["F6"].value, ws["I6"].value, ws["N6"].value) == ("Neutre", 330.65, 400.8),
            (ws["F6"].value, ws["I6"].value, ws["N6"].value))
    R.check("statut ecrit", ws["E6"].value == "OK (07/10)")
    R.check("titre sans page laisse vide", ws["F7"].value is None and ws["E7"].value == "page manquante")
    R.check("formules intactes apres remplissage", ws["P6"].value.startswith("=IF("))
    wb2 = Workbook()
    ws2 = zl.build_technical_sheet(wb2, [], URLS)
    R.check("aucun titre retenu -> message", "Aucun titre" in (ws2.cell(row=zl.FIRST_ROW, column=1).value or ""))

    return R.summary()


if __name__ == "__main__":
    sys.exit(0 if run_tests() else 1)
