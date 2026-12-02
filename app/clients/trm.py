"""Official TRM (Tasa Representativa del Mercado, COP per USD) from datos.gov.co, a SODA (Socrata) open-data API.

Dataset ``32sa-8pi3``, public and key-less. Each row is one rate and the days it governs:
``{"valor": "3750.50", "unidad": "COP", "vigenciadesde": "2026-11-24T00:00:00.000", "vigenciahasta": "2026-11-24T00:00:00.000"}``
(Friday's rate runs through Monday, so ``vigenciahasta`` can be days after ``vigenciadesde``). Queries use SoQL
``$where`` / ``$order`` / ``$limit``. Every call has a timeout and every failure is a ``TrmError``; the cache and the
stale fallback live in ``app.services.fx``.
"""
import asyncio
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

import httpx

from app.core.exceptions import TrmError


@dataclass(frozen=True)
class TrmRate:
    valid_from: date
    valid_until: date
    rate: Decimal


def _parse(row: dict) -> TrmRate:
    try:
        rate = Decimal(str(row["valor"]))
        valid_from = date.fromisoformat(str(row["vigenciadesde"])[:10])
        valid_until = date.fromisoformat(str(row["vigenciahasta"])[:10])
    except (KeyError, ValueError, InvalidOperation) as exc:
        raise TrmError("Unexpected TRM row") from exc
    if rate <= 0 or valid_until < valid_from:
        raise TrmError("Unexpected TRM row")
    return TrmRate(valid_from, valid_until, rate)


_shared_client: httpx.AsyncClient | None = None
_shared_loop: asyncio.AbstractEventLoop | None = None
_shared_factory = None
_shared_timeout: float | None = None


def _acquire_shared_client(timeout: float) -> tuple[httpx.AsyncClient, httpx.AsyncClient | None]:
    """Return a lazily-initialized shared AsyncClient (and any stale same-loop client to close)."""
    global _shared_client, _shared_loop, _shared_factory, _shared_timeout
    loop = asyncio.get_running_loop()
    factory = httpx.AsyncClient
    if (
        _shared_client is not None
        and not getattr(_shared_client, "is_closed", False)
        and _shared_loop is loop
        and _shared_factory is factory
        and _shared_timeout == timeout
    ):
        return _shared_client, None
    stale = _shared_client if (_shared_client is not None and _shared_loop is loop and not getattr(_shared_client, "is_closed", False)) else None
    _shared_client = factory(timeout=timeout, headers={"Accept": "application/json"})
    _shared_loop = loop
    _shared_factory = factory
    _shared_timeout = timeout
    return _shared_client, stale


async def close_trm_client() -> None:
    """Close and clear the shared TRM HTTP client (for lifespan shutdown or async test cleanup)."""
    global _shared_client, _shared_loop, _shared_factory, _shared_timeout
    client, loop = _shared_client, _shared_loop
    _shared_client = _shared_loop = _shared_factory = _shared_timeout = None
    if client is not None and not getattr(client, "is_closed", False) and hasattr(client, "aclose"):
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or loop is running:
            await client.aclose()


def reset_trm_client() -> None:
    """Synchronously clear the shared TRM HTTP client reference (for test isolation)."""
    global _shared_client, _shared_loop, _shared_factory, _shared_timeout
    _shared_client = _shared_loop = _shared_factory = _shared_timeout = None


class TrmClient:
    def __init__(self, url: str, timeout: float, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._url = url
        self._timeout = timeout
        self._client = (
            httpx.AsyncClient(timeout=timeout, transport=transport, headers={"Accept": "application/json"})
            if transport is not None
            else None
        )

    async def _http(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        client, stale = _acquire_shared_client(self._timeout)
        if stale is not None and hasattr(stale, "aclose"):
            await stale.aclose()
        return client

    async def _rows(self, **params) -> list[TrmRate]:
        http = await self._http()
        try:
            response = await http.get(self._url, params=params)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TrmError("TRM service unavailable") from exc
        if not isinstance(data, list):
            raise TrmError("Unexpected TRM response")
        return [_parse(row) for row in data]

    async def for_date(self, day: date) -> TrmRate | None:
        """The rate that governs ``day`` (``vigenciadesde <= day <= vigenciahasta``) or None when the dataset has none."""
        stamp = f"{day.isoformat()}T00:00:00.000"
        rows = await self._rows(**{"$where": f"vigenciadesde <= '{stamp}' AND vigenciahasta >= '{stamp}'", "$order": "vigenciadesde DESC", "$limit": "1"})
        return rows[0] if rows else None

    async def latest(self, count: int = 10) -> list[TrmRate]:
        """The ``count`` most recent rates, newest first."""
        return await self._rows(**{"$order": "vigenciadesde DESC", "$limit": str(count)})

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
