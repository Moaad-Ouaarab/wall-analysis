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
3. Runs `run_production.py` with that venv's Python, and exits with its
   return code.

Everything downstream — the 3-attempt retry, Telegram delivery to the group
on success, private failure alerts — is exactly `run_production.py`'s
existing behavior (see `CONTEXT.md` / `deploy/DEPLOY.md`). The `.exe` only
automates the manual "create venv / pip install / run" steps.

## Usage

1. Make sure `run_watchers.exe` sits in the project root, next to
   `run_production.py` and `requirements.txt` (it operates on whichever
   folder it's run from).
2. Fill in `.env` (copy from `.env.example` if you haven't) — same 8 values
   as the Linux deployment: OptionCharts creds, LLM provider + key, and the
   3 Telegram values. See `deploy/DEPLOY.md` §1 for getting the Telegram IDs.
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
   `requirements.txt` / `run_production.py` next to it).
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
