"""Helpers shared by every domain router: DB/service dependencies and the inbox field allowlist."""
import hashlib
import json
import re
import unicodedata
from datetime import UTC, timedelta, timezone
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db, get_processor
from app.db.repositories import InboxRepository
from app.security.credentials import strip_credentials
from app.security.redaction import redact
from app.services import descriptions
from app.services.processor import Processor

DB = Annotated[AsyncSession, Depends(get_db)]
Service = Annotated[Processor, Depends(get_processor)]
_CACHE_CONTROL = "private, no-cache"


def _normalize_etag(tag: str) -> str:
    cleaned = tag.strip()
    if cleaned.startswith(("W/", "w/")):
        cleaned = cleaned[2:].strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1]
    return cleaned


def _etag_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    target = _normalize_etag(etag)
    if not target:
        return False
    for raw in header_value.split(","):
        candidate = raw.strip()
        if candidate and (candidate == "*" or _normalize_etag(candidate) == target):
            return True
    return False


def etag_json(request: Request, payload: object) -> Response:
    """Return JSON with a weak SHA-256 ETag and private Cache-Control, or 304 on match."""
    encoded = jsonable_encoder(payload)
    canonical = json.dumps(encoded, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    etag = f'W/"{digest}"'
    headers = {"ETag": etag, "Cache-Control": _CACHE_CONTROL}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return JSONResponse(content=encoded, headers=headers)

PUBLIC_ITEM_FIELDS = (
    "id", "source", "source_ref", "account_name", "message_id", "app", "sender",
    "subject_or_title", "occurred_at", "status", "method", "amount", "currency",
    "merchant", "category", "asset_account", "transaction_type", "destination_account",
    "original_kind", "template_id", "review_reason", "firefly_transaction_id",
    "duplicate_of_id", "attempts", "next_attempt_at", "last_error", "created_at", "updated_at",
    "description", "tags",
)
# Free text derived from raw messages (subject, user text, model reasons, upstream errors, sender): redacted on output.
REDACTED_ITEM_FIELDS = ("subject_or_title", "description", "review_reason", "last_error", "sender")
MAX_DIAGNOSTIC_CHARS = 300
DIAGNOSTIC_FIELDS = ("review_reason", "last_error")


async def get_item(db, item_id):
    item = await InboxRepository(db).get(item_id)
    if item is None:
        raise HTTPException(404, "Inbox item not found")
    return item


def _cap(text, limit):
    """Cut to ``limit`` characters without leaving half a placeholder such as ``[CUENTA-12``."""
    if text is None or len(text) <= limit:
        return text
    return re.sub(r"\[[A-Z0-9-]*$", "", text[:limit])


EXCERPT_MAX_CHARS = 400
EXCERPT_FALLBACK_LINES = 6
_BOGOTA = timezone(timedelta(hours=-5))  # Colombia has no daylight saving time
_NOISE = re.compile(
    r"no\s+(?:responda|responder|conteste|contestar)|do\s+not\s+reply|no-?reply|aviso\s+legal|"
    r"no\s+es\s+el\s+destinatario|derechos\s+reservados|all\s+rights\s+reserved|copyright|\u00a9|"
    r"vigilad[oa]\s+por|superintendencia|politicas?\s+de\s+(?:privacidad|tratamiento)|"
    r"cancelar\s+(?:la\s+)?suscripcion|unsubscribe|"
    r"este\s+(?:correo|mensaje|e-?mail)\s+(?:es|fue|ha\s+sido)\s+(?:informativo|enviado|generado|automatico)"
)
_NUMBER = re.compile(r"\d[\d.,]*")
_SPACES = re.compile(r"\s+")
_MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")


def _fold(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def _date_keys(moment):
    if moment is None:
        return ()
    day = (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(_BOGOTA)
    return (
        f"{day:%d/%m/%Y}", f"{day.day}/{day.month}/{day.year}", f"{day:%d/%m/%y}", f"{day:%Y-%m-%d}",
        f"{day:%d-%m-%Y}", f"{day:%d.%m.%Y}", f"{day.day} de {_MONTHS[day.month - 1]}",
    )


def compact_excerpt(text, item):
    """The few useful lines of an already redacted body, and whether anything was left out.

    Keeps the lines that mention the amount, the merchant, the date or an account (``[CUENTA-…]``), else the first
    few lines; drops legal footers and repeated blanks; at most ``EXCERPT_MAX_CHARS``. Works on redacted text only
    and returns nothing but a subset of it, so it can never reveal more than ``raw_text_redacted``.
    """
    if not text:
        return text, False
    names = [n for n in (_fold(v) for v in (item.merchant, item.asset_account, item.destination_account, item.account_name) if v) if len(n) >= 3]
    dates = _date_keys(item.occurred_at)
    pesos = str(int(abs(item.amount))) if item.amount is not None else None

    def useful(line):
        folded = _fold(line)
        if "[cuenta" in folded or any(n in folded for n in names) or any(d in line for d in dates):
            return True
        if pesos in (None, "0"):
            return False
        return any(digits in (pesos, f"{pesos}00") for digits in (re.sub(r"[.,]", "", m) for m in _NUMBER.findall(line)))

    clean = []
    for raw in text.split("\n"):
        line = _SPACES.sub(" ", raw.strip())
        if line and _NOISE.search(_fold(line)):
            continue
        if not line and (not clean or not clean[-1]):
            continue
        clean.append(line)
    while clean and not clean[-1]:
        clean.pop()

    lines = []
    for line in clean:
        if line and useful(line) and (not lines or lines[-1] != line):
            lines.append(line)
    if not lines:
        lines = [line for line in clean if line][:EXCERPT_FALLBACK_LINES]
    excerpt = "\n".join(lines)
    if len(excerpt) > EXCERPT_MAX_CHARS:
        excerpt = re.sub(r"\[[A-Z0-9-]*$", "", excerpt[:EXCERPT_MAX_CHARS]).rstrip() + "…"
    return excerpt, _SPACES.sub(" ", excerpt) != _SPACES.sub(" ", text.strip())


def item_data(item, *, redacted_raw=False, include_raw=False, compact_raw=False, assistant_raw=False):
    """Public inbox view and the ONLY exit point of inbox item data towards API responses.

    ``subject_or_title``, ``description``, ``review_reason``, ``last_error`` and ``sender`` can quote the
    original message (an e-mail subject, a model's reasoning, an upstream error echo), so they go through
    ``redact`` here unless ``include_raw`` is set, which only review-scoped callers (``review`` scope, see
    ``routers/inbox.py``) may do. ``review_reason`` and ``last_error`` are also cut to 300 characters in every
    case. ``redacted_raw`` adds ``raw_text_redacted``; ``include_raw`` adds the unredacted ``raw_text``. ``compact_raw`` (with
    ``redacted_raw``) swaps ``raw_text_redacted`` for its compact extract and adds ``raw_text_truncated``; it never touches ``raw_text``. ``assistant_raw`` adds
    ``raw_text_original``: the raw text with credentials (codes, passwords, tokens, card/account numbers beyond their last four)
    masked and nothing else; only the inbox router's review-scoped, ``needs_review``-only assistant view may ask for it.
    New routers must build item payloads with this function, never with ``getattr`` on the model.
    """
    data = {name: getattr(item, name) for name in PUBLIC_ITEM_FIELDS}
    data["tags"] = list(data["tags"] or [])
    if not include_raw:
        for name in REDACTED_ITEM_FIELDS:
            data[name] = redact(data[name])
    for name in DIAGNOSTIC_FIELDS:
        data[name] = _cap(data[name], MAX_DIAGNOSTIC_CHARS)
    if item.description and descriptions.is_generic_subject(item.sender, item.subject_or_title):
        # The same subject in every e-mail of a bank tells movements apart no better than nothing: show the derived description.
        data["subject_or_title"] = data["description"]
    # Contract section 14: money is a decimal string ("12345.00"), never a JSON number.
    if data["amount"] is not None:
        data["amount"] = f"{data['amount']:.2f}"
    if redacted_raw:
        data["raw_text_redacted"] = redact(item.raw_text)
        if compact_raw:
            data["raw_text_redacted"], data["raw_text_truncated"] = compact_excerpt(data["raw_text_redacted"], item)
    if include_raw:
        data["raw_text"] = item.raw_text
    if assistant_raw:
        data["raw_text_original"] = strip_credentials(item.raw_text)
    return data
