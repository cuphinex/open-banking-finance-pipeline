#!/usr/bin/env python3
"""Open banking sync via Enable Banking (PSD2 AIS, restricted / personal-use mode).

Commands:
  banks   List banks (ASPSPs) available in a country
  link    Authorise a bank (opens the bank's login), store the session, run an initial sync
  status  Show stored sessions and how long each consent is still valid
  sync    Fetch balances + transactions for every linked account into SQLite and export JSON
  export  Rebuild data/export.json from the local database
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
import uuid
import webbrowser
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import jwt
import requests

API = "https://api.enablebanking.com"
ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("EB_DATA_DIR") or ROOT / "data")
SESSIONS_FILE = DATA / "sessions.json"
DB_FILE = DATA / "finance.db"
EXPORT_FILE = DATA / "export.json"

DEFAULT_CONSENT_DAYS = 90
MAX_CONSENT_DAYS = 180
# Preferred balance types, most useful first (ISO 20022 codes).
BALANCE_PREFERENCE = ["ITAV", "CLAV", "XPCD", "ITBD", "CLBD", "OPBD"]


# --------------------------------------------------------------------------- config

def load_env(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def cfg(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Missing {name}. Copy .env.example to .env and fill it in.")
    return value


def private_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows: ACLs apply instead


# --------------------------------------------------------------------------- API client

class EBError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"Enable Banking API error {status}: {body[:500]}")
        self.status = status
        self.body = body


class EnableBanking:
    def __init__(self, app_id: str, private_key: bytes, http: requests.Session | None = None):
        self.app_id = app_id
        self.private_key = private_key
        self.http = http or requests.Session()
        self._token: str | None = None
        self._token_exp = 0

    def _auth_header(self) -> dict[str, str]:
        now = int(time.time())
        if self._token is None or now > self._token_exp - 60:
            self._token_exp = now + 3600
            self._token = jwt.encode(
                {"iss": "enablebanking.com", "aud": "api.enablebanking.com",
                 "iat": now, "exp": self._token_exp},
                self.private_key,
                algorithm="RS256",
                headers={"kid": self.app_id},
            )
        return {"Authorization": f"Bearer {self._token}"}

    def _call(self, method: str, path: str, **kwargs) -> dict:
        resp = self.http.request(method, API + path, headers=self._auth_header(), timeout=30, **kwargs)
        if resp.status_code >= 400:
            raise EBError(resp.status_code, resp.text)
        return resp.json()

    def aspsps(self, country: str) -> list[dict]:
        return self._call("GET", "/aspsps", params={"country": country})["aspsps"]

    def start_auth(self, aspsp: dict, redirect_url: str, valid_until: datetime,
                   psu_type: str, state: str) -> dict:
        body = {
            "access": {"valid_until": valid_until.isoformat()},
            "aspsp": {"name": aspsp["name"], "country": aspsp["country"]},
            "state": state,
            "redirect_url": redirect_url,
            "psu_type": psu_type,
        }
        return self._call("POST", "/auth", json=body)

    def create_session(self, code: str) -> dict:
        return self._call("POST", "/sessions", json={"code": code})

    def get_session(self, session_id: str) -> dict:
        return self._call("GET", f"/sessions/{session_id}")

    def balances(self, account_uid: str) -> list[dict]:
        return self._call("GET", f"/accounts/{account_uid}/balances").get("balances", [])

    def transactions(self, account_uid: str, date_from: date, date_to: date | None = None) -> list[dict]:
        params: dict[str, str] = {"date_from": date_from.isoformat()}
        if date_to:
            params["date_to"] = date_to.isoformat()
        out: list[dict] = []
        while True:
            page = self._call("GET", f"/accounts/{account_uid}/transactions", params=params)
            out.extend(page.get("transactions", []))
            key = page.get("continuation_key")
            if not key:
                return out
            params["continuation_key"] = key


def client() -> EnableBanking:
    key_path = Path(cfg("EB_KEY_PATH")).expanduser()
    if not key_path.is_absolute():
        key_path = ROOT / key_path
    if not key_path.exists():
        sys.exit(f"Private key not found: {key_path}")
    return EnableBanking(cfg("EB_APP_ID"), key_path.read_bytes())


# --------------------------------------------------------------------------- sessions

def load_sessions() -> list[dict]:
    if not SESSIONS_FILE.exists():
        return []
    return json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))


def save_sessions(sessions: list[dict]) -> None:
    private_write(SESSIONS_FILE, json.dumps(sessions, indent=2, ensure_ascii=False))


def find_aspsp(aspsps: list[dict], name: str) -> dict:
    exact = [a for a in aspsps if a["name"].lower() == name.lower()]
    if exact:
        return exact[0]
    partial = [a for a in aspsps if name.lower() in a["name"].lower()]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        sys.exit(f"No bank matches '{name}'. Run: python eb_sync.py banks --search <text>")
    names = ", ".join(a["name"] for a in partial)
    sys.exit(f"'{name}' is ambiguous: {names}. Use the exact name.")


def consent_valid_until(aspsp: dict, now: datetime) -> datetime:
    max_seconds = aspsp.get("maximum_consent_validity")
    days = DEFAULT_CONSENT_DAYS if not max_seconds else min(int(max_seconds) // 86400, MAX_CONSENT_DAYS)
    # Small margin so we never request more than the bank allows.
    return now + timedelta(days=max(days, 1)) - timedelta(minutes=5)


def code_from_redirect(redirect: str, expected_state: str) -> str:
    query = parse_qs(urlparse(redirect.strip()).query)
    if "error" in query:
        sys.exit(f"Bank returned an error: {query['error'][0]} {query.get('error_description', [''])[0]}")
    if query.get("state", [None])[0] != expected_state:
        sys.exit("State mismatch: this redirect does not belong to this authorisation. Start again.")
    if "code" not in query:
        sys.exit("No 'code' in that URL. Paste the full address you were redirected to.")
    return query["code"][0]


# --------------------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    uid TEXT PRIMARY KEY, bank TEXT, name TEXT, iban TEXT, currency TEXT,
    balance_cents INTEGER, balance_type TEXT, balance_date TEXT, synced_at TEXT
);
CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY, account_uid TEXT, date TEXT, amount_cents INTEGER, currency TEXT,
    description TEXT, counterparty TEXT, status TEXT, raw TEXT
);
CREATE INDEX IF NOT EXISTS ix_tx_account_date ON transactions(account_uid, date);
"""


def db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE)
    conn.executescript(SCHEMA)
    return conn


def to_cents(amount: str | float) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal(1)))


def pick_balance(balances: list[dict]) -> dict | None:
    by_type = {b.get("balance_type"): b for b in balances}
    for t in BALANCE_PREFERENCE:
        if t in by_type:
            return by_type[t]
    return balances[0] if balances else None


def normalize_tx(tx: dict, account_uid: str) -> dict:
    money = tx.get("transaction_amount") or {}
    cents = to_cents(money.get("amount", "0"))
    debit = tx.get("credit_debit_indicator") == "DBIT"
    if debit:
        cents = -abs(cents)
    party = (tx.get("creditor") if debit else tx.get("debtor")) or {}
    remittance = tx.get("remittance_information") or []
    description = " ".join(r for r in remittance if r).strip() or party.get("name") or ""
    tx_date = tx.get("booking_date") or tx.get("value_date") or tx.get("transaction_date") or ""
    status = tx.get("status") or "BOOK"
    ref = tx.get("entry_reference") or tx.get("transaction_id")
    if ref:
        tx_id = f"{account_uid}:{ref}"
    else:
        fingerprint = json.dumps([account_uid, tx_date, cents, description,
                                  (tx.get("balance_after_transaction") or {}).get("balance_amount")],
                                 sort_keys=True, default=str)
        tx_id = f"{account_uid}:h:{hashlib.sha1(fingerprint.encode()).hexdigest()[:16]}"
    return {
        "id": tx_id, "account_uid": account_uid, "date": tx_date, "amount_cents": cents,
        "currency": money.get("currency", ""), "description": description,
        "counterparty": party.get("name") or "", "status": status,
        "raw": json.dumps(tx, ensure_ascii=False),
    }


def store_account(conn: sqlite3.Connection, bank: str, account: dict, balances: list[dict]) -> None:
    bal = pick_balance(balances)
    amount = (bal or {}).get("balance_amount") or {}
    iban = (account.get("account_id") or {}).get("iban") or ""
    conn.execute(
        """INSERT INTO accounts (uid, bank, name, iban, currency, balance_cents, balance_type, balance_date, synced_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(uid) DO UPDATE SET bank=excluded.bank, name=excluded.name, iban=excluded.iban,
             currency=excluded.currency, balance_cents=excluded.balance_cents,
             balance_type=excluded.balance_type, balance_date=excluded.balance_date,
             synced_at=excluded.synced_at""",
        (account["uid"], bank, account.get("name") or account.get("product") or "", iban,
         account.get("currency") or amount.get("currency", ""),
         to_cents(amount["amount"]) if "amount" in amount else None,
         (bal or {}).get("balance_type"), (bal or {}).get("reference_date"),
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )


def store_transactions(conn: sqlite3.Connection, account_uid: str, txs: list[dict]) -> int:
    # Pending transactions change or disappear once booked: replace them on every sync.
    conn.execute("DELETE FROM transactions WHERE account_uid=? AND status='PDNG'", (account_uid,))
    rows = [normalize_tx(t, account_uid) for t in txs]
    conn.executemany(
        """INSERT INTO transactions (id, account_uid, date, amount_cents, currency, description, counterparty, status, raw)
           VALUES (:id,:account_uid,:date,:amount_cents,:currency,:description,:counterparty,:status,:raw)
           ON CONFLICT(id) DO UPDATE SET date=excluded.date, amount_cents=excluded.amount_cents,
             description=excluded.description, counterparty=excluded.counterparty,
             status=excluded.status, raw=excluded.raw""",
        rows,
    )
    return len(rows)


def mask_iban(iban: str) -> str:
    return f"{iban[:4]} **** {iban[-4:]}" if len(iban) > 8 else iban


def export_json(conn: sqlite3.Connection) -> Path:
    conn.row_factory = sqlite3.Row
    accounts = [
        {"uid": r["uid"], "bank": r["bank"], "name": r["name"], "iban": mask_iban(r["iban"] or ""),
         "currency": r["currency"],
         "balance": None if r["balance_cents"] is None else r["balance_cents"] / 100,
         "balance_type": r["balance_type"], "balance_date": r["balance_date"], "synced_at": r["synced_at"]}
        for r in conn.execute("SELECT * FROM accounts ORDER BY bank, name")
    ]
    banks = {a["uid"]: a["bank"] for a in accounts}
    transactions = [
        {"id": r["id"], "account_uid": r["account_uid"], "bank": banks.get(r["account_uid"]),
         "date": r["date"], "amount": r["amount_cents"] / 100, "currency": r["currency"],
         "description": r["description"], "counterparty": r["counterparty"], "status": r["status"]}
        for r in conn.execute("SELECT * FROM transactions ORDER BY date DESC, id")
    ]
    conn.row_factory = None
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "accounts": accounts, "transactions": transactions}
    private_write(EXPORT_FILE, json.dumps(payload, indent=2, ensure_ascii=False))
    return EXPORT_FILE


# --------------------------------------------------------------------------- sync

FALLBACK_HISTORY_DAYS = 90  # what every PSD2 bank must allow (some banks cap here)


def fetch_transactions(eb: EnableBanking, account_uid: str, date_from: date) -> tuple[list[dict], date]:
    """Fetch from date_from; if the bank says the period is out of bounds, retry with 90 days."""
    try:
        return eb.transactions(account_uid, date_from), date_from
    except EBError as e:
        fallback = date.today() - timedelta(days=FALLBACK_HISTORY_DAYS)
        if e.status != 422 or "WRONG_TRANSACTIONS_PERIOD" not in e.body or date_from >= fallback:
            raise
        return eb.transactions(account_uid, fallback), fallback


def sync_sessions(eb: EnableBanking, sessions: list[dict], days: int) -> None:
    conn = db()
    date_from = date.today() - timedelta(days=days)
    for s in sessions:
        bank = s["aspsp"]["name"]
        for acc in s["accounts"]:
            label = f"{bank} / {acc.get('name') or mask_iban((acc.get('account_id') or {}).get('iban', ''))}"
            try:
                balances = eb.balances(acc["uid"])
                txs, since = fetch_transactions(eb, acc["uid"], date_from)
            except EBError as e:
                hint = " (consent expired? run 'link' again)" if e.status in (401, 403) else ""
                print(f"  ! {label}: {e}{hint}")
                continue
            store_account(conn, bank, acc, balances)
            n = store_transactions(conn, acc["uid"], txs)
            conn.commit()
            print(f"  ✓ {label}: {n} transactions since {since}")
    path = export_json(conn)
    conn.close()
    print(f"Export: {path}")


# --------------------------------------------------------------------------- commands

def cmd_banks(args) -> None:
    for a in client().aspsps(args.country):
        if args.search and args.search.lower() not in a["name"].lower():
            continue
        max_s = a.get("maximum_consent_validity")
        days = f"{int(max_s) // 86400}d" if max_s else "?"
        psu = ",".join(a.get("psu_types", [])) or "?"
        print(f"{a['name']:<40} consent≤{days:<6} psu={psu}")


def cmd_link(args) -> None:
    eb = client()
    aspsp = find_aspsp(eb.aspsps(args.country), args.bank)
    state = str(uuid.uuid4())
    valid_until = consent_valid_until(aspsp, datetime.now(timezone.utc))
    auth = eb.start_auth(aspsp, cfg("EB_REDIRECT_URL"), valid_until, args.psu_type, state)

    print(f"\nOpen this link and authorise {aspsp['name']} (it should open by itself):\n\n  {auth['url']}\n")
    webbrowser.open(auth["url"])
    print("After approving, the browser lands on your redirect URL (an error page is fine).")
    code = code_from_redirect(input("Paste the full URL from the address bar: "), state)

    session = eb.create_session(code)
    entry = {
        "session_id": session["session_id"],
        "aspsp": {"name": aspsp["name"], "country": aspsp["country"]},
        "valid_until": (session.get("access") or {}).get("valid_until") or valid_until.isoformat(),
        "accounts": session.get("accounts", []),
    }
    sessions = [s for s in load_sessions() if s["aspsp"] != entry["aspsp"]]
    sessions.append(entry)
    save_sessions(sessions)
    print(f"\nLinked {len(entry['accounts'])} account(s) at {aspsp['name']}, consent until {entry['valid_until'][:10]}.")

    # Many banks only return history older than 90 days right after SCA, so pull it now.
    print("Initial sync (as much history as the bank allows):")
    sync_sessions(eb, [entry], days=args.history_days)


def cmd_status(args) -> None:
    sessions = load_sessions()
    if not sessions:
        print("No banks linked yet. Run: python eb_sync.py link --bank <name>")
        return
    eb = client()
    now = datetime.now(timezone.utc)
    for s in sessions:
        until = datetime.fromisoformat(s["valid_until"].replace("Z", "+00:00"))
        try:
            remote = eb.get_session(s["session_id"]).get("status", "?")
        except EBError as e:
            remote = f"error {e.status}"
        left = (until - now).days
        warn = "  ← renew soon" if left < 14 else ""
        print(f"{s['aspsp']['name']:<30} {len(s['accounts'])} acc  status={remote:<12} {left} days left{warn}")


def cmd_sync(args) -> None:
    sessions = load_sessions()
    if not sessions:
        sys.exit("No banks linked yet. Run: python eb_sync.py link --bank <name>")
    sync_sessions(client(), sessions, days=args.days)


def cmd_export(args) -> None:
    conn = db()
    print(f"Export: {export_json(conn)}")
    conn.close()


def main(argv: list[str] | None = None) -> None:
    # Windows consoles default to cp1252, which can't encode ✓ ≤ ←
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    load_env()
    p = argparse.ArgumentParser(description="Personal bank sync via Enable Banking")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("banks", help="list available banks")
    b.add_argument("--country", default="PT")
    b.add_argument("--search")
    b.set_defaults(func=cmd_banks)

    l = sub.add_parser("link", help="authorise a bank and store the session")
    l.add_argument("--bank", required=True, help="bank name as shown by 'banks'")
    l.add_argument("--country", default="PT")
    l.add_argument("--psu-type", default="personal", choices=["personal", "business"])
    l.add_argument("--history-days", type=int, default=730)
    l.set_defaults(func=cmd_link)

    st = sub.add_parser("status", help="show linked banks and consent expiry")
    st.set_defaults(func=cmd_status)

    sy = sub.add_parser("sync", help="fetch balances and transactions")
    sy.add_argument("--days", type=int, default=30, help="how far back to fetch (default 30)")
    sy.set_defaults(func=cmd_sync)

    ex = sub.add_parser("export", help="rebuild data/export.json")
    ex.set_defaults(func=cmd_export)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
