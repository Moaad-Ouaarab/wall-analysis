"""
optioncharts_etf_downloader.py — telechargement des exports optioncharts ETF.

Ne contient que ce qui est propre au volet ETF ; toute la mecanique (session,
login, telechargement, resume) vit dans optioncharts_client.py.
"""

import optioncharts_client as client
import paths

DOWNLOAD_DIR = paths.ETF_DOWNLOADS_DIR

# Nom distinct de celui du downloader actions : les deux scripts ecrivaient le
# meme fichier de debug de login et s'ecrasaient mutuellement.
DEBUG_LOGIN_HTML = "login_response_etf.html"

TRENDING_ENDPOINTS = [
    ("/async/trending_most_active_etf_options.csv?limit=all", "most_active_etf_options.csv"),
    ("/async/trending_most_active_etf_options_contracts.csv?limit=all", "most_active_etf_options_contracts.csv"),
    ("/async/highest_open_interest_etf_options.csv?limit=all", "highest_open_interest_etf_options.csv"),
    ("/async/highest_open_interest_etf_options_contracts.csv?limit=all", "highest_open_interest_etf_options_contracts.csv"),
    ("/async/highest_implied_volatility_etf_tickers.csv?limit=all", "highest_implied_volatility_etf_tickers.csv"),
    ("/async/highest_implied_volatility_etf_contracts.csv?limit=all", "highest_implied_volatility_etf_contracts.csv"),
    ("/async/high_iv_rank_etf.csv?limit=all", "high_iv_rank_etfs.csv"),
    ("/async/low_iv_rank_etf.csv?limit=all", "low_iv_rank_etfs.csv"),
    ("/async/unusual_options_activity_etf_contracts.csv?limit=all", "unusual_options_activity_etf_contracts.csv"),
    ("/async/trending_options_flow_etf.csv?limit=all", "options_flow_etf.csv"),
]


def main():
    client.run(DOWNLOAD_DIR, TRENDING_ENDPOINTS, DEBUG_LOGIN_HTML)


if __name__ == "__main__":
    main()
