"""
run_production.py — point d'entree systemd : retry + notification Telegram
autour de run_pipeline.py.

run_pipeline.py reste volontairement agnostique de Telegram et n'effectue
qu'une seule tentative (tout ou rien, avec son propre rollback interne). Toute
la politique de nouvelle tentative et de notification vit ici, une couche
au-dessus :

  - jusqu'à 3 tentatives completes du pipeline (relance intégrale, downloads
    compris), en attendant 5 minutes entre chaque échec ;
  - un run réussi envoie les livrables au groupe Telegram (TELEGRAM_CHAT_ID) ;
  - un run qui épuise ses 3 tentatives envoie une alerte en privé
    (TELEGRAM_ADMIN_CHAT_ID), jamais au groupe ;
  - un nettoyage opportuniste des anciens dumps de debug (outputs/debug/*.html)
    au demarrage, puisque plus rien ne les purge dans un déploiement non
    surveillé qui tourne pendant des mois.

Aucun verrou de recouvrement n'est necessaire : systemd refuse de demarrer une
seconde instance d'une unite Type=oneshot deja active, et meme 3 tentatives au
pire (~10 min + 5 min d'attente chacune) restent tres en dessous de l'ecart
entre les deux runs quotidiens (9h30 / 14h30).
"""

import os
import queue
import subprocess
import sys
import threading
import time

import paths
import telegram_notifier

# Meme raison que le PYTHONIOENCODING passe au sous-processus plus bas : des que
# ce script tourne avec un stdout qui n'est pas une vraie console (pipe, fichier,
# journal systemd), Windows retombe sur le codepage ANSI local pour ses propres
# print() — ce qui plante sur les caracteres hors cp1252 (ex : '→') que ce
# script relaie tel quel depuis la sortie du pipeline. reconfigure() est un
# no-op inoffensif la ou stdout est deja UTF-8 (Linux, console UTF-8 recente).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

MAX_ATTEMPTS = 3
RETRY_WAIT_S = 5 * 60
ATTEMPT_TIMEOUT_S = 10 * 60
DEBUG_HTML_MAX_AGE_DAYS = 30


def _clean_old_debug_html():
    """Purger outputs/debug/*.html de plus de 30 jours (dumps de login/max-pain)."""
    if not paths.DEBUG_DIR.exists():
        return
    cutoff = time.time() - DEBUG_HTML_MAX_AGE_DAYS * 86400
    for f in paths.DEBUG_DIR.glob("*.html"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                print(f"[cleanup] Supprimé (>{DEBUG_HTML_MAX_AGE_DAYS}j) : {paths.relative(f)}")
        except OSError as e:
            print(f"[cleanup] Impossible de supprimer {f} : {e}", file=sys.stderr)


def _stream_reader(pipe, q):
    """Lire pipe ligne par ligne dans un thread, jusqu'à EOF (sentinelle None)."""
    for line in iter(pipe.readline, ""):
        q.put(line)
    q.put(None)


def _run_attempt(cmd, cwd, timeout_s):
    """
    Lancer une tentative du pipeline en sous-processus.

    Lit stdout/stderr (fusionnés) via un thread + une queue plutôt qu'une
    itération directe sur proc.stdout, pour pouvoir imposer un délai global
    même si le sous-processus reste silencieux (une itération directe
    bloquerait sur readline() sans jamais revenir vérifier le délai).

    Retourne (code_retour, sortie_complete). code_retour vaut 1 en cas de
    dépassement de délai (le process est alors tué).
    """
    # PYTHONIOENCODING force l'UTF-8 pour ce sous-processus (et, par heritage
    # d'environnement, pour tout ce qu'il lance a son tour : macro_sentiment_summary.py,
    # wall_analysis.py, generate_report.py). Sans ca, des qu'un stdout Python n'est
    # plus attache a une vraie console (cas d'un pipe, ici) Windows retombe sur le
    # codepage ANSI local (cp1252) pour encoder la sortie, qui n'a pas de caracteres
    # comme '→' — print() leve alors une UnicodeEncodeError et fait echouer l'etape.
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
    )
    q = queue.Queue()
    reader = threading.Thread(target=_stream_reader, args=(proc.stdout, q), daemon=True)
    reader.start()

    lines = []
    deadline = time.time() + timeout_s
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            proc.kill()
            proc.wait()
            lines.append(f"[run_production] Délai de {timeout_s}s dépassé — processus tué.\n")
            print(lines[-1], end="")
            return 1, "".join(lines)
        try:
            line = q.get(timeout=min(remaining, 1.0))
        except queue.Empty:
            continue
        if line is None:
            break
        print(line, end="")
        lines.append(line)

    returncode = proc.wait()
    return returncode, "".join(lines)


def _extract_etf_warning(output):
    """Isoler l'avertissement de téléchargement ETF échoué, encore non-fatal."""
    for line in output.splitlines():
        if "Téléchargement ETF échoué" in line:
            return line.strip()
    return ""


def _extract_failure_summary(output):
    """Reconstruire une cause lisible à partir des bannières imprimées par run_pipeline.py."""
    etape = ""
    cause = ""
    for line in output.splitlines():
        if "[ÉTAPE" in line:
            etape = line.strip()
        if "ÉCHEC TRANSACTIONNEL" in line:
            cause = line.strip()
    if cause:
        return f"{etape} — {cause}" if etape else cause
    return "Cause non identifiée automatiquement (voir les dernières lignes ci-dessous)."


def main():
    paths.ensure_outputs()
    _clean_old_debug_html()

    cwd = os.path.dirname(os.path.abspath(__file__))
    cmd = [sys.executable, "run_pipeline.py"]

    last_output = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"\n{'#' * 70}\n# Tentative {attempt}/{MAX_ATTEMPTS}\n{'#' * 70}")
        returncode, last_output = _run_attempt(cmd, cwd, ATTEMPT_TIMEOUT_S)

        if returncode == 0:
            telegram_notifier.notify_success(caption_extra=_extract_etf_warning(last_output))
            sys.exit(0)

        print(f"[run_production] Tentative {attempt} échouée (code {returncode}).", file=sys.stderr)
        if attempt < MAX_ATTEMPTS:
            print(f"[run_production] Nouvelle tentative dans {RETRY_WAIT_S // 60} min...", file=sys.stderr)
            time.sleep(RETRY_WAIT_S)

    summary = _extract_failure_summary(last_output)
    tail = "\n".join(last_output.splitlines()[-30:])
    telegram_notifier.notify_failure(summary, tail=tail, attempts=MAX_ATTEMPTS)
    sys.exit(1)


if __name__ == "__main__":
    main()
