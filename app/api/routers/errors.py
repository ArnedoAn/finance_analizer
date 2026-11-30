"""Server errors for the app: ``GET /system/errors`` (see ``app.core.error_log``)."""
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.dependencies import REVIEW
from app.api.routers.common import DB
from app.core import error_log

router = APIRouter()


@router.get("/system/errors", dependencies=[REVIEW])
async def list_errors(
    db: DB, since: datetime | None = None, component: str | None = None,
    limit: Annotated[int, Query(ge=1, le=error_log.MAX_ROWS)] = 50, offset: Annotated[int, Query(ge=0)] = 0,
):
    rows, total = await error_log.entries(db, since=since, component=component, limit=limit, offset=offset)
    return {"items": [error_log.error_data(row) for row in rows], "total": total}


@router.get("/system/errors/firefly-writes", dependencies=[REVIEW])
async def list_firefly_write_failures(
    db: DB, since: datetime | None = None, status_code: Annotated[int | None, Query(ge=100, le=599)] = None,
    correlation_id: Annotated[str | None, Query(max_length=error_log.MAX_CORRELATION)] = None,
    operation: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=error_log.MAX_ROWS)] = 50, offset: Annotated[int, Query(ge=0)] = 0,
):
    """Failed Firefly writes (POST/PUT/PATCH/DELETE), structured and without the response body."""
    rows, total = await error_log.entries(
        db, since=since, component="firefly", limit=limit, offset=offset, status_code=status_code,
        correlation_id=correlation_id, operation=operation, writes_only=True,
    )
    return {"items": [error_log.write_failure_data(row) for row in rows], "total": total}
