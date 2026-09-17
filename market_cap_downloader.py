"""
market_cap_downloader.py — capitalisation boursiere des actions.

Source : export CSV unique de companiesmarketcap.com (~11 000 societes, en
USD). Yahoo Finance (yfinance) est inutilisable depuis le reseau de
l'entreprise : API query1/query2 bloquees et proxy TLS. Le dernier
telechargement reussi est conserve dans market_cap.csv et sert de repli si le
site ne repond pas.

Usage manuel (rafraichir market_cap.csv) :  python market_cap_downloader.py
"""

import sys
from datetime import datetime
from io import BytesIO

import pandas as pd
import requests

import paths

SOURCE_URL = "https://companiesmarketcap.com/?download=csv"
OUTPUT_FILE = paths.MARKET_CAP_CSV


def normalize_ticker(series):
    """Cle de rapprochement : BRK.B (OptionCharts) et BRK-B (export) doivent coincider."""
    return series.astype(str).str.strip().str.upper().str.replace(".", "-", regex=False)


def download():
    resp = requests.get(SOURCE_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    resp.raise_for_status()
    df = pd.read_csv(BytesIO(resp.content), encoding_errors="replace")
    df = df.rename(columns={"Symbol": "ticker", "marketcap": "capitalisation"})
    missing = {"ticker", "capitalisation"} - set(df.columns)
    if missing:
        raise ValueError(f"colonnes absentes de l'export : {sorted(missing)}")
    return df


def fetch_market_caps():
    """
    DataFrame (ticker normalise, capitalisation en USD). Ne leve jamais :
    telechargement -> repli sur market_cap.csv -> DataFrame vide.
    """
    try:
        df = download()
        df.to_csv(OUTPUT_FILE, index=False)
    except Exception as e:
        if not OUTPUT_FILE.exists():
            print(f"[warning] Capitalisation indisponible ({e}) et aucun cache {paths.relative(OUTPUT_FILE)}.")
            return pd.DataFrame(columns=["ticker", "capitalisation"])
        cached_on = datetime.fromtimestamp(OUTPUT_FILE.stat().st_mtime).strftime("%Y-%m-%d")
        print(f"[warning] Telechargement de la capitalisation echoue ({e}) : "
              f"repli sur {paths.relative(OUTPUT_FILE)} du {cached_on}.")
        df = pd.read_csv(OUTPUT_FILE)

    # Un meme symbole peut exister sur plusieurs places : les tickers
    # OptionCharts sont des cotations US, on privilegie donc la ligne US.
    if "country" in df.columns:
        df = df.assign(_us=df["country"].eq("United States")).sort_values("_us", ascending=False, kind="stable")
    out = pd.DataFrame({
        "ticker": normalize_ticker(df["ticker"]),
        "capitalisation": pd.to_numeric(df["capitalisation"], errors="coerce"),
    })
    return out.dropna(subset=["capitalisation"]).drop_duplicates("ticker").reset_index(drop=True)


def main():
    caps = fetch_market_caps()
    print(f"[ok] {len(caps)} capitalisation(s) disponibles ({paths.relative(OUTPUT_FILE)}).")
    return 0 if len(caps) else 1


if __name__ == "__main__":
    sys.exit(main())
