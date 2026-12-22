#!/usr/bin/env python3
"""Build a validated spending report from the SQLite database written by sync/eb_sync.py.

Deterministic, rule-based pipeline (no LLM in the loop):
  load -> categorise (regex rules) -> drop internal transfers -> monthly totals ->
  recurring-charge detection -> anomaly detection -> reconciliation checks -> JSON + Markdown.

All money is handled as integer cents. Exit code is 1 if any validation check fails.

Usage:
  python pipeline/build_report.py --db /tmp/sample_finance.db --rules config/rules.example.json --out /tmp/report
Env fallbacks: FINANCE_DB, FINANCE_RULES, REPORT_DIR.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, asdict
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


@dataclass
class Tx:
    id: str
    account: str
    date: str
    cents: int
    description: str
    category: str = ""

    @property
    def month(self) -> str:
        return self.date[:7]


def eur(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100:,}.{cents % 100:02d} EUR"


def load(db: Path) -> tuple[list[dict], list[Tx]]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    accounts = [dict(r) for r in conn.execute("SELECT uid, bank, name, currency, balance_cents FROM accounts")]
    txs = [Tx(r["id"], r["account_uid"], r["date"], int(r["amount_cents"]), r["description"] or "")
           for r in conn.execute("SELECT * FROM transactions WHERE status != 'PDNG' ORDER BY date, id")]
    conn.close()
    return accounts, txs


def normalise(desc: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[0-9#*/.-]+", " ", desc.lower())).strip()


def categorise(txs: list[Tx], rules: dict) -> None:
    compiled = [(c["name"], re.compile(c["pattern"], re.I)) for c in rules["categories"]]
    transfer = re.compile("|".join(rules.get("transfer_patterns", [])) or r"$^", re.I)
    for t in txs:
        if transfer.search(t.description):
            t.category = "Transfer"
            continue
        t.category = next((n for n, rx in compiled if rx.search(t.description)), rules.get("fallback_category", "Other"))


def monthly_totals(txs: list[Tx]) -> dict:
    out: dict = defaultdict(lambda: {"income": 0, "spending": 0, "by_category": defaultdict(int)})
    for t in txs:
        if t.category == "Transfer":
            continue
        m = out[t.month]
        if t.cents >= 0:
            m["income"] += t.cents
        else:
            m["spending"] += -t.cents
            m["by_category"][t.category] += -t.cents
    return {k: {**v, "by_category": dict(sorted(v["by_category"].items(), key=lambda kv: -kv[1]))}
            for k, v in sorted(out.items())}


def recurring(txs: list[Tx], rules: dict) -> list[dict]:
    cfg = rules.get("recurring", {})
    min_months, tol = cfg.get("min_months", 3), cfg.get("amount_tolerance_pct", 10) / 100
    groups: dict = defaultdict(list)
    for t in txs:
        if t.cents < 0 and t.category != "Transfer":
            groups[normalise(t.description)].append(t)
    found = []
    for key, items in groups.items():
        by_month: dict = defaultdict(list)
        for t in items:
            by_month[t.month].append(-t.cents)
        if len(by_month) < min_months or any(len(v) > 1 for v in by_month.values()):
            continue  # must be ~one charge per month
        amounts = [v[0] for v in by_month.values()]
        med = int(statistics.median(amounts))
        if all(abs(a - med) <= med * tol for a in amounts):
            found.append({"merchant": items[0].description, "category": items[0].category,
                          "monthly_cents": med, "months": len(by_month), "last_seen": max(t.date for t in items)})
    return sorted(found, key=lambda r: -r["monthly_cents"])


def anomalies(txs: list[Tx], rules: dict) -> list[dict]:
    cfg = rules.get("anomaly", {})
    mult, floor = cfg.get("multiplier", 3.0), cfg.get("min_amount_cents", 5000)
    by_cat: dict = defaultdict(list)
    for t in txs:
        if t.cents < 0 and t.category != "Transfer":
            by_cat[t.category].append(t)
    out = []
    for cat, items in by_cat.items():
        if len(items) < 4:
            continue
        med = statistics.median(-t.cents for t in items)
        for t in items:
            if -t.cents >= floor and -t.cents > med * mult:
                out.append({"date": t.date, "description": t.description, "category": cat,
                            "amount_cents": t.cents, "category_median_cents": int(med)})
    return sorted(out, key=lambda r: r["amount_cents"])


def validate(accounts: list[dict], txs: list[Tx], months: dict, rules: dict) -> list[dict]:
    checks = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    ids = [t.id for t in txs]
    check("unique transaction ids", len(ids) == len(set(ids)), f"{len(ids)} rows")
    check("every transaction categorised", all(t.category for t in txs))
    check("amounts are integer cents", all(isinstance(t.cents, int) for t in txs))
    for m, v in months.items():
        raw = sum(-t.cents for t in txs if t.month == m and t.cents < 0 and t.category != "Transfer")
        check(f"{m} categories sum to spending", sum(v["by_category"].values()) == v["spending"] == raw)
    transfers = sum(t.cents for t in txs if t.category == "Transfer")
    check("internal transfers net to zero", transfers == 0, eur(transfers))
    for a in accounts:
        opening = rules.get("opening_balances_cents", {}).get(a["uid"])
        if opening is None:
            continue
        moved = sum(t.cents for t in txs if t.account == a["uid"])
        check(f"balance reconciles: {a['name']}", opening + moved == a["balance_cents"],
              f"{eur(opening)} + {eur(moved)} vs {eur(a['balance_cents'])}")
    return checks


def markdown(rep: dict) -> str:
    lines = ["# Finance report", "", "## Accounts", ""]
    lines += [f"- {a['name']} ({a['bank']}): {eur(a['balance_cents'])}" for a in rep["accounts"]]
    lines += ["", "## Monthly", "", "| Month | Income | Spending | Top category |", "|---|---|---|---|"]
    for m, v in rep["months"].items():
        top = next(iter(v["by_category"].items()), ("-", 0))
        lines.append(f"| {m} | {eur(v['income'])} | {eur(v['spending'])} | {top[0]} ({eur(top[1])}) |")
    lines += ["", "## Recurring charges", ""]
    lines += [f"- {r['merchant']} ({r['category']}): {eur(r['monthly_cents'])}/month over {r['months']} months"
              for r in rep["recurring"]]
    lines += ["", "## Anomalies", ""]
    lines += [f"- {a['date']} {a['description']}: {eur(a['amount_cents'])} (category median {eur(a['category_median_cents'])})"
              for a in rep["anomalies"]] or ["- none"]
    lines += ["", "## Validation", ""]
    lines += [f"- [{'x' if c['ok'] else ' '}] {c['check']} {c['detail']}".rstrip() for c in rep["checks"]]
    return "\n".join(lines) + "\n"


def build(db: Path, rules_path: Path) -> dict:
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    accounts, txs = load(db)
    categorise(txs, rules)
    months = monthly_totals(txs)
    return {
        "accounts": accounts,
        "months": months,
        "recurring": recurring(txs, rules),
        "anomalies": anomalies(txs, rules),
        "checks": validate(accounts, txs, months, rules),
        "transaction_count": len(txs),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build a validated finance report from SQLite.")
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("FINANCE_DB", "/tmp/sample_finance.db")))
    default_rules = HERE / "config" / ("rules.json" if (HERE / "config" / "rules.json").exists() else "rules.example.json")
    ap.add_argument("--rules", type=Path, default=Path(os.environ.get("FINANCE_RULES", default_rules)))
    ap.add_argument("--out", type=Path, default=Path(os.environ.get("REPORT_DIR", "out")))
    a = ap.parse_args(argv)
    rep = build(a.db, a.rules)
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "report.json").write_text(json.dumps(rep, indent=2), encoding="utf-8")
    (a.out / "report.md").write_text(markdown(rep), encoding="utf-8")
    failed = [c for c in rep["checks"] if not c["ok"]]
    print(f"{rep['transaction_count']} transactions, {len(rep['months'])} months, "
          f"{len(rep['recurring'])} recurring, {len(rep['anomalies'])} anomalies, "
          f"{len(rep['checks']) - len(failed)}/{len(rep['checks'])} checks passed -> {a.out}")
    for c in failed:
        print("FAILED:", c["check"], c["detail"], file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
