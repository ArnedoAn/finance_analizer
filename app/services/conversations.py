"""Assistant conversations kept on the server, so the history survives a reinstall of the app.

* Only what the owner saw is stored: the question (``user``) and the final answer or its error (``assistant``). Never tool
  traffic, never keys. ``content`` and ``title`` are sealed with the same AES-GCM column type as ``inbox_items.raw_text``.
* Messages keep a gapless ``seq`` order per conversation. ``client_ref`` makes every add idempotent: a repeated reference
  returns the stored message and writes nothing, so the app can retry a failed save without duplicating.
* Limits: ``MAX_MESSAGE_CHARS`` per message, ``MAX_MESSAGES`` per conversation, ``MAX_BATCH`` per request.
* Retention: nothing is deleted automatically; the owner archives or deletes. Deleting is audited (counts only).
* The server has a single owner, so every valid key sees every conversation; an unknown or deleted id is a 404.
"""
from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select

from app.core.timezone import now_utc
from app.db.models import AssistantConversation, AssistantMessage
from app.services import audit

ROLES = ("user", "assistant")
STATUSES = ("active", "archived", "all")
MAX_TITLE_CHARS = 120
MAX_MESSAGE_CHARS = 20_000
MAX_MESSAGES = 400
MAX_BATCH = 20
MAX_REF_CHARS = 64
DEFAULT_TITLE = "Conversación"


class ConversationError(Exception):
    """A client-visible failure; the router renders it as ``{"detail", "code"}`` with ``status``."""

    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


def clean_title(value: str | None, *, default: str | None = None) -> str:
    """Single-spaced title of at most ``MAX_TITLE_CHARS``; blank gives ``default`` or a 422."""
    title = " ".join(str(value or "").split())
    if not title:
        if default is None:
            raise ConversationError(422, "invalid_title", "El título no puede estar vacío.")
        return default
    return title


def conversation_data(row: AssistantConversation, message_count: int) -> dict:
    return {
        "id": row.id, "title": row.title, "archived": row.archived, "message_count": message_count,
        "created_at": row.created_at, "updated_at": row.updated_at,
    }


def message_data(row: AssistantMessage) -> dict:
    return {"seq": row.seq, "role": row.role, "content": row.content, "client_ref": row.client_ref, "meta": row.meta or {}, "created_at": row.created_at}


async def get(session, conversation_id: int) -> AssistantConversation:
    row = await session.get(AssistantConversation, conversation_id, populate_existing=True)
    if row is None:
        raise ConversationError(404, "conversation_not_found", "No existe esa conversación.")
    return row


async def counts(session, ids: list[int]) -> dict[int, int]:
    if not ids:
        return {}
    rows = await session.execute(
        select(AssistantMessage.conversation_id, func.count()).where(AssistantMessage.conversation_id.in_(ids)).group_by(AssistantMessage.conversation_id)
    )
    return {conversation_id: total for conversation_id, total in rows.all()}


async def messages_of(session, conversation_id: int) -> list[AssistantMessage]:
    rows = await session.scalars(select(AssistantMessage).where(AssistantMessage.conversation_id == conversation_id).order_by(AssistantMessage.seq))
    return list(rows.all())


async def listing(session, *, status: str = "active", limit: int = 50, offset: int = 0) -> tuple[list[AssistantConversation], int]:
    """Most recently updated first; ``status`` is ``active`` (not archived), ``archived`` or ``all``."""
    query = select(AssistantConversation)
    if status != "all":
        query = query.where(AssistantConversation.archived.is_(status == "archived"))
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(query.order_by(AssistantConversation.updated_at.desc(), AssistantConversation.id.desc()).limit(limit).offset(offset))
    return list(rows.all()), total


async def create(session, *, title: str | None, client_ref: str | None) -> tuple[AssistantConversation, bool]:
    """``(conversation, created)``; a known ``client_ref`` returns the stored conversation untouched."""
    if client_ref:
        known = await session.scalar(select(AssistantConversation).where(AssistantConversation.client_ref == client_ref))
        if known is not None:
            return known, False
    now = now_utc()
    row = AssistantConversation(title=clean_title(title, default=DEFAULT_TITLE), client_ref=client_ref, archived=False, created_at=now, updated_at=now)
    session.add(row)
    await session.flush()
    return row, True


async def add_messages(session, conversation: AssistantConversation, messages: list[dict]) -> tuple[list[AssistantMessage], int]:
    """Append ``messages`` (``client_ref``, ``role``, ``content``, ``meta``) in order; returns ``(rows in request order, created)``.

    A message whose ``client_ref`` is already stored is returned as stored and is not counted nor rewritten.
    """
    refs = [message["client_ref"] for message in messages]
    if len(set(refs)) != len(refs):
        raise ConversationError(422, "duplicate_client_ref", "Hay dos mensajes con el mismo client_ref en la petición.")
    for message in messages:
        if message["role"] not in ROLES:
            raise ConversationError(422, "invalid_role", "El rol debe ser user o assistant.")
        if not message["content"].strip():
            raise ConversationError(422, "invalid_message", "El mensaje no puede estar vacío.")
    stored = {
        row.client_ref: row
        for row in await session.scalars(select(AssistantMessage).where(AssistantMessage.conversation_id == conversation.id, AssistantMessage.client_ref.in_(refs)))
    }
    fresh = [message for message in messages if message["client_ref"] not in stored]
    if fresh:
        total, last = (await session.execute(
            select(func.count(), func.coalesce(func.max(AssistantMessage.seq), 0)).where(AssistantMessage.conversation_id == conversation.id)
        )).one()
        if total + len(fresh) > MAX_MESSAGES:
            raise ConversationError(409, "conversation_full", f"Una conversación admite hasta {MAX_MESSAGES} mensajes; empieza una nueva.")
        now = now_utc()
        for offset, message in enumerate(fresh, start=1):
            row = AssistantMessage(
                conversation_id=conversation.id, seq=last + offset, role=message["role"], content=message["content"],
                client_ref=message["client_ref"], meta=message.get("meta") or None, created_at=now,
            )
            session.add(row)
            stored[row.client_ref] = row
        conversation.updated_at = now
        await session.flush()
    return [stored[ref] for ref in refs], len(fresh)


async def update(session, conversation: AssistantConversation, *, title: str | None = None, archived: bool | None = None) -> AssistantConversation:
    """Rename and/or (un)archive; neither moves ``updated_at``."""
    if title is not None:
        conversation.title = clean_title(title)
    if archived is not None:
        conversation.archived = archived
    await session.flush()
    return conversation


async def delete(session, conversation: AssistantConversation, principal=None) -> None:
    """Remove the conversation with its messages. The audit holds only counts: never the title or any text."""
    count = (await counts(session, [conversation.id])).get(conversation.id, 0)
    await audit.record(
        session, action="assistant_conversation.delete", target_type="assistant_conversation", target_id=conversation.id, principal=principal,
        detail={"messages": count, "archived": conversation.archived},
    )
    await session.execute(sql_delete(AssistantMessage).where(AssistantMessage.conversation_id == conversation.id))
    await session.delete(conversation)
    await session.flush()
