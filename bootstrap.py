"""
bootstrap.py — self-contained Windows launcher, packaged into run_watchers.exe.

On every run:
  1. Create the project's .venv (next to this script/exe) if it doesn't exist yet.
  2. Install requirements.txt into it, but only when missing or changed since
     the last install (tracked via a content-hash marker) — reinstalling on
     every single scheduled run would waste time and add an avoidable network
     dependency to a run that's supposed to work unattended.
  3. Run .venv's python on run_pipeline.py, inheriting this process's
     console, and exit with its return code. Runs the pipeline directly —
     no retry, no timeout, no Telegram — so a double-click of the .exe gives
     exactly the same result as typing `python run_pipeline.py` by hand. The
     retry/timeout/Telegram wrapper (run_production.py) stays reserved for
     the Linux/systemd deployment (see deploy/DEPLOY.md).

Deliberately stdlib-only (no pandas/requests/etc.) so PyInstaller has nothing
to resolve when freezing it — the project's real dependencies stay in the
on-disk .venv, exactly as when set up by hand; this script only automates the
"create venv / pip install / run" steps a human would otherwise type.

Build:  pyinstaller --onefile --console --name run_watchers bootstrap.py
        (see WINDOWS.md). The resulting run_watchers.exe must be placed next
        to run_pipeline.py / requirements.txt — it operates on whichever
        folder it is run from.
"""

import hashlib
import subprocess
import sys
from pathlib import Path

# Meme raison que dans run_pipeline.py : des que stdout n'est pas une vraie
# console Windows (redirige vers un fichier de log par le Planificateur de
# taches, par ex.), l'encodage retombe sur le codepage ANSI local et un print()
# accentue peut planter ou s'afficher en mojibake. reconfigure() est un no-op
# inoffensif quand stdout est deja UTF-8.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


def _repo_root():
    """
    Directory the launcher operates on.

    Frozen (PyInstaller --onefile): sys.executable is run_watchers.exe itself,
    dropped at the repo root by the user — use its own directory.
    Unfrozen (run as `python bootstrap.py` directly, e.g. for testing): use
    this file's directory, same convention as paths.py.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


ROOT = _repo_root()
VENV_DIR = ROOT / ".venv"
VENV_PYTHON = VENV_DIR / "Scripts" / "python.exe"
REQUIREMENTS = ROOT / "requirements.txt"
MARKER = VENV_DIR / ".requirements.sha256"


def _find_system_python():
    """Locate an interpreter that can create a venv: the 'py' launcher first, then 'python'."""
    for cmd in (["py", "-3"], ["python"], ["python3"]):
        try:
            subprocess.run(cmd + ["--version"], capture_output=True, check=True)
            return cmd
        except (OSError, subprocess.CalledProcessError):
            continue
    return None


def _ensure_venv():
    if VENV_PYTHON.exists():
        return
    print(f"[bootstrap] Aucun environnement virtuel trouvé — création dans {VENV_DIR} ...")
    system_python = _find_system_python()
    if not system_python:
        print(
            "[bootstrap] ERREUR : aucun interpréteur Python trouvé sur ce poste "
            "(ni 'py', ni 'python'). Installez Python 3.10+ depuis python.org "
            "(cocher « Add python.exe to PATH »), puis relancez.",
            file=sys.stderr,
        )
        sys.exit(1)
    subprocess.run(system_python + ["-m", "venv", str(VENV_DIR)], check=True)
    print("[bootstrap] Environnement virtuel créé.")


def _requirements_hash():
    return hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()


def _ensure_requirements():
    if not REQUIREMENTS.exists():
        print(f"[bootstrap] ERREUR : {REQUIREMENTS} introuvable.", file=sys.stderr)
        sys.exit(1)

    current_hash = _requirements_hash()
    if MARKER.exists() and MARKER.read_text().strip() == current_hash:
        return  # deja installe, requirements.txt inchange depuis

    print("[bootstrap] Installation des dépendances (requirements.txt) ...")
    subprocess.run([str(VENV_PYTHON), "-m", "pip", "install", "--upgrade", "pip"], check=True)
    subprocess.run([str(VENV_PYTHON), "-m", "pip", "install", "-r", str(REQUIREMENTS)], check=True)
    MARKER.write_text(current_hash)
    print("[bootstrap] Dépendances installées.")


def main():
    print("=" * 70)
    print("  OPTIONCHARTS WATCHERS — LANCEUR")
    print("=" * 70)
    _ensure_venv()
    _ensure_requirements()
    print("[bootstrap] Démarrage de run_pipeline.py ...\n")
    result = subprocess.run([str(VENV_PYTHON), "run_pipeline.py"], cwd=str(ROOT))
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
