"""Contract section ``conversations``: the assistant's conversations kept on the server (``/assistant/conversations``)."""


async def record(env):
    rec, reviewer = env.rec, env.reviewer
    turn = [
        {"client_ref": "turn-1-q", "role": "user", "content": "¿Cuánto gasté en comida este mes?"},
        {"client_ref": "turn-1-a", "role": "assistant", "content": "Gastaste $360.900 en comida.", "meta": {"proposal_count": 0}},
    ]
    created = await rec.call(
        "create_conversation", "POST", "/assistant/conversations", reviewer, status=201,
        json={"client_ref": "conv-contract-1", "messages": turn},
    )
    conversation_id = created["id"]
    follow_up = [
        {"client_ref": "turn-2-q", "role": "user", "content": "Corrige las de las últimas 3 horas."},
        {"client_ref": "turn-2-a", "role": "assistant", "content": "Te propuse 2 cambios.", "meta": {"batch_id": 1, "proposal_count": 2}},
    ]
    added = await rec.call(
        "add_conversation_messages", "POST", f"/assistant/conversations/{conversation_id}/messages", reviewer, status=201,
        json={"messages": follow_up},
    )
    assert [message["seq"] for message in added["messages"]] == [3, 4], added
    renamed = await rec.call(
        "update_conversation", "PATCH", f"/assistant/conversations/{conversation_id}", reviewer, json={"title": "Gasto en comida"},
    )
    assert renamed["title"] == "Gasto en comida", renamed
    listed = await rec.call("list_conversations", "GET", "/assistant/conversations", reviewer, params={"limit": 50, "offset": 0})
    assert [row["id"] for row in listed["items"]] == [conversation_id], listed
    detail = await rec.call("get_conversation", "GET", f"/assistant/conversations/{conversation_id}", reviewer)
    assert [message["seq"] for message in detail["messages"]] == [1, 2, 3, 4], detail
    await rec.call("delete_conversation", "DELETE", f"/assistant/conversations/{conversation_id}", reviewer)
