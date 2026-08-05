"""
Tests unitaires de telegram_notifier.py.

Lancer :  py tests/test_telegram_notifier.py
      ou  py tests/run_all.py

Aucun appel reseau reel : requests.post est remplace par un faux enregistreur
d'appels. Couverture :
  T1  send_message : URL/payload corrects, troncature au-dela de 4096 caracteres
  T2  send_message : jeton/chat_id manquant -> False, aucune requete emise
  T3  send_message : exception reseau -> False, jamais levee
  T4  send_document : URL/fichier corrects, caption tronquee a 1024
  T5  send_document : fichier introuvable -> False, aucune requete emise
  T6  notify_success : un envoi par fichier vers TELEGRAM_CHAT_ID, avertissement
      optionnel ajoute a la caption
  T7  notify_failure : un seul message vers TELEGRAM_ADMIN_CHAT_ID (jamais le
      groupe), cause et tentatives presentes dans le texte
  T8  _format_exc : corps de reponse HTTP expose (distingue un vrai refus
      Telegram d'une page de blocage reseau), tronque au-dela de 300
      caracteres, cause chainee exposee en l'absence de reponse HTTP
  T9  limite de debit (429) : un seul retry en respectant retry_after,
      fichier rembobine avant la relance, notify_success espace ses envois
"""

import sys
import tempfile
from pathlib import Path

from _common import Results          # ajoute aussi la racine du depot a sys.path

import telegram_notifier as tn


class _FakeResponse:
    def __init__(self, status_code=200, json_body=None):
        self.status_code = status_code
        self._json_body = json_body if json_body is not None else {}

    def json(self):
        return self._json_body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakePost:
    """
    Remplace requests.post : enregistre chaque appel, rejoue une
    reponse/exception. `responses` : sequence consommee un appel a la fois
    (pour simuler un 429 suivi d'un succes au retry) ; une fois epuisee, on
    retombe sur `status_code` pour les appels suivants.
    """

    def __init__(self, raise_exc=None, status_code=200, responses=None):
        self.calls = []
        self.raise_exc = raise_exc
        self.status_code = status_code
        self._responses = list(responses) if responses is not None else None

    def __call__(self, url, data=None, files=None, timeout=None):
        # requests lit reellement le contenu du fichier au moment de l'appel
        # pour construire le corps multipart ; on fait pareil ici (au lieu de
        # garder une reference brute au File object) pour que la verification
        # du seek(0) avant retry soit sur du contenu reellement lu, pas sur un
        # handle qui sera ferme (et illisible) une fois send_document revenu.
        if files:
            files = {k: (name, f.read()) for k, (name, f) in files.items()}
        self.calls.append({"url": url, "data": data, "files": files, "timeout": timeout})
        if self.raise_exc:
            raise self.raise_exc
        if self._responses:
            return self._responses.pop(0)
        return _FakeResponse(self.status_code)


class _FakeSleep:
    """Remplace time.sleep : enregistre les delais demandes sans jamais bloquer le test."""

    def __init__(self):
        self.waits = []

    def __call__(self, seconds):
        self.waits.append(seconds)


def run_tests():
    results = Results("Tests telegram_notifier.py")
    original_post = tn.requests.post
    original_sleep = tn.time.sleep
    original_token = tn.BOT_TOKEN
    original_chat = tn.CHAT_ID
    original_admin = tn.ADMIN_CHAT_ID
    original_success_files = tn.SUCCESS_FILES

    try:
        tn.BOT_TOKEN = "test-token"
        tn.CHAT_ID = "-100111"
        tn.ADMIN_CHAT_ID = "222333"
        fake_sleep = _FakeSleep()
        tn.time.sleep = fake_sleep  # jamais de vraie attente pendant les tests

        # --- T1 : send_message, URL/payload, troncature -------------------
        results.section("T1 - send_message")
        fake = _FakePost()
        tn.requests.post = fake
        ok = tn.send_message("-100111", "bonjour")
        results.check("send_message renvoie True sur succès", ok is True)
        results.check(
            "URL contient le token et sendMessage",
            fake.calls and f"bot{tn.BOT_TOKEN}/sendMessage" in fake.calls[0]["url"],
        )
        results.check(
            "chat_id transmis tel quel",
            fake.calls[0]["data"]["chat_id"] == "-100111",
        )

        fake = _FakePost()
        tn.requests.post = fake
        long_text = "x" * (tn.TELEGRAM_MESSAGE_LIMIT + 500)
        tn.send_message("-100111", long_text)
        sent = fake.calls[0]["data"]["text"]
        results.check(
            "message tronqué à la limite Telegram",
            len(sent) <= tn.TELEGRAM_MESSAGE_LIMIT,
            f"longueur envoyée = {len(sent)}",
        )
        results.check("marqueur de troncature présent", "tronqué" in sent)

        # --- T2 : jeton/chat_id manquant -----------------------------------
        results.section("T2 - configuration manquante")
        tn.BOT_TOKEN = ""
        fake = _FakePost()
        tn.requests.post = fake
        ok = tn.send_message("-100111", "bonjour")
        results.check("send_message renvoie False sans jeton", ok is False)
        results.check("aucune requête émise sans jeton", len(fake.calls) == 0)
        tn.BOT_TOKEN = "test-token"

        # --- T3 : exception réseau -----------------------------------------
        results.section("T3 - exception réseau")
        fake = _FakePost(raise_exc=ConnectionError("boom"))
        tn.requests.post = fake
        ok = tn.send_message("-100111", "bonjour")
        results.check("send_message renvoie False sans lever d'exception", ok is False)

        # --- T4 / T5 : send_document -----------------------------------------
        results.section("T4/T5 - send_document")
        with tempfile.TemporaryDirectory() as tmp:
            real_file = Path(tmp) / "decision.pdf"
            real_file.write_bytes(b"%PDF-1.4 fake content")

            fake = _FakePost()
            tn.requests.post = fake
            ok = tn.send_document("-100111", real_file, caption="x" * 2000)
            results.check("send_document renvoie True sur succès", ok is True)
            results.check(
                "URL contient sendDocument",
                f"bot{tn.BOT_TOKEN}/sendDocument" in fake.calls[0]["url"],
            )
            results.check(
                "fichier joint sous le bon nom",
                fake.calls[0]["files"]["document"][0] == "decision.pdf",
            )
            results.check(
                "caption tronquée à 1024",
                len(fake.calls[0]["data"]["caption"]) <= 1024,
            )

            missing_file = Path(tmp) / "does_not_exist.pdf"
            fake = _FakePost()
            tn.requests.post = fake
            ok = tn.send_document("-100111", missing_file)
            results.check("send_document renvoie False si fichier absent", ok is False)
            results.check("aucune requête émise si fichier absent", len(fake.calls) == 0)

        # --- T6 : notify_success ---------------------------------------------
        results.section("T6 - notify_success")
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for name in ("decision.pdf", "wall_analysis_output.xlsx", "macro_sentiment_detail.xlsx"):
                p = Path(tmp) / name
                p.write_bytes(b"fake")
                files.append(p)
            tn.SUCCESS_FILES = files

            fake = _FakePost()
            tn.requests.post = fake
            fake_sleep.waits.clear()
            tn.notify_success(caption_extra="Téléchargement ETF échoué — poursuite avec CSV existants.")
            results.check("un envoi par livrable", len(fake.calls) == 3, f"{len(fake.calls)} appel(s)")
            results.check(
                "tous les envois ciblent le groupe (TELEGRAM_CHAT_ID)",
                all(c["data"]["chat_id"] == tn.CHAT_ID for c in fake.calls),
            )
            results.check(
                "avertissement non-fatal inclus dans la caption",
                all("Téléchargement ETF échoué" in c["data"]["caption"] for c in fake.calls),
            )
            results.check(
                "envois espaces (2 pauses pour 3 fichiers, jamais avant le premier)",
                fake_sleep.waits == [tn.RATE_LIMIT_PACING_S, tn.RATE_LIMIT_PACING_S],
                fake_sleep.waits,
            )

        # --- T7 : notify_failure ------------------------------------------
        results.section("T7 - notify_failure")
        fake = _FakePost()
        tn.requests.post = fake
        tn.notify_failure("Étape 3 — Analyse Single-Stock : code 1", tail="ligne 1\nligne 2", attempts=3)
        results.check("un seul message envoyé", len(fake.calls) == 1, f"{len(fake.calls)} appel(s)")
        results.check(
            "message envoyé au chat privé, pas au groupe",
            fake.calls[0]["data"]["chat_id"] == tn.ADMIN_CHAT_ID,
        )
        text = fake.calls[0]["data"]["text"]
        results.check("cause présente dans le message", "Étape 3" in text)
        results.check("nombre de tentatives présent dans le message", "3" in text)

        # --- T8 : _format_exc ---------------------------------------------
        results.section("T8 - _format_exc")

        class _FakeHttpResponse:
            def __init__(self, text, content_type):
                self.text = text
                self.headers = {"Content-Type": content_type}

        class _FakeHttpError(Exception):
            def __init__(self, msg, response):
                super().__init__(msg)
                self.response = response

        # Vrai refus Telegram : corps JSON avec une description exploitable.
        telegram_err = _FakeHttpError(
            "403 Client Error: Forbidden for url: ...",
            _FakeHttpResponse('{"ok":false,"description":"Forbidden: bot was kicked"}',
                               "application/json"),
        )
        formatted = tn._format_exc(telegram_err)
        results.check("corps de la reponse Telegram inclus", "bot was kicked" in formatted, formatted)
        results.check("content-type inclus", "application/json" in formatted, formatted)

        # Requete interceptee par un filtre reseau : page de blocage HTML.
        blocked_err = _FakeHttpError(
            "403 Client Error: Forbidden for url: ...",
            _FakeHttpResponse("<html>Access Denied by Corporate Proxy</html>", "text/html"),
        )
        formatted = tn._format_exc(blocked_err)
        results.check("page de blocage distincte d'un refus Telegram",
                      "Access Denied" in formatted and "text/html" in formatted, formatted)

        # Corps de reponse tres long -> tronque, jamais deverse integralement.
        huge_err = _FakeHttpError("500", _FakeHttpResponse("x" * 1000, "text/html"))
        formatted = tn._format_exc(huge_err)
        results.check("corps long tronque", len(formatted) < 500, len(formatted))

        # Pas de reponse HTTP, mais une cause chainee (erreur de connexion).
        try:
            try:
                raise ConnectionError("getaddrinfo failed")
            except ConnectionError as inner:
                raise RuntimeError("Connection error.") from inner
        except RuntimeError as chained:
            formatted = tn._format_exc(chained)
            results.check("cause chainee exposee sans reponse HTTP",
                          "getaddrinfo failed" in formatted, formatted)

        # Ni reponse, ni cause -> message inchange.
        try:
            raise RuntimeError("erreur simple, sans cause")
        except RuntimeError as plain:
            formatted = tn._format_exc(plain)
            results.check("pas de reponse/cause -> message inchange",
                          formatted == "erreur simple, sans cause", formatted)

        # --- T9 : limite de debit (429) -------------------------------------
        results.section("T9 - limite de débit (429)")

        # send_message : 429 puis succes au retry, en respectant retry_after.
        fake_sleep.waits.clear()
        fake = _FakePost(responses=[
            _FakeResponse(429, {"parameters": {"retry_after": 7}}),
            _FakeResponse(200),
        ])
        tn.requests.post = fake
        ok = tn.send_message("-100111", "bonjour")
        results.check("send_message : succès après un seul retry", ok is True)
        results.check("send_message : deux requêtes émises", len(fake.calls) == 2, len(fake.calls))
        results.check("send_message : attente = retry_after du serveur", fake_sleep.waits == [7],
                      fake_sleep.waits)

        # send_document : meme scenario, le fichier doit etre rembobine avant le retry
        # (le premier essai consomme le flux ; sans seek(0) le retry enverrait un fichier vide).
        fake_sleep.waits.clear()
        fake = _FakePost(responses=[
            _FakeResponse(429, {"parameters": {"retry_after": 2}}),
            _FakeResponse(200),
        ])
        tn.requests.post = fake
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "decision.pdf"
            p.write_bytes(b"contenu-pdf-factice")
            ok = tn.send_document("-100111", p)
        results.check("send_document : succès après un seul retry", ok is True)
        results.check("send_document : deux requêtes émises", len(fake.calls) == 2, len(fake.calls))
        results.check("send_document : attente = retry_after du serveur", fake_sleep.waits == [2],
                      fake_sleep.waits)
        results.check(
            "send_document : fichier rembobiné avant le retry (contenu complet, pas vide)",
            fake.calls[1]["files"]["document"][1] == b"contenu-pdf-factice",
            fake.calls[1]["files"]["document"][1],
        )

        # 429 persistant : un seul retry tente, pas de boucle infinie.
        fake_sleep.waits.clear()
        fake = _FakePost(status_code=429, responses=[_FakeResponse(429, {})])
        tn.requests.post = fake
        ok = tn.send_message("-100111", "bonjour")
        results.check("429 persistant : abandon après un seul retry (pas de boucle)", ok is False)
        results.check("429 persistant : exactement deux requêtes", len(fake.calls) == 2, len(fake.calls))

    except Exception as e:  # pragma: no cover - filet de securite du runner
        results.fail("exécution des tests", e)
    finally:
        tn.requests.post = original_post
        tn.time.sleep = original_sleep
        tn.BOT_TOKEN = original_token
        tn.CHAT_ID = original_chat
        tn.ADMIN_CHAT_ID = original_admin
        tn.SUCCESS_FILES = original_success_files

    return results.summary()


if __name__ == "__main__":
    sys.exit(0 if run_tests() else 1)
