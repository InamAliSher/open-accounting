"""Tests for bank statement import + auto-categorisation rules (M3).

Covers:
  - CSV parsing with separate debit/credit columns
  - CSV parsing with signed amount column
  - Header auto-mapping
  - Dedup detection on re-import
  - Rule matching: priority, memo regex, amount range
  - Commit endpoint actually creates the txns and skips duplicates
  - Rules CRUD
"""

from __future__ import annotations

import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from _request_headers import manual_transaction_headers

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROJECT_ROOT = ROOT.parent
HEAD = {"X-Company-Id": "tc"}


@pytest.fixture()
def client(monkeypatch, request):
    test_data = PROJECT_ROOT / "tmp" / "tests" / request.node.name
    if test_data.exists():
        import shutil
        shutil.rmtree(test_data)
    test_data.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("DATA_DIR", str(test_data))
    for mod in list(sys.modules):
        if mod.startswith("app"):
            del sys.modules[mod]
    from app.main import app
    with TestClient(app) as c:
        company = c.post("/api/v1/companies", json={"id": "tc", "marn": "1234567", "registered_agent_name": "Test Agent", "name": "Test Pty Ltd"})
        HEAD["X-Company-Generation"] = company.json()["generation_id"]
        yield c


@pytest.fixture()
def biz_bank(client):
    r = client.get("/api/v1/bank-accounts", headers=HEAD)
    return r.json()[0]


@pytest.fixture()
def accounts(client):
    r = client.get("/api/v1/accounts", headers=HEAD)
    return {a["code"]: a for a in r.json()}


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def _upload(
    client,
    bank_id,
    csv_text: str,
    *,
    filename: str = "stmt.csv",
    bank_format: str | None = None,
):
    return client.post(
        f"/api/v1/bank-accounts/{bank_id}/import/preview",
        headers=HEAD,
        files={"file": (filename, io.BytesIO(csv_text.encode("utf-8")), "text/csv")},
        data={"bank_format": bank_format} if bank_format else None,
    )


def _commit_preview(
    client,
    bank_id: int,
    csv_text: str | bytes,
    *,
    preview: dict | None = None,
    include_rows: set[str] | None = None,
    decision_overrides: dict[str, dict] | None = None,
    import_mode: str = "new_import",
    same_import_instance_id: str | None = None,
    filename: str = "stmt.csv",
    bank_format: str | None = None,
):
    selected_bank_format = bank_format or (
        "auto" if filename.lower().endswith(".pdf") else None
    )
    if preview is None:
        content = csv_text if isinstance(csv_text, bytes) else csv_text.encode("utf-8")
        response = client.post(
            f"/api/v1/bank-accounts/{bank_id}/import/preview",
            headers=HEAD,
            files={"file": (filename, io.BytesIO(content), "application/octet-stream")},
            data={"bank_format": selected_bank_format} if selected_bank_format else None,
        )
        assert response.status_code == 200, response.text
        preview = response.json()
    content = csv_text if isinstance(csv_text, bytes) else csv_text.encode("utf-8")
    if preview["statement_review_required"] and import_mode == "new_import":
        if len(preview["existing_import_instances"]) == 1:
            import_mode = "same_import"
            same_import_instance_id = preview["existing_import_instances"][0]
    decision_overrides = decision_overrides or {}
    decisions = []
    for row in preview["rows"]:
        include = (
            row["ok"] and not row.get("is_duplicate") and not row.get("review_blocked")
            if include_rows is None
            else row["row_key"] in include_rows
        )
        decisions.append({
            "row_key": row["row_key"],
            "include": include,
            "account_id": None,
            "tax_code": "none",
            "gst_amount": "0.00",
            "invoice_allocations": [],
            **decision_overrides.get(row["row_key"], {}),
        })
    payload = {
        "preview_key": preview["preview_key"],
        "mapping": preview["mapping"],
        "import_mode": import_mode,
        "same_import_instance_id": same_import_instance_id,
        "rows": decisions,
    }
    return client.post(
        f"/api/v1/bank-accounts/{bank_id}/import/commit",
        headers=HEAD,
        files={
            "file": (
                filename,
                io.BytesIO(content),
                "application/pdf" if filename.lower().endswith(".pdf") else "text/csv",
            )
        },
        data={
            "payload_json": json.dumps(payload),
            **({"bank_format": selected_bank_format} if selected_bank_format else {}),
        },
    )


def test_preview_separate_debit_credit_columns(client, biz_bank):
    csv = (
        "Date,Description,Debit,Credit\n"
        "2026-05-01,Zzqq refund,,5000.00\n"
        "2026-05-02,Office rent,1500.00,\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mapping"]["occurred_at"] is not None
    assert body["mapping"]["debit"] is not None
    assert body["mapping"]["credit"] is not None
    rows = body["rows"]
    assert len(rows) == 2
    # First row: credit 5000 → IN
    assert rows[0]["parsed"]["direction"] == "in"
    assert rows[0]["parsed"]["amount"] == "5000.00"
    # Second row: debit 1500 → OUT
    assert rows[1]["parsed"]["direction"] == "out"
    assert rows[1]["parsed"]["amount"] == "1500.00"
    # New, no rules + a memo that matches no heuristic → no suggestion,
    # not duplicate. (Uses a nonsense memo: real words like "salary" now
    # legitimately match the salary/wages heuristic.)
    assert rows[0]["is_duplicate"] is False
    assert rows[0]["suggested_account_id"] is None


def test_preview_exposes_provider_transaction_identity(client, biz_bank):
    csv = (
        "Date,Description,Transaction ID,Credit\n"
        "2026-05-01,Provider receipt,provider-123,25.00\n"
    )
    response = _upload(client, biz_bank["id"], csv)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["rows"][0]["parsed"]["provider_transaction_id"] == "provider-123"
    assert len(body["rows"][0]["row_key"]) == 64
    assert body["preview_key"]
    assert body["rows"][0]["review_reason"] == "provider_namespace_required"


def test_provider_ids_require_explicit_source_namespace(client, biz_bank):
    csv = (
        "Date,Description,Transaction ID,Credit\n"
        "2026-05-01,Provider receipt,provider-namespace-check,25.00\n"
    )
    preview = _upload(client, biz_bank["id"], csv).json()
    row = preview["rows"][0]
    assert row["provider_namespace"] is None
    assert row["review_blocked"] is True

    response = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=preview,
        include_rows={row["row_key"]},
    )
    assert response.status_code == 400, response.text
    assert "select a bank/provider source" in response.json()["detail"]
    assert client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json() == []


def test_provider_id_duplicate_and_conflict(client, biz_bank):
    original = (
        "Date,Description,Transaction ID,Credit\n"
        "2026-05-01,Provider receipt,provider-123,25.00\n"
    )
    preview = _upload(
        client, biz_bank["id"], original, bank_format="cba"
    ).json()
    first = _commit_preview(
        client, biz_bank["id"], original, preview=preview, bank_format="cba"
    )
    assert first.status_code == 200, first.text
    assert first.json() == {"created": 1, "skipped_duplicates": 0}

    duplicate_preview = _upload(
        client, biz_bank["id"], original, bank_format="cba"
    ).json()
    assert duplicate_preview["rows"][0]["is_duplicate"] is True
    duplicate = _commit_preview(
        client,
        biz_bank["id"],
        original,
        preview=duplicate_preview,
        bank_format="cba",
    )
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json() == {"created": 0, "skipped_duplicates": 1}

    changed = (
        "Date,Description,Transaction ID,Credit\n"
        "2026-05-01,Conflicting provider receipt,provider-123,26.00\n"
    )
    conflict_preview = _upload(
        client, biz_bank["id"], changed, bank_format="cba"
    ).json()
    conflict_row = conflict_preview["rows"][0]
    assert conflict_row["review_blocked"] is True
    conflict = _commit_preview(
        client,
        biz_bank["id"],
        changed,
        preview=conflict_preview,
        include_rows={conflict_row["row_key"]},
        bank_format="cba",
    )
    assert conflict.status_code == 400, conflict.text
    assert "provider transaction ID conflicts" in conflict.json()["detail"]
    assert len(client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json()) == 1


def test_same_provider_id_in_distinct_namespaces_is_independent(client, biz_bank):
    csv = (
        "Date,Description,Transaction ID,Credit\n"
        "2026-05-02,Provider receipt,shared-123,25.00\n"
    )
    for source in ("cba", "nab"):
        preview = _upload(
            client, biz_bank["id"], csv, bank_format=source
        ).json()
        assert preview["rows"][0]["is_duplicate"] is False
        response = _commit_preview(
            client, biz_bank["id"], csv, preview=preview, bank_format=source
        )
        assert response.status_code == 200, response.text
        assert response.json()["created"] == 1
    transactions = client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json()
    assert len(transactions) == 2
    assert len({transaction["id"] for transaction in transactions}) == 2


def test_no_id_independent_instances_require_unambiguous_replay_selection(
    client, biz_bank,
):
    csv = "Date,Description,Credit\n2026-05-03,Repeated statement,40.00\n"
    first = _commit_preview(client, biz_bank["id"], csv)
    assert first.status_code == 200, first.text

    second_preview = _upload(client, biz_bank["id"], csv).json()
    assert second_preview["statement_review_required"] is True
    assert len(second_preview["existing_import_instances"]) == 1
    second = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=second_preview,
        import_mode="independent_import",
    )
    assert second.status_code == 200, second.text
    assert second.json()["created"] == 1

    third_preview = _upload(client, biz_bank["id"], csv).json()
    instances = third_preview["existing_import_instances"]
    assert third_preview["statement_review_required"] is True
    assert len(instances) == 2
    ambiguous = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=third_preview,
        import_mode="same_import",
    )
    assert ambiguous.status_code == 400, ambiguous.text
    assert "Select an existing import instance" in ambiguous.json()["detail"]

    replay = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=third_preview,
        include_rows=set(),
        import_mode="same_import",
        same_import_instance_id=instances[1],
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == {"created": 0, "skipped_duplicates": 1}
    transactions = client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json()
    assert len(transactions) == 2


def test_preview_bound_commit_rejects_changed_statement(client, biz_bank):
    preview_csv = "Date,Description,Credit\n2026-05-04,Preview source,10.00\n"
    changed_csv = "Date,Description,Credit\n2026-05-04,Changed source,10.00\n"
    preview = _upload(client, biz_bank["id"], preview_csv).json()
    response = _commit_preview(
        client, biz_bank["id"], changed_csv, preview=preview
    )
    assert response.status_code == 409, response.text
    assert "changed after preview" in response.json()["detail"]
    assert client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json() == []


def test_import_sqlite_lock_contention_maps_to_http_409(
    client, biz_bank, monkeypatch
):
    from app.api.v1 import bank_accounts as bank_accounts_api
    from app.db.company import SQLiteImmediateLockError

    csv = "Date,Description,Credit\n2026-05-05,Lock contention,12.00\n"
    preview = _upload(client, biz_bank["id"], csv).json()

    def fail_to_lock(_db):
        raise SQLiteImmediateLockError("The database is busy; retry the operation.")

    monkeypatch.setattr(bank_accounts_api, "begin_sqlite_immediate", fail_to_lock)
    response = _commit_preview(client, biz_bank["id"], csv, preview=preview)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "The database is busy; retry the operation."


def test_preview_debit_amount_credit_amount_headers_keep_direction(client, biz_bank):
    csv = (
        "Bank Account,Date,Narrative,Debit Amount,Credit Amount,Balance\n"
        "123,2026-05-01,Office rent,1500.00,,8500.00\n"
        "123,2026-05-02,Customer payment,,2200.00,10700.00\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mapping"]["debit"] == 3
    assert body["mapping"]["credit"] == 4
    assert body["mapping"]["amount"] is None
    assert body["rows"][0]["parsed"]["direction"] == "out"
    assert body["rows"][0]["parsed"]["amount"] == "1500.00"
    assert body["rows"][1]["parsed"]["direction"] == "in"
    assert body["rows"][1]["parsed"]["amount"] == "2200.00"


def test_preview_chinese_amount_headers_keep_direction(client, biz_bank):
    csv = (
        "\u65e5\u671f,\u6458\u8981,\u652f\u51fa\u91d1\u989d,\u6536\u5165\u91d1\u989d\n"
        "2026-05-01,\u623f\u79df,1500.00,\n"
        "2026-05-02,\u6536\u6b3e,,2200.00\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mapping"]["debit"] == 2
    assert body["mapping"]["credit"] == 3
    assert body["mapping"]["amount"] is None
    assert body["rows"][0]["parsed"]["direction"] == "out"
    assert body["rows"][1]["parsed"]["direction"] == "in"


def test_short_hints_do_not_steal_amount_columns():
    """Bare 'in'/'out' hints must match whole words only: 'in' ⊂ 'incl' /
    'spending' used to let credit claim a lone amount column and import every
    expense as money-in."""
    from app.services.bank_import import propose_mapping

    m = propose_mapping(["Date", "Description", "Amount (incl GST)"])
    assert m["amount"] == 2 and m["credit"] is None and m["debit"] is None

    m = propose_mapping(["Date", "Description", "Spending Amount"])
    assert m["amount"] == 2 and m["credit"] is None and m["debit"] is None

    m = propose_mapping(["Date", "Description", "Payout Amount"])
    assert m["amount"] == 2 and m["debit"] is None


def test_money_in_money_out_headers_still_map_as_debit_credit():
    from app.services.bank_import import propose_mapping

    m = propose_mapping(["Date", "Description", "Money Out", "Money In"])
    assert m["debit"] == 2
    assert m["credit"] == 3
    assert m["amount"] is None


def test_preview_signed_amount_column(client, biz_bank):
    csv = (
        "Date,Narrative,Amount\n"
        "2026-05-01,Consulting,1100.00\n"
        "2026-05-02,Rent,-1500.00\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    body = r.json()
    assert body["rows"][0]["parsed"]["direction"] == "in"
    assert body["rows"][1]["parsed"]["direction"] == "out"
    assert body["rows"][1]["parsed"]["amount"] == "1500.00"  # unsigned


def test_preview_zero_amount_row_has_specific_issue(client, biz_bank):
    csv = "Date,Description,Amount\n2026-05-01,Zero amount adjustment,0.00\n"
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    row = r.json()["rows"][0]
    assert row["ok"] is False
    assert row["issue"] == "Zero-amount rows are skipped; bank transactions must be non-zero"


def test_dedup_marks_existing(client, biz_bank):
    csv = "Date,Description,Credit\n2026-05-01,Salary,5000.00\n"
    preview = _upload(client, biz_bank["id"], csv).json()
    commit = _commit_preview(client, biz_bank["id"], csv, preview=preview)
    assert commit.status_code == 200, commit.text
    assert commit.json() == {"created": 1, "skipped_duplicates": 0}

    # Re-preview requires an explicit same-import decision for a no-ID source.
    r2 = _upload(client, biz_bank["id"], csv)
    assert r2.json()["statement_review_required"] is True
    assert r2.json()["rows"][0]["requires_review"] is True

    # Selecting the existing instance replays it without mutating cash.
    commit2 = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=r2.json(),
        include_rows=set(),
        import_mode="same_import",
        same_import_instance_id=r2.json()["existing_import_instances"][0],
    )
    assert commit2.status_code == 200, commit2.text
    assert commit2.json() == {"created": 0, "skipped_duplicates": 1}


def test_duplicate_import_with_history_is_read_only(client, biz_bank):
    csv = "Date,Description,Credit\n2026-07-01,History replay receipt,125.00\n"
    first_preview = _upload(client, biz_bank["id"], csv).json()
    first = _commit_preview(client, biz_bank["id"], csv, preview=first_preview)
    assert first.status_code == 200, first.text
    assert first.json() == {"created": 1, "skipped_duplicates": 0}

    transactions_url = f"/api/v1/bank-accounts/{biz_bank['id']}/transactions"
    transaction_before = client.get(transactions_url, headers=HEAD).json()
    cash_before = client.get("/api/v1/bank-accounts", headers=HEAD).json()[0][
        "current_balance"
    ]
    transaction_id = transaction_before[0]["id"]
    from app.db.company import company_session

    with company_session("tc") as db:
        transaction_identity_before = db.execute(
            text(
                "SELECT id, dedup_key, provider_namespace, provider_transaction_id, "
                "import_statement_key, import_instance_id, import_row_key "
                "FROM bank_transactions WHERE id=:transaction_id"
            ),
            {"transaction_id": transaction_id},
        ).one()
        allocation_versions_before = db.execute(
            text(
                "SELECT id, transaction_version, expected_prior_version "
                "FROM allocation_batches WHERE bank_transaction_id=:transaction_id "
                "ORDER BY transaction_version"
            ),
            {"transaction_id": transaction_id},
        ).all()
        db.execute(
            text(
                "INSERT INTO allocation_history_events "
                "(operation, bank_transaction_id) "
                "VALUES ('legacy_history_unknown', :transaction_id)"
            ),
            {"transaction_id": transaction_id},
        )
        db.commit()

    replay_preview = _upload(client, biz_bank["id"], csv).json()
    replay = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=replay_preview,
        include_rows=set(),
        import_mode="same_import",
        same_import_instance_id=replay_preview["existing_import_instances"][0],
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == {"created": 0, "skipped_duplicates": 1}
    assert client.get(transactions_url, headers=HEAD).json() == transaction_before
    assert client.get("/api/v1/bank-accounts", headers=HEAD).json()[0][
        "current_balance"
    ] == cash_before
    with company_session("tc") as db:
        assert db.execute(
            text(
                "SELECT id, dedup_key, provider_namespace, provider_transaction_id, "
                "import_statement_key, import_instance_id, import_row_key "
                "FROM bank_transactions WHERE id=:transaction_id"
            ),
            {"transaction_id": transaction_id},
        ).one() == transaction_identity_before
        assert db.execute(
            text(
                "SELECT id, transaction_version, expected_prior_version "
                "FROM allocation_batches WHERE bank_transaction_id=:transaction_id "
                "ORDER BY transaction_version"
            ),
            {"transaction_id": transaction_id},
        ).all() == allocation_versions_before
        assert db.execute(
            text(
                "SELECT COUNT(*) FROM allocation_history_events "
                "WHERE bank_transaction_id=:transaction_id"
            ),
            {"transaction_id": transaction_id},
        ).scalar_one() == 1


def test_multi_row_import_rolls_back_on_history_conflict(
    client, biz_bank, monkeypatch
):
    from app.services import bank_import as bank_import_service

    original_replace = bank_import_service.invoice_payments.replace_transaction_allocations
    call_count = 0

    def create_history_before_second_allocation(db, transaction, specs, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            db.execute(
                text(
                    "INSERT INTO allocation_history_events "
                    "(operation, bank_transaction_id) "
                    "VALUES ('legacy_history_unknown', :transaction_id)"
                ),
                {"transaction_id": transaction.id},
            )
        return original_replace(db, transaction, specs, **kwargs)

    monkeypatch.setattr(
        bank_import_service.invoice_payments,
        "replace_transaction_allocations",
        create_history_before_second_allocation,
    )
    cash_before = client.get("/api/v1/bank-accounts", headers=HEAD).json()[0][
        "current_balance"
    ]
    csv = (
        "Date,Description,Credit,Debit\n"
        "2026-07-02,Batch first row,25.00,\n"
        "2026-07-03,Batch second row,,15.00\n"
    )
    preview = _upload(client, biz_bank["id"], csv).json()
    response = _commit_preview(client, biz_bank["id"], csv, preview=preview)
    assert call_count == 2
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "This bank transaction has allocation history and cannot be changed."
    )
    assert "SQLite" not in response.text
    assert "trigger" not in response.text.lower()
    assert client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json() == []
    assert client.get("/api/v1/bank-accounts", headers=HEAD).json()[0][
        "current_balance"
    ] == cash_before

    from app.db.company import company_session

    with company_session("tc") as db:
        assert db.execute(text("SELECT COUNT(*) FROM allocation_history_events")).scalar_one() == 0


def test_dedup_flags_row_matching_manual_transaction(client, biz_bank):
    """A CSV row that duplicates a MANUALLY-entered transaction (which has no
    dedup_key) is flagged — while a same-amount/same-day row with different text
    is not. Guards the gap where re-importing over hand-typed rows silently
    double-counted money."""
    # Manually-entered transaction (no dedup_key), memo "Acme Client Payment".
    r = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions",
        headers=manual_transaction_headers(HEAD),
        json={
            "direction": "in",
            "amount": "5000.00",
            "occurred_at": "2026-07-01",
            "memo": "Acme Client Payment",
            "tax_code": "none",
        },
    )
    assert r.status_code == 201, r.text

    csv = (
        "Date,Description,Credit,Payee\n"
        # Same amount/date/direction; the matching memo needs an explicit review.
        "2026-07-01,Invoice payment received,5000.00,Acme Client Payment\n"
        # Same amount/date/direction but no text overlap → not a candidate duplicate.
        "2026-07-01,Totally different deposit,5000.00,Someone Else\n"
    )
    r2 = _upload(client, biz_bank["id"], csv)
    assert r2.status_code == 200, r2.text
    rows = r2.json()["rows"]
    assert rows[0]["requires_review"] is True, rows[0]
    assert rows[0]["is_duplicate"] is False, rows[0]
    assert rows[1]["is_duplicate"] is False, rows[1]


def test_named_month_date_formats_parse(client, biz_bank):
    """`15-Jul-2026` (day-Mon-year) and `Jul 15 2026` (month-first) parse."""
    csv = (
        "Date,Description,Credit\n"
        "15-Jul-2026,Row A,100.00\n"
        "Jul 15 2026,Row B,200.00\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    rows = r.json()["rows"]
    assert rows[0]["ok"] is True and rows[0]["parsed"]["occurred_at"] == "2026-07-15", rows[0]
    assert rows[1]["ok"] is True and rows[1]["parsed"]["occurred_at"] == "2026-07-15", rows[1]


def test_far_future_date_rejected_on_manual_entry(client, biz_bank):
    """A transaction dated beyond the reportable BAS window (FY2000–FY2100) is
    rejected, so it can't become an orphan that shows in the trial balance but
    no BAS quarter."""
    r = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions",
        headers=manual_transaction_headers(HEAD),
        json={"direction": "in", "amount": "100.00", "occurred_at": "9999-12-31"},
    )
    assert r.status_code == 422, r.text
    # A normal date still works.
    r = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions",
        headers=manual_transaction_headers(HEAD),
        json={"direction": "in", "amount": "100.00", "occurred_at": "2026-07-01"},
    )
    assert r.status_code == 201, r.text


def test_ambiguous_debit_and_credit_row_flagged(client, biz_bank):
    """A row with BOTH a debit and a credit is flagged, not silently resolved to
    one direction."""
    csv = "Date,Description,Debit,Credit\n2026-05-01,Weird row,50.00,80.00\n"
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    row = r.json()["rows"][0]
    assert row["ok"] is False
    assert "both a debit and a credit" in row["issue"].lower()


def test_intra_file_duplicate_rows_flagged(client, biz_bank):
    """Repeated identical statement rows retain separate row identities."""
    csv = (
        "Date,Description,Credit\n"
        "2026-05-01,Salary,5000.00\n"
        "2026-05-01,Salary,5000.00\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    preview = r.json()
    rows = preview["rows"]
    assert rows[0]["is_duplicate"] is False, rows[0]
    assert rows[1]["is_duplicate"] is False, rows[1]
    assert rows[0]["row_key"] != rows[1]["row_key"]
    commit = _commit_preview(client, biz_bank["id"], csv, preview=preview)
    assert commit.status_code == 200, commit.text
    assert commit.json() == {"created": 2, "skipped_duplicates": 0}


def test_manual_transaction_match_requires_explicit_review(client, biz_bank):
    m = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions",
        headers=manual_transaction_headers(HEAD),
        json={
            "direction": "in",
            "amount": "5000.00",
            "occurred_at": "2026-07-01",
            "memo": "Acme Client Payment",
            "tax_code": "none",
        },
    )
    assert m.status_code == 201, m.text

    csv = (
        "Date,Description,Credit,Payee\n"
        "2026-07-01,Invoice payment received,5000.00,Acme Client Payment\n"
    )
    preview = _upload(client, biz_bank["id"], csv).json()
    assert preview["rows"][0]["requires_review"] is True
    assert preview["rows"][0]["is_duplicate"] is False


def test_commit_imports_two_distinct_same_day_same_payee_payments(client, biz_bank):
    """Two genuine same-day, same-amount receipts from the same client for
    DIFFERENT invoices (different memos -> different dedup_keys) must BOTH be
    created. The commit-side fingerprint skip only guards against rows already
    on the account, never against another row inside the same payload."""
    csv = (
        "Date,Description,Credit,Payee\n"
        "2026-07-01,Invoice 123,100.00,Acme Pty Ltd\n"
        "2026-07-01,Invoice 456,100.00,Acme Pty Ltd\n"
    )
    commit = _commit_preview(client, biz_bank["id"], csv)
    assert commit.status_code == 200, commit.text
    assert commit.json() == {"created": 2, "skipped_duplicates": 0}


def test_headerless_commbank_csv(client, biz_bank):
    """CommBank NetBank CSV export has NO header row and signed '+'/'-' amounts:
    Date, Amount, Description, Balance. The first transaction must not be eaten
    as a header, and '+5000.00' must parse as money-in."""
    csv = (
        '06/07/2026,"+5000.00","Fast Transfer From Someone","+5004.43"\n'
        '05/07/2026,"-180.00","Transfer to xx0000 CommBank app","+4.43"\n'
    )
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    rows = [x for x in r.json()["rows"] if x.get("ok")]
    assert len(rows) == 2, r.json()  # first row kept, not consumed as a header
    first = rows[0]["parsed"]
    assert first["occurred_at"] == "2026-07-06"
    assert first["direction"] == "in"
    assert first["amount"] == "5000.00"
    assert "Fast Transfer" in (first["memo"] or "")
    assert rows[1]["parsed"]["direction"] == "out"


def test_pdf_statement_preview_and_commit(client, biz_bank):
    """A PDF statement flows through the same preview → commit pipeline, with a
    bank_format form field."""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.setFont("Courier", 10)
    y = 800
    for ln in [
        "Commonwealth Bank - Transaction listing",
        "01/07/2026  Salary ACME PTY LTD   5,000.00   6,000.00",
        "03/07/2026  Rent payment          1,200.00   4,800.00",
    ]:
        c.drawString(40, y, ln)
        y -= 16
    c.save()
    pdf = buf.getvalue()

    r = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/import/preview",
        headers=HEAD,
        files={"file": ("statement.pdf", io.BytesIO(pdf), "application/pdf")},
        data={"bank_format": "auto"},
    )
    assert r.status_code == 200, r.text
    rows = [row for row in r.json()["rows"] if row.get("ok")]
    assert len(rows) == 2, r.json()
    dirs = {row["parsed"]["direction"] for row in rows}
    assert dirs == {"in", "out"}

    commit = _commit_preview(
        client, biz_bank["id"], pdf, preview=r.json(),
        filename="statement.pdf", bank_format="auto",
    )
    assert commit.status_code == 200, commit.text
    assert commit.json()["created"] == 2


def test_dedup_unique_index_exists_and_reimport_skips(client, biz_bank):
    from sqlalchemy import text

    from app.db.company import get_company_engine

    with get_company_engine("tc").connect() as conn:
        indexes = conn.execute(text("PRAGMA index_list(bank_transactions)")).fetchall()
    index_by_name = {row[1]: row for row in indexes}
    assert "uq_bank_txn_dedup" in index_by_name
    assert index_by_name["uq_bank_txn_dedup"][2] == 1
    assert index_by_name["uq_bank_txn_provider_identity"][2] == 1
    assert index_by_name["uq_bank_txn_import_row_identity"][2] == 1

    csv = "Date,Description,Credit\n2026-05-01,Salary,5000.00\n"
    first_preview = _upload(client, biz_bank["id"], csv).json()
    first = _commit_preview(client, biz_bank["id"], csv, preview=first_preview)
    assert first.status_code == 200, first.text
    assert first.json() == {"created": 1, "skipped_duplicates": 0}
    second_preview = _upload(client, biz_bank["id"], csv).json()
    second = _commit_preview(client, biz_bank["id"], csv, preview=second_preview)
    assert second.status_code == 200, second.text
    assert second.json() == {"created": 0, "skipped_duplicates": 1}


def test_unbound_transaction_payload_is_rejected(client, biz_bank):
    response = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/import/commit",
        headers=HEAD,
        json={"rows": [{"occurred_at": "2026-05-20", "amount": "321.00"}]},
    )
    assert response.status_code == 422, response.text
    assert client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json() == []


def test_commit_canonical_key_includes_counterparty(client, biz_bank):
    csv = (
        "Date,Description,Credit,Payee\n"
        "2026-05-21,Settlement,87.00,Customer Alpha\n"
        "2026-05-21,Settlement,87.00,Customer Beta\n"
    )
    first = _commit_preview(client, biz_bank["id"], csv)
    assert first.status_code == 200, first.text
    assert first.json() == {"created": 2, "skipped_duplicates": 0}

    retry_preview = _upload(client, biz_bank["id"], csv).json()
    retry = _commit_preview(client, biz_bank["id"], csv, preview=retry_preview)
    assert retry.status_code == 200, retry.text
    assert retry.json() == {"created": 0, "skipped_duplicates": 2}


def test_concurrent_commit_of_same_canonical_row_writes_once(client, biz_bank):
    csv = "Date,Description,Debit,Payee\n2026-05-22,Concurrent canonical marker,42.50,One Supplier\n"
    preview = _upload(client, biz_bank["id"], csv).json()

    def submit():
        return _commit_preview(client, biz_bank["id"], csv, preview=preview)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _index: submit(), range(2)))

    assert sorted(response.status_code for response in responses) == [200, 409], [
        response.text for response in responses
    ]
    assert sum(
        response.json()["created"]
        for response in responses
        if response.status_code == 200
    ) == 1

    listed = client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions",
        headers=HEAD,
    ).json()
    assert sum(txn["memo"] == "Concurrent canonical marker" for txn in listed) == 1


def test_preview_bound_commit_rejects_unbound_financial_payload(client, biz_bank):
    response = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/import/commit",
        headers=HEAD,
        json={"rows": [{"occurred_at": "2026-05-23", "amount": "10.00"}]},
    )
    assert response.status_code == 422, response.text


def test_commit_rejects_sub_cent_statement_amount_without_mutation(client, biz_bank):
    csv = "Date,Description,Credit\n2026-05-23,Sub-cent amount,1.001\n"
    preview = _upload(client, biz_bank["id"], csv).json()
    row = preview["rows"][0]
    assert row["ok"] is False
    assert row["issue"] == "Bank statement amounts must be exact to the cent"
    response = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=preview,
        decision_overrides={row["row_key"]: {"include": True}},
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Row 1: invalid preview rows cannot be included"
    assert client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json() == []


def test_commit_business_error_contains_only_row_index_and_field_reason(
    client, biz_bank,
):
    csv = "Date,Description,Credit\n2026-05-24,SECRET-BUSINESS-ERROR-MEMO,10.00\n"
    preview = _upload(client, biz_bank["id"], csv).json()
    row = preview["rows"][0]
    response = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=preview,
        decision_overrides={row["row_key"]: {
            "tax_code": "standard",
            "gst_amount": "11.00",
        }},
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == (
        "Row 1: gst_amount must not exceed amount"
    )
    assert "SECRET-BUSINESS-ERROR-MEMO" not in response.text


# ---------------------------------------------------------------------------
# Rules CRUD + matching
# ---------------------------------------------------------------------------


def test_rule_crud_round_trip(client, accounts):
    rent = accounts["6100"]

    r = client.post("/api/v1/bank-rules", headers=HEAD, json={
        "priority": 50,
        "description": "Office rent → 6100",
        "match_direction": "out",
        "match_memo_regex": "(?i)rent",
        "set_account_id": rent["id"],
        "set_tax_code": "standard",
    })
    assert r.status_code == 201, r.text
    rid = r.json()["id"]

    r = client.get("/api/v1/bank-rules", headers=HEAD)
    assert len(r.json()) == 1

    r = client.patch(f"/api/v1/bank-rules/{rid}", headers=HEAD, json={"priority": 10})
    assert r.json()["priority"] == 10

    r = client.delete(f"/api/v1/bank-rules/{rid}", headers=HEAD)
    assert r.status_code == 204
    assert client.get("/api/v1/bank-rules", headers=HEAD).json() == []


def test_rule_patch_can_clear_nullable_match_predicates(client, accounts):
    rent = accounts["6100"]
    r = client.post("/api/v1/bank-rules", headers=HEAD, json={
        "description": "Clearable predicates",
        "match_direction": "out",
        "match_amount_min": "100",
        "match_amount_max": "200",
        "match_memo_regex": "(?i)rent",
        "match_counter_party_regex": "Landlord",
        "set_account_id": rent["id"],
    })
    assert r.status_code == 201, r.text
    rid = r.json()["id"]

    # Explicit null clears nullable predicates.  Clearing min in the same
    # request means max=50 is a valid range; omitted fields remain unchanged.
    r = client.patch(f"/api/v1/bank-rules/{rid}", headers=HEAD, json={
        "match_direction": None,
        "match_amount_min": None,
        "match_amount_max": "50",
        "match_memo_regex": None,
        "match_counter_party_regex": None,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["match_direction"] is None
    assert body["match_amount_min"] is None
    assert body["match_amount_max"] == "50.00"
    assert body["match_memo_regex"] is None
    assert body["match_counter_party_regex"] is None
    assert body["description"] == "Clearable predicates"


def test_rule_patch_rejects_null_for_required_columns(client, accounts):
    rent = accounts["6100"]
    r = client.post("/api/v1/bank-rules", headers=HEAD, json={
        "description": "Required fields",
        "set_account_id": rent["id"],
    })
    assert r.status_code == 201, r.text
    rid = r.json()["id"]

    for field in (
        "priority", "is_active", "description", "set_account_id", "set_tax_code"
    ):
        r = client.patch(
            f"/api/v1/bank-rules/{rid}", headers=HEAD, json={field: None}
        )
        assert r.status_code == 422, (field, r.text)


def test_rule_bad_amount_range_rejected(client, accounts):
    rent = accounts["6100"]
    r = client.post("/api/v1/bank-rules", headers=HEAD, json={
        "description": "Bad range",
        "match_amount_min": "100",
        "match_amount_max": "50",
        "set_account_id": rent["id"],
    })
    assert r.status_code == 400


def test_rule_matching_suggests_account_on_preview(client, accounts, biz_bank):
    rent = accounts["6100"]
    # Create rule: any OUT memo matching "rent" → account 6100 (Rent)
    client.post("/api/v1/bank-rules", headers=HEAD, json={
        "priority": 50,
        "description": "Office rent",
        "match_direction": "out",
        "match_memo_regex": "(?i)rent",
        "set_account_id": rent["id"],
        "set_tax_code": "standard",
    })

    csv = (
        "Date,Description,Debit,Credit\n"
        "2026-05-01,Office rent May,1500.00,\n"
        "2026-05-02,Random other,200.00,\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    rows = r.json()["rows"]
    assert rows[0]["suggested_account_id"] == rent["id"]
    assert rows[0]["matched_rule_description"] == "Office rent"
    assert rows[1]["suggested_account_id"] is None


def test_rule_matching_suggests_gst_amount_for_gst_bearing_tax_codes(client, accounts, biz_bank):
    sales = accounts["4000"]
    r = client.post("/api/v1/bank-rules", headers=HEAD, json={
        "priority": 50,
        "description": "Invoice payment",
        "match_direction": "in",
        "match_memo_regex": "SINV",
        "set_account_id": sales["id"],
        "set_tax_code": "standard",
    })
    assert r.status_code == 201, r.text

    csv = "Date,Description,Credit\n2024-07-05,Invoice payment SINV-001,110.00\n"
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    row = r.json()["rows"][0]
    assert row["suggested_account_id"] == sales["id"]
    assert row["suggested_tax_code"] == "standard"
    assert row["suggested_gst_amount"] == "10.00"
    assert row["suggestion_source"] == "rule"


def test_rule_matching_suggests_zero_gst_for_non_gst_tax_codes(client, accounts, biz_bank):
    other = accounts["6900"]
    tax_codes = ["gst_free", "input_taxed", "none"]
    for i, tax_code in enumerate(tax_codes):
        r = client.post("/api/v1/bank-rules", headers=HEAD, json={
            "priority": 50 + i,
            "description": f"No GST {tax_code}",
            "match_direction": "out",
            "match_memo_regex": f"NO_GST_{i}",
            "set_account_id": other["id"],
            "set_tax_code": tax_code,
        })
        assert r.status_code == 201, r.text

    csv = (
        "Date,Description,Debit\n"
        "2024-07-05,NO_GST_0 item,110.00\n"
        "2024-07-06,NO_GST_1 item,220.00\n"
        "2024-07-07,NO_GST_2 item,330.00\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    rows = r.json()["rows"]
    assert [row["suggested_tax_code"] for row in rows] == tax_codes
    assert [row["suggested_gst_amount"] for row in rows] == ["0.00", "0.00", "0.00"]


def test_preview_uses_memo_heuristics_when_no_rule_matches(client, accounts, biz_bank):
    csv = (
        "Date,Description,Debit,Credit\n"
        "2024-07-05,Telstra bill,110.00,\n"
        "2024-07-06,Officeworks receipt,55.00,\n"
        "2024-07-07,Rent payment,220.00,\n"
        "2024-07-08,Random transfer,10.00,\n"
        "2024-07-09,Payroll July,500.00,\n"
        "2024-07-10,Fresh morning tea,76.80,\n"
        "2024-07-11,Laptop purchase capital,2420.00,\n"
        "2024-07-12,Card settlement micro advisory,,990.00\n"
    )
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    rows = r.json()["rows"]

    assert rows[0]["suggested_account_id"] == accounts["6200"]["id"]
    assert rows[0]["suggested_tax_code"] == "standard"
    assert rows[0]["suggested_gst_amount"] == "10.00"
    assert rows[0]["suggestion_source"] == "heuristic"

    assert rows[1]["suggested_account_id"] == accounts["6400"]["id"]
    assert rows[1]["suggested_tax_code"] == "standard"
    assert rows[1]["suggestion_source"] == "heuristic"

    assert rows[2]["suggested_account_id"] == accounts["6100"]["id"]
    assert rows[2]["suggested_tax_code"] == "gst_free"
    assert rows[2]["suggested_gst_amount"] == "0.00"

    assert rows[3]["suggested_account_id"] is None
    assert rows[3]["suggestion_source"] is None

    assert rows[4]["suggested_account_id"] == accounts["6000"]["id"]
    assert rows[4]["suggested_tax_code"] == "none"
    assert rows[4]["suggested_gst_amount"] == "0.00"

    assert rows[5]["suggested_account_id"] == accounts["6400"]["id"]
    assert rows[5]["suggested_tax_code"] == "gst_free"

    assert rows[6]["suggested_account_id"] == accounts["1700"]["id"]
    assert rows[6]["suggested_tax_code"] == "capital"
    assert rows[6]["suggested_gst_amount"] == "220.00"

    assert rows[7]["suggested_account_id"] == accounts["4000"]["id"]
    assert rows[7]["suggested_tax_code"] == "standard"
    assert rows[7]["suggestion_source"] == "heuristic"


def test_inbound_client_payment_heuristic_stays_out_of_expense_accounts(client, accounts, biz_bank):
    csv = "Date,Description,Credit\n2024-07-12,Client payment invoice 123,3500.00\n"
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    row = r.json()["rows"][0]
    assert row["parsed"]["direction"] == "in"
    assert row["suggested_account_id"] == accounts["4000"]["id"]
    assert row["suggested_tax_code"] == "standard"
    assert row["suggestion_source"] == "heuristic"


def test_direction_unsafe_rule_is_ignored_before_bas(client, accounts, biz_bank):
    """A misconfigured automatic rule must not turn a customer receipt into a
    purchase refund. That cascades into negative G11/1B on BAS, so preview
    ignores direction-unsafe rule accounts and falls back to safe heuristics."""
    travel = accounts["6310"]
    sales = accounts["4000"]
    r = client.post("/api/v1/bank-rules", headers=HEAD, json={
        "priority": 1,
        "description": "Bad inbound client rule",
        "match_direction": "in",
        "match_memo_regex": "(?i)client payment",
        "set_account_id": travel["id"],
        "set_tax_code": "standard",
    })
    assert r.status_code == 201, r.text

    csv = "Date,Description,Credit\n2026-05-10,Client payment invoice 123,1100.00\n"
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    row = r.json()["rows"][0]
    assert row["parsed"]["direction"] == "in"
    assert row["suggested_account_id"] == sales["id"]
    assert row["suggested_tax_code"] == "standard"
    assert row["suggested_gst_amount"] == "100.00"
    assert row["suggestion_source"] == "heuristic"

    r = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=r.json(),
        decision_overrides={row["row_key"]: {
            "account_id": row["suggested_account_id"],
            "tax_code": row["suggested_tax_code"],
            "gst_amount": row["suggested_gst_amount"],
        }},
    )
    assert r.status_code == 200, r.text

    r = client.get(
        "/api/v1/reports/bas",
        headers=HEAD,
        params={"fy_year": 2026, "quarter": 4},
    )
    assert r.status_code == 200, r.text
    bas = r.json()
    assert Decimal(bas["g1_total_sales"]) == Decimal("1100.00")
    assert Decimal(bas["one_a_gst_on_sales"]) == Decimal("100.00")
    assert Decimal(bas["total_purchases"]) == Decimal("0.00")
    assert Decimal(bas["one_b_gst_on_purchases"]) == Decimal("0.00")
    assert Decimal(bas["net_gst_payable"]) == Decimal("100.00")


def test_counter_party_header_with_hyphen_imports_and_persists(client, biz_bank):
    csv = "Date,Description,Counter-party,Credit\n2024-07-12,Invoice 123,Jane Sample,3500.00\n"
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mapping"]["counter_party_name"] is not None
    row = body["rows"][0]
    assert row["parsed"]["counter_party_name"] == "Jane Sample"

    r = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=body,
        decision_overrides={row["row_key"]: {
            "account_id": row["suggested_account_id"],
            "tax_code": row["suggested_tax_code"] or "standard",
            "gst_amount": row["suggested_gst_amount"] or "0.00",
        }},
    )
    assert r.status_code == 200, r.text

    r = client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions",
        headers=HEAD,
    )
    assert r.status_code == 200, r.text
    assert r.json()[0]["counter_party_name"] == "Jane Sample"


def test_rule_priority_wins(client, accounts, biz_bank):
    rent = accounts["6100"]
    other = accounts["6900"]   # Other Expenses
    # Two rules both match "rent"; lower priority should win.
    client.post("/api/v1/bank-rules", headers=HEAD, json={
        "priority": 100,
        "description": "Catch-all OUT → Other Expenses",
        "match_direction": "out",
        "set_account_id": other["id"],
    })
    client.post("/api/v1/bank-rules", headers=HEAD, json={
        "priority": 10,
        "description": "Rent → 6100",
        "match_direction": "out",
        "match_memo_regex": "(?i)rent",
        "set_account_id": rent["id"],
    })

    csv = "Date,Description,Debit,Credit\n2026-05-01,Office rent,1500.00,\n"
    r = _upload(client, biz_bank["id"], csv)
    assert r.json()["rows"][0]["suggested_account_id"] == rent["id"]


def test_commit_applies_account_and_tax_code(client, accounts, biz_bank):
    rent = accounts["6100"]
    csv = "Date,Description,Debit,Credit\n2026-05-01,Office rent,1500.00,\n"
    r = _upload(client, biz_bank["id"], csv)
    rows = r.json()["rows"]
    commit = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=r.json(),
        decision_overrides={rows[0]["row_key"]: {
            "account_id": rent["id"],
            "tax_code": "standard",
            "gst_amount": "136.36",
        }},
    )
    assert commit.json()["created"] == 1
    # Verify the txn lands with all the fields wired.
    listed = client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions",
        headers=HEAD,
    ).json()
    assert len(listed) == 1
    txn = listed[0]
    assert txn["account_id"] == rent["id"]
    assert txn["tax_code"] == "standard"
    assert Decimal(txn["gst_amount"]) == Decimal("136.36")


def test_default_bank_account_maps_to_operating_cash_ledger(client, biz_bank):
    accounts = client.get("/api/v1/accounts", headers=HEAD).json()
    ledger = next(account for account in accounts if account["code"] == "1000")
    assert ledger["active"] is True
    assert ledger["type"] == "ASSET"
    assert ledger["is_gst"] is False
    assert biz_bank["ledger_account_id"] == ledger["id"]


def test_create_bank_account_happy_path_and_list(client):
    ledger = client.post(
        "/api/v1/accounts",
        headers=HEAD,
        json={"code": "1010", "name": "Savings cash", "type": "ASSET"},
    ).json()
    r = client.post(
        "/api/v1/bank-accounts",
        headers=HEAD,
        json={
            "name": "NAB savings",
            "ledger_account_id": ledger["id"],
            "opening_balance": "20000.00",
            "bsb": "082-001",
            "account_number": "123456789",
        },
    )
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["name"] == "NAB savings"
    assert Decimal(created["opening_balance"]) == Decimal("20000.00")
    assert created["ledger_account_id"] == ledger["id"]

    listed = client.get("/api/v1/bank-accounts", headers=HEAD).json()
    assert any(a["id"] == created["id"] for a in listed)


def test_create_bank_account_duplicate_name_returns_409(client):
    ledger = client.post(
        "/api/v1/accounts",
        headers=HEAD,
        json={"code": "1010", "name": "Savings cash", "type": "ASSET"},
    ).json()
    payload = {"name": "ANZ receivables", "ledger_account_id": ledger["id"]}
    first = client.post("/api/v1/bank-accounts", headers=HEAD, json=payload)
    assert first.status_code == 201, first.text

    duplicate = client.post("/api/v1/bank-accounts", headers=HEAD, json=payload)
    assert duplicate.status_code == 409, duplicate.text


def test_bank_account_requires_a_valid_unique_ledger_mapping(client, biz_bank):
    missing = client.post(
        "/api/v1/bank-accounts", headers=HEAD, json={"name": "Missing mapping"}
    )
    assert missing.status_code == 422

    accounts = {
        account["code"]: account
        for account in client.get("/api/v1/accounts", headers=HEAD).json()
    }
    invalid = client.post(
        "/api/v1/bank-accounts",
        headers=HEAD,
        json={"name": "Protected mapping", "ledger_account_id": accounts["1100"]["id"]},
    )
    assert invalid.status_code == 400

    reused = client.post(
        "/api/v1/bank-accounts",
        headers=HEAD,
        json={
            "name": "Reused mapping",
            "ledger_account_id": biz_bank["ledger_account_id"],
        },
    )
    assert reused.status_code == 409


def test_bank_account_rejects_inactive_non_asset_and_gst_ledgers(client):
    inactive = client.post(
        "/api/v1/accounts",
        headers=HEAD,
        json={"code": "1010", "name": "Inactive cash", "type": "ASSET"},
    ).json()
    client.patch(
        f"/api/v1/accounts/{inactive['id']}",
        headers=HEAD,
        json={"active": False},
    )
    expense = next(
        account
        for account in client.get("/api/v1/accounts", headers=HEAD).json()
        if account["code"] == "6100"
    )
    gst = client.post(
        "/api/v1/accounts",
        headers=HEAD,
        json={
            "code": "1020",
            "name": "GST cash",
            "type": "ASSET",
            "is_gst": True,
        },
    ).json()

    for name, ledger_id in (
        ("Inactive mapping", inactive["id"]),
        ("Non-asset mapping", expense["id"]),
        ("GST mapping", gst["id"]),
        ("Missing ledger", 999999),
    ):
        response = client.post(
            "/api/v1/bank-accounts",
            headers=HEAD,
            json={"name": name, "ledger_account_id": ledger_id},
        )
        assert response.status_code == 400, (name, response.text)


def test_legacy_unresolved_bank_can_be_assigned_but_not_cleared(client, biz_bank):
    from app.db.company import company_session
    from app.models.company import BankAccount

    ledger = client.post(
        "/api/v1/accounts",
        headers=HEAD,
        json={"code": "1010", "name": "Savings cash", "type": "ASSET"},
    ).json()
    with company_session("tc") as db:
        bank = db.get(BankAccount, biz_bank["id"])
        bank.ledger_account_id = None
        db.commit()

    assigned = client.patch(
        f"/api/v1/bank-accounts/{biz_bank['id']}",
        headers=HEAD,
        json={"ledger_account_id": ledger["id"]},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["ledger_account_id"] == ledger["id"]

    cleared = client.patch(
        f"/api/v1/bank-accounts/{biz_bank['id']}",
        headers=HEAD,
        json={"ledger_account_id": None},
    )
    assert cleared.status_code == 422


def test_patch_bank_account_renames_and_updates_details(client, biz_bank):
    r = client.patch(
        f"/api/v1/bank-accounts/{biz_bank['id']}",
        headers=HEAD,
        json={"name": "CBA business cheque", "bsb": "062-001", "account_number": "987654321"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "CBA business cheque"
    assert body["bsb"] == "062-001"
    assert body["account_number"] == "987654321"


def test_commit_rejects_missing_or_inactive_account(client, accounts, biz_bank):
    rent = accounts["6100"]
    csv = "Date,Description,Debit,Credit\n2026-05-01,Office rent,1500.00,\n"
    preview = _upload(client, biz_bank["id"], csv).json()
    row = preview["rows"][0]
    r = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=preview,
        decision_overrides={row["row_key"]: {"account_id": 999999}},
    )
    assert r.status_code == 400
    assert r.json()["detail"] == (
        "Row 1: account_id does not reference an existing account"
    )
    assert row["parsed"]["memo"] not in r.json()["detail"]

    client.patch(
        f"/api/v1/accounts/{rent['id']}",
        headers=HEAD,
        json={"active": False},
    )
    preview = _upload(client, biz_bank["id"], csv).json()
    row = preview["rows"][0]
    r = _commit_preview(
        client,
        biz_bank["id"],
        csv,
        preview=preview,
        decision_overrides={row["row_key"]: {"account_id": rent["id"]}},
    )
    assert r.status_code == 400
    assert r.json()["detail"] == (
        "Row 1: account_id references an inactive account"
    )
    assert row["parsed"]["memo"] not in r.json()["detail"]


def test_commit_rejects_repeated_decision_row_key(client, biz_bank):
    csv = "Date,Description,Credit\n2026-05-01,Salary,5000.00\n"
    preview = _upload(client, biz_bank["id"], csv).json()
    row = preview["rows"][0]
    decision = {
        "row_key": row["row_key"],
        "include": True,
        "account_id": None,
        "tax_code": "none",
        "gst_amount": "0.00",
        "invoice_allocations": [],
    }
    r = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/import/commit",
        headers=HEAD,
        files={"file": ("stmt.csv", io.BytesIO(csv.encode("utf-8")), "text/csv")},
        data={"payload_json": json.dumps({
            "preview_key": preview["preview_key"],
            "mapping": preview["mapping"],
            "import_mode": "new_import",
            "rows": [decision, decision],
        })},
    )
    assert r.status_code == 400, r.text
    assert "row identity is invalid or repeated" in r.json()["detail"]


def test_inactive_bank_account_rejects_manual_entry_and_import(client, biz_bank):
    r = client.patch(
        f"/api/v1/bank-accounts/{biz_bank['id']}",
        headers=HEAD,
        json={"is_active": False},
    )
    assert r.status_code == 200, r.text

    r = client.post(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions",
        headers=manual_transaction_headers(HEAD),
        json={
            "direction": "in",
            "amount": "100.00",
            "occurred_at": "2026-05-01",
            "memo": "Late entry",
        },
    )
    assert r.status_code == 400
    assert "inactive" in r.json()["detail"]

    csv = "Date,Description,Credit\n2026-05-01,Salary,5000.00\n"
    r = _upload(client, biz_bank["id"], csv)
    assert r.status_code == 400
    assert "inactive" in r.json()["detail"]

    assert client.get(
        f"/api/v1/bank-accounts/{biz_bank['id']}/transactions", headers=HEAD
    ).json() == []


# --- Unit: amount parser edge cases (BUG-F6 parenthesised negatives, BUG-B7 sci notation) ---


def test_parse_decimal_edge_cases():
    from app.services.excel_import import _parse_decimal

    # Accounting-style negatives.
    assert _parse_decimal("(250.00)") == "-250.00"
    assert _parse_decimal("(1,234.50)") == "-1234.50"
    # Currency symbols + thousands separators still work.
    assert _parse_decimal("$1,000.00") == "1000.00"
    assert _parse_decimal("-500") == "-500.00"
    # Scientific notation is rejected (never a real bank amount).
    assert _parse_decimal("1e5") is None
    assert _parse_decimal("1E5") is None
    # Garbage / malformed.
    assert _parse_decimal("abc") is None
    assert _parse_decimal("1.2.3") is None
    # Empty / blank.
    assert _parse_decimal("") is None
    assert _parse_decimal(None) is None
