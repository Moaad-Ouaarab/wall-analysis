# Running on Windows via `run_watchers.exe`

A self-contained launcher for running the pipeline on a Windows machine
instead of (or alongside) the Linux/systemd deployment in `deploy/DEPLOY.md`.
Built from `bootstrap.py`.

## What it does

Every time it's run, `run_watchers.exe`:

1. Creates a `.venv` next to itself, if one doesn't already exist.
2. Installs `requirements.txt` into it — but only the first time, or again
   after `requirements.txt` changes (tracked via a content-hash marker in
   `.venv/.requirements.sha256`), so a scheduled run doesn't waste time
   reinstalling already-satisfied dependencies twice a day.
3. Runs `run_pipeline.py` directly with that venv's Python, and exits with
   its return code — the exact same thing as typing `python run_pipeline.py`
   by hand. No retry, no timeout, no Telegram notification: the `.exe` only
   automates the manual "create venv / pip install / run" steps. The
   3-attempt retry / timeout / Telegram wrapper (`run_production.py`) is
   reserved for the Linux/systemd deployment — see `deploy/DEPLOY.md`.

## Usage

1. Make sure `run_watchers.exe` sits in the project root, next to
   `run_pipeline.py` and `requirements.txt` (it operates on whichever
   folder it's run from).
2. Fill in `.env` (copy from `.env.example` if you haven't) — only the
   OptionCharts credentials and the LLM provider + key are needed for this
   launcher. The 3 Telegram values are only used by the Linux deployment
   (`deploy/DEPLOY.md`) and can be left blank here.
3. Double-click `run_watchers.exe`, or run it from a terminal (recommended
   for the first run, so you can see the venv-creation/install output — a
   double-clicked console window closes immediately once it's done).

The **first run** needs a system Python already installed (3.10+, from
python.org, with "Add python.exe to PATH" checked) — that's only used once,
to create the project's own `.venv`; every dependency the pipeline actually
needs then lives in that `.venv`, not system-wide.

## Scheduling twice a day (Windows Task Scheduler)

Equivalent of the systemd timer in `deploy/DEPLOY.md`, for a Windows host:

1. Task Scheduler → Create Task (not "Basic Task", so you get two triggers).
2. **General**: run whether user is logged on or not; run with highest
   privileges not required.
3. **Triggers**: two "Daily" triggers, one at 10:00 and one at 19:30 (adjust
   to your timezone — there's no `Africa/Casablanca`-style pinning here, it
   follows the machine's local clock).
4. **Actions**: Start a program → Program: full path to `run_watchers.exe`;
   **Start in**: the project folder (required — otherwise it can't find
   `requirements.txt` / `run_pipeline.py` next to it).
5. **Conditions**: consider unchecking "Start the task only if the computer
   is on AC power" if this runs on a laptop, and check "network connection
   available" if you want Task Scheduler to skip a run outright when offline.

## Rebuilding the `.exe`

`run_watchers.exe` is a build artifact — `bootstrap.py` is the versioned
source. Rebuild after any change to `bootstrap.py`:

```bash
pip install pyinstaller
pyinstaller --onefile --console --name run_watchers --distpath . --workpath build --specpath build bootstrap.py
```

`pyinstaller` itself is a build-time-only tool — it's not in
`requirements.txt` (the pipeline doesn't need it to run, only to be packaged),
so install it separately and feel free to `pip uninstall pyinstaller`
afterward. `build/` and `*.spec` are gitignored.

## Troubleshooting: "Connection error" calling the LLM API, but OptionCharts logins work fine

If steps 1-3 succeed (OptionCharts login + downloads, macro summary, wall
analysis) but the LLM report step fails with something like:

```
[Avertissement] Erreur Anthropic (Connection error. — cause : ...). Retry dans 2s...
[Erreur] Échec de l'appel API (anthropic) : Connection error. — cause : ...
```

this is a network issue on that machine, not a code bug. The `cause :` detail
added to the error message (a chained transport exception underneath the
SDK's generic "Connection error.") tells you which of the following applies —
diagnose with `curl.exe -v https://api.anthropic.com` from `cmd.exe` and
compare against a known-working domain (see below).

**Confirmed cause, seen in practice: corporate TLS-inspecting proxy
(Forcepoint/Websense Hybrid Web Security).** Symptom: `curl.exe -v
https://api.anthropic.com` fails with `schannel: ... CRYPT_E_NO_REVOCATION_CHECK`,
but `curl.exe -v --ssl-no-revoke https://api.anthropic.com` succeeds and the
response headers include something like `Via: 1.1 hybrid.websense` or a
`Content-Security-Policy` mentioning `blackspider.com` / `hybrid-proxy...`.
That header is the tell: the network decrypts and re-signs HTTPS traffic with
its own internal root CA, already trusted by Windows (and thus by curl and
the browser) but **not** by the public `certifi` CA bundle Python's
`requests`/`httpx` use by default — so the SDK's certificate validation
fails even though the connection itself goes through fine.

Fix, in order of effort:
1. **Quickest, no IT needed** — inside the project's `.venv`:
   ```cmd
   .venv\Scripts\pip install pip-system-certs
   ```
   Makes Python trust whatever the OS trust store already trusts (which
   already includes the corporate root CA on a managed device), instead of
   only the public `certifi` list. One-time install, no code change, nothing
   to configure. Not bundled in `requirements.txt` by default since it
   changes global TLS trust behavior — only worth adding on a machine that
   actually hits this.
2. **Proper long-term fix** — ask IT to add `api.anthropic.com` (and
   `api.telegram.org`, `api.groq.com` if relevant) to the SSL-inspection
   bypass/exemption list. Standard request for an app that does its own TLS
   validation and breaks under interception.

Other causes the `cause :` detail can reveal, if it's not this one:
- **DNS/name resolution failure** → the domain is blocked outright at the
  network level; ask IT to allowlist it.
- **Proxy-required error** (nothing gets through without one configured) →
  set `HTTPS_PROXY` / `HTTP_PROXY` in `.env` — see `.env.example`;
  `requests`/`httpx` pick these up automatically, no code change needed.

This launcher runs `run_pipeline.py` directly (no retry, no Telegram), so a
failure here just shows up as a non-zero exit code in the console — nothing
to double-check on the Telegram side for this path. (The Telegram-delivery
variant of this same certificate issue only applies to the Linux
`run_production.py` deployment — see `deploy/DEPLOY.md`.)

This fix (surfacing the underlying `cause`) lives in `generate_report.py`,
not in `bootstrap.py` — `run_watchers.exe` only launches the venv's Python
against the project's `.py` files, it doesn't bundle any pipeline code, so
picking up this kind of fix just needs the updated `.py` file(s), never a
rebuilt `.exe`.
