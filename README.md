# OptionCharts Watchers

A collection of scripts to automate downloading data from OptionCharts and performing wall analysis.

## Project Structure

```
run_pipeline.py                master entry point — runs the 4 steps transactionally
paths.py                       single source of truth for every file location
optioncharts_client.py         shared download core (session, login, fetch)
optioncharts_downloader.py     stock endpoint table      → optioncharts_downloads/
optioncharts_etf_downloader.py ETF endpoint table        → optioncharts_etf_downloads/
macro_sentiment_summary.py     ETF sentiment             → outputs/macro_sentiment_*
wall_analysis.py               single-stock walls        → outputs/wall_analysis_output.xlsx
generate_report.py             LLM decision report       → outputs/decision.{md,pdf}
market_cap_downloader.py       (optional) refreshes market_cap.csv
run_production.py              production entry point — retry + Telegram notification wrapper
telegram_notifier.py           Telegram delivery: success → group, failure → private chat

tests/                         all test suites — see Tests below
outputs/                       every generated artifact  (gitignored except *_history.csv)
deploy/                        systemd units + DEPLOY.md — unattended VM deployment
archive/                       superseded code + artifacts, frozen — see archive/README.md
```

**Where files live.** Every path is defined once, in `paths.py`, and is absolute
(anchored on the repo root rather than the working directory) — so a script
writes to the same place whether it is launched from the repo, from `tests/`, or
as a subprocess of `run_pipeline.py`. Inputs stay at the root
(`optioncharts_downloads/`, `market_cap.csv`); everything generated goes to
`outputs/`. To move an artifact, change `paths.py` — nothing else.

**What is versioned.** `outputs/` is gitignored *except* the cumulative history
files (`wall_history.csv`, `macro_sentiment_history.csv`): those are the
day-over-day validation record and are not reproducible from a re-run.

## Production Deployment

For an unattended deployment on a Linux VM — systemd timers running the
pipeline twice daily, with results delivered to a Telegram group and failure
alerts sent privately — see `deploy/DEPLOY.md`. `run_production.py` is the
service entry point: it wraps `run_pipeline.py` with a 3-attempt retry policy
and owns all Telegram notification; `run_pipeline.py` itself stays
Telegram-agnostic and single-attempt, exactly as when run by hand.

For a Windows host instead, `run_watchers.exe` (built from `bootstrap.py`) is
a self-contained launcher that creates `.venv`, installs `requirements.txt`,
and runs `run_production.py` — see `WINDOWS.md`.

## Setup

1. **Clone the repository** (or download the files).
2. **Create a virtual environment** (recommended):
   ```bash
   python -m venv venv
   # On Windows:
   venv\Scripts\activate
   # On macOS/Linux:
   source venv/bin/activate
   ```
3. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
4. **Configure Environment Variables**:
   Copy the `.env.example` file to `.env` and fill in your OptionCharts credentials:
   ```bash
   cp .env.example .env
   ```
   Edit `.env` to include your actual login details:
   ```
   OPTIONCHARTS_EMAIL=your_email@example.com
   OPTIONCHARTS_PASSWORD=your_password
   ```

## Usage

### Single-Command Full Execution (Recommended)
Run the entire end-to-end workflow sequentially:
```bash
python run_pipeline.py
```

*Optional flags for `run_pipeline.py`:*
- `--skip-download` : Skip data downloading if CSVs are already downloaded.

The run is all-or-nothing: artifacts are snapshotted before it starts, and any
failed step restores them. If the pre-run snapshot itself fails, the pipeline
aborts *before* touching anything rather than running without a safety net.

### Individual Step Execution
1. **Download Data**:
   ```bash
   python optioncharts_downloader.py
   python optioncharts_etf_downloader.py
   ```
2. **Analyze Data**:
   ```bash
   python macro_sentiment_summary.py
   python wall_analysis.py
   ```
3. **Generate the decision report** (one LLM call):
   ```bash
   python generate_report.py
   ```
   Paths default to `outputs/`; override with `--shortlist`, `--macro`, `--out`.

### Tests

Every suite lives in `tests/` and needs no test framework — the stdlib is enough.

```bash
python tests/run_all.py                      # all suites, exit code 0/1
python tests/test_macro_sentiment_summary.py # one suite
python macro_sentiment_summary.py --test     # same suite, via the module flag
python generate_report.py --test
```

The `--test` flags delegate to `tests/`, so all three entry points run the same
code. Suites work from any working directory.

## Macro sentiment summary (ETF)

`macro_sentiment_summary.py` replaces the wall-based macro module for the ETF
side (now `archive/macro_wall_analysis_legacy.py`).
It **computes no verdict, calls no API and writes no narrative**: it condenses
the raw optioncharts ETF exports into a compact, deterministic summary that a
downstream LLM interprets. Python measures, the LLM judges.

### What changed vs. the legacy module

The wall logic is gone entirely — no `build_walls`, no 3-EM radius, no
ATTAQUE/DEFENSE camps, no `verdict_agrege`, no run-relative percentile
thresholds, no `macro_composite.csv`. The radius rejected most of the flow
(buckets at 100 % "insufficient data"), the short bucket never had a wall
because open interest sits on the monthlies, and the camps mixed the gamma and
directional conventions into contradictory readings.

The refactor measures **all** the flow of each bucket, with no spatial filter:
signed dealer gamma, net direction, volatility regime and term structure.
Flows beyond 60 DTE are no longer silently dropped — they are aggregated into a
dedicated `hors_horizon` block (the case that motivated this: a $38.5 M SPY put
at 77 DTE, the single largest order in the file, was invisible in the old
aggregate).

### Usage

```bash
python macro_sentiment_summary.py                       # default paths
python macro_sentiment_summary.py --input-dir optioncharts_etf_downloads \
                                  --out-prefix macro_sentiment
python macro_sentiment_summary.py --test                # built-in unit tests
```

Universe: SPY and QQQ. Horizons: `short` 0-5 DTE, `mid` 6-20, `long` 21-60,
everything from 61 DTE up in `hors_horizon`.

### Outputs

| File | Role |
|---|---|
| `macro_sentiment_summary.csv` | Main deliverable — multi-block CSV, `;` separator, `.` decimal |
| `macro_sentiment_detail.xlsx` | Audit workbook: `Flow_Scored` (row-by-row flow) and `Bucket_Summary` (blocks A + B) |
| `macro_sentiment_history.csv` | Daily append of block A with `signal_date`; re-running the same day replaces the day's rows instead of duplicating them |

Every historized value is **absolute** — no percentile or run median anywhere —
so rows stay comparable from one day to the next. That was a blocking defect of
the legacy version.

### Structure of the multi-block CSV

The file opens with a comment header that is part of the contract: it is the
LLM's reading key, and it is generated from the module constants so it can
never drift out of sync with the thresholds in the code.

| Block | Grain | Content |
|---|---|---|
| `[BLOC_A_SENTIMENT_PAR_HORIZON]` | 6 rows (ticker × bucket) | `n_flux`, `flux_brut_musd`, `taux_exploitable`, `gex_ratio`, `net_flow`, `skew`, `put_call_value`, `concordance`, `iv_bucket` |
| `[BLOC_B_STRUCTURE]` | 6 rows | `oi_top3_strikes`, `oi_concentration`, `vol_oi_ratio` |
| `[BLOC_C_REGIME_VOL]` | 1 row per ticker | `spot`, `iv30`, `iv_rank`, `term_slope`, `skew_global` |
| `[BLOC_D_HORS_HORIZON]` | 1 row per ticker | Aggregate of flows beyond 60 DTE + description of the largest order |
| `[BLOC_E_TOP_FLUX]` | 15 rows | Largest orders of the day by notional, all buckets pooled |

A missing input table degrades cleanly: the affected block is emitted with a
single `# table absente : <name>` line, every other block is still produced,
and the run never crashes.

### Reading key for the indicators

| Indicator | Reading |
|---|---|
| `gex_ratio` | Signed dealer gamma, range [-1, +1]. One rule, no exception, regardless of option type: the aggressor **buys** → the dealer sells the option → dealer **short gamma** → he amplifies (sign −1); the aggressor **sells** → dealer **long gamma** → he dampens (sign +1). Each flow is weighted `size / sqrt(dte)` as a gamma proxy. `> +0.10` dealers long gamma, market anchored, volatility crushed; `< -0.10` dealers short gamma, moves amplified; in between, neutral. |
| `net_flow` | Directional flow from the provider's `sentiment` column, in notional, range [-1, +1]. Neutral flows sit in the denominator and dilute the signal on purpose. |
| `skew` | Mean IV of OTM puts (93-97 % of spot) minus mean IV of OTM calls (103-107 %), in vol points. High skew = demand for protection = defensive bias. Fewer than 2 contracts on either side → `NA`. |
| `put_call_value` | Put notional / call notional over the bucket's flow. |
| `concordance` | Number of the three signals above (0-3) pointing the same way, using **absolute** thresholds: `net_flow` ±0.10, `skew` bearish > 3.0 / bullish < 0.0 vol points, `put_call` bearish > 1.30 / bullish < 0.77. An `NA` signal does not count. The CSV ships the three raw values *and* the concordance — the LLM decides the verdict, not the script. |
| `taux_exploitable` | Share of executions carrying a sign, i.e. `1 − share of mid-spread fills`. Below 0.40, or fewer than 10 flows, treat the bucket as unreliable. |
| `oi_concentration` | Open interest of the top 3 strikes / total OI of the bucket. Strikes are shipped raw — no wall selection, no distance to spot; the LLM judges their relevance. |
| `vol_oi_ratio` | Day volume / open interest. `> 1` = fresh positioning; low = old structure. |
| `term_slope` | `iv_bucket_short / iv_bucket_long`. `> 1` = backwardation = immediate stress priced; `< 1` = contango = normal regime. |

Note on the IV columns: `skew`, `iv_bucket`, `skew_global` and `term_slope` are
derived from the *Highest implied volatility by contract* export, which is a
tail screener — for SPY/QQQ it returns deep-OTM strikes only, so these columns
are frequently `NA`. That is honest degradation, not a bug.

### Input tables

Used: options flow (main source), most active options by ticker, highest IV by
contract, high/low IV rank, highest open interest by contract, most active
options by contract. Files are matched by name pattern, case-insensitive and
tolerant of dates in the filename.

Deliberately ignored: *highest open interest by ticker* and *highest implied
volatility by ticker* (ticker-level duplicates of the most-active-by-ticker
table), and *unusual option activity by contract* (a subset of the flow already
covered, with fewer columns). This choice is documented in the module docstring.

