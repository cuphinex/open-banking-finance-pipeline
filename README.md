# open-banking-finance-pipeline

Personal-finance automation built on PSD2 open banking: pull bank balances and transactions through
[Enable Banking](https://enablebanking.com), store them in SQLite, then run a deterministic,
self-validating reporting pipeline (categories, recurring charges, anomalies, reconciliation).

> **All data and rules in this repository are synthetic.** No real accounts, merchants or amounts are included.
> The `sample_data/` generator lets you run everything end to end without bank credentials.

## Problem

Banking apps show transactions one account at a time, with inconsistent categories and no way to check
that the numbers add up. I wanted one local, auditable source of truth across several banks, refreshed
daily and unattended, that I could trust for budgeting decisions.

## What it does

1. **Ingest** (`sync/eb_sync.py`): OAuth-style consent flow per bank, JWT (RS256) app auth, then a daily
   sync of balances and booked/pending transactions for every linked account into SQLite + a JSON export.
2. **Categorise** (`pipeline/build_report.py`): ordered regex rules from a JSON file; internal transfers
   between own accounts are detected and excluded from spending.
3. **Detect**: recurring charges (one charge per month for N months within a tolerance band) and
   anomalies (charges far above their category median).
4. **Validate**: accounting checks run on every build; the CLI exits non-zero if any fails.
5. **Report**: `report.json` + `report.md`, and a small React view (`frontend/ReportDashboard.tsx`).

```mermaid
flowchart LR
  Banks[(Banks via PSD2)] -->|Enable Banking API, JWT RS256| Sync[sync/eb_sync.py]
  Sync -->|idempotent upsert| DB[(SQLite)]
  Sample[sample_data/generate_sample_db.py] -.synthetic.-> DB
  DB --> Pipeline[pipeline/build_report.py]
  Rules[config/rules.json] --> Pipeline
  Pipeline --> Checks{Validation checks}
  Checks -->|pass| Out[report.json / report.md]
  Out --> UI[frontend/ReportDashboard.tsx]
  Cron[cron / Task Scheduler] --> Sync
```

## Engineering highlights

- **Idempotent ingestion**: stable transaction ids (bank id, or a content hash when the bank gives none),
  upserts instead of inserts, and stale pending transactions replaced when they book. Re-running a sync never duplicates rows.
- **Integer-cents arithmetic**: amounts parsed with `Decimal` and stored as integer cents; no floats in totals.
- **Reconciliation checks**: categories sum exactly to spending per month, internal transfers net to zero,
  and opening balance + movements must equal the bank-reported balance per account.
- **Zero-secret config**: credentials live only in a gitignored `.env` and key file; IBANs are masked in exports.
- **Pagination and history limits** handled (continuation keys, fallback to the 90-day PSD2 minimum).
- **Tests**: API client tested against a fake HTTP layer (no network, throwaway RSA key); pipeline tested
  on synthetic data, including a tampering test that proves reconciliation catches a 1-cent error.
- Runs unattended via `run-sync.sh` (cron) or `run-sync.ps1` (Windows Task Scheduler).

## Quickstart (no bank account needed)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
python sample_data/generate_sample_db.py --out /tmp/sample_finance.db
python pipeline/build_report.py --db /tmp/sample_finance.db --rules config/rules.example.json --out /tmp/report
cat /tmp/report/report.md
```

## Using it with real banks

1. Register an app in the Enable Banking control panel (restricted/personal mode) and download its private key.
2. `cp .env.example sync/.env` and fill in `EB_APP_ID`, `EB_KEY_PATH`, `EB_REDIRECT_URL`.
3. `cd sync && python eb_sync.py banks --country PT --search <bank>`, then `python eb_sync.py link <bank>`.
4. Schedule `run-sync.sh` daily; copy `config/rules.example.json` to `config/rules.json` (gitignored) and tune it.

## Layout

```
sync/         Enable Banking client, CLI, tests, schedulers
pipeline/     categorisation, detection, validation, reporting
sample_data/  synthetic SQLite generator
config/       example rules (synthetic)
frontend/     React dashboard component
tests/        pipeline tests
```

## License

MIT
