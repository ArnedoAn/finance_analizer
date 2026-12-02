"""Tests for CPU/file offloading via asyncio.to_thread, httpx.AsyncClient pooling, and ETag/304 caching."""
import asyncio
import io
import json
import struct
import threading
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest
from pydantic import SecretStr

from app.clients import trm, vision
from app.db.models_rules import Merchant
from app.services import ai_budget, backup, budget_import, receipts, rules, snapshots
from tests.test_devices_v4 import auth, enroll_key

API = "/api/v1"
ADMIN = {"X-API-Key": "test-admin-key-01234567890123456789"}
PHONE = {"X-API-Key": "test-phone-key-01234567890123456789"}


def _png_bytes() -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        import zlib

        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))

    import zlib

    header = struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0)
    rows = b"".join(b"\x00\xff\xff" for _ in range(2))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _xlsx_bytes(rows: list[list[object]]) -> bytes:
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sheet = []
    for row_idx, row in enumerate(rows, 1):
        cells = []
        for col_idx, val in enumerate(row):
            ref = f"{chr(65 + col_idx)}{row_idx}"
            if isinstance(val, int | float | Decimal):
                cells.append(f'<c r="{ref}"><v>{val}</v></c>')
            elif val is not None:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
        sheet.append(f'<row r="{row_idx}">{"".join(cells)}</row>')
    parts = {
        "xl/workbook.xml": (
            f'<?xml version="1.0"?><workbook xmlns="{main}" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Hoja1" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
        ),
        "xl/worksheets/sheet1.xml": f'<?xml version="1.0"?><worksheet xmlns="{main}"><sheetData>{"".join(sheet)}</sheetData></worksheet>',
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return buf.getvalue()


def _assert_private_etag_headers(response) -> str:
    etag = response.headers.get("etag")
    cache_control = response.headers.get("cache-control")
    assert etag and etag.startswith('W/"') and etag.endswith('"')
    assert cache_control == "private, no-cache"
    assert "public" not in cache_control.lower()
    assert "max-age" not in cache_control.lower()
    return etag


# --- 1. ETag / If-None-Match / 304 -----------------------------------------------------------------------------------


async def test_snapshot_etag_304_change_detection_and_auth(client, service, settings, monkeypatch):
    firefly = service.firefly
    month = snapshots.current_month(settings)
    firefly.period_splits.return_value = [
        {
            "type": "withdrawal", "date": f"{month}-01T12:00:00-05:00", "amount": "50000.00",
            "category_name": "Mercado", "destination_name": "EXITO", "source_name": "Nequi", "currency_code": "COP",
        },
    ]
    firefly.insight_total.return_value = Decimal("0.00")
    firefly.budget_progress.return_value = []
    monkeypatch.setattr("app.api.routers.snapshots.get_firefly", lambda: firefly)
    monkeypatch.setattr("app.api.routers.snapshots.get_settings", lambda: settings)

    first = await client.get(f"{API}/dashboard/snapshot", headers=ADMIN, params={"month": month})
    assert first.status_code == 200
    etag = _assert_private_etag_headers(first)
    body = first.json()
    assert body["month"] == month and body["data"]["spent"] == "50000.00"

    # Matching If-None-Match (exact, list, strong/unquoted) returns 304 without body
    for header in (etag, f'W/"stale", {etag}', etag.removeprefix("W/"), etag.removeprefix('W/"').removesuffix('"')):
        not_modified = await client.get(
            f"{API}/dashboard/snapshot",
            headers={**ADMIN, "If-None-Match": header},
            params={"month": month},
        )
        assert not_modified.status_code == 304
        assert not_modified.content == b""
        assert _assert_private_etag_headers(not_modified) == etag

    # Mismatched If-None-Match returns 200 with full body
    mismatch = await client.get(
        f"{API}/dashboard/snapshot",
        headers={**ADMIN, "If-None-Match": 'W/"0000000000000000"'},
        params={"month": month},
    )
    assert mismatch.status_code == 200 and mismatch.json() == body

    # Auth failures still reject before ETag / 304 shortcut
    assert (await client.get(f"{API}/dashboard/snapshot", headers={"If-None-Match": "*"}, params={"month": month})).status_code == 401
    assert (await client.get(f"{API}/dashboard/snapshot", headers={**PHONE, "If-None-Match": etag}, params={"month": month})).status_code == 403

    # Changing data produces a new ETag and invalidates the old If-None-Match
    firefly.period_splits.return_value = [
        *firefly.period_splits.return_value,
        {
            "type": "withdrawal", "date": f"{month}-01T15:00:00-05:00", "amount": "25000.00",
            "category_name": "Transporte", "destination_name": "UBER", "source_name": "Nequi", "currency_code": "COP",
        },
    ]
    refreshed = await client.post(f"{API}/dashboard/snapshot/refresh", headers=ADMIN, params={"month": month})
    assert refreshed.status_code == 200

    changed = await client.get(
        f"{API}/dashboard/snapshot",
        headers={**ADMIN, "If-None-Match": etag},
        params={"month": month},
    )
    assert changed.status_code == 200
    new_etag = _assert_private_etag_headers(changed)
    assert new_etag != etag
    assert changed.json()["data"]["spent"] == "75000.00"


async def test_catalog_merchants_and_rules_etag_304(client, db, service):
    merchant = Merchant(name="CAFE CENTRAL", default_category=None, count=3)
    db.add(merchant)
    await rules.create_rule(db, match="merchant_exact", pattern="CAFE CENTRAL", category="Alimentación")
    await db.commit()

    merchants_res = await client.get(f"{API}/merchants", headers=ADMIN)
    assert merchants_res.status_code == 200
    m_etag = _assert_private_etag_headers(merchants_res)
    assert merchants_res.json()["total"] == 1

    m_304 = await client.get(f"{API}/merchants", headers={**ADMIN, "If-None-Match": m_etag})
    assert m_304.status_code == 304 and m_304.content == b""
    assert _assert_private_etag_headers(m_304) == m_etag

    # Updating merchant changes the ETag
    upd = await client.put(
        f"{API}/merchants/{merchant.id}",
        headers=ADMIN,
        json={"default_category": "Transporte", "create_rule": False},
    )
    assert upd.status_code == 200
    m_changed = await client.get(f"{API}/merchants", headers={**ADMIN, "If-None-Match": m_etag})
    assert m_changed.status_code == 200
    assert _assert_private_etag_headers(m_changed) != m_etag

    rules_res = await client.get(f"{API}/rules", headers=ADMIN)
    assert rules_res.status_code == 200
    r_etag = _assert_private_etag_headers(rules_res)
    assert rules_res.json()["total"] == 1

    r_304 = await client.get(f"{API}/rules", headers={**ADMIN, "If-None-Match": r_etag})
    assert r_304.status_code == 304 and r_304.content == b""

    created = await client.post(
        f"{API}/rules",
        headers=ADMIN,
        json={"match": "text_contains", "pattern": "uber", "category": "Transporte"},
    )
    assert created.status_code == 201
    r_changed = await client.get(f"{API}/rules", headers={**ADMIN, "If-None-Match": r_etag})
    assert r_changed.status_code == 200
    assert _assert_private_etag_headers(r_changed) != r_etag
    assert r_changed.json()["total"] == 2


async def test_reports_router_etag_and_304(client, settings, tmp_path, monkeypatch):
    status_file = tmp_path / "backup-status.json"
    stamp = datetime.now(UTC).isoformat()
    status_file.write_text(json.dumps({"status": "ok", "last_run_at": stamp, "last_success_at": stamp, "detail": "ok"}), encoding="utf-8")
    monkeypatch.setattr(settings, "backup_status_file", str(status_file))

    paths = [
        "/reports/forecast?date=2026-11-10",
        "/reports/subscriptions?date=2026-11-20",
        "/reports/compare?a_from=2026-10-01&a_to=2026-10-31&b_from=2026-11-01&b_to=2026-11-30",
        "/system/capture",
        "/backup/status",
    ]
    for path in paths:
        res = await client.get(f"{API}{path}", headers=ADMIN)
        assert res.status_code == 200, path
        etag = _assert_private_etag_headers(res)

        cached = await client.get(f"{API}{path}", headers={**ADMIN, "If-None-Match": etag})
        assert cached.status_code == 304 and cached.content == b"", path
        assert _assert_private_etag_headers(cached) == etag

    # Mutating backup status changes ETag and returns 200 for the old ETag
    old_etag = (await client.get(f"{API}/backup/status", headers=ADMIN)).headers["etag"]
    status_file.write_text(json.dumps({"status": "failed", "last_run_at": stamp, "last_success_at": stamp, "detail": "err"}), encoding="utf-8")
    updated = await client.get(f"{API}/backup/status", headers={**ADMIN, "If-None-Match": old_etag})
    assert updated.status_code == 200
    assert _assert_private_etag_headers(updated) != old_etag
    assert updated.json()["status"] == "failed"

    # Read scope is still enforced
    reader = auth((await enroll_key(client, ["read"], "reader"))["key"])
    assert (await client.get(f"{API}/backup/status", headers=reader)).status_code == 200


# --- 2. asyncio.to_thread offloading ----------------------------------------------------------------------------------


async def test_receipts_register_offloads_sanitize_and_sha256_to_thread(db, monkeypatch):
    calls: list[tuple[str, bool]] = []
    real_to_thread = asyncio.to_thread
    main_thread = threading.current_thread()

    async def spy_to_thread(func, /, *args, **kwargs):
        def wrapper(*a, **kw):
            calls.append((getattr(func, "__name__", repr(func)), threading.current_thread() is not main_thread))
            return func(*a, **kw)

        return await real_to_thread(wrapper, *args, **kwargs)

    monkeypatch.setattr(receipts.asyncio, "to_thread", spy_to_thread)
    principal = SimpleNamespace(name="owner", device_id=None)
    receipt, should_process, clean, mime = await receipts.register(db, _png_bytes(), None, principal)

    assert should_process is True and mime == "image/png" and receipt.image_sha256
    assert clean.startswith(b"\x89PNG")
    assert calls == [("sanitize", True), ("_sha256_hex", True)]

    with pytest.raises(receipts.ReceiptError) as exc:
        await receipts.register(db, b"not-an-image", None, principal)
    assert exc.value.code == "unsupported_image_type"


async def test_budget_import_run_offloads_file_parsing_to_thread(db, clients, monkeypatch):
    calls: list[tuple[str, bool]] = []
    real_to_thread = asyncio.to_thread
    main_thread = threading.current_thread()

    async def spy_to_thread(func, /, *args, **kwargs):
        def wrapper(*a, **kw):
            calls.append((getattr(func, "__name__", repr(func)), threading.current_thread() is not main_thread))
            return func(*a, **kw)

        return await real_to_thread(wrapper, *args, **kwargs)

    monkeypatch.setattr(budget_import.asyncio, "to_thread", spy_to_thread)
    firefly, llm = clients
    firefly.budgets.return_value = []
    principal = SimpleNamespace(name="owner", device_id=None)

    csv_data = "Categoría;Monto\nAgua;100000\nMercado;250000".encode()
    res_csv = await budget_import.run(
        db, firefly, llm, principal,
        filename="budgets.csv", data=csv_data, month="2026-11", dry_run=True, repeat_months=0,
    )
    assert len(res_csv["rows"]) == 2
    assert calls[-1] == ("read_table", True)

    xlsx_data = _xlsx_bytes([["Categoría", "Monto"], ["Agua", 150000], ["Mercado", 300000]])
    res_xlsx = await budget_import.run(
        db, firefly, llm, principal,
        filename="budgets.xlsx", data=xlsx_data, month="2026-11", dry_run=True, repeat_months=0,
    )
    assert len(res_xlsx["rows"]) == 2
    assert calls == [("read_table", True), ("read_table", True)]


async def test_backup_read_status_async_offloads_file_io_to_thread(settings, tmp_path, monkeypatch):
    status_file = tmp_path / "status.json"
    stamp = datetime.now(UTC).isoformat()
    status_file.write_text(json.dumps({"status": "ok", "last_run_at": stamp, "last_success_at": stamp, "detail": "10 MB"}), encoding="utf-8")
    monkeypatch.setattr(settings, "backup_status_file", str(status_file))

    calls: list[tuple[str, bool]] = []
    real_to_thread = asyncio.to_thread
    main_thread = threading.current_thread()

    async def spy_to_thread(func, /, *args, **kwargs):
        def wrapper(*a, **kw):
            calls.append((getattr(func, "__name__", repr(func)), threading.current_thread() is not main_thread))
            return func(*a, **kw)

        return await real_to_thread(wrapper, *args, **kwargs)

    monkeypatch.setattr(backup.asyncio, "to_thread", spy_to_thread)
    result = await backup.read_status_async(settings)
    assert result["status"] == "ok" and result["detail"] == "10 MB"
    assert calls == [("_read_status_text", True)]
    # Sync helper remains intact for sync callers like alerts.check_backup
    assert backup.read_status(settings)["status"] == "ok"


# --- 3. httpx.AsyncClient reuse / pooling ----------------------------------------------------------------------------


async def test_vision_reuses_shared_httpx_client_until_closed(monkeypatch):
    await vision.close_vision_client()
    created: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient

    def handler(request):
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"es_recibo": True, "comercio": "TIENDA", "total": 10000, "items": []})}}]},
        )

    def make_client(**kwargs):
        client = real_client(transport=httpx.MockTransport(handler), **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(vision.httpx, "AsyncClient", make_client)
    cfg = SimpleNamespace(llm_base_url="https://llm.test/v1", llm_api_key=SecretStr("vision-key"), llm_user_agent="test/1.0")
    try:
        parsed_a, model_a = await vision.read_receipt(b"img1", "image/png", [], "c1", date(2026, 11, 24), settings=cfg)
        parsed_b, model_b = await vision.read_receipt(b"img2", "image/png", [], "c2", date(2026, 11, 24), settings=cfg)
        assert parsed_a["merchant"] == "TIENDA" and parsed_b["merchant"] == "TIENDA"
        assert model_a == model_b == "deepseek-v4.1-flash"
        assert len(created) == 1
        assert created[0].is_closed is False
    finally:
        await vision.close_vision_client()

    assert created[0].is_closed is True


async def test_trm_reuses_shared_httpx_client_across_instances(monkeypatch):
    await trm.close_trm_client()
    created: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient

    def handler(request):
        return httpx.Response(
            200,
            json=[{
                "valor": "3950.00", "unidad": "COP",
                "vigenciadesde": "2026-11-24T00:00:00.000", "vigenciahasta": "2026-11-24T00:00:00.000",
            }],
        )

    def make_client(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        client = real_client(**kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(trm.httpx, "AsyncClient", make_client)
    try:
        c1 = trm.TrmClient("https://trm.test/rows.json", 10.0)
        rate1 = await c1.for_date(date(2026, 11, 24))
        await c1.close()
        assert len(created) == 1 and created[0].is_closed is False

        c2 = trm.TrmClient("https://trm.test/rows.json", 10.0)
        rates2 = await c2.latest(1)
        await c2.close()
        assert rate1 is not None and len(rates2) == 1
        assert len(created) == 1 and created[0].is_closed is False

        # Explicit custom transport remains isolated and closes on client.close()
        isolated = trm.TrmClient("https://trm.test/rows.json", 10.0, httpx.MockTransport(handler))
        await isolated.latest(1)
        await isolated.close()
        assert len(created) == 2 and created[1].is_closed is True and created[0].is_closed is False
    finally:
        await trm.close_trm_client()

    assert created[0].is_closed is True


async def test_ai_budget_reuses_shared_httpx_client(monkeypatch):
    await ai_budget.close_go_usage_client()
    created: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient

    def handler(request):
        return httpx.Response(200, json={"rolling": {"percent": 12}, "weekly": {"percent": 20}})

    def make_client(**kwargs):
        client = real_client(transport=httpx.MockTransport(handler), **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(ai_budget.httpx, "AsyncClient", make_client)
    cfg = SimpleNamespace(llm_api_key=SecretStr("go-key"), llm_user_agent="test/1.0")
    try:
        assert await ai_budget.fetch_go_usage(cfg) == {"rolling": {"percent": 12}, "weekly": {"percent": 20}}
        assert await ai_budget.fetch_go_usage(cfg) == {"rolling": {"percent": 12}, "weekly": {"percent": 20}}
        assert len(created) == 1
        assert created[0].is_closed is False
    finally:
        await ai_budget.close_go_usage_client()

    assert created[0].is_closed is True
