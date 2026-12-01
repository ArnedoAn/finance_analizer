"""Assistant conversations stored on the server (see ``app.services.conversations``): list, open, add messages, rename/archive, delete."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import IntegrityError

from app.api.dependencies import READ, ReviewPrincipal
from app.api.routers.common import DB
from app.services import conversations
from app.services.conversations import ConversationError

router = APIRouter()


class TurnMeta(BaseModel):
    """Bounded turn metadata: the batch the turn opened, how many proposals it made and whether the turn failed."""
    model_config = ConfigDict(extra="forbid")
    batch_id: int | None = Field(default=None, ge=1)
    proposal_count: int | None = Field(default=None, ge=0, le=1000)
    failed: bool | None = None


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_ref: str = Field(min_length=1, max_length=conversations.MAX_REF_CHARS)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=conversations.MAX_MESSAGE_CHARS)
    meta: TurnMeta | None = None

    def stored(self) -> dict:
        meta = self.meta.model_dump(exclude_none=True) if self.meta else None
        return {"client_ref": self.client_ref, "role": self.role, "content": self.content, "meta": meta or None}


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, max_length=conversations.MAX_TITLE_CHARS)
    client_ref: str | None = Field(default=None, min_length=1, max_length=conversations.MAX_REF_CHARS)
    messages: list[MessageIn] = Field(default_factory=list, max_length=conversations.MAX_BATCH)


class MessagesAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[MessageIn] = Field(min_length=1, max_length=conversations.MAX_BATCH)


class ConversationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, max_length=conversations.MAX_TITLE_CHARS)
    archived: bool | None = None

    @model_validator(mode="after")
    def _something(self):
        if self.title is None and self.archived is None:
            raise ValueError("Send title and/or archived")
        return self


def _http(exc: ConversationError) -> HTTPException:
    return HTTPException(exc.status, detail={"detail": exc.detail, "code": exc.code})


async def _commit(db) -> None:
    """Two writers racing for the same ``seq`` hit the unique constraint: the loser retries (its ``client_ref`` makes that safe)."""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, detail={"detail": "La conversación cambió al mismo tiempo; reintenta.", "code": "conversation_busy"}) from exc


async def _full(db, row) -> dict:
    total = (await conversations.counts(db, [row.id])).get(row.id, 0)
    return conversations.conversation_data(row, total)


@router.get("/assistant/conversations", dependencies=[READ])
async def list_conversations(
    db: DB, status: Literal["active", "archived", "all"] = "active", limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
):
    rows, total = await conversations.listing(db, status=status, limit=limit, offset=offset)
    by_id = await conversations.counts(db, [row.id for row in rows])
    return {"items": [conversations.conversation_data(row, by_id.get(row.id, 0)) for row in rows], "total": total}


@router.post("/assistant/conversations", status_code=201)
async def create_conversation(body: ConversationCreate, response: Response, db: DB, principal: ReviewPrincipal):
    """Idempotent by ``client_ref``: a repeat returns the stored conversation (200) and adds only the messages it lacks."""
    try:
        row, created = await conversations.create(db, title=body.title, client_ref=body.client_ref)
        if body.messages:
            await conversations.add_messages(db, row, [message.stored() for message in body.messages])
    except ConversationError as exc:
        await db.rollback()
        raise _http(exc) from exc
    await _commit(db)
    if not created:
        response.status_code = 200
    return await _full(db, row)


@router.get("/assistant/conversations/{conversation_id}", dependencies=[READ])
async def get_conversation(conversation_id: int, db: DB):
    try:
        row = await conversations.get(db, conversation_id)
    except ConversationError as exc:
        raise _http(exc) from exc
    messages = await conversations.messages_of(db, row.id)
    return {**conversations.conversation_data(row, len(messages)), "messages": [conversations.message_data(message) for message in messages]}


@router.post("/assistant/conversations/{conversation_id}/messages")
async def add_messages(conversation_id: int, body: MessagesAdd, response: Response, db: DB, principal: ReviewPrincipal):
    """Append one or several messages in order. A ``client_ref`` already stored is returned as is, so a retry never duplicates."""
    try:
        row = await conversations.get(db, conversation_id)
        added, created = await conversations.add_messages(db, row, [message.stored() for message in body.messages])
    except ConversationError as exc:
        await db.rollback()
        raise _http(exc) from exc
    await _commit(db)
    response.status_code = 201 if created else 200
    return {"conversation": await _full(db, row), "messages": [conversations.message_data(message) for message in added], "created": created}


@router.patch("/assistant/conversations/{conversation_id}")
async def patch_conversation(conversation_id: int, body: ConversationPatch, db: DB, principal: ReviewPrincipal):
    try:
        row = await conversations.get(db, conversation_id)
        await conversations.update(db, row, title=body.title, archived=body.archived)
    except ConversationError as exc:
        await db.rollback()
        raise _http(exc) from exc
    await db.commit()
    return await _full(db, row)


@router.delete("/assistant/conversations/{conversation_id}")
async def delete_conversation(conversation_id: int, db: DB, principal: ReviewPrincipal):
    try:
        row = await conversations.get(db, conversation_id)
    except ConversationError as exc:
        raise _http(exc) from exc
    await conversations.delete(db, row, principal)
    await db.commit()
    return {"deleted": True}
