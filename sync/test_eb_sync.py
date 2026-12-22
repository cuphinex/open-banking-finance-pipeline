"""Offline tests: fake HTTP layer, real JWT signing, real SQLite."""
import json
import sqlite3
from datetime import date, datetime, timezone

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import eb_sync


@pytest.fixture
def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    return pem, key.public_key()


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeHTTP:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers=None, params=None, json=None, timeout=None):
        self.calls.append((method, url, dict(params or {}), json, headers))
        handler = self.routes[(method, url.replace(eb_sync.API, ""))]
        return handler(params or {}, json)


def test_jwt_claims_and_header(keypair):
    pem, pub = keypair
    http = FakeHTTP({("GET", "/aspsps"): lambda p, b: FakeResp(200, {"aspsps": []})})
    eb = eb_sync.EnableBanking("app-123", pem, http)
    eb.aspsps("PT")
    token = http.calls[0][4]["Authorization"].split()[1]
    assert jwt.get_unverified_header(token)["kid"] == "app-123"
    claims = jwt.decode(token, pub, algorithms=["RS256"], audience="api.enablebanking.com")
    assert claims["iss"] == "enablebanking.com"
    assert claims["exp"] - claims["iat"] == 3600


def test_transactions_pagination(keypair):
    pem, _ = keypair
    pages = {None: {"transactions": [{"id": 1}], "continuation_key": "k2"},
             "k2": {"transactions": [{"id": 2}], "continuation_key": None}}
    http = FakeHTTP({("GET", "/accounts/u1/transactions"):
                     lambda p, b: FakeResp(200, pages[p.get("continuation_key")])})
    eb = eb_sync.EnableBanking("app", pem, http)
    assert [t["id"] for t in eb.transactions("u1", date(2026, 1, 1))] == [1, 2]
    assert http.calls[1][2]["continuation_key"] == "k2"
    assert http.calls[0][2]["date_from"] == "2026-01-01"


def test_api_error_raises(keypair):
    pem, _ = keypair
    http = FakeHTTP({("GET", "/accounts/u1/balances"): lambda p, b: FakeResp(422, {"error": "EXPIRED_SESSION"})})
    with pytest.raises(eb_sync.EBError) as e:
        eb_sync.EnableBanking("app", pem, http).balances("u1")
    assert e.value.status == 422


def test_normalize_debit_credit_and_ids():
    debit = {"transaction_amount": {"amount": "12.34", "currency": "EUR"}, "credit_debit_indicator": "DBIT",
             "booking_date": "2026-11-20", "creditor": {"name": "Demo Market"},
             "remittance_information": ["CARD PURCHASE DEMO MARKET"], "entry_reference": "R1", "status": "BOOK"}
    credit = {"transaction_amount": {"amount": "1000.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT",
              "value_date": "2026-11-25", "debtor": {"name": "ACME CORP"}}
    d = eb_sync.normalize_tx(debit, "acc")
    c = eb_sync.normalize_tx(credit, "acc")
    assert d["amount_cents"] == -1234 and d["id"] == "acc:R1" and d["counterparty"] == "Demo Market"
    assert c["amount_cents"] == 100000 and c["description"] == "ACME CORP" and c["date"] == "2026-11-25"
    assert c["id"].startswith("acc:h:")
    assert eb_sync.normalize_tx(credit, "acc")["id"] == c["id"]  # stable hash


def test_consent_and_redirect():
    now = datetime(2026, 11, 22, tzinfo=timezone.utc)
    assert (eb_sync.consent_valid_until({"maximum_consent_validity": 180 * 86400}, now) - now).days == 179
    assert (eb_sync.consent_valid_until({"maximum_consent_validity": 400 * 86400}, now) - now).days == 179
    assert (eb_sync.consent_valid_until({}, now) - now).days == 89
    url = "https://localhost:8443/callback?state=abc&code=XYZ"
    assert eb_sync.code_from_redirect(url, "abc") == "XYZ"
    with pytest.raises(SystemExit):
        eb_sync.code_from_redirect(url, "other")


def test_find_aspsp():
    banks = [{"name": "ExampleBank", "country": "PT"}, {"name": "Revolut", "country": "PT"},
             {"name": "Banco BPI", "country": "PT"}, {"name": "BPI Empresas", "country": "PT"}]
    assert eb_sync.find_aspsp(banks, "example")["name"] == "ExampleBank"
    assert eb_sync.find_aspsp(banks, "REVOLUT")["name"] == "Revolut"
    with pytest.raises(SystemExit):
        eb_sync.find_aspsp(banks, "bpi")


def test_full_sync_to_sqlite_and_export(keypair, tmp_path, monkeypatch):
    pem, _ = keypair
    monkeypatch.setattr(eb_sync, "DATA", tmp_path)
    monkeypatch.setattr(eb_sync, "DB_FILE", tmp_path / "f.db")
    monkeypatch.setattr(eb_sync, "EXPORT_FILE", tmp_path / "export.json")
    state = {"pending": True}

    def txs(p, b):
        items = [{"transaction_amount": {"amount": "5.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT",
                  "booking_date": "2026-11-21", "entry_reference": "A", "status": "BOOK",
                  "remittance_information": ["UBER"]}]
        if state["pending"]:
            items.append({"transaction_amount": {"amount": "9.99", "currency": "EUR"},
                          "credit_debit_indicator": "DBIT", "transaction_date": "2026-11-22",
                          "status": "PDNG", "remittance_information": ["SPOTIFY"]})
        return FakeResp(200, {"transactions": items})

    http = FakeHTTP({
        ("GET", "/accounts/u1/balances"): lambda p, b: FakeResp(200, {"balances": [
            {"balance_type": "CLBD", "balance_amount": {"amount": "100.00", "currency": "EUR"}},
            {"balance_type": "ITAV", "balance_amount": {"amount": "90.01", "currency": "EUR"},
             "reference_date": "2026-11-22"}]}),
        ("GET", "/accounts/u1/transactions"): txs,
    })
    eb = eb_sync.EnableBanking("app", pem, http)
    sessions = [{"aspsp": {"name": "Revolut", "country": "PT"},
                 "accounts": [{"uid": "u1", "name": "EUR", "currency": "EUR",
                               "account_id": {"iban": "LT123456789012345678"}}]}]
    eb_sync.sync_sessions(eb, sessions, days=30)
    state["pending"] = False  # pending got cancelled/booked elsewhere
    eb_sync.sync_sessions(eb, sessions, days=30)

    out = json.loads((tmp_path / "export.json").read_text())
    assert out["accounts"][0]["balance"] == 90.01 and out["accounts"][0]["balance_type"] == "ITAV"
    assert out["accounts"][0]["iban"] == "LT12 **** 5678"
    assert [t["description"] for t in out["transactions"]] == ["UBER"]  # stale pending removed, no dupes
    assert out["transactions"][0]["amount"] == -5.0
