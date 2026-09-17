"""
optioncharts_client.py — coeur partage des telechargements optioncharts.

Les deux downloaders (actions et ETF) etaient des jumeaux : 128 de leurs 139
lignes etaient identiques au caractere pres, et ne differaient que par le
dossier de destination et la table des endpoints. Toute correction devait donc
etre appliquee deux fois — c'est ainsi que les deux scripts en sont venus a
ecrire le meme fichier de debug de login.

Tout le comportement commun vit ici ; chaque downloader ne declare plus que sa
configuration et appelle run().
"""

import os
import re
import time

import requests
from dotenv import load_dotenv

import paths

load_dotenv()

EMAIL = os.environ.get("OPTIONCHARTS_EMAIL", "")
PASSWORD = os.environ.get("OPTIONCHARTS_PASSWORD", "")

BASE_URL = "https://optioncharts.io"
LOGIN_PAGE_URL = f"{BASE_URL}/users/sign_in"

# ---------------------------------------------------------------------------
# Selection de colonnes
# ---------------------------------------------------------------------------
# Sans le parametre `columns`, chaque export CSV ne renvoie que les 2-3
# colonnes affichees par defaut sur optioncharts.io (ex: Contract, Option
# Volume, Open Interest) au lieu du detail complet du contrat (Ticker, Strike,
# Call/Put, Expiration...) — c'est ce que le bouton "Select All" + "Apply" de
# l'interface change, mais ce reglage n'est pas persistant : il faut le
# refaire a chaque visite. Les identifiants ci-dessous ont ete retro-ingenieres
# en interrogeant l'endpoint CSV directement (voir conversation du 2026-09-03) ;
# les passer explicitement rend ce clic manuel inutile pour de bon.
TICKER_LEVEL_COLUMNS = [
    "name", "options_volume", "options_volume_call", "options_volume_put",
    "volume_put_call_ratio", "average_daily_volume_percent", "ticker_type",
    "underlying_price", "open_interest", "open_interest_call", "open_interest_put",
    "open_interest_put_call_ratio", "implied_volatility_30d", "iv_rank",
]

CONTRACT_LEVEL_COLUMNS = [
    "ticker", "name", "contract_symbol", "option_type", "strike",
    "expiration_date", "dte", "options_volume", "open_interest",
    "volume_to_open_interest_ratio", "bid", "ask", "mid",
]

# Endpoint IV-by-contract : memes cles ticker/strike/dte que CONTRACT_LEVEL_COLUMNS,
# mais avec implied_volatility a la place de bid/ask/mid (que cet endpoint ne
# fournit pas) — c'est la colonne que macro_sentiment_summary.py lit pour le skew.
IV_CONTRACT_COLUMNS = [
    "ticker", "name", "contract_symbol", "option_type", "strike",
    "expiration_date", "dte", "implied_volatility", "options_volume", "open_interest",
]

FLOW_COLUMNS = [
    "ticker", "contract_symbol", "option_type", "strike", "expiration_date",
    "dte", "type", "sentiment", "total_value", "total_size", "average_price",
    "underlying_price_at_execution", "traded_at", "bid_at_execution",
    "ask_at_execution",
]


def with_columns(endpoint, columns):
    """Ajouter le parametre columns= (equivalent Select All + Apply) a un endpoint async."""
    return f"{endpoint}&columns={','.join(columns)}"

PAUSE_BETWEEN_DOWNLOADS = 0.5
USER_AGENT = "Mozilla/5.0 (compatible; OptionChartsDownloader/1.0)"

RETRY_WAITS_S = (1, 2)  # attente apres la 1ere puis la 2eme tentative echouee ; la 3eme leve.


def _request_with_retry(method, url, **kwargs):
    """
    Executer method(url, **kwargs) avec retry sur erreur reseau transitoire.

    3 tentatives au total, backoff 1s puis 2s entre elles. Ne rattrape que
    requests.RequestException (timeout, connexion coupee, 5xx via
    raise_for_status) — les erreurs de validation locales (contenu vide, etc.)
    ne sont pas des erreurs reseau et ne beneficient pas d'un retry.
    """
    attempts = len(RETRY_WAITS_S) + 1
    for attempt in range(attempts):
        try:
            return method(url, **kwargs)
        except requests.RequestException as e:
            if attempt == attempts - 1:
                raise
            wait = RETRY_WAITS_S[attempt]
            print(f"[retry] {url} : {e} — nouvelle tentative dans {wait}s "
                  f"({attempt + 1}/{attempts})...")
            time.sleep(wait)


def get_authenticity_token(session):
    """Extraire le jeton CSRF de la page de connexion."""
    resp = _request_with_retry(session.get, LOGIN_PAGE_URL, timeout=15)
    resp.raise_for_status()
    match = re.search(r'name="authenticity_token"\s+value="([^"]+)"', resp.text)
    if not match:
        raise RuntimeError(
            "[login] authenticity_token not found - login page HTML may have changed."
        )
    return match.group(1)


def login(session, debug_html_name):
    """
    S'authentifier sur optioncharts.

    `debug_html_name` doit etre distinct par downloader : la reponse HTML est
    sauvegardee sous ce nom en cas d'echec, et deux appelants partageant le meme
    nom s'ecraseraient mutuellement.
    """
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
    resp = _request_with_retry(session.post, LOGIN_PAGE_URL, data=payload, timeout=15, allow_redirects=True)
    resp.raise_for_status()

    looks_logged_in = (
        "/users/sign_out" in resp.text
        or "is_user_premium = true" in resp.text
        or "is_user_premium=true" in resp.text
    )

    if not looks_logged_in:
        paths.ensure_outputs()
        debug_path = paths.DEBUG_DIR / debug_html_name
        debug_path.write_text(resp.text, encoding="utf-8")
        raise RuntimeError(
            f"[login] Login failed. Status: {resp.status_code}, final URL: {resp.url}. "
            f"Response saved to '{debug_path}'."
        )

    print("[login] Successfully logged in.")


def clear_download_folder(download_dir):
    """Vider le dossier de destination : chaque run repart d'un etat propre."""
    if not os.path.exists(download_dir):
        return
    removed = 0
    for fname in os.listdir(download_dir):
        fpath = os.path.join(download_dir, fname)
        try:
            if os.path.isfile(fpath):
                os.remove(fpath)
                removed += 1
        except Exception as e:
            print(f"[warning] Could not delete {fpath}: {e}")
    if removed:
        print(f"[cleanup] Removed {removed} existing file(s) from {download_dir}")


def download_all(session, download_dir, endpoints):
    """Telecharger chaque endpoint. Un echec isole n'interrompt pas les autres."""
    os.makedirs(download_dir, exist_ok=True)
    clear_download_folder(download_dir)

    results = {"success": [], "failed": []}

    for endpoint, filename in endpoints:
        url = f"{BASE_URL}{endpoint}"
        try:
            resp = _request_with_retry(session.get, url, timeout=20)
            resp.raise_for_status()
            if not resp.content or len(resp.content) < 10:
                raise ValueError("Response was empty or suspiciously small")

            out_path = os.path.join(download_dir, filename)
            with open(out_path, "wb") as f:
                f.write(resp.content)

            print(f"[ok] {filename} -> {paths.relative(out_path)}")
            results["success"].append(filename)

        except Exception as e:
            print(f"[failed] {filename}: {e}")
            results["failed"].append(filename)

        time.sleep(PAUSE_BETWEEN_DOWNLOADS)

    return results


def run(download_dir, endpoints, debug_html_name, strict=False):
    """
    Sequence complete : session, login, telechargements, resume.

    `strict=True` leve une RuntimeError si au moins un endpoint a echoue apres
    retry, au lieu de se contenter du resume imprime. Utilise par le
    downloader actions : wall_analysis.py ne doit jamais tourner
    silencieusement sur des CSV perimes ou manquants. Le downloader ETF garde
    strict=False, macro_sentiment_summary.py degradant deja proprement bloc
    par bloc quand une table d'entree manque.
    """
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Referer": BASE_URL})

    login(session, debug_html_name)
    results = download_all(session, download_dir, endpoints)

    print("\n=== Summary ===")
    print(f"Downloaded ({len(results['success'])}): {results['success']}")
    print(f"Failed ({len(results['failed'])}): {results['failed']}")

    if strict and results["failed"]:
        raise RuntimeError(
            f"{len(results['failed'])} téléchargement(s) échoué(s) après retry : {results['failed']}"
        )

    return results
