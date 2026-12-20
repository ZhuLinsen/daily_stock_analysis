# -*- coding: utf-8 -*-
"""A preference lookup must not change the outcome of a portfolio write."""

from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from api.v1.endpoints.portfolio import router
from src.storage import DatabaseManager


@pytest.fixture()
def portfolio(tmp_path):
    DatabaseManager.reset_instance()
    db = DatabaseManager(db_url=f"sqlite:///{tmp_path / 'ledger.db'}")
    app = FastAPI()
    app.include_router(router)
    try:
        with TestClient(app) as client:
            yield client, db
    finally:
        DatabaseManager.reset_instance()


def _scope_failure(db):
    return patch.object(
        db, "get_ledger_scope_info",
        side_effect=OperationalError("SELECT scope", {}, RuntimeError("metadata unavailable")),
    )


def test_optional_scope_failure_preserves_account_writes_but_not_unverified_reads(portfolio):
    client, db = portfolio
    with _scope_failure(db):
        created = client.post("/accounts", json={"name": "Main"})
        assert created.status_code == 200
        assert created.json()["ledger_scope"] is None
        account_id = created.json()["id"]
        updated = client.put(f"/accounts/{account_id}", json={"name": "Renamed"})
        assert updated.status_code == 200
        assert updated.json()["ledger_scope"] is None
        assert updated.json()["previous_ledger_scopes"] == []
        assert client.get("/accounts").status_code == 500
    account, = client.get("/accounts").json()["accounts"]
    assert account["name"] == "Renamed"
    assert account["ledger_scope"]


@pytest.mark.parametrize(
    "path, event",
    [
        ("/trades", dict(symbol="600519", trade_date="2026-01-02", side="buy", quantity=10, price=100)),
        ("/cash-ledger", dict(event_date="2026-01-02", direction="in", amount=500)),
        ("/corporate-actions", dict(symbol="600519", effective_date="2026-01-02",
                                    action_type="cash_dividend", cash_dividend_per_share=1)),
    ],
)
def test_committed_manual_event_and_delete_survive_scope_error(portfolio, path, event):
    client, db = portfolio
    account_id = client.post("/accounts", json={"name": "Main"}).json()["id"]
    with _scope_failure(db):
        created = client.post(path, json={"account_id": account_id, **event})
        assert created.status_code == 200
        assert created.json()["ledger_scope"] is None
        assert client.get(path).json()["total"] == 1
        deleted = client.delete(f"{path}/{created.json()['id']}")
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": 1, "ledger_scope": None}
        assert client.get(path).json()["total"] == 0


def test_csv_counts_only_real_row_failures_when_scope_is_unavailable(portfolio):
    client, db = portfolio
    account_id = client.post("/accounts", json={"name": "Main"}).json()["id"]
    csv = (
        "成交日期,证券代码,买卖标志,成交数量,成交均价,成交编号\n"
        "2026-01-02,600519,买入,10,100,A\n"
        "2026-01-02,600519,买入,10,100,A\n"
        "2026-01-03,600519,卖出,15,100,B\n"
        "2026-01-04,600519,买入,1,100,C\n"
    )
    with _scope_failure(db) as lookup:
        response = client.post(
            "/imports/csv/commit",
            data={"account_id": account_id, "broker": "huatai", "dry_run": "false"},
            files={"file": ("trades.csv", csv.encode(), "text/csv")},
        )
        assert response.status_code == 200
        lookup.assert_called_once()
    result = response.json()
    assert result["ledger_scope"] is None
    assert result["inserted_count"] == 2
    assert result["duplicate_count"] == result["failed_count"] == 1
    assert "Oversell" in result["errors"][0]
    assert client.get("/trades").json()["total"] == 2


def test_real_commit_error_is_not_treated_as_optional_metadata_failure(portfolio):
    client, db = portfolio
    account_id = client.post("/accounts", json={"name": "Main"}).json()["id"]
    failure = OperationalError("COMMIT", {}, RuntimeError("disk full"))
    with _scope_failure(db) as lookup, patch("sqlalchemy.orm.Session.commit", side_effect=failure):
        response = client.post("/trades", json={
            "account_id": account_id, "symbol": "600519", "trade_date": "2026-01-02",
            "side": "buy", "quantity": 10, "price": 100,
        })
        assert response.status_code == 500
        lookup.assert_not_called()
    assert client.get("/trades").json()["total"] == 0
