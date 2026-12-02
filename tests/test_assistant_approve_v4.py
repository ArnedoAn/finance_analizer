"""Assistant autonomy (owner decisions 2026-12-02): approving pending items, the credential-stripped raw view and the apply mode."""
from sqlalchemy import select

from app.core.exceptions import PermanentError
from app.db.models import MerchantCorrection
from app.db.models_assistant import Audit
from app.db.models_rules import Rule
from tests.test_assistant_v4 import (
    ADMIN,
    API,
    apply,
    audit_actions,
    device,
    make,
    open_batch,
    proposal_id,
    propose,
)

RAW = (
    "Bancolombia: tu codigo de verificacion es 482915. Compra por $50.000 el 02/12/2026 en TIENDA UNO "
    "con la tarjeta 4513123456789012. Tu clave temporal es Ab12Cd34."
)

EMAIL = "\n".join((
    "Compra aprobada",
    "Estimado cliente, le informamos una novedad con su producto.",
    "Aviso legal: este mensaje es confidencial y su contenido no compromete a la entidad. " * 2,
    "Monto: $12.000 en SUPERMERCADO CENTRAL",
))


async def pending(service, **changes):
    values = dict(status="needs_review", firefly_transaction_id=None, category=None, review_reason="merchant is not clean", raw_text=RAW)
    values.update(changes)
    return await make(service, **values)


# --- approve proposals ---------------------------------------------------------------------------------------------------


async def test_an_approve_proposal_applies_the_corrections_and_creates_the_movement(client, service, clients):
    item = await pending(service)
    item_id = item.id
    batch_id = (await open_batch(client))["id"]
    response = await propose(client, batch_id, item_id, "approve", {"category": "Transporte", "description": " taxi "})
    assert response.status_code == 201, response.text
    proposal = response.json()
    assert proposal["old_value"] == "needs_review" and proposal["new_value"] == {"category": "Transporte", "description": "taxi"} and proposal["risky"] is False

    body = (await apply(client, batch_id, [proposal["id"]])).json()
    assert body["applied"] == [proposal["id"]] and body["failed"] == []
    clients[0].create_transaction.assert_awaited_once()
    after = await service.inbox.get(item_id)
    assert after.status == "created" and after.firefly_transaction_id == "tx-1"
    assert after.category == "Transporte" and after.description == "taxi"


async def test_approve_risk_follows_the_corrections_and_unknown_ones_are_rejected(client, service):
    item = await pending(service)
    batch_id = (await open_batch(client))["id"]
    risky = {"amount": 25000, "firefly_account": "Bancolombia", "destination_account": "OTRA", "transaction_type": "refund"}
    for key, value in risky.items():
        assert (await propose(client, batch_id, item.id, "approve", {key: value})).json()["risky"] is True, key
    for value in ({}, None, {"category": "Transporte", "merchant": "OTRA TIENDA", "tags": ["viaje"], "occurred_at": "2026-11-20T10:00:00-05:00"}):
        assert (await propose(client, batch_id, item.id, "approve", value)).json()["risky"] is False, value
    for value in ({"status": "created"}, {"amount": -1}, "category", ["category"]):
        response = await propose(client, batch_id, item.id, "approve", value)
        assert response.status_code == 422 and response.json()["code"] == "validation_error", value


async def test_approve_is_idempotent_and_does_not_create_twice(client, service, clients):
    item = await pending(service)
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item.id, "approve", {"category": "Transporte"})
    assert (await apply(client, batch_id, [pid])).json()["applied"] == [pid]
    again = (await apply(client, batch_id, [pid])).json()
    assert again["applied"] == [pid] and again["failed"] == []
    clients[0].create_transaction.assert_awaited_once()


async def test_an_item_the_owner_approved_first_with_the_same_values_counts_as_applied(client, service, clients):
    item = await pending(service)
    item_id = item.id
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item_id, "approve", {"category": "Transporte"})
    assert (await client.post(f"/api/v1/inbox/{item_id}/approve", headers=ADMIN, json={"category": "Transporte"})).status_code == 200
    body = (await apply(client, batch_id, [pid])).json()
    assert body["applied"] == [pid] and body["failed"] == []
    clients[0].create_transaction.assert_awaited_once()


async def test_approve_is_rejected_for_an_item_that_is_not_pending(client, service):
    item = await make(service)
    batch_id = (await open_batch(client))["id"]
    response = await propose(client, batch_id, item.id, "approve", {})
    assert response.status_code == 409 and response.json()["code"] == "conflict"


async def test_an_approve_proposal_whose_item_was_created_meanwhile_with_other_values_fails(client, service, clients):
    item = await pending(service)
    item_id = item.id
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item_id, "approve", {"category": "Transporte"})
    await client.post(f"/api/v1/inbox/{item_id}/approve", headers=ADMIN, json={"category": "Alimentación"})
    body = (await apply(client, batch_id, [pid])).json()
    assert body["applied"] == [] and [entry["id"] for entry in body["failed"]] == [pid]
    assert (await service.inbox.get(item_id)).category == "Alimentación"


async def test_undo_voids_the_movement_and_returns_the_item_to_review_with_its_old_values(client, service, clients):
    item = await pending(service, category="Alimentación")
    item_id = item.id
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item_id, "approve", {"category": "Transporte"})
    await apply(client, batch_id, [pid])
    reverted = await client.post(f"{API}/{batch_id}/revert", headers=ADMIN)
    assert reverted.status_code == 200 and reverted.json()["reverted"] == [pid]
    clients[0].delete_transaction.assert_awaited_once_with("tx-1")
    after = await service.inbox.get(item_id)
    assert after.status == "needs_review" and after.firefly_transaction_id is None and after.category == "Alimentación"


async def test_duplicate_approve_proposals_in_one_batch_undo_to_the_original_values(client, service, clients):
    item = await pending(service, category="Alimentación", description="original")
    item_id = item.id
    batch_id = (await open_batch(client))["id"]
    corrections = {"category": "Transporte", "description": "taxi"}
    first = await proposal_id(client, batch_id, item_id, "approve", corrections)
    second = await proposal_id(client, batch_id, item_id, "approve", corrections)
    body = (await apply(client, batch_id, [first, second])).json()
    assert body["applied"] == [first, second] and body["failed"] == []
    results = {proposal["id"]: proposal["result"] for proposal in body["batch"]["proposals"]}
    assert results == {first: {"previous": {"category": "Alimentación", "description": "original"}}, second: {"noop": True}}
    clients[0].create_transaction.assert_awaited_once()

    reverted = (await client.post(f"{API}/{batch_id}/revert", headers=ADMIN)).json()
    assert sorted(reverted["reverted"]) == [first, second] and reverted["failed"] == []
    clients[0].delete_transaction.assert_awaited_once_with("tx-1")
    after = await service.inbox.get(item_id)
    assert after.status == "needs_review" and after.firefly_transaction_id is None
    assert after.category == "Alimentación" and after.description == "original"


async def test_undo_does_not_void_an_approval_the_owner_made(client, service, clients):
    item = await pending(service)
    item_id = item.id
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item_id, "approve", {"category": "Transporte"})
    assert (await client.post(f"/api/v1/inbox/{item_id}/approve", headers=ADMIN, json={"category": "Transporte"})).status_code == 200
    body = (await apply(client, batch_id, [pid])).json()
    assert body["applied"] == [pid] and body["batch"]["proposals"][0]["result"] == {"noop": True}

    reverted = await client.post(f"{API}/{batch_id}/revert", headers=ADMIN)
    assert reverted.status_code == 200 and reverted.json()["reverted"] == [pid] and reverted.json()["failed"] == []
    clients[0].delete_transaction.assert_not_awaited()
    after = await service.inbox.get(item_id)
    assert after.status == "created" and after.firefly_transaction_id == "tx-1" and after.category == "Transporte"


async def test_an_approval_that_does_not_end_created_leaves_the_pending_item_unchanged(client, service, clients):
    item = await pending(service, category=None, description="original")
    item_id = item.id
    clients[0].create_transaction.side_effect = PermanentError("Firefly 422: rechazado")
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item_id, "approve", {"category": "Transporte", "description": "taxi"})
    body = (await apply(client, batch_id, [pid])).json()
    assert body["applied"] == [] and [entry["id"] for entry in body["failed"]] == [pid]
    after = await service.inbox.get(item_id)
    assert after.status == "needs_review" and after.firefly_transaction_id is None
    assert after.category is None and after.description == "original" and after.review_reason == "merchant is not clean"


async def test_undo_of_an_approved_email_restores_its_full_text(client, service):
    item = await pending(service, source="email", subject_or_title="Compra aprobada", raw_text=EMAIL)
    item_id = item.id
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item_id, "approve", {"category": "Transporte"})
    assert (await apply(client, batch_id, [pid])).json()["applied"] == [pid]
    compacted = (await service.inbox.get(item_id)).raw_text
    assert compacted != EMAIL and "Aviso legal" not in compacted

    assert (await client.post(f"{API}/{batch_id}/revert", headers=ADMIN)).json()["reverted"] == [pid]
    after = await service.inbox.get(item_id)
    assert after.status == "needs_review" and after.raw_text == EMAIL


async def test_auto_mode_does_not_learn_a_rule_from_a_category_repeated_across_items(client, service, db):
    async def approve_twice(merchant, mode):
        ids = [(await pending(service, merchant=merchant)).id for _ in range(2)]
        batch_id = (await open_batch(client))["id"]
        proposals = [await proposal_id(client, batch_id, item_id, "approve", {"category": "Transporte"}) for item_id in ids]
        assert (await apply(client, batch_id, proposals, mode=mode)).json()["failed"] == []

    await approve_twice("TIENDA UNO", "auto")
    assert list((await db.scalars(select(Rule))).all()) == [] and await db.scalar(select(MerchantCorrection)) is None

    await approve_twice("TIENDA DOS", "manual")
    [rule] = (await db.scalars(select(Rule).where(Rule.source == "learned"))).all()
    assert (rule.pattern, rule.category) == ("TIENDA DOS", "Transporte")


# --- assistant raw view --------------------------------------------------------------------------------------------------


async def test_the_assistant_view_masks_only_credentials(client, service):
    item = await pending(service)
    response = await client.get(f"/api/v1/inbox/{item.id}", headers=ADMIN, params={"view": "assistant"})
    assert response.status_code == 200, response.text
    original = response.json()["raw_text_original"]
    assert original == (
        "Bancolombia: tu codigo de verificacion es [CODIGO]. Compra por $50.000 el 02/12/2026 en TIENDA UNO "
        "con la tarjeta [CUENTA-9012]. Tu clave temporal es [CODIGO]."
    )
    assert "raw_text" not in response.json()
    plain = (await client.get(f"/api/v1/inbox/{item.id}", headers=ADMIN)).json()
    assert "raw_text_original" not in plain


async def test_the_assistant_view_requires_review_scope(client, service, db):
    reader = await device(db, "reader", ["read"])
    reviewer = await device(db, "reviewer", ["read", "review"])
    item = await pending(service)
    assert (await client.get(f"/api/v1/inbox/{item.id}", headers=reader, params={"view": "assistant"})).status_code == 403
    assert (await client.get(f"/api/v1/inbox/{item.id}", headers=reviewer, params={"view": "assistant"})).status_code == 200
    assert (await client.get(f"/api/v1/inbox/{item.id}", headers=reader)).status_code == 200


async def test_the_assistant_view_is_only_served_for_pending_items(client, service):
    for status, extra in (("created", {}), ("rejected", {"firefly_transaction_id": None}), ("voided", {})):
        item = await make(service, raw_text=RAW, status=status, **extra)
        response = await client.get(f"/api/v1/inbox/{item.id}", headers=ADMIN, params={"view": "assistant"})
        assert response.status_code == 409 and response.json()["code"] == "not_pending", status
        assert "raw_text_original" not in response.text and "TIENDA UNO" not in response.text


async def test_the_assistant_view_cannot_be_combined_with_include_raw(client, service, db):
    item = await pending(service)
    response = await client.get(f"/api/v1/inbox/{item.id}", headers=ADMIN, params={"view": "assistant", "include_raw": "true"})
    assert response.status_code == 422 and response.json()["code"] == "validation_error"
    assert "raw_text" not in response.text and "TIENDA UNO" not in response.text
    assert list((await db.scalars(select(Audit).where(Audit.action == "inbox.raw_view"))).all()) == []


# --- apply mode ----------------------------------------------------------------------------------------------------------


async def test_the_apply_mode_is_recorded_in_the_audit_entry(client, service, db):
    item = await make(service)
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item.id, "category", "Transporte")
    assert (await apply(client, batch_id, [pid], mode="auto")).json()["applied"] == [pid]
    row = (await db.scalars(select(Audit).where(Audit.action == "assistant.apply"))).one()
    assert row.detail["mode"] == "auto" and row.detail["applied"] == [pid]
    assert "assistant.apply" in await audit_actions(client)

    other = await make(service)
    second = (await open_batch(client))["id"]
    pid = await proposal_id(client, second, other.id, "category", "Transporte")
    await apply(client, second, [pid])
    modes = {row.detail["mode"] for row in (await db.scalars(select(Audit).where(Audit.action == "assistant.apply"))).all()}
    assert modes == {"auto", "manual"}


async def test_an_unknown_apply_mode_is_rejected(client, service):
    item = await make(service)
    batch_id = (await open_batch(client))["id"]
    pid = await proposal_id(client, batch_id, item.id, "category", "Transporte")
    response = await apply(client, batch_id, [pid], mode="yolo")
    assert response.status_code == 422


async def test_the_apply_audit_entry_lists_each_proposal_compactly(client, service, db):
    edited, dropped = (await make(service)).id, (await make(service)).id
    batch_id = (await open_batch(client))["id"]
    edit = await proposal_id(client, batch_id, edited, "category", "Transporte")
    drop = await proposal_id(client, batch_id, dropped, "void")
    assert (await apply(client, batch_id, [edit, drop], mode="auto")).json()["failed"] == []
    row = (await db.scalars(select(Audit).where(Audit.action == "assistant.apply"))).one()
    assert row.detail["proposals"] == [
        {"id": edit, "field": "category", "target_id": edited, "risky": False},
        {"id": drop, "field": "void", "target_id": dropped, "risky": True},
    ]
