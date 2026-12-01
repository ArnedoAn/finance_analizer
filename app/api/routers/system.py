"""Health, mail, senders, sync, processing, scheduler and reconciliation (contract sections 6, 7, 11)."""
import asyncio
from datetime import date as calendar_date
from datetime import timedelta
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder

from app.api.dependencies import ADMIN, READ, REVIEW, Principal, get_firefly, get_llm
from app.api.routers.common import DB, Service
from app.clients.imap import IMAPClient
from app.core.config import get_settings
from app.core.timezone import now_utc
from app.db.models import Notification
from app.db.repositories import InboxRepository, KnownSenderRepository, MailStateRepository
from app.models.schemas import SenderInput
from app.security.redaction import redact
from app.services import own_accounts

router = APIRouter()
_scheduler = None


@router.get("/health/live")
async def live():
    return {"status": "ok"}


@router.get("/health/ready")
async def ready(db: DB):
    # Readiness means local durable storage is available, not third-party uptime.
    await InboxRepository(db).list(limit=1)
    return {"status": "ready"}


_external: dict[str, tuple[float, tuple[bool, bool, frozenset[str]]]] = {}  # process-local cache of the external checks of /health
_pending: dict[str, asyncio.Task] = {}  # the check running now: concurrent misses share it


async def _firefly_state() -> tuple[bool, frozenset[str]]:
    """Firefly reachable and, when it is, the casefolded names of its asset and liability accounts."""
    firefly = get_firefly()
    if not await firefly.check_connection():
        return False, frozenset()
    return True, frozenset(row["name"].casefold() for row in await firefly.accounts() if row["type"] in {"asset", "liability", "liabilities"})


async def _fetch_external() -> tuple[bool, bool, frozenset[str]]:
    try:
        (firefly_up, available), llm_up = await asyncio.gather(_firefly_state(), get_llm().check_connection())
        state = (firefly_up, llm_up, available)
        ttl = get_settings().health_cache_seconds
        if ttl > 0:
            _external["state"] = (monotonic() + ttl, state)
        return state
    finally:
        _pending.pop("state", None)


async def _external_state() -> tuple[bool, bool, frozenset[str]]:
    """``(firefly up, llm up, firefly accounts)``: the checks run concurrently, once for simultaneous requests, and are
    reused for ``health_cache_seconds``."""
    cached = _external.get("state")
    if cached is not None and monotonic() < cached[0]:
        return cached[1]
    task = _pending.get("state")
    if task is None:
        task = _pending["state"] = asyncio.get_running_loop().create_task(_fetch_external())
    return await asyncio.shield(task)  # a client that disconnects must not cancel the check the others wait for


@router.get("/health", dependencies=[READ])
async def health(db: DB):
    await InboxRepository(db).list(limit=1)
    states = {row.name: row for row in await MailStateRepository(db).all()}
    mail = {}
    for account in get_settings().mail_accounts:
        state = states.get(account.name)
        last_poll = state.last_poll_at if state else None
        failures = state.consecutive_failures if state else 0
        stale = last_poll is None or last_poll < now_utc() - timedelta(hours=2)
        mail[account.name] = {
            "ok": not stale and failures == 0,
            "status": "stale" if stale else "error" if failures else "ok",
            "last_poll_at": last_poll,
            "consecutive_failures": failures,
        }
    firefly_up, llm_up, available = await _external_state()
    services = {"database": True, "firefly": firefly_up, "llm": llm_up, "mail": mail}
    configured = await own_accounts.load(db)
    if firefly_up:
        missing = [account.firefly_account for account in configured if account.firefly_account.casefold() not in available]
    else:
        missing = [account.firefly_account for account in configured]
    services["missing_own_accounts"] = missing
    return {"status": "ok" if firefly_up and llm_up and all(state["ok"] for state in mail.values()) and not missing else "degraded", "version": "4.0.0", "services": services}


@router.post("/processing/run", dependencies=[ADMIN])
async def processing_run(service: Service, dry_run: bool = False):
    return await service.cycle(dry_run=dry_run)


@router.get("/processing/statistics", dependencies=[READ])
async def statistics(db: DB):
    return await InboxRepository(db).statistics()


def _public_mail_error(account, error: str | None) -> str | None:
    """Last poll error without the account's login, host or secrets, and without personal data."""
    if not error:
        return None
    for secret in (account.password.get_secret_value(), account.username, account.host):
        if secret:
            error = error.replace(secret, "[redacted]")
    return redact(error)[:300]


@router.get("/mail/accounts", dependencies=[READ])
async def mail_accounts(db: DB):
    """Read scope sees only name, provider and poll status; login, host and auth ids stay admin-side."""
    states = {row.name: row for row in await MailStateRepository(db).all()}
    result = []
    for account in get_settings().mail_accounts:
        state = states.get(account.name)
        result.append({
            "name": account.name, "provider": account.provider,
            "last_poll_at": getattr(state, "last_poll_at", None),
            "last_error": _public_mail_error(account, getattr(state, "last_error", None)),
            "consecutive_failures": getattr(state, "consecutive_failures", None),
        })
    return {"accounts": result}


@router.post("/mail/accounts/{name}/test", dependencies=[ADMIN])
async def test_mail_account(name: str, db: DB):
    account = next((a for a in get_settings().mail_accounts if a.name == name), None)
    if account is None:
        raise HTTPException(404, "Mail account not found")
    # Reserve the test slot durably before any IMAP login. This key is separate
    # from alert delivery.
    if db.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    now = now_utc()
    key = f"mail-test:{name}"
    reservation = insert(Notification).values(key=key, last_sent_at=now)
    reservation = reservation.on_conflict_do_update(
        index_elements=[Notification.key],
        set_={"last_sent_at": now},
        where=Notification.last_sent_at <= now - timedelta(minutes=1),
    ).returning(Notification.key)
    reserved = await db.scalar(reservation)
    await db.commit()
    if reserved is None:
        raise HTTPException(429, "Mail account test limited to once per minute", headers={"Retry-After": "60"})
    return await IMAPClient(account).test()


@router.post("/mail/accounts/{name}/repoll", dependencies=[ADMIN])
async def repoll_mail(name: str, service: Service, since: calendar_date = Query(...)):
    if not any(account.name == name for account in get_settings().mail_accounts):
        raise HTTPException(404, "Mail account not found")
    return await service.poll_mail(since=since, account_name=name)


# Trusted e-mail senders: the owner manages them from the phone (``review``), every change is audited.
@router.get("/senders", dependencies=[REVIEW])
async def senders(db: DB):
    return {"senders": jsonable_encoder(await KnownSenderRepository(db).all(include_inactive=True))}


@router.post("/senders")
async def add_sender(payload: SenderInput, db: DB, principal: Annotated[Principal, REVIEW]):
    from app.services import audit

    try:
        row = await KnownSenderRepository(db).add(**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    await audit.record(db, action="sender.add", target_type="sender", target_id=row.id,
                       detail={"keyword": row.keyword, "require_auth": row.require_auth}, principal=principal)
    return jsonable_encoder(row)


@router.delete("/senders/{sender_id}")
async def delete_sender(sender_id: int, db: DB, principal: Annotated[Principal, REVIEW]):
    from app.services import audit

    if not await KnownSenderRepository(db).delete(sender_id):
        raise HTTPException(404, "Sender not found")
    await audit.record(db, action="sender.delete", target_type="sender", target_id=sender_id, principal=principal)
    return {"deleted": True}


@router.post("/senders/{sender_id}/approve")
async def approve_sender(sender_id: int, db: DB, principal: Annotated[Principal, REVIEW]):
    from app.services import audit

    try:
        row = await KnownSenderRepository(db).approve(sender_id)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(404, "Sender not found")
    await audit.record(db, action="sender.approve", target_type="sender", target_id=row.id, detail={"keyword": row.keyword}, principal=principal)
    return jsonable_encoder(row)


@router.post("/senders/learn", dependencies=[ADMIN])
async def sender_learning(service: Service):
    return await service.learn_senders()


@router.post("/sync/all", dependencies=[ADMIN])
async def sync(service: Service, db: DB):
    result = await service.sync(force=True)
    await db.commit()  # sync no longer commits
    return result


@router.get("/sync/accounts", dependencies=[READ])
async def accounts(service: Service):
    return await service.accounts()


@router.get("/sync/categories", dependencies=[READ])
async def categories(service: Service):
    return await service.categories()


@router.get("/reports/summary", dependencies=[READ])
async def report_summary(service: Service, period: Literal["day", "week", "month"] = "day", date: calendar_date | None = None):
    return await service.report(period, date)


@router.post("/reconcile/run", dependencies=[ADMIN])
async def reconcile(service: Service):
    return await service.reconcile()


@router.get("/scheduler/status", dependencies=[ADMIN])
async def scheduler_status():
    return _scheduler.status() if _scheduler is not None else {"running": False, "jobs": []}


@router.post("/scheduler/jobs/{job_id}/trigger", dependencies=[ADMIN])
async def trigger_job(job_id: str):
    if _scheduler is not None and job_id not in _scheduler.callbacks:
        raise HTTPException(404, "Unknown scheduler job")
    if _scheduler is None:
        raise HTTPException(503, "Scheduler unavailable")
    return await _scheduler.trigger(job_id)
