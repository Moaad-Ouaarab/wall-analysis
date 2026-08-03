# Production deployment (Linux VM)

Runs the pipeline twice daily, Monday-Friday only (10:00 and 19:30,
`Africa/Casablanca` — markets are closed weekends, so the timer doesn't fire
then), via systemd timers, delivering `decision.pdf`, `wall_analysis_output.xlsx` and
`macro_sentiment_detail.xlsx` to a Telegram group on success, and a private
failure alert to the operator's own chat with the bot if all 3 retry attempts
fail. See `CONTEXT.md` for the pipeline itself; this covers only the
production wrapper (`run_production.py`, `telegram_notifier.py`, the systemd
units in this directory).

## 1. Telegram bot setup

1. Create a bot via [@BotFather](https://t.me/BotFather) (`/newbot`) — note the
   token it gives you.
2. Create the Telegram group, add the bot to it.
3. Get the group's chat id: send any message in the group, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and read the
   `"chat":{"id": ...}` for that group (group ids are negative numbers).
4. Get your own private chat id: DM the bot once (e.g. `/start`), then read the
   same `getUpdates` response for the `"chat":{"id": ...}` of your private
   message.

## 2. VM setup

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin wall-analysis
sudo mkdir -p /opt/wall-analysis
sudo chown wall-analysis:wall-analysis /opt/wall-analysis

sudo -u wall-analysis git clone https://github.com/Moaad-Ouaarab/wall-analysis.git /opt/wall-analysis
cd /opt/wall-analysis

sudo -u wall-analysis python3 -m venv .venv
sudo -u wall-analysis .venv/bin/pip install -r requirements.txt

sudo -u wall-analysis cp .env.example .env
sudo -u wall-analysis chmod 600 .env
sudo -u wall-analysis nano .env   # fill in all 8 values: OptionCharts creds,
                                  # LLM provider + key, and the 3 Telegram values from step 1
```

`market_cap.csv` ships versioned in the repo; refresh it by hand from time to
time with `python market_cap_downloader.py` (unchanged — this deployment does
not automate it).

## 3. Install the systemd units

```bash
sudo cp deploy/optioncharts-pipeline.service deploy/optioncharts-pipeline.timer \
    /etc/systemd/system/
sudo systemctl daemon-reload
```

## 4. Verify with a manual run before enabling the timer

```bash
sudo systemctl start optioncharts-pipeline.service
journalctl -u optioncharts-pipeline.service -f
```

Confirm the Telegram group receives the three files. To test the failure path,
temporarily break a credential in `.env` (e.g. rename `market_cap.csv` so
`wall_analysis.py` fails), run again, and confirm the *private* admin chat
(not the group) receives a failure alert after the 3 retries (~10-15 minutes
with the 5-minute waits) — then restore the credential/file.

## 5. Enable the schedule

```bash
sudo systemctl enable --now optioncharts-pipeline.timer
systemctl list-timers optioncharts-pipeline.timer
```

`list-timers` should show both the 10:00 and 19:30 `Africa/Casablanca` slots,
Monday-Friday only. `Persistent=true` in the timer unit means a weekday run
missed because the VM was off gets caught up automatically at the next boot;
weekends are simply never a valid trigger time, so nothing fires or catches up
then.

## Operational notes

- **Logs**: `journalctl -u optioncharts-pipeline.service` is the only log
  store — no separate log files are written. Check persistent storage exists
  (`ls /var/log/journal`) so history survives reboots; if absent, `sudo mkdir
  -p /var/log/journal && sudo systemctl restart systemd-journald`. Optionally
  cap retention, e.g. `sudo journalctl --vacuum-time=90d`, or set
  `SystemMaxUse=` in `/etc/systemd/journald.conf`.
- **Overlap**: not guarded against explicitly — systemd refuses to start a
  second instance of a `Type=oneshot` unit that's still active, and even a
  worst-case 3-attempt run (~45 min, 10 min run + 5 min wait each) is far
  shorter than the 9.5h/14.5h gap between the two daily slots.
- **Retries**: a failing run is retried 3 times total (5 min apart) by
  `run_production.py` before it gives up and alerts — but only on failure; a
  successful run sends the Telegram deliverables and exits immediately on the
  first attempt, no retry involved. Each attempt reruns the *entire* pipeline
  from scratch, including the LLM report call — a deterministic failure (e.g.
  a bug, not a transient network blip) costs up to 3x the LLM API spend before
  you're notified.
- **Secrets**: `.env` holds plaintext credentials (OptionCharts login, LLM API
  key, Telegram bot token) — keep it `chmod 600`, owned by the `wall-analysis`
  service user, never committed (already gitignored).
- **`run_pipeline.py` vs `run_production.py`**: `run_pipeline.py` is unchanged
  as a standalone, Telegram-free tool — run it directly (`python
  run_pipeline.py`) for a manual one-off run with no notification and no
  retry, exactly as before this deployment work. `run_production.py` is only
  the systemd wrapper: retry policy + Telegram delivery layered on top,
  nothing shared back into `run_pipeline.py` itself.
