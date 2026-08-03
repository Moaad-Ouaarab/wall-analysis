import pandas as pd
import yfinance as yf
from concurrent.futures import ThreadPoolExecutor, as_completed

import paths

DOWNLOADS_DIR = paths.DOWNLOADS_DIR
OUTPUT_FILE = paths.MARKET_CAP_CSV

def input_file(basename):
    """Resolve an input CSV in the downloads folder, or None if absent."""
    path = DOWNLOADS_DIR / f"{basename}.csv"
    return path if path.exists() else None

def fetch_cap(ticker):
    try:
        stock = yf.Ticker(ticker)
        # Using fast_info first as it is much faster and less prone to rate limiting
        fast_info = getattr(stock, "fast_info", {}) or {}
        cap = fast_info.get("market_cap")
        if cap is None:
            info = getattr(stock, "info", {}) or {}
            cap = info.get("marketCap")
        return {"ticker": ticker, "capitalisation": cap}
    except Exception as e:
        print(f"[warning] Failed to fetch {ticker}: {e}")
        return {"ticker": ticker, "capitalisation": None}

def main():
    latest = input_file("most_active_stock_options")
    if not latest:
        print(f"No most_active_stock_options.csv found in {DOWNLOADS_DIR}.")
        return

    print(f"Reading tickers from {latest}...")
    df = pd.read_csv(latest)
    if "ticker" not in df.columns:
        print("No 'ticker' column found in the input file.")
        return

    tickers = df["ticker"].dropna().unique()
    print(f"Found {len(tickers)} unique tickers. Fetching market caps concurrently...")

    results = []
    # Using multiple threads to avoid long sequential timeouts if yahoo finance is slow
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {executor.submit(fetch_cap, t): t for t in tickers}
        
        for future in as_completed(futures):
            res = future.result()
            if res["capitalisation"] is not None and pd.notna(res["capitalisation"]):
                results.append(res)
    
    out_df = pd.DataFrame(results, columns=["ticker", "capitalisation"])
    out_df.to_csv(OUTPUT_FILE, index=False)
    print(f"\n[ok] Successfully saved {len(out_df)} market caps to {OUTPUT_FILE}.")

if __name__ == "__main__":
    main()
