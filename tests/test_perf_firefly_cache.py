"""Performance optimizations: Firefly TTL cache, bounded concurrency, and elimination of redundant fan-out."""

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from pydantic import SecretStr

from app.clients.firefly import FireflyClient
from app.core.config import Settings
from app.db.models_debts import Debt
from app.services import cards, counterparties, debts, finance_plan, ledger, snapshots
from app.services import processor as pipeline


def _settings(ttl_minutes: int = 360) -> Settings:
    return Settings(
        finance_api_key="test-admin-key-01234567890123456789",
        phone_api_key="test-phone-key-01234567890123456789",
        firefly_base_url="https://firefly.test",
        firefly_api_token="firefly-secret",
        firefly_cache_ttl_minutes=ttl_minutes,
        _env_file=None,
    )


def _client_with_handler(handler, *, ttl_minutes: int | None = 360) -> FireflyClient:
    if ttl_minutes is None:
        cfg = SimpleNamespace(firefly_base_url="https://firefly.test", firefly_api_token=SecretStr("firefly-secret"))
    else:
        cfg = _settings(ttl_minutes)
    client = FireflyClient(cfg)
    client._client = httpx.AsyncClient(
        base_url="https://firefly.test/api/v1/",
        headers={"Authorization": "Bearer firefly-secret"},
        transport=httpx.MockTransport(handler),
    )
    return client


async def test_firefly_ttl_cache_hits_defensive_copies_and_expiry(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("app.clients.firefly.time.monotonic", lambda: clock[0])
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/accounts"):
            if request.url.params.get("type") == "asset":
                return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": "Nequi", "type": "asset"}}]})
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "1", "attributes": {"name": "Nequi", "type": "asset"}},
                        {"id": "2", "attributes": {"name": "Exito", "type": "expense"}},
                    ]
                },
            )
        if request.url.path.endswith("/categories"):
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": "Mercado"}}]})
        if request.url.path.endswith("/budgets"):
            return httpx.Response(200, json={"data": [{"id": "11", "attributes": {"name": "Hogar"}}]})
        if request.url.path.endswith("/bills"):
            return httpx.Response(200, json={"data": [{"id": "21", "attributes": {"name": "Internet"}}]})
        raise AssertionError(f"Unexpected path {request.url.path}")

    client = _client_with_handler(handler, ttl_minutes=360)
    try:
        # 1. Cache hits for all 4 methods + filtered accounts
        acc1 = await client.accounts()
        acc1[0]["name"] = "MUTATED"
        acc1.append({"id": "99", "name": "Extra", "type": "asset"})
        acc2 = await client.accounts()
        assert acc2 == [{"id": "1", "name": "Nequi", "type": "asset"}, {"id": "2", "name": "Exito", "type": "expense"}]

        assets1 = await client.accounts("asset")
        assets2 = await client.accounts(account_type="asset")
        assert assets1 == assets2 == [{"id": "1", "name": "Nequi", "type": "asset"}]

        cat1 = await client.categories()
        cat1.append("Mutated")
        assert await client.categories() == ["Mercado"]

        bud1 = await client.budgets()
        bud1[0]["name"] = "MUTATED"
        assert await client.budgets() == [{"id": "11", "name": "Hogar"}]

        bill1 = await client.bills()
        bill1[0]["name"] = "MUTATED"
        assert await client.bills() == [{"id": "21", "name": "Internet"}]

        assert len(calls) == 5

        # 2. Still cached just before the 300s cap (360 min is capped to 300s)
        clock[0] = 1299.0
        await client.accounts()
        await client.categories()
        assert len(calls) == 5

        # 3. Expired at +300s -> fetches again
        clock[0] = 1300.0
        await client.accounts()
        await client.accounts("asset")
        await client.categories()
        await client.budgets()
        await client.bills()
        assert len(calls) == 10
    finally:
        await client.close()


async def test_firefly_cache_disabled_when_ttl_zero_or_missing():
    hits = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": "Nequi", "type": "asset"}}]})

    for ttl in (0, None):
        hits = 0
        client = _client_with_handler(handler, ttl_minutes=ttl)
        try:
            await client.accounts()
            await client.accounts()
            assert hits == 2
        finally:
            await client.close()


async def test_firefly_cache_invalidation_on_writes_and_clear_cache():
    counts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        key = f"{request.method} {request.url.path}"
        counts[key] = counts.get(key, 0) + 1
        path = request.url.path
        if request.method == "GET":
            if path.endswith("/categories"):
                return httpx.Response(200, json={"data": [{"id": "5", "attributes": {"name": "Comida"}}]})
            if path.endswith("/accounts"):
                return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": "Nequi", "type": "asset"}}]})
            if path.endswith("/budgets"):
                return httpx.Response(200, json={"data": [{"id": "11", "attributes": {"name": "Mercado"}}]})
            if path.endswith("/bills"):
                return httpx.Response(200, json={"data": [{"id": "21", "attributes": {"name": "Luz"}}]})
        if request.method == "DELETE":
            return httpx.Response(204)
        if path.endswith("/categories") or "/categories/" in path:
            return httpx.Response(200, json={"data": {"id": "5", "attributes": {"name": "Nueva"}}})
        if path.endswith("/accounts"):
            return httpx.Response(200, json={"data": {"id": "2", "attributes": {"name": "Tienda", "type": "expense"}}})
        if "/accounts/" in path:
            return httpx.Response(200, json={"data": {"id": "2", "attributes": {"name": "Deuda", "type": "liabilities"}}})
        if path.endswith("/budgets") or path.endswith("/budgets/11"):
            return httpx.Response(200, json={"data": {"id": "11", "attributes": {"name": "Mercado 2"}}})
        if "/limits" in path:
            return httpx.Response(200, json={"data": {"id": "99"}})
        raise AssertionError(f"Unhandled {key}")

    client = _client_with_handler(handler, ttl_minutes=60)
    try:
        # Warm all caches
        await client.accounts()
        await client.accounts("asset")
        await client.categories()
        await client.budgets()
        await client.bills()
        assert counts["GET /api/v1/accounts"] == 2
        assert counts["GET /api/v1/categories"] == 1
        assert counts["GET /api/v1/budgets"] == 1
        assert counts["GET /api/v1/bills"] == 1

        # Category writes invalidate only categories
        await client.create_category("Viajes")
        await client.categories()
        assert counts["GET /api/v1/categories"] == 2
        await client.rename_category("Comida", "Alimentación")  # _category_row also lists categories
        await client.categories()
        assert counts["GET /api/v1/categories"] == 4
        await client.delete_category("Comida")
        await client.categories()
        assert counts["GET /api/v1/categories"] == 6
        assert counts["GET /api/v1/budgets"] == 1
        assert counts["GET /api/v1/bills"] == 1

        # Account writes invalidate all account subkeys (* and asset)
        await client.create_account("Tienda", "expense")
        await client.accounts()
        await client.accounts("asset")
        assert counts["GET /api/v1/accounts"] == 4

        await client.create_liability("Prestamo", "loan", Decimal("20"), Decimal("1000"), date(2026, 11, 1))
        await client.accounts()
        assert counts["GET /api/v1/accounts"] == 5

        await client.update_account("2", {"interest": "22.00", "interest_period": "yearly"})
        await client.accounts()
        assert counts["GET /api/v1/accounts"] == 6

        await client.delete_account("2")
        await client.accounts()
        assert counts["GET /api/v1/accounts"] == 7

        # Budget + budget limit writes invalidate budgets
        await client.create_budget("Ocio")
        await client.budgets()
        assert counts["GET /api/v1/budgets"] == 2

        await client.rename_budget("11", "Mercado 2")
        await client.budgets()
        assert counts["GET /api/v1/budgets"] == 3

        await client.create_budget_limit("11", date(2026, 11, 1), date(2026, 11, 30), Decimal("500000"))
        await client.budgets()
        assert counts["GET /api/v1/budgets"] == 4

        await client.update_budget_limit("11", "99", date(2026, 11, 1), date(2026, 11, 30), Decimal("600000"))
        await client.budgets()
        assert counts["GET /api/v1/budgets"] == 5

        await client.delete_budget("11")
        await client.budgets()
        assert counts["GET /api/v1/budgets"] == 6

        # Bills stayed untouched through all category/account/budget writes
        await client.bills()
        assert counts["GET /api/v1/bills"] == 1

        # Selective and full clear_cache
        client.clear_cache("bills")
        await client.bills()
        assert counts["GET /api/v1/bills"] == 2
        await client.budgets()
        assert counts["GET /api/v1/budgets"] == 6

        client.clear_cache()
        await client.budgets()
        await client.bills()
        assert counts["GET /api/v1/budgets"] == 7
        assert counts["GET /api/v1/bills"] == 3
    finally:
        await client.close()


async def test_budget_progress_runs_limits_concurrently_bounded_and_preserves_order():
    in_flight = 0
    max_in_flight = 0

    class ConcurrentTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            path = request.url.path
            if path.endswith("/budgets"):
                data = [{"id": str(i), "attributes": {"name": f"B{i}", "active": i != 99}} for i in range(1, 11)]
                data.append({"id": "99", "attributes": {"name": "Inactive", "active": False}})
                return httpx.Response(200, json={"data": data})
            if "/limits" in path:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                try:
                    await asyncio.sleep(0.02)
                    budget_id = path.split("/")[4]
                    if budget_id == "10":
                        # Zero limit is skipped
                        return httpx.Response(200, json={"data": [{"attributes": {"amount": "0", "currency_code": "COP"}}]})
                    if budget_id == "2":
                        # No "spent" key -> triggers fallback to insight/expense/budget
                        return httpx.Response(200, json={"data": [{"attributes": {"amount": "200.00", "currency_code": "COP"}}]})
                    return httpx.Response(
                        200,
                        json={
                            "data": [
                                {
                                    "attributes": {
                                        "amount": f"{int(budget_id) * 100}.00",
                                        "spent": f"-{int(budget_id) * 10}.00",
                                        "currency_code": "COP",
                                    }
                                }
                            ]
                        },
                    )
                finally:
                    in_flight -= 1
            if path.endswith("/insight/expense/budget"):
                return httpx.Response(200, json=[{"id": "2", "difference": "-75.00", "currency_code": "COP"}])
            raise AssertionError(f"Unexpected path {path}")

    client = FireflyClient(_settings(360))
    await client._client.aclose()
    client._client = httpx.AsyncClient(base_url="https://firefly.test/api/v1/", transport=ConcurrentTransport())
    try:
        rows = await client.budget_progress(date(2026, 11, 1), date(2026, 11, 30))
        assert 1 < max_in_flight <= 6
        assert [row["name"] for row in rows] == [f"B{i}" for i in range(1, 10)]
        assert rows[0] == {"name": "B1", "spent": Decimal("10.00"), "limit": Decimal("100.00")}
        assert rows[1] == {"name": "B2", "spent": Decimal("75.00"), "limit": Decimal("200.00")}
    finally:
        await client.close()


async def test_cards_calls_accounts_once_for_multiple_cards(db, add_own_account):
    await add_own_account("Tarjeta Uno", bank="nu", kind="credit", statement_day=10, payment_day=25)
    await add_own_account("Tarjeta Dos", bank="lulo", kind="credit", statement_day=15, payment_day=28)
    await add_own_account("Tarjeta Tres", bank="bcol", kind="credit", statement_day=20, payment_day=5)

    class LightweightFakeFirefly:
        def __init__(self):
            self.account_calls = 0
            self.tx_calls = 0

        async def accounts(self):
            self.account_calls += 1
            return [
                {"id": "10", "name": "Tarjeta Uno", "type": "liabilities"},
                {"id": "11", "name": "Tarjeta Dos", "type": "asset"},
                {"id": "12", "name": "Tarjeta Tres", "type": "liabilities"},
            ]

        async def account_transactions(self, account_id, start, end):
            self.tx_calls += 1
            return [{"source_id": account_id, "type": "withdrawal", "amount": "50000.00"}]

    fake = LightweightFakeFirefly()
    result = await cards.advice(db, fake, date(2026, 11, 24))
    assert fake.account_calls == 1
    assert fake.tx_calls == 3
    assert [item["period_spent"] for item in result["items"]] == ["50000.00", "50000.00", "50000.00"]

    # Also test alert_check calls accounts() once for multiple due cards
    fake2 = LightweightFakeFirefly()
    await cards.alert_check(db, fake2, date(2026, 11, 25))  # Tarjeta Dos due on 28th (3 days)
    assert fake2.account_calls == 1


async def test_cards_and_own_accounts_filter_by_account_type_with_real_client(db, add_own_account):
    await add_own_account("Tarjeta Uno", bank="nu", kind="credit", statement_day=10, payment_day=25)
    await add_own_account("Tarjeta Dos", bank="lulo", kind="credit", statement_day=15, payment_day=28)
    seen_types: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/accounts"):
            seen_types.append(request.url.params.get("type"))
            if request.url.params.get("type") == "asset":
                return httpx.Response(200, json={"data": [{"id": "11", "attributes": {"name": "Tarjeta Dos", "type": "asset"}}]})
            if request.url.params.get("type") == "liability":
                return httpx.Response(200, json={"data": [{"id": "10", "attributes": {"name": "Tarjeta Uno", "type": "liabilities"}}]})
            raise AssertionError("Unfiltered /accounts should not be called when account_type is supported")
        if "/transactions" in request.url.path:
            return httpx.Response(200, json={"data": []})
        raise AssertionError(f"Unexpected path {request.url.path}")

    client = _client_with_handler(handler, ttl_minutes=0)
    try:
        res = await cards.advice(db, client, date(2026, 11, 24))
        assert sorted(seen_types) == ["asset", "liability"]
        assert [item["period_spent"] for item in res["items"]] == ["0.00", "0.00"]
    finally:
        await client.close()


async def test_finance_plan_avoids_double_balance_queries_and_debts_listing_parallelizes(db, settings):
    for idx in range(1, 9):
        db.add(
            Debt(
                kind="loan",
                name=f"Deuda {idx}",
                lender="Banco",
                firefly_account_id=str(100 + idx),
                firefly_account=f"Deuda {idx}",
                rate_ea=Decimal("24.00"),
                installment=Decimal("200000.00"),
                payment_day=10,
                active=True,
            )
        )
    await db.commit()

    in_flight = 0
    max_in_flight = 0
    balance_calls: list[str] = []

    class ConcurrentDebtsFirefly:
        async def account_balance(self, account_id: str) -> dict:
            nonlocal in_flight, max_in_flight
            balance_calls.append(str(account_id))
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.02)
                return {"type": "liabilities", "balance": Decimal("-1000000.00")}
            finally:
                in_flight -= 1

        async def budget_progress(self, start, end) -> list[dict]:
            return [{"name": "Mercado", "spent": Decimal("0"), "limit": Decimal("500000.00")}]

    fake = ConcurrentDebtsFirefly()
    await debts.listing(db, fake, settings)
    assert len(balance_calls) == 8
    assert 1 < max_in_flight <= 6

    balance_calls.clear()
    await finance_plan.month_plan(db, fake, settings, "2026-11")
    assert len(balance_calls) == 8  # once per debt, never 16


async def test_counterparties_uses_limit_one_pagination_total_and_fallback(db):
    seen_requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/accounts"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "10", "attributes": {"name": "Éxito", "type": "expense"}},
                        {"id": "11", "attributes": {"name": "EXITO", "type": "expense"}},
                    ]
                },
            )
        if request.url.path.endswith("/accounts/10/transactions"):
            return httpx.Response(200, json={"data": [{"id": "g1"}], "meta": {"pagination": {"total": 42}}})
        if request.url.path.endswith("/accounts/11/transactions"):
            return httpx.Response(200, json={"data": [{"id": "g2"}], "meta": {"pagination": {"total": 7}}})
        raise AssertionError(f"Unexpected {request.url}")

    client = _client_with_handler(handler, ttl_minutes=0)
    try:
        groups = await counterparties.suggestions(db, client, llm=None)
        assert len(groups) == 1
        assert groups[0]["target"] == {"id": "10", "name": "Éxito"}
        assert groups[0]["sources"] == [{"id": "11", "name": "EXITO", "transactions": 7}]
        tx_requests = [(p, params) for p, params in seen_requests if p.endswith("/transactions")]
        assert len(tx_requests) == 2
        assert all(params.get("limit") == "1" and params.get("page") == "1" for _, params in tx_requests)
    finally:
        await client.close()

    # Fallback on a lightweight fake that only provides accounts() and account_transactions()
    class MinimalFake:
        async def accounts(self):
            return [{"id": "10", "name": "Éxito", "type": "expense"}, {"id": "11", "name": "EXITO", "type": "expense"}]

        async def account_transactions(self, account_id, start, end):
            return [{"id": "1"}] * (5 if account_id == "10" else 2)

    fallback_groups = await counterparties.suggestions(db, MinimalFake(), llm=None)
    assert fallback_groups[0]["target"]["id"] == "10"
    assert fallback_groups[0]["sources"] == [{"id": "11", "name": "EXITO", "transactions": 2}]


async def test_ledger_bulk_preresolves_budgets_and_bills_once(db, settings):
    budgets_calls = 0
    bills_calls = 0
    updates: list[str] = []

    class BulkFirefly:
        async def accounts(self):
            return [
                {"id": "1", "name": "Nequi", "type": "asset"},
                {"id": "2", "name": "TIENDA", "type": "expense"},
            ]

        async def categories(self):
            return ["Mercado", "Transporte"]

        async def budgets(self):
            nonlocal budgets_calls
            budgets_calls += 1
            return [{"id": "11", "name": "Hogar"}]

        async def bills(self):
            nonlocal bills_calls
            bills_calls += 1
            return [{"id": "21", "name": "Internet"}]

        async def get_transaction(self, tx_id):
            return {
                "id": str(tx_id),
                "attributes": {
                    "group_title": "Compra",
                    "transactions": [
                        {
                            "transaction_journal_id": f"j{tx_id}",
                            "type": "withdrawal",
                            "date": "2026-11-06T12:00:00-05:00",
                            "amount": "10000.00",
                            "currency_code": "COP",
                            "source_id": "1",
                            "source_name": "Nequi",
                            "destination_id": "2",
                            "destination_name": "TIENDA",
                            "category_name": "Mercado",
                            "budget_id": "11",
                            "budget_name": "Hogar",
                            "bill_id": "21",
                            "bill_name": "Internet",
                            "tags": [],
                            "description": "Compra",
                        }
                    ],
                },
            }

        async def update_transaction(self, tx_id, payload):
            updates.append(str(tx_id))
            return str(tx_id)

    proc = pipeline.Processor(db, BulkFirefly(), AsyncMock(), settings=settings)
    body = ledger.LedgerBulk(
        ids=["101", "102", "103", "104", "105"],
        set=ledger.LedgerBulkSet(category="Transporte", budget="Hogar"),
    )
    _, changed, failed = await ledger.bulk(db, proc, body, principal=None)
    assert changed == ["101", "102", "103", "104", "105"]
    assert failed == []
    assert len(updates) == 5
    assert budgets_calls == 1
    assert bills_calls == 1


async def test_processor_sync_force_clears_firefly_cache(db, settings):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path.endswith("/accounts"):
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": "Nequi", "type": "asset"}}]})
        if request.url.path.endswith("/categories"):
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": f"Cat{calls}"}}]})
        raise AssertionError(request.url)

    firefly = _client_with_handler(handler, ttl_minutes=60)
    try:
        proc = pipeline.Processor(db, firefly, AsyncMock(), settings=settings)
        first = await proc.sync(force=True)
        first_categories = list(await proc.categories())
        second = await proc.sync(force=False)
        assert second == first
        assert calls == 2

        third = await proc.sync(force=True)
        assert calls == 4
        assert third["categories"] == 1
        assert await proc.categories() != first_categories
    finally:
        await firefly.close()


async def test_snapshots_compute_runs_firefly_sections_concurrently(db, settings):
    in_flight = 0
    max_in_flight = 0

    class ConcurrentSnapshotsFirefly:
        async def period_splits(self, start, end):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.03)
                return []
            finally:
                in_flight -= 1

        async def insight_total(self, kind, start, end):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.03)
                return Decimal("0")
            finally:
                in_flight -= 1

        async def budget_progress(self, start, end):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.03)
                return []
            finally:
                in_flight -= 1

    data = await snapshots.compute(db, ConcurrentSnapshotsFirefly(), settings, "2026-11", now=datetime(2026, 11, 10, 17, 0, tzinfo=UTC))
    assert data["unavailable"] == []
    assert max_in_flight >= 3


async def test_own_accounts_filters_asset_and_liability_on_firefly_client(monkeypatch):
    from app.api.routers import own_accounts as own_accounts_router

    seen_types: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/accounts")
        account_type = request.url.params.get("type")
        seen_types.append(account_type)
        if account_type == "asset":
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": "Nequi", "type": "asset"}}]})
        if account_type == "liability":
            return httpx.Response(200, json={"data": [{"id": "2", "attributes": {"name": "Tarjeta Nu", "type": "liabilities"}}]})
        raise AssertionError("own_accounts must request asset and liability types only")

    firefly = _client_with_handler(handler, ttl_minutes=60)
    monkeypatch.setattr(own_accounts_router, "get_firefly", lambda: firefly)
    try:
        names = await own_accounts_router._firefly_names()
        assert names == {"nequi", "tarjeta nu"}
        assert sorted(seen_types) == ["asset", "liability"]
        # Second call hits FireflyClient's per-account-type cache
        assert await own_accounts_router._firefly_names() == {"nequi", "tarjeta nu"}
        assert len(seen_types) == 2
    finally:
        await firefly.close()


async def test_counterparties_runs_string_comparison_in_thread(db, monkeypatch):
    threads: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        threads.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(counterparties.asyncio, "to_thread", spy_to_thread)

    class Fake:
        async def accounts(self):
            return [{"id": "10", "name": "Éxito", "type": "expense"}, {"id": "11", "name": "EXITO", "type": "expense"}]

        async def account_transactions(self, account_id, start, end):
            return []

    groups = await counterparties.suggestions(db, Fake(), llm=None)
    assert len(groups) == 1
    assert threads == ["_analyze_type", "_analyze_type"]

