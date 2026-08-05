"""
telegram_notifier.py — livraison des resultats et alertes via un bot Telegram.

Deux destinataires distincts, jamais melanges :
  - TELEGRAM_CHAT_ID       : le groupe, recoit les livrables sur un run reussi.
  - TELEGRAM_ADMIN_CHAT_ID : la discussion privee avec l'operateur, recoit
                             uniquement les alertes d'echec.

Ce module ne fait jamais echouer l'appelant : une panne Telegram (reseau,
jeton invalide, chat_id manquant) est un avertissement sur stderr, jamais une
exception qui remonte — envoyer une notification n'est pas une etape
transactionnelle du pipeline.
"""

import os
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

import paths

load_dotenv()

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
ADMIN_CHAT_ID = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")

API_BASE = "https://api.telegram.org"
TELEGRAM_MESSAGE_LIMIT = 4096
REQUEST_TIMEOUT_S = 30
# Espacement entre envois successifs vers le meme chat (notify_success en
# enchaine 3 en rafale) : Telegram documente au plus ~1 message/s par chat,
# et une rafale peut declencher son flood control meme sous ce seuil.
RATE_LIMIT_PACING_S = 1.5
RATE_LIMIT_DEFAULT_WAIT_S = 3

# Livrables envoyes au groupe sur un run reussi.
SUCCESS_FILES = [paths.DECISION_PDF, paths.WALL_XLSX, paths.MACRO_DETAIL_XLSX]


def _truncate(text, limit=TELEGRAM_MESSAGE_LIMIT):
    marker = "\n[...tronqué]"
    if len(text) <= limit:
        return text
    return text[: limit - len(marker)] + marker


def _format_exc(e):
    """
    str(e) seul ne dit pas QUI a repondu ni pourquoi :
      - HTTPError (raise_for_status) : "403 Client Error: Forbidden for
        url: ..." est identique que ce soit un vrai refus de l'API Telegram
        (JSON avec une description precise, ex: "bot was kicked from the
        group chat") ou une requete interceptee AVANT Telegram par un filtre
        reseau d'entreprise (souvent une page de blocage HTML — visuellement
        evidente, meme tronquee). Le corps de la reponse tranche.
      - Autre exception (connexion, DNS, TLS...) : la vraie cause transport
        est chainee dans __cause__, alors que str(e) seul (ex: "Connection
        error.") ne dit souvent rien.
    """
    resp = getattr(e, "response", None)
    if resp is not None:
        body = resp.text.strip()
        if len(body) > 300:
            body = body[:300] + "…"
        content_type = resp.headers.get("Content-Type", "?")
        return f"{e} | Content-Type: {content_type} | corps : {body}"
    cause = getattr(e, "__cause__", None)
    return f"{e} — cause : {cause!r}" if cause else str(e)


def _rate_limit_wait(resp):
    """Extraire retry_after du corps JSON d'une reponse 429 Telegram, sinon un defaut raisonnable."""
    try:
        return resp.json().get("parameters", {}).get("retry_after", RATE_LIMIT_DEFAULT_WAIT_S)
    except ValueError:
        return RATE_LIMIT_DEFAULT_WAIT_S


def send_message(chat_id, text):
    """Envoyer un message texte. Retourne True en cas de succes, False sinon."""
    if not BOT_TOKEN or not chat_id:
        print("[telegram] BOT_TOKEN ou chat_id manquant — message non envoyé.", file=sys.stderr)
        return False
    url = f"{API_BASE}/bot{BOT_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": _truncate(text)}
    try:
        resp = requests.post(url, data=payload, timeout=REQUEST_TIMEOUT_S)
        if resp.status_code == 429:
            wait = _rate_limit_wait(resp)
            print(f"[telegram] Limite de débit (429) — nouvelle tentative dans {wait}s...", file=sys.stderr)
            time.sleep(wait)
            resp = requests.post(url, data=payload, timeout=REQUEST_TIMEOUT_S)
        resp.raise_for_status()
        return True
    except Exception as e:
        print(f"[telegram] Échec de l'envoi du message : {_format_exc(e)}", file=sys.stderr)
        return False


def send_document(chat_id, path, caption=None):
    """Envoyer un fichier. Retourne True en cas de succes, False sinon."""
    path = Path(path)
    if not BOT_TOKEN or not chat_id:
        print("[telegram] BOT_TOKEN ou chat_id manquant — fichier non envoyé.", file=sys.stderr)
        return False
    if not path.exists():
        print(f"[telegram] Fichier introuvable, envoi ignoré : {paths.relative(path)}", file=sys.stderr)
        return False
    url = f"{API_BASE}/bot{BOT_TOKEN}/sendDocument"
    data = {"chat_id": chat_id}
    if caption:
        data["caption"] = _truncate(caption, limit=1024)
    try:
        with open(path, "rb") as f:
            resp = requests.post(url, data=data, files={"document": (path.name, f)}, timeout=REQUEST_TIMEOUT_S)
            if resp.status_code == 429:
                wait = _rate_limit_wait(resp)
                print(f"[telegram] Limite de débit (429) sur '{path.name}' — nouvelle tentative dans {wait}s...",
                      file=sys.stderr)
                time.sleep(wait)
                f.seek(0)  # le premier essai a deja consomme le flux : le rembobiner avant de rejouer
                resp = requests.post(url, data=data, files={"document": (path.name, f)}, timeout=REQUEST_TIMEOUT_S)
        resp.raise_for_status()
        return True
    except Exception as e:
        print(f"[telegram] Échec de l'envoi de '{path.name}' : {_format_exc(e)}", file=sys.stderr)
        return False


def notify_success(caption_extra=""):
    """
    Envoyer les livrables du run au groupe.

    `caption_extra` : avertissement non bloquant a joindre (ex : échec du
    téléchargement ETF, toujours non transactionnel) — un run réussi mais
    dégradé ne doit pas être signalé comme silencieusement propre.
    """
    provider = os.environ.get("LLM_PROVIDER", "").lower() or (
        "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "groq"
    )
    model = os.environ.get("CLAUDE_MODEL" if provider == "anthropic" else "GROQ_MODEL", "")
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")

    caption = f"OptionCharts Watchers — run du {timestamp}"
    if model:
        caption += f" ({provider}/{model})"
    if caption_extra:
        caption += f"\n⚠️ {caption_extra}"

    sent_any = False
    for i, path in enumerate(SUCCESS_FILES):
        if i > 0:
            time.sleep(RATE_LIMIT_PACING_S)
        if send_document(CHAT_ID, path, caption=caption):
            sent_any = True

    if not sent_any:
        print("[telegram] Aucun livrable envoyé avec succès.", file=sys.stderr)


def notify_failure(summary, tail="", attempts=None):
    """
    Envoyer une alerte d'échec en privé (TELEGRAM_ADMIN_CHAT_ID), jamais au groupe.

    `summary` : cause identifiée (étape + message d'erreur).
    `tail`    : dernières lignes de sortie capturée, pour diagnostic rapide.
    `attempts`: nombre de tentatives épuisées, si pertinent.
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [f"🔴 OptionCharts Watchers — échec du run ({timestamp})"]
    if attempts:
        lines.append(f"Tentatives épuisées : {attempts}")
    lines.append(f"Cause : {summary}")
    if tail:
        lines.append("\nDernières lignes :\n" + tail)

    send_message(ADMIN_CHAT_ID, "\n".join(lines))
