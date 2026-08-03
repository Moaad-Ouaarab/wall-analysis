"""
optioncharts_downloader.py — telechargement des exports optioncharts ACTIONS.

Ne contient que ce qui est propre au volet actions ; toute la mecanique
(session, login, telechargement, resume) vit dans optioncharts_client.py.
"""

import optioncharts_client as client
import paths

DOWNLOAD_DIR = paths.DOWNLOADS_DIR

# Nom distinct de celui du downloader ETF : les deux scripts ecrivaient le meme
# fichier de debug de login et s'ecrasaient mutuellement.
DEBUG_LOGIN_HTML = "login_response_stock.html"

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


def main():
    # strict=True : un echec de telechargement doit annuler tout le pipeline
    # plutot que laisser wall_analysis.py tourner sur des CSV perimes.
    client.run(DOWNLOAD_DIR, TRENDING_ENDPOINTS, DEBUG_LOGIN_HTML, strict=True)


if __name__ == "__main__":
    main()
