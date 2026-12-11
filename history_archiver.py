"""
history_archiver.py — historique des instantanes OptionCharts pour le backtest.

OptionCharts ne fournit que l'instantane courant et les downloaders vident
leurs dossiers a chaque run : sans archivage, rien n'est rejouable. Chaque run
reussi du pipeline est conserve sous deux formes, dans paths.history_dir() :

  raw/<annee>/<snapshot_id>.zip
      stock/*.csv, etf/*.csv (les 10 tables de chaque marche, telles que
      telechargees), wall_analysis_output.xlsx, <marche>_premium/* (classeur,
      synthese et OI par strike de premium_synthesis.py), manifest.json.

  tables/<marche>/<table>/<AAAA-MM>.csv.gz
  tables/output/wall_validation_<marche>/<AAAA-MM>.csv.gz
  tables/output/<marche>_premium_synthesis/<AAAA-MM>.csv.gz
  tables/output/<marche>_premium_oi_by_strike/<AAAA-MM>.csv.gz
      Tables longues pour le backtest : colonnes brutes inchangees ($ , %
      compris), precedees de snapshot_id, snapshot_ts, session_date, market.

Usage backtest :  load_history("options_flow_etf", "etf")
                  load_history("wall_validation", "stock", start="2026-09-01")
                  load_history("etf_premium_synthesis")
                  load_history("stock_premium_oi_by_strike", start="2026-10-01")
                  load_history("technical_levels")   (Zonebourse, via zonebourse_levels.py)
Archivage manuel de l'etat courant :  python history_archiver.py
"""

import hashlib
import json
import os
import sys
import zipfile
from datetime import datetime, time
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

import paths
from wall_analysis import MARKETS

load_dotenv()

META_COLS = ["snapshot_id", "snapshot_ts", "session_date", "market"]
OUTPUT_TABLE = "wall_validation"
# Titre + ligne vide + sous-titre inseres par wall_analysis.apply_formatting.
XLSX_HEADER_ROW = 3

# Sorties de premium_synthesis.py, par marche. Les CSV (deja calcules) sont
# consolides tels quels ; le classeur, qui n'a que des formules sans valeur en
# cache, va seulement dans le zip.
PREMIUM_XLSX = {"etf": paths.ETF_PREMIUM_XLSX, "stock": paths.STOCK_PREMIUM_XLSX}
PREMIUM_TABLES = {
    "etf_premium_synthesis": (paths.ETF_PREMIUM_CSV, "etf"),
    "etf_premium_oi_by_strike": (paths.ETF_PREMIUM_OI_CSV, "etf"),
    "stock_premium_synthesis": (paths.STOCK_PREMIUM_CSV, "stock"),
    "stock_premium_oi_by_strike": (paths.STOCK_PREMIUM_OI_CSV, "stock"),
}


def snapshot_id(run_ts):
    return run_ts.strftime("%Y-%m-%d_%H%M")


def session_date(run_ts):
    """
    Seance US a laquelle se rapporte l'instantane : avant 9h30 a New York, les
    tables refletent la seance precedente ; apres, la seance du jour (ou le
    vendredi si le run tombe un week-end). Jours feries US non geres.
    """
    ny = pd.Timestamp(run_ts).tz_convert("America/New_York")
    day = ny.normalize().tz_localize(None)
    if ny.time() < time(9, 30):
        day = day - pd.offsets.BDay(1)
    else:
        day = pd.offsets.BDay().rollback(day)
    return day.date()


def _latest_output(target, not_before=None):
    """
    Version la plus recente d'une sortie. Un classeur ouvert dans Excel est
    ecrit en _1.xlsx (paths.choose_output_path) : le glob sur le nom couvre ce
    repli. None si absente, ou anterieure a not_before (sortie d'un run precedent).
    """
    candidates = [
        p for p in paths.OUTPUTS_DIR.glob(f"{target.stem}*{target.suffix}")
        if not p.name.startswith("~$")
    ]
    if not candidates:
        return None
    latest = max(candidates, key=lambda p: p.stat().st_mtime)
    if not_before is not None and latest.stat().st_mtime < not_before.timestamp():
        return None
    return latest


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _with_meta(df, meta):
    df = df.copy()
    for col in reversed(META_COLS):
        df.insert(0, col, meta[col])
    return df


def _append_partition(path, df, snap_id):
    """Relire le mois, retirer ce snapshot (idempotence), concatener (union des colonnes), reecrire."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        old = pd.read_csv(path, dtype=str, keep_default_na=False)
        df = pd.concat([old[old["snapshot_id"] != snap_id], df], ignore_index=True)
    tmp = path.with_name(path.name + ".tmp")
    df.to_csv(tmp, index=False, compression="gzip")
    os.replace(tmp, path)


def archive_premium(zf, manifest, meta, not_before=None, markets=None):
    """
    Ajouter les sorties de premium_synthesis.py a un instantane : classeur et
    CSV dans le zip ouvert `zf`, CSV consolides dans tables/output/. Retourne
    le nombre de tables consolidees. `markets` restreint aux marches donnes.
    """
    root = paths.history_dir()
    month = meta["snapshot_id"][:7]
    n_tables = 0
    for market, target in PREMIUM_XLSX.items():
        if markets and market not in markets:
            continue
        xlsx = _latest_output(target, not_before)
        if xlsx is None:
            print(f"[warning] Aucun {target.name} produit par ce run : classeur non archive.")
            continue
        arcname = f"{market}_premium/{target.name}"
        zf.write(xlsx, arcname)
        manifest["files"].append({"path": arcname, "sha256": _sha256(xlsx)})
    for table, (target, market) in PREMIUM_TABLES.items():
        if markets and market not in markets:
            continue
        csv_path = _latest_output(target, not_before)
        if csv_path is None:
            print(f"[warning] Aucun {target.name} produit par ce run : table non archivee.")
            continue
        df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        arcname = f"{market}_premium/{target.name}"
        zf.write(csv_path, arcname)
        manifest["files"].append({"path": arcname, "rows": len(df), "sha256": _sha256(csv_path)})
        part = root / "tables" / "output" / table / f"{month}.csv.gz"
        _append_partition(part, _with_meta(df, {**meta, "market": market}), meta["snapshot_id"])
        n_tables += 1
    return n_tables


def archive_run(run_ts=None, require_fresh_output=True):
    """
    Archiver les tables d'entree des deux marches et le classeur de sortie.

    require_fresh_output : n'archiver le classeur que s'il a ete ecrit apres
    run_ts, pour ne jamais associer aux entrees du jour la sortie d'un run
    precedent.
    """
    run_ts = (run_ts or datetime.now()).astimezone()
    snap_id = snapshot_id(run_ts)
    meta = {
        "snapshot_id": snap_id,
        "snapshot_ts": run_ts.isoformat(timespec="seconds"),
        "session_date": session_date(run_ts).isoformat(),
    }
    month = run_ts.strftime("%Y-%m")
    root = paths.history_dir()

    zip_path = root / "raw" / run_ts.strftime("%Y") / f"{snap_id}.zip"
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = zip_path.with_name(zip_path.name + ".tmp")

    manifest = {**meta, "files": []}
    n_tables = 0
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for market, cfg in MARKETS.items():
            csv_files = sorted(Path(cfg["downloads_dir"]).glob("*.csv"))
            if not csv_files:
                print(f"[warning] Aucun CSV a archiver dans {paths.relative(cfg['downloads_dir'])}")
            for csv_path in csv_files:
                df = pd.read_csv(csv_path, dtype=str, keep_default_na=False, on_bad_lines="skip")
                zf.write(csv_path, f"{market}/{csv_path.name}")
                manifest["files"].append({
                    "path": f"{market}/{csv_path.name}",
                    "rows": len(df), "sha256": _sha256(csv_path),
                })
                part = root / "tables" / market / csv_path.stem / f"{month}.csv.gz"
                _append_partition(part, _with_meta(df, {**meta, "market": market}), snap_id)
                n_tables += 1

        not_before = run_ts if require_fresh_output else None
        xlsx = _latest_output(paths.WALL_XLSX, not_before)
        if xlsx is None:
            print("[warning] Aucun wall_analysis_output.xlsx produit par ce run : sortie non archivee.")
        else:
            zf.write(xlsx, paths.WALL_XLSX.name)
            manifest["files"].append({"path": paths.WALL_XLSX.name, "sha256": _sha256(xlsx)})
            for market, cfg in MARKETS.items():
                sheet = pd.read_excel(xlsx, sheet_name=cfg["sheet_name"], header=XLSX_HEADER_ROW)
                part = root / "tables" / "output" / f"{OUTPUT_TABLE}_{market}" / f"{month}.csv.gz"
                _append_partition(part, _with_meta(sheet, {**meta, "market": market}), snap_id)
                manifest["files"].append({"path": f"{paths.WALL_XLSX.name}#{cfg['sheet_name']}", "rows": len(sheet)})
                n_tables += 1

        n_tables += archive_premium(zf, manifest, meta, not_before)

        zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
    os.replace(tmp_zip, zip_path)

    print(f"[ok] Instantane {snap_id} (seance {meta['session_date']}) : "
          f"{paths.relative(zip_path)} + {n_tables} table(s) consolidee(s)")
    return zip_path


def load_history(table, market=None, start=None, end=None):
    """
    Table longue d'un marche sur une periode (bornes incluses, sur session_date).

    table : nom du CSV source sans extension (ex. "options_flow_stock"),
            "wall_validation" pour l'onglet de sortie du marche, ou une table
            de PREMIUM_TABLES (market inutile : il est dans le nom de la table).
    """
    root = paths.history_dir() / "tables"
    # technical_levels : ecrite par zonebourse_levels.py, rattachee a l'instantane du jour.
    if table in PREMIUM_TABLES or table == "technical_levels":
        folder = root / "output" / table
    elif table == OUTPUT_TABLE:
        folder = root / "output" / f"{OUTPUT_TABLE}_{market}"
    else:
        folder = root / market / table
    parts = sorted(folder.glob("*.csv.gz"))
    if not parts:
        raise FileNotFoundError(f"Aucun historique pour {market}/{table} dans {folder}")
    df = pd.concat((pd.read_csv(p, low_memory=False) for p in parts), ignore_index=True)
    if start is not None:
        df = df[df["session_date"] >= str(pd.Timestamp(start).date())]
    if end is not None:
        df = df[df["session_date"] <= str(pd.Timestamp(end).date())]
    return df.reset_index(drop=True)


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    archive_run(require_fresh_output=False)
