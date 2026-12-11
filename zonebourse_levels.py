"""
zonebourse_levels.py — supports, resistances et tendances Zonebourse des titres retenus.

Zonebourse refuse les acces programmatiques (protection anti-robots, HTTP 403) :
ce module ne telecharge rien, les pages sont affichees par l'utilisateur dans
son navigateur. Deroule quotidien, pour les titres classes PRIME A VENDRE /
PRIME A ACHETER par premium_synthesis.py :

  1. python zonebourse_levels.py --open   ouvre un onglet par titre manquant ;
  2. sur chaque page Graphiques, clic sur le favori "Export Zonebourse"
     (tools/zonebourse_export.js ; ligne a coller : --bookmarklet), qui
     telecharge zonebourse_<TICKER>_<date>.json ;
  3. python zonebourse_levels.py          recupere ces exports dans
     Telechargements (ou les pages enregistrees en Ctrl+S sous
     zonebourse_pages/<TICKER>.html) et extrait le tableau "Tendances analyse
     technique" : tendance, support et resistance a court, moyen et long terme.

Il :
  - remplit l'onglet Technique des deux classeurs de synthese (ETF, actions),
    qui confronte ces niveaux aux murs d'options (confluence) ;
  - ecrit outputs/technical_levels.csv ;
  - l'archive dans history/tables/output/technical_levels/, rattache au
    dernier instantane du jour.

Usage : python zonebourse_levels.py [--open | --bookmarklet]   (apres le run du matin)
"""

import argparse
import json
import os
import re
import shutil
import sys
import time
import webbrowser
import zipfile
from datetime import date, datetime
from html import unescape
from pathlib import Path
from urllib.parse import quote

import pandas as pd
from openpyxl import load_workbook
from openpyxl.formatting.rule import CellIsRule, FormulaRule

import history_archiver
import paths
import premium_synthesis as ps

SHEET = "Technique"
TABLE_ID = "trendsTable"
HORIZONS = (("ct", "Court Terme"), ("mt", "Moyen Terme"), ("lt", "Long Terme"))
ROW_LABELS = {"Tendance": "trend", "Résistance": "resistance", "Ecart / Rés.": "gap_res",
              "Ecart / Supp.": "gap_sup", "Support": "support"}
CONFLUENCE_PCT = 0.02  # mur d'options a moins de 2 % d'un support / d'une resistance
SELECTED = (ps.SELL, ps.BUY)
SEARCH_URL = "https://www.zonebourse.com/recherche/?q={}"
OUTPUT_TABLE = "technical_levels"
EXPORT_GLOB = "zonebourse_*.json"   # exports du favori "Export Zonebourse"
BOOKMARKLET_JS = paths.ROOT / "tools" / "zonebourse_export.js"

# Mise en page de l'onglet Technique
HEADER_ROW, FIRST_ROW = 5, 6
COLUMNS = [
    ("Ticker", 8), ("Classement", 17), ("Spot ($)", 10), ("Page Zonebourse", 16), ("Statut page", 16),
    ("Tendance CT", 11), ("Tendance MT", 11), ("Tendance LT", 11),
    ("Support CT", 10), ("Support MT", 10), ("Support LT", 10),
    ("Résistance CT", 11), ("Résistance MT", 11), ("Résistance LT", 11),
    ("Put wall 1M", 10), ("Support le plus proche", 11), ("Écart put wall / support", 11), ("Confluence put", 12),
    ("Call wall 1M", 10), ("Résistance la plus proche", 11), ("Écart call wall / résistance", 11), ("Confluence call", 12),
    ("Alerte tendance CT", 36),
]
VALUE_COLS = {f"{kind}_{h}": col for col, (kind, h) in enumerate(
    [("trend", h) for h, _ in HORIZONS] + [("support", h) for h, _ in HORIZONS] + [("resistance", h) for h, _ in HORIZONS],
    start=6)}
STATUS_COL = 5


# ---------------------------------------------------------------------------
# Lecture des pages
# ---------------------------------------------------------------------------

def parse_fr_number(text):
    """'354,97' -> 354.97 ; '-2,05 %' -> -0.0205 ; '' -> None."""
    t = unescape(text).replace("\xa0", " ").replace(" ", " ").strip()
    if not t or t in {"-", "—"}:
        return None
    is_pct = t.endswith("%")
    t = t.rstrip("%").replace(" ", "").replace("+", "").replace(",", ".")
    value = float(t)
    return value / 100 if is_pct else value


def _cells(row_html):
    return [re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", c))).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S)]


def parse_technical_table(html):
    """
    Tableau "Tendances analyse technique" -> {trend_ct, support_ct, resistance_ct,
    gap_res_ct, gap_sup_ct, ... mt, ... lt}. Leve ValueError si le tableau manque.
    """
    start = html.find(f'id="{TABLE_ID}"')
    if start < 0:
        raise ValueError("tableau « Tendances analyse technique » absent de la page")
    end = html.find("</table>", start)
    rows = [_cells(r) for r in re.findall(r"<tr[^>]*>(.*?)</tr>", html[start:end], re.S)]
    header = next((r for r in rows if "Court Terme" in r), None)
    if header is None:
        raise ValueError("en-tetes Court / Moyen / Long Terme introuvables")
    order = [next(k for k, label in HORIZONS if label == h) for h in header if h]
    out = {}
    for row in rows:
        kind = ROW_LABELS.get(row[0]) if row else None
        if kind is None:
            continue
        for h, raw in zip(order, row[1:]):
            out[f"{kind}_{h}"] = raw if kind == "trend" else parse_fr_number(raw)
    missing = [f"{k}_{h}" for k in ROW_LABELS.values() for h, _ in HORIZONS if f"{k}_{h}" not in out]
    if missing:
        raise ValueError(f"valeurs manquantes dans le tableau : {missing}")
    return out


def saved_from_url(html):
    """URL d'origine inscrite par le navigateur dans une page enregistree."""
    match = re.search(r"saved from url=\(\d+\)(\S+?)\s*-->", html[:2000])
    return match.group(1) if match else None


def load_urls(csv_path=None):
    path = Path(csv_path or paths.ZONEBOURSE_URLS_CSV)
    if not path.exists():
        return {}
    df = pd.read_csv(path, dtype=str).dropna()
    return dict(zip(df["ticker"].str.strip().str.upper(), df["url"].str.strip()))


def save_urls(urls, csv_path=None):
    path = Path(csv_path or paths.ZONEBOURSE_URLS_CSV)
    pd.DataFrame(sorted(urls.items()), columns=["ticker", "url"]).to_csv(path, index=False)


US_EXCHANGES = ("Nasdaq", "NYSE", "NYSE Arca", "NYSE American", "Cboe BZX", "BATS")


def resolve_search_page(html, ticker):
    """
    Page de resultats de recherche Zonebourse -> URL "graphiques" du titre, ou None.

    Une societe y apparait sous plusieurs cotations (Nasdaq, Xetra, Toronto...) ;
    on retient la ligne dont le ticker est exactement celui cherche, en USD, en
    privilegiant une place americaine.
    """
    candidates = []
    for row in re.findall(r"<tr[^>]*>(?:(?!</tr>).)*?/cours/(?:action|etf)/(?:(?!</tr>).)*</tr>", html, re.S):
        tokens = [unescape(s).replace("\xa0", " ").strip() for s in re.split(r"<[^>]+>", row)]
        tokens = [t for t in tokens if t]
        if ticker in tokens and "USD" in tokens:
            link = re.search(r"/cours/(action|etf)/([A-Za-z0-9-]+-\d+)/", row)
            us = any(t in US_EXCHANGES for t in tokens)
            candidates.append((not us, f"https://www.zonebourse.com/cours/{link.group(1)}/{link.group(2)}/graphiques/"))
    return min(candidates)[1] if candidates else None


def page_url(ticker, urls):
    return urls.get(ticker) or SEARCH_URL.format(quote(ticker))


def _load_page(page):
    """
    Fichier de zonebourse_pages/ -> (ticker du nom de fichier ou de l'export, date, html, url d'origine).

    Deux formats : la page enregistree par le navigateur (<TICKER>.html, date =
    date du fichier) et l'export du favori (zonebourse_<TICKER>_<date>.json,
    date = exported_at, html = tableau seul).
    """
    if page.suffix == ".json":
        data = json.loads(page.read_text(encoding="utf-8"))
        return (str(data["ticker"]).upper(), date.fromisoformat(data["exported_at"][:10]),
                data.get("table_html", ""), data.get("url"))
    html = page.read_text(encoding="utf-8", errors="replace")
    return page.stem.upper(), datetime.fromtimestamp(page.stat().st_mtime).date(), html, saved_from_url(html)


def read_pages(tickers, urls, today, pages_dir=None):
    """
    Pages enregistrees et exports du favori des tickers demandes -> (niveaux, statuts, URLs apprises).

    Le titre est identifie par le nom de fichier (<TICKER>.html) ou le ticker de
    l'export, a defaut par l'URL d'origine croisee avec zonebourse_urls.csv.
    Seuls les fichiers du jour sont retenus ; pour un meme titre, le plus
    recent l'emporte, et un fichier sans tableau n'efface jamais un tableau
    deja lu. Une page de resultats de recherche donne l'URL "graphiques" du
    titre ; un export donne directement la sienne : toutes deux sont renvoyees
    dans les URLs apprises.
    """
    pages_dir = Path(pages_dir or paths.ZONEBOURSE_PAGES_DIR)
    by_url = {u.rstrip("/"): t for t, u in urls.items()}
    levels, statuses, learned = {}, {t: "page manquante" for t in tickers}, {}
    files = ([f for f in pages_dir.glob("*") if f.is_file() and f.suffix in (".html", ".htm", ".json")]
             if pages_dir.exists() else [])
    for page in sorted(files, key=lambda f: f.stat().st_mtime):
        try:
            ticker, saved_on, html, origin = _load_page(page)
        except (ValueError, KeyError) as e:
            print(f"[warning] {page.name} ignore : {e}")
            continue
        if ticker not in statuses:
            ticker = by_url.get((origin or "").rstrip("/"), ticker)
        if ticker not in statuses:
            continue  # page d'un titre non retenu aujourd'hui
        if "/recherche/" in (origin or ""):
            found = resolve_search_page(html, ticker)
            if found:
                learned[ticker] = found
            if ticker not in levels:
                statuses[ticker] = ("page de recherche : URL trouvée, exporter la page Graphiques" if found
                                    else "page de recherche : cotation US introuvable, ajouter l'URL à la main")
            continue
        if saved_on != today:
            if ticker not in levels:
                statuses[ticker] = f"page périmée ({saved_on:%d/%m})"
            continue
        try:
            levels[ticker] = parse_technical_table(html)
            statuses[ticker] = f"OK ({saved_on:%d/%m})"
            if origin and "/graphiques/" in origin:
                learned[ticker] = origin
        except ValueError as e:
            if ticker not in levels:
                statuses[ticker] = f"page illisible : {e}"
    return levels, statuses, learned


def downloads_dir():
    """Dossier ou le navigateur depose les exports du favori."""
    return Path(os.environ.get("ZONEBOURSE_DOWNLOADS_DIR") or Path.home() / "Downloads")


def import_exports(today, src_dir=None, dest_dir=None):
    """
    Deplacer les exports du jour du favori (zonebourse_*.json) de Telechargements
    vers zonebourse_pages/. Les exports d'un autre jour restent en place.
    Retourne (deplaces, ignores).
    """
    src, dest = Path(src_dir or downloads_dir()), Path(dest_dir or paths.ZONEBOURSE_PAGES_DIR)
    moved, skipped = [], []
    for f in sorted(src.glob(EXPORT_GLOB)) if src.exists() else []:
        try:
            exported = json.loads(f.read_text(encoding="utf-8"))["exported_at"][:10]
        except (ValueError, KeyError):
            skipped.append(f.name)
            continue
        if exported != today.isoformat():
            skipped.append(f.name)
            continue
        dest.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), str(dest / f.name))
        moved.append(f.name)
    return moved, skipped


def open_pages(tickers, urls, statuses, opener=webbrowser.open_new_tab, pause=1.0):
    """Ouvrir dans le navigateur la page de chaque titre sans tableau valide du jour."""
    opened = []
    for t in tickers:
        if statuses.get(t, "").startswith("OK"):
            continue
        opener(page_url(t, urls))
        opened.append(t)
        if pause:
            time.sleep(pause)
    return opened


def bookmarklet(js_path=None):
    """Ligne javascript:... du favori, a partir du source lisible tools/zonebourse_export.js."""
    code = Path(js_path or BOOKMARKLET_JS).read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/", " ", code, flags=re.S)                 # commentaires bloc
    code = "\n".join(line for line in code.splitlines() if not line.strip().startswith("//"))
    code = re.sub(r"\s+", " ", code).strip()
    return "javascript:" + quote(code, safe=" ()[]{};,.:=!&|'\"+-*/<>?^~_$")


# ---------------------------------------------------------------------------
# Confrontation aux murs (miroir Python des formules de l'onglet)
# ---------------------------------------------------------------------------

def nearest_level(levels, wall):
    """Niveau (parmi CT/MT/LT) le plus proche du mur ; None si incomplet."""
    if wall is None or pd.isna(wall) or any(v is None for v in levels):
        return None
    return min(levels, key=lambda v: abs(v - wall))


def confluence(wall, level, threshold=CONFLUENCE_PCT):
    """(ecart relatif mur / niveau, 'Confluence' | '—' | None)."""
    if level is None or wall is None or pd.isna(wall):
        return None, None
    gap = wall / level - 1
    return gap, ("Confluence" if abs(gap) <= threshold else "—")


def trend_alert(trend_ct):
    t = (trend_ct or "").lower()
    if t.startswith("bais"):
        return "Prudence côté put : tendance CT baissière"
    if t.startswith("haus"):
        return "Prudence côté call : tendance CT haussière"
    return ""


# ---------------------------------------------------------------------------
# Onglet Technique
# ---------------------------------------------------------------------------

def build_technical_sheet(wb, selected, urls):
    """
    (Re)creer l'onglet Technique : une ligne par (ticker, classement) retenu,
    lien Zonebourse, cellules de valeurs vides (remplies par fill_technical_sheet)
    et formules de confrontation aux murs (lus dans l'onglet Donnees).
    """
    if SHEET in wb.sheetnames:
        del wb[SHEET]
    ws = wb.create_sheet(SHEET, index=1)
    ps._title(ws, "Technique : supports, résistances et tendances Zonebourse",
              "Ouvrir chaque lien, enregistrer la page (Ctrl+S, « Page Web, complète ») sous "
              "zonebourse_pages/<TICKER>.html, puis lancer : python zonebourse_levels.py")
    ps._put(ws, 3, 1, "Seuil de confluence", ps.F_TEXT)
    ps._put(ws, 3, 2, CONFLUENCE_PCT, ps.F_INPUT, ps.FMT_PCT).fill = ps.FILL_PARAM
    ps._put(ws, 3, 3, "Mur d'options à moins de ce % d'un support / d'une résistance : les deux niveaux se renforcent.",
            ps.F_TEXT)
    ps._header(ws, HEADER_ROW, [c for c, _ in COLUMNS], [w for _, w in COLUMNS])

    def look(col, i):
        return f"INDEX(Donnees!${col}:${col},MATCH($A{i},Donnees!$A:$A,0))"

    if not selected:
        ws.cell(row=FIRST_ROW, column=1, value="Aucun titre classé à vendre ou à acheter aujourd'hui.").font = ps.F_TEXT
        return ws
    for k, (ticker, classement) in enumerate(selected):
        i = FIRST_ROW + k
        ps._put(ws, i, 1, ticker, ps.F_INPUT)
        ps._put(ws, i, 2, classement, ps.F_INPUT)
        ps._put(ws, i, 3, f"={look('D', i)}", ps.F_LINK, ps.FMT_USD)
        link = ps._put(ws, i, 4, _link_formula(ticker, urls), ps.F_LINK)
        link.font = ps.Font(name=ps.ARIAL, size=10, color="0563C1", underline="single")
        ps._put(ws, i, STATUS_COL, "page manquante", ps.F_INPUT)
        for col in VALUE_COLS.values():
            ps._put(ws, i, col, None, ps.F_INPUT, None if col <= 8 else ps.FMT_USD)
        for base, wall_col, lo in ((15, "M", "I"), (19, "S", "L")):  # put : supports I-K ; call : resistances L-N
            W, N, G = (ps.get_column_letter(base + n) for n in range(3))
            a, b, c = lo, chr(ord(lo) + 1), chr(ord(lo) + 2)
            ps._put(ws, i, base, f"={look(wall_col, i)}", ps.F_LINK, ps.FMT_USD)
            ps._put(ws, i, base + 1,
                    f'=IF(OR(NOT(ISNUMBER({W}{i})),COUNT({a}{i}:{c}{i})<3),"",'
                    f'IF(AND(ABS({a}{i}-{W}{i})<=ABS({b}{i}-{W}{i}),ABS({a}{i}-{W}{i})<=ABS({c}{i}-{W}{i})),{a}{i},'
                    f'IF(ABS({b}{i}-{W}{i})<=ABS({c}{i}-{W}{i}),{b}{i},{c}{i})))', ps.F_FORMULA, ps.FMT_USD)
            ps._put(ws, i, base + 2, f'=IF({N}{i}="","",{W}{i}/{N}{i}-1)', ps.F_FORMULA, ps.FMT_PCT)
            ps._put(ws, i, base + 3, f'=IF({G}{i}="","",IF(ABS({G}{i})<=$B$3,"Confluence","—"))', ps.F_FORMULA)
        ps._put(ws, i, 23, f'=IF(LEFT(F{i},4)="Bais","Prudence côté put : tendance CT baissière",'
                           f'IF(LEFT(F{i},4)="Haus","Prudence côté call : tendance CT haussière",""))', ps.F_FORMULA)
    last = FIRST_ROW + len(selected) - 1
    ps._color_values(ws, f"B{FIRST_ROW}:B{last}", {ps.SELL: ps.FILL_SELL, ps.BUY: ps.FILL_BUY})
    for col in ("R", "V"):
        ps._color_values(ws, f"{col}{FIRST_ROW}:{col}{last}", {"Confluence": ps.FILL_SELL})
    for text, color in (("Haussière", "C6EFCE"), ("Baissière", "F8CBAD"), ("Neutre", "F2F2F2")):
        ws.conditional_formatting.add(f"F{FIRST_ROW}:H{last}", CellIsRule(
            operator="equal", formula=[f'"{text}"'], fill=ps.PatternFill("solid", start_color=color)))
    ws.conditional_formatting.add(f"E{FIRST_ROW}:E{last}", FormulaRule(
        formula=[f'LEFT(E{FIRST_ROW},2)<>"OK"'], fill=ps.FILL_WARN))
    ws.freeze_panes = f"B{FIRST_ROW}"
    ws.auto_filter.ref = f"A{HEADER_ROW}:W{last}"
    return ws


def _link_formula(ticker, urls):
    label = "Graphiques" if ticker in urls else "Rechercher"
    return f'=HYPERLINK("{page_url(ticker, urls)}","{label} {ticker}")'


def fill_technical_sheet(ws, levels, statuses, urls=None):
    """Ecrire valeurs et statut (et, si urls est fourni, le lien a jour) ligne par ticker."""
    i = FIRST_ROW
    while ws.cell(row=i, column=1).value and ws.cell(row=i, column=2).value:
        ticker = ws.cell(row=i, column=1).value
        if urls is not None:
            ws.cell(row=i, column=4).value = _link_formula(ticker, urls)
        ws.cell(row=i, column=STATUS_COL).value = statuses.get(ticker, "page manquante")
        for key, col in VALUE_COLS.items():
            ws.cell(row=i, column=col).value = levels.get(ticker, {}).get(key)
        i += 1


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def selected_tickers(market):
    """[(ticker, classement)] retenus dans la synthese du marche, et le DataFrame complet."""
    csv = ps.MARKETS[market]["csv"]
    if not csv.exists():
        return [], pd.DataFrame()
    df = pd.read_csv(csv)
    keep = df[df["classement"].isin(SELECTED)]
    return list(zip(keep["ticker"], keep["classement"])), df


def build_rows(market, df, selected, levels, statuses):
    rows = []
    for ticker, classement in selected:
        rec = df[df["ticker"] == ticker].iloc[0]
        lv = levels.get(ticker, {})
        row = {"market": market, "ticker": ticker, "classement": classement, "statut_page": statuses.get(ticker),
               "spot": rec["spot"], "put_wall_1m": rec["put_wall_1m"], "call_wall_1m": rec["call_wall_1m"]}
        for h, _ in HORIZONS:
            for kind in ROW_LABELS.values():
                row[f"{kind}_{h}"] = lv.get(f"{kind}_{h}")
        if lv:
            sup = nearest_level([lv[f"support_{h}"] for h, _ in HORIZONS], rec["put_wall_1m"])
            res = nearest_level([lv[f"resistance_{h}"] for h, _ in HORIZONS], rec["call_wall_1m"])
            row["support_proche"], (row["ecart_put_support"], row["confluence_put"]) = sup, confluence(rec["put_wall_1m"], sup)
            row["resistance_proche"], (row["ecart_call_resistance"], row["confluence_call"]) = res, confluence(rec["call_wall_1m"], res)
            row["alerte_tendance"] = trend_alert(lv.get("trend_ct"))
        rows.append(row)
    return rows


def todays_snapshot(today):
    """Meta du dernier instantane archive aujourd'hui (history/raw/<annee>/<date>_HHMM.zip), ou None."""
    folder = paths.history_dir() / "raw" / f"{today:%Y}"
    zips = sorted(folder.glob(f"{today:%Y-%m-%d}_*.zip")) if folder.exists() else []
    if not zips:
        return None
    with zipfile.ZipFile(zips[-1]) as zf:
        manifest = json.loads(zf.read("manifest.json"))
    return {k: manifest[k] for k in ("snapshot_id", "snapshot_ts", "session_date")}


def archive(df, today):
    meta = todays_snapshot(today)
    if meta is None:
        print("[warning] Aucun instantane archive aujourd'hui : niveaux techniques non archives.")
        return
    parts = [history_archiver._with_meta(g.drop(columns="market"), {**meta, "market": m})
             for m, g in df.groupby("market")]
    target = paths.history_dir() / "tables" / "output" / OUTPUT_TABLE / f"{meta['snapshot_id'][:7]}.csv.gz"
    history_archiver._append_partition(target, pd.concat(parts, ignore_index=True), meta["snapshot_id"])
    print(f"[ok] Archive dans l'instantane {meta['snapshot_id']} ({paths.relative(target)})")


def main(argv=None, today=None):
    parser = argparse.ArgumentParser(description="Niveaux techniques Zonebourse des titres retenus.")
    parser.add_argument("--open", action="store_true",
                        help="ouvrir dans le navigateur la page de chaque titre encore sans tableau du jour")
    parser.add_argument("--bookmarklet", action="store_true",
                        help="afficher la ligne javascript:... du favori « Export Zonebourse »")
    args = parser.parse_args(argv)
    if args.bookmarklet:
        print(bookmarklet())
        return []

    today = today or date.today()
    urls = load_urls()
    selection = {m: selected_tickers(m) for m in ps.MARKETS}
    all_tickers = [t for sel, _ in selection.values() for t, _ in sel]
    if not all_tickers:
        print("[info] Aucun titre classe a vendre ou a acheter : rien a faire.")
        return []

    moved, skipped = import_exports(today)
    if moved:
        print(f"[ok] {len(moved)} export(s) du favori recupere(s) dans {downloads_dir()}")
    if skipped:
        print(f"[info] {len(skipped)} export(s) d'un autre jour laisse(s) dans Telechargements : {skipped}")
    levels, statuses, learned = read_pages(all_tickers, urls, today)
    learned = {t: u for t, u in learned.items() if urls.get(t) != u}  # seulement les nouvelles
    if learned:
        urls.update(learned)
        save_urls(urls)
        print(f"[ok] {len(learned)} nouvelle(s) URL(s) Zonebourse ajoutee(s) a "
              f"{paths.relative(paths.ZONEBOURSE_URLS_CSV)} : {sorted(learned)}")

    if args.open:
        opened = open_pages(all_tickers, urls, statuses)
        print(f"[ok] {len(opened)} page(s) ouverte(s) dans le navigateur : {opened}" if opened
              else "[info] Tous les titres ont deja leur tableau du jour.")
        print("Sur chaque page Graphiques : clic sur le favori « Export Zonebourse », "
              "puis relancer : python zonebourse_levels.py")
        return []

    rows = []
    for market, (selected, df) in selection.items():
        rows += build_rows(market, df, selected, levels, statuses)
        # Le classeur du jour est le dernier ecrit : le principal, ou le repli
        # _N.xlsx de la synthese si le principal etait ouvert dans Excel. Il est
        # rempli sur place ; s'il est ouvert, on ne cree pas de copie (une copie
        # de repli deviendrait a son tour "le plus recent" et brouillerait tout).
        target = ps.MARKETS[market]["xlsx"]
        candidates = [p for p in paths.OUTPUTS_DIR.glob(f"{target.stem}*.xlsx") if not p.name.startswith("~$")]
        if not candidates:
            print(f"[warning] {target.name} introuvable : onglet Technique non rempli.")
            continue
        xlsx = max(candidates, key=lambda p: p.stat().st_mtime)
        written_on = datetime.fromtimestamp(xlsx.stat().st_mtime).date()
        if written_on != today:
            print(f"[warning] {xlsx.name} date du {written_on:%d/%m} : pas de classeur du jour pour ce marche.")
        wb = load_workbook(xlsx)
        ws = wb[SHEET] if SHEET in wb.sheetnames else build_technical_sheet(wb, selected, urls)
        fill_technical_sheet(ws, levels, statuses, urls)
        try:
            wb.save(xlsx)
            print(f"[ok] Onglet {SHEET} rempli : {paths.relative(xlsx)}")
        except PermissionError:
            print(f"[ERREUR] {xlsx.name} est ouvert dans Excel : fermez-le puis relancez "
                  f"(les niveaux sont quand meme ecrits dans {paths.TECHNICAL_LEVELS_CSV.name}).")

    df = pd.DataFrame(rows)
    df.to_csv(paths.TECHNICAL_LEVELS_CSV, index=False)
    print(f"[ok] Wrote {paths.relative(paths.TECHNICAL_LEVELS_CSV)}")
    archive(df, today)

    print("\nStatut des pages :")
    for t in all_tickers:
        hint = "" if statuses[t].startswith("OK") else f"  -> {page_url(t, urls)}"
        print(f"  {t:6s} {statuses[t]}{hint}")
    if any(not s.startswith("OK") for s in statuses.values()):
        print("\nPour les titres manquants : python zonebourse_levels.py --open, "
              "puis clic sur le favori « Export Zonebourse » sur chaque page.")
    return rows


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    paths.ensure_outputs()
    main()
