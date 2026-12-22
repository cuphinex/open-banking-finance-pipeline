# open-banking-finance-pipeline

**Feed your AI agent your bank data safely — even in Europe.**

![Dashboard preview](preview.png)

Pulls balances and transactions via [Enable Banking](https://enablebanking.com) (PSD2) into a local SQLite database, then outputs checked JSON/Markdown reports (categories, recurring charges, anomalies). Credentials stay local, IBANs are masked, and all sample data here is fake.

## Try it (no bank account needed)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
python sample_data/generate_sample_db.py --out /tmp/sample_finance.db
python pipeline/build_report.py --db /tmp/sample_finance.db --rules config/rules.example.json --out /tmp/report
cat /tmp/report/report.md
```

## Connect your real banks

1. Create an app in Enable Banking and download its private key.
2. `cp .env.example sync/.env` and set `EB_APP_ID`, `EB_KEY_PATH`, `EB_REDIRECT_URL`.
3. `cd sync && python eb_sync.py banks --country PT --search <bank>`, then `python eb_sync.py link <bank>`.
4. Run `run-sync.sh` (cron) or `run-sync.ps1` (Windows) daily. Copy `config/rules.example.json` to `config/rules.json` to tweak categories.

## Built-in safety

- Idempotent upserts — re-running a sync never duplicates transactions.
- Integer cents only (`Decimal` in, no floats in totals).
- Reconciliation checks exit non-zero if a single cent doesn't match.
- React summary view included in `frontend/ReportDashboard.tsx`.

MIT license.
