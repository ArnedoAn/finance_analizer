"""Performance tests for crypto caching, device auth caching, defer(), N+1 avoidance, DB commits, and indexes."""
import asyncio
import importlib.util
import json
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import event, select, text, update

from app.api import dependencies
from app.api.routers import widgets as widgets_router
from app.core.config import Settings
from app.core.timezone import now_utc
from app.db import database, models, models_assistant
from app.db.models import AgentTask, Base, InboxItem, Statement, StatementRow
from app.db.models_assistant import Proposal, ProposalBatch
from app.db.models_devices import Device
from app.db.repositories import InboxRepository
from app.security import crypto
from app.services import (
    ai_categorize,
    ai_events,
    anomalies,
    pdf_text,
    reports,
    statements,
    transfers,
)
from tests.test_devices_v4 import ADMIN, API, auth, enroll_key
from tests.test_statements_v4 import make_pdf

MIGRATION_25 = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261202_25_perf_indexes.py"


@contextmanager
def _capture_sql(sync_engine):
    statements_ran: list[str] = []

    def before_cursor_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements_ran.append(statement)

    event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements_ran
    finally:
        event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)


# --- 1. Crypto AESGCM & key_id cache ---------------------------------------------------------------------------------


def test_crypto_caches_aesgcm_and_key_id_bounded_to_32(monkeypatch):
    crypto._cipher.cache_clear()
    crypto.key_id.cache_clear()
    created: list[bytes] = []

    def fake_aesgcm(key: bytes) -> AESGCM:
        created.append(key)
        return AESGCM(key)

    monkeypatch.setattr(crypto, "AESGCM", fake_aesgcm)
    active = b"A" * 32
    retired = b"B" * 32
    tokens = [crypto.encrypt(f"msg-{i}", active) for i in range(10)]
    old_token = crypto.encrypt("old-msg", retired)

    for token in tokens:
        assert crypto.decrypt(token, active, (retired,)).startswith("msg-")
    assert crypto.decrypt(old_token, active, (retired,)) == "old-msg"
    assert len(created) == 2
    assert crypto._cipher.cache_info().hits >= 19
    assert crypto.key_id.cache_info().hits >= 20

    # Cache stays bounded at 32 keys even if many distinct keys are processed.
    for i in range(40):
        extra_key = bytes([i]) * 32
        crypto.decrypt(crypto.encrypt("x", extra_key), extra_key)
    assert crypto._cipher.cache_info().currsize <= 32
    assert crypto.key_id.cache_info().currsize <= 32

    with pytest.raises(ValueError):
        crypto._cipher(b"short")
    crypto._cipher.cache_clear()
    crypto.key_id.cache_clear()


# --- 2. Device cache & immediate revocation --------------------------------------------------------------------------


async def test_device_cache_hits_avoids_db_and_revoke_invalidates_immediately(client, db, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(dependencies, "monotonic", lambda: clock[0])

    first = await enroll_key(client, ["read"], "phone-1")
    second = await enroll_key(client, ["read"], "phone-2")
    headers_1 = auth(first["key"])
    headers_2 = auth(second["key"])

    # First call populates cache and updates last_used_at.
    assert (await client.get(f"{API}/auth/check", headers=headers_1)).status_code == 200
    assert (await client.get(f"{API}/auth/check", headers=headers_2)).status_code == 200

    # Subsequent calls within 30s hit the in-memory cache and skip SELECT/UPDATE on devices.
    with _capture_sql(db.bind.sync_engine) as queries:
        assert (await client.get(f"{API}/auth/check", headers=headers_1)).status_code == 200
        assert (await client.get(f"{API}/auth/check", headers=headers_2)).status_code == 200
    assert not any("devices" in sql.lower() for sql in queries), queries

    # Direct DB revocation (bypassing API) is invisible while cached until TTL expires.
    await db.execute(update(Device).where(Device.id == first["device_id"]).values(revoked_at=now_utc()))
    await db.commit()
    assert (await client.get(f"{API}/auth/check", headers=headers_1)).status_code == 200

    # DELETE /devices/{id} revokes and invalidates immediately only that device's cache entry.
    assert (await client.delete(f"{API}/devices/{second['device_id']}", headers=ADMIN)).status_code == 200
    assert (await client.get(f"{API}/auth/check", headers=headers_2)).status_code == 401
    # Device 1 is still cached until TTL expires.
    assert (await client.get(f"{API}/auth/check", headers=headers_1)).status_code == 200

    # Advancing monotonic clock past 30s TTL refreshes device 1 from DB and sees its revocation.
    clock[0] += 31.0
    assert (await client.get(f"{API}/auth/check", headers=headers_1)).status_code == 401

    # cleanup_clients() also clears the device cache.
    third = await enroll_key(client, ["read"], "phone-3")
    headers_3 = auth(third["key"])
    assert (await client.get(f"{API}/auth/check", headers=headers_3)).status_code == 200
    # After 31s (cache expires, reloads from DB where last_used_at is <60s old), no UPDATE is issued.
    clock[0] += 31.0
    with _capture_sql(db.bind.sync_engine) as refresh_queries:
        assert (await client.get(f"{API}/auth/check", headers=headers_3)).status_code == 200
    assert not any("update devices" in sql.lower() for sql in refresh_queries), refresh_queries
    assert len(dependencies._device_cache) == 3
    await dependencies.cleanup_clients()
    assert len(dependencies._device_cache) == 0


# --- 3. agent.listing without 2N+1 and with defer(report) ------------------------------------------------------------


async def test_agent_listing_avoids_2n_plus_1_and_defers_report(client, db, monkeypatch):
    now = now_utc()
    task_ids = []
    for idx in range(5):
        batch = ProposalBatch(window_from=now - timedelta(days=7), window_to=now, instruction=f"Lote {idx}", status="open")
        db.add(batch)
        await db.flush()
        for p in range(idx + 1):
            db.add(Proposal(
                batch_id=batch.id, target_id=None, target_ref=f"ref-{idx}-{p}", field="category",
                old_value=None, new_value="Transporte", reason="ok", status="proposed",
            ))
        task = AgentTask(
            kind="owner", instruction=f"Tarea {idx}", status="done",
            window_from=now - timedelta(days=7), window_to=now, batch_id=batch.id,
        )
        db.add(task)
        await db.flush()
        task_ids.append(task.id)

    close_report = {"statements": [], "unpaid_bills": ["Internet"], "counterparty_duplicates": 0, "capture_gaps": {"gaps": [], "accounts_without_movements": []}, "budgets_over_or_at_risk": [], "categories_without_budget": [], "uncategorized": 3}
    month_close = AgentTask(
        kind="month_close", instruction="Cierre", month="2026-10", status="done",
        window_from=now - timedelta(days=30), window_to=now, report=json.dumps(close_report),
    )
    db.add(month_close)
    await db.commit()
    month_close_id = month_close.id
    # Simulate a fresh request session so month_close.report is not pre-populated in the identity map.
    db.expire_all()

    decrypted: list[str] = []
    real_decrypt = crypto.decrypt

    def spy_decrypt(token, key, retired=()):
        plaintext = real_decrypt(token, key, retired)
        decrypted.append(plaintext)
        return plaintext

    monkeypatch.setattr(crypto, "decrypt", spy_decrypt)

    with _capture_sql(db.bind.sync_engine) as queries:
        response = await client.get(f"{API}/agent/tasks", headers=ADMIN, params={"limit": 50, "offset": 0})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 6
    # 1 count + 1 agent_tasks + 1 proposal_batches IN + 1 proposals GROUP BY = 4 queries total.
    assert len(queries) <= 4, f"Expected <= 4 queries, got {len(queries)}: {queries}"
    task_selects = [q for q in queries if "FROM agent_tasks" in q and "count(" not in q.lower()]
    assert len(task_selects) == 1
    assert "agent_tasks.report" not in task_selects[0]
    assert all("unpaid_bills" not in text for text in decrypted)

    by_id = {item["id"]: item for item in body["items"]}
    assert by_id[month_close_id]["report"] is None
    assert by_id[month_close_id]["batch"] is None
    for idx, tid in enumerate(task_ids):
        assert by_id[tid]["batch"]["proposals"] == idx + 1

    # Detail endpoint still loads and decrypts the full report.
    detail = await client.get(f"{API}/agent/tasks/{month_close_id}", headers=ADMIN)
    assert detail.status_code == 200
    assert detail.json()["report"] == close_report


# --- 4. defer() without MissingGreenlet or raw_text decryption -------------------------------------------------------


async def test_defer_avoids_decrypting_raw_text_in_reports_transfers_anomalies_widgets(client, db, service, settings, monkeypatch):
    now = now_utc()
    for i in range(6):
        db.add(InboxItem(
            source="sms", source_ref=f"defer-hist-{i}", sender="85954", subject_or_title="Compra",
            raw_text=f"Pagaste ${10000 + i * 500} en SUPERMERCADO", occurred_at=now - timedelta(days=10 + i),
            status="created", method="parser", transaction_type="withdrawal",
            amount=Decimal(10000 + i * 500), currency="COP", merchant="SUPERMERCADO",
            category="Alimentación", asset_account="Nequi", firefly_transaction_id=f"ff-hist-{i}",
        ))
    out = InboxItem(
        source="sms", source_ref="defer-tr-out", sender="85954", subject_or_title="Envio",
        raw_text="Enviaste $50.000", occurred_at=now - timedelta(hours=2), status="created", method="parser",
        transaction_type="withdrawal", amount=Decimal("50000.00"), currency="COP", merchant="TR",
        asset_account="Nequi", firefly_transaction_id="ff-tr-out",
    )
    incoming = InboxItem(
        source="email", source_ref="defer-tr-in", sender="a@b.co", subject_or_title="Recibo",
        raw_text="Recibiste $50.000", occurred_at=now - timedelta(hours=2) + timedelta(minutes=3),
        status="created", method="parser", transaction_type="deposit", amount=Decimal("50000.00"),
        currency="COP", merchant="TR", asset_account="Bancolombia", firefly_transaction_id="ff-tr-in",
    )
    db.add_all([out, incoming])
    await db.commit()
    out_id, incoming_id = out.id, incoming.id
    db.expire_all()

    decrypt_calls: list[str] = []
    real_decrypt = crypto.decrypt

    def counting_decrypt(token, key, retired=()):
        decrypt_calls.append(token)
        return real_decrypt(token, key, retired)

    monkeypatch.setattr(crypto, "decrypt", counting_decrypt)
    monkeypatch.setattr(widgets_router, "get_firefly", lambda: SimpleNamespace(budget_progress=AsyncMock(return_value=[])))

    today = now.astimezone().date()
    assert (await reports.forecast(db, settings, today))["currency"] == "COP"
    assert isinstance((await reports.subscriptions(db, settings, today))["items"], list)
    assert "categories" in await reports.compare(db, settings, today - timedelta(days=30), today, today - timedelta(days=60), today - timedelta(days=31))
    pairs = await transfers.pending(db, settings)
    assert len(pairs) == 1
    assert isinstance(await anomalies.detect(db, settings), list)
    assert (await client.get(f"{API}/widgets/summary", headers=ADMIN)).status_code == 200
    assert decrypt_calls == [], f"Expected 0 decrypts for deferred raw_text, got {len(decrypt_calls)}"

    # Subsequent transfers.pair() in the same session still loads and compacts incoming.raw_text without MissingGreenlet.
    out_item, in_item = await transfers.pair(service, out_id, incoming_id)
    assert out_item.transaction_type == "transfer" and in_item.status == "duplicate"

    # Subsequent InboxRepository.list() / ai_categorize.eligible() / ai_events._rows() on the SAME session reload raw_text cleanly.
    listed = await InboxRepository(db).list(status="created", limit=20)
    assert listed and all(item.raw_text for item in listed)
    await ai_categorize.eligible(db, {"categorize": True, "tags": True}, now=now)
    assert all(item.raw_text for item in await ai_events._rows(db, 30))


async def test_statements_defer_count_and_to_thread(client, db, monkeypatch):
    statement = Statement(
        own_account_id=1, account_name="Nequi", file_sha256="a" * 64, status="ready",
        period_from=date(2026, 10, 1), period_to=date(2026, 10, 31), rows_count=5,
        extra_json=json.dumps([{"firefly_id": "99", "date": "2026-10-10", "description": "Extra", "amount": "1000.00", "direction": "debit"}]),
        summary={"matched": 2, "missing": 1, "extra": 1, "mismatched": 1, "imported": 1},
        reconciled_at=now_utc(),
    )
    db.add(statement)
    await db.flush()
    db.add_all([
        StatementRow(statement_id=statement.id, row_no=1, day=date(2026, 10, 1), description="MATCHED 1", amount=Decimal("1000"), direction="debit", match_status="matched", firefly_id="1"),
        StatementRow(statement_id=statement.id, row_no=2, day=date(2026, 10, 2), description="MATCHED 2", amount=Decimal("2000"), direction="debit", match_status="matched", firefly_id="2"),
        StatementRow(statement_id=statement.id, row_no=3, day=date(2026, 10, 3), description="IMPORTED 1", amount=Decimal("3000"), direction="debit", match_status="imported", firefly_id="3"),
        StatementRow(statement_id=statement.id, row_no=4, day=date(2026, 10, 4), description="MISSING 1", amount=Decimal("4000"), direction="debit", match_status="missing"),
        StatementRow(statement_id=statement.id, row_no=5, day=date(2026, 10, 5), description="MISMATCH 1", amount=Decimal("5000"), direction="debit", match_status="mismatched", firefly_id="5", firefly_day=date(2026, 10, 5), firefly_amount=Decimal("5100"), firefly_description="FF 5"),
    ])
    await db.commit()
    statement_id = statement.id
    db.expire_all()

    decrypt_calls: list[str] = []
    real_decrypt = crypto.decrypt

    def counting_decrypt(token, key, retired=()):
        decrypt_calls.append(token)
        return real_decrypt(token, key, retired)

    monkeypatch.setattr(crypto, "decrypt", counting_decrypt)

    listed, total = await statements.listing(db, limit=10, offset=0)
    assert total == 1 and listed[0]["result"]["matched"] == 2
    assert decrypt_calls == []  # extra_json was deferred

    loaded = await statements.get(db, statement_id)
    detailed = await statements.detail(db, loaded)
    assert detailed["result"]["matched"] == 2 and detailed["result"]["imported"] == 1
    assert len(detailed["result"]["missing"]) == 1 and len(detailed["result"]["mismatched"]) == 1
    # Only extra_json (1) + missing.description (1) + mismatched.description (1) + mismatched.firefly_description (1) = 4 decrypts.
    # Matched (2) and imported (1) rows were never decrypted.
    assert len(decrypt_calls) == 4

    # Verify register() offloads scan_raw + sha256 to asyncio.to_thread.
    thread_funcs: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        thread_funcs.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(statements.asyncio, "to_thread", spy_to_thread)
    own_account = SimpleNamespace(id=1, firefly_account="Nequi")
    principal = SimpleNamespace(name="admin", device_id=None)
    stmt_obj, should_run = await statements.register(db, own_account, make_pdf(), principal)
    assert should_run is True and stmt_obj.status == "processing"
    assert thread_funcs == ["_scan_and_hash"]
    assert pdf_text.MAX_PDF_BYTES > 0


# --- 5. Read-only vs write session commit + pool_pre_ping ------------------------------------------------------------


async def test_database_session_skips_commit_on_reads_and_commits_on_writes(tmp_path, monkeypatch):
    db_file = tmp_path / "session_tracking.db"
    test_settings = Settings(
        finance_api_key="test-admin-key-01234567890123456789",
        phone_api_key="test-phone-key-01234567890123456789",
        scheduler_enabled=False,
        database_url=f"sqlite+aiosqlite:///{db_file}",
        _env_file=None,
    )
    await database.close_db()
    monkeypatch.setattr(database, "get_settings", lambda: test_settings)

    try:
        engine = database._get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        # Seed one device.
        async with database.get_db_session() as session:
            session.add(Device(name="seed", key_hash="f" * 64, scopes=["read"]))

        commits = []
        rollbacks = []
        event.listen(engine.sync_engine, "commit", lambda _conn: commits.append("commit"))
        event.listen(engine.sync_engine, "rollback", lambda _conn: rollbacks.append("rollback"))

        # 1. Pure ORM SELECT: no COMMIT, clean ROLLBACK on close, object readable outside session.
        async with database.get_db_session() as session:
            row = (await session.scalars(select(Device))).first()
            assert row is not None
        assert commits == [] and len(rollbacks) == 1
        assert row.name == "seed"

        # 2. text("SELECT 1"): no COMMIT.
        rollbacks.clear()
        async with database.get_db_session() as session:
            assert await session.scalar(text("SELECT 1")) == 1
        assert commits == [] and len(rollbacks) == 1

        # 3. execute(update(...)) without manual commit: triggers COMMIT on exit.
        rollbacks.clear()
        async with database.get_db_session() as session:
            await session.execute(update(Device).where(Device.name == "seed").values(name="updated-core"))
        assert commits == ["commit"] and rollbacks == []

        # 4. execute(update(...)) + manual commit + follow-up SELECT: only 1 COMMIT (no redundant second commit).
        commits.clear()
        rollbacks.clear()
        async with database.get_db_session() as session:
            await session.execute(update(Device).where(Device.name == "updated-core").values(name="updated-manual"))
            await session.commit()
            loaded = (await session.scalars(select(Device))).first()
            assert loaded.name == "updated-manual"
        assert commits == ["commit"] and len(rollbacks) == 1

        # 5. ORM attribute mutation without flush/commit: commits on exit.
        commits.clear()
        rollbacks.clear()
        async with database.get_db_session() as session:
            loaded = (await session.scalars(select(Device))).first()
            loaded.name = "updated-orm"
        assert commits == ["commit"] and rollbacks == []

        # 6. text("UPDATE ...") write DML: commits on exit.
        commits.clear()
        rollbacks.clear()
        async with database.get_db_session() as session:
            await session.execute(text("UPDATE devices SET name = :name"), {"name": "updated-text"})
        assert commits == ["commit"] and rollbacks == []
        async with database.get_db_session() as session:
            assert (await session.scalar(select(Device.name))) == "updated-text"
    finally:
        await database.close_db()


def test_engine_enables_pool_pre_ping_for_postgres(monkeypatch):
    captured = {}

    def fake_create_async_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return SimpleNamespace(sync_engine=SimpleNamespace())

    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_session_factory", None)
    monkeypatch.setattr(database, "create_async_engine", fake_create_async_engine)
    monkeypatch.setattr(
        database,
        "get_settings",
        lambda: Settings(
            finance_api_key="test-admin-key-01234567890123456789",
            database_url="postgresql+asyncpg://user:pass@localhost:5432/finan",
            _env_file=None,
        ),
    )
    try:
        database._get_engine()
        assert captured["kwargs"].get("pool_pre_ping") is True
        assert captured["kwargs"].get("connect_args") == {}
    finally:
        monkeypatch.setattr(database, "_engine", None)
        monkeypatch.setattr(database, "_session_factory", None)


# --- 6. Migration 20261202_25 & model indexes ------------------------------------------------------------------------


def test_perf_indexes_migration_and_model_metadata():
    spec = importlib.util.spec_from_file_location("perf_indexes_migration", MIGRATION_25)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (module.revision, module.down_revision) == ("20261202_25", "20261201_24")
    assert [p for p in MIGRATION_25.parent.glob("*.py") if 'down_revision = "20261201_24"' in p.read_text()] == [MIGRATION_25]

    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    sa.Table(
        "inbox_items", metadata,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("status", sa.String(20)),
        sa.Column("occurred_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("source", sa.String(20)),
        sa.Column("firefly_transaction_id", sa.String(100)),
        sa.Column("merchant", sa.String(512)),
    )
    sa.Table(
        "proposals", metadata,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("batch_id", sa.Integer()),
        sa.Column("status", sa.String(20)),
    )
    sa.Table(
        "assistant_runs", metadata,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("batch_id", sa.Integer()),
        sa.Column("status", sa.String(10)),
    )
    metadata.create_all(engine)

    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        module.upgrade()

    inspector = sa.inspect(engine)
    inbox_indexes = {idx["name"]: idx["column_names"] for idx in inspector.get_indexes("inbox_items")}
    assert inbox_indexes["ix_inbox_status_occurred_id"] == ["status", "occurred_at", "id"]
    assert inbox_indexes["ix_inbox_created_at"] == ["created_at"]
    assert inbox_indexes["ix_inbox_source_created"] == ["source", "created_at"]
    assert inbox_indexes["ix_inbox_firefly_tx_id"] == ["firefly_transaction_id"]
    assert inbox_indexes["ix_inbox_merchant"] == ["merchant"]
    assert {idx["name"]: idx["column_names"] for idx in inspector.get_indexes("proposals")}["ix_proposals_batch_status"] == ["batch_id", "status"]
    assert {idx["name"]: idx["column_names"] for idx in inspector.get_indexes("assistant_runs")}["ix_assistant_runs_batch_status"] == ["batch_id", "status"]

    with pytest.raises(RuntimeError):
        module.downgrade()
    engine.dispose()

    # Verify PostgreSQL-only functional & partial indexes compile cleanly under postgresql dialect.
    pg_sql: list[str] = []
    mock_pg = sa.create_mock_engine("postgresql+asyncpg://", lambda sql, *_args, **_kw: pg_sql.append(str(sql.compile(dialect=mock_pg.dialect))))
    with Operations.context(MigrationContext.configure(mock_pg)):
        module.upgrade()
    joined = "\n".join(pg_sql)
    assert "CREATE INDEX ix_inbox_lower_merchant ON inbox_items (lower(merchant))" in joined
    assert "CREATE INDEX ix_alerts_unacked_id ON alerts (id) WHERE acked_at IS NULL" in joined

    # Check equivalent indexes on SQLAlchemy models.
    assert {
        "ix_inbox_status_occurred_id", "ix_inbox_created_at", "ix_inbox_source_created",
        "ix_inbox_firefly_tx_id", "ix_inbox_merchant",
    } <= {idx.name for idx in models.InboxItem.__table__.indexes}
    assert "ix_proposals_batch_status" in {idx.name for idx in models_assistant.Proposal.__table__.indexes}
    assert "ix_assistant_runs_batch_status" in {idx.name for idx in models_assistant.AssistantRun.__table__.indexes}
