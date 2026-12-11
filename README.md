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
premium_synthesis.py           ETF + stock premium sell/buy/hold → outputs/{etf,stock}_premium_synthesis.{xlsx,csv}
zonebourse_levels.py           (manual) Zonebourse S/R + trends → Technique sheet, outputs/technical_levels.csv
history_archiver.py            snapshot archive          → history/ (raw zips + monthly tables)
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

## Premium synthesis (ETF and stocks)

`premium_synthesis.py` runs as pipeline step 4, right after the stock wall
engine, and is independent of it. It runs the same engine on two markets
(`MARKETS`). Each liquid name is classified as **PRIME À VENDRE**, **PRIME À
ACHETER** or **NE RIEN FAIRE**, together with the wall to place the strike
behind.

| Market | Universe |
|---|---|
| `etf` | `most_active_etf_options.csv`: price 10–100 $, OI ≥ 100k, day option volume ≥ 10k. Leveraged, inverse and volatility ETFs are excluded through a hand-maintained `ETF_CATEGORIES`, because names are unreliable (VXX exports as "Barclays Bank PLC"). |
| `stock` | `most_active_stock_options.csv`: OI ≥ 1M, **30-day average** option volume ≥ 100k (day volume / "Avg Daily Volume %"), no price filter. **Earnings are not filtered** because OptionCharts gives no earnings date; the workbook warns about it. |

For every name the engine then:

1. **Collects live data** from OptionCharts (logged in): spot, IV 30d, HV 30d,
   IV Rank and Percentile, OI by strike for every expiry ≤ 92 days, and the
   gamma flip over the 1M and 3M expiry sets.
2. **Classifies**:
   - sell when IV/HV ≥ 1.2, IV Percentile ≥ 50 % and spot is above the 1M flip;
   - buy when IV/HV ≤ 0.9, IV Percentile ≤ 30 % and spot is below the 1M flip;
   - hold otherwise, with the reason given.
3. **Prepares execution**: cumulative walls per strike, weighted by 1/√DTE.
   The put wall is taken below spot and the call wall above. Each 1M wall
   carries its dominant expiry, its distance in expected moves *at that
   expiry*, and P(touch) = 2·N(−distance).

Outputs, per market (`etf_` or `stock_` prefix, under `outputs/`):

| File | Role |
|---|---|
| `<market>_premium_synthesis.xlsx` | Formula-driven workbook (`Synthese`, `Donnees`, `Parametres`, `Exclus`, `Lecture`); thresholds editable in `Parametres` |
| `<market>_premium_synthesis.csv` | Same results computed in Python with the market's thresholds, archived for backtests |
| `<market>_premium_oi_by_strike.csv` | Raw OI by strike and expiry (≤ 3M), archived so walls can be recomputed under other rules |

The workbook formulas and the Python functions implement the same rules. A rule
changed in one place must be changed in the other.

The step is transactional like the others. A single name that fails to
download is moved to `Exclus`; only a global failure (login, empty universe,
nothing collected) fails the step. To run a single market:
`python premium_synthesis.py --market stock`.

`history_archiver.py` adds every file to each run's zip under
`<market>_premium/`, and consolidates the CSVs under `history/tables/output/`.
Reload them with `load_history("stock_premium_synthesis")` or
`load_history("etf_premium_oi_by_strike")`.

## Zonebourse technical levels (one click per name, automatic extraction)

`zonebourse_levels.py` adds the Zonebourse "Tendances analyse technique" table
(trend, support and resistance for the short, medium and long term) to the
names classified PRIME À VENDRE / PRIME À ACHETER.

Zonebourse refuses programmatic access (anti-bot protection, HTTP 403). No
program loads its pages on its own: every page is displayed by the user, in
their own browser.

**One-time setup: create the bookmark.** Run
`python zonebourse_levels.py --bookmarklet`, copy the printed `javascript:...`
line, and paste it as the URL of a new bookmark named "Export Zonebourse". The
readable source is `tools/zonebourse_export.js`.

**Daily, after the morning run:**

1. `python zonebourse_levels.py --open` opens one browser tab for each selected
   name that has no table for today yet. The tab goes to the name's Graphiques
   page when its URL is known in `zonebourse_urls.csv`, and to the Zonebourse
   search otherwise.
2. On each Graphiques page, **click the "Export Zonebourse" bookmark**. It
   downloads `zonebourse_<TICKER>_<YYYYMMDD>.json` to the Downloads folder, with
   no save dialog. On a page without the table it shows a warning instead.
3. `python zonebourse_levels.py`:
   - moves today's exports from Downloads (or `ZONEBOURSE_DOWNLOADS_DIR`) to
     `zonebourse_pages/`;
   - learns new Graphiques URLs into `zonebourse_urls.csv`;
   - fills the **Technique** sheet of both workbooks;
   - writes `outputs/technical_levels.csv` and archives it under the day's
     snapshot (`load_history("technical_levels")`).

Pages saved by hand (Ctrl+S as `zonebourse_pages/<TICKER>.html`) still work.
A saved search-results page teaches the program the name's Graphiques URL.

The Technique sheet compares each 1M wall to the nearest support or
resistance. It flags **Confluence** when the two are within the threshold
(cell `B3`, default 2 %), and warns when the short-term trend runs against the
side being sold.

Only files from the same day are used. When a name has several files, the most
recent one wins, but a file without a table never erases a table already read.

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

