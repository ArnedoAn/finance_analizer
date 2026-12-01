"""Assistant conversations on the server: scopes, sealed text, idempotency by client_ref, limits, order, audited delete, 404."""
import pytest
from sqlalchemy import func, select, text

from app.api.dependencies import hash_secret
from app.db.models import AssistantConversation, AssistantMessage
from app.db.models_assistant import Audit
from app.db.models_devices import Device
from app.services import conversations

API = "/api/v1"
BASE = f"{API}/assistant/conversations"
ADMIN = {"X-API-Key": "test-admin-key-01234567890123456789"}


async def device(db, name, scopes):
    key = f"{name}-key-" + "0123456789" * 3
    db.add(Device(name=name, key_hash=hash_secret(key), scopes=scopes))
    await db.commit()
    return {"X-API-Key": key}


def msg(ref, role="user", content="hola", **meta):
    body = {"client_ref": ref, "role": role, "content": content}
    if meta:
        body["meta"] = meta
    return body


async def make(client, title="¿Cuánto gasté en comida?", **body):
    response = await client.post(BASE, headers=ADMIN, json={"title": title, **body})
    assert response.status_code == 201, response.text
    return response.json()


async def post(client, conversation_id, *messages, headers=ADMIN):
    return await client.post(f"{BASE}/{conversation_id}/messages", headers=headers, json={"messages": list(messages)})


async def count(db, model):
    return await db.scalar(select(func.count()).select_from(model))


# --- scopes ---------------------------------------------------------------------------------------------------------------


async def test_read_scope_reads_review_writes_and_others_are_refused(client, db):
    conversation = await make(client, messages=[msg("a")])
    cid = conversation["id"]
    reader = await device(db, "reader", ["read"])
    reviewer = await device(db, "reviewer", ["review"])
    ingest = await device(db, "ingester", ["ingest"])
    for headers in (reader, reviewer):
        assert (await client.get(BASE, headers=headers)).status_code == 200
        assert (await client.get(f"{BASE}/{cid}", headers=headers)).status_code == 200
    assert (await client.post(BASE, headers=reader, json={})).status_code == 403
    assert (await post(client, cid, msg("b"), headers=reader)).status_code == 403
    assert (await client.patch(f"{BASE}/{cid}", headers=reader, json={"archived": True})).status_code == 403
    assert (await client.delete(f"{BASE}/{cid}", headers=reader)).status_code == 403
    assert (await client.get(BASE, headers=ingest)).status_code == 403
    assert (await client.get(BASE)).status_code == 401
    assert (await post(client, cid, msg("b"), headers=reviewer)).status_code == 201
    assert (await client.patch(f"{BASE}/{cid}", headers=reviewer, json={"title": "Otro"})).status_code == 200
    assert (await client.delete(f"{BASE}/{cid}", headers=reviewer)).json() == {"deleted": True}
    assert await count(db, AssistantConversation) == 0


# --- sealed at rest -------------------------------------------------------------------------------------------------------


async def test_title_and_content_are_sealed_in_the_database_and_read_back_in_clear(client, db):
    secret = "Pagué 123456 a Doña Lucrecia por el arriendo"
    conversation = await make(client, title="Arriendo de Doña Lucrecia", messages=[msg("a", content=secret), msg("b", "assistant", "Fue el 3 de mayo")])
    raw_content = (await db.execute(text("SELECT content FROM assistant_messages ORDER BY seq"))).scalars().all()
    raw_title = (await db.execute(text("SELECT title FROM assistant_conversations"))).scalar_one()
    assert all(value.startswith("enc:v1:") for value in [*raw_content, raw_title])
    assert "Lucrecia" not in raw_title and not any("arriendo" in value or "mayo" in value for value in raw_content)
    body = (await client.get(f"{BASE}/{conversation['id']}", headers=ADMIN)).json()
    assert body["title"] == "Arriendo de Doña Lucrecia"
    assert [m["content"] for m in body["messages"]] == [secret, "Fue el 3 de mayo"]


# --- idempotency ----------------------------------------------------------------------------------------------------------


async def test_a_repeated_client_ref_returns_the_stored_message_and_writes_nothing(client, db):
    cid = (await make(client))["id"]
    first = await post(client, cid, msg("t1-q", content="primera"), msg("t1-a", "assistant", "respuesta"))
    assert first.status_code == 201 and first.json()["created"] == 2
    again = await post(client, cid, msg("t1-q", content="distinta"), msg("t1-a", "assistant", "otra"), msg("t2-q", content="segunda"))
    body = again.json()
    assert again.status_code == 201 and body["created"] == 1
    assert [(m["seq"], m["content"]) for m in body["messages"]] == [(1, "primera"), (2, "respuesta"), (3, "segunda")]
    replay = await post(client, cid, msg("t1-q"), msg("t2-q"))
    assert replay.status_code == 200 and replay.json()["created"] == 0
    assert await count(db, AssistantMessage) == 3 and body["conversation"]["message_count"] == 3


async def test_creating_with_a_known_client_ref_returns_the_same_conversation_without_duplicating(client, db):
    first = await make(client, client_ref="conv-1", messages=[msg("a"), msg("b", "assistant", "ok")])
    again = await client.post(BASE, headers=ADMIN, json={"title": "otro", "client_ref": "conv-1", "messages": [msg("a"), msg("b", "assistant", "ok"), msg("c")]})
    assert again.status_code == 200 and again.json()["id"] == first["id"] and again.json()["message_count"] == 3
    assert await count(db, AssistantConversation) == 1 and await count(db, AssistantMessage) == 3


async def test_the_same_client_ref_twice_in_one_request_is_refused(client, db):
    cid = (await make(client))["id"]
    response = await post(client, cid, msg("x"), msg("x", "assistant", "dup"))
    assert response.status_code == 422 and response.json()["code"] == "duplicate_client_ref"
    assert await count(db, AssistantMessage) == 0


# --- limits ---------------------------------------------------------------------------------------------------------------


async def test_message_size_role_meta_and_batch_limits(client, db):
    cid = (await make(client))["id"]
    ok = await post(client, cid, msg("big", content="x" * conversations.MAX_MESSAGE_CHARS))
    assert ok.status_code == 201
    for bad in (
        msg("huge", content="x" * (conversations.MAX_MESSAGE_CHARS + 1)),
        msg("empty", content=""),
        msg("blank", content="   \n"),
        msg("tool", "tool", "resultado de herramienta"),
        msg("long-ref" + "r" * 64),
        msg("meta", batch_id=0),
        msg("meta2", proposal_count=5000),
        {**msg("meta3"), "meta": {"api_key": "sk-secret"}},
    ):
        response = await post(client, cid, bad)
        assert response.status_code == 422, bad
    too_many = await post(client, cid, *[msg(f"m{i}") for i in range(conversations.MAX_BATCH + 1)])
    assert too_many.status_code == 422
    assert (await client.post(BASE, headers=ADMIN, json={"title": "t" * 121})).status_code == 422
    assert await count(db, AssistantMessage) == 1


async def test_a_conversation_holds_a_bounded_number_of_messages_and_replays_still_work(client, db, monkeypatch):
    monkeypatch.setattr(conversations, "MAX_MESSAGES", 4)
    cid = (await make(client))["id"]
    assert (await post(client, cid, msg("1"), msg("2"), msg("3"))).status_code == 201
    full = await post(client, cid, msg("4"), msg("5"))
    assert full.status_code == 409 and full.json()["code"] == "conversation_full"
    assert await count(db, AssistantMessage) == 3  # the refused request wrote nothing, not even "4"
    assert (await post(client, cid, msg("4"))).status_code == 201
    assert (await post(client, cid, msg("1"), msg("4"))).status_code == 200  # a retry of stored messages is not «more messages»
    assert (await post(client, cid, msg("6"))).status_code == 409


async def test_meta_is_stored_bounded(client):
    cid = (await make(client))["id"]
    await post(client, cid, msg("q"), msg("a", "assistant", "Propuse 3 cambios", batch_id=7, proposal_count=3), msg("e", "assistant", "falló", failed=True))
    messages = (await client.get(f"{BASE}/{cid}", headers=ADMIN)).json()["messages"]
    assert [m["meta"] for m in messages] == [{}, {"batch_id": 7, "proposal_count": 3}, {"failed": True}]


# --- order, list, patch ---------------------------------------------------------------------------------------------------


async def test_messages_keep_their_order_across_requests(client):
    cid = (await make(client))["id"]
    await post(client, cid, msg("q1", content="uno"), msg("a1", "assistant", "dos"))
    await post(client, cid, msg("q2", content="tres"))
    await post(client, cid, msg("a2", "assistant", "cuatro"), msg("q3", content="cinco"))
    body = (await client.get(f"{BASE}/{cid}", headers=ADMIN)).json()
    assert [(m["seq"], m["role"], m["content"]) for m in body["messages"]] == [
        (1, "user", "uno"), (2, "assistant", "dos"), (3, "user", "tres"), (4, "assistant", "cuatro"), (5, "user", "cinco"),
    ]
    assert body["message_count"] == 5


async def test_the_list_is_paged_by_last_activity_and_renaming_or_archiving_does_not_reorder_it(client):
    first, second, third = [(await make(client, title=f"Conversación {n}"))["id"] for n in (1, 2, 3)]
    assert [c["id"] for c in (await client.get(BASE, headers=ADMIN)).json()["items"]] == [third, second, first]
    await post(client, first, msg("nuevo"))  # activity brings the oldest to the top
    page = (await client.get(BASE, headers=ADMIN, params={"limit": 2})).json()
    assert [c["id"] for c in page["items"]] == [first, third] and page["total"] == 3
    assert [c["id"] for c in (await client.get(BASE, headers=ADMIN, params={"limit": 2, "offset": 2})).json()["items"]] == [second]
    renamed = await client.patch(f"{BASE}/{second}", headers=ADMIN, json={"title": "  Gastos   de   mayo "})
    assert renamed.json()["title"] == "Gastos de mayo"
    assert [c["id"] for c in (await client.get(BASE, headers=ADMIN)).json()["items"]] == [first, third, second]
    archived = await client.patch(f"{BASE}/{third}", headers=ADMIN, json={"archived": True})
    assert archived.json()["archived"] is True
    assert [c["id"] for c in (await client.get(BASE, headers=ADMIN)).json()["items"]] == [first, second]
    assert [c["id"] for c in (await client.get(BASE, headers=ADMIN, params={"status": "archived"})).json()["items"]] == [third]
    assert (await client.get(BASE, headers=ADMIN, params={"status": "all"})).json()["total"] == 3
    restored = await client.patch(f"{BASE}/{third}", headers=ADMIN, json={"archived": False})
    assert restored.json()["archived"] is False


async def test_patch_needs_a_field_and_a_real_title(client):
    cid = (await make(client))["id"]
    assert (await client.patch(f"{BASE}/{cid}", headers=ADMIN, json={})).status_code == 422
    blank = await client.patch(f"{BASE}/{cid}", headers=ADMIN, json={"title": "   "})
    assert blank.status_code == 422 and blank.json()["code"] == "invalid_title"
    assert (await client.get(f"{BASE}/{cid}", headers=ADMIN)).json()["title"] == "¿Cuánto gasté en comida?"


# --- delete and audit -----------------------------------------------------------------------------------------------------


async def test_delete_removes_everything_and_audits_counts_only(client, db):
    keep = (await make(client, title="Se queda", messages=[msg("k")]))["id"]
    gone = (await make(client, title="Cuenta 12345 secreta", messages=[msg("a", content="mi clave es abc"), msg("b", "assistant", "ok")]))["id"]
    await client.patch(f"{BASE}/{gone}", headers=ADMIN, json={"archived": True})
    assert (await client.delete(f"{BASE}/{gone}", headers=ADMIN)).json() == {"deleted": True}
    assert (await client.get(f"{BASE}/{gone}", headers=ADMIN)).status_code == 404
    assert await count(db, AssistantConversation) == 1 and await count(db, AssistantMessage) == 1
    assert (await client.get(f"{BASE}/{keep}", headers=ADMIN)).status_code == 200
    rows = (await db.scalars(select(Audit))).all()
    assert [(row.action, row.target_type, row.target_id, row.detail) for row in rows] == [
        ("assistant_conversation.delete", "assistant_conversation", str(gone), {"messages": 2, "archived": True})
    ]
    assert "secreta" not in str(rows[0].detail) and "clave" not in str(rows[0].detail)


async def test_only_deleting_is_audited(client, db):
    cid = (await make(client, messages=[msg("a")]))["id"]
    await post(client, cid, msg("b"))
    await client.patch(f"{BASE}/{cid}", headers=ADMIN, json={"title": "Nuevo", "archived": True})
    assert await count(db, Audit) == 0


# --- 404 ------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method,suffix,body", [
    ("GET", "", None),
    ("POST", "/messages", {"messages": [msg("x")]}),
    ("PATCH", "", {"archived": True}),
    ("DELETE", "", None),
])
async def test_unknown_or_deleted_conversations_are_404_and_nothing_is_created(client, db, method, suffix, body):
    deleted = (await make(client, messages=[msg("a")]))["id"]
    await client.delete(f"{BASE}/{deleted}", headers=ADMIN)
    for cid in (deleted, 999999):
        response = await client.request(method, f"{BASE}/{cid}{suffix}", headers=ADMIN, json=body)
        assert response.status_code == 404 and response.json()["code"] == "conversation_not_found"
    assert await count(db, AssistantConversation) == 0 and await count(db, AssistantMessage) == 0
