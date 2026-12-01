"""GET /health: external checks run concurrently and are reused for a short TTL; database and mail stay live."""
import asyncio

import pytest

from app.api.routers import system

HEADERS = {"X-API-Key": "test-admin-key-01234567890123456789"}
URL = "/api/v1/health"


@pytest.fixture
def fakes(clients, monkeypatch):
    firefly, llm = clients
    monkeypatch.setattr(system, "get_firefly", lambda: firefly)
    monkeypatch.setattr(system, "get_llm", lambda: llm)
    return firefly, llm


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(system, "monotonic", lambda: now[0])
    return now


async def test_health_keeps_its_shape(client, fakes):
    response = await client.get(URL, headers=HEADERS)
    body = response.json()
    assert response.status_code == 200 and set(body) == {"status", "version", "services"}
    assert set(body["services"]) == {"database", "firefly", "llm", "mail", "missing_own_accounts"}
    assert body["status"] == "ok" and body["services"]["missing_own_accounts"] == []


async def test_health_runs_the_external_checks_concurrently(client, fakes):
    firefly, llm = fakes
    arrived = {"firefly": asyncio.Event(), "llm": asyncio.Event()}

    async def check(me, other):
        arrived[me].set()
        await asyncio.wait_for(arrived[other].wait(), timeout=2)  # sequential awaits never meet: this times out
        return True

    async def firefly_check():
        return await check("firefly", "llm")

    async def llm_check():
        return await check("llm", "firefly")

    firefly.check_connection.side_effect = firefly_check
    llm.check_connection.side_effect = llm_check
    assert (await client.get(URL, headers=HEADERS)).json()["status"] == "ok"


async def test_health_reuses_the_external_result_inside_the_ttl(client, fakes, clock):
    firefly, llm = fakes
    assert (await client.get(URL, headers=HEADERS)).json()["status"] == "ok"
    firefly.check_connection.return_value = False  # went down, but the answer is still cached
    clock[0] += 29
    assert (await client.get(URL, headers=HEADERS)).json()["services"]["firefly"] is True
    assert firefly.check_connection.await_count == 1 and firefly.accounts.await_count == 1 and llm.check_connection.await_count == 1
    clock[0] += 2
    body = (await client.get(URL, headers=HEADERS)).json()
    assert body["status"] == "degraded" and body["services"]["firefly"] is False
    assert firefly.check_connection.await_count == 2 and firefly.accounts.await_count == 1


async def test_health_with_a_zero_ttl_checks_every_time(client, fakes, settings):
    firefly, _ = fakes
    settings.health_cache_seconds = 0
    await client.get(URL, headers=HEADERS)
    await client.get(URL, headers=HEADERS)
    assert firefly.check_connection.await_count == 2


async def test_health_missing_accounts_stay_live_while_the_external_result_is_cached(client, fakes, add_own_account):
    assert (await client.get(URL, headers=HEADERS)).json()["services"]["missing_own_accounts"] == []
    await add_own_account("Fantasma")
    body = (await client.get(URL, headers=HEADERS)).json()
    assert body["services"]["missing_own_accounts"] == ["Fantasma"] and fakes[0].check_connection.await_count == 1


async def test_simultaneous_health_misses_share_one_external_check(fakes, settings, monkeypatch):
    firefly, llm = fakes
    monkeypatch.setattr(system, "get_settings", lambda: settings)
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return True

    firefly.check_connection.side_effect = slow
    callers = [asyncio.create_task(system._external_state()) for _ in range(3)]
    await asyncio.sleep(0)  # every caller has started and found the check in flight
    release.set()
    results = await asyncio.gather(*callers)
    assert results[0] == results[1] == results[2] and results[0][0] is True
    assert firefly.check_connection.await_count == 1 and llm.check_connection.await_count == 1
