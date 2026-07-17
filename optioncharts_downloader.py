import os
import re
import time
from datetime import datetime

import requests
from dotenv import load_dotenv

load_dotenv()

EMAIL = os.environ.get("OPTIONCHARTS_EMAIL", "")
PASSWORD = os.environ.get("OPTIONCHARTS_PASSWORD", "")

BASE_URL = "https://optioncharts.io"
LOGIN_PAGE_URL = f"{BASE_URL}/users/sign_in"
DOWNLOAD_DIR = os.path.join(os.getcwd(), "optioncharts_downloads")

TRENDING_ENDPOINTS = [
    ("/async/trending_most_active_stock_options.csv?limit=all", "most_active_stock_options.csv"),
    ("/async/trending_most_active_stock_options_contracts.csv?limit=all", "most_active_stock_options_contracts.csv"),
    ("/async/highest_open_interest_stock_options.csv?limit=all", "highest_open_interest_stock_options.csv"),
    ("/async/highest_open_interest_stock_options_contracts.csv?limit=all", "highest_open_interest_stock_options_contracts.csv"),
    ("/async/highest_implied_volatility_stock_tickers.csv?limit=all", "highest_implied_volatility_stock_tickers.csv"),
    ("/async/highest_implied_volatility_stock_contracts.csv?limit=all", "highest_implied_volatility_stock_contracts.csv"),
    ("/async/high_iv_rank_stock.csv?limit=all", "high_iv_rank_stocks.csv"),
    ("/async/low_iv_rank_stock.csv?limit=all", "low_iv_rank_stocks.csv"),
    ("/async/unusual_options_activity_stock_contracts.csv?limit=all", "unusual_options_activity_stock_contracts.csv"),
    ("/async/trending_options_flow_stock.csv?limit=all", "options_flow_stock.csv"),
]

PAUSE_BETWEEN_DOWNLOADS = 0.5


def get_authenticity_token(session):
    resp = session.get(LOGIN_PAGE_URL, timeout=15)
    resp.raise_for_status()
    match = re.search(r'name="authenticity_token"\s+value="([^"]+)"', resp.text)
    if not match:
        raise RuntimeError("[login] authenticity_token not found - login page HTML may have changed.")
    return match.group(1)


def login(session):
    if not EMAIL or not PASSWORD:
        raise ValueError("EMAIL and PASSWORD are empty - fill them in before running.")

    token = get_authenticity_token(session)
    payload = {
        "authenticity_token": token,
        "user[email]": EMAIL,
        "user[password]": PASSWORD,
        "user[remember_me]": "0",
        "commit": "Sign in",
    }
    resp = session.post(LOGIN_PAGE_URL, data=payload, timeout=15, allow_redirects=True)
    resp.raise_for_status()

    looks_logged_in = (
        "/users/sign_out" in resp.text
        or "is_user_premium = true" in resp.text
        or "is_user_premium=true" in resp.text
    )

    if not looks_logged_in:
        debug_path = os.path.join(os.getcwd(), "debug_login_response.html")
        with open(debug_path, "w", encoding="utf-8") as f:
            f.write(resp.text)
        raise RuntimeError(
            f"[login] Login failed. Status: {resp.status_code}, final URL: {resp.url}. "
            f"Response saved to '{debug_path}'."
        )

    print("[login] Successfully logged in.")


def clear_download_folder():
    if not os.path.exists(DOWNLOAD_DIR):
        return
    removed = 0
    for fname in os.listdir(DOWNLOAD_DIR):
        fpath = os.path.join(DOWNLOAD_DIR, fname)
        try:
            if os.path.isfile(fpath):
                os.remove(fpath)
                removed += 1
        except Exception as e:
            print(f"[warning] Could not delete {fpath}: {e}")
    if removed:
        print(f"[cleanup] Removed {removed} existing file(s) from {DOWNLOAD_DIR}")


def download_all(session):
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    clear_download_folder()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    results = {"success": [], "failed": []}

    for endpoint, filename in TRENDING_ENDPOINTS:
        url = f"{BASE_URL}{endpoint}"
        try:
            resp = session.get(url, timeout=20)
            resp.raise_for_status()
            if not resp.content or len(resp.content) < 10:
                raise ValueError("Response was empty or suspiciously small")

            name, ext = os.path.splitext(filename)
            out_path = os.path.join(DOWNLOAD_DIR, f"{name}{ext}")
            with open(out_path, "wb") as f:
                f.write(resp.content)

            print(f"[ok] {filename} -> {out_path}")
            results["success"].append(filename)

        except Exception as e:
            print(f"[failed] {filename}: {e}")
            results["failed"].append(filename)

        time.sleep(PAUSE_BETWEEN_DOWNLOADS)

    return results


def main():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (compatible; OptionChartsDownloader/1.0)",
        "Referer": BASE_URL,
    })

    login(session)
    results = download_all(session)

    print("\n=== Summary ===")
    print(f"Downloaded ({len(results['success'])}): {results['success']}")
    print(f"Failed ({len(results['failed'])}): {results['failed']}")


if __name__ == "__main__":
    main()