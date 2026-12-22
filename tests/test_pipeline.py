import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "pipeline"), str(ROOT / "sample_data")]

import build_report  # noqa: E402
import generate_sample_db  # noqa: E402

RULES = ROOT / "config" / "rules.example.json"


def make(tmp_path):
    db = tmp_path / "f.db"
    generate_sample_db.generate(db, months=6, seed=7, today=date(2026, 6, 30))
    return db


def test_all_checks_pass_on_synthetic_data(tmp_path):
    rep = build_report.build(make(tmp_path), RULES)
    assert rep["checks"] and all(c["ok"] for c in rep["checks"]), [c for c in rep["checks"] if not c["ok"]]
    assert len(rep["months"]) == 6


def test_recurring_and_anomaly_detection(tmp_path):
    rep = build_report.build(make(tmp_path), RULES)
    merchants = {r["merchant"] for r in rep["recurring"]}
    assert {"RENT - LANDLORD CO", "STREAMING SERVICE", "CAR FINANCE LTD"} <= merchants
    assert "SUPERMARKET FRESH" not in merchants  # several charges a month -> not a subscription
    assert [a["description"] for a in rep["anomalies"]] == ["ELECTRONICS MEGASTORE"]


def test_reconciliation_catches_tampering(tmp_path):
    db = make(tmp_path)
    with sqlite3.connect(db) as c:
        c.execute("UPDATE accounts SET balance_cents = balance_cents + 1 WHERE uid='acc-card'")
    rep = build_report.build(db, RULES)
    bad = [c["check"] for c in rep["checks"] if not c["ok"]]
    assert bad == ["balance reconciles: Credit Card"]


def test_cli_exit_code(tmp_path):
    assert build_report.main(["--db", str(make(tmp_path)), "--rules", str(RULES), "--out", str(tmp_path / "o")]) == 0
    assert (tmp_path / "o" / "report.md").read_text().startswith("# Finance report")


def test_eur_formatting():
    assert build_report.eur(-123456) == "-1,234.56 EUR" and build_report.eur(5) == "0.05 EUR"
