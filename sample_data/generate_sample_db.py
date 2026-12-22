#!/usr/bin/env python3
"""Generate a 100% synthetic SQLite database with the same schema sync/eb_sync.py writes.

Accounts, merchants and amounts are fictional. Deterministic (seeded) so reports are reproducible.
Usage: python sample_data/generate_sample_db.py --out /tmp/sample_finance.db [--months 6] [--seed 42]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    uid TEXT PRIMARY KEY, bank TEXT, name TEXT, iban TEXT, currency TEXT,
    balance_cents INTEGER, balance_type TEXT, balance_date TEXT, synced_at TEXT
);
CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY, account_uid TEXT, date TEXT, amount_cents INTEGER, currency TEXT,
    description TEXT, counterparty TEXT, status TEXT, raw TEXT
);
"""
ACCOUNTS = [  # uid, bank, name, masked iban, opening balance (cents) - must match config/rules.example.json
    ("acc-checking", "Demo Bank", "Checking", "XX00 **** 0001", 150000),
    ("acc-joint", "Demo Neobank", "Joint Checking", "XX00 **** 0002", 80000),
    ("acc-card", "Demo Bank", "Credit Card", "", 0),
]
MONTHLY = [  # account, day, description, cents (negative = debit)
    ("acc-checking", 1, "ACME CORP SALARY", 185000),
    ("acc-joint", 1, "BETA LTD SALARY", 120000),
    ("acc-joint", 1, "RENT - LANDLORD CO", -65000),
    ("acc-checking", 5, "CAR FINANCE LTD", -32000),
    ("acc-checking", 30, "LOAN INSTALMENT 0001", -11500),
    ("acc-joint", 8, "POWER CO ENERGY", None),
    ("acc-joint", 7, "TELECOM PLUS", -2990),
    ("acc-card", 12, "STREAMING SERVICE", -1199),
    ("acc-card", 15, "AI ASSISTANT PRO", -2200),
    ("acc-card", 20, "CLOUD STORAGE", -299),
    ("acc-checking", 2, "TRANSFER TO OWN ACCOUNT", -30000),
    ("acc-joint", 2, "INTERNAL TRANSFER IN", 30000),
]
VARIABLE = [  # description, min, max (cents, debit), account
    ("SUPERMARKET FRESH", 1500, 9000, "acc-joint"), ("CORNER BAKERY", 200, 900, "acc-joint"),
    ("FUEL STATION", 3000, 6000, "acc-checking"), ("MOTORWAY TOLL", 150, 1200, "acc-checking"),
    ("CAFE CENTRAL", 150, 700, "acc-card"), ("PIZZA PLACE", 1200, 3500, "acc-card"),
    ("ONLINE STORE", 1000, 6000, "acc-card"), ("PHARMACY", 500, 2500, "acc-joint"),
    ("METRO CARD", 400, 4000, "acc-checking"),
]


def month_starts(n: int, today: date) -> list[date]:
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        out.append(date(y, m, 1))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return sorted(out)


def tx_id(*parts) -> str:
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:32]


def generate(out: Path, months: int = 6, seed: int = 42, today: date | None = None) -> dict:
    rnd = random.Random(seed)
    today = today or date(2026, 6, 30)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    conn = sqlite3.connect(out)
    conn.executescript(SCHEMA)
    rows = []
    for start in month_starts(months, today):
        last = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        for acc, day, desc, cents in MONTHLY:
            d = start.replace(day=min(day, last.day))
            if d > today:
                continue
            rows.append((acc, d, desc, cents if cents is not None else -rnd.randint(3800, 5200)))
        for desc, lo, hi, acc in VARIABLE:
            for _ in range(rnd.randint(2, 6)):
                d = start + timedelta(days=rnd.randint(0, last.day - 1))
                if d <= today:
                    rows.append((acc, d, desc, -rnd.randint(lo, hi)))
    # one deliberate outlier so the anomaly detector has something to find
    rows.append(("acc-card", today - timedelta(days=10), "ELECTRONICS MEGASTORE", -89900))
    for i, (acc, d, desc, cents) in enumerate(rows):
        conn.execute("INSERT INTO transactions VALUES (?,?,?,?,?,?,?,?,?)",
                     (tx_id(acc, d, desc, cents, i), acc, d.isoformat(), cents, "EUR", desc, desc, "BOOK",
                      json.dumps({"synthetic": True})))
    for uid, bank, name, iban, opening in ACCOUNTS:
        total = sum(c for a, _, _, c in rows if a == uid)
        conn.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?,?)",
                     (uid, bank, name, iban, "EUR", opening + total, "CLBD", today.isoformat(),
                      today.isoformat() + "T08:00:00+00:00"))
    conn.commit()
    conn.close()
    return {"db": str(out), "transactions": len(rows), "accounts": len(ACCOUNTS)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=Path("/tmp/sample_finance.db"))
    ap.add_argument("--months", type=int, default=6)
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()
    print(json.dumps(generate(a.out, a.months, a.seed)))
